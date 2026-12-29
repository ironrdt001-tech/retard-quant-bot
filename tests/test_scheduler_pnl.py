"""Unit tests for scheduled Telegram heartbeats, 24H/7D/30D/Lifetime PnL, listener, and Railway volume auto-detect."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from dashboard.app import app
from src.config import Settings
from src.models import PaperTrade, RawFiling
from src.notifier import Notifier
from src.pnl_reporter import compute_pnl_from_trades, get_pnl_report_from_db
from src.scheduler import check_and_send_scheduled_notifications, get_due_slots
from src.storage import SQLiteStorage
from src.telegram_listener import handle_telegram_update

IST = ZoneInfo("Asia/Kolkata")


class CaptureNotifier(Notifier):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.sent: list[dict[str, Any]] = []

    async def send_message(
        self,
        text_html: str,
        title: str = "Alert",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        self.sent.append(
            {"title": title, "text": text_html, "reply_markup": reply_markup}
        )
        return True


def test_working_day_vs_non_working_day_slots_and_grace_window() -> None:
    # Tuesday 2026-12-29 is a normal working day
    for hh in (8, 9, 10, 11, 12, 13, 14, 15):
        due = get_due_slots(datetime(2026, 12, 29, hh, 0, tzinfo=IST))
        assert due == [(f"{hh:02d}:00", "alive")]

    assert get_due_slots(datetime(2026, 12, 29, 15, 30, tzinfo=IST)) == [
        ("15:30", "eod_pnl")
    ]
    # 10-min grace window: 08:02 fires 08:00; 10:40 does NOT spam missed slots
    assert get_due_slots(datetime(2026, 12, 29, 8, 2, tzinfo=IST)) == [
        ("08:00", "alive")
    ]
    assert get_due_slots(datetime(2026, 12, 29, 10, 40, tzinfo=IST)) == []

    # Weekend (Sunday 2026-12-27): ONLY 08:00 and 15:30 — strictly NO 09:00–15:00
    assert get_due_slots(datetime(2026, 12, 27, 8, 0, tzinfo=IST)) == [
        ("08:00", "alive")
    ]
    for hh in (9, 10, 11, 12, 13, 14, 15):
        assert get_due_slots(datetime(2026, 12, 27, hh, 0, tzinfo=IST)) == []
    assert get_due_slots(datetime(2026, 12, 27, 15, 30, tzinfo=IST)) == [
        ("15:30", "eod_pnl")
    ]

    # Holiday (2027-01-26 Republic Day): ONLY 08:00 and 15:30
    assert get_due_slots(datetime(2027, 1, 26, 8, 3, tzinfo=IST)) == [
        ("08:00", "alive")
    ]
    for hh in (9, 10, 11, 12, 13, 14, 15):
        assert get_due_slots(datetime(2027, 1, 26, hh, 5, tzinfo=IST)) == []
    assert get_due_slots(datetime(2027, 1, 26, 15, 34, tzinfo=IST)) == [
        ("15:30", "eod_pnl")
    ]


async def test_scheduler_dedups_notifications_across_restarts(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        telegram_bot_token="",
        telegram_chat_id="",
    )
    storage = SQLiteStorage(settings.db_path)
    notifier = CaptureNotifier(settings)
    t_0802 = datetime(2026, 12, 29, 8, 2, tzinfo=IST)
    t_1531 = datetime(2026, 12, 29, 15, 31, tzinfo=IST)

    try:
        sent1 = await check_and_send_scheduled_notifications(
            t_0802, settings, storage, notifier, nifty_fn=lambda: 0.45
        )
        assert sent1 == ["2026-12-29:08:00:alive"]
        # Simulate restart by opening a fresh Storage instance on same DB
        storage2 = SQLiteStorage(settings.db_path)
        try:
            sent_dup = await check_and_send_scheduled_notifications(
                t_0802, settings, storage2, notifier, nifty_fn=lambda: 0.45
            )
            assert sent_dup == []
            assert len(notifier.sent) == 1

            # 15:30 EOD summary must include inline Lifetime PnL button
            sent_eod = await check_and_send_scheduled_notifications(
                t_1531, settings, storage2, notifier
            )
            assert sent_eod == ["2026-12-29:15:30:eod_pnl"]
            markup = notifier.sent[-1]["reply_markup"]
            assert markup is not None
            assert markup["inline_keyboard"][0][0]["callback_data"] == "pnl_lifetime"
        finally:
            storage2.close()
    finally:
        await notifier.aclose()
        storage.close()


def test_pnl_windows_exclude_replay_and_compute_lifetime_metrics(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 29, 15, 30, tzinfo=IST)
    db_path = tmp_path / "trades.db"
    storage = SQLiteStorage(db_path)
    try:
        for idx, (scrip, name) in enumerate(
            [("532714", "KEC"), ("500294", "NCC"), ("531120", "Patel"), ("541019", "HGInfra"), ("543273", "KMEW")],
            1,
        ):
            storage.save_filing(
                RawFiling(
                    news_id=f"N{idx}",
                    scrip_code=scrip,
                    company_name=name,
                    headline="Order",
                    disseminated_at=now - timedelta(days=idx),
                ),
                mode="live" if idx < 5 else "replay",
            )

        # Live closed trades:
        # 1) 40d ago: +₹1,000 (+8%)  -> lifetime only
        # 2) 10d ago: -₹500 (-4%)    -> 30d + lifetime
        # 3) 3d ago:  +₹750 (+6%)    -> 7d + 30d + lifetime
        # 4) 5h ago:  -₹250 (-2%)    -> 24h + 7d + 30d + lifetime
        trades = [
            PaperTrade(
                trade_id="L1", news_id="N1", scrip_code="532714", mode="live",
                entry_time=now - timedelta(days=40, hours=2), entry_price=100.0, qty=125,
                exit_time=now - timedelta(days=40), exit_price=108.3, exit_reason="TRAILING_STOP",
                gross_pnl_pct=8.3, friction_pct=0.3, net_pnl_pct=8.0, net_pnl_inr=1000.0, status="CLOSED",
            ),
            PaperTrade(
                trade_id="L2", news_id="N2", scrip_code="500294", mode="live",
                entry_time=now - timedelta(days=10, hours=2), entry_price=100.0, qty=125,
                exit_time=now - timedelta(days=10), exit_price=96.3, exit_reason="HARD_SL",
                gross_pnl_pct=-3.7, friction_pct=0.3, net_pnl_pct=-4.0, net_pnl_inr=-500.0, status="CLOSED",
            ),
            PaperTrade(
                trade_id="L3", news_id="N3", scrip_code="531120", mode="live",
                entry_time=now - timedelta(days=3, hours=2), entry_price=100.0, qty=125,
                exit_time=now - timedelta(days=3), exit_price=106.3, exit_reason="TRAILING_STOP",
                gross_pnl_pct=6.3, friction_pct=0.3, net_pnl_pct=6.0, net_pnl_inr=750.0, status="CLOSED",
            ),
            PaperTrade(
                trade_id="L4", news_id="N4", scrip_code="541019", mode="live",
                entry_time=now - timedelta(hours=6), entry_price=100.0, qty=125,
                exit_time=now - timedelta(hours=5), exit_price=98.3, exit_reason="HARD_SL",
                gross_pnl_pct=-1.7, friction_pct=0.3, net_pnl_pct=-2.0, net_pnl_inr=-250.0, status="CLOSED",
            ),
            # REPLAY trade MUST be ignored!
            PaperTrade(
                trade_id="R1", news_id="N5", scrip_code="543273", mode="replay",
                entry_time=now - timedelta(hours=3), entry_price=100.0, qty=125,
                exit_time=now - timedelta(hours=2), exit_price=150.0, exit_reason="EOD_SQUAREOFF",
                gross_pnl_pct=50.0, friction_pct=0.3, net_pnl_pct=49.7, net_pnl_inr=99999.0, status="CLOSED",
            ),
        ]
        for t in trades:
            storage.save_paper_trade(t)

        report = get_pnl_report_from_db(db_path, base_capital_inr=25000.0, now=now)
        assert report["24h"]["net_pnl_inr"] == pytest.approx(-250.0)
        assert report["24h"]["trades"] == 1
        assert report["7d"]["net_pnl_inr"] == pytest.approx(500.0)
        assert report["7d"]["trades"] == 2
        assert report["30d"]["net_pnl_inr"] == pytest.approx(0.0)
        assert report["30d"]["trades"] == 3
        assert report["lifetime"]["net_pnl_inr"] == pytest.approx(1000.0)
        assert report["lifetime"]["trades"] == 4
        assert report["lifetime"]["win_rate_pct"] == pytest.approx(50.0)
        assert report["lifetime"]["avg_winner_pct"] == pytest.approx(7.0)
        assert report["lifetime"]["avg_loser_pct"] == pytest.approx(-3.0)
        assert report["lifetime"]["best_trade"]["company_name"] == "KEC"
        assert report["lifetime"]["worst_trade"]["company_name"] == "NCC"
        # Peak after L1 = 26000, drop to 25500 after L2 => 500/26000 = 1.92%
        assert report["lifetime"]["max_drawdown_pct"] == pytest.approx(1.92)
        assert report["equity_inr"] == pytest.approx(26000.0)
    finally:
        storage.close()


async def test_telegram_listener_handles_callbacks_commands_and_rejects_strangers(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        telegram_bot_token="fake-token",
        telegram_chat_id="988175612",
    )
    storage = SQLiteStorage(settings.db_path)
    notifier = CaptureNotifier(settings)
    answered: list[str] = []

    async def fake_answer(cb_id: str) -> None:
        answered.append(cb_id)

    try:
        # 1. Unauthorized chat_id MUST be ignored
        unauth_ok = await handle_telegram_update(
            {"message": {"chat": {"id": 111111}, "text": "/lifetime"}},
            settings, storage, notifier, answer_cb_fn=fake_answer,
        )
        assert unauth_ok is False
        assert notifier.sent == []

        # 2. Inline callback_query pnl_lifetime answers query & sends Lifetime PnL
        cb_ok = await handle_telegram_update(
            {
                "callback_query": {
                    "id": "cb-123",
                    "data": "pnl_lifetime",
                    "message": {"chat": {"id": 988175612}},
                }
            },
            settings, storage, notifier, answer_cb_fn=fake_answer,
        )
        assert cb_ok is True
        assert answered == ["cb-123"]
        assert "LIFETIME PnL" in notifier.sent[-1]["text"]

        # 3. /lifetime command
        cmd_life = await handle_telegram_update(
            {"message": {"chat": {"id": 988175612}, "text": "/lifetime"}},
            settings, storage, notifier,
        )
        assert cmd_life is True
        assert "LIFETIME PnL" in notifier.sent[-1]["text"]

        # 4. /pnl command sends summary with inline Lifetime button
        cmd_pnl = await handle_telegram_update(
            {"message": {"chat": {"id": 988175612}, "text": "/pnl"}},
            settings, storage, notifier,
        )
        assert cmd_pnl is True
        assert notifier.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "pnl_lifetime"

        # 5. /status command
        cmd_status = await handle_telegram_update(
            {"message": {"chat": {"id": 988175612}, "text": "/status"}},
            settings, storage, notifier, nifty_fn=lambda: 0.25,
            now_fn=lambda: datetime(2026, 12, 29, 10, 15, tzinfo=IST),
        )
        assert cmd_status is True
        assert "ALIVE" in notifier.sent[-1]["text"]
    finally:
        await notifier.aclose()
        storage.close()


def test_railway_volume_mount_auto_detection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mount_dir = tmp_path / "railway_vol"
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(mount_dir))
    s = Settings(_env_file=None)
    assert s.db_path == mount_dir / "trades.db"
    assert mount_dir.exists()

    # Explicit DB_PATH overrides RAILWAY_VOLUME_MOUNT_PATH
    explicit = tmp_path / "custom" / "override.db"
    monkeypatch.setenv("DB_PATH", str(explicit))
    s2 = Settings(_env_file=None)
    assert s2.db_path == explicit


async def test_dashboard_api_pnl_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DASHBOARD_DB_PATH", str(tmp_path / "missing.db"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/pnl")
        assert r.status_code == 200
        body = r.json()
        for key in ("24h", "7d", "30d", "lifetime", "equity_inr", "available_cash_inr"):
            assert key in body


async def test_telegram_listener_stops_cleanly_on_401_and_encodes_allowed_updates(
    tmp_path: Path,
) -> None:
    import asyncio
    from src.telegram_listener import run_telegram_listener

    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(401, json={"ok": False, "error_code": 401})

    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        telegram_bot_token="bad-token-truncated",
        telegram_chat_id="988175612",
    )
    storage = SQLiteStorage(settings.db_path)
    notifier = CaptureNotifier(settings)
    stop_event = asyncio.Event()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await asyncio.wait_for(
                run_telegram_listener(
                    settings, storage, notifier, stop_event, http_client=client
                ),
                timeout=3.0,
            )
        assert len(seen_params) == 1
        assert seen_params[0]["allowed_updates"] == '["message", "callback_query"]'
    finally:
        await notifier.aclose()
        storage.close()
