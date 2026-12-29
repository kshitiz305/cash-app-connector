# Posting controls and design decisions

**Scope.** Independent demonstration on synthetic USD transactions. No foreign exchange, SAP transport or verified Oracle account. An HTTP write requires a separately tested gateway contract, including server-side idempotency. Never treat a passing fixture evaluation as authorization to post real payments.

## ADR 1 — Exact money

Validate amounts at the source. Reject malformed amounts and unsupported currencies. Decimal arithmetic and integer cents in the SQLite ledger preserve cents; JSON money travels as strings. The legacy CLI raw export is a diagnostic mirror, not a ledger. USD is the only enabled settlement currency. Do not remove the currency column mapping when a source provides currency.

For every match, `received = sum(allocations) + unapplied`. No automatic write-off is authorized. A $170 payment on $100 leaves $70 unapplied. A $201 payment on two $100 invoices leaves $1 unapplied even inside tolerance. Partial payments leave the invoice balance open. A closed queue item is a workflow decision, not a journal entry.

## ADR 2 — Evidence before confidence

Reject contradictory explicit references, currency mismatches and unapproved payer differences. Use audited configuration for known aliases. Require a clear winner for fuzzy proposals; equal candidates are not grounds to post. Operators inspect the queue with `list-dlq`. To resume a closed entry use `reopen-dlq --customer customer-a --payment-id ID --note "reason"`.

Map the source's immutable, customer-unique bank reference to `transaction_id` (include bank/account namespace upstream). Repeated identifiers are treated as replay, not amendments. Without that field, the legacy content fingerprint cannot distinguish identical real transfers or changes in notes. Do not switch identity methods on previously imported files without reconciling historical IDs.

## ADR 3 — One local posting authority

The Linux CLI serializes matching and reconciliation with a per-database advisory lock. Unposted allocations reduce available balances. Claims and idempotency keys protect retries; exception resolution requires all allocations to be posted. A timeout can require operator verification of the provider ledger. The local lock does not exclude other applications, remote hosts or users posting directly into the ERP. Require conditional balance checks by the provider. Do not run multiple independent ledgers against one account.

## Verification

Run `python -m pytest -q` and `python adapter.py eval --customer customer-a`, then repeat eval for customer-b. `labels.json` names expected invoices; `allocations.json` gives independent expected dollars by invoice. Missing labels, wrong amounts, unexplained residuals or conservation violations fail the financial gate. Ambiguity, currency and exception lifecycle checks are regression tests, not rates measured on customers.
