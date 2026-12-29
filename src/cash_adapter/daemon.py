"""Cron-style scheduler: runs reconcile on the customer's sync_schedule."""

from __future__ import annotations

import logging
import os
import signal
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from .config import ConfigError, find_config_path, validate_config_file
from .pipeline import reconcile


def run_daemon(
    customer: str,
    config_dir: Path | str,
    *,
    write_back: bool = False,
    run_now: bool = True,
    stop_event: Optional[threading.Event] = None,
    logger: Optional[logging.Logger] = None,
) -> None:
    from croniter import croniter

    logger = logger or logging.getLogger("cash_adapter.daemon")
    stop = stop_event or threading.Event()
    if stop_event is None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: stop.set())
            except ValueError:
                pass

    next_run: Optional[datetime] = None
    while not stop.is_set():
        now = datetime.now()
        if next_run is None or now >= next_run:
            cfg = None
            try:
                path = find_config_path(config_dir, customer)
                cfg, issues = validate_config_file(path, os.environ)
                if issues or cfg is None:
                    raise ConfigError(f"invalid config {path.name}", issues)
                report = reconcile(cfg, os.environ, path.stem, write_back=write_back, logger=logger)
                logger.info("scheduled run complete", extra={"event": "daemon.run_complete", "customer_id": cfg.customer_id, "summary": report["summary"]})
            except Exception as exc:  # noqa: BLE001 - daemon must keep running
                logger.error("scheduled run failed", extra={"event": "daemon.run_failed", "customer": customer, "error": str(exc), "issues": getattr(exc, "issues", [])})
            if cfg is not None:
                try:
                    next_run = croniter(cfg.sync_schedule, datetime.now()).get_next(datetime)
                except Exception:  # noqa: BLE001
                    next_run = datetime.now() + timedelta(minutes=5)
            else:
                next_run = datetime.now() + timedelta(minutes=5)
            logger.info("next run scheduled", extra={"event": "daemon.next_run", "next_run": next_run.isoformat(timespec="seconds")})
        wait_seconds = max(0.0, (next_run - datetime.now()).total_seconds()) if next_run else 5.0
        stop.wait(min(wait_seconds, 30.0))