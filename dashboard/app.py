"""Isolated, strictly read-only FastAPI backend for the BSE Catalyst Desk UI.

Run:
    .venv\\Scripts\\uvicorn dashboard.app:app --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import csv
import json
import math
import os
import secrets
import sqlite3
import time as pytime
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, AsyncIterator
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from src.market_session import get_cached_session_status, is_within_trading_window
from src.news_fetcher import fetch_market_news, get_cached_news_readonly
from src.pnl_reporter import get_pnl_report_from_db

IST = ZoneInfo("Asia/Kolkata")
IST_OFFSET_SECONDS = 5 * 3600 + 30 * 60

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_PUBLIC_DIR = BASE_DIR / "web" / "public"
STATIC_DIR = WEB_PUBLIC_DIR / "static"


def _get_db_path() -> Path:
    raw = os.environ.get("DASHBOARD_DB_PATH") or os.environ.get("DB_PATH")
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else BASE_DIR / p
    mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    if mount:
        return Path(mount) / "trades.db"
    return BASE_DIR / "data" / "trades.db"


DB_PATH = _get_db_path()
FUNDAMENTALS_CSV = BASE_DIR / "data" / "fundamentals.csv"
SYMBOL_CACHE_JSON = BASE_DIR / "data" / "symbol_cache.json"

CANDLE_TTL_SECONDS = 30.0
NIFTY_TTL_SECONDS = 60.0
INTERVAL_PERIODS = {
    "1m": "2d",
    "5m": "5d",
    "15m": "15d",
}
DRIFT_HORIZONS = ("T+15m", "T+1h", "T+2h", "15:15 IST")

# Optional stop-loss / starting capital defaults read from env
DEFAULT_INITIAL_SL_PCT = float(os.getenv("INITIAL_STOP_LOSS_PCT", "2.0"))
DEFAULT_PAPER_CAPITAL_INR = float(os.getenv("PAPER_CAPITAL_INR", "25000.0"))
DEFAULT_MAX_GEMINI_CALLS = int(os.getenv("MAX_GEMINI_CALLS_PER_DAY", "0"))

_candle_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_resolved_symbol_cache: dict[str, str | None] = {}
_nifty_cache: tuple[float, float | None] | None = None


def _get_nifty_change_pct_sync(allow_fetch: bool = True) -> float | None:
    global _nifty_cache
    now_mono = pytime.monotonic()
    if _nifty_cache is not None and (now_mono - _nifty_cache[0]) < NIFTY_TTL_SECONDS:
        return _nifty_cache[1]
    if not allow_fetch:
        return _nifty_cache[1] if _nifty_cache is not None else None
    pct: float | None = None
    try:
        ticker = yf.Ticker("^NSEI")
        fi = getattr(ticker, "fast_info", None)
        ltp = None
        prev_close = None
        if fi is not None:
            ltp = fi.get("lastPrice") or fi.get("regularMarketPrice")
            prev_close = fi.get("previousClose") or fi.get("regularMarketPreviousClose")
        if ltp is None or prev_close is None or float(prev_close) <= 0:
            hist = yf.download(
                "^NSEI",
                period="5d",
                interval="1d",
                multi_level_index=False,
                progress=False,
                auto_adjust=False,
            )
            if hist is not None and len(hist) >= 2:
                prev_close = float(hist["Close"].iloc[-2])
                ltp = float(hist["Close"].iloc[-1])
        if ltp is not None and prev_close is not None and float(prev_close) > 0:
            pct = round(((float(ltp) - float(prev_close)) / float(prev_close)) * 100.0, 2)
    except Exception:
        pct = None
    _nifty_cache = (now_mono, pct)
    return pct

@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    run_in_app = os.environ.get("RUN_BOT_IN_APP", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    bot_stop: asyncio.Event | None = None
    bot_task: asyncio.Task[None] | None = None
    if run_in_app:
        from src.config import get_settings
        from src.main import run_live

        bot_stop = asyncio.Event()
        bot_task = asyncio.create_task(
            run_live(get_settings(), stop_event=bot_stop, install_signals=False)
        )
    try:
        yield
    finally:
        if bot_stop is not None and bot_task is not None:
            bot_stop.set()
            try:
                await asyncio.wait_for(bot_task, timeout=10.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                bot_task.cancel()
                await asyncio.gather(bot_task, return_exceptions=True)


app = FastAPI(title="BSE Catalyst Desk", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next: Any) -> Response:
    # Always allow CORS preflight and Railway healthchecks unauthenticated
    if request.method == "OPTIONS" or request.url.path == "/health":
        return await call_next(request)

    expected_password = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    if not expected_password:
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Basic "):
        encoded = auth_header[6:].strip()
        try:
            decoded = base64.b64decode(encoded).decode("utf-8")
            _, sep, provided_password = decoded.partition(":")
            if sep and secrets.compare_digest(provided_password, expected_password):
                return await call_next(request)
        except (binascii.Error, UnicodeDecodeError, ValueError):
            pass

    return Response(
        status_code=401,
        content="Unauthorized",
        headers={"WWW-Authenticate": 'Basic realm="BSE Catalyst Desk"'},
    )


_raw_origins = os.environ.get("ALLOWED_ORIGINS", "").strip()
_allowed_origins = (
    [o.strip() for o in _raw_origins.split(",") if o.strip()]
    if _raw_origins
    else ["*"]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials="*" not in _allowed_origins,
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _connect_ro() -> sqlite3.Connection | None:
    db_path = _get_db_path()
    if not db_path.exists():
        return None
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_ist_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip())
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except ValueError:
        return None


def _is_market_open(now_ist: datetime) -> bool:
    cached = get_cached_session_status(now_ist.date())
    if cached is not None and not cached[0]:
        return False
    return is_within_trading_window(now_ist, start_time=time(9, 15), end_time=time(15, 30))


def _load_fundamentals_ro() -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    if not FUNDAMENTALS_CSV.exists():
        return records
    try:
        with FUNDAMENTALS_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                scrip = str(row.get("scrip_code", "")).strip()
                if not scrip:
                    continue
                try:
                    records[scrip] = {
                        "scrip_code": scrip,
                        "symbol": str(row.get("symbol", "")).strip().upper(),
                        "company_name": str(row.get("company_name", "")).strip(),
                        "market_cap_cr": float(row.get("market_cap_cr") or 0.0),
                        "ttm_revenue_cr": float(row.get("ttm_revenue_cr") or 0.0),
                        "avg_daily_turnover_cr": float(
                            row.get("avg_daily_turnover_cr") or 0.0
                        ),
                    }
                except ValueError:
                    continue
    except OSError:
        return records
    return records


def _load_symbol_cache_ro() -> dict[str, str]:
    if not SYMBOL_CACHE_JSON.exists():
        return {}
    try:
        raw = json.loads(SYMBOL_CACHE_JSON.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                str(k).strip(): str(v).strip().upper()
                for k, v in raw.items()
                if k and v
            }
    except Exception:
        return {}
    return {}


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return fallback


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


@app.get("/health")
async def health() -> dict[str, Any]:
    now_ist = datetime.now(IST)
    return {
        "status": "ok",
        "market_open": _is_market_open(now_ist),
        "ist_clock": now_ist.strftime("%H:%M:%S"),
    }


@app.get("/api/news")
async def get_news() -> dict[str, Any]:
    now_ist = datetime.now(IST)
    headlines = await fetch_market_news(now=now_ist)
    return {
        "headlines": headlines,
        "count": len(headlines),
        "ist_clock": now_ist.strftime("%H:%M:%S"),
    }


@app.get("/api/pnl")
async def get_pnl() -> dict[str, Any]:
    return get_pnl_report_from_db(
        _get_db_path(),
        base_capital_inr=DEFAULT_PAPER_CAPITAL_INR,
        now=datetime.now(IST),
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_PUBLIC_DIR / "index.html")


@app.get("/api/state")
async def get_state(
    mode: str = Query(default="all", pattern="^(all|live|replay)$"),
) -> dict[str, Any]:
    now_ist = datetime.now(IST)
    fundamentals = _load_fundamentals_ro()
    symbols = _load_symbol_cache_ro()
    in_trading_window = is_within_trading_window(now_ist)
    nifty_change_pct = await asyncio.to_thread(
        _get_nifty_change_pct_sync, in_trading_window
    )
    news_items = (
        await fetch_market_news(now=now_ist)
        if in_trading_window
        else get_cached_news_readonly()
    )
    pnl_report = get_pnl_report_from_db(
        _get_db_path(),
        base_capital_inr=DEFAULT_PAPER_CAPITAL_INR,
        now=now_ist,
    )

    conn = _connect_ro()
    if conn is None:
        return {
            "summary": {
                "total_scanned": 0,
                "total_parsed": 0,
                "total_passed": 0,
                "total_rejected": 0,
                "open_trades": 0,
                "closed_trades": 0,
                "win_rate_pct": 0.0,
                "avg_net_return_pct": 0.0,
                "total_net_pnl_inr": 0.0,
                "starting_capital_inr": round(DEFAULT_PAPER_CAPITAL_INR, 2),
                "equity_inr": round(DEFAULT_PAPER_CAPITAL_INR, 2),
                "available_cash_inr": round(DEFAULT_PAPER_CAPITAL_INR, 2),
                "deployed_capital_inr": 0.0,
                "top_rejection_reasons": [],
                "drift": [
                    {"horizon": h, "avg_pct": None, "count": 0} for h in DRIFT_HORIZONS
                ],
            },
            "positions": [],
            "wire": [],
            "news": news_items,
            "pnl": pnl_report,
            "bot_status": {
                "ist_now_iso": now_ist.isoformat(),
                "ist_clock": now_ist.strftime("%H:%M:%S"),
                "ist_date": now_ist.strftime("%Y-%m-%d"),
                "market_open": _is_market_open(now_ist),
                "nifty_change_pct": nifty_change_pct,
                "gemini_calls_today": 0,
                "gemini_daily_cap": DEFAULT_MAX_GEMINI_CALLS,
                "latest_filing_at": None,
                "db_available": False,
                "mode": mode,
            },
        }

    try:
        mode_filter_sql = ""
        mode_params: tuple[Any, ...] = ()
        if mode in ("live", "replay"):
            mode_filter_sql = "WHERE f.mode = ?"
            mode_params = (mode,)

        # 1. Summary counts
        total_scanned = conn.execute(
            f"SELECT COUNT(*) FROM filings f {mode_filter_sql}",
            mode_params,
        ).fetchone()[0]

        parsed_stats_rows = conn.execute(
            f"""
            SELECT p.gate_passed, p.rejection_reasons_json
            FROM parsed_events p
            JOIN filings f ON p.news_id = f.news_id
            {mode_filter_sql}
            """,
            mode_params,
        ).fetchall()

        total_parsed = len(parsed_stats_rows)
        total_passed = sum(1 for r in parsed_stats_rows if r["gate_passed"] == 1)
        total_rejected = total_parsed - total_passed

        reason_counts: Counter[str] = Counter()
        for r in parsed_stats_rows:
            reasons = _safe_json_loads(r["rejection_reasons_json"], [])
            if isinstance(reasons, list):
                for reason in reasons:
                    reason_counts[str(reason)] += 1

        # 2. Positions / paper trades
        trade_where = "WHERE t.mode = ?" if mode in ("live", "replay") else ""
        trade_rows = conn.execute(
            f"""
            SELECT
                t.trade_id,
                t.news_id,
                t.scrip_code,
                t.mode,
                t.entry_time,
                t.entry_price,
                t.qty,
                t.exit_time,
                t.exit_price,
                t.exit_reason,
                t.gross_pnl_pct,
                t.friction_pct,
                t.net_pnl_pct,
                t.net_pnl_inr,
                t.status,
                f.company_name,
                f.pdf_url,
                p.catalyst_type,
                p.order_value_cr,
                p.execution_timeline_months,
                p.order_to_rev_ratio
            FROM paper_trades t
            LEFT JOIN filings f ON t.news_id = f.news_id
            LEFT JOIN parsed_events p ON t.news_id = p.news_id
            {trade_where}
            ORDER BY
                CASE WHEN t.status = 'OPEN' THEN 0 ELSE 1 END ASC,
                t.entry_time DESC
            """,
            mode_params,
        ).fetchall()

        positions: list[dict[str, Any]] = []
        open_trades = 0
        closed_trades = 0
        wins = 0
        closed_net_pct_sum = 0.0
        total_net_pnl_inr = 0.0
        deployed_capital_inr = 0.0

        for r in trade_rows:
            scrip = str(r["scrip_code"]).strip()
            fund = fundamentals.get(scrip)
            symbol = (fund["symbol"] if fund and fund["symbol"] else symbols.get(scrip)) or scrip
            entry_dt = _parse_ist_dt(r["entry_time"])
            exit_dt = _parse_ist_dt(r["exit_time"])
            entry_price = _safe_float(r["entry_price"])
            qty_val = int(r["qty"] or 0)
            status = str(r["status"] or "OPEN").upper()

            if status == "OPEN":
                open_trades += 1
                if entry_price is not None and qty_val > 0:
                    deployed_capital_inr += entry_price * qty_val
            else:
                closed_trades += 1
                npct = _safe_float(r["net_pnl_pct"]) or 0.0
                ninr = _safe_float(r["net_pnl_inr"]) or 0.0
                closed_net_pct_sum += npct
                total_net_pnl_inr += ninr
                if npct > 0:
                    wins += 1

            stop_price = (
                round(entry_price * (1.0 - DEFAULT_INITIAL_SL_PCT / 100.0), 2)
                if entry_price is not None
                else None
            )

            positions.append(
                {
                    "trade_id": r["trade_id"],
                    "news_id": r["news_id"],
                    "scrip_code": scrip,
                    "symbol": symbol,
                    "company_name": str(r["company_name"] or "").strip() or symbol or scrip,
                    "mode": r["mode"],
                    "catalyst_type": r["catalyst_type"],
                    "order_value_cr": _safe_float(r["order_value_cr"]),
                    "execution_timeline_months": r["execution_timeline_months"],
                    "order_to_rev_ratio": _safe_float(r["order_to_rev_ratio"]),
                    "entry_time_iso": entry_dt.isoformat() if entry_dt else r["entry_time"],
                    "entry_time_ist": entry_dt.strftime("%m-%d %H:%M") if entry_dt else "—",
                    "entry_price": entry_price,
                    "stop_price": stop_price,
                    "qty": int(r["qty"] or 0),
                    "exit_time_iso": exit_dt.isoformat() if exit_dt else r["exit_time"],
                    "exit_time_ist": exit_dt.strftime("%m-%d %H:%M") if exit_dt else "—",
                    "exit_price": _safe_float(r["exit_price"]),
                    "exit_reason": r["exit_reason"],
                    "gross_pnl_pct": _safe_float(r["gross_pnl_pct"]),
                    "friction_pct": _safe_float(r["friction_pct"]) or 0.0,
                    "net_pnl_pct": _safe_float(r["net_pnl_pct"]),
                    "net_pnl_inr": _safe_float(r["net_pnl_inr"]),
                    "status": status,
                    "pdf_url": r["pdf_url"],
                }
            )

        win_rate_pct = (wins / closed_trades * 100.0) if closed_trades > 0 else 0.0
        avg_net_return_pct = (
            closed_net_pct_sum / closed_trades if closed_trades > 0 else 0.0
        )

        # 3. Drift analytics from price_snapshots
        if mode in ("live", "replay"):
            drift_rows = conn.execute(
                """
                SELECT s.horizon_label, AVG(s.change_from_entry_pct) AS avg_pct, COUNT(*) AS cnt
                FROM price_snapshots s
                JOIN filings f ON s.news_id = f.news_id
                WHERE s.change_from_entry_pct IS NOT NULL AND f.mode = ?
                GROUP BY s.horizon_label
                """,
                mode_params,
            ).fetchall()
        else:
            drift_rows = conn.execute(
                """
                SELECT horizon_label, AVG(change_from_entry_pct) AS avg_pct, COUNT(*) AS cnt
                FROM price_snapshots
                WHERE change_from_entry_pct IS NOT NULL
                GROUP BY horizon_label
                """
            ).fetchall()

        drift_map = {
            str(r["horizon_label"]): {
                "avg_pct": _safe_float(r["avg_pct"]),
                "count": int(r["cnt"] or 0),
            }
            for r in drift_rows
        }
        drift = [
            {
                "horizon": h,
                "avg_pct": drift_map[h]["avg_pct"] if h in drift_map else None,
                "count": drift_map[h]["count"] if h in drift_map else 0,
            }
            for h in DRIFT_HORIZONS
        ]

        # 4. Latest 150 BSE filings (corporate wire)
        wire_rows = conn.execute(
            f"""
            SELECT
                f.news_id,
                f.scrip_code,
                f.company_name,
                f.headline,
                f.category,
                f.disseminated_at,
                f.pdf_url,
                f.mode,
                f.detected_at,
                p.catalyst_type,
                p.is_binding,
                p.order_value_cr,
                p.execution_timeline_months,
                p.client_name,
                p.is_related_party,
                p.confidence,
                p.one_line_summary,
                p.gate_passed,
                p.rejection_reasons_json,
                p.order_to_rev_ratio,
                p.quote_at_detection_json
            FROM filings f
            LEFT JOIN parsed_events p ON f.news_id = p.news_id
            {mode_filter_sql}
            ORDER BY f.disseminated_at DESC
            LIMIT 150
            """,
            mode_params,
        ).fetchall()

        wire: list[dict[str, Any]] = []
        latest_filing_dt: datetime | None = None

        for r in wire_rows:
            scrip = str(r["scrip_code"]).strip()
            fund = fundamentals.get(scrip)
            symbol = (fund["symbol"] if fund and fund["symbol"] else symbols.get(scrip)) or None
            dissem_dt = _parse_ist_dt(r["disseminated_at"])
            if dissem_dt is not None and (
                latest_filing_dt is None or dissem_dt > latest_filing_dt
            ):
                latest_filing_dt = dissem_dt

            quote_obj = _safe_json_loads(r["quote_at_detection_json"], {})
            if not isinstance(quote_obj, dict):
                quote_obj = {}
            pre_move_pct = _safe_float(quote_obj.get("day_change_pct"))
            ltp_at_detection = _safe_float(quote_obj.get("ltp"))

            reasons_raw = _safe_json_loads(r["rejection_reasons_json"], [])
            reasons = [str(x) for x in reasons_raw] if isinstance(reasons_raw, list) else []

            gate_passed_val = r["gate_passed"]
            if gate_passed_val is None:
                status = "PENDING"
                gate_passed = None
            elif int(gate_passed_val) == 1:
                status = "PASS"
                gate_passed = True
            else:
                status = "REJECT"
                gate_passed = False

            order_val = _safe_float(r["order_value_cr"])
            timeline_mo = (
                int(r["execution_timeline_months"])
                if r["execution_timeline_months"] is not None
                else None
            )
            ttm_rev = fund["ttm_revenue_cr"] if fund else None
            stored_ratio = _safe_float(r["order_to_rev_ratio"])

            # Compute annualized effective ratio for display consistency
            annualized_ratio = stored_ratio
            is_annualized = bool(timeline_mo is not None and timeline_mo > 12)
            if (
                order_val is not None
                and order_val > 0
                and ttm_rev is not None
                and ttm_rev > 0
                and is_annualized
            ):
                eff_order = order_val / (timeline_mo / 12.0)  # type: ignore[operator]
                annualized_ratio = eff_order / ttm_rev
            elif annualized_ratio is None and order_val and ttm_rev and ttm_rev > 0:
                annualized_ratio = order_val / ttm_rev

            wire.append(
                {
                    "news_id": r["news_id"],
                    "scrip_code": scrip,
                    "symbol": symbol,
                    "company_name": str(r["company_name"] or "").strip() or symbol or scrip,
                    "headline": r["headline"] or "",
                    "category": r["category"] or "",
                    "mode": r["mode"],
                    "disseminated_at_iso": dissem_dt.isoformat() if dissem_dt else r["disseminated_at"],
                    "disseminated_time_ist": dissem_dt.strftime("%H:%M:%S") if dissem_dt else "—",
                    "disseminated_date_ist": dissem_dt.strftime("%m-%d") if dissem_dt else "—",
                    "catalyst_type": r["catalyst_type"] or "UNPARSED",
                    "is_binding": bool(r["is_binding"]) if r["is_binding"] is not None else None,
                    "is_related_party": bool(r["is_related_party"]) if r["is_related_party"] is not None else None,
                    "order_value_cr": order_val,
                    "execution_timeline_months": timeline_mo,
                    "is_annualized": is_annualized,
                    "order_to_rev_ratio": stored_ratio,
                    "annualized_ratio": annualized_ratio,
                    "pre_move_pct": pre_move_pct,
                    "ltp_at_detection": ltp_at_detection,
                    "gate_passed": gate_passed,
                    "status": status,
                    "rejection_reasons": reasons,
                    "client_name": r["client_name"],
                    "confidence": _safe_float(r["confidence"]),
                    "one_line_summary": r["one_line_summary"] or r["headline"] or "",
                    "pdf_url": r["pdf_url"],
                    "ttm_revenue_cr": ttm_rev,
                    "avg_daily_turnover_cr": fund["avg_daily_turnover_cr"] if fund else None,
                }
            )

        gemini_calls_today = 0
        try:
            row_g = conn.execute(
                "SELECT COUNT(*) FROM gemini_usage WHERE ist_date = ?",
                (now_ist.strftime("%Y-%m-%d"),),
            ).fetchone()
            gemini_calls_today = int(row_g[0] or 0) if row_g else 0
        except sqlite3.OperationalError:
            gemini_calls_today = 0

        return {
            "summary": {
                "total_scanned": total_scanned,
                "total_parsed": total_parsed,
                "total_passed": total_passed,
                "total_rejected": total_rejected,
                "open_trades": open_trades,
                "closed_trades": closed_trades,
                "win_rate_pct": round(win_rate_pct, 2),
                "avg_net_return_pct": round(avg_net_return_pct, 2),
                "total_net_pnl_inr": round(total_net_pnl_inr, 2),
                "starting_capital_inr": round(DEFAULT_PAPER_CAPITAL_INR, 2),
                "equity_inr": round(DEFAULT_PAPER_CAPITAL_INR + total_net_pnl_inr, 2),
                "available_cash_inr": round(
                    max(0.0, DEFAULT_PAPER_CAPITAL_INR + total_net_pnl_inr - deployed_capital_inr),
                    2,
                ),
                "deployed_capital_inr": round(deployed_capital_inr, 2),
                "top_rejection_reasons": [
                    {"reason": k, "count": v} for k, v in reason_counts.most_common(12)
                ],
                "drift": drift,
            },
            "positions": positions,
            "wire": wire,
            "news": news_items,
            "pnl": pnl_report,
            "bot_status": {
                "ist_now_iso": now_ist.isoformat(),
                "ist_clock": now_ist.strftime("%H:%M:%S"),
                "ist_date": now_ist.strftime("%Y-%m-%d"),
                "market_open": _is_market_open(now_ist),
                "nifty_change_pct": nifty_change_pct,
                "gemini_calls_today": gemini_calls_today,
                "gemini_daily_cap": DEFAULT_MAX_GEMINI_CALLS,
                "latest_filing_at": (
                    latest_filing_dt.strftime("%Y-%m-%d %H:%M:%S IST")
                    if latest_filing_dt
                    else None
                ),
                "db_available": True,
                "mode": mode,
            },
        }
    finally:
        conn.close()


def _lookup_company_name_ro(scrip_code: str, fund: dict[str, Any] | None) -> str:
    if fund and fund.get("company_name"):
        return str(fund["company_name"])
    conn = _connect_ro()
    if conn is None:
        return scrip_code
    try:
        row = conn.execute(
            "SELECT company_name FROM filings WHERE scrip_code = ? ORDER BY disseminated_at DESC LIMIT 1",
            (scrip_code,),
        ).fetchone()
        return str(row["company_name"]) if row and row["company_name"] else scrip_code
    finally:
        conn.close()


def _fetch_candles_sync(
    scrip_code: str,
    symbol: str,
    interval: str,
    fund: dict[str, Any] | None,
) -> dict[str, Any] | None:
    period = INTERVAL_PERIODS[interval]

    for suffix in (".NS", ".BO"):
        yf_sym = f"{symbol}{suffix}"
        try:
            df = yf.download(
                yf_sym,
                period=period,
                interval=interval,
                multi_level_index=False,
                progress=False,
                auto_adjust=False,
            )
        except Exception:
            continue

        if df is None or df.empty:
            continue

        # Normalize index to IST for grouping dates and display shift
        if df.index.tz is None:
            idx_ist = df.index.tz_localize("UTC").tz_convert(IST)
        else:
            idx_ist = df.index.tz_convert(IST)
        df = df.copy()
        df.index = idx_ist
        df = df.sort_index()

        # Drop rows with missing OHLC
        df = df.dropna(subset=["Open", "High", "Low", "Close"])
        if df.empty:
            continue

        # Build deduplicated ascending unix timestamps shifted +05:30 for IST x-axis display
        by_time: dict[int, tuple[float, float, float, float, float]] = {}
        for ts, row in df.iterrows():
            utc_epoch = int(ts.astimezone(timezone.utc).timestamp())
            ist_display_epoch = utc_epoch + IST_OFFSET_SECONDS
            o = float(row["Open"])
            h = float(row["High"])
            lo = float(row["Low"])
            c = float(row["Close"])
            v = float(row["Volume"]) if pd.notna(row.get("Volume")) else 0.0
            if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(lo) and math.isfinite(c)):
                continue
            by_time[ist_display_epoch] = (o, h, lo, c, v if math.isfinite(v) else 0.0)

        if not by_time:
            continue

        sorted_times = sorted(by_time.keys())
        candles: list[dict[str, Any]] = []
        volumes: list[dict[str, Any]] = []
        for t_sec in sorted_times:
            o, h, lo, c, v = by_time[t_sec]
            candles.append(
                {
                    "time": t_sec,
                    "open": round(o, 4),
                    "high": round(h, 4),
                    "low": round(lo, 4),
                    "close": round(c, 4),
                }
            )
            volumes.append(
                {
                    "time": t_sec,
                    "value": round(v, 2),
                    "color": "rgba(38, 166, 154, 0.35)"
                    if c >= o
                    else "rgba(239, 83, 80, 0.35)",
                }
            )

        ltp = candles[-1]["close"]

        # Compute prev_close strictly from last bar of previous trading date
        dates_present = sorted({ts.date() for ts in df.index})
        prev_close: float | None = None
        if len(dates_present) >= 2:
            prev_day = dates_present[-2]
            prev_day_df = df[df.index.date == prev_day]
            if not prev_day_df.empty:
                prev_close = float(prev_day_df["Close"].iloc[-1])

        if prev_close is None:
            try:
                fi = yf.Ticker(yf_sym).fast_info
                pc = fi.get("previousClose") or fi.get("regularMarketPreviousClose")
                if pc is not None and float(pc) > 0:
                    prev_close = float(pc)
            except Exception:
                prev_close = None

        day_change_pct: float | None = None
        if prev_close is not None and prev_close > 0:
            day_change_pct = ((ltp - prev_close) / prev_close) * 100.0

        return {
            "scrip_code": scrip_code,
            "symbol": symbol,
            "yahoo_symbol": yf_sym,
            "company_name": _lookup_company_name_ro(scrip_code, fund),
            "interval": interval,
            "candles": candles,
            "volume": volumes,
            "prev_close": round(prev_close, 4) if prev_close is not None else None,
            "ltp": round(ltp, 4),
            "day_change_pct": round(day_change_pct, 2) if day_change_pct is not None else None,
            "ttm_revenue_cr": fund["ttm_revenue_cr"] if fund else None,
            "avg_daily_turnover_cr": fund["avg_daily_turnover_cr"] if fund else None,
            "cached_at": datetime.now(IST).strftime("%H:%M:%S IST"),
        }

    return None


def _resolve_symbol_bse_sync(scrip_code: str) -> str | None:
    if scrip_code in _resolved_symbol_cache:
        return _resolved_symbol_cache[scrip_code]
    try:
        from bse import BSE

        dl_dir = BASE_DIR / "data" / "downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)
        bse = BSE(download_folder=dl_dir)
        sym = str(bse.getScripName(scrip_code)).strip().upper()
        result = sym if sym else None
    except Exception:
        result = None
    _resolved_symbol_cache[scrip_code] = result
    return result


@app.get("/api/candles/{scrip_code}")
async def get_candles(
    scrip_code: str,
    interval: str = Query(default="5m", pattern="^(1m|5m|15m)$"),
) -> dict[str, Any]:
    scrip = str(scrip_code).strip()
    cache_key = (scrip, interval)
    now_mono = pytime.monotonic()

    cached = _candle_cache.get(cache_key)
    if cached is not None and (now_mono - cached[0]) < CANDLE_TTL_SECONDS:
        return cached[1]

    fundamentals = _load_fundamentals_ro()
    symbols = _load_symbol_cache_ro()
    fund = fundamentals.get(scrip)
    symbol = (fund["symbol"] if fund and fund["symbol"] else symbols.get(scrip)) or None

    if not symbol:
        symbol = await asyncio.to_thread(_resolve_symbol_bse_sync, scrip)

    if not symbol:
        raise HTTPException(
            status_code=404,
            detail=f"No ticker symbol found for scrip_code={scrip}",
        )

    payload = await asyncio.to_thread(
        _fetch_candles_sync,
        scrip,
        symbol,
        interval,
        fund,
    )
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail=f"No {interval} candle data available for {symbol} ({scrip})",
        )

    _candle_cache[cache_key] = (now_mono, payload)
    return payload
