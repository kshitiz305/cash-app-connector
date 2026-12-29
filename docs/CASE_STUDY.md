# Demonstration: accounting for overpayments before month-close

This independent project uses synthetic invoices and a simulated ERP. Customer labels are examples and do not imply an engagement.

The sample manufacturer receives a $8,420 payment for an $8,400 invoice and a $6,000 transfer referencing $5,000 and $330 invoices. Treating small differences as automatic write-offs would hide $20. Applying the entire first payment would overstate the invoice settlement.

The adapter caps allocations at the open balance and records both excess amounts ($20 and $670) separately. The unresolved $777.77 transfer stays in review. The operator can preview write-back, inspect the queue, and replay the file without posting the same allocations twice.

Run the README local demo with `NETSUITE_MODE=mock` on a fresh isolated ledger, starting with `reconcile --dry-run`. Inspect `planned`, then use `reconcile --write-back` twice. Compare invoice balances and write counts. These are fixture outcomes, not customer savings or deployment metrics.
