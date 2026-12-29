"""Lightweight interactive Telegram listener (commands + inline button callbacks)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, time
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx

from src.config import Settings
from src.market_session import is_market_day, is_within_trading_window
from src.notifier import Notifier
from src.pnl_reporter import (
    LIFETIME_REPLY_MARKUP,
    format_alive_status_html,
    format_daily_pnl_html,
    format_lifetime_pnl_html,
    get_pnl_report_from_db,
)
from src.price_provider import get_nifty_change_pct
from src.scheduler import _market_state_label
from src.storage import Storage

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


async def _default_answer_callback(
    client: httpx.AsyncClient,
    bot_token: str,
    callback_query_id: str,
) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery"
    try:
        await client.post(url, json={"callback_query_id": callback_query_id})
    except httpx.HTTPError as exc:
        logger.debug("answerCallbackQuery failed: %s", exc)


async def handle_telegram_update(
    update: dict[str, Any],
    settings: Settings,
    storage: Storage,
    notifier: Notifier,
    *,
    answer_cb_fn: Callable[[str], Awaitable[None]] | None = None,
    nifty_fn: Callable[[], float | None] | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> bool:
    """Process one Telegram update if and only if it originates from the authorized chat_id.

    Returns True if handled, False if ignored/unauthorized.
    """
    authorized_chat = str(settings.telegram_chat_id).strip()
    if not authorized_chat:
        return False

    now_ist = (now_fn() if now_fn else datetime.now(IST)).astimezone(IST)

    # 1. Inline button callback
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        cb_id = str(cb.get("id") or "")
        cb_data = str(cb.get("data") or "")
        cb_chat_id = str(((cb.get("message") or {}).get("chat") or {}).get("id") or "")
        if cb_chat_id != authorized_chat:
            return False

        if cb_data == "pnl_lifetime":
            if answer_cb_fn is not None and cb_id:
                await answer_cb_fn(cb_id)
            report = get_pnl_report_from_db(
                settings.db_path,
                base_capital_inr=settings.paper_capital_inr,
                now=now_ist,
            )
            await notifier.send_message(
                format_lifetime_pnl_html(report),
                title="Lifetime PnL",
            )
            return True
        return False

    # 2. Text commands
    msg = update.get("message")
    if not isinstance(msg, dict):
        return False

    msg_chat_id = str((msg.get("chat") or {}).get("id") or "")
    if msg_chat_id != authorized_chat:
        return False

    raw_text = str(msg.get("text") or "").strip()
    if not raw_text.startswith("/"):
        return False

    cmd = raw_text.split()[0].split("@")[0].lower()

    if cmd == "/lifetime":
        report = get_pnl_report_from_db(
            settings.db_path,
            base_capital_inr=settings.paper_capital_inr,
            now=now_ist,
        )
        await notifier.send_message(
            format_lifetime_pnl_html(report),
            title="Lifetime PnL",
        )
        return True

    if cmd == "/pnl":
        report = get_pnl_report_from_db(
            settings.db_path,
            base_capital_inr=settings.paper_capital_inr,
            now=now_ist,
        )
        await notifier.send_message(
            format_daily_pnl_html(report, header="LIVE PnL SUMMARY"),
            title="PnL Summary",
            reply_markup=LIFETIME_REPLY_MARKUP,
        )
        return True

    if cmd == "/status":
        working = is_market_day(now_ist)
        nifty_pct: float | None = None
        if working and is_within_trading_window(
            now_ist, start_time=time(9, 15), end_time=time(15, 35)
        ):
            if nifty_fn is not None:
                nifty_pct = nifty_fn()
            else:
                nifty_pct = await asyncio.to_thread(get_nifty_change_pct)

        realized_pnl, _deployed, open_count = storage.get_wallet_state(mode="live")
        equity_inr = settings.paper_capital_inr + realized_pnl
        filings_today = storage.count_filings_on_date(
            now_ist.strftime("%Y-%m-%d"), mode="live"
        )
        await notifier.send_message(
            format_alive_status_html(
                now_ist=now_ist,
                market_state=_market_state_label(now_ist),
                nifty_change_pct=nifty_pct,
                filings_today=filings_today,
                open_positions=open_count,
                equity_inr=equity_inr,
                is_working_day=working,
            ),
            title="Status",
        )
        return True

    return False


async def run_telegram_listener(
    settings: Settings,
    storage: Storage,
    notifier: Notifier,
    stop_event: asyncio.Event,
    *,
    now_fn: Callable[[], datetime] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> None:
    """Long-poll Telegram getUpdates for interactive commands and inline buttons."""
    if not settings.telegram_enabled:
        return

    token = settings.telegram_bot_token
    base_url = f"https://api.telegram.org/bot{token}"
    offset: int | None = None
    conflict_logged = False
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=35.0)

    def _redact(err: Exception) -> str:
        return str(err).replace(token, "<REDACTED>") if token else str(err)

    async def _answer(cb_id: str) -> None:
        await _default_answer_callback(client, token, cb_id)

    try:
        while not stop_event.is_set():
            params: dict[str, Any] = {
                "timeout": 25,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            }
            if offset is not None:
                params["offset"] = offset

            try:
                resp = await client.get(f"{base_url}/getUpdates", params=params)
                if resp.status_code == 401:
                    logger.error(
                        "Telegram getUpdates HTTP 401 Unauthorized — verify TELEGRAM_BOT_TOKEN "
                        "(check for missing/extra characters); stopping Telegram listener."
                    )
                    break

                if resp.status_code == 409:
                    if not conflict_logged:
                        logger.warning(
                            "Telegram getUpdates HTTP 409 Conflict (deploy overlap); sleeping 60s."
                        )
                        conflict_logged = True
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=60.0)
                    except asyncio.TimeoutError:
                        continue
                    break

                conflict_logged = False
                resp.raise_for_status()
                payload = resp.json()
                updates = payload.get("result") or []

                for upd in updates:
                    upd_id = upd.get("update_id")
                    if isinstance(upd_id, int):
                        offset = upd_id + 1
                    try:
                        await handle_telegram_update(
                            upd,
                            settings,
                            storage,
                            notifier,
                            answer_cb_fn=_answer,
                            now_fn=now_fn,
                        )
                    except Exception as exc:
                        logger.warning("Failed handling Telegram update: %s", _redact(exc))
            except asyncio.CancelledError:
                raise
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                logger.debug("Telegram getUpdates transient error: %s", _redact(exc))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    continue
            except Exception as exc:
                logger.warning("Telegram listener error: %s", _redact(exc))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    continue
    finally:
        if owns_client:
            await client.aclose()
