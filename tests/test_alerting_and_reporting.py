"""Unit tests for per-issue AlertManager routing and ReportGenerator."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from src.alerting import AlertManager
from src.config import (
    AlertingConfig,
    EmailReportConfig,
    LocalReportConfig,
    ReportingConfig,
    SmtpConfig,
)
from src.models import Issue, Severity, StageMetrics
from src.reporting import ReportGenerator
from src.state_store import StateStore


def _make_alerting_config(cooldown_minutes: int = 60) -> AlertingConfig:
    """Create a synthetic AlertingConfig with per-issue routing rules."""
    return AlertingConfig(
        enabled=True,
        smtp=SmtpConfig(
            host="smtp.example.com",
            port=587,
            security="starttls",
            auth_mode="login",
            username_env_var="U",
            password_env_var="P",
            from_address="monitor@example.com",
            from_address_env_var="",
            envelope_from=None,
            timeout_seconds=15,
        ),
        subject_prefix="[TEST]",
        cooldown_minutes=cooldown_minutes,
        send_recovery_alert=True,
        dry_run_mailbox_dir="",
        recipient_groups={
            "default": ["ops@example.com"],
            "sftp_team": ["sftp@example.com"],
            "network_team": ["net@example.com"],
            "upstream_team": ["up@example.com"],
        },
        routing_rules={
            "SFTP_FILE_STUCK_LXT": ["sftp_team"],
            "SHARE_UNEXPECTED_FILE": ["network_team", "upstream_team"],
            "*": ["default"],
        },
    )


class TestAlertManager(unittest.TestCase):
    """Verify per-issue recipient routing, cooldowns, and recovery emails."""

    def test_routes_issues_per_code_and_handles_cooldown_and_recovery(self) -> None:
        """Send routed alerts, suppress during cooldown, and send routed recovery."""
        mock_email = MagicMock()
        mock_email.dry_run_mailbox_dir = None
        mock_email.send_email.return_value = None

        cfg = _make_alerting_config(cooldown_minutes=60)
        t0 = datetime(2026, 12, 17, 10, 0, 0)

        stuck_lxt = Issue(
            stage="SFTP",
            flow="LXT",
            code="SFTP_FILE_STUCK_LXT",
            severity=Severity.HIGH,
            title="LXT stuck",
            details="File <bad> waiting",
            action_required="Check mover",
            files=["LrfDataFile_BFS19_010826.zip"],
        )
        unexpected_share = Issue(
            stage="Share",
            flow="LXT",
            code="SHARE_UNEXPECTED_FILE",
            severity=Severity.HIGH,
            title="Malformed XML",
            details="Space in filename",
            action_required="Fix upstream",
            files=["LrfDataFile_18263221 _251126.xml"],
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            store = StateStore(Path(tmp_dir) / "state.json")
            manager = AlertManager(cfg, store, email_client=mock_email)

            # 1. First run: 2 separate recipient batches (sftp_team vs network+upstream)
            res1 = manager.process_alerts([stuck_lxt, unexpected_share], now=t0)
            self.assertEqual(res1["alerts_sent"], 2)
            self.assertEqual(mock_email.send_email.call_count, 2)

            sent_recipients = [
                tuple(sorted(call.kwargs["recipients"]))
                for call in mock_email.send_email.call_args_list
            ]
            self.assertIn(("sftp@example.com",), sent_recipients)
            self.assertIn(("net@example.com", "up@example.com"), sent_recipients)

            # Verify HTML escaping worked for "<bad>".
            first_html = mock_email.send_email.call_args_list[0].kwargs["html_body"]
            self.assertIn("&lt;bad&gt;", first_html)

            # 2. Second run 15m later: both suppressed by 60m cooldown
            res2 = manager.process_alerts(
                [stuck_lxt, unexpected_share], now=t0 + timedelta(minutes=15)
            )
            self.assertEqual(res2["alerts_sent"], 0)
            self.assertEqual(res2["suppressed"], 2)

            # 3. Third run: unexpected_share resolved -> recovery goes only to net+up
            mock_email.send_email.reset_mock()
            res3 = manager.process_alerts(
                [stuck_lxt], now=t0 + timedelta(minutes=25)
            )
            self.assertEqual(res3["recoveries_sent"], 1)
            self.assertEqual(
                sorted(mock_email.send_email.call_args.kwargs["recipients"]),
                ["net@example.com", "up@example.com"],
            )
            self.assertIn("[RECOVERY]", mock_email.send_email.call_args.kwargs["subject"])


class TestReportGenerator(unittest.TestCase):
    """Verify local report formats (HTML/JSON/CSV) and daily email scheduling."""

    def test_saves_local_reports_and_respects_daily_email_schedule(self) -> None:
        """Write html/json/csv locally and trigger daily_at email only once per day."""
        alert_cfg = _make_alerting_config()
        mock_email = MagicMock()
        mock_email.dry_run_mailbox_dir = None
        mock_email.send_email.return_value = None

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            report_cfg = ReportingConfig(
                enabled=True,
                save_local=LocalReportConfig(
                    enabled=True,
                    directory=str(root / "reports"),
                    formats=["html", "json", "csv"],
                    retention_days=7,
                ),
                send_email=EmailReportConfig(
                    enabled=True,
                    recipients=["default"],
                    subject_prefix="[REPORT]",
                    schedule_mode="daily_at",
                    send_at_time="18:00",
                ),
            )
            store = StateStore(root / "state.json")
            gen = ReportGenerator(
                report_cfg, alert_cfg, store, email_client=mock_email, base_dir=root
            )
            stages = [
                StageMetrics(
                    stage="SFTP",
                    flow="LXT",
                    status="HEALTHY",
                    file_count=0,
                    last_activity_at=datetime(2026, 12, 17, 9, 30),
                )
            ]

            # Before 18:00 -> saves files locally, does NOT send daily email yet.
            r1 = gen.build_report(
                "Test", stages, [], 0.5, generated_at=datetime(2026, 12, 17, 17, 0)
            )
            out1 = gen.generate_and_deliver(r1)
            self.assertEqual(len(out1["saved_files"]), 3)
            self.assertFalse(out1["email_sent"])

            # Verify JSON & CSV contents
            json_file = next(p for p in out1["saved_files"] if p.suffix == ".json")
            csv_file = next(p for p in out1["saved_files"] if p.suffix == ".csv")
            self.assertEqual(json.loads(json_file.read_text())["overall_status"], "HEALTHY")
            with open(csv_file, "r", encoding="utf-8") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1][3], "SFTP")

            # At 18:05 -> sends daily email once, then skips duplicate send at 18:10.
            r2 = gen.build_report(
                "Test", stages, [], 0.5, generated_at=datetime(2026, 12, 17, 18, 5)
            )
            out2 = gen.generate_and_deliver(r2)
            self.assertTrue(out2["email_sent"])
            self.assertEqual(mock_email.send_email.call_count, 1)

            r3 = gen.build_report(
                "Test", stages, [], 0.5, generated_at=datetime(2026, 12, 17, 18, 10)
            )
            out3 = gen.generate_and_deliver(r3)
            self.assertFalse(out3["email_sent"])
            self.assertEqual(mock_email.send_email.call_count, 1)


if __name__ == "__main__":
    unittest.main()
