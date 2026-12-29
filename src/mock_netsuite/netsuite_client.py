"""Simulated NetSuite client for the src CLI path.

Invoices are seeded from src/mock_netsuite/data.json on first use. State
(invoice balances, payment applications, exception records) is kept in a JSON
file so reconcile runs are idempotent.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATE_PATH = ROOT / "data" / "mock_netsuite.json"
DEFAULT_SEED_PATH = Path(__file__).resolve().parent / "data.json"


class MockNetSuiteError(Exception):
    """The mock ERP rejected a request."""


class InvalidPayment(MockNetSuiteError):
    """Invalid monetary amount or insufficient balance."""


def exact_money(value: Any, *, positive: bool = False) -> Decimal:
    try:
        amount = Decimal(str(value))
        cents = amount.quantize(Decimal("0.01"))
    except InvalidOperation:
        raise InvalidPayment("Invalid monetary amount") from None
    if not amount.is_finite() or amount != cents or (positive and amount <= 0):
        raise InvalidPayment("Expected finite, cent-exact amount" + (" greater than zero" if positive else ""))
    return cents


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MockNetSuiteClient:
    """Open invoices, payment application, and exception records on a JSON file."""

    def __init__(
        self,
        state_path: Optional[str | os.PathLike] = None,
        seed_path: Optional[str | os.PathLike] = None,
    ):
        self.state_path = Path(state_path or os.environ.get("MOCK_NETSUITE_DATA") or DEFAULT_STATE_PATH)
        self.seed_path = Path(seed_path or os.environ.get("MOCK_NETSUITE_SEED") or DEFAULT_SEED_PATH)
        self._lock = threading.RLock()
        self._data = self._load()

    # ------------------------------------------------------------- storage
    @staticmethod
    def _normalise(invoice: dict) -> dict:
        invoice.setdefault("invoice_id", "NS-" + str(invoice.get("invoice_number", "")).replace(" ", ""))
        invoice.setdefault("customer_name", "")
        invoice.setdefault("currency", "USD")
        invoice.setdefault("status", "open")
        invoice["balance_due"] = str(exact_money(invoice["balance_due"]))
        return invoice

    def _load(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.state_path.is_file():
            data = json.loads(self.state_path.read_text(encoding="utf-8"), parse_float=Decimal)
        data.setdefault("invoices", {})
        data.setdefault("applications", [])
        data.setdefault("exceptions", [])
        for invoices in data["invoices"].values():
            for invoice in invoices:
                self._normalise(invoice)
        for application in data["applications"]:
            for key in ("amount_applied", "balance_due"):
                if key in application:
                    application[key] = str(exact_money(application[key]))
        seeded = False
        if self.seed_path.is_file():
            seed = json.loads(self.seed_path.read_text(encoding="utf-8"), parse_float=Decimal)
            for customer_id, invoices in (seed.get("invoices") or {}).items():
                if customer_id in data["invoices"]:
                    continue
                data["invoices"][customer_id] = [self._normalise(dict(invoice)) for invoice in invoices]
                seeded = True
        if seeded:
            self._data = data
            self._save()
        return data

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, default=str, allow_nan=False), encoding="utf-8")
        tmp.replace(self.state_path)

    # -------------------------------------------------------------- reads
    def get_open_invoices(self, customer_id: str) -> list[dict]:
        return [
            {
                "invoice_id": invoice.get("invoice_id"),
                "invoice_number": invoice.get("invoice_number"),
                "customer_name": invoice.get("customer_name", ""),
                "balance_due": exact_money(invoice["balance_due"]),
                "currency": invoice.get("currency", "USD"),
            }
            for invoice in self._data["invoices"].get(customer_id, [])
            if exact_money(invoice["balance_due"]) > 0
        ]

    def list_applications(self, customer_id: str) -> list[dict]:
        return [dict(item) for item in self._data["applications"] if item.get("customer_id") == customer_id]

    def list_exceptions(self, customer_id: str) -> list[dict]:
        return [dict(item) for item in self._data["exceptions"] if item.get("customer_id") == customer_id]

    # ------------------------------------------------------------- writes
    def apply_payment(
        self,
        customer_id: str,
        payment_id: str,
        invoice_number: str,
        amount: Decimal,
        paid_at: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        """Apply a payment to one invoice. A retry with the same key or the
        same payment/invoice pair returns the original application."""
        with self._lock:
            amount = exact_money(amount, positive=True)
            invoice_upper = str(invoice_number).upper()
            for existing in self._data["applications"]:
                same_pair = (
                    existing.get("customer_id") == customer_id
                    and existing.get("payment_id") == payment_id
                    and str(existing.get("invoice_number", "")).upper() == invoice_upper
                )
                same_key = (
                    idempotency_key is not None
                    and existing.get("customer_id") == customer_id
                    and existing.get("idempotency_key") == idempotency_key
                )
                if same_pair or same_key:
                    if not same_pair or exact_money(existing["amount_applied"]) != amount:
                        raise InvalidPayment("Conflicting payment replay")
                    return dict(existing)
            invoice = None
            for candidate in self._data["invoices"].get(customer_id, []):
                if str(candidate.get("invoice_number", "")).upper() == invoice_upper:
                    invoice = candidate
                    break
            if invoice is None:
                raise MockNetSuiteError(f"invoice {invoice_number!r} not found for customer {customer_id!r}")
            balance = exact_money(invoice["balance_due"])
            if amount > balance:
                raise InvalidPayment("Payment exceeds invoice balance")
            invoice["balance_due"] = str(balance - amount)
            invoice["status"] = "payment_applied" if balance == amount else "partially_paid"
            application = {
                "application_id": f"APP-{len(self._data['applications']) + 1:05d}",
                "payment_id": payment_id,
                "customer_id": customer_id,
                "invoice_id": invoice["invoice_id"],
                "invoice_number": invoice["invoice_number"],
                "amount_applied": str(amount),
                "paid_at": paid_at,
                "invoice_status": invoice["status"],
                "balance_due": invoice["balance_due"],
                "applied_at": _utcnow(),
            }
            if idempotency_key is not None:
                application["idempotency_key"] = idempotency_key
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

    def resolve_exception(self, customer_id: str, exception_id: str, resolution: Optional[str] = None) -> dict:
        """Close an open exception record. Resolving an already resolved record is a no-op."""
        with self._lock:
            for record in self._data["exceptions"]:
                if record.get("exception_id") != exception_id or record.get("customer_id") != customer_id:
                    continue
                if record.get("status") != "resolved":
                    record["status"] = "resolved"
                    record["resolution"] = resolution or "resolved by adapter"
                    record["resolved_at"] = _utcnow()
                    self._save()
                return dict(record)
            raise MockNetSuiteError(f"exception {exception_id!r} not found for customer {customer_id!r}")