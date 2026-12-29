"""Async Telegram alert formatter (HTML) with Rich console dry-run fallback."""

from __future__ import annotations

import html
import logging
from typing import Any

import httpx
from rich.console import Console
from rich.panel import Panel

from src.config import Settings
from src.models import GateDecision, PaperTrade, ParsedCatalyst, Quote, RawFiling

logger = logging.getLogger(__name__)


class Notifier:
    """Sends HTML-formatted alerts to Telegram, or prints cleanly to console."""

    def __init__(self, settings: Settings, console: Console | None = None) -> None:
        self.settings = settings
        self.console = console or Console()
        self._client = httpx.AsyncClient(timeout=15.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def send_message(
        self,
        text_html: str,
        title: str = "Alert",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        if not self.settings.telegram_enabled:
            self.console.print(
                Panel(text_html, title=f"[DRY-RUN] {title}", border_style="cyan")
            )
            return True

        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.settings.telegram_chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            resp = await self._client.post(url, json=payload)
            resp.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            safe_err = (
                str(exc).replace(self.settings.telegram_bot_token, "<REDACTED>")
                if self.settings.telegram_bot_token
                else str(exc)
            )
            logger.error("Telegram send failed: %s", safe_err)
            return False

    async def notify_signal_passed(
        self,
        filing: RawFiling,
        catalyst: ParsedCatalyst,
        decision: GateDecision,
        quote: Quote | None,
        ttm_revenue_cr: float | None = None,
        mode: str = "live",
    ) -> None:
        prefix = "[REPLAY] " if mode == "replay" else ""
        order_val = (
            f"₹{catalyst.order_value_cr:.2f} Cr"
            if catalyst.order_value_cr is not None
            else "N/A"
        )
        rev_str = f"₹{ttm_revenue_cr:.0f} Cr" if ttm_revenue_cr is not None else "N/A"
        ratio_str = (
            f"{decision.order_to_rev_ratio * 100:.1f}%"
            if decision.order_to_rev_ratio is not None
            else "N/A"
        )
        timeline_line = ""
        if (
            catalyst.execution_timeline_months is not None
            and catalyst.execution_timeline_months > 12
        ):
            ratio_label = (
                f"{decision.order_to_rev_ratio * 100:.1f}% annualized"
                if decision.order_to_rev_ratio is not None
                else "N/A"
            )
            ratio_str = ratio_label
            timeline_line = f"\nTimeline: <b>{catalyst.execution_timeline_months} months</b>"

        if quote is not None:
            entry_ref = quote.ask if quote.ask is not None else quote.ltp
            spread_badge = " [Synthetic Spread]" if quote.is_synthetic_spread else ""
            price_line = f"₹{entry_ref:.2f}{spread_badge}"
        else:
            price_line = "N/A"

        pdf_line = (
            f'\n<a href="{html.escape(filing.pdf_url)}">Open Filing PDF</a>'
            if filing.pdf_url
            else ""
        )

        text = (
            f"<b>{prefix}CATALYST PASSED ({html.escape(catalyst.catalyst_type)})</b>\n"
            f"<b>{html.escape(filing.company_name)}</b> (BSE: <code>{html.escape(filing.scrip_code)}</code>)\n"
            f"Order Value: <b>{order_val}</b> vs TTM Rev: {rev_str} (<b>{ratio_str}</b>){timeline_line}\n"
            f"Binding: <b>{'YES' if catalyst.is_binding else 'NO'}</b> | "
            f"Client: {html.escape(catalyst.client_name or 'N/A')}\n"
            f"Entry Ref: <b>{price_line}</b>\n"
            f"Summary: {html.escape(catalyst.one_line_summary)}"
            f"{pdf_line}"
        )
        await self.send_message(text, title=f"{prefix}Signal Passed")

    async def notify_trade_closed(self, trade: PaperTrade, company_name: str = "") -> None:
        prefix = "[REPLAY] " if trade.mode == "replay" else ""
        label = company_name or trade.scrip_code
        gross = f"{trade.gross_pnl_pct:+.2f}%" if trade.gross_pnl_pct is not None else "N/A"
        net = f"{trade.net_pnl_pct:+.2f}%" if trade.net_pnl_pct is not None else "N/A"
        net_inr = (
            f"₹{trade.net_pnl_inr:+,.2f}" if trade.net_pnl_inr is not None else "N/A"
        )
        exit_px = f"₹{trade.exit_price:.2f}" if trade.exit_price is not None else "N/A"

        text = (
            f"<b>{prefix}PAPER TRADE CLOSED</b>\n"
            f"<b>{html.escape(label)}</b> (BSE: <code>{html.escape(trade.scrip_code)}</code>)\n"
            f"Reason: <b>{html.escape(trade.exit_reason or 'UNKNOWN')}</b>\n"
            f"Entry: ₹{trade.entry_price:.2f} → Exit: {exit_px} (Qty: {trade.qty})\n"
            f"Gross P&amp;L: {gross}\n"
            f"Net P&amp;L (after {trade.friction_pct:.2f}% friction): <b>{net}</b> ({net_inr})"
        )
        await self.send_message(text, title=f"{prefix}Trade Closed")

    async def notify_summary(
        self,
        title: str,
        scanned: int,
        prefiltered: int,
        parsed: int,
        passed: int,
        rejected: int,
    ) -> None:
        text = (
            f"<b>{html.escape(title)}</b>\n"
            f"Scanned: <b>{scanned}</b>\n"
            f"Pre-filtered: <b>{prefiltered}</b>\n"
            f"Gemini-parsed: <b>{parsed}</b>\n"
            f"Passed: <b>{passed}</b> | Rejected: <b>{rejected}</b>"
        )
        await self.send_message(text, title=title)
