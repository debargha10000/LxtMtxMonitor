"""Paramiko-based SFTP transport client with configurable host-key and auth modes.

Beginner's guide:
    This module wraps the third-party ``paramiko`` library so the rest of the
    application does not need to know SSH/SFTP protocol details. It is used as
    a **context manager** (``with SFTPClient(...) as client:``), which guarantees
    the network socket is always closed even if an error happens halfway through.
"""

from __future__ import annotations

import posixpath
import stat
from datetime import datetime
from pathlib import Path
from types import TracebackType

import paramiko

from src.config import SFTPConnectionConfig
from src.models import FileRecord


class SFTPClientError(RuntimeError):
    """Raised when SFTP connection, authentication, or directory listing fails."""


class SFTPClient:
    """Context-managed SFTP wrapper around Paramiko ``SSHClient`` and ``SFTPClient``."""

    def __init__(
        self,
        config: SFTPConnectionConfig,
        base_dir: Path | None = None,
    ) -> None:
        """Initialize the SFTP client with connection settings and base path.

        Args:
            config: Validated SFTP connection settings from JSON config.
            base_dir: Project root folder used to resolve relative key/known_hosts paths.
        """
        self.config = config
        self.base_dir = base_dir or Path.cwd()
        self._ssh: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None

    def __enter__(self) -> SFTPClient:
        """Open the SFTP session upon entering a ``with`` block."""
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Always release SFTP and SSH sockets when exiting the ``with`` block."""
        self.close()

    def _resolve_local_path(self, raw_path: str) -> Path:
        """Resolve relative key or ``known_hosts`` paths against ``base_dir``."""
        path = Path(raw_path)
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    @staticmethod
    def _load_private_key(key_path: Path) -> paramiko.PKey:
        """Try supported Paramiko key formats uniformly to load a private key.

        Args:
            key_path: Path to an OpenSSH/PEM private key file.

        Returns:
            Loaded Paramiko key object.

        Raises:
            SFTPClientError: If none of the supported key types (RSA, Ed25519,
                ECDSA) can parse the key file.
        """
        key_classes = (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey)
        last_error: Exception | None = None
        for key_cls in key_classes:
            try:
                return key_cls.from_private_key_file(str(key_path))
            except Exception as exc:  # noqa: BLE001 - try next supported key type
                last_error = exc
        raise SFTPClientError(f"Unable to load private SSH key '{key_path}': {last_error}")

    def connect(self) -> None:
        """Establish an authenticated SSH transport and open an SFTP subsystem.

        Raises:
            SFTPClientError: If host-key verification fails, credentials/key are
                missing, or the server cannot be reached.
        """
        if self._sftp is not None:
            return

        ssh = paramiko.SSHClient()
        try:
            # Host-key verification protects against connecting to an unknown server.
            if self.config.host_key_policy == "strict":
                ssh.load_system_host_keys()
                if self.config.known_hosts_path:
                    kh_path = self._resolve_local_path(self.config.known_hosts_path)
                    if not kh_path.exists():
                        raise SFTPClientError(f"Known hosts file not found: {kh_path}")
                    ssh.load_host_keys(str(kh_path))
                ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
            else:
                # AutoAddPolicy trusts new host keys automatically (for local tests only).
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())

            connect_kwargs: dict[str, object] = {
                "hostname": self.config.host,
                "port": self.config.port,
                "username": self.config.username,
                "timeout": self.config.timeout_seconds,
                "banner_timeout": self.config.timeout_seconds,
                "auth_timeout": self.config.timeout_seconds,
            }

            if self.config.auth_type == "key":
                key_path = self._resolve_local_path(self.config.ssh_key_path)
                if not key_path.exists():
                    raise SFTPClientError(f"SSH private key not found: {key_path}")
                connect_kwargs["pkey"] = self._load_private_key(key_path)
            else:
                password = self.config.resolve_password()
                if not password:
                    raise SFTPClientError(
                        "SFTP password environment variable "
                        f"'{self.config.password_env_var}' is empty."
                    )
                connect_kwargs["password"] = password

            ssh.connect(**connect_kwargs)  # type: ignore[arg-type]
            self._ssh = ssh
            self._sftp = ssh.open_sftp()
        except SFTPClientError:
            ssh.close()
            raise
        except Exception as exc:
            ssh.close()
            raise SFTPClientError(
                f"Failed to connect to SFTP {self.config.host}:{self.config.port}: {exc}"
            ) from exc

    def close(self) -> None:
        """Close the active SFTP channel and underlying SSH transport."""
        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception:  # noqa: BLE001
                pass
            self._sftp = None

        if self._ssh is not None:
            try:
                self._ssh.close()
            except Exception:  # noqa: BLE001
                pass
            self._ssh = None

    def list_entries(self, remote_directory: str) -> list[FileRecord]:
        """List files and subdirectories inside a remote SFTP directory.

        Args:
            remote_directory: POSIX path on the SFTP server (e.g., ``"/exports/out"``).

        Returns:
            List of normalized :class:`~src.models.FileRecord` entries, excluding
            ``.`` and ``..``.

        Raises:
            SFTPClientError: If listing the remote folder fails.
        """
        if self._sftp is None:
            self.connect()
        assert self._sftp is not None

        try:
            attrs = self._sftp.listdir_attr(remote_directory)
        except Exception as exc:
            raise SFTPClientError(
                f"Unable to list SFTP directory '{remote_directory}': {exc}"
            ) from exc

        records: list[FileRecord] = []
        for attr in attrs:
            name = attr.filename
            if name in {".", ".."}:
                continue

            is_dir = bool(attr.st_mode is not None and stat.S_ISDIR(attr.st_mode))
            mtime = (
                datetime.fromtimestamp(attr.st_mtime)
                if attr.st_mtime is not None
                else datetime.now()
            )
            records.append(
                FileRecord(
                    name=name,
                    path=posixpath.join(remote_directory, name),
                    size=int(attr.st_size or 0),
                    modified_time=mtime,
                    extension="" if is_dir else Path(name).suffix.lower(),
                    is_dir=is_dir,
                )
            )
        return records

    def test_connection(self, remote_directory: str) -> int:
        """Verify SFTP login and directory readability; return entry count."""
        entries = self.list_entries(remote_directory)
        return len(entries)
