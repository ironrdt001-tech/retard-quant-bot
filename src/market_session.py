"""Market-open verification gate with NSE/BSE holiday calendar and live probe."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx

from src.news_fetcher import fetch_market_news, has_unscheduled_closure_notice

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Official NSE/BSE equity holidays (2026-2027)
MARKET_HOLIDAYS: frozenset[str] = frozenset(
    {
        "2026-12-25",
        "2027-01-26",
        "2027-03-10",
        "2027-03-22",
        "2027-03-26",
        "2027-04-14",
        "2027-04-15",
        "2027-04-19",
        "2027-05-17",
        "2027-06-16",
        "2027-10-29",
    }
)

_NSE_STATUS_URL = "https://www.nseindia.com/api/marketStatus"
_NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nseindia.com/",
}

# Session verification cache: { "YYYY-MM-DD": (is_open, reason) }
_session_cache: dict[str, tuple[bool, str]] = {}


def _to_ist_dt(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(IST)
    if now.tzinfo is None:
        return now.replace(tzinfo=IST)
    return now.astimezone(IST)


def is_market_day(today_ist: date | datetime | None = None) -> bool:
    """Return True if `today_ist` is Mon–Fri and not in `MARKET_HOLIDAYS`."""
    if today_ist is None:
        d = datetime.now(IST).date()
    elif isinstance(today_ist, datetime):
        d = _to_ist_dt(today_ist).date()
    else:
        d = today_ist

    if d.weekday() >= 5:
        return False
    return d.isoformat() not in MARKET_HOLIDAYS


def is_within_trading_window(
    now: datetime | None = None,
    start_time: time = time(9, 15),
    end_time: time = time(15, 35),
) -> bool:
    """Return True if `now` falls on a market day between `start_time` and `end_time` IST."""
    dt = _to_ist_dt(now)
    if not is_market_day(dt):
        return False
    return start_time <= dt.time() <= end_time


def seconds_until_next_preopen(now: datetime | None = None) -> float:
    """Return seconds until 09:10 IST on the next market day (or today if earlier)."""
    dt = _to_ist_dt(now)
    candidate_date = dt.date()
    if is_market_day(candidate_date) and dt.time() < time(9, 10):
        target = datetime.combine(candidate_date, time(9, 10), tzinfo=IST)
        return max(1.0, (target - dt).total_seconds())

    candidate_date = candidate_date + timedelta(days=1)
    for _ in range(14):
        if is_market_day(candidate_date):
            target = datetime.combine(candidate_date, time(9, 10), tzinfo=IST)
            return max(1.0, (target - dt).total_seconds())
        candidate_date = candidate_date + timedelta(days=1)

    return 3600.0


def get_cached_session_status(today_ist: date | None = None) -> tuple[bool, str] | None:
    """Return cached `(is_open, reason)` for `today_ist` without any HTTP calls."""
    key = (today_ist or datetime.now(IST).date()).isoformat()
    return _session_cache.get(key)


def clear_session_cache() -> None:
    """Clear the per-day session verification cache."""
    _session_cache.clear()


def _probe_nifty_tick_today(today_ist: date) -> bool | None:
    try:
        import yfinance as yf

        df = yf.download(
            "^NSEI",
            period="1d",
            interval="5m",
            multi_level_index=False,
            progress=False,
            auto_adjust=False,
        )
        if df is None or df.empty:
            return None
        idx = df.index
        if idx.tz is None:
            idx_ist = idx.tz_localize("UTC").tz_convert(IST)
        else:
            idx_ist = idx.tz_convert(IST)
        if any(ts.date() == today_ist for ts in idx_ist):
            return True
        return None
    except Exception as exc:
        logger.debug("Nifty probe failed: %s", exc)
        return None


async def probe_exchange_market_status(
    today_ist: date,
    timeout: float = 5.0,
) -> bool | None:
    """Probe NSE marketStatus (fallback: ^NSEI intraday tick).

    Returns:
        True  -> exchange explicitly reports Open or intraday tick seen today
        False -> exchange explicitly reports Closed / Holiday
        None  -> timeout / unreachable / unknown (caller fails open on market day)
    """
    try:
        async with httpx.AsyncClient(
            headers=_NSE_HEADERS,
            timeout=timeout,
            follow_redirects=True,
        ) as client:
            resp = await client.get(_NSE_STATUS_URL)
            if resp.status_code == 200:
                payload = resp.json()
                states = payload.get("marketState") or []
                for entry in states:
                    market = str(entry.get("market") or "").lower()
                    if "capital market" in market:
                        status_text = str(entry.get("marketStatus") or "").lower()
                        if "open" in status_text:
                            return True
                        if "closed" in status_text or "holiday" in status_text:
                            return False
    except Exception as exc:
        logger.debug("NSE marketStatus probe failed: %s", exc)

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_probe_nifty_tick_today, today_ist),
            timeout=timeout,
        )
    except Exception as exc:
        logger.debug("Fallback ^NSEI probe timed out/failed: %s", exc)
        return None


async def verify_market_open_live(
    now: datetime | None = None,
    *,
    news_fetcher: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None,
    probe_fn: Callable[[date], Awaitable[bool | None]] | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Verify whether Indian equity markets are genuinely open for live polling.

    Checks in order:
    1. Calendar weekday + hardcoded holiday list (zero HTTP calls when closed).
    2. Trading window 09:15–15:35 IST (zero HTTP calls when outside window).
    3. Per-day session cache.
    4. Free RSS headlines for unscheduled NSE/BSE closure notices today.
    5. Live exchange/Nifty probe (fail-closed if explicitly Closed/Holiday;
       fail-open if calendar says open and probe times out).
    """
    dt = _to_ist_dt(now)
    today = dt.date()
    cache_key = today.isoformat()

    if not is_market_day(today):
        return False, "WEEKEND_OR_HOLIDAY"

    if not is_within_trading_window(dt):
        return False, "OUTSIDE_TRADING_HOURS"

    if not force and cache_key in _session_cache:
        return _session_cache[cache_key]

    # Step 4: RSS unscheduled closure check
    fetcher = news_fetcher or fetch_market_news
    try:
        headlines = await fetcher(now=dt)
    except Exception as exc:
        logger.debug("News closure check failed (continuing): %s", exc)
        headlines = []

    closure_title = has_unscheduled_closure_notice(headlines, today)
    if closure_title is not None:
        result = (False, f"UNSCHEDULED_CLOSURE_RSS: {closure_title}")
        _session_cache[cache_key] = result
        return result

    # Step 5: Exchange / Nifty probe
    prober = probe_fn or probe_exchange_market_status
    try:
        probe_result = await prober(today)
    except Exception as exc:
        logger.debug("Market probe raised exception (fail-open): %s", exc)
        probe_result = None

    if probe_result is False:
        result = (False, "EXCHANGE_REPORTED_CLOSED")
    elif probe_result is True:
        result = (True, "EXCHANGE_VERIFIED_OPEN")
    else:
        result = (True, "CALENDAR_OPEN_PROBE_FAILOPEN")

    _session_cache[cache_key] = result
    return result
