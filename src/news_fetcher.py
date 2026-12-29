"""Lightweight free RSS Indian market news fetcher (ZERO Gemini API calls)."""

from __future__ import annotations

import logging
import time as pytime
import xml.etree.ElementTree as ET
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

NEWS_TTL_SECONDS = 900.0  # 15-minute TTL (~25 lightweight XML fetches/day max)
NEWS_WINDOW_START = time(9, 10)
NEWS_WINDOW_END = time(15, 30)
MAX_HEADLINES = 20

RSS_FEEDS: tuple[tuple[str, str], ...] = (
    (
        "Google News India",
        "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en",
    ),
    (
        "Economic Times",
        "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    ),
)

TAG_KEYWORDS: dict[str, tuple[str, ...]] = {
    "MARKET_HOLIDAY": (
        "market holiday",
        "trading holiday",
        "bse closed",
        "nse closed",
        "markets closed",
        "exchange closed",
        "unscheduled holiday",
        "stock market closed",
        "remain closed",
        "equity market closed",
    ),
    "RBI/MACRO": (
        "rbi",
        "repo rate",
        "monetary policy",
        "inflation",
        "cpi",
        "gdp",
        "mpc",
        "us fed",
        "fed rate",
        "rupee",
        "fiscal deficit",
        "gst collection",
        "bond yield",
    ),
    "ORDER_WIN": (
        "order win",
        "bags order",
        "wins order",
        "letter of award",
        "work order",
        "contract worth",
        "secures order",
        "bagged order",
    ),
    "GEOPOLITICAL": (
        "war",
        "missile",
        "airstrike",
        "sanction",
        "tariff",
        "conflict",
        "geopolitical",
        "crude oil",
        "opec",
        "middle east",
        "iran",
        "israel",
        "russia",
        "ukraine",
        "taiwan",
    ),
}

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}

_news_cache: tuple[float, list[dict[str, Any]]] | None = None


def tag_headline(title: str) -> list[str]:
    """Classify a headline using pure Python keyword matching (zero LLM calls)."""
    low = (title or "").lower()
    tags: list[str] = []
    for tag, keywords in TAG_KEYWORDS.items():
        if any(kw in low for kw in keywords):
            tags.append(tag)
    return tags


def is_news_window(now: datetime | None = None) -> bool:
    """Return True during active market news hours (09:10–15:30 IST on market days)."""
    from src.market_session import is_market_day

    dt = (now or datetime.now(IST)).astimezone(IST)
    if not is_market_day(dt):
        return False
    return NEWS_WINDOW_START <= dt.time() <= NEWS_WINDOW_END


def get_cached_news_readonly() -> list[dict[str, Any]]:
    """Return currently cached headlines without making any outbound HTTP requests."""
    if _news_cache is None:
        return []
    return list(_news_cache[1])


def clear_news_cache() -> None:
    """Clear the in-memory RSS headline cache."""
    global _news_cache
    _news_cache = None


def _parse_rss_xml(xml_text: str, source_name: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.debug("RSS parse error from %s: %s", source_name, exc)
        return items

    for node in root.findall(".//item"):
        title = (node.findtext("title") or "").strip()
        if not title:
            continue
        link = (node.findtext("link") or "").strip()
        pub_date = (node.findtext("pubDate") or "").strip()
        items.append(
            {
                "title": title,
                "link": link,
                "pub_date": pub_date,
                "source": source_name,
                "tags": tag_headline(title),
            }
        )
    return items


async def fetch_market_news(
    now: datetime | None = None,
    *,
    force: bool = False,
    allow_outside_hours: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Fetch top Indian market RSS headlines with a 15-minute in-memory TTL.

    Makes ZERO outbound HTTP requests outside 09:10–15:30 IST on market days
    unless `allow_outside_hours=True`.
    """
    global _news_cache
    dt = (now or datetime.now(IST)).astimezone(IST)

    if not allow_outside_hours and not is_news_window(dt):
        return get_cached_news_readonly()

    now_mono = pytime.monotonic()
    if (
        not force
        and _news_cache is not None
        and (now_mono - _news_cache[0]) < NEWS_TTL_SECONDS
    ):
        return list(_news_cache[1])

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        headers=_HEADERS,
        timeout=5.0,
        follow_redirects=True,
    )

    collected: list[dict[str, Any]] = []
    try:
        for source_name, url in RSS_FEEDS:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    logger.debug("RSS %s returned HTTP %d", source_name, resp.status_code)
                    continue
                collected.extend(_parse_rss_xml(resp.text, source_name))
            except Exception as exc:
                logger.debug("RSS fetch failed for %s: %s", source_name, exc)
    finally:
        if owns_client:
            await client.aclose()

    seen_titles: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for item in collected:
        norm = item["title"].strip().lower()
        if not norm or norm in seen_titles:
            continue
        seen_titles.add(norm)
        deduped.append(item)
        if len(deduped) >= MAX_HEADLINES:
            break

    # Preserve prior cache on transient total failure
    if deduped or _news_cache is None:
        _news_cache = (now_mono, deduped)
        return list(deduped)

    _news_cache = (now_mono, _news_cache[1])
    return list(_news_cache[1])


def has_unscheduled_closure_notice(
    headlines: list[dict[str, Any]],
    today_ist: date,
) -> str | None:
    """Return matching headline title if RSS signals an unscheduled closure today."""
    weekday = today_ist.strftime("%A").lower()
    day_num = today_ist.day
    month_short = today_ist.strftime("%b").lower()
    month_full = today_ist.strftime("%B").lower()

    date_markers = (
        "today",
        weekday,
        f"{day_num} {month_short}",
        f"{month_short} {day_num}",
        f"{day_num} {month_full}",
        f"{month_full} {day_num}",
    )
    market_markers = ("nse", "bse", "indian", "india", "stock market", "equity market", "markets")

    for item in headlines:
        tags = item.get("tags") or []
        title = str(item.get("title") or "")
        low = title.lower()
        if "MARKET_HOLIDAY" not in tags:
            continue
        if any(m in low for m in market_markers) and any(d in low for d in date_markers):
            return title
    return None
