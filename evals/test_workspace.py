import pytest
from fastapi.testclient import TestClient


def test_advisor_is_local_and_advisory():
    from cash_adapter.advisor import explain

    record = dict(
        amount_usd="8420.00",
        allocations=[dict(invoice_number="BL-1002", amount_applied="8400.00")],
        strategy="fuzzy_customer_amount",
    )
    answer = explain(record)
    assert "20.00" in answer["explanation"] and "BL-1002" in answer["explanation"]
    assert answer["source"] == "rules"
    assert "approve" not in answer


def test_model_failure_does_not_change_decision(monkeypatch):
    from cash_adapter.advisor import explain

    row = dict(amount_usd="20", reason="No reference", payer_name="Confidential")
    monkeypatch.setenv("AR_MODEL", "test")
    import requests

    def fail(self, url, **kwargs):
        assert "Confidential" not in str(kwargs)
        raise requests.Timeout()

    monkeypatch.setattr(requests.Session, "post", fail)
    assert explain(row)["source"] == "rules (model unavailable)"


def test_workspace_isolated(tmp_path):
    from cash_adapter.workspace import build

    app = build(tmp_path, {"alice": "x" * 36, "bob": "y" * 36})
    with TestClient(app) as c:
        assert c.get("/api/state").status_code == 401
        c.headers["Authorization"] = "Bearer " + "x" * 36
        assert c.post("/api/sample").status_code == 200
        s = c.get("/api/state").json()
        assert len(s["payments"]) == 6 and len(s["issues"]) == 3
        assert s["totals"]["received"] == "31397.77"
        assert s["totals"]["posted"] == "0.00"
        assert c.post("/api/upload/shadow", content=b"a" * 6000000).status_code == 413
        assert (
            c.post(
                "/api/upload/evidence",
                content=b"Invoice BL-1002",
                headers={"X-File": "advice.txt"},
            ).status_code
            == 200
        )


def test_review_post_and_drafts(tmp_path):
    from cash_adapter.workspace import build

    c = TestClient(build(tmp_path, {"alice": "x" * 36, "bob": "y" * 36}))
    c.headers["Authorization"] = "Bearer " + "x" * 36
    c.post("/api/sample").raise_for_status()

    def state():
        return c.get("/api/state").json()

    row = state()["payments"][0]
    body = dict(
        payment_id=row["payment_id"],
        version=row["version"],
        action="approve",
        note="Checked advice",
    )
    c.post("/api/decision", json=body).raise_for_status()
    c.post("/api/post").raise_for_status()
    assert state()["totals"]["posted"] == "0.00"
    c.headers["Authorization"] = "Bearer " + "y" * 36
    body["version"] = state()["payments"][0]["version"]
    c.post("/api/decision", json=body).raise_for_status()
    c.post("/api/post").raise_for_status()
    assert state()["totals"]["posted"] == "12500.00"
    draft = dict(
        payment_id=state()["payments"][-1]["payment_id"],
        lines="BL-1010,99999.99",
        note="Investigate",
    )
    assert c.post("/api/draft", json=draft).status_code == 400
    draft["lines"] = "BL-1010,10.00"
    c.post("/api/draft", json=draft).raise_for_status()
    assert state()["payments"][-1]["drafts"][0]["actor"] == "bob"
    assert state()["totals"]["posted"] == "12500.00"


def test_mapping(tmp_path):
    from cash_adapter.workspace import build

    c = TestClient(build(tmp_path, {"alice": "x" * 36}))
    c.headers["Authorization"] = "Bearer " + "x" * 36
    data = b"day,sum,name,ref\n2026-10-10,123.45,A,INV-111\n"
    assert c.post("/api/upload/payments", content=data).status_code == 400
    c.post(
        "/api/upload/payments",
        content=data,
        headers={
            "X-Mapping": '{"day":"paid_at","sum":"amount_usd","name":"payer_name","ref":"invoice_number"}'
        },
    ).raise_for_status()
    assert c.get("/api/state").json()["totals"]["received"] == "123.45"
