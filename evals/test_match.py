"""Quality gates: schema validation, duplicate detection, match accuracy, retry, write-back."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cash_adapter.config import ConfigError, find_config_path, load_config, validate_config_file  # noqa: E402
from cash_adapter.erp import MockNetSuiteClient  # noqa: E402
from cash_adapter.logging_setup import get_logger  # noqa: E402
from cash_adapter.matching import MatchingEngine, OpenInvoice, normalize_invoice_ref  # noqa: E402
from cash_adapter.pipeline import eval_run, ingest_files, match_payments, reconcile  # noqa: E402
from cash_adapter.retry import TransientError, with_retry  # noqa: E402
from cash_adapter.schema import make_payment_id, map_row, validate_record  # noqa: E402
from cash_adapter.sources import RawFile, parse_payment_file  # noqa: E402
from cash_adapter.storage import Storage  # noqa: E402

LOGGER = get_logger("tests")
CONFIG_DIR = ROOT / "config"
SEED = ROOT / "mock_netsuite" / "invoices.json"


def cfg_for(name: str):
    return load_config(find_config_path(CONFIG_DIR, name), os.environ)


def test_customer_configs_are_valid():
    for name in ("customer-a", "customer-b"):
        cfg, issues = validate_config_file(find_config_path(CONFIG_DIR, name), os.environ)
        assert issues == [], (name, issues)
        assert cfg is not None
        assert cfg.matching_rules.enabled_strategies


def test_customer_a_and_b_differ_by_config_only():
    a, b = cfg_for("customer-a"), cfg_for("customer-b")
    assert a.erp_type == "netsuite" and b.erp_type == "sap"
    assert a.matching_rules.tolerance_pct != b.matching_rules.tolerance_pct
    assert a.field_mappings["amount"] == "amount_usd"
    assert b.field_mappings["Amount"] == "amount_usd"


def test_invalid_config_lists_issues(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "customer_id: x\nerp_type: netsuite\nrealm_id: null\nsftp_host: h\nsftp_directory: rel\n"
        "file_pattern: '*.csv'\nmatching_rules:\n  tolerance_pct: -1\n  enabled_strategies: [nope]\n"
        "field_mappings:\n  a: unknown_field\nexception_routing: {}\nsync_schedule: 'not a cron'\n",
        encoding="utf-8",
    )
    cfg, issues = validate_config_file(bad, {})
    assert cfg is None
    joined = " | ".join(issues)
    assert "realm_id" in joined
    assert "sftp_directory" in joined
    assert "tolerance_pct" in joined
    assert "enabled_strategies" in joined
    assert "field_mappings" in joined
    assert "sync_schedule" in joined

    sap = tmp_path / "sap.yaml"
    sap.write_text(
        "customer_id: y\nerp_type: sap\nsftp_host: h\nsftp_directory: /in/\nfile_pattern: '*.csv'\n"
        "matching_rules:\n  tolerance_pct: 1\n  enabled_strategies: [exact_invoice_reference]\n"
        "field_mappings:\n  d: paid_at\n  a: amount_usd\n  p: payer_name\n  r: invoice_number\n"
        "exception_routing: {}\nsync_schedule: '0 6 * * *'\n",
        encoding="utf-8",
    )
    cfg, issues = validate_config_file(sap, {})
    assert cfg is None and any("account_id" in i for i in issues)
    with pytest.raises(ConfigError):
        find_config_path(tmp_path, "does-not-exist")


def test_schema_validation_valid_and_invalid_rows():
    cfg = cfg_for("customer-a")
    good = {
        "payment_date": "2026-12-18", "amount": "$12,500.00", "customer_name": "Bishop Lifting Products",
        "invoice_reference": "BL-1001", "payment_method": "ACH", "remittance_notes": "ok",
    }
    record, errors = validate_record(map_row(good, cfg.field_mappings))
    assert errors == []
    assert record["paid_at"] == "2026-12-18"
    assert record["amount_usd"] == 12500.0
    assert record["invoice_number"] == "BL-1001"

    bad = {"payment_date": "not-a-date", "amount": "abc", "customer_name": "", "invoice_reference": "BL-1",
           "payment_method": "ACH", "remittance_notes": ""}
    _, errors = validate_record(map_row(bad, cfg.field_mappings))
    assert len(errors) == 3

    negative = dict(good, amount="-5")
    _, errors = validate_record(map_row(negative, cfg.field_mappings))
    assert any("greater than zero" in e for e in errors)


def test_xlsx_parsing_and_customer_b_mapping():
    cfg = cfg_for("customer-b")
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["PaymentDate", "Amount", "Payer", "InvoiceRef", "Method", "Notes"])
    ws.append(["2026-11-03", 20000.0, "Acme Industrial Supply", "AI-2001", "ACH", "Invoice AI-2001"])
    wb.active  # keep reference
    buffer = io.BytesIO()
    wb.save(buffer)

    rows = parse_payment_file(RawFile("payment_2026-11-03.xlsx", buffer.getvalue()))
    assert len(rows) == 1
    record, errors = validate_record(map_row(rows[0], cfg.field_mappings))
    assert errors == []
    assert record["amount_usd"] == 20000.0
    assert record["invoice_number"] == "AI-2001"


def test_duplicate_detection_same_payment_twice():
    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-18,12500.00,Bishop Lifting Products,BL-1001,ACH,Payment for BL-1001\n"
    ).encode()
    first = ingest_files(cfg, store, [RawFile("payment_a.csv", content)], LOGGER)
    assert first["ingested"] == 1 and first["duplicates"] == 0
    # Same file again: skipped at file level.
    same = ingest_files(cfg, store, [RawFile("payment_a.csv", content)], LOGGER)
    assert same["ingested"] == 0 and same["skipped_files"] == ["payment_a.csv"]
    # Same payment in a new file: detected as duplicate.
    second = ingest_files(cfg, store, [RawFile("payment_b.csv", content)], LOGGER)
    assert second["ingested"] == 0 and second["duplicates"] == 1
    assert store.counts(cfg.customer_id)["duplicates_total"] == 1


def test_matching_strategies_exact_fuzzy_remittance():
    cfg = cfg_for("customer-a")
    invoices = [
        OpenInvoice("NS-1", "BL-1001", "Bishop Lifting Products", 12500.00),
        OpenInvoice("NS-2", "BL-1002", "Bishop Lifting Products", 8400.00),
        OpenInvoice("NS-3", "BL-1006", "Bishop Lifting Products", 1500.00),
    ]
    engine = MatchingEngine(cfg, invoices)

    exact = engine.match({"amount_usd": 12500.0, "payer_name": "Bishop Lifting Products", "invoice_number": "bl-1001", "notes": ""})
    assert exact.matched and exact.strategy == "exact_invoice_reference" and exact.invoice_number == "BL-1001"

    fuzzy = engine.match({"amount_usd": 8420.0, "payer_name": "Bishop Lifting Products", "invoice_number": "", "notes": "Monthly"})
    assert fuzzy.matched and fuzzy.strategy == "fuzzy_customer_amount" and fuzzy.invoice_number == "BL-1002"

    remit = engine.match({"amount_usd": 1500.0, "payer_name": "BLP Holdings LLC", "invoice_number": "", "notes": "Per remittance advice BL-1006"})
    assert remit.matched and remit.strategy == "remittance_notes_regex" and remit.invoice_number == "BL-1006"

    miss = engine.match({"amount_usd": 777.77, "payer_name": "Unknown Payer", "invoice_number": "BL-9999", "notes": "No matching invoice"})
    assert not miss.matched and "exact" in miss.reason and "fuzzy" in miss.reason and "remittance" in miss.reason


def test_tolerance_is_configurable():
    a, b = cfg_for("customer-a"), cfg_for("customer-b")
    invoice = [OpenInvoice("NS-1", "AI-2001", "Acme Industrial Supply", 10000.00)]
    payment = {"amount_usd": 10100.0, "payer_name": "Acme Industrial Supply", "invoice_number": "", "notes": ""}
    # +1% is inside customer-a tolerance (2%) but outside customer-b tolerance (0.5%).
    assert MatchingEngine(a, invoice).match(payment).matched is True
    assert MatchingEngine(b, invoice).match(payment).matched is False


def test_unmatched_payment_goes_to_dlq_and_recovers(tmp_path):
    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    ingest_files(cfg, store, [RawFile("payment_x.csv", content)], LOGGER)

    first = match_payments(cfg, store, erp, LOGGER)
    assert first["unmatched"] == 1
    assert first["unmatched_payments"][0]["dlq_status"] == "open"
    dlq = store.get_dlq(cfg.customer_id)
    assert len(dlq) == 1 and dlq[0]["status"] == "open" and dlq[0]["attempts"] == 1

    # Repeated failed runs reach dead_letter after max_match_attempts.
    match_payments(cfg, store, erp, LOGGER)
    third = match_payments(cfg, store, erp, LOGGER)
    assert third["dead_letter"] == 1
    assert store.get_dlq(cfg.customer_id)[0]["status"] == "dead_letter"

    # Recovery: the invoice appears in the ERP, then the DLQ row is rematched.
    erp.backend._data["invoices"][cfg.customer_id].append(
        {"invoice_id": "NS-BL-9999", "invoice_number": "BL-9999", "customer_name": "Unknown Payer", "balance_due": 777.77, "currency": "USD", "status": "open"}
    )
    recovered = match_payments(cfg, store, erp, LOGGER)
    assert recovered["matched"] == 1
    assert recovered["matched_payments"][0]["strategy"] == "exact_invoice_reference"
    assert store.get_dlq(cfg.customer_id)[0]["status"] == "recovered"


def test_write_back_marks_invoice_and_creates_exception(tmp_path):
    cfg = cfg_for("customer-a")
    data_dir = tmp_path / "data"
    shutil.copytree(ROOT / "sample_data" / "inbound", data_dir / "inbound")
    env = {
        "DB_PATH": str(tmp_path / "adapter.sqlite"),
        "MOCK_NETSUITE_DATA": str(tmp_path / "mock.json"),
        "REPORTS_DIR": str(tmp_path / "reports"),
        "SFTP_LOCAL_DIR": str(data_dir),
        "EVAL_REPORT_PATH": str(tmp_path / "eval_report.json"),
    }
    report = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER)
    summary = report["summary"]
    assert summary["matched"] == 4
    assert summary["unmatched"] == 1
    assert summary["exceptions"] == 1
    assert summary["duplicates"] == 1
    assert summary["rejected"] == 1
    assert report["write_back"]["invoices_updated"] == 4
    assert Path(report["report_path"]).is_file()

    data = json.loads((tmp_path / "mock.json").read_text())
    invoices = {inv["invoice_number"]: inv for inv in data["invoices"]["bishop-lifting"]}
    assert invoices["BL-1001"]["status"] == "payment_applied"
    assert invoices["BL-1001"]["balance_due"] == 0.0
    # 8420.00 paid against 8400.00: the 20.00 difference is inside the 2% tolerance.
    assert invoices["BL-1002"]["status"] == "payment_applied"
    assert invoices["BL-1002"]["balance_due"] == 0.0
    # 2200.00 paid against 2210.00: invoice stays partly open.
    assert invoices["BL-1004"]["status"] == "partially_paid"
    assert invoices["BL-1004"]["balance_due"] == 10.0
    assert len(data["exceptions"]) == 1 and data["exceptions"][0]["payload"]["invoice_number"] == "BL-9999"

    # Second reconcile is idempotent: nothing new to write back.
    again = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER)
    assert again["write_back"]["invoices_updated"] == 0
    assert again["summary"]["matched"] == 0


@pytest.mark.parametrize("name,expected_passes", [("customer-a", True), ("customer-b", True)])
def test_eval_quality_gates(tmp_path, name, expected_passes):
    cfg = cfg_for(name)
    report = eval_run(cfg, {"EVAL_REPORT_PATH": str(tmp_path / "eval_report.json")}, name, logger=LOGGER)
    gates = {g["name"]: g for g in report["gates"]}
    assert report["schema_validation"]["pass"] is True
    assert report["duplicate_detection"]["pass"] is True
    assert gates["match_precision"]["actual"] >= 0.95
    assert gates["match_recall"]["actual"] >= 0.90
    assert report["passed"] is expected_passes
    assert (tmp_path / "eval_report.json").is_file()


def test_retry_backoff_on_429_and_5xx():
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("rate limited", 429)
        return "ok"

    assert with_retry(flaky, max_attempts=4, base_delay=0.5, sleep=sleeps.append) == "ok"
    assert calls["n"] == 3
    assert len(sleeps) == 2
    assert sleeps[1] > sleeps[0]  # exponential growth (with 10% jitter)


def test_retry_does_not_retry_400_or_exhaust_forever():
    calls = {"n": 0}

    def bad_request():
        calls["n"] += 1
        raise TransientError("bad request", 400)

    with pytest.raises(TransientError):
        with_retry(bad_request, max_attempts=4, sleep=lambda _: None)
    assert calls["n"] == 1

    calls["n"] = 0

    def always_503():
        calls["n"] += 1
        raise TransientError("unavailable", 503)

    with pytest.raises(TransientError):
        with_retry(always_503, max_attempts=3, sleep=lambda _: None)
    assert calls["n"] == 3


def test_cli_end_to_end(tmp_path):
    data_dir = tmp_path / "data"
    shutil.copytree(ROOT / "sample_data" / "inbound", data_dir / "inbound")
    env = dict(os.environ)
    env.update({
        "NETSUITE_REALM_ID": "1234567_TEST",
        "SFTP_HOST": "local",
        "SFTP_LOCAL_DIR": str(data_dir),
        "DB_PATH": str(tmp_path / "adapter.sqlite"),
        "MOCK_NETSUITE_DATA": str(tmp_path / "mock.json"),
        "REPORTS_DIR": str(tmp_path / "reports"),
        "EVAL_REPORT_PATH": str(tmp_path / "eval_report.json"),
        "PYTHONPATH": str(ROOT / "src"),
    })

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "adapter.py"), *args, "--config-dir", str(CONFIG_DIR)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
        )

    def last_json(stdout: str) -> dict:
        # stdout is a JSON-lines stream: log records, then the command result last.
        return json.loads(stdout.strip().splitlines()[-1])

    validate = run("config-validate", "--customer", "customer-a")
    assert validate.returncode == 0, validate.stderr
    assert last_json(validate.stdout)["valid"] is True

    ingest = run("ingest", "--customer", "customer-a")
    assert ingest.returncode == 0, ingest.stderr
    assert last_json(ingest.stdout)["summary"]["ingested"] == 5

    match = run("match", "--customer", "customer-a")
    assert match.returncode == 0, match.stderr
    assert last_json(match.stdout)["summary"]["matched"] == 4

    reconcile_proc = run("reconcile", "--customer", "customer-a", "--write-back")
    assert reconcile_proc.returncode == 0, reconcile_proc.stderr
    summary = last_json(reconcile_proc.stdout)["summary"]
    assert summary["matched"] == 0 and summary["unmatched"] == 1  # already matched; DLQ retried

    ev = run("eval", "--customer", "customer-a")
    assert ev.returncode == 0, ev.stderr
    assert last_json(ev.stdout)["passed"] is True
    assert json.loads((tmp_path / "eval_report.json").read_text())["passed"] is True
