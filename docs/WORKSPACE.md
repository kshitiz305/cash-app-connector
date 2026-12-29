# Ledgerline | local review workspace

Use synthetic or de-identified data only. Run from a source checkout with Python 3.11 or 3.12. Install `tesseract-ocr` on the host for scanned documents. The default Docker service remains the CLI daemon.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PYTHONPATH=src .venv/bin/python -m cash_adapter.workspace
```

Open http://127.0.0.1:8040 and enter the token printed in your private terminal. The server generates a new token on each launch unless `AR_USERS` is set. For a two-person demonstration, set `AR_USERS` to a JSON object mapping distinct reviewer names to separate random tokens (at least 32 ASCII characters). Provision these privately, not through source control. Sign out between reviewers. Two tokens held by one person simulate a workflow, not real separation of duties.

## Five-minute walkthrough

1. Load the sample once. Six payments total $31,397.77. The initial allocation is $29,930, with $1,467.77 remaining across three exceptions. No simulator posting has occurred. Loading again or posting runs reconciliation and can increase retry counts.
2. Select the $8,420 payment. **Explain match** shows the $8,400 allocation and $20 residual. Upload text containing `BL-1002` under Remittance; inspect the linked snippet on the payment. Reference overlap does not prove payer identity. Keep the original separately. [OCR, attachments and optional read-only IMAP](REMITTANCE.md).
3. Enter a decision reason. Approve a payment below $10,000, then post to the mock ERP. The $12,500 payment requires two reviewers. [Policy and decision history](APPROVALS.md). Posting also processes simulator exceptions. An alternative split saves a separate, amount-checked draft only. It does not validate ERP balances, replace an allocation, release reservations or authorize posting. Reject an incorrect proposal instead of approving it.
4. Inspect exception age (calendar days since payment, not invoice delinquency) and collection status. Collections covers ledger allocations, not the entire invoice book. No reminders go out. Upload `sample_data/shadow/history.csv` under Shadow comparison. [Comparison and dispute hold semantics](SHADOW.md).
5. Import CSV accepts UTF-8 headers. Map columns to the required fields; leave invoice values blank when missing. Always map currency and transaction ID if supplied; missing currency means USD. Review rejection counts. Mapping applies to this upload only. Use customer YAML for persistent mappings.

## Boundaries

- Single local customer A, one process, 5 MiB per upload. Do not expose the service publicly. Tokens are not SSO; all authenticated reviewers have the same capabilities. Files in `data/ar-workspace/` include a SQLite ledger, evidence snippets, history, reports and simulated ERP state. There is no automatic retention cleanup or application-level encryption. Use a protected filesystem.
- Explanations use rules by default. Optionally set `AR_MODEL` to an installed Ollama model. The local endpoint receives derived matching facts including amounts and references, not the raw upload. Treat its draft as untrusted; decisions do not depend on it. An unavailable model falls back to the rules.
- The workspace never selects the live ERP. [ERPNext invoice export](ERPNEXT.md) is a separate read-only command, not synchronized into this sandbox. Verify provider behavior and controls against authorized test accounts before any live deployment.
