"""Configuration management for the Azzurro Hotels automation engine."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class HotelConfig:
    """Immutable runtime configuration loaded from environment variables."""

    api_base_url: str
    api_key: str
    rate_limit_rps: float = 4.5
    request_timeout_sec: float = 10.0
    max_get_retries: int = 3
    poll_interval_sec: float = 1.0
    reconcile_interval_sec: float = 12.0
    assign_lookahead_minutes: int = 0

    # Operational constants from Azzurro Hotels rules
    cleaner_count: int = 2
    cleaning_duration_minutes: int = 30
    cleaning_deadline_hours: int = 4
    repair_person_count: int = 1
    repair_duration_minutes: int = 45
    repair_deadline_hours: int = 2
    safety_reply_deadline_minutes: int = 30
    routine_reply_deadline_minutes: int = 120

    # Optional LLM settings
    enable_llm: bool = False
    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_sec: float = 8.0

    # Logging & UI
    log_dir: Path = Path("logs")
    log_level: str = "INFO"
    dashboard_refresh_sec: float = 1.0
    verify_ssl: bool = True

    @classmethod
    def from_env(cls, env_file: Optional[str] = None, require_api_key: bool = True) -> "HotelConfig":
        """Load configuration from .env (if present) and environment variables."""
        if env_file:
            load_dotenv(env_file, override=False)
        else:
            project_env = Path(__file__).resolve().parent / ".env"
            if project_env.is_file():
                load_dotenv(project_env, override=False)
            load_dotenv(override=False)

        api_key = os.getenv("HOTEL_API_KEY", "").strip()
        if require_api_key and (not api_key or api_key == "your_api_key_here"):
            raise ValueError(
                "HOTEL_API_KEY environment variable is missing or still set to the placeholder. "
                "Create hotel-automation/.env (from .env.example) with your real HOTEL_API_KEY, "
                "or set $env:HOTEL_API_KEY in PowerShell."
            )

        base_url = os.getenv(
            "HOTEL_API_BASE_URL",
            "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1",
        ).strip().rstrip("/")

        rate_limit = min(max(_env_float("RATE_LIMIT_RPS", 4.5), 0.5), 5.0)

        return cls(
            api_base_url=base_url,
            api_key=api_key,
            rate_limit_rps=rate_limit,
            request_timeout_sec=max(_env_float("REQUEST_TIMEOUT_SEC", 10.0), 1.0),
            max_get_retries=max(_env_int("MAX_GET_RETRIES", 3), 0),
            poll_interval_sec=max(_env_float("POLL_INTERVAL_SEC", 1.0), 0.25),
            reconcile_interval_sec=max(_env_float("RECONCILE_INTERVAL_SEC", 12.0), 3.0),
            assign_lookahead_minutes=max(_env_int("ASSIGN_LOOKAHEAD_MINUTES", 0), 0),
            enable_llm=_env_bool("ENABLE_LLM", False),
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip(),
            llm_timeout_sec=max(_env_float("LLM_TIMEOUT_SEC", 8.0), 2.0),
            log_dir=Path(os.getenv("LOG_DIR", "logs").strip() or "logs"),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            dashboard_refresh_sec=max(_env_float("DASHBOARD_REFRESH_SEC", 1.0), 0.25),
            verify_ssl=_env_bool("VERIFY_SSL", True),
        )
