import logging
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from cash_adapter.config import load_config
from cash_adapter.matching import OpenInvoice
from cash_adapter.pipeline import reconcile, write_back_matched
from cash_adapter.storage import Storage

CONFIG = Path(__file__).resolve().parents[1] / "config/customer-a.yaml"
ENV = {"SFTP_HOST": "local", "NETSUITE_REALM_ID": "test"}


class Ledger:
    def __init__(self, root, amount="120.30", reference="BL-1234"):
        self.path = root / "ar.db"
        self.cfg = load_config(CONFIG, ENV)
        self.customer = self.cfg.customer_id
        self.amount = Decimal(amount)
        self.posted = []
        store = Storage(self.path)
        store.insert_payment(self.customer, dict(
            payment_id="p", paid_at="2026-03-01", amount_usd=self.amount,
            payer_name="Metalworks", invoice_number=reference, payment_method="ACH", notes="",
        ), "file.csv")
        store.close()

    def get_open_invoices(self, customer):
        return [OpenInvoice("1234", "BL-1234", "Metalworks", self.amount)]

    def apply_payment(self, *args):
        self.posted.append(args)
        return {}

    def run(self, force=False, write=True, preview=False):
        env = dict(DB_PATH=str(self.path), REPORTS_DIR=str(self.path.parent))
        if force:
            env["AR_REQUIRE_REVIEW"] = "1"
        return reconcile(self.cfg, env, "test", write_back=write, erp=self, files=[], dry_run=preview)


def test_forced_review_survives_unforced_cli_and_direct_write(tmp_path):
    ledger = Ledger(tmp_path)
    ledger.run(force=True, write=False)
    ledger.run()
    store = Storage(ledger.path)
    write_back_matched(ledger.cfg, store, ledger, logging.getLogger())
    store.close()
    assert ledger.posted == []
    from cash_adapter import approvals
    item, = approvals.queue(ledger.path, ledger.customer)
    assert item["status"] == "pending" and item["required"] == 1
    assert item["amount_usd"] == "120.30"
    assert item["allocations"] == [{"invoice_number": "BL-1234", "amount_applied": "120.30"}]
    assert approvals.queue(ledger.path, "other") == []

@pytest.mark.parametrize("action", ["approve", "reject"])
def test_manual_decision_and_terminal_state(tmp_path, action):
    from cash_adapter import approvals
    ledger = Ledger(tmp_path)
    ledger.run(force=True)
    key = (ledger.path, ledger.customer)
    item, = approvals.queue(*key)
    for args in [("", action, "x"), ("Kim", action, "  "), ("Kim", "bad", "why")]:
        with pytest.raises(ValueError):
            approvals.decide(*key, "p", item["version"], *args)
    result = approvals.decide(*key, "p", item["version"], "Kim", action, "checked bank")
    assert result["status"] == ("approved" if action == "approve" else "rejected")
    with pytest.raises(ValueError):
        approvals.decide(*key, "p", result["version"], "Lou", "reject", "too late")
    ledger.run()
    ledger.run(force=True)
    item, = approvals.queue(*key)
    assert item["status"] == ("posted" if action == "approve" else "rejected")
    assert len(ledger.posted) == int(action == "approve")
    assert item["history"][0]["note"] == "checked bank"

def test_two_distinct_reviews_at_limit_and_stale_revision(tmp_path):
    from cash_adapter import approvals
    ledger = Ledger(tmp_path, "10000")
    ledger.run(force=True)
    key = (ledger.path, ledger.customer)
    item, = approvals.queue(*key)
    assert item["required"] == 2
    first = approvals.decide(*key, "p", item["version"], "Li", "approve", "receipt")
    assert first["status"] == "pending"
    ledger.run()
    assert not ledger.posted
    with pytest.raises(ValueError):
        approvals.decide(*key, "p", first["version"], " LI ", "approve", "same person")
    with pytest.raises(ValueError):
        approvals.decide(*key, "p", item["version"], "Dan", "approve", "old tab")
    second = approvals.decide(*key, "p", first["version"], "Dan", "approve", "verified")
    assert second["status"] == "approved"
    ledger.run()
    assert len(ledger.posted) == 1

@pytest.mark.parametrize("amount,reference,status,required", [
    ("49.99", "BL-1234", "posted", 0),
    ("50.00", "BL-1234", "pending", 1),
    ("49.99", "", "pending", 1),
    ("60.00", "BL-1234", "pending", 2),
])
def test_configurable_exact_only_policy(tmp_path, amount, reference, status, required):
    import yaml
    from cash_adapter import approvals
    ledger = Ledger(tmp_path, amount, reference)
    config = yaml.safe_load(CONFIG.read_text())
    config["approval_policy"] = dict(enabled=True, dual_approval_at_usd=60, auto_exact_below_usd=50)
    file = tmp_path / "config.yaml"
    file.write_text(yaml.safe_dump(config))
    ledger.cfg = load_config(file, ENV)
    ledger.run()
    item, = approvals.queue(ledger.path, ledger.customer)
    assert (item["status"], item["required"]) == (status, required)
    assert len(ledger.posted) == int(status == "posted")


@pytest.mark.parametrize("policy", [None, {"enabled": "false"}, {"dual_approval_at_usd": 0},
                                    {"auto_exact_below_usd": -1}, {"typo": 1}])
def test_invalid_policy_fails_config(tmp_path, policy):
    import yaml
    from cash_adapter.config import ConfigError
    config = yaml.safe_load(CONFIG.read_text())
    config["approval_policy"] = policy
    file = tmp_path / "config.yaml"
    file.write_text(yaml.safe_dump(config))
    with pytest.raises(ConfigError):
        load_config(file, ENV)

def test_proposal_change_blocks_stale_action_and_write_back(tmp_path):
    from cash_adapter import approvals
    ledger = Ledger(tmp_path)
    key = ledger.path, ledger.customer
    ledger.run(force=True)
    old, = approvals.queue(*key)
    with sqlite3.connect(ledger.path) as db:
        db.execute("UPDATE matches SET invoice_id='changed'")
    with pytest.raises(ValueError, match="Stale"):
        approvals.decide(*key, "p", old["version"], "Lee", "approve", "receipt")
    ledger.run()
    current, = approvals.queue(*key)
    assert old["fingerprint"] != current["fingerprint"]
    approvals.decide(*key, "p", current["version"], "Lee", "approve", "receipt")
    with sqlite3.connect(ledger.path) as db:
        db.execute("UPDATE matches SET invoice_id='1234'")
    ledger.run()
    assert not ledger.posted
    latest, = approvals.queue(*key)
    assert latest["version"] != old["version"] and latest["status"] == "pending"
    assert latest["approvers"] == [] and latest["history"][0]["actor"] == "Lee"


def test_review_log_is_append_only(tmp_path):
    from cash_adapter import approvals
    ledger = Ledger(tmp_path)
    ledger.run(force=True)
    item, = approvals.queue(ledger.path, ledger.customer)
    approvals.decide(ledger.path, ledger.customer, "p", item["version"], "Lee", "reject", "wrong payer")
    with sqlite3.connect(ledger.path) as db:
        for sql in ["UPDATE approval_decisions SET note='changed'", "DELETE FROM approval_decisions",
                    "UPDATE approval_proposals SET required=0", "DELETE FROM approval_proposals"]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)

def test_force_survives_failed_matching_and_disabled_retry(tmp_path):
    from cash_adapter import approvals
    ledger = Ledger(tmp_path)
    invoices = ledger.get_open_invoices
    ledger.get_open_invoices = lambda customer: []
    ledger.run(force=True, write=False)
    ledger.get_open_invoices = invoices
    ledger.run()
    assert not ledger.posted
    item, = approvals.queue(ledger.path, ledger.customer)
    assert item["status"] == "pending"

def test_concurrent_decisions_only_one_same_version_wins(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from cash_adapter import approvals
    ledger = Ledger(tmp_path, "10000")
    ledger.run(force=True)
    key = ledger.path, ledger.customer
    item, = approvals.queue(*key)
    barrier = Barrier(2)

    def vote(actor):
        barrier.wait(timeout=5)
        try:
            approvals.decide(*key, "p", item["version"], actor, "approve", "bank checked")
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(vote, ["A", "B"])) == 1
    updated, = approvals.queue(*key)
    assert len(updated["history"]) == 1 and updated["status"] == "pending"
    ledger.run()
    assert not ledger.posted


def test_preview_is_private_and_obeys_holds(tmp_path):
    from cash_adapter import approvals
    ledger = Ledger(tmp_path)
    assert not ledger.run(force=True, preview=True)["planned"]["invoice_write_backs"]
    assert approvals.queue(ledger.path, ledger.customer) == []
    ledger.run(force=True)
    assert not ledger.run(preview=True)["planned"]["invoice_write_backs"]
    assert not ledger.posted
