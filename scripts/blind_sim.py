"""Reusable isolated zero-lookahead blind simulator for any BSE trading day.

Usage:
    .venv\\Scripts\\python scripts/blind_sim.py --date YYYY-MM-DD

STRICT ISOLATION:
- Opens `data/trades.db` strictly READ-ONLY (`mode=ro`).
- Never modifies `src/`, `tests/`, `.env`, `data/trades.db`, or `data/fundamentals.csv`.
- Caches newly parsed filings & fetched fundamentals ONLY in `data/tmp_sim_cache.json`.
- Sends ZERO Telegram messages.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from bse import BSE
from rich.console import Console
from rich.table import Table

from src.config import get_settings
from src.fundamentals import fetch_yfinance_fundamentals
from src.models import Fundamentals, ParsedCatalyst, RawFiling
from src.parser import CatalystParser
from src.poller import parse_announcement_row, passes_keyword_prefilter

IST = ZoneInfo("Asia/Kolkata")
INTRADAY_START = time(9, 15, 0)
INTRADAY_END = time(15, 10, 0)
EOD_SQUAREOFF = time(15, 15, 0)

DB_URI = "file:data/trades.db?mode=ro"
FUNDAMENTALS_CSV = Path("data/fundamentals.csv")
SYMBOL_CACHE_JSON = Path("data/symbol_cache.json")
TMP_CACHE_JSON = Path("data/tmp_sim_cache.json")

MIN_ORDER_TO_REV_RATIO = 0.10
MIN_AVG_TURNOVER_CR = 2.0
MAX_PRE_MOVE_PCT = 3.5
SYNTHETIC_HALF_SPREAD_PCT = 0.10
FRICTION_ROUNDTRIP_PCT = 0.30
INITIAL_SL_PCT = 2.0
BREAKEVEN_TRIGGER_PCT = 1.0
TRAILING_STOP_PCT = 0.6
CAPITAL_INR = 25000.0

console = Console(width=160)


def load_tmp_cache() -> dict[str, Any]:
    if TMP_CACHE_JSON.exists():
        try:
            data = json.loads(TMP_CACHE_JSON.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("parsed", {})
                data.setdefault("fundamentals", {})
                data.setdefault("symbols", {})
                return data
        except Exception:
            pass
    return {"parsed": {}, "fundamentals": {}, "symbols": {}}


def save_tmp_cache(cache: dict[str, Any]) -> None:
    TMP_CACHE_JSON.parent.mkdir(parents=True, exist_ok=True)
    TMP_CACHE_JSON.write_text(json.dumps(cache, indent=2), encoding="utf-8")


def load_db_parsed() -> dict[str, dict[str, Any]]:
    if not Path("data/trades.db").exists():
        return {}
    conn = sqlite3.connect(DB_URI, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                news_id, catalyst_type, is_binding, order_value_cr,
                execution_timeline_months, client_name, is_related_party,
                confidence, one_line_summary
            FROM parsed_events
            """
        ).fetchall()
        return {
            str(r["news_id"]): {
                "catalyst_type": r["catalyst_type"],
                "is_binding": bool(r["is_binding"]),
                "order_value_cr": r["order_value_cr"],
                "execution_timeline_months": r["execution_timeline_months"],
                "client_name": r["client_name"],
                "is_related_party": bool(r["is_related_party"]),
                "confidence": float(r["confidence"]),
                "one_line_summary": r["one_line_summary"],
            }
            for r in rows
        }
    finally:
        conn.close()


def load_fundamentals_csv() -> dict[str, Fundamentals]:
    out: dict[str, Fundamentals] = {}
    if not FUNDAMENTALS_CSV.exists():
        return out
    with FUNDAMENTALS_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            scrip = str(row.get("scrip_code", "")).strip()
            if not scrip:
                continue
            out[scrip] = Fundamentals(
                scrip_code=scrip,
                symbol=str(row.get("symbol", "")).strip().upper(),
                company_name=str(row.get("company_name", "")).strip(),
                market_cap_cr=float(row["market_cap_cr"]),
                ttm_revenue_cr=float(row["ttm_revenue_cr"]),
                avg_daily_turnover_cr=float(row["avg_daily_turnover_cr"]),
            )
    return out


def load_symbol_cache() -> dict[str, str]:
    if not SYMBOL_CACHE_JSON.exists():
        return {}
    try:
        raw = json.loads(SYMBOL_CACHE_JSON.read_text(encoding="utf-8"))
        return {str(k).strip(): str(v).strip().upper() for k, v in raw.items() if k and v}
    except Exception:
        return {}


def fetch_all_day_filings(
    bse: BSE,
    target_date: date,
) -> tuple[list[RawFiling], int, int]:
    """Fetch ALL pages for `target_date`. Returns (intraday_prefiltered_sorted, total, intraday)."""
    target_dt = datetime(target_date.year, target_date.month, target_date.day, tzinfo=IST)
    all_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    page_no = 1
    total_pages = 1

    while page_no <= total_pages:
        res = bse.announcements(
            page_no=page_no,
            from_date=target_dt,
            to_date=target_dt,
            segment="equity",
        )
        rows = res.get("Table") or []
        if not rows:
            break
        if page_no == 1:
            t1 = res.get("Table1") or []
            if t1 and "ROWCNT" in t1[0]:
                row_cnt = int(t1[0]["ROWCNT"])
                total_pages = max(1, math.ceil(row_cnt / max(len(rows), 1)))
                console.print(
                    f"[cyan]BSE {target_date.isoformat()}[/cyan]: {row_cnt} total announcements across {total_pages} pages"
                )
        all_rows.extend(rows)
        page_no += 1

    total_count = 0
    intraday_count = 0
    matched: list[RawFiling] = []

    for row in all_rows:
        filing = parse_announcement_row(row)
        if filing is None or filing.news_id in seen_ids:
            continue
        seen_ids.add(filing.news_id)
        total_count += 1

        dt_ist = (
            filing.disseminated_at.astimezone(IST)
            if filing.disseminated_at.tzinfo is not None
            else filing.disseminated_at.replace(tzinfo=IST)
        )
        if dt_ist.date() != target_date:
            continue
        if not (INTRADAY_START <= dt_ist.time() <= INTRADAY_END):
            continue
        intraday_count += 1

        if passes_keyword_prefilter(filing.headline, filing.category, filing.subcategory):
            matched.append(filing)

    matched.sort(key=lambda f: f.disseminated_at.astimezone(IST))
    return matched, total_count, intraday_count


def _to_ist_index(df: pd.DataFrame) -> pd.DataFrame:
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC").tz_convert(IST)
    else:
        df.index = df.index.tz_convert(IST)
    return df.sort_index()


def fetch_prev_close_and_intraday(
    symbol: str,
    target_date: date,
    interval: str,
    market_cache: dict[str, tuple[float | None, pd.DataFrame | None]],
) -> tuple[float | None, pd.DataFrame | None]:
    if symbol in market_cache:
        return market_cache[symbol]

    daily_start = (target_date - timedelta(days=10)).isoformat()
    daily_end = target_date.isoformat()
    intraday_start = target_date.isoformat()
    intraday_end = (target_date + timedelta(days=1)).isoformat()

    for suffix in (".NS", ".BO"):
        yf_sym = f"{symbol}{suffix}"
        prev_close: float | None = None
        try:
            daily_df = yf.download(
                yf_sym,
                start=daily_start,
                end=daily_end,
                interval="1d",
                multi_level_index=False,
                progress=False,
                auto_adjust=False,
            )
            if daily_df is not None and not daily_df.empty:
                prior = daily_df[daily_df.index.date < target_date]
                if not prior.empty:
                    prev_close = float(prior["Close"].iloc[-1])
        except Exception:
            pass

        day_df: pd.DataFrame | None = None
        try:
            intra_df = yf.download(
                yf_sym,
                start=intraday_start,
                end=intraday_end,
                interval=interval,
                multi_level_index=False,
                progress=False,
                auto_adjust=False,
            )
            if intra_df is not None and not intra_df.empty:
                intra_df = _to_ist_index(intra_df)
                filtered = intra_df[intra_df.index.date == target_date]
                if not filtered.empty:
                    day_df = filtered
        except Exception:
            pass

        if prev_close is not None or day_df is not None:
            market_cache[symbol] = (prev_close, day_df)
            return prev_close, day_df

    market_cache[symbol] = (None, None)
    return None, None


def resolve_symbol(
    scrip: str,
    fund_map: dict[str, Fundamentals],
    sym_cache: dict[str, str],
    tmp_cache: dict[str, Any],
    bse: BSE,
) -> str | None:
    if scrip in fund_map and fund_map[scrip].symbol:
        return fund_map[scrip].symbol
    if scrip in sym_cache:
        return sym_cache[scrip]
    if scrip in tmp_cache["symbols"]:
        return tmp_cache["symbols"][scrip] or None
    try:
        sym = str(bse.getScripName(scrip)).strip().upper()
        if sym:
            tmp_cache["symbols"][scrip] = sym
            save_tmp_cache(tmp_cache)
            return sym
    except Exception:
        pass
    tmp_cache["symbols"][scrip] = ""
    save_tmp_cache(tmp_cache)
    return None


async def run_simulation(target_date: date) -> None:
    days_ago = (datetime.now(IST).date() - target_date).days
    interval = "1m" if days_ago <= 7 else "5m"
    console.print(
        f"[bold cyan]Blind Simulation[/bold cyan]: date={target_date.isoformat()} "
        f"(days_ago={days_ago}, interval={interval})"
    )

    settings = get_settings()
    bse = BSE(download_folder=settings.download_dir)
    parser = CatalystParser(settings)

    tmp_cache = load_tmp_cache()
    db_parsed = load_db_parsed()
    fund_map = load_fundamentals_csv()
    sym_cache = load_symbol_cache()

    try:
        matched_filings, total_count, intraday_count = await asyncio.to_thread(
            fetch_all_day_filings, bse, target_date
        )
        prefiltered_count = len(matched_filings)
        console.print(
            f"[cyan]Funnel so far[/cyan]: total={total_count} -> "
            f"intraday(09:15-15:10)={intraday_count} -> prefiltered={prefiltered_count}"
        )

        parsed_by_id: dict[str, ParsedCatalyst] = {}
        gemini_calls = 0
        parse_errors = 0

        for idx, filing in enumerate(matched_filings, 1):
            nid = filing.news_id
            if nid in db_parsed:
                parsed_by_id[nid] = ParsedCatalyst.model_validate(db_parsed[nid])
                continue
            if nid in tmp_cache["parsed"]:
                parsed_by_id[nid] = ParsedCatalyst.model_validate(tmp_cache["parsed"][nid])
                continue

            console.print(
                f"  [{idx}/{prefiltered_count}] Gemini parsing {filing.company_name} ({filing.scrip_code})..."
            )
            try:
                catalyst = await parser.parse_filing(filing)
                gemini_calls += 1
                parsed_by_id[nid] = catalyst
                tmp_cache["parsed"][nid] = catalyst.model_dump()
                save_tmp_cache(tmp_cache)
            except Exception as exc:
                parse_errors += 1
                console.print(f"  [red]Parse failed for {nid}: {exc}[/red]")

        console.print(
            f"[cyan]Parsing complete[/cyan]: parsed={len(parsed_by_id)} "
            f"(new Gemini calls={gemini_calls}, errors={parse_errors})"
        )

        traded_scrips_today: set[str] = set()
        market_cache: dict[str, tuple[float | None, pd.DataFrame | None]] = {}
        non_noise_rows: list[dict[str, Any]] = []
        trade_rows: list[dict[str, Any]] = []

        for filing in matched_filings:
            catalyst = parsed_by_id.get(filing.news_id)
            if catalyst is None or catalyst.catalyst_type == "NOISE":
                continue

            scrip = str(filing.scrip_code).strip()
            dt_ist = filing.disseminated_at.astimezone(IST)

            fund = fund_map.get(scrip)
            if fund is None and scrip in tmp_cache["fundamentals"]:
                raw_f = tmp_cache["fundamentals"][scrip]
                fund = Fundamentals.model_validate(raw_f) if raw_f else None
            symbol = (fund.symbol if fund else None) or resolve_symbol(
                scrip, fund_map, sym_cache, tmp_cache, bse
            )
            if fund is None and symbol and scrip not in tmp_cache["fundamentals"]:
                fetched = await asyncio.to_thread(
                    fetch_yfinance_fundamentals,
                    symbol,
                    scrip,
                    filing.company_name,
                )
                tmp_cache["fundamentals"][scrip] = fetched.model_dump() if fetched else None
                save_tmp_cache(tmp_cache)
                fund = fetched

            reasons: list[str] = []
            if scrip in traded_scrips_today:
                reasons.append("DUPLICATE_SCRIP_TODAY")
            if catalyst.catalyst_type != "ORDER_WIN":
                reasons.append("NOT_ORDER_WIN")
            if not catalyst.is_binding:
                reasons.append("NON_BINDING")
            if catalyst.is_related_party:
                reasons.append("RELATED_PARTY")
            has_val = catalyst.order_value_cr is not None and catalyst.order_value_cr > 0
            if not has_val:
                reasons.append("NO_ORDER_VALUE")

            timeline_mo = catalyst.execution_timeline_months
            timeline_str = f"{timeline_mo}" if timeline_mo is not None else "—"
            ann_ratio_str = "N/A"
            if fund is None:
                reasons.append("MISSING_FUNDAMENTALS")
            else:
                if has_val and fund.ttm_revenue_cr > 0:
                    effective_order_cr = catalyst.order_value_cr  # type: ignore[assignment]
                    if timeline_mo is not None and timeline_mo > 12:
                        effective_order_cr = catalyst.order_value_cr / (timeline_mo / 12.0)  # type: ignore[operator]
                    ratio = effective_order_cr / fund.ttm_revenue_cr
                    ann_ratio_str = f"{ratio * 100:.1f}%"
                    if ratio < MIN_ORDER_TO_REV_RATIO:
                        reasons.append("SMALL_ORDER_RATIO")
                if fund.avg_daily_turnover_cr < MIN_AVG_TURNOVER_CR:
                    reasons.append("LOW_LIQUIDITY")

            pre_move_str = "N/A"
            day_df: pd.DataFrame | None = None
            if symbol:
                prev_day_close, day_df = await asyncio.to_thread(
                    fetch_prev_close_and_intraday,
                    symbol,
                    target_date,
                    interval,
                    market_cache,
                )
                if day_df is not None and not day_df.empty and prev_day_close and prev_day_close > 0:
                    at_or_before = day_df[day_df.index <= dt_ist]
                    ref_px = (
                        float(at_or_before["Close"].iloc[-1])
                        if not at_or_before.empty
                        else float(day_df["Open"].iloc[0])
                    )
                    pre_move_pct = ((ref_px - prev_day_close) / prev_day_close) * 100.0
                    pre_move_str = f"{pre_move_pct:+.2f}%"
                    if pre_move_pct > MAX_PRE_MOVE_PCT:
                        reasons.append("ALREADY_PUMPED")

            passed = len(reasons) == 0
            order_str = (
                f"₹{catalyst.order_value_cr:.2f}"
                if catalyst.order_value_cr is not None
                else "N/A"
            )
            non_noise_rows.append(
                {
                    "time": dt_ist.strftime("%H:%M:%S"),
                    "company": filing.company_name[:30],
                    "catalyst": catalyst.catalyst_type,
                    "order_cr": order_str,
                    "timeline": timeline_str,
                    "ann_ratio": ann_ratio_str,
                    "pre_move": pre_move_str,
                    "status": "PASS" if passed else "REJECT",
                    "reasons": ", ".join(reasons) if reasons else "—",
                }
            )

            if not passed:
                continue

            if day_df is None or day_df.empty:
                non_noise_rows[-1]["status"] = "NO_DATA"
                non_noise_rows[-1]["reasons"] = f"NO_{interval.upper()}_DATA"
                continue

            after_df = day_df[day_df.index > dt_ist]
            if after_df.empty:
                non_noise_rows[-1]["status"] = "NO_BAR"
                non_noise_rows[-1]["reasons"] = "NO_ENTRY_BAR"
                continue

            traded_scrips_today.add(scrip)
            entry_ts = after_df.index[0]
            entry_bar = after_df.iloc[0]
            entry_price = float(entry_bar["Open"]) * (1.0 + SYNTHETIC_HALF_SPREAD_PCT / 100.0)
            qty = int(CAPITAL_INR // entry_price)
            if qty <= 0:
                continue

            peak_price = entry_price
            active_stop = entry_price * (1.0 - INITIAL_SL_PCT / 100.0)
            exit_ts = entry_ts
            exit_price = float(entry_bar["Close"]) * (1.0 - SYNTHETIC_HALF_SPREAD_PCT / 100.0)
            exit_reason = "EOD_SQUAREOFF"

            sim_df = day_df[(day_df.index > entry_ts) & (day_df.index.time <= EOD_SQUAREOFF)]
            for ts, bar in sim_df.iterrows():
                low_px = float(bar["Low"])
                high_px = float(bar["High"])
                close_px = float(bar["Close"])

                if low_px <= active_stop:
                    exit_ts = ts
                    exit_price = active_stop * (1.0 - SYNTHETIC_HALF_SPREAD_PCT / 100.0)
                    exit_reason = "TRAILING_STOP" if active_stop >= entry_price else "HARD_SL"
                    break

                if high_px > peak_price:
                    peak_price = high_px
                if (peak_price - entry_price) / entry_price >= BREAKEVEN_TRIGGER_PCT / 100.0:
                    trail = peak_price * (1.0 - TRAILING_STOP_PCT / 100.0)
                    active_stop = max(active_stop, entry_price, trail)

                exit_ts = ts
                exit_price = close_px * (1.0 - SYNTHETIC_HALF_SPREAD_PCT / 100.0)
                exit_reason = "EOD_SQUAREOFF"

            gross_pct = ((exit_price - entry_price) / entry_price) * 100.0
            net_pct = gross_pct - FRICTION_ROUNDTRIP_PCT
            net_inr = (qty * entry_price) * (net_pct / 100.0)

            def drift(delta: timedelta | None = None, at_time: time | None = None) -> str:
                if at_time is not None:
                    sub = day_df[day_df.index.time >= at_time]
                else:
                    assert delta is not None
                    sub = day_df[day_df.index >= entry_ts + delta]
                if sub.empty:
                    return "N/A"
                px = float(sub.iloc[0]["Close"])
                return f"{((px - entry_price) / entry_price) * 100.0:+.2f}%"

            trade_rows.append(
                {
                    "company": filing.company_name[:26],
                    "entry": f"{entry_ts.strftime('%H:%M')} @ ₹{entry_price:.2f}",
                    "exit": f"{exit_ts.strftime('%H:%M')} @ ₹{exit_price:.2f}",
                    "reason": exit_reason,
                    "gross_pct": gross_pct,
                    "net_pct": net_pct,
                    "net_inr": net_inr,
                    "d_15m": drift(delta=timedelta(minutes=15)),
                    "d_1h": drift(delta=timedelta(hours=1)),
                    "d_2h": drift(delta=timedelta(hours=2)),
                    "d_eod": drift(at_time=EOD_SQUAREOFF),
                }
            )

        # Print Funnel
        funnel = Table(title=f"{target_date.isoformat()} Intraday Blind Simulation Funnel ({interval})")
        funnel.add_column("Stage", style="bold")
        funnel.add_column("Count", justify="right")
        funnel.add_row(f"Total {target_date.isoformat()} BSE Filings", str(total_count))
        funnel.add_row("Intraday (09:15–15:10 IST)", str(intraday_count))
        funnel.add_row("Keyword Pre-Filtered", str(prefiltered_count))
        funnel.add_row("Gemini Parsed (incl. cached)", str(len(parsed_by_id)))
        funnel.add_row("Non-Noise Candidates", str(len(non_noise_rows)))
        funnel.add_row("Passed Blind Gate", f"[green]{len(trade_rows)}[/green]")
        console.print(funnel)

        # Table 1
        t1 = Table(title=f"Table 1: {target_date.isoformat()} Intraday Non-Noise Candidates")
        t1.add_column("Time", style="cyan", no_wrap=True)
        t1.add_column("Company", style="bold", no_wrap=True)
        t1.add_column("Catalyst", no_wrap=True)
        t1.add_column("Order Cr", justify="right", no_wrap=True)
        t1.add_column("Mo", justify="right", no_wrap=True)
        t1.add_column("Ann Rev%", justify="right", no_wrap=True)
        t1.add_column("Pre-Move", justify="right", no_wrap=True)
        t1.add_column("Gate", no_wrap=True)
        t1.add_column("Reasons")
        if non_noise_rows:
            for r in non_noise_rows:
                st = "[green]PASS[/green]" if r["status"] == "PASS" else f"[yellow]{r['status']}[/yellow]"
                t1.add_row(
                    r["time"],
                    r["company"],
                    r["catalyst"],
                    r["order_cr"],
                    r["timeline"],
                    r["ann_ratio"],
                    r["pre_move"],
                    st,
                    r["reasons"],
                )
        else:
            t1.add_row("-", "(no non-noise intraday candidates)", "-", "-", "-", "-", "-", "-", "-")
        console.print(t1)

        # Table 2
        t2 = Table(
            title=f"Table 2: Simulated Intraday Trades ({interval} Bar-by-Bar, Pessimistic, 0.30% Friction)"
        )
        t2.add_column("Company", style="bold", no_wrap=True)
        t2.add_column("Entry", no_wrap=True)
        t2.add_column("Exit", no_wrap=True)
        t2.add_column("Reason", no_wrap=True)
        t2.add_column("Gross %", justify="right", no_wrap=True)
        t2.add_column("Net %", justify="right", no_wrap=True)
        t2.add_column("Net ₹", justify="right", no_wrap=True)
        t2.add_column("T+15m", justify="right", no_wrap=True)
        t2.add_column("T+1h", justify="right", no_wrap=True)
        t2.add_column("T+2h", justify="right", no_wrap=True)
        t2.add_column("15:15", justify="right", no_wrap=True)
        if trade_rows:
            for tr in trade_rows:
                col = "green" if tr["net_pct"] > 0 else "red"
                t2.add_row(
                    tr["company"],
                    tr["entry"],
                    tr["exit"],
                    tr["reason"],
                    f"{tr['gross_pct']:+.2f}%",
                    f"[{col}]{tr['net_pct']:+.2f}%[/{col}]",
                    f"[{col}]₹{tr['net_inr']:+,.2f}[/{col}]",
                    tr["d_15m"],
                    tr["d_1h"],
                    tr["d_2h"],
                    tr["d_eod"],
                )
        else:
            t2.add_row("(no trades passed blind gate)", "-", "-", "-", "-", "-", "-", "-", "-", "-", "-")
        console.print(t2)

        n = len(trade_rows)
        wins = sum(1 for tr in trade_rows if tr["net_pct"] > 0)
        wr = (wins / n * 100.0) if n > 0 else 0.0
        avg_net = (sum(tr["net_pct"] for tr in trade_rows) / n) if n > 0 else 0.0
        tot_inr = sum(tr["net_inr"] for tr in trade_rows)

        sm = Table(title=f"{target_date.isoformat()} Blind Simulation Summary")
        sm.add_column("Metric", style="bold")
        sm.add_column("Value", justify="right")
        sm.add_row("Trades Taken", str(n))
        sm.add_row("Win Rate (net of 0.30% friction)", f"{wr:.1f}% ({wins}/{n})")
        sm.add_row("Avg Net Return %", f"{avg_net:+.2f}%")
        sm.add_row("Total Net P&L (INR)", f"₹{tot_inr:+,.2f}")
        console.print(sm)
    finally:
        await parser.aclose()


def main() -> None:
    ap = argparse.ArgumentParser(description="Isolated zero-lookahead BSE blind simulator")
    ap.add_argument("--date", required=True, help="Target trading date (YYYY-MM-DD)")
    args = ap.parse_args()
    target_date = date.fromisoformat(args.date)
    asyncio.run(run_simulation(target_date))


if __name__ == "__main__":
    main()
