"""Core domain data structures for file inspection, alerting, and reporting.

For newcomers to the codebase:
    Instead of passing raw dictionaries everywhere, this module defines typed
    Python ``dataclasses`` (simple containers for structured data) that every
    monitor, alerter, and report generator shares:

    - ``Severity``: How urgent an issue is (``CRITICAL`` down to ``INFO``).
    - ``FileRecord``: Normalized info about one file or folder (from SFTP, SMB, or disk).
    - ``Issue``: A single problem found during a check (e.g., a stuck or corrupt file).
    - ``StageMetrics``: Health summary for one stage (e.g., SFTP LXT or Share Root).
    - ``MonitorReport``: The full summary of one monitoring run across all stages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class Severity(str, Enum):
    """Alert severity levels ordered from highest to lowest urgency.

    Inheriting from ``str`` lets enum values serialize cleanly to text in logs,
    emails, and JSON reports.
    """

    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    WARNING = "WARNING"
    INFO = "INFO"


@dataclass(frozen=True)
class FileRecord:
    """Normalized metadata for a file or directory on SFTP or a network share.

    Because SFTP (Paramiko), SMB (``smbprotocol``), and local disk (``pathlib``)
    return different objects, the client wrappers convert every entry into this
    single standard format so the monitors do not care where files came from.

    Attributes:
        name: Base filename or folder name (e.g., ``"LrfDataFile_BFS19_010826.zip"``).
        path: Full remote or local path to the entry.
        size: File size in bytes (``0`` for directories or empty files).
        modified_time: Last-modified timestamp used to calculate file age.
        extension: Lowercase file extension including the dot (e.g., ``".zip"``),
            or ``""`` for directories or extensionless files.
        is_dir: ``True`` if this entry is a folder, ``False`` if it is a file.
        is_locked: Optional flag indicating another process holds a file lock.
    """

    name: str
    path: str
    size: int
    modified_time: datetime
    extension: str
    is_dir: bool = False
    is_locked: bool = False


@dataclass
class Issue:
    """Represents a detected pipeline bottleneck, anomaly, or connection failure.

    Attributes:
        stage: Where the problem happened (e.g., ``"SFTP"`` or ``"LXT Network Share"``).
        code: Stable machine-readable identifier used for alert routing rules
            (e.g., ``"SHARE_ZIP_STUCK"``).
        severity: Urgency level from :class:`Severity`.
        title: Short human-readable headline shown in email subjects and tables.
        details: Plain-English explanation of what went wrong and counts/ages found.
        action_required: Suggested troubleshooting step for the support team.
        flow: Logical pipeline flow name (e.g., ``"LXT"``, ``"MTX"``, or ``"LXT/MTX"``).
        files: List of affected filenames with size/age context for quick triage.
        detected_at: Local timestamp when the issue was observed.
    """

    stage: str
    code: str
    severity: Severity
    title: str
    details: str
    action_required: str
    flow: str = ""
    files: list[str] = field(default_factory=list)
    detected_at: datetime = field(default_factory=datetime.now)

    @property
    def key(self) -> str:
        """Return a stable unique key for alert deduplication and cooldown tracking.

        Example: ``"SFTP:SFTP_FILE_STUCK_MTX:MTX"``. Using a stable key ensures
        repeated runs recognize the same ongoing problem instead of treating it
        as brand new every 5 minutes.
        """
        if self.flow:
            return f"{self.stage}:{self.code}:{self.flow}"
        return f"{self.stage}:{self.code}"

    def to_dict(self) -> dict[str, Any]:
        """Serialize the issue into a JSON-compatible dictionary."""
        return {
            "key": self.key,
            "stage": self.stage,
            "flow": self.flow,
            "code": self.code,
            "severity": self.severity.value,
            "title": self.title,
            "details": self.details,
            "action_required": self.action_required,
            "files": self.files,
            "detected_at": self.detected_at.isoformat(),
        }


@dataclass
class StageMetrics:
    """Operational metrics for a single monitored pipeline stage.

    Attributes:
        stage: Display name of the monitored stage.
        flow: Pipeline flow name (``"LXT"`` or ``"MTX"``).
        status: One of ``"HEALTHY"``, ``"DEGRADED"``, ``"ERROR"``, or ``"DISABLED"``.
        file_count: Number of relevant files currently sitting in that stage.
        oldest_file_age_minutes: Age in minutes of the oldest file found, or ``None``
            when the directory is empty.
        last_activity_at: Most recent timestamp when new file activity was observed.
        notes: Short status notes shown in the summary report (e.g., stuck counts).
    """

    stage: str
    flow: str
    status: str  # "HEALTHY", "DEGRADED", "ERROR", or "DISABLED"
    file_count: int = 0
    oldest_file_age_minutes: float | None = None
    last_activity_at: datetime | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize stage metrics into a JSON-compatible dictionary."""
        rounded_age = (
            round(self.oldest_file_age_minutes, 2)
            if self.oldest_file_age_minutes is not None
            else None
        )
        return {
            "stage": self.stage,
            "flow": self.flow,
            "status": self.status,
            "file_count": self.file_count,
            "oldest_file_age_minutes": rounded_age,
            "last_activity_at": (
                self.last_activity_at.isoformat() if self.last_activity_at else None
            ),
            "notes": self.notes,
        }


@dataclass
class MonitorReport:
    """Complete execution summary across all monitored pipeline stages.

    Attributes:
        environment: Environment label from config (e.g., ``"Production"``).
        generated_at: Local timestamp when the monitoring cycle ran.
        overall_status: Rolled-up health status: ``"HEALTHY"``, ``"DEGRADED"``,
            or ``"ERROR"``.
        duration_seconds: How long inspecting the stages took in seconds.
        stages: Metrics for every stage checked in this run.
        issues: All issues detected across SFTP and the network share.
    """

    environment: str
    generated_at: datetime
    overall_status: str  # "HEALTHY", "DEGRADED", or "ERROR"
    duration_seconds: float
    stages: list[StageMetrics] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full monitoring report into a JSON-compatible dictionary."""
        return {
            "environment": self.environment,
            "generated_at": self.generated_at.isoformat(),
            "overall_status": self.overall_status,
            "duration_seconds": round(self.duration_seconds, 3),
            "issue_count": len(self.issues),
            "stages": [stage.to_dict() for stage in self.stages],
            "issues": [issue.to_dict() for issue in self.issues],
        }
