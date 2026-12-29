# Offline allocation comparison and collection holds

Use an existing, current-schema SQLite ledger. Each call uses a read-only transaction; it cannot initialize or migrate the database. There are no ERP requests, postings, or reminders. Use the **customer_id inside the YAML** (`bishop-lifting` for `customer-a.yaml`), not the filename. Supply a history export for that customer covering the same period as the entire ledger.

```sh
export PYTHONPATH=src:.
.venv/bin/python -m cash_adapter.shadow compare state.db bishop-lifting sample_data/shadow/history.csv
.venv/bin/python -m cash_adapter.shadow compare state.db bishop-lifting sample_data/shadow/history.csv --csv > comparison.csv
.venv/bin/python -m cash_adapter.shadow collections state.db bishop-lifting --dispute BL-1001
```

Replace `state.db` with the actual path. JSON is the default; `--csv` emits comparison rows only, prefixing formula-like identifiers with an apostrophe. Discrepancies are report data, not command failures.

## Reading the comparison

`cash_adapter.shadow.compare(db_path, customer_id, data: bytes)` reads UTF-8 CSV with exactly `payment_id,invoice_number,amount_applied` (positive USD dollars, whole cents). Use adapter payment IDs, one row per allocation. Identifiers are case sensitive. Malformed input aborts the report.

`rows` and `counts` describe allocation pairs, not bank-feed duplicates. The first occurrence of each payment/invoice pair counts toward `historical_cents`; repeats are `duplicate`. An exact pair is `match` or `wrong_allocation` based on amount. A single remaining invoice on each side of the same payment is `wrong_invoice` (inspect both amounts). Otherwise unmatched rows are `missing_adapter` or `missing_history`; ambiguous splits are never paired arbitrarily.

`adapter_cents` includes all matches, even before posting. `unapplied_by_payment` and `unapplied_cents` sum positive receipt residuals, including unmatched cash and split leftovers. `overapplied_cents` is separate so excesses cannot cancel shortages. These are not ERP balances. The sample mirrors a fresh first mock run of `sample_data/inbound/payments/payment_2026-12-20.csv`: six matching allocations ($29,930.00) and $1,467.77 unapplied. It is a regression fixture, not independent evidence of accuracy.

## Collection safeguards

`cash_adapter.shadow.collections(db_path, customer_id, disputes=())` returns one row per **matched invoice**, not an open-invoice register. Unmatched remittance references do not establish invoice identity. Supply an iterable of disputed invoice numbers or repeat `--dispute`; holds are not persisted. Each row has `invoice_number`, `confirmed_cents` (applied write-backs), `pending_cents` (all other matches), `status`, and `reason`.

In priority order: `dispute_hold`, `pending`, `partial` (negative match difference or explicit partial status), `paid` (positive confirmed amount and every applied response explicitly says `paid`), otherwise `balance_unknown`. A generic `payment_applied` response is not proof of settlement. Earlier partial evidence can keep a later payment under review. No status authorizes contact: verify live balances, unmatched receipts, disputes and due dates separately.
