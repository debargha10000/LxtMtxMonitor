"""Configuration loader, environment secret resolver, and schema validator.

Beginner's guide:
    This project intentionally separates **what the monitor does** (hosts, paths,
    filename regexes, time thresholds, email routing in ``config/config.json``)
    from **sensitive passwords** (stored in ``.env`` or OS environment variables).

    How loading works:
        1. ``load_config()`` reads ``.env`` (if present) into environment variables.
        2. It reads and parses the JSON config file.
        3. Helper functions like ``_require_str()``, ``_require_int()``, and
           ``_validate_regex()`` verify every single field at startup so typos or
           missing passwords fail immediately with a clear error message instead
           of crashing halfway through a monitoring run.
        4. All settings are returned as immutable (``frozen=True``) dataclasses
           so nothing can accidentally modify config during execution.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

VALID_WEEKDAYS = {
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
}
VALID_REPORT_FORMATS = {"html", "json", "csv"}
VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class ConfigError(ValueError):
    """Raised when configuration JSON or required environment secrets are invalid."""


def _require_dict(parent: dict[str, Any], key: str, context: str) -> dict[str, Any]:
    """Extract a required JSON object or raise a descriptive ConfigError."""
    val = parent.get(key)
    if not isinstance(val, dict):
        raise ConfigError(f"Missing or invalid object '{context}.{key}'.")
    return val


def _require_str(
    parent: dict[str, Any],
    key: str,
    context: str,
    allow_empty: bool = False,
) -> str:
    """Extract a required string field and optionally reject blank values."""
    val = parent.get(key)
    if not isinstance(val, str):
        raise ConfigError(f"Missing or invalid string '{context}.{key}'.")
    stripped = val.strip()
    if not allow_empty and not stripped:
        raise ConfigError(f"Configuration field '{context}.{key}' cannot be empty.")
    return stripped


def _optional_str(parent: dict[str, Any], key: str, default: str = "") -> str:
    """Extract an optional string field, treating null/missing as the default."""
    val = parent.get(key, default)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ConfigError(f"Configuration field '{key}' must be a string.")
    return val.strip()


def _require_int(
    parent: dict[str, Any],
    key: str,
    context: str,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    """Extract a required integer field (rejecting booleans) with bounds checks."""
    val = parent.get(key)
    # In Python bool subclasses int, so explicitly exclude booleans here.
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"Missing or invalid integer '{context}.{key}'.")
    if min_value is not None and val < min_value:
        raise ConfigError(f"'{context}.{key}' must be >= {min_value} (got {val}).")
    if max_value is not None and val > max_value:
        raise ConfigError(f"'{context}.{key}' must be <= {max_value} (got {val}).")
    return val


def _optional_int(
    parent: dict[str, Any],
    key: str,
    context: str,
    min_value: int | None = None,
) -> int | None:
    """Extract an integer threshold that may be explicitly set to null (disabled)."""
    val = parent.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"'{context}.{key}' must be an integer or null.")
    if min_value is not None and val < min_value:
        raise ConfigError(f"'{context}.{key}' must be >= {min_value} (got {val}).")
    return val


def _require_bool(parent: dict[str, Any], key: str, context: str) -> bool:
    """Extract a required boolean field."""
    val = parent.get(key)
    if not isinstance(val, bool):
        raise ConfigError(f"Missing or invalid boolean '{context}.{key}'.")
    return val


def _require_str_list(parent: dict[str, Any], key: str, context: str) -> list[str]:
    """Extract a required list of strings and strip surrounding whitespace."""
    val = parent.get(key)
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ConfigError(f"Missing or invalid string list '{context}.{key}'.")
    return [item.strip() for item in val]


def _validate_regex(pattern: str, context: str) -> str:
    """Compile a configured regex at load time so syntax errors fail immediately."""
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ConfigError(f"Invalid regex at '{context}': {exc}") from exc
    return pattern


def _validate_hhmm(value: str, context: str) -> str:
    """Verify a 24-hour HH:MM time string."""
    parts = value.split(":")
    if len(parts) != 2:
        raise ConfigError(f"'{context}' must be in HH:MM format (got '{value}').")
    try:
        hour, minute = int(parts[0]), int(parts[1])
        time(hour=hour, minute=minute)
    except ValueError as exc:
        raise ConfigError(
            f"'{context}' must be a valid 24h HH:MM time (got '{value}')."
        ) from exc
    return value


def _validate_weekdays(days: Iterable[str], context: str) -> list[str]:
    """Validate weekday names against standard full English day names."""
    result: list[str] = []
    for day in days:
        if day not in VALID_WEEKDAYS:
            raise ConfigError(f"Invalid weekday '{day}' in '{context}'.")
        result.append(day)
    return result


def _resolve_env_value(env_var_name: str) -> str:
    """Safely look up a secret or credential from process environment variables."""
    if not env_var_name:
        return ""
    return os.getenv(env_var_name, "").strip()


@dataclass(frozen=True)
class GeneralConfig:
    """Global runtime, logging, and state persistence settings."""

    environment: str
    monitor_interval_minutes: int
    log_directory: str
    log_level: str
    max_log_retention_days: int
    state_file_path: str


@dataclass(frozen=True)
class ActiveHoursConfig:
    """Optional time-of-day window for rolling inactivity alerts."""

    enabled: bool
    start: str
    end: str


@dataclass(frozen=True)
class ExpectedScheduleConfig:
    """Optional daily arrival cutoff expectation."""

    enabled: bool
    days_of_week: list[str]
    expected_by_time: str


@dataclass(frozen=True)
class SFTPConnectionConfig:
    """SFTP connection and authentication settings."""

    host: str
    port: int
    username: str
    auth_type: str  # "password" or "key"
    password_env_var: str
    ssh_key_path: str
    host_key_policy: str  # "strict" or "auto_add"
    known_hosts_path: str
    timeout_seconds: int

    def resolve_password(self) -> str:
        """Read the SFTP password from the configured environment variable."""
        return _resolve_env_value(self.password_env_var)


@dataclass(frozen=True)
class SFTPFileRules:
    """Allowed file extensions and naming patterns for an SFTP flow."""

    allowed_extensions: list[str]
    filename_pattern: str
    ignore_patterns: list[str]


@dataclass(frozen=True)
class SFTPThresholds:
    """Age and absence thresholds for an SFTP flow."""

    stuck_minutes: int
    inactivity_minutes: int | None
    inactivity_active_days: list[str]
    inactivity_active_hours: ActiveHoursConfig
    expected_schedule: ExpectedScheduleConfig


@dataclass(frozen=True)
class SFTPFlowConfig:
    """Configuration for one logical SFTP file flow (for example LXT or MTX)."""

    name: str
    enabled: bool
    connection: SFTPConnectionConfig
    remote_directory: str
    file_rules: SFTPFileRules
    thresholds: SFTPThresholds


@dataclass(frozen=True)
class NetworkShareConnectionConfig:
    """SMB or local filesystem connection settings for the network share."""

    mode: str  # "smb" or "local"
    host: str
    share_path: str
    username_env_var: str
    password_env_var: str
    timeout_seconds: int

    def resolve_credentials(self) -> tuple[str, str]:
        """Return (username, password) from configured environment variables."""
        return (
            _resolve_env_value(self.username_env_var),
            _resolve_env_value(self.password_env_var),
        )


@dataclass(frozen=True)
class NetworkSharePatterns:
    """Filename and directory patterns across network share extraction stages."""

    inbound_zip: str
    extracted_xml: str
    date_folder: str
    lxt_file: str
    archive_subfolder: str
    ignored_root_files: list[str]
    ignored_root_extensions: list[str]


@dataclass(frozen=True)
class NetworkShareThresholds:
    """Stall, corruption, and arrival absence thresholds for the network share."""

    zip_stuck_minutes: int
    xml_stuck_minutes: int
    lxt_unprocessed_minutes: int
    zero_byte_grace_minutes: int
    zip_inactivity_minutes: int | None
    inactivity_active_days: list[str]
    inactivity_active_hours: ActiveHoursConfig
    expected_schedule: ExpectedScheduleConfig


@dataclass(frozen=True)
class NetworkShareConfig:
    """Configuration for monitoring the LXT network share pipeline."""

    enabled: bool
    name: str
    connection: NetworkShareConnectionConfig
    patterns: NetworkSharePatterns
    thresholds: NetworkShareThresholds


@dataclass(frozen=True)
class SmtpConfig:
    """SMTP delivery settings with secret resolution from environment variables."""

    host: str
    port: int
    security: str  # "starttls", "ssl", or "none"
    auth_mode: str  # "login" or "none"
    username_env_var: str
    password_env_var: str
    from_address: str
    from_address_env_var: str
    envelope_from: str | None
    timeout_seconds: int

    def resolve_credentials(self) -> tuple[str, str]:
        """Return (username, password) from configured environment variables."""
        return (
            _resolve_env_value(self.username_env_var),
            _resolve_env_value(self.password_env_var),
        )

    def resolve_from_address(self) -> str:
        """Return the sender address from config or the configured env variable."""
        if self.from_address:
            return self.from_address
        return _resolve_env_value(self.from_address_env_var)


@dataclass(frozen=True)
class AlertingConfig:
    """Alert delivery, throttling, and per-issue recipient routing configuration."""

    enabled: bool
    smtp: SmtpConfig
    subject_prefix: str
    cooldown_minutes: int
    send_recovery_alert: bool
    dry_run_mailbox_dir: str
    recipient_groups: dict[str, list[str]]
    routing_rules: dict[str, list[str]]

    def resolve_recipients(self, issue_code: str) -> list[str]:
        """Expand routing targets (group names or addresses) for an issue code."""
        targets = self.routing_rules.get(issue_code)
        if targets is None:
            targets = self.routing_rules.get("*", [])
        return expand_recipient_targets(targets, self.recipient_groups)


@dataclass(frozen=True)
class LocalReportConfig:
    """Settings for saving monitoring reports to disk."""

    enabled: bool
    directory: str
    formats: list[str]
    retention_days: int


@dataclass(frozen=True)
class EmailReportConfig:
    """Settings for emailing monitoring reports."""

    enabled: bool
    recipients: list[str]
    subject_prefix: str
    schedule_mode: str  # "every_run" or "daily_at"
    send_at_time: str


@dataclass(frozen=True)
class ReportingConfig:
    """Monitoring report generation and delivery settings."""

    enabled: bool
    save_local: LocalReportConfig
    send_email: EmailReportConfig


@dataclass(frozen=True)
class AppConfig:
    """Top-level validated application configuration."""

    general: GeneralConfig
    sftp_flows: list[SFTPFlowConfig]
    network_share: NetworkShareConfig
    alerting: AlertingConfig
    reporting: ReportingConfig
    base_dir: Path = field(default_factory=Path.cwd)

    def resolve_path(self, path_str: str) -> Path:
        """Resolve relative paths against base_dir; preserve absolute/UNC paths."""
        if path_str.startswith("\\\\"):
            return Path(path_str)
        path = Path(path_str)
        if path.is_absolute():
            return path
        return (self.base_dir / path).resolve()


def expand_recipient_targets(
    targets: Iterable[str],
    recipient_groups: dict[str, list[str]],
) -> list[str]:
    """Resolve group names and direct email strings into a deduplicated list."""
    resolved: list[str] = []
    seen: set[str] = set()
    for target in targets:
        entries = recipient_groups.get(target, [target] if "@" in target else [])
        for addr in entries:
            clean = addr.strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                resolved.append(clean)
    return resolved


def _parse_active_hours(raw: dict[str, Any], context: str) -> ActiveHoursConfig:
    """Parse and validate an active-hours window block."""
    enabled = _require_bool(raw, "enabled", context)
    start = _validate_hhmm(_require_str(raw, "start", context), f"{context}.start")
    end = _validate_hhmm(_require_str(raw, "end", context), f"{context}.end")
    return ActiveHoursConfig(enabled=enabled, start=start, end=end)


def _parse_expected_schedule(
    raw: dict[str, Any],
    context: str,
) -> ExpectedScheduleConfig:
    """Parse and validate a daily expected-arrival schedule block."""
    enabled = _require_bool(raw, "enabled", context)
    days_raw = _require_str_list(raw, "days_of_week", context)
    days = _validate_weekdays(days_raw, f"{context}.days_of_week")
    expected_by = _validate_hhmm(
        _require_str(raw, "expected_by_time", context),
        f"{context}.expected_by_time",
    )
    return ExpectedScheduleConfig(
        enabled=enabled,
        days_of_week=days,
        expected_by_time=expected_by,
    )


def _parse_sftp_flows(raw_list: Any) -> list[SFTPFlowConfig]:
    """Parse and validate all configured SFTP pipeline flows (such as LXT/MTX)."""
    if not isinstance(raw_list, list) or not raw_list:
        raise ConfigError("'sftp_flows' must be a non-empty list of SFTP flow objects.")

    flows: list[SFTPFlowConfig] = []
    seen_names: set[str] = set()

    for idx, item in enumerate(raw_list):
        ctx = f"sftp_flows[{idx}]"
        if not isinstance(item, dict):
            raise ConfigError(f"'{ctx}' must be an object.")

        name = _require_str(item, "name", ctx)
        if name.lower() in seen_names:
            raise ConfigError(f"Duplicate SFTP flow name '{name}'.")
        seen_names.add(name.lower())

        enabled = _require_bool(item, "enabled", ctx)
        conn_raw = _require_dict(item, "connection", ctx)
        conn_ctx = f"{ctx}.connection"

        auth_type = _require_str(conn_raw, "auth_type", conn_ctx).lower()
        if auth_type not in {"password", "key"}:
            raise ConfigError(f"'{conn_ctx}.auth_type' must be 'password' or 'key'.")

        host_key_policy = _require_str(conn_raw, "host_key_policy", conn_ctx).lower()
        if host_key_policy not in {"strict", "auto_add"}:
            raise ConfigError(f"'{conn_ctx}.host_key_policy' must be 'strict' or 'auto_add'.")

        connection = SFTPConnectionConfig(
            host=_require_str(conn_raw, "host", conn_ctx),
            port=_require_int(conn_raw, "port", conn_ctx, min_value=1, max_value=65535),
            username=_require_str(conn_raw, "username", conn_ctx),
            auth_type=auth_type,
            password_env_var=_optional_str(conn_raw, "password_env_var"),
            ssh_key_path=_optional_str(conn_raw, "ssh_key_path"),
            host_key_policy=host_key_policy,
            known_hosts_path=_optional_str(conn_raw, "known_hosts_path"),
            timeout_seconds=_require_int(conn_raw, "timeout_seconds", conn_ctx, min_value=1),
        )

        # Only enforce secret presence for enabled flows so inactive flows do not block runs.
        if enabled:
            if connection.auth_type == "password" and not connection.resolve_password():
                raise ConfigError(
                    f"SFTP flow '{name}' requires password env var "
                    f"'{connection.password_env_var}' to be set."
                )
            if connection.auth_type == "key" and not connection.ssh_key_path:
                raise ConfigError(
                    f"SFTP flow '{name}' uses auth_type='key' but 'ssh_key_path' is empty."
                )

        remote_directory = _require_str(item, "remote_directory", ctx)
        rules_raw = _require_dict(item, "file_rules", ctx)
        rules_ctx = f"{ctx}.file_rules"

        raw_exts = _require_str_list(rules_raw, "allowed_extensions", rules_ctx)
        allowed_exts = [ext.lower() for ext in raw_exts]
        filename_pattern = _validate_regex(
            _require_str(rules_raw, "filename_pattern", rules_ctx),
            f"{rules_ctx}.filename_pattern",
        )
        ignore_patterns = [
            _validate_regex(pat, f"{rules_ctx}.ignore_patterns")
            for pat in _require_str_list(rules_raw, "ignore_patterns", rules_ctx)
        ]
        file_rules = SFTPFileRules(
            allowed_extensions=allowed_exts,
            filename_pattern=filename_pattern,
            ignore_patterns=ignore_patterns,
        )

        thresh_raw = _require_dict(item, "thresholds", ctx)
        thresh_ctx = f"{ctx}.thresholds"
        active_days = _validate_weekdays(
            _require_str_list(thresh_raw, "inactivity_active_days", thresh_ctx),
            f"{thresh_ctx}.inactivity_active_days",
        )
        thresholds = SFTPThresholds(
            stuck_minutes=_require_int(thresh_raw, "stuck_minutes", thresh_ctx, min_value=1),
            inactivity_minutes=_optional_int(
                thresh_raw, "inactivity_minutes", thresh_ctx, min_value=1
            ),
            inactivity_active_days=active_days,
            inactivity_active_hours=_parse_active_hours(
                _require_dict(thresh_raw, "inactivity_active_hours", thresh_ctx),
                f"{thresh_ctx}.inactivity_active_hours",
            ),
            expected_schedule=_parse_expected_schedule(
                _require_dict(thresh_raw, "expected_schedule", thresh_ctx),
                f"{thresh_ctx}.expected_schedule",
            ),
        )

        flows.append(
            SFTPFlowConfig(
                name=name,
                enabled=enabled,
                connection=connection,
                remote_directory=remote_directory,
                file_rules=file_rules,
                thresholds=thresholds,
            )
        )

    return flows


def _parse_network_share(raw: dict[str, Any]) -> NetworkShareConfig:
    """Parse and validate network share connection, patterns, and thresholds."""
    ctx = "network_share"
    enabled = _require_bool(raw, "enabled", ctx)
    name = _require_str(raw, "name", ctx)

    conn_raw = _require_dict(raw, "connection", ctx)
    conn_ctx = f"{ctx}.connection"
    mode = _require_str(conn_raw, "mode", conn_ctx).lower()
    if mode not in {"smb", "local"}:
        raise ConfigError(f"'{conn_ctx}.mode' must be 'smb' or 'local'.")

    connection = NetworkShareConnectionConfig(
        mode=mode,
        host=_require_str(conn_raw, "host", conn_ctx, allow_empty=(mode == "local")),
        share_path=_require_str(conn_raw, "share_path", conn_ctx),
        username_env_var=_optional_str(conn_raw, "username_env_var"),
        password_env_var=_optional_str(conn_raw, "password_env_var"),
        timeout_seconds=_require_int(conn_raw, "timeout_seconds", conn_ctx, min_value=1),
    )

    if enabled and mode == "smb":
        username, password = connection.resolve_credentials()
        if not username or not password:
            raise ConfigError(
                "Network share SMB mode requires credentials via env vars "
                f"'{connection.username_env_var}' and '{connection.password_env_var}'."
            )

    patt_raw = _require_dict(raw, "patterns", ctx)
    patt_ctx = f"{ctx}.patterns"
    inbound_zip = _validate_regex(
        _require_str(patt_raw, "inbound_zip", patt_ctx),
        f"{patt_ctx}.inbound_zip",
    )
    extracted_xml = _validate_regex(
        _require_str(patt_raw, "extracted_xml", patt_ctx),
        f"{patt_ctx}.extracted_xml",
    )
    date_folder = _validate_regex(
        _require_str(patt_raw, "date_folder", patt_ctx),
        f"{patt_ctx}.date_folder",
    )
    lxt_file = _validate_regex(
        _require_str(patt_raw, "lxt_file", patt_ctx),
        f"{patt_ctx}.lxt_file",
    )
    ignored_files = [
        f.lower() for f in _require_str_list(patt_raw, "ignored_root_files", patt_ctx)
    ]
    ignored_exts = [
        e.lower() for e in _require_str_list(patt_raw, "ignored_root_extensions", patt_ctx)
    ]
    patterns = NetworkSharePatterns(
        inbound_zip=inbound_zip,
        extracted_xml=extracted_xml,
        date_folder=date_folder,
        lxt_file=lxt_file,
        archive_subfolder=_require_str(patt_raw, "archive_subfolder", patt_ctx),
        ignored_root_files=ignored_files,
        ignored_root_extensions=ignored_exts,
    )

    thresh_raw = _require_dict(raw, "thresholds", ctx)
    thresh_ctx = f"{ctx}.thresholds"
    active_days = _validate_weekdays(
        _require_str_list(thresh_raw, "inactivity_active_days", thresh_ctx),
        f"{thresh_ctx}.inactivity_active_days",
    )
    thresholds = NetworkShareThresholds(
        zip_stuck_minutes=_require_int(
            thresh_raw, "zip_stuck_minutes", thresh_ctx, min_value=1
        ),
        xml_stuck_minutes=_require_int(
            thresh_raw, "xml_stuck_minutes", thresh_ctx, min_value=1
        ),
        lxt_unprocessed_minutes=_require_int(
            thresh_raw, "lxt_unprocessed_minutes", thresh_ctx, min_value=1
        ),
        zero_byte_grace_minutes=_require_int(
            thresh_raw, "zero_byte_grace_minutes", thresh_ctx, min_value=0
        ),
        zip_inactivity_minutes=_optional_int(
            thresh_raw, "zip_inactivity_minutes", thresh_ctx, min_value=1
        ),
        inactivity_active_days=active_days,
        inactivity_active_hours=_parse_active_hours(
            _require_dict(thresh_raw, "inactivity_active_hours", thresh_ctx),
            f"{thresh_ctx}.inactivity_active_hours",
        ),
        expected_schedule=_parse_expected_schedule(
            _require_dict(thresh_raw, "expected_schedule", thresh_ctx),
            f"{thresh_ctx}.expected_schedule",
        ),
    )

    return NetworkShareConfig(
        enabled=enabled,
        name=name,
        connection=connection,
        patterns=patterns,
        thresholds=thresholds,
    )


def _parse_smtp(
    raw: dict[str, Any],
    context: str,
    require_live_secrets: bool,
) -> SmtpConfig:
    """Parse and validate SMTP transport configuration."""
    security = _require_str(raw, "security", context).lower()
    if security not in {"starttls", "ssl", "none"}:
        raise ConfigError(f"'{context}.security' must be 'starttls', 'ssl', or 'none'.")

    auth_mode = _require_str(raw, "auth_mode", context).lower()
    if auth_mode not in {"login", "none"}:
        raise ConfigError(f"'{context}.auth_mode' must be 'login' or 'none'.")

    smtp = SmtpConfig(
        host=_require_str(raw, "host", context),
        port=_require_int(raw, "port", context, min_value=1, max_value=65535),
        security=security,
        auth_mode=auth_mode,
        username_env_var=_optional_str(raw, "username_env_var"),
        password_env_var=_optional_str(raw, "password_env_var"),
        from_address=_optional_str(raw, "from_address"),
        from_address_env_var=_optional_str(raw, "from_address_env_var"),
        envelope_from=_optional_str(raw, "envelope_from") or None,
        timeout_seconds=_require_int(raw, "timeout_seconds", context, min_value=1),
    )

    if require_live_secrets:
        if not smtp.resolve_from_address():
            raise ConfigError(
                f"'{context}' requires 'from_address' or env var "
                f"'{smtp.from_address_env_var}'."
            )
        if smtp.auth_mode == "login":
            user, pwd = smtp.resolve_credentials()
            if not user or not pwd:
                raise ConfigError(
                    f"'{context}' uses auth_mode='login' but env vars "
                    f"'{smtp.username_env_var}'/'{smtp.password_env_var}' are empty."
                )

    return smtp


def _parse_alerting(raw: dict[str, Any]) -> AlertingConfig:
    """Parse and validate alerting, SMTP, recipient groups, and routing rules."""
    ctx = "alerting"
    enabled = _require_bool(raw, "enabled", ctx)
    dry_run_mailbox_dir = _optional_str(raw, "dry_run_mailbox_dir")
    smtp_raw = _require_dict(raw, "smtp", ctx)
    smtp = _parse_smtp(
        smtp_raw,
        f"{ctx}.smtp",
        require_live_secrets=(enabled and not dry_run_mailbox_dir),
    )

    groups_raw = _require_dict(raw, "recipient_groups", ctx)
    recipient_groups: dict[str, list[str]] = {}
    for group_name, addresses in groups_raw.items():
        if not isinstance(addresses, list) or not all(
            isinstance(addr, str) for addr in addresses
        ):
            raise ConfigError(
                f"'{ctx}.recipient_groups.{group_name}' must be a list of strings."
            )
        recipient_groups[group_name] = [a.strip() for a in addresses if a.strip()]

    rules_raw = _require_dict(raw, "routing_rules", ctx)
    routing_rules: dict[str, list[str]] = {}
    for code, targets in rules_raw.items():
        if not isinstance(targets, list) or not all(
            isinstance(target, str) for target in targets
        ):
            raise ConfigError(
                f"'{ctx}.routing_rules.{code}' must be a list of group names or emails."
            )
        for target in targets:
            if target not in recipient_groups and "@" not in target:
                raise ConfigError(
                    f"Routing rule '{ctx}.routing_rules.{code}' references unknown "
                    f"recipient group '{target}'."
                )
        routing_rules[code] = [t.strip() for t in targets]

    return AlertingConfig(
        enabled=enabled,
        smtp=smtp,
        subject_prefix=_require_str(raw, "subject_prefix", ctx),
        cooldown_minutes=_require_int(raw, "cooldown_minutes", ctx, min_value=0),
        send_recovery_alert=_require_bool(raw, "send_recovery_alert", ctx),
        dry_run_mailbox_dir=dry_run_mailbox_dir,
        recipient_groups=recipient_groups,
        routing_rules=routing_rules,
    )


def _parse_reporting(
    raw: dict[str, Any],
    recipient_groups: dict[str, list[str]],
) -> ReportingConfig:
    """Parse and validate local and email monitoring report settings."""
    ctx = "reporting"
    enabled = _require_bool(raw, "enabled", ctx)

    local_raw = _require_dict(raw, "save_local", ctx)
    local_ctx = f"{ctx}.save_local"
    formats = [fmt.lower() for fmt in _require_str_list(local_raw, "formats", local_ctx)]
    invalid_formats = [fmt for fmt in formats if fmt not in VALID_REPORT_FORMATS]
    if invalid_formats:
        raise ConfigError(
            f"Invalid report format(s) {invalid_formats} in '{local_ctx}.formats'."
        )

    save_local = LocalReportConfig(
        enabled=_require_bool(local_raw, "enabled", local_ctx),
        directory=_require_str(local_raw, "directory", local_ctx),
        formats=formats,
        retention_days=_require_int(local_raw, "retention_days", local_ctx, min_value=1),
    )

    email_raw = _require_dict(raw, "send_email", ctx)
    email_ctx = f"{ctx}.send_email"
    schedule_mode = _require_str(email_raw, "schedule_mode", email_ctx).lower()
    if schedule_mode not in {"every_run", "daily_at"}:
        raise ConfigError(f"'{email_ctx}.schedule_mode' must be 'every_run' or 'daily_at'.")

    recipients = _require_str_list(email_raw, "recipients", email_ctx)
    for target in recipients:
        if target not in recipient_groups and "@" not in target:
            raise ConfigError(
                f"'{email_ctx}.recipients' references unknown recipient group '{target}'."
            )

    send_email = EmailReportConfig(
        enabled=_require_bool(email_raw, "enabled", email_ctx),
        recipients=recipients,
        subject_prefix=_require_str(email_raw, "subject_prefix", email_ctx),
        schedule_mode=schedule_mode,
        send_at_time=_validate_hhmm(
            _require_str(email_raw, "send_at_time", email_ctx),
            f"{email_ctx}.send_at_time",
        ),
    )

    return ReportingConfig(
        enabled=enabled,
        save_local=save_local,
        send_email=send_email,
    )


def load_config(
    config_path: Path,
    base_dir: Path | None = None,
    env_path: Path | None = None,
    load_env: bool = True,
) -> AppConfig:
    """Load and validate JSON configuration and `.env` secrets.

    Args:
        config_path: Path to the JSON configuration file.
        base_dir: Project root directory used to resolve relative paths.
        env_path: Optional explicit path to a `.env` file; defaults to `base_dir/.env`.
        load_env: Whether to load variables from `.env` before validating secrets.
    """
    resolved_cfg_path = config_path.resolve()
    if not resolved_cfg_path.exists():
        raise ConfigError(f"Configuration file not found: {resolved_cfg_path}")

    if base_dir is None:
        base_dir = resolved_cfg_path.parent.parent.resolve()

    if load_env:
        target_env = env_path if env_path is not None else (base_dir / ".env")
        if target_env.exists():
            # Keep existing OS environment variables higher priority than .env defaults.
            load_dotenv(dotenv_path=target_env, override=False)

    try:
        with open(resolved_cfg_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in '{resolved_cfg_path}': {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError("Root configuration JSON must be an object.")

    gen_raw = _require_dict(data, "general", "root")
    log_level = _require_str(gen_raw, "log_level", "general").upper()
    if log_level not in VALID_LOG_LEVELS:
        raise ConfigError(f"'general.log_level' must be one of {sorted(VALID_LOG_LEVELS)}.")

    general = GeneralConfig(
        environment=_require_str(gen_raw, "environment", "general"),
        monitor_interval_minutes=_require_int(
            gen_raw, "monitor_interval_minutes", "general", min_value=1
        ),
        log_directory=_require_str(gen_raw, "log_directory", "general"),
        log_level=log_level,
        max_log_retention_days=_require_int(
            gen_raw, "max_log_retention_days", "general", min_value=1
        ),
        state_file_path=_require_str(gen_raw, "state_file_path", "general"),
    )

    sftp_flows = _parse_sftp_flows(data.get("sftp_flows"))
    network_share = _parse_network_share(_require_dict(data, "network_share", "root"))
    alerting = _parse_alerting(_require_dict(data, "alerting", "root"))
    reporting = _parse_reporting(
        _require_dict(data, "reporting", "root"),
        alerting.recipient_groups,
    )

    return AppConfig(
        general=general,
        sftp_flows=sftp_flows,
        network_share=network_share,
        alerting=alerting,
        reporting=reporting,
        base_dir=base_dir,
    )
