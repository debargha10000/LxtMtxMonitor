"""Generates local (HTML/JSON/CSV) and emailed pipeline transfer monitoring reports."""

from __future__ import annotations

import csv
from datetime import datetime, time, timedelta
import html
import json
import logging
from pathlib import Path
from typing import Any

from src.clients.email_client import EmailClient, EmailClientError
from src.config import AlertingConfig, ReportingConfig, expand_recipient_targets
from src.logger import log_event
from src.models import Issue, MonitorReport, Severity, StageMetrics
from src.state_store import StateStore

STATUS_COLORS: dict[str, str] = {
    "HEALTHY": "#198754",
    "DEGRADED": "#fd7e14",
    "ERROR": "#dc3545",
    "DISABLED": "#6c757d",
}


class ReportGenerator:
    """Builds, saves locally, and optionally emails pipeline transfer reports."""

    def __init__(
        self,
        reporting_config: ReportingConfig,
        alerting_config: AlertingConfig,
        state_store: StateStore,
        email_client: EmailClient | None = None,
        logger: logging.Logger | None = None,
        base_dir: Path | None = None,
    ) -> None:
        """Initialize report generator with reporting/alerting configs and state."""
        self.config = reporting_config
        self.alerting_config = alerting_config
        self.state_store = state_store
        self.logger = logger
        self.base_dir = base_dir or Path.cwd()

        if email_client is not None:
            self.email_client = email_client
        else:
            drop_dir = (
                self._resolve_path(alerting_config.dry_run_mailbox_dir)
                if alerting_config.dry_run_mailbox_dir
                else None
            )
            self.email_client = EmailClient(
                alerting_config.smtp, dry_run_mailbox_dir=drop_dir
            )

    def _resolve_path(self, raw_path: str) -> Path:
        """Resolve relative directories against base_dir."""
        path = Path(raw_path)
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    @staticmethod
    def build_report(
        environment: str,
        stages: list[StageMetrics],
        issues: list[Issue],
        duration_seconds: float,
        generated_at: datetime | None = None,
    ) -> MonitorReport:
        """Compute overall pipeline health and wrap stages/issues into a MonitorReport."""
        timestamp = generated_at or datetime.now()
        has_error = any(stage.status == "ERROR" for stage in stages) or any(
            issue.severity == Severity.CRITICAL for issue in issues
        )
        has_degraded = bool(issues) or any(stage.status == "DEGRADED" for stage in stages)

        if has_error:
            overall = "ERROR"
        elif has_degraded:
            overall = "DEGRADED"
        else:
            overall = "HEALTHY"

        return MonitorReport(
            environment=environment,
            generated_at=timestamp,
            overall_status=overall,
            duration_seconds=duration_seconds,
            stages=stages,
            issues=issues,
        )

    def generate_and_deliver(
        self,
        report: MonitorReport,
        force_email: bool = False,
    ) -> dict[str, Any]:
        """Save local report files and/or email the report according to configuration."""
        if not self.config.enabled:
            return {"saved_files": [], "email_sent": False}

        saved_files: list[Path] = []
        if self.config.save_local.enabled:
            saved_files = self._save_local_reports(report)

        email_sent = False
        if self.config.send_email.enabled and self._should_send_email(
            report.generated_at, force_email=force_email
        ):
            email_sent = self._send_email_report(report)

        return {"saved_files": saved_files, "email_sent": email_sent}

    def _cleanup_old_reports(self, report_dir: Path, retention_days: int) -> None:
        """Remove saved report files older than retention_days."""
        if retention_days <= 0 or not report_dir.exists():
            return
        cutoff = datetime.now() - timedelta(days=retention_days)
        for path in report_dir.glob("monitor_report_*"):
            if not path.is_file():
                continue
            try:
                if datetime.fromtimestamp(path.stat().st_mtime) < cutoff:
                    path.unlink()
            except OSError:
                continue

    def _save_local_reports(self, report: MonitorReport) -> list[Path]:
        """Write configured local report formats (html, json, csv) to disk."""
        report_dir = self._resolve_path(self.config.save_local.directory)
        report_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_old_reports(report_dir, self.config.save_local.retention_days)

        stamp = report.generated_at.strftime("%Y%m%d_%H%M%S")
        saved: list[Path] = []

        for fmt in self.config.save_local.formats:
            target = report_dir / f"monitor_report_{stamp}.{fmt}"
            if fmt == "json":
                target.write_text(
                    json.dumps(report.to_dict(), indent=2),
                    encoding="utf-8",
                )
            elif fmt == "csv":
                self._write_csv(target, report)
            elif fmt == "html":
                target.write_text(self.render_html(report), encoding="utf-8")
            saved.append(target)
            log_event(
                self.logger,
                "INFO",
                "ReportGenerator",
                f"Saved {fmt.upper()} monitoring report to '{target}'.",
            )
        return saved

    @staticmethod
    def _write_csv(target: Path, report: MonitorReport) -> None:
        """Write per-stage transfer metrics to a CSV file."""
        with open(target, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "generated_at",
                    "environment",
                    "overall_status",
                    "stage",
                    "flow",
                    "stage_status",
                    "file_count",
                    "oldest_file_age_minutes",
                    "last_activity_at",
                    "notes",
                ]
            )
            for stage in report.stages:
                writer.writerow(
                    [
                        report.generated_at.isoformat(),
                        report.environment,
                        report.overall_status,
                        stage.stage,
                        stage.flow,
                        stage.status,
                        stage.file_count,
                        (
                            round(stage.oldest_file_age_minutes, 2)
                            if stage.oldest_file_age_minutes is not None
                            else ""
                        ),
                        stage.last_activity_at.isoformat() if stage.last_activity_at else "",
                        "; ".join(stage.notes),
                    ]
                )

    def _should_send_email(self, now: datetime, force_email: bool) -> bool:
        """Determine whether an email summary is due based on configured schedule_mode."""
        if force_email or self.config.send_email.schedule_mode == "every_run":
            return True

        today_str = now.strftime("%Y-%m-%d")
        if self.state_store.get_last_report_email_date() == today_str:
            return False

        hour_str, min_str = self.config.send_email.send_at_time.split(":")
        send_time = time(hour=int(hour_str), minute=int(min_str))
        return now.time() >= send_time

    def _send_email_report(self, report: MonitorReport) -> bool:
        """Email the rendered HTML/text summary report to configured recipients."""
        recipients = expand_recipient_targets(
            self.config.send_email.recipients,
            self.alerting_config.recipient_groups,
        )
        if not recipients and self.email_client.dry_run_mailbox_dir is None:
            log_event(
                self.logger,
                "WARNING",
                "ReportGenerator",
                "Report email enabled but resolved recipient list is empty.",
            )
            return False

        subject = (
            f"{self.config.send_email.subject_prefix} "
            f"[{report.overall_status}] Pipeline Transfer Report "
            f"({report.generated_at.strftime('%Y-%m-%d %H:%M')})"
        )
        html_body = self.render_html(report)
        text_body = self.format_console_summary(report)
        try:
            drop_path = self.email_client.send_email(
                recipients=recipients,
                subject=subject,
                html_body=html_body,
                text_body=text_body,
            )
            if self.config.send_email.schedule_mode == "daily_at":
                self.state_store.set_last_report_email_date(
                    report.generated_at.strftime("%Y-%m-%d")
                )
            if drop_path is not None:
                log_event(
                    self.logger,
                    "INFO",
                    "ReportGenerator",
                    f"Dry-run report email saved to '{drop_path}'.",
                )
            else:
                log_event(
                    self.logger,
                    "INFO",
                    "ReportGenerator",
                    f"Report email sent to {len(recipients)} recipient(s).",
                )
            return True
        except EmailClientError as exc:
            log_event(
                self.logger,
                "ERROR",
                "ReportGenerator",
                f"Failed to send report email: {exc}",
            )
            return False

    @staticmethod
    def format_console_summary(report: MonitorReport) -> str:
        """Format a concise plain-text report suitable for console output or text email."""
        lines = [
            f"Pipeline Monitor Report | Env: {report.environment} | "
            f"Status: {report.overall_status}",
            f"Generated: {report.generated_at.strftime('%Y-%m-%d %H:%M:%S')} | "
            f"Duration: {report.duration_seconds:.2f}s | Issues: {len(report.issues)}",
            "",
            "Stages:",
        ]
        for stage in report.stages:
            age_str = (
                f"{stage.oldest_file_age_minutes:.1f}m"
                if stage.oldest_file_age_minutes is not None
                else "-"
            )
            act_str = (
                stage.last_activity_at.strftime("%Y-%m-%d %H:%M")
                if stage.last_activity_at
                else "never"
            )
            note_str = f" ({'; '.join(stage.notes)})" if stage.notes else ""
            lines.append(
                f"  - {stage.stage} [{stage.flow}]: {stage.status} | "
                f"files={stage.file_count} | oldest={age_str} | "
                f"last_activity={act_str}{note_str}"
            )

        if report.issues:
            lines.append("")
            lines.append("Detected Issues:")
            for issue in report.issues:
                lines.append(f"  - [{issue.severity.value}] {issue.code}: {issue.title}")
                lines.append(f"    {issue.details}")
        return "\n".join(lines)

    @staticmethod
    def render_html(report: MonitorReport) -> str:
        """Render a complete HTML pipeline health and file-transfer status report."""
        overall_color = STATUS_COLORS.get(report.overall_status, "#6c757d")
        ts_str = report.generated_at.strftime("%Y-%m-%d %H:%M:%S")

        stage_rows: list[str] = []
        for stage in report.stages:
            badge = STATUS_COLORS.get(stage.status, "#6c757d")
            age_text = (
                f"{stage.oldest_file_age_minutes:.1f}m"
                if stage.oldest_file_age_minutes is not None
                else "-"
            )
            act_text = (
                stage.last_activity_at.strftime("%Y-%m-%d %H:%M:%S")
                if stage.last_activity_at
                else "No activity recorded"
            )
            notes_text = html.escape("; ".join(stage.notes)) if stage.notes else "-"
            stage_rows.append(
                f"<tr style='border-bottom:1px solid #dee2e6;'>"
                f"<td style='padding:8px 10px;'>{html.escape(stage.stage)}</td>"
                f"<td style='padding:8px 10px;'>{html.escape(stage.flow)}</td>"
                f"<td style='padding:8px 10px;'>"
                f"<span style='padding:3px 8px;border-radius:4px;color:#fff;"
                f"font-size:11px;font-weight:bold;background:{badge};'>"
                f"{html.escape(stage.status)}</span></td>"
                f"<td style='padding:8px 10px;'>{stage.file_count}</td>"
                f"<td style='padding:8px 10px;'>{age_text}</td>"
                f"<td style='padding:8px 10px;'>{act_text}</td>"
                f"<td style='padding:8px 10px;color:#495057;'>{notes_text}</td>"
                f"</tr>"
            )

        issue_section = (
            "<p style='color:#198754;font-weight:bold;'>"
            "No pipeline issues detected during this run.</p>"
        )
        if report.issues:
            issue_rows = "".join(
                f"<tr style='border-bottom:1px solid #dee2e6;'>"
                f"<td style='padding:8px 10px;'>{html.escape(i.code)}</td>"
                f"<td style='padding:8px 10px;'>{html.escape(i.severity.value)}</td>"
                f"<td style='padding:8px 10px;'><strong>{html.escape(i.title)}</strong>"
                f"<br/><span style='color:#495057;'>{html.escape(i.details)}</span></td>"
                f"<td style='padding:8px 10px;'>{html.escape(i.action_required)}</td>"
                f"</tr>"
                for i in report.issues
            )
            issue_section = (
                "<h3 style='margin-top:24px;'>Detected Issues</h3>"
                "<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
                "<thead><tr style='background:#f8f9fa;border-bottom:2px solid #dee2e6;'>"
                "<th style='text-align:left;padding:8px 10px;'>Code</th>"
                "<th style='text-align:left;padding:8px 10px;'>Severity</th>"
                "<th style='text-align:left;padding:8px 10px;'>Details</th>"
                "<th style='text-align:left;padding:8px 10px;'>Action</th>"
                f"</tr></thead><tbody>{issue_rows}</tbody></table>"
            )

        return (
            "<!DOCTYPE html><html><head><meta charset='utf-8'/></head>"
            "<body style='font-family:Segoe UI,Arial,sans-serif;background:#f4f6f9;"
            "padding:20px;margin:0;'>"
            "<div style='max-width:980px;margin:0 auto;background:#ffffff;"
            "border-radius:6px;overflow:hidden;border:1px solid #dee2e6;'>"
            f"<div style='background:{overall_color};color:#ffffff;padding:16px 24px;'>"
            f"<h2 style='margin:0;font-size:19px;'>LXT/MTX Transfer Monitoring Report "
            f"&mdash; {html.escape(report.overall_status)}</h2></div>"
            "<div style='background:#eef2f6;padding:10px 24px;font-size:12px;"
            "color:#495057;'>"
            f"<strong>Environment:</strong> {html.escape(report.environment)} "
            f"&nbsp;|&nbsp; <strong>Generated:</strong> {ts_str} &nbsp;|&nbsp; "
            f"<strong>Duration:</strong> {report.duration_seconds:.2f}s</div>"
            "<div style='padding:20px 24px;'>"
            "<h3 style='margin-top:0;'>Stage Summary</h3>"
            "<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
            "<thead><tr style='background:#f8f9fa;border-bottom:2px solid #dee2e6;'>"
            "<th style='text-align:left;padding:8px 10px;'>Stage</th>"
            "<th style='text-align:left;padding:8px 10px;'>Flow</th>"
            "<th style='text-align:left;padding:8px 10px;'>Status</th>"
            "<th style='text-align:left;padding:8px 10px;'>Files</th>"
            "<th style='text-align:left;padding:8px 10px;'>Oldest Age</th>"
            "<th style='text-align:left;padding:8px 10px;'>Last Activity</th>"
            "<th style='text-align:left;padding:8px 10px;'>Notes</th>"
            f"</tr></thead><tbody>{''.join(stage_rows)}</tbody></table>"
            f"{issue_section}</div></div></body></html>"
        )
