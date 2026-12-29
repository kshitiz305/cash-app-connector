"""SQLite storage: payments, duplicates, rejected rows, DLQ, matches, exceptions."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from .matching import Allocation

# A pending write-back claim older than this is treated as abandoned and can be retried.
WRITEBACK_CLAIM_TTL_SECONDS = 600

SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_files (
    customer_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    ingested_at TEXT NOT NULL,
    PRIMARY KEY (customer_id, filename, sha256)
);

CREATE TABLE IF NOT EXISTS payments (
    payment_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    source_file TEXT,
    paid_at TEXT NOT NULL,
    amount_usd_cents INTEGER NOT NULL CHECK(typeof(amount_usd_cents)='integer'),
    payer_name TEXT NOT NULL,
    invoice_number TEXT,
    payment_method TEXT,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_customer_status ON payments (customer_id, status);

CREATE TABLE IF NOT EXISTS duplicates (
    payment_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    first_source_file TEXT,
    duplicate_source_file TEXT,
    detected_at TEXT NOT NULL,
    PRIMARY KEY (payment_id, duplicate_source_file)
);

CREATE TABLE IF NOT EXISTS rejected_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    source_file TEXT,
    row_number INTEGER,
    raw TEXT,
    errors TEXT,
    rejected_at TEXT NOT NULL
);

-- Dead-letter queue: payments that failed every enabled matching strategy.
CREATE TABLE IF NOT EXISTS unmatched_payments (
    payment_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    source_file TEXT,
    payload TEXT NOT NULL,
    reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'open',
    resolution TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dlq_customer_status ON unmatched_payments (customer_id, status);

CREATE TABLE IF NOT EXISTS matches (
    payment_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    invoice_id TEXT,
    strategy TEXT NOT NULL,
    confidence REAL NOT NULL,
    amount_applied_cents INTEGER NOT NULL CHECK(typeof(amount_applied_cents)='integer'),
    difference_cents INTEGER NOT NULL CHECK(typeof(difference_cents)='integer'),
    matched_at TEXT NOT NULL,
    PRIMARY KEY (payment_id, invoice_number)
);

CREATE TABLE IF NOT EXISTS exceptions (
    exception_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    routed_to TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    resolved_at TEXT,
    resolution TEXT
);

CREATE TABLE IF NOT EXISTS write_backs (
    payment_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    invoice_status TEXT NOT NULL,
    erp_ref TEXT,
    written_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'applied',
    claimed_at TEXT,
    PRIMARY KEY (payment_id, invoice_number)
);

-- Cumulative counters for the daemon metrics endpoint.
CREATE TABLE IF NOT EXISTS run_stats (
    customer_id TEXT PRIMARY KEY,
    runs_total INTEGER NOT NULL DEFAULT 0,
    matched_total INTEGER NOT NULL DEFAULT 0,
    unmatched_total INTEGER NOT NULL DEFAULT 0,
    write_back_failures_total INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    last_run_status TEXT
);
"""


def _cents(value: Any) -> int:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")):
        raise ValueError(f"Expected whole cents: {value}")
    return int(amount * 100)


def _dollars(cents: int) -> str:
    return str(Decimal(cents).scaleb(-2))


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _claim_cutoff() -> str:
    moment = datetime.now(timezone.utc) - timedelta(seconds=WRITEBACK_CLAIM_TTL_SECONDS)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Storage:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("dollars", 1, _dollars)
        self._lock = threading.RLock()
        with self._lock:
            self._migrate_ledger()
            self._ensure_dlq_columns()
            self._ensure_exception_columns()
            self._ensure_writeback_columns()
            self._conn.commit()

    def _migrate_ledger(self) -> None:
        """Upgrade both legacy key layouts and REAL dollars in one transaction.

        Keep the source tables intact for audit. Derive each amount from its
        own original value, never from the sum of (possibly partial) matches.
        """
        self._conn.create_function("cents", 1, _cents)
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            legacy = {}
            for table in ("payments", "matches", "write_backs"):
                info = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                keys = {r["name"] for r in info if r["pk"]}
                names = [r["name"] for r in info]
                money = {"amount_usd", "amount_applied", "difference"}.intersection(names)
                if not info or (not money and (table == "payments" or "invoice_number" in keys)):
                    continue
                self._conn.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
                if table == "payments":
                    self._conn.execute("DROP INDEX IF EXISTS idx_payments_customer_status")
                legacy[table] = (names, money)

            # executescript commits implicitly, so execute the DDL individually.
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    self._conn.execute(statement)
            for table, (names, money) in legacy.items():
                columns = [r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")]
                targets, values = [], []
                for column in columns:
                    source = column.removesuffix("_cents")
                    if source in money:
                        targets.append(column)
                        values.append(f"cents({source})")
                    elif column in names:
                        targets.append(column)
                        values.append(column)
                self._conn.execute(
                    f"INSERT INTO {table} ({', '.join(targets)}) "
                    f"SELECT {', '.join(values)} FROM {table}_legacy"
                )

    def _ensure_dlq_columns(self) -> None:
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(unmatched_payments)").fetchall()
        }
        if "resolution" not in columns:
            self._conn.execute("ALTER TABLE unmatched_payments ADD COLUMN resolution TEXT")
            self._conn.commit()

    def _ensure_exception_columns(self) -> None:
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(exceptions)").fetchall()
        }
        changed = False
        if "status" not in columns:
            self._conn.execute("ALTER TABLE exceptions ADD COLUMN status TEXT NOT NULL DEFAULT 'open'")
            changed = True
        for column in ("resolved_at", "resolution"):
            if column not in columns:
                self._conn.execute(f"ALTER TABLE exceptions ADD COLUMN {column} TEXT")
                changed = True
        if changed:
            self._conn.commit()

    def _ensure_writeback_columns(self) -> None:
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(write_backs)").fetchall()
        }
        changed = False
        if "status" not in columns:
            self._conn.execute("ALTER TABLE write_backs ADD COLUMN status TEXT NOT NULL DEFAULT 'applied'")
            changed = True
        if "claimed_at" not in columns:
            self._conn.execute("ALTER TABLE write_backs ADD COLUMN claimed_at TEXT")
            changed = True
        if changed:
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def snapshot(self, target: str | Path) -> "Storage":
        """Copy the current database to target and return a Storage on the copy."""
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        dest = sqlite3.connect(str(target))
        try:
            with self._lock:
                self._conn.backup(dest)
        finally:
            dest.close()
        return Storage(target)

    # ---------------------------------------------------------------- files
    def file_already_processed(self, customer_id: str, filename: str, sha256: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_files WHERE customer_id=? AND filename=? AND sha256=?",
                (customer_id, filename, sha256),
            ).fetchone()
            return row is not None

    def record_file(self, customer_id: str, filename: str, sha256: str, row_count: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO processed_files (customer_id, filename, sha256, row_count, ingested_at) VALUES (?,?,?,?,?)",
                (customer_id, filename, sha256, row_count, utcnow()),
            )
            self._conn.commit()

    # ------------------------------------------------------------- payments
    def insert_payment(self, customer_id: str, record: dict, source_file: str) -> str:
        """Insert a validated payment. Returns 'inserted' or 'duplicate'."""
        now = utcnow()
        with self._lock:
            existing = self._conn.execute(
                "SELECT source_file FROM payments WHERE payment_id=?", (record["payment_id"],)
            ).fetchone()
            if existing is not None:
                self._conn.execute(
                    "INSERT OR IGNORE INTO duplicates (payment_id, customer_id, first_source_file, duplicate_source_file, detected_at) VALUES (?,?,?,?,?)",
                    (record["payment_id"], customer_id, existing["source_file"], source_file, now),
                )
                self._conn.commit()
                return "duplicate"
            self._conn.execute(
                """INSERT INTO payments (payment_id, customer_id, source_file, paid_at, amount_usd_cents, payer_name,
                       invoice_number, payment_method, notes, status, ingested_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?, 'pending', ?, ?)""",
                (
                    record["payment_id"],
                    customer_id,
                    source_file,
                    record["paid_at"],
                    _cents(record["amount_usd"]),
                    record["payer_name"],
                    record["invoice_number"],
                    record["payment_method"],
                    record["notes"],
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return "inserted"

    def record_rejected(self, customer_id: str, source_file: str, row_number: int, raw: str, errors: list[str]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO rejected_payments (customer_id, source_file, row_number, raw, errors, rejected_at) VALUES (?,?,?,?,?,?)",
                (customer_id, source_file, row_number, raw, json.dumps(errors), utcnow()),
            )
            self._conn.commit()

    def pending_payments(self, customer_id: str) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                """SELECT p.*, dollars(amount_usd_cents) AS amount_usd FROM payments p
                   WHERE customer_id=? AND status IN ('pending','unmatched')
                     AND NOT EXISTS (SELECT 1 FROM unmatched_payments u WHERE u.customer_id=p.customer_id
                                     AND u.payment_id=p.payment_id AND u.status='closed')
                   ORDER BY ingested_at, payment_id""",
                (customer_id,),
            ).fetchall()

    # --------------------------------------------------------------- DLQ
    def _insert_match_rows(self, customer_id: str, payment_id: str, result: Any, now: str) -> None:
        allocations = result.allocations or [
            Allocation(result.invoice_number, result.invoice_id, result.amount_applied, result.difference)
        ]
        for allocation in allocations:
            self._conn.execute(
                """INSERT INTO matches (payment_id, customer_id, invoice_number, invoice_id, strategy,
                       confidence, amount_applied_cents, difference_cents, matched_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    payment_id,
                    customer_id,
                    allocation.invoice_number,
                    allocation.invoice_id,
                    result.strategy,
                    result.confidence,
                    _cents(allocation.amount_applied),
                    _cents(allocation.difference),
                    now,
                ),
            )

    @contextmanager
    def _retry_transaction(self, customer_id: str, payment_id: str):
        # Fence stale work fetched before an operator closed the entry.
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if self.dlq_status(customer_id, payment_id) == "closed":
                raise ValueError(f"DLQ entry {payment_id} is closed; reopen it first")
            yield

    def mark_matched(
        self, customer_id: str, payment_id: str, result: Any, *,
        leftover_row: Optional[tuple[str, str, Optional[str], str, str]] = None,
    ) -> None:
        now = utcnow()
        with self._retry_transaction(customer_id, payment_id):
            self._conn.execute(
                "UPDATE payments SET status='matched', updated_at=? WHERE payment_id=? AND customer_id=?",
                (now, payment_id, customer_id),
            )
            self._insert_match_rows(customer_id, payment_id, result, now)
            self._conn.execute(
                "UPDATE unmatched_payments SET status='recovered', updated_at=? WHERE payment_id=? AND customer_id=?",
                (now, payment_id, customer_id),
            )
            if leftover_row is not None:
                if leftover_row[:2] != (customer_id, f"{payment_id}:leftover"):
                    raise ValueError("Residual does not belong to this payment")
                self._insert_leftover(*leftover_row)

    def _insert_leftover(self, customer_id: str, leftover_id: str, source_file: Optional[str], payload: str, reason: str) -> None:
        now = utcnow()
        self._conn.execute(
            """INSERT INTO unmatched_payments (payment_id, customer_id, source_file, payload, reason, attempts, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (leftover_id, customer_id, source_file, payload, reason, 1, "open", now, now),
        )

    def record_leftover(self, customer_id: str, leftover_id: str, source_file: Optional[str], payload: str, reason: str) -> None:
        """Put the unapplied part of a multi-invoice payment in the DLQ under its own key."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if self.dlq_status(customer_id, leftover_id) is None:
                self._insert_leftover(customer_id, leftover_id, source_file, payload, reason)

    def mark_leftover_recovered(
        self, customer_id: str, leftover_id: str, source_payment_id: str, result: Any
    ) -> None:
        """Recover a leftover DLQ row: record the match under the original payment id."""
        now = utcnow()
        resolution = f"recovered: matched invoice {result.invoice_number} via {result.strategy}"
        with self._retry_transaction(customer_id, leftover_id):
            self._insert_match_rows(customer_id, source_payment_id, result, now)
            self._conn.execute(
                "UPDATE payments SET updated_at=? WHERE payment_id=?", (now, source_payment_id)
            )
            self._conn.execute(
                "UPDATE unmatched_payments SET status='recovered', resolution=?, updated_at=? WHERE payment_id=? AND customer_id=?",
                (resolution, now, leftover_id, customer_id),
            )

    def retry_leftover_unmatched(
        self, customer_id: str, leftover_id: str, reason: str, max_attempts: int
    ) -> tuple[str, int]:
        """Record a failed leftover retry. Returns (status, attempts)."""
        now = utcnow()
        max_attempts = max(1, int(max_attempts))
        with self._retry_transaction(customer_id, leftover_id):
            row = self._conn.execute(
                "SELECT status, attempts FROM unmatched_payments WHERE payment_id=? AND customer_id=?",
                (leftover_id, customer_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"DLQ entry not found: {leftover_id}")
            attempts = int(row["attempts"]) + 1
            status = "dead_letter" if attempts >= max_attempts else "open"
            self._conn.execute(
                "UPDATE unmatched_payments SET reason=?, attempts=?, status=?, updated_at=? WHERE payment_id=? AND customer_id=?",
                (reason, attempts, status, now, leftover_id, customer_id),
            )
            return status, attempts

    def close_dlq(self, customer_id: str, payment_id: str, note: Optional[str] = None) -> dict:
        """Manually close an open or dead-letter DLQ row after operator review."""
        now = utcnow()
        resolution = (note or "").strip() or "closed by operator"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM unmatched_payments WHERE payment_id=? AND customer_id=?",
                (payment_id, customer_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"DLQ entry not found: {payment_id}")
            if row["status"] not in ("open", "dead_letter"):
                raise ValueError(
                    f"DLQ entry {payment_id} has status {row['status']}; only open or dead_letter entries can be closed"
                )
            self._conn.execute(
                "UPDATE unmatched_payments SET status='closed', resolution=?, updated_at=? WHERE payment_id=? AND customer_id=?",
                (resolution, now, payment_id, customer_id),
            )
            return {
                "payment_id": payment_id,
                "status": "closed",
                "attempts": int(row["attempts"]),
                "resolution": resolution,
                "reason": row["reason"],
            }

    def reopen_dlq(self, customer_id: str, payment_id: str, note: Optional[str] = None) -> dict:
        """Explicitly resume a closed payment or leftover without resetting attempts."""
        resolution = (note or "").strip() or "reopened by operator"
        with self._lock, self._conn:
            changed = self._conn.execute(
                """UPDATE unmatched_payments SET status='open', resolution=?, updated_at=?
                   WHERE customer_id=? AND payment_id=? AND status='closed'""",
                (resolution, utcnow(), customer_id, payment_id),
            )
            if not changed.rowcount:
                raise ValueError(f"DLQ entry not found or not closed: {payment_id}")
            row = self._conn.execute(
                "SELECT payment_id, status, attempts, resolution, reason FROM unmatched_payments "
                "WHERE customer_id=? AND payment_id=?", (customer_id, payment_id),
            ).fetchone()
            return dict(row)

    def mark_unmatched(
        self,
        customer_id: str,
        payment_id: str,
        source_file: Optional[str],
        payload: str,
        reason: str,
        max_attempts: int,
    ) -> tuple[str, int]:
        """Record a failed match in the DLQ. Returns (status, attempts); status is 'open' or 'dead_letter'."""
        now = utcnow()
        max_attempts = max(1, int(max_attempts))
        with self._retry_transaction(customer_id, payment_id):
            self._conn.execute(
                "UPDATE payments SET status='unmatched', updated_at=? WHERE payment_id=?", (now, payment_id)
            )
            row = self._conn.execute(
                "SELECT attempts FROM unmatched_payments WHERE payment_id=?", (payment_id,)
            ).fetchone()
            if row is None:
                attempts = 1
            else:
                attempts = int(row["attempts"]) + 1
            status = "dead_letter" if attempts >= max_attempts else "open"
            if row is None:
                self._conn.execute(
                    """INSERT INTO unmatched_payments (payment_id, customer_id, source_file, payload, reason, attempts, status, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (payment_id, customer_id, source_file, payload, reason, attempts, status, now, now),
                )
            else:
                self._conn.execute(
                    "UPDATE unmatched_payments SET reason=?, attempts=?, status=?, updated_at=? WHERE payment_id=?",
                    (reason, attempts, status, now, payment_id),
                )
            return status, attempts

    def get_dlq(self, customer_id: str) -> list[sqlite3.Row]:
        return self.dlq_by_status(customer_id, ("open", "dead_letter", "recovered", "closed"))

    def dlq_by_status(self, customer_id: str, statuses: tuple[str, ...] = ("open", "dead_letter")) -> list[sqlite3.Row]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            return self._conn.execute(
                f"SELECT * FROM unmatched_payments WHERE customer_id=? AND status IN ({placeholders}) "
                "ORDER BY created_at, payment_id",
                (customer_id, *statuses),
            ).fetchall()

    def dlq_entries(self, customer_id: str, statuses: tuple[str, ...] = ("open", "dead_letter")) -> list[dict]:
        """DLQ rows formatted for reporting/CLI output (unreadable payloads yield nulls)."""
        entries: list[dict] = []
        for row in self.dlq_by_status(customer_id, statuses):
            try:
                payload = json.loads(row["payload"], parse_float=Decimal)
            except (ValueError, TypeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            try:
                amount = _dollars(_cents(payload.get("amount_usd")))
            except (InvalidOperation, ValueError):
                amount = None
            entries.append({
                "payment_id": row["payment_id"],
                "status": row["status"],
                "attempts": row["attempts"],
                "amount_usd": amount,
                "payer_name": payload.get("payer_name"),
                "paid_at": payload.get("paid_at"),
                "invoice_number": payload.get("invoice_number"),
                "kind": payload.get("kind"),
                "action": payload.get("action"),
                "source_payment_id": payload.get("source_payment_id"),
                "source_file": row["source_file"],
                "reason": row["reason"],
                "resolution": row["resolution"],
            })
        return entries

    # ------------------------------------------------------------ matches
    def reserved_amounts(self, customer_id: str) -> dict[str, Decimal]:
        """All unposted allocations, including live, expired and released claims."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT m.invoice_number, SUM(m.amount_applied_cents) AS reserved
                   FROM matches m LEFT JOIN write_backs w
                     ON w.customer_id=m.customer_id AND w.payment_id=m.payment_id
                     AND w.invoice_number=m.invoice_number AND w.status='applied'
                   WHERE m.customer_id=? AND w.payment_id IS NULL GROUP BY m.invoice_number""",
                (customer_id,),
            )
            return {row["invoice_number"]: Decimal(row["reserved"]).scaleb(-2) for row in rows}

    def matched_pending_writeback(self, customer_id: str) -> list[sqlite3.Row]:
        """Matches with no applied write-back and no live pending claim."""
        with self._lock:
            return self._conn.execute(
                """SELECT m.*, dollars(m.amount_applied_cents) AS amount_applied,
                          dollars(m.difference_cents) AS difference, p.paid_at FROM matches m
                   JOIN payments p ON p.payment_id = m.payment_id
                   LEFT JOIN write_backs w ON w.customer_id = m.customer_id AND w.payment_id = m.payment_id AND w.invoice_number = m.invoice_number
                   WHERE m.customer_id=?
                     AND (w.payment_id IS NULL OR (w.status='pending' AND (w.claimed_at IS NULL OR w.claimed_at < ?)))
                   ORDER BY m.matched_at, m.payment_id, m.invoice_number""",
                (customer_id, _claim_cutoff()),
            ).fetchall()

    def claim_writeback(self, payment_id: str, customer_id: str, invoice_number: str) -> bool:
        """Atomically reserve one match for write-back.

        Returns False when the match is already applied or another run holds a
        fresh claim, so two workers cannot send the same application at once.
        A failed attempt releases the claim; an abandoned claim expires after
        WRITEBACK_CLAIM_TTL_SECONDS.
        """
        now = utcnow()
        cutoff = _claim_cutoff()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT status, claimed_at FROM write_backs WHERE payment_id=? AND customer_id=? AND invoice_number=?",
                    (payment_id, customer_id, invoice_number),
                ).fetchone()
                if row is not None:
                    if row["status"] == "applied":
                        self._conn.execute("COMMIT")
                        return False
                    if row["claimed_at"] is not None and row["claimed_at"] >= cutoff:
                        self._conn.execute("COMMIT")
                        return False
                self._conn.execute(
                    """INSERT INTO write_backs (payment_id, customer_id, invoice_number, invoice_status, erp_ref, written_at, status, claimed_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(payment_id, invoice_number) DO UPDATE SET
                           status='pending', claimed_at=excluded.claimed_at, invoice_status='pending', erp_ref=NULL""",
                    (payment_id, customer_id, invoice_number, "pending", None, now, "pending", now),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def release_writeback(self, payment_id: str, customer_id: str, invoice_number: str) -> None:
        """Drop a pending claim after a failed attempt so the next run can retry."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM write_backs WHERE payment_id=? AND customer_id=? AND invoice_number=? AND status='pending'",
                (payment_id, customer_id, invoice_number),
            )
            self._conn.commit()

    def record_writeback(self, payment_id: str, customer_id: str, invoice_number: str, invoice_status: str, erp_ref: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO write_backs (payment_id, customer_id, invoice_number, invoice_status, erp_ref, written_at, status, claimed_at)
                   VALUES (?,?,?,?,?,?, 'applied', NULL)
                   ON CONFLICT(payment_id, invoice_number) DO UPDATE SET
                       invoice_status=excluded.invoice_status, erp_ref=excluded.erp_ref,
                       written_at=excluded.written_at, status='applied', claimed_at=NULL""",
                (payment_id, customer_id, invoice_number, invoice_status, erp_ref, utcnow()),
            )
            self._conn.commit()

    # --------------------------------------------------------- exceptions
    def exception_exists(self, payment_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM exceptions WHERE payment_id=?", (payment_id,)).fetchone()
            return row is not None

    def record_exception(self, exception_id: str, customer_id: str, payment_id: str, payload: str, routed_to: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO exceptions (exception_id, customer_id, payment_id, payload, routed_to, created_at) VALUES (?,?,?,?,?,?)",
                (exception_id, customer_id, payment_id, payload, routed_to, utcnow()),
            )
            self._conn.commit()

    def open_exceptions(self, customer_id: str) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM exceptions WHERE customer_id=? AND status='open' ORDER BY created_at, exception_id",
                (customer_id,),
            ).fetchall()

    def open_exceptions_for_payment(self, customer_id: str, payment_id: str) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM exceptions WHERE customer_id=? AND status='open' AND payment_id IN (?, ?) ORDER BY created_at, exception_id",
                (customer_id, payment_id, f"{payment_id}:leftover"),
            ).fetchall()

    def mark_exception_resolved(self, exception_id: str, resolution: str, resolved_at: Optional[str] = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE exceptions SET status='resolved', resolution=?, resolved_at=? WHERE exception_id=?",
                (resolution, resolved_at or utcnow(), exception_id),
            )
            self._conn.commit()

    def payment_has_writeback(self, customer_id: str, payment_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """SELECT 1 FROM matches m LEFT JOIN write_backs w
                     ON w.customer_id=m.customer_id AND w.payment_id=m.payment_id
                     AND w.invoice_number=m.invoice_number AND w.status='applied'
                   WHERE m.customer_id=? AND m.payment_id=?
                   GROUP BY m.payment_id HAVING COUNT(*)=COUNT(w.payment_id)""",
                (customer_id, payment_id),
            ).fetchone()
            return row is not None

    def dlq_status(self, customer_id: str, payment_id: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM unmatched_payments WHERE customer_id=? AND payment_id=?",
                (customer_id, payment_id),
            ).fetchone()
            return str(row["status"]) if row is not None else None

    # ------------------------------------------------------------ counts
    def counts(self, customer_id: str) -> dict:
        with self._lock:
            def one(sql: str, args: tuple = (customer_id,)) -> int:
                return int(self._conn.execute(sql, args).fetchone()[0])

            return {
                "payments_total": one("SELECT COUNT(*) FROM payments WHERE customer_id=?"),
                "matched_total": one("SELECT COUNT(*) FROM payments WHERE customer_id=? AND status='matched'"),
                "unmatched_total": one("SELECT COUNT(*) FROM payments WHERE customer_id=? AND status='unmatched'"),
                "duplicates_total": one("SELECT COUNT(*) FROM duplicates WHERE customer_id=?"),
                "rejected_total": one("SELECT COUNT(*) FROM rejected_payments WHERE customer_id=?"),
                "dlq_open": one("SELECT COUNT(*) FROM unmatched_payments WHERE customer_id=? AND status='open'"),
                "dlq_dead_letter": one("SELECT COUNT(*) FROM unmatched_payments WHERE customer_id=? AND status='dead_letter'"),
                "dlq_recovered": one("SELECT COUNT(*) FROM unmatched_payments WHERE customer_id=? AND status='recovered'"),
                "dlq_closed": one("SELECT COUNT(*) FROM unmatched_payments WHERE customer_id=? AND status='closed'"),
                "exceptions_total": one("SELECT COUNT(*) FROM exceptions WHERE customer_id=?"),
                "exceptions_open": one("SELECT COUNT(*) FROM exceptions WHERE customer_id=? AND status='open'"),
                "exceptions_resolved": one("SELECT COUNT(*) FROM exceptions WHERE customer_id=? AND status='resolved'"),
                "write_backs_total": one("SELECT COUNT(*) FROM write_backs WHERE customer_id=? AND status='applied'"),
            }

    # ----------------------------------------------------------- metrics
    def record_run_metrics(
        self,
        customer_id: str,
        *,
        run_at: str,
        matched: int,
        unmatched: int,
        write_back_failures: int = 0,
        status: str = "ok",
    ) -> None:
        """Add one completed run to the cumulative counters used by /metrics."""
        with self._lock:
            self._conn.execute(
                """INSERT INTO run_stats (customer_id, runs_total, matched_total, unmatched_total,
                       write_back_failures_total, last_run_at, last_run_status)
                   VALUES (?, 1, ?, ?, ?, ?, ?)
                   ON CONFLICT(customer_id) DO UPDATE SET
                       runs_total = run_stats.runs_total + 1,
                       matched_total = run_stats.matched_total + excluded.matched_total,
                       unmatched_total = run_stats.unmatched_total + excluded.unmatched_total,
                       write_back_failures_total = run_stats.write_back_failures_total + excluded.write_back_failures_total,
                       last_run_at = excluded.last_run_at,
                       last_run_status = excluded.last_run_status""",
                (customer_id, matched, unmatched, write_back_failures, run_at, status),
            )
            self._conn.commit()

    def run_metrics(self, customer_id: str) -> dict:
        """Cumulative run counters plus the current open DLQ count (open + dead_letter)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM run_stats WHERE customer_id=?", (customer_id,)
            ).fetchone()
            open_dlq = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM unmatched_payments WHERE customer_id=? AND status IN ('open', 'dead_letter')",
                    (customer_id,),
                ).fetchone()[0]
            )
        return {
            "runs_total": int(row["runs_total"]) if row is not None else 0,
            "matched_total": int(row["matched_total"]) if row is not None else 0,
            "unmatched_total": int(row["unmatched_total"]) if row is not None else 0,
            "write_back_failures_total": int(row["write_back_failures_total"]) if row is not None else 0,
            "last_run_at": str(row["last_run_at"]) if row is not None and row["last_run_at"] else None,
            "last_run_status": str(row["last_run_status"]) if row is not None and row["last_run_status"] else None,
            "open_dlq": open_dlq,
        }