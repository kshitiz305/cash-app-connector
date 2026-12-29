"""Standalone HTTP mock of the NetSuite invoice API (stdlib only).

Run: python mock_netsuite/server.py
Endpoints:
  GET  /health
  POST /oauth/token                    (returns a dummy bearer token)
  GET  /invoice?customer=<id>          (open invoices)
  POST /invoice/payment-applied        (mark invoice payment_applied; honors Idempotency-Key)
  POST /exception                      (create exception record)
  POST /exception/resolve              (close an exception record)
  GET  /exceptions?customer=<id>
  GET  /applications?customer=<id>
"""

from __future__ import annotations

import json
import logging
import os
import sys
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "src"
for entry in (str(SRC), str(ROOT)):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from mock_netsuite.netsuite_client import InvalidPayment, MockNetSuiteClient, MockNetSuiteError  # noqa: E402

logger = logging.getLogger("cash_adapter.mock_netsuite")


def _send(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    body = json.dumps(payload, default=str).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class MockNetSuiteHandler(BaseHTTPRequestHandler):
    server_version = "MockNetSuite/1.0"
    backend: MockNetSuiteClient = None  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: D401
        logger.info(fmt % args)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        if self.headers.get_content_type() == "application/x-www-form-urlencoded":
            return {key: values[0] for key, values in parse_qs(raw.decode()).items()}
        body = json.loads(raw, parse_float=Decimal)
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object")
        return body

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/health":
            _send(self, 200, {"status": "ok"})
            return
        customer = (query.get("customer") or [""])[0]
        if parsed.path == "/invoice":
            if not customer:
                _send(self, 400, {"error": "customer query parameter is required"})
                return
            _send(self, 200, {"invoices": self.backend.get_open_invoices(customer)})
            return
        if parsed.path == "/exceptions":
            _send(self, 200, {"exceptions": self.backend.list_exceptions(customer or None)})
            return
        if parsed.path == "/applications":
            _send(self, 200, {"applications": self.backend.list_applications(customer or None)})
            return
        _send(self, 404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            body = self._read_json()
        except Exception as exc:  # noqa: BLE001
            _send(self, 400, {"error": f"invalid JSON: {exc}"})
            return
        if parsed.path == "/oauth/token":
            _send(self, 200, {"access_token": "mock-access-token", "token_type": "Bearer", "expires_in": 3600})
            return
        if parsed.path == "/invoice/payment-applied":
            required = ("customer_id", "payment_id", "invoice_number", "amount")
            missing = [k for k in required if k not in body]
            if missing:
                _send(self, 400, {"error": f"missing fields: {', '.join(missing)}"})
                return
            try:
                application = self.backend.apply_payment(
                    body["customer_id"],
                    body["payment_id"],
                    body["invoice_number"],
                    body["amount"],
                    body.get("paid_at"),
                    idempotency_key=self.headers.get("Idempotency-Key") or body.get("idempotency_key"),
                )
            except InvalidPayment as exc:
                _send(self, 400, {"error": str(exc)})
                return
            except MockNetSuiteError as exc:
                _send(self, 404, {"error": str(exc)})
                return
            _send(self, 200, application)
            return
        if parsed.path == "/exception":
            required = ("customer_id", "payload")
            missing = [k for k in required if k not in body]
            if missing:
                _send(self, 400, {"error": f"missing fields: {', '.join(missing)}"})
                return
            _send(self, 200, self.backend.create_exception(body["customer_id"], body["payload"]))
            return
        if parsed.path == "/exception/resolve":
            required = ("customer_id", "exception_id")
            missing = [k for k in required if k not in body]
            if missing:
                _send(self, 400, {"error": f"missing fields: {', '.join(missing)}"})
                return
            try:
                record = self.backend.resolve_exception(
                    body["customer_id"], body["exception_id"], body.get("resolution")
                )
            except MockNetSuiteError as exc:
                _send(self, 404, {"error": str(exc)})
                return
            _send(self, 200, record)
            return
        _send(self, 404, {"error": "not found"})


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(message)s")
    port = int(os.environ.get("MOCK_NETSUITE_PORT", "8100"))
    data_path = os.environ.get("MOCK_NETSUITE_DATA", "data/mock_netsuite_server.json")
    seed_path = os.environ.get("MOCK_NETSUITE_SEED", str(SRC / "mock_netsuite" / "data.json"))
    MockNetSuiteHandler.backend = MockNetSuiteClient(data_path, seed_path)
    server = ThreadingHTTPServer(("0.0.0.0", port), MockNetSuiteHandler)
    logger.info("mock NetSuite API listening on :%s (data=%s)", port, data_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()