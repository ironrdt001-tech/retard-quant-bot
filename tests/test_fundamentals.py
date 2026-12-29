"""Unit tests for FundamentalsManager auto-fetch, fallback, and CSV caching."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from src.fundamentals import FundamentalsManager


class FakeBSE:
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping
        self.calls: list[str] = []

    def getScripName(self, scripcode: str) -> str:
        self.calls.append(scripcode)
        if scripcode not in self.mapping:
            raise ValueError(f"Not found: {scripcode}")
        return self.mapping[scripcode]


class FakeTicker:
    def __init__(self, info: dict[str, Any], income_stmt: Any = None) -> None:
        self.info = info
        self.income_stmt = income_stmt


async def test_cache_hit_skips_bse_and_yfinance(tmp_path: Path) -> None:
    csv_path = tmp_path / "fundamentals.csv"
    csv_path.write_text(
        "scrip_code,symbol,company_name,market_cap_cr,ttm_revenue_cr,avg_daily_turnover_cr\n"
        "532714,KEC,KEC International Ltd,22000,21000,65.0\n",
        encoding="utf-8",
    )
    fake_bse = FakeBSE({})
    mgr = FundamentalsManager(
        csv_path=csv_path,
        bse_client=fake_bse,
        ticker_factory=lambda _sym: (_ for _ in ()).throw(AssertionError("should not fetch")),
    )
    fund = await mgr.get_or_fetch("532714")
    assert fund is not None
    assert fund.symbol == "KEC"
    assert fake_bse.calls == []


async def test_auto_fetches_ns_and_persists_to_csv(tmp_path: Path) -> None:
    csv_path = tmp_path / "fundamentals.csv"
    fake_bse = FakeBSE({"500209": "INFY"})

    def factory(yahoo_sym: str) -> FakeTicker:
        assert yahoo_sym == "INFY.NS"
        return FakeTicker(
            info={
                "longName": "Infosys Limited",
                "marketCap": 7_000_000_000_000,  # 700,000 Cr
                "totalRevenue": 1_600_000_000_000,  # 160,000 Cr
                "averageVolume10days": 5_000_000,
                "regularMarketPrice": 1800.0,  # 900 Cr/day
            }
        )

    mgr = FundamentalsManager(
        csv_path=csv_path,
        bse_client=fake_bse,
        ticker_factory=factory,
    )
    fund = await mgr.get_or_fetch("500209", "Infosys Ltd")
    assert fund is not None
    assert fund.market_cap_cr == pytest.approx(700000.0)
    assert fund.ttm_revenue_cr == pytest.approx(160000.0)
    assert fund.avg_daily_turnover_cr == pytest.approx(900.0)
    assert mgr.auto_cached_count == 1

    # Reload from CSV to verify persistence
    reloaded = FundamentalsManager(csv_path=csv_path, bse_client=FakeBSE({}))
    assert reloaded.get("500209") is not None
    assert reloaded.get("500209").ttm_revenue_cr == pytest.approx(160000.0)  # type: ignore[union-attr]


async def test_falls_back_from_ns_to_bo_and_income_stmt(tmp_path: Path) -> None:
    csv_path = tmp_path / "fundamentals.csv"
    fake_bse = FakeBSE({"544952": "AONESTEELS"})
    tried: list[str] = []

    stmt = pd.DataFrame(
        {"2026-03-31": [5_000_000_000.0]},  # 500 Cr
        index=["Total Revenue"],
    )

    def factory(yahoo_sym: str) -> FakeTicker:
        tried.append(yahoo_sym)
        if yahoo_sym.endswith(".NS"):
            return FakeTicker(info={})
        return FakeTicker(
            info={
                "shortName": "A-One Steels",
                "marketCap": 12_000_000_000.0,  # 1200 Cr
                "averageVolume10days": 100_000,
                "currentPrice": 300.0,  # 3 Cr/day
            },
            income_stmt=stmt,
        )

    mgr = FundamentalsManager(
        csv_path=csv_path,
        bse_client=fake_bse,
        ticker_factory=factory,
    )
    fund = await mgr.get_or_fetch("544952")
    assert tried == ["AONESTEELS.NS", "AONESTEELS.BO"]
    assert fund is not None
    assert fund.ttm_revenue_cr == pytest.approx(500.0)
    assert fund.market_cap_cr == pytest.approx(1200.0)
    assert fund.avg_daily_turnover_cr == pytest.approx(3.0)


async def test_returns_none_when_both_suffixes_lack_revenue(tmp_path: Path) -> None:
    csv_path = tmp_path / "fundamentals.csv"
    fake_bse = FakeBSE({"599998": "NORED"})
    mgr = FundamentalsManager(
        csv_path=csv_path,
        bse_client=fake_bse,
        ticker_factory=lambda _sym: FakeTicker(info={"marketCap": 100_000_000.0}),
    )
    fund = await mgr.get_or_fetch("599998")
    assert fund is None
    assert mgr.auto_cached_count == 0
