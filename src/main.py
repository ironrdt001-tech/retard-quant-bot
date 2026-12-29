"""CLI entrypoint for the BSE Order-Win Catalyst Paper-Trading Bot."""

from __future__ import annotations

import argparse
import asyncio
import gc
import logging
import signal
from datetime import datetime, time
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from src.config import Settings, get_settings
from src.gatekeeper import Gatekeeper
from src.market_session import (
    is_within_trading_window,
    seconds_until_next_preopen,
    verify_market_open_live,
)
from src.models import RawFiling
from src.news_fetcher import clear_news_cache, fetch_market_news
from src.notifier import Notifier
from src.paper_engine import PaperEngine
from src.parser import CatalystParser
from src.poller import BSEPoller
from src.price_provider import PriceProvider, create_price_provider, get_nifty_change_pct
from src.scheduler import run_scheduler_loop
from src.storage import SQLiteStorage, Storage
from src.telegram_listener import run_telegram_listener

console = Console()
logger = logging.getLogger("bse_catalyst_bot")
IST = ZoneInfo("Asia/Kolkata")


def configure_logging(verbose: bool = False, cloud_mode: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, rich_tracebacks=True, show_path=False)],
    )
    if cloud_mode:
        for noisy in ("httpx", "httpcore", "yfinance", "urllib3"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


async def _process_filing(
    filing: RawFiling,
    mode: str,
    settings: Settings,
    storage: Storage,
    price_provider: PriceProvider,
    parser: CatalystParser,
    gatekeeper: Gatekeeper,
    notifier: Notifier,
    paper_engine: PaperEngine,
    *,
    gemini_cap_notified: set[str] | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[bool, bool]:
    """Process one pre-filtered filing. Returns (was_parsed, gate_passed)."""
    # Pre-check 1: never re-download or double-bill an already-parsed filing
    if storage.has_parsed_event(filing.news_id):
        logger.debug("Skipping already-parsed filing %s", filing.news_id)
        return False, False

    storage.save_filing(filing, mode=mode)

    if not settings.gemini_api_key:
        logger.warning(
            "GEMINI_API_KEY missing; skipping Gemini parse for %s (%s)",
            filing.company_name,
            filing.scrip_code,
        )
        return False, False

    # Pre-check 2: optional daily Gemini API cap per IST date (0 = unlimited)
    current_ist = (now_fn() if now_fn else datetime.now(IST)).astimezone(IST)
    ist_today = current_ist.strftime("%Y-%m-%d")
    if settings.max_gemini_calls_per_day > 0:
        calls_today = storage.get_gemini_calls_count(ist_today)
        if calls_today >= settings.max_gemini_calls_per_day:
            logger.warning(
                "GEMINI_DAILY_CAP reached (%d/%d) — skipping %s (%s)",
                calls_today,
                settings.max_gemini_calls_per_day,
                filing.company_name,
                filing.scrip_code,
            )
            if gemini_cap_notified is None or ist_today not in gemini_cap_notified:
                if gemini_cap_notified is not None:
                    gemini_cap_notified.add(ist_today)
                await notifier.send_message(
                    (
                        f"<b>GEMINI_DAILY_CAP REACHED ({calls_today}/{settings.max_gemini_calls_per_day})</b>\n"
                        f"Skipping further Gemini PDF parses on {ist_today} to protect API credits."
                    ),
                    title="Gemini Daily Cap",
                )
            return False, False

    try:
        storage.record_gemini_call(ist_today, filing.news_id)
        catalyst = await parser.parse_filing(filing)
    except Exception as exc:
        logger.error(
            "Failed to parse filing %s (%s): %s",
            filing.news_id,
            filing.company_name,
            exc,
        )
        return False, False

    quote = await price_provider.get_quote(filing.scrip_code)
    await gatekeeper.ensure_fundamentals(filing.scrip_code, filing.company_name)
    ist_date = (
        filing.disseminated_at.astimezone(IST)
        if filing.disseminated_at.tzinfo is not None
        else filing.disseminated_at.replace(tzinfo=IST)
    ).strftime("%Y-%m-%d")
    already_traded_today = storage.has_passed_or_traded_today(
        filing.scrip_code, ist_date, mode=mode
    )
    nifty_change_pct: float | None = None
    if mode == "live":
        nifty_change_pct = await asyncio.to_thread(get_nifty_change_pct)
    decision = gatekeeper.evaluate(
        filing.scrip_code,
        catalyst,
        quote,
        already_traded_today=already_traded_today,
        nifty_change_pct=nifty_change_pct,
    )
    storage.save_parsed_event(filing.news_id, catalyst, decision, quote)

    fund = gatekeeper.get_fundamentals(filing.scrip_code)
    if decision.passed:
        logger.info(
            "PASSED | %s (%s) | %s | ₹%s Cr",
            filing.company_name,
            filing.scrip_code,
            catalyst.catalyst_type,
            f"{catalyst.order_value_cr:.2f}" if catalyst.order_value_cr else "N/A",
        )
        await notifier.notify_signal_passed(
            filing=filing,
            catalyst=catalyst,
            decision=decision,
            quote=quote,
            ttm_revenue_cr=fund.ttm_revenue_cr if fund else None,
            mode=mode,
        )
        if mode == "live":
            await paper_engine.execute_paper_trade(filing, mode="live")
        return True, True

    logger.info(
        "REJECTED | %s (%s) | %s",
        filing.company_name,
        filing.scrip_code,
        ", ".join(decision.rejection_reasons),
    )
    return True, False


async def run_replay(days: int, limit: int, settings: Settings) -> None:
    storage = SQLiteStorage(settings.db_path)
    poller = BSEPoller(download_folder=settings.download_dir)
    price_provider = create_price_provider(settings)
    parser = CatalystParser(settings)
    gatekeeper = Gatekeeper(settings)
    notifier = Notifier(settings, console=console)
    paper_engine = PaperEngine(settings, price_provider, storage, notifier)

    try:
        console.print(
            f"[bold cyan]Replay Mode[/bold cyan]: fetching up to {limit} pre-filtered "
            f"BSE announcements from the last {days} days..."
        )
        filings, scanned = await poller.fetch_replay_batch(days=days, limit=limit)
        prefiltered = len(filings)
        parsed = 0
        passed = 0
        rejected = 0

        for filing in filings:
            was_parsed, gate_passed = await _process_filing(
                filing=filing,
                mode="replay",
                settings=settings,
                storage=storage,
                price_provider=price_provider,
                parser=parser,
                gatekeeper=gatekeeper,
                notifier=notifier,
                paper_engine=paper_engine,
            )
            if was_parsed:
                parsed += 1
                if gate_passed:
                    passed += 1
                else:
                    rejected += 1

        table = Table(title=f"Replay Summary ({days}d, limit={limit})")
        table.add_column("Metric", style="bold")
        table.add_column("Value", justify="right")
        table.add_row("Scanned", str(scanned))
        table.add_row("Pre-filtered", str(prefiltered))
        table.add_row("Gemini-parsed", str(parsed))
        table.add_row("Passed", f"[green]{passed}[/green]")
        table.add_row("Rejected", f"[yellow]{rejected}[/yellow]")
        table.add_row(
            "Auto-cached Fundamentals",
            str(gatekeeper.fundamentals_manager.auto_cached_count),
        )
        console.print(table)

        await notifier.notify_summary(
            title=f"[REPLAY] Summary ({days}d)",
            scanned=scanned,
            prefiltered=prefiltered,
            parsed=parsed,
            passed=passed,
            rejected=rejected,
        )
    finally:
        await paper_engine.shutdown()
        await parser.aclose()
        await notifier.aclose()
        storage.close()


async def run_live(
    settings: Settings,
    stop_event: asyncio.Event | None = None,
    install_signals: bool = True,
    *,
    now_fn: Callable[[], datetime] | None = None,
    poller: BSEPoller | None = None,
    market_verifier: Callable[..., Any] | None = None,
) -> None:
    if settings.cloud_mode or settings.run_bot_in_app:
        for noisy in ("httpx", "httpcore", "yfinance", "urllib3"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    storage = SQLiteStorage(settings.db_path)
    active_poller = poller or BSEPoller(download_folder=settings.download_dir)
    price_provider = create_price_provider(settings)
    parser = CatalystParser(settings)
    gatekeeper = Gatekeeper(settings)
    notifier = Notifier(settings, console=console)
    paper_engine = PaperEngine(settings, price_provider, storage, notifier)
    verifier = market_verifier or verify_market_open_live
    clock = now_fn or (lambda: datetime.now(IST))

    if stop_event is None:
        stop_event = asyncio.Event()

    if install_signals:
        loop = asyncio.get_running_loop()

        def _request_stop() -> None:
            logger.info("Shutdown signal received; stopping cleanly...")
            stop_event.set()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    loop.add_signal_handler(sig, _request_stop)
                except NotImplementedError:
                    signal.signal(sig, lambda _s, _f: stop_event.set())

    cap_label = (
        f"{settings.max_gemini_calls_per_day}/day"
        if settings.max_gemini_calls_per_day > 0
        else "unlimited"
    )
    logger.info(
        "Live Paper-Trading Mode started (poll=%ss, provider=%s, db=%s, gemini_cap=%s, models=%s)",
        settings.poll_interval_seconds,
        settings.price_provider,
        settings.db_path,
        cap_label,
        ",".join(settings.gemini_model_chain),
    )

    was_open: bool | None = None
    gc_done_for_date: str | None = None
    closed_reason_logged_date: str | None = None
    gemini_cap_notified: set[str] = set()

    # Background scheduled Telegram heartbeats & interactive command listener
    scheduler_task = asyncio.create_task(
        run_scheduler_loop(settings, storage, notifier, stop_event, now_fn=clock)
    )
    listener_task: asyncio.Task[None] | None = None
    if settings.telegram_enabled:
        listener_task = asyncio.create_task(
            run_telegram_listener(settings, storage, notifier, stop_event, now_fn=clock)
        )

    try:
        while not stop_event.is_set():
            now_ist = clock().astimezone(IST)
            ist_date = now_ist.strftime("%Y-%m-%d")

            if not is_within_trading_window(
                now_ist, start_time=time(9, 15), end_time=time(15, 35)
            ):
                if was_open is not False:
                    logger.info(
                        "Market CLOSED (%s IST); pausing all HTTP polling until next pre-open.",
                        now_ist.strftime("%Y-%m-%d %H:%M"),
                    )
                    was_open = False

                if now_ist.time() > time(15, 35) and gc_done_for_date != ist_date:
                    clear_news_cache()
                    gc.collect()
                    gc_done_for_date = ist_date
                    logger.info("Post-close cleanup complete (news cache cleared, gc.collect()).")

                sleep_for = min(300.0, max(30.0, seconds_until_next_preopen(now_ist)))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_for)
                except asyncio.TimeoutError:
                    continue
                break

            is_open, open_reason = await verifier(now=now_ist)
            if not is_open:
                if closed_reason_logged_date != ist_date:
                    logger.info(
                        "Market-open gate blocked polling on %s: %s",
                        ist_date,
                        open_reason,
                    )
                    closed_reason_logged_date = ist_date
                was_open = False
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300.0)
                except asyncio.TimeoutError:
                    continue
                break

            if was_open is not True:
                logger.info("Market OPEN verified (%s); starting live BSE polling.", open_reason)
                was_open = True

            # Free RSS macro headlines (15-min TTL, zero Gemini calls)
            await fetch_market_news(now=now_ist)

            filings, scanned = await active_poller.fetch_live_batch(
                storage=storage, max_pages=2
            )
            logger.debug("Live poll scanned=%d, matched=%d", scanned, len(filings))

            for filing in filings:
                if stop_event.is_set():
                    break
                await _process_filing(
                    filing=filing,
                    mode="live",
                    settings=settings,
                    storage=storage,
                    price_provider=price_provider,
                    parser=parser,
                    gatekeeper=gatekeeper,
                    notifier=notifier,
                    paper_engine=paper_engine,
                    gemini_cap_notified=gemini_cap_notified,
                    now_fn=clock,
                )

            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=float(settings.poll_interval_seconds)
                )
            except asyncio.TimeoutError:
                continue
    finally:
        stop_event.set()
        bg_tasks = [scheduler_task]
        if listener_task is not None:
            bg_tasks.append(listener_task)
        for task in bg_tasks:
            task.cancel()
        await asyncio.gather(*bg_tasks, return_exceptions=True)
        await paper_engine.shutdown()
        await parser.aclose()
        await notifier.aclose()
        storage.close()


def run_report(settings: Settings) -> None:
    storage = SQLiteStorage(settings.db_path)
    try:
        m = storage.get_report_metrics()

        overview = Table(title="BSE Catalyst Paper-Trading Report")
        overview.add_column("Metric", style="bold")
        overview.add_column("Value", justify="right")
        overview.add_row("Total Filings Scanned", str(m["total_filings"]))
        overview.add_row("Total Parsed", str(m["total_parsed"]))
        overview.add_row("Gate Passed", f"[green]{m['total_passed']}[/green]")
        overview.add_row("Gate Rejected", f"[yellow]{m['total_rejected']}[/yellow]")
        overview.add_row("Paper Trades (Total / Open / Closed)", f"{m['total_trades']} / {m['open_trades']} / {m['closed_trades']}")
        overview.add_row("Win Rate (net of friction)", f"{m['win_rate_pct']:.1f}%")
        overview.add_row("Avg Net Return %", f"{m['avg_net_return_pct']:+.2f}%")
        overview.add_row("Total Net P&L (INR)", f"₹{m['total_net_pnl_inr']:+,.2f}")
        console.print(overview)

        rej_table = Table(title="Top Rejection Reasons")
        rej_table.add_column("Reason", style="bold")
        rej_table.add_column("Count", justify="right")
        if m["top_rejection_reasons"]:
            for reason, count in m["top_rejection_reasons"]:
                rej_table.add_row(reason, str(count))
        else:
            rej_table.add_row("(none yet)", "0")
        console.print(rej_table)

        drift_table = Table(title="Average Post-Filing Drift")
        drift_table.add_column("Horizon", style="bold")
        drift_table.add_column("Avg Change %", justify="right")
        drift_table.add_column("Samples", justify="right")
        drift_map = m["avg_drift_by_horizon"]
        for horizon in ("T+15m", "T+1h", "T+2h", "15:15 IST"):
            if horizon in drift_map:
                entry = drift_map[horizon]
                drift_table.add_row(
                    horizon,
                    f"{entry['avg_pct']:+.2f}%",
                    str(entry["count"]),
                )
            else:
                drift_table.add_row(horizon, "N/A", "0")
        console.print(drift_table)
    finally:
        storage.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bse-catalyst-bot",
        description="BSE Order-Win Catalyst Paper-Trading Bot (paper trading only)",
    )
    parser.add_argument(
        "--mode",
        choices=("live", "replay", "report"),
        required=True,
        help="Execution mode: live | replay | report",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=3,
        help="Number of past calendar days to fetch in replay mode (default: 3)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="Max pre-filtered announcements to process in replay mode (default: 25)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    configure_logging(verbose=args.verbose, cloud_mode=settings.cloud_mode)

    if args.mode == "report":
        run_report(settings)
    elif args.mode == "replay":
        asyncio.run(run_replay(days=args.days, limit=args.limit, settings=settings))
    elif args.mode == "live":
        asyncio.run(run_live(settings=settings))


if __name__ == "__main__":
    main()
