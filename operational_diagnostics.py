"""Read-only operational diagnosis for training data and notifications."""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Iterable, Mapping


_SENSITIVE_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~-]+"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[=:]\s*[^\s,;]+"),
    re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^:/\s]+:[^@\s]+@", re.I),
    re.compile(r"https?://[^/\s]+:[^@\s]+@", re.I),
)


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
        return value if value >= 0 else default
    except (TypeError, ValueError):
        return default


def thresholds_from_env() -> dict[str, float]:
    return {
        "activity_delay_hours": _env_float("OPERATIONAL_ACTIVITY_DELAY_HOURS", 36),
        "wellness_delay_hours": _env_float("OPERATIONAL_WELLNESS_DELAY_HOURS", 36),
        "notification_failed_threshold": _env_float(
            "OPERATIONAL_NOTIFICATION_FAILED_THRESHOLD", 2
        ),
        "stale_processing_minutes": _env_float(
            "OPERATIONAL_STALE_PROCESSING_MINUTES", 10
        ),
    }


def redact_sensitive(value: object) -> str:
    text = "" if value is None else str(value)
    for pattern in _SENSITIVE_PATTERNS:
        text = pattern.sub(r"\1[REDACTED]" if pattern.pattern.startswith(
            "(?i)(bearer"
        ) else "[REDACTED]", text)
    return text[:500]


def _age_hours(now: datetime, timestamp: datetime | None) -> float | None:
    if timestamp is None:
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    now = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return max(0.0, (now - timestamp).total_seconds() / 3600)


def diagnose_snapshot(
    snapshot: Mapping[str, object],
    now: datetime | None = None,
    thresholds: Mapping[str, float] | None = None,
) -> dict:
    """Turn a DB snapshot into bounded, evidence-based component diagnoses."""
    now = now or datetime.now(timezone.utc)
    limits = dict(thresholds_from_env() if thresholds is None else thresholds)
    components: list[dict] = []

    activity = snapshot.get("activity") or {}
    wellness = snapshot.get("wellness") or {}
    notifications = snapshot.get("notifications") or {}
    recaps = snapshot.get("recaps") or {}
    webhook = snapshot.get("webhook") or {}

    activity_synced_at = activity.get("latest_synced_at")
    activity_age = _age_hours(now, activity_synced_at)
    if activity.get("technical_error"):
        activity_status = "technical_failure"
        cause = "Activity database diagnostics could not be read"
    elif activity.get("latest_activity_date") is None:
        activity_status = "absent_normal_activity"
        cause = "No valid activity record is currently available"
    elif activity_age is not None and activity_age > limits["activity_delay_hours"]:
        activity_status = "upstream_delay"
        cause = "No valid activity synchronization change within the configured delay threshold"
    else:
        activity_status = "healthy"
        cause = "Valid activity data is within the freshness threshold"
    components.append({
        "component": "activities",
        "status": activity_status,
        "cause": cause,
        "last_valid_data": activity.get("latest_activity_date"),
        "last_synced_at": activity_synced_at,
        "age_hours": round(activity_age, 2) if activity_age is not None else None,
    })

    wellness_synced_at = wellness.get("latest_synced_at")
    wellness_age = _age_hours(now, wellness_synced_at)
    present_fields = wellness.get("present_fields") or []
    optional_fields = {"hrv", "sleep_quality", "spo2"}
    missing_optional = sorted(set(present_fields) & optional_fields)
    if wellness.get("technical_error"):
        wellness_status = "technical_failure"
        wellness_cause = "Wellness database diagnostics could not be read"
    elif wellness_synced_at is None:
        wellness_status = "absent_normal_activity"
        wellness_cause = "No wellness record is currently available"
    elif wellness_age is not None and wellness_age > limits["wellness_delay_hours"]:
        wellness_status = "upstream_delay"
        wellness_cause = "No wellness synchronization change within the configured delay threshold"
    else:
        wellness_status = "healthy"
        wellness_cause = "Wellness synchronization is within the freshness threshold"
    components.append({
        "component": "wellness",
        "status": wellness_status,
        "cause": wellness_cause,
        "last_valid_data": wellness.get("latest_wellness_date"),
        "last_synced_at": wellness_synced_at,
        "last_metric_change_at": wellness.get("last_metric_change_at"),
        "age_hours": round(wellness_age, 2) if wellness_age is not None else None,
        "present_fields": present_fields,
        "missing_optional_fields": [
            name for name in sorted(optional_fields)
            if name not in present_fields
        ],
    })

    failed = int(notifications.get("failed", 0) or 0)
    processing = int(notifications.get("processing", 0) or 0)
    stale_processing = int(notifications.get("stale_processing", 0) or 0)
    queued = int(notifications.get("queued", 0) or 0)
    if (
        notifications.get("technical_error")
        or failed >= limits["notification_failed_threshold"]
        or stale_processing > 0
    ):
        notification_status = "technical_failure"
        notification_cause = "Persistent or stale notification processing requires recovery"
    elif failed > 0 or processing > 0 or queued > 0:
        notification_status = "recovering"
        notification_cause = "Notification queue is active or retrying"
    else:
        notification_status = "healthy"
        notification_cause = "No notification backlog or persistent failure is recorded"
    sent_confirmations = int(notifications.get("sent_confirmations", 0) or 0)
    components.append({
        "component": "notifications",
        "status": notification_status,
        "cause": notification_cause,
        "queued": queued,
        "processing": processing,
        "failed": failed,
        "stale_processing": stale_processing,
        "sent_confirmations": sent_confirmations,
        "delivery": "not_confirmed",
        "last_error": redact_sensitive(notifications.get("last_error")),
    })

    failed_recaps = int(recaps.get("failed", 0) or 0)
    components.append({
        "component": "weekly_recaps",
        "status": "technical_failure" if failed_recaps > 0 else "healthy",
        "cause": "Failed recap jobs require retry or recovery"
        if failed_recaps > 0 else "No failed recap jobs are recorded",
        "failed": failed_recaps,
        "sent": int(recaps.get("sent", 0) or 0),
        "delivery": "provider_send_only",
        "last_error": redact_sensitive(recaps.get("last_error")),
    })

    duplicates = int(webhook.get("duplicates", 0) or 0)
    ignored = int(webhook.get("ignored", 0) or 0)
    components.append({
        "component": "webhooks",
        "status": "healthy",
        "cause": "Webhook diagnostics are ledger-derived; no upstream activity call is made",
        "deduplicated_events": duplicates,
        "ignored_events": ignored,
    })

    overall = "healthy"
    for component in components:
        if component["status"] == "technical_failure":
            overall = "technical_failure"
            break
        if component["status"] in ("recovering", "upstream_delay", "absent_normal_activity"):
            overall = "attention"

    return {
        "generated_at": now.isoformat(),
        "overall": overall,
        "thresholds": {
            key: value for key, value in limits.items()
        },
        "components": components,
        "limitations": [
            "No live Intervals.icu account call is made.",
            "Telegram/email acceptance is not proof of end-user delivery.",
            "Missing optional wellness fields are not treated as technical failures.",
        ],
    }


class AlertState:
    """In-memory deduplication and recovery tracking for synthetic/proactive alerts."""

    def __init__(self) -> None:
        self._active: dict[str, dict] = {}

    def reconcile(self, diagnosis: Mapping[str, object]) -> dict:
        failed = [
            component["component"]
            for component in diagnosis.get("components", [])
            if component.get("status") == "technical_failure"
        ]
        active_now = set(failed)
        alerts = []
        recoveries = []

        for component in active_now:
            if component not in self._active:
                self._active[component] = {"alerted": True}
                alerts.append({
                    "type": "incident",
                    "component": component,
                    "state": "active",
                })

        for component in sorted(set(self._active) - active_now):
            recoveries.append({
                "type": "recovery",
                "component": component,
                "state": "recovered",
            })
            self._active.pop(component, None)

        return {"alerts": alerts, "recoveries": recoveries}
