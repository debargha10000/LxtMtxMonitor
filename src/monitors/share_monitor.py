"""Network share monitor covering the 3-phase LXT batch extraction and read stages.

Beginner's guide to how the LXT network share pipeline works:
    1. **Inbound ZIPs (`root/*.zip`)**: Another job copies ``LrfDataFile_*.zip``
       from SFTP into the network share root folder.
    2. **Batch Phase 1 & 2 (`lxtxtrct.bat` -> `lxtxtrct2.bat`)**: Unzips each
       ``.zip`` into ``LrfDataFile_<id>_<YYMMDD>.xml`` in the root folder.
    3. **Batch Phase 3 (`lxtxtrct3.bat`)**: Creates a ``YYMMDD`` date folder,
       copies/renames the ``.xml`` into ``YYMMDD/<7-char>.lxt``, deletes the
       ``.zip``, and moves the ``.xml`` into ``done``.
    4. **Downstream pickup (`YYMMDD/read/*.lxt`)**: A downstream sales job
       consumes ``YYMMDD/*.lxt`` and moves processed files into ``YYMMDD/read/``.

    This monitor inspects all of those folders and detects:
    - ``SHARE_CONNECTION_ERROR``: Share is unreachable or credentials failed.
    - ``SHARE_ZIP_STUCK``: Inbound ZIPs waiting longer than ``zip_stuck_minutes``.
    - ``SHARE_XML_STUCK``: Extracted XMLs waiting longer than ``xml_stuck_minutes``.
    - ``SHARE_UNEXPECTED_FILE``: Malformed names (e.g., stray space before ``_``)
      or rogue files that block batch scripts.
    - ``SHARE_CORRUPT_FILE``: 0-byte empty files older than ``zero_byte_grace_minutes``.
    - ``SHARE_LXT_UNPROCESSED``: ``.lxt`` files stuck in ``YYMMDD/`` past
      ``lxt_unprocessed_minutes``.
    - ``SHARE_NO_ACTIVITY_ZIP``: No new LXT arrivals within inactivity/schedule rules.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from src.clients.smb_client import NetworkShareClient
from src.config import NetworkShareConfig, NetworkShareConnectionConfig
from src.logger import log_event
from src.models import FileRecord, Issue, Severity, StageMetrics
from src.monitors.schedule_checks import evaluate_absence_reasons
from src.state_store import StateStore

ShareClientFactory = Callable[[NetworkShareConnectionConfig, Path], NetworkShareClient]


def _default_share_client_factory(
    connection: NetworkShareConnectionConfig,
    base_dir: Path,
) -> NetworkShareClient:
    """Create a standard ``NetworkShareClient`` using SMB or local mode."""
    return NetworkShareClient(connection, base_dir=base_dir)


def _join_share_path(base_path: str, child: str) -> str:
    r"""Join a child name onto a UNC (``\\server\share``) or POSIX/local path."""
    sep = "\\" if base_path.startswith("\\\\") or "\\" in base_path else "/"
    trimmed_base_path = base_path.rstrip("/\\")
    return f"{trimmed_base_path}{sep}{child}"


class NetworkShareMonitor:
    """Inspects the LXT network share across root, date folders, and read archive."""

    def __init__(
        self,
        config: NetworkShareConfig,
        state_store: StateStore,
        logger: logging.Logger | None = None,
        base_dir: Path | None = None,
        client_factory: ShareClientFactory | None = None,
    ) -> None:
        """Initialize the network share monitor with config, state, and client factory.

        Args:
            config: Validated network share configuration.
            state_store: Persistent state tracker for activity timestamps.
            logger: Optional application logger.
            base_dir: Project root used to resolve relative paths in ``local`` mode.
            client_factory: Optional factory used by tests to inject a mock client.
        """
        self.config = config
        self.state_store = state_store
        self.logger = logger
        self.base_dir = base_dir or Path.cwd()
        self.client_factory = client_factory or _default_share_client_factory

    def inspect(self, now: datetime | None = None) -> tuple[list[Issue], list[StageMetrics]]:
        """Inspect network share stages and return detected issues and stage metrics."""
        check_time = now or datetime.now()
        if not self.config.enabled:
            return [], [
                StageMetrics(
                    stage=self.config.name,
                    flow="LXT",
                    status="DISABLED",
                    notes=["Network share monitoring disabled in configuration."],
                )
            ]

        share_root = self.config.connection.share_path
        log_event(
            self.logger,
            "INFO",
            "ShareMonitor",
            f"Inspecting network share '{self.config.name}' at {share_root}",
        )

        try:
            with self.client_factory(self.config.connection, self.base_dir) as client:
                if not client.exists(share_root):
                    return self._connection_failure(
                        f"Configured share path '{share_root}' does not exist or is "
                        "unreachable."
                    )
                root_entries = client.list_entries(share_root)
                return self._evaluate_share(client, share_root, root_entries, check_time)
        except Exception as exc:  # noqa: BLE001 - convert SMB outage into alert
            log_event(
                self.logger,
                "ERROR",
                "ShareMonitor",
                f"Network share inspection failed for '{share_root}': {exc}",
            )
            return self._connection_failure(str(exc))

    def _connection_failure(self, detail: str) -> tuple[list[Issue], list[StageMetrics]]:
        """Build a ``SHARE_CONNECTION_ERROR`` issue and ``ERROR`` stage metrics."""
        issue = Issue(
            stage=self.config.name,
            flow="LXT",
            code="SHARE_CONNECTION_ERROR",
            severity=Severity.CRITICAL,
            title=f"Network Share Unreachable ({self.config.name})",
            details=detail,
            action_required=(
                f"Verify network connectivity to '{self.config.connection.share_path}' "
                "and SMB share credentials/permissions."
            ),
            files=[self.config.connection.share_path],
        )
        metric = StageMetrics(
            stage=f"{self.config.name}: Root",
            flow="LXT",
            status="ERROR",
            notes=[f"Connection error: {detail}"],
        )
        return [issue], [metric]

    def _evaluate_share(
        self,
        client: NetworkShareClient,
        share_root: str,
        root_entries: list[FileRecord],
        now: datetime,
    ) -> tuple[list[Issue], list[StageMetrics]]:
        """Inspect root files, date-wise folders, and recent archive subfolders."""
        patterns = self.config.patterns
        thresholds = self.config.thresholds

        zip_re = re.compile(patterns.inbound_zip, re.IGNORECASE)
        xml_re = re.compile(patterns.extracted_xml, re.IGNORECASE)
        date_dir_re = re.compile(patterns.date_folder)
        lxt_re = re.compile(patterns.lxt_file, re.IGNORECASE)
        ignored_files = {name.lower() for name in patterns.ignored_root_files}
        ignored_exts = {ext.lower() for ext in patterns.ignored_root_extensions}

        stuck_zips: list[str] = []
        stuck_xmls: list[str] = []
        unexpected_files: list[str] = []
        corrupt_files: list[str] = []
        unprocessed_lxts: list[str] = []

        inbound_zips: list[FileRecord] = []
        root_file_count = 0
        root_oldest_age: float | None = None
        observed_activity_times: list[datetime] = []

        # ------------------------------------------------------------------
        # Step 1: Scan the network share root (inbound ZIPs, extracted XMLs,
        # and skip benign items such as `done`, `thumbs.db`, and `.bat` files).
        # ------------------------------------------------------------------
        for entry in root_entries:
            if entry.is_dir:
                continue
            if entry.name.lower() in ignored_files or entry.extension.lower() in ignored_exts:
                continue

            root_file_count += 1
            age_minutes = max(0.0, (now - entry.modified_time).total_seconds() / 60.0)
            if root_oldest_age is None or age_minutes > root_oldest_age:
                root_oldest_age = age_minutes

            # Flag 0-byte files only after grace minutes AND if not actively being written.
            if entry.size == 0 and age_minutes > thresholds.zero_byte_grace_minutes:
                if not client.is_file_locked(entry.path):
                    corrupt_files.append(f"{entry.name} (0 bytes, Age: {int(age_minutes)}m)")
                continue

            if zip_re.match(entry.name):
                inbound_zips.append(entry)
                observed_activity_times.append(entry.modified_time)
                if age_minutes > thresholds.zip_stuck_minutes and not client.is_file_locked(
                    entry.path
                ):
                    stuck_zips.append(f"{entry.name} (Age: {int(age_minutes)}m)")
            elif xml_re.match(entry.name):
                observed_activity_times.append(entry.modified_time)
                if age_minutes > thresholds.xml_stuck_minutes and not client.is_file_locked(
                    entry.path
                ):
                    stuck_xmls.append(f"{entry.name} (Age: {int(age_minutes)}m)")
            else:
                # Catches malformed filenames (e.g., stray spaces) or unexpected drops.
                if not client.is_file_locked(entry.path):
                    unexpected_files.append(
                        f"{entry.name} (Age: {int(age_minutes)}m, "
                        f"Size: {round(entry.size / 1024.0, 2)} KB)"
                    )

        # ------------------------------------------------------------------
        # Step 2: Scan date-wise subdirectories (YYMMDD/*.lxt) and check the
        # archive ('read') folder in the newest 2 date directories.
        # ------------------------------------------------------------------
        date_dirs = sorted(
            [
                entry
                for entry in root_entries
                if entry.is_dir and date_dir_re.match(entry.name)
            ],
            key=lambda item: item.name,
            reverse=True,
        )

        date_lxt_count = 0
        date_oldest_age: float | None = None
        read_lxt_count = 0

        for idx, folder in enumerate(date_dirs):
            sub_entries = client.list_entries(folder.path)
            for sub_entry in sub_entries:
                if sub_entry.is_dir:
                    continue
                if sub_entry.name.lower() in ignored_files:
                    continue

                f_age = max(0.0, (now - sub_entry.modified_time).total_seconds() / 60.0)
                if sub_entry.size == 0 and f_age > thresholds.zero_byte_grace_minutes:
                    if not client.is_file_locked(sub_entry.path):
                        corrupt_files.append(
                            f"{folder.name}/{sub_entry.name} (0 bytes, Age: {int(f_age)}m)"
                        )
                    continue

                if lxt_re.match(sub_entry.name):
                    date_lxt_count += 1
                    observed_activity_times.append(sub_entry.modified_time)
                    if date_oldest_age is None or f_age > date_oldest_age:
                        date_oldest_age = f_age
                    if (
                        f_age > thresholds.lxt_unprocessed_minutes
                        and not client.is_file_locked(sub_entry.path)
                    ):
                        unprocessed_lxts.append(
                            f"{folder.name}/{sub_entry.name} (Age: {int(f_age)}m)"
                        )
                else:
                    if not client.is_file_locked(sub_entry.path):
                        unexpected_files.append(
                            f"{folder.name}/{sub_entry.name} (Age: {int(f_age)}m)"
                        )

            # Inspect the archive ('read') folder in the newest 2 date directories to capture
            # activity even when healthy processing finishes between polling intervals.
            if idx < 2:
                archive_path = _join_share_path(folder.path, patterns.archive_subfolder)
                if client.exists(archive_path):
                    archive_entries = client.list_entries(archive_path)
                    for arch in archive_entries:
                        if not arch.is_dir and lxt_re.match(arch.name):
                            read_lxt_count += 1
                            observed_activity_times.append(arch.modified_time)

        # ------------------------------------------------------------------
        # Step 3: Update persistent arrival activity and check prolonged absence.
        # ------------------------------------------------------------------
        activity_key = "share:zip"
        zip_sigs = sorted(
            f"{rec.name}|{int(rec.modified_time.timestamp())}|{rec.size}"
            for rec in inbound_zips
        )
        latest_zip_mtime = (
            max(rec.modified_time for rec in inbound_zips) if inbound_zips else None
        )
        self.state_store.record_activity(
            activity_key,
            now=now,
            observed_signatures=zip_sigs,
            latest_file_mtime=latest_zip_mtime,
        )
        for ts in observed_activity_times:
            self.state_store.bump_activity_timestamp(activity_key, ts, now)

        last_activity, first_seen = self.state_store.get_activity_timestamps(activity_key, now)
        absence_reasons = evaluate_absence_reasons(
            now=now,
            last_activity_at=last_activity,
            first_monitored_at=first_seen,
            inactivity_minutes=thresholds.zip_inactivity_minutes,
            active_days=thresholds.inactivity_active_days,
            active_hours=thresholds.inactivity_active_hours,
            expected_schedule=thresholds.expected_schedule,
        )

        # ------------------------------------------------------------------
        # Step 4: Build structured Issue objects and StageMetrics summaries.
        # ------------------------------------------------------------------
        issues: list[Issue] = []
        if stuck_zips:
            issues.append(
                Issue(
                    stage=self.config.name,
                    flow="LXT",
                    code="SHARE_ZIP_STUCK",
                    severity=Severity.HIGH,
                    title="Inbound ZIP Files Not Extracted on Network Share",
                    details=(
                        f"Found {len(stuck_zips)} ZIP file(s) waiting longer than "
                        f"{thresholds.zip_stuck_minutes} minutes for batch extraction."
                    ),
                    action_required=(
                        "Check scheduled batch extraction scripts (phase 1/2) and unzip "
                        "tool availability on the share host."
                    ),
                    files=stuck_zips,
                )
            )

        if stuck_xmls:
            issues.append(
                Issue(
                    stage=self.config.name,
                    flow="LXT",
                    code="SHARE_XML_STUCK",
                    severity=Severity.HIGH,
                    title="Extracted XML Files Not Converted/Archived (.lxt)",
                    details=(
                        f"Found {len(stuck_xmls)} extracted XML file(s) stuck longer than "
                        f"{thresholds.xml_stuck_minutes} minutes before conversion to date "
                        "folders and archival to 'done'."
                    ),
                    action_required=(
                        "Check phase 3 conversion script, date folder permissions, and "
                        "whether 'done' is locked."
                    ),
                    files=stuck_xmls,
                )
            )

        if unexpected_files:
            issues.append(
                Issue(
                    stage=self.config.name,
                    flow="LXT",
                    code="SHARE_UNEXPECTED_FILE",
                    severity=Severity.HIGH,
                    title="Unexpected or Malformed Files on Network Share",
                    details=(
                        f"Found {len(unexpected_files)} file(s) not matching configured LXT "
                        "naming patterns (e.g., stray spaces or invalid filenames)."
                    ),
                    action_required=(
                        "Inspect and correct or quarantine malformed files so batch "
                        "processing is not blocked."
                    ),
                    files=unexpected_files,
                )
            )

        if unprocessed_lxts:
            issues.append(
                Issue(
                    stage=self.config.name,
                    flow="LXT",
                    code="SHARE_LXT_UNPROCESSED",
                    severity=Severity.MEDIUM,
                    title=(
                        f"LXT Files Not Picked Up to '{patterns.archive_subfolder}' Folder"
                    ),
                    details=(
                        f"Found {len(unprocessed_lxts)} .lxt file(s) remaining in date "
                        f"folders longer than {thresholds.lxt_unprocessed_minutes} minutes."
                    ),
                    action_required=(
                        "Verify downstream LXT consumer process and check whether the "
                        "sales week is closed."
                    ),
                    files=unprocessed_lxts,
                )
            )

        if corrupt_files:
            issues.append(
                Issue(
                    stage=self.config.name,
                    flow="LXT",
                    code="SHARE_CORRUPT_FILE",
                    severity=Severity.HIGH,
                    title="Zero-Byte / Corrupt Files Detected on Network Share",
                    details=(
                        f"Found {len(corrupt_files)} empty (0-byte) file(s) older than "
                        f"{thresholds.zero_byte_grace_minutes} minutes."
                    ),
                    action_required=(
                        "Inspect and remove corrupt 0-byte files and verify transfer/disk "
                        "health."
                    ),
                    files=corrupt_files,
                )
            )

        if absence_reasons:
            issues.append(
                Issue(
                    stage=self.config.name,
                    flow="LXT",
                    code="SHARE_NO_ACTIVITY_ZIP",
                    severity=Severity.WARNING,
                    title="No LXT ZIP Files Arriving on Network Share",
                    details=" ".join(absence_reasons),
                    action_required=(
                        "Check SFTP export and the upstream mover copying ZIP files onto "
                        "the network share."
                    ),
                )
            )

        root_degraded = bool(
            stuck_zips or stuck_xmls or unexpected_files or corrupt_files or absence_reasons
        )
        date_degraded = bool(unprocessed_lxts)

        metrics = [
            StageMetrics(
                stage=f"{self.config.name}: Root (ZIP/XML)",
                flow="LXT",
                status="DEGRADED" if root_degraded else "HEALTHY",
                file_count=root_file_count,
                oldest_file_age_minutes=root_oldest_age,
                last_activity_at=last_activity,
                notes=[
                    f"stuck_zips={len(stuck_zips)}",
                    f"stuck_xmls={len(stuck_xmls)}",
                    f"unexpected={len(unexpected_files)}",
                ],
            ),
            StageMetrics(
                stage=f"{self.config.name}: Date Folders (.lxt)",
                flow="LXT",
                status="DEGRADED" if date_degraded else "HEALTHY",
                file_count=date_lxt_count,
                oldest_file_age_minutes=date_oldest_age,
                last_activity_at=last_activity,
                notes=[
                    f"date_folders={len(date_dirs)}",
                    f"unprocessed={len(unprocessed_lxts)}",
                ],
            ),
            StageMetrics(
                stage=f"{self.config.name}: Archive ({patterns.archive_subfolder})",
                flow="LXT",
                status="HEALTHY",
                file_count=read_lxt_count,
                last_activity_at=last_activity,
                notes=[f"recent_folders_checked={min(2, len(date_dirs))}"],
            ),
        ]
        return issues, metrics
