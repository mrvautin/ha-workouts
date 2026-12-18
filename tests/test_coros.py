"""Coros: merging daily summaries and reporting MCP tool-call failures."""
from datetime import date
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_workouts.models import DailySummary
from custom_components.ha_workouts.sources.base import WorkoutSourceError
from custom_components.ha_workouts.sources.coros import CorosSource, _merge_daily_summaries
from custom_components.ha_workouts.sources.coros_mcp import CorosMcpClient, McpTokenSet
from custom_components.ha_workouts.sources.coros_mcp_parsers import (
    _parse_hours_minutes_to_seconds,
    parse_sleep_data,
)

DAY = date(2026, 12, 18)

# From Coros's published tool guide (coroslab/COROS-MCP, docs/en/tools.md).
SLEEP_TEXT = """Sleep Overview

2026-12-18
Sleep Score: 91
Daily Sleep: 8h 27min (incl. naps)
Main Sleep (asleep): 7h 57min
Deep Sleep Ratio: 27%
Light Sleep Ratio: 41%
REM Ratio: 31%
Awake Time: 5 min
Main Sleep Window: 2026-12-18 00:28 - 2026-12-18 08:30
Naps Total: 30 min
"""

# Layouts match live queryEvoLab responses; values are made up.
EVOLAB_TEXT = {
    "overview": "Fitness Assessment Overview\n====\n\nThreshold Pace: 5:10 /km\n",
    "recovery": (
        "Recovery Status\n====\n\nRecovery: 80%\nLevel: Fresh\n"
        "Estimated Full Recovery: 6h\n"
    ),
    "trainingLoad": (
        "Training Load Assessment\n====\n\n"
        "2026-12-18\nComment: Optimized\nShort-Term Load: 60\n"
        "Long-Term Load: 50\nLoad Ratio: 1.20\n\n"
        "2026-12-17\nComment: Optimized\nShort-Term Load: 55\n"
        "Long-Term Load: 50\nLoad Ratio: 1.10\n"
    ),
}


def test_merge_folds_new_values_onto_existing_summary():
    """Regression for #21: merging onto an existing summary crashed every poll."""
    base = DailySummary(
        source="coros", day=DAY, hrv_last_night_avg=50.0, hrv_weekly_avg=48.0
    )
    new = DailySummary(source="coros", day=DAY, steps=8000, hrv_last_night_avg=55.0)

    merged = _merge_daily_summaries(base, new, "coros", DAY)

    assert merged == DailySummary(
        source="coros",
        day=DAY,
        steps=8000,
        hrv_last_night_avg=55.0,
        hrv_weekly_avg=48.0,
    )


def test_merge_without_existing_summary_returns_new():
    new = DailySummary(source="coros", day=DAY, steps=8000)
    assert _merge_daily_summaries(None, new, "coros", DAY) is new


async def test_tool_call_failure_includes_json_rpc_error(monkeypatch):
    client = CorosMcpClient(session=None)
    error = {"code": -32602, "message": "Unknown tool: querySleepData"}
    monkeypatch.setattr(
        client,
        "_mcp_request",
        AsyncMock(side_effect=[{"result": {}}, {"jsonrpc": "2.0", "id": 2, "error": error}]),
    )
    tokens = McpTokenSet("access", "refresh", 0, "client")

    with pytest.raises(WorkoutSourceError, match="Unknown tool: querySleepData"):
        await client.async_call_tool(tokens, "querySleepData", {})


async def test_fetch_uses_current_tools_and_parses_them(hass, monkeypatch):
    source = CorosSource.__new__(CorosSource)
    source._mcp_tokens = McpTokenSet("access", "refresh", 0, "client")

    async def call_tool(name, args):
        if name == "queryEvoLab":
            return EVOLAB_TEXT[args["section"]]
        return {
            "querySleepOverview": SLEEP_TEXT,
            "queryDailyHealthData": "No daily health data found in the last 3 days.",
            "querySleepHrv": "No data found in the last 7 days.",
        }[name]

    monkeypatch.setattr(source, "_call_mcp_tool", call_tool)
    merged = None
    for summary in await source._fetch_mcp_daily_summaries(DAY):
        merged = _merge_daily_summaries(merged, summary, "coros", DAY)

    assert merged == DailySummary(
        source="coros",
        day=DAY,
        sleep_score=91,
        sleep_seconds=7 * 3600 + 57 * 60,
        recovery_percent=80,
        recovery_level="Fresh",
        recovery_estimated_full_hours=6.0,
        training_load_short_term=60.0,
        training_load_long_term=50.0,
    )
    fitness = await source._fetch_fitness_assessment()
    assert fitness.threshold_pace_seconds_per_km == 310


def test_no_sleep_data_is_not_an_error():
    assert parse_sleep_data("coros", DAY, "No sleep overview data found. (2026-12-18)") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [("7h 57min", 28620), ("8h", 28800), ("45 min", 2700), ("--", None), (None, None)],
)
def test_sleep_duration_formats(text, expected):
    assert _parse_hours_minutes_to_seconds(text) == expected
