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
from cash_adapter.pipeline import eval_run, ingest_files, match_payments, reconcile, route_unmatched  # noqa: E402
from cash_adapter.retry import TransientError, with_retry  # noqa: E402
from cash_adapter.schema import make_payment_id, map_row, validate_record  # noqa: E402
from cash_adapter.sources import RawFile, parse_payment_file  # noqa: E402
from cash_adapter.storage import Storage  # noqa: E402

LOGGER = get_logger("tests")
CONFIG_DIR = ROOT / "config"
SEED = ROOT / "src" / "mock_netsuite" / "data.json"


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
    assert summary["matched"] == 5
    assert summary["unmatched"] == 1
    assert summary["leftovers"] == 2
    assert summary["exceptions"] == 3
    assert summary["duplicates"] == 1
    assert summary["rejected"] == 1
    assert report["write_back"]["invoices_updated"] == 6
    assert Path(report["report_path"]).is_file()

    data = json.loads((tmp_path / "mock.json").read_text())
    invoices = {inv["invoice_number"]: inv for inv in data["invoices"]["bishop-lifting"]}
    assert invoices["BL-1001"]["status"] == "payment_applied"
    assert invoices["BL-1001"]["balance_due"] == "0.00"
    # 8420.00 paid against 8400.00: the 20.00 difference is inside the 2% tolerance.
    assert invoices["BL-1002"]["status"] == "payment_applied"
    assert invoices["BL-1002"]["balance_due"] == "0.00"
    # 2200.00 paid against 2210.00: invoice stays partly open.
    assert invoices["BL-1004"]["status"] == "partially_paid"
    assert invoices["BL-1004"]["balance_due"] == "10.00"
    # 6000.00 covers BL-1007 (5000.00) and BL-1008 (330.00); the 670.00 leftover is an exception.
    assert invoices["BL-1007"]["status"] == "payment_applied" and invoices["BL-1007"]["balance_due"] == "0.00"
    assert invoices["BL-1008"]["status"] == "payment_applied" and invoices["BL-1008"]["balance_due"] == "0.00"
    assert len(data["exceptions"]) == 3
    by_invoice = {exc["payload"]["invoice_number"]: exc["payload"] for exc in data["exceptions"]}
    assert "BL-9999" in by_invoice
    leftover_exc = [exc["payload"] for exc in data["exceptions"] if exc["payload"].get("kind") == "leftover"]
    assert sorted(float(e["amount_usd"]) for e in leftover_exc) == [20, 670]

    # Second reconcile is idempotent: nothing new to write back.
    again = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER)
    assert again["write_back"]["invoices_updated"] == 0
    assert again["summary"]["matched"] == 0


def _multi_invoices():
    return [
        OpenInvoice("NS-1", "BL-2001", "Bishop Lifting Products", 5000.00),
        OpenInvoice("NS-2", "BL-2002", "Bishop Lifting Products", 3000.00),
        OpenInvoice("NS-3", "BL-2003", "Bishop Lifting Products", 2000.00),
    ]


def test_multi_invoice_allocation_and_tolerance():
    cfg = cfg_for("customer-a")
    assert cfg.matching_rules.allow_multi_invoice is True

    # Field and notes both list two invoices; 1500 is left over.
    result = MatchingEngine(cfg, _multi_invoices()).match({
        "amount_usd": 9500.0, "payer_name": "Bishop Lifting Products",
        "invoice_number": "BL-2001, BL-2002", "notes": "covering BL-2001 and BL-2002",
    })
    assert result.matched and result.strategy == "multi_invoice"
    assert [(a.invoice_number, a.amount_applied) for a in result.allocations] == [("BL-2001", 5000.0), ("BL-2002", 3000.0)]
    assert result.leftover == 1500.0
    assert result.invoice_number == "BL-2001, BL-2002"

    # Notes only, short payment: partial amount on the second invoice, no leftover.
    result = MatchingEngine(cfg, _multi_invoices()).match({
        "amount_usd": 6500.0, "payer_name": "Bishop Lifting Products",
        "invoice_number": "", "notes": "Per remittance: BL-2001 and BL-2003",
    })
    assert result.strategy == "multi_invoice"
    assert [(a.invoice_number, a.amount_applied) for a in result.allocations] == [("BL-2001", 5000.0), ("BL-2003", 1500.0)]
    assert result.leftover == 0.0

    # Overpayment inside tolerance (2% of 8000 = 160): still accounted for.
    result = MatchingEngine(cfg, _multi_invoices()).match({
        "amount_usd": 8150.0, "payer_name": "Bishop Lifting Products",
        "invoice_number": "BL-2001;BL-2002", "notes": "",
    })
    assert result.matched and result.leftover == 150.0
    assert "150.00 leftover" in result.detail

    # Payment covers only the first referenced invoice: the second open invoice
    # must not count toward total_due or difference.
    result = MatchingEngine(cfg, _multi_invoices()).match({
        "amount_usd": 5000.0, "payer_name": "Bishop Lifting Products",
        "invoice_number": "BL-2001, BL-2002", "notes": "",
    })
    assert result.strategy == "multi_invoice"
    assert [(a.invoice_number, a.amount_applied) for a in result.allocations] == [("BL-2001", 5000.0)]
    assert result.invoice_number == "BL-2001"
    assert result.leftover == 0.0 and result.difference == 0.0

    # A single reference takes the normal exact path.
    result = MatchingEngine(cfg, _multi_invoices()).match({
        "amount_usd": 5000.0, "payer_name": "Bishop Lifting Products",
        "invoice_number": "BL-2001", "notes": "BL-2001",
    })
    assert result.strategy == "exact_invoice_reference"

    # Turned off by config: several references do not match.
    cfg.matching_rules.allow_multi_invoice = False
    result = MatchingEngine(cfg, _multi_invoices()).match({
        "amount_usd": 9500.0, "payer_name": "Unknown",
        "invoice_number": "BL-2001, BL-2002", "notes": "",
    })
    assert not result.matched


def test_multi_invoice_write_back_and_leftover_routing(tmp_path):
    env = {"REPORTS_DIR": str(tmp_path / "reports")}

    # customer-a: allow_multi_invoice true, leftover_action exception.
    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    erp = MockNetSuiteClient(tmp_path / "mock_a.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-21,6000.00,Bishop Lifting Products,\"BL-1007, BL-1008\",ACH,Lump sum for two invoices\n"
    ).encode()
    ingest_files(cfg, store, [RawFile("payment_multi.csv", content)], LOGGER)
    matched = match_payments(cfg, store, erp, LOGGER)
    assert matched["matched"] == 1 and matched["by_strategy"] == {"multi_invoice": 1}
    assert matched["leftovers"] == 1
    assert [a["invoice_number"] for a in matched["matched_payments"][0]["allocations"]] == ["BL-1007", "BL-1008"]
    leftover = matched["leftover_payments"][0]
    # 6000 - (5000 + 330) = 670; tolerance 2% of 5330 = 106.60, so 670 is leftover.
    assert leftover["amount_usd"] == 670.0 and leftover["payment_id"].endswith(":leftover")
    assert leftover["action"] == "exception"
    assert len(store.get_dlq(cfg.customer_id)) == 1

    report = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert report["summary"]["matched"] == 0
    assert report["summary"]["exceptions"] == 1
    assert report["write_back"]["invoices_updated"] == 2
    data = json.loads((tmp_path / "mock_a.json").read_text())
    invoices = {inv["invoice_number"]: inv for inv in data["invoices"]["bishop-lifting"]}
    assert invoices["BL-1007"]["status"] == "payment_applied" and invoices["BL-1007"]["balance_due"] == "0.00"
    assert invoices["BL-1008"]["status"] == "payment_applied" and invoices["BL-1008"]["balance_due"] == "0.00"
    assert len(data["applications"]) == 2
    assert len(data["exceptions"]) == 1
    exc_payload = data["exceptions"][0]["payload"]
    assert exc_payload["kind"] == "leftover" and exc_payload["amount_usd"] == "670.00"

    # Write-back and exception creation stay idempotent on a second run.
    again = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert again["write_back"]["invoices_updated"] == 0
    assert again["summary"]["exceptions"] == 0
    assert len(json.loads((tmp_path / "mock_a.json").read_text())["applications"]) == 2

    # customer-b: allow_multi_invoice true, leftover_action dlq -> DLQ row only.
    cfg_b = cfg_for("customer-b")
    assert cfg_b.matching_rules.allow_multi_invoice is True
    assert cfg_b.matching_rules.leftover_action == "dlq"
    store_b = Storage(":memory:")
    erp_b = MockNetSuiteClient(tmp_path / "mock_b.json", SEED)
    content_b = (
        "PaymentDate,Amount,Payer,InvoiceRef,Method,Notes\n"
        "2026-12-21,30000.00,Acme Industrial Supply,\"AI-2001, AI-2002\",ACH,Two invoices\n"
    ).encode()
    ingest_files(cfg_b, store_b, [RawFile("payment_multi.csv", content_b)], LOGGER)
    matched_b = match_payments(cfg_b, store_b, erp_b, LOGGER)
    assert matched_b["matched"] == 1 and matched_b["leftovers"] == 1
    assert matched_b["leftover_payments"][0]["action"] == "dlq"
    assert matched_b["leftover_payments"][0]["amount_usd"] == 3250.0
    report_b = reconcile(cfg_b, env, "customer-b", write_back=True, logger=LOGGER, store=store_b, erp=erp_b, files=[])
    assert report_b["summary"]["exceptions"] == 0
    assert report_b["write_back"]["invoices_updated"] == 2
    assert json.loads((tmp_path / "mock_b.json").read_text())["exceptions"] == []
    dlq_b = store_b.get_dlq(cfg_b.customer_id)
    # The reconcile run retried the leftover and raised attempts to max_match_attempts (2).
    assert len(dlq_b) == 1 and dlq_b[0]["status"] == "dead_letter"
    assert dlq_b[0]["attempts"] == 2 and dlq_b[0]["payment_id"].endswith(":leftover")


def test_leftover_dlq_retry_recovers_and_close_closes(tmp_path):
    env = {"REPORTS_DIR": str(tmp_path / "reports")}
    cfg = cfg_for("customer-a")
    store = Storage(":memory:")
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-21,6000.00,Bishop Lifting Products,\"BL-1007, BL-1008\",ACH,Lump sum for two invoices\n"
    ).encode()
    ingest_files(cfg, store, [RawFile("payment_multi.csv", content)], LOGGER)

    first = match_payments(cfg, store, erp, LOGGER)
    assert first["leftovers"] == 1 and first["leftovers_retried"] == 0
    leftover_row = store.get_dlq(cfg.customer_id)[0]
    leftover_id = leftover_row["payment_id"]
    assert leftover_id.endswith(":leftover")
    assert leftover_row["status"] == "open" and leftover_row["attempts"] == 1

    # No new invoice yet: the next run retries the leftover and stays open.
    second = match_payments(cfg, store, erp, LOGGER)
    assert second["leftovers_retried"] == 1 and second["leftovers_recovered"] == 0
    leftover_row = store.get_dlq(cfg.customer_id)[0]
    assert leftover_row["status"] == "open" and leftover_row["attempts"] == 2

    # A new open invoice for the payer appears with the leftover amount (670.00).
    data = json.loads((tmp_path / "mock.json").read_text())
    data["invoices"]["bishop-lifting"].append({
        "invoice_id": "NS-BL-2001",
        "invoice_number": "BL-2001",
        "customer_name": "Bishop Lifting Products",
        "balance_due": 670.0,
        "currency": "USD",
        "status": "open",
    })
    (tmp_path / "mock.json").write_text(json.dumps(data))
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)

    report = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert report["summary"]["matched"] == 1
    assert report["match"]["leftovers_retried"] == 1 and report["match"]["leftovers_recovered"] == 1
    recovered = report["matched_payments"][0]
    assert recovered["recovered"] is True and recovered["invoice_number"] == "BL-2001"
    assert recovered["amount_usd"] == 670.0 and recovered["leftover_payment_id"] == leftover_id
    assert report["write_back"]["invoices_updated"] == 3  # BL-1007, BL-1008, and the recovered BL-2001
    mock = json.loads((tmp_path / "mock.json").read_text())
    invoices = {inv["invoice_number"]: inv for inv in mock["invoices"]["bishop-lifting"]}
    assert invoices["BL-2001"]["status"] == "payment_applied" and invoices["BL-2001"]["balance_due"] == "0.00"
    apps = {a["invoice_number"]: a for a in mock["applications"]}
    assert apps["BL-2001"]["amount_applied"] == "670.00"
    assert apps["BL-2001"]["payment_id"] == recovered["payment_id"]
    leftover_row = store.get_dlq(cfg.customer_id)[0]
    assert leftover_row["status"] == "recovered" and "BL-2001" in leftover_row["resolution"]
    assert store.counts(cfg.customer_id)["dlq_recovered"] == 1

    # A recovered row is not retried again, and write-back stays idempotent.
    after = match_payments(cfg, store, erp, LOGGER)
    assert after["leftovers_retried"] == 0
    again = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, store=store, erp=erp, files=[])
    assert again["write_back"]["invoices_updated"] == 0
    assert again["summary"]["exceptions"] == 0
    mock = json.loads((tmp_path / "mock.json").read_text())
    assert len(mock["applications"]) == 3

    # Manual close after review.
    cfg_b = cfg_for("customer-b")
    store_b = Storage(":memory:")
    erp_b = MockNetSuiteClient(tmp_path / "mock_b.json", SEED)
    content_b = (
        "PaymentDate,Amount,Payer,InvoiceRef,Method,Notes\n"
        "2026-12-21,30000.00,Acme Industrial Supply,\"AI-2001, AI-2002\",ACH,Two invoices\n"
    ).encode()
    ingest_files(cfg_b, store_b, [RawFile("payment_multi.csv", content_b)], LOGGER)
    match_payments(cfg_b, store_b, erp_b, LOGGER)
    leftover_b = store_b.get_dlq(cfg_b.customer_id)[0]["payment_id"]
    closed = store_b.close_dlq(cfg_b.customer_id, leftover_b, "Refunded to customer")
    assert closed["status"] == "closed" and closed["resolution"] == "Refunded to customer"
    assert store_b.counts(cfg_b.customer_id)["dlq_closed"] == 1
    with pytest.raises(ValueError, match="only open or dead_letter"):
        store_b.close_dlq(cfg_b.customer_id, leftover_b, "again")
    with pytest.raises(ValueError, match="not found"):
        store_b.close_dlq(cfg_b.customer_id, "pay_missing:leftover")
    next_match = match_payments(cfg_b, store_b, erp_b, LOGGER)
    assert next_match["leftovers_retried"] == 0
    assert store_b.get_dlq(cfg_b.customer_id)[0]["status"] == "closed"


def test_storage_migrates_legacy_single_invoice_tables(tmp_path):
    import sqlite3

    db_path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE matches (
            payment_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, invoice_number TEXT NOT NULL,
            invoice_id TEXT, strategy TEXT NOT NULL, confidence REAL NOT NULL,
            amount_applied REAL NOT NULL, difference REAL NOT NULL, matched_at TEXT NOT NULL
        );
        CREATE TABLE write_backs (
            payment_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, invoice_number TEXT NOT NULL,
            invoice_status TEXT NOT NULL, erp_ref TEXT, written_at TEXT NOT NULL
        );
        CREATE TABLE unmatched_payments (
            payment_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, source_file TEXT,
            payload TEXT NOT NULL, reason TEXT, attempts INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        INSERT INTO matches VALUES ('pay_abc', 'bishop-lifting', 'BL-1001', 'NS-BL-1001',
            'exact_invoice_reference', 1.0, 12500.0, 0.0, '2026-01-01T00:00:00Z');
        INSERT INTO matches VALUES ('pay_xyz', 'bishop-lifting', 'BL-1003', 'NS-BL-1003',
            'exact_invoice_reference', 1.0, 4300.5, 0.0, '2026-01-01T00:00:00Z');
        INSERT INTO write_backs VALUES ('pay_abc', 'bishop-lifting', 'BL-1001',
            'payment_applied', 'APP-1', '2026-01-01T00:00:00Z');
        INSERT INTO unmatched_payments VALUES ('pay_old:leftover', 'bishop-lifting', NULL,
            '{}', 'reason', 1, 'open', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = Storage(db_path)
    store.insert_payment(
        "bishop-lifting",
        {
            "payment_id": "pay_xyz", "paid_at": "2026-01-01", "amount_usd": 4300.5,
            "payer_name": "Bishop Lifting Products", "invoice_number": "BL-1003",
            "payment_method": "ACH", "notes": "",
        },
        "legacy.csv",
    )
    # The migrated match without a write-back is still pending.
    pending = store.matched_pending_writeback("bishop-lifting")
    assert [row["payment_id"] for row in pending] == ["pay_xyz"]
    # The composite key accepts a second invoice for the same payment id.
    store.record_writeback("pay_abc", "bishop-lifting", "BL-1002", "payment_applied", "APP-2")
    assert store.counts("bishop-lifting")["write_backs_total"] == 2
    # The resolution column was added to the old DLQ table.
    status, attempts = store.retry_leftover_unmatched("bishop-lifting", "pay_old:leftover", "still no match", 3)
    assert (status, attempts) == ("open", 2)
    assert store.get_dlq("bishop-lifting")[0]["resolution"] is None


def test_local_exceptions_for_multiple_leftovers_stay_distinct(tmp_path):
    cfg = cfg_for("customer-a")
    cfg.exception_routing.create_stuut_dispute = False
    store = Storage(":memory:")
    erp = MockNetSuiteClient(tmp_path / "mock.json", SEED)
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-21,6000.00,Bishop Lifting Products,\"BL-1007, BL-1008\",ACH,First\n"
        "2026-12-22,8000.00,Bishop Lifting Products,\"BL-1009, BL-1010\",ACH,Second\n"
    ).encode()
    ingest_files(cfg, store, [RawFile("payment_multi.csv", content)], LOGGER)
    summary = match_payments(cfg, store, erp, LOGGER)
    assert summary["leftovers"] == 2
    routing = route_unmatched(cfg, store, erp, {}, summary, LOGGER)
    assert routing["exceptions_created"] == 2
    assert store.counts(cfg.customer_id)["exceptions_total"] == 2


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
    # The held-out sample must exercise the multi-invoice path, with and without a leftover.
    multi_cases = [c for c in report["match_accuracy"]["cases"] if c.get("strategy") == "multi_invoice"]
    assert len(multi_cases) == 2 and all(c["correct"] for c in multi_cases)
    assert any(c["leftover"] == 0.0 for c in multi_cases)
    assert any(c["leftover"] > 0.0 for c in multi_cases)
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


def test_sftp_requires_pinned_known_hosts_and_rejects_unknown_key(tmp_path, monkeypatch):
    import types
    from dataclasses import replace

    import paramiko as real_paramiko

    from cash_adapter import sources

    cfg = replace(cfg_for("customer-a"), sftp_host="sftp.example.test")
    base_env = {"SFTP_USERNAME": "user", "SFTP_PASSWORD": "secret"}

    # Missing path or missing file fails before any network call.
    with pytest.raises(ConfigError, match="SFTP_KNOWN_HOSTS_PATH"):
        sources.fetch_files(cfg, dict(base_env))
    with pytest.raises(ConfigError, match="known_hosts file not found"):
        sources.fetch_files(cfg, {**base_env, "SFTP_KNOWN_HOSTS_PATH": str(tmp_path / "missing")})

    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(
        "sftp.example.test ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey\n", encoding="utf-8"
    )
    clients = []

    class FakeClient:
        def __init__(self):
            self.loaded = None
            self.policy = None
            self.connect_calls = 0
            clients.append(self)

        def load_host_keys(self, path):
            self.loaded = path

        def set_missing_host_key_policy(self, policy):
            self.policy = policy

        def connect(self, *args, **kwargs):
            self.connect_calls += 1
            raise real_paramiko.SSHException("Server 'sftp.example.test' not found in known_hosts")

        def close(self):
            pass

    fake_paramiko = types.SimpleNamespace(
        SSHClient=FakeClient,
        RejectPolicy=real_paramiko.RejectPolicy,
        BadHostKeyException=real_paramiko.BadHostKeyException,
        SSHException=real_paramiko.SSHException,
    )
    monkeypatch.setitem(sys.modules, "paramiko", fake_paramiko)

    with pytest.raises(ConfigError, match="is not in"):
        sources.fetch_files(cfg, {**base_env, "SFTP_KNOWN_HOSTS_PATH": str(known_hosts)})

    assert len(clients) == 1  # host key failure is not retried
    assert clients[0].loaded == str(known_hosts)
    assert isinstance(clients[0].policy, real_paramiko.RejectPolicy)
    assert clients[0].connect_calls == 1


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
    assert last_json(ingest.stdout)["summary"]["ingested"] == 6

    match = run("match", "--customer", "customer-a")
    assert match.returncode == 0, match.stderr
    assert last_json(match.stdout)["summary"]["matched"] == 5

    reconcile_proc = run("reconcile", "--customer", "customer-a", "--write-back")
    assert reconcile_proc.returncode == 0, reconcile_proc.stderr
    reconcile_result = last_json(reconcile_proc.stdout)
    summary = reconcile_result["summary"]
    assert summary["matched"] == 0 and summary["unmatched"] == 1  # already matched; DLQ retried

    dlq_id = reconcile_result["dlq"][0]["payment_id"]
    close = run("close-dlq", "--customer", "customer-a", "--payment-id", dlq_id, "--note", "written off")
    assert close.returncode == 0, close.stderr
    assert last_json(close.stdout)["closed"][0]["status"] == "closed"
    close_again = run("close-dlq", "--customer", "customer-a", "--payment-id", dlq_id)
    assert close_again.returncode == 2
    assert last_json(close_again.stdout)["failed"][0]["payment_id"] == dlq_id

    ev = run("eval", "--customer", "customer-a")
    assert ev.returncode == 0, ev.stderr
    assert last_json(ev.stdout)["passed"] is True
    assert json.loads((tmp_path / "eval_report.json").read_text())["passed"] is True