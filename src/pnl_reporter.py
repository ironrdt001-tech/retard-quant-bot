"""Rolling 24H / 7D / 30D / LIFETIME PnL reporter strictly over mode='live' trades."""

from __future__ import annotations

import html
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

LIFETIME_REPLY_MARKUP: dict[str, Any] = {
    "inline_keyboard": [
        [{"text": "📊 Lifetime PnL", "callback_data": "pnl_lifetime"}]
    ]
}


def _to_ist_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(IST) if value.tzinfo else value.replace(tzinfo=IST)
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
        return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
    except ValueError:
        return None


def _window_stats(trades: list[dict[str, Any]], base_capital_inr: float) -> dict[str, Any]:
    count = len(trades)
    net_pnl_inr = sum(float(t.get("net_pnl_inr") or 0.0) for t in trades)
    wins = sum(1 for t in trades if float(t.get("net_pnl_inr") or 0.0) > 0)
    win_rate_pct = (wins / count * 100.0) if count > 0 else 0.0
    net_return_pct = (net_pnl_inr / base_capital_inr * 100.0) if base_capital_inr > 0 else 0.0
    return {
        "net_pnl_inr": round(net_pnl_inr, 2),
        "net_return_pct": round(net_return_pct, 2),
        "trades": count,
        "wins": wins,
        "win_rate_pct": round(win_rate_pct, 2),
    }


def _format_trade_brief(trade: dict[str, Any] | None) -> dict[str, Any] | None:
    if trade is None:
        return None
    return {
        "scrip_code": str(trade.get("scrip_code") or ""),
        "company_name": str(trade.get("company_name") or trade.get("scrip_code") or ""),
        "net_pnl_inr": round(float(trade.get("net_pnl_inr") or 0.0), 2),
        "net_pnl_pct": round(float(trade.get("net_pnl_pct") or 0.0), 2),
        "exit_reason": str(trade.get("exit_reason") or ""),
    }


def compute_pnl_from_trades(
    closed_trades: list[dict[str, Any]],
    open_trades: list[dict[str, Any]],
    base_capital_inr: float = 25000.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute 24h, 7d, 30d, and lifetime metrics from already-filtered live trades."""
    now_ist = _to_ist_dt(now) or datetime.now(IST)

    # Filter defensively to mode='live' if present on records
    live_closed = [
        t for t in closed_trades if str(t.get("mode", "live")).lower() == "live"
    ]
    live_open = [
        t for t in open_trades if str(t.get("mode", "live")).lower() == "live"
    ]

    # Sort closed trades chronologically by exit_time (fallback entry_time)
    def _sort_key(t: dict[str, Any]) -> datetime:
        return (
            _to_ist_dt(t.get("exit_time"))
            or _to_ist_dt(t.get("entry_time"))
            or datetime.min.replace(tzinfo=IST)
        )

    live_closed.sort(key=_sort_key)

    cut_24h = now_ist - timedelta(hours=24)
    cut_7d = now_ist - timedelta(days=7)
    cut_30d = now_ist - timedelta(days=30)

    t_24h = [t for t in live_closed if _sort_key(t) >= cut_24h]
    t_7d = [t for t in live_closed if _sort_key(t) >= cut_7d]
    t_30d = [t for t in live_closed if _sort_key(t) >= cut_30d]

    life = _window_stats(live_closed, base_capital_inr)

    # Lifetime extras: avg winner/loser %, best/worst trade, max drawdown %
    winners_pct = [
        float(t["net_pnl_pct"])
        for t in live_closed
        if t.get("net_pnl_pct") is not None and float(t["net_pnl_inr"] or 0.0) > 0
    ]
    losers_pct = [
        float(t["net_pnl_pct"])
        for t in live_closed
        if t.get("net_pnl_pct") is not None and float(t["net_pnl_inr"] or 0.0) <= 0
    ]
    avg_winner_pct = round(sum(winners_pct) / len(winners_pct), 2) if winners_pct else 0.0
    avg_loser_pct = round(sum(losers_pct) / len(losers_pct), 2) if losers_pct else 0.0

    best_trade = (
        max(live_closed, key=lambda t: float(t.get("net_pnl_inr") or 0.0))
        if live_closed
        else None
    )
    worst_trade = (
        min(live_closed, key=lambda t: float(t.get("net_pnl_inr") or 0.0))
        if live_closed
        else None
    )

    # Equity-curve max drawdown (%)
    equity = base_capital_inr
    peak_equity = base_capital_inr
    max_dd_pct = 0.0
    for t in live_closed:
        equity += float(t.get("net_pnl_inr") or 0.0)
        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > 0:
            dd_pct = ((peak_equity - equity) / peak_equity) * 100.0
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

    first_trade_dt = (
        _to_ist_dt(live_closed[0].get("entry_time")) if live_closed else None
    )

    life.update(
        {
            "avg_winner_pct": avg_winner_pct,
            "avg_loser_pct": avg_loser_pct,
            "best_trade": _format_trade_brief(best_trade),
            "worst_trade": _format_trade_brief(worst_trade),
            "max_drawdown_pct": round(max_dd_pct, 2),
            "first_trade_at": (
                first_trade_dt.strftime("%Y-%m-%d %H:%M IST") if first_trade_dt else None
            ),
        }
    )

    deployed = sum(
        float(t.get("entry_price") or 0.0) * int(t.get("qty") or 0)
        for t in live_open
    )
    equity_inr = base_capital_inr + life["net_pnl_inr"]
    cash_inr = max(0.0, equity_inr - deployed)

    return {
        "24h": _window_stats(t_24h, base_capital_inr),
        "7d": _window_stats(t_7d, base_capital_inr),
        "30d": _window_stats(t_30d, base_capital_inr),
        "lifetime": life,
        "base_capital_inr": round(base_capital_inr, 2),
        "equity_inr": round(equity_inr, 2),
        "deployed_capital_inr": round(deployed, 2),
        "available_cash_inr": round(cash_inr, 2),
        "open_positions": len(live_open),
        "computed_at": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
    }


def get_pnl_report_from_db(
    db_path: str | Path,
    base_capital_inr: float = 25000.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read live trades strictly read-only from SQLite and return PnL report."""
    path = Path(db_path)
    if not path.exists():
        return compute_pnl_from_trades([], [], base_capital_inr=base_capital_inr, now=now)

    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                t.trade_id, t.news_id, t.scrip_code, t.mode,
                t.entry_time, t.entry_price, t.qty,
                t.exit_time, t.exit_price, t.exit_reason,
                t.gross_pnl_pct, t.friction_pct, t.net_pnl_pct, t.net_pnl_inr,
                t.status, f.company_name
            FROM paper_trades t
            LEFT JOIN filings f ON t.news_id = f.news_id
            WHERE t.mode = 'live'
            ORDER BY t.entry_time ASC
            """
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()

    closed = [dict(r) for r in rows if str(r["status"]).upper() == "CLOSED"]
    opened = [dict(r) for r in rows if str(r["status"]).upper() == "OPEN"]
    return compute_pnl_from_trades(
        closed, opened, base_capital_inr=base_capital_inr, now=now
    )


def format_alive_status_html(
    *,
    now_ist: datetime,
    market_state: str,
    nifty_change_pct: float | None,
    filings_today: int,
    open_positions: int,
    equity_inr: float,
    is_working_day: bool = True,
) -> str:
    """Format concise hourly / on-demand ALIVE heartbeat HTML message."""
    dt = _to_ist_dt(now_ist) or datetime.now(IST)
    nifty_str = f"{nifty_change_pct:+.2f}%" if nifty_change_pct is not None else "N/A"
    if not is_working_day:
        return (
            f"<b>ALIVE — Market Closed [Weekend/Holiday]</b>\n"
            f"Time: <code>{dt.strftime('%Y-%m-%d %H:%M IST')}</code>\n"
            f"State: <b>{html.escape(market_state)}</b> (BSE polling paused)\n"
            f"Open Positions: <b>{open_positions}</b> | Equity: <b>₹{equity_inr:,.2f}</b>"
        )
    return (
        f"<b>ALIVE — BSE Catalyst Bot</b>\n"
        f"Time: <code>{dt.strftime('%Y-%m-%d %H:%M IST')}</code>\n"
        f"Market: <b>{html.escape(market_state)}</b> | Nifty 50: <b>{nifty_str}</b>\n"
        f"Filings Today: <b>{filings_today}</b> | Open Positions: <b>{open_positions}</b>\n"
        f"Equity: <b>₹{equity_inr:,.2f}</b>"
    )


def _fmt_window_line(label: str, w: dict[str, Any]) -> str:
    return (
        f"<b>{label}:</b> ₹{w['net_pnl_inr']:+,.2f} ({w['net_return_pct']:+.2f}%) | "
        f"{w['trades']} trades | WR {w['win_rate_pct']:.1f}%"
    )


def format_daily_pnl_html(
    report: dict[str, Any],
    *,
    header: str = "END-OF-DAY PnL SUMMARY (15:30 IST)",
) -> str:
    """Format the 15:30 IST 24H / 7D / 30D PnL summary HTML message."""
    return (
        f"<b>{html.escape(header)}</b>\n"
        f"{_fmt_window_line('24H', report['24h'])}\n"
        f"{_fmt_window_line('7D ', report['7d'])}\n"
        f"{_fmt_window_line('30D', report['30d'])}\n"
        f"Equity: <b>₹{report['equity_inr']:,.2f}</b> | "
        f"Cash: <b>₹{report['available_cash_inr']:,.2f}</b> | "
        f"Open: <b>{report['open_positions']}</b>"
    )


def format_lifetime_pnl_html(report: dict[str, Any]) -> str:
    """Format the full interactive Lifetime PnL breakdown HTML message."""
    life = report["lifetime"]
    best = life.get("best_trade")
    worst = life.get("worst_trade")
    best_str = (
        f"{html.escape(best['company_name'])} (₹{best['net_pnl_inr']:+,.2f} / {best['net_pnl_pct']:+.2f}%)"
        if best
        else "—"
    )
    worst_str = (
        f"{html.escape(worst['company_name'])} (₹{worst['net_pnl_inr']:+,.2f} / {worst['net_pnl_pct']:+.2f}%)"
        if worst
        else "—"
    )
    since = life.get("first_trade_at") or "No live closed trades yet"
    return (
        f"<b>📊 LIFETIME PnL (mode=live)</b>\n"
        f"Since: <code>{html.escape(since)}</code>\n"
        f"Net PnL: <b>₹{life['net_pnl_inr']:+,.2f}</b> (<b>{life['net_return_pct']:+.2f}%</b> vs ₹{report['base_capital_inr']:,.0f})\n"
        f"Closed Trades: <b>{life['trades']}</b> | Win Rate: <b>{life['win_rate_pct']:.1f}%</b>\n"
        f"Avg Winner: <b>{life['avg_winner_pct']:+.2f}%</b> | Avg Loser: <b>{life['avg_loser_pct']:+.2f}%</b>\n"
        f"Best: {best_str}\n"
        f"Worst: {worst_str}\n"
        f"Max Drawdown: <b>{life['max_drawdown_pct']:.2f}%</b>\n"
        f"Equity: <b>₹{report['equity_inr']:,.2f}</b> | Cash: <b>₹{report['available_cash_inr']:,.2f}</b>"
    )
