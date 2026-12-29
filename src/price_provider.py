"""Swappable market data PriceProvider interface and implementations."""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import Settings
from src.models import Quote

logger = logging.getLogger(__name__)

_NIFTY_TTL_SECONDS = 60.0
_nifty_cache: tuple[float, float | None] | None = None


def get_nifty_change_pct(force_refresh: bool = False) -> float | None:
    """Return Nifty 50 (^NSEI) intraday % change vs previous close (60s TTL cache).

    Fails open (returns None) on any network/Yahoo error so valid trades are never
    blocked by a transient data glitch.
    """
    global _nifty_cache
    now_mono = time.monotonic()
    if (
        not force_refresh
        and _nifty_cache is not None
        and (now_mono - _nifty_cache[0]) < _NIFTY_TTL_SECONDS
    ):
        return _nifty_cache[1]

    pct: float | None = None
    try:
        import yfinance as yf

        ticker = yf.Ticker("^NSEI")
        fi = getattr(ticker, "fast_info", None)
        ltp = None
        prev_close = None
        if fi is not None:
            ltp = fi.get("lastPrice") or fi.get("regularMarketPrice")
            prev_close = fi.get("previousClose") or fi.get("regularMarketPreviousClose")

        if ltp is None or prev_close is None or float(prev_close) <= 0:
            hist = yf.download(
                "^NSEI",
                period="5d",
                interval="1d",
                multi_level_index=False,
                progress=False,
                auto_adjust=False,
            )
            if hist is not None and len(hist) >= 2:
                prev_close = float(hist["Close"].iloc[-2])
                ltp = float(hist["Close"].iloc[-1])

        if ltp is not None and prev_close is not None and float(prev_close) > 0:
            pct = ((float(ltp) - float(prev_close)) / float(prev_close)) * 100.0
    except Exception as exc:
        logger.warning("Failed to fetch Nifty 50 (^NSEI) change %%: %s", exc)
        pct = None

    _nifty_cache = (now_mono, pct)
    return pct


class PriceProvider(ABC):
    """Abstract interface for fetching live quotes with optional Bid/Ask depth."""

    @abstractmethod
    async def get_quote(self, scrip_code: str) -> Quote | None:
        """Fetch latest quote for a BSE scrip code, or None on failure."""


class BSEPriceProvider(PriceProvider):
    """Default provider wrapping `bse.BSE.quote(scripcode)` (bse >= 3.3.4).

    `bse.quote()` returns: {"PrevClose", "Open", "High", "Low", "LTP"}.
    It does not expose Level-2 Bid/Ask depth or circuit limits, so a synthetic
    spread around LTP is applied (`is_synthetic_spread=True`).
    """

    def __init__(
        self,
        download_folder: str | Path = "data/downloads",
        synthetic_half_spread_pct: float = 0.10,
        bse_client: Any | None = None,
    ) -> None:
        self.download_folder = Path(download_folder)
        self.download_folder.mkdir(parents=True, exist_ok=True)
        self.synthetic_half_spread_pct = synthetic_half_spread_pct
        self._bse = bse_client

    def _get_bse(self) -> Any:
        if self._bse is None:
            from bse import BSE

            self._bse = BSE(download_folder=self.download_folder)
        return self._bse

    def _fetch_quote_sync(self, scrip_code: str) -> dict[str, Any]:
        bse = self._get_bse()
        return bse.quote(str(scrip_code).strip())

    async def get_quote(self, scrip_code: str) -> Quote | None:
        scrip = str(scrip_code).strip()
        try:
            raw = await asyncio.to_thread(self._fetch_quote_sync, scrip)
        except Exception as exc:
            logger.warning("BSE quote lookup failed for %s: %s", scrip, exc)
            return None

        if not raw or "LTP" not in raw:
            return None

        try:
            ltp = float(raw["LTP"])
        except (TypeError, ValueError):
            return None

        if ltp <= 0:
            return None

        prev_close: float | None = None
        if raw.get("PrevClose") not in (None, ""):
            try:
                prev_close = float(raw["PrevClose"])
            except (TypeError, ValueError):
                prev_close = None

        day_change_pct: float | None = None
        if prev_close is not None and prev_close > 0:
            day_change_pct = ((ltp - prev_close) / prev_close) * 100.0

        upper_circuit: float | None = None
        lower_circuit: float | None = None
        for uc_key in ("UpperCircuit", "UpperCkt", "upper_circuit"):
            if raw.get(uc_key) not in (None, ""):
                try:
                    upper_circuit = float(raw[uc_key])
                    break
                except (TypeError, ValueError):
                    pass
        for lc_key in ("LowerCircuit", "LowerCkt", "lower_circuit"):
            if raw.get(lc_key) not in (None, ""):
                try:
                    lower_circuit = float(raw[lc_key])
                    break
                except (TypeError, ValueError):
                    pass

        half_spread = self.synthetic_half_spread_pct / 100.0
        ask = round(ltp * (1.0 + half_spread), 4)
        bid = round(ltp * (1.0 - half_spread), 4)

        return Quote(
            scrip_code=scrip,
            ltp=ltp,
            bid=bid,
            ask=ask,
            prev_close=prev_close,
            day_change_pct=day_change_pct,
            upper_circuit=upper_circuit,
            lower_circuit=lower_circuit,
            timestamp=datetime.now(timezone.utc),
            is_synthetic_spread=True,
        )


class FyersPriceProvider(PriceProvider):
    """Stub provider for Fyers API live Level-2 quotes and circuit limits.

    Replace `get_quote` with Fyers `quotes()` REST/WebSocket mapping to populate
    real `bid`, `ask`, `upper_circuit`, `lower_circuit`, and set
    `is_synthetic_spread=False`.
    """

    async def get_quote(self, scrip_code: str) -> Quote | None:
        raise NotImplementedError(
            "Configure broker credentials to enable live Bid/Ask depth"
        )


class AngelOnePriceProvider(PriceProvider):
    """Stub provider for Angel One SmartAPI live Level-2 quotes and circuit limits.

    Replace `get_quote` with SmartAPI `getMarketData(mode='FULL', ...)` mapping
    to populate real `bid`, `ask`, `upper_circuit`, `lower_circuit`, and set
    `is_synthetic_spread=False`.
    """

    async def get_quote(self, scrip_code: str) -> Quote | None:
        raise NotImplementedError(
            "Configure broker credentials to enable live Bid/Ask depth"
        )


def create_price_provider(settings: Settings) -> PriceProvider:
    """Factory returning the configured PriceProvider instance."""
    provider = settings.price_provider.lower()
    if provider == "bse":
        return BSEPriceProvider(
            download_folder=settings.download_dir,
            synthetic_half_spread_pct=settings.synthetic_half_spread_pct,
        )
    if provider == "fyers":
        return FyersPriceProvider()
    if provider == "angel":
        return AngelOnePriceProvider()
    raise ValueError(f"Unsupported PRICE_PROVIDER: {settings.price_provider}")
