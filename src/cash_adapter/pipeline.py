"""Orchestration: ingest -> match -> reconcile (write-back) -> eval."""

from __future__ import annotations

from decimal import Decimal
from contextlib import contextmanager, closing
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional

from . import approvals, notify
from .erp import MockNetSuiteClient, build_erp_client
from .matching import MatchingEngine
from .schema import make_payment_id, map_row, validate_record
from .sources import RawFile, fetch_files, parse_payment_file
from .storage import Storage, utcnow

REPO_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------- ingest
def _payment_from_row(row: Any) -> dict:
    return {
        "payment_id": row["payment_id"],
        "paid_at": row["paid_at"],
        "amount_usd": Decimal(str(row["amount_usd"])),
        "payer_name": row["payer_name"],
        "invoice_number": row["invoice_number"] or "",
        "payment_method": row["payment_method"] or "",
        "notes": row["notes"] or "",
    }


def _match_entry(payment: dict, result: Any, *, payment_id: Optional[str] = None) -> dict:
    return {
        "payment_id": payment_id or payment["payment_id"],
        "payer_name": payment["payer_name"],
        "paid_at": payment["paid_at"],
        "amount_usd": payment["amount_usd"],
        "invoice_number": result.invoice_number,
        "strategy": result.strategy,
        "confidence": result.confidence,
        "difference": result.difference,
        "detail": result.detail,
        "allocations": [
            {
                "invoice_number": a.invoice_number,
                "amount_applied": a.amount_applied,
                "difference": a.difference,
            }
            for a in result.allocations
        ],
        "leftover": result.leftover,
    }


def _leftover_payment_from_row(row: Any) -> tuple[str, dict]:
    """Parse a leftover DLQ row into the source payment id and a payment dict."""
    payload = json.loads(row["payload"])
    source_payment_id = str(
        payload.get("source_payment_id") or row["payment_id"].removesuffix(":leftover")
    )
    return source_payment_id, {
        "payment_id": source_payment_id,
        "paid_at": payload.get("paid_at", ""),
        "amount_usd": Decimal(str(payload.get("amount_usd", 0))),
        "payer_name": payload.get("payer_name", ""),
        "invoice_number": payload.get("invoice_number", "") or "",
        "payment_method": payload.get("payment_method", "") or "",
        "notes": payload.get("notes", "") or "",
    }


RAW_PAYMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_payments (
    paid_at TEXT NOT NULL,
    amount_usd TEXT NOT NULL,
    payer_name TEXT NOT NULL,
    invoice_number TEXT,
    notes TEXT,
    payment_method TEXT,
    raw_file TEXT NOT NULL,
    raw_line_number INTEGER NOT NULL,
    PRIMARY KEY (raw_file, raw_line_number)
)
"""


def _write_raw_payments(path: os.PathLike | str, rows: list[tuple]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    try:
        conn.execute(RAW_PAYMENTS_SCHEMA)
        conn.executemany(
            """INSERT OR REPLACE INTO raw_payments
                   (paid_at, amount_usd, payer_name, invoice_number, notes, payment_method, raw_file, raw_line_number)
               VALUES (?,?,?,?,?,?,?,?)""",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def ingest_files(
    cfg: Any,
    store: Storage,
    files: list[RawFile],
    logger: logging.Logger,
    *,
    raw_db_path: Optional[os.PathLike | str] = None,
) -> dict:
    summary: dict[str, Any] = {"files": [], "rows": 0, "ingested": 0, "duplicates": 0, "rejected": 0, "skipped_files": []}
    raw_rows: list[tuple] = []
    for raw in files:
        sha = hashlib.sha256(raw.data).hexdigest()
        if store.file_already_processed(cfg.customer_id, raw.name, sha):
            summary["skipped_files"].append(raw.name)
            logger.info("file already processed; skipping", extra={"event": "ingest.skip_file", "customer_id": cfg.customer_id, "file": raw.name})
            continue
        try:
            rows = parse_payment_file(raw)
        except Exception as exc:  # noqa: BLE001
            summary["skipped_files"].append(raw.name)
            logger.error("cannot parse payment file", extra={"event": "ingest.parse_error", "customer_id": cfg.customer_id, "file": raw.name, "error": str(exc)})
            continue
        file_summary = {"file": raw.name, "rows": len(rows), "ingested": 0, "duplicates": 0, "rejected": 0}
        for index, raw_row in enumerate(rows):
            row_number = index + 2  # header is row 1
            record, errors = validate_record(map_row(raw_row, cfg.field_mappings))
            if errors:
                store.record_rejected(cfg.customer_id, raw.name, row_number, json.dumps(raw_row, default=str), errors)
                file_summary["rejected"] += 1
                logger.warning("payment row rejected by schema validation", extra={"event": "ingest.reject", "customer_id": cfg.customer_id, "file": raw.name, "row": row_number, "errors": errors})
                continue
            record["payment_id"] = make_payment_id(cfg.customer_id, record)
            raw_rows.append((
                record["paid_at"], str(record["amount_usd"]), record["payer_name"],
                record["invoice_number"], record["notes"], record["payment_method"], raw.name, row_number,
            ))
            outcome = store.insert_payment(cfg.customer_id, record, raw.name)
            if outcome == "duplicate":
                file_summary["duplicates"] += 1
                logger.warning("duplicate payment detected; not ingested again", extra={"event": "ingest.duplicate", "customer_id": cfg.customer_id, "file": raw.name, "row": row_number, "payment_id": record["payment_id"]})
            else:
                file_summary["ingested"] += 1
                logger.info("payment ingested", extra={"event": "ingest.payment", "customer_id": cfg.customer_id, "file": raw.name, "row": row_number, "payment_id": record["payment_id"], "amount_usd": record["amount_usd"], "invoice_number": record["invoice_number"]})
        store.record_file(cfg.customer_id, raw.name, sha, len(rows))
        summary["files"].append(file_summary)
        for key in ("rows", "ingested", "duplicates", "rejected"):
            summary[key] += file_summary[key]
    if raw_db_path is not None:
        _write_raw_payments(raw_db_path, raw_rows)
    logger.info("ingest finished", extra={"event": "ingest.summary", "customer_id": cfg.customer_id, "files": len(files), "rows": summary["rows"], "ingested": summary["ingested"], "duplicates": summary["duplicates"], "rejected": summary["rejected"]})
    return summary


# ---------------------------------------------------------------------- match
def check_allocation(received: Decimal, result: Any) -> None:
    amounts = [Decimal(str(a.amount_applied)) for a in result.allocations]
    remaining = Decimal(str(result.leftover))
    if (not amounts or min(amounts) <= 0 or remaining < 0
            or sum(amounts) + remaining != received):
        raise ValueError("Payment conservation failed")


@contextmanager
def ledger_lock(db_path):
    """Serialize snapshot, allocation and posting for one local SQLite ledger."""
    if str(db_path) == ":memory:":
        yield
        return
    path = Path(db_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def match_payments(cfg: Any, store: Storage, erp: Any, logger: logging.Logger) -> dict:
    with ledger_lock(store.path):
        summary = _match_payments(cfg, store, erp, logger)
        approvals.register(store, cfg)
        return summary


def _match_payments(cfg, store, erp, logger):
    invoices = erp.get_open_invoices(cfg.customer_id)
    reserved = store.reserved_amounts(cfg.customer_id)
    invoices = [replace(i, balance_due=max(Decimal(0), Decimal(str(i.balance_due))
                                           - reserved.get(i.invoice_number, 0))) for i in invoices]
    engine = MatchingEngine(cfg, invoices)
    pending = store.pending_payments(cfg.customer_id)
    prior_leftovers = [
        row
        for row in store.get_dlq(cfg.customer_id)
        if row["payment_id"].endswith(":leftover") and row["status"] in ("open", "dead_letter")
    ]
    summary: dict[str, Any] = {
        "attempted": 0,
        "matched": 0,
        "unmatched": 0,
        "dead_letter": 0,
        "by_strategy": {},
        "open_invoices": len(invoices),
        "matched_payments": [],
        "unmatched_payments": [],
        "leftovers": 0,
        "leftover_payments": [],
        "leftovers_retried": 0,
        "leftovers_recovered": 0,
    }
    for row in pending:
        payment = _payment_from_row(row)
        result = engine.match(payment)
        summary["attempted"] += 1
        if result.matched:
            check_allocation(payment["amount_usd"], result)
            summary["matched"] += 1
            summary["by_strategy"][result.strategy] = summary["by_strategy"].get(result.strategy, 0) + 1
            summary["matched_payments"].append(_match_entry(payment, result))
            logger.info("payment matched", extra={"event": "match.matched", "customer_id": cfg.customer_id, "payment_id": payment["payment_id"], "invoice_number": result.invoice_number, "strategy": result.strategy, "confidence": result.confidence})
            leftover_row = None
            if result.leftover > 0:
                leftover_id = f"{payment['payment_id']}:leftover"
                action = cfg.matching_rules.leftover_action
                reason = (
                    f"leftover of ${result.leftover:.2f} after covering {result.invoice_number}; "
                    f"action={action}"
                )
                leftover_payload = dict(
                    payment,
                    amount_usd=result.leftover,
                    kind="leftover",
                    action=action,
                    source_payment_id=payment["payment_id"],
                )
                leftover_row = (cfg.customer_id, leftover_id, row["source_file"], json.dumps(leftover_payload, default=str), reason)
                summary["leftovers"] += 1
                summary["leftover_payments"].append({
                    "payment_id": leftover_id,
                    "source_payment_id": payment["payment_id"],
                    "kind": "leftover",
                    "payer_name": payment["payer_name"],
                    "paid_at": payment["paid_at"],
                    "amount_usd": result.leftover,
                    "invoice_number": result.invoice_number,
                    "reason": reason,
                    "action": action,
                    "dlq_status": "open",
                    "attempts": 1,
                })
                logger.warning("leftover amount routed", extra={"event": "match.leftover", "customer_id": cfg.customer_id, "payment_id": payment["payment_id"], "leftover_payment_id": leftover_id, "amount_usd": result.leftover, "action": action})
            store.mark_matched(cfg.customer_id, payment["payment_id"], result, leftover_row=leftover_row)
        else:
            dlq_status, attempts = store.mark_unmatched(
                cfg.customer_id,
                payment["payment_id"],
                row["source_file"],
                json.dumps(dict(payment, candidates=getattr(result, "candidates", [])), default=str),
                result.reason,
                cfg.matching_rules.max_match_attempts,
            )
            summary["unmatched"] += 1
            if dlq_status == "dead_letter":
                summary["dead_letter"] += 1
            summary["unmatched_payments"].append({
                "payment_id": payment["payment_id"],
                "payer_name": payment["payer_name"],
                "paid_at": payment["paid_at"],
                "amount_usd": payment["amount_usd"],
                "invoice_number": payment["invoice_number"],
                "reason": result.reason,
                "dlq_status": dlq_status,
                "attempts": attempts,
            })
            logger.warning("payment unmatched; sent to DLQ", extra={"event": "match.unmatched", "customer_id": cfg.customer_id, "payment_id": payment["payment_id"], "reason": result.reason, "dlq_status": dlq_status})

    # Retry leftovers that were already in the DLQ before this run. Use single-invoice
    # matching only, so a retry cannot create a second leftover.
    if prior_leftovers:
        retry_cfg = replace(cfg, matching_rules=replace(cfg.matching_rules, allow_multi_invoice=False))
        retry_engine = MatchingEngine(retry_cfg, engine.open_invoices())
        for row in prior_leftovers:
            try:
                source_payment_id, leftover_payment = _leftover_payment_from_row(row)
            except (ValueError, TypeError, AttributeError) as exc:
                logger.error("cannot read leftover DLQ payload", extra={"event": "match.leftover_retry_error", "customer_id": cfg.customer_id, "leftover_payment_id": row["payment_id"], "error": str(exc)})
                continue
            # Old references identify the already allocated invoices, not the residual.
            trial = MatchingEngine(retry_cfg, retry_engine.open_invoices())
            result = trial.match(dict(leftover_payment, invoice_number="", notes=""))
            if result.matched and result.leftover:
                result = replace(result, matched=False, reason="residual requires full allocation")
            summary["leftovers_retried"] += 1
            if result.matched:
                check_allocation(leftover_payment["amount_usd"], result)
                retry_engine = trial
                store.mark_leftover_recovered(cfg.customer_id, row["payment_id"], source_payment_id, result)
                summary["matched"] += 1
                summary["leftovers_recovered"] += 1
                summary["by_strategy"][result.strategy] = summary["by_strategy"].get(result.strategy, 0) + 1
                entry = _match_entry(leftover_payment, result, payment_id=source_payment_id)
                entry.update({"leftover_payment_id": row["payment_id"], "recovered": True})
                summary["matched_payments"].append(entry)
                logger.info("leftover recovered", extra={"event": "match.leftover_recovered", "customer_id": cfg.customer_id, "leftover_payment_id": row["payment_id"], "payment_id": source_payment_id, "invoice_number": result.invoice_number, "strategy": result.strategy})
            else:
                dlq_status, attempts = store.retry_leftover_unmatched(
                    cfg.customer_id, row["payment_id"], result.reason, cfg.matching_rules.max_match_attempts
                )
                logger.warning("leftover still unmatched; kept in DLQ", extra={"event": "match.leftover_retry", "customer_id": cfg.customer_id, "leftover_payment_id": row["payment_id"], "reason": result.reason, "dlq_status": dlq_status, "attempts": attempts})

    logger.info("match finished", extra={"event": "match.summary", "customer_id": cfg.customer_id, "attempted": summary["attempted"], "matched": summary["matched"], "unmatched": summary["unmatched"], "by_strategy": summary["by_strategy"], "leftovers_retried": summary["leftovers_retried"], "leftovers_recovered": summary["leftovers_recovered"]})
    return summary


# ------------------------------------------------------------------ write-back
class _DryRunERP:
    """Read-only ERP wrapper: delegates reads and records writes without sending them."""

    def __init__(self, erp: Any, planned: dict[str, list[dict]]):
        self._erp = erp
        self._planned = planned

    def __getattr__(self, name: str) -> Any:
        return getattr(self._erp, name)

    def apply_payment(
        self,
        customer_id: str,
        payment_id: str,
        invoice_number: str,
        amount: Decimal,
        paid_at: Optional[str] = None,
    ) -> dict:
        self._planned["invoice_write_backs"].append({
            "action": "apply_payment",
            "customer_id": customer_id,
            "payment_id": payment_id,
            "invoice_number": invoice_number,
            "amount_usd": amount,
            "paid_at": paid_at,
        })
        return {"invoice_status": "would_apply", "application_id": f"DRYRUN-{payment_id}-{invoice_number}"}

    def create_exception(self, customer_id: str, payload: dict) -> dict:
        self._planned["exceptions_to_create"].append({
            "action": "create_exception",
            "customer_id": customer_id,
            "payment_id": payload.get("payment_id"),
            "payer_name": payload.get("payer_name"),
            "amount_usd": payload.get("amount_usd"),
            "invoice_number": payload.get("invoice_number"),
            "reason": payload.get("reason"),
            "kind": payload.get("kind", "payment"),
        })
        planned_id = str(payload.get("payment_id", "unknown")).replace(":", "-")
        return {"exception_id": f"DRYRUN-{planned_id}"}

    def resolve_exception(
        self,
        customer_id: str,
        exception_id: str,
        resolution: Optional[str] = None,
    ) -> dict:
        self._planned["exceptions_to_resolve"].append({
            "action": "resolve_exception",
            "customer_id": customer_id,
            "exception_id": exception_id,
            "resolution": resolution,
        })
        return {"exception_id": exception_id, "status": "would_resolve"}


def write_back_matched(cfg: Any, store: Storage, erp: Any, logger: logging.Logger) -> dict:
    with ledger_lock(store.path):
        return _write_back_matched(cfg, store, erp, logger, approvals.register(store, cfg))


def _write_back_matched(cfg, store, erp, logger, allowed):
    rows = store.matched_pending_writeback(cfg.customer_id)
    updated = 0
    errors: list[dict] = []
    for match in rows:
        payment_id = match["payment_id"]
        if payment_id not in allowed:
            continue
        invoice_number = match["invoice_number"]
        # Claim the match first so a parallel run cannot send the same application,
        # and so a retry cannot apply it twice if an earlier run already recorded it.
        if not store.claim_writeback(payment_id, cfg.customer_id, invoice_number):
            continue
        try:
            response = erp.apply_payment(
                cfg.customer_id,
                payment_id,
                invoice_number,
                Decimal(str(match["amount_applied"])),
                match["paid_at"],
            )
            store.record_writeback(
                payment_id,
                cfg.customer_id,
                invoice_number,
                str(response.get("invoice_status", "payment_applied")),
                str(response.get("application_id") or response.get("payment_id") or ""),
            )
            updated += 1
            logger.info("invoice marked payment_applied", extra={"event": "writeback.applied", "customer_id": cfg.customer_id, "payment_id": payment_id, "invoice_number": invoice_number, "invoice_status": response.get("invoice_status")})
        except Exception as exc:  # noqa: BLE001
            # Release the claim so the next run retries. The retry reuses the same
            # ERP idempotency key, so a response lost after apply cannot double-apply.
            store.release_writeback(payment_id, cfg.customer_id, invoice_number)
            errors.append({"payment_id": payment_id, "invoice_number": invoice_number, "error": str(exc)})
            logger.error("write-back failed", extra={"event": "writeback.error", "customer_id": cfg.customer_id, "payment_id": payment_id, "invoice_number": invoice_number, "error": str(exc)})
    return {"invoices_updated": updated, "errors": errors}


def route_unmatched(
    cfg: Any,
    store: Storage,
    erp: Any,
    env: Mapping[str, str],
    match_summary: dict,
    logger: logging.Logger,
    *,
    notify_enabled: bool = True,
) -> dict:
    """Create exception records for new unmatched amounts (and exception-routed leftovers), then notify once per exception."""
    items = list(match_summary.get("unmatched_payments", []))
    # Read exception-routed leftovers from the DLQ so earlier runs are included.
    # Skip recovered and closed rows: they no longer need an exception.
    for row in store.get_dlq(cfg.customer_id):
        if not row["payment_id"].endswith(":leftover"):
            continue
        if row["status"] not in ("open", "dead_letter"):
            continue
        payload = json.loads(row["payload"])
        if payload.get("action") != "exception":
            continue
        items.append({
            "payment_id": row["payment_id"],
            "source_payment_id": payload.get("source_payment_id", ""),
            "kind": "leftover",
            "payer_name": payload.get("payer_name", ""),
            "paid_at": payload.get("paid_at", ""),
            "amount_usd": Decimal(str(payload.get("amount_usd", 0))),
            "invoice_number": payload.get("invoice_number", ""),
            "reason": row["reason"],
            "action": "exception",
            "dlq_status": row["status"],
            "attempts": row["attempts"],
        })
    routing = cfg.exception_routing
    created_items: list[dict] = []
    for item in items:
        if store.exception_exists(item["payment_id"]):
            continue
        payload = dict(item)
        routed_to: list[str] = []
        exception_id = f"LOCAL-{item['payment_id'].replace(':', '-')}"
        if routing.create_stuut_dispute:
            try:
                record = erp.create_exception(cfg.customer_id, payload)
                exception_id = str(record.get("exception_id", exception_id))
                routed_to.append("stuut_dispute")
            except Exception as exc:  # noqa: BLE001
                # Do not record locally, so the next run retries the ERP exception.
                logger.error("could not create Stuut dispute record", extra={"event": "exception.error", "customer_id": cfg.customer_id, "payment_id": item["payment_id"], "error": str(exc)})
                continue
        if not routed_to:
            routed_to.append("local_only")
        store.record_exception(exception_id, cfg.customer_id, item["payment_id"], json.dumps(payload, default=str), ",".join(routed_to))
        created_items.append(item)
        logger.warning("exception record created", extra={"event": "exception.created", "customer_id": cfg.customer_id, "exception_id": exception_id, "payment_id": item["payment_id"], "routed_to": routed_to})

    channels: list[str] = []
    if notify_enabled and created_items and (routing.slack_webhook or routing.email):
        lines = [
            f"Cash application exception: {cfg.customer_id}",
            f"New unmatched payments: {len(created_items)}",
        ]
        for item in created_items:
            lines.append(
                f"- {item['paid_at']} | {item['payer_name']} | ${item['amount_usd']:.2f} | ref={item['invoice_number'] or '-'} | {item['dlq_status']} | {item['reason']}"
            )
        text = "\n".join(lines)
        if routing.slack_webhook and notify.send_slack(routing.slack_webhook, text, logger=logger):
            channels.append("slack")
        if routing.email and notify.send_email(env, routing.email, f"[Stuut] Unmatched payments - {cfg.customer_id}", text, logger=logger):
            channels.append("email")
    return {"exceptions_created": len(created_items), "channels": channels}


def resolve_recovered_exceptions(
    cfg: Any,
    store: Storage,
    erp: Any,
    logger: logging.Logger,
    *,
    payment_id: Optional[str] = None,
) -> dict:
    """Close open ERP exception records once the recovered payment is written back."""
    rows = (
        store.open_exceptions_for_payment(cfg.customer_id, payment_id)
        if payment_id is not None
        else store.open_exceptions(cfg.customer_id)
    )
    resolved = 0
    errors: list[dict] = []
    for row in rows:
        exception_id = str(row["exception_id"])
        exception_payment_id = str(row["payment_id"])
        source_payment_id = exception_payment_id.removesuffix(":leftover")
        # Resolve only after the DLQ row recovered and the applied payment was written back.
        if store.dlq_status(cfg.customer_id, exception_payment_id) != "recovered":
            continue
        if not store.payment_has_writeback(cfg.customer_id, source_payment_id):
            continue
        resolution = f"resolved: payment {source_payment_id} matched and applied"
        routes = {part.strip() for part in str(row["routed_to"] or "").split(",") if part.strip()}
        if "stuut_dispute" in routes and not exception_id.startswith("LOCAL-"):
            try:
                erp.resolve_exception(cfg.customer_id, exception_id, resolution)
            except Exception as exc:  # noqa: BLE001 - retry on the next reconcile run
                errors.append({"exception_id": exception_id, "payment_id": exception_payment_id, "error": str(exc)})
                logger.error("could not resolve ERP exception", extra={"event": "exception.resolve_error", "customer_id": cfg.customer_id, "exception_id": exception_id, "payment_id": exception_payment_id, "error": str(exc)})
                continue
        store.mark_exception_resolved(exception_id, resolution)
        resolved += 1
        logger.info("exception resolved", extra={"event": "exception.resolved", "customer_id": cfg.customer_id, "exception_id": exception_id, "payment_id": exception_payment_id})
    return {"exceptions_resolved": resolved, "exception_errors": errors}


# ------------------------------------------------------------------ reconcile
def reconcile(cfg, env, config_name, **kwargs):
    store = kwargs.get("store")
    path = store.path if store is not None else env.get("DB_PATH", "data/adapter.sqlite")
    with ledger_lock(path):
        # Opening Storage upgrades old schemas. Preview must migrate a private copy only.
        if kwargs.get("dry_run") and store is None and Path(path).is_file():
            with tempfile.TemporaryDirectory() as temp:
                copy = Path(temp) / "baseline.sqlite"
                uri = Path(path).resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(copy)) as dest:
                    source.backup(dest)
                return _reconcile(cfg, dict(env, DB_PATH=str(copy)), config_name, **kwargs)
        return _reconcile(cfg, env, config_name, **kwargs)


def _reconcile(
    cfg: Any,
    env: Mapping[str, str],
    config_name: str,
    *,
    write_back: bool = False,
    dry_run: bool = False,
    logger: Optional[logging.Logger] = None,
    store: Optional[Storage] = None,
    erp: Any = None,
    files: Optional[list[RawFile]] = None,
) -> dict:
    """Run ingest, match and reconcile. With dry_run, plan ERP writes on a copy of the state.

    A dry run never changes the live database, the ERP, or notifications. It writes a
    separate report file and does not replace the latest report.
    """
    logger = logger or logging.getLogger("cash_adapter.pipeline")
    db_path = env.get("DB_PATH", "data/adapter.sqlite")
    if store is None:
        live_store = Storage(":memory:") if dry_run and not Path(db_path).exists() else Storage(db_path)
    else:
        live_store = store

    planned: dict[str, list[dict]] = {
        "invoice_write_backs": [],
        "exceptions_to_create": [],
        "exceptions_to_resolve": [],
    }
    temp_dir: Optional[tempfile.TemporaryDirectory] = None
    if dry_run:
        temp_dir = tempfile.TemporaryDirectory()
        try:
            work_store = live_store.snapshot(Path(temp_dir.name) / "dry_run.sqlite")
        except Exception:
            temp_dir.cleanup()
            if store is None:
                live_store.close()
            raise
        work_erp = _DryRunERP(erp or build_erp_client(cfg, env, logger), planned)
    else:
        work_store = live_store
        work_erp = erp or build_erp_client(cfg, env, logger)

    try:
        effective_write_back = bool(write_back or dry_run)
        run_at = utcnow()
        if files is None:
            files = fetch_files(cfg, env)
        ingest_summary = ingest_files(cfg, work_store, files, logger)
        if env.get("AR_REQUIRE_REVIEW") == "1":
            approvals.require_review(work_store, cfg)
        match_summary = _match_payments(cfg, work_store, work_erp, logger)
        allowed = approvals.register(work_store, cfg)

        write_back_summary: dict[str, Any] = {
            "enabled": effective_write_back,
            "dry_run": dry_run,
            "invoices_updated": 0,
            "errors": [],
            "exceptions_resolved": 0,
            "exception_errors": [],
        }
        routing_summary: dict[str, Any] = {"exceptions_created": 0, "channels": []}
        if effective_write_back:
            matched_writes = _write_back_matched(cfg, work_store, work_erp, logger, allowed)
            routing_summary = route_unmatched(
                cfg, work_store, work_erp, env, match_summary, logger, notify_enabled=not dry_run
            )
            resolution_summary = resolve_recovered_exceptions(cfg, work_store, work_erp, logger)
            if dry_run:
                # Planned counts are reported separately; the live ERP was not changed.
                write_back_summary["would_update_invoices"] = len(planned["invoice_write_backs"])
                write_back_summary["would_create_exceptions"] = len(planned["exceptions_to_create"])
                write_back_summary["would_resolve_exceptions"] = len(planned["exceptions_to_resolve"])
                write_back_summary["errors"] = matched_writes["errors"]
                write_back_summary["exception_errors"] = resolution_summary["exception_errors"]
            else:
                write_back_summary.update(matched_writes)
                write_back_summary["exceptions_resolved"] = resolution_summary["exceptions_resolved"]
                write_back_summary["exception_errors"] = resolution_summary["exception_errors"]

        report = {
            "report_type": "reconciliation",
            "dry_run": dry_run,
            "customer_id": cfg.customer_id,
            "config": config_name,
            "run_at": run_at,
            "ingest": ingest_summary,
            "match": {k: v for k, v in match_summary.items() if k not in ("matched_payments", "unmatched_payments", "leftover_payments")},
            "write_back": write_back_summary,
            "planned": planned,
            "summary": {
                "matched": match_summary["matched"],
                "unmatched": match_summary["unmatched"],
                "leftovers": match_summary["leftovers"],
                "exceptions": routing_summary["exceptions_created"],
                "duplicates": ingest_summary["duplicates"],
                "rejected": ingest_summary["rejected"],
            },
            "channels": routing_summary["channels"],
            "matched_payments": match_summary["matched_payments"],
            "unmatched_payments": match_summary["unmatched_payments"],
            "leftover_payments": match_summary["leftover_payments"],
            "dlq": [
                {
                    "payment_id": row["payment_id"],
                    "status": row["status"],
                    "attempts": row["attempts"],
                    "reason": row["reason"],
                    "resolution": row["resolution"],
                }
                for row in live_store.get_dlq(cfg.customer_id)
            ],
            "totals": live_store.counts(cfg.customer_id),
        }

        if not dry_run:
            # Dry runs use a snapshot store, so only real runs move the daemon counters.
            failure_count = len(write_back_summary["errors"]) + len(write_back_summary["exception_errors"])
            live_store.record_run_metrics(
                cfg.customer_id,
                run_at=run_at,
                matched=match_summary["matched"],
                unmatched=match_summary["unmatched"],
                write_back_failures=failure_count,
                status="partial_failure" if failure_count else "ok",
            )

        reports_dir = Path(env.get("REPORTS_DIR", "reports"))
        reports_dir.mkdir(parents=True, exist_ok=True)
        stamp = run_at.replace(":", "").replace("-", "")
        prefix = "reconciliation_dry_run" if dry_run else "reconciliation"
        report_path = reports_dir / f"{prefix}_{config_name}_{stamp}.json"
        report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        if not dry_run:
            (reports_dir / f"latest_{config_name}.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        report["report_path"] = str(report_path)
        if dry_run:
            logger.info(
                "dry run finished; no ERP writes sent",
                extra={
                    "event": "reconcile.dry_run",
                    "customer_id": cfg.customer_id,
                    "invoice_write_backs": len(planned["invoice_write_backs"]),
                    "exceptions_to_create": len(planned["exceptions_to_create"]),
                    "exceptions_to_resolve": len(planned["exceptions_to_resolve"]),
                    "report_path": str(report_path),
                },
            )
        logger.info("reconciliation finished", extra={"event": "reconcile.summary", "customer_id": cfg.customer_id, "report_path": str(report_path), **report["summary"]})
        return report
    finally:
        if dry_run:
            work_store.close()
            if temp_dir is not None:
                temp_dir.cleanup()
        if store is None:
            live_store.close()


# ----------------------------------------------------------------------- eval
def _write_json(path: os.PathLike | str, payload: dict) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return target


def eval_run(
    cfg: Any,
    env: Mapping[str, str],
    config_name: str,
    *,
    logger: Optional[logging.Logger] = None,
    report_path: Optional[os.PathLike | str] = None,
) -> dict:
    """Run the quality gates against the held-out sample and write eval_report.json."""
    logger = logger or logging.getLogger("cash_adapter.pipeline")
    target_path = Path(report_path or env.get("EVAL_REPORT_PATH", "eval_report.json"))
    report: dict[str, Any] = {
        "report_type": "eval",
        "customer_id": cfg.customer_id,
        "config": config_name,
        "erp_type": cfg.erp_type,
        "generated_at": utcnow(),
        "passed": False,
        "gates": [],
    }

    fixture_dir = REPO_ROOT / "evals" / "fixtures" / cfg.customer_id
    fixture_candidates = sorted(fixture_dir.glob("heldout_payments.*")) if fixture_dir.is_dir() else []
    labels_path = fixture_dir / "labels.json"
    if not fixture_candidates or not labels_path.is_file():
        report["error"] = f"held-out fixture or labels.json not found in {fixture_dir}"
        _write_json(target_path, report)
        logger.error("eval fixture missing", extra={"event": "eval.missing_fixture", "customer_id": cfg.customer_id, "path": str(fixture_dir)})
        return report

    fixture_path = fixture_candidates[0]
    labels: dict[str, Optional[str]] = json.loads(labels_path.read_text(encoding="utf-8"))
    data = fixture_path.read_bytes()
    rows = parse_payment_file(RawFile(fixture_path.name, data))

    # Gate 1: schema validation on every record.
    valid_records: list[dict] = []
    invalid_rows: list[dict] = []
    for index, raw_row in enumerate(rows):
        record, errors = validate_record(map_row(raw_row, cfg.field_mappings))
        case_id = str(raw_row.get("case_id") or raw_row.get("CaseId") or index + 1).strip()
        if errors:
            invalid_rows.append({"row": index + 2, "case_id": case_id, "errors": errors})
            continue
        record["payment_id"] = make_payment_id(cfg.customer_id, record)
        record["case_id"] = case_id
        valid_records.append(record)
    total_rows = len(rows)
    valid_count = len(valid_records)
    schema_pass = total_rows > 0 and valid_count == total_rows
    report["schema_validation"] = {
        "rows": total_rows,
        "valid": valid_count,
        "invalid": len(invalid_rows),
        "invalid_rows": invalid_rows,
        "pass": schema_pass,
    }

    # Gate 2: duplicate detection. Ingest the same content twice into a fresh store.
    dup_store = Storage(":memory:")
    pass1 = ingest_files(cfg, dup_store, [RawFile("eval_pass_1" + fixture_path.suffix, data)], logger)
    pass2 = ingest_files(cfg, dup_store, [RawFile("eval_pass_2" + fixture_path.suffix, data)], logger)
    dup_store.close()
    expected_duplicates = valid_count
    duplicate_pass = pass1["ingested"] == valid_count and pass2["duplicates"] == expected_duplicates
    report["duplicate_detection"] = {
        "first_pass_ingested": pass1["ingested"],
        "second_pass_duplicates": pass2["duplicates"],
        "expected_duplicates": expected_duplicates,
        "pass": duplicate_pass,
    }

    reference_path = fixture_dir / "allocations.json"
    financial_labels = json.loads(reference_path.read_text()) if reference_path.exists() else {}
    correct_amounts = correct_residuals = violations = 0
    # Gate 3: match accuracy against the manually matched labels.
    with tempfile.TemporaryDirectory() as tmp:
        client = MockNetSuiteClient(Path(tmp) / "mock_netsuite.json", REPO_ROOT / "src" / "mock_netsuite" / "data.json")
        engine = MatchingEngine(cfg, client.get_open_invoices(cfg.customer_id))
        tp = fp = fn = tn = labelled = 0
        cases: list[dict] = []
        for record in valid_records:
            result = engine.match(record)
            predicted = result.invoice_number if result.matched else None
            case_id = record["case_id"]
            allocations = {a.invoice_number: Decimal(str(a.amount_applied)) for a in result.allocations}
            residual = Decimal(str(result.leftover)) if result.matched else record["amount_usd"]
            if sum(allocations.values()) + residual != record["amount_usd"]:
                violations += 1
            if case_id in financial_labels:
                expected_amounts = {k: Decimal(v) for k, v in financial_labels[case_id].items()}
                correct_amounts += allocations == expected_amounts
                correct_residuals += residual == record["amount_usd"] - sum(expected_amounts.values())
            if case_id not in labels:
                cases.append({"case_id": case_id, "labelled": False, "predicted": predicted, "strategy": result.strategy})
                continue
            labelled += 1
            expected = labels[case_id]
            if expected is None:
                correct = predicted is None
                if predicted is None:
                    tn += 1
                else:
                    fp += 1
            else:
                correct = predicted == expected
                if predicted == expected:
                    tp += 1
                elif predicted is None:
                    fn += 1
                else:
                    fp += 1
                    fn += 1
            cases.append({
                "case_id": case_id,
                "labelled": True,
                "allocations": allocations,
                "unapplied": residual,
                "expected": expected,
                "predicted": predicted,
                "strategy": result.strategy,
                "confidence": result.confidence,
                "leftover": result.leftover,
                "correct": correct,
            })

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    min_precision = float(env.get("EVAL_MIN_PRECISION", "0.95"))
    min_recall = float(env.get("EVAL_MIN_RECALL", "0.90"))
    report["match_accuracy"] = {
        "fixture": str(fixture_path.relative_to(REPO_ROOT)),
        "labelled": labelled,
        "true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "true_negatives": tn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "cases": cases,
    }

    covered = (total_rows > 0 and len(labels) == total_rows and
               set(labels) == set(financial_labels) == {r["case_id"] for r in valid_records})
    report["financial"] = {
        "allocation_accuracy": correct_amounts / max(total_rows, 1),
        "unapplied_accuracy": correct_residuals / max(total_rows, 1),
        "conservation_violations": violations,
        "false_match_rate": fp / max(tp + fp, 1),
        "complete_labels": covered,
    }
    gates = [
        {"name": "financial_accuracy", "threshold": 1, "actual": min(correct_amounts, correct_residuals) / max(total_rows, 1),
         "pass": covered and violations == 0 and correct_amounts == correct_residuals == total_rows},
        {"name": "schema_validity", "threshold": 1.0, "actual": round(valid_count / total_rows, 4) if total_rows else 0.0, "pass": schema_pass},
        {"name": "duplicate_recall", "threshold": 1.0, "actual": round(pass2["duplicates"] / expected_duplicates, 4) if expected_duplicates else 0.0, "pass": duplicate_pass},
        {"name": "match_precision", "threshold": min_precision, "actual": round(precision, 4), "pass": precision >= min_precision},
        {"name": "match_recall", "threshold": min_recall, "actual": round(recall, 4), "pass": recall >= min_recall},
    ]
    report["gates"] = gates
    report["passed"] = all(gate["pass"] for gate in gates)
    _write_json(target_path, report)
    report["report_path"] = str(target_path)
    logger.info("eval finished", extra={"event": "eval.summary", "customer_id": cfg.customer_id, "passed": report["passed"], "precision": round(precision, 4), "recall": round(recall, 4), "report_path": str(target_path)})
    return report