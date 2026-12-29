"""CLI, demo fallback, and failure-path tests.

Covers `src/adapter.py ingest`, the local demo sample fallback, matching and
write-back failures, SFTP errors, and Slack/SMTP notification failures.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT / "src"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from mock_netsuite.netsuite_client import MockNetSuiteError  # noqa: E402

from cash_adapter import notify, sources  # noqa: E402
from cash_adapter.config import ConfigError, find_config_path, load_config  # noqa: E402
from cash_adapter.erp import ERPError, MockNetSuiteClient, NetSuiteHttpClient, build_erp_client  # noqa: E402
from cash_adapter.logging_setup import get_logger  # noqa: E402
from cash_adapter.matching import MatchingEngine, OpenInvoice  # noqa: E402
from cash_adapter.pipeline import (  # noqa: E402
    ingest_files,
    match_payments,
    reconcile,
    route_unmatched,
    write_back_matched,
)
from cash_adapter.retry import TransientError, with_retry  # noqa: E402
from cash_adapter.sources import RawFile  # noqa: E402
from cash_adapter.storage import Storage  # noqa: E402

LOGGER = get_logger("tests")
CONFIG_DIR = ROOT / "config"
SEED = ROOT / "src" / "mock_netsuite" / "data.json"

_CLEARED_ENV = {
    "NETSUITE_REALM_ID", "SAP_ACCOUNT_ID", "SFTP_HOST", "SFTP_LOCAL_DIR", "SFTP_USERNAME",
    "SFTP_PASSWORD", "SFTP_PRIVATE_KEY_PATH", "SFTP_KNOWN_HOSTS_PATH", "DEMO_MODE",
    "DB_PATH", "MOCK_NETSUITE_DATA", "MOCK_NETSUITE_SEED", "NETSUITE_MODE",
    "NETSUITE_BASE_URL", "NETSUITE_CLIENT_ID", "NETSUITE_CLIENT_SECRET", "NETSUITE_TOKEN_URL",
    "REPORTS_DIR", "EVAL_REPORT_PATH", "SLACK_WEBHOOK_URL", "EXCEPTION_EMAIL", "SMTP_HOST",
    "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM", "CONFIG_DIR", "LOG_LEVEL",
}


def cfg_for(name: str):
    return load_config(find_config_path(CONFIG_DIR, name), os.environ)


def _cli_env(tmp_path, **overrides):
    env = {key: value for key, value in os.environ.items() if key not in _CLEARED_ENV}
    env.update({
        "NETSUITE_REALM_ID": "1234567_TEST",
        "SAP_ACCOUNT_ID": "ACME-TEST",
        "SFTP_HOST": "local",
        "SFTP_LOCAL_DIR": str(tmp_path / "data"),
        "DB_PATH": str(tmp_path / "adapter.sqlite"),
        "MOCK_NETSUITE_DATA": str(tmp_path / "mock.json"),
        "REPORTS_DIR": str(tmp_path / "reports"),
        "EVAL_REPORT_PATH": str(tmp_path / "eval_report.json"),
        "SLACK_WEBHOOK_URL": "",
        "EXCEPTION_EMAIL": "",
        "LOG_LEVEL": "WARNING",
    })
    env.update(overrides)
    return env


def _run(script: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), *args, "--config-dir", str(CONFIG_DIR)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )


def _last_json(stdout: str) -> dict:
    return json.loads(stdout.strip().splitlines()[-1])


# ----------------------------------------------------- src/adapter.py + demo
def test_src_adapter_ingest_shares_root_cli_and_database(tmp_path):
    data_dir = tmp_path / "data"
    shutil.copytree(ROOT / "sample_data" / "inbound", data_dir / "inbound")
    env = _cli_env(tmp_path, SFTP_LOCAL_DIR=str(data_dir))

    ingest = _run(ROOT / "src" / "adapter.py", env, "ingest", "--customer", "customer-a")
    assert ingest.returncode == 0, ingest.stderr
    summary = _last_json(ingest.stdout)["summary"]
    assert summary["ingested"] == 6
    assert summary["duplicates"] == 1
    assert summary["rejected"] == 1
    assert summary["skipped_files"] == []

    # The root CLI reads the same database: the ingested payments match now.
    match = _run(ROOT / "adapter.py", env, "match", "--customer", "customer-a")
    assert match.returncode == 0, match.stderr
    matched = _last_json(match.stdout)["summary"]
    assert matched["matched"] == 5
    assert matched["unmatched"] == 1
    assert matched["leftovers"] == 2

    # The same file is skipped by content hash on the next ingest.
    again = _run(ROOT / "adapter.py", env, "ingest", "--customer", "customer-a")
    assert again.returncode == 0, again.stderr
    assert _last_json(again.stdout)["summary"]["skipped_files"] == ["payment_2026-12-20.csv"]


def test_src_adapter_match_and_reconcile_use_root_database(tmp_path):
    data_dir = tmp_path / "data"
    shutil.copytree(ROOT / "sample_data" / "inbound", data_dir / "inbound")
    env = _cli_env(tmp_path, SFTP_LOCAL_DIR=str(data_dir))
    src_cli = ROOT / "src" / "adapter.py"

    assert _run(src_cli, env, "ingest", "--customer", "customer-a").returncode == 0

    match = _run(src_cli, env, "match", "--customer", "customer-a")
    assert match.returncode == 0, match.stderr
    matched = _last_json(match.stdout)["summary"]
    assert matched["matched"] == 5 and matched["unmatched"] == 1 and matched["leftovers"] == 2

    reconcile = _run(src_cli, env, "reconcile", "--customer", "customer-a", "--write-back")
    assert reconcile.returncode == 0, reconcile.stderr
    result = _last_json(reconcile.stdout)
    # The payments matched through src/adapter.py were already applied here.
    assert result["summary"]["matched"] == 0 and result["summary"]["unmatched"] == 1
    # Five matched payments write back six invoices (one multi-invoice payment).
    assert result["write_back"]["invoices_updated"] == 6
    dlq_id = result["dlq"][0]["payment_id"]

    # The root CLI reads and closes the same DLQ row from the same database.
    close = _run(ROOT / "adapter.py", env, "close-dlq", "--customer", "customer-a",
                 "--payment-id", dlq_id, "--note", "reviewed")
    assert close.returncode == 0, close.stderr
    assert _last_json(close.stdout)["closed"][0]["status"] == "closed"
    assert (tmp_path / "adapter.sqlite").is_file()
    assert not list((ROOT / "data").glob("customer-*.db"))


def test_root_ingest_writes_raw_payments_to_customer_db(tmp_path):
    import sqlite3

    data_dir = tmp_path / "data"
    shutil.copytree(ROOT / "sample_data" / "inbound", data_dir / "inbound")
    env = _cli_env(tmp_path, SFTP_LOCAL_DIR=str(data_dir))
    result = _run(ROOT / "adapter.py", env, "ingest", "--customer", "customer-a")
    assert result.returncode == 0, result.stderr
    payload = _last_json(result.stdout)
    raw_db = tmp_path / "customer-a.db"
    assert payload["raw_payments_db"] == str(raw_db)
    assert raw_db.is_file()

    conn = sqlite3.connect(raw_db)
    rows = conn.execute(
        "SELECT paid_at, amount_usd, payer_name, invoice_number, notes, payment_method, raw_file, raw_line_number "
        "FROM raw_payments ORDER BY raw_line_number"
    ).fetchall()
    conn.close()
    # 7 valid rows from the 8-row file: 6 unique payments plus 1 duplicate. Row 7 is rejected.
    assert len(rows) == 7
    assert rows[0] == (
        "2026-12-18", "12500.00", "Bishop Lifting Products", "BL-1001",
        "Payment for BL-1001", "ACH", "payment_2026-12-20.csv", 2,
    )
    assert sorted(row[7] for row in rows) == [2, 3, 4, 5, 6, 8, 9]

    # The unified storage still holds the 6 unique payments used by match and reconcile.
    store_db = sqlite3.connect(tmp_path / "adapter.sqlite")
    count = store_db.execute("SELECT COUNT(*) FROM payments WHERE customer_id='bishop-lifting'").fetchone()[0]
    store_db.close()
    assert count == 6


def test_list_dlq_cli_shows_open_dead_letter_rows_and_skips_closed(tmp_path):
    data_dir = tmp_path / "data"
    shutil.copytree(ROOT / "sample_data" / "inbound", data_dir / "inbound")
    env = _cli_env(tmp_path, SFTP_LOCAL_DIR=str(data_dir))
    cli = ROOT / "adapter.py"
    assert _run(cli, env, "ingest", "--customer", "customer-a").returncode == 0
    assert _run(cli, env, "match", "--customer", "customer-a").returncode == 0

    listing = _run(cli, env, "list-dlq", "--customer", "customer-a")
    assert listing.returncode == 0, listing.stderr
    payload = _last_json(listing.stdout)
    assert payload["command"] == "list-dlq" and payload["count"] == 3
    rows = {float(row["amount_usd"]): row for row in payload["rows"]}
    assert set(rows) == {777.77, 670.0, 20.0}
    assert all(row["status"] == "open" and row["attempts"] == 1 for row in rows.values())
    assert all(row["reason"] for row in rows.values())
    assert rows[670.0]["kind"] == "leftover" and rows[670.0]["action"] == "exception"
    assert rows[777.77]["payer_name"] == "Unknown Payer"
    assert rows[777.77]["invoice_number"] == "BL-9999"

    # Two more match runs reach max_match_attempts and mark all rows dead_letter.
    assert _run(cli, env, "match", "--customer", "customer-a").returncode == 0
    assert _run(cli, env, "match", "--customer", "customer-a").returncode == 0
    payload = _last_json(_run(cli, env, "list-dlq", "--customer", "customer-a").stdout)
    assert payload["count"] == 3
    assert all(row["status"] == "dead_letter" and row["attempts"] == 3 for row in payload["rows"])

    # Closed rows are no longer listed.
    target = payload["rows"][0]["payment_id"]
    close = _run(cli, env, "close-dlq", "--customer", "customer-a", "--payment-id", target, "--note", "written off")
    assert close.returncode == 0, close.stderr
    payload = _last_json(_run(cli, env, "list-dlq", "--customer", "customer-a").stdout)
    assert payload["count"] == 2 and all(x["payment_id"] != target for x in payload["rows"])


def test_list_dlq_cli_handles_unreadable_payload(tmp_path):
    env = _cli_env(tmp_path)
    store = Storage(env["DB_PATH"])
    store.mark_unmatched("bishop-lifting", "pay_bad:leftover", "payment_bad.csv", "{not-json", "broken payload", 3)
    store.close()
    listing = _run(ROOT / "adapter.py", env, "list-dlq", "--customer", "customer-a")
    assert listing.returncode == 0, listing.stderr
    payload = _last_json(listing.stdout)
    assert payload["count"] == 1
    row = payload["rows"][0]
    assert row["payment_id"] == "pay_bad:leftover" and row["amount_usd"] is None
    assert row["attempts"] == 1 and row["reason"] == "broken payload"


def test_list_dlq_cli_status_filter_shows_only_requested_rows(tmp_path):
    env = _cli_env(tmp_path)
    store = Storage(env["DB_PATH"])
    open_payload = json.dumps({"payment_id": "pay_open", "amount_usd": 100.0, "payer_name": "Open Payer"})
    dead_payload = json.dumps({"payment_id": "pay_dead", "amount_usd": 200.0, "payer_name": "Dead Payer"})
    store.mark_unmatched("bishop-lifting", "pay_open", "payment_a.csv", open_payload, "no open invoice", 3)
    store.mark_unmatched("bishop-lifting", "pay_dead", "payment_b.csv", dead_payload, "max attempts reached", 1)
    store.close()
    cli = ROOT / "adapter.py"

    full = _last_json(_run(cli, env, "list-dlq", "--customer", "customer-a").stdout)
    assert full["count"] == 2 and full["status"] == "all"

    open_only = _run(cli, env, "list-dlq", "--customer", "customer-a", "--status", "open")
    assert open_only.returncode == 0, open_only.stderr
    payload = _last_json(open_only.stdout)
    assert payload["status"] == "open" and payload["count"] == 1
    assert [row["payment_id"] for row in payload["rows"]] == ["pay_open"]
    assert payload["rows"][0]["status"] == "open"

    dead_only = _run(cli, env, "list-dlq", "--customer", "customer-a", "--status", "dead_letter")
    assert dead_only.returncode == 0, dead_only.stderr
    payload = _last_json(dead_only.stdout)
    assert payload["status"] == "dead_letter" and payload["count"] == 1
    assert [row["payment_id"] for row in payload["rows"]] == ["pay_dead"]
    assert payload["rows"][0]["status"] == "dead_letter"

    bad = _run(cli, env, "list-dlq", "--customer", "customer-a", "--status", "closed")
    assert bad.returncode == 2


def test_demo_fallback_uses_tracked_sample_when_no_local_files(tmp_path):
    env = _cli_env(tmp_path, SFTP_LOCAL_DIR=str(tmp_path / "missing-payment-drop"))
    result = _run(ROOT / "src" / "adapter.py", env, "ingest", "--customer", "customer-a")
    assert result.returncode == 0, result.stderr
    summary = _last_json(result.stdout)["summary"]
    assert summary["files"][0]["file"] == "sample_payment.csv"
    assert summary["ingested"] == 6
    assert summary["duplicates"] == 1
    assert summary["rejected"] == 1


def test_mock_client_default_seed_path_and_required_methods(tmp_path, monkeypatch):
    seed = ROOT / "src" / "mock_netsuite" / "data.json"
    assert seed.is_file()
    invoices = json.loads(seed.read_text(encoding="utf-8"))["invoices"]["bishop-lifting"]
    assert len(invoices) == 20
    assert len({invoice["invoice_number"] for invoice in invoices}) == 20

    monkeypatch.delenv("MOCK_NETSUITE_SEED", raising=False)
    monkeypatch.delenv("MOCK_NETSUITE_DATA", raising=False)
    erp = MockNetSuiteClient(tmp_path / "state.json")
    open_invoices = erp.get_open_invoices("bishop-lifting")
    assert len(open_invoices) == 20
    assert all(invoice.balance_due > 0 for invoice in open_invoices)
    applied = erp.apply_payment("bishop-lifting", "pay_seed", "BL-1001", 12500.0, "2026-12-18")
    assert applied["invoice_status"] == "payment_applied"
    exception = erp.create_exception("bishop-lifting", {"payment_id": "pay_seed", "amount_usd": 1.0})
    assert exception["status"] == "open" and exception["exception_id"] == "EXC-00001"


def test_erp_client_falls_back_to_mock_without_credentials():
    cfg = cfg_for("customer-a")
    assert isinstance(build_erp_client(cfg, {}), MockNetSuiteClient)
    partial = {"NETSUITE_MODE": "auto", "NETSUITE_BASE_URL": "https://ns.example.test", "NETSUITE_CLIENT_ID": "id"}
    with pytest.raises(ERPError):
        build_erp_client(cfg, partial)
    full = {
        "NETSUITE_MODE": "auto",
        "NETSUITE_BASE_URL": "https://ns.example.test",
        "NETSUITE_CLIENT_ID": "id",
        "NETSUITE_CLIENT_SECRET": "secret",
    }
    assert isinstance(build_erp_client(cfg, full), NetSuiteHttpClient)
    assert isinstance(build_erp_client(cfg, {**full, "NETSUITE_MODE": "mock"}), MockNetSuiteClient)


# -------------------------------------------------------- matching failures
def test_matching_failure_paths_unknown_strategy_and_invalid_multi_amount():
    cfg = cfg_for("customer-a")
    invoices = [
        OpenInvoice("NS-1", "BL-1001", "Bishop Lifting Products", 12500.00),
        OpenInvoice("NS-2", "BL-1003", "Bishop Lifting", 4300.50),
    ]
    payment = {"amount_usd": 12500.0, "payer_name": "Bishop Lifting Products", "invoice_number": "BL-1001", "notes": ""}

    unknown = replace(
        cfg,
        matching_rules=replace(cfg.matching_rules, enabled_strategies=["not_a_strategy"], allow_multi_invoice=False),
    )
    result = MatchingEngine(unknown, invoices).match(payment)
    assert not result.matched and "not_a_strategy: unknown strategy" in result.reason

    disabled = replace(cfg, matching_rules=replace(cfg.matching_rules, enabled_strategies=[], allow_multi_invoice=False))
    result = MatchingEngine(disabled, invoices).match(payment)
    assert not result.matched and result.reason == "no strategy enabled"

    # Multi-invoice rejects a non-positive amount and falls through to the other strategies.
    engine = MatchingEngine(cfg, invoices)
    result = engine.match({"amount_usd": -100.0, "payer_name": "Unknown", "invoice_number": "BL-1001, BL-1003", "notes": ""})
    assert not result.matched and "multi: payment amount must be positive" in result.reason

    # A second payment for an already-paid invoice does not match.
    paid = engine.match({"amount_usd": 4300.50, "payer_name": "Bishop Lifting", "invoice_number": "BL-1003", "notes": ""})
    assert paid.matched and paid.invoice_number == "BL-1003"
    again = engine.match({"amount_usd": 4300.50, "payer_name": "Bishop Lifting", "invoice_number": "BL-1003", "notes": ""})
    assert not again.matched and "already paid" in again.reason


def test_match_payments_ignores_corrupt_leftover_dlq_payload(tmp_path):
    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)
    store.mark_unmatched("bishop-lifting", "pay_bad:leftover", "payment_bad.csv", "{not-json", "broken payload", 3)

    summary = match_payments(cfg, store, erp, LOGGER)
    assert summary["matched"] == 0 and summary["unmatched"] == 0
    assert summary["leftovers_retried"] == 0
    row = store.get_dlq("bishop-lifting")[0]
    assert row["status"] == "open" and row["attempts"] == 1


# ------------------------------------------------------------------- dry run
def test_reconcile_dry_run_plans_erp_writes_without_changing_state(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(base, exception_routing=replace(base.exception_routing, slack_webhook=None, email=None))
    env = {"DB_PATH": str(tmp_path / "adapter.sqlite"), "REPORTS_DIR": str(tmp_path / "reports")}
    mock_path = tmp_path / "mock.json"
    erp = FlakyERP(mock_path, SEED)
    before = mock_path.read_text(encoding="utf-8")
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-18,12500.00,Bishop Lifting Products,BL-1001,ACH,Payment for BL-1001\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    files = [RawFile("payment_dry.csv", content)]

    report = reconcile(cfg, env, "customer-a", write_back=True, dry_run=True, logger=LOGGER, erp=erp, files=files)

    assert report["dry_run"] is True
    planned = report["planned"]
    assert [item["invoice_number"] for item in planned["invoice_write_backs"]] == ["BL-1001"]
    assert planned["invoice_write_backs"][0]["amount_usd"] == 12500.0
    assert planned["invoice_write_backs"][0]["payment_id"].startswith("pay_")
    assert len(planned["exceptions_to_create"]) == 1
    from decimal import Decimal
    assert planned["exceptions_to_create"][0]["amount_usd"] == Decimal("777.77")
    assert planned["exceptions_to_create"][0]["invoice_number"] == "BL-9999"
    assert planned["exceptions_to_resolve"] == []

    assert report["write_back"]["enabled"] is True
    assert report["write_back"]["dry_run"] is True
    assert report["write_back"]["invoices_updated"] == 0
    assert report["write_back"]["exceptions_resolved"] == 0
    assert report["write_back"]["would_update_invoices"] == 1
    assert report["write_back"]["would_create_exceptions"] == 1
    assert report["write_back"]["would_resolve_exceptions"] == 0
    assert report["summary"]["matched"] == 1 and report["summary"]["unmatched"] == 1
    assert report["summary"]["exceptions"] == 1

    # The ERP file, live database, and latest report are all unchanged.
    assert erp.apply_calls == []
    assert mock_path.read_text(encoding="utf-8") == before
    assert not Path(env["DB_PATH"]).exists()
    dry_report = Path(report["report_path"])
    assert dry_report.is_file() and "dry_run" in dry_report.name
    assert not (tmp_path / "reports" / "latest_customer-a.json").exists()

    # The same files still apply on the next real run: the dry run consumed nothing.
    real = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, erp=erp, files=files)
    assert real["dry_run"] is False
    assert real["planned"] == {"invoice_write_backs": [], "exceptions_to_create": [], "exceptions_to_resolve": []}
    assert real["write_back"]["invoices_updated"] == 1
    assert real["summary"]["exceptions"] == 1
    assert erp.apply_calls == ["BL-1001"]
    data = json.loads(mock_path.read_text(encoding="utf-8"))
    assert len(data["applications"]) == 1
    assert len(data["exceptions"]) == 1 and data["exceptions"][0]["status"] == "open"


def test_reconcile_dry_run_plans_exception_resolution_without_resolving(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(base, exception_routing=replace(base.exception_routing, slack_webhook=None, email=None))
    env = {"DB_PATH": str(tmp_path / "adapter.sqlite"), "REPORTS_DIR": str(tmp_path / "reports")}
    mock_path = tmp_path / "mock.json"
    erp = FlakyERP(mock_path, SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    first = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, erp=erp,
                      files=[RawFile("payment_dry2.csv", content)])
    assert first["summary"]["exceptions"] == 1

    _add_invoice(mock_path, "bishop-lifting", {
        "invoice_id": "NS-BL-9999", "invoice_number": "BL-9999", "customer_name": "Unknown Payer",
        "balance_due": 777.77, "currency": "USD", "status": "open",
    })
    erp = FlakyERP(mock_path, SEED)
    dry = reconcile(cfg, env, "customer-a", write_back=True, dry_run=True, logger=LOGGER, erp=erp, files=[])
    assert [item["invoice_number"] for item in dry["planned"]["invoice_write_backs"]] == ["BL-9999"]
    assert [item["exception_id"] for item in dry["planned"]["exceptions_to_resolve"]] == ["EXC-00001"]
    assert dry["write_back"]["invoices_updated"] == 0
    assert dry["write_back"]["would_update_invoices"] == 1
    assert dry["write_back"]["would_resolve_exceptions"] == 1
    assert erp.apply_calls == []
    erp_data = json.loads(mock_path.read_text(encoding="utf-8"))
    assert erp_data["applications"] == []
    assert erp_data["exceptions"][0]["status"] == "open"

    live = Storage(env["DB_PATH"])
    try:
        assert len(live.open_exceptions("bishop-lifting")) == 1
        assert live.counts("bishop-lifting")["write_backs_total"] == 0
        dlq = live.dlq_entries("bishop-lifting", ("open",))
        assert dlq and all(row["status"] == "open" for row in dlq)
    finally:
        live.close()

    real = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, erp=erp, files=[])
    assert real["write_back"]["invoices_updated"] == 1
    assert real["write_back"]["exceptions_resolved"] == 1
    assert json.loads(mock_path.read_text(encoding="utf-8"))["exceptions"][0]["status"] == "resolved"


def test_cli_reconcile_dry_run_shows_plan_and_changes_nothing(tmp_path):
    data_dir = tmp_path / "data"
    shutil.copytree(ROOT / "sample_data" / "inbound", data_dir / "inbound")
    env = _cli_env(tmp_path, SFTP_LOCAL_DIR=str(data_dir))

    result = _run(ROOT / "adapter.py", env, "reconcile", "--customer", "customer-a", "--dry-run")
    assert result.returncode == 0, result.stderr
    payload = _last_json(result.stdout)
    assert payload["dry_run"] is True
    assert payload["write_back"]["dry_run"] is True
    assert payload["write_back"]["invoices_updated"] == 0
    assert payload["write_back"]["would_update_invoices"] == 6
    assert payload["write_back"]["would_create_exceptions"] == 3
    assert len(payload["planned"]["invoice_write_backs"]) == 6
    assert len(payload["planned"]["exceptions_to_create"]) == 3
    assert payload["summary"]["matched"] == 5 and payload["summary"]["unmatched"] == 1
    assert not Path(env["DB_PATH"]).exists()
    dry_report = Path(payload["report_path"])
    assert dry_report.is_file() and "dry_run" in dry_report.name
    assert not (tmp_path / "reports" / "latest_customer-a.json").exists()
    erp_state = json.loads(Path(env["MOCK_NETSUITE_DATA"]).read_text(encoding="utf-8"))
    assert erp_state["applications"] == [] and erp_state["exceptions"] == []


# ------------------------------------------------------- write-back failures
class FlakyERP(MockNetSuiteClient):
    def __init__(self, data_path, seed_path=None):
        super().__init__(data_path, seed_path)
        self.fail_invoices: set[str] = set()
        self.fail_exceptions = False
        self.fail_resolve = False
        self.apply_calls: list[str] = []

    def apply_payment(self, customer_id, payment_id, invoice_number, amount, paid_at=None):
        self.apply_calls.append(invoice_number)
        if invoice_number in self.fail_invoices:
            raise RuntimeError(f"ERP unavailable for {invoice_number}")
        return super().apply_payment(customer_id, payment_id, invoice_number, amount, paid_at)

    def create_exception(self, customer_id, payload):
        if self.fail_exceptions:
            raise RuntimeError("ERP exception endpoint down")
        return super().create_exception(customer_id, payload)

    def resolve_exception(self, customer_id, exception_id, resolution=None):
        if self.fail_resolve:
            raise RuntimeError(f"resolve failed for {exception_id}")
        return super().resolve_exception(customer_id, exception_id, resolution)


def test_write_back_records_error_and_retries_pending_match(tmp_path):
    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    erp = FlakyERP(tmp_path / "mock.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-18,12500.00,Bishop Lifting Products,BL-1001,ACH,Payment for BL-1001\n"
        "2026-12-18,4300.50,Bishop Lifting,BL-1003,ACH,Payment for BL-1003\n"
    ).encode()
    ingest_files(cfg, store, [RawFile("payment_two.csv", content)], LOGGER)
    assert match_payments(cfg, store, erp, LOGGER)["matched"] == 2

    erp.fail_invoices = {"BL-1001"}
    first = write_back_matched(cfg, store, erp, LOGGER)
    assert first["invoices_updated"] == 1
    assert [error["invoice_number"] for error in first["errors"]] == ["BL-1001"]
    assert "ERP unavailable for BL-1001" in first["errors"][0]["error"]
    pending = store.matched_pending_writeback("bishop-lifting")
    assert [row["invoice_number"] for row in pending] == ["BL-1001"]
    assert store.counts("bishop-lifting")["write_backs_total"] == 1

    erp.fail_invoices = set()
    second = write_back_matched(cfg, store, erp, LOGGER)
    assert second["invoices_updated"] == 1 and second["errors"] == []
    assert store.matched_pending_writeback("bishop-lifting") == []
    assert erp.apply_calls.count("BL-1003") == 1
    assert erp.apply_calls.count("BL-1001") == 2
    apps = json.loads((tmp_path / "mock.json").read_text())["applications"]
    assert {app["invoice_number"] for app in apps} == {"BL-1001", "BL-1003"}


def test_reconcile_survives_erp_write_and_exception_failures(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(
        base,
        exception_routing=replace(base.exception_routing, slack_webhook=None, email=None),
    )
    env = {"REPORTS_DIR": str(tmp_path / "reports")}
    store = Storage(":memory:")
    erp = FlakyERP(tmp_path / "mock.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-18,12500.00,Bishop Lifting Products,BL-1001,ACH,Payment for BL-1001\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    files = [RawFile("payment_two.csv", content)]

    erp.fail_invoices = {"BL-1001"}
    erp.fail_exceptions = True
    first = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=files)
    assert first["summary"]["matched"] == 1 and first["summary"]["unmatched"] == 1
    assert first["write_back"]["invoices_updated"] == 0
    assert len(first["write_back"]["errors"]) == 1
    assert first["summary"]["exceptions"] == 0
    assert store.counts("bishop-lifting")["exceptions_total"] == 0
    assert Path(first["report_path"]).is_file()

    erp.fail_invoices = set()
    erp.fail_exceptions = False
    second = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert second["write_back"]["invoices_updated"] == 1
    assert second["write_back"]["errors"] == []
    assert second["summary"]["exceptions"] == 1
    assert store.counts("bishop-lifting")["exceptions_total"] == 1
    assert second["channels"] == []


class _Response:
    def __init__(self, status_code: int, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


class _Session:
    def __init__(self, post_responses=None, request_responses=None):
        self.post_responses = list(post_responses or [])
        self.request_responses = list(request_responses or [])
        self.posts = 0
        self.requests = []

    def post(self, url, data=None, timeout=None):
        self.posts += 1
        return self.post_responses.pop(0)

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.requests.append((method, url, json, headers))
        return self.request_responses.pop(0)


def _http_client(session: _Session, max_attempts: int = 3) -> NetSuiteHttpClient:
    return NetSuiteHttpClient(
        base_url="https://ns.example.test/api",
        token_url="https://ns.example.test/oauth/token",
        client_id="id",
        client_secret="secret",
        max_attempts=max_attempts,
        sleep=lambda _: None,
        session=session,
    )


def test_http_erp_retries_transient_errors_and_refreshes_token():
    # Token endpoint 5xx is retried.
    session = _Session(
        post_responses=[_Response(503), _Response(200, {"access_token": "tok-1", "expires_in": 3600})],
        request_responses=[_Response(200, {"invoice_status": "payment_applied", "application_id": "APP-1"})],
    )
    result = _http_client(session).apply_payment("bishop-lifting", "pay_1", "BL-1001", 12500.0)
    assert result["application_id"] == "APP-1"
    assert session.posts == 2
    assert session.requests[0][3]["Authorization"] == "Bearer tok-1"

    # 401 clears the cached token; the retry fetches a fresh token and succeeds.
    session = _Session(
        post_responses=[
            _Response(200, {"access_token": "tok-old", "expires_in": 3600}),
            _Response(200, {"access_token": "tok-new", "expires_in": 3600}),
        ],
        request_responses=[_Response(401, {"error": "expired"}), _Response(200, {"invoice_status": "payment_applied"})],
    )
    result = _http_client(session).apply_payment("bishop-lifting", "pay_1", "BL-1001", 12500.0)
    assert result["invoice_status"] == "payment_applied"
    assert session.posts == 2
    assert [item[3]["Authorization"] for item in session.requests] == ["Bearer tok-old", "Bearer tok-new"]

    # Exhausted 5xx on the request path raises TransientError after max_attempts.
    session = _Session(
        post_responses=[_Response(200, {"access_token": "tok", "expires_in": 3600})],
        request_responses=[_Response(500), _Response(500), _Response(500)],
    )
    with pytest.raises(TransientError, match="NetSuite HTTP 500"):
        _http_client(session).apply_payment("bishop-lifting", "pay_1", "BL-1001", 12500.0)
    assert session.posts == 1 and len(session.requests) == 3

    # A 400 is a permanent error: no retry.
    session = _Session(
        post_responses=[_Response(200, {"access_token": "tok", "expires_in": 3600})],
        request_responses=[_Response(400, text="bad invoice")],
    )
    with pytest.raises(ERPError, match="HTTP 400"):
        _http_client(session).apply_payment("bishop-lifting", "pay_1", "BL-1001", 12500.0)
    assert len(session.requests) == 1

    # Token endpoint 4xx is permanent: no retry.
    session = _Session(post_responses=[_Response(401, text="bad client")])
    with pytest.raises(ERPError, match="token endpoint HTTP 401"):
        _http_client(session).apply_payment("bishop-lifting", "pay_1", "BL-1001", 12500.0)
    assert session.posts == 1


# ----------------------------------------------------------- SFTP failures
class _FakeSSHException(Exception):
    pass


class _FakeBadHostKeyException(Exception):
    pass


class _RejectPolicy:
    pass


def _install_fake_paramiko(monkeypatch, client_cls):
    namespace = types.SimpleNamespace(
        SSHClient=client_cls,
        RejectPolicy=_RejectPolicy,
        BadHostKeyException=_FakeBadHostKeyException,
        SSHException=_FakeSSHException,
    )
    monkeypatch.setitem(sys.modules, "paramiko", namespace)


def _sftp_cfg():
    return replace(cfg_for("customer-a"), sftp_host="sftp.example.test")


def _sftp_env(tmp_path):
    known = tmp_path / "known_hosts"
    known.write_text("sftp.example.test ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey\n", encoding="utf-8")
    return {"SFTP_USERNAME": "ar-drop", "SFTP_PASSWORD": "secret", "SFTP_KNOWN_HOSTS_PATH": str(known)}


def _patch_fast_retry(monkeypatch):
    def fast_retry(fn, **kwargs):
        kwargs["sleep"] = lambda _: None
        return with_retry(fn, **kwargs)

    monkeypatch.setattr(sources, "with_retry", fast_retry)


def test_sftp_connection_errors_retry_then_raise_transient(tmp_path, monkeypatch):
    _patch_fast_retry(monkeypatch)
    cfg, env = _sftp_cfg(), _sftp_env(tmp_path)
    clients = []

    class FailingClient:
        def __init__(self):
            self.closed = False
            clients.append(self)

        def load_host_keys(self, path):
            pass

        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, *args, **kwargs):
            raise OSError("connection refused")

        def close(self):
            self.closed = True

    _install_fake_paramiko(monkeypatch, FailingClient)
    with pytest.raises(TransientError, match="SFTP connection error: connection refused"):
        sources.fetch_files(cfg, env)
    assert len(clients) == 4
    assert all(client.closed for client in clients)

    clients.clear()

    class AuthFailClient(FailingClient):
        def connect(self, *args, **kwargs):
            raise _FakeSSHException("Authentication failed")

    _install_fake_paramiko(monkeypatch, AuthFailClient)
    with pytest.raises(TransientError, match="SFTP error: Authentication failed"):
        sources.fetch_files(cfg, env)
    assert len(clients) == 4

    clients.clear()

    class BadKeyClient(FailingClient):
        def connect(self, *args, **kwargs):
            raise _FakeBadHostKeyException("host key changed")

    _install_fake_paramiko(monkeypatch, BadKeyClient)
    with pytest.raises(ConfigError, match="host key mismatch"):
        sources.fetch_files(cfg, env)
    assert len(clients) == 1

    clients.clear()

    class FailingSFTP:
        def __init__(self, owner):
            self.owner = owner

        def listdir(self, directory):
            raise OSError("permission denied")

        def close(self):
            self.owner.sftp_closed = True

    class ReadFailClient(FailingClient):
        def __init__(self):
            super().__init__()
            self.sftp_closed = False

        def connect(self, *args, **kwargs):
            pass

        def open_sftp(self):
            return FailingSFTP(self)

    _install_fake_paramiko(monkeypatch, ReadFailClient)
    with pytest.raises(TransientError, match="SFTP connection error: permission denied"):
        sources.fetch_files(cfg, env)
    assert len(clients) == 4
    assert all(client.sftp_closed and client.closed for client in clients)


# ---------------------------------------------------- Slack / SMTP failures
def test_slack_notification_handles_errors_and_retries(monkeypatch):
    import requests

    responses = []
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json))
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(requests, "post", fake_post)
    assert notify.send_slack(None, "hello", logger=LOGGER, sleep=lambda _: None) is False
    assert calls == []

    responses[:] = [_Response(200)]
    assert notify.send_slack("https://hooks.example.test/x", "hello", logger=LOGGER, sleep=lambda _: None) is True
    assert calls[0][1] == {"text": "hello"}

    # 4xx is permanent: fail at once and return False (does not stop the run).
    calls.clear()
    responses[:] = [_Response(400, text="invalid_payload")]
    assert notify.send_slack("https://hooks.example.test/x", "hello", logger=LOGGER, sleep=lambda _: None) is False
    assert len(calls) == 1

    # 429 and 5xx are retried with backoff; exhausted retries return False.
    calls.clear()
    sleeps = []
    responses[:] = [_Response(429), _Response(503), _Response(503)]
    sent = notify.send_slack(
        "https://hooks.example.test/x", "hello", logger=LOGGER, max_attempts=3, sleep=sleeps.append
    )
    assert sent is False and len(calls) == 3
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0]

    # A transient failure then success returns True.
    calls.clear()
    responses[:] = [_Response(500), _Response(200)]
    assert notify.send_slack("https://hooks.example.test/x", "hello", logger=LOGGER, sleep=lambda _: None) is True
    assert len(calls) == 2

    # Unexpected network errors are caught and reported as False.
    calls.clear()
    responses[:] = [ConnectionError("network down")]
    sent = notify.send_slack(
        "https://hooks.example.test/x", "hello", logger=LOGGER, max_attempts=2, sleep=lambda _: None
    )
    assert sent is False and len(calls) == 2


class _FakeSMTP:
    instances = []
    fail_send = False
    starttls_unsupported = False
    connect_error = None

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.starttls_called = False
        self.logged_in = None
        self.message = None
        self.closed = False
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        if _FakeSMTP.connect_error is not None:
            raise _FakeSMTP.connect_error
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def starttls(self):
        self.starttls_called = True
        if _FakeSMTP.starttls_unsupported:
            raise notify.smtplib.SMTPNotSupportedError("no starttls")

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message):
        if _FakeSMTP.fail_send:
            raise notify.smtplib.SMTPException("send failed")
        self.message = message


def test_email_notification_skip_success_and_failure(monkeypatch):
    monkeypatch.setattr(notify.smtplib, "SMTP", _FakeSMTP)
    _FakeSMTP.instances = []
    _FakeSMTP.fail_send = False
    _FakeSMTP.starttls_unsupported = False
    _FakeSMTP.connect_error = None

    # Not configured: skipped without creating a connection.
    assert notify.send_email({}, "ar@example.test", "subject", "body", logger=LOGGER) is False
    assert notify.send_email({"SMTP_HOST": "smtp.example.test"}, None, "subject", "body", logger=LOGGER) is False
    assert _FakeSMTP.instances == []

    env = {
        "SMTP_HOST": "smtp.example.test",
        "SMTP_PORT": "587",
        "SMTP_USERNAME": "mailer",
        "SMTP_PASSWORD": "secret",
        "SMTP_FROM": "adapter@stuut.test",
    }
    assert notify.send_email(env, "ar@example.test", "Exceptions", "3 unmatched", logger=LOGGER) is True
    sent = _FakeSMTP.instances[-1]
    assert sent.host == "smtp.example.test" and sent.port == 587
    assert sent.starttls_called is True
    assert sent.logged_in == ("mailer", "secret")
    assert sent.message["From"] == "adapter@stuut.test"
    assert sent.message["To"] == "ar@example.test"
    assert sent.message["Subject"] == "Exceptions"
    assert sent.message.get_content().strip() == "3 unmatched"
    assert sent.closed is True

    # STARTTLS unsupported is tolerated and the mail is still sent.
    _FakeSMTP.starttls_unsupported = True
    assert notify.send_email(env, "ar@example.test", "Exceptions", "body", logger=LOGGER) is True
    assert _FakeSMTP.instances[-1].message is not None

    # Port 25 does not try STARTTLS and no username means no login.
    env_simple = {"SMTP_HOST": "smtp.example.test", "SMTP_PORT": "25", "SMTP_FROM": "a@b.test"}
    start_count = len(_FakeSMTP.instances)
    assert notify.send_email(env_simple, "ar@example.test", "Exceptions", "body", logger=LOGGER) is True
    simple = _FakeSMTP.instances[start_count]
    assert simple.starttls_called is False and simple.logged_in is None

    # send_message error and connection error return False and do not raise.
    _FakeSMTP.starttls_unsupported = False
    _FakeSMTP.fail_send = True
    assert notify.send_email(env, "ar@example.test", "Exceptions", "body", logger=LOGGER) is False
    _FakeSMTP.fail_send = False
    _FakeSMTP.connect_error = OSError("smtp unreachable")
    assert notify.send_email(env, "ar@example.test", "Exceptions", "body", logger=LOGGER) is False


def test_route_unmatched_notification_failures_are_reported_not_fatal(tmp_path, monkeypatch):
    base = cfg_for("customer-a")
    cfg = replace(
        base,
        exception_routing=replace(
            base.exception_routing,
            slack_webhook="https://hooks.example.test/x",
            email="ar@example.test",
        ),
    )
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    store = Storage(":memory:")
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)
    ingest_files(cfg, store, [RawFile("payment_bad.csv", content)], LOGGER)
    summary = match_payments(cfg, store, erp, LOGGER)

    notices = []

    def fail_slack(webhook, text, **kwargs):
        notices.append(("slack", webhook))
        return False

    def fail_email(env, to_address, subject, body, **kwargs):
        notices.append(("email", to_address))
        return False

    monkeypatch.setattr(notify, "send_slack", fail_slack)
    monkeypatch.setattr(notify, "send_email", fail_email)
    env = {"SMTP_HOST": "smtp.example.test"}
    result = route_unmatched(cfg, store, erp, env, summary, LOGGER)
    assert result == {"exceptions_created": 1, "channels": []}
    assert [item[0] for item in notices] == ["slack", "email"]
    assert store.counts(cfg.customer_id)["exceptions_total"] == 1

    # A second run finds the exception and does not notify again.
    notices.clear()
    again = route_unmatched(cfg, store, erp, env, summary, LOGGER)
    assert again == {"exceptions_created": 0, "channels": []}
    assert notices == []

    # Successful channels are reported when both sends succeed.
    monkeypatch.setattr(notify, "send_slack", lambda *args, **kwargs: True)
    monkeypatch.setattr(notify, "send_email", lambda *args, **kwargs: True)
    store2 = Storage(":memory:")
    erp2 = MockNetSuiteClient(tmp_path / "mock2.json", SEED)
    ingest_files(cfg, store2, [RawFile("payment_bad.csv", content)], LOGGER)
    summary2 = match_payments(cfg, store2, erp2, LOGGER)
    result2 = route_unmatched(cfg, store2, erp2, env, summary2, LOGGER)
    assert result2 == {"exceptions_created": 1, "channels": ["slack", "email"]}


# --------------------------------------------------- exception resolution
def _add_invoice(mock_path: Path, customer_id: str, invoice: dict) -> None:
    data = json.loads(mock_path.read_text(encoding="utf-8"))
    data["invoices"][customer_id].append(invoice)
    mock_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def test_recovered_leftover_closes_open_erp_exception(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(base, exception_routing=replace(base.exception_routing, slack_webhook=None, email=None))
    env = {"REPORTS_DIR": str(tmp_path / "reports")}
    store = Storage(":memory:")
    mock_path = tmp_path / "mock.json"
    erp = MockNetSuiteClient(mock_path, SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-21,6000.00,Bishop Lifting Products,\"BL-1007, BL-1008\",ACH,Lump sum for two invoices\n"
    ).encode()
    files = [RawFile("payment_multi.csv", content)]

    first = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=files)
    assert first["summary"]["leftovers"] == 1 and first["summary"]["exceptions"] == 1
    assert first["write_back"]["exceptions_resolved"] == 0
    exceptions = json.loads(mock_path.read_text()) ["exceptions"]
    assert len(exceptions) == 1 and exceptions[0]["status"] == "open"
    assert len(store.open_exceptions("bishop-lifting")) == 1

    # The leftover later matches a new open invoice; write-back applies it and resolves the exception.
    _add_invoice(mock_path, "bishop-lifting", {
        "invoice_id": "NS-BL-2001", "invoice_number": "BL-2001", "customer_name": "Bishop Lifting Products",
        "balance_due": 670.0, "currency": "USD", "status": "open",
    })
    erp = MockNetSuiteClient(mock_path, SEED)
    second = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert second["summary"]["matched"] == 1
    assert second["write_back"]["invoices_updated"] == 1
    assert second["write_back"]["exceptions_resolved"] == 1
    assert second["write_back"]["exception_errors"] == []
    assert store.open_exceptions("bishop-lifting") == []
    assert store.counts("bishop-lifting")["exceptions_resolved"] == 1
    exceptions = json.loads(mock_path.read_text())["exceptions"]
    assert len(exceptions) == 1
    assert exceptions[0]["status"] == "resolved"
    assert "matched and applied" in exceptions[0]["resolution"]
    assert exceptions[0].get("resolved_at")

    # Later runs do not resolve or create anything again.
    third = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert third["write_back"]["exceptions_resolved"] == 0
    assert third["summary"]["exceptions"] == 0
    assert len(json.loads(mock_path.read_text())["exceptions"]) == 1


def test_recovered_unmatched_payment_closes_open_erp_exception(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(base, exception_routing=replace(base.exception_routing, slack_webhook=None, email=None))
    env = {"REPORTS_DIR": str(tmp_path / "reports")}
    store = Storage(":memory:")
    mock_path = tmp_path / "mock.json"
    erp = MockNetSuiteClient(mock_path, SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    files = [RawFile("payment_x.csv", content)]

    first = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=files)
    assert first["summary"]["unmatched"] == 1 and first["summary"]["exceptions"] == 1
    assert first["write_back"]["exceptions_resolved"] == 0
    assert json.loads(mock_path.read_text())["exceptions"][0]["status"] == "open"

    _add_invoice(mock_path, "bishop-lifting", {
        "invoice_id": "NS-BL-9999", "invoice_number": "BL-9999", "customer_name": "Unknown Payer",
        "balance_due": 777.77, "currency": "USD", "status": "open",
    })
    erp = MockNetSuiteClient(mock_path, SEED)
    second = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert second["summary"]["matched"] == 1
    assert second["write_back"]["invoices_updated"] == 1
    assert second["write_back"]["exceptions_resolved"] == 1
    exceptions = json.loads(mock_path.read_text())["exceptions"]
    assert len(exceptions) == 1
    assert exceptions[0]["status"] == "resolved"
    assert exceptions[0]["resolution"].startswith("resolved: payment ")
    assert store.counts("bishop-lifting")["exceptions_open"] == 0


def test_exception_resolution_failure_stays_open_and_retries(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(base, exception_routing=replace(base.exception_routing, slack_webhook=None, email=None))
    env = {"REPORTS_DIR": str(tmp_path / "reports")}
    store = Storage(":memory:")
    mock_path = tmp_path / "mock.json"
    erp = FlakyERP(mock_path, SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    first = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp,
                      files=[RawFile("payment_x.csv", content)])
    assert first["summary"]["exceptions"] == 1

    _add_invoice(mock_path, "bishop-lifting", {
        "invoice_id": "NS-BL-9999", "invoice_number": "BL-9999", "customer_name": "Unknown Payer",
        "balance_due": 777.77, "currency": "USD", "status": "open",
    })
    erp = FlakyERP(mock_path, SEED)
    erp.fail_resolve = True
    second = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert second["write_back"]["invoices_updated"] == 1
    assert second["write_back"]["exceptions_resolved"] == 0
    assert [err["exception_id"] for err in second["write_back"]["exception_errors"]] == ["EXC-00001"]
    assert "resolve failed for EXC-00001" in second["write_back"]["exception_errors"][0]["error"]
    assert len(store.open_exceptions("bishop-lifting")) == 1
    assert json.loads(mock_path.read_text())["exceptions"][0]["status"] == "open"

    erp.fail_resolve = False
    third = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert third["write_back"]["invoices_updated"] == 0
    assert third["write_back"]["exceptions_resolved"] == 1
    assert third["write_back"]["exception_errors"] == []
    assert store.open_exceptions("bishop-lifting") == []
    assert json.loads(mock_path.read_text())["exceptions"][0]["status"] == "resolved"


def test_local_only_exception_is_marked_resolved_on_recovery(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(
        base,
        exception_routing=replace(
            base.exception_routing, slack_webhook=None, email=None, create_stuut_dispute=False
        ),
    )
    env = {"REPORTS_DIR": str(tmp_path / "reports")}
    store = Storage(":memory:")
    mock_path = tmp_path / "mock.json"
    erp = MockNetSuiteClient(mock_path, SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    first = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp,
                      files=[RawFile("payment_x.csv", content)])
    assert first["summary"]["exceptions"] == 1
    local_rows = store.open_exceptions("bishop-lifting")
    assert len(local_rows) == 1 and local_rows[0]["routed_to"] == "local_only"
    assert json.loads(mock_path.read_text())["exceptions"] == []

    _add_invoice(mock_path, "bishop-lifting", {
        "invoice_id": "NS-BL-9999", "invoice_number": "BL-9999", "customer_name": "Unknown Payer",
        "balance_due": 777.77, "currency": "USD", "status": "open",
    })
    erp = MockNetSuiteClient(mock_path, SEED)
    second = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert second["write_back"]["exceptions_resolved"] == 1
    assert store.open_exceptions("bishop-lifting") == []
    assert json.loads(mock_path.read_text())["exceptions"] == []


def test_mock_client_resolve_exception_is_idempotent_and_rejects_unknown(tmp_path):
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)
    created = erp.create_exception("bishop-lifting", {"payment_id": "pay_1", "amount_usd": 10.0})
    resolved = erp.resolve_exception("bishop-lifting", created["exception_id"], "matched")
    assert resolved["status"] == "resolved" and resolved["resolution"] == "matched"
    first_resolved_at = resolved["resolved_at"]
    again = erp.resolve_exception("bishop-lifting", created["exception_id"], "other note")
    assert again["status"] == "resolved"
    assert again["resolution"] == "matched"
    assert again["resolved_at"] == first_resolved_at
    with pytest.raises(MockNetSuiteError, match="not found"):
        erp.resolve_exception("bishop-lifting", "EXC-99999", "missing")
    with pytest.raises(MockNetSuiteError, match="not found"):
        erp.resolve_exception("acme-industrial", created["exception_id"], "wrong customer")


def test_http_erp_resolve_exception_posts_resolution():
    session = _Session(
        post_responses=[_Response(200, {"access_token": "tok", "expires_in": 3600})],
        request_responses=[_Response(200, {"exception_id": "EXC-00001", "status": "resolved"})],
    )
    result = _http_client(session).resolve_exception("bishop-lifting", "EXC-00001", "matched and applied")
    assert result["status"] == "resolved"
    method, url, body, headers = session.requests[0]
    assert method == "POST" and url.endswith("/exception/resolve")
    assert body == {
        "customer_id": "bishop-lifting",
        "exception_id": "EXC-00001",
        "resolution": "matched and applied",
    }
    assert headers["Authorization"] == "Bearer tok"

    # A 404 is permanent: no retry.
    session = _Session(
        post_responses=[_Response(200, {"access_token": "tok", "expires_in": 3600})],
        request_responses=[_Response(404, text="exception not found")],
    )
    with pytest.raises(ERPError, match="HTTP 404"):
        _http_client(session).resolve_exception("bishop-lifting", "EXC-99999")
    assert len(session.requests) == 1


def test_storage_migrates_exceptions_table_with_resolution_columns(tmp_path):
    import sqlite3

    db_path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE exceptions (
            exception_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL,
            payment_id TEXT NOT NULL,
            payload TEXT NOT NULL,
            routed_to TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        INSERT INTO exceptions VALUES ('EXC-1', 'bishop-lifting', 'pay_old', '{}', 'stuut_dispute', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = Storage(db_path)
    rows = store.open_exceptions("bishop-lifting")
    assert [row["exception_id"] for row in rows] == ["EXC-1"]
    assert rows[0]["status"] == "open"
    store.mark_exception_resolved("EXC-1", "matched")
    assert store.open_exceptions("bishop-lifting") == []
    assert store.counts("bishop-lifting")["exceptions_resolved"] == 1
    store.close()


# ------------------------------------------------- write-back idempotency
def test_http_apply_payment_sends_same_idempotency_key_on_retry():
    session = _Session(
        post_responses=[_Response(200, {"access_token": "tok", "expires_in": 3600})],
        request_responses=[
            _Response(500),
            _Response(200, {"invoice_status": "payment_applied", "application_id": "APP-1"}),
        ],
    )
    result = _http_client(session).apply_payment("bishop-lifting", "pay_7", "BL-1001", 12500.0)
    assert result["application_id"] == "APP-1"
    assert len(session.requests) == 2
    key = "bishop-lifting:pay_7:BL-1001"
    for method, url, body, headers in session.requests:
        assert headers["Idempotency-Key"] == key
        assert body["idempotency_key"] == key


def test_mock_apply_payment_is_idempotent_for_retry_and_parallel_call(tmp_path):
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)
    first = erp.apply_payment("bishop-lifting", "pay_retry", "BL-1001", 12500.0, "2026-12-18")
    second = erp.apply_payment("bishop-lifting", "pay_retry", "BL-1001", 12500.0, "2026-12-18")
    assert first["application_id"] == second["application_id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: erp.apply_payment("bishop-lifting", "pay_parallel", "BL-1003", 4300.5, "2026-12-18"),
                range(4),
            )
        )
    assert len({item["application_id"] for item in results}) == 1

    data = json.loads((tmp_path / "mock.json").read_text())
    for payment_id in ("pay_retry", "pay_parallel"):
        assert len([app for app in data["applications"] if app["payment_id"] == payment_id]) == 1
    invoices = {inv["invoice_number"]: inv for inv in data["invoices"]["bishop-lifting"]}
    assert invoices["BL-1001"]["balance_due"] == "0.00"
    assert invoices["BL-1003"]["balance_due"] == "0.00"


def test_writeback_claim_blocks_parallel_worker_and_releases_on_failure(tmp_path):
    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    erp = FlakyERP(tmp_path / "mock.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-18,12500.00,Bishop Lifting Products,BL-1001,ACH,Payment for BL-1001\n"
    ).encode()
    ingest_files(cfg, store, [RawFile("payment_one.csv", content)], LOGGER)
    assert match_payments(cfg, store, erp, LOGGER)["matched"] == 1
    pending = store.matched_pending_writeback("bishop-lifting")
    assert len(pending) == 1
    payment_id = pending[0]["payment_id"]

    # One worker owns the fresh claim; a second worker cannot also send it.
    assert store.claim_writeback(payment_id, "bishop-lifting", "BL-1001") is True
    assert store.claim_writeback(payment_id, "bishop-lifting", "BL-1001") is False
    assert store.matched_pending_writeback("bishop-lifting") == []
    store.release_writeback(payment_id, "bishop-lifting", "BL-1001")

    # A failed ERP call releases the claim; the next run retries and applies once.
    erp.fail_invoices = {"BL-1001"}
    first = write_back_matched(cfg, store, erp, LOGGER)
    assert first["invoices_updated"] == 0 and len(first["errors"]) == 1
    assert store.matched_pending_writeback("bishop-lifting")[0]["payment_id"] == payment_id
    assert store.counts("bishop-lifting")["write_backs_total"] == 0

    erp.fail_invoices = set()
    second = write_back_matched(cfg, store, erp, LOGGER)
    assert second["invoices_updated"] == 1 and second["errors"] == []
    assert store.claim_writeback(payment_id, "bishop-lifting", "BL-1001") is False
    assert store.counts("bishop-lifting")["write_backs_total"] == 1


def test_writeback_retry_after_lost_response_does_not_apply_twice(tmp_path):
    class ApplyThenFailERP(FlakyERP):
        def __init__(self, data_path, seed_path=None):
            super().__init__(data_path, seed_path)
            self.lose_next_response = True

        def apply_payment(self, customer_id, payment_id, invoice_number, amount, paid_at=None):
            result = super().apply_payment(customer_id, payment_id, invoice_number, amount, paid_at)
            if self.lose_next_response:
                self.lose_next_response = False
                raise RuntimeError("connection reset after the ERP applied the payment")
            return result

    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    erp = ApplyThenFailERP(tmp_path / "mock.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-18,12500.00,Bishop Lifting Products,BL-1001,ACH,Payment for BL-1001\n"
    ).encode()
    ingest_files(cfg, store, [RawFile("payment_lost.csv", content)], LOGGER)
    assert match_payments(cfg, store, erp, LOGGER)["matched"] == 1

    first = write_back_matched(cfg, store, erp, LOGGER)
    assert first["invoices_updated"] == 0 and len(first["errors"]) == 1
    assert store.matched_pending_writeback("bishop-lifting") != []

    second = write_back_matched(cfg, store, erp, LOGGER)
    assert second["invoices_updated"] == 1 and second["errors"] == []
    assert erp.apply_calls.count("BL-1001") == 2
    data = json.loads((tmp_path / "mock.json").read_text())
    assert len([app for app in data["applications"] if app["invoice_number"] == "BL-1001"]) == 1
    invoice = next(inv for inv in data["invoices"]["bishop-lifting"] if inv["invoice_number"] == "BL-1001")
    assert invoice["balance_due"] == "0.00"
    assert store.counts("bishop-lifting")["write_backs_total"] == 1