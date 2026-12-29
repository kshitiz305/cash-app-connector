"""Financial invariants at the matching boundary."""
from decimal import Decimal
from pathlib import Path

import pytest

from cash_adapter.config import load_config, validate_config_file
from cash_adapter.matching import MatchingEngine, OpenInvoice

CONFIG = Path(__file__).resolve().parents[1] / "config" / "customer-a.yaml"


@pytest.fixture
def cfg():
    return load_config(CONFIG)


def inv(number="BL-1001", balance=100.10, payer="Alpha", currency="USD"):
    return OpenInvoice(number, number, payer, balance, currency)


def pay(ref="BL-1001", amount=100.11, notes="", payer="Alpha", currency="USD"):
    return dict(invoice_number=ref, amount_usd=amount, notes=notes, payer_name=payer, currency=currency)


@pytest.mark.parametrize("payment", [pay(), pay(""), pay("", notes="BL-1001"),
                                     pay("BL-1001, BL-1002", 200.21), pay(amount=500)])
def test_every_cent_above_balance_is_unapplied(cfg, payment):
    invoices = [inv(), inv("BL-1002")] if "," in payment["invoice_number"] else [inv()]
    result = MatchingEngine(cfg, invoices).match(payment)
    assert result.matched and result.leftover >= Decimal("0.01")
    assert isinstance(invoices[0].balance_due, Decimal)
    assert result.amount_applied == sum(a.amount_applied for a in result.allocations)
    assert result.amount_applied + result.leftover == Decimal(str(payment["amount_usd"]))
    assert all(a.amount_applied == Decimal("100.10") and a.difference == 0 for a in result.allocations)

@pytest.mark.parametrize("gap", [-1, 1.01, True, "bad", float("nan")])
def test_gap_validation(tmp_path, gap):
    import yaml
    doc = yaml.safe_load(CONFIG.read_text())
    doc["matching_rules"]["minimum_score_gap"] = gap
    path = tmp_path / "test.yaml"
    path.write_text(yaml.safe_dump(doc))
    _, issues = validate_config_file(path)
    assert any("minimum_score_gap" in issue for issue in issues)


@pytest.mark.parametrize("second, gap, accepted", [(100.10, 0, False), (100.11, .05, False), (100.11, .001, True)])
def test_fuzzy_gap_and_ranked_evidence(cfg, second, gap, accepted):
    cfg.matching_rules.minimum_score_gap = gap
    engine = MatchingEngine(cfg, [inv("BL-1002", second), inv()])
    result = engine.match(pay("", 100.10))
    assert result.matched is accepted
    assert [c["invoice_number"] for c in result.candidates] == ["BL-1001", "BL-1002"]
    assert result.candidates[0]["score"] == 1
    if not accepted:
        assert "ambiguous" in result.reason and not result.allocations
        assert engine.balances["BL-1001"] == Decimal("100.10")

@pytest.mark.parametrize("payment, invoices", [
    (pay("BL-9999"), [inv()]),
    (pay("", notes="invoice #9999"), [inv()]),
    (pay("BL-1001", notes="BL-1002"), [inv(), inv("BL-1002")]),
    (pay(payer="Unrelated"), [inv()]),
    (pay("", notes="BL-1001", payer="Other"), [inv()]),
    (pay(currency="EUR"), [inv()]),
    (pay(""), [inv(currency="CAD")]),
    (pay("BL-1001;BL-1002"), [inv(), inv("BL-1002", currency="EUR")]),
    (pay("BL-1001;BL-1002"), [inv(), inv("BL-1002", payer="Beta")]),
    (pay("BL-1001;BL-1002;BL-9999"), [inv(), inv("BL-1002")]),
    (pay(), [inv(), inv("BL1001")]),
    (pay(""), [inv(), inv()]),
    (pay(amount=-1), [inv()]),
    (pay(amount="0.001"), [inv()]),
])
def test_unsafe_matches_are_atomic(cfg, payment, invoices):
    engine = MatchingEngine(cfg, invoices)
    before = engine.balances.copy()
    result = engine.match(payment)
    assert not result.matched and result.reason and not result.allocations
    assert engine.balances == before


def test_notes_disambiguate_and_preserve_document_order(cfg):
    engine = MatchingEngine(cfg, [inv(), inv("BL-1002")])
    result = engine.match(pay("", notes="invoice #1002 then BL-1001", amount=100.10))
    assert result.invoice_number == "BL-1002" and result.difference == 0
    assert [c["invoice_number"] for c in result.candidates] == ["BL-1002", "BL-1001"]
    assert not engine.match(pay("", notes="BL-1002")).matched


def test_disabled_multi_does_not_pick_first_hit(cfg):
    cfg.matching_rules.allow_multi_invoice = False
    result = MatchingEngine(cfg, [inv(), inv("BL-1002")]).match(pay("", notes="BL-1001 and BL-1002"))
    assert not result.matched and "ambiguous" in result.reason

@pytest.mark.parametrize("ref,notes", [("BL-1006", ""), ("", "Per remittance BL-1006")])
def test_explicit_alias_requires_reference_and_full_name(cfg, ref, notes):
    invoice = inv("BL-1006", payer="Bishop Lifting Products")
    engine = MatchingEngine(cfg, [invoice])
    assert not engine.match(pay("", payer="BLP Holdings LLC")).matched
    assert not engine.match(pay(ref, notes=notes, payer="BLP")).matched
    assert engine.match(pay(ref, notes=notes, payer="BLP Holdings LLC")).matched


def test_alias_validation(tmp_path):
    import yaml
    doc = yaml.safe_load(CONFIG.read_text())
    doc["matching_rules"]["payer_aliases"] = {"A": ""}
    path = tmp_path / "test.yaml"
    path.write_text(yaml.safe_dump(doc))
    _, issues = validate_config_file(path)
    assert any("payer_aliases" in issue for issue in issues)


@pytest.mark.parametrize("filename, currency, transaction", [
    ("customer-a.yaml", "currency", "transaction_id"), ("customer-b.yaml", "Currency", "TransactionID")])
def test_metadata_is_not_silently_dropped(filename, currency, transaction):
    mappings = load_config(CONFIG.with_name(filename)).field_mappings
    assert mappings.get(currency) == "currency" and mappings.get(transaction) == "transaction_id"

def test_reference_conflict_retains_both_candidates(cfg):
    result = MatchingEngine(cfg, [inv(), inv("BL-1002")]).match(pay(notes="BL-1002"))
    assert not result.matched
    assert [c["invoice_number"] for c in result.candidates] == ["BL-1001", "BL-1002"]


def test_similar_but_distinct_customers_cannot_be_combined(cfg):
    invoices = [inv(payer="Branch One"), inv("BL-1002", payer="Branch OnE2")]
    result = MatchingEngine(cfg, invoices).match(pay("BL-1001,BL-1002", payer="Branch One"))
    assert not result.matched
