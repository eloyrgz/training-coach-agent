"""Normalize compact activity metrics already returned by Intervals.icu."""

import math


DERIVED_METRIC_VERSION = 1
FOOT_SPORTS = {"Run", "TrailRun", "VirtualRun", "Walk", "Hike"}
CYCLING_SPORTS = {
    "Ride", "VirtualRide", "MountainBikeRide", "GravelRide", "EBikeRide",
    "EMountainBikeRide", "TrackRide", "Handcycle", "Cyclocross", "Velomobile",
}


def _finite_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _zones(boundaries, times):
    boundaries = boundaries if isinstance(boundaries, list) else []
    times = times if isinstance(times, list) else []
    if not boundaries and not times:
        return None
    count = max(len(boundaries), len(times))
    return [
        {
            "zone": f"Z{index + 1}",
            "seconds": _finite_number(times[index]) if index < len(times) else None,
            "upper_boundary": _finite_number(boundaries[index]) if index < len(boundaries) else None,
        }
        for index in range(count)
    ]


def extract_coaching_metrics(activity, source="activity_summary"):
    """Return normalized summary metrics, preserving unknown data as null."""
    if not isinstance(activity, dict):
        raise ValueError("Activity metrics must come from an object.")

    sport = activity.get("type")
    cadence = _finite_number(activity.get("average_cadence"))
    cadence_unit = None
    if sport in FOOT_SPORTS:
        if cadence is not None:
            cadence *= 2
            cadence_unit = "steps_per_minute"
    elif sport in CYCLING_SPORTS and cadence is not None:
        cadence_unit = "revolutions_per_minute"
    else:
        cadence = None

    hrr = activity.get("icu_hrr")
    hr_recovery = _finite_number(hrr.get("hrr")) if isinstance(hrr, dict) else None
    heart_rate_zones = _zones(activity.get("icu_hr_zones"), activity.get("icu_hr_zone_times"))
    pace_zones = (
        _zones(activity.get("pace_zones"), activity.get("pace_zone_times"))
        if sport in FOOT_SPORTS else None
    )
    power_zones = _zones(activity.get("icu_power_zones"), None)

    source_fields = [
        field for field in (
            "icu_average_watts", "icu_weighted_avg_watts", "average_cadence",
            "average_stride", "lthr", "source", "device_name", "power_meter",
            "has_heartrate", "device_watts",
            "icu_intensity", "trimp", "icu_hrr", "icu_hr_zones",
            "icu_hr_zone_times", "pace_zones", "pace_zone_times",
            "icu_power_zones",
        )
        if field in activity
    ]
    return {
        "average_power_watts": _finite_number(activity.get("icu_average_watts")),
        "weighted_average_power_watts": _finite_number(activity.get("icu_weighted_avg_watts")),
        "average_cadence": cadence,
        "cadence_unit": cadence_unit,
        "average_stride_meters": _finite_number(activity.get("average_stride"))
        if sport in FOOT_SPORTS else None,
        "lthr_bpm": _finite_number(activity.get("lthr")),
        "activity_source": activity.get("source") if isinstance(activity.get("source"), str) else None,
        "power_meter_name": activity.get("power_meter") if isinstance(activity.get("power_meter"), str) else None,
        "intensity_pct": _finite_number(activity.get("icu_intensity")),
        "trimp": _finite_number(activity.get("trimp")),
        "hr_recovery_60s_bpm": hr_recovery,
        "zone_context": {
            "heart_rate": heart_rate_zones,
            "pace": pace_zones,
            "power": power_zones,
        },
        "derived_metric_version": DERIVED_METRIC_VERSION,
        "provenance": {
            "endpoint": "activity_summary" if source == "activity_summary" else "activity_detail",
            "source_fields": source_fields,
        },
        "quality_flags": {
            "heart_rate_source": "unknown",
            "heart_rate_sensor_reliability": "unknown",
            "heart_rate_available": (
                activity.get("has_heartrate")
                if isinstance(activity.get("has_heartrate"), bool) else None
            ),
            "power_reported_by_device": (
                activity.get("device_watts")
                if isinstance(activity.get("device_watts"), bool) else None
            ),
            "heart_rate_zones_available": heart_rate_zones is not None,
            "pace_zones_available": pace_zones is not None,
            "power_zones_available": power_zones is not None,
            "power_zone_times_available": None,
        },
    }
