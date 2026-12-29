from decimal import Decimal
import pytest
from cash_adapter import schema


def test_exact_input():
    row = dict(paid_at='2026-01-01', amount_usd='0.10', payer_name='A')
    parsed, errors = schema.validate_record(row)
    assert isinstance(parsed['amount_usd'], Decimal)
    for invalid in ['NaN', 'Infinity', '0.005', '1,2', '1e999', '1 2']:
        assert schema.parse_amount(invalid) is None
    assert schema.validate_record(dict(row, currency='EUR'))[1]
    assert schema.Money(Decimal('1.234'), 'KWD').minor_units == 1234
    with pytest.raises(ValueError):
        schema.Money(Decimal('1.23'), 'JPY')

def test_transaction_identity():
    row = dict(paid_at='2026-01-01', amount_usd='10', payer_name='A')
    def key(**kwargs):
        return schema.make_payment_id('a', schema.validate_record(dict(row, **kwargs))[0])
    assert key(transaction_id='a') != key(transaction_id='b')
    assert key(transaction_id='a') == key(transaction_id='a', notes='amended')

def test_enforce_conservation():
    from cash_adapter import pipeline
    from types import SimpleNamespace as Obj
    bad = Obj(matched=True, allocations=[Obj(amount_applied=Decimal('10.00'))], leftover=0)
    with pytest.raises(ValueError, match='conservation'):
        pipeline.check_allocation(Decimal('10.01'), bad)

def test_shared_ledger_serializes_workers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from cash_adapter import pipeline
    ledger = tmp_path / 'db.sqlite'
    waiting, entered = Event(), Event()
    def second():
        waiting.set()
        with pipeline.ledger_lock(ledger):
            entered.set()
    with ThreadPoolExecutor() as executor:
        with pipeline.ledger_lock(ledger):
            worker = executor.submit(second)
            assert waiting.wait(2)
            assert not entered.wait(.1)
        worker.result(timeout=3)
    assert entered.is_set()

def test_fixture_financial_gates(tmp_path):
    from cash_adapter.pipeline import eval_run, REPO_ROOT
    from cash_adapter.config import load_config
    cfg = load_config(REPO_ROOT / 'config/customer-a.yaml', {'NETSUITE_REALM_ID':'test','SFTP_HOST':'local'})
    report = eval_run(cfg, {}, 'customer-a', report_path=tmp_path/'report.json')
    assert report['financial']['allocation_accuracy'] == 1
    assert report['financial']['conservation_violations'] == 0

def test_daemon_requires_opt_in():
    from cash_adapter.daemon import run_daemon
    from inspect import signature
    assert signature(run_daemon).parameters['write_back'].default is False

def test_concurrent_unposted_allocations(tmp_path):
    from cash_adapter.pipeline import reconcile, REPO_ROOT, RawFile
    from cash_adapter.config import load_config
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    env = dict(NETSUITE_REALM_ID='test', SFTP_HOST='local', NETSUITE_MODE='mock',
               DB_PATH=str(tmp_path/'state.db'), MOCK_NETSUITE_DATA=str(tmp_path/'erp.json'),
               REPORTS_DIR=str(tmp_path))
    cfg = load_config(REPO_ROOT / 'config/customer-a.yaml', env)
    barrier = Barrier(2)
    def process(n):
        content = ('payment_date,amount,customer_name,invoice_reference,payment_method,remittance_notes\n'
                   f'2026-01-0{n},12500,Bishop Lifting Products,BL-1001,ACH,payment {n}\n')
        barrier.wait(timeout=5)
        return reconcile(cfg, env, 'customer-a', files=[RawFile(f'payment_{n}.csv', content.encode())])
    with ThreadPoolExecutor(2) as pool:
        reports = list(pool.map(process, (1,2)))
    assert sum(x['summary']['matched'] for x in reports) == 1
    assert sum(x['summary']['unmatched'] for x in reports) == 1
    posted = reconcile(cfg, env, 'customer-a', files=[], write_back=True)
    assert posted['write_back']['invoices_updated'] == 1
    assert reconcile(cfg, env, 'customer-a', files=[], write_back=True)['write_back']['invoices_updated'] == 0

def test_preview_never_migrates_original(tmp_path):
    import sqlite3
    from cash_adapter.pipeline import reconcile, REPO_ROOT
    from cash_adapter.config import load_config
    ledger = tmp_path / 'prior.db'
    with sqlite3.connect(ledger) as db:
        db.execute('CREATE TABLE untouched (id INTEGER)')
    before = ledger.read_bytes()
    env = dict(NETSUITE_REALM_ID='test', SFTP_HOST='local', NETSUITE_MODE='mock',
               DB_PATH=str(ledger), MOCK_NETSUITE_DATA=str(tmp_path/'mock.json'), REPORTS_DIR=str(tmp_path))
    cfg = load_config(REPO_ROOT / 'config/customer-a.yaml', env)
    reconcile(cfg, env, 'customer-a', dry_run=True, files=[])
    assert ledger.read_bytes() == before
