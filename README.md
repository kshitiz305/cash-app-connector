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
                                               |  0 multi-invoice    |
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
  enabled strategies (plus leftover amounts of split payments), with attempts,
  reason, resolution note and status (`open`, `dead_letter`, `recovered`,
  `closed`). Each `match` or `reconcile` run retries the DLQ, including leftover
  rows, so a payment or leftover recovers by itself when a matching invoice
  appears.   Operators can inspect open and dead-letter rows with `adapter.py list-dlq`
  (amount, attempts, reason) and close a reviewed row with `adapter.py close-dlq`.
  `list-dlq --status open` or `list-dlq --status dead_letter` filters the list.
- **Write-back is idempotent.** Each payment-to-invoice application is tracked
  in `write_backs` by `payment_id` + `invoice_number`. A short-lived claim stops
  two runs from sending the same application at once, and every ERP call carries
  an `Idempotency-Key` (`customer_id:payment_id:invoice_number`). A retry after a
  lost response therefore returns the original application and does not apply
  the payment twice. The mock ERP de-duplicates by the same pair. When a
  recovered payment or leftover is written back, the open ERP exception is
  resolved too.
- **Dry run before write-back.** `reconcile --dry-run` shows the exact ERP
  actions: invoice write-backs, exception records to create, and open
  exceptions to resolve. It uses a temporary copy of the database, so the ERP,
  the live database and notifications do not change. It writes a separate
  report (`reconciliation_dry_run_<customer>_<UTC>.json`) and does not replace
  `latest_<customer>.json`. `--dry-run` implies write-back planning, so
  `--write-back` is not needed with it.
- **Health and metrics for the daemon.** `adapter.py daemon` serves `GET /health`
  (JSON status and last run) and `GET /metrics` (Prometheus text format) on
  `METRICS_HOST:METRICS_PORT` (default `127.0.0.1:9090`; the image sets
  `0.0.0.0:9090` and compose publishes port 9090). Metrics:
  `cash_adapter_matched_total`, `cash_adapter_unmatched_total`,
  `cash_adapter_open_dlq`, `cash_adapter_writeback_failures_total`,
  `cash_adapter_last_run_timestamp_seconds`, `cash_adapter_runs_total`. The
  image has a Docker `HEALTHCHECK` that probes `/health` with
  `python -m cash_adapter.healthcheck`.
- **Quality gates before go-live.** `eval` checks schema validity, duplicate
  detection and precision/recall against a held-out, manually matched sample.

## Repository layout

```
adapter.py                    the single CLI entry point (src/adapter.py forwards to it); list-dlq shows open and dead-letter rows
config/customer-a.yaml        Bishop Lifting (NetSuite, CSV, 2.0% tolerance, 3 strategies, leftover -> exception)
config/customer-b.yaml        Acme Industrial (SAP, XLSX, 0.5% tolerance, 2 strategies, leftover -> DLQ)
src/cash_adapter/
  config.py                   YAML load, {{ENV}} resolution, validation
  schema.py                   column mapping, validation, payment id
  sources.py                  read-only SFTP / local folder, CSV + XLSX parsing
  matching.py                 multi-invoice, exact, fuzzy, remittance engine
  erp.py                      mock NetSuite client + OAuth2 HTTP client with retry
  storage.py                  SQLite tables incl. DLQ `unmatched_payments`
  pipeline.py                 ingest, match, reconcile, eval
  notify.py                   Slack webhook + SMTP email routing
  retry.py                    exponential backoff for 429 / 5xx
  daemon.py                   cron scheduler (sync_schedule)
  metrics.py                  daemon HTTP /health and /metrics endpoint
  healthcheck.py              Docker HEALTHCHECK probe for /health
mock_netsuite/server.py       optional HTTP mock server over the same seed and client
src/mock_netsuite/            seeded simulated NetSuite client used by the CLI and evals
  netsuite_client.py          get_open_invoices, apply_payment, create_exception, resolve_exception
  data.json                   seed invoices: 20 Bishop Lifting + 7 Acme Industrial
evals/test_match.py           quality gate checks (21 tests)
evals/test_resilience.py      CLI, demo fallback, failure-path, and exception-resolution checks (24 tests)
evals/fixtures/<customer_id>/ held-out payments + labels
sample_data/                  demo payment file for Bishop Lifting
Dockerfile, docker-compose.yml
DEPLOYMENT.md                 runbook
docs/CASE_STUDY.md            one-page case study
eval_report.json              sample output of `adapter.py eval`
```

## Quick start (Docker)

Requires Docker Engine 24+ and Compose v2.24+.

```bash
cp .env.example .env        # set NETSUITE_REALM_ID, SAP_ACCOUNT_ID, routing vars
docker compose up --build
```

The adapter runs `reconcile --write-back` at start, writes reports to the
`adapter_state` volume, then sleeps until the customer's cron schedule.

To deploy a released image instead of building locally, push a version tag
(`vX.Y.Z`). CI first checks the tag: it must be `vMAJOR.MINOR.PATCH`, it must
point to a commit on `main`, and that commit must already have passing tests on
`main`. Then CI runs the tests and Docker smoke test, and publishes
`ghcr.io/<owner>/<repo>:X.Y.Z` (plus `X.Y` and `X`, and `latest` for stable
releases). A tag that fails a check is rejected and nothing is published. For each release, CI also generates an SBOM (SPDX JSON, uploaded
as an artifact), signs the image digest with cosign (keyless), and attaches the
SBOM to the image as a signed attestation. See `DEPLOYMENT.md` for the
verification commands. Pull and start that fixed version with:

```bash
export ADAPTER_IMAGE=ghcr.io/kshitiz305/cash-app-connector:0.1.0
docker compose pull adapter
docker compose up -d --no-build adapter
```

Check the result:

```bash
docker compose run --rm adapter eval --customer customer-a
docker compose logs adapter | tail -n 20
curl -s http://localhost:9090/metrics   # Prometheus metrics
curl -s http://localhost:9090/health    # daemon health JSON
```

## Local CLI

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
export NETSUITE_REALM_ID=1234567_SB1 SFTP_HOST=local SFTP_LOCAL_DIR=sample_data SAP_ACCOUNT_ID=ACME-PROD-01
.venv/bin/python adapter.py config-validate --customer customer-a
.venv/bin/python adapter.py ingest          --customer customer-a
.venv/bin/python adapter.py match           --customer customer-a
.venv/bin/python adapter.py reconcile       --customer customer-a --write-back
.venv/bin/python adapter.py reconcile       --customer customer-a --dry-run
.venv/bin/python adapter.py eval            --customer customer-a
.venv/bin/python adapter.py list-dlq        --customer customer-a
.venv/bin/python adapter.py close-dlq       --customer customer-a --payment-id '<id>' --note 'reviewed'
```

`--customer` accepts the file stem (`customer-a`) or the `customer_id`
(`bishop-lifting`).

There is one CLI and one pipeline implementation. `ingest` writes the
validated rows to the unified store (`DB_PATH`, default `data/adapter.sqlite`)
and also to the `raw_payments` table in `data/<customer>.db` next to `DB_PATH`
(for example `data/customer-a.db` from the repo root).
`python src/adapter.py ...` forwards to the same CLI and uses the same database.

Output: logs are JSON lines on stdout. The last line of each CLI command is the
machine-readable result. With `LOG_LEVEL=WARNING` only the result line appears.

## How matching works

0. `multi_invoice` (off by default, `allow_multi_invoice: true`): collect invoice
   references from the `invoice_number` field (separate them with commas,
   semicolons, slashes or spaces) and from all `remittance_patterns` hits in the
   notes. If two or more referenced invoices are open, apply the payment in
   reference order: each invoice takes up to its open balance, and the last one
   can take a partial amount. An overpayment inside `tolerance_pct` of the total
   due is written off. A larger leftover is routed by `leftover_action`:
   `dlq` (default) keeps it in `unmatched_payments` under `<payment_id>:leftover`;
   `exception` also creates an exception record and sends the alerts.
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

From `sample_data/inbound/payments/payment_2026-12-20.csv` (8 rows):

| Step | Result |
|---|---|
| Ingest | 6 ingested, 1 duplicate, 1 rejected (bad date + amount) |
| Match | 5 matched (2 exact, 1 fuzzy, 1 remittance, 1 multi-invoice), 1 unmatched -> DLQ (`open`, attempts=1), 1 leftover of 670.00 -> DLQ (`open`, attempts=1) |
| Reconcile `--write-back` | 6 invoices updated, 2 exception records created (BL-9999 and the 670.00 leftover) |
| Stock sample retry | second reconcile: 0 new matches, 0 new exceptions, both DLQ rows at attempts=2, report written |
| Multi-invoice row | 6000.00 covers BL-1007 (5000.00) and BL-1008 (330.00); the 670.00 leftover is above the 2% tolerance (106.60), so it goes to the DLQ and creates a `leftover` exception. On the next run the leftover is retried and stays in the DLQ (`open`, attempts=2) until an operator matches or closes it |
| Recovery after adding invoice BL-9999 | `match`: 1 matched via exact, DLQ status `recovered`; reconcile wrote back 1 invoice |
| Eval (`customer-a`) | schema 12/12, duplicate recall 12/12, precision 1.00, recall 1.00, all gates pass (includes 2 multi-invoice cases, 1 with a leftover) |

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
- Multi-invoice matching only uses explicit references (the `invoice_number`
  field or `remittance_patterns` hits). It does not guess a group of invoices
  from payer name and amount alone. A leftover is retried with single-invoice
  matching only; it is never split across several new invoices. An operator
  can close a reviewed leftover with `close-dlq`.
- Remote SFTP needs a pinned known-hosts file (`SFTP_KNOWN_HOSTS_PATH`).
  Unknown or changed server keys are rejected. See `DEPLOYMENT.md`.
- `eval_report.json` is produced only for `customer-a` in the repo root; other
  customers write to `EVAL_REPORT_PATH`.
