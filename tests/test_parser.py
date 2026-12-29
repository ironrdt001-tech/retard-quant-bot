"""Unit tests for CatalystParser routing text PDFs vs. scanned PDFs."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fitz
from google.genai import types

from src.config import Settings
from src.models import ParsedCatalyst, RawFiling
from src.parser import CatalystParser


class FakeModels:
    def __init__(self, result: ParsedCatalyst) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(parsed=self.result, text=self.result.model_dump_json())


class FakeGenAIClient:
    def __init__(self, result: ParsedCatalyst) -> None:
        self.models = FakeModels(result)


def _make_pdf_bytes(text: str | None) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    if text:
        page.insert_textbox(fitz.Rect(50, 50, 550, 750), text)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _sample_filing() -> RawFiling:
    return RawFiling(
        news_id="TEST-001",
        scrip_code="532714",
        company_name="KEC International Ltd",
        headline="Award of Orders of Rs. 1,250 Crores",
        category="Company Update",
        subcategory="Award of Order / Receipt of Order",
        disseminated_at=datetime.now(timezone.utc),
    )


def _sample_parsed() -> ParsedCatalyst:
    return ParsedCatalyst(
        catalyst_type="ORDER_WIN",
        is_binding=True,
        order_value_cr=1250.0,
        execution_timeline_months=24,
        client_name="PGCIL",
        is_related_party=False,
        confidence=0.98,
        one_line_summary="KEC won ₹1,250 Cr transmission order from PGCIL.",
    )


async def test_parser_routes_digital_text_pdf_as_string(tmp_path: Path) -> None:
    fake_client = FakeGenAIClient(_sample_parsed())
    settings = Settings(download_dir=tmp_path)
    parser = CatalystParser(settings=settings, genai_client=fake_client)

    long_text = (
        "KEC International Limited has secured new binding orders of Rs. 1,250 Crores "
        "across its Transmission & Distribution business in India and overseas. "
        "The execution timeline is 24 months from the date of Letter of Award. "
        "The client is not a related party and promoter group has no interest. "
    ) * 2
    assert len(long_text) >= 250

    try:
        result = await parser.parse_pdf_bytes(_sample_filing(), _make_pdf_bytes(long_text))
        assert result.order_value_cr == 1250.0
        assert len(fake_client.models.calls) == 1
        contents = fake_client.models.calls[0]["contents"]
        assert isinstance(contents, str)
        assert "Filing text:" in contents
    finally:
        await parser.aclose()


async def test_parser_routes_scanned_pdf_as_multimodal_part(tmp_path: Path) -> None:
    fake_client = FakeGenAIClient(_sample_parsed())
    settings = Settings(download_dir=tmp_path)
    parser = CatalystParser(settings=settings, genai_client=fake_client)

    # Blank / image-only PDF yields < 250 chars of extracted text
    pdf_bytes = _make_pdf_bytes(None)
    try:
        result = await parser.parse_pdf_bytes(_sample_filing(), pdf_bytes)
        assert result.catalyst_type == "ORDER_WIN"
        assert len(fake_client.models.calls) == 1
        contents = fake_client.models.calls[0]["contents"]
        assert isinstance(contents, list)
        assert len(contents) == 2
        assert isinstance(contents[1], types.Part)
    finally:
        await parser.aclose()


async def test_parser_truncates_text_to_5000_chars_and_caps_output_tokens(
    tmp_path: Path,
) -> None:
    fake_client = FakeGenAIClient(_sample_parsed())
    settings = Settings(_env_file=None, download_dir=tmp_path)
    parser = CatalystParser(settings=settings, genai_client=fake_client)

    doc = fitz.open()
    for page_idx in range(4):
        page = doc.new_page()
        chunk = (
            f"Page {page_idx} binding order contract award value INR 500 crore "
            "from government authority with execution timeline 18 months.\n"
        ) * 20
        rc = page.insert_textbox(fitz.Rect(40, 40, 560, 780), chunk, fontsize=9)
        assert rc >= 0
    pdf_bytes = doc.tobytes()
    doc.close()

    try:
        await parser.parse_pdf_bytes(_sample_filing(), pdf_bytes)
        call = fake_client.models.calls[0]
        contents = call["contents"]
        assert isinstance(contents, str)
        sent_body = contents.split("Filing text:\n", 1)[1]
        assert len(sent_body) == 5000
        assert call["config"].max_output_tokens == 512
    finally:
        await parser.aclose()


async def test_parser_rate_limit_429_waits_15s_and_retries_once(tmp_path: Path) -> None:
    import pytest

    class RateLimitModels:
        def __init__(self) -> None:
            self.attempts = 0

        def generate_content(self, **_kwargs: Any) -> Any:
            self.attempts += 1
            raise RuntimeError("HTTP 429 RESOURCE_EXHAUSTED")

    class RateLimitClient:
        def __init__(self) -> None:
            self.models = RateLimitModels()

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    fake_client = RateLimitClient()
    settings = Settings(_env_file=None, download_dir=tmp_path)
    parser = CatalystParser(
        settings=settings,
        genai_client=fake_client,
        sleep_fn=fake_sleep,
        rate_limit_backoff_seconds=15.0,
    )
    try:
        with pytest.raises(RuntimeError, match="429"):
            await parser.parse_pdf_bytes(_sample_filing(), _make_pdf_bytes(None))
        # Exactly 1 retry (2 total attempts) and a single 15s sleep
        assert fake_client.models.attempts == 2
        assert sleeps == [15.0]
    finally:
        await parser.aclose()


async def test_process_filing_enforces_gemini_daily_cap_and_skips_already_parsed(
    tmp_path: Path,
) -> None:
    from src.gatekeeper import Gatekeeper
    from src.main import _process_filing
    from src.models import GateDecision
    from src.notifier import Notifier
    from src.paper_engine import PaperEngine
    from src.price_provider import PriceProvider
    from src.storage import SQLiteStorage

    class DummyProvider(PriceProvider):
        async def get_quote(self, scrip_code: str) -> Any:
            return None

    class SpyParser:
        def __init__(self) -> None:
            self.calls = 0

        async def parse_filing(self, _filing: RawFiling) -> ParsedCatalyst:
            self.calls += 1
            return _sample_parsed()

    class SpyNotifier(Notifier):
        def __init__(self, settings: Settings) -> None:
            super().__init__(settings)
            self.messages: list[str] = []

        async def send_message(self, text_html: str, title: str = "Alert") -> bool:
            self.messages.append(text_html)
            return True

    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "trades.db",
        download_dir=tmp_path,
        gemini_api_key="fake-key-for-unit-test",
        telegram_bot_token="",
        telegram_chat_id="",
        max_gemini_calls_per_day=1,
    )
    storage = SQLiteStorage(settings.db_path)
    parser = SpyParser()
    notifier = SpyNotifier(settings)
    gk = Gatekeeper(settings)
    provider = DummyProvider()
    engine = PaperEngine(settings, provider, storage, notifier)
    notified_dates: set[str] = set()
    now_ist = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)

    f1 = _sample_filing()
    f2 = f1.model_copy(update={"news_id": "TEST-002"})
    f3 = f1.model_copy(update={"news_id": "TEST-003"})

    try:
        # 1. Pre-seed f1 as already parsed -> must skip without calling parser
        storage.save_filing(f1, mode="live")
        storage.save_parsed_event(
            f1.news_id,
            _sample_parsed(),
            GateDecision(passed=False, rejection_reasons=["SMALL_ORDER_RATIO"]),
        )
        was_parsed, _ = await _process_filing(
            f1, "live", settings, storage, provider, parser, gk, notifier, engine,  # type: ignore[arg-type]
            gemini_cap_notified=notified_dates,
            now_fn=lambda: now_ist,
        )
        assert was_parsed is False
        assert parser.calls == 0

        # 2. Seed daily cap = 1 (reached!) -> f2 and f3 must skip without calling parser
        storage.record_gemini_call("2026-12-29", "PRE-USED")
        for f in (f2, f3):
            await _process_filing(
                f, "live", settings, storage, provider, parser, gk, notifier, engine,  # type: ignore[arg-type]
                gemini_cap_notified=notified_dates,
                now_fn=lambda: now_ist,
            )
        assert parser.calls == 0
        # Exactly ONE daily-cap warning sent
        assert len(notifier.messages) == 1
        assert "GEMINI_DAILY_CAP" in notifier.messages[0]
    finally:
        await engine.shutdown()
        await notifier.aclose()
        storage.close()
