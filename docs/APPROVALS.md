# Payment approval before ERP application

The sample customers keep legacy CLI posting enabled for **unregistered** payments. For a controlled ledger, enable the customer policy before the first run. Example thresholds in whole USD:

```yaml
approval_policy:
  enabled: true
  auto_exact_below_usd: 500
  dual_approval_at_usd: 10000
```

- At or above $10,000 received, two distinct reviewers must approve the **whole payment**, not individual allocations. This takes precedence over automatic approval.
- Below $500, only a single explicit exact reference with full confidence, no balance difference and no residual qualifies automatically (`required: 0`). Set the cutoff to `0` to disable automatic approval. All other proposals require one reviewer.
- `AR_REQUIRE_REVIEW=1` in the mapping passed to `reconcile` forces human review, even with the policy disabled. It enrolls the customer's existing payments after ingest and before matching, including unmatched payments that might match later. Dry runs enroll only the private snapshot. An ordinary CLI retry on the same ledger cannot drop a hold, lower a registered requirement, or bypass rejection.

## Review API

```python
from cash_adapter import approvals

items = approvals.queue(db_path, customer_id)
item = next(i for i in items if i['status'] == 'pending')
updated = approvals.decide(db_path, customer_id, item['payment_id'],
                           item['version'], authenticated_actor,
                           'approve', 'Verified remittance and invoice balance')
```

Use `reject` to block a proposal. Both actions require a nonblank note. Supply the actor from trusted authentication, not a request field. Actor comparisons ignore case and surrounding spaces. `decide` returns the updated item; invalid or stale actions raise `ValueError`. Refresh before a second vote. The version identifies the proposal, its fingerprint and the decision count. A changed allocation (including recovered leftovers) or stronger requirement creates a fresh proposal on reconciliation; earlier decisions remain visible but do not count. A rejection is final for that proposal and does not release reservations or reverse any previously posted allocations.

Approval does not call the ERP. Run reconciliation with write-back to post approved allocations. `posted` means every allocation has an applied write-back; partial failures retry only outstanding allocations. Exception routing is separate from invoice posting.

## Persistence and limits

Back up the entire SQLite ledger. `approval_holds` records minimum review counts; `approval_proposals` and `approval_decisions` preserve snapshots and human history with triggers blocking ordinary updates and deletes. Automatic approvals are recorded as zero-required proposals, not human votes. SQLite `BEGIN IMMEDIATE` serializes decisions; the pipeline ledger lock serializes matching and posting. This is a local control, not tamper-proof storage or an identity provider. Restrict direct database, configuration and ERP access. A different database does not inherit these controls.
