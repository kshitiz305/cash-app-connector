#!/usr/bin/env python3
"""Stuut cash application & reconciliation adapter - CLI entry point.

Commands:
  python adapter.py ingest          --customer customer-a
  python adapter.py match           --customer customer-a
  python adapter.py reconcile       --customer customer-a --write-back
  python adapter.py reconcile       --customer customer-a --dry-run
  python adapter.py eval            --customer customer-a
  python adapter.py config-validate --customer customer-a
  python adapter.py list-dlq        --customer customer-a
  python adapter.py close-dlq       --customer customer-a --payment-id <id> --note "..."
  python adapter.py daemon          --customer customer-a
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from functools import partial

from pathlib import Path

encode = partial(json.dumps, default=str)

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
for entry in (str(ROOT), str(SRC)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cash_adapter.config import ConfigError, find_config_path, load_config, validate_config_file  # noqa: E402
from cash_adapter.daemon import run_daemon  # noqa: E402
from cash_adapter.erp import build_erp_client  # noqa: E402
from cash_adapter.logging_setup import configure_logging, get_logger  # noqa: E402
from cash_adapter.metrics import start_metrics_server  # noqa: E402
from cash_adapter.pipeline import eval_run, ingest_files, match_payments, reconcile  # noqa: E402
from cash_adapter.sources import fetch_files  # noqa: E402
from cash_adapter.storage import Storage  # noqa: E402


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE pairs from .env without overriding existing env vars."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _customer(cfg, config_name: str) -> dict:
    return {
        "customer": config_name,
        "customer_id": cfg.customer_id,
        "erp_type": cfg.erp_type,
        "sync_schedule": cfg.sync_schedule,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="adapter.py", description="Stuut cash application & reconciliation adapter")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--customer", required=True, help="config file stem (customer-a) or customer_id (bishop-lifting)")
        p.add_argument("--config-dir", default=os.environ.get("CONFIG_DIR", str(ROOT / "config")), help="directory with per-customer YAML files")

    for name in ("ingest", "match", "reconcile", "eval", "config-validate", "daemon", "list-dlq", "close-dlq", "reopen-dlq"):
        p = sub.add_parser(name)
        add_common(p)
        if name == "reconcile":
            p.add_argument("--write-back", action="store_true", help="push matched payments and exceptions to the ERP")
            p.add_argument(
                "--dry-run",
                action="store_true",
                help="show which ERP writes reconcile would make, without changing the ERP or local state",
            )
        if name == "daemon":
            run_group = p.add_mutually_exclusive_group()
            run_group.add_argument("--run-now", dest="run_now", action="store_true", default=True, help="run reconciliation at start (default)")
            run_group.add_argument("--no-run-now", dest="run_now", action="store_false", help="wait for the first scheduled run instead of running at start")
            posting = p.add_mutually_exclusive_group()
            posting.add_argument("--write-back", action="store_true", help="explicitly enable ERP writes")
            posting.add_argument("--no-write-back", dest="write_back", action="store_false")
            p.set_defaults(write_back=False)
        if name == "list-dlq":
            p.add_argument(
                "--status",
                choices=("open", "dead_letter"),
                default=None,
                help="show only rows with this status (default: open and dead_letter)",
            )
        if name in ("close-dlq", "reopen-dlq"):
            p.add_argument("--payment-id", action="append", required=True, help="DLQ payment_id to close after review; repeat the flag for several rows")
            p.add_argument("--note", default=None, help="short review note stored as the resolution")

    args = parser.parse_args(argv)
    _load_dotenv(ROOT / ".env")
    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    logger = get_logger("cash_adapter.cli")
    env = os.environ

    try:
        config_path = find_config_path(args.config_dir, args.customer)
    except ConfigError as exc:
        print(encode({"error": str(exc)}), file=sys.stderr)
        return 2

    if args.command == "config-validate":
        cfg, issues = validate_config_file(config_path, env)
        result = {
            "config_file": str(config_path),
            "valid": not issues and cfg is not None,
            "issues": issues,
        }
        if cfg is not None:
            result.update(_customer(cfg, config_path.stem))
        # Single-line JSON result so stdout stays a clean JSON-lines stream next to the logs.
        print(encode(result))
        logger.info("config validated", extra={"event": "config.validate", "config_file": str(config_path), "valid": result["valid"], "issues": issues})
        return 0 if result["valid"] else 2

    try:
        cfg = load_config(config_path, env)
    except ConfigError as exc:
        print(encode({"error": str(exc), "issues": exc.issues}, indent=2), file=sys.stderr)
        logger.error("config invalid", extra={"event": "config.invalid", "config_file": str(config_path), "issues": exc.issues})
        return 2
    config_name = config_path.stem

    try:
        if args.command == "ingest":
            db_path = Path(env.get("DB_PATH", "data/adapter.sqlite"))
            raw_db_path = db_path.parent / f"{config_name}.db"
            store = Storage(db_path)
            files = fetch_files(cfg, env)
            summary = ingest_files(cfg, store, files, logger, raw_db_path=raw_db_path)
            print(encode({"command": "ingest", **_customer(cfg, config_name), "raw_payments_db": str(raw_db_path), "summary": summary}))
            return 0

        if args.command == "match":
            store = Storage(env.get("DB_PATH", "data/adapter.sqlite"))
            erp = build_erp_client(cfg, env, logger)
            summary = match_payments(cfg, store, erp, logger)
            print(encode({"command": "match", **_customer(cfg, config_name), "summary": summary}))
            return 0

        if args.command == "reconcile":
            report = reconcile(
                cfg, env, config_name,
                write_back=bool(args.write_back),
                dry_run=bool(args.dry_run),
                logger=logger,
            )
            print(encode({
                "command": "reconcile",
                **_customer(cfg, config_name),
                "dry_run": report["dry_run"],
                "report_path": report["report_path"],
                "summary": report["summary"],
                "write_back": report["write_back"],
                "planned": report["planned"],
                "dlq": report["dlq"],
                "totals": report["totals"],
            }))
            return 0

        if args.command == "list-dlq":
            store = Storage(env.get("DB_PATH", "data/adapter.sqlite"))
            statuses = (args.status,) if args.status else ("open", "dead_letter")
            rows = store.dlq_entries(cfg.customer_id, statuses)
            print(encode({
                "command": "list-dlq",
                **_customer(cfg, config_name),
                "status": args.status or "all",
                "count": len(rows),
                "rows": rows,
            }))
            return 0

        if args.command in ("close-dlq", "reopen-dlq"):
            store = Storage(env.get("DB_PATH", "data/adapter.sqlite"))
            closed: list[dict] = []
            failed: list[dict] = []
            for payment_id in args.payment_id:
                try:
                    from cash_adapter.pipeline import ledger_lock
                    with ledger_lock(store.path):
                        transition = store.close_dlq if args.command == "close-dlq" else store.reopen_dlq
                        closed.append(transition(cfg.customer_id, payment_id, args.note))
                except ValueError as exc:
                    failed.append({"payment_id": payment_id, "error": str(exc)})
            print(encode({"command": args.command, **_customer(cfg, config_name), ("closed" if args.command == "close-dlq" else "reopened"): closed, "failed": failed}))
            return 0 if not failed else 2

        if args.command == "eval":
            report = eval_run(cfg, env, config_name, logger=logger)
            print(encode(report))
            return 0 if report.get("passed") else 1

        if args.command == "daemon":
            logger.info("starting daemon", extra={"event": "daemon.start", **_customer(cfg, config_name), "write_back": args.write_back})
            metrics_server = None
            metrics_store = None
            try:
                metrics_host = env.get("METRICS_HOST", "127.0.0.1")
                metrics_port = int(env.get("METRICS_PORT", "9090"))
                metrics_store = Storage(env.get("DB_PATH", "data/adapter.sqlite"))
                metrics_server = start_metrics_server(
                    metrics_store, cfg.customer_id, config_name,
                    host=metrics_host, port=metrics_port, logger=logger,
                )
            except Exception as exc:  # noqa: BLE001 - the daemon still runs without the endpoint
                logger.error("could not start metrics endpoint", extra={"event": "metrics.error", "error": str(exc)})
                if metrics_store is not None:
                    metrics_store.close()
                    metrics_store = None
                metrics_server = None
            try:
                run_daemon(
                    cfg.customer_id,
                    args.config_dir,
                    write_back=args.write_back,
                    run_now=args.run_now,
                    logger=logger,
                )
            finally:
                if metrics_server is not None:
                    metrics_server.shutdown()
                    metrics_server.server_close()
                if metrics_store is not None:
                    metrics_store.close()
            return 0
    except Exception as exc:  # noqa: BLE001
        logger.exception("command failed", extra={"event": "cli.error", "command": args.command, "error": str(exc)})
        print(encode({"error": str(exc), "command": args.command}), file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())