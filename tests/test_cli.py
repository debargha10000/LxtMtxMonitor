"""End-to-end CLI tests for src/main.py orchestration, dry-run, and error codes."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.main import main
from src.models import FileRecord


class TestCLIEndToEnd(unittest.TestCase):
    """Verify CLI exit codes, dry-run behavior, and full cycle report/alert flow."""

    def test_missing_config_returns_exit_code_2(self) -> None:
        """Missing config file should return exit code 2 without crashing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            code = main(
                ["--config", "does_not_exist.json"],
                base_dir=Path(tmp_dir),
            )
        self.assertEqual(code, 2)

    def test_full_cycle_detects_issues_drops_alert_and_writes_reports(self) -> None:
        """Run full CLI cycle with mocked SFTP + local share + dry_run_mailbox_dir."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            share_dir = root / "share"
            share_dir.mkdir()
            (share_dir / "LrfDataFile_18263221 _251126.xml").write_text(
                "<xml/>", encoding="utf-8"
            )

            cfg_path = root / "config.json"
            cfg_data = {
                "general": {
                    "environment": "E2ETest",
                    "monitor_interval_minutes": 5,
                    "log_directory": "logs",
                    "log_level": "INFO",
                    "max_log_retention_days": 7,
                    "state_file_path": "data/state.json",
                },
                "sftp_flows": [
                    {
                        "name": "LXT",
                        "enabled": True,
                        "connection": {
                            "host": "sftp.example.com",
                            "port": 22,
                            "username": "u",
                            "auth_type": "password",
                            "password_env_var": "E2E_SFTP_PWD",
                            "ssh_key_path": "",
                            "host_key_policy": "auto_add",
                            "known_hosts_path": "",
                            "timeout_seconds": 10,
                        },
                        "remote_directory": "/out",
                        "file_rules": {
                            "allowed_extensions": [".zip"],
                            "filename_pattern": r"^LrfDataFile_[A-Za-z0-9]+_\d{6}\.zip$",
                            "ignore_patterns": [],
                        },
                        "thresholds": {
                            "stuck_minutes": 30,
                            "inactivity_minutes": None,
                            "inactivity_active_days": ["Monday"],
                            "inactivity_active_hours": {
                                "enabled": False,
                                "start": "06:00",
                                "end": "22:00",
                            },
                            "expected_schedule": {
                                "enabled": False,
                                "days_of_week": ["Monday"],
                                "expected_by_time": "10:00",
                            },
                        },
                    }
                ],
                "network_share": {
                    "enabled": True,
                    "name": "LocalShare",
                    "connection": {
                        "mode": "local",
                        "host": "",
                        "share_path": str(share_dir),
                        "username_env_var": "",
                        "password_env_var": "",
                        "timeout_seconds": 10,
                    },
                    "patterns": {
                        "inbound_zip": r"^LrfDataFile_[A-Za-z0-9]+_\d{6}\.zip$",
                        "extracted_xml": r"^LrfDataFile_\d+_\d{6}\.xml$",
                        "date_folder": r"^\d{6}$",
                        "lxt_file": r"^[A-Za-z0-9]{7}\.lxt$",
                        "archive_subfolder": "read",
                        "ignored_root_files": ["done", "thumbs.db"],
                        "ignored_root_extensions": [".bat"],
                    },
                    "thresholds": {
                        "zip_stuck_minutes": 10,
                        "xml_stuck_minutes": 10,
                        "lxt_unprocessed_minutes": 60,
                        "zero_byte_grace_minutes": 2,
                        "zip_inactivity_minutes": None,
                        "inactivity_active_days": ["Monday"],
                        "inactivity_active_hours": {
                            "enabled": False,
                            "start": "06:00",
                            "end": "22:00",
                        },
                        "expected_schedule": {
                            "enabled": False,
                            "days_of_week": ["Monday"],
                            "expected_by_time": "10:00",
                        },
                    },
                },
                "alerting": {
                    "enabled": True,
                    "smtp": {
                        "host": "smtp.example.com",
                        "port": 587,
                        "security": "starttls",
                        "auth_mode": "login",
                        "username_env_var": "",
                        "password_env_var": "",
                        "from_address": "mon@example.com",
                        "from_address_env_var": "",
                        "envelope_from": "",
                        "timeout_seconds": 15,
                    },
                    "subject_prefix": "[E2E]",
                    "cooldown_minutes": 60,
                    "send_recovery_alert": True,
                    "dry_run_mailbox_dir": "mailbox",
                    "recipient_groups": {"default": ["ops@example.com"]},
                    "routing_rules": {"*": ["default"]},
                },
                "reporting": {
                    "enabled": True,
                    "save_local": {
                        "enabled": True,
                        "directory": "reports",
                        "formats": ["json", "html"],
                        "retention_days": 7,
                    },
                    "send_email": {
                        "enabled": False,
                        "recipients": ["default"],
                        "subject_prefix": "[RPT]",
                        "schedule_mode": "every_run",
                        "send_at_time": "18:00",
                    },
                },
            }
            cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

            mock_sftp = MagicMock()
            mock_sftp.__enter__.return_value = mock_sftp
            mock_sftp.list_entries.return_value = [
                FileRecord(
                    name="LrfDataFile_BFS19_010826.zip",
                    path="/out/LrfDataFile_BFS19_010826.zip",
                    size=1024,
                    modified_time=datetime.now() - timedelta(minutes=2),
                    extension=".zip",
                )
            ]

            with (
                patch.dict(os.environ, {"E2E_SFTP_PWD": "secret"}, clear=False),
                patch("src.monitors.sftp_monitor.SFTPClient", return_value=mock_sftp),
            ):
                # 1. Dry run must not write state, reports, or mailbox drops.
                dry_exit = main(
                    ["--config", str(cfg_path), "--dry-run"],
                    base_dir=root,
                )
                self.assertEqual(dry_exit, 1)
                self.assertFalse((root / "data" / "state.json").exists())
                self.assertFalse((root / "mailbox").exists())

                # 2. Live run writes state, date-wise local reports, and dry-run alert email.
                live_exit = main(["--config", str(cfg_path)], base_dir=root)
                self.assertEqual(live_exit, 1)
                self.assertTrue((root / "data" / "state.json").exists())
                self.assertTrue(list((root / "mailbox").glob("email_*.html")))
                today_dir = root / "reports" / datetime.now().strftime("%Y-%m-%d")
                self.assertTrue(list(today_dir.glob("monitor_report_*.json")))
                self.assertTrue(list(today_dir.glob("monitor_report_*.html")))

            # Close logger file handles created during test so TemporaryDirectory cleans up.
            import logging

            logger = logging.getLogger("LxtMtxMonitor")
            for handler in list(logger.handlers):
                handler.close()
                logger.removeHandler(handler)


if __name__ == "__main__":
    unittest.main()
