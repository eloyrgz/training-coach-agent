"""Conservative alignment of structured planned steps and recorded intervals."""
import math
from functools import lru_cache


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _flatten(steps):
    result = []

    def visit(items, repeats=()):
        if not isinstance(items, list) or not items:
            raise ValueError("Workout steps are missing or invalid.")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Workout contains an invalid step.")
            if "steps" in item:
                reps = item.get("reps")
                if isinstance(reps, bool) or not isinstance(reps, int) or not 1 <= reps <= 100:
                    raise ValueError("Workout contains an invalid repeat count.")
                for rep in range(1, reps + 1):
                    visit(item["steps"], repeats + (rep,))
            else:
                result.append((item, repeats))
                if len(result) > 100:
                    raise ValueError("Workout has too many expanded steps to compare.")

    visit(steps)
    return result


def _duration(item):
    value = item.get("moving_time")
    if not _number(value) or value <= 0:
        value = item.get("elapsed_time")
    return value if _number(value) and value > 0 else None


def _target(step, detail):
    fields = ("hr", "heart_rate", "pace", "power", "effort", "rpe", "maxeffort")
    targets = {field: step[field] for field in fields if step.get(field) is not None}
    hr = step.get("hr") or step.get("heart_rate")
    bounds = None
    if isinstance(hr, dict) and hr.get("units") == "hr_zone":
        zone = hr.get("value")
        zones = detail.get("icu_hr_zones")
        if (isinstance(zone, int) and not isinstance(zone, bool) and zone > 0
                and isinstance(zones, list) and zone <= len(zones)
                and _number(zones[zone - 1])
                and (zone == 1 or _number(zones[zone - 2]))):
            lower = zones[zone - 2] if zone > 1 else 0
            if lower < zones[zone - 1]:
                bounds = {"lower_bpm": lower, "upper_bpm": zones[zone - 1]}
    return targets, bounds


def _observed(segments, streams, bounds, metric="heart_rate_bpm"):
    """Use time-weighted samples only when interval indices and coverage are reliable."""
    time = streams.get("time") or []
    stream_key, average_key = {
        "heart_rate_bpm": ("heartrate", "average_heartrate"),
        "speed_mps": ("velocity_smooth", "average_speed"),
        "power_watts": ("watts", "average_watts"),
    }[metric]
    values = streams.get(stream_key) or []
    total = sum(_duration(segment) or 0 for segment in segments)
    weighted = covered = in_zone = 0.0
    valid_indices = bool(segments)
    last_end = -1
    for segment in segments:
        start, end = segment.get("start_index"), segment.get("end_index")
        if (isinstance(start, bool) or isinstance(end, bool) or not isinstance(start, int)
                or not isinstance(end, int) or start < 0 or end <= start
                or start < last_end or end >= len(time) or end >= len(values)):
            valid_indices = False
            break
        last_end = end
        for i in range(start, end):
            if not (_number(time[i]) and _number(time[i + 1]) and _number(values[i])):
                continue
            dt = time[i + 1] - time[i]
            if not 0 < dt <= 5:
                continue
            covered += dt
            weighted += values[i] * dt
            if bounds and bounds["lower_bpm"] <= values[i] < bounds["upper_bpm"]:
                in_zone += dt
    if valid_indices and total and 0.9 * total <= covered <= 1.1 * total:
        return {
            "metric": metric, "average": round(weighted / covered, 1),
            "source": "stream", "covered_seconds": round(covered, 1),
            "time_in_zone_seconds": round(in_zone, 1) if bounds else None,
        }
    weighted = covered = 0.0
    for segment in segments:
        duration, value = _duration(segment), segment.get(average_key)
        if duration and _number(value):
            covered += duration
            weighted += duration * value
    if total and covered >= 0.9 * total:
        return {"metric": metric, "average": round(weighted / covered, 1),
                "source": "interval_averages", "covered_seconds": round(covered, 1),
                "time_in_zone_seconds": None}
    return None


def compare_steps(workout_doc, intervals, streams, detail):
    """Return ordered heuristic matches, preserving alternative-match uncertainty."""
    try:
        steps = _flatten(workout_doc.get("steps") if isinstance(workout_doc, dict) else None)
    except ValueError as error:
        return {"status": "unavailable", "reason": str(error), "steps": [], "extra_segments": []}
    segments = intervals.get("icu_intervals") if isinstance(intervals, dict) else None
    if not isinstance(segments, list) or not segments:
        return {"status": "unavailable", "reason": "Recorded intervals are unavailable.",
                "steps": [], "extra_segments": []}
    if len(segments) > 100 or any(not isinstance(s, dict) or not _duration(s) for s in segments):
        return {"status": "unavailable", "reason": "Recorded intervals have invalid durations or exceed the comparison limit.",
                "steps": [], "extra_segments": []}
    n, m = len(steps), len(segments)
    targets = [_target(step, detail) for step, _ in steps]

    @lru_cache(maxsize=None)
    def edges(i, j):
        result = []
        if i < n:
            result.append((i + 1, j, 1.5, "missing"))
        if j < m:
            result.append((i, j + 1, 1.5, "extra"))
        if i == n or j == m:
            return result
        step = steps[i][0]
        expected = step.get("duration")
        if (not _number(expected) or expected <= 0 or step.get("distance") is not None
                or step.get("optional") or step.get("until_lap_press")
                or "press lap" in str(step.get("text", "")).lower()):
            expected = None
        elapsed = hr_elapsed = hr_total = 0
        bounds = targets[i][1]
        for end in range(j + 1, m + 1):
            segment = segments[end - 1]
            duration = _duration(segment)
            elapsed += duration
            hr_value = segment.get("average_heartrate")
            if _number(hr_value):
                hr_elapsed += duration
                hr_total += duration * hr_value
            if expected and elapsed > expected * 2.5 and end > j + 1:
                break
            cost = min(abs(elapsed - expected) / expected, 2.0) if expected else 0.9
            if bounds and hr_elapsed >= 0.9 * elapsed:
                avg = hr_total / hr_elapsed
                if avg < bounds["lower_bpm"]:
                    cost += min((bounds["lower_bpm"] - avg) / 20, 1.2)
                elif avg >= bounds["upper_bpm"]:
                    cost += min((avg - bounds["upper_bpm"]) / 20, 1.2)
            result.append((i + 1, end, cost, "match"))
        return result

    inf = float("inf")
    forward = [[inf] * (m + 1) for _ in range(n + 1)]
    back = [[inf] * (m + 1) for _ in range(n + 1)]
    previous = {}
    forward[0][0] = 0
    for i in range(n + 1):
        for j in range(m + 1):
            for ni, nj, cost, kind in edges(i, j):
                value = forward[i][j] + cost
                if value < forward[ni][nj]:
                    forward[ni][nj] = value
                    previous[ni, nj] = (i, j, kind)
    back[n][m] = 0
    for i in range(n, -1, -1):
        for j in range(m, -1, -1):
            for ni, nj, cost, _ in edges(i, j):
                back[i][j] = min(back[i][j], cost + back[ni][nj])
    alternatives = [set() for _ in steps]
    for i in range(n + 1):
        for j in range(m + 1):
            for ni, nj, cost, kind in edges(i, j):
                if kind != "extra" and forward[i][j] + cost + back[ni][nj] <= forward[n][m] + 0.25:
                    alternatives[i].add((j, nj) if kind == "match" else None)
    chosen = {}
    extras = []
    i, j = n, m
    while i or j:
        pi, pj, kind = previous[i, j]
        if kind == "extra":
            extras.append(pj)
        else:
            chosen[pi] = (pj, j) if kind == "match" else None
        i, j = pi, pj
    rows = []
    for index, (step, repeats) in enumerate(steps):
        match = chosen[index]
        selected = segments[match[0]:match[1]] if match else []
        targets_for_step, bounds = targets[index]
        metric = ("heart_rate_bpm" if "hr" in targets_for_step or "heart_rate" in targets_for_step
                  else "speed_mps" if "pace" in targets_for_step
                  else "power_watts" if "power" in targets_for_step else "heart_rate_bpm")
        observed = _observed(selected, streams, bounds, metric) if selected else None
        expected = step.get("duration")
        if (not _number(expected) or expected <= 0 or step.get("distance") is not None
                or step.get("optional") or step.get("until_lap_press")
                or "press lap" in str(step.get("text", "")).lower()):
            expected = None
        ambiguous = len(alternatives[index]) > 1 or expected is None
        rows.append({
            "step": index + 1, "name": step.get("text"), "repeat_path": list(repeats),
            "expected_duration_seconds": expected,
            "actual_duration_seconds": sum(_duration(s) for s in selected) if selected else None,
            "objective": targets_for_step or None, "zone_boundaries": bounds,
            "observed": observed, "segment_indices": list(range(match[0], match[1])) if match else [],
            "segments": [{"index": match[0] + offset, "interval": segment}
                         for offset, segment in enumerate(selected)] if match else [],
            "alternative_segment_indices": [
                list(range(alt[0], alt[1])) if alt else None
                for alt in sorted(alternatives[index], key=lambda alt: (-1, -1) if alt is None else alt)
                if alt != match
            ],
            "match_status": "ambiguous" if ambiguous else ("matched" if match else "missing"),
            "evaluation": "uncertain" if ambiguous else "not_evaluated",
            "evaluation_reason": ("Alternative alignments or unknown step duration."
                                  if ambiguous else "No matched segment." if not match else
                                  "No compliance threshold is defined; compare the measured values and coverage."),
        })
    return {"status": "available", "steps": rows,
            "extra_segments": [
                {"index": k, "interval": segments[k],
                 "match_status": "ambiguous" if any(
                     alt is not None and alt[0] <= k < alt[1]
                     for options in alternatives for alt in options
                 ) else "extra"}
                for k in reversed(extras)
            ],
            "note": "Segment indices are zero-based; alignment is heuristic, and interval labels alone are not used."}
