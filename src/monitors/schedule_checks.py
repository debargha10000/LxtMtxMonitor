"""Shared schedule and inactivity evaluation helpers for pipeline monitors.

Beginner's guide:
    This module answers the question: *"Have files stopped arriving for too long?"*
    It supports two complementary checks that run side by side:

    1. **Rolling inactivity window (`inactivity_minutes`)**:
       Flags an alert if more than N minutes have passed since the last new
       file arrived (or since monitoring started, if no files have ever been
       seen). You can limit this check to specific weekdays and active hours
       (e.g., 06:00–22:00) so quiet overnight periods do not cause false alarms.
    2. **Daily expected-by schedule (`expected_schedule`)**:
       Flags an alert on configured weekdays if the cutoff time (e.g., 10:00)
       has already passed today and *no* new file activity has been observed
       since midnight (``00:00``) today.
"""

from __future__ import annotations

from datetime import datetime, time

from src.config import ActiveHoursConfig, ExpectedScheduleConfig


def _parse_hhmm(value: str) -> time:
    """Convert a validated ``HH:MM`` string into a ``datetime.time`` object."""
    hour_str, minute_str = value.split(":")
    return time(hour=int(hour_str), minute=int(minute_str))


def is_within_active_window(
    now: datetime,
    active_days: list[str],
    active_hours: ActiveHoursConfig,
) -> bool:
    """Return ``True`` if ``now`` falls inside the configured weekday and hour window.

    Args:
        now: Current local timestamp.
        active_days: List of English weekday names (e.g., ``["Monday", ...]``).
            If empty, all days are treated as active.
        active_hours: Start/end ``HH:MM`` window configuration.

    Returns:
        ``True`` if rolling inactivity alerts should be evaluated right now.
    """
    if active_days and now.strftime("%A") not in active_days:
        return False

    if not active_hours.enabled:
        return True

    start_t = _parse_hhmm(active_hours.start)
    end_t = _parse_hhmm(active_hours.end)
    current_t = now.time().replace(second=0, microsecond=0)

    if start_t <= end_t:
        # Normal daytime window, e.g., 06:00 -> 22:00.
        return start_t <= current_t <= end_t
    # Support overnight windows such as 22:00 -> 06:00 (wraps past midnight).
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
    """Evaluate rolling inactivity and daily schedule cutoffs, returning failure reasons.

    Args:
        now: Current local timestamp.
        last_activity_at: Most recent timestamp when new files were seen, or ``None``.
        first_monitored_at: Timestamp when monitoring started for this stage.
        inactivity_minutes: Rolling inactivity limit in minutes, or ``None`` to disable.
        active_days: Weekdays when rolling inactivity is enforced.
        active_hours: Time-of-day window when rolling inactivity is enforced.
        expected_schedule: Daily "expected by HH:MM" cutoff settings.

    Returns:
        List of human-readable explanations for any breached absence rules.
        An empty list means arrival activity is healthy.
    """
    reasons: list[str] = []

    # 1. Rolling inactivity check: compare elapsed minutes since last seen activity.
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

    # 2. Daily expected-by cutoff check: verify at least one file arrived today by cutoff.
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
