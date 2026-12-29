"""Unit tests for Gatekeeper anti-trap filtering."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from src.config import Settings
from src.gatekeeper import Gatekeeper
from src.models import ParsedCatalyst, Quote


def _make_gatekeeper(tmp_path: Path) -> Gatekeeper:
    csv_path = tmp_path / "fundamentals.csv"
    csv_path.write_text(
        "scrip_code,symbol,company_name,market_cap_cr,ttm_revenue_cr,avg_daily_turnover_cr\n"
        "532714,KEC,KEC International Ltd,22000,1000,15.0\n"
        "599999,TINY,Illiquid Microcap Ltd,200,500,0.5\n",
        encoding="utf-8",
    )
    settings = Settings(
        fundamentals_csv=csv_path,
        min_order_to_rev_ratio=0.10,
        min_avg_turnover_cr=2.0,
        max_pre_move_pct=3.5,
        min_uc_headroom_pct=1.0,
    )
    return Gatekeeper(settings)


def _valid_catalyst(**overrides) -> ParsedCatalyst:
    base = dict(
        catalyst_type="ORDER_WIN",
        is_binding=True,
        order_value_cr=150.0,  # 15% of 1000 Cr TTM rev
        execution_timeline_months=18,
        client_name="Power Grid Corp",
        is_related_party=False,
        confidence=0.95,
        one_line_summary="Won binding ₹150 Cr EPC order from Power Grid.",
    )
    base.update(overrides)
    return ParsedCatalyst(**base)


def _valid_quote(**overrides) -> Quote:
    base = dict(
        scrip_code="532714",
        ltp=100.0,
        bid=99.9,
        ask=100.1,
        prev_close=98.0,
        day_change_pct=2.04,
        upper_circuit=110.0,
        lower_circuit=90.0,
        timestamp=datetime.now(timezone.utc),
        is_synthetic_spread=True,
    )
    base.update(overrides)
    return Quote(**base)


def test_passing_catalyst(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate("532714", _valid_catalyst(), _valid_quote())
    assert decision.passed is True
    assert decision.rejection_reasons == []
    # 150 Cr over 18 months = 100 Cr annualized / 1000 Cr TTM rev = 0.10
    assert decision.order_to_rev_ratio == 0.10


def test_rejects_non_binding_mou(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate("532714", _valid_catalyst(is_binding=False), _valid_quote())
    assert decision.passed is False
    assert "NON_BINDING" in decision.rejection_reasons


def test_rejects_related_party_order(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate(
        "532714", _valid_catalyst(is_related_party=True), _valid_quote()
    )
    assert decision.passed is False
    assert "RELATED_PARTY" in decision.rejection_reasons


def test_rejects_small_order_to_revenue_ratio(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    # 50 Cr over 12 months / 1000 Cr = 5% < 10%
    decision = gk.evaluate(
        "532714",
        _valid_catalyst(order_value_cr=50.0, execution_timeline_months=12),
        _valid_quote(),
    )
    assert decision.passed is False
    assert "SMALL_ORDER_RATIO" in decision.rejection_reasons
    assert decision.order_to_rev_ratio == 0.05


def test_rejects_already_pumped_pre_move(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate(
        "532714", _valid_catalyst(), _valid_quote(day_change_pct=4.2)
    )
    assert decision.passed is False
    assert "ALREADY_PUMPED" in decision.rejection_reasons


def test_rejects_near_upper_circuit(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    # Headroom = (100 - 99.5) / 100 * 100 = 0.5% < 1.0%
    decision = gk.evaluate(
        "532714",
        _valid_catalyst(),
        _valid_quote(ltp=99.5, upper_circuit=100.0),
    )
    assert decision.passed is False
    assert "NEAR_UPPER_CIRCUIT" in decision.rejection_reasons


def test_collects_multiple_reasons_without_short_circuiting(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    catalyst = _valid_catalyst(
        catalyst_type="NOISE",
        is_binding=False,
        is_related_party=True,
        order_value_cr=None,
    )
    quote = _valid_quote(ltp=99.5, upper_circuit=100.0, day_change_pct=5.0)
    decision = gk.evaluate("599999", catalyst, quote)
    assert decision.passed is False
    assert set(decision.rejection_reasons) == {
        "NOT_ORDER_OR_CATALYST",
        "NON_BINDING",
        "RELATED_PARTY",
        "NO_ORDER_VALUE",
        "LOW_LIQUIDITY",
        "ALREADY_PUMPED",
        "NEAR_UPPER_CIRCUIT",
    }


def test_rejects_non_order_win_catalyst(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    for ctype in ("ACQUISITION", "JOINT_VENTURE", "USFDA", "CAPACITY_EXPANSION"):
        decision = gk.evaluate(
            "532714",
            _valid_catalyst(catalyst_type=ctype),
            _valid_quote(),
        )
        assert decision.passed is False
        assert "NOT_ORDER_WIN" in decision.rejection_reasons


def test_rejects_duplicate_scrip_same_day(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate(
        "532714",
        _valid_catalyst(),
        _valid_quote(),
        already_traded_today=True,
    )
    assert decision.passed is False
    assert decision.rejection_reasons == ["DUPLICATE_SCRIP_TODAY"]


def test_storage_has_passed_or_traded_today(tmp_path: Path) -> None:
    from src.models import GateDecision, RawFiling
    from src.storage import SQLiteStorage

    storage = SQLiteStorage(tmp_path / "trades.db")
    try:
        filing = RawFiling(
            news_id="DUP-1",
            scrip_code="532714",
            company_name="KEC International Ltd",
            headline="Order win",
            disseminated_at=datetime.fromisoformat("2026-12-23T14:00:00+05:30"),
        )
        storage.save_filing(filing, mode="live")
        storage.save_parsed_event(
            "DUP-1",
            _valid_catalyst(),
            GateDecision(passed=True, rejection_reasons=[], order_to_rev_ratio=0.15),
        )
        assert storage.has_passed_or_traded_today("532714", "2026-12-23", mode="live") is True
        assert storage.has_passed_or_traded_today("532714", "2026-12-23", mode="replay") is False
        assert storage.has_passed_or_traded_today("532714", "2026-12-24", mode="live") is False
        assert storage.has_passed_or_traded_today("500294", "2026-12-23", mode="live") is False
    finally:
        storage.close()


def test_annualizes_multi_year_order_ratio(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    # 270 Cr over 36 months = 90 Cr/yr -> 9% of 1000 Cr (< 10% threshold!)
    decision_fail = gk.evaluate(
        "532714",
        _valid_catalyst(order_value_cr=270.0, execution_timeline_months=36),
        _valid_quote(),
    )
    assert decision_fail.passed is False
    assert "SMALL_ORDER_RATIO" in decision_fail.rejection_reasons
    assert abs((decision_fail.order_to_rev_ratio or 0.0) - 0.09) < 1e-6

    # 300 Cr over 36 months = 100 Cr/yr -> 10% of 1000 Cr (passes!)
    decision_pass = gk.evaluate(
        "532714",
        _valid_catalyst(order_value_cr=300.0, execution_timeline_months=36),
        _valid_quote(),
    )
    assert decision_pass.passed is True
    assert abs((decision_pass.order_to_rev_ratio or 0.0) - 0.10) < 1e-6


def test_nifty_crash_filter_blocks_below_threshold(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate(
        "532714",
        _valid_catalyst(),
        _valid_quote(),
        nifty_change_pct=-1.25,
    )
    assert decision.passed is False
    assert decision.rejection_reasons == ["MARKET_CRASH_FILTER"]


def test_nifty_filter_allows_mild_dip(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate(
        "532714",
        _valid_catalyst(),
        _valid_quote(),
        nifty_change_pct=-0.50,
    )
    assert decision.passed is True
    assert decision.rejection_reasons == []


def test_nifty_filter_fails_open_when_none(tmp_path: Path) -> None:
    gk = _make_gatekeeper(tmp_path)
    decision = gk.evaluate(
        "532714",
        _valid_catalyst(),
        _valid_quote(),
        nifty_change_pct=None,
    )
    assert decision.passed is True
    assert decision.rejection_reasons == []
