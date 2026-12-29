"""ERP clients: simulated NetSuite (local mock) and an OAuth2 HTTP NetSuite client."""

from __future__ import annotations

import json
import logging
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Mapping, Optional

from mock_netsuite.netsuite_client import MockNetSuiteClient as SeededMockNetSuiteClient

from mock_netsuite.netsuite_client import InvalidPayment, exact_money

from .matching import OpenInvoice
from .retry import TransientError, with_retry

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SEED = REPO_ROOT / "src" / "mock_netsuite" / "data.json"


class ERPError(Exception):
    """Non-retryable ERP error (4xx other than 429, bad payload, etc.)."""


def _money(value: Any, *, positive: bool = False) -> Decimal:
    try:
        return exact_money(value, positive=positive)
    except InvalidPayment as exc:
        raise ERPError(str(exc)) from exc


def writeback_idempotency_key(customer_id: str, payment_id: str, invoice_number: str) -> str:
    """Stable key for one payment-to-invoice application; the same retry reuses it."""
    return f"{customer_id}:{payment_id}:{invoice_number}"


class MockNetSuiteClient:
    """Simulated NetSuite API backed by the shared seeded JSON client."""

    name = "netsuite-mock"

    def __init__(self, data_path: str | Path, seed_path: Optional[str | Path] = None):
        self.backend = SeededMockNetSuiteClient(data_path, seed_path or DEFAULT_SEED)

    def get_open_invoices(self, customer_id: str) -> list[OpenInvoice]:
        return [
            OpenInvoice(
                invoice_id=str(inv.get("invoice_id", "")),
                invoice_number=str(inv["invoice_number"]),
                customer_name=str(inv.get("customer_name", "")),
                balance_due=inv["balance_due"],
                currency=str(inv.get("currency", "USD")),
            )
            for inv in self.backend.get_open_invoices(customer_id)
        ]

    def apply_payment(self, customer_id: str, payment_id: str, invoice_number: str, amount: Decimal, paid_at: Optional[str] = None) -> dict:
        return self.backend.apply_payment(customer_id, payment_id, invoice_number, amount, paid_at)

    def create_exception(self, customer_id: str, payload: dict) -> dict:
        return self.backend.create_exception(customer_id, payload)

    def resolve_exception(self, customer_id: str, exception_id: str, resolution: Optional[str] = None) -> dict:
        return self.backend.resolve_exception(customer_id, exception_id, resolution)


class NetSuiteHttpClient:
    """NetSuite client with OAuth2 token flow and retry/backoff on 429/5xx."""

    name = "netsuite-http"

    def __init__(
        self,
        base_url: str,
        token_url: str,
        client_id: str,
        client_secret: str,
        *,
        realm_id: Optional[str] = None,
        max_attempts: int = 4,
        sleep=time.sleep,
        session: Any = None,
        logger: Optional[logging.Logger] = None,
    ):
        import requests

        self.base_url = base_url.rstrip("/")
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.realm_id = realm_id
        self.max_attempts = max_attempts
        self.sleep = sleep
        self.session = session or requests.Session()
        self.logger = logger or logging.getLogger("cash_adapter.erp")
        self._access_token: Optional[str] = None
        self._expires_at: float = 0.0

    # ------------------------------------------------------------- auth
    def _get_token(self) -> str:
        if self._access_token and time.time() < self._expires_at - 30:
            return self._access_token

        def call() -> None:
            response = self.session.post(
                self.token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                timeout=30,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise TransientError(f"token endpoint HTTP {response.status_code}", response.status_code)
            if response.status_code >= 400:
                raise ERPError(f"token endpoint HTTP {response.status_code}: {response.text[:300]}")
            body = response.json()
            self._access_token = body["access_token"]
            self._expires_at = time.time() + float(body.get("expires_in", 3600))

        def on_retry(attempt: int, delay: float, exc: BaseException) -> None:
            self.logger.warning(
                "retrying NetSuite token request",
                extra={"event": "erp.retry", "attempt": attempt, "delay_s": round(delay, 3), "error": str(exc)},
            )

        with_retry(call, max_attempts=self.max_attempts, sleep=self.sleep, on_retry=on_retry)
        return self._access_token  # type: ignore[return-value]

    # ---------------------------------------------------------- requests
    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        def call() -> dict:
            token = self._get_token()
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            if idempotency_key:
                headers["Idempotency-Key"] = idempotency_key
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                params=params,
                json=json_body,
                headers=headers,
                timeout=30,
            )
            if response.status_code == 401 and self._access_token:
                # The cached token was rejected: clear it so the next attempt fetches a fresh one.
                self._access_token = None
                self._expires_at = 0.0
                raise TransientError("NetSuite HTTP 401; refreshing token")
            if response.status_code == 429 or response.status_code >= 500:
                raise TransientError(f"NetSuite HTTP {response.status_code}", response.status_code)
            if response.status_code >= 400:
                raise ERPError(f"NetSuite HTTP {response.status_code}: {response.text[:300]}")
            return json.loads(response.text, parse_float=Decimal)

        def on_retry(attempt: int, delay: float, exc: BaseException) -> None:
            self.logger.warning(
                "retrying NetSuite request",
                extra={"event": "erp.retry", "method": method, "path": path, "attempt": attempt, "delay_s": round(delay, 3), "error": str(exc)},
            )

        return with_retry(call, max_attempts=self.max_attempts, sleep=self.sleep, on_retry=on_retry)

    def get_open_invoices(self, customer_id: str) -> list[OpenInvoice]:
        body = self._request("GET", "/invoice", params={"customer": customer_id, "status": "open"})
        return [
            OpenInvoice(
                invoice_id=str(inv.get("invoice_id", "")),
                invoice_number=str(inv["invoice_number"]),
                customer_name=str(inv.get("customer_name", "")),
                balance_due=_money(inv.get("balance_due")),
                currency=str(inv.get("currency", "USD")),
            )
            for inv in body.get("invoices", [])
        ]

    def apply_payment(self, customer_id: str, payment_id: str, invoice_number: str, amount: Decimal, paid_at: Optional[str] = None) -> dict:
        key = writeback_idempotency_key(customer_id, payment_id, invoice_number)
        return self._request(
            "POST",
            "/invoice/payment-applied",
            json_body={
                "customer_id": customer_id,
                "payment_id": payment_id,
                "invoice_number": invoice_number,
                "amount": str(_money(amount, positive=True)),
                "paid_at": paid_at,
                "idempotency_key": key,
            },
            idempotency_key=key,
        )

    def create_exception(self, customer_id: str, payload: dict) -> dict:
        payload = json.loads(json.dumps(payload, default=str, allow_nan=False))
        return self._request("POST", "/exception", json_body={"customer_id": customer_id, "payload": payload})

    def resolve_exception(self, customer_id: str, exception_id: str, resolution: Optional[str] = None) -> dict:
        return self._request(
            "POST",
            "/exception/resolve",
            json_body={"customer_id": customer_id, "exception_id": exception_id, "resolution": resolution or ""},
        )


def build_erp_client(cfg: Any, env: Mapping[str, str], logger: Optional[logging.Logger] = None) -> Any:
    """Only allow simulation in development without implicit HTTP configuration."""
    logger = logger or logging.getLogger("cash_adapter.erp")
    if cfg.erp_type != "netsuite":
        raise ERPError(f"Unsupported ERP type: {cfg.erp_type}")
    mode = env.get("NETSUITE_MODE", "auto").strip().lower()
    if mode not in {"mock", "auto", "http"}:
        raise ERPError("NETSUITE_MODE must be auto, mock or http")
    production = any(env.get(key, "").strip().lower() in {"production", "prod"}
                     for key in ("APP_ENV", "CASH_ADAPTER_ENV"))
    if production and mode == "mock":
        raise ERPError("NETSUITE_MODE=mock is forbidden in production")
    base_url = env.get("NETSUITE_BASE_URL", "").strip()
    client_id = env.get("NETSUITE_CLIENT_ID", "").strip()
    client_secret = env.get("NETSUITE_CLIENT_SECRET", "")
    token_url = env.get("NETSUITE_TOKEN_URL", "").strip()
    configured = any((base_url, client_id, client_secret.strip(), token_url))
    if production or mode == "http" or configured:
        if not all((base_url, client_id, client_secret.strip())):
            raise ERPError("NetSuite HTTP requires NETSUITE_BASE_URL, NETSUITE_CLIENT_ID and NETSUITE_CLIENT_SECRET")
        token_url = token_url or f"{base_url.rstrip('/')}/oauth/token"
        for url in (base_url, token_url):
            try:
                parts = urlsplit(url)
                valid = parts.hostname and parts.username is None and parts.port != 0
            except ValueError:
                raise ERPError("Invalid NetSuite endpoint") from None
            if not valid or parts.scheme not in ({"https"} if production else {"https", "http"}):
                raise ERPError("Invalid NetSuite endpoint; production requires HTTPS")
    if mode != "mock" and configured:
        logger.info("using NetSuite HTTP client", extra={"event": "erp.client", "client": "netsuite-http", "customer_id": cfg.customer_id})
        return NetSuiteHttpClient(
            base_url=str(base_url),
            token_url=token_url,
            client_id=str(client_id),
            client_secret=str(client_secret),
            realm_id=cfg.realm_id,
            logger=logger,
        )
    data_path = env.get("MOCK_NETSUITE_DATA", "data/mock_netsuite.json")
    seed_path = env.get("MOCK_NETSUITE_SEED", str(DEFAULT_SEED))
    logger.info("using simulated NetSuite client", extra={"event": "erp.client", "client": "netsuite-mock", "customer_id": cfg.customer_id, "erp_type": cfg.erp_type})
    return MockNetSuiteClient(data_path, seed_path)