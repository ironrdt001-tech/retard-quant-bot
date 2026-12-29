"""Unit tests for BSEPoller live staleness filtering."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.poller import BSEPoller
from src.storage import SQLiteStorage

IST = ZoneInfo("Asia/Kolkata")


class FakeBSEAnnouncements:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def announcements(self, **_kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        return {"Table": self._rows, "Table1": [{"ROWCNT": len(self._rows)}]}


async def test_live_batch_skips_stale_filings_and_marks_them_seen(tmp_path: Path) -> None:
    now = datetime(2026, 12, 23, 9, 20, 0, tzinfo=IST)
    rows = [
        {
            "NEWSID": "STALE-1",
            "SCRIP_CD": "532714",
            "SLONGNAME": "KEC International Ltd",
            "HEADLINE": "Award of order worth Rs. 500 Cr",
            "CATEGORYNAME": "Company Update",
            "SUBCATNAME": "Award of Order / Receipt of Order",
            "NEWS_DT": "2026-12-23T08:50:00",  # 30 min old -> stale
        },
        {
            "NEWSID": "FRESH-1",
            "SCRIP_CD": "500294",
            "SLONGNAME": "NCC Ltd",
            "HEADLINE": "Receipt of order worth Rs. 800 Cr",
            "CATEGORYNAME": "Company Update",
            "SUBCATNAME": "Award of Order / Receipt of Order",
            "NEWS_DT": "2026-12-23T09:15:00",  # 5 min old -> fresh
        },
    ]

    storage = SQLiteStorage(tmp_path / "trades.db")
    poller = BSEPoller(download_folder=tmp_path, bse_client=FakeBSEAnnouncements(rows))
    try:
        matched, scanned = await poller.fetch_live_batch(
            storage=storage,
            max_pages=1,
            max_age_minutes=15,
            now=now,
        )
        assert scanned == 2
        assert [f.news_id for f in matched] == ["FRESH-1"]
        # Stale filing must be marked seen so startup never re-evaluates it
        assert storage.has_filing("STALE-1") is True
    finally:
        storage.close()


async def test_live_batch_skips_stale_non_catalyst_noise_without_saving_to_db(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 23, 9, 20, 0, tzinfo=IST)
    rows = [
        {
            "NEWSID": "NOISE-STALE-1",
            "SCRIP_CD": "532977",
            "SLONGNAME": "Bajaj Auto Ltd",
            "HEADLINE": "Closure of Trading Window",
            "CATEGORYNAME": "Insider Trading / SAST",
            "SUBCATNAME": "Closure of Trading Window",
            "NEWS_DT": "2026-12-23T08:50:00",  # 30 min old -> stale noise
        },
        {
            "NEWSID": "STALE-1",
            "SCRIP_CD": "532714",
            "SLONGNAME": "KEC International Ltd",
            "HEADLINE": "Award of order worth Rs. 500 Cr",
            "CATEGORYNAME": "Company Update",
            "SUBCATNAME": "Award of Order / Receipt of Order",
            "NEWS_DT": "2026-12-23T08:50:00",  # 30 min old -> stale catalyst
        },
        {
            "NEWSID": "FRESH-1",
            "SCRIP_CD": "500294",
            "SLONGNAME": "NCC Ltd",
            "HEADLINE": "Receipt of order worth Rs. 800 Cr",
            "CATEGORYNAME": "Company Update",
            "SUBCATNAME": "Award of Order / Receipt of Order",
            "NEWS_DT": "2026-12-23T09:15:00",  # 5 min old -> fresh catalyst
        },
    ]

    storage = SQLiteStorage(tmp_path / "trades.db")
    poller = BSEPoller(download_folder=tmp_path, bse_client=FakeBSEAnnouncements(rows))
    try:
        matched, scanned = await poller.fetch_live_batch(
            storage=storage,
            max_pages=1,
            max_age_minutes=15,
            now=now,
        )
        assert scanned == 3
        assert [f.news_id for f in matched] == ["FRESH-1"]
        assert storage.has_filing("NOISE-STALE-1") is False
        assert "NOISE-STALE-1" in poller._seen_news_ids
        assert storage.has_filing("STALE-1") is True

        # Second poll with identical rows must return no matches and still skip noise in memory
        matched_2, _ = await poller.fetch_live_batch(
            storage=storage,
            max_pages=1,
            max_age_minutes=15,
            now=now,
        )
        assert matched_2 == []
        assert storage.has_filing("NOISE-STALE-1") is False
    finally:
        storage.close()
