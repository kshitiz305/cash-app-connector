#!/usr/bin/env python3
"""Ingest CLI for the Stuut cash application adapter.

Usage:
  python src/adapter.py ingest --customer customer-a
  cd src && python adapter.py ingest --customer customer-a

Reads config/<customer>.yaml, downloads the most recent payment file over SFTP
(or falls back to data/sample_payment.csv in demo mode), validates each row,
and writes the records to data/<customer>.db table raw_payments.
"""

from __future__ import annotations

import argparse
import csv
import fnmatch
import io
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(__file__).resolve().parent
for entry in (str(SRC), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import yaml  # noqa: E402

from cash_adapter.schema import map_row, validate_record  # noqa: E402

ENV_PATTERN = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
TRUTHY = {"1", "true", "yes", "on"}
PAYMENT_SUFFIXES = (".csv", ".xlsx", ".xlsm")


class IngestError(Exception):
    """An error with a clear message and an exit code."""

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


def _print_error(message: str, exit_code: int = 2, extra: dict | None = None) -> int:
    payload: dict[str, Any] = {"error": message}
    if extra:
        payload.update(extra)
    print(json.dumps(payload), file=sys.stderr)
    return exit_code


def _resolve_placeholders(value: Any, env: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return ENV_PATTERN.sub(lambda match: env.get(match.group(1)) or "", value)
    if isinstance(value, list):
        return [_resolve_placeholders(item, env) for item in value]
    if isinstance(value, dict):
        return {key: _resolve_placeholders(item, env) for key, item in value.items()}
    return value


def load_customer_config(customer: str, env: Mapping[str, str]) -> dict[str, Any]:
    config_path = ROOT / "config" / f"{customer}.yaml"
    if not config_path.is_file():
        raise IngestError(f"config file not found: {config_path}", exit_code=2)
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise IngestError(f"cannot parse config {config_path.name}: {exc}", exit_code=2) from exc
    if not isinstance(raw, dict):
        raise IngestError(f"config {config_path.name} must be a YAML mapping", exit_code=2)
    cfg = _resolve_placeholders(raw, env)
    for key in ("sftp_directory", "file_pattern", "field_mappings"):
        if not cfg.get(key):
            raise IngestError(f"config {config_path.name} is missing {key}", exit_code=2)
    if not isinstance(cfg["field_mappings"], dict):
        raise IngestError(f"config {config_path.name}: field_mappings must be a mapping", exit_code=2)
    return cfg


def _first_env(env: Mapping[str, str], *names: str) -> tuple[str | None, str | None]:
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return value, name
    return None, None


def _fetch_most_recent_sftp(
    cfg: dict[str, Any],
    env: Mapping[str, str],
    host: str,
    user: str,
    key_path: str,
) -> tuple[str, bytes]:
    import paramiko

    port = int(env.get("SFTP_PORT", "22"))
    directory = str(cfg["sftp_directory"]).rstrip("/") or "/"
    pattern = str(cfg["file_pattern"])
    known_hosts_path = (env.get("SFTP_KNOWN_HOSTS_PATH") or "").strip()

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    if known_hosts_path:
        if not Path(known_hosts_path).is_file():
            raise IngestError(f"SFTP known_hosts file not found: {known_hosts_path}", exit_code=2)
        client.load_host_keys(known_hosts_path)

    try:
        client.connect(
            host,
            port=port,
            username=user,
            key_filename=key_path,
            look_for_keys=False,
            timeout=20,
            banner_timeout=20,
        )
        sftp = client.open_sftp()
        try:
            candidates: list[tuple[float, str]] = []
            for attr in sftp.listdir_attr(directory):
                name = attr.filename
                if not fnmatch.fnmatch(name, pattern):
                    continue
                if not name.lower().endswith(PAYMENT_SUFFIXES):
                    continue
                candidates.append((float(attr.st_mtime or 0), name))
            if not candidates:
                raise IngestError(f"no files match {pattern!r} in {directory}", exit_code=1)
            candidates.sort()
            file_name = candidates[-1][1]
            remote_path = directory + "/" + file_name
            with sftp.open(remote_path, "rb") as handle:
                data = handle.read()
            return file_name, data
        finally:
            sftp.close()
    finally:
        client.close()


def _sample_file() -> tuple[str, bytes]:
    sample_path = ROOT / "data" / "sample_payment.csv"
    if not sample_path.is_file():
        raise IngestError(f"sample payment file not found: {sample_path}", exit_code=1)
    return sample_path.name, sample_path.read_bytes()


def _parse_rows(file_name: str, data: bytes, field_mappings: dict[str, str]) -> tuple[list[dict], list[dict]]:
    records: list[dict] = []
    errors: list[dict] = []

    def add_row(raw_row: dict, line_number: int) -> None:
        mapped = map_row(raw_row, field_mappings)
        record, row_errors = validate_record(mapped)
        if row_errors:
            errors.append({"raw_file": file_name, "raw_line_number": line_number, "errors": row_errors})
            return
        assert record is not None
        record["raw_file"] = file_name
        record["raw_line_number"] = line_number
        records.append(record)

    suffix = Path(file_name).suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        import openpyxl

        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            sheet = workbook.active
            rows = sheet.iter_rows(values_only=True)
            header_row = next(rows, None)
            if header_row is None:
                return records, errors
            headers = [str(value).strip() if value is not None else "" for value in header_row]
            line_number = 1
            for values in rows:
                line_number += 1
                if values is None or all(value is None or str(value).strip() == "" for value in values):
                    continue
                raw_row = {
                    header: (values[index] if index < len(values) else None)
                    for index, header in enumerate(headers)
                    if header
                }
                add_row(raw_row, line_number)
        finally:
            workbook.close()
        return records, errors

    text = data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    for index, raw_row in enumerate(reader):
        line_number = index + 2  # header is line 1
        cleaned = {(key or "").strip(): value for key, value in raw_row.items() if key is not None}
        if not any(isinstance(value, str) and value.strip() for value in cleaned.values()):
            continue
        add_row(cleaned, line_number)
    return records, errors


def _write_raw_payments(db_path: Path, records: list[dict]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS raw_payments (
                paid_at TEXT NOT NULL,
                amount_usd REAL NOT NULL,
                payer_name TEXT NOT NULL,
                invoice_number TEXT,
                notes TEXT,
                payment_method TEXT,
                raw_file TEXT NOT NULL,
                raw_line_number INTEGER NOT NULL,
                PRIMARY KEY (raw_file, raw_line_number)
            )
            """
        )
        for record in records:
            conn.execute(
                """
                INSERT OR REPLACE INTO raw_payments
                    (paid_at, amount_usd, payer_name, invoice_number, notes, payment_method, raw_file, raw_line_number)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["paid_at"],
                    record["amount_usd"],
                    record["payer_name"],
                    record["invoice_number"],
                    record["notes"],
                    record["payment_method"],
                    record["raw_file"],
                    record["raw_line_number"],
                ),
            )
        conn.commit()
    finally:
        conn.close()


def cmd_ingest(customer: str, env: Mapping[str, str]) -> int:
    cfg = load_customer_config(customer, env)

    host = (env.get("SFTP_HOST") or "").strip()
    demo_mode = (env.get("DEMO_MODE") or "").strip().lower() in TRUTHY or host.lower() == "local"
    user, _ = _first_env(env, "SFTP_USER", "SFTP_USERNAME")
    key_path, _ = _first_env(env, "SFTP_KEY_PATH", "SFTP_PRIVATE_KEY_PATH")

    if demo_mode:
        try:
            if not host or host.lower() == "local" or not user or not key_path:
                raise IngestError("SFTP is not configured for demo mode; using local sample", exit_code=1)
            if not Path(key_path).is_file():
                raise IngestError(f"SFTP key file not found: {key_path}; using local sample", exit_code=1)
            file_name, data = _fetch_most_recent_sftp(cfg, env, host, user, key_path)
        except Exception as exc:  # noqa: BLE001 - demo mode falls back to the sample file
            if isinstance(exc, IngestError) and "known_hosts file not found" in str(exc):
                raise
            try:
                file_name, data = _sample_file()
            except IngestError:
                if isinstance(exc, IngestError):
                    raise
                raise IngestError(f"SFTP unreachable in demo mode ({exc}); fallback sample file missing", exit_code=1) from exc
    else:
        missing: list[str] = []
        if not host:
            missing.append("SFTP_HOST")
        if not user:
            missing.append("SFTP_USER")
        if not key_path:
            missing.append("SFTP_KEY_PATH")
        if missing:
            return _print_error(
                f"Missing required environment variable(s): {', '.join(missing)}",
                exit_code=2,
                extra={"missing": missing},
            )
        if not Path(key_path).is_file():
            return _print_error(f"SFTP_KEY_PATH file not found: {key_path}", exit_code=2)
        try:
            file_name, data = _fetch_most_recent_sftp(cfg, env, host, user, key_path)
        except IngestError as exc:
            return _print_error(str(exc), exit_code=exc.exit_code)
        except Exception as exc:  # noqa: BLE001
            return _print_error(f"SFTP unreachable: {exc}", exit_code=1)

    if not file_name.lower().endswith(PAYMENT_SUFFIXES):
        return _print_error(f"unsupported payment file type: {file_name}", exit_code=1)

    records, errors = _parse_rows(file_name, data, cfg["field_mappings"])
    db_path = ROOT / "data" / f"{customer}.db"
    _write_raw_payments(db_path, records)
    print(json.dumps({"file_name": file_name, "records_parsed": len(records), "errors": errors}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="adapter.py",
        description="Stuut cash application adapter - ingest payment files",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    ingest_parser = subparsers.add_parser("ingest", help="download and parse the newest payment file")
    ingest_parser.add_argument("--customer", required=True, help="config file stem, e.g. customer-a")
    args = parser.parse_args(argv)

    try:
        if args.command == "ingest":
            return cmd_ingest(args.customer, os.environ)
    except IngestError as exc:
        return _print_error(str(exc), exit_code=exc.exit_code)
    except Exception as exc:  # noqa: BLE001
        return _print_error(f"ingest failed: {exc}", exit_code=1)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
