"""Alert manager handling cooldown throttling, recovery detection, and issue routing.

Beginner's guide to how alerting works:
    1. **Deduplication & cooldowns**: Every issue has a unique ``key`` (such as
       ``"SFTP:SFTP_FILE_STUCK_MTX:MTX"``). When an issue is detected for the
       first time, we send an alert immediately and save its timestamp in
       ``state_store``. On future runs (e.g., 5 minutes later), if the *same*
       issue is still present, we suppress emails until ``cooldown_minutes`` has
       elapsed—preventing inbox flooding.
    2. **Auto-recovery**: If an alert was active on the previous run and is now
       gone, we synthesize a ``RECOVERY`` notification and send it to the exact
       same team that received the original alert.
    3. **Delivery-safe state**: If SMTP fails when sending an alert or recovery,
       we keep the previous state intact so the monitor retries on the next run
       instead of falsely waiting out a full cooldown or losing a recovery notice.
    4. **Per-recipient batching**: Different issue codes can route to different
       teams (e.g., ``sftp_team`` vs ``network_team``). Each recipient gets **one**
       consolidated email containing only the issues routed to them, and
       recipients sharing the identical list of issues share one SMTP send.
"""

from __future__ import annotations

import html
import logging
import socket
from collections import defaultdict
from datetime import datetime
from pathlib import Path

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

# Shared responsive CSS used by HTML alert emails so multi-column tables stack
# cleanly as cards on narrow phone screens while remaining normal tables on desktop.
RESPONSIVE_EMAIL_CSS = (
    "<style>"
    "body { margin: 0; padding: 0; -webkit-text-size-adjust: 100%; }"
    ".email-shell { padding: 16px; }"
    ".email-card { max-width: 780px; width: 100%; margin: 0 auto; "
    "background: #ffffff; border-radius: 6px; overflow: hidden; "
    "border: 1px solid #dee2e6; }"
    ".meta-bar { background: #eef2f6; padding: 10px 20px; font-size: 12px; "
    "color: #495057; line-height: 1.6; }"
    ".meta-item { display: inline-block; margin-right: 14px; }"
    ".wrap-text { overflow-wrap: anywhere; word-break: break-word; }"
    "@media only screen and (max-width: 640px) {"
    "  .email-shell { padding: 6px !important; }"
    "  .email-body { padding: 12px !important; }"
    "  .email-header { padding: 14px 16px !important; }"
    "  .meta-bar { padding: 10px 16px !important; }"
    "  .meta-item { display: block !important; margin-right: 0 !important; }"
    "  table.resp-table, table.resp-table tbody, table.resp-table tr, "
    "  table.resp-table td { display: block !important; width: 100% !important; "
    "  box-sizing: border-box !important; }"
    "  table.resp-table thead { display: none !important; }"
    "  table.resp-table tr { border: 1px solid #dee2e6 !important; "
    "  border-radius: 6px !important; margin-bottom: 12px !important; "
    "  padding: 6px 0 !important; background: #ffffff !important; }"
    "  table.resp-table td { padding: 6px 12px !important; border: none !important; }"
    "  table.resp-table td[data-label]::before { content: attr(data-label); "
    "  display: block; font-size: 10px; font-weight: 700; color: #6c757d; "
    "  text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 2px; }"
    "}"
    "</style>"
)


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
        """Initialize the alert manager with routing config, state, and email client.

        Args:
            config: Validated alerting configuration (SMTP, cooldown, routing rules).
            state_store: Persistent state tracker for active alerts and cooldowns.
            email_client: Optional custom/mock ``EmailClient`` (mainly for unit tests).
            logger: Optional application logger.
            base_dir: Project root used to resolve relative ``dry_run_mailbox_dir``.
        """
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
        """Resolve dry-run mailbox directory relative to ``base_dir`` when not absolute."""
        path = Path(raw_dir)
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    def process_alerts(
        self,
        current_issues: list[Issue],
        force_send: bool = False,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Update alert state, send routed alerts/recoveries, and return delivery stats.

        Args:
            current_issues: All issues detected in the current monitoring run.
            force_send: When ``True``, bypass cooldown throttling and email now.
            now: Optional clock override (primarily for unit tests).

        Returns:
            Dictionary containing counts for ``alerts_sent``, ``recoveries_sent``,
            and ``suppressed``.
        """
        check_time = now or datetime.now()
        active_alerts = self.state_store.get_active_alerts()
        current_by_key = {issue.key: issue for issue in current_issues}

        alerts_to_send: list[Issue] = []
        pending_new_state: dict[str, dict[str, str]] = {}
        pending_realert_state: dict[str, tuple[str, str]] = {}
        recovered_items: list[Issue] = []
        recovered_keys: list[str] = []
        suppressed_count = 0

        # 1. Decide which current issues are brand-new, due for re-alert, or throttled.
        for issue in current_issues:
            existing = active_alerts.get(issue.key)
            if existing is None:
                alerts_to_send.append(issue)
                pending_new_state[issue.key] = {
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
                    pending_realert_state[issue.key] = (issue.severity.value, issue.title)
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

        # 2. Detect issues that were active previously but have now cleared.
        for key, prev in list(active_alerts.items()):
            if key not in current_by_key:
                recovered_keys.append(key)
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

        # If email alerting is disabled, still keep state accurate and return early.
        if not self.config.enabled:
            for key, record in pending_new_state.items():
                active_alerts[key] = record
            for key, (severity, title) in pending_realert_state.items():
                active_alerts[key]["last_notified"] = check_time.isoformat()
                active_alerts[key]["severity"] = severity
                active_alerts[key]["title"] = title
            for key in recovered_keys:
                active_alerts.pop(key, None)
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

        # 3. Send alerts first, and only commit state changes for issues whose email
        #    delivery did not fail (so SMTP outages trigger retries on the next run).
        alerts_sent = 0
        failed_alert_keys: set[str] = set()
        if alerts_to_send:
            alerts_sent, failed_alert_keys = self._dispatch_routed(
                alerts_to_send, is_recovery=False, timestamp=check_time
            )

        for key, record in pending_new_state.items():
            if key not in failed_alert_keys:
                active_alerts[key] = record
        for key, (severity, title) in pending_realert_state.items():
            if key not in failed_alert_keys:
                active_alerts[key]["last_notified"] = check_time.isoformat()
                active_alerts[key]["severity"] = severity
                active_alerts[key]["title"] = title

        # 4. Send recovery notifications and remove cleared issues unless delivery failed.
        recoveries_sent = 0
        failed_recovery_keys: set[str] = set()
        if recovered_items:
            recoveries_sent, failed_recovery_keys = self._dispatch_routed(
                recovered_items, is_recovery=True, timestamp=check_time
            )

        for key in recovered_keys:
            if key not in failed_recovery_keys:
                active_alerts.pop(key, None)

        return {
            "alerts_sent": alerts_sent,
            "recoveries_sent": recoveries_sent,
            "suppressed": suppressed_count,
        }

    @staticmethod
    def _parse_iso(value: object, fallback: datetime) -> datetime:
        """Parse an ISO timestamp safely, returning ``fallback`` if missing or invalid."""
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
    ) -> tuple[int, set[str]]:
        """Group issues per recipient so each person receives one consolidated email.

        Example:
            Suppose Issue A routes to ``["sftp_team"]`` and Issue B routes to
            ``["sftp_team", "ops"]``. We build ``by_recipient`` first so
            ``sftp_team`` gets ``[A, B]`` in a single email and ``ops`` gets
            ``[B]`` in a single email. Then ``grouped_batches`` collapses
            addresses with the exact same issue list into one SMTP call.

        Returns:
            ``(sent_batches, failed_issue_keys)`` where ``failed_issue_keys``
            contains keys of issues whose email send raised ``EmailClientError``.
        """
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

        # Collapse recipients sharing the exact same subset of issues into one SMTP send.
        grouped_batches: dict[tuple[str, ...], tuple[list[str], list[Issue]]] = {}
        for recipient, rec_issues in by_recipient.items():
            issue_sig = tuple(item.key for item in rec_issues)
            if issue_sig not in grouped_batches:
                grouped_batches[issue_sig] = ([], rec_issues)
            if recipient != "(dry-run-default)":
                grouped_batches[issue_sig][0].append(recipient)

        sent_batches = 0
        failed_keys: set[str] = set()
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
                failed_keys.update(item.key for item in batch_issues)
                log_event(
                    self.logger,
                    "ERROR",
                    "AlertManager",
                    f"Email delivery failed ({subject}): {exc}",
                )
        return sent_batches, failed_keys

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
        """Build a mobile-responsive, HTML-escaped alert or recovery email body."""
        hostname = html.escape(socket.gethostname())
        ts_str = timestamp.strftime("%Y-%m-%d %H:%M:%S")
        header_bg = "#198754" if is_recovery else "#dc3545"
        status_label = "AUTO-RECOVERY NOTIFICATION" if is_recovery else "PIPELINE ALERT"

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
                    "<li style='margin-bottom:2px;'>"
                    f"<code class='wrap-text' style='font-size:12px;'>"
                    f"{html.escape(fname)}</code></li>"
                    for fname in item.files
                )
                files_html = f"<ul style='margin:6px 0 0 16px;padding:0;'>{file_items}</ul>"

            rows.append(
                "<tr style='border-bottom:1px solid #dee2e6;'>"
                "<td data-label='Stage' class='wrap-text' "
                f"style='padding:10px;font-weight:bold;vertical-align:top;'>{stage_text}</td>"
                "<td data-label='Severity' style='padding:10px;vertical-align:top;'>"
                "<span style='display:inline-block;padding:3px 8px;border-radius:4px;"
                f"font-size:11px;font-weight:bold;{badge_css}'>"
                f"{html.escape(item.severity.value)}</span></td>"
                "<td data-label='Finding &amp; Details' class='wrap-text' "
                "style='padding:10px;vertical-align:top;'>"
                f"<strong>{html.escape(item.title)}</strong><br/>"
                f"<span style='color:#495057;'>{html.escape(item.details)}</span>"
                f"{files_html}</td>"
                "<td data-label='Recommended Action' class='wrap-text' "
                f"style='padding:10px;color:#0d47a1;vertical-align:top;'>"
                f"{html.escape(item.action_required)}</td>"
                "</tr>"
            )

        rows_html = "".join(rows)
        return (
            "<!DOCTYPE html><html><head><meta charset='utf-8'/>"
            "<meta name='viewport' content='width=device-width, initial-scale=1.0'/>"
            f"{RESPONSIVE_EMAIL_CSS}</head>"
            "<body style='font-family:Segoe UI,Arial,sans-serif;background:#f4f6f9;"
            "margin:0;padding:0;'>"
            "<div class='email-shell'>"
            "<div class='email-card'>"
            f"<div class='email-header' style='background:{header_bg};color:#ffffff;"
            "padding:16px 20px;'>"
            "<h2 style='margin:0;font-size:18px;line-height:1.3;'>"
            f"LXT/MTX Monitor &mdash; {status_label}</h2></div>"
            "<div class='meta-bar'>"
            f"<span class='meta-item'><strong>Host:</strong> {hostname}</span>"
            f"<span class='meta-item'><strong>Timestamp:</strong> {ts_str}</span>"
            "</div>"
            "<div class='email-body' style='padding:18px 20px;'>"
            "<div style='width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;'>"
            "<table class='resp-table' style='width:100%;border-collapse:collapse;"
            "font-size:13px;'>"
            "<thead><tr style='background:#f8f9fa;border-bottom:2px solid #dee2e6;'>"
            "<th style='text-align:left;padding:10px;'>Stage</th>"
            "<th style='text-align:left;padding:10px;'>Severity</th>"
            "<th style='text-align:left;padding:10px;'>Finding &amp; Details</th>"
            "<th style='text-align:left;padding:10px;'>Recommended Action</th>"
            f"</tr></thead><tbody>{rows_html}</tbody></table></div></div>"
            "<div style='padding:12px 20px;font-size:11px;color:#6c757d;"
            "border-top:1px solid #dee2e6;text-align:center;'>"
            "Automated alert from LxtMtxMonitor</div></div></div></body></html>"
        )
