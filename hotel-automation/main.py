"""Entry point for the Azzurro Hotels autonomous operations system."""

from __future__ import annotations

import argparse
import json
import sys

from api_client import AuthenticationError, ClientRejectedError, HotelApiClient, HotelApiError
from config import HotelConfig
from logger import setup_logging
from scheduler import HotelScheduler
from time_utils import HotelClock


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Azzurro Hotels Autonomous Operations Engine",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify HOTEL_API_KEY and API connectivity via GET /status, then exit.",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Inspect raw GET /status, /rooms, /bookings, and /events responses safely, then exit.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single synchronization and decision cycle, then exit.",
    )
    parser.add_argument(
        "--no-tui",
        action="store_true",
        help="Disable Rich live terminal UI and stream plain logs instead.",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional path to a .env file.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        config = HotelConfig.from_env(env_file=args.env_file, require_api_key=True)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    setup_logging(
        log_dir=config.log_dir,
        log_level=config.log_level,
        console_output=args.no_tui,
    )

    clock = HotelClock()
    api_client = HotelApiClient(config=config, clock=clock)

    if args.verify:
        try:
            status = api_client.verify_connection()
            print("API verification succeeded.")
            print(json.dumps(status, indent=2, default=str))
            return 0
        except AuthenticationError as exc:
            print(f"Authentication failed: {exc}", file=sys.stderr)
            return 1
        except ClientRejectedError as exc:
            if exc.status_code == 409:
                print("API key and server connection verified.")
                print("No hotel day is currently running. Start a practice session on your interview page, then run: python main.py")
                return 0
            print(f"API connection check failed: {exc}", file=sys.stderr)
            return 1
        except HotelApiError as exc:
            print(f"API connection check failed: {exc}", file=sys.stderr)
            return 1

    if args.inspect:
        try:
            snapshot = api_client.inspect_snapshot()
            print(json.dumps(snapshot, indent=2, default=str))
            return 0
        except HotelApiError as exc:
            print(f"Inspection failed: {exc}", file=sys.stderr)
            return 1

    scheduler = HotelScheduler(config=config, api_client=api_client, clock=clock)
    if args.once:
        scheduler.run_forever(use_tui=False, max_cycles=1)
        return 0

    scheduler.run_forever(use_tui=not args.no_tui)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
