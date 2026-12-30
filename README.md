# BSE Catalyst Bot

A **paper-trading only** Python engine and dark-mode desk that watches live BSE India corporate announcements, reads attached PDFs with PyMuPDF + Gemini, filters out weak or already-spiked filings, and simulates disciplined intraday trades with zero real money.

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Read--Only_Desk-009688?style=flat-square&logo=fastapi&logoColor=white)
![Gemini + PyMuPDF](https://img.shields.io/badge/Parsing-PyMuPDF_%2B_Gemini-4285F4?style=flat-square&logo=google&logoColor=white)
![Tests](https://img.shields.io/badge/pytest-48_passing-2EA043?style=flat-square&logo=pytest&logoColor=white)
![Paper Trading Only](https://img.shields.io/badge/Mode-Paper_Trading_Only-F59E0B?style=flat-square)

---

## Visual Preview

![BSE Catalyst Desk](assets/screenshots/desk-overview.png)

*The read-only **BSE Catalyst Desk** (`dashboard/app.py` + `web/public/`): live 5-minute TradingView candlestick chart, RSS macro news ticker, virtual wallet and blotter on the left, and the parsed filing feed + PDF inspector showing every rejection reason on the right.*

---

## What is this? (Explain it like I'm 12)

Every day, companies listed on India's Bombay Stock Exchange (BSE) post PDF announcements—some are huge real contract wins, while most are routine paperwork, vague promises, or tiny deals that don't move the needle. Reading hundreds of PDFs by hand while prices move is impossible for one person.

This bot acts like a super-fast, skeptical research assistant: it grabs new announcements as they drop, reads the PDF in seconds, throws out anything that looks fishy, tiny, or already pumped, and runs **pretend (paper) trades** with fake money to test whether reacting quickly actually works after realistic fees and delays.

> **Paper-trading only:** There is zero live broker order-placement code anywhere in this repository. All trades run against a virtual wallet (`PAPER_CAPITAL_INR=25000` by default) logged to SQLite.

---

## How it works (Step-by-step)

```mermaid
flowchart LR
    A["BSE Live Filings (bse poller)"] --> B["Zero-LLM Keyword Pre-Filter"]
    B --> C["PyMuPDF + Gemini Failover Parser"]
    C --> D["Anti-Trap Gatekeeper (All Reasons Logged)"]
    D --> E["Paper Execution Engine (Delay + Friction + Stops)"]
    E --> F["SQLite + Read-Only FastAPI Desk & Telegram"]
```

1. **Catch the announcement** — The poller (`src/poller.py`) checks BSE India corporate filings and skips obvious noise using a fast keyword pre-filter (zero LLM cost) and SQLite deduplication so the same PDF is never billed twice.
2. **Read the PDF** — It downloads the filing asynchronously (`AttachLive` with automatic `AttachHis` 404 fallback), extracts text with PyMuPDF first, and falls back to sending raw PDF bytes to Gemini if the filing is a scanned image.
3. **Turn prose into strict JSON** — Gemini extracts a typed `ParsedCatalyst` object (catalyst type, INR Crore value, binding vs. MoU/LoI, related-party flag, execution timeline, confidence score, and one-line summary), with automatic model failover if a rate limit (`HTTP 429`) hits.
4. **Try to reject it** — The gatekeeper (`src/gatekeeper.py`) checks market mood, duplicate scrips, liquidity, annualized order-to-revenue ratio, pre-announcement price spikes, and upper-circuit headroom. It **never short-circuits**, so every rejection reason is saved for analysis.
5. **Simulate the trade & show the desk** — Passing `ORDER_WIN` filings enter a delayed virtual fill (10s delay, synthetic spread, 0.30% roundtrip friction, trailing stop, and mandatory 15:15 IST square-off). Everything lands in SQLite and displays on the read-only FastAPI desk and optional Telegram alerts.

---

## The Nerdy Details (For Developers)

### Verified Tech Stack
- **Backend & Pipeline:** Python 3.11+, `bse`, `httpx`, `PyMuPDF` (`fitz`), `google-genai`, `Pydantic v2`, `pydantic-settings`, `SQLite`, `yfinance`, `tzdata`, `Rich`
- **Web Desk & API:** `FastAPI`, `uvicorn`, vanilla HTML/CSS/JS, `TradingView Lightweight Charts 5.4`
- **Testing & Deployment:** `pytest`, `pytest-asyncio`, `Dockerfile`, `railway.json` (single-process runner via `run_cloud.py`), Vercel static + API proxy (`vercel.json`, `api/[...path].js`)

### Architecture & Engineering Decisions
- **Two-stage PDF extraction + 429 failover (`src/parser.py`):** Extracts text from up to 12 pages via PyMuPDF first; switches to multimodal PDF bytes when extracted text is under 250 characters. All monetary units (Lakhs, INR Millions/Billions, USD) are normalized to INR Crores into a strict `ParsedCatalyst` Pydantic v2 schema. On `HTTP 429` / `RESOURCE_EXHAUSTED`, it hops immediately across `GEMINI_MODEL` → `GEMINI_FALLBACK_MODELS` (`gemini-3.5-flash-lite` → `gemini-2.5-flash-lite` → `gemini-2.5-flash`) with zero sleep, then runs a 15-second backoff pass if every model in the chain is throttled.
- **Deduplication & zero-LLM triage (`src/poller.py`, `src/main.py`):** Keyword pre-filtering plus `storage.has_parsed_event()` ensures filings aren't re-downloaded or double-billed. The collapsible market news strip (`src/news_fetcher.py`) pulls RSS headlines directly with zero Gemini calls.
- **Non-short-circuiting gatekeeper (`src/gatekeeper.py`, `src/fundamentals.py`):** Collects *every* failing check on each filing instead of stopping at the first failure, tagging events with: `MARKET_CRASH_FILTER`, `DUPLICATE_SCRIP_TODAY`, `NOT_ORDER_OR_CATALYST`, `NOT_ORDER_WIN`, `NON_BINDING`, `RELATED_PARTY`, `NO_ORDER_VALUE`, `MISSING_FUNDAMENTALS`, annualized `SMALL_ORDER_RATIO`, `LOW_LIQUIDITY`, `ALREADY_PUMPED`, and `NEAR_UPPER_CIRCUIT`. Missing company fundamentals are fetched on demand and cached to CSV.
- **Realistic paper execution (`src/paper_engine.py`):** Models a 10-second execution delay, `0.10%` synthetic half-spread when bid/ask depth isn't returned, `0.30%` roundtrip friction, virtual equity sizing (₹25,000 starting capital, max 50% per trade), a `-2.0%` hard stop that flips to breakeven + `0.6%` trailing stop once peak gain hits `+1.0%`, hard `15:15 IST` intraday square-off, and post-filing drift snapshots (`T+15m`, `T+1h`, `T+2h`, `15:15 IST`).
- **Strictly read-only dashboard (`dashboard/app.py`):** Opens SQLite in URI read-only mode (`?mode=ro`) so the web UI can never corrupt live bot state. Supports optional HTTP Basic Auth (`DASHBOARD_PASSWORD`) with constant-time password comparison and an unauthenticated `/health` endpoint for Railway healthchecks.
- **Tests (`tests/`):** 48 passing unit and async tests across 8 modules (`test_dashboard_auth.py`, `test_fundamentals.py`, `test_gatekeeper.py`, `test_market_session.py`, `test_paper_engine.py`, `test_parser.py`, `test_poller.py`, `test_scheduler_pnl.py`).

### Honest Limitations
- **Paper trading only:** Built for research and disciplined strategy testing—there is no live broker execution.
- **Approximate starter fundamentals:** Values in `data/fundamentals.csv` are starter snapshots and should be refreshed from a primary screener before trusting ratios.
- **Synthetic spread approximation:** Bid/ask fills fall back to a fixed synthetic half-spread (`0.10%`) when full order-book quotes aren't available.
- **Single active trade trigger in v1:** The bot logs acquisitions, USFDA approvals, capacity expansions, and JVs to SQLite, but only executes paper trades on binding `ORDER_WIN` filings.

---

## Run it yourself

```powershell
# 1. Create a virtual environment and install dependencies
uv venv
uv pip install -e ".[dev]"

# 2. Configure environment variables
Copy-Item .env.example .env
# Edit .env with your keys (never commit .env!)

# 3. Replay recent BSE announcements (works when markets are closed)
.venv\Scripts\python -m src.main --mode replay --days 3 --limit 25

# 4. Run the live market-hours paper-trading loop (09:15–15:30 IST, Mon–Fri)
.venv\Scripts\python -m src.main --mode live

# 5. Print the SQLite performance report
.venv\Scripts\python -m src.main --mode report

# 6. Launch the read-only BSE Catalyst Desk locally
.venv\Scripts\uvicorn dashboard.app:app --host 127.0.0.1 --port 8000

# 7. Run the test suite (48 tests)
.venv\Scripts\pytest
```

### Key `.env.example` Variables

| Variable | Default / Placeholder | Purpose |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | *(empty)* | Google AI Studio key for PDF catalyst extraction |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Primary Gemini model |
| `GEMINI_FALLBACK_MODELS` | `gemini-2.5-flash-lite,gemini-2.5-flash` | Failover models tried on `HTTP 429` |
| `TELEGRAM_BOT_TOKEN` | *(empty)* | Optional Telegram alert bot token (blank = Rich console dry-run) |
| `TELEGRAM_CHAT_ID` | *(empty)* | Optional Telegram destination chat ID |
| `DASHBOARD_PASSWORD` | *(empty)* | Optional HTTP Basic Auth password for the web desk |
| `PAPER_CAPITAL_INR` | `25000` | Starting virtual wallet balance in INR |

---

## What I learned / What's next

Building this taught me how messy real-world financial PDFs and free-tier LLM rate limits are—strict Pydantic schemas, non-short-circuiting rejection logs, and clean read-only SQLite isolation mattered way more than fancy prompts. Next, I want to collect a longer live sample of post-filing drift snapshots (`T+15m` through `15:15 IST`) and compare paper results across catalyst types like USFDA approvals and capacity expansions, not just order wins.
