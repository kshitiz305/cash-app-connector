# Deployment Runbook

Audience: the embedded engineer or the customer's IT admin who deploys and
operates the adapter.

## 1. Prerequisites

- Docker Engine 24+ with Compose v2 (for `docker compose up`), or
- Python 3.11+ and `pip` (for local runs and tests).
- Read-only SFTP access to the payment drop folder:
  host, port, username, and either password or private key.
- NetSuite: account realm id (e.g. `1234567_SB1`) and an OAuth2 client
  (client id + secret) with permission to read open invoices and mark payments.
- Optional: Slack incoming-webhook URL, SMTP details for exception email.

No credential is ever written into code, YAML or the image.

## 2. Environment variables

Copy `.env.example` to `.env` and fill it. `.env` is git-ignored.

| Variable | Required | Used by | Meaning |
|---|---|---|---|
| `NETSUITE_REALM_ID` | yes (customer-a) | `config/customer-a.yaml` | NetSuite realm id |
| `SAP_ACCOUNT_ID` | yes (customer-b) | `config/customer-b.yaml` | ERP account id for SAP config |
| `SFTP_HOST` | yes | both configs | SFTP host. `local` reads a local folder (demo) |
| `SFTP_LOCAL_DIR` | local mode | `sources.py` | root folder for `SFTP_HOST=local`; files are read from `<root>/<sftp_directory>` |
| `SFTP_PORT` | no (22) | `sources.py` | SFTP port |
| `SFTP_USERNAME` / `SFTP_PASSWORD` | remote SFTP | `sources.py` | SFTP login |
| `SFTP_PRIVATE_KEY_PATH` | remote SFTP (alt.) | `sources.py` | path to private key inside the container |
| `NETSUITE_MODE` | no (`auto`) | `erp.py` | `auto`, `mock`, `http` |
| `NETSUITE_BASE_URL` | http mode | `erp.py` | API base URL |
| `NETSUITE_TOKEN_URL` | no | `erp.py` | token endpoint (default `<base_url>/oauth/token`) |
| `NETSUITE_CLIENT_ID` / `NETSUITE_CLIENT_SECRET` | http mode | `erp.py` | OAuth2 client credentials |
| `SLACK_WEBHOOK_URL` | no | `config/*.yaml` | exception notification |
| `EXCEPTION_EMAIL` | no | `config/*.yaml` | exception email recipient |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` | no | `notify.py` | SMTP for exception email |
| `CONFIG_DIR` | no (`config`) | CLI / compose | config directory |
| `DB_PATH` | no (`data/adapter.sqlite`; compose `/state/adapter.sqlite`) | `storage.py` | SQLite file |
| `MOCK_NETSUITE_DATA` | no | `erp.py` | mock ERP JSON store |
| `REPORTS_DIR` | no (`reports`) | `pipeline.py` | reconciliation reports |
| `EVAL_REPORT_PATH` | no (`eval_report.json`) | `pipeline.py` | eval report output |
| `EVAL_MIN_PRECISION` / `EVAL_MIN_RECALL` | no (`0.95` / `0.90`) | eval gates | CI gate thresholds |
| `LOG_LEVEL` | no (`INFO`) | logging | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

`erp.py` picks the HTTP client only when `NETSUITE_MODE != mock`, `erp_type` is
`netsuite`, and `NETSUITE_BASE_URL`, `NETSUITE_CLIENT_ID`,
`NETSUITE_CLIENT_SECRET` are all set. Otherwise it uses the simulated client
and logs `erp.client = netsuite-mock`.

## 3. Deploy with Docker Compose

```bash
cp .env.example .env
# edit .env: NETSUITE_REALM_ID, SAP_ACCOUNT_ID, SFTP_*, NetSuite creds, routing
docker compose up --build -d
docker compose logs -f adapter
```

What happens:

1. The image builds on `python:3.11-slim`, installs `requirements.txt`, runs as
   user `adapter` (uid 10001).
2. `adapter` service mounts `./sample_data` read-only at `/data` and a named
   volume `adapter_state` at `/state` (SQLite, mock ERP store, reports).
3. Command is `daemon --customer customer-a --run-now`: one reconcile with
   write-back at start, then on the customer's `sync_schedule` (daily 06:00 for
   Bishop Lifting). YAML is re-read on every cycle, so config edits apply
   without a restart.

For real SFTP: set `SFTP_HOST` to the real host, `SFTP_USERNAME`, and
`SFTP_PASSWORD` or `SFTP_PRIVATE_KEY_PATH` in `.env`. In compose, add a bind
mount for the key file (e.g. `- ./keys/id_ed25519:/keys/id_ed25519:ro`) and set
`SFTP_PRIVATE_KEY_PATH=/keys/id_ed25519`. Then remove the `SFTP_LOCAL_DIR: /data`
default from `docker-compose.yml` or leave it unused.

Optional: inspect the simulated ERP API over HTTP:

```bash
docker compose --profile demo up -d mock-netsuite
curl "http://localhost:8100/invoice?customer=bishop-lifting"
```

## 4. Local run (no Docker)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
export NETSUITE_REALM_ID=1234567_SB1 SFTP_HOST=local SFTP_LOCAL_DIR=sample_data SAP_ACCOUNT_ID=ACME-PROD-01
.venv/bin/python adapter.py config-validate --customer customer-a
.venv/bin/python adapter.py ingest          --customer customer-a
.venv/bin/python adapter.py match           --customer customer-a
.venv/bin/python adapter.py reconcile       --customer customer-a --write-back
.venv/bin/python adapter.py eval            --customer customer-a
```

`adapter.py` reads a `.env` file in the repo root if present, but never
overrides variables that are already set.

## 5. Onboard a new customer

1. Copy an existing config:
   ```bash
   cp config/customer-b.yaml config/customer-c.yaml
   ```
2. Edit it:
   - `customer_id` (unique), `erp_type` (`netsuite`/`sap`/`quickbooks`), and
     `realm_id` (NetSuite) or `account_id` (SAP/QuickBooks).
   - `sftp_host`, `sftp_directory`, `file_pattern`. Keep secrets as `{{...}}`.
   - `matching_rules`: `tolerance_pct`, `enabled_strategies`,
     `fuzzy_name_threshold`, `max_match_attempts`, `remittance_patterns`.
   - `field_mappings`: file column -> internal field. Required internal fields:
     `paid_at`, `amount_usd`, `payer_name`, `invoice_number`. Optional:
     `payment_method`, `notes`. Allowed internal fields are fixed in
     `src/cash_adapter/schema.py`.
   - `exception_routing` and `sync_schedule` (5-field cron).
3. Add the new env vars to `.env` (e.g. a new realm id placeholder).
4. Validate:
   ```bash
   python adapter.py config-validate --customer customer-c
   ```
   Exit code 0 = valid; 2 = issues printed as JSON.
5. Add a held-out sample and labels so the eval gate covers the new customer:
   - `evals/fixtures/<customer_id>/heldout_payments.csv` (or `.xlsx`) with a
     `case_id` column and the customer's own column headers.
   - `evals/fixtures/<customer_id>/labels.json` mapping `case_id` to the
     expected invoice number, or `null` when no match is correct.
6. Run `python adapter.py eval --customer customer-c`. It must exit 0.
7. Add seed invoices to `mock_netsuite/invoices.json` for local dry runs.
8. Start it: add a compose service or run
   `docker compose run --rm adapter daemon --customer customer-c`.
9. Watch the first run in the logs and read
   `reports/latest_customer-c.json`.

## 6. Operations

### Reports and logs

- Every reconcile writes `reports/reconciliation_<config>_<UTC>.json` and
  `reports/latest_<config>.json` with `summary` (`matched`, `unmatched`,
  `exceptions`, `duplicates`, `rejected`), per-payment detail, DLQ state and
  cumulative totals.
- Logs are JSON lines on stdout with `event`, `customer_id`, `payment_id` and
  other fields. Example events: `ingest.payment`, `ingest.duplicate`,
  `match.matched`, `match.unmatched`, `writeback.applied`, `exception.created`,
  `erp.retry`.

### Dead-letter queue (unmatched payments)

- Table: `unmatched_payments` in `DB_PATH`.
- `status`: `open` (attempts < `max_match_attempts`), `dead_letter` (threshold
  reached), `recovered` (later matched).
- Every `match` and `reconcile` run retries the DLQ and increments `attempts`.
- Recovery: fix the root cause (add the missing invoice, correct master data,
  add a remittance regex to the config), then run
  `python adapter.py match --customer customer-a` and
  `python adapter.py reconcile --customer customer-a --write-back`.
  With the mock ERP, add the invoice to the JSON store (`MOCK_NETSUITE_DATA`)
  or restart with an updated seed.
- Inspect:
  ```bash
  sqlite3 /state/adapter.sqlite "SELECT payment_id, status, attempts, reason FROM unmatched_payments;"
  ```

### Retry behaviour

- NetSuite HTTP and SFTP calls retry on HTTP 429, 5xx and network errors: up to
  4 attempts, exponential backoff 0.5s, 1s, 2s (max 8s, 10% jitter).
- 4xx other than 429 fail at once (no retry).
- Slack posts retry the same way. A failed notification never stops a run.

### Tests

```bash
.venv/bin/python -m pytest evals -q
```

15 tests: config validation, schema validation, XLSX + CSV parsing, duplicate
detection, all three match strategies, tolerance per customer, DLQ + recovery,
write-back + exceptions, eval gates for both customers, retry/backoff, CLI
end-to-end.

## 7. Rollback

The adapter is additive: it reads files and calls the ERP API. Rollback is
safe and fast.

1. **Stop the scheduler** (choose one):
   ```bash
   docker compose down                      # stops adapter, keeps state volume
   docker compose stop adapter              # keep mock-netsuite profile if used
   ```
2. **Roll back the image** (if the new build is bad):
   ```bash
   docker compose down
   # edit docker-compose.yml or checkout the previous tag/commit
   git checkout <previous-commit> -- adapter.py src config docker-compose.yml Dockerfile
   docker compose up --build -d
   ```
3. **Stop write-back only** (keep ingest and matching running read-only):
   ```yaml
   command: ["daemon", "--customer", "customer-a", "--run-now", "--no-write-back"]
   ```
4. **Undo ERP writes made by this adapter (mock/simulated ERP):**
   - Applications made are listed in the `write_backs` table and in
     `MOCK_NETSUITE_DATA` under `applications`. In the mock store, restore the
     previous `mock_netsuite.json` (or delete `applications`, reset invoice
     `balance_due` / `status`) and restart.
   - In real NetSuite, delete the payment applications by `payment_id` /
     `memo` in the NetSuite UI or API; this adapter does not call a delete
     endpoint.
   - Exception records are in `exceptions` in the mock store (ids `EXC-*`).
5. **Reset local state** (last resort, loses history):
   ```bash
   docker compose down -v     # removes adapter_state volume
   ```
   Processed files are then read again; ERP-side idempotency (`payment_id`)
   prevents double applications.
6. **Config rollback:** configs are versioned in git. Restore the previous YAML
   and restart, or wait one cycle (the daemon re-reads YAML every run).

Validate after rollback:

```bash
docker compose run --rm adapter config-validate --customer customer-a
docker compose run --rm adapter eval --customer customer-a
```

## 8. Security notes

- No secrets in code, YAML, git or the image. `.env` is git-ignored.
- SFTP access is read-only: files are opened for reading only; nothing is
  written or deleted on the SFTP server.
- Container runs as a non-root user; `/data` mount is read-only.
- Logs do not print secrets. Do not set `LOG_LEVEL=DEBUG` in production.
- Before production SFTP: replace `AutoAddPolicy` in
  `src/cash_adapter/sources.py` with a pinned known-hosts file.
