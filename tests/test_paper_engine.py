"""Unit tests for PaperEngine friction, hard SL, breakeven, and trailing stop math."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.config import Settings
from src.models import PaperTrade, Quote, RawFiling
from src.notifier import Notifier
from src.paper_engine import PaperEngine, compute_active_stop, compute_pnl
from src.price_provider import PriceProvider
from src.storage import SQLiteStorage

IST = ZoneInfo("Asia/Kolkata")


class SequencePriceProvider(PriceProvider):
    """Returns a scripted sequence of Quote bids/LTPs for deterministic testing."""

    def __init__(self, quotes: list[Quote]) -> None:
        self._quotes = list(quotes)
        self._idx = 0

    async def get_quote(self, scrip_code: str) -> Quote | None:
        if self._idx >= len(self._quotes):
            return self._quotes[-1] if self._quotes else None
        q = self._quotes[self._idx]
        self._idx += 1
        return q


def _q(ltp: float, bid: float | None = None, ask: float | None = None) -> Quote:
    return Quote(
        scrip_code="532714",
        ltp=ltp,
        bid=bid if bid is not None else ltp,
        ask=ask if ask is not None else ltp,
        timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=IST),
        is_synthetic_spread=True,
    )


async def _noop_sleep(_seconds: float) -> None:
    return None


def test_friction_deduction_math() -> None:
    gross, net, net_inr = compute_pnl(
        entry_price=100.0,
        exit_price=102.0,
        qty=100,
        friction_roundtrip_pct=0.30,
    )
    assert gross == pytest.approx(2.0)
    assert net == pytest.approx(1.70)
    # 100 * 100 = 10000 INR * 1.70% = 170 INR
    assert net_inr == pytest.approx(170.0)


def test_hard_stop_before_breakeven_trigger() -> None:
    stop, trailing = compute_active_stop(
        entry_price=100.0,
        peak_price=100.8,  # +0.8% < +1.0% trigger
        initial_stop_loss_pct=2.0,
        breakeven_trigger_pct=1.0,
        trailing_stop_pct=0.6,
    )
    assert trailing is False
    assert stop == pytest.approx(98.0)


def test_breakeven_activates_at_one_percent() -> None:
    # At peak 101.0 (+1.0%), 101 * (1 - 0.006) = 100.394 > 100.0
    stop, trailing = compute_active_stop(
        entry_price=100.0,
        peak_price=101.0,
        initial_stop_loss_pct=2.0,
        breakeven_trigger_pct=1.0,
        trailing_stop_pct=0.6,
    )
    assert trailing is True
    assert stop == pytest.approx(100.394)


def test_trailing_stop_tracks_peak() -> None:
    # Peak 105.0 -> trailing stop = 105 * (1 - 0.006) = 104.37
    stop, trailing = compute_active_stop(
        entry_price=100.0,
        peak_price=105.0,
        initial_stop_loss_pct=2.0,
        breakeven_trigger_pct=1.0,
        trailing_stop_pct=0.6,
    )
    assert trailing is True
    assert stop == pytest.approx(104.37)


async def test_monitor_trade_triggers_hard_stop_loss(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        telegram_bot_token="",
        telegram_chat_id="",
        friction_roundtrip_pct=0.30,
        initial_stop_loss_pct=2.0,
        breakeven_trigger_pct=1.0,
        trailing_stop_pct=0.6,
    )
    storage = SQLiteStorage(settings.db_path)
    notifier = Notifier(settings)
    assert notifier.settings.telegram_enabled is False
    provider = SequencePriceProvider([_q(99.5), _q(97.9)])

    filing = RawFiling(
        news_id="N1",
        scrip_code="532714",
        company_name="KEC International Ltd",
        headline="Bagged order",
        disseminated_at=datetime(2026, 12, 24, 10, 0, tzinfo=IST),
    )
    storage.save_filing(filing, mode="live")

    trade = PaperTrade(
        trade_id="T1",
        news_id="N1",
        scrip_code="532714",
        mode="live",
        entry_time=datetime(2026, 12, 24, 10, 0, tzinfo=IST),
        entry_price=100.0,
        qty=100,
        friction_pct=0.30,
        status="OPEN",
    )
    storage.save_paper_trade(trade)

    engine = PaperEngine(
        settings=settings,
        price_provider=provider,
        storage=storage,
        notifier=notifier,
        sleep_fn=_noop_sleep,
        now_fn=lambda: datetime(2026, 12, 24, 10, 5, tzinfo=IST),
    )
    try:
        closed = await engine.monitor_trade(trade, company_name="KEC")
        assert closed.status == "CLOSED"
        assert closed.exit_reason == "HARD_SL"
        assert closed.exit_price == pytest.approx(97.9)
        assert closed.gross_pnl_pct == pytest.approx(-2.1)
        assert closed.net_pnl_pct == pytest.approx(-2.4)
    finally:
        await notifier.aclose()
        storage.close()


async def test_monitor_trade_triggers_trailing_stop(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        telegram_bot_token="",
        telegram_chat_id="",
        friction_roundtrip_pct=0.30,
        initial_stop_loss_pct=2.0,
        breakeven_trigger_pct=1.0,
        trailing_stop_pct=0.6,
    )
    storage = SQLiteStorage(settings.db_path)
    notifier = Notifier(settings)
    assert notifier.settings.telegram_enabled is False
    # Rises to 105.0 (trailing stop = 104.37), then drops to 104.2
    provider = SequencePriceProvider([_q(102.0), _q(105.0), _q(104.2)])

    filing = RawFiling(
        news_id="N2",
        scrip_code="532714",
        company_name="KEC International Ltd",
        headline="Bagged order",
        disseminated_at=datetime(2026, 12, 24, 10, 0, tzinfo=IST),
    )
    storage.save_filing(filing, mode="live")

    trade = PaperTrade(
        trade_id="T2",
        news_id="N2",
        scrip_code="532714",
        mode="live",
        entry_time=datetime(2026, 12, 24, 10, 0, tzinfo=IST),
        entry_price=100.0,
        qty=100,
        friction_pct=0.30,
        status="OPEN",
    )
    storage.save_paper_trade(trade)

    engine = PaperEngine(
        settings=settings,
        price_provider=provider,
        storage=storage,
        notifier=notifier,
        sleep_fn=_noop_sleep,
        now_fn=lambda: datetime(2026, 12, 24, 10, 10, tzinfo=IST),
    )
    try:
        closed = await engine.monitor_trade(trade, company_name="KEC")
        assert closed.status == "CLOSED"
        assert closed.exit_reason == "TRAILING_STOP"
        assert closed.exit_price == pytest.approx(104.2)
        assert closed.gross_pnl_pct == pytest.approx(4.2)
        assert closed.net_pnl_pct == pytest.approx(3.9)
    finally:
        await notifier.aclose()
        storage.close()


async def test_virtual_wallet_allows_two_open_and_blocks_third_until_freed(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        telegram_bot_token="",
        telegram_chat_id="",
        execution_delay_seconds=0,
        paper_capital_inr=25000.0,
        max_allocation_pct=0.50,
    )
    storage = SQLiteStorage(settings.db_path)
    notifier = Notifier(settings)
    provider = SequencePriceProvider(
        [_q(100.0, ask=100.0), _q(100.0, ask=100.0), _q(100.0, ask=100.0), _q(100.0, ask=100.0)]
    )

    filings = [
        RawFiling(
            news_id=f"W{i}",
            scrip_code=scrip,
            company_name=name,
            headline=f"Order {i}",
            disseminated_at=datetime(2026, 12, 24, 10, i, tzinfo=IST),
        )
        for i, (scrip, name) in enumerate(
            [("532714", "KEC"), ("500294", "NCC"), ("531120", "Patel"), ("541019", "HGInfra")],
            1,
        )
    ]
    for f in filings:
        storage.save_filing(f, mode="live")

    engine = PaperEngine(
        settings=settings,
        price_provider=provider,
        storage=storage,
        notifier=notifier,
        sleep_fn=_noop_sleep,
        now_fn=lambda: datetime(2026, 12, 24, 10, 10, tzinfo=IST),
    )
    try:
        # Trade 1 & Trade 2 each allocate 50% of ₹25,000 = ₹12,500 (qty=125 @ ₹100)
        t1 = await engine.execute_paper_trade(filings[0], mode="live")
        t2 = await engine.execute_paper_trade(filings[1], mode="live")
        assert t1 is not None and t1.qty == 125
        assert t2 is not None and t2.qty == 125

        realized, deployed, open_cnt = storage.get_wallet_state(mode="live")
        assert realized == pytest.approx(0.0)
        assert deployed == pytest.approx(25000.0)
        assert open_cnt == 2

        # Trade 3 MUST be blocked while 2 trades are open
        t3 = await engine.execute_paper_trade(filings[2], mode="live")
        assert t3 is None

        # Close Trade 1 with +₹500 net profit -> equity becomes ₹25,500, 1 open (₹12,500)
        t1.status = "CLOSED"
        t1.exit_price = 104.3
        t1.net_pnl_inr = 500.0
        storage.save_paper_trade(t1)

        # Trade 4 can now open cleanly (target = min(13000, 12750) = ₹12,750 -> qty=127)
        t4 = await engine.execute_paper_trade(filings[3], mode="live")
        assert t4 is not None and t4.qty == 127
    finally:
        await engine.shutdown()
        await notifier.aclose()
        storage.close()
