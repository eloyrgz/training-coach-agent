from datetime import datetime, timedelta, timezone

from operational_diagnostics import AlertState, diagnose_snapshot, redact_sensitive


def test_diagnosis_distinguishes_upstream_delay_from_technical_failure():
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    result = diagnose_snapshot({
        "activity": {
            "latest_activity_date": "2026-01-08",
            "latest_synced_at": now - timedelta(hours=50),
        },
        "wellness": {
            "latest_wellness_date": "2026-01-08",
            "latest_synced_at": now - timedelta(hours=2),
            "present_fields": ["steps", "resting_hr", "hrv"],
        },
        "notifications": {"failed": 0, "queued": 0, "processing": 0},
        "recaps": {"failed": 0},
        "webhook": {},
    }, now=now)
    by_name = {item["component"]: item for item in result["components"]}
    assert by_name["activities"]["status"] == "upstream_delay"
    assert by_name["wellness"]["status"] == "healthy"
    assert "hrv" not in by_name["wellness"]["missing_optional_fields"]


def test_missing_optional_wellness_fields_are_not_a_failure():
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    result = diagnose_snapshot({
        "activity": {"latest_activity_date": "2026-01-10", "latest_synced_at": now},
        "wellness": {
            "latest_wellness_date": "2026-01-10",
            "latest_synced_at": now,
            "present_fields": ["steps"],
        },
        "notifications": {},
        "recaps": {},
        "webhook": {},
    }, now=now)
    wellness = next(item for item in result["components"] if item["component"] == "wellness")
    assert wellness["status"] == "healthy"
    assert set(wellness["missing_optional_fields"]) == {"hrv", "sleep_quality", "spo2"}


def test_notification_failure_is_deduplicated_and_recovery_is_emitted_once():
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    failed = diagnose_snapshot({
        "activity": {"latest_activity_date": "2026-01-10", "latest_synced_at": now},
        "wellness": {"latest_wellness_date": "2026-01-10", "latest_synced_at": now, "present_fields": ["steps"]},
        "notifications": {"failed": 2, "last_error": "Bearer secret-token"},
        "recaps": {},
        "webhook": {},
    }, now=now)
    state = AlertState()
    first = state.reconcile(failed)
    second = state.reconcile(failed)
    assert len(first["alerts"]) == 1
    assert second["alerts"] == []

    recovered = diagnose_snapshot({
        "activity": {"latest_activity_date": "2026-01-10", "latest_synced_at": now},
        "wellness": {"latest_wellness_date": "2026-01-10", "latest_synced_at": now, "present_fields": ["steps"]},
        "notifications": {"failed": 0},
        "recaps": {},
        "webhook": {},
    }, now=now)
    recovery = state.reconcile(recovered)
    assert len(recovery["recoveries"]) == 1


def test_sent_confirmation_is_never_reported_as_delivery():
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    result = diagnose_snapshot({
        "activity": {"latest_activity_date": "2026-01-10", "latest_synced_at": now},
        "wellness": {"latest_wellness_date": "2026-01-10", "latest_synced_at": now, "present_fields": ["steps"]},
        "notifications": {"sent_confirmations": 3, "failed": 0},
        "recaps": {},
        "webhook": {},
    }, now=now)
    notification = next(item for item in result["components"] if item["component"] == "notifications")
    assert notification["sent_confirmations"] == 3
    assert notification["delivery"] == "not_confirmed"


def test_secret_redaction_is_bounded():
    redacted = redact_sensitive("postgresql://user:password@host/db Authorization: Bearer abc123")
    assert "[REDACTED]" in redacted
    assert "password" not in redacted
    assert "abc123" not in redacted
