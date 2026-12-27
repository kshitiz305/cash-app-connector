# Case Study: Cash Application Live Before Month-Close

**Customer:** Bishop Lifting, mid-market manufacturer, NetSuite as ERP of record
**Need:** Stuut handles collections and cash application. Bishop Lifting needed
its payment files (SFTP CSV/Excel) matched to open NetSuite invoices, with
exceptions handled and results written back, before the next month-close.

## What we built

A standalone Python 3.11 adapter deployed with one command
(`docker compose up`). It reads payment files over read-only SFTP, validates and
de-duplicates every row, matches payments to open invoices, routes exceptions,
and writes results back to the ERP.

Matching is configurable per customer in one YAML file:

1. exact invoice reference,
2. fuzzy customer name + amount within a tolerance percentage,
3. remittance-note regex,
4. optional multi-invoice allocation: one payment can cover several referenced
   invoices, with any leftover above tolerance sent to the DLQ or an exception.

A second customer (Acme Industrial, SAP, Excel files, 0.5% tolerance, no
remittance regex) runs on the same code by changing only its YAML file.

## Timeline (indicative)

| Day | Work |
|---|---|
| Day 1 | Config schema, SFTP/CSV/Excel ingestion, schema validation, SQLite store |
| Day 2 | Matching engine, DLQ, NetSuite mock client, write-back, reports |
| Day 3 | Evaluations (schema, duplicates, precision/recall), Docker, runbook |
| Day 4 | Dry run on customer sample file, recovery drill, hand-over |

## Result (dry run on sample data, simulated NetSuite)

- 7 payment rows in: 5 valid payments ingested, 1 duplicate blocked, 1 row
  rejected with a clear reason.
- 4 of 5 payments matched on the first pass (2 exact, 1 fuzzy, 1 remittance).
- The 1 unmatched payment (777.77, unknown reference) went to the dead-letter
  queue with a written reason, then to an exception record.
- After the missing invoice was added, the next run matched it automatically
  and wrote it back. Nothing was re-keyed.
- Quality gates: schema validity 12/12, duplicate recall 12/12, match precision
  1.00, match recall 1.00 on the held-out sample. The sample includes two
  multi-invoice payments, one of them with a leftover amount.

**Hours saved:** the manual path is roughly 2 to 4 minutes per payment (open
file, find invoice, check amount, post, note exception). At 150 payments a week
that is about 5 to 10 hours a week of AR work. The adapter replaces the first
pass; AR only works the exceptions. Confirm the customer's real volume to state
the exact figure.

## Why it is easy to extend

- New customer = new YAML file + two env vars. No code change.
- Another ERP = new client class next to `erp.py`; matching, ingestion and
  reporting stay the same.
- Every rule (tolerance, strategies, regexes, schedules, routing) is visible to
  the customer in one file they can read.

## Next steps

1. Connect the real NetSuite OAuth2 credentials and confirm the invoice API
   paths.
2. Confirm the SFTP host key fingerprint with the customer's IT and agree on
   the key rotation process.
3. Measure one real month-close: matched rate, exception count, hours saved.
