"""Simulated paper-trading execution engine with delay, friction, trailing stop & drift snapshots."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, time, timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from src.config import Settings
from src.models import PaperTrade, PriceSnapshot, Quote, RawFiling
from src.notifier import Notifier
from src.price_provider import PriceProvider
from src.storage import Storage

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
EOD_SQUAREOFF_TIME = time(15, 15)
MARKET_CLOSE_TIME = time(15, 30)


def compute_active_stop(
    entry_price: float,
    peak_price: float,
    initial_stop_loss_pct: float,
    breakeven_trigger_pct: float,
    trailing_stop_pct: float,
) -> tuple[float, bool]:
    """Return (active_stop_price, is_trailing_active).

    Before peak reaches +breakeven_trigger_pct above entry, stop stays at
    hard stop-loss: entry_price * (1 - initial_stop_loss_pct / 100).
    Once triggered, stop moves up to max(entry_price, peak_price * (1 - trailing_stop_pct / 100)).
    """
    hard_stop = entry_price * (1.0 - initial_stop_loss_pct / 100.0)
    peak_gain_pct = ((peak_price - entry_price) / entry_price) * 100.0
    if peak_gain_pct >= breakeven_trigger_pct:
        trailing_stop = peak_price * (1.0 - trailing_stop_pct / 100.0)
        return max(entry_price, trailing_stop), True
    return hard_stop, False


def compute_pnl(
    entry_price: float,
    exit_price: float,
    qty: int,
    friction_roundtrip_pct: float,
) -> tuple[float, float, float]:
    """Return (gross_pnl_pct, net_pnl_pct, net_pnl_inr)."""
    gross_pnl_pct = ((exit_price - entry_price) / entry_price) * 100.0
    net_pnl_pct = gross_pnl_pct - friction_roundtrip_pct
    net_pnl_inr = (qty * entry_price) * (net_pnl_pct / 100.0)
    return gross_pnl_pct, net_pnl_pct, net_pnl_inr


def _to_ist(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _exit_quote_price(quote: Quote) -> float:
    return quote.bid if quote.bid is not None else quote.ltp


def _entry_quote_price(quote: Quote) -> float:
    return quote.ask if quote.ask is not None else quote.ltp


class PaperEngine:
    """Manages delayed paper fills, trailing stop monitoring, and post-filing drift snapshots."""

    def __init__(
        self,
        settings: Settings,
        price_provider: PriceProvider,
        storage: Storage,
        notifier: Notifier,
        monitor_interval_seconds: int = 15,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.price_provider = price_provider
        self.storage = storage
        self.notifier = notifier
        self.monitor_interval_seconds = monitor_interval_seconds
        self._sleep = sleep_fn
        self._now = now_fn or (lambda: datetime.now(IST))
        self._background_tasks: set[asyncio.Task[None]] = set()

    def _track_task(self, coro: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def shutdown(self) -> None:
        """Cancel any running background monitor/snapshot tasks cleanly."""
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)

    async def execute_paper_trade(
        self,
        filing: RawFiling,
        mode: str = "live",
    ) -> PaperTrade | None:
        """Simulate a delayed paper entry and spawn stop-loss & drift monitor tasks."""
        if mode != "live":
            logger.debug("Skipping live paper trade execution in mode=%s", mode)
            return None

        if self.settings.execution_delay_seconds > 0:
            logger.info(
                "Simulating %ds execution delay for %s (%s)",
                self.settings.execution_delay_seconds,
                filing.company_name,
                filing.scrip_code,
            )
            await self._sleep(self.settings.execution_delay_seconds)

        entry_quote = await self.price_provider.get_quote(filing.scrip_code)
        if entry_quote is None or entry_quote.ltp <= 0:
            logger.warning(
                "Could not fetch post-delay quote for %s; skipping paper trade.",
                filing.scrip_code,
            )
            return None

        entry_price = _entry_quote_price(entry_quote)
        realized_pnl_inr, deployed_open_inr, open_count = self.storage.get_wallet_state(
            mode=mode
        )
        max_open_trades = max(1, int(round(1.0 / self.settings.max_allocation_pct)))
        if open_count >= max_open_trades:
            logger.info(
                "Skipping %s: already at max %d open trades (deployed=₹%.2f).",
                filing.scrip_code,
                max_open_trades,
                deployed_open_inr,
            )
            return None

        account_equity = self.settings.paper_capital_inr + realized_pnl_inr
        available_cash = max(0.0, account_equity - deployed_open_inr)
        target_size = min(available_cash, account_equity * self.settings.max_allocation_pct)
        qty = int(target_size // entry_price)
        if qty < 1:
            logger.warning(
                "Insufficient virtual wallet cash (avail=₹%.2f, target=₹%.2f, entry=₹%.2f) for %s; skipping.",
                available_cash,
                target_size,
                entry_price,
                filing.scrip_code,
            )
            return None

        entry_time = _to_ist(self._now())
        trade = PaperTrade(
            trade_id=uuid.uuid4().hex[:12],
            news_id=filing.news_id,
            scrip_code=filing.scrip_code,
            mode="live",
            entry_time=entry_time,
            entry_price=entry_price,
            qty=qty,
            friction_pct=self.settings.friction_roundtrip_pct,
            status="OPEN",
        )
        self.storage.save_paper_trade(trade)
        logger.info(
            "OPENED paper trade %s | %s qty=%d @ ₹%.2f (synthetic=%s)",
            trade.trade_id,
            trade.scrip_code,
            trade.qty,
            trade.entry_price,
            entry_quote.is_synthetic_spread,
        )

        # Spawn stop-loss monitor and post-filing drift snapshot scheduler
        self._track_task(self.monitor_trade(trade, company_name=filing.company_name))
        self._track_task(self.record_drift_snapshots(trade))
        return trade

    async def monitor_trade(
        self,
        trade: PaperTrade,
        company_name: str = "",
    ) -> PaperTrade:
        """Poll quotes and manage hard stop, breakeven/trailing stop, and 15:15 IST exit."""
        peak_price = trade.entry_price

        while trade.status == "OPEN":
            await self._sleep(self.monitor_interval_seconds)
            now_ist = _to_ist(self._now())

            quote = await self.price_provider.get_quote(trade.scrip_code)
            if quote is None:
                if now_ist.time() >= EOD_SQUAREOFF_TIME:
                    trade.exit_time = now_ist
                    trade.exit_price = trade.entry_price
                    trade.exit_reason = "EOD_SQUAREOFF_NO_QUOTE"
                    trade.gross_pnl_pct, trade.net_pnl_pct, trade.net_pnl_inr = (
                        compute_pnl(
                            trade.entry_price,
                            trade.exit_price,
                            trade.qty,
                            trade.friction_pct,
                        )
                    )
                    trade.status = "CLOSED"
                    self.storage.save_paper_trade(trade)
                    await self.notifier.notify_trade_closed(trade, company_name)
                continue

            current_bid = _exit_quote_price(quote)
            peak_price = max(peak_price, quote.ltp, current_bid)

            active_stop, is_trailing = compute_active_stop(
                entry_price=trade.entry_price,
                peak_price=peak_price,
                initial_stop_loss_pct=self.settings.initial_stop_loss_pct,
                breakeven_trigger_pct=self.settings.breakeven_trigger_pct,
                trailing_stop_pct=self.settings.trailing_stop_pct,
            )

            exit_reason: str | None = None
            if now_ist.time() >= EOD_SQUAREOFF_TIME:
                exit_reason = "EOD_SQUAREOFF"
            elif current_bid <= active_stop:
                exit_reason = "TRAILING_STOP" if is_trailing else "HARD_SL"

            if exit_reason is not None:
                trade.exit_time = now_ist
                trade.exit_price = current_bid
                trade.exit_reason = exit_reason
                trade.gross_pnl_pct, trade.net_pnl_pct, trade.net_pnl_inr = compute_pnl(
                    entry_price=trade.entry_price,
                    exit_price=current_bid,
                    qty=trade.qty,
                    friction_roundtrip_pct=trade.friction_pct,
                )
                trade.status = "CLOSED"
                self.storage.save_paper_trade(trade)
                logger.info(
                    "CLOSED paper trade %s | %s reason=%s gross=%.2f%% net=%.2f%% (₹%.2f)",
                    trade.trade_id,
                    trade.scrip_code,
                    exit_reason,
                    trade.gross_pnl_pct,
                    trade.net_pnl_pct,
                    trade.net_pnl_inr,
                )
                await self.notifier.notify_trade_closed(trade, company_name)

        return trade

    async def record_drift_snapshots(self, trade: PaperTrade) -> None:
        """Capture T+15m, T+1h, T+2h, and 15:15 IST snapshots (skipping after 15:30 IST)."""
        base_ist = _to_ist(trade.entry_time)
        eod_dt = base_ist.replace(
            hour=EOD_SQUAREOFF_TIME.hour,
            minute=EOD_SQUAREOFF_TIME.minute,
            second=0,
            microsecond=0,
        )
        close_dt = base_ist.replace(
            hour=MARKET_CLOSE_TIME.hour,
            minute=MARKET_CLOSE_TIME.minute,
            second=0,
            microsecond=0,
        )

        targets = [
            ("T+15m", base_ist + timedelta(minutes=15)),
            ("T+1h", base_ist + timedelta(hours=1)),
            ("T+2h", base_ist + timedelta(hours=2)),
            ("15:15 IST", eod_dt),
        ]

        # Sort chronologically and skip anything past 15:30 IST
        valid_targets = sorted(
            [(label, ts) for label, ts in targets if ts <= close_dt],
            key=lambda item: item[1],
        )

        for label, target_ts in valid_targets:
            now_ist = _to_ist(self._now())
            wait_sec = (target_ts - now_ist).total_seconds()
            if wait_sec > 0:
                await self._sleep(wait_sec)

            captured_at = _to_ist(self._now())
            if captured_at > close_dt:
                continue

            quote = await self.price_provider.get_quote(trade.scrip_code)
            if quote is None:
                continue

            change_pct = (
                (quote.ltp - trade.entry_price) / trade.entry_price
            ) * 100.0
            snapshot = PriceSnapshot(
                news_id=trade.news_id,
                scrip_code=trade.scrip_code,
                horizon_label=label,
                captured_at=captured_at,
                ltp=quote.ltp,
                change_from_entry_pct=change_pct,
            )
            self.storage.save_price_snapshot(snapshot)
            logger.debug(
                "Saved snapshot %s for %s: ltp=%.2f (%+.2f%%)",
                label,
                trade.scrip_code,
                quote.ltp,
                change_pct,
            )
