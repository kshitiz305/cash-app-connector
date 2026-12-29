import json
import sqlite3

import pytest

from cash_adapter.storage import Storage

HEADER = b"payment_id,invoice_number,amount_applied\n"


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "a #1.db"
    Storage(path).close()
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO payments VALUES (?,?,NULL,'',?,'',?,NULL,NULL,'matched','','')",
                       [('p','a',1000,None), ('q','a',500,'C'), ('z','b',300,'D')])
        db.executemany("INSERT INTO matches VALUES (?,?,?,NULL,'exact',1,?,0,'')",
                       [('p','a','A',100), ('p','a','B',800), ('z','b','D',300)])
    return path


def test_split_and_unapplied(ledger):
    from cash_adapter.shadow import compare
    before = ledger.read_bytes()
    report = compare(ledger, 'a', HEADER + b'p,A,1.00\np,B,8\n')
    assert report['counts'] == {'match': 2}
    assert report['unapplied_cents'] == 600
    assert report['unapplied_by_payment'] == {'p': 100, 'q': 500}
    json.dumps(report, allow_nan=False)
    assert ledger.read_bytes() == before

def test_variances(ledger):
    from cash_adapter.shadow import compare
    report = compare(ledger, 'a', HEADER + b'p,A,2\np,A,2\np,X,8\nunknown,I,4\n')
    assert report['counts'] == {'wrong_allocation': 1, 'duplicate': 1, 'wrong_invoice': 1,
                                 'missing_adapter': 1}
    wrong = next(r for r in report['rows'] if r['status'] == 'wrong_invoice')
    assert wrong['adapter_invoice_number'] == 'B'
    assert report['historical_cents'] == 1400
    assert report['adapter_cents'] == 900
    assert compare(ledger, 'a', HEADER)['counts'] == {'missing_history': 2}


@pytest.mark.parametrize('data', [b'bad', HEADER + b'p,A,NaN', HEADER + b'p,,2',
                                  HEADER + b'p,A,0.001', HEADER + b'p,A', HEADER + b'p,A,-5'])
def test_invalid_history(ledger, data):
    from cash_adapter.shadow import compare
    with pytest.raises(ValueError):
        compare(ledger, 'a', data)

def test_collection_evidence(ledger):
    from cash_adapter.shadow import collections
    with sqlite3.connect(ledger) as db:
        db.executemany("INSERT INTO write_backs VALUES ('p','a',?,?,'ref','',?,NULL)",
                       [('A','payment_applied','applied'), ('B','paid','pending')])
        db.execute("UPDATE matches SET difference_cents=-10 WHERE invoice_number='A'")
    def states(**kw):
        return {r['invoice_number']: r for r in collections(ledger, 'a', **kw)}
    results = states()
    assert set(results) == {'A', 'B'}
    assert results['A']['status'] == 'partial'
    assert results['A']['confirmed_cents'] == 100
    assert results['B']['status'] == 'pending'
    assert results['B']['pending_cents'] == 800
    with sqlite3.connect(ledger) as db:
        db.execute("UPDATE write_backs SET status='applied'")
        db.execute('UPDATE matches SET difference_cents=0')
    assert states()['A']['status'] == 'balance_unknown'
    assert states()['B']['status'] == 'paid'
    assert states(disputes={'B'})['B']['status'] == 'dispute_hold'
    assert all(r['reason'] for r in results.values())

def test_report_cli(ledger, tmp_path, capsys):
    from cash_adapter.shadow import main
    history = tmp_path / 'history.csv'
    history.write_bytes(HEADER + b'=formula,@invoice,2.50\n')
    main(['compare', str(ledger), 'a', str(history), '--csv'])
    assert "'=formula,'@invoice" in capsys.readouterr().out
    main(['collections', str(ledger), 'a', '--dispute', 'A'])
    assert json.loads(capsys.readouterr().out)[0]['status'] == 'dispute_hold'


def test_sample(tmp_path):
    from cash_adapter.config import load_config
    from cash_adapter.pipeline import RawFile, reconcile, REPO_ROOT
    from cash_adapter.shadow import compare
    ledger = tmp_path / 'sample.db'
    env = dict(NETSUITE_REALM_ID='test', SFTP_HOST='local', NETSUITE_MODE='mock',
               DB_PATH=str(ledger), MOCK_NETSUITE_DATA=str(tmp_path/'mock.json'),
               REPORTS_DIR=str(tmp_path))
    cfg = load_config(REPO_ROOT / 'config/customer-a.yaml', env)
    sample = REPO_ROOT / 'sample_data'
    source = sample / 'inbound/payments/payment_2026-12-20.csv'
    reconcile(cfg, env, 'customer-a', files=[RawFile(source.name, source.read_bytes())])
    result = compare(ledger, cfg.customer_id, (sample / 'shadow/history.csv').read_bytes())
    assert result['counts'] == {'match': 6}
    assert result['unapplied_cents'] == 146777

def test_dispute_as_single_invoice(ledger):
    from cash_adapter.shadow import collections
    with sqlite3.connect(ledger) as db:
        db.execute("UPDATE matches SET invoice_number='BL-12' WHERE invoice_number='A'")
    rows = collections(ledger, 'a', disputes='BL-12')
    assert {r['invoice_number']: r['status'] for r in rows} == {'BL-12': 'dispute_hold', 'B': 'pending'}


def test_missing_db_never_created(tmp_path):
    from cash_adapter.shadow import compare
    missing = tmp_path / 'absent.db'
    with pytest.raises(sqlite3.OperationalError):
        compare(missing, 'a', HEADER)
    assert not missing.exists()
