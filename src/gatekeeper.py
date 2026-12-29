"""Fundamentals and live-quote anti-trap gatekeeper."""

from __future__ import annotations

import logging

from src.config import Settings
from src.fundamentals import FundamentalsManager
from src.models import Fundamentals, GateDecision, ParsedCatalyst, Quote

logger = logging.getLogger(__name__)


class Gatekeeper:
    """Evaluates ParsedCatalyst + live Quote against strict quality filters."""

    def __init__(
        self,
        settings: Settings,
        fundamentals_manager: FundamentalsManager | None = None,
    ) -> None:
        self.settings = settings
        self.fundamentals_manager = fundamentals_manager or FundamentalsManager(
            csv_path=settings.fundamentals_csv,
            download_folder=settings.download_dir,
        )

    @property
    def fundamentals(self) -> dict[str, Fundamentals]:
        return self.fundamentals_manager.records

    def get_fundamentals(self, scrip_code: str) -> Fundamentals | None:
        return self.fundamentals_manager.get(scrip_code)

    async def ensure_fundamentals(
        self,
        scrip_code: str,
        company_name: str = "",
    ) -> Fundamentals | None:
        """Ensure fundamentals are cached in memory/CSV via auto-fetch if missing."""
        return await self.fundamentals_manager.get_or_fetch(
            scrip_code=scrip_code,
            company_name=company_name,
        )

    def evaluate(
        self,
        scrip_code: str,
        catalyst: ParsedCatalyst,
        quote: Quote | None = None,
        already_traded_today: bool = False,
        nifty_change_pct: float | None = None,
    ) -> GateDecision:
        """Evaluate catalyst and collect ALL failing reasons (never short-circuit)."""
        reasons: list[str] = []
        order_to_rev_ratio: float | None = None
        scrip = str(scrip_code).strip()

        # -1. Market-mood kill switch (Nifty 50 intraday drawdown)
        if (
            nifty_change_pct is not None
            and nifty_change_pct < self.settings.min_nifty_change_pct
        ):
            reasons.append("MARKET_CRASH_FILTER")

        # 0. Same-day duplicate scrip guard
        if already_traded_today:
            reasons.append("DUPLICATE_SCRIP_TODAY")

        # 1. Catalyst type check (v1 trades ORDER_WIN only; others still saved to SQLite)
        if catalyst.catalyst_type == "NOISE":
            reasons.append("NOT_ORDER_OR_CATALYST")
        elif catalyst.catalyst_type != "ORDER_WIN":
            reasons.append("NOT_ORDER_WIN")

        # 2. Binding contract check
        if not catalyst.is_binding:
            reasons.append("NON_BINDING")

        # 3. Related-party check
        if catalyst.is_related_party:
            reasons.append("RELATED_PARTY")

        # 4. Order monetary value check
        has_valid_value = (
            catalyst.order_value_cr is not None and catalyst.order_value_cr > 0
        )
        if not has_valid_value:
            reasons.append("NO_ORDER_VALUE")

        # 5. Fundamentals lookup
        fund = self.fundamentals.get(scrip)
        if fund is None:
            reasons.append("MISSING_FUNDAMENTALS")
            logger.info(
                "Missing fundamentals for scrip_code=%s (add to %s)",
                scrip,
                self.settings.fundamentals_csv,
            )
        else:
            # 6. Annualized order-to-TTM-revenue ratio
            if has_valid_value and fund.ttm_revenue_cr > 0:
                effective_order_cr = catalyst.order_value_cr  # type: ignore[assignment]
                if (
                    catalyst.execution_timeline_months is not None
                    and catalyst.execution_timeline_months > 12
                ):
                    years = catalyst.execution_timeline_months / 12.0
                    effective_order_cr = catalyst.order_value_cr / years  # type: ignore[operator]
                order_to_rev_ratio = effective_order_cr / fund.ttm_revenue_cr
                if order_to_rev_ratio < self.settings.min_order_to_rev_ratio:
                    reasons.append("SMALL_ORDER_RATIO")

            # 7. Liquidity check
            if fund.avg_daily_turnover_cr < self.settings.min_avg_turnover_cr:
                reasons.append("LOW_LIQUIDITY")

        # 8. Anti-leak / pre-move check
        if (
            quote is not None
            and quote.day_change_pct is not None
            and quote.day_change_pct > self.settings.max_pre_move_pct
        ):
            reasons.append("ALREADY_PUMPED")

        # 9. Upper-circuit headroom check
        if (
            quote is not None
            and quote.upper_circuit is not None
            and quote.upper_circuit > 0
        ):
            headroom_pct = ((quote.upper_circuit - quote.ltp) / quote.upper_circuit) * 100.0
            if headroom_pct < self.settings.min_uc_headroom_pct:
                reasons.append("NEAR_UPPER_CIRCUIT")

        return GateDecision(
            passed=len(reasons) == 0,
            rejection_reasons=reasons,
            order_to_rev_ratio=order_to_rev_ratio,
        )
