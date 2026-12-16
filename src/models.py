"""Core domain data structures for file inspection, alerting, and reporting."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class Severity(str, Enum):
    """Alert severity levels ordered from highest to lowest urgency."""

    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    WARNING = "WARNING"
    INFO = "INFO"


@dataclass(frozen=True)
class FileRecord:
    """Normalized metadata for a file or directory observed on SFTP or network share."""

    name: str
    path: str
    size: int
    modified_time: datetime
    extension: str
    is_dir: bool = False
    is_locked: bool = False


@dataclass
class Issue:
    """Represents a detected pipeline bottleneck, anomaly, or connection failure."""

    stage: str
    code: str
    severity: Severity
    title: str
    details: str
    action_required: str
    flow: str = ""
    files: List[str] = field(default_factory=list)
    detected_at: datetime = field(default_factory=datetime.now)

    @property
    def key(self) -> str:
        """Return a stable identifier used for alert deduplication and cooldown tracking."""
        if self.flow:
            return f"{self.stage}:{self.code}:{self.flow}"
        return f"{self.stage}:{self.code}"

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the issue to a JSON-compatible dictionary."""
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
    """Operational metrics for a single monitored pipeline stage."""

    stage: str
    flow: str
    status: str  # "HEALTHY", "DEGRADED", "ERROR", "DISABLED"
    file_count: int = 0
    oldest_file_age_minutes: Optional[float] = None
    last_activity_at: Optional[datetime] = None
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize stage metrics to a JSON-compatible dictionary."""
        return {
            "stage": self.stage,
            "flow": self.flow,
            "status": self.status,
            "file_count": self.file_count,
            "oldest_file_age_minutes": (
                round(self.oldest_file_age_minutes, 2)
                if self.oldest_file_age_minutes is not None
                else None
            ),
            "last_activity_at": (
                self.last_activity_at.isoformat() if self.last_activity_at else None
            ),
            "notes": self.notes,
        }


@dataclass
class MonitorReport:
    """Complete execution summary across all monitored pipeline stages."""

    environment: str
    generated_at: datetime
    overall_status: str  # "HEALTHY", "DEGRADED", "ERROR"
    duration_seconds: float
    stages: List[StageMetrics] = field(default_factory=list)
    issues: List[Issue] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the full monitoring report to a JSON-compatible dictionary."""
        return {
            "environment": self.environment,
            "generated_at": self.generated_at.isoformat(),
            "overall_status": self.overall_status,
            "duration_seconds": round(self.duration_seconds, 3),
            "issue_count": len(self.issues),
            "stages": [stage.to_dict() for stage in self.stages],
            "issues": [issue.to_dict() for issue in self.issues],
        }
