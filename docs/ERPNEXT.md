# ERPNext sandbox: read open Sales Invoices

This standalone probe uses the [Frappe REST list API](https://docs.frappe.io/framework/user/en/api/rest) and the [ERPNext v15 Sales Invoice fields](https://github.com/frappe/erpnext/blob/version-15/erpnext/accounts/doctype/sales_invoice/sales_invoice.json). It is **not a posting adapter**. No service startup, reconciliation run or test invokes it against a tenant. Tested against a local HTTP simulation only; live compatibility and tenant permissions are unverified.

## Optional live sandbox check

1. Use a sandbox with synthetic data and a dedicated API user restricted to reading Sales Invoice for the intended company/customer. Confirm the host independently: the client enforces HTTPS, not whether the site is a sandbox. Never supply production credentials.
2. Inject `ERPNEXT_API_KEY` and `ERPNEXT_API_SECRET` through your secret manager into the process environment. Do not put them in command arguments or source control. Set `ERPNEXT_SANDBOX_URL` to the trusted site origin, without a path. The token is sent as `Authorization: token <key>:<secret>`. TLS verification is on, redirects are refused, and environment proxies and `.netrc` are ignored.
3. From the repository root with requirements installed, substitute the exact ERPNext customer ID (not display name), company and currency:

```sh
umask 077
export ERPNEXT_SANDBOX_URL=https://sandbox.example.invalid
PYTHONPATH=src .venv/bin/python -m cash_adapter.erpnext --live-sandbox \
  --customer C-7 --company 'Test & Co' --currency USD \
  --output "$HOME/erpnext-seed.json"
```

Optionally append `--draft SI-1 20.00` to the same command. This prints a review-only JSON proposal for one exact invoice, with the proposed amount and remaining balance. It never changes the seed balance or creates a Payment Entry. Unknown references, nonpositive or sub-cent amounts and overallocations fail before file creation. Treat both stdout and the seed as sensitive. Use a new path for every export; existing files are not overwritten.

## Mapping and limits

Only `GET /api/resource/Sales%20Invoice` is used. JSON `filters` select the requested customer, company, currency, submitted documents (`docstatus = 1`) and `outstanding_amount > 0`. Pages use `order_by=name asc`, `limit_page_length=100` and `limit_start` advanced by the returned count until an empty `data` list (1,001 requests maximum). Connect/read timeouts are 5/20 seconds. Permissions may hide rows; pagination is not a transactional snapshot. Use a quiet sandbox and compare counts and balances with ERPNext before review.

The client checks scope again on every row, requires `party_account_currency` to match the requested currency because outstanding balances are denominated in that account, and rejects duplicate IDs or invalid balances. No FX conversion or rounding. `name` maps to both `invoice_id` and `invoice_number`; `customer_name` is preserved and `outstanding_amount` becomes a positive two-decimal `balance_due` string. Each row has `status=open`. The output contains `invoices` keyed by the exact customer ID, plus empty `applications` and `exceptions`.

## Isolated local reconciliation

Use a fresh mock state path for each company/customer/currency snapshot; existing mock state takes precedence over seed rows. Keep it separate from the normal adapter state. For example, check the imported invoices locally:

```sh
PYTHONPATH=src .venv/bin/python - <<'PY'
from pathlib import Path
from cash_adapter.erp import MockNetSuiteClient
home = Path.home()
client = MockNetSuiteClient(home / 'erpnext-review-state.json', home / 'erpnext-seed.json')
print(len(client.get_open_invoices('C-7')))
PY
```

Run `.venv/bin/python -m pytest -q evals/test_erpnext.py` for offline coverage. Tests route prepared requests to a loopback HTTP server with synthetic credentials and load the result through the project's mock client. They do not exercise live TLS or authentication.
