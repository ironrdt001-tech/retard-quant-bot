"""Strict Pydantic v2 domain models for the BSE catalyst paper-trading bot."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

CatalystType = Literal[
    "ORDER_WIN",
    "ACQUISITION",
    "USFDA",
    "CAPACITY_EXPANSION",
    "JOINT_VENTURE",
    "NOISE",
]

TradeStatus = Literal["OPEN", "CLOSED"]
RunMode = Literal["live", "replay"]


class RawFiling(BaseModel):
    """Raw BSE corporate announcement metadata."""

    news_id: str
    scrip_code: str
    company_name: str
    headline: str
    category: str = ""
    subcategory: str = ""
    disseminated_at: datetime
    pdf_filename: str | None = None
    pdf_url: str | None = None


class ParsedCatalyst(BaseModel):
    """Structured catalyst extraction output returned by Gemini."""

    catalyst_type: CatalystType
    is_binding: bool = Field(
        description=(
            "True only for firm, binding awards/contracts with committed scope. "
            "MUST be False for MoUs, Expressions of Interest, non-binding LoIs, "
            "empanelments, or framework/rate agreements without guaranteed value."
        )
    )
    order_value_cr: float | None = Field(
        default=None,
        description=(
            "Monetary value strictly normalized to INR Crores. "
            "Convert Lakhs by dividing by 100. Convert USD using ~85 INR/USD. "
            "Return null if no monetary value is explicitly disclosed."
        ),
    )
    execution_timeline_months: int | None = Field(
        default=None,
        description="Execution or delivery period in integer months, if stated.",
    )
    client_name: str | None = Field(
        default=None,
        description="Name of the awarding customer/client/counterparty, if stated.",
    )
    is_related_party: bool = Field(
        description=(
            "True if the order/contract is from a promoter, promoter group, "
            "holding company, subsidiary, associate, or group entity."
        )
    )
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="Extraction confidence between 0.0 and 1.0.",
    )
    one_line_summary: str = Field(
        description="Concise single-sentence factual summary of the filing."
    )


class Quote(BaseModel):
    """Market quote snapshot from a PriceProvider."""

    scrip_code: str
    ltp: float
    bid: float | None = None
    ask: float | None = None
    prev_close: float | None = None
    day_change_pct: float | None = None
    upper_circuit: float | None = None
    lower_circuit: float | None = None
    timestamp: datetime
    is_synthetic_spread: bool = False


class Fundamentals(BaseModel):
    """Static fundamental metrics loaded from fundamentals.csv."""

    scrip_code: str
    symbol: str
    company_name: str
    market_cap_cr: float
    ttm_revenue_cr: float
    avg_daily_turnover_cr: float


class GateDecision(BaseModel):
    """Gatekeeper evaluation outcome containing all failing reasons."""

    passed: bool
    rejection_reasons: list[str] = Field(default_factory=list)
    order_to_rev_ratio: float | None = None


class PaperTrade(BaseModel):
    """Simulated paper trade record."""

    trade_id: str
    news_id: str
    scrip_code: str
    mode: RunMode = "live"
    entry_time: datetime
    entry_price: float
    qty: int
    exit_time: datetime | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    gross_pnl_pct: float | None = None
    friction_pct: float = 0.30
    net_pnl_pct: float | None = None
    net_pnl_inr: float | None = None
    status: TradeStatus = "OPEN"


class PriceSnapshot(BaseModel):
    """Post-filing drift price snapshot."""

    news_id: str
    scrip_code: str
    horizon_label: str
    captured_at: datetime
    ltp: float
    change_from_entry_pct: float | None = None
