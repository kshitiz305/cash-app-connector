"""Opt-in, read-only ERPNext sandbox export. No pipeline or posting hooks."""
from __future__ import annotations

import argparse
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import requests

from mock_netsuite.netsuite_client import InvalidPayment, exact_money

FIELDS = ['name', 'customer', 'customer_name', 'company', 'currency',
          'party_account_currency', 'docstatus', 'outstanding_amount']


class ProbeError(Exception):
    """Safe CLI diagnostic, excluding server content and credentials."""


def _read(session, url, scope):
    filters = [[key, '=', value] for key, value in scope.items()]
    filters.append(['outstanding_amount', '>', 0])
    invoices = []
    seen = set()
    for _ in range(1001):
        response = session.get(url + '/api/resource/Sales%20Invoice', params={
            'fields': json.dumps(FIELDS), 'filters': json.dumps(filters),
            'order_by': 'name asc', 'limit_start': len(invoices), 'limit_page_length': 100,
        }, timeout=(5, 20), allow_redirects=False)
        if response.status_code != 200:
            raise ProbeError(f'ERPNext HTTP {response.status_code}')
        payload = response.json(parse_float=Decimal)
        if not isinstance(payload, dict) or 'exc' in payload or not isinstance(payload.get('data'), list):
            raise ProbeError('Invalid ERPNext list response')
        rows = payload['data']
        if not rows:
            return invoices
        for row in rows:
            if (not isinstance(row, dict) or any(row.get(k) != v for k, v in scope.items())
                    or type(row.get('docstatus')) is not int
                    or row.get('party_account_currency') != scope['currency']):
                raise ProbeError('Unexpected invoice scope or account currency')
            for field in ('name', 'customer_name'):
                if not isinstance(row.get(field), str) or not row[field].strip():
                    raise ProbeError('Missing invoice or customer name')
            if row['name'] in seen:
                raise ProbeError('Duplicate invoice; check pagination or concurrent changes')
            seen.add(row['name'])
            amount = exact_money(row['outstanding_amount'], positive=True)
            invoices.append(dict(invoice_id=row['name'], invoice_number=row['name'],
                                 balance_due=str(amount), customer_name=row['customer_name'],
                                 currency=row['currency'], status='open'))
    raise ProbeError('Sandbox page limit reached')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--live-sandbox', action='store_true', required=True)
    parser.add_argument('--customer', required=True)
    parser.add_argument('--company', required=True)
    parser.add_argument('--currency', required=True)
    parser.add_argument('--draft', nargs=2, metavar=('INVOICE', 'AMOUNT'),
                        help='Print one review-only allocation to stdout; never post')
    parser.add_argument('--output', type=Path, required=True, help='New local mock seed file')
    args = parser.parse_args(argv)
    scope = dict(customer=args.customer, company=args.company, currency=args.currency, docstatus=1)
    if not args.customer.strip() or not args.company.strip() or not re.fullmatch('[A-Z]{3}', args.currency):
        parser.error('Specify customer, company and uppercase three-letter currency')
    url = os.getenv('ERPNEXT_SANDBOX_URL', '').rstrip('/')
    key = os.getenv('ERPNEXT_API_KEY', '')
    secret = os.getenv('ERPNEXT_API_SECRET', '')
    if not key.strip() or not secret.strip():
        parser.error('Set ERPNEXT_API_KEY and ERPNEXT_API_SECRET')
    try:
        origin = urlsplit(url)
        if (origin.scheme != 'https' or not origin.hostname or origin.username is not None
                or origin.path or origin.query or origin.fragment or '\\' in url):
            parser.error('ERPNEXT_SANDBOX_URL must be an HTTPS origin')
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update(Authorization=f'token {key}:{secret}', Accept='application/json')
            invoices = _read(session, url, scope)
        if args.draft:
            ref, raw = args.draft
            amount = exact_money(raw, positive=True)
            balance = next((Decimal(i['balance_due']) for i in invoices if i['invoice_number'] == ref), None)
            if balance is None or amount > balance:
                raise ProbeError('Unknown invoice or allocation exceeds balance')
            draft = dict(status='review_only', customer=args.customer, company=args.company,
                         currency=args.currency, invoice_number=ref, amount=str(amount),
                         remaining=str(balance - amount))
        with open(args.output, 'x', encoding='utf-8', opener=lambda p, f: os.open(p, f, 0o600)) as out:
            json.dump({'invoices': {args.customer: invoices}, 'applications': [], 'exceptions': []}, out, indent=2)
        if args.draft:
            print(json.dumps(draft))
    except ProbeError as exc:
        parser.error(str(exc))
    except requests.RequestException:
        parser.error('ERPNext request or JSON decoding failed')
    except (InvalidPayment, KeyError, ValueError):
        parser.error('Invalid sandbox URL, invoice data or monetary precision')
    except OSError:
        parser.error('Cannot create output; choose a new writable path')


if __name__ == '__main__':
    main()
