"""Conservative comparisons of recorded activity summaries."""

import math
import re
from datetime import date


SUPPORTED_SPORTS = {"Run", "TrailRun", "Ride", "MountainBikeRide"}
INTERVAL_NAME = re.compile(r"\b(intervals?|series|intervalos?|fartlek|hiit)\b", re.IGNORECASE)


def validate_request(start_a, end_a, start_b, end_b, activity_type):
    try:
        dates = [date.fromisoformat(value) for value in (start_a, end_a, start_b, end_b)]
    except (TypeError, ValueError):
        raise ValueError("Dates must be YYYY-MM-DD.") from None
    if any(value != parsed.isoformat() for value, parsed in zip((start_a, end_a, start_b, end_b), dates)):
        raise ValueError("Dates must be YYYY-MM-DD.")
    a, ae, b, be = dates
    if a > ae or b > be:
        raise ValueError("Each start date must be on or before its end date.")
    if a <= be and b <= ae:
        raise ValueError("Periods must not overlap.")
    if (ae - a).days > 365 or (be - b).days > 365:
        raise ValueError("Each period must be at most 366 days.")
    if activity_type not in SUPPORTED_SPORTS:
        raise ValueError("activity_type must be Run, TrailRun, Ride, or MountainBikeRide.")


def _number(value, *, zero=False):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and (number >= 0 if zero else number > 0) else None


def _prepare(row):
    record = {
        "activity_id": row["activity_id"],
        "date": row["activity_date"],
        "name": row["activity_name"],
        "activity_type": row["activity_type"],
        "activity_source": row.get("activity_source"),
        "recording_device": row.get("recording_device"),
        "power_meter_name": row.get("power_meter_name"),
        "hr_source_quality": "unknown",
    }
    reasons = []
    if INTERVAL_NAME.search(row.get("activity_name") or ""):
        reasons.append("Activity name indicates intervals; steady effort is not established.")
    values = {}
    for field in ("moving_time_seconds", "distance_meters", "average_speed_mps", "average_hr", "elevation_gain_meters"):
        values[field] = _number(row.get(field), zero=field == "elevation_gain_meters")
        if values[field] is None:
            reasons.append(f"Missing or invalid {field}.")
    for field in (
        "average_power_watts", "weighted_average_power_watts", "average_cadence",
        "average_stride_meters", "intensity_pct", "trimp", "hr_recovery_60s_bpm",
        "lthr_bpm", "total_elevation_loss_meters", "max_hr_bpm", "icu_load",
    ):
        values[field] = _number(row.get(field), zero=True)
    values["cadence_unit"] = row.get("cadence_unit")
    values["zone_context"] = row.get("zone_context")
    values["metric_quality"] = row.get("quality_flags")
    values["metric_provenance"] = row.get("provenance")
    if reasons:
        return record, None, reasons
    values["elevation_m_per_km"] = values["elevation_gain_meters"] * 1000 / values["distance_meters"]
    return record, values, []


def compare_activity_summaries(rows_a, rows_b, start_a, end_a, start_b, end_b, activity_type):
    """Match summary-level candidates, not verified equivalent workouts."""
    validate_request(start_a, end_a, start_b, end_b, activity_type)
    periods = []
    candidates = []
    for rows in (rows_a, rows_b):
        eligible, excluded = [], []
        for row in rows:
            record, values, reasons = _prepare(row)
            if row.get("activity_type") != activity_type:
                reasons.append("Sport does not match the requested activity type.")
            if reasons:
                excluded.append({**record, "reasons": reasons})
            else:
                eligible.append((record, values))
        candidates.append(eligible)
        periods.append({"included": [], "excluded": excluded})

    edges = []
    for i, (_, a) in enumerate(candidates[0]):
        for j, (_, b) in enumerate(candidates[1]):
            duration_diff = abs(a["moving_time_seconds"] - b["moving_time_seconds"]) / max(
                a["moving_time_seconds"], b["moving_time_seconds"]
            )
            hr_diff = abs(a["average_hr"] - b["average_hr"])
            elevation_diff = abs(a["elevation_m_per_km"] - b["elevation_m_per_km"])
            if duration_diff <= 0.20 and hr_diff <= 5 and elevation_diff <= 10:
                edges.append((duration_diff / 0.20 + hr_diff / 5 + elevation_diff / 10, i, j))

    used_a, used_b, pairs = set(), set(), []
    for _, i, j in sorted(edges):
        if i in used_a or j in used_b:
            continue
        used_a.add(i)
        used_b.add(j)
        record_a, a = candidates[0][i]
        record_b, b = candidates[1][j]
        periods[0]["included"].append({**record_a, "reason": "Matched candidate; HR source quality unknown."})
        periods[1]["included"].append({**record_b, "reason": "Matched candidate; HR source quality unknown."})
        efficiency_a = a["average_speed_mps"] / a["average_hr"]
        efficiency_b = b["average_speed_mps"] / b["average_hr"]
        pairs.append({
            "activity_id_a": record_a["activity_id"],
            "activity_id_b": record_b["activity_id"],
            "duration_seconds": [a["moving_time_seconds"], b["moving_time_seconds"]],
            "average_hr_bpm": [a["average_hr"], b["average_hr"]],
            "elevation_gain_m_per_km": [round(a["elevation_m_per_km"], 2), round(b["elevation_m_per_km"], 2)],
            "average_speed_mps": [a["average_speed_mps"], b["average_speed_mps"]],
            "speed_change_pct": round(100 * (b["average_speed_mps"] / a["average_speed_mps"] - 1), 2),
            "speed_per_hr_mps_per_bpm": [round(efficiency_a, 5), round(efficiency_b, 5)],
            "speed_per_hr_change_pct": round(100 * (efficiency_b / efficiency_a - 1), 2),
            "summary_metrics": {
                field: [a[field], b[field]]
                for field in (
                    "average_power_watts", "weighted_average_power_watts",
                    "average_cadence", "cadence_unit", "average_stride_meters", "intensity_pct",
                    "lthr_bpm", "trimp", "hr_recovery_60s_bpm", "total_elevation_loss_meters",
                    "max_hr_bpm", "icu_load", "zone_context", "metric_quality",
                    "metric_provenance",
                )
                if a.get(field) is not None and b.get(field) is not None
            },
        })
    for index, used in enumerate((used_a, used_b)):
        for i, (record, _) in enumerate(candidates[index]):
            if i not in used:
                periods[index]["excluded"].append({
                    **record, "reasons": ["No unused candidate met the matching thresholds."]
                })
    for period in periods:
        period["included_count"] = len(period["included"])
        period["excluded_count"] = len(period["excluded"])

    return {
        "activity_type": activity_type,
        "period_a": {"start": start_a, "end": end_a, **periods[0]},
        "period_b": {"start": start_b, "end": end_b, **periods[1]},
        "matching": "Same sport; moving duration within 20% of the longer session, average HR within 5 bpm, and elevation gain per km within 10 m/km. Closest candidates matched once each.",
        "pair_count": len(pairs),
        "pairs": pairs,
        "observed_mean_speed_change_pct": round(sum(p["speed_change_pct"] for p in pairs) / len(pairs), 2) if pairs else None,
        "observed_mean_speed_per_hr_change_pct": round(sum(p["speed_per_hr_change_pct"] for p in pairs) / len(pairs), 2) if pairs else None,
        "interpretation": "Descriptive candidate comparisons only; insufficient evidence for a conclusive improvement or causal explanation.",
        "limitations": [
            "HR sensor source and reliability are unknown, even when a recording device is recorded.",
            "Workout type and intervals are not stored; name-based interval exclusions are incomplete.",
            "Sport type does not establish road surface, route, gradient profile, weather, or repeated routes.",
            "Average speed per HR is a rough descriptive proxy, not a validated aerobic efficiency measure; HR is only approximately matched.",
            "Historical cadence, comparable external effort, HR drift and aerobic decoupling are unavailable from stored summaries.",
            "Candidate matches are heuristic and can be affected by duration, terrain, intensity, conditions and selection bias.",
        ],
    }
