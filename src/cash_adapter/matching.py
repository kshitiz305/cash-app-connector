"""Matching engine: exact reference -> fuzzy customer+amount -> remittance regex."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any, Optional

LEGAL_SUFFIXES = {
    "inc", "incorporated", "llc", "ltd", "limited", "co", "corp", "corporation", "company",
    "gmbh", "plc", "llp", "sa", "bv", "ag", "pty", "holdings", "group",
}


def normalize_name(name: str) -> str:
    tokens = re.split(r"[^a-z0-9]+", (name or "").lower())
    return " ".join(t for t in tokens if t and t not in LEGAL_SUFFIXES)


def name_similarity(a: str, b: str) -> float:
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def normalize_invoice_ref(ref: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (ref or "").upper())


def _money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


@dataclass
class OpenInvoice:
    invoice_id: str
    invoice_number: str
    customer_name: str
    balance_due: float
    currency: str = "USD"


@dataclass
class MatchResult:
    matched: bool = False
    invoice_number: Optional[str] = None
    invoice_id: Optional[str] = None
    strategy: Optional[str] = None
    confidence: float = 0.0
    amount_applied: float = 0.0
    difference: float = 0.0
    reason: str = ""
    detail: str = ""


class MatchingEngine:
    """Stateful per run: matched amounts reduce the open balance of an invoice."""

    def __init__(self, cfg: Any, invoices: list[OpenInvoice]):
        self.cfg = cfg
        self.rules = cfg.matching_rules
        self.balances: dict[str, Decimal] = {
            inv.invoice_number: _money(inv.balance_due) for inv in invoices
        }
        self.invoices: dict[str, OpenInvoice] = {inv.invoice_number: inv for inv in invoices}
        self._invoices_by_norm: dict[str, OpenInvoice] = {
            normalize_invoice_ref(inv.invoice_number): inv for inv in invoices
        }

    def match(self, payment: dict) -> MatchResult:
        notes: list[str] = []
        for strategy in self.rules.enabled_strategies:
            if strategy == "exact_invoice_reference":
                result, note = self._match_exact(payment)
            elif strategy == "fuzzy_customer_amount":
                result, note = self._match_fuzzy(payment)
            elif strategy == "remittance_notes_regex":
                result, note = self._match_remittance(payment)
            else:
                result, note = None, f"{strategy}: unknown strategy"
            if result is not None:
                return result
            notes.append(note)
        return MatchResult(matched=False, reason="; ".join(notes) or "no strategy enabled")

    # ------------------------------------------------------------- helpers
    def _balance(self, invoice: OpenInvoice) -> Decimal:
        return self.balances.get(invoice.invoice_number, Decimal("0.00"))

    def _apply(self, payment: dict, invoice: OpenInvoice, strategy: str, confidence: float, detail: str) -> MatchResult:
        amount = _money(payment["amount_usd"])
        balance_before = self._balance(invoice)
        difference = amount - balance_before
        self.balances[invoice.invoice_number] = max(Decimal("0.00"), balance_before - amount)
        return MatchResult(
            matched=True,
            invoice_number=invoice.invoice_number,
            invoice_id=invoice.invoice_id,
            strategy=strategy,
            confidence=round(confidence, 4),
            amount_applied=float(amount),
            difference=float(difference),
            detail=detail,
        )

    # --------------------------------------------------------- strategies
    def _match_exact(self, payment: dict) -> tuple[Optional[MatchResult], str]:
        ref = payment.get("invoice_number") or ""
        if not ref.strip():
            return None, "exact: no invoice_reference"
        norm = normalize_invoice_ref(ref)
        invoice = self._invoices_by_norm.get(norm)
        if invoice is None:
            return None, f"exact: reference {ref!r} not found in open invoices"
        if self._balance(invoice) <= 0:
            return None, f"exact: invoice {invoice.invoice_number} already paid"
        return self._apply(payment, invoice, "exact_invoice_reference", 1.0, f"reference {ref!r} matched {invoice.invoice_number}"), ""

    def _match_fuzzy(self, payment: dict) -> tuple[Optional[MatchResult], str]:
        amount = _money(payment["amount_usd"])
        payer = payment.get("payer_name") or ""
        tolerance = Decimal(str(self.rules.tolerance_pct)) / Decimal("100")
        best: Optional[tuple[float, float, OpenInvoice, Decimal]] = None
        for invoice in self.invoices.values():
            balance = self._balance(invoice)
            if balance <= 0:
                continue
            similarity = name_similarity(payer, invoice.customer_name)
            if similarity < self.rules.fuzzy_name_threshold:
                continue
            diff = abs(amount - balance)
            allowed = balance * tolerance
            if diff > allowed:
                continue
            if allowed > 0:
                rel = float(diff / allowed)  # 0 = exact amount, 1 = at the tolerance edge
            else:
                rel = 0.0
            score = round(0.65 * similarity + 0.35 * (1.0 - min(1.0, rel)), 4)
            if best is None or score > best[0]:
                best = (score, similarity, invoice, diff)
        if best is None:
            return None, f"fuzzy: no open invoice within {self.rules.tolerance_pct}% tolerance for {payer!r}"
        score, similarity, invoice, diff = best
        result = self._apply(
            payment,
            invoice,
            "fuzzy_customer_amount",
            confidence=score,
            detail=f"name similarity {similarity:.3f}, amount difference {diff}",
        )
        return result, ""

    def _match_remittance(self, payment: dict) -> tuple[Optional[MatchResult], str]:
        notes = payment.get("notes") or ""
        if not notes.strip():
            return None, "remittance: no notes"
        for rule in self.rules.remittance_patterns:
            match = re.search(rule["pattern"], notes)
            if not match:
                continue
            ref = ""
            group = rule.get("invoice_group", 1)
            if group and match.lastindex and group <= match.lastindex and match.group(group):
                ref = match.group(group)
                prefix = rule.get("invoice_prefix")
                if prefix and not ref.upper().startswith(prefix.upper()):
                    ref = prefix + ref
            elif rule.get("invoice_reference"):
                ref = rule["invoice_reference"]
            if not ref:
                continue
            invoice = self._invoices_by_norm.get(normalize_invoice_ref(ref))
            if invoice is None or self._balance(invoice) <= 0:
                continue
            amount = _money(payment["amount_usd"])
            balance = self._balance(invoice)
            tolerance = Decimal(str(self.rules.tolerance_pct)) / Decimal("100")
            within = abs(amount - balance) <= balance * tolerance
            confidence = 0.95 if within else 0.7
            detail = f"regex {rule['pattern']!r} matched {invoice.invoice_number}"
            return self._apply(payment, invoice, "remittance_notes_regex", confidence, detail), ""
        return None, "remittance: no pattern matched an open invoice"
