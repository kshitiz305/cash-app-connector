"""Durable payment-level review. Matching and posting hold the pipeline ledger lock."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from decimal import Decimal

from .storage import utcnow


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS approval_holds (
        customer_id TEXT NOT NULL, payment_id TEXT NOT NULL, required INTEGER NOT NULL,
        PRIMARY KEY(customer_id,payment_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS approval_proposals (
        id INTEGER PRIMARY KEY, customer_id TEXT NOT NULL, payment_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, snapshot TEXT NOT NULL, required INTEGER NOT NULL,
        created_at TEXT NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS approval_lookup
                  ON approval_proposals(customer_id, payment_id, id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS approval_decisions (
        id INTEGER PRIMARY KEY, proposal_id INTEGER NOT NULL REFERENCES approval_proposals(id),
        actor TEXT NOT NULL, action TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS approval_votes ON approval_decisions(proposal_id)")
    for table in ("approval_proposals", "approval_decisions"):
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS block_{table}_{operation}
                           BEFORE {operation} ON {table} BEGIN
                           SELECT RAISE(ABORT, 'Approval history is append-only'); END""")


def _money(cents):
    return str(Decimal(cents).scaleb(-2))


def _snapshot(db, customer_id, payment_id):
    payment = db.execute("""SELECT customer_id, payment_id, payer_name, paid_at, amount_usd_cents,
                            invoice_number, payment_method, notes FROM payments
                            WHERE customer_id=? AND payment_id=?""", (customer_id, payment_id)).fetchone()
    matches = db.execute("""SELECT invoice_number, invoice_id, amount_applied_cents, difference_cents,
                            strategy, confidence FROM matches WHERE customer_id=? AND payment_id=?
                            ORDER BY invoice_number""", (customer_id, payment_id)).fetchall()
    if not payment or not matches:
        raise ValueError("Missing payment or allocations")
    data = dict(payment, matches=[dict(row) for row in matches])
    snapshot = json.dumps(data, sort_keys=True)
    return data, snapshot, hashlib.sha256(snapshot.encode()).hexdigest()


def _latest(db, customer_id, payment_id):
    return db.execute("""SELECT * FROM approval_proposals WHERE customer_id=? AND payment_id=?
                         ORDER BY id DESC LIMIT 1""", (customer_id, payment_id)).fetchone()


def _item(db, proposal):
    data = json.loads(proposal["snapshot"])
    matches = data["matches"]
    history = [dict(row) for row in db.execute("""
        SELECT d.proposal_id, d.actor, d.action, d.note, d.created_at, p.fingerprint
        FROM approval_decisions d JOIN approval_proposals p ON p.id=d.proposal_id
        WHERE p.customer_id=? AND p.payment_id=? ORDER BY d.id""",
        (data["customer_id"], data["payment_id"]))]
    current = [event for event in history if event["proposal_id"] == proposal["id"]]
    posted = db.execute("""SELECT COUNT(*) FROM matches m JOIN write_backs w
        ON m.customer_id=w.customer_id AND m.payment_id=w.payment_id AND m.invoice_number=w.invoice_number
        WHERE m.customer_id=? AND m.payment_id=? AND w.status='applied'""",
        (data["customer_id"], data["payment_id"])).fetchone()[0]
    status = "pending"
    if posted == len(matches):
        status = "posted"
    elif any(event["action"] == "reject" for event in current):
        status = "rejected"
    elif len(current) >= proposal["required"]:
        status = "approved"
    return dict(payment_id=data["payment_id"], payer_name=data["payer_name"],
                amount_usd=_money(data["amount_usd_cents"]), strategy=matches[0]["strategy"],
                allocations=[dict(invoice_number=m["invoice_number"],
                                  amount_applied=_money(m["amount_applied_cents"])) for m in matches],
                required=proposal["required"], status=status, history=history,
                approvers=[e["actor"] for e in current if e["action"] == "approve"],
                fingerprint=proposal["fingerprint"],
                version=f"{proposal['id']}:{proposal['fingerprint']}:{len(current)}")


def _required(policy, data, force):
    amount = data["amount_usd_cents"]
    if amount >= policy.dual_approval_at_usd * 100:
        return 2
    matches = data["matches"]
    first = matches[0]
    if (policy.enabled and not force and 0 < amount < policy.auto_exact_below_usd * 100
            and len(matches) == 1 and first["strategy"] == "exact_invoice_reference"
            and first["confidence"] == 1 and first["difference_cents"] == 0
            and first["amount_applied_cents"] == amount):
        return 0
    return 1


def require_review(store, cfg):
    """Enroll before matching so an interrupted run or later DLQ retry stays gated."""
    with store._lock, store._conn as db:
        db.execute("BEGIN IMMEDIATE")
        _schema(db)
        db.execute("""INSERT INTO approval_holds(customer_id,payment_id,required)
                      SELECT customer_id,payment_id,CASE WHEN amount_usd_cents>=? THEN 2 ELSE 1 END
                      FROM payments WHERE customer_id=?
                      ON CONFLICT(customer_id,payment_id) DO UPDATE SET required=excluded.required
                      WHERE excluded.required>approval_holds.required""",
                   (cfg.approval_policy.dual_approval_at_usd * 100, cfg.customer_id))


def register(store, cfg):
    """Return allowed payment IDs. A previously registered hold cannot be disabled."""
    customer = cfg.customer_id
    allowed = set()
    with store._lock, store._conn as db:
        db.execute("BEGIN IMMEDIATE")
        _schema(db)
        ids = db.execute("""SELECT DISTINCT m.payment_id, COALESCE(h.required,0) FROM matches m
                           LEFT JOIN approval_holds h ON h.customer_id=m.customer_id AND h.payment_id=m.payment_id
                           LEFT JOIN write_backs w
                           ON w.customer_id=m.customer_id AND w.payment_id=m.payment_id
                           AND w.invoice_number=m.invoice_number AND w.status='applied'
                           WHERE m.customer_id=? AND w.payment_id IS NULL""", (customer,))
        for pid, hold in ids:
            prior = _latest(db, customer, pid)
            if not cfg.approval_policy.enabled and not hold and not prior:
                allowed.add(pid)
                continue
            data, snapshot, fingerprint = _snapshot(db, customer, pid)
            required = max(hold, _required(cfg.approval_policy, data, hold))
            if prior:
                required = max(required, prior["required"])
            unchanged = prior and prior["fingerprint"] == fingerprint and required == prior["required"]
            if not unchanged:
                db.execute("""INSERT INTO approval_proposals
                              (customer_id,payment_id,fingerprint,snapshot,required,created_at)
                              VALUES (?,?,?,?,?,?)""", (customer, pid, fingerprint, snapshot, required, utcnow()))
            if required == 0 or (unchanged and _item(db, prior)["status"] == "approved"):
                allowed.add(pid)
    return allowed


def queue(db_path, customer_id):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='approval_proposals'").fetchone():
            return []
        rows = db.execute("""SELECT * FROM approval_proposals WHERE id IN (
                             SELECT MAX(id) FROM approval_proposals WHERE customer_id=? GROUP BY payment_id)
                             ORDER BY id""", (customer_id,))
        return [_item(db, row) for row in rows]


def decide(db_path, customer_id, payment_id, version, actor, action, note):
    """Compare and append a human decision. Never perform ERP writes here."""
    if not all(isinstance(s, str) and s.strip() for s in (customer_id, payment_id, version, actor, note)):
        raise ValueError("Customer, payment, version, actor and note are required")
    if action not in ("approve", "reject"):
        raise ValueError("Expected approve or reject")
    actor = actor.strip()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        _schema(db)
        proposal = _latest(db, customer_id, payment_id)
        if not proposal:
            raise ValueError("Unknown proposal")
        item = _item(db, proposal)
        if version != item["version"] or _snapshot(db, customer_id, payment_id)[2] != item["fingerprint"]:
            raise ValueError("Stale proposal; refresh before deciding")
        if actor.casefold() in {name.casefold() for name in item["approvers"]}:
            raise ValueError("A distinct reviewer is required")
        if item["status"] != "pending":
            raise ValueError("Only pending proposals accept decisions")
        db.execute("""INSERT INTO approval_decisions(proposal_id,actor,action,note,created_at)
                      VALUES (?,?,?,?,?)""", (proposal["id"], actor, action, note.strip(), utcnow()))
        return _item(db, proposal)
