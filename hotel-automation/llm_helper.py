"""Optional LLM integration helper with strict deterministic validation fallback."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import requests

from config import HotelConfig

logger = logging.getLogger("hotel_automation.llm")


class OptionalLLMClient:
    """Optional OpenAI-compatible JSON-mode LLM helper.

    All outputs are advisory only and must be validated by deterministic rules.
    If disabled, unconfigured, or unreachable, methods return None immediately.
    """

    def __init__(self, config: HotelConfig) -> None:
        self._config = config

    @property
    def enabled(self) -> bool:
        return bool(self._config.enable_llm and self._config.llm_api_key)

    def _chat_json(self, system_prompt: str, user_prompt: str) -> Optional[dict[str, Any]]:
        if not self.enabled:
            return None

        url = f"{self._config.llm_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._config.llm_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._config.llm_model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=self._config.llm_timeout_sec,
            )
            if resp.status_code != 200:
                logger.warning("LLM request returned HTTP %d; falling back to deterministic logic", resp.status_code)
                return None
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else None
        except Exception as exc:
            logger.warning("LLM call failed (%s); falling back to deterministic logic", exc)
            return None

    def analyze_booking_comment(self, comment: str) -> Optional[dict[str, Any]]:
        if not self.enabled or not comment.strip():
            return None
        system = (
            "Extract hotel booking requirements as strict JSON with keys: "
            "step_free (bool), quiet (bool), high_floor (bool), low_floor (bool), "
            "early_checkin (bool), late_arrival (bool), needs_crib (bool). "
            "Only set step_free=true if mobility/wheelchair/ground-floor/no-stairs is indicated."
        )
        return self._chat_json(system, f"Booking comment: {comment}")

    def analyze_guest_message(
        self,
        text: str,
        guest: str = "",
        room: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        if not self.enabled or not text.strip():
            return None
        system = (
            "Classify a hotel guest message as strict JSON with keys: "
            "topics (array from: room_problem, noise, late_arrival, early_checkin, refund, "
            "lost_property, safety, question), safety_risk (bool), refund_request (bool), "
            "broken_item (bool), reply_text (string: polite, empathetic, never promise refunds)."
        )
        user = f"Guest: {guest}\nRoom: {room}\nMessage: {text}"
        return self._chat_json(system, user)

    def analyze_notice(self, text: str, hotel_time_str: str) -> Optional[dict[str, Any]]:
        if not self.enabled or not text.strip():
            return None
        system = (
            "Extract structured operational hotel notice rules as strict JSON with keys: "
            "rooms (list of int room numbers), floors (list of int floors if whole floor affected), "
            "deadline_time (string HH:MM or ISO or null), duration_minutes (int or null), "
            "must_be_empty (bool), must_be_clean (bool), must_be_repaired (bool), "
            "summary (string)."
        )
        user = f"Current hotel_time: {hotel_time_str}\nNotice: {text}"
        return self._chat_json(system, user)
