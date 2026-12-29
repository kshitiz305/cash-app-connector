"""Validate all reference evidence before allocation; fuzzy matching only without references."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import Any, Optional

from .config import STRATEGIES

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
    try:
        amount = Decimal(str(value))
        cents = amount.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError("Invalid amount") from exc
    if not amount.is_finite() or amount != cents:
        raise ValueError("Invalid precision or non-finite amount")
    return cents


@dataclass
class OpenInvoice:
    invoice_id: str
    invoice_number: str
    customer_name: str
    balance_due: Decimal
    currency: str = "USD"

    def __post_init__(self):
        self.balance_due = _money(self.balance_due)


@dataclass
class Allocation:
    invoice_number: str
    invoice_id: str
    amount_applied: Decimal
    difference: Decimal


@dataclass
class MatchResult:
    matched: bool = False
    invoice_number: Optional[str] = None
    invoice_id: Optional[str] = None
    strategy: Optional[str] = None
    confidence: float = 0.0
    amount_applied: Decimal = Decimal("0.00")
    difference: Decimal = Decimal("0.00")
    reason: str = ""
    detail: str = ""
    allocations: list[Allocation] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    leftover: Decimal = Decimal("0.00")


class MatchingEngine:
    """Stateful per run: matched amounts reduce the open balance of an invoice."""

    def __init__(self, cfg: Any, invoices: list[OpenInvoice]):
        self.cfg = cfg
        self.rules = cfg.matching_rules
        self.balances: dict[str, Decimal] = {
            inv.invoice_number: _money(inv.balance_due) for inv in invoices
        }
        self.invoices: dict[str, OpenInvoice] = {inv.invoice_number: inv for inv in invoices}
        self._all = list(invoices)
        self._by_ref: dict[str, list[OpenInvoice]] = defaultdict(list)
        self._id_counts = Counter(inv.invoice_id for inv in invoices)
        for inv in invoices:
            self._by_ref[normalize_invoice_ref(inv.invoice_number)].append(inv)

    def _balance(self, invoice: OpenInvoice) -> Decimal:
        return self.balances[invoice.invoice_number]

    def open_invoices(self) -> list[OpenInvoice]:
        return [replace(inv, balance_due=self._balance(inv)) for inv in self._all if self._balance(inv) > 0]

    def _note_refs(self, notes: str) -> list[str]:
        hits = []
        for rule in self.rules.remittance_patterns:
            for match in re.finditer(rule["pattern"], notes):
                group = rule.get("invoice_group", 1)
                ref = match.group(group) if group else None
                prefix = rule.get("invoice_prefix", "")
                if ref and not ref.upper().startswith(prefix.upper()):
                    ref = prefix + ref
                hits.append((match.start(), normalize_invoice_ref(ref or rule.get("invoice_reference"))))
        return list(dict.fromkeys(ref for _, ref in sorted(hits)))

    def match(self, payment: dict) -> MatchResult:
        enabled = self.rules.enabled_strategies
        if not enabled:
            return MatchResult(reason="no strategy enabled")
        for strategy in enabled:
            if strategy not in STRATEGIES:
                return MatchResult(reason=f"{strategy}: unknown strategy")
        try:
            amount = _money(payment.get("amount_usd"))
        except ValueError as exc:
            return MatchResult(reason=str(exc))
        if amount <= 0:
            return MatchResult(reason="exact/fuzzy/multi: payment amount must be positive")
        if str(payment.get("currency", "USD")).strip().upper() != "USD":
            return MatchResult(reason="unsupported payment currency; expected USD")
        payer = payment.get("payer_name") or ""
        raw = (payment.get("invoice_number") or "").strip()
        refs = list(dict.fromkeys(normalize_invoice_ref(x) for x in re.split(r"[,;/\s]+", raw))) if raw else []
        notes = self._note_refs(payment.get("notes") or "") if "remittance_notes_regex" in enabled else []
        if refs and "exact_invoice_reference" not in enabled:
            return MatchResult(reason="explicit reference present but exact matching disabled")
        if refs or notes:
            return self._referenced(refs, notes, payer, amount)
        if "fuzzy_customer_amount" in enabled:
            return self._match_fuzzy(payer, amount)
        return MatchResult(reason="no exact or remittance reference")

    def _unique(self, invoice: OpenInvoice) -> bool:
        ref = normalize_invoice_ref(invoice.invoice_number)
        return bool(ref and invoice.invoice_id and len(self._by_ref[ref]) == self._id_counts[invoice.invoice_id] == 1)

    def _referenced(self, explicit: list[str], notes: list[str], payer: str, amount: Decimal) -> MatchResult:
        errors = []
        strategy = "exact_invoice_reference" if explicit else "remittance_notes_regex"
        refs = list(dict.fromkeys(explicit + notes))
        if explicit and not set(notes).issubset(explicit):
            errors.append("ambiguous: conflicting exact and remittance references")
        if len(refs) > 1:
            if not self.rules.allow_multi_invoice:
                errors.append("ambiguous: multiple references disabled")
            strategy = "multi_invoice"
        invoices = []
        candidates = []
        alias = self.rules.payer_aliases.get(payer.strip().casefold())
        for ref in refs:
            if not self._by_ref.get(ref):
                errors.append(f"reference {ref!r} not found")
                continue
            for inv in self._by_ref[ref]:
                if alias:
                    similarity = float(alias.casefold() == inv.customer_name.strip().casefold())
                else:
                    similarity = name_similarity(payer, inv.customer_name)
                candidates.append(self._candidate(inv, amount, similarity, similarity))
                if not self._unique(inv):
                    errors.append(f"ambiguous invoice identity {ref}")
                if self._balance(inv) <= 0:
                    errors.append(f"invoice {ref} already paid")
                if str(inv.currency).strip().upper() != "USD":
                    errors.append(f"currency mismatch for {ref}")
                if similarity < self.rules.fuzzy_name_threshold:
                    errors.append(f"payer mismatch for {ref}")
                invoices.append(inv)
        if len({normalize_name(inv.customer_name) for inv in invoices}) > 1:
            errors.append("multiple customers in referenced invoices")
        if errors:
            reason = f"{strategy}: " + "; ".join(errors) + "; no fallback to fuzzy or remittance"
            return MatchResult(reason=reason, candidates=candidates)
        confidence = min(c["score"] for c in candidates)
        result = self._allocate(amount, invoices, strategy, confidence, f"validated {len(refs)} reference(s)")
        result.candidates = candidates
        return result

    def _allocate(self, amount: Decimal, invoices: list[OpenInvoice], strategy: str,
                  confidence: float, detail: str) -> MatchResult:
        remaining = amount
        allocations = []
        total_due = Decimal("0.00")
        for invoice in invoices:
            if not remaining:
                break
            balance = self._balance(invoice)
            total_due += balance
            applied = min(remaining, balance)
            allocations.append(Allocation(invoice.invoice_number, invoice.invoice_id, applied, applied - balance))
            remaining -= applied
        for allocation in allocations:
            self.balances[allocation.invoice_number] -= allocation.amount_applied
        if remaining:
            detail += f"; ${remaining:.2f} leftover routed to {self.rules.leftover_action}"
        return MatchResult(
            matched=True,
            invoice_number=", ".join(a.invoice_number for a in allocations),
            invoice_id=allocations[0].invoice_id,
            strategy=strategy,
            confidence=round(confidence, 4),
            amount_applied=amount - remaining,
            difference=amount - total_due,
            detail=detail,
            allocations=allocations,
            leftover=remaining,
        )

    def _match_fuzzy(self, payer: str, amount: Decimal) -> MatchResult:
        tolerance = Decimal(str(self.rules.tolerance_pct)) / Decimal("100")
        candidates = []
        for invoice in self._all:
            balance = self._balance(invoice)
            if balance <= 0 or str(invoice.currency).strip().upper() != "USD":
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
            candidates.append(self._candidate(invoice, amount, similarity, score))
        if not candidates:
            return MatchResult(reason=f"fuzzy: no open USD invoice within {self.rules.tolerance_pct}% tolerance for {payer!r}")
        candidates.sort(key=lambda c: (-c["score"], c["invoice_number"], c["invoice_id"]))
        best = candidates[0]
        if len(candidates) > 1:
            gap = round(best["score"] - candidates[1]["score"], 4)
            if not gap or gap < self.rules.minimum_score_gap:
                reason = f"ambiguous fuzzy candidates: score gap {gap:.4f} (minimum {self.rules.minimum_score_gap})"
                return MatchResult(reason=reason, candidates=candidates)
        invoice = self.invoices[best["invoice_number"]]
        if not self._unique(invoice):
            return MatchResult(reason="ambiguous invoice identity", candidates=candidates)
        result = self._allocate(amount, [invoice], "fuzzy_customer_amount", best["score"],
                             f"name similarity {best['name_similarity']:.3f}, amount difference {best['difference']}")
        result.candidates = candidates
        return result

    def _candidate(self, invoice, amount, similarity, score):
        balance = self._balance(invoice)
        return {"invoice_number": invoice.invoice_number, "invoice_id": invoice.invoice_id,
                "balance_due": balance, "currency": invoice.currency, "score": score,
                "name_similarity": round(similarity, 4), "difference": amount - balance}