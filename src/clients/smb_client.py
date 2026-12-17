r"""SMB and local-filesystem abstraction for inspecting network share directories.

Beginner's guide:
    This client supports two connection modes configured in JSON under
    ``network_share.connection.mode``:

    - ``"smb"``: Connects directly to a Windows UNC share
      (e.g., ``\\fileserver\shared\IN\LXT``) using ``smbprotocol``
      (``smbclient``) and the credentials in ``.env``. Works even if the share
      is not mapped to a drive letter.
    - ``"local"``: Reads a normal local folder on disk (useful for automated
      tests and offline simulations without an SMB server).

    Both modes return the exact same :class:`~src.models.FileRecord` objects so
    :class:`~src.monitors.share_monitor.NetworkShareMonitor` works identically.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import TracebackType

import smbclient
import smbclient.path
from smbprotocol.exceptions import AccessDenied, SharingViolation

from src.config import NetworkShareConnectionConfig
from src.models import FileRecord


class NetworkShareClientError(RuntimeError):
    """Raised when SMB authentication, share access, or directory listing fails."""


class NetworkShareClient:
    """Unified directory reader supporting SMB shares (``smbprotocol``) and local paths."""

    def __init__(
        self,
        config: NetworkShareConnectionConfig,
        base_dir: Path | None = None,
    ) -> None:
        """Initialize the network share client.

        Args:
            config: Validated network share connection configuration.
            base_dir: Project root used to resolve relative paths in ``"local"`` mode.
        """
        self.config = config
        self.base_dir = base_dir or Path.cwd()
        self._connected = False

    def __enter__(self) -> NetworkShareClient:
        """Register the SMB session when entering a ``with`` block."""
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Reset connection state when exiting the ``with`` block."""
        self.close()

    def _resolve_local_path(self, raw_path: str) -> Path:
        """Resolve a local filesystem path relative to ``base_dir`` when not absolute."""
        path = Path(raw_path)
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    def connect(self) -> None:
        """Register an authenticated SMB session when running in ``smb`` mode.

        Raises:
            NetworkShareClientError: If SMB credentials are missing or session
                registration fails.
        """
        if self._connected:
            return

        if self.config.mode == "local":
            self._connected = True
            return

        username, password = self.config.resolve_credentials()
        if not username or not password:
            raise NetworkShareClientError(
                "Network share credentials are missing from environment variables "
                f"'{self.config.username_env_var}' / '{self.config.password_env_var}'."
            )

        try:
            smbclient.register_session(
                self.config.host,
                username=username,
                password=password,
                connection_timeout=self.config.timeout_seconds,
            )
            self._connected = True
        except Exception as exc:
            raise NetworkShareClientError(
                f"Failed to register SMB session with '{self.config.host}': {exc}"
            ) from exc

    def close(self) -> None:
        """Mark the client closed (``smbclient`` manages pooled session cleanup)."""
        self._connected = False

    def exists(self, target_path: str) -> bool:
        """Return ``True`` if the file or directory exists on the share or local disk."""
        if not self._connected:
            self.connect()

        if self.config.mode == "local":
            return self._resolve_local_path(target_path).exists()

        try:
            return bool(smbclient.path.exists(target_path))
        except Exception as exc:
            raise NetworkShareClientError(
                f"Failed to check path '{target_path}': {exc}"
            ) from exc

    def list_entries(self, directory: str) -> list[FileRecord]:
        """List files and subdirectories inside the given share or local directory."""
        if not self._connected:
            self.connect()

        if self.config.mode == "local":
            return self._list_local_entries(self._resolve_local_path(directory))

        return self._list_smb_entries(directory)

    def _list_local_entries(self, directory: Path) -> list[FileRecord]:
        """Read directory entries from a local filesystem path (for offline tests)."""
        if not directory.exists():
            raise NetworkShareClientError(f"Directory does not exist: {directory}")

        records: list[FileRecord] = []
        try:
            for entry in directory.iterdir():
                try:
                    stat_res = entry.stat()
                except OSError:
                    # File may have been moved/deleted concurrently by batch processing.
                    continue
                is_dir = entry.is_dir()
                records.append(
                    FileRecord(
                        name=entry.name,
                        path=str(entry),
                        size=0 if is_dir else int(stat_res.st_size),
                        modified_time=datetime.fromtimestamp(stat_res.st_mtime),
                        extension="" if is_dir else entry.suffix.lower(),
                        is_dir=is_dir,
                    )
                )
        except OSError as exc:
            raise NetworkShareClientError(
                f"Failed to scan directory '{directory}': {exc}"
            ) from exc
        return records

    def _list_smb_entries(self, directory: str) -> list[FileRecord]:
        """Read directory entries over SMB using ``smbclient.scandir``."""
        records: list[FileRecord] = []
        try:
            for entry in smbclient.scandir(directory):
                try:
                    is_dir = bool(entry.is_dir())
                    stat_res = entry.stat()
                except OSError:
                    # Batch scripts may move or erase files mid-scan; skip vanished items.
                    continue
                records.append(
                    FileRecord(
                        name=entry.name,
                        path=entry.path,
                        size=0 if is_dir else int(stat_res.st_size),
                        modified_time=datetime.fromtimestamp(stat_res.st_mtime),
                        extension="" if is_dir else Path(entry.name).suffix.lower(),
                        is_dir=is_dir,
                    )
                )
        except Exception as exc:
            raise NetworkShareClientError(
                f"Failed to scan SMB directory '{directory}': {exc}"
            ) from exc
        return records

    def is_file_locked(self, file_path: str) -> bool:
        """Check whether another process holds an active lock on ``file_path``.

        Why check locks?
            If another program is still copying a large ZIP/XML file right now,
            we do not want to falsely flag it as "0-byte corrupt" or "stuck".

        How it avoids false negatives on read-only shares:
            - In ``smb`` mode, we open with ``mode="rb"`` and ``share_access=None``.
              ``share_access=None`` asks the SMB server for an exclusive handle
              (failing with ``SharingViolation`` if any writer/reader has it open)
              **without** requiring write permission on the share. ``AccessDenied``
              is treated as unlocked (``False``) so read-only service accounts do
              not silently suppress stuck-file alerts.
            - In ``local`` mode, we check ``r+b`` and distinguish Windows sharing
              violations (``winerror == 32``) from read-only permission errors.

        Args:
            file_path: Full path to the file on the share or local disk.

        Returns:
            ``True`` if another process appears to hold a lock (or the file
            vanished mid-check), else ``False``.
        """
        if not self._connected:
            self.connect()

        if self.config.mode == "local":
            local_path = self._resolve_local_path(file_path)
            if not local_path.exists():
                return False
            try:
                with open(local_path, "r+b"):
                    return False
            except PermissionError as exc:
                # Windows ERROR_SHARING_VIOLATION (32) means another process holds the file.
                if getattr(exc, "winerror", None) == 32:
                    return True
                # Otherwise it may simply be a read-only file; test read access cleanly.
                try:
                    with open(local_path, "rb"):
                        return False
                except OSError:
                    return True
            except OSError:
                return True

        try:
            # Default share_access=None requests exclusive access using read-only mode.
            with smbclient.open_file(file_path, mode="rb", share_access=None):
                return False
        except SharingViolation:
            return True
        except FileNotFoundError:
            # Vanished mid-scan because the batch mover already processed it.
            return True
        except AccessDenied:
            # Lack of read ACL does not mean another process is writing the file.
            return False
        except OSError as exc:
            if getattr(exc, "winerror", None) == 32:
                return True
            return False
        except Exception:
            return False

    def test_connection(self) -> int:
        """Verify share accessibility and return entry count in the configured root."""
        if not self.exists(self.config.share_path):
            raise NetworkShareClientError(
                f"Configured share path is unreachable: {self.config.share_path}"
            )
        return len(self.list_entries(self.config.share_path))
