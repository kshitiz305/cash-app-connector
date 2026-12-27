"""Internal payment schema: mapping, validation, date/amount parsing, payment id."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

INTERNAL_FIELDS = ("paid_at", "amount_usd", "payer_name", "invoice_number", "payment_method", "notes")
# Mappings that must exist in every customer config.
REQUIRED_MAPPINGS = ("paid_at", "amount_usd", "payer_name", "invoice_number")
# Fields that must hold a value in every ingested record.
REQUIRED_VALUES = ("paid_at", "amount_usd", "payer_name")

DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%m-%d-%Y",
    "%d-%m-%Y",
    "%Y%m%d",
)


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def map_row(raw_row: dict, field_mappings: dict[str, str]) -> dict:
    """Apply the customer's field_mappings: payment file column -> internal field."""
    cleaned = {}
    for key, value in raw_row.items():
        name = str(key).strip() if key is not None else ""
        cleaned[name] = value
    row = {field: None for field in INTERNAL_FIELDS}
    for column, internal in field_mappings.items():
        if internal not in row:
            continue
        value = cleaned.get(column)
        if isinstance(value, str):
            value = value.strip()
        if _is_blank(value):
            continue
        row[internal] = value if internal in ("paid_at", "amount_usd") else str(value).strip()
    return row


def parse_date(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return None  # Excel serial dates are not supported without a format hint
    text = str(value).strip()
    if not text:
        return None
    if "T" in text:
        text = text.split("T", 1)[0]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_amount(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        amount = Decimal(str(value))
    else:
        text = str(value).strip().replace("$", "").replace(",", "").replace(" ", "")
        negative = text.startswith("(") and text.endswith(")")
        if negative:
            text = text[1:-1]
        if text == "":
            return None
        try:
            amount = Decimal(text)
        except InvalidOperation:
            return None
        if negative:
            amount = -amount
    return amount.quantize(Decimal("0.01"))


def validate_record(mapped: dict) -> tuple[Optional[dict], list[str]]:
    """Validate a mapped record. Returns (record, errors)."""
    errors: list[str] = []

    paid_at = None
    raw_date = mapped.get("paid_at")
    if _is_blank(raw_date):
        errors.append("paid_at is missing")
    else:
        paid_at = parse_date(raw_date)
        if paid_at is None:
            errors.append(f"paid_at is not a valid date: {raw_date!r}")

    amount = None
    raw_amount = mapped.get("amount_usd")
    if _is_blank(raw_amount):
        errors.append("amount_usd is missing")
    else:
        amount = parse_amount(raw_amount)
        if amount is None:
            errors.append(f"amount_usd is not a valid number: {raw_amount!r}")
        elif amount <= 0:
            errors.append(f"amount_usd must be greater than zero: {amount}")

    payer = mapped.get("payer_name")
    if _is_blank(payer):
        errors.append("payer_name is missing")

    if errors:
        return None, errors

    record = {
        "paid_at": paid_at,
        "amount_usd": float(amount),
        "payer_name": str(payer).strip(),
        "invoice_number": (mapped.get("invoice_number") or "").strip(),
        "payment_method": (mapped.get("payment_method") or "").strip(),
        "notes": (mapped.get("notes") or "").strip(),
    }
    return record, []


def make_payment_id(customer_id: str, record: dict) -> str:
    """Stable id from the natural key of the payment.

    The same payment record seen again (in the same file or in a later file)
    produces the same id, which is how duplicates are detected.
    """

    def norm(value: str) -> str:
        return re.sub(r"\s+", " ", (value or "").strip().lower())

    key = "|".join(
        [
            customer_id,
            record["paid_at"],
            f"{record['amount_usd']:.2f}",
            norm(record["payer_name"]),
            norm(record["invoice_number"]),
            norm(record["payment_method"]),
            norm(record["notes"]),
        ]
    )
    return "pay_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
