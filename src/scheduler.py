"""Scheduled IST Telegram alive-heartbeats and EOD PnL summary with SQLite dedup."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time
from typing import Callable
from zoneinfo import ZoneInfo

from src.config import Settings
from src.market_session import is_market_day, is_within_trading_window
from src.notifier import Notifier
from src.pnl_reporter import (
    LIFETIME_REPLY_MARKUP,
    format_alive_status_html,
    format_daily_pnl_html,
    get_pnl_report_from_db,
)
from src.price_provider import get_nifty_change_pct
from src.storage import Storage

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

WORKING_DAY_ALIVE_SLOTS: tuple[str, ...] = (
    "08:00",
    "09:00",
    "10:00",
    "11:00",
    "12:00",
    "13:00",
    "14:00",
    "15:00",
)
NON_WORKING_DAY_ALIVE_SLOTS: tuple[str, ...] = ("08:00",)
EOD_PNL_SLOT = "15:30"
GRACE_WINDOW_MINUTES = 10


def _parse_slot(slot_str: str) -> time:
    hh, mm = slot_str.split(":")
    return time(int(hh), int(mm))


def get_due_slots(now_ist: datetime) -> list[tuple[str, str]]:
    """Return list of `(slot_label, slot_kind)` due right now within the 10-min grace window.

    - Working days (Mon–Fri, non-holiday): 08:00–15:00 hourly `alive` + 15:30 `eod_pnl`.
    - Non-working days (weekend/holiday): ONLY 08:00 `alive` + 15:30 `eod_pnl`.
    """
    dt = now_ist.astimezone(IST) if now_ist.tzinfo else now_ist.replace(tzinfo=IST)
    working = is_market_day(dt)
    alive_slots = WORKING_DAY_ALIVE_SLOTS if working else NON_WORKING_DAY_ALIVE_SLOTS

    candidates: list[tuple[str, str]] = [(s, "alive") for s in alive_slots]
    candidates.append((EOD_PNL_SLOT, "eod_pnl"))

    due: list[tuple[str, str]] = []
    for label, kind in candidates:
        slot_dt = datetime.combine(dt.date(), _parse_slot(label), tzinfo=IST)
        delta_sec = (dt - slot_dt).total_seconds()
        if 0.0 <= delta_sec < GRACE_WINDOW_MINUTES * 60:
            due.append((label, kind))
    return due


def _market_state_label(now_ist: datetime) -> str:
    if not is_market_day(now_ist):
        return "WEEKEND" if now_ist.weekday() >= 5 else "HOLIDAY"
    t = now_ist.time()
    if t < time(9, 15):
        return "PRE-OPEN"
    if t <= time(15, 30):
        return "OPEN"
    return "CLOSED"


async def check_and_send_scheduled_notifications(
    now_ist: datetime,
    settings: Settings,
    storage: Storage,
    notifier: Notifier,
    *,
    nifty_fn: Callable[[], float | None] | None = None,
) -> list[str]:
    """Send any due, unsent scheduled heartbeats/recaps. Returns list of sent notif keys."""
    dt = now_ist.astimezone(IST) if now_ist.tzinfo else now_ist.replace(tzinfo=IST)
    ist_date = dt.strftime("%Y-%m-%d")
    working = is_market_day(dt)
    sent_keys: list[str] = []

    for label, kind in get_due_slots(dt):
        notif_key = f"{ist_date}:{label}:{kind}"
        if storage.has_notification(notif_key):
            continue

        if kind == "alive":
            nifty_pct: float | None = None
            if working and is_within_trading_window(
                dt, start_time=time(9, 15), end_time=time(15, 35)
            ):
                if nifty_fn is not None:
                    nifty_pct = nifty_fn()
                else:
                    nifty_pct = await asyncio.to_thread(get_nifty_change_pct)

            realized_pnl, _deployed, open_count = storage.get_wallet_state(mode="live")
            equity_inr = settings.paper_capital_inr + realized_pnl
            filings_today = storage.count_filings_on_date(ist_date, mode="live")
            msg = format_alive_status_html(
                now_ist=dt,
                market_state=_market_state_label(dt),
                nifty_change_pct=nifty_pct,
                filings_today=filings_today,
                open_positions=open_count,
                equity_inr=equity_inr,
                is_working_day=working,
            )
            ok = await notifier.send_message(msg, title=f"ALIVE {label} IST")
        else:
            report = get_pnl_report_from_db(
                settings.db_path,
                base_capital_inr=settings.paper_capital_inr,
                now=dt,
            )
            header = (
                "END-OF-DAY PnL SUMMARY (15:30 IST)"
                if working
                else "ALIVE — END OF DAY RECAP (Market Closed)"
            )
            msg = format_daily_pnl_html(report, header=header)
            ok = await notifier.send_message(
                msg,
                title=f"EOD PnL {label} IST",
                reply_markup=LIFETIME_REPLY_MARKUP,
            )

        if ok:
            storage.record_notification(notif_key, sent_at=dt)
            sent_keys.append(notif_key)
            logger.info("Sent scheduled notification: %s", notif_key)

    return sent_keys


async def run_scheduler_loop(
    settings: Settings,
    storage: Storage,
    notifier: Notifier,
    stop_event: asyncio.Event,
    *,
    check_interval_seconds: float = 30.0,
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    """Lightweight quiet clock loop that fires scheduled IST heartbeats/PnL summaries."""
    clock = now_fn or (lambda: datetime.now(IST))
    while not stop_event.is_set():
        try:
            await check_and_send_scheduled_notifications(
                clock().astimezone(IST),
                settings,
                storage,
                notifier,
            )
        except Exception as exc:
            logger.warning("Scheduler tick error: %s", exc)

        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=check_interval_seconds
            )
        except asyncio.TimeoutError:
            continue
