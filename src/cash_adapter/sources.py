"""Payment file sources: read-only SFTP (or local folder) and CSV/Excel parsing."""

from __future__ import annotations

import csv
import fnmatch
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .config import ConfigError
from .retry import TransientError, with_retry

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_SAMPLE_FILE = REPO_ROOT / "data" / "sample_payment.csv"


@dataclass
class RawFile:
    name: str
    data: bytes


def _fetch_local(cfg: Any, env: Mapping[str, str]) -> list[RawFile]:
    root = Path(env.get("SFTP_LOCAL_DIR", "data"))
    directory = root / cfg.sftp_directory.lstrip("/")
    files: list[RawFile] = []
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if path.is_file() and fnmatch.fnmatch(path.name, cfg.file_pattern):
                files.append(RawFile(path.name, path.read_bytes()))
    if files:
        return files
    # Demo fallback: local mode without a payment drop file uses the tracked sample.
    if DEMO_SAMPLE_FILE.is_file():
        return [RawFile(DEMO_SAMPLE_FILE.name, DEMO_SAMPLE_FILE.read_bytes())]
    return files


def _fetch_remote(cfg: Any, env: Mapping[str, str]) -> list[RawFile]:
    import paramiko  # imported lazily so the local/demo path needs no SSH library

    host = cfg.sftp_host
    port = int(env.get("SFTP_PORT", "22"))
    username = env.get("SFTP_USERNAME")
    password = env.get("SFTP_PASSWORD")
    key_path = env.get("SFTP_PRIVATE_KEY_PATH")
    known_hosts_path = (env.get("SFTP_KNOWN_HOSTS_PATH") or "").strip()
    if not known_hosts_path:
        raise ConfigError(
            "SFTP_KNOWN_HOSTS_PATH is required for remote SFTP: set it to the path of a "
            "known_hosts file that holds the server host key"
        )
    if not Path(known_hosts_path).is_file():
        raise ConfigError(f"SFTP known_hosts file not found: {known_hosts_path}")

    def list_and_read() -> list[RawFile]:
        client = paramiko.SSHClient()
        client.load_host_keys(known_hosts_path)
        # Reject any server key that is not pinned in the known_hosts file.
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        connect_kwargs: dict[str, Any] = {"timeout": 20, "banner_timeout": 20}
        if key_path:
            connect_kwargs["key_filename"] = key_path
            connect_kwargs["look_for_keys"] = False
        else:
            connect_kwargs["password"] = password or None
        try:
            client.connect(host, port=port, username=username, **connect_kwargs)
            sftp = client.open_sftp()
            try:
                names = sorted(
                    name
                    for name in sftp.listdir(cfg.sftp_directory)
                    if fnmatch.fnmatch(name, cfg.file_pattern)
                )
                files: list[RawFile] = []
                for name in names:
                    remote_path = cfg.sftp_directory.rstrip("/") + "/" + name
                    # Read-only: we only open files for reading, never write or delete.
                    with sftp.open(remote_path, "rb") as handle:
                        files.append(RawFile(name, handle.read()))
                return files
            finally:
                sftp.close()
        except paramiko.BadHostKeyException as exc:
            raise ConfigError(f"SFTP host key mismatch for {host}: {exc}") from exc
        except paramiko.SSHException as exc:
            if "not found in known_hosts" in str(exc):
                raise ConfigError(
                    f"SFTP host key for {host}:{port} is not in {known_hosts_path}: {exc}"
                ) from exc
            raise TransientError(f"SFTP error: {exc}") from exc
        except OSError as exc:
            raise TransientError(f"SFTP connection error: {exc}") from exc
        finally:
            client.close()

    return with_retry(list_and_read, max_attempts=4, base_delay=0.5, max_delay=8.0)


def fetch_files(cfg: Any, env: Mapping[str, str]) -> list[RawFile]:
    """Download matching payment files. sftp_host == 'local' reads a local folder."""
    if str(cfg.sftp_host).lower() == "local":
        return _fetch_local(cfg, env)
    return _fetch_remote(cfg, env)


def parse_payment_file(raw: RawFile) -> list[dict[str, Any]]:
    """Parse CSV or Excel bytes into a list of row dicts keyed by header name."""
    lower = raw.name.lower()
    if lower.endswith((".xlsx", ".xlsm")):
        import openpyxl

        workbook = openpyxl.load_workbook(io.BytesIO(raw.data), read_only=True, data_only=True)
        try:
            sheet = workbook.active
            rows_iter = sheet.iter_rows(values_only=True)
            first = next(rows_iter, None)
            if first is None:
                return []
            headers = [str(h).strip() if h is not None else "" for h in first]
            out: list[dict[str, Any]] = []
            for values in rows_iter:
                if values is None or all(v is None or str(v).strip() == "" for v in values):
                    continue
                row: dict[str, Any] = {}
                for i, header in enumerate(headers):
                    if not header:
                        continue
                    row[header] = values[i] if i < len(values) else None
                out.append(row)
            return out
        finally:
            workbook.close()

    text = raw.data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    out = []
    for row in reader:
        cleaned = {(k or "").strip(): v for k, v in row.items() if k is not None}
        if not any(isinstance(v, str) and v.strip() for v in cleaned.values()):
            continue
        out.append(cleaned)
    return out
