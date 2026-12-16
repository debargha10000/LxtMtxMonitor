"""Structured console and date-stamped daily file logging utilities."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from pathlib import Path
import sys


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


class DailyDateFileHandler(logging.FileHandler):
    """File handler that always writes to `monitor_YYYY-MM-DD.log` and rolls at midnight."""

    def __init__(self, log_dir: Path, max_retention_days: int = 30) -> None:
        """Open today's date-stamped log file inside `log_dir`."""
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
    """Delete monitor log files older than the retention window."""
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
    """Configure and return the application logger with console and daily file handlers."""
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
    """Emit a component-tagged log record when a logger instance is provided."""
    if logger is None:
        return
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.log(numeric_level, message, extra={"component": component})
