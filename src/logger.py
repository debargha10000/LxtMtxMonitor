"""Structured console and daily rotating file logging utilities."""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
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
        """Initialize the formatter and enable or disable ANSI colors."""
        super().__init__()
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record with timestamp, severity badge, and component name."""
        timestamp = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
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


def cleanup_old_logs(log_dir: Path, max_retention_days: int) -> None:
    """Delete rotated monitor log files older than the retention window."""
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
    """Configure and return the application logger with console and file handlers."""
    log_dir.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs(log_dir, max_retention_days)

    logger = logging.getLogger(logger_name)
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False

    if logger.handlers:
        if not reset_handlers:
            return logger
        # Close existing file descriptors cleanly before attaching new handlers.
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    use_color = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(ConsoleFormatter(use_color=use_color))
    logger.addHandler(console_handler)

    # Write DEBUG+ events to disk even when console level is INFO for troubleshooting.
    log_file = log_dir / "monitor.log"
    file_handler = TimedRotatingFileHandler(
        filename=str(log_file),
        when="midnight",
        interval=1,
        backupCount=max_retention_days,
        encoding="utf-8",
    )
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
    """Emit a component-tagged log record when a logger instance is provided."""
    if logger is None:
        return
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.log(numeric_level, message, extra={"component": component})
