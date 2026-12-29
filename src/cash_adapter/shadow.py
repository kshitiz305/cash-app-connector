"""Offline comparisons and collection holds; never initialize or migrate a ledger."""
import argparse
import csv
import io
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from .schema import parse_amount


def _snapshot(db_path, customer_id):
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute('BEGIN')
        payments = dict(db.execute(
            'SELECT payment_id, amount_usd_cents FROM payments WHERE customer_id=? ORDER BY payment_id',
            (customer_id,)))
        allocations = db.execute("""
            SELECT m.payment_id, m.invoice_number, m.amount_applied_cents,
                   w.status, w.invoice_status, m.difference_cents
            FROM matches m LEFT JOIN write_backs w USING(customer_id, payment_id, invoice_number)
            WHERE m.customer_id=? ORDER BY m.payment_id, m.invoice_number
        """, (customer_id,)).fetchall()
    return payments, allocations


def _history(data):
    reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
    fields = ['payment_id', 'invoice_number', 'amount_applied']
    if sorted(reader.fieldnames or []) != sorted(fields):
        raise ValueError('Expected columns: ' + ','.join(fields))
    for row in reader:
        pid, inv, raw = [(row[k] or '').strip() for k in fields]
        amount = parse_amount(raw)
        if None in row or not pid or not inv or amount is None or amount <= 0:
            raise ValueError(f'Invalid allocation on line {reader.line_num}')
        yield pid, inv, int(amount * 100)


def compare(db_path, customer_id, data: bytes) -> dict:
    payments, allocations = _snapshot(db_path, customer_id)
    actual = defaultdict(dict)
    for pid, inv, cents, *_ in allocations:
        actual[pid][inv] = cents
        payments[pid] -= cents
    history = defaultdict(dict)
    rows = []

    def record(status, pid, inv, expected, adapter_inv, applied):
        rows.append(dict(payment_id=pid, invoice_number=inv, historical_cents=expected,
                         adapter_invoice_number=adapter_inv, adapter_cents=applied, status=status))

    for pid, inv, expected in _history(data):
        if inv in history[pid]:
            record('duplicate', pid, inv, expected, None, None)
        else:
            history[pid][inv] = expected
    for pid in sorted(history.keys() | actual.keys()):
        old, new = history[pid], actual[pid]
        for inv in sorted(old.keys() & new.keys()):
            status = 'match' if old[inv] == new[inv] else 'wrong_allocation'
            record(status, pid, inv, old[inv], inv, new[inv])
        missing = sorted(old.keys() - new.keys())
        extra = sorted(new.keys() - old.keys())
        # Never guess pairings between multiple unmatched split lines.
        if len(missing) == len(extra) == 1:
            record('wrong_invoice', pid, missing[0], old[missing[0]], extra[0], new[extra[0]])
        else:
            for inv in missing:
                record('missing_adapter', pid, inv, old[inv], None, None)
            for inv in extra:
                record('missing_history', pid, None, None, inv, new[inv])
    residuals = {pid: value for pid, value in payments.items() if value > 0}
    return dict(customer_id=customer_id, rows=rows, counts=dict(Counter(r['status'] for r in rows)),
                historical_cents=sum(sum(v.values()) for v in history.values()),
                adapter_cents=sum(sum(v.values()) for v in actual.values()),
                overapplied_cents=sum(-v for v in payments.values() if v < 0),
                unapplied_by_payment=residuals, unapplied_cents=sum(residuals.values()))

def collections(db_path, customer_id, disputes=()) -> list[dict]:
    """Assess only known invoice allocations. No status authorizes outreach."""
    _, allocations = _snapshot(db_path, customer_id)
    grouped = defaultdict(list)
    for _, inv, cents, status, invoice_status, difference in allocations:
        grouped[inv].append((cents, status == 'applied', (invoice_status or '').lower(), difference))
    if isinstance(disputes, str):
        disputes = [disputes]
    holds = {inv.strip() for inv in disputes}
    results = []
    for inv, lines in sorted(grouped.items()):
        confirmed = sum(cents for cents, applied, _, _ in lines if applied)
        pending = sum(cents for cents, applied, _, _ in lines if not applied)
        if inv in holds:
            status, reason = 'dispute_hold', 'Dispute reported; hold collection activity.'
        elif any(not applied for _, applied, _, _ in lines):
            status, reason = 'pending', 'At least one allocation lacks an applied write-back.'
        elif any(diff < 0 or state in {'partial', 'partially_paid'} for _, _, state, diff in lines):
            status, reason = 'partial', 'Partial payment evidence; verify the current ERP balance.'
        elif confirmed > 0 and all(state == 'paid' for _, _, state, _ in lines):
            status, reason = 'paid', 'All applied write-backs explicitly report the invoice paid.'
        else:
            status, reason = 'balance_unknown', 'Application alone does not confirm a zero balance.'
        results.append(dict(invoice_number=inv, confirmed_cents=confirmed, pending_cents=pending,
                            status=status, reason=reason))
    return results

def _safe(value):
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('compare', 'collections'):
        cmd = commands.add_parser(action)
        cmd.add_argument('db_path')
        cmd.add_argument('customer_id')
        if action == 'compare':
            cmd.add_argument('history', type=Path)
            cmd.add_argument('--csv', action='store_true', help='Output allocation rows only')
        else:
            cmd.add_argument('--dispute', action='append', default=[], metavar='INVOICE')
    args = parser.parse_args(argv)
    try:
        if args.action == 'collections':
            result = collections(args.db_path, args.customer_id, args.dispute)
        else:
            result = compare(args.db_path, args.customer_id, args.history.read_bytes())
            if args.csv:
                writer = csv.writer(sys.stdout)
                fields = ['payment_id', 'invoice_number', 'historical_cents',
                          'adapter_invoice_number', 'adapter_cents', 'status']
                writer.writerow(fields)
                for row in result['rows']:
                    writer.writerow(_safe(row[field]) for field in fields)
                return
    except (OSError, ValueError, sqlite3.Error, csv.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()