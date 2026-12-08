"""Resilient REST API client with rate limiting, retries, and POST safety."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from threading import Lock
import time
from typing import Any, Callable, Deque, Optional

import requests

from config import HotelConfig
from time_utils import HotelClock

logger = logging.getLogger("hotel_automation.api")


class HotelApiError(Exception):
    """Base exception for hotel API errors."""

    def __init__(self, message: str, status_code: Optional[int] = None, payload: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class AuthenticationError(HotelApiError):
    """Raised on 401/403 authentication or authorization failures."""


class ClientRejectedError(HotelApiError):
    """Raised on deterministic 4xx client/validation rejections from the server."""


class RateLimitError(HotelApiError):
    """Raised when 429 persists past safe GET retries."""


class SessionFinishedError(HotelApiError):
    """Raised when the server returns HTTP 410 Gone because the hotel day finished."""


class UncertainPostError(HotelApiError):
    """Raised when a non-idempotent POST encounters a timeout, network drop, or 5xx.

    Callers MUST reconcile hotel state via GET endpoints before deciding whether to retry.
    """


class SlidingWindowRateLimiter:
    """Thread-safe sliding window limiter guaranteeing <= 5 requests per second."""

    def __init__(self, max_rps: float = 4.5) -> None:
        # Cap at 5 calls per sliding window of (5 / max_rps) + safety margin.
        # At 4.5 rps, window = 1.13s with max_calls = 5 -> strictly <= 5 reqs in any 1.0s.
        capped_rps = min(max(max_rps, 0.5), 5.0)
        self._max_calls = 5 if capped_rps >= 4.0 else max(1, int(capped_rps))
        self._window_sec = (self._max_calls / capped_rps) + 0.03
        self._timestamps: Deque[float] = deque()
        self._lock = Lock()

    def acquire(self) -> float:
        """Block until a request slot is available. Returns seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                cutoff = now - self._window_sec
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self._max_calls:
                    self._timestamps.append(now)
                    return waited
                sleep_for = (self._timestamps[0] + self._window_sec) - now + 0.01
            sleep_for = max(sleep_for, 0.01)
            time.sleep(sleep_for)
            waited += sleep_for


@dataclass
class ConnectionHealth:
    """Live API connection telemetry."""

    connected: bool = False
    consecutive_failures: int = 0
    total_requests: int = 0
    failed_requests: int = 0
    rate_limit_hits: int = 0
    last_success_at: Optional[datetime] = None
    last_error: Optional[str] = None
    last_status_code: Optional[int] = None


def _extract_list(payload: Any, candidate_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """Safely extract a list of dicts from varied JSON response envelopes."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in candidate_keys:
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        # Fallback: first list of dicts found in payload
        for value in payload.values():
            if isinstance(value, list) and all(isinstance(x, dict) for x in value):
                return list(value)
    return []


class HotelApiClient:
    """HTTP client for the Azzurro Hotels v1 REST API."""

    def __init__(
        self,
        config: HotelConfig,
        clock: HotelClock,
        session: Optional[requests.Session] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._clock = clock
        self._sleep = sleep_fn
        self._limiter = SlidingWindowRateLimiter(config.rate_limit_rps)
        self._health = ConnectionHealth()
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {config.api_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

    @property
    def health(self) -> ConnectionHealth:
        return self._health

    def _update_clock(self, payload: Any) -> None:
        if isinstance(payload, dict) and "hotel_time" in payload:
            self._clock.update(payload.get("hotel_time"))

    def _parse_json(self, response: requests.Response) -> Any:
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise HotelApiError(
                f"Invalid JSON response from {response.url}: {response.text[:200]}",
                status_code=response.status_code,
            ) from exc

    def _request_get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        url = f"{self._config.api_base_url}{path}"
        attempts = self._config.max_get_retries + 1
        last_exc: Optional[Exception] = None

        for attempt in range(1, attempts + 1):
            self._limiter.acquire()
            self._health.total_requests += 1
            try:
                resp = self._session.get(
                    url,
                    params=params,
                    timeout=self._config.request_timeout_sec,
                    verify=self._config.verify_ssl,
                )
            except requests.RequestException as exc:
                self._health.connected = False
                self._health.consecutive_failures += 1
                self._health.failed_requests += 1
                self._health.last_error = str(exc)
                last_exc = exc
                logger.warning("GET %s network error (attempt %d/%d): %s", path, attempt, attempts, exc)
                if attempt < attempts:
                    self._sleep(min(0.5 * (2 ** (attempt - 1)), 4.0))
                    continue
                raise HotelApiError(f"GET {path} failed after {attempts} attempts: {exc}") from exc

            self._health.last_status_code = resp.status_code

            if resp.status_code in (401, 403):
                self._health.connected = False
                self._health.failed_requests += 1
                self._health.last_error = f"HTTP {resp.status_code} authentication failure"
                raise AuthenticationError(
                    f"Authentication failed on GET {path} (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                    payload=resp.text,
                )

            if resp.status_code == 429:
                self._health.rate_limit_hits += 1
                self._health.failed_requests += 1
                retry_after = resp.headers.get("Retry-After")
                wait_sec = float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else min(1.0 * attempt, 5.0)
                self._health.last_error = "HTTP 429 rate limited"
                logger.warning("GET %s hit 429 rate limit; waiting %.2fs", path, wait_sec)
                if attempt < attempts:
                    self._sleep(wait_sec)
                    continue
                raise RateLimitError(f"GET {path} rate-limited (429)", status_code=429, payload=resp.text)

            if 500 <= resp.status_code < 600:
                self._health.connected = False
                self._health.consecutive_failures += 1
                self._health.failed_requests += 1
                self._health.last_error = f"HTTP {resp.status_code}"
                logger.warning("GET %s server error HTTP %d (attempt %d/%d)", path, resp.status_code, attempt, attempts)
                if attempt < attempts:
                    self._sleep(min(0.5 * (2 ** (attempt - 1)), 4.0))
                    continue
                raise HotelApiError(
                    f"GET {path} failed with HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    payload=resp.text,
                )

            if resp.status_code == 410:
                try:
                    self._update_clock(resp.json())
                except ValueError:
                    pass
                self._health.connected = True
                self._health.last_error = "Session finished (HTTP 410)"
                logger.info("GET %s returned HTTP 410 Gone; hotel day session finished", path)
                raise SessionFinishedError(
                    f"Hotel session finished on GET {path} (HTTP 410)",
                    status_code=410,
                    payload=resp.text,
                )

            if 400 <= resp.status_code < 500:
                self._health.failed_requests += 1
                self._health.last_error = f"HTTP {resp.status_code}: {resp.text[:160]}"
                raise ClientRejectedError(
                    f"GET {path} rejected (HTTP {resp.status_code}): {resp.text[:200]}",
                    status_code=resp.status_code,
                    payload=resp.text,
                )

            payload = self._parse_json(resp)
            self._update_clock(payload)
            self._health.connected = True
            self._health.consecutive_failures = 0
            self._health.last_success_at = datetime.now(timezone.utc)
            self._health.last_error = None
            return payload

        raise HotelApiError(f"GET {path} failed: {last_exc}")

    def _request_post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """Execute a POST request without blind retries on uncertain outcomes."""
        url = f"{self._config.api_base_url}{path}"
        self._limiter.acquire()
        self._health.total_requests += 1
        try:
            resp = self._session.post(
                url,
                json=body,
                timeout=self._config.request_timeout_sec,
                verify=self._config.verify_ssl,
            )
        except requests.RequestException as exc:
            self._health.connected = False
            self._health.consecutive_failures += 1
            self._health.failed_requests += 1
            self._health.last_error = str(exc)
            raise UncertainPostError(
                f"POST {path} encountered uncertain network outcome: {exc}"
            ) from exc

        self._health.last_status_code = resp.status_code

        if resp.status_code in (401, 403):
            self._health.connected = False
            self._health.failed_requests += 1
            self._health.last_error = f"HTTP {resp.status_code} authentication failure"
            raise AuthenticationError(
                f"Authentication failed on POST {path} (HTTP {resp.status_code})",
                status_code=resp.status_code,
                payload=resp.text,
            )

        if resp.status_code == 429:
            self._health.rate_limit_hits += 1
            self._health.failed_requests += 1
            self._health.last_error = "HTTP 429 rate limited on POST"
            raise RateLimitError(
                f"POST {path} rate-limited (HTTP 429)",
                status_code=429,
                payload=resp.text,
            )

        if 500 <= resp.status_code < 600:
            self._health.connected = False
            self._health.consecutive_failures += 1
            self._health.failed_requests += 1
            self._health.last_error = f"HTTP {resp.status_code} on POST {path}"
            raise UncertainPostError(
                f"POST {path} returned server error HTTP {resp.status_code}: {resp.text[:200]}",
                status_code=resp.status_code,
                payload=resp.text,
            )

        if resp.status_code == 410:
            try:
                self._update_clock(resp.json())
            except ValueError:
                pass
            self._health.connected = True
            self._health.last_error = "Session finished (HTTP 410)"
            logger.info("POST %s returned HTTP 410 Gone; hotel day session finished", path)
            raise SessionFinishedError(
                f"Hotel session finished on POST {path} (HTTP 410)",
                status_code=410,
                payload=resp.text,
            )

        if 400 <= resp.status_code < 500:
            self._health.connected = True
            self._health.consecutive_failures = 0
            self._health.failed_requests += 1
            parsed_err: Any = resp.text
            try:
                parsed_err = resp.json()
                self._update_clock(parsed_err)
            except ValueError:
                pass
            self._health.last_error = f"HTTP {resp.status_code}: {str(parsed_err)[:160]}"
            raise ClientRejectedError(
                f"POST {path} rejected (HTTP {resp.status_code}): {parsed_err}",
                status_code=resp.status_code,
                payload=parsed_err,
            )

        payload = self._parse_json(resp)
        if not isinstance(payload, dict):
            payload = {"result": payload}
        self._update_clock(payload)
        self._health.connected = True
        self._health.consecutive_failures = 0
        self._health.last_success_at = datetime.now(timezone.utc)
        self._health.last_error = None
        return payload

    def get_status(self) -> dict[str, Any]:
        payload = self._request_get("/status")
        return payload if isinstance(payload, dict) else {"raw": payload}

    def get_rooms(self) -> list[dict[str, Any]]:
        payload = self._request_get("/rooms")
        return _extract_list(payload, ("rooms", "data", "items"))

    def get_bookings(self) -> list[dict[str, Any]]:
        payload = self._request_get("/bookings")
        all_bookings = _extract_list(payload, ("bookings", "data", "items"))
        if isinstance(payload, dict):
            try:
                total_pages = int(payload.get("pages") or 1)
            except (TypeError, ValueError):
                total_pages = 1
            for page in range(2, total_pages + 1):
                page_payload = self._request_get("/bookings", params={"page": page})
                all_bookings.extend(_extract_list(page_payload, ("bookings", "data", "items")))
        return all_bookings

    def get_events(self, after: int | str = 0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        payload = self._request_get("/events", params={"after": after})
        events = _extract_list(payload, ("events", "data", "items"))
        meta = payload if isinstance(payload, dict) else {"raw": payload}
        return events, meta

    def assign_room(self, booking_id: str, room: int) -> dict[str, Any]:
        if not booking_id:
            raise ValueError("booking_id must not be empty")
        body = {"booking_id": str(booking_id), "room": int(room)}
        logger.info("POST /assign -> %s", body)
        return self._request_post("/assign", body)

    def clean_room(self, room: int) -> dict[str, Any]:
        body = {"room": int(room)}
        logger.info("POST /clean -> %s", body)
        return self._request_post("/clean", body)

    def repair_room(self, room: int) -> dict[str, Any]:
        body = {"room": int(room)}
        logger.info("POST /repair -> %s", body)
        return self._request_post("/repair", body)

    def reply_message(
        self,
        message_id: str,
        text: str,
        topics: list[str],
        escalate: bool,
    ) -> dict[str, Any]:
        if not message_id:
            raise ValueError("message_id must not be empty")
        if not text.strip():
            raise ValueError("reply text must not be empty")
        if not topics:
            raise ValueError("topics must include at least one valid topic")
        body = {
            "message_id": str(message_id),
            "text": text.strip(),
            "topics": list(topics),
            "escalate": bool(escalate),
        }
        logger.info("POST /reply -> message_id=%s topics=%s escalate=%s", message_id, topics, escalate)
        return self._request_post("/reply", body)

    def verify_connection(self) -> dict[str, Any]:
        """Verify API key and connectivity without mutating hotel state."""
        return self.get_status()

    def inspect_snapshot(self) -> dict[str, Any]:
        """Fetch raw responses from all GET endpoints for inspection."""
        status = self._request_get("/status")
        rooms = self._request_get("/rooms")
        bookings = self._request_get("/bookings")
        events = self._request_get("/events", params={"after": 0})
        return {
            "status": status,
            "rooms": rooms,
            "bookings": bookings,
            "events": events,
        }
