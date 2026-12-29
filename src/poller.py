"""BSE corporate announcements poller with zero-LLM keyword pre-filter."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.models import RawFiling
from src.storage import Storage

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

CATALYST_KEYWORDS = (
    "award of order",
    "bagging",
    "receipt of order",
    "letter of award",
    "loa",
    "work order",
    "contract",
    "acquisition",
    "usfda",
    "capacity expansion",
    "joint venture",
)

NOISE_KEYWORDS = (
    "trading window",
    "board meeting",
    "loss of share",
    "analyst",
    "investor meet",
    "postal ballot",
    "resignation",
    "book closure",
    "loan agreement",
    "term loan",
    "regulation 29(",
    "reg. 29",
    "substantial acquisition of shares",
    "reg. 7(2)",
    "regulation 7(2)",
    "prohibition of insider",
    "acquisition of equity shares by",
    "acquisition of shares by",
    "writ petition",
    "debarment",
    "tax demand",
    "penalty",
    "show cause",
)

BSE_ATTACH_LIVE = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/{name}"


def is_stale_filing(
    filing: RawFiling,
    max_age_minutes: int = 15,
    now: datetime | None = None,
) -> bool:
    """Return True if filing was disseminated more than `max_age_minutes` ago (IST)."""
    current = (now or datetime.now(IST)).astimezone(IST)
    disseminated = (
        filing.disseminated_at.astimezone(IST)
        if filing.disseminated_at.tzinfo is not None
        else filing.disseminated_at.replace(tzinfo=IST)
    )
    age_seconds = (current - disseminated).total_seconds()
    return age_seconds > max_age_minutes * 60


def is_ist_market_hours(now: datetime | None = None) -> bool:
    """Return True during Mon–Fri 09:15–15:30 IST excluding official market holidays."""
    from src.market_session import is_within_trading_window

    return is_within_trading_window(now, start_time=time(9, 15), end_time=time(15, 30))


def passes_keyword_prefilter(
    headline: str,
    category: str = "",
    subcategory: str = "",
) -> bool:
    """Fast zero-LLM catalyst keyword filter with explicit noise exclusions."""
    combined = f"{headline} {category} {subcategory}".lower()

    # Exclude explicit noise patterns first
    for noise in NOISE_KEYWORDS:
        if noise in combined:
            return False

    # Exclude generic "press release" unless paired with order/contract
    if "press release" in combined and not (
        "order" in combined or "contract" in combined
    ):
        return False

    return any(kw in combined for kw in CATALYST_KEYWORDS)


def _parse_bse_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(IST)
    text = str(value).strip()
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%d-%m-%Y %H:%M:%S",
    ):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    except ValueError:
        return datetime.now(IST)


def parse_announcement_row(row: dict[str, Any]) -> RawFiling | None:
    """Convert a raw BSE `Table` row dict into a RawFiling model."""
    news_id = str(row.get("NEWSID") or row.get("News_Id") or "").strip()
    scrip_code = str(row.get("SCRIP_CD") or row.get("scripcode") or "").strip()
    if not news_id or not scrip_code:
        return None

    company_name = str(row.get("SLONGNAME") or row.get("COMPANY_NAME") or scrip_code).strip()
    headline = str(row.get("HEADLINE") or row.get("NEWSSUB") or "").strip()
    category = str(row.get("CATEGORYNAME") or "").strip()
    subcategory = str(row.get("SUBCATNAME") or "").strip()
    disseminated_at = _parse_bse_datetime(
        row.get("NEWS_DT") or row.get("DissemDT") or row.get("DT_TM")
    )

    attachment = str(row.get("ATTACHMENTNAME") or "").strip() or None
    pdf_url = BSE_ATTACH_LIVE.format(name=attachment) if attachment else None

    return RawFiling(
        news_id=news_id,
        scrip_code=scrip_code,
        company_name=company_name,
        headline=headline,
        category=category,
        subcategory=subcategory,
        disseminated_at=disseminated_at,
        pdf_filename=attachment,
        pdf_url=pdf_url,
    )


class BSEPoller:
    """Polls BSE corporate announcements for live and replay modes."""

    def __init__(
        self,
        download_folder: str | Path = "data/downloads",
        bse_client: Any | None = None,
    ) -> None:
        self.download_folder = Path(download_folder)
        self.download_folder.mkdir(parents=True, exist_ok=True)
        self._bse = bse_client
        self._seen_news_ids: set[str] = set()

    def _get_bse(self) -> Any:
        if self._bse is None:
            from bse import BSE

            self._bse = BSE(download_folder=self.download_folder)
        return self._bse

    def _fetch_page_sync(
        self,
        page_no: int,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        bse = self._get_bse()
        return bse.announcements(
            page_no=page_no,
            from_date=from_date,
            to_date=to_date,
            segment="equity",
        )

    async def fetch_live_batch(
        self,
        storage: Storage,
        max_pages: int = 2,
        max_age_minutes: int = 15,
        now: datetime | None = None,
    ) -> tuple[list[RawFiling], int]:
        """Fetch pages 1..max_pages for today, skip seen/stale news_ids, apply pre-filter.

        Routine non-matching filings are cached in memory (`_seen_news_ids`) instead
        of being written to SQLite. Stale keyword-matching filings are persisted to
        SQLite as seen so live startup at 09:15 IST never trades pre-launch catalysts.

        Returns (matched_filings, total_scanned_count).
        """
        today = (now or datetime.now(IST)).astimezone(IST)
        matched: list[RawFiling] = []
        scanned = 0
        seen_in_batch: set[str] = set()

        for page_no in range(1, max_pages + 1):
            try:
                res = await asyncio.to_thread(
                    self._fetch_page_sync, page_no, today, today
                )
            except Exception as exc:
                logger.warning("BSE announcements page %d failed: %s", page_no, exc)
                break

            rows = res.get("Table") or []
            if not rows:
                break

            for row in rows:
                filing = parse_announcement_row(row)
                if filing is None or filing.news_id in seen_in_batch:
                    continue
                seen_in_batch.add(filing.news_id)
                scanned += 1

                if filing.news_id in self._seen_news_ids or storage.has_filing(
                    filing.news_id
                ):
                    self._seen_news_ids.add(filing.news_id)
                    continue

                if not passes_keyword_prefilter(
                    filing.headline, filing.category, filing.subcategory
                ):
                    self._seen_news_ids.add(filing.news_id)
                    continue

                if is_stale_filing(filing, max_age_minutes=max_age_minutes, now=today):
                    self._seen_news_ids.add(filing.news_id)
                    storage.save_filing(filing, mode="live")
                    logger.debug(
                        "Skipped stale live filing %s (%s, disseminated %s)",
                        filing.news_id,
                        filing.company_name,
                        filing.disseminated_at.isoformat(),
                    )
                    continue

                self._seen_news_ids.add(filing.news_id)
                matched.append(filing)

            table1 = res.get("Table1") or []
            if table1 and "ROWCNT" in table1[0]:
                total_rows = int(table1[0]["ROWCNT"])
                if page_no * len(rows) >= total_rows:
                    break

        return matched, scanned

    async def fetch_replay_batch(
        self,
        days: int = 3,
        limit: int = 25,
        max_pages: int = 10,
    ) -> tuple[list[RawFiling], int]:
        """Fetch recent historical announcements day-by-day across `days` calendar days.

        BSE's `AnnSubCategoryGetData/w` endpoint returns `{}` for multi-day ranges
        when no `scripcode` is specified, so we query each day individually with
        `from_date == to_date`.

        Returns (matched_filings_up_to_limit, total_scanned_count).
        """
        today = datetime.now(IST)
        matched: list[RawFiling] = []
        scanned = 0
        seen_ids: set[str] = set()

        for offset in range(max(days, 1)):
            if len(matched) >= limit:
                break
            target_date = today - timedelta(days=offset)
            page_limit = max_pages
            page_no = 1

            while page_no <= page_limit and len(matched) < limit:
                try:
                    res = await asyncio.to_thread(
                        self._fetch_page_sync, page_no, target_date, target_date
                    )
                except Exception as exc:
                    logger.warning(
                        "BSE replay announcements failed for %s page %d: %s",
                        target_date.strftime("%Y-%m-%d"),
                        page_no,
                        exc,
                    )
                    break

                rows = res.get("Table") or []
                if not rows:
                    logger.debug(
                        "No announcements returned for %s page %d",
                        target_date.strftime("%Y-%m-%d"),
                        page_no,
                    )
                    break

                if page_no == 1:
                    table1 = res.get("Table1") or []
                    if table1 and "ROWCNT" in table1[0]:
                        row_cnt = int(table1[0]["ROWCNT"])
                        est_pages = max(1, math.ceil(row_cnt / max(len(rows), 1)))
                        page_limit = min(max_pages, est_pages)
                        logger.info(
                            "BSE %s: %d total announcements (~%d pages, scanning up to %d)",
                            target_date.strftime("%Y-%m-%d"),
                            row_cnt,
                            est_pages,
                            page_limit,
                        )

                for row in rows:
                    filing = parse_announcement_row(row)
                    if filing is None or filing.news_id in seen_ids:
                        continue
                    seen_ids.add(filing.news_id)
                    scanned += 1

                    if passes_keyword_prefilter(
                        filing.headline, filing.category, filing.subcategory
                    ):
                        matched.append(filing)
                        if len(matched) >= limit:
                            break

                page_no += 1

        return matched, scanned
