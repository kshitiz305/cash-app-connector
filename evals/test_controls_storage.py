import sqlite3
from decimal import Decimal

import pytest

from cash_adapter.matching import Allocation, MatchResult
from cash_adapter.storage import Storage


def payment(store, key="p"):
    store.insert_payment("c", dict(payment_id=key, paid_at="2026-01-01", amount_usd=Decimal("0.29"),
                                   payer_name="A", invoice_number="A", payment_method="ACH", notes=""), "a.csv")


def split():
    return MatchResult(matched=True, strategy="split", confidence=1.0, allocations=[
        Allocation("A", "1", Decimal("0.10"), Decimal("-0.01")),
        Allocation("B", "2", Decimal("0.19"), Decimal("0.00")),
    ])


def test_money_round_trips_as_integer_cents(tmp_path):
    path = tmp_path / "money.db"
    store = Storage(path)
    payment(store)
    assert Decimal(store.pending_payments("c")[0]["amount_usd"]) == Decimal("0.29")
    store.mark_matched("c", "p", split())
    row = store.matched_pending_writeback("c")[0]
    assert Decimal(row["amount_applied"]) == Decimal("0.10")
    assert Decimal(row["difference"]) == Decimal("-0.01")
    store.close()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT amount_usd_cents, typeof(amount_usd_cents) FROM payments").fetchone() == (29, "integer")
        assert db.execute("SELECT amount_applied_cents, difference_cents FROM matches ORDER BY invoice_number").fetchall() == [(10, -1), (19, 0)]

def test_migration_once_preserves_original_amount_and_split(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE payments (payment_id TEXT PRIMARY KEY, customer_id TEXT, source_file TEXT,
                paid_at TEXT, amount_usd REAL, payer_name TEXT, invoice_number TEXT, payment_method TEXT,
                notes TEXT, status TEXT, ingested_at TEXT, updated_at TEXT);
            INSERT INTO payments VALUES ('p','c',NULL,'d',2.29,'n','A','ACH','','matched','d','d');
            CREATE TABLE matches (payment_id TEXT, customer_id TEXT, invoice_number TEXT, invoice_id TEXT,
                strategy TEXT, confidence REAL, amount_applied REAL, difference REAL, matched_at TEXT,
                PRIMARY KEY(payment_id, invoice_number));
            INSERT INTO matches VALUES ('p','c','A','1','split',1,0.10,-0.01,'d'),
                                       ('p','c','B','2','split',1,0.19,0,'d');
        """)
    for _ in range(2):
        store = Storage(path)
        rows = store.matched_pending_writeback("c")
        assert [Decimal(row["amount_applied"]) for row in rows] == [Decimal("0.10"), Decimal("0.19")]
        assert Decimal(rows[0]["difference"]) == Decimal("-0.01")
        store.close()
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT amount_usd_cents FROM payments").fetchone() == (229,)

def test_leftover_insert_failure_rolls_back_whole_match(tmp_path):
    path = tmp_path / "rollback.db"
    store = Storage(path)
    payment(store)
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TRIGGER reject BEFORE INSERT ON unmatched_payments
                      BEGIN SELECT RAISE(ABORT, 'reject residual'); END""")
    residual = ("c", "p:leftover", "a.csv", '{"amount_usd":"0.19"}', "remaining")
    match = split()
    match.allocations.pop()
    with pytest.raises(sqlite3.IntegrityError, match="reject residual"):
        store.mark_matched("c", "p", match, leftover_row=residual)
    assert len(store.pending_payments("c")) == 1
    assert not store.matched_pending_writeback("c")
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER reject")
    store.mark_matched("c", "p", match, leftover_row=residual)
    assert store.dlq_status("c", "p:leftover") == "open"
    assert store.dlq_entries("c")[0]["amount_usd"] == "0.19"
    store.close()

def test_closed_dlq_requires_explicit_reopen(tmp_path):
    path = tmp_path / "closed.db"
    store = Storage(path)
    payment(store)
    store.mark_unmatched("c", "p", None, "{}", "unknown", 3)
    store.record_leftover("c", "q:leftover", None, "{}", "remaining")
    for key in ("p", "q:leftover"):
        store.close_dlq("c", key, "reviewed")
    store.close()
    store = Storage(path)
    assert not store.pending_payments("c")
    with pytest.raises(ValueError, match="closed"):
        store.mark_unmatched("c", "p", None, "{}", "retry", 3)
    with pytest.raises(ValueError, match="closed"):
        store.mark_matched("c", "p", split())
    with pytest.raises(ValueError, match="closed"):
        store.retry_leftover_unmatched("c", "q:leftover", "retry", 3)
    with pytest.raises(ValueError, match="closed"):
        store.mark_leftover_recovered("c", "q:leftover", "q", split())
    for key in ("p", "q:leftover"):
        assert store.dlq_status("c", key) == "closed"
        with pytest.raises(ValueError):
            store.reopen_dlq("other", key)
        assert store.reopen_dlq("c", key, "correction")["status"] == "open"
        with pytest.raises(ValueError):
            store.reopen_dlq("c", key)
    assert [r["payment_id"] for r in store.pending_payments("c")] == ["p"]
    store.close()

def test_only_applied_allocations_release_reservations_and_allow_recovery():
    store = Storage(":memory:")
    assert not store.payment_has_writeback("c", "p")
    for key in ("p", "q"):
        payment(store, key)
        store.mark_matched("c", key, split())
    store.record_writeback("p", "c", "A", "paid", "1")
    store.record_writeback("p", "c", "unrelated", "paid", "2")
    assert store.claim_writeback("p", "c", "B")
    assert not store.payment_has_writeback("c", "p")
    assert not store.reserved_amounts("other")
    assert store.reserved_amounts("c") == {"A": Decimal("0.10"), "B": Decimal("0.38")}
    store.release_writeback("p", "c", "B")
    assert store.reserved_amounts("c")["B"] == Decimal("0.38")
    store.record_writeback("p", "c", "B", "paid", "3")
    assert store.payment_has_writeback("c", "p")
    assert not store.payment_has_writeback("c", "q")
    assert store.reserved_amounts("c") == {"A": Decimal("0.10"), "B": Decimal("0.19")}
    store.close()

def test_residual_cannot_overwrite_posted_allocation():
    store = Storage(":memory:")
    payment(store)
    match = split()
    match.allocations.pop()
    store.mark_matched("c", "p", match, leftover_row=("c", "p:leftover", None, "{}", "remaining"))
    store.record_writeback("p", "c", "A", "paid", "1")
    retry = MatchResult(matched=True, strategy="retry", invoice_number="A", invoice_id="1",
                        amount_applied=Decimal("0.19"), difference=Decimal("0.00"))
    with pytest.raises(sqlite3.IntegrityError):
        store.mark_leftover_recovered("c", "p:leftover", "p", retry)
    assert store.dlq_status("c", "p:leftover") == "open"
    store.close()
