"""Exception notifications: Slack webhook and email (SMTP)."""

from __future__ import annotations

import logging
import smtplib
import time
from email.message import EmailMessage
from typing import Any, Mapping, Optional

from .retry import TransientError, with_retry


def send_slack(
    webhook: Optional[str],
    text: str,
    *,
    logger: Optional[logging.Logger] = None,
    max_attempts: int = 4,
    sleep=time.sleep,
) -> bool:
    logger = logger or logging.getLogger("cash_adapter.notify")
    if not webhook:
        return False
    import requests

    def call() -> bool:
        response = requests.post(webhook, json={"text": text}, timeout=15)
        if response.status_code == 429 or response.status_code >= 500:
            raise TransientError(f"slack HTTP {response.status_code}", response.status_code)
        if response.status_code >= 400:
            raise RuntimeError(f"slack HTTP {response.status_code}: {response.text[:200]}")
        return True

    try:
        with_retry(call, max_attempts=max_attempts, base_delay=0.5, max_delay=4.0, sleep=sleep)
        logger.info("slack notification sent", extra={"event": "notify.slack", "status": "sent"})
        return True
    except Exception as exc:  # noqa: BLE001 - notification failure must not stop the run
        logger.warning("slack notification failed", extra={"event": "notify.slack", "status": "failed", "error": str(exc)})
        return False


def send_email(
    env: Mapping[str, str],
    to_address: Optional[str],
    subject: str,
    body: str,
    *,
    logger: Optional[logging.Logger] = None,
) -> bool:
    logger = logger or logging.getLogger("cash_adapter.notify")
    host = env.get("SMTP_HOST")
    if not host or not to_address:
        logger.info("email routing not configured; skipped", extra={"event": "notify.email", "status": "skipped"})
        return False
    port = int(env.get("SMTP_PORT", "587"))
    sender = env.get("SMTP_FROM") or env.get("SMTP_USERNAME") or "adapter@stuut.local"
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to_address
    message["Subject"] = subject
    message.set_content(body)
    try:
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            if port != 25:
                try:
                    smtp.starttls()
                except smtplib.SMTPNotSupportedError:
                    pass
            if env.get("SMTP_USERNAME"):
                smtp.login(env["SMTP_USERNAME"], env.get("SMTP_PASSWORD", ""))
            smtp.send_message(message)
        logger.info("email notification sent", extra={"event": "notify.email", "status": "sent", "to": to_address})
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("email notification failed", extra={"event": "notify.email", "status": "failed", "error": str(exc)})
        return False
