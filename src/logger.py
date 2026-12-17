"""Structured console and date-stamped daily file logging utilities.

Every monitoring run writes logs to two places at once:
    1. **Console (stdout)**: Formatted with optional ANSI colors for easy reading
       when running manually in a terminal.
    2. **Daily log file (`logs/monitor_YYYY-MM-DD.log`)**: Plain text (no color
       escape codes) capturing ``DEBUG`` and higher messages, automatically
       switching files at midnight when running in ``--loop`` mode and deleting
       logs older than ``max_retention_days``.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path


class ConsoleFormatter(logging.Formatter):
    """Readable console formatter with optional ANSI severity colors."""

    COLORS = {
        logging.DEBUG: "\033[36m",
        logging.INFO: "\033[32m",
        logging.WARNING: "\033[33m",
        logging.ERROR: "\033[31m",
        logging.CRITICAL: "\033[35m",
    }
    RESET = "\033[0m"

    def __init__(self, use_color: bool = True) -> None:
        """Initialize the formatter and enable or disable ANSI colors.

        Args:
            use_color: When ``True``, wrap severity badges in terminal color codes.
        """
        super().__init__()
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record with timestamp, severity badge, and component name."""
        timestamp = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
        # `component` is passed via `extra={"component": ...}` in `log_event()`.
        component = getattr(record, "component", "Core")
        level = record.levelname

        if self.use_color and record.levelno in self.COLORS:
            level_tag = f"{self.COLORS[record.levelno]}[{level:^8}]{self.RESET}"
        else:
            level_tag = f"[{level:^8}]"
        return f"{timestamp} {level_tag} [{component}] {record.getMessage()}"


class PlainFileFormatter(logging.Formatter):
    """Plain-text log formatter without ANSI escapes for log files."""

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record for durable file output."""
        timestamp = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
        component = getattr(record, "component", "Core")
        return f"{timestamp} [{record.levelname:^8}] [{component}] {record.getMessage()}"


class DailyDateFileHandler(logging.FileHandler):
    """File handler that always writes to `monitor_YYYY-MM-DD.log` and rolls at midnight.

    Unlike Python's built-in ``TimedRotatingFileHandler`` (which writes to
    ``monitor.log`` and renames yesterday's file later), this handler writes
    directly to a date-stamped filename from the very first line.
    """

    def __init__(self, log_dir: Path, max_retention_days: int = 30) -> None:
        """Open today's date-stamped log file inside `log_dir`.

        Args:
            log_dir: Directory where daily log files are stored.
            max_retention_days: Number of days to keep old log files.
        """
        self.log_dir = log_dir
        self.max_retention_days = max_retention_days
        self.current_date = datetime.now().strftime("%Y-%m-%d")
        target_file = self._build_path(self.current_date)
        super().__init__(filename=str(target_file), encoding="utf-8")

    def _build_path(self, date_str: str) -> Path:
        """Construct the log file path for a YYYY-MM-DD date string."""
        return self.log_dir / f"monitor_{date_str}.log"

    def emit(self, record: logging.LogRecord) -> None:
        """Switch to a new date-stamped file if midnight passed during `--loop`."""
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self.current_date:
            # Lock the handler before swapping the underlying file stream.
            self.acquire()
            try:
                if today != self.current_date:
                    self.close()
                    self.current_date = today
                    self.baseFilename = str(self._build_path(today).resolve())
                    self.stream = self._open()
                    cleanup_old_logs(self.log_dir, self.max_retention_days)
            finally:
                self.release()
        super().emit(record)


def cleanup_old_logs(log_dir: Path, max_retention_days: int) -> None:
    """Delete monitor log files older than the retention window.

    Args:
        log_dir: Directory containing ``monitor_*.log`` files.
        max_retention_days: Files modified more than this many days ago are deleted.
    """
    if not log_dir.exists() or max_retention_days <= 0:
        return

    cutoff = datetime.now() - timedelta(days=max_retention_days)
    for path in log_dir.glob("monitor*.log*"):
        if not path.is_file():
            continue
        try:
            if datetime.fromtimestamp(path.stat().st_mtime) < cutoff:
                path.unlink()
        except OSError:
            # Skip locked or concurrently rotated log files without aborting startup.
            continue


def setup_logger(
    log_dir: Path,
    log_level: str = "INFO",
    max_retention_days: int = 30,
    logger_name: str = "LxtMtxMonitor",
    reset_handlers: bool = False,
) -> logging.Logger:
    """Configure and return the application logger with console and daily file handlers.

    Args:
        log_dir: Directory where daily log files should be written.
        log_level: Minimum severity shown on the console (e.g., ``"INFO"``).
        max_retention_days: How many days of old log files to keep.
        logger_name: Python logger registry name.
        reset_handlers: If ``True``, close and recreate existing handlers (used in tests).

    Returns:
        Configured ``logging.Logger`` instance ready for ``log_event()``.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs(log_dir, max_retention_days)

    logger = logging.getLogger(logger_name)
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False

    # Avoid attaching duplicate handlers if `run_cycle()` is called repeatedly in `--loop`.
    if logger.handlers:
        if not reset_handlers:
            return logger
        # Close existing file descriptors cleanly before attaching new handlers.
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    # Only emit ANSI colors when stdout is an interactive terminal (not redirected to a file).
    use_color = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(ConsoleFormatter(use_color=use_color))
    logger.addHandler(console_handler)

    # Write DEBUG+ events to date-wise files even when console level is INFO.
    file_handler = DailyDateFileHandler(log_dir, max_retention_days=max_retention_days)
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(PlainFileFormatter())
    logger.addHandler(file_handler)

    return logger


def log_event(
    logger: logging.Logger | None,
    level: str,
    component: str,
    message: str,
) -> None:
    """Emit a component-tagged log record when a logger instance is provided.

    Args:
        logger: Active logger returned by :func:`setup_logger`, or ``None`` in tests.
        level: Severity name such as ``"INFO"``, ``"WARNING"``, or ``"ERROR"``.
        component: Short subsystem label printed in brackets (e.g., ``"SFTPMonitor"``).
        message: Human-readable log text.
    """
    if logger is None:
        return
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.log(numeric_level, message, extra={"component": component})
