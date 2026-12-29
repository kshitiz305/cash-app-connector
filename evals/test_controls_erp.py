import json
import runpy
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from decimal import Decimal
from types import SimpleNamespace

import pytest
import requests
from mock_netsuite.netsuite_client import MockNetSuiteError

from cash_adapter.erp import ERPError, MockNetSuiteClient, NetSuiteHttpClient, build_erp_client


CREDS = {"NETSUITE_BASE_URL": "https://erp.example", "NETSUITE_CLIENT_ID": "id",
         "NETSUITE_CLIENT_SECRET": "private"}
CFG = SimpleNamespace(erp_type="netsuite", customer_id="bishop-lifting", realm_id="test")


@pytest.mark.parametrize("env", [
    {"NETSUITE_MODE": "http"}, {"NETSUITE_MODE": "htp"}, {"APP_ENV": "production"},
    {"CASH_ADAPTER_ENV": "prod", "NETSUITE_MODE": "mock", **CREDS},
    {"NETSUITE_CLIENT_SECRET": "private"}, {"NETSUITE_TOKEN_URL": "https://auth.example"},
    {**CREDS, "NETSUITE_CLIENT_SECRET": " "}, {"NETSUITE_MODE": "mock", "NETSUITE_CLIENT_ID": "id"},
    {**CREDS, "APP_ENV": "production", "NETSUITE_TOKEN_URL": "http://auth.example"},
])
def test_invalid_config_never_creates_mock(tmp_path, env):
    path = tmp_path / "state.json"
    with pytest.raises(ERPError) as exc:
        build_erp_client(CFG, {**env, "MOCK_NETSUITE_DATA": str(path)})
    assert "private" not in str(exc.value)
    assert not path.exists()


def test_unsupported_sap(tmp_path):
    with pytest.raises(ERPError, match="(?i)sap"):
        build_erp_client(SimpleNamespace(erp_type="sap", customer_id="test"),
                         {"MOCK_NETSUITE_DATA": str(tmp_path / "state.json")})


def test_valid_modes(tmp_path):
    local = build_erp_client(CFG, {"MOCK_NETSUITE_DATA": str(tmp_path / "state.json")})
    assert isinstance(local, MockNetSuiteClient)
    assert isinstance(build_erp_client(CFG, {**CREDS, "APP_ENV": "production"}), NetSuiteHttpClient)

@pytest.mark.parametrize("bad", ["12500.01", "0", "-1", "0.001", "NaN", "Infinity", "bad"])
def test_rejected_payment_does_not_mutate_ledger(tmp_path, bad):
    path = tmp_path / "ledger.json"
    client = MockNetSuiteClient(path)
    before = path.read_bytes()
    with pytest.raises(MockNetSuiteError):
        client.apply_payment(CFG.customer_id, "payment", "BL-1001", bad)
    assert path.read_bytes() == before
    assert not client.backend.list_applications(CFG.customer_id)


def test_exact_mock_state_and_replay(tmp_path):
    path = tmp_path / "ledger.json"
    client = MockNetSuiteClient(path)
    args = (CFG.customer_id, "payment", "BL-1001", Decimal("12499.9"))
    application = client.apply_payment(*args)
    assert application == client.apply_payment(*args)
    assert application["amount_applied"] == "12499.90"
    assert application["balance_due"] == "0.10"
    client.create_exception(CFG.customer_id, {"amount_usd": Decimal("0.10")})
    data = json.loads(path.read_text())
    assert data["invoices"][CFG.customer_id][0]["balance_due"] == "0.10"
    assert data["applications"][0]["amount_applied"] == "12499.90"
    assert data["exceptions"][0]["payload"]["amount_usd"] == "0.10"
    assert MockNetSuiteClient(path).get_open_invoices(CFG.customer_id)[0].balance_due == Decimal("0.10")

@pytest.fixture
def http_mock(tmp_path):
    script = Path(__file__).resolve().parents[1] / "mock_netsuite" / "server.py"
    handler = runpy.run_path(str(script))["MockNetSuiteHandler"]
    handler.backend = MockNetSuiteClient(tmp_path / "state.json").backend
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def test_http_roundtrip(http_mock):
    client = build_erp_client(CFG, {**CREDS, "NETSUITE_BASE_URL": http_mock})
    sent = []
    client.session.hooks["response"].append(lambda response, **kw: sent.append(response.request.body))
    result = client.apply_payment(CFG.customer_id, "pay", "BL-1001", Decimal("12499.9"))
    assert json.loads(sent[-1])["amount"] == "12499.90"
    assert result["balance_due"] == "0.10"
    assert client.get_open_invoices(CFG.customer_id)[0].balance_due == Decimal("0.10")
    client.create_exception(CFG.customer_id, {"amount_usd": Decimal("0.10")})
    assert json.loads(sent[-1])["payload"]["amount_usd"] == "0.10"


def test_http_overapplication(http_mock):
    response = requests.post(http_mock + "/invoice/payment-applied", timeout=3, json={
        "customer_id": CFG.customer_id, "payment_id": "pay", "invoice_number": "BL-1001", "amount": "12500.01"})
    assert response.status_code == 400

def test_conflicting_replay_is_not_reported_as_success(tmp_path):
    client = MockNetSuiteClient(tmp_path / "state.json")
    client.apply_payment(CFG.customer_id, "pay", "BL-1001", Decimal("1"))
    with pytest.raises(MockNetSuiteError):
        client.apply_payment(CFG.customer_id, "pay", "BL-1001", Decimal("13000"))


def test_seed_balances_are_fixed_point_strings():
    seed = Path(__file__).resolve().parents[1] / "src" / "mock_netsuite" / "data.json"
    for invoices in json.loads(seed.read_text())["invoices"].values():
        for invoice in invoices:
            assert invoice["balance_due"] == format(Decimal(invoice["balance_due"]), ".2f")
