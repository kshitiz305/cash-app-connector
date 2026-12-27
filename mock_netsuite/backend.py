"""In-memory/JSON-file mock of the NetSuite invoice API.

Shared by the in-process mock client and the optional HTTP mock server.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


class MockNotFound(Exception):
    pass


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MockBackend:
    def __init__(self, data_path: str | os.PathLike, seed_path: Optional[str | os.PathLike] = None):
        self.data_path = Path(data_path)
        self.seed_path = Path(seed_path) if seed_path else None
        self._lock = threading.Lock()
        self._data = self._load()

    # ------------------------------------------------------------ storage
    def _normalise_invoice(self, invoice: dict) -> dict:
        invoice.setdefault("invoice_id", "NS-" + str(invoice.get("invoice_number", "")).replace(" ", ""))
        invoice.setdefault("currency", "USD")
        invoice.setdefault("status", "open")
        invoice["balance_due"] = round(float(invoice.get("balance_due", 0.0)), 2)
        return invoice

    def _load(self) -> dict:
        data: dict[str, Any] = {}
        if self.data_path.is_file():
            data = json.loads(self.data_path.read_text(encoding="utf-8"))
        data.setdefault("invoices", {})
        data.setdefault("applications", [])
        data.setdefault("exceptions", [])
        seeded = False
        if self.seed_path and self.seed_path.is_file():
            seed = json.loads(self.seed_path.read_text(encoding="utf-8"))
            for customer_id, invoices in (seed.get("invoices") or {}).items():
                if customer_id not in data["invoices"]:
                    data["invoices"][customer_id] = [self._normalise_invoice(dict(inv)) for inv in invoices]
                    seeded = True
        if seeded:
            self._data = data
            self._save()
        return data

    def _save(self) -> None:
        self.data_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.data_path.with_suffix(self.data_path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        tmp.replace(self.data_path)

    # ------------------------------------------------------------- reads
    def get_open_invoices(self, customer_id: str) -> list[dict]:
        with self._lock:
            return [
                dict(inv)
                for inv in self._data["invoices"].get(customer_id, [])
                if float(inv.get("balance_due", 0)) > 0
            ]

    def list_exceptions(self, customer_id: Optional[str] = None) -> list[dict]:
        with self._lock:
            items = list(self._data["exceptions"])
            if customer_id:
                items = [e for e in items if e.get("customer_id") == customer_id]
            return items

    def list_applications(self, customer_id: Optional[str] = None) -> list[dict]:
        with self._lock:
            items = list(self._data["applications"])
            if customer_id:
                items = [a for a in items if a.get("customer_id") == customer_id]
            return items

    # ------------------------------------------------------------ writes
    def apply_payment(
        self,
        customer_id: str,
        payment_id: str,
        invoice_number: str,
        amount: float,
        paid_at: Optional[str] = None,
    ) -> dict:
        with self._lock:
            for existing in self._data["applications"]:
                if (
                    existing.get("payment_id") == payment_id
                    and str(existing.get("invoice_number", "")).upper() == str(invoice_number).upper()
                ):
                    return dict(existing)  # idempotent: same payment is only applied once per invoice
            invoice = None
            for candidate in self._data["invoices"].get(customer_id, []):
                if str(candidate.get("invoice_number", "")).upper() == str(invoice_number).upper():
                    invoice = candidate
                    break
            if invoice is None:
                raise MockNotFound(f"invoice {invoice_number!r} not found for customer {customer_id!r}")
            amount = round(float(amount), 2)
            invoice["balance_due"] = round(max(0.0, float(invoice["balance_due"]) - amount), 2)
            invoice["status"] = "payment_applied" if invoice["balance_due"] <= 0.005 else "partially_paid"
            application = {
                "application_id": f"APP-{len(self._data['applications']) + 1:05d}",
                "payment_id": payment_id,
                "customer_id": customer_id,
                "invoice_id": invoice["invoice_id"],
                "invoice_number": invoice["invoice_number"],
                "amount_applied": amount,
                "paid_at": paid_at,
                "invoice_status": invoice["status"],
                "balance_due": invoice["balance_due"],
                "applied_at": _utcnow(),
            }
            self._data["applications"].append(application)
            self._save()
            return dict(application)

    def create_exception(self, customer_id: str, payload: dict) -> dict:
        with self._lock:
            record = {
                "exception_id": f"EXC-{len(self._data['exceptions']) + 1:05d}",
                "customer_id": customer_id,
                "type": "unmatched_payment",
                "status": "open",
                "payload": payload,
                "created_at": _utcnow(),
            }
            self._data["exceptions"].append(record)
            self._save()
            return dict(record)
