# Stuut Cash Application & Reconciliation Adapter

Customer-configurable adapter that turns raw payment files into applied invoices.
It reads payment files from a read-only SFTP bucket, validates and de-duplicates
every record, matches payments to open ERP invoices, records exceptions, and
writes results back to the ERP.

Built for **Bishop Lifting** (NetSuite). A second customer, **Acme Industrial**
(SAP), runs on the same code with a different YAML file only.

## Problem

Mid-market manufacturers receive cash in many formats: CSV, Excel, bank
exports, with and without remittance notes. AR teams match these payments to
open invoices by hand. Errors and late matches delay month-close.

This adapter automates the path:

```
SFTP (read-only) -> ingest -> validate -> dedupe -> match -> DLQ / exceptions -> ERP write-back -> reports
```

## Architecture

```
                 +--------------------+        +---------------------+
  SFTP / local   |  sources.py        |        |  storage.py         |
  payment files ->  download + parse  ->  schema.py  (SQLite)       |
                 |  CSV / XLSX        |        |  payments, matches, |
                 +--------------------+        |  unmatched_payments |
                                               |  (DLQ), exceptions  |
                                               +----------+----------+
                                                          |
                                               +----------v----------+
                                               |  matching.py        |
                                               |  1 exact reference  |
                                               |  2 fuzzy name+amount|
                                               |  3 remittance regex |
                                               +----------+----------+
                                                          |
                                               +----------v----------+
                                               |  erp.py             |
                                               |  NetSuite mock or   |
                                               |  OAuth2 HTTP client |
                                               +---------------------+
```

Key design points:

- **One YAML per customer.** `config/customer-a.yaml` and `config/customer-b.yaml`
  hold ERP type, SFTP location, matching rules, field mappings, exception
  routing and schedule. Code never contains customer names or column names.
- **Secrets only in env vars.** YAML uses `{{ENV_VAR}}` placeholders. Missing
  required values fail `config-validate` with a clear message.
- **Duplicates are content-based.** Each payment gets a stable id from its
  natural key. The same payment in a new file is counted as a duplicate, not
  ingested twice. The same file is skipped by SHA-256.
- **DLQ is explicit.** `unmatched_payments` holds every payment that failed all
  enabled strategies, with attempts, reason and status (`open`, `dead_letter`,
  `recovered`). Each `match` or `reconcile` run retries the DLQ, so a payment
  recovers by itself once the invoice exists in the ERP.
- **Write-back is idempotent.** Payments are applied to the ERP once (tracked in
  `write_backs`, and the mock ERP also de-duplicates by `payment_id`).
- **Quality gates before go-live.** `eval` checks schema validity, duplicate
  detection and precision/recall against a held-out, manually matched sample.

## Repository layout

```
adapter.py                    CLI entry point
config/customer-a.yaml        Bishop Lifting (NetSuite, CSV, 2.0% tolerance, 3 strategies)
config/customer-b.yaml        Acme Industrial (SAP, XLSX, 0.5% tolerance, 2 strategies)
src/cash_adapter/
  config.py                   YAML load, {{ENV}} resolution, validation
  schema.py                   column mapping, validation, payment id
  sources.py                  read-only SFTP / local folder, CSV + XLSX parsing
  matching.py                 exact -> fuzzy -> remittance engine
  erp.py                      mock NetSuite client + OAuth2 HTTP client with retry
  storage.py                  SQLite tables incl. DLQ `unmatched_payments`
  pipeline.py                 ingest, match, reconcile, eval
  notify.py                   Slack webhook + SMTP email routing
  retry.py                    exponential backoff for 429 / 5xx
  daemon.py                   cron scheduler (sync_schedule)
mock_netsuite/                simulated NetSuite API (backend + optional HTTP server)
evals/test_match.py           15 pytest checks (quality gates)
evals/fixtures/<customer_id>/ held-out payments + labels
sample_data/                  demo payment file for Bishop Lifting
Dockerfile, docker-compose.yml
DEPLOYMENT.md                 runbook
docs/CASE_STUDY.md            one-page case study
eval_report.json              sample output of `adapter.py eval`
```

## Quick start (Docker)

```bash
cp .env.example .env        # set NETSUITE_REALM_ID, SAP_ACCOUNT_ID, routing vars
docker compose up --build
```

The adapter runs `reconcile --write-back` at start, writes reports to the
`adapter_state` volume, then sleeps until the customer's cron schedule.
Check the result:

```bash
docker compose run --rm adapter eval --customer customer-a
docker compose logs adapter | tail -n 20
```

## Local CLI

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
export NETSUITE_REALM_ID=1234567_SB1 SFTP_HOST=local SFTP_LOCAL_DIR=sample_data SAP_ACCOUNT_ID=ACME-PROD-01
.venv/bin/python adapter.py config-validate --customer customer-a
.venv/bin/python adapter.py ingest          --customer customer-a
.venv/bin/python adapter.py match           --customer customer-a
.venv/bin/python adapter.py reconcile       --customer customer-a --write-back
.venv/bin/python adapter.py eval            --customer customer-a
```

`--customer` accepts the file stem (`customer-a`) or the `customer_id`
(`bishop-lifting`).

Output: logs are JSON lines on stdout. The last line of each CLI command is the
machine-readable result. With `LOG_LEVEL=WARNING` only the result line appears.

## How matching works

1. `exact_invoice_reference`: normalized `invoice_reference` equals an open
   invoice number (case and punctuation are ignored).
2. `fuzzy_customer_amount`: customer name similarity >= `fuzzy_name_threshold`
   (legal suffixes like Inc/LLC are stripped) and payment amount inside
   `tolerance_pct` of the open balance. Best score wins.
3. `remittance_notes_regex`: each configured regex runs on `remittance_notes`.
   Capture group `invoice_group` (optionally with `invoice_prefix`) gives the
   invoice reference. An optional `invoice_reference` on the rule is a fixed
   target.

Matched amounts reduce the open balance during a run. A second payment against
an already-paid invoice does not double-apply; it goes to the DLQ.

## Sample run results (local sample data, mock NetSuite)

From `sample_data/inbound/payments/payment_2026-12-20.csv` (7 rows):

| Step | Result |
|---|---|
| Ingest | 5 ingested, 1 duplicate, 1 rejected (bad date + amount) |
| Match | 4 matched (2 exact, 1 fuzzy, 1 remittance), 1 unmatched -> DLQ (`open`, attempts=1) |
| Reconcile `--write-back` | 4 invoices updated, 1 exception record created (BL-9999) |
| Stock sample retry | second reconcile: 0 new matches, DLQ attempts=2, report written |
| Recovery after adding invoice BL-9999 | `match`: 1 matched via exact, DLQ status `recovered`; reconcile wrote back 1 invoice |
| Eval (`customer-a`) | schema 10/10, duplicate recall 10/10, precision 1.00, recall 1.00, all gates pass |

`eval_report.json` in the repo root is the real output of that eval run.
These numbers come from the sample data and the mock ERP, not from production.

## Adding Customer B (and C)

Copy `config/customer-b.yaml`, change the values, set its env vars, run
`config-validate`. No Python changes. See `DEPLOYMENT.md`.

## Limitations

- The real NetSuite client follows the OAuth2 client-credentials token flow and
  the REST paths used by `mock_netsuite/server.py`. Confirm the exact token
  endpoint and payload against the customer's NetSuite account before enabling
  `NETSUITE_MODE=http`.
- One payment matches one invoice. Split payments across several invoices (and
  short-pay deduction handling) are not implemented; those payments go to the
  DLQ.
- SFTP host key checking is disabled (`AutoAddPolicy`). Add a known-hosts file
  before production use.
- `eval_report.json` is produced only for `customer-a` in the repo root; other
  customers write to `EVAL_REPORT_PATH`.
