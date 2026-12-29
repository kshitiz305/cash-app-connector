"""HTTP health and Prometheus metrics endpoint for the daemon."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .storage import Storage


def _timestamp(value: Optional[str]) -> float:
    if not value:
        return 0.0
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    return moment.timestamp()


def _label(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_metrics(store: Storage, customer_id: str, config_name: str) -> str:
    """Render the Prometheus text exposition for one customer."""
    metrics = store.run_metrics(customer_id)
    labels = f'customer_id="{_label(customer_id)}",config="{_label(config_name)}"'
    lines = [
        "# HELP cash_adapter_matched_total Payments matched across completed reconcile runs.",
        "# TYPE cash_adapter_matched_total counter",
        f"cash_adapter_matched_total{{{labels}}} {metrics['matched_total']}",
        "# HELP cash_adapter_unmatched_total Payments sent to the DLQ across completed reconcile runs.",
        "# TYPE cash_adapter_unmatched_total counter",
        f"cash_adapter_unmatched_total{{{labels}}} {metrics['unmatched_total']}",
        "# HELP cash_adapter_open_dlq DLQ rows with status open or dead_letter.",
        "# TYPE cash_adapter_open_dlq gauge",
        f"cash_adapter_open_dlq{{{labels}}} {metrics['open_dlq']}",
        "# HELP cash_adapter_writeback_failures_total Failed ERP write-backs, including exception resolve failures.",
        "# TYPE cash_adapter_writeback_failures_total counter",
        f"cash_adapter_writeback_failures_total{{{labels}}} {metrics['write_back_failures_total']}",
        "# HELP cash_adapter_last_run_timestamp_seconds Unix time of the last completed reconcile run (0 if none).",
        "# TYPE cash_adapter_last_run_timestamp_seconds gauge",
        f"cash_adapter_last_run_timestamp_seconds{{{labels}}} {_timestamp(metrics['last_run_at']):.0f}",
        "# HELP cash_adapter_runs_total Completed reconcile runs.",
        "# TYPE cash_adapter_runs_total counter",
        f"cash_adapter_runs_total{{{labels}}} {metrics['runs_total']}",
    ]
    return "\n".join(lines) + "\n"


class _MetricsHandler(BaseHTTPRequestHandler):
    server_version = "cash-adapter-metrics/1.0"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.split("?", 1)[0]
        if path == "/metrics":
            body = render_metrics(self.server.store, self.server.customer_id, self.server.config_name).encode("utf-8")
            self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
        elif path == "/health":
            metrics = self.server.store.run_metrics(self.server.customer_id)
            payload = {
                "status": "ok",
                "customer_id": self.server.customer_id,
                "config": self.server.config_name,
                "last_run_at": metrics["last_run_at"],
                "last_run_status": metrics["last_run_status"],
            }
            self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
        else:
            self._send(404, b'{"error":"not found"}', "application/json")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - keep stdout JSON logs only
        return


class MetricsHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], store: Storage, customer_id: str, config_name: str):
        self.store = store
        self.customer_id = customer_id
        self.config_name = config_name
        super().__init__(address, _MetricsHandler)


def start_metrics_server(
    store: Storage,
    customer_id: str,
    config_name: str,
    *,
    host: str = "127.0.0.1",
    port: int = 9090,
    logger: Optional[logging.Logger] = None,
) -> MetricsHTTPServer:
    """Start the HTTP health/metrics server in a background thread."""
    server = MetricsHTTPServer((host, port), store, customer_id, config_name)
    thread = threading.Thread(target=server.serve_forever, name="metrics-server", daemon=True)
    thread.start()
    if logger is not None:
        logger.info(
            "metrics endpoint listening",
            extra={
                "event": "metrics.start",
                "host": host,
                "port": server.server_address[1],
                "customer_id": customer_id,
                "docs": "/metrics",
                "health": "/health",
            },
        )
    return server
