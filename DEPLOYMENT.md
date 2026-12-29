# Deployment Runbook

Audience: the embedded engineer or the customer's IT admin who deploys and
operates the adapter.

## 1. Prerequisites

- Docker Engine 24+ with Compose v2.24+ (for `docker compose up`; the compose
  file uses the `env_file` long syntax with `required: false`), or
- Python 3.11+ and `pip` (for local runs and tests).
- Read-only SFTP access to the payment drop folder:
  host, port, username, either password or private key, and the server host
  key (fingerprint confirmed with the customer's IT).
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
| `SFTP_HOST` | yes | both configs | SFTP host. `local` reads a local folder (demo); if local mode has no matching file, it falls back to the tracked `data/sample_payment.csv` |
| `SFTP_LOCAL_DIR` | local mode | `sources.py` | root folder for `SFTP_HOST=local`; files are read from `<root>/<sftp_directory>` |
| `SFTP_PORT` | no (22) | `sources.py` | SFTP port |
| `SFTP_USERNAME` / `SFTP_PASSWORD` | remote SFTP | `sources.py` | SFTP login |
| `SFTP_PRIVATE_KEY_PATH` | remote SFTP (alt.) | `sources.py` | path to private key inside the container |
| `SFTP_KNOWN_HOSTS_PATH` | yes (remote SFTP) | `sources.py` | path to a known_hosts file inside the container. Remote SFTP refuses to connect without it |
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
| `METRICS_HOST` | no (`127.0.0.1`; image `0.0.0.0`) | daemon | bind address for `/health` and `/metrics` |
| `METRICS_PORT` | no (`9090`) | daemon, Dockerfile | port for `/health` and `/metrics` |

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
   without a restart. The container uses UTC, so schedule times are UTC.
4. The daemon serves `GET /health` and `GET /metrics` on port 9090 and compose
   publishes that port. The image `HEALTHCHECK` calls `/health` every 30s:
   ```bash
   docker compose ps                         # adapter shows healthy
   curl -s http://localhost:9090/health      # {"status": "ok", ...}
   curl -s http://localhost:9090/metrics     # Prometheus text format
   ```
   To keep the endpoint off the network, remove the `ports` entry from
   `docker-compose.yml` or change the host side to `127.0.0.1:9090:9090`.

### Deploy a released image (GitHub Container Registry)

Pushing a release tag (`vX.Y.Z`) runs the CI tests and Docker smoke test. If
they pass, CI publishes the image as:

- `ghcr.io/kshitiz305/cash-app-connector:X.Y.Z` (fixed version)
- `ghcr.io/kshitiz305/cash-app-connector:X.Y` and `:X` (moving minor/major)
- `ghcr.io/kshitiz305/cash-app-connector:latest` (stable releases only)

```bash
git tag v0.1.0
git push origin v0.1.0
```

Tag rules (checked by the `validate-tag` CI job):

- The tag name must be `vMAJOR.MINOR.PATCH` (for example `v0.1.1`). Tags like
  `v0.1`, `v1.2.3-rc1`, `release-1` or `v01.2.3` fail the check and nothing is
  published.
- The tag must point to a commit on `main`.
- That commit must already have a passing CI run on `main`, with a green
  `test` job. Push to `main`, wait for CI, then tag.

If a tag fails a rule, the workflow fails and the `publish` job does not run.
To fix it, delete the bad tag locally and on the remote
(`git push origin :refs/tags/<tag>`), then create the correct tag.

Deploy a fixed version instead of building locally:

```bash
export ADAPTER_IMAGE=ghcr.io/kshitiz305/cash-app-connector:0.1.0
docker compose pull adapter
docker compose up -d --no-build adapter
```

If the package is private, log in first with a GitHub token that has
`read:packages`: `docker login ghcr.io`. To make pulls public, set the package
visibility to Public in the repository's Packages settings.

### Verify a released image (SBOM and signature)

The publish job does three more things for every release tag:

1. It generates a Software Bill of Materials (SBOM) for the image with Syft in
   SPDX JSON format. The SBOM lists every package and its version inside the
   image. It is uploaded as a workflow artifact named `sbom-<tag>` (for
   example `sbom-v0.1.1`).
2. It signs the image digest with cosign, using keyless signing (no key to
   manage). The signature is stored in the registry next to the image.
3. It attaches the SBOM to the image as a signed attestation.

Check a deployed image with cosign (install from
https://docs.sigstore.dev/cosign/system_config/installation/):

```bash
cosign verify \
  --certificate-identity "https://github.com/kshitiz305/cash-app-connector/.github/workflows/ci.yml@refs/tags/v0.1.1" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/kshitiz305/cash-app-connector@sha256:<digest>

cosign verify-attestation \
  --type spdxjson \
  --certificate-identity "https://github.com/kshitiz305/cash-app-connector/.github/workflows/ci.yml@refs/tags/v0.1.1" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/kshitiz305/cash-app-connector@sha256:<digest>
```

Use the tag in the identity that matches the release you verify. To see the
packages in the SBOM:

```bash
cosign download attestation \
  ghcr.io/kshitiz305/cash-app-connector@sha256:<digest> \
  | python3 -c "import sys, json, base64; d = json.load(sys.stdin); print(json.dumps(json.loads(base64.b64decode(d['payload'])), indent=2))"
```

The workflow runs the same `cosign verify` and `cosign verify-attestation`
checks before the job ends, so a release fails if the signature or attestation
is missing. The signature and attestation are stored as their own OCI objects;
they do not change the image tags.

### Real SFTP: host key pinning

The adapter checks the SFTP server host key against a pinned `known_hosts`
file. It rejects an unknown or changed key and does not retry. Unknown keys
and key mismatches fail at once with a config error.

1. Get the server host key on a trusted machine and compare the fingerprint
   with the value from the customer's IT:
   ```bash
   mkdir -p keys
   ssh-keyscan -p 22 -t ed25519 sftp.example.com > keys/known_hosts
   ssh-keygen -lf keys/known_hosts
   ```
   For a port other than 22, use `-p <port>`. `ssh-keyscan` then writes the
   entry as `[sftp.example.com]:<port>`. Keep that format; paramiko needs it
   for non-default ports. You can add more than one key type (for example
   `-t rsa,ecdsa,ed25519`) from trusted sources.
2. Set the SFTP login and the known-hosts path in `.env`:
   ```
   SFTP_HOST=sftp.example.com
   SFTP_PORT=22
   SFTP_USERNAME=ar-drop
   SFTP_PASSWORD=...
   SFTP_KNOWN_HOSTS_PATH=/keys/known_hosts
   ```
   Use `SFTP_PRIVATE_KEY_PATH=/keys/id_ed25519` instead of `SFTP_PASSWORD` if
   the customer uses a key.
3. Bind mount the files read-only in `docker-compose.yml` under the `adapter`
   service:
   ```yaml
   volumes:
     - ./sample_data:/data:ro
     - adapter_state:/state
     - ./keys/known_hosts:/keys/known_hosts:ro
     - ./keys/id_ed25519:/keys/id_ed25519:ro   # only if you use a key
   ```
   Set `SFTP_PRIVATE_KEY_PATH=/keys/id_ed25519` in `.env` when you mount a key.
   The files must be readable by the container user (uid 10001).
4. Recreate the service: `docker compose up -d --build adapter`. The
   `SFTP_LOCAL_DIR: /data` value in compose is unused when `SFTP_HOST` is not
   `local`.

Host key rotation: when the customer rotates the SFTP server key, run
`ssh-keyscan` again, verify the new fingerprint with their IT, replace
`keys/known_hosts`, and restart the adapter. A mismatch stops every run until
the file is updated.

Optional: inspect the simulated ERP API over HTTP:

```bash
docker compose --profile demo up -d mock-netsuite
curl "http://localhost:8100/invoice?customer=bishop-lifting"
curl "http://localhost:8100/exceptions?customer=bishop-lifting"
```

The mock API also accepts `POST /exception/resolve` with `customer_id`,
`exception_id` and `resolution` to close an exception record.

## 4. Local run (no Docker)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
export NETSUITE_REALM_ID=1234567_SB1 SFTP_HOST=local SFTP_LOCAL_DIR=sample_data SAP_ACCOUNT_ID=ACME-PROD-01
.venv/bin/python adapter.py config-validate --customer customer-a
.venv/bin/python adapter.py ingest          --customer customer-a
.venv/bin/python adapter.py match           --customer customer-a
.venv/bin/python adapter.py reconcile       --customer customer-a --write-back
.venv/bin/python adapter.py reconcile       --customer customer-a --dry-run
.venv/bin/python adapter.py eval            --customer customer-a
```

`adapter.py` reads a `.env` file in the repo root if present, but never
overrides variables that are already set.

### Dry run (no ERP writes)

Before the first real write-back, or after a config change, check the plan:

```bash
.venv/bin/python adapter.py reconcile --customer customer-a --dry-run
# In Docker:
docker compose run --rm adapter reconcile --customer customer-a --dry-run
```

`--dry-run` runs ingest, match and write-back planning on a temporary copy of
the database. It changes nothing in the ERP or the live database and sends no
notifications. The JSON output has `dry_run: true` and a `planned` object:

- `invoice_write_backs`: payment-to-invoice applications that would be sent.
- `exceptions_to_create`: exception records that would be opened.
- `exceptions_to_resolve`: open exception records that would be closed.

`write_back.invoices_updated` and `write_back.exceptions_resolved` stay `0`.
The counts `write_back.would_update_invoices`,
`write_back.would_create_exceptions` and
`write_back.would_resolve_exceptions` give the plan size. The report is saved
as `reports/reconciliation_dry_run_<customer>_<UTC>.json` and does not replace
`latest_<customer>.json`. `--dry-run` implies write-back planning, so
`--write-back` is not needed with it.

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
     `fuzzy_name_threshold`, `max_match_attempts`, `remittance_patterns`,
     `allow_multi_invoice` (true/false, default false) and `leftover_action`
     (`dlq` or `exception`, default `dlq`).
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
7. Add seed invoices to `src/mock_netsuite/data.json` for local dry runs.
8. Start it: add a compose service or run
   `docker compose run --rm adapter daemon --customer customer-c`.
9. Watch the first run in the logs and read
   `reports/latest_customer-c.json`.

## 6. Operations

### Health and metrics

- `GET /health` on `METRICS_HOST:METRICS_PORT` (default `127.0.0.1:9090`,
  image `0.0.0.0:9090`) returns JSON: `status`, `customer_id`, `config`,
  `last_run_at`, `last_run_status`. HTTP 200 means the daemon is running.
- `GET /metrics` returns Prometheus text format with `customer_id` and `config`
  labels:
  - `cash_adapter_matched_total` (counter): payments matched across completed
    reconcile runs.
  - `cash_adapter_unmatched_total` (counter): payments sent to the DLQ across
    completed reconcile runs.
  - `cash_adapter_open_dlq` (gauge): DLQ rows with status `open` or
    `dead_letter`.
  - `cash_adapter_writeback_failures_total` (counter): failed ERP write-backs,
    including exception resolve failures. Retried and later applied write-backs
    stay counted once for each failed attempt.
  - `cash_adapter_last_run_timestamp_seconds` (gauge): Unix time of the last
    completed reconcile run, `0` before the first run.
  - `cash_adapter_runs_total` (counter): completed reconcile runs.
- Counters are stored in the `run_stats` table in `DB_PATH`, so they survive a
  restart. Dry runs do not change them.
- Docker marks the container unhealthy when `/health` does not answer. The
  probe is `python -m cash_adapter.healthcheck` with a 3s timeout.
- Alert ideas: `time() - cash_adapter_last_run_timestamp_seconds` above two
  cron periods, `cash_adapter_open_dlq` above the team threshold, or an
  increase in `cash_adapter_writeback_failures_total`.

### Reports and logs

- `adapter.py ingest` writes validated rows to `raw_payments` in
  `data/<config>.db` next to `DB_PATH` (from the repo root:
  `data/customer-a.db`). The unified DB at `DB_PATH` is still used by
  `match`, `reconcile`, and the other commands.
- Every reconcile writes `reports/reconciliation_<config>_<UTC>.json` and
  `reports/latest_<config>.json` with `summary` (`matched`, `unmatched`,
  `leftovers`, `exceptions`, `duplicates`, `rejected`), per-payment detail
  (including `allocations` for multi-invoice payments), DLQ state, leftover
  payments and cumulative totals.
- Logs are JSON lines on stdout with `event`, `customer_id`, `payment_id` and
  other fields. Example events: `ingest.payment`, `ingest.duplicate`,
  `match.matched`, `match.unmatched`, `match.leftover`, `match.leftover_retry`,
  `match.leftover_recovered`, `writeback.applied`, `exception.created`,
  `exception.resolved`, `exception.resolve_error`, `erp.retry`.

### Dead-letter queue (unmatched payments)

- Table: `unmatched_payments` in `DB_PATH`.
- `status`: `open` (attempts < `max_match_attempts`), `dead_letter` (threshold
  reached), `recovered` (later matched), `closed` (closed by an operator after
  review).
- Every `match` and `reconcile` run retries the DLQ (rows in `open` or
  `dead_letter`) and increments `attempts`.
- Leftover amounts of multi-invoice payments have ids `<payment_id>:leftover`.
  With `leftover_action: exception` an exception record is also created; with
  `leftover_action: dlq` the row stays in the DLQ only.
- **Leftover retry.** Each `match` and `reconcile` run also retries leftover
  rows that were already in the DLQ before the run. The retry tries single
  invoice matching only (`exact`, `fuzzy`, `remittance`, never multi-invoice)
  with the leftover amount, payer, date, original notes and invoice refs.
  - If it matches an open invoice, the match is recorded under the original
    `payment_id`, the invoice is written back on reconcile, and the leftover
    row becomes `recovered` with a `resolution` note that names the invoice.
  - If it does not match, `attempts` goes up by 1 and the row becomes
    `dead_letter` at `max_match_attempts`. It is retried again on later runs.
  - A leftover created in the current run is not retried in that same run. It
    starts at `attempts = 1`.
  - When a recovered payment (or leftover) is written back with
    `reconcile --write-back`, the adapter calls `POST /exception/resolve` for
    the matching open ERP exception and marks the local exception row
    `resolved`. If that call fails, the exception stays open and the adapter
    retries it on the next reconcile run. No new exception is created.
- **Inspect open rows.** List open and dead-letter DLQ rows with amount,
  attempts, reason, payer and source file (no SQLite access needed):
  ```bash
  python adapter.py list-dlq --customer customer-a
  python adapter.py list-dlq --customer customer-a --status dead_letter
  ```
  In Docker use `docker compose run --rm adapter list-dlq --customer customer-a`.
  Optional `--status open` or `--status dead_letter` shows only rows with that
  status. Without `--status`, open and dead-letter rows are listed. Recovered
  and closed rows are not listed. Rows with unreadable payloads are still
  listed with `amount_usd: null`.
- **Manual close.** After an operator reviews a leftover or unmatched row
  (write-off, refund, credit note), close it:
  ```bash
  python adapter.py close-dlq --customer customer-a \
    --payment-id '<payment_id>:leftover' --note 'approved write-off, ticket AR-123'
  ```
  In Docker use
  `docker compose run --rm adapter close-dlq --customer customer-a --payment-id ... --note ...`.
  `--payment-id` can be repeated to close several rows. Only `open` and
  `dead_letter` rows can be closed. The command prints JSON with `closed` and
  `failed` lists; exit code 2 means at least one row was not closed. Closed
  rows are not retried and do not create new exceptions. The `--note` is stored
  in the `resolution` column.
- Recovery of a normal unmatched payment: fix the root cause (add the missing
  invoice, correct master data, add a remittance regex to the config), then run
  `python adapter.py match --customer customer-a` and
  `python adapter.py reconcile --customer customer-a --write-back`.
  With the mock ERP, add the invoice to the JSON store (`MOCK_NETSUITE_DATA`)
  or restart with an updated seed.
  - Raw SQL inspection (optional):
  ```bash
  sqlite3 /state/adapter.sqlite "SELECT payment_id, status, attempts, resolution, reason FROM unmatched_payments;"
  ```

### Retry behaviour

- NetSuite HTTP and SFTP calls retry on HTTP 429, 5xx and network errors: up to
  4 attempts, exponential backoff 0.5s, 1s, 2s (max 8s, 10% jitter).
- 4xx other than 429 fail at once (no retry).
- An unknown SFTP host key or a host key mismatch fails at once (no retry).
- Slack posts retry the same way. A failed notification never stops a run.

### Tests

```bash
.venv/bin/python -m pytest evals -q
```

45 tests: config validation, schema validation, XLSX + CSV parsing, duplicate
detection, all three match strategies, multi-invoice allocation and leftover
routing and retry/close, legacy DB migration, tolerance per customer, DLQ +
recovery, `list-dlq` output and unreadable payloads, write-back + exceptions,
ERP exception resolution on recovery and retry after failure, mock seed and
client API, eval gates for both customers, retry/backoff, SFTP known-hosts
pinning, CLI end-to-end, `raw_payments` output from root ingest,
`src/adapter.py` ingest/match/reconcile on the shared database, demo sample
fallback, matching/write-back/ERP failure paths, SFTP error retries, and
Slack/SMTP notification failures.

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
   Processed files are then read again; ERP-side idempotency (`payment_id` +
   `invoice_number`) prevents double applications.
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
- SFTP host key checking is enforced with a pinned known-hosts file
  (`SFTP_KNOWN_HOSTS_PATH`). Keep the file and private key out of git
  (`keys/` is ignored by `.gitignore`), readable only by the deploy user and
  the container user.
- `/health` and `/metrics` expose counts and timestamps only, no secrets or
  payer data. Restrict the published host port, or remove it, when the
  endpoint must not be reachable.
