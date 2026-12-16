"""Alert routing, deduplication, throttling, and recovery notification package."""

from src.alerting.alert_manager import AlertManager

__all__ = ["AlertManager"]
