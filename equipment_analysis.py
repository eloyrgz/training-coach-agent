"""Descriptive equipment summaries; these are not causal or diagnostic."""


def _statistics(rows):
    scores = [row["discomfort"] for row in rows if row["discomfort"] is not None]
    distances = [float(row["distance_meters"]) for row in rows if row["distance_meters"] is not None]
    durations = [float(row["moving_time_seconds"]) for row in rows if row["moving_time_seconds"] is not None]
    return {
        "activities": len(rows),
        "distance_meters": sum(distances) if distances else None,
        "distance_observations": len(distances),
        "moving_time_seconds": sum(durations) if durations else None,
        "duration_observations": len(durations),
        "discomfort_observations": len(scores),
        "no_discomfort_observations": sum(score == 0 for score in scores),
        "mean_discomfort": round(sum(scores) / len(scores), 2) if scores else None,
    }


def summarize_equipment(equipment, activities):
    summaries = []
    for item in equipment:
        rows = [row for row in activities if row["equipment_id"] == item["id"]]
        breakdowns = {}
        for dimension in ("terrain", "duration", "intensity"):
            groups = {}
            for row in rows:
                if dimension == "duration":
                    duration = row["moving_time_seconds"]
                    value = ("unknown" if duration is None else
                             "<30 min" if duration < 1800 else
                             "30-<60 min" if duration < 3600 else ">=60 min")
                else:
                    value = row[dimension] or "unknown"
                groups.setdefault(value, []).append(row)
            breakdowns[dimension] = [
                {"group": key, **_statistics(group)}
                for key, group in sorted(groups.items())
            ]
        summaries.append({
            **item, **_statistics(rows), "breakdowns": breakdowns,
            "activities_detail": rows,
        })
    return {
        "equipment": summaries,
        "limitations": (
            "Descriptive associations only, not causation or diagnosis. "
            "Assignments and feedback may be missing; upstream defaults can be wrong. "
            "Distance and time cover only assigned, synced, non-deleted activities. "
            "Compare sample sizes and consider terrain, duration, intensity, training load, "
            "existing symptoms and other confounders. Missing discomfort is not zero."
        ),
    }
