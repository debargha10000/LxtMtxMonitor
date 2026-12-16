"""Alert manager handling cooldown throttling, recovery detection, and issue routing."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import html
import logging
from pathlib import Path
import socket

from src.clients.email_client import EmailClient, EmailClientError
from src.config import AlertingConfig
from src.logger import log_event
from src.models import Issue, Severity
from src.state_store import StateStore

SEVERITY_BADGE_STYLES: dict[Severity, str] = {
    Severity.CRITICAL: "background-color: #dc3545; color: #ffffff;",
    Severity.HIGH: "background-color: #fd7e14; color: #ffffff;",
    Severity.MEDIUM: "background-color: #0dcaf0; color: #111111;",
    Severity.WARNING: "background-color: #ffc107; color: #111111;",
    Severity.INFO: "background-color: #198754; color: #ffffff;",
}


class AlertManager:
    """Evaluates active pipeline issues, applies cooldowns, and routes alert emails."""

    def __init__(
        self,
        config: AlertingConfig,
        state_store: StateStore,
        email_client: EmailClient | None = None,
        logger: logging.Logger | None = None,
        base_dir: Path | None = None,
    ) -> None:
        """Initialize the alert manager with routing config, state, and email client."""
        self.config = config
        self.state_store = state_store
        self.logger = logger
        self.base_dir = base_dir or Path.cwd()

        if email_client is not None:
            self.email_client = email_client
        else:
            drop_dir = (
                self._resolve_drop_dir(config.dry_run_mailbox_dir)
                if config.dry_run_mailbox_dir
                else None
            )
            self.email_client = EmailClient(config.smtp, dry_run_mailbox_dir=drop_dir)

    def _resolve_drop_dir(self, raw_dir: str) -> Path:
        """Resolve dry-run mailbox directory relative to base_dir when not absolute."""
        path = Path(raw_dir)
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    def process_alerts(
        self,
        current_issues: list[Issue],
        force_send: bool = False,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Update alert state, send routed alerts/recoveries, and return delivery stats."""
        check_time = now or datetime.now()
        active_alerts = self.state_store.get_active_alerts()
        current_by_key = {issue.key: issue for issue in current_issues}

        alerts_to_send: list[Issue] = []
        recovered_items: list[Issue] = []
        suppressed_count = 0

        # 1. Evaluate new and ongoing issues against cooldown window.
        for issue in current_issues:
            existing = active_alerts.get(issue.key)
            if existing is None:
                alerts_to_send.append(issue)
                active_alerts[issue.key] = {
                    "stage": issue.stage,
                    "flow": issue.flow,
                    "code": issue.code,
                    "severity": issue.severity.value,
                    "title": issue.title,
                    "first_seen": check_time.isoformat(),
                    "last_notified": check_time.isoformat(),
                }
                log_event(
                    self.logger,
                    "WARNING",
                    "AlertManager",
                    f"New alert [{issue.severity.value}] {issue.key}: {issue.title}",
                )
            else:
                last_notified = self._parse_iso(existing.get("last_notified"), check_time)
                age_minutes = (check_time - last_notified).total_seconds() / 60.0
                if force_send or age_minutes >= self.config.cooldown_minutes:
                    alerts_to_send.append(issue)
                    existing["last_notified"] = check_time.isoformat()
                    existing["severity"] = issue.severity.value
                    existing["title"] = issue.title
                    log_event(
                        self.logger,
                        "WARNING",
                        "AlertManager",
                        f"Re-alerting [{issue.key}] after {int(age_minutes)}m.",
                    )
                else:
                    suppressed_count += 1
                    log_event(
                        self.logger,
                        "INFO",
                        "AlertManager",
                        f"Alert [{issue.key}] suppressed by cooldown "
                        f"({int(age_minutes)}m / {self.config.cooldown_minutes}m).",
                    )

        # 2. Detect cleared issues and synthesize recovery notifications using stored codes
        #    so recoveries route to the same team that received the original alert.
        for key in list(active_alerts.keys()):
            if key not in current_by_key:
                prev = active_alerts.pop(key)
                log_event(
                    self.logger,
                    "INFO",
                    "AlertManager",
                    f"Resolved alert [{key}]: {prev.get('title', key)}",
                )
                if self.config.send_recovery_alert:
                    recovered_items.append(
                        Issue(
                            stage=str(prev.get("stage", "Pipeline")),
                            flow=str(prev.get("flow", "")),
                            code=str(prev.get("code", key)),
                            severity=Severity.INFO,
                            title=f"Recovered: {prev.get('title', key)}",
                            details="Previously reported bottleneck has cleared.",
                            action_required="No action required.",
                            detected_at=check_time,
                        )
                    )

        alerts_sent = 0
        recoveries_sent = 0

        if not self.config.enabled:
            log_event(
                self.logger,
                "INFO",
                "AlertManager",
                "Alerting disabled in config; state updated without sending emails.",
            )
            return {
                "alerts_sent": 0,
                "recoveries_sent": 0,
                "suppressed": suppressed_count,
            }

        if alerts_to_send:
            alerts_sent = self._dispatch_routed(
                alerts_to_send, is_recovery=False, timestamp=check_time
            )

        if recovered_items:
            recoveries_sent = self._dispatch_routed(
                recovered_items, is_recovery=True, timestamp=check_time
            )

        return {
            "alerts_sent": alerts_sent,
            "recoveries_sent": recoveries_sent,
            "suppressed": suppressed_count,
        }

    @staticmethod
    def _parse_iso(value: object, fallback: datetime) -> datetime:
        """Parse an ISO timestamp safely, returning fallback if missing or invalid."""
        if not isinstance(value, str) or not value:
            return fallback
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return fallback

    def _dispatch_routed(
        self,
        issues: list[Issue],
        is_recovery: bool,
        timestamp: datetime,
    ) -> int:
        """Group issues per target recipient so each address gets one consolidated email."""
        by_recipient: dict[str, list[Issue]] = defaultdict(list)

        for issue in issues:
            targets = self.config.resolve_recipients(issue.code)
            if not targets:
                if self.email_client.dry_run_mailbox_dir is not None:
                    by_recipient["(dry-run-default)"].append(issue)
                else:
                    log_event(
                        self.logger,
                        "WARNING",
                        "AlertManager",
                        f"No recipients configured for issue code '{issue.code}'.",
                    )
                continue

            for addr in targets:
                by_recipient[addr].append(issue)

        # Collapse recipients that share the exact same subset of issues into one SMTP send.
        grouped_batches: dict[tuple[str, ...], tuple[list[str], list[Issue]]] = {}
        for recipient, rec_issues in by_recipient.items():
            issue_sig = tuple(item.key for item in rec_issues)
            if issue_sig not in grouped_batches:
                grouped_batches[issue_sig] = ([], rec_issues)
            if recipient != "(dry-run-default)":
                grouped_batches[issue_sig][0].append(recipient)

        sent_batches = 0
        for recipients, batch_issues in grouped_batches.values():
            subject = self._build_subject(batch_issues, is_recovery=is_recovery)
            html_body = self._build_html_email(batch_issues, is_recovery, timestamp)
            text_body = self._build_text_email(batch_issues, is_recovery, timestamp)
            try:
                drop_path = self.email_client.send_email(
                    recipients=recipients,
                    subject=subject,
                    html_body=html_body,
                    text_body=text_body,
                )
                sent_batches += 1
                if drop_path is not None:
                    log_event(
                        self.logger,
                        "INFO",
                        "AlertManager",
                        f"Dry-run alert email saved to '{drop_path}'.",
                    )
                else:
                    log_event(
                        self.logger,
                        "INFO",
                        "AlertManager",
                        f"Sent {'recovery' if is_recovery else 'alert'} email "
                        f"to {len(recipients)} recipient(s).",
                    )
            except EmailClientError as exc:
                log_event(
                    self.logger,
                    "ERROR",
                    "AlertManager",
                    f"Email delivery failed ({subject}): {exc}",
                )
        return sent_batches

    def _build_subject(self, issues: list[Issue], is_recovery: bool) -> str:
        """Build a concise, informative subject line for alert or recovery emails."""
        prefix = self.config.subject_prefix
        if is_recovery:
            return f"{prefix} [RECOVERY] {len(issues)} Issue(s) Cleared"
        codes = ", ".join(sorted({issue.code for issue in issues}))
        return f"{prefix} {len(issues)} Pipeline Issue(s) Detected ({codes})"

    @staticmethod
    def _build_text_email(
        issues: list[Issue],
        is_recovery: bool,
        timestamp: datetime,
    ) -> str:
        """Build a plain-text fallback body for email clients without HTML rendering."""
        heading = "PIPELINE RECOVERY" if is_recovery else "PIPELINE ALERT"
        lines = [
            f"{heading} - {timestamp.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Host: {socket.gethostname()}",
            "",
        ]
        for item in issues:
            flow_tag = f" ({item.flow})" if item.flow else ""
            lines.append(
                f"- [{item.severity.value}] {item.stage}{flow_tag} | {item.code}: {item.title}"
            )
            lines.append(f"  Details: {item.details}")
            if item.files:
                lines.append(f"  Files: {', '.join(item.files)}")
            lines.append(f"  Action: {item.action_required}")
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _build_html_email(
        issues: list[Issue],
        is_recovery: bool,
        timestamp: datetime,
    ) -> str:
        """Build an escaped, readable HTML alert or recovery email body."""
        hostname = html.escape(socket.gethostname())
        ts_str = timestamp.strftime("%Y-%m-%d %H:%M:%S")
        header_bg = "#198754" if is_recovery else "#dc3545"
        status_label = (
            "AUTO-RECOVERY NOTIFICATION" if is_recovery else "PIPELINE ALERT"
        )

        rows: list[str] = []
        for item in issues:
            badge_css = SEVERITY_BADGE_STYLES.get(
                item.severity, "background-color: #6c757d; color: #ffffff;"
            )
            stage_text = html.escape(
                f"{item.stage} ({item.flow})" if item.flow else item.stage
            )
            files_html = ""
            if item.files:
                file_items = "".join(
                    f"<li><code>{html.escape(fname)}</code></li>" for fname in item.files
                )
                files_html = f"<ul style='margin:6px 0 0 16px;padding:0;'>{file_items}</ul>"

            rows.append(
                f"<tr style='border-bottom:1px solid #dee2e6;'>"
                f"<td style='padding:10px;font-weight:bold;'>{stage_text}</td>"
                f"<td style='padding:10px;'>"
                f"<span style='padding:3px 8px;border-radius:4px;font-size:11px;"
                f"font-weight:bold;{badge_css}'>{html.escape(item.severity.value)}</span>"
                f"</td>"
                f"<td style='padding:10px;'>"
                f"<strong>{html.escape(item.title)}</strong><br/>"
                f"<span style='color:#495057;'>{html.escape(item.details)}</span>"
                f"{files_html}"
                f"</td>"
                f"<td style='padding:10px;color:#0d47a1;'>"
                f"{html.escape(item.action_required)}</td>"
                f"</tr>"
            )

        rows_html = "".join(rows)
        return (
            "<!DOCTYPE html><html><head><meta charset='utf-8'/></head>"
            "<body style='font-family:Segoe UI,Arial,sans-serif;background:#f4f6f9;"
            "padding:20px;margin:0;'>"
            "<div style='max-width:920px;margin:0 auto;background:#ffffff;"
            "border-radius:6px;overflow:hidden;border:1px solid #dee2e6;'>"
            f"<div style='background:{header_bg};color:#ffffff;padding:16px 24px;'>"
            f"<h2 style='margin:0;font-size:19px;'>LXT/MTX Monitor &mdash; "
            f"{status_label}</h2></div>"
            "<div style='background:#eef2f6;padding:10px 24px;font-size:12px;"
            f"color:#495057;'><strong>Host:</strong> {hostname} &nbsp;|&nbsp; "
            f"<strong>Timestamp:</strong> {ts_str}</div>"
            "<div style='padding:20px 24px;'>"
            "<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
            "<thead><tr style='background:#f8f9fa;border-bottom:2px solid #dee2e6;'>"
            "<th style='text-align:left;padding:10px;'>Stage</th>"
            "<th style='text-align:left;padding:10px;'>Severity</th>"
            "<th style='text-align:left;padding:10px;'>Finding &amp; Details</th>"
            "<th style='text-align:left;padding:10px;'>Recommended Action</th>"
            f"</tr></thead><tbody>{rows_html}</tbody></table></div>"
            "<div style='padding:12px 24px;font-size:11px;color:#6c757d;"
            "border-top:1px solid #dee2e6;text-align:center;'>"
            "Automated alert from LxtMtxMonitor</div></div></body></html>"
        )
