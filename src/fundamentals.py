"""Auto-fetching fundamentals cache backed by fundamentals.csv + BSE + yfinance."""

from __future__ import annotations

import asyncio
import csv
import json
import logging
from pathlib import Path
from typing import Any, Callable

from src.models import Fundamentals

logger = logging.getLogger(__name__)

CSV_FIELDNAMES = (
    "scrip_code",
    "symbol",
    "company_name",
    "market_cap_cr",
    "ttm_revenue_cr",
    "avg_daily_turnover_cr",
)

INR_PER_CRORE = 1e7


def _safe_positive_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num <= 0:  # NaN or non-positive
        return None
    return num


def _extract_revenue_from_income_stmt(ticker: Any) -> float | None:
    """Fallback: read latest annual Total Revenue from yfinance income_stmt."""
    try:
        stmt = getattr(ticker, "income_stmt", None)
        if stmt is None or getattr(stmt, "empty", True):
            return None
        for row_label in ("Total Revenue", "Operating Revenue"):
            if row_label in stmt.index:
                series = stmt.loc[row_label]
                for val in series:
                    parsed = _safe_positive_float(val)
                    if parsed is not None:
                        return parsed
    except Exception as exc:
        logger.debug("Failed reading income_stmt fallback: %s", exc)
    return None


def _default_yf_ticker_factory(yahoo_symbol: str) -> Any:
    import yfinance as yf

    return yf.Ticker(yahoo_symbol)


def fetch_yfinance_fundamentals(
    symbol: str,
    scrip_code: str,
    company_name: str = "",
    ticker_factory: Callable[[str], Any] = _default_yf_ticker_factory,
) -> Fundamentals | None:
    """Try `{symbol}.NS` first, then `{symbol}.BO`, returning INR Crore fundamentals."""
    clean_symbol = symbol.strip().upper()
    if not clean_symbol:
        return None

    for suffix in (".NS", ".BO"):
        yahoo_symbol = f"{clean_symbol}{suffix}"
        try:
            ticker = ticker_factory(yahoo_symbol)
            info = ticker.info or {}
        except Exception as exc:
            logger.debug("yfinance lookup failed for %s: %s", yahoo_symbol, exc)
            continue

        total_rev = _safe_positive_float(info.get("totalRevenue"))
        if total_rev is None:
            total_rev = _extract_revenue_from_income_stmt(ticker)

        if total_rev is None:
            logger.debug("No valid TTM revenue for %s; trying next suffix", yahoo_symbol)
            continue

        market_cap = _safe_positive_float(info.get("marketCap")) or 0.0
        avg_vol = (
            _safe_positive_float(info.get("averageVolume10days"))
            or _safe_positive_float(info.get("averageVolume"))
            or 0.0
        )
        price = (
            _safe_positive_float(info.get("regularMarketPrice"))
            or _safe_positive_float(info.get("currentPrice"))
            or _safe_positive_float(info.get("previousClose"))
            or 0.0
        )
        avg_turnover_inr = avg_vol * price

        resolved_name = (
            str(info.get("longName") or info.get("shortName") or company_name or clean_symbol)
            .strip()
        )
        fund = Fundamentals(
            scrip_code=str(scrip_code).strip(),
            symbol=clean_symbol,
            company_name=resolved_name,
            market_cap_cr=round(market_cap / INR_PER_CRORE, 2),
            ttm_revenue_cr=round(total_rev / INR_PER_CRORE, 2),
            avg_daily_turnover_cr=round(avg_turnover_inr / INR_PER_CRORE, 2),
        )
        logger.info(
            "Fetched fundamentals via %s for %s (%s): rev=₹%.2f Cr, mcap=₹%.2f Cr, turnover=₹%.2f Cr",
            yahoo_symbol,
            scrip_code,
            clean_symbol,
            fund.ttm_revenue_cr,
            fund.market_cap_cr,
            fund.avg_daily_turnover_cr,
        )
        return fund

    return None


class FundamentalsManager:
    """In-memory + CSV-persisted fundamentals cache with BSE + yfinance auto-fetch."""

    def __init__(
        self,
        csv_path: str | Path,
        download_folder: str | Path = "data/downloads",
        symbol_cache_path: str | Path | None = None,
        bse_client: Any | None = None,
        ticker_factory: Callable[[str], Any] = _default_yf_ticker_factory,
    ) -> None:
        self.csv_path = Path(csv_path)
        self.download_folder = Path(download_folder)
        self.symbol_cache_path = (
            Path(symbol_cache_path)
            if symbol_cache_path is not None
            else self.csv_path.parent / "symbol_cache.json"
        )
        self._bse = bse_client
        self._ticker_factory = ticker_factory
        self._records: dict[str, Fundamentals] = self._load_csv()
        self._symbol_cache: dict[str, str] = self._load_symbol_cache()
        self.auto_cached_symbols: list[str] = []

    @property
    def records(self) -> dict[str, Fundamentals]:
        return self._records

    @property
    def auto_cached_count(self) -> int:
        return len(self.auto_cached_symbols)

    def _load_csv(self) -> dict[str, Fundamentals]:
        records: dict[str, Fundamentals] = {}
        if not self.csv_path.exists():
            logger.warning("Fundamentals CSV not found at %s", self.csv_path)
            return records

        with self.csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                scrip = str(row.get("scrip_code", "")).strip()
                if not scrip:
                    continue
                try:
                    records[scrip] = Fundamentals(
                        scrip_code=scrip,
                        symbol=str(row.get("symbol", "")).strip(),
                        company_name=str(row.get("company_name", "")).strip(),
                        market_cap_cr=float(row["market_cap_cr"]),
                        ttm_revenue_cr=float(row["ttm_revenue_cr"]),
                        avg_daily_turnover_cr=float(row["avg_daily_turnover_cr"]),
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    logger.warning(
                        "Skipping invalid fundamentals row for %s: %s", scrip, exc
                    )
        logger.info("Loaded %d fundamentals rows from %s", len(records), self.csv_path)
        return records

    def _load_symbol_cache(self) -> dict[str, str]:
        cache: dict[str, str] = {
            scrip: rec.symbol for scrip, rec in self._records.items() if rec.symbol
        }
        if self.symbol_cache_path.exists():
            try:
                loaded = json.loads(self.symbol_cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if k and v:
                            cache[str(k).strip()] = str(v).strip().upper()
            except Exception as exc:
                logger.debug("Failed reading symbol cache %s: %s", self.symbol_cache_path, exc)
        return cache

    def _save_symbol_cache(self) -> None:
        try:
            self.symbol_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.symbol_cache_path.write_text(
                json.dumps(self._symbol_cache, indent=2, sort_keys=True),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("Failed saving symbol cache: %s", exc)

    def _append_csv(self, fund: Fundamentals) -> None:
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        with self.csv_path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_FIELDNAMES)
            if write_header:
                writer.writeheader()
            writer.writerow(
                {
                    "scrip_code": fund.scrip_code,
                    "symbol": fund.symbol,
                    "company_name": fund.company_name,
                    "market_cap_cr": fund.market_cap_cr,
                    "ttm_revenue_cr": fund.ttm_revenue_cr,
                    "avg_daily_turnover_cr": fund.avg_daily_turnover_cr,
                }
            )

    def _get_bse(self) -> Any:
        if self._bse is None:
            from bse import BSE

            self.download_folder.mkdir(parents=True, exist_ok=True)
            self._bse = BSE(download_folder=self.download_folder)
        return self._bse

    def _resolve_symbol_sync(self, scrip_code: str) -> str | None:
        scrip = str(scrip_code).strip()
        if scrip in self._symbol_cache:
            return self._symbol_cache[scrip]

        bse = self._get_bse()
        try:
            symbol = str(bse.getScripName(scrip)).strip().upper()
            if symbol:
                self._symbol_cache[scrip] = symbol
                self._save_symbol_cache()
                return symbol
        except Exception as exc:
            logger.debug("bse.getScripName(%s) failed: %s", scrip, exc)
        return None

    def get(self, scrip_code: str) -> Fundamentals | None:
        return self._records.get(str(scrip_code).strip())

    async def get_or_fetch(
        self,
        scrip_code: str,
        company_name: str = "",
    ) -> Fundamentals | None:
        """Return cached fundamentals or auto-fetch via BSE symbol + yfinance."""
        scrip = str(scrip_code).strip()
        existing = self._records.get(scrip)
        if existing is not None:
            return existing

        symbol = await asyncio.to_thread(self._resolve_symbol_sync, scrip)
        if not symbol:
            logger.info("Could not resolve ticker symbol for scrip_code=%s", scrip)
            return None

        fund = await asyncio.to_thread(
            fetch_yfinance_fundamentals,
            symbol,
            scrip,
            company_name,
            self._ticker_factory,
        )
        if fund is None:
            logger.info(
                "yfinance returned no valid TTM revenue for %s (%s) on .NS/.BO",
                scrip,
                symbol,
            )
            return None

        self._records[scrip] = fund
        self._symbol_cache[scrip] = fund.symbol
        self._append_csv(fund)
        self.auto_cached_symbols.append(f"{scrip}:{fund.symbol}")
        return fund
