"""Local Frappe contract only; never use a tenant or real credentials."""
import json
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from cash_adapter.erp import MockNetSuiteClient

ROW = dict(name='SI-1', customer='C-7', company='Test & Co', customer_name='Alice',
           currency='USD', party_account_currency='USD', docstatus=1, outstanding_amount=42.5)
ARGS = ['--live-sandbox', '--customer', 'C-7', '--company', 'Test & Co', '--currency', 'USD']


@pytest.fixture
def frappe(monkeypatch):
    monkeypatch.setenv('ERPNEXT_SANDBOX_URL', 'https://sandbox.invalid/')
    monkeypatch.setenv('ERPNEXT_API_KEY', 'testkey')
    monkeypatch.setenv('ERPNEXT_API_SECRET', 'testsecret')
    calls = []
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            calls.append((url.path, self.headers['Authorization'], parse_qs(url.query)))
            status, body = responses.pop(0)
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    send = requests.adapters.HTTPAdapter.send

    def loopback(self, request, **kwargs):
        assert request.method == 'GET' and kwargs['verify'] and kwargs['timeout']
        assert request.url.startswith('https://sandbox.invalid/')
        request.url = request.url.replace('https://sandbox.invalid/', f'http://127.0.0.1:{server.server_port}/')
        kwargs['proxies'] = {}
        return send(self, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', loopback)
    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield calls, responses
        finally:
            server.shutdown()
            thread.join()


def test_sandbox_export_seeds_real_mock_client(frappe, tmp_path):
    from cash_adapter import erpnext
    calls, responses = frappe
    responses.extend([(200, {'data': [ROW]}), (200, {'data': []})])
    seed = tmp_path / 'seed.json'
    erpnext.main(ARGS + ['--output', str(seed)])
    assert [q['limit_start'] for _, _, q in calls] == [['0'], ['1']]
    for path, auth, query in calls:
        assert path == '/api/resource/Sales%20Invoice'
        assert auth == 'token testkey:testsecret'
        assert set(json.loads(query['fields'][0])) == set(ROW)
        assert query['order_by'] == ['name asc'] and int(query['limit_page_length'][0]) > 0
        assert sorted(json.loads(query['filters'][0])) == sorted([
            ['customer', '=', 'C-7'], ['company', '=', 'Test & Co'], ['currency', '=', 'USD'],
            ['docstatus', '=', 1], ['outstanding_amount', '>', 0]])
    client = MockNetSuiteClient(tmp_path / 'state.json', seed)
    invoice, = client.get_open_invoices('C-7')
    assert invoice.invoice_id == invoice.invoice_number == 'SI-1'
    assert invoice.balance_due == Decimal('42.50') and invoice.customer_name == 'Alice'
    assert client.get_open_invoices('C-8') == []
    assert seed.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('change', [dict(customer='C-8'), dict(company='Other'), dict(currency='EUR'),
                                    dict(party_account_currency='EUR'), dict(docstatus=0), dict(name=''),
                                    dict(outstanding_amount='0.001'), dict(outstanding_amount=0),
                                    dict(outstanding_amount='NaN'), dict(customer_name=None), {}])
def test_bad_or_repeated_second_page_aborts(frappe, tmp_path, change):
    from cash_adapter import erpnext
    _, responses = frappe
    responses.extend([(200, {'data': [ROW]}), (200, {'data': [dict(ROW, name='SI-2') | change if change else ROW]}),
                      (200, {'data': []})])
    seed = tmp_path / 'seed.json'
    with pytest.raises(SystemExit, match='2'):
        erpnext.main(ARGS + ['--output', str(seed)])
    assert not seed.exists()


@pytest.mark.parametrize('response', [(403, {'exc': 'testsecret'}), (302, {}), (200, {}),
                                      (200, {'data': None}), (200, {'data': [], 'exc': 'testsecret'})])
def test_http_errors_redacted(frappe, tmp_path, response, capsys):
    from cash_adapter import erpnext
    calls, responses = frappe
    responses.append(response)
    seed = tmp_path / 'seed.json'
    with pytest.raises(SystemExit, match='2'):
        erpnext.main(ARGS + ['--output', str(seed)])
    assert len(calls) == 1 and not seed.exists()
    assert 'testsecret' not in capsys.readouterr().err


@pytest.mark.parametrize('setting,value', [('ERPNEXT_SANDBOX_URL', 'http://sandbox.invalid'),
                                         ('ERPNEXT_SANDBOX_URL', 'https://user@sandbox.invalid'),
                                         ('ERPNEXT_SANDBOX_URL', 'https://sandbox.invalid/path'),
                                         ('ERPNEXT_API_KEY', ''), ('ERPNEXT_API_SECRET', '')])
def test_configuration_rejected_before_network(frappe, tmp_path, monkeypatch, setting, value):
    from cash_adapter import erpnext
    monkeypatch.setenv(setting, value)
    with pytest.raises(SystemExit, match='2'):
        erpnext.main(ARGS + ['--output', str(tmp_path / 'seed.json')])
    assert not frappe[0]


def test_opt_in_required(frappe, tmp_path):
    from cash_adapter import erpnext
    with pytest.raises(SystemExit, match='2'):
        erpnext.main(ARGS[1:] + ['--output', str(tmp_path / 'seed.json')])
    assert not frappe[0]


@pytest.mark.parametrize('ref,amount', [('SI-1', '20.00'), ('SI-2', '1'), ('SI-1', '42.51'), ('SI-1', '-2')])
def test_review_draft_never_applies(frappe, tmp_path, capsys, ref, amount):
    from cash_adapter import erpnext
    calls, responses = frappe
    responses.extend([(200, {'data': [ROW]}), (200, {'data': []})])
    seed = tmp_path / 'seed.json'
    args = ARGS + ['--output', str(seed), '--draft', ref, amount]
    if amount == '20.00':
        erpnext.main(args)
        draft = json.loads(capsys.readouterr().out)
        assert draft == dict(status='review_only', customer='C-7', company='Test & Co', currency='USD',
                             invoice_number='SI-1', amount='20.00', remaining='22.50')
        data = json.loads(seed.read_text())
        assert not data['applications'] and data['invoices']['C-7'][0]['balance_due'] == '42.50'
    else:
        with pytest.raises(SystemExit, match='2'):
            erpnext.main(args)
        assert not seed.exists()
    assert len(calls) == 2
