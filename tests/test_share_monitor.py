"""Unit tests for NetworkShareMonitor across LXT extraction and read stages."""

from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from src.config import (
    ActiveHoursConfig,
    ExpectedScheduleConfig,
    NetworkShareConfig,
    NetworkShareConnectionConfig,
    NetworkSharePatterns,
    NetworkShareThresholds,
)
from src.monitors.share_monitor import NetworkShareMonitor
from src.state_store import StateStore


def _make_share_config(
    share_path: str,
    zip_inactivity_minutes: int | None = 180,
) -> NetworkShareConfig:
    """Create a local-mode NetworkShareConfig for unit tests."""
    return NetworkShareConfig(
        enabled=True,
        name="TestShare",
        connection=NetworkShareConnectionConfig(
            mode="local",
            host="",
            share_path=share_path,
            username_env_var="",
            password_env_var="",
            timeout_seconds=10,
        ),
        patterns=NetworkSharePatterns(
            inbound_zip=r"^LrfDataFile_[A-Za-z0-9]+_\d{6}\.zip$",
            extracted_xml=r"^LrfDataFile_\d+_\d{6}\.xml$",
            date_folder=r"^\d{6}$",
            lxt_file=r"^[A-Za-z0-9]{7}\.lxt$",
            archive_subfolder="read",
            ignored_root_files=["done", "thumbs.db"],
            ignored_root_extensions=[".bat"],
        ),
        thresholds=NetworkShareThresholds(
            zip_stuck_minutes=10,
            xml_stuck_minutes=10,
            lxt_unprocessed_minutes=60,
            zero_byte_grace_minutes=2,
            zip_inactivity_minutes=zip_inactivity_minutes,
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
                enabled=False,
                days_of_week=["Monday"],
                expected_by_time="10:00",
            ),
        ),
    )


def _set_mtime(path: Path, dt: datetime) -> None:
    """Adjust file modification timestamp for age-threshold tests."""
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


class TestNetworkShareMonitor(unittest.TestCase):
    """Verify all LXT share stage detections using real temporary directories."""

    def test_healthy_share_with_done_bat_and_read_archive(self) -> None:
        """Ignore done/.bat and recognize archived read/.lxt activity as healthy."""
        now = datetime.now()
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "done").write_text("archived xml", encoding="utf-8")
            (root / "lxtxtrct.bat").write_text("@echo off", encoding="utf-8")

            read_dir = root / "261125" / "read"
            read_dir.mkdir(parents=True)
            archived_lxt = read_dir / "8263221.lxt"
            archived_lxt.write_text("<xml/>", encoding="utf-8")
            _set_mtime(archived_lxt, now - timedelta(minutes=5))

            store = StateStore(root / "state.json")
            monitor = NetworkShareMonitor(_make_share_config(str(root)), store)
            issues, metrics = monitor.inspect(now=now)

        self.assertEqual(issues, [])
        self.assertEqual(len(metrics), 3)
        self.assertTrue(all(m.status == "HEALTHY" for m in metrics))
        self.assertEqual(metrics[2].file_count, 1)

    def test_detects_stuck_zip_xml_space_error_unprocessed_lxt_and_corrupt(self) -> None:
        """Verify each LXT bottleneck and malformed space-in-filename error triggers."""
        now = datetime.now()
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            # 1. Stuck inbound ZIP (>10m)
            stuck_zip = root / "LrfDataFile_BFS19_010826.zip"
            stuck_zip.write_bytes(b"PK...")
            _set_mtime(stuck_zip, now - timedelta(minutes=25))

            # 2. Stuck valid XML (>10m)
            stuck_xml = root / "LrfDataFile_18263221_010826.xml"
            stuck_xml.write_text("<sales/>", encoding="utf-8")
            _set_mtime(stuck_xml, now - timedelta(minutes=20))

            # 3. Malformed XML with stray space (exact production bug from screenshot)
            malformed_xml = root / "LrfDataFile_18263221 _251126.xml"
            malformed_xml.write_text("<sales/>", encoding="utf-8")
            _set_mtime(malformed_xml, now - timedelta(minutes=15))

            # 4. Corrupt zero-byte file (>2m)
            corrupt = root / "LrfDataFile_LPL2_051023.zip"
            corrupt.write_bytes(b"")
            _set_mtime(corrupt, now - timedelta(minutes=10))

            # 5. Unprocessed .lxt inside date folder (>60m)
            date_dir = root / "261125"
            date_dir.mkdir()
            unproc = date_dir / "8263221.lxt"
            unproc.write_text("<sales/>", encoding="utf-8")
            _set_mtime(unproc, now - timedelta(minutes=90))

            store = StateStore(root / "state.json")
            monitor = NetworkShareMonitor(_make_share_config(str(root)), store)
            issues, metrics = monitor.inspect(now=now)

        codes = {issue.code for issue in issues}
        self.assertEqual(
            codes,
            {
                "SHARE_ZIP_STUCK",
                "SHARE_XML_STUCK",
                "SHARE_UNEXPECTED_FILE",
                "SHARE_CORRUPT_FILE",
                "SHARE_LXT_UNPROCESSED",
            },
        )
        unexpected = next(i for i in issues if i.code == "SHARE_UNEXPECTED_FILE")
        self.assertIn("LrfDataFile_18263221 _251126.xml", unexpected.files[0])
        self.assertEqual(metrics[0].status, "DEGRADED")
        self.assertEqual(metrics[1].status, "DEGRADED")

    def test_inactivity_triggers_when_no_files_for_long_time(self) -> None:
        """Emit SHARE_NO_ACTIVITY_ZIP when share inactivity exceeds threshold."""
        now = datetime.now()
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = StateStore(root / "state.json")
            # Seed baseline first_monitored_at 4 hours ago.
            store.ensure_activity_baseline("share:zip", now - timedelta(hours=4))

            cfg = _make_share_config(str(root), zip_inactivity_minutes=120)
            issues, _ = NetworkShareMonitor(cfg, store).inspect(now=now)

        self.assertEqual([i.code for i in issues], ["SHARE_NO_ACTIVITY_ZIP"])

    def test_unreachable_share_emits_connection_error(self) -> None:
        """Emit SHARE_CONNECTION_ERROR when share root cannot be reached."""
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.exists.return_value = False
        factory = MagicMock(return_value=mock_client)

        with tempfile.TemporaryDirectory() as tmp_dir:
            store = StateStore(Path(tmp_dir) / "state.json")
            cfg = _make_share_config(r"\\missing\share")
            issues, metrics = NetworkShareMonitor(
                cfg, store, client_factory=factory
            ).inspect()

        self.assertEqual([i.code for i in issues], ["SHARE_CONNECTION_ERROR"])
        self.assertEqual(metrics[0].status, "ERROR")


if __name__ == "__main__":
    unittest.main()
