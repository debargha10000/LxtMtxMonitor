"""Generates local (HTML/JSON/CSV) and emailed pipeline transfer monitoring reports.

Beginner's guide:
    After SFTP and the network share are inspected, this module wraps the
    results into a :class:`~src.models.MonitorReport` and:

    1. **Saves local files in date-wise folders**:
       Writes configured formats (``html``, ``json``, ``csv``) inside
       ``reports/YYYY-MM-DD/monitor_report_YYYYMMDD_HHMMSS.<ext>`` so running
       every 5 minutes does not clutter one directory with thousands of files.
    2. **Auto-cleans expired reports**:
       On every save, deletes report files older than ``retention_days``
       (across both date-wise subfolders and any older flat files in ``reports/``)
       and removes empty expired ``YYYY-MM-DD`` folders.
    3. **Optionally emails summaries**:
       Sends a mobile-responsive HTML + plain-text summary either on every run
       (``schedule_mode == "every_run"``) or once per day after ``send_at_time``
       (``schedule_mode == "daily_at"``).
"""

from __future__ import annotations

import csv
import html
import json
import logging
import re
from datetime import datetime, time, timedelta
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

DATE_FOLDER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Responsive CSS keeps desktop tables tidy while stacking rows cleanly as cards
# on mobile email clients and phone browsers.
RESPONSIVE_REPORT_CSS = (
    "<style>"
    "body { margin: 0; padding: 0; -webkit-text-size-adjust: 100%; }"
    ".report-shell { padding: 16px; }"
    ".report-card { max-width: 860px; width: 100%; margin: 0 auto; "
    "background: #ffffff; border-radius: 6px; overflow: hidden; "
    "border: 1px solid #dee2e6; }"
    ".meta-bar { background: #eef2f6; padding: 10px 20px; font-size: 12px; "
    "color: #495057; line-height: 1.6; }"
    ".meta-item { display: inline-block; margin-right: 14px; }"
    ".wrap-text { overflow-wrap: anywhere; word-break: break-word; }"
    "@media only screen and (max-width: 640px) {"
    "  .report-shell { padding: 6px !important; }"
    "  .report-body { padding: 12px !important; }"
    "  .report-header { padding: 14px 16px !important; }"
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
        """Initialize report generator with reporting/alerting configs and state.

        Args:
            reporting_config: Validated reporting settings (formats, retention, email).
            alerting_config: Alerting settings reused for SMTP and recipient groups.
            state_store: Persistent state tracker for daily email timestamps.
            email_client: Optional mock/custom ``EmailClient`` for unit tests.
            logger: Optional application logger.
            base_dir: Project root used to resolve relative report directories.
        """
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
            self.email_client = EmailClient(alerting_config.smtp, dry_run_mailbox_dir=drop_dir)

    def _resolve_path(self, raw_path: str) -> Path:
        """Resolve relative directories against ``base_dir``."""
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
        """Compute overall pipeline health and wrap stages/issues into a ``MonitorReport``.

        Rollup rules:
            - ``ERROR`` if any stage is ``ERROR`` or any issue has ``CRITICAL`` severity.
            - ``DEGRADED`` if any other issue exists or any stage is ``DEGRADED``.
            - ``HEALTHY`` otherwise.
        """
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
        """Save local report files and/or email the report according to configuration.

        Args:
            report: Completed :class:`~src.models.MonitorReport` for this run.
            force_email: When ``True``, send the summary email even if ``daily_at``
                has not been reached or already ran today.

        Returns:
            Dictionary with ``saved_files`` (list of ``Path``) and ``email_sent`` (bool).
        """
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

    def _cleanup_old_reports(
        self,
        report_dir: Path,
        retention_days: int,
        now: datetime | None = None,
    ) -> None:
        """Remove saved report files older than ``retention_days`` and empty date folders.

        Scans both the root ``report_dir`` (for legacy flat report files) and
        ``YYYY-MM-DD`` date subfolders. Unrelated folders (such as
        ``dry_run_mailbox_dir``) are left untouched.
        """
        if retention_days <= 0 or not report_dir.exists():
            return

        ref_now = now or datetime.now()
        cutoff = ref_now - timedelta(days=retention_days)

        # 1. Clean any legacy flat report files directly inside report_dir.
        for path in report_dir.glob("monitor_report_*"):
            if not path.is_file():
                continue
            try:
                if datetime.fromtimestamp(path.stat().st_mtime) < cutoff:
                    path.unlink()
            except OSError:
                continue

        # 2. Clean expired report files inside YYYY-MM-DD date folders and prune empty ones.
        for subdir in report_dir.iterdir():
            if not subdir.is_dir() or not DATE_FOLDER_RE.match(subdir.name):
                continue

            for path in subdir.glob("monitor_report_*"):
                if not path.is_file():
                    continue
                try:
                    if datetime.fromtimestamp(path.stat().st_mtime) < cutoff:
                        path.unlink()
                except OSError:
                    continue

            try:
                folder_date = datetime.strptime(subdir.name, "%Y-%m-%d").date()
                if folder_date < cutoff.date() and not any(subdir.iterdir()):
                    subdir.rmdir()
            except (OSError, ValueError):
                continue

    def _save_local_reports(self, report: MonitorReport) -> list[Path]:
        """Write configured local report formats inside ``<directory>/YYYY-MM-DD/``."""
        report_dir = self._resolve_path(self.config.save_local.directory)
        date_folder = report.generated_at.strftime("%Y-%m-%d")
        day_dir = report_dir / date_folder
        day_dir.mkdir(parents=True, exist_ok=True)

        self._cleanup_old_reports(report_dir, self.config.save_local.retention_days)

        stamp = report.generated_at.strftime("%Y%m%d_%H%M%S")
        saved: list[Path] = []

        for fmt in self.config.save_local.formats:
            target = day_dir / f"monitor_report_{stamp}.{fmt}"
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
        """Determine whether an email summary is due based on configured ``schedule_mode``."""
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
        """Render a mobile-responsive HTML pipeline health and transfer status report."""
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
                "<tr style='border-bottom:1px solid #dee2e6;'>"
                "<td data-label='Stage' class='wrap-text' "
                f"style='padding:8px 10px;'>{html.escape(stage.stage)}</td>"
                "<td data-label='Flow' style='padding:8px 10px;'>"
                f"{html.escape(stage.flow)}</td>"
                "<td data-label='Status' style='padding:8px 10px;'>"
                "<span style='display:inline-block;padding:3px 8px;border-radius:4px;"
                "color:#fff;font-size:11px;font-weight:bold;"
                f"background:{badge};'>{html.escape(stage.status)}</span></td>"
                "<td data-label='Files' style='padding:8px 10px;'>"
                f"{stage.file_count}</td>"
                "<td data-label='Oldest Age' style='padding:8px 10px;'>"
                f"{age_text}</td>"
                "<td data-label='Last Activity' style='padding:8px 10px;'>"
                f"{act_text}</td>"
                "<td data-label='Notes' class='wrap-text' "
                f"style='padding:8px 10px;color:#495057;'>{notes_text}</td>"
                "</tr>"
            )

        issue_section = (
            "<p style='color:#198754;font-weight:bold;'>"
            "No pipeline issues detected during this run.</p>"
        )
        if report.issues:
            issue_rows = "".join(
                "<tr style='border-bottom:1px solid #dee2e6;'>"
                "<td data-label='Code' class='wrap-text' "
                f"style='padding:8px 10px;font-weight:600;'>{html.escape(i.code)}</td>"
                "<td data-label='Severity' style='padding:8px 10px;'>"
                f"{html.escape(i.severity.value)}</td>"
                "<td data-label='Details' class='wrap-text' style='padding:8px 10px;'>"
                f"<strong>{html.escape(i.title)}</strong><br/>"
                f"<span style='color:#495057;'>{html.escape(i.details)}</span></td>"
                "<td data-label='Action' class='wrap-text' style='padding:8px 10px;'>"
                f"{html.escape(i.action_required)}</td>"
                "</tr>"
                for i in report.issues
            )
            issue_section = (
                "<h3 style='margin-top:24px;margin-bottom:10px;'>Detected Issues</h3>"
                "<div style='width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;'>"
                "<table class='resp-table' style='width:100%;border-collapse:collapse;"
                "font-size:13px;'>"
                "<thead><tr style='background:#f8f9fa;border-bottom:2px solid #dee2e6;'>"
                "<th style='text-align:left;padding:8px 10px;'>Code</th>"
                "<th style='text-align:left;padding:8px 10px;'>Severity</th>"
                "<th style='text-align:left;padding:8px 10px;'>Details</th>"
                "<th style='text-align:left;padding:8px 10px;'>Action</th>"
                f"</tr></thead><tbody>{issue_rows}</tbody></table></div>"
            )

        return (
            "<!DOCTYPE html><html><head><meta charset='utf-8'/>"
            "<meta name='viewport' content='width=device-width, initial-scale=1.0'/>"
            f"{RESPONSIVE_REPORT_CSS}</head>"
            "<body style='font-family:Segoe UI,Arial,sans-serif;background:#f4f6f9;"
            "margin:0;padding:0;'>"
            "<div class='report-shell'>"
            "<div class='report-card'>"
            f"<div class='report-header' style='background:{overall_color};color:#ffffff;"
            "padding:16px 20px;'>"
            "<h2 style='margin:0;font-size:18px;line-height:1.3;'>"
            "LXT/MTX Transfer Monitoring Report &mdash; "
            f"{html.escape(report.overall_status)}</h2></div>"
            "<div class='meta-bar'>"
            f"<span class='meta-item'><strong>Environment:</strong> "
            f"{html.escape(report.environment)}</span>"
            f"<span class='meta-item'><strong>Generated:</strong> {ts_str}</span>"
            f"<span class='meta-item'><strong>Duration:</strong> "
            f"{report.duration_seconds:.2f}s</span>"
            "</div>"
            "<div class='report-body' style='padding:18px 20px;'>"
            "<h3 style='margin-top:0;margin-bottom:10px;'>Stage Summary</h3>"
            "<div style='width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;'>"
            "<table class='resp-table' style='width:100%;border-collapse:collapse;"
            "font-size:13px;'>"
            "<thead><tr style='background:#f8f9fa;border-bottom:2px solid #dee2e6;'>"
            "<th style='text-align:left;padding:8px 10px;'>Stage</th>"
            "<th style='text-align:left;padding:8px 10px;'>Flow</th>"
            "<th style='text-align:left;padding:8px 10px;'>Status</th>"
            "<th style='text-align:left;padding:8px 10px;'>Files</th>"
            "<th style='text-align:left;padding:8px 10px;'>Oldest Age</th>"
            "<th style='text-align:left;padding:8px 10px;'>Last Activity</th>"
            "<th style='text-align:left;padding:8px 10px;'>Notes</th>"
            f"</tr></thead><tbody>{''.join(stage_rows)}</tbody></table></div>"
            f"{issue_section}</div></div></div></body></html>"
        )
