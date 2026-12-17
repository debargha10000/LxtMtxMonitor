"""Unit tests for SFTP, SMB/local network share, and SMTP transport clients."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from smbprotocol.exceptions import AccessDenied, SharingViolation

from src.clients import (
    EmailClient,
    EmailClientError,
    NetworkShareClient,
    NetworkShareClientError,
    SFTPClient,
    SFTPClientError,
)
from src.config import NetworkShareConnectionConfig, SFTPConnectionConfig, SmtpConfig


class TestSFTPClient(unittest.TestCase):
    """Verify Paramiko SFTPClient wrapper behavior with mocked SSH sessions."""

    def _make_conn(self, policy: str = "auto_add") -> SFTPConnectionConfig:
        """Build a synthetic SFTPConnectionConfig for unit testing."""
        return SFTPConnectionConfig(
            host="sftp.example.com",
            port=22,
            username="tester",
            auth_type="password",
            password_env_var="TEST_SFTP_PWD",
            ssh_key_path="",
            host_key_policy=policy,
            known_hosts_path="",
            timeout_seconds=10,
        )

    def test_list_entries_filters_dots_and_maps_types(self) -> None:
        """Ensure '.' and '..' are skipped and files/dirs are normalized properly."""
        file_attr = SimpleNamespace(
            filename="LrfDataFile_BFS19_010826.zip",
            st_mode=stat.S_IFREG | 0o644,
            st_size=2048,
            st_mtime=1700000000,
        )
        dir_attr = SimpleNamespace(
            filename="archive",
            st_mode=stat.S_IFDIR | 0o755,
            st_size=0,
            st_mtime=1700000000,
        )
        dot_attr = SimpleNamespace(
            filename=".",
            st_mode=stat.S_IFDIR | 0o755,
            st_size=0,
            st_mtime=1700000000,
        )

        mock_sftp = MagicMock()
        mock_sftp.listdir_attr.return_value = [dot_attr, file_attr, dir_attr]
        mock_ssh = MagicMock()
        mock_ssh.open_sftp.return_value = mock_sftp

        with (
            patch.dict(os.environ, {"TEST_SFTP_PWD": "secret"}, clear=False),
            patch("src.clients.sftp_client.paramiko.SSHClient", return_value=mock_ssh),
        ):
            with SFTPClient(self._make_conn()) as client:
                records = client.list_entries("/exports/out")

        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].name, "LrfDataFile_BFS19_010826.zip")
        self.assertEqual(records[0].extension, ".zip")
        self.assertFalse(records[0].is_dir)
        self.assertTrue(records[1].is_dir)
        self.assertEqual(records[1].extension, "")
        mock_sftp.close.assert_called_once()
        mock_ssh.close.assert_called_once()

    def test_missing_password_raises_client_error(self) -> None:
        """Fail clearly when password env var is empty."""
        with patch.dict(os.environ, {"TEST_SFTP_PWD": ""}, clear=False):
            client = SFTPClient(self._make_conn())
            with self.assertRaises(SFTPClientError):
                client.connect()


class TestNetworkShareClient(unittest.TestCase):
    """Verify local mode and SMB mode behaviors of NetworkShareClient."""

    def test_local_mode_lists_entries_and_checks_locks(self) -> None:
        """Verify local directory listing and existence checks on a temp directory."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            sample_file = root / "LrfDataFile_BFS19_010826.zip"
            sample_file.write_bytes(b"zipdata")
            (root / "261125").mkdir()

            conn = NetworkShareConnectionConfig(
                mode="local",
                host="",
                share_path=str(root),
                username_env_var="",
                password_env_var="",
                timeout_seconds=10,
            )
            with NetworkShareClient(conn) as client:
                self.assertTrue(client.exists(str(root)))
                self.assertEqual(client.test_connection(), 2)
                entries = client.list_entries(str(root))
                names = {entry.name for entry in entries}
                self.assertEqual(names, {"LrfDataFile_BFS19_010826.zip", "261125"})
                self.assertFalse(client.is_file_locked(str(sample_file)))

                # Read-only files must NOT be reported as locked in local mode.
                ro_file = root / "readonly.zip"
                ro_file.write_bytes(b"zipdata")
                os.chmod(ro_file, stat.S_IREAD)
                try:
                    self.assertFalse(client.is_file_locked(str(ro_file)))
                finally:
                    os.chmod(ro_file, stat.S_IWRITE | stat.S_IREAD)

    def test_smb_is_file_locked_distinguishes_sharing_violation_from_access_denied(
        self,
    ) -> None:
        """Return True on SMB SharingViolation and False on read-only AccessDenied."""
        conn = NetworkShareConnectionConfig(
            mode="smb",
            host="fileserver.example.com",
            share_path="\\\\fileserver.example.com\\share",
            username_env_var="TEST_NET_USER",
            password_env_var="TEST_NET_PASS",
            timeout_seconds=10,
        )
        with patch.dict(os.environ, {"TEST_NET_USER": "u", "TEST_NET_PASS": "p"}):
            with patch("src.clients.smb_client.smbclient.register_session"):
                client = NetworkShareClient(conn)
                with patch(
                    "src.clients.smb_client.smbclient.open_file",
                    side_effect=SharingViolation(),
                ):
                    self.assertTrue(client.is_file_locked("\\\\fileserver\\share\\a.zip"))
                with patch(
                    "src.clients.smb_client.smbclient.open_file",
                    side_effect=AccessDenied(),
                ):
                    self.assertFalse(client.is_file_locked("\\\\fileserver\\share\\a.zip"))

    def test_smb_mode_missing_credentials_raises_error(self) -> None:
        """Fail clearly when SMB credentials are not set in environment."""
        conn = NetworkShareConnectionConfig(
            mode="smb",
            host="fileserver.example.com",
            share_path="\\\\fileserver.example.com\\share",
            username_env_var="TEST_NET_USER",
            password_env_var="TEST_NET_PASS",
            timeout_seconds=10,
        )
        with patch.dict(os.environ, {"TEST_NET_USER": "", "TEST_NET_PASS": ""}, clear=False):
            client = NetworkShareClient(conn)
            with self.assertRaises(NetworkShareClientError):
                client.connect()


class TestEmailClient(unittest.TestCase):
    """Verify SMTP sending, dry-run mailbox drop, and error handling."""

    def _make_smtp(self) -> SmtpConfig:
        """Build a synthetic SmtpConfig for unit testing."""
        return SmtpConfig(
            host="smtp.example.com",
            port=587,
            security="starttls",
            auth_mode="login",
            username_env_var="TEST_SMTP_USER",
            password_env_var="TEST_SMTP_PASS",
            from_address="monitor@example.com",
            from_address_env_var="",
            envelope_from=None,
            timeout_seconds=15,
        )

    def test_dry_run_writes_html_file(self) -> None:
        """Verify dry_run_mailbox_dir writes rendered HTML without touching SMTP."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            drop_dir = Path(tmp_dir) / "mailbox"
            client = EmailClient(self._make_smtp(), dry_run_mailbox_dir=drop_dir)
            saved = client.send_email(
                recipients=["ops@example.com"],
                subject="Test Alert",
                html_body="<h1>Alert</h1>",
            )
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertTrue(saved.exists())
            content = saved.read_text(encoding="utf-8")
            self.assertIn("ops@example.com", content)
            self.assertIn("<h1>Alert</h1>", content)

    def test_smtp_send_and_test_connection(self) -> None:
        """Verify STARTTLS flow, login, NOOP health check, and send_message."""
        mock_server = MagicMock()
        mock_server.noop.return_value = (250, b"OK")

        with (
            patch.dict(
                os.environ,
                {"TEST_SMTP_USER": "user@example.com", "TEST_SMTP_PASS": "secret"},
                clear=False,
            ),
            patch("src.clients.email_client.smtplib.SMTP", return_value=mock_server),
        ):
            client = EmailClient(self._make_smtp())
            client.test_connection()
            client.send_email(
                recipients=["ops@example.com"],
                subject="Health Alert",
                html_body="<p>Issue</p>",
            )

        self.assertEqual(mock_server.starttls.call_count, 2)
        self.assertEqual(mock_server.login.call_count, 2)
        mock_server.noop.assert_called_once()
        mock_server.send_message.assert_called_once()

    def test_empty_recipients_raises_error(self) -> None:
        """Reject live SMTP sends with an empty recipient list."""
        client = EmailClient(self._make_smtp())
        with self.assertRaises(EmailClientError):
            client.send_email(recipients=[], subject="No Target", html_body="<p>x</p>")


if __name__ == "__main__":
    unittest.main()
