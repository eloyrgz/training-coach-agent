"""Local MCP interface for the running workout library."""

from typing import Optional

from mcp.server.fastmcp import FastMCP

import plan_tools
import operational_diagnostics
from coach_tools import memory


server = FastMCP("Training Coach")


@server.tool()
def search_notes(
    query: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    note_type: Optional[str] = None,
    activity_id: Optional[str] = None,
    limit: int = 10,
) -> dict:
    """Search dated notes with optional inclusive dates, type and exact activity ID.

    Reports semantic or literal text mode and its coverage limitations.
    """
    from agent_memory import SupabaseAgentMemory

    memory = SupabaseAgentMemory()
    try:
        return memory.search_notes(query, start_date, end_date, note_type, activity_id, limit)
    finally:
        memory.close()


@server.tool()
def compare_longitudinal_performance(
    start_a: str, end_a: str, start_b: str, end_b: str, activity_type: str
) -> dict:
    """Compare candidate sessions across two inclusive, non-overlapping periods.

    Dates are YYYY-MM-DD. Sport must be Run, TrailRun, Ride or MountainBikeRide.
    HR quality and workout type are unknown; results are descriptive, not proof.
    """
    from coach_tools import compare_longitudinal_performance as performance_tool

    return performance_tool.invoke({
        "start_a": start_a, "end_a": end_a, "start_b": start_b,
        "end_b": end_b, "activity_type": activity_type,
    })


@server.tool()
def get_operational_diagnostics() -> dict:
    """Read local sync, wellness, webhook, and notification health without upstream calls."""
    snapshot = memory.get_operational_diagnostics_snapshot()
    return operational_diagnostics.diagnose_snapshot(snapshot)


@server.tool()
def query_wellness(
    start_date: str,
    end_date: str,
    metrics: Optional[list[str]] = None,
    group_by: str = "day",
) -> dict:
    """Query daily wellness and null-aware summaries by day, week, or month.

    Dates are inclusive YYYY-MM-DD. Metrics may include weight_kg, steps,
    resting_hr, sleep_seconds, sleep_score, avg_sleep_hr, sleep_quality,
    hrv (rMSSD, ms), and spo2 (percent); omitted metrics select all.
    """
    from coach_tools import query_wellness as wellness_tool

    return wellness_tool.invoke({
        "start_date": start_date,
        "end_date": end_date,
        "metrics": metrics,
        "group_by": group_by,
    })


@server.tool()
def search_running_workouts(
    query: str = "",
    workout_type: Optional[str] = None,
    duration_max: Optional[float] = None,
    limit: int = 10,
) -> list:
    """Find running workouts and return their Intervals.icu IDs."""
    return plan_tools.search_running_workouts.invoke({
        "query": query,
        "workout_type": workout_type,
        "duration_max": duration_max,
        "limit": limit,
    })


@server.tool()
def get_running_workout_details(intervals_workout_id: int | str) -> dict:
    """Retrieve ordered running workout steps using an ID returned by search."""
    return plan_tools.get_running_workout_details.invoke({
        "intervals_workout_id": intervals_workout_id,
    })


if __name__ == "__main__":
    server.run(transport="stdio")
