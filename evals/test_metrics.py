"""Health endpoint, Prometheus metrics, and persisted daemon counters."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT / "src"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cash_adapter import healthcheck  # noqa: E402
from cash_adapter.config import find_config_path, load_config  # noqa: E402
from cash_adapter.erp import MockNetSuiteClient  # noqa: E402
from cash_adapter.logging_setup import get_logger  # noqa: E402
from cash_adapter.metrics import render_metrics, start_metrics_server  # noqa: E402
from cash_adapter.pipeline import reconcile  # noqa: E402
from cash_adapter.sources import RawFile  # noqa: E402
from cash_adapter.storage import Storage  # noqa: E402

LOGGER = get_logger("tests")
CONFIG_DIR = ROOT / "config"
SEED = ROOT / "src" / "mock_netsuite" / "data.json"


class FlakyERP(MockNetSuiteClient):
    def __init__(self, data_path, seed_path=None):
        super().__init__(data_path, seed_path)
        self.fail_invoices: set[str] = set()

    def apply_payment(self, customer_id, payment_id, invoice_number, amount, paid_at=None):
        if invoice_number in self.fail_invoices:
            raise RuntimeError(f"ERP unavailable for {invoice_number}")
        return super().apply_payment(customer_id, payment_id, invoice_number, amount, paid_at)


def cfg_for(name: str):
    return load_config(find_config_path(CONFIG_DIR, name), os.environ)


def test_reconcile_records_metrics_and_write_back_failures(tmp_path):
    base = cfg_for("customer-a")
    cfg = replace(base, exception_routing=replace(base.exception_routing, slack_webhook=None, email=None))
    env = {"DB_PATH": str(tmp_path / "adapter.sqlite"), "REPORTS_DIR": str(tmp_path / "reports")}
    erp = FlakyERP(tmp_path / "mock.json", SEED)
    erp.fail_invoices = {"BL-1001"}
    content = (
        "payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n"
        "2026-12-18,12500.00,Bishop Lifting Products,BL-1001,ACH,Payment for BL-1001\n"
        "2026-12-19,777.77,Unknown Payer,BL-9999,Check,No matching invoice\n"
    ).encode()
    files = [RawFile("payment_metrics.csv", content)]

    first = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, erp=erp, files=files)
    assert first["summary"]["matched"] == 1 and first["summary"]["unmatched"] == 1
    assert len(first["write_back"]["errors"]) == 1

    store = Storage(env["DB_PATH"])
    try:
        metrics = store.run_metrics("bishop-lifting")
        assert metrics["runs_total"] == 1
        assert metrics["matched_total"] == 1
        assert metrics["unmatched_total"] == 1
        assert metrics["write_back_failures_total"] == 1
        assert metrics["open_dlq"] == 1
        assert metrics["last_run_at"] is not None
        assert metrics["last_run_status"] == "partial_failure"

        # The failed write-back is retried on the next run and succeeds.
        erp.fail_invoices = set()
        second = reconcile(cfg, env, "customer-a", write_back=True, logger=LOGGER, erp=erp, files=[])
        assert second["write_back"]["invoices_updated"] == 1
        assert second["write_back"]["errors"] == []
        after = store.run_metrics("bishop-lifting")
        assert after["runs_total"] == 2
        assert after["matched_total"] == 1
        assert after["unmatched_total"] == 2  # the open DLQ row is retried and counted again
        assert after["write_back_failures_total"] == 1
        assert after["open_dlq"] == 1
        assert after["last_run_at"] >= metrics["last_run_at"]

        # A dry run uses a snapshot, so the live counters do not move.
        dry = reconcile(cfg, env, "customer-a", write_back=True, dry_run=True, logger=LOGGER, erp=erp, files=[])
        assert dry["dry_run"] is True
        assert store.run_metrics("bishop-lifting") == after
    finally:
        store.close()


def test_metrics_and_health_endpoints(tmp_path, monkeypatch):
    store = Storage(tmp_path / "metrics.sqlite")
    store.record_run_metrics(
        "bishop-lifting", run_at="2026-12-29T06:00:00Z", matched=3, unmatched=1, write_back_failures=2
    )
    store.mark_unmatched("bishop-lifting", "pay_open", "payment_x.csv", "{}", "no match", max_attempts=3)
    store.mark_unmatched("bishop-lifting", "pay_dead", "payment_x.csv", "{}", "no match", max_attempts=1)
    server = start_metrics_server(store, "bishop-lifting", "customer-a", host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        health = json.loads(urllib.request.urlopen(base + "/health", timeout=5).read().decode("utf-8"))
        assert health == {
            "status": "ok",
            "customer_id": "bishop-lifting",
            "config": "customer-a",
            "last_run_at": "2026-12-29T06:00:00Z",
            "last_run_status": "ok",
        }

        metrics = urllib.request.urlopen(base + "/metrics", timeout=5).read().decode("utf-8")
        labels = 'customer_id="bishop-lifting",config="customer-a"'
        assert f"cash_adapter_matched_total{{{labels}}} 3" in metrics
        assert f"cash_adapter_unmatched_total{{{labels}}} 1" in metrics
        assert f"cash_adapter_open_dlq{{{labels}}} 2" in metrics
        assert f"cash_adapter_writeback_failures_total{{{labels}}} 2" in metrics
        expected_ts = int(datetime(2026, 12, 29, 6, 0, 0, tzinfo=timezone.utc).timestamp())
        assert f"cash_adapter_last_run_timestamp_seconds{{{labels}}} {expected_ts}" in metrics
        assert f"cash_adapter_runs_total{{{labels}}} 1" in metrics
        assert "# TYPE cash_adapter_matched_total counter" in metrics

        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base + "/unknown", timeout=5)
        assert exc.value.code == 404

        monkeypatch.setenv("METRICS_PORT", str(server.server_address[1]))
        assert healthcheck.main() == 0
    finally:
        server.shutdown()
        server.server_close()
        store.close()
    assert healthcheck.main() == 1


def test_render_metrics_for_customer_without_runs(tmp_path):
    store = Storage(tmp_path / "empty.sqlite")
    try:
        text = render_metrics(store, "bishop-lifting", "customer-a")
    finally:
        store.close()
    labels = 'customer_id="bishop-lifting",config="customer-a"'
    assert f"cash_adapter_matched_total{{{labels}}} 0" in text
    assert f"cash_adapter_open_dlq{{{labels}}} 0" in text
    assert f"cash_adapter_last_run_timestamp_seconds{{{labels}}} 0" in text