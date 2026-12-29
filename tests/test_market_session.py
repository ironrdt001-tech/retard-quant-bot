"""Unit tests for market_session holiday/weekend gating, closed-hours guard, and RSS news fetcher."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from src.config import Settings
from src.main import run_live
from src.market_session import (
    MARKET_HOLIDAYS,
    is_market_day,
    is_within_trading_window,
    verify_market_open_live,
)
from src.news_fetcher import (
    fetch_market_news,
    has_unscheduled_closure_notice,
    tag_headline,
)

IST = ZoneInfo("Asia/Kolkata")


def test_holiday_and_weekend_gating() -> None:
    # All hardcoded 2027 holidays must be rejected
    expected_2027 = (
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
    )
    for iso in expected_2027:
        assert iso in MARKET_HOLIDAYS
        assert is_market_day(date.fromisoformat(iso)) is False

    # Saturday & Sunday rejected
    assert is_market_day(date(2026, 12, 26)) is False
    assert is_market_day(date(2026, 12, 27)) is False

    # Normal weekday accepted
    assert is_market_day(date(2026, 12, 29)) is True
    assert is_within_trading_window(datetime(2026, 12, 29, 9, 14, tzinfo=IST)) is False
    assert is_within_trading_window(datetime(2026, 12, 29, 9, 15, tzinfo=IST)) is True
    assert is_within_trading_window(datetime(2026, 12, 29, 15, 35, tzinfo=IST)) is True
    assert is_within_trading_window(datetime(2026, 12, 29, 15, 36, tzinfo=IST)) is False


async def test_verify_market_open_rss_closure_and_probe_modes() -> None:
    now_open = datetime(2026, 12, 29, 9, 20, tzinfo=IST)

    # 1. Weekend / holiday makes ZERO news or probe calls
    called = False

    async def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("Should not make outbound calls on holiday")

    ok, reason = await verify_market_open_live(
        now=datetime(2027, 1, 26, 10, 0, tzinfo=IST),
        news_fetcher=fail_if_called,
        probe_fn=fail_if_called,
    )
    assert ok is False and reason == "WEEKEND_OR_HOLIDAY"
    assert called is False

    # 2. Unscheduled closure notice in RSS blocks market open
    async def closure_news(**_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "title": "NSE and BSE closed today due to unscheduled holiday",
                "tags": ["MARKET_HOLIDAY"],
            }
        ]

    ok, reason = await verify_market_open_live(
        now=now_open,
        news_fetcher=closure_news,
        probe_fn=fail_if_called,
        force=True,
    )
    assert ok is False and reason.startswith("UNSCHEDULED_CLOSURE_RSS:")

    # 3. Probe explicitly reports Closed -> fail-closed
    async def empty_news(**_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def closed_probe(_today: date) -> bool | None:
        return False

    ok, reason = await verify_market_open_live(
        now=now_open,
        news_fetcher=empty_news,
        probe_fn=closed_probe,
        force=True,
    )
    assert ok is False and reason == "EXCHANGE_REPORTED_CLOSED"

    # 4. Probe times out / returns None -> fail-open on calendar trading day
    async def none_probe(_today: date) -> bool | None:
        return None

    ok, reason = await verify_market_open_live(
        now=now_open,
        news_fetcher=empty_news,
        probe_fn=none_probe,
        force=True,
    )
    assert ok is True and reason == "CALENDAR_OPEN_PROBE_FAILOPEN"


async def test_run_live_never_polls_when_market_closed(tmp_path: Path) -> None:
    poll_calls = 0

    class SpyPoller:
        async def fetch_live_batch(self, **_kwargs: Any) -> tuple[list[Any], int]:
            nonlocal poll_calls
            poll_calls += 1
            return [], 0

    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        telegram_bot_token="",
        telegram_chat_id="",
        gemini_api_key="",
        cloud_mode=True,
    )
    stop_event = asyncio.Event()
    closed_dt = datetime(2026, 12, 29, 16, 0, tzinfo=IST)

    task = asyncio.create_task(
        run_live(
            settings=settings,
            stop_event=stop_event,
            install_signals=False,
            now_fn=lambda: closed_dt,
            poller=SpyPoller(),  # type: ignore[arg-type]
        )
    )
    await asyncio.sleep(0.05)
    stop_event.set()
    await asyncio.wait_for(task, timeout=2.0)

    assert poll_calls == 0


def test_rss_tagging_and_closure_detection() -> None:
    assert "MARKET_HOLIDAY" in tag_headline("BSE closed today on account of holiday")
    assert "RBI/MACRO" in tag_headline("RBI keeps repo rate unchanged in MPC meet")
    assert "ORDER_WIN" in tag_headline("KEC bags order worth Rs 500 Cr")
    assert "GEOPOLITICAL" in tag_headline("Crude oil spikes amid Middle East conflict")

    items = [
        {
            "title": "Stock markets closed today (29 Dec) due to unscheduled holiday",
            "tags": tag_headline("Stock markets closed today (29 Dec) due to unscheduled holiday"),
        }
    ]
    assert has_unscheduled_closure_notice(items, date(2026, 12, 29)) is not None
    assert has_unscheduled_closure_notice(items, date(2026, 12, 30)) is not None  # contains "today"


async def test_fetch_market_news_skips_http_outside_hours() -> None:
    http_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, text="<rss><channel></channel></rss>")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        # Outside window -> zero HTTP calls
        out = await fetch_market_news(
            now=datetime(2026, 12, 29, 18, 0, tzinfo=IST),
            http_client=client,
        )
        assert out == []
        assert http_calls == 0

        # Inside window -> fetches RSS XML and caches
        rss_xml = """
        <rss><channel>
          <item>
            <title>RBI holds repo rate steady</title>
            <link>https://example.com/rbi</link>
            <pubDate>Tue, 29 Dec 2026 04:00:00 GMT</pubDate>
          </item>
        </channel></rss>
        """

        def handler_ok(_request: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            return httpx.Response(200, text=rss_xml)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_ok)) as client2:
            items = await fetch_market_news(
                now=datetime(2026, 12, 29, 10, 0, tzinfo=IST),
                http_client=client2,
            )
            assert len(items) == 1
            assert items[0]["tags"] == ["RBI/MACRO"]
            calls_after_first = http_calls
            assert calls_after_first >= 1

            # Second call inside 15-min TTL uses cache (no extra HTTP)
            items2 = await fetch_market_news(
                now=datetime(2026, 12, 29, 10, 5, tzinfo=IST),
                http_client=client2,
            )
            assert len(items2) == 1
            assert http_calls == calls_after_first
