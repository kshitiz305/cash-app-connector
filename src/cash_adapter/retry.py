"""Retry helper with exponential backoff for transient HTTP/SFTP errors."""

from __future__ import annotations

import random
import time
from typing import Callable, Optional, TypeVar

T = TypeVar("T")


class TransientError(Exception):
    """An error that is worth retrying (HTTP 429, HTTP 5xx, network trouble)."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, TransientError):
        return exc.status is None or exc.status == 429 or 500 <= exc.status < 600
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    status = getattr(exc, "status", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    module = getattr(exc.__class__, "__module__", "") or ""
    if module.startswith(("requests", "urllib3")):
        return True
    return False


def with_retry(
    fn: Callable[[], T],
    *,
    max_attempts: int = 4,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Optional[Callable[[int, float, BaseException], None]] = None,
) -> T:
    """Call fn. Retry with exponential backoff on retryable errors.

    Non-retryable errors are raised at once. Jitter is 10% to avoid a thundering herd.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - we re-raise when not retryable
            if attempt >= max_attempts or not is_retryable(exc):
                raise
            delay = min(max_delay, base_delay * (2 ** (attempt - 1))) * (0.9 + 0.2 * random.random())
            if on_retry is not None:
                on_retry(attempt, delay, exc)
            sleep(delay)
