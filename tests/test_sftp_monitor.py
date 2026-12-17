"""Unit tests for StateStore, schedule checks, and multi-flow SFTPMonitor."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

from src.config import (
    ActiveHoursConfig,
    ExpectedScheduleConfig,
    SFTPConnectionConfig,
    SFTPFileRules,
    SFTPFlowConfig,
    SFTPThresholds,
)
from src.models import FileRecord
from src.monitors.schedule_checks import evaluate_absence_reasons, is_within_active_window
from src.monitors.sftp_monitor import SFTPMonitor
from src.state_store import StateStore


def _make_flow(
    name: str,
    pattern: str,
    remote_dir: str = "/exports/out",
    stuck_minutes: int = 30,
    inactivity_minutes: int | None = 180,
    schedule_enabled: bool = False,
    expected_by: str = "10:00",
) -> SFTPFlowConfig:
    """Create a synthetic SFTPFlowConfig for unit testing."""
    return SFTPFlowConfig(
        name=name,
        enabled=True,
        connection=SFTPConnectionConfig(
            host="sftp.example.com",
            port=22,
            username="tester",
            auth_type="password",
            password_env_var="TEST_PWD",
            ssh_key_path="",
            host_key_policy="auto_add",
            known_hosts_path="",
            timeout_seconds=10,
        ),
        remote_directory=remote_dir,
        file_rules=SFTPFileRules(
            allowed_extensions=[".zip"],
            filename_pattern=pattern,
            ignore_patterns=[],
        ),
        thresholds=SFTPThresholds(
            stuck_minutes=stuck_minutes,
            inactivity_minutes=inactivity_minutes,
            inactivity_active_days=[
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
                "Saturday",
                "Sunday",
            ],
            inactivity_active_hours=ActiveHoursConfig(
                enabled=False, start="06:00", end="22:00"
            ),
            expected_schedule=ExpectedScheduleConfig(
                enabled=schedule_enabled,
                days_of_week=[
                    "Monday",
                    "Tuesday",
                    "Wednesday",
                    "Thursday",
                    "Friday",
                ],
                expected_by_time=expected_by,
            ),
        ),
    )


class TestStateStoreAndScheduleChecks(unittest.TestCase):
    """Verify activity tracking, atomic persistence, and absence evaluations."""

    def test_state_store_activity_does_not_refresh_on_unchanged_stuck_file(self) -> None:
        """Ensure identical stuck file signatures do not advance last_activity_at."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "state.json"
            store = StateStore(state_path)

            t1 = datetime(2026, 12, 17, 9, 0, 0)
            file_mtime = datetime(2026, 12, 17, 8, 55, 0)
            sig = ["LrfDataFile_BFS19_010826.zip|1700000000|1024"]

            last_act = store.record_activity("sftp:lxt", t1, sig, file_mtime)
            self.assertEqual(last_act, file_mtime)
            store.save(t1)

            # Reload from disk and scan same stuck file 2 hours later.
            reloaded = StateStore(state_path)
            t2 = datetime(2026, 12, 17, 11, 0, 0)
            last_act_after = reloaded.record_activity("sftp:lxt", t2, sig, file_mtime)
            self.assertEqual(last_act_after, file_mtime)

    def test_active_hours_supports_overnight_windows(self) -> None:
        """Ensure overnight active windows like 22:00->06:00 evaluate properly."""
        hours = ActiveHoursConfig(enabled=True, start="22:00", end="06:00")
        days = ["Monday", "Tuesday"]
        monday_night = datetime(2026, 12, 14, 23, 30)  # Monday
        monday_noon = datetime(2026, 12, 14, 12, 0)
        self.assertTrue(is_within_active_window(monday_night, days, hours))
        self.assertFalse(is_within_active_window(monday_noon, days, hours))

    def test_absence_checks_both_rolling_and_daily_cutoff(self) -> None:
        """Verify both inactivity_minutes and expected_schedule trigger accurately."""
        now = datetime(2026, 12, 17, 11, 0)  # Thursday
        last_seen = datetime(2026, 12, 16, 15, 0)
        reasons = evaluate_absence_reasons(
            now=now,
            last_activity_at=last_seen,
            first_monitored_at=last_seen,
            inactivity_minutes=120,
            active_days=["Thursday"],
            active_hours=ActiveHoursConfig(enabled=False, start="06:00", end="22:00"),
            expected_schedule=ExpectedScheduleConfig(
                enabled=True, days_of_week=["Thursday"], expected_by_time="10:00"
            ),
        )
        self.assertEqual(len(reasons), 2)


class TestSFTPMonitor(unittest.TestCase):
    """Verify LXT/MTX classification, disallowed files, stuck files, and errors."""

    def test_shared_location_classifies_lxt_mtx_and_flags_rogues(self) -> None:
        """Verify shared SFTP folder separates LXT, MTX, stuck, and rogue files."""
        now = datetime(2026, 12, 17, 12, 0, 0)
        lxt_flow = _make_flow("LXT", r"^LrfDataFile_[A-Za-z0-9]+_\d{6}\.zip$")
        mtx_flow = _make_flow("MTX", r"^\d+_EXP_\d{8}_V\d+_[A-Za-z0-9]+\.zip$")

        entries = [
            # Fresh LXT zip (healthy)
            FileRecord(
                name="LrfDataFile_BFS19_010826.zip",
                path="/exports/out/LrfDataFile_BFS19_010826.zip",
                size=4096,
                modified_time=now - timedelta(minutes=5),
                extension=".zip",
            ),
            # Stuck MTX zip (older than 30m)
            FileRecord(
                name="28301453_EXP_20251130_V0208_IRE.zip",
                path="/exports/out/28301453_EXP_20251130_V0208_IRE.zip",
                size=8192,
                modified_time=now - timedelta(minutes=45),
                extension=".zip",
            ),
            # Disallowed non-zip file
            FileRecord(
                name="bad_export.xml",
                path="/exports/out/bad_export.xml",
                size=512,
                modified_time=now - timedelta(minutes=2),
                extension=".xml",
            ),
            # Unrecognized zip filename
            FileRecord(
                name="random_archive.zip",
                path="/exports/out/random_archive.zip",
                size=1024,
                modified_time=now - timedelta(minutes=2),
                extension=".zip",
            ),
            # Subdirectory should be ignored
            FileRecord(
                name="backup",
                path="/exports/out/backup",
                size=0,
                modified_time=now,
                extension="",
                is_dir=True,
            ),
        ]

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.list_entries.return_value = entries
        factory = MagicMock(return_value=mock_client)

        with tempfile.TemporaryDirectory() as tmp_dir:
            store = StateStore(Path(tmp_dir) / "state.json")
            monitor = SFTPMonitor(
                [lxt_flow, mtx_flow],
                state_store=store,
                client_factory=factory,
            )
            issues, metrics = monitor.inspect(now=now)

        # Should open only ONE SFTP connection since LXT & MTX share location.
        factory.assert_called_once()
        codes = {issue.code for issue in issues}
        self.assertEqual(codes, {"SFTP_DISALLOWED_FILE", "SFTP_FILE_STUCK_MTX"})

        disallowed = next(i for i in issues if i.code == "SFTP_DISALLOWED_FILE")
        self.assertEqual(len(disallowed.files), 2)

        lxt_metric = next(m for m in metrics if m.flow == "LXT")
        mtx_metric = next(m for m in metrics if m.flow == "MTX")
        self.assertEqual(lxt_metric.file_count, 1)
        self.assertEqual(mtx_metric.file_count, 1)
        self.assertEqual(mtx_metric.status, "DEGRADED")

    def test_connection_failure_emits_critical_issue(self) -> None:
        """Verify SFTP connection outage generates SFTP_CONNECTION_ERROR."""
        lxt_flow = _make_flow("LXT", r"^LrfDataFile_[A-Za-z0-9]+_\d{6}\.zip$")
        factory = MagicMock(side_effect=RuntimeError("Connection refused"))

        with tempfile.TemporaryDirectory() as tmp_dir:
            store = StateStore(Path(tmp_dir) / "state.json")
            monitor = SFTPMonitor([lxt_flow], state_store=store, client_factory=factory)
            issues, metrics = monitor.inspect()

        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].code, "SFTP_CONNECTION_ERROR")
        self.assertEqual(metrics[0].status, "ERROR")

    def test_unrestricted_flow_extension_not_blocked_by_sibling_flow(self) -> None:
        """Allow non-zip files for a flow with empty allowed_extensions."""
        now = datetime(2026, 12, 17, 12, 0, 0)
        zip_flow = _make_flow("LXT", r"^LrfDataFile_[A-Za-z0-9]+_\d{6}\.zip$")
        any_flow = SFTPFlowConfig(
            name="ANYEXT",
            enabled=True,
            connection=zip_flow.connection,
            remote_directory=zip_flow.remote_directory,
            file_rules=SFTPFileRules(
                allowed_extensions=[],
                filename_pattern=r"^report_\d+\.csv$",
                ignore_patterns=[],
            ),
            thresholds=zip_flow.thresholds,
        )
        entries = [
            FileRecord(
                name="report_123.csv",
                path="/exports/out/report_123.csv",
                size=100,
                modified_time=now - timedelta(minutes=2),
                extension=".csv",
            )
        ]
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.list_entries.return_value = entries
        factory = MagicMock(return_value=mock_client)

        with tempfile.TemporaryDirectory() as tmp_dir:
            store = StateStore(Path(tmp_dir) / "state.json")
            issues, metrics = SFTPMonitor(
                [zip_flow, any_flow], state_store=store, client_factory=factory
            ).inspect(now=now)

        self.assertFalse(any(i.code == "SFTP_DISALLOWED_FILE" for i in issues))
        any_metric = next(m for m in metrics if m.flow == "ANYEXT")
        self.assertEqual(any_metric.file_count, 1)


if __name__ == "__main__":
    unittest.main()
