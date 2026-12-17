"""SFTP monitor supporting multiple configurable flows (e.g., LXT and MTX).

Beginner's guide:
    Upstream systems drop ``.zip`` exports onto an SFTP server, and downstream
    applications pick them up. If something goes wrong on SFTP, this monitor
    catches four problems:

    1. **Connection failure (``SFTP_CONNECTION_ERROR``)**: Cannot log in or list folder.
    2. **Disallowed / unexpected files (``SFTP_DISALLOWED_FILE``)**: A non-``.zip``
       file or a malformed filename appeared (which can stall upstream/downstream jobs).
    3. **Stuck files (``SFTP_FILE_STUCK_<FLOW>``)**: A valid file has been sitting
       on SFTP longer than ``stuck_minutes`` because the downstream mover stopped.
    4. **No new files (``SFTP_NO_ACTIVITY_<FLOW>``)**: Upstream stopped generating
       files according to ``inactivity_minutes`` or ``expected_schedule``.

    Design note:
        If ``LXT`` and ``MTX`` share the exact same SFTP server and folder, the
        monitor opens **one** SFTP connection, lists the folder once, and routes
        each file to the matching flow by its filename regex.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from src.clients.sftp_client import SFTPClient
from src.config import SFTPConnectionConfig, SFTPFlowConfig
from src.logger import log_event
from src.models import FileRecord, Issue, Severity, StageMetrics
from src.monitors.schedule_checks import evaluate_absence_reasons
from src.state_store import StateStore

SFTPClientFactory = Callable[[SFTPConnectionConfig, Path], SFTPClient]


def _default_sftp_client_factory(
    connection: SFTPConnectionConfig,
    base_dir: Path,
) -> SFTPClient:
    """Create a standard Paramiko ``SFTPClient`` for production or test polling."""
    return SFTPClient(connection, base_dir=base_dir)


class SFTPMonitor:
    """Inspects configured SFTP flows for rogue files, stalls, and inactivity."""

    STAGE_NAME = "SFTP"

    def __init__(
        self,
        flows: list[SFTPFlowConfig],
        state_store: StateStore,
        logger: logging.Logger | None = None,
        base_dir: Path | None = None,
        client_factory: SFTPClientFactory | None = None,
    ) -> None:
        """Initialize the monitor with configured SFTP flows and shared state store.

        Args:
            flows: List of configured SFTP flow objects (such as LXT and MTX).
            state_store: Persistent state tracker for activity timestamps.
            logger: Optional application logger.
            base_dir: Project root used to resolve relative SSH key paths.
            client_factory: Optional factory function used by unit tests to inject
                a mock SFTP client instead of connecting to a real server.
        """
        self.flows = flows
        self.state_store = state_store
        self.logger = logger
        self.base_dir = base_dir or Path.cwd()
        self.client_factory = client_factory or _default_sftp_client_factory

    @staticmethod
    def _group_flows_by_location(
        flows: list[SFTPFlowConfig],
    ) -> dict[tuple[str, int, str, str], list[SFTPFlowConfig]]:
        """Group enabled flows sharing the same SFTP host, port, user, and directory."""
        grouped: dict[tuple[str, int, str, str], list[SFTPFlowConfig]] = defaultdict(list)
        for flow in flows:
            if not flow.enabled:
                continue
            key = (
                flow.connection.host.lower(),
                flow.connection.port,
                flow.connection.username,
                flow.remote_directory,
            )
            grouped[key].append(flow)
        return grouped

    def inspect(self, now: datetime | None = None) -> tuple[list[Issue], list[StageMetrics]]:
        """Inspect all configured SFTP locations and return detected issues and metrics.

        Args:
            now: Optional clock override (primarily for deterministic unit tests).

        Returns:
            A tuple ``(issues, metrics)`` covering every configured SFTP flow.
        """
        check_time = now or datetime.now()
        issues: list[Issue] = []
        metrics: list[StageMetrics] = []

        # Record disabled flows explicitly in stage metrics for report visibility.
        for flow in self.flows:
            if not flow.enabled:
                metrics.append(
                    StageMetrics(
                        stage=self.STAGE_NAME,
                        flow=flow.name,
                        status="DISABLED",
                        notes=["Flow disabled in configuration."],
                    )
                )

        grouped = self._group_flows_by_location(self.flows)
        for location_flows in grouped.values():
            loc_issues, loc_metrics = self._inspect_location(location_flows, check_time)
            issues.extend(loc_issues)
            metrics.extend(loc_metrics)

        return issues, metrics

    def _inspect_location(
        self,
        location_flows: list[SFTPFlowConfig],
        now: datetime,
    ) -> tuple[list[Issue], list[StageMetrics]]:
        """List one SFTP location once and evaluate every flow sharing that directory."""
        primary = location_flows[0]
        remote_dir = primary.remote_directory
        flow_label = "/".join(flow.name for flow in location_flows)

        log_event(
            self.logger,
            "INFO",
            "SFTPMonitor",
            f"Inspecting SFTP {primary.connection.host}:{primary.connection.port}"
            f"{remote_dir} for flow(s): {flow_label}",
        )

        try:
            with self.client_factory(primary.connection, self.base_dir) as client:
                entries = client.list_entries(remote_dir)
        except Exception as exc:  # noqa: BLE001 - report any SFTP outage cleanly
            log_event(
                self.logger,
                "ERROR",
                "SFTPMonitor",
                f"SFTP inspection failed for {remote_dir} ({flow_label}): {exc}",
            )
            conn_issue = Issue(
                stage=self.STAGE_NAME,
                flow=flow_label,
                code="SFTP_CONNECTION_ERROR",
                severity=Severity.CRITICAL,
                title=f"SFTP Connection Failed ({flow_label})",
                details=str(exc),
                action_required=(
                    f"Verify SFTP host {primary.connection.host}:{primary.connection.port}, "
                    f"credentials, host key, and remote directory '{remote_dir}'."
                ),
            )
            error_metrics = [
                StageMetrics(
                    stage=self.STAGE_NAME,
                    flow=flow.name,
                    status="ERROR",
                    notes=[f"Connection error: {exc}"],
                )
                for flow in location_flows
            ]
            return [conn_issue], error_metrics

        return self._evaluate_entries(location_flows, entries, now)

    def _evaluate_entries(
        self,
        location_flows: list[SFTPFlowConfig],
        entries: list[FileRecord],
        now: datetime,
    ) -> tuple[list[Issue], list[StageMetrics]]:
        """Classify SFTP directory files against flow rules and check thresholds."""
        issues: list[Issue] = []
        metrics: list[StageMetrics] = []

        compiled_ignore = [
            re.compile(pat, re.IGNORECASE)
            for flow in location_flows
            for pat in flow.file_rules.ignore_patterns
        ]
        compiled_flows = [
            (
                flow,
                {ext.lower() for ext in flow.file_rules.allowed_extensions},
                re.compile(flow.file_rules.filename_pattern, re.IGNORECASE),
            )
            for flow in location_flows
        ]
        # Only enforce an extension pre-filter if EVERY flow at this path specifies
        # explicit allowed extensions; otherwise let the per-flow check decide.
        all_restrict_ext = all(exts for _, exts, _ in compiled_flows)
        allowed_union = {ext for _, exts, _ in compiled_flows for ext in exts}

        # Ignore subdirectories on SFTP; we only validate files.
        files_only = [entry for entry in entries if not entry.is_dir]
        flow_matches: dict[str, list[FileRecord]] = {flow.name: [] for flow in location_flows}
        disallowed_files: list[str] = []

        for entry in files_only:
            if any(pat.search(entry.name) for pat in compiled_ignore):
                continue

            size_kb = round(entry.size / 1024.0, 2)
            ext = entry.extension.lower()

            # Reject any file whose extension is outside the configured allowed list.
            if all_restrict_ext and allowed_union and ext not in allowed_union:
                disallowed_files.append(
                    f"{entry.name} ({size_kb} KB, disallowed extension '{ext or 'none'}')"
                )
                continue

            # Match the file against each flow's extension + filename regex rule.
            matched_any = False
            for flow, flow_exts, name_regex in compiled_flows:
                if (not flow_exts or ext in flow_exts) and name_regex.match(entry.name):
                    flow_matches[flow.name].append(entry)
                    matched_any = True
                    break

            if not matched_any:
                disallowed_files.append(
                    f"{entry.name} ({size_kb} KB, unrecognized filename format)"
                )

        remote_dir = location_flows[0].remote_directory
        flow_label = "/".join(flow.name for flow in location_flows)

        if disallowed_files:
            issues.append(
                Issue(
                    stage=self.STAGE_NAME,
                    flow=flow_label,
                    code="SFTP_DISALLOWED_FILE",
                    severity=Severity.CRITICAL,
                    title=f"Disallowed or Unexpected Files on SFTP ({remote_dir})",
                    details=(
                        f"Found {len(disallowed_files)} file(s) violating allowed formats "
                        "or naming patterns. These may block upstream generation or transfer."
                    ),
                    action_required=(
                        "Inspect upstream export process and remove or quarantine invalid "
                        f"files from '{remote_dir}'."
                    ),
                    files=disallowed_files,
                )
            )

        # Evaluate per-flow stuck files, activity updates, and absence thresholds.
        for flow in location_flows:
            matched = flow_matches[flow.name]
            flow_issues, flow_metric = self._evaluate_single_flow(
                flow, matched, disallowed_files, now
            )
            issues.extend(flow_issues)
            metrics.append(flow_metric)

        return issues, metrics

    def _evaluate_single_flow(
        self,
        flow: SFTPFlowConfig,
        matched_files: list[FileRecord],
        disallowed_files: list[str],
        now: datetime,
    ) -> tuple[list[Issue], StageMetrics]:
        """Run stuck-file and absence checks for one SFTP flow."""
        issues: list[Issue] = []
        stuck_files: list[str] = []
        oldest_age: float | None = None

        for file_rec in matched_files:
            age_minutes = max(0.0, (now - file_rec.modified_time).total_seconds() / 60.0)
            if oldest_age is None or age_minutes > oldest_age:
                oldest_age = age_minutes
            if age_minutes > flow.thresholds.stuck_minutes:
                size_kb = round(file_rec.size / 1024.0, 2)
                stuck_files.append(
                    f"{file_rec.name} (Age: {int(age_minutes)}m, Size: {size_kb} KB)"
                )

        if stuck_files:
            issues.append(
                Issue(
                    stage=self.STAGE_NAME,
                    flow=flow.name,
                    code=f"SFTP_FILE_STUCK_{flow.name.upper()}",
                    severity=Severity.HIGH,
                    title=(
                        f"{flow.name} Files Stuck on SFTP Beyond "
                        f"{flow.thresholds.stuck_minutes}m"
                    ),
                    details=(
                        f"Found {len(stuck_files)} {flow.name} file(s) older than "
                        f"{flow.thresholds.stuck_minutes} minutes in "
                        f"'{flow.remote_directory}'."
                    ),
                    action_required=(
                        f"Check the downstream mover transferring {flow.name} files from "
                        f"{flow.connection.host}."
                    ),
                    files=stuck_files,
                )
            )

        # Build file signatures (name|mtime|size) so identical stuck files do NOT
        # look like new activity on the next poll.
        activity_key = f"sftp:{flow.name.lower()}"
        signatures = sorted(
            f"{rec.name}|{int(rec.modified_time.timestamp())}|{rec.size}"
            for rec in matched_files
        )
        latest_mtime = (
            max(rec.modified_time for rec in matched_files) if matched_files else None
        )
        self.state_store.record_activity(
            activity_key,
            now=now,
            observed_signatures=signatures,
            latest_file_mtime=latest_mtime,
        )
        last_activity, first_seen = self.state_store.get_activity_timestamps(activity_key, now)

        absence_reasons = evaluate_absence_reasons(
            now=now,
            last_activity_at=last_activity,
            first_monitored_at=first_seen,
            inactivity_minutes=flow.thresholds.inactivity_minutes,
            active_days=flow.thresholds.inactivity_active_days,
            active_hours=flow.thresholds.inactivity_active_hours,
            expected_schedule=flow.thresholds.expected_schedule,
        )

        if absence_reasons:
            issues.append(
                Issue(
                    stage=self.STAGE_NAME,
                    flow=flow.name,
                    code=f"SFTP_NO_ACTIVITY_{flow.name.upper()}",
                    severity=Severity.WARNING,
                    title=f"No {flow.name} Files Generated on SFTP",
                    details=" ".join(absence_reasons),
                    action_required=(
                        f"Check the upstream source system generating {flow.name} files."
                    ),
                )
            )

        has_location_issue = bool(disallowed_files)
        status = "DEGRADED" if (issues or has_location_issue) else "HEALTHY"
        notes: list[str] = []
        if stuck_files:
            notes.append(f"{len(stuck_files)} stuck file(s)")
        if absence_reasons:
            notes.append("No recent generation observed")

        metric = StageMetrics(
            stage=self.STAGE_NAME,
            flow=flow.name,
            status=status,
            file_count=len(matched_files),
            oldest_file_age_minutes=oldest_age,
            last_activity_at=last_activity,
            notes=notes,
        )
        return issues, metric
