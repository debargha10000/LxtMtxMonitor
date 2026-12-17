"""Persistent JSON state store for alert throttling and pipeline activity tracking.

Why does the monitor need a state file (``data/monitor_state.json``)?
    Because each check runs independently (every 5 minutes via Task Scheduler or
    ``--loop``). Without remembering what happened on earlier runs, the monitor
    could not tell:

    1. **Alert cooldowns & recoveries:** Was this alert already emailed 10 minutes
       ago? Has an earlier alert now disappeared so we should send a recovery email?
    2. **Prolonged inactivity:** If the downstream mover picks up files within 30
       seconds, the SFTP folder is empty almost every time we check! By recording
       ``last_activity_at`` whenever a *new* file signature appears, an empty
       folder does not trigger false alarms—while an *unchanged stuck* file
       signature does NOT fool the monitor into thinking new files arrived.
    3. **Daily report emails:** When ``schedule_mode == "daily_at"``, did we
       already email today's summary?
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from src.logger import log_event


class StateStore:
    """Persists active alerts, cooldown timestamps, and last-seen flow activity."""

    def __init__(self, state_file_path: Path, logger: logging.Logger | None = None) -> None:
        """Load existing monitor state from disk or initialize an empty state.

        Args:
            state_file_path: Path to the JSON state file (e.g., ``data/monitor_state.json``).
            logger: Optional application logger for warning/error reporting.
        """
        self.state_file_path = state_file_path
        self.logger = logger
        self.data: dict[str, Any] = self._empty_state()
        self.load()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        """Return the baseline dictionary structure for a brand-new state file."""
        return {
            "last_run": None,
            "active_alerts": {},
            "activity": {},
            "reporting": {"last_email_date": None},
        }

    def load(self) -> None:
        """Read state from disk, resetting cleanly if missing or corrupted."""
        if not self.state_file_path.exists():
            self.data = self._empty_state()
            return

        try:
            raw = json.loads(self.state_file_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("State root must be a JSON object.")
            self.data = self._empty_state()
            self.data["last_run"] = raw.get("last_run")
            if isinstance(raw.get("active_alerts"), dict):
                self.data["active_alerts"] = raw["active_alerts"]
            if isinstance(raw.get("activity"), dict):
                self.data["activity"] = raw["activity"]
            if isinstance(raw.get("reporting"), dict):
                self.data["reporting"].update(raw["reporting"])
        except Exception as exc:  # noqa: BLE001 - corrupt state must not crash monitor
            log_event(
                self.logger,
                "WARNING",
                "StateStore",
                f"Failed to load state file ({exc}); initializing fresh state.",
            )
            self.data = self._empty_state()

    def save(self, now: datetime | None = None) -> None:
        """Atomically persist the current state dictionary to disk.

        Writes to a temporary ``.tmp`` file first and then renames it over the
        target file so an interrupted run never leaves half-written JSON.

        Args:
            now: Timestamp recorded as ``last_run`` (defaults to ``datetime.now()``).
        """
        timestamp = (now or datetime.now()).isoformat()
        self.data["last_run"] = timestamp

        self.state_file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_file_path.with_suffix(".tmp")
        try:
            tmp_path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            # Atomic replace prevents partial/corrupt JSON if interrupted mid-write.
            tmp_path.replace(self.state_file_path)
        except OSError as exc:
            log_event(
                self.logger,
                "ERROR",
                "StateStore",
                f"Failed to save state file '{self.state_file_path}': {exc}",
            )

    @staticmethod
    def _parse_iso(value: str | None) -> datetime | None:
        """Parse an ISO-8601 timestamp string safely, returning None on failure."""
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None

    def ensure_activity_baseline(self, key: str, now: datetime) -> datetime:
        """Ensure an activity entry exists and return its ``first_monitored_at`` timestamp.

        On the very first run, ``last_activity_at`` is ``None`` until a real file
        is seen, so ``first_monitored_at`` serves as the starting clock for
        inactivity checks.

        Args:
            key: Activity bucket key (e.g., ``"sftp:lxt"`` or ``"share:zip"``).
            now: Current cycle timestamp.

        Returns:
            When monitoring first began for ``key``.
        """
        activity_map: dict[str, Any] = self.data.setdefault("activity", {})
        entry = activity_map.setdefault(key, {})
        first_seen = self._parse_iso(entry.get("first_monitored_at"))
        if first_seen is None:
            first_seen = now
            entry["first_monitored_at"] = now.isoformat()
        return first_seen

    def record_activity(
        self,
        key: str,
        now: datetime,
        observed_signatures: list[str] | None = None,
        latest_file_mtime: datetime | None = None,
    ) -> datetime | None:
        """Update activity timestamps for a monitored flow or stage.

        Each observed file is represented by a signature string such as
        ``"LrfDataFile_BFS19_010826.zip|1700000000|4096"`` (name, mtime, size).
        If at least one signature was not present on the previous run, we know
        new file activity happened and advance ``last_activity_at``. If the exact
        same signatures are sitting there again, the files are unchanged/stuck so
        ``last_activity_at`` is NOT refreshed.

        Args:
            key: Activity bucket key (e.g., ``"sftp:lxt"``).
            now: Current cycle timestamp.
            observed_signatures: Sorted list of ``name|mtime|size`` strings currently present.
            latest_file_mtime: Newest modified timestamp among the observed files.

        Returns:
            The latest recorded ``last_activity_at`` timestamp, or ``None``.
        """
        self.ensure_activity_baseline(key, now)
        entry: dict[str, Any] = self.data["activity"][key]
        prev_signatures = set(entry.get("last_signatures", []))
        current_signatures = list(observed_signatures or [])
        last_activity = self._parse_iso(entry.get("last_activity_at"))

        has_new_files = any(sig not in prev_signatures for sig in current_signatures)
        if has_new_files:
            # Prefer the newest observed file mtime (capped at now in case of clock skew).
            candidate = latest_file_mtime if latest_file_mtime is not None else now
            if candidate > now:
                candidate = now
            if last_activity is None or candidate > last_activity:
                last_activity = candidate
                entry["last_activity_at"] = last_activity.isoformat()

        entry["last_signatures"] = current_signatures
        return last_activity

    def bump_activity_timestamp(
        self, key: str, timestamp: datetime, now: datetime
    ) -> datetime:
        """Advance ``last_activity_at`` directly from an observed file timestamp.

        Used on the network share when files have already moved past the root
        folder into ``YYMMDD/`` or ``YYMMDD/read/`` between polling cycles.

        Args:
            key: Activity bucket key (e.g., ``"share:zip"``).
            timestamp: Observed file modification timestamp.
            now: Current cycle timestamp used to cap clock skew.

        Returns:
            Updated ``last_activity_at`` timestamp.
        """
        self.ensure_activity_baseline(key, now)
        entry: dict[str, Any] = self.data["activity"][key]
        last_activity = self._parse_iso(entry.get("last_activity_at"))
        capped = min(timestamp, now)
        if last_activity is None or capped > last_activity:
            last_activity = capped
            entry["last_activity_at"] = last_activity.isoformat()
        return last_activity

    def get_activity_timestamps(
        self, key: str, now: datetime
    ) -> tuple[datetime | None, datetime]:
        """Return ``(last_activity_at, first_monitored_at)`` for an activity key."""
        first_seen = self.ensure_activity_baseline(key, now)
        entry: dict[str, Any] = self.data["activity"][key]
        last_activity = self._parse_iso(entry.get("last_activity_at"))
        return last_activity, first_seen

    def get_active_alerts(self) -> dict[str, dict[str, Any]]:
        """Return the mutable dictionary of currently active alert records."""
        alerts: dict[str, dict[str, Any]] = self.data.setdefault("active_alerts", {})
        return alerts

    def get_last_report_email_date(self) -> str | None:
        """Return the ``YYYY-MM-DD`` date string of the last emailed daily report."""
        reporting = self.data.setdefault("reporting", {})
        val = reporting.get("last_email_date")
        return str(val) if val else None

    def set_last_report_email_date(self, date_str: str) -> None:
        """Record the ``YYYY-MM-DD`` date string when a daily report email is sent."""
        reporting = self.data.setdefault("reporting", {})
        reporting["last_email_date"] = date_str
