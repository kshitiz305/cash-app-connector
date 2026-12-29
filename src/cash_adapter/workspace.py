"""Single-tenant, loopback-only review sandbox. No live posting credentials."""

import csv
import io
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import approvals, shadow
from .advisor import explain
from .config import load_config
from .pipeline import reconcile
from .schema import INTERNAL_FIELDS, REQUIRED_MAPPINGS
from .sources import RawFile, REPO_ROOT
from .storage import Storage


class Selection(BaseModel):
    payment_id: str


class Draft(Selection):
    lines: str = Field(max_length=3000)
    note: str = Field(min_length=1, max_length=500)


class Decision(Selection):
    version: str
    action: str
    note: str = Field(min_length=1, max_length=1000)


def money(cents):
    return format(Decimal(cents) / 100, ".2f")


def response(value):
    return JSONResponse(json.loads(json.dumps(value, default=str)))


def build(root, users):
    if (
        not users
        or any(
            not name.strip() or len(key) < 32 or not key.isascii()
            for name, key in users.items()
        )
        or len(set(users.values())) != len(users)
    ):
        raise ValueError("Set distinct reviewer tokens of at least 32 ASCII characters")
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = str(root / "ledger.sqlite")
    env = dict(
        APP_ENV="development",
        NETSUITE_MODE="mock",
        NETSUITE_REALM_ID="demo",
        SFTP_HOST="local",
        AR_REQUIRE_REVIEW="1",
        DB_PATH=db,
        MOCK_NETSUITE_DATA=str(root / "erp.json"),
        REPORTS_DIR=str(root / "reports"),
        SLACK_WEBHOOK_URL="",
        EXCEPTION_EMAIL="",
    )
    cfg = load_config(REPO_ROOT / "config/customer-a.yaml", env)
    cid = cfg.customer_id
    Storage(db).close()
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS advice (name TEXT, refs TEXT, snippet TEXT, actor TEXT)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS drafts (payment_id TEXT, lines TEXT, note TEXT, actor TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
    app = FastAPI(openapi_url=None)

    @app.middleware("http")
    async def guard(req: Request, call_next):
        if req.url.path.startswith("/api/"):
            auth = req.headers.get("authorization", "").encode()
            actor = next(
                (
                    a
                    for a, t in users.items()
                    if secrets.compare_digest(auth, ("Bearer " + t).encode())
                ),
                None,
            )
            if not actor:
                return JSONResponse({"detail": "Invalid reviewer token"}, 401)
            req.state.actor = actor
            if (
                req.method == "POST"
                and not 0 <= int(req.headers.get("content-length", "-1")) <= 5242880
            ):
                return JSONResponse({"detail": "Send a file up to 5 MiB"}, 413)
        out = await call_next(req)
        out.headers["Cache-Control"] = "no-store"
        out.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return out

    @app.exception_handler(ValueError)
    async def invalid(req, exc):
        return JSONResponse({"detail": str(exc)[:350]}, 400)

    def snapshot():
        reviewed = {r["payment_id"]: r for r in approvals.queue(db, cid)}
        with closing(Storage(db)) as store:
            issues = store.dlq_entries(cid)
        for issue in issues:
            if issue.get("paid_at"):
                issue["days"] = max(
                    0, (date.today() - date.fromisoformat(issue["paid_at"][:10])).days
                )
        with closing(sqlite3.connect(db)) as con:
            con.row_factory = sqlite3.Row
            docs = [
                dict(r) for r in con.execute("SELECT * FROM advice ORDER BY rowid DESC")
            ]
            for doc in docs:
                doc["refs"] = json.loads(doc["refs"])
            payments = []
            received = 0
            for row in con.execute(
                "SELECT * FROM payments WHERE customer_id=? ORDER BY amount_usd_cents DESC",
                (cid,),
            ):
                received += row["amount_usd_cents"]
                p = dict(row)
                p.update(
                    amount_usd=money(row["amount_usd_cents"]),
                    status="unmatched",
                    allocations=[],
                )
                p.update(reviewed.get(p["payment_id"], {}))
                refs = {a["invoice_number"] for a in p["allocations"]} | {
                    p["invoice_number"]
                }
                p["evidence"] = [d for d in docs if refs.intersection(d["refs"])]
                p["reason"] = next(
                    (
                        i.get("reason")
                        for i in issues
                        if i["payment_id"] == p["payment_id"]
                    ),
                    None,
                )
                p["drafts"] = [
                    dict(d)
                    for d in con.execute(
                        "SELECT * FROM drafts WHERE payment_id=? ORDER BY rowid DESC",
                        (p["payment_id"],),
                    )
                ]
                payments.append(p)
            allocated, posted = con.execute(
                """SELECT coalesce(sum(amount_applied_cents),0),
                coalesce(sum(case when w.status='applied' then amount_applied_cents else 0 end),0)
                FROM matches m LEFT JOIN write_backs w USING(customer_id,payment_id,invoice_number)
                WHERE m.customer_id=?""",
                (cid,),
            ).fetchone()
        return dict(
            payments=payments,
            issues=issues,
            evidence=docs,
            collections=shadow.collections(db, cid),
            totals=dict(
                received=money(received),
                proposed=money(allocated - posted),
                posted=money(posted),
                unallocated=money(received - allocated),
            ),
        )

    @app.get("/api/state")
    def state(req: Request):
        return response(dict(actor=req.state.actor, **snapshot()))

    @app.post("/api/draft")
    def draft(req: Request, body: Draft):
        total = Decimal(0)
        refs = set()
        for line in body.lines.strip().splitlines():
            entry = re.fullmatch(
                r"([A-Za-z0-9][A-Za-z0-9_/-]{0,60}),\s*([0-9]{1,12}\.\d{2})",
                line.strip(),
            )
            if not entry or entry[1].upper() in refs or Decimal(entry[2]) <= 0:
                raise ValueError("Use distinct invoice,amount rows like BL-1001,10.00")
            refs.add(entry[1].upper())
            total += Decimal(entry[2])
        with closing(sqlite3.connect(db)) as con, con:
            row = con.execute(
                "SELECT amount_usd_cents FROM payments WHERE payment_id=? AND customer_id=?",
                (body.payment_id, cid),
            ).fetchone()
            if not row or not 0 < total * 100 <= row[0] or not body.note.strip():
                raise ValueError("Check the payment total and add a reason")
            con.execute(
                "INSERT INTO drafts(payment_id,lines,note,actor) VALUES (?,?,?,?)",
                (body.payment_id, body.lines, body.note, req.state.actor),
            )
        return {"status": "draft only"}

    @app.post("/api/decision")
    def decision(req: Request, body: Decision):
        return response(
            approvals.decide(
                db,
                cid,
                body.payment_id,
                body.version,
                req.state.actor,
                body.action,
                body.note,
            )
        )

    @app.post("/api/explain")
    def explain_one(body: Selection):
        for row in snapshot()["payments"]:
            if row["payment_id"] == body.payment_id:
                return explain(row)
        raise HTTPException(404, "No such payment")

    def run(files, config=cfg, post=False):
        return response(
            reconcile(config, env, "customer-a", files=files, write_back=post)[
                "summary"
            ]
        )

    @app.post("/api/sample")
    def sample():
        path = REPO_ROOT / "sample_data/inbound/payments/payment_2026-12-20.csv"
        return run([RawFile(path.name, path.read_bytes())])

    @app.post("/api/post")
    def post():
        return run([], post=True)

    @app.post("/api/upload/{kind}")
    async def upload(kind: str, req: Request):
        data = await req.body()
        name = Path(unquote(req.headers.get("x-file", "upload.csv"))).name[:160]
        if kind == "shadow":
            return response(shadow.compare(db, cid, data))
        if kind == "evidence":
            from .remittance import extract_document
            from starlette.concurrency import run_in_threadpool

            doc = await run_in_threadpool(extract_document, name, data)
            with closing(sqlite3.connect(db)) as con, con:
                con.execute(
                    "INSERT INTO advice VALUES (?,?,?,?)",
                    (
                        name,
                        json.dumps(doc["references"]),
                        doc["text"][:1200],
                        req.state.actor,
                    ),
                )
            return response(doc)
        if kind not in ("headers", "payments") or not name.lower().endswith(".csv"):
            raise ValueError("Expected a CSV file")
        columns = next(csv.reader(io.StringIO(data.decode("utf-8-sig"))), [])
        if (
            not columns
            or len(columns) > 100
            or len(set(columns)) != len(columns)
            or not all(columns)
        ):
            raise ValueError("Expected 1–100 distinct headers")
        if kind == "headers":
            return dict(
                columns=columns,
                defaults=cfg.field_mappings,
                fields=INTERNAL_FIELDS,
                required=REQUIRED_MAPPINGS,
            )
        mapping = json.loads(unquote(req.headers.get("x-mapping", "{}")))
        if (
            not isinstance(mapping, dict)
            or not all(
                k in columns and v in INTERNAL_FIELDS for k, v in mapping.items()
            )
            or len(set(mapping.values())) != len(mapping)
            or not set(REQUIRED_MAPPINGS) <= set(mapping.values())
        ):
            raise ValueError("Map each required field once")
        for col in columns:
            if (
                col.lower() in ("currency", "transaction_id")
                and mapping.get(col) != col.lower()
            ):
                raise ValueError("Map currency and transaction ID when present")
        return run([RawFile(name, data)], replace(cfg, field_mappings=mapping))

    app.mount("/", StaticFiles(directory=Path(__file__).with_name("web"), html=True))
    return app


if __name__ == "__main__":
    import uvicorn

    if "AR_USERS" in os.environ:
        users = json.loads(os.environ["AR_USERS"])
    else:
        users = {"reviewer": secrets.token_urlsafe(32)}
        print("Local reviewer token:", users["reviewer"], flush=True)
    uvicorn.run(
        build(REPO_ROOT / "data/ar-workspace", users), host="127.0.0.1", port=8040
    )
