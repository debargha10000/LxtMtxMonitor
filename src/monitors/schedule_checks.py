"""Shared schedule and inactivity evaluation helpers for pipeline monitors."""

from __future__ import annotations

from datetime import datetime, time

from src.config import ActiveHoursConfig, ExpectedScheduleConfig


def _parse_hhmm(value: str) -> time:
    """Convert a validated HH:MM string into a datetime.time object."""
    hour_str, minute_str = value.split(":")
    return time(hour=int(hour_str), minute=int(minute_str))


def is_within_active_window(
    now: datetime,
    active_days: list[str],
    active_hours: ActiveHoursConfig,
) -> bool:
    """Return True if `now` falls inside the configured weekday and hour window."""
    if active_days and now.strftime("%A") not in active_days:
        return False

    if not active_hours.enabled:
        return True

    start_t = _parse_hhmm(active_hours.start)
    end_t = _parse_hhmm(active_hours.end)
    current_t = now.time().replace(second=0, microsecond=0)

    if start_t <= end_t:
        return start_t <= current_t <= end_t
    # Support overnight windows such as 22:00 -> 06:00.
    return current_t >= start_t or current_t <= end_t


def evaluate_absence_reasons(
    now: datetime,
    last_activity_at: datetime | None,
    first_monitored_at: datetime,
    inactivity_minutes: int | None,
    active_days: list[str],
    active_hours: ActiveHoursConfig,
    expected_schedule: ExpectedScheduleConfig,
) -> list[str]:
    """Evaluate rolling inactivity and daily schedule cutoffs, returning failure reasons."""
    reasons: list[str] = []

    # 1. Rolling inactivity check
    if inactivity_minutes is not None and is_within_active_window(
        now, active_days, active_hours
    ):
        reference = last_activity_at or first_monitored_at
        elapsed_minutes = (now - reference).total_seconds() / 60.0
        if elapsed_minutes > inactivity_minutes:
            if last_activity_at is None:
                reasons.append(
                    f"No new files observed since monitoring started at "
                    f"{first_monitored_at.strftime('%Y-%m-%d %H:%M')} "
                    f"({int(elapsed_minutes)}m > {inactivity_minutes}m threshold)."
                )
            else:
                reasons.append(
                    f"No new files observed since "
                    f"{last_activity_at.strftime('%Y-%m-%d %H:%M')} "
                    f"({int(elapsed_minutes)}m > {inactivity_minutes}m threshold)."
                )

    # 2. Daily expected-by cutoff check
    if expected_schedule.enabled:
        today_name = now.strftime("%A")
        if today_name in expected_schedule.days_of_week:
            cutoff_t = _parse_hhmm(expected_schedule.expected_by_time)
            cutoff_dt = now.replace(
                hour=cutoff_t.hour,
                minute=cutoff_t.minute,
                second=0,
                microsecond=0,
            )
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            if now >= cutoff_dt and (
                last_activity_at is None or last_activity_at < today_start
            ):
                reasons.append(
                    f"Expected file arrival by {expected_schedule.expected_by_time} on "
                    f"{today_name} has not been observed today."
                )

    return reasons
