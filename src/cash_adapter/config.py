"""Per-customer config loading and validation.

A YAML file per customer in CONFIG_DIR (``config/``). Values written as
``{{ENV_VAR}}`` are filled from the environment. Secrets never live in the file.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from .schema import INTERNAL_FIELDS, REQUIRED_MAPPINGS

ENV_PATTERN = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
STRATEGIES = ("exact_invoice_reference", "fuzzy_customer_amount", "remittance_notes_regex")
LEFTOVER_ACTIONS = ("dlq", "exception")
ERP_TYPES = ("netsuite", "sap", "quickbooks")


class ConfigError(Exception):
    def __init__(self, message: str, issues: Optional[list[str]] = None):
        super().__init__(message)
        self.issues = issues or []


@dataclass
class MatchingRules:
    tolerance_pct: float = 2.0
    enabled_strategies: list[str] = field(default_factory=lambda: ["exact_invoice_reference"])
    fuzzy_name_threshold: float = 0.85
    max_match_attempts: int = 3
    remittance_patterns: list[dict] = field(default_factory=list)
    allow_multi_invoice: bool = False
    leftover_action: str = "dlq"
    minimum_score_gap: float = 0.05
    payer_aliases: dict[str, str] = field(default_factory=dict)


@dataclass
class ExceptionRouting:
    slack_webhook: Optional[str] = None
    email: Optional[str] = None
    create_stuut_dispute: bool = False


@dataclass
class ApprovalPolicy:
    enabled: bool = False
    dual_approval_at_usd: int = 10000
    auto_exact_below_usd: int = 0


@dataclass
class CustomerConfig:
    customer_id: str
    erp_type: str
    realm_id: Optional[str]
    account_id: Optional[str]
    sftp_host: str
    sftp_directory: str
    file_pattern: str
    matching_rules: MatchingRules
    field_mappings: dict[str, str]
    exception_routing: ExceptionRouting
    sync_schedule: str
    approval_policy: ApprovalPolicy = field(default_factory=ApprovalPolicy)


def _resolve_placeholders(value: Any, env: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        match = ENV_PATTERN.fullmatch(value.strip())
        if match:
            resolved = env.get(match.group(1))
            return resolved if resolved else None
        return ENV_PATTERN.sub(lambda mm: env.get(mm.group(1)) or "", value)
    if isinstance(value, list):
        return [_resolve_placeholders(item, env) for item in value]
    if isinstance(value, dict):
        return {key: _resolve_placeholders(item, env) for key, item in value.items()}
    return value


def _cron_is_valid(expression: Any) -> bool:
    if not isinstance(expression, str) or len(expression.split()) != 5:
        return False
    try:
        from croniter import croniter

        return bool(croniter.is_valid(expression))
    except ImportError:
        return True  # 5 fields present; croniter is installed in the runtime image


def validate_config_file(path: os.PathLike | str, env: Optional[Mapping[str, str]] = None) -> tuple[Optional[CustomerConfig], list[str]]:
    """Parse and validate one customer YAML. Returns (config or None, issues)."""
    env = os.environ if env is None else env
    path = Path(path)
    issues: list[str] = []

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, [f"config file not found: {path}"]
    except Exception as exc:  # noqa: BLE001
        return None, [f"cannot parse YAML: {exc}"]

    if not isinstance(raw, dict):
        return None, ["config root must be a mapping"]

    data = _resolve_placeholders(raw, env)

    customer_id = data.get("customer_id")
    if not isinstance(customer_id, str) or not customer_id.strip():
        issues.append("customer_id is required and must be a string")

    erp_type = data.get("erp_type")
    if erp_type not in ERP_TYPES:
        issues.append(f"erp_type must be one of {', '.join(ERP_TYPES)} (got {erp_type!r})")

    realm_id = data.get("realm_id")
    account_id = data.get("account_id")
    if erp_type == "netsuite" and not (isinstance(realm_id, str) and realm_id.strip()):
        issues.append("realm_id is required for erp_type netsuite (set the env var used in its {{...}} placeholder)")
    if erp_type in ("sap", "quickbooks") and not (isinstance(account_id, str) and account_id.strip()):
        issues.append(f"account_id is required for erp_type {erp_type} (set the env var used in its {{...}} placeholder)")

    sftp_host = data.get("sftp_host")
    if not isinstance(sftp_host, str) or not sftp_host.strip():
        issues.append("sftp_host is required (set the env var used in its {{...}} placeholder, or 'local')")
    sftp_directory = data.get("sftp_directory")
    if not isinstance(sftp_directory, str) or not sftp_directory.startswith("/"):
        issues.append("sftp_directory is required and must start with '/'")
    file_pattern = data.get("file_pattern")
    if not isinstance(file_pattern, str) or not file_pattern.strip():
        issues.append("file_pattern is required (glob, e.g. payment_*.csv)")

    # --- matching_rules ---
    raw_rules = data.get("matching_rules")
    rules = MatchingRules()
    if not isinstance(raw_rules, dict):
        issues.append("matching_rules is required and must be a mapping")
        raw_rules = {}
    else:
        tolerance = raw_rules.get("tolerance_pct")
        if not isinstance(tolerance, (int, float)) or isinstance(tolerance, bool) or not math.isfinite(tolerance) or tolerance < 0:
            issues.append("matching_rules.tolerance_pct must be a number >= 0")
        else:
            rules.tolerance_pct = float(tolerance)

        strategies = raw_rules.get("enabled_strategies")
        if not isinstance(strategies, list) or not strategies:
            issues.append("matching_rules.enabled_strategies must be a non-empty list")
        else:
            unknown = [s for s in strategies if s not in STRATEGIES]
            if unknown:
                issues.append(f"matching_rules.enabled_strategies has unknown entries: {', '.join(map(str, unknown))}. Allowed: {', '.join(STRATEGIES)}")
            rules.enabled_strategies = [s for s in strategies if s in STRATEGIES]

        threshold = raw_rules.get("fuzzy_name_threshold", 0.85)
        if not isinstance(threshold, (int, float)) or isinstance(threshold, bool) or not 0 < float(threshold) <= 1:
            issues.append("matching_rules.fuzzy_name_threshold must be a number in (0, 1]")
        else:
            rules.fuzzy_name_threshold = float(threshold)

        aliases = raw_rules.get("payer_aliases", {})
        if not isinstance(aliases, dict):
            issues.append("matching_rules.payer_aliases must map payer names to customer names")
        else:
            for alias, customer in aliases.items():
                if not all(isinstance(x, str) and x.strip() for x in (alias, customer)):
                    issues.append("matching_rules.payer_aliases requires nonempty names")
                elif alias.strip().casefold() in rules.payer_aliases:
                    issues.append("matching_rules.payer_aliases contains a duplicate payer")
                else:
                    rules.payer_aliases[alias.strip().casefold()] = customer.strip()

        gap = raw_rules.get("minimum_score_gap", rules.minimum_score_gap)
        if isinstance(gap, bool) or not isinstance(gap, (int, float)) or not 0 <= gap <= 1:
            issues.append("matching_rules.minimum_score_gap must be a number in [0, 1]")
        else:
            rules.minimum_score_gap = float(gap)

        attempts = raw_rules.get("max_match_attempts", 3)
        if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
            issues.append("matching_rules.max_match_attempts must be an integer >= 1")
        else:
            rules.max_match_attempts = attempts

        raw_patterns = raw_rules.get("remittance_patterns") or []
        if not isinstance(raw_patterns, list):
            issues.append("matching_rules.remittance_patterns must be a list")
            raw_patterns = []
        clean_patterns: list[dict] = []
        for i, item in enumerate(raw_patterns):
            if not isinstance(item, dict) or not isinstance(item.get("pattern"), str):
                issues.append(f"matching_rules.remittance_patterns[{i}] needs a 'pattern' string")
                continue
            try:
                compiled = re.compile(item["pattern"])
            except re.error as exc:
                issues.append(f"matching_rules.remittance_patterns[{i}].pattern is not a valid regex: {exc}")
                continue
            group = item.get("invoice_group", 1)
            if not isinstance(group, int) or isinstance(group, bool) or group < 0:
                issues.append(f"matching_rules.remittance_patterns[{i}].invoice_group must be an integer >= 0")
                continue
            if group > compiled.groups:
                issues.append(f"matching_rules.remittance_patterns[{i}].invoice_group {group} is out of range (pattern has {compiled.groups} capture groups)")
                continue
            prefix = item.get("invoice_prefix")
            if prefix is not None and not isinstance(prefix, str):
                issues.append(f"matching_rules.remittance_patterns[{i}].invoice_prefix must be a string")
                continue
            fixed_reference = item.get("invoice_reference")
            fixed_reference = fixed_reference.strip() if isinstance(fixed_reference, str) else ""
            if group == 0 and not fixed_reference:
                issues.append(f"matching_rules.remittance_patterns[{i}] needs invoice_group >= 1 or invoice_reference")
                continue
            entry = {"pattern": item["pattern"], "invoice_group": group}
            if prefix:
                entry["invoice_prefix"] = prefix
            if fixed_reference:
                entry["invoice_reference"] = fixed_reference
            clean_patterns.append(entry)
        rules.remittance_patterns = clean_patterns
        if "remittance_notes_regex" in rules.enabled_strategies and not clean_patterns:
            issues.append("matching_rules.remittance_patterns must contain at least one regex when remittance_notes_regex is enabled")

        multi = raw_rules.get("allow_multi_invoice", False)
        if not isinstance(multi, bool):
            issues.append("matching_rules.allow_multi_invoice must be true or false")
        else:
            rules.allow_multi_invoice = multi

        leftover = raw_rules.get("leftover_action", "dlq")
        if leftover not in LEFTOVER_ACTIONS:
            issues.append(f"matching_rules.leftover_action must be one of {', '.join(LEFTOVER_ACTIONS)} (got {leftover!r})")
        else:
            rules.leftover_action = leftover

    # --- field_mappings ---
    raw_mappings = data.get("field_mappings")
    mappings: dict[str, str] = {}
    if not isinstance(raw_mappings, dict) or not raw_mappings:
        issues.append("field_mappings is required and must be a non-empty mapping of file column -> internal field")
    else:
        seen_internal: set[str] = set()
        for column, internal in raw_mappings.items():
            if not isinstance(column, str) or not column.strip():
                issues.append("field_mappings keys must be non-empty column names")
                continue
            if internal not in INTERNAL_FIELDS:
                issues.append(f"field_mappings['{column}'] -> {internal!r} is not an internal field. Allowed: {', '.join(INTERNAL_FIELDS)}")
                continue
            if internal in seen_internal:
                issues.append(f"field_mappings maps more than one column to internal field '{internal}'")
            seen_internal.add(internal)
            mappings[column.strip()] = internal
        missing_internal = [f for f in REQUIRED_MAPPINGS if f not in seen_internal]
        if missing_internal:
            issues.append(f"field_mappings must map these internal fields: {', '.join(missing_internal)}")

    # --- exception_routing ---
    raw_routing = data.get("exception_routing") or {}
    routing = ExceptionRouting()
    if not isinstance(raw_routing, dict):
        issues.append("exception_routing must be a mapping")
    else:
        for key in ("slack_webhook", "email"):
            val = raw_routing.get(key)
            if val is not None and not isinstance(val, str):
                issues.append(f"exception_routing.{key} must be a string or null")
            else:
                setattr(routing, key, val or None)
        dispute = raw_routing.get("create_stuut_dispute", False)
        if not isinstance(dispute, bool):
            issues.append("exception_routing.create_stuut_dispute must be true or false")
        else:
            routing.create_stuut_dispute = dispute

    policy = ApprovalPolicy()
    raw_policy = data.get("approval_policy", {})
    if not isinstance(raw_policy, dict) or set(raw_policy) - vars(policy).keys():
        issues.append("approval_policy must be a mapping with known policy keys")
    else:
        policy = ApprovalPolicy(**raw_policy)
        if not isinstance(policy.enabled, bool):
            issues.append("approval_policy.enabled must be true or false")
        if type(policy.dual_approval_at_usd) is not int or policy.dual_approval_at_usd <= 0:
            issues.append("approval_policy.dual_approval_at_usd must be a positive integer")
        if type(policy.auto_exact_below_usd) is not int or policy.auto_exact_below_usd < 0:
            issues.append("approval_policy.auto_exact_below_usd must be a nonnegative integer")

    sync_schedule = data.get("sync_schedule")
    if not _cron_is_valid(sync_schedule):
        issues.append("sync_schedule must be a valid 5-field cron expression (e.g. '0 6 * * *')")

    if issues:
        return None, issues

    cfg = CustomerConfig(
        customer_id=customer_id.strip(),
        erp_type=erp_type,
        realm_id=realm_id if isinstance(realm_id, str) else None,
        account_id=account_id if isinstance(account_id, str) else None,
        sftp_host=sftp_host.strip(),
        sftp_directory=sftp_directory,
        file_pattern=file_pattern.strip(),
        matching_rules=rules,
        field_mappings=mappings,
        exception_routing=routing,
        sync_schedule=sync_schedule,
        approval_policy=policy,
    )
    return cfg, []


def find_config_path(config_dir: os.PathLike | str, customer: str) -> Path:
    """Find a config by file stem (customer-a) or by customer_id (bishop-lifting)."""
    directory = Path(config_dir)
    for ext in (".yaml", ".yml"):
        candidate = directory / f"{customer}{ext}"
        if candidate.is_file():
            return candidate
    if directory.is_dir():
        for candidate in sorted(directory.glob("*.y*ml")):
            try:
                data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and data.get("customer_id") == customer:
                return candidate
    raise ConfigError(f"no config found for customer '{customer}' in {directory.resolve()}")


def load_config(path: os.PathLike | str, env: Optional[Mapping[str, str]] = None) -> CustomerConfig:
    cfg, issues = validate_config_file(path, env)
    if issues or cfg is None:
        raise ConfigError(f"invalid config {Path(path).name}", issues)
    return cfg