# Azzurro Hotels Autonomous Operations Engine

An event-driven Python automation system built to independently operate a 20-room hotel via the Azzurro Hotels REST API (`v1`), maximizing assessment scores across all five operational categories while strictly enforcing every safety, capacity, and room-allocation constraint.

---

## Project Structure

```text
hotel-automation/
├── main.py                  # CLI entry point (--verify, --inspect, --once, --no-tui)
├── config.py                # Environment configuration & operational SLAs
├── time_utils.py            # hotel_time clock synchronization & timestamp parsing
├── api_client.py            # Rate-limited REST client (<5 req/s), GET retries, POST safety
├── llm_helper.py            # Optional OpenAI-compatible NLU helper (disabled by default)
├── room_manager.py          # 20-room state, constraint checks, scarcity-aware scoring
├── booking_manager.py       # Booking lifecycle, comment parsing, stale-snapshot merging
├── event_manager.py         # Paginated, deduplicated GET /events?after= polling
├── cleaning_manager.py      # 2-cleaner housekeeping scheduler (30m job, 4h SLA)
├── maintenance_manager.py   # 1-person repair scheduler (45m job, 2h SLA, safety checks)
├── message_manager.py       # Topic classifier, safety/refund escalation, SLA replies
├── notice_manager.py        # Dynamic plain-English notice parser & relocation engine
├── decision_engine.py       # Central priority coordinator & 5-category score tracker
├── scheduler.py             # Control loop, state reconciliation, Rich live dashboard
├── logger.py                # File logging & JSONL decision audit feed
├── tests/                   # Automated pytest suite using stateful mock API
├── requirements.txt
└── .env.example
```

---

## Installation

1. **Ensure Python 3.10+ is installed:**
   ```powershell
   python --version
   ```

2. **Navigate to the project directory:**
   ```powershell
   cd hotel-automation
   ```

3. **Create and activate a virtual environment (recommended):**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

4. **Install dependencies:**
   ```powershell
   pip install -r requirements.txt
   ```

5. **Configure environment variables:**
   Copy `.env.example` to `.env` and set your API key:
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env`:
   ```env
   HOTEL_API_KEY=your_real_api_key_here
   ```
   > **Note:** Never commit `.env` or hardcode API keys in source files.

---

## Running in VS Code

1. Open the `hotel-automation` folder in VS Code.
2. Press `Ctrl+Shift+P` -> **Python: Select Interpreter** -> choose `.venv`.
3. Open a PowerShell terminal in VS Code (`Ctrl+`` ` ``).
4. **Verify your API key and connection first** (read-only, does not mutate state or start an assessment):
   ```powershell
   python main.py --verify
   ```
5. **Inspect live API payloads during a practice session:**
   ```powershell
   python main.py --inspect
   ```
6. **Start the autonomous hotel operations engine:**
   ```powershell
   python main.py
   ```
   Use `--no-tui` if you prefer plain streaming console logs instead of the Rich live dashboard:
   ```powershell
   python main.py --no-tui
   ```

---

## Running Automated Tests

All tests use an isolated stateful mock API server (`tests/conftest.py`) and never contact the live assessment server.

```powershell
python -m pytest tests -v
```

Test coverage includes:
- Single, double, and family room allocation and upgrade rules
- Scarcity preservation (conserving Floor 1 and family rooms for upcoming guests)
- `step_free` flag and booking comment accessibility enforcement (Floor 1 only)
- Dirty, occupied, and `cleaner_inside` room prevention
- Paginated and duplicate event handling (`GET /events?after=...`)
- Guest cancellations and stale hourly `/bookings` snapshot protection
- Checkout cleaning, 2-cleaner concurrency limit, and occupied-room protection
- Maintenance 1-person concurrency, safety prioritization, and occupied-room safety assessment
- Message topic classification (`safety`, `refund`, `room_problem`, `noise`, `late_arrival`, `early_checkin`, `lost_property`, `question`)
- Mandatory `escalate=true` for safety and refund requests without promising refunds
- Duplicate message reply prevention
- Plain-English operational notices, room relocations, priority cleaning, and post-deadline blocking
- Insufficient availability handling (escalates instead of making invalid assignments)
- API timeouts, HTTP 429 rate-limit handling, `< 5 req/s` sliding-window rate limiting, and uncertain `POST` reconciliation

---

## Optional LLM Integration

By default, `ENABLE_LLM=false` and all classification, comment parsing, and notice parsing run deterministically offline.

To enable optional LLM assistance (for nuanced guest comments, messages, and unusual notices) while keeping deterministic validation as the primary authority:

```env
ENABLE_LLM=true
LLM_API_KEY=your_llm_api_key
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=gpt-4o-mini
```

Every LLM output is validated against strict room/topic/escalation rules before any API call is executed.

---

## Monitoring Practice Scores & Optimization

While running, the terminal dashboard displays:
- Authoritative `hotel_time` synced from API responses
- API health, request count, and event cursor (`LAST_EVENT_ID`)
- Live status of all 20 rooms (`Free`, `Occupied`, `Reserved`, `Clean`/`Dirty`/`Cleaning`, `NOTICE`)
- Pending arrivals, cleaning queue (`x/2`), repair queue (`x/1`), unanswered messages, and active notices
- Real-time deadline warnings and estimated score across all 5 categories:
  1. **Room allocation (30 pts)**
  2. **Guest comments (15 pts)**
  3. **Cleaning (10 pts)**
  4. **Messages and repairs (20 pts)**
  5. **Operational notice (25 pts)**

At shutdown or when `GET /status` reports the hotel day finished, a detailed JSON report is written to `logs/performance_report.json` and an audit log of every decision is recorded in `logs/audit_events.jsonl`.

---

## Troubleshooting

| Symptom | Cause / Fix |
| :--- | :--- |
| `HOTEL_API_KEY environment variable is missing` | Ensure `.env` exists in `hotel-automation/` with `HOTEL_API_KEY=...` or export it in PowerShell (`$env:HOTEL_API_KEY="..."`). |
| `HTTP 401 / 403 authentication failure` | Verify your Bearer token is active and copied without extra spaces or quotes. |
| `HTTP 429 rate limited` | Lower `RATE_LIMIT_RPS` in `.env` (e.g., `4.0`) if running multiple terminals against the same key. |
| `POST /assign rejected: guest not arrived` | Normal when pre-assigning before arrival; the engine automatically defers that booking until `guest.arrived`. |
| SSL certificate errors on corporate proxy | Set `VERIFY_SSL=false` temporarily only if your network intercepts TLS; keep `true` normally. |
