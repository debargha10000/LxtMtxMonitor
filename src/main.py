"""CLI entrypoint orchestrating SFTP/share monitoring, alert routing, and reporting.

Beginner's guide to running this file:
    This is the front door of the entire application. You can run it as:

    - ``python -m src.main --check-connections``: Test SFTP, SMB, and SMTP logins.
    - ``python -m src.main --dry-run``: Check pipelines and print the report
      without saving state, writing report files, or sending emails.
    - ``python -m src.main``: Run one full monitoring, alerting, and reporting cycle.
    - ``python -m src.main --loop --interval 300``: Repeat every 300 seconds (5 min).

    Exit codes returned to Windows Task Scheduler / shell scripts:
    - ``0``: Everything is ``HEALTHY`` (or all connection checks passed).
    - ``1``: At least one pipeline issue was found (``DEGRADED`` or ``ERROR``).
    - ``2``: Configuration JSON or ``.env`` secret validation failed.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

# Ensure project root is importable when invoked directly as `python src/main.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.alerting import AlertManager  # noqa: E402
from src.clients import EmailClient, NetworkShareClient, SFTPClient  # noqa: E402
from src.config import AppConfig, ConfigError, load_config  # noqa: E402
from src.logger import log_event, setup_logger  # noqa: E402
from src.monitors import NetworkShareMonitor, SFTPMonitor  # noqa: E402
from src.reporting import ReportGenerator  # noqa: E402
from src.state_store import StateStore  # noqa: E402


def resolve_config_path(config_arg: str | None, use_local: bool, base_dir: Path) -> Path:
    """Determine which configuration JSON file to load.

    Args:
        config_arg: Explicit ``--config`` path supplied by the user, or ``None``.
        use_local: When ``True``, shortcut to ``config/config.local.json``.
        base_dir: Project root folder used to resolve relative paths.

    Returns:
        Resolved path to the JSON configuration file.
    """
    if config_arg:
        candidate = Path(config_arg)
        return candidate if candidate.is_absolute() else (base_dir / candidate).resolve()
    filename = "config.local.json" if use_local else "config.json"
    return base_dir / "config" / filename


def check_connections(config: AppConfig, base_dir: Path) -> int:
    """Test live connectivity for enabled SFTP flows, network share, and SMTP.

    Args:
        config: Validated application configuration.
        base_dir: Project root used to resolve relative SSH key paths.

    Returns:
        ``0`` if every enabled service connected successfully, else ``1``.
    """
    all_ok = True
    # Track already-verified (host, port, user, directory) tuples so shared SFTP
    # locations are only connected to once.
    checked_sftp: set[tuple[str, int, str, str]] = set()

    for flow in config.sftp_flows:
        if not flow.enabled:
            print(f"[SKIP] SFTP ({flow.name}): disabled")
            continue
        loc_key = (
            flow.connection.host.lower(),
            flow.connection.port,
            flow.connection.username,
            flow.remote_directory,
        )
        if loc_key in checked_sftp:
            print(
                f"[PASS] SFTP ({flow.name}): shares verified location {flow.remote_directory}"
            )
            continue
        try:
            with SFTPClient(flow.connection, base_dir=base_dir) as client:
                count = client.test_connection(flow.remote_directory)
            checked_sftp.add(loc_key)
            print(
                f"[PASS] SFTP ({flow.name}): connected to "
                f"{flow.connection.host}:{flow.connection.port} ({count} entry/entries)"
            )
        except Exception as exc:  # noqa: BLE001
            all_ok = False
            print(f"[FAIL] SFTP ({flow.name}): {exc}")

    if not config.network_share.enabled:
        print(f"[SKIP] Network Share ({config.network_share.name}): disabled")
    else:
        try:
            with NetworkShareClient(
                config.network_share.connection, base_dir=base_dir
            ) as client:
                count = client.test_connection()
            print(
                f"[PASS] Network Share ({config.network_share.name}): reachable "
                f"({count} root entry/entries)"
            )
        except Exception as exc:  # noqa: BLE001
            all_ok = False
            print(f"[FAIL] Network Share ({config.network_share.name}): {exc}")

    if not config.alerting.enabled and not config.reporting.send_email.enabled:
        print("[SKIP] SMTP: alerting and email reporting are disabled")
    elif config.alerting.dry_run_mailbox_dir:
        print(
            "[PASS] Email Delivery: dry_run_mailbox_dir configured at "
            f"'{config.alerting.dry_run_mailbox_dir}'"
        )
    else:
        try:
            EmailClient(config.alerting.smtp).test_connection()
            print(
                f"[PASS] SMTP: authenticated to "
                f"{config.alerting.smtp.host}:{config.alerting.smtp.port}"
            )
        except Exception as exc:  # noqa: BLE001
            all_ok = False
            print(f"[FAIL] SMTP: {exc}")

    return 0 if all_ok else 1


def run_cycle(
    config: AppConfig,
    base_dir: Path,
    dry_run: bool = False,
    force_alert: bool = False,
    force_report_email: bool = False,
) -> int:
    """Execute one full inspection, alerting, and reporting cycle.

    Order of operations:
        1. Configure console + daily file logging.
        2. Load persistent state (``data/monitor_state.json``).
        3. Inspect SFTP flows and the network share.
        4. Build the :class:`~src.models.MonitorReport`.
        5. Unless ``--dry-run`` is active: send routed alerts, save/email the
           report, and atomically save updated state to disk.

    Args:
        config: Validated application configuration.
        base_dir: Project root folder.
        dry_run: If ``True``, skip sending emails, saving reports, and saving state.
        force_alert: If ``True``, ignore alert cooldowns for this run.
        force_report_email: If ``True``, force sending the report email immediately.

    Returns:
        ``0`` if overall status is ``HEALTHY``, else ``1``.
    """
    started_at = time.monotonic()
    cycle_time = datetime.now()

    log_dir = config.resolve_path(config.general.log_directory)
    logger = setup_logger(
        log_dir=log_dir,
        log_level=config.general.log_level,
        max_retention_days=config.general.max_log_retention_days,
    )

    log_event(
        logger,
        "INFO",
        "Core",
        f"Starting monitor cycle [env={config.general.environment}, dry_run={dry_run}]",
    )

    state_path = config.resolve_path(config.general.state_file_path)
    state_store = StateStore(state_path, logger=logger)

    sftp_monitor = SFTPMonitor(
        config.sftp_flows,
        state_store=state_store,
        logger=logger,
        base_dir=base_dir,
    )
    sftp_issues, sftp_metrics = sftp_monitor.inspect(now=cycle_time)

    share_monitor = NetworkShareMonitor(
        config.network_share,
        state_store=state_store,
        logger=logger,
        base_dir=base_dir,
    )
    share_issues, share_metrics = share_monitor.inspect(now=cycle_time)

    all_issues = sftp_issues + share_issues
    all_stages = sftp_metrics + share_metrics
    inspect_elapsed = time.monotonic() - started_at

    report = ReportGenerator.build_report(
        environment=config.general.environment,
        stages=all_stages,
        issues=all_issues,
        duration_seconds=inspect_elapsed,
        generated_at=cycle_time,
    )

    if dry_run:
        log_event(
            logger,
            "INFO",
            "Core",
            "[dry-run] Skipping alert delivery, report file writes, and state persistence.",
        )
        print(ReportGenerator.format_console_summary(report))
    else:
        alert_manager = AlertManager(
            config.alerting,
            state_store=state_store,
            logger=logger,
            base_dir=base_dir,
        )
        alert_manager.process_alerts(all_issues, force_send=force_alert, now=cycle_time)

        report_gen = ReportGenerator(
            config.reporting,
            config.alerting,
            state_store=state_store,
            logger=logger,
            base_dir=base_dir,
        )
        report_gen.generate_and_deliver(report, force_email=force_report_email)
        state_store.save(now=cycle_time)

    total_elapsed = time.monotonic() - started_at
    log_event(
        logger,
        "INFO" if report.overall_status == "HEALTHY" else "WARNING",
        "Core",
        f"Cycle complete: status={report.overall_status}, issues={len(all_issues)}, "
        f"inspect={inspect_elapsed:.2f}s, total={total_elapsed:.2f}s",
    )
    return 0 if report.overall_status == "HEALTHY" else 1


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Monitor LXT and MTX SFTP/SMB file transfer pipelines."
    )
    parser.add_argument(
        "--config",
        dest="config_file",
        default=None,
        help="Path to JSON config file (default: config/config.json).",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Shortcut to use config/config.local.json.",
    )
    parser.add_argument(
        "--env-file",
        dest="env_file",
        default=None,
        help="Optional path to .env file (default: .env in project root).",
    )
    parser.add_argument(
        "--check-connections",
        action="store_true",
        help="Verify SFTP, Network Share, and SMTP connectivity and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect pipelines and print report without saving state or sending alerts.",
    )
    parser.add_argument(
        "--force-alert",
        action="store_true",
        help="Bypass alert cooldown throttling for this run.",
    )
    parser.add_argument(
        "--force-report-email",
        action="store_true",
        help="Send the summary report email even if daily_at schedule has not fired.",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Poll continuously on an interval instead of running once.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Polling interval in seconds when --loop is set.",
    )
    return parser


def main(argv: list[str] | None = None, base_dir: Path | None = None) -> int:
    """Parse CLI arguments, load configuration, and execute the requested mode."""
    root_dir = base_dir or PROJECT_ROOT
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    cfg_path = resolve_config_path(args.config_file, args.local, root_dir)
    env_path = (
        Path(args.env_file)
        if args.env_file and Path(args.env_file).is_absolute()
        else ((root_dir / args.env_file).resolve() if args.env_file else None)
    )

    try:
        config = load_config(cfg_path, base_dir=root_dir, env_path=env_path)
    except ConfigError as exc:
        sys.stderr.write(f"Configuration error: {exc}\n")
        return 2

    if args.check_connections:
        return check_connections(config, base_dir=root_dir)

    if not args.loop:
        return run_cycle(
            config,
            base_dir=root_dir,
            dry_run=args.dry_run,
            force_alert=args.force_alert,
            force_report_email=args.force_report_email,
        )

    interval_sec = (
        max(5, args.interval)
        if args.interval is not None
        else max(5, config.general.monitor_interval_minutes * 60)
    )
    print(f"[LOOP] Polling every {interval_sec}s. Press Ctrl+C to stop.")
    try:
        while True:
            try:
                run_cycle(
                    config,
                    base_dir=root_dir,
                    dry_run=args.dry_run,
                    force_alert=args.force_alert,
                    force_report_email=args.force_report_email,
                )
            except Exception as exc:  # noqa: BLE001 - keep daemon loop alive on transient errors
                sys.stderr.write(f"[LOOP] Unexpected error during cycle: {exc}\n")
            time.sleep(interval_sec)
    except KeyboardInterrupt:
        print("\n[LOOP] Monitor stopped.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
