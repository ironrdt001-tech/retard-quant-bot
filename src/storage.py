"""Abstract Storage interface and SQLite repository implementation."""

from __future__ import annotations

import json
import sqlite3
from abc import ABC, abstractmethod
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.models import (
    GateDecision,
    PaperTrade,
    ParsedCatalyst,
    PriceSnapshot,
    Quote,
    RawFiling,
)


class Storage(ABC):
    """Swappable persistence interface (SQLite today, Postgres/Supabase later)."""

    @abstractmethod
    def initialize(self) -> None:
        """Create tables/indexes if they do not exist."""

    @abstractmethod
    def has_filing(self, news_id: str) -> bool:
        """Return True if a filing with this news_id is already stored."""

    @abstractmethod
    def has_parsed_event(self, news_id: str) -> bool:
        """Return True if a parsed_events row already exists for this news_id."""

    @abstractmethod
    def get_gemini_calls_count(self, ist_date: str) -> int:
        """Return number of Gemini API calls recorded on `ist_date` (YYYY-MM-DD)."""

    @abstractmethod
    def record_gemini_call(self, ist_date: str, news_id: str) -> int:
        """Record a Gemini API call for `ist_date` and return updated daily count."""

    @abstractmethod
    def has_notification(self, notif_key: str) -> bool:
        """Return True if a scheduled notification key was already sent."""

    @abstractmethod
    def record_notification(
        self, notif_key: str, sent_at: datetime | None = None
    ) -> None:
        """Persist a sent scheduled notification key to prevent duplicates."""

    @abstractmethod
    def count_filings_on_date(self, ist_date: str, mode: str = "live") -> int:
        """Return count of filings disseminated on `ist_date` (YYYY-MM-DD) for `mode`."""

    @abstractmethod
    def has_passed_or_traded_today(
        self,
        scrip_code: str,
        ist_date: str,
        mode: str = "live",
    ) -> bool:
        """Return True if scrip_code already passed the gate or opened a trade on ist_date in the same mode."""

    @abstractmethod
    def save_filing(
        self,
        filing: RawFiling,
        mode: str,
        detected_at: datetime | None = None,
    ) -> None:
        """Persist a raw BSE filing."""

    @abstractmethod
    def save_parsed_event(
        self,
        news_id: str,
        catalyst: ParsedCatalyst,
        decision: GateDecision,
        quote: Quote | None = None,
    ) -> None:
        """Persist parsed catalyst details and gatekeeper decision."""

    @abstractmethod
    def save_paper_trade(self, trade: PaperTrade) -> None:
        """Insert or update a paper trade record."""

    @abstractmethod
    def save_price_snapshot(self, snapshot: PriceSnapshot) -> None:
        """Insert a post-filing drift snapshot."""

    @abstractmethod
    def get_report_metrics(self) -> dict[str, Any]:
        """Compute summary metrics for CLI performance reporting."""

    @abstractmethod
    def get_wallet_state(self, mode: str = "live") -> tuple[float, float, int]:
        """Return (realized_net_pnl_inr, deployed_open_capital_inr, open_trade_count) for mode."""

    @abstractmethod
    def close(self) -> None:
        """Close underlying database connections."""


class SQLiteStorage(Storage):
    """SQLite-backed Storage repository."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.initialize()

    def initialize(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS filings (
                    news_id TEXT PRIMARY KEY,
                    scrip_code TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    headline TEXT NOT NULL,
                    category TEXT,
                    disseminated_at TEXT NOT NULL,
                    pdf_url TEXT,
                    mode TEXT NOT NULL,
                    detected_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS parsed_events (
                    news_id TEXT PRIMARY KEY,
                    catalyst_type TEXT NOT NULL,
                    is_binding INTEGER NOT NULL,
                    order_value_cr REAL,
                    execution_timeline_months INTEGER,
                    client_name TEXT,
                    is_related_party INTEGER NOT NULL,
                    confidence REAL NOT NULL,
                    one_line_summary TEXT NOT NULL,
                    gate_passed INTEGER NOT NULL,
                    rejection_reasons_json TEXT NOT NULL,
                    order_to_rev_ratio REAL,
                    quote_at_detection_json TEXT,
                    FOREIGN KEY (news_id) REFERENCES filings (news_id)
                );

                CREATE TABLE IF NOT EXISTS paper_trades (
                    trade_id TEXT PRIMARY KEY,
                    news_id TEXT NOT NULL,
                    scrip_code TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    entry_time TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    qty INTEGER NOT NULL,
                    exit_time TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    gross_pnl_pct REAL,
                    friction_pct REAL NOT NULL,
                    net_pnl_pct REAL,
                    net_pnl_inr REAL,
                    status TEXT NOT NULL,
                    FOREIGN KEY (news_id) REFERENCES filings (news_id)
                );

                CREATE TABLE IF NOT EXISTS price_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    news_id TEXT NOT NULL,
                    scrip_code TEXT NOT NULL,
                    horizon_label TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    ltp REAL NOT NULL,
                    change_from_entry_pct REAL,
                    FOREIGN KEY (news_id) REFERENCES filings (news_id)
                );

                CREATE TABLE IF NOT EXISTS gemini_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ist_date TEXT NOT NULL,
                    news_id TEXT NOT NULL,
                    called_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sent_notifications (
                    notif_key TEXT PRIMARY KEY,
                    sent_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_filings_scrip ON filings (scrip_code);
                CREATE INDEX IF NOT EXISTS idx_trades_status ON paper_trades (status);
                CREATE INDEX IF NOT EXISTS idx_snapshots_news ON price_snapshots (news_id);
                CREATE INDEX IF NOT EXISTS idx_gemini_usage_date ON gemini_usage (ist_date);
                """
            )

    def has_filing(self, news_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM filings WHERE news_id = ?", (news_id,)
        ).fetchone()
        return row is not None

    def has_parsed_event(self, news_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM parsed_events WHERE news_id = ?", (news_id,)
        ).fetchone()
        return row is not None

    def get_gemini_calls_count(self, ist_date: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM gemini_usage WHERE ist_date = ?", (ist_date,)
        ).fetchone()
        return int(row[0] or 0)

    def record_gemini_call(self, ist_date: str, news_id: str) -> int:
        now_utc = datetime.now(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO gemini_usage (ist_date, news_id, called_at) VALUES (?, ?, ?)",
                (ist_date, news_id, now_utc),
            )
        return self.get_gemini_calls_count(ist_date)

    def has_notification(self, notif_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sent_notifications WHERE notif_key = ?", (notif_key,)
        ).fetchone()
        return row is not None

    def record_notification(
        self, notif_key: str, sent_at: datetime | None = None
    ) -> None:
        ts = (sent_at or datetime.now(timezone.utc)).isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO sent_notifications (notif_key, sent_at) VALUES (?, ?)",
                (notif_key, ts),
            )

    def count_filings_on_date(self, ist_date: str, mode: str = "live") -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM filings WHERE mode = ? AND disseminated_at LIKE ?",
            (mode, f"{ist_date}%"),
        ).fetchone()
        return int(row[0] or 0)

    def has_passed_or_traded_today(
        self,
        scrip_code: str,
        ist_date: str,
        mode: str = "live",
    ) -> bool:
        scrip = str(scrip_code).strip()
        prefix = f"{ist_date}%"
        passed_row = self._conn.execute(
            """
            SELECT 1
            FROM parsed_events p
            JOIN filings f ON p.news_id = f.news_id
            WHERE f.scrip_code = ?
              AND p.gate_passed = 1
              AND f.disseminated_at LIKE ?
              AND f.mode = ?
            LIMIT 1
            """,
            (scrip, prefix, mode),
        ).fetchone()
        if passed_row is not None:
            return True

        trade_row = self._conn.execute(
            """
            SELECT 1
            FROM paper_trades
            WHERE scrip_code = ?
              AND entry_time LIKE ?
              AND mode = ?
            LIMIT 1
            """,
            (scrip, prefix, mode),
        ).fetchone()
        return trade_row is not None

    def save_filing(
        self,
        filing: RawFiling,
        mode: str,
        detected_at: datetime | None = None,
    ) -> None:
        ts = detected_at or datetime.now(timezone.utc)
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO filings (
                    news_id, scrip_code, company_name, headline, category,
                    disseminated_at, pdf_url, mode, detected_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    filing.news_id,
                    filing.scrip_code,
                    filing.company_name,
                    filing.headline,
                    filing.category,
                    filing.disseminated_at.isoformat(),
                    filing.pdf_url,
                    mode,
                    ts.isoformat(),
                ),
            )

    def save_parsed_event(
        self,
        news_id: str,
        catalyst: ParsedCatalyst,
        decision: GateDecision,
        quote: Quote | None = None,
    ) -> None:
        quote_json = quote.model_dump_json() if quote is not None else None
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO parsed_events (
                    news_id, catalyst_type, is_binding, order_value_cr,
                    execution_timeline_months, client_name, is_related_party,
                    confidence, one_line_summary, gate_passed,
                    rejection_reasons_json, order_to_rev_ratio, quote_at_detection_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    news_id,
                    catalyst.catalyst_type,
                    int(catalyst.is_binding),
                    catalyst.order_value_cr,
                    catalyst.execution_timeline_months,
                    catalyst.client_name,
                    int(catalyst.is_related_party),
                    catalyst.confidence,
                    catalyst.one_line_summary,
                    int(decision.passed),
                    json.dumps(decision.rejection_reasons),
                    decision.order_to_rev_ratio,
                    quote_json,
                ),
            )

    def save_paper_trade(self, trade: PaperTrade) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO paper_trades (
                    trade_id, news_id, scrip_code, mode, entry_time,
                    entry_price, qty, exit_time, exit_price, exit_reason,
                    gross_pnl_pct, friction_pct, net_pnl_pct, net_pnl_inr, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade.trade_id,
                    trade.news_id,
                    trade.scrip_code,
                    trade.mode,
                    trade.entry_time.isoformat(),
                    trade.entry_price,
                    trade.qty,
                    trade.exit_time.isoformat() if trade.exit_time else None,
                    trade.exit_price,
                    trade.exit_reason,
                    trade.gross_pnl_pct,
                    trade.friction_pct,
                    trade.net_pnl_pct,
                    trade.net_pnl_inr,
                    trade.status,
                ),
            )

    def save_price_snapshot(self, snapshot: PriceSnapshot) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO price_snapshots (
                    news_id, scrip_code, horizon_label, captured_at,
                    ltp, change_from_entry_pct
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot.news_id,
                    snapshot.scrip_code,
                    snapshot.horizon_label,
                    snapshot.captured_at.isoformat(),
                    snapshot.ltp,
                    snapshot.change_from_entry_pct,
                ),
            )

    def get_report_metrics(self) -> dict[str, Any]:
        total_filings = self._conn.execute(
            "SELECT COUNT(*) FROM filings"
        ).fetchone()[0]

        parsed_rows = self._conn.execute(
            "SELECT gate_passed, rejection_reasons_json FROM parsed_events"
        ).fetchall()
        total_parsed = len(parsed_rows)
        total_passed = sum(1 for r in parsed_rows if r["gate_passed"] == 1)
        total_rejected = total_parsed - total_passed

        reason_counts: Counter[str] = Counter()
        for row in parsed_rows:
            try:
                reasons = json.loads(row["rejection_reasons_json"] or "[]")
            except json.JSONDecodeError:
                reasons = []
            for reason in reasons:
                reason_counts[str(reason)] += 1

        trade_rows = self._conn.execute(
            "SELECT status, net_pnl_pct, net_pnl_inr FROM paper_trades"
        ).fetchall()
        total_trades = len(trade_rows)
        closed_trades = [r for r in trade_rows if r["status"] == "CLOSED"]
        closed_count = len(closed_trades)
        wins = sum(
            1
            for r in closed_trades
            if r["net_pnl_pct"] is not None and r["net_pnl_pct"] > 0
        )
        win_rate_pct = (wins / closed_count * 100.0) if closed_count > 0 else 0.0
        avg_net_return_pct = (
            sum(r["net_pnl_pct"] or 0.0 for r in closed_trades) / closed_count
            if closed_count > 0
            else 0.0
        )
        total_net_pnl_inr = sum(r["net_pnl_inr"] or 0.0 for r in closed_trades)

        drift_rows = self._conn.execute(
            """
            SELECT horizon_label, AVG(change_from_entry_pct) AS avg_drift, COUNT(*) AS cnt
            FROM price_snapshots
            WHERE change_from_entry_pct IS NOT NULL
            GROUP BY horizon_label
            """
        ).fetchall()
        avg_drift_by_horizon = {
            r["horizon_label"]: {"avg_pct": r["avg_drift"], "count": r["cnt"]}
            for r in drift_rows
        }

        return {
            "total_filings": total_filings,
            "total_parsed": total_parsed,
            "total_passed": total_passed,
            "total_rejected": total_rejected,
            "top_rejection_reasons": reason_counts.most_common(10),
            "total_trades": total_trades,
            "open_trades": total_trades - closed_count,
            "closed_trades": closed_count,
            "win_rate_pct": win_rate_pct,
            "avg_net_return_pct": avg_net_return_pct,
            "total_net_pnl_inr": total_net_pnl_inr,
            "avg_drift_by_horizon": avg_drift_by_horizon,
        }

    def get_wallet_state(self, mode: str = "live") -> tuple[float, float, int]:
        realized_row = self._conn.execute(
            """
            SELECT COALESCE(SUM(net_pnl_inr), 0.0)
            FROM paper_trades
            WHERE status = 'CLOSED' AND mode = ?
            """,
            (mode,),
        ).fetchone()
        open_row = self._conn.execute(
            """
            SELECT COALESCE(SUM(entry_price * qty), 0.0), COUNT(*)
            FROM paper_trades
            WHERE status = 'OPEN' AND mode = ?
            """,
            (mode,),
        ).fetchone()
        return (
            float(realized_row[0] or 0.0),
            float(open_row[0] or 0.0),
            int(open_row[1] or 0),
        )

    def close(self) -> None:
        self._conn.close()
