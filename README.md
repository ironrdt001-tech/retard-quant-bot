# BSE Order-Win Catalyst Paper-Trading Bot

A modular, **paper-trading only** Python 3.11+ bot that monitors BSE India corporate announcements for binding catalysts (order wins, acquisitions, USFDA approvals, capacity expansions, joint ventures), parses attached PDFs with PyMuPDF + Gemini structured outputs, applies a fundamentals & live-quote gatekeeper, simulates realistic paper executions (delay, synthetic spread, 0.30% roundtrip friction, trailing stop, intraday square-off), logs everything to SQLite, and sends optional Telegram alerts.

> **Disclaimer:** Paper trading only. Contains zero live broker order-placement code. Starter values in `data/fundamentals.csv` are approximate and should be refreshed from your preferred screener before relying on signals.

## Setup

```powershell
uv venv
uv pip install -e ".[dev]"
Copy-Item .env.example .env
# Edit .env to add GEMINI_API_KEY (and optional TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)
```

## Usage

### 1. Replay recent BSE announcements (works when markets are closed)
```powershell
.venv\Scripts\python -m src.main --mode replay --days 3 --limit 25
```

### 2. Run live market-hours paper-trading loop (09:15–15:30 IST, Mon–Fri)
```powershell
.venv\Scripts\python -m src.main --mode live
```

### 3. View SQLite performance report
```powershell
.venv\Scripts\python -m src.main --mode report
```

## Running Tests

```powershell
.venv\Scripts\pytest
```

## Architecture

- `src/config.py` — Pydantic Settings loaded from `.env`
- `src/models.py` — Strict Pydantic v2 models (`RawFiling`, `ParsedCatalyst`, `Quote`, `GateDecision`, `PaperTrade`)
- `src/storage.py` — Abstract `Storage` interface + `SQLiteStorage` repository
- `src/price_provider.py` — Abstract `PriceProvider` interface + `BSEPriceProvider` + `FyersPriceProvider`/`AngelOnePriceProvider` stubs
- `src/poller.py` — BSE announcement fetcher, fast zero-LLM keyword pre-filter, live & replay batches
- `src/parser.py` — Async PDF downloader (`AttachLive` → `AttachHis` fallback), PyMuPDF text extraction, Gemini multimodal fallback
- `src/gatekeeper.py` — Fundamentals & live-quote anti-trap filter (collects all rejection reasons)
- `src/paper_engine.py` — Delayed fill, 0.30% friction, hard SL, breakeven + trailing stop, EOD square-off, post-filing drift snapshots
- `src/notifier.py` — Async HTML Telegram notifier with Rich console dry-run fallback
- `src/main.py` — CLI entrypoint (`--mode live | replay | report`)
