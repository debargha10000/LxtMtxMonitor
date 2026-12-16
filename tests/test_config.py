"""Unit tests for configuration loading, validation, models, and logging."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from src.config import ConfigError, load_config
from src.logger import log_event, setup_logger
from src.models import Issue, MonitorReport, Severity, StageMetrics

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestConfigAndModels(unittest.TestCase):
    """Verify config parsing, regex rules, routing resolution, and error handling."""

    def test_example_config_loads_and_patterns_match_samples(self) -> None:
        """Validate example config loads cleanly and matches LXT/MTX sample names."""
        env_vars = {
            "SFTP_PASSWORD": "dummy_sftp_password",
            "NETWORK_USERNAME": "DOMAIN\\dummy_user",
            "NETWORK_PASSWORD": "dummy_network_password",
            "SMTP_USERNAME": "dummy_smtp_user",
            "SMTP_PASSWORD": "dummy_smtp_password",
        }
        example_cfg_path = PROJECT_ROOT / "config" / "config.example.json"
        with patch.dict(os.environ, env_vars, clear=False):
            cfg = load_config(example_cfg_path, base_dir=PROJECT_ROOT, load_env=False)

        self.assertEqual(cfg.general.environment, "Production")
        self.assertEqual(len(cfg.sftp_flows), 2)

        lxt_flow = next(flow for flow in cfg.sftp_flows if flow.name == "LXT")
        mtx_flow = next(flow for flow in cfg.sftp_flows if flow.name == "MTX")

        # Valid LXT SFTP samples must match only the LXT flow pattern.
        self.assertRegex("LrfDataFile_BFS19_010826.zip", lxt_flow.file_rules.filename_pattern)
        self.assertRegex("LrfDataFile_LPL2_051023.zip", lxt_flow.file_rules.filename_pattern)
        self.assertNotRegex(
            "28301453_EXP_20251130_V0208_IRE.zip",
            lxt_flow.file_rules.filename_pattern,
        )

        # Valid MTX SFTP samples must match only the MTX flow pattern.
        self.assertRegex(
            "28301453_EXP_20251130_V0208_IRE.zip",
            mtx_flow.file_rules.filename_pattern,
        )
        self.assertRegex(
            "18321452_EXP_20251130_V0208_UNK.zip",
            mtx_flow.file_rules.filename_pattern,
        )
        self.assertNotRegex(
            "LrfDataFile_BFS19_010826.zip",
            mtx_flow.file_rules.filename_pattern,
        )

        # Network share LXT stage patterns; malformed space name must NOT match.
        share_patterns = cfg.network_share.patterns
        self.assertRegex("LrfDataFile_BFS19_010826.zip", share_patterns.inbound_zip)
        self.assertRegex("LrfDataFile_18263221_010826.xml", share_patterns.extracted_xml)
        self.assertIsNone(
            re.match(share_patterns.extracted_xml, "LrfDataFile_18263221 _251126.xml")
        )
        self.assertRegex("8263221.lxt", share_patterns.lxt_file)
        self.assertRegex("261125", share_patterns.date_folder)

    def test_local_config_loads_with_dotenv(self) -> None:
        """Verify local test config loads credentials from .env when present."""
        local_cfg_path = PROJECT_ROOT / "config" / "config.local.json"
        if not local_cfg_path.exists():
            self.skipTest("config.local.json not present")

        cfg = load_config(local_cfg_path, base_dir=PROJECT_ROOT, load_env=True)
        self.assertEqual(cfg.general.environment, "LocalTest")
        self.assertTrue(cfg.sftp_flows[0].connection.resolve_password())
        net_user, net_pass = cfg.network_share.connection.resolve_credentials()
        self.assertTrue(net_user)
        self.assertTrue(net_pass)

    def test_recipient_routing_and_deduplication(self) -> None:
        """Verify routing rules expand groups, deduplicate, and fall back to '*'."""
        env_vars = {
            "SFTP_PASSWORD": "p",
            "NETWORK_USERNAME": "u",
            "NETWORK_PASSWORD": "p",
            "SMTP_USERNAME": "u",
            "SMTP_PASSWORD": "p",
        }
        example_cfg_path = PROJECT_ROOT / "config" / "config.example.json"
        with patch.dict(os.environ, env_vars, clear=False):
            cfg = load_config(example_cfg_path, base_dir=PROJECT_ROOT, load_env=False)

        sftp_recipients = cfg.alerting.resolve_recipients("SFTP_CONNECTION_ERROR")
        self.assertEqual(
            sftp_recipients,
            ["sftp-support@example.com", "ops-team@example.com"],
        )

        fallback_recipients = cfg.alerting.resolve_recipients("UNMAPPED_ISSUE_CODE")
        self.assertEqual(fallback_recipients, ["ops-team@example.com"])

    def test_invalid_configs_raise_config_error(self) -> None:
        """Ensure malformed regexes, unknown groups, and missing secrets fail fast."""
        example_cfg_path = PROJECT_ROOT / "config" / "config.example.json"
        base_data = json.loads(example_cfg_path.read_text(encoding="utf-8"))

        env_vars = {
            "SFTP_PASSWORD": "p",
            "NETWORK_USERNAME": "u",
            "NETWORK_PASSWORD": "p",
            "SMTP_USERNAME": "u",
            "SMTP_PASSWORD": "p",
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)

            bad_regex = json.loads(json.dumps(base_data))
            bad_regex["sftp_flows"][0]["file_rules"]["filename_pattern"] = "[unclosed"
            p1 = tmp_path / "bad_regex.json"
            p1.write_text(json.dumps(bad_regex), encoding="utf-8")
            with patch.dict(os.environ, env_vars, clear=False):
                with self.assertRaises(ConfigError):
                    load_config(p1, base_dir=tmp_path, load_env=False)

            bad_route = json.loads(json.dumps(base_data))
            bad_route["alerting"]["routing_rules"]["SFTP_DISALLOWED_FILE"] = ["missing_group"]
            p2 = tmp_path / "bad_route.json"
            p2.write_text(json.dumps(bad_route), encoding="utf-8")
            with patch.dict(os.environ, env_vars, clear=False):
                with self.assertRaises(ConfigError):
                    load_config(p2, base_dir=tmp_path, load_env=False)

            p3 = tmp_path / "valid.json"
            p3.write_text(json.dumps(base_data), encoding="utf-8")
            with patch.dict(os.environ, {**env_vars, "SFTP_PASSWORD": ""}, clear=False):
                with self.assertRaises(ConfigError):
                    load_config(p3, base_dir=tmp_path, load_env=False)

    def test_models_and_logger(self) -> None:
        """Verify Issue key generation, report serialization, and file logging."""
        issue = Issue(
            stage="SFTP",
            flow="MTX",
            code="SFTP_FILE_STUCK_MTX",
            severity=Severity.HIGH,
            title="MTX stuck",
            details="Old file",
            action_required="Check mover",
            files=["28301453_EXP_20251130_V0208_IRE.zip"],
        )
        self.assertEqual(issue.key, "SFTP:SFTP_FILE_STUCK_MTX:MTX")

        report = MonitorReport(
            environment="Test",
            generated_at=datetime.now(),
            overall_status="DEGRADED",
            duration_seconds=1.2345,
            stages=[StageMetrics(stage="SFTP", flow="MTX", status="DEGRADED", file_count=1)],
            issues=[issue],
        )
        serialized = report.to_dict()
        self.assertEqual(serialized["issue_count"], 1)
        self.assertEqual(serialized["duration_seconds"], 1.234)

        with tempfile.TemporaryDirectory() as tmp_dir:
            log_dir = Path(tmp_dir) / "logs"
            logger = setup_logger(
                log_dir,
                log_level="DEBUG",
                max_retention_days=7,
                reset_handlers=True,
            )
            log_event(logger, "INFO", "UnitTest", "Phase 1 logger verification")
            for handler in list(logger.handlers):
                handler.close()
                logger.removeHandler(handler)
            expected_log = log_dir / f"monitor_{datetime.now().strftime('%Y-%m-%d')}.log"
            self.assertTrue(expected_log.exists())


if __name__ == "__main__":
    unittest.main()
