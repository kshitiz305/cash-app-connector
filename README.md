# Cash Application & Reconciliation Adapter

[![CI](https://github.com/kshitiz305/cash-app-connector/actions/workflows/ci.yml/badge.svg)](https://github.com/kshitiz305/cash-app-connector/actions/workflows/ci.yml)

Match incoming payments to open invoices, preview the proposed entries, and keep every unapplied cent visible to the accounts receivable team.

**[Run the demo](#run-the-demo) · [Inspect the results](eval_report.json) · [Financial controls](docs/FINANCIAL_CORRECTNESS.md) · [Deployment](DEPLOYMENT.md) · [Migration](docs/MIGRATION.md)**

## Review payments in a browser

![Cash application review queue with synthetic data](docs/workspace.png)

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PYTHONPATH=src .venv/bin/python -m cash_adapter.workspace
```

Open **http://127.0.0.1:8040**, use the terminal token and choose **Load sample**. This local sandbox requires review and posts only to a simulator. Existing CLI deployments must opt into approval policy separately.

[Walkthrough & CSV mapping](docs/WORKSPACE.md) · [Review controls](docs/APPROVALS.md) · [Email, PDF & OCR](docs/REMITTANCE.md) · [Shadow comparison & collections](docs/SHADOW.md) · [ERPNext read-only export](docs/ERPNEXT.md)

## What happens to an overpayment?

A manufacturer receives **$8,420** for an invoice with **$8,400** outstanding. The difference is small enough to fall within the customer's matching tolerance. That makes the invoice a plausible match, but it doesn't authorize a $20 write-off.

The adapter applies $8,400 and sends the remaining $20 to review. It handles a transfer covering several invoices the same way:

| Payment | Applied to invoices | Left for review |
|---|---|---:|
| $8,420.00 | BL-1002: $8,400.00 | $20.00 |
| $6,000.00 | BL-1007: $5,000.00 and BL-1008: $330.00 | $670.00 |
| $777.77 | No open invoice for BL-9999 | $777.77 |

Across the [full sample file](sample_data/inbound/payments/payment_2026-12-20.csv), six valid, distinct payments account for **$31,397.77**: **$29,930.00 applied + $1,467.77 awaiting review**. One duplicate and one malformed row are excluded from that total.

> This is an independent engineering demonstration with synthetic data. Both profiles use a simulated ERP. Names in the fixtures do not imply a customer engagement, affiliation or endorsement. There is no verified live NetSuite or SAP deployment.

## Run the demo

Use a fresh checkout on Linux with Python 3.11 or 3.12. No bank account, SFTP server or ERP credentials are needed. For Docker, use the [Compose instructions](#docker-and-monitoring) instead.

```bash
git clone https://github.com/kshitiz305/cash-app-connector.git
cd cash-app-connector
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt

export APP_ENV=development NETSUITE_MODE=mock LOG_LEVEL=ERROR
export SFTP_HOST=local SFTP_LOCAL_DIR=sample_data
export NETSUITE_REALM_ID=demo SAP_ACCOUNT_ID=demo

# Isolate this run from any existing ledger and reports.
export DEMO_DIR=$(mktemp -d)
export DB_PATH="$DEMO_DIR/ledger.sqlite" MOCK_NETSUITE_DATA="$DEMO_DIR/erp.json"
export REPORTS_DIR="$DEMO_DIR"

python adapter.py config-validate --customer customer-a
python adapter.py reconcile --customer customer-a --dry-run
```

Inspect `planned.invoice_write_backs` and `planned.exceptions_to_create` in the JSON result. The preview uses a private ledger copy and does not post to the ERP or send notifications. To apply the plan to the **simulator** and check replay behavior, run these commands in the same shell:

```bash
python adapter.py reconcile --customer customer-a --write-back
python adapter.py list-dlq --customer customer-a
python adapter.py reconcile --customer customer-a --write-back
```

| Step | Expected result on a fresh ledger |
|---|---|
| Preview | 6 proposed invoice updates, 3 proposed exceptions, 0 writes |
| First write-back | 5 payments matched across 6 invoices; 3 exceptions created |
| Review queue | 1 unmatched payment and 2 residual amounts |
| Replay | 0 additional invoice updates and 0 new exceptions |

The CLI emits JSON lines. The last line is the command result. Find the latest reconciliation in `$REPORTS_DIR/latest_customer-a.json`; previews have separate filenames. See the [case study](docs/CASE_STUDY.md) for the operator's perspective.

## How it works

```mermaid
flowchart LR
    A[Local files or read-only SFTP] --> B[Parse CSV or XLSX]
    B --> C{Valid and new?}
    C -->|No| D[Reject or record duplicate]
    C -->|Yes| E[Match open invoices]
    F[ERP balances] --> E
    G[Customer YAML] --> E
    E -->|Ambiguous or unmatched| H[Review queue]
    E -->|Matched| I[Reserve allocations in SQLite]
    I -->|Excess cash| H
    I -->|Explicit write-back| J[ERP client]
    J --> K[Reconciliation report]
    H --> K
```

| Control | Behavior |
|---|---|
| Money | Decimal arithmetic, integer cents in the SQLite ledger and decimal strings in JSON. Settlement is USD only. |
| Reference validation | An unknown explicit reference cannot silently fall back to a similar payer. Conflicting evidence goes to review. |
| Split payments | Allocate against explicitly referenced invoices in order, capped at each open balance. Never guess a bundle from the amount alone. |
| Ambiguity | Tied or insufficiently separated fuzzy candidates require review. The default minimum score gap is `0.05`. |
| Duplicate prevention | Skip identical files. Prefer a customer-unique bank transaction ID; otherwise use a content fingerprint. Identical legitimate transfers need distinct IDs. |
| Concurrent runs | A local ledger lock serializes reconciliation. Pending allocations reserve balances until posted. This does not coordinate independent ERP writers. |
| Retry and recovery | Write-back claims and idempotency keys protect retries. Recovered exceptions close only after all associated allocations post. A live gateway must honor the keys. |

For implementation details, see [matching](src/cash_adapter/matching.py), [ledger and migration](src/cash_adapter/storage.py), [pipeline](src/cash_adapter/pipeline.py) and [ERP transport](src/cash_adapter/erp.py).

## Configure another customer

The two profiles change input layout and business rules without changing Python code.

| Setting | [Customer A](config/customer-a.yaml) | [Customer B](config/customer-b.yaml) |
|---|---|---|
| Input | CSV | XLSX |
| Amount tolerance | 2% | 0.5% |
| Matching | Reference, fuzzy, remittance patterns | Reference, fuzzy |
| Multiple invoices | Enabled | Enabled |
| Excess cash | Queue and exception | Queue only |
| Schedule | Daily at 06:00 | Weekdays at 05:30 |

Copy a profile into `config/`, give it a unique `customer_id`, map the source columns and set the matching and exception policies. Map `transaction_id` and `currency` where available. Keep secrets in environment variables, not in YAML. For remote SFTP, pin the host key with `SFTP_KNOWN_HOSTS_PATH`.

Validate the new profile with `python adapter.py config-validate --customer <file-stem>`. Add representative payments, expected invoice references and allocation amounts under `evals/fixtures/<customer_id>/` before enabling writes. New ERP transports require code and contract tests, not just a YAML change.

## Review and recover exceptions

The dead-letter queue (DLQ) holds unmatched payments and unapplied balances. `open` and `dead_letter` entries can be retried when new invoice data arrives. A manually closed entry stays closed until explicitly reopened.

```bash
python adapter.py list-dlq --customer customer-a --status open
# Replace <id> with a payment_id from the listing.
python adapter.py close-dlq --customer customer-a --payment-id '<id>' --note 'Reviewed by AR'
python adapter.py reopen-dlq --customer customer-a --payment-id '<id>' --note 'Updated remittance received'
```

Closing an item records a workflow decision. It does not move money or create a write-off. Use `ingest` and `match` separately to inspect intermediate state; use `reconcile --dry-run` for a preview without changing the live ledger.

## Tests and financial evaluations

```bash
python -m pytest evals -q
EVAL_REPORT_PATH="$DEMO_DIR/a.json" python adapter.py eval --customer customer-a
EVAL_REPORT_PATH="$DEMO_DIR/b.json" python adapter.py eval --customer customer-b
```

The [fixtures](evals/fixtures) check the selected invoices **and** the amount applied to each one. A correct invoice number with an incorrect allocation fails the financial gate. The reports also cover schema validity, duplicate recall, match precision and recall, unapplied amounts and conservation violations.

The included [sample evaluation](eval_report.json) is a reproducible fixture result, not an estimate of production accuracy. Regression tests cover ambiguous matches, concurrent runs, missing credentials, failed writes and ledger upgrades.

## Docker and monitoring

Use Docker Engine 24+ and Compose 2.24+ from a fresh checkout. The example environment uses container paths and the mock ERP.

```bash
cp -n .env.example .env
docker compose up --build -d
curl -fsS http://localhost:9090/health
curl -fsS http://localhost:9090/metrics
docker compose logs adapter
docker compose down
```

The daemon runs at startup and on the configured schedule. **ERP write-back is off by default.** The daemon still updates the local ledger. Prometheus metrics include matched and unmatched payments, queue depth, write failures and the last run time. Restrict access to the monitoring port.

## Before connecting a real ERP

- Read the [migration guide](docs/MIGRATION.md) before opening a pre-upgrade ledger. Back up the database and reconcile pending entries first.
- `NETSUITE_MODE=http` requires complete credentials. Production mode (`APP_ENV=production`) rejects mock operation and requires HTTPS. The HTTP client targets the [example gateway contract](mock_netsuite/server.py), not a certified native NetSuite integration. SAP is a simulator profile only.
- Verify authorization, current balances, provider idempotency and recovery after lost responses in a sandbox. Do not share state between mock and live runs.
- See the [deployment runbook](DEPLOYMENT.md) for environment variables, SFTP setup, alert routing, release verification and rollback.