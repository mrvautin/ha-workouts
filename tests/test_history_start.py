"""How far back the history import goes, and the date it reports."""
import asyncio
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.ha_workouts import statistics_import
from custom_components.ha_workouts.activity_log import (
    async_backfill_activity_splits,
    async_get_first_activity_day,
    async_load_activities,
    async_save_activities,
)
from custom_components.ha_workouts.backfill_progress import BackfillProgress
from custom_components.ha_workouts.models import Activity, ActivityType
from custom_components.ha_workouts.sources.base import WorkoutSourceReauthRequiredError

BEFORE_BREAK = date(2024, 1, 10)


def _activities(*days):
    return [
        Activity("garmin", str(d), ActivityType.RUNNING, datetime(d.year, d.month, d.day, 7), 60.0)
        for d in days
    ]


@pytest.fixture
def run_import(hass):
    """Import history as if today were the given day, with no statistics saved yet."""

    async def run(today, days, override=None, error=None):
        async def fetch(start, end):
            if error:
                raise error
            return _activities(*(d for d in days if start <= d <= end))

        source = AsyncMock(async_fetch_activities_range=fetch, backfill_chunk_pause_seconds=0)
        progress = BackfillProgress()
        now = datetime(today.year, today.month, today.day, 12)
        with (
            patch.object(statistics_import.dt_util, "now", return_value=now),
            patch.object(statistics_import, "_range_fully_covered", AsyncMock(return_value=False)),
            patch.object(statistics_import, "_rewrite_metric_series", AsyncMock()),
            patch.object(statistics_import.asyncio, "sleep", AsyncMock()),
        ):
            await statistics_import.async_backfill_activity_statistics(
                hass, "garmin", source, 0, progress, asyncio.Lock(), override
            )
        return progress

    return run


async def test_start_does_not_move_on_later_imports(hass, run_import):
    days = [BEFORE_BREAK, date(2024, 11, 5), date(2026, 1, 1)]
    boundaries = set()
    for offset in range(0, 200, 20):
        progress = await run_import(date(2026, 1, 2) + timedelta(days=offset), days)
        assert progress.state == "complete"
        boundaries.add(
            await statistics_import.async_get_earliest_known_activity_day(hass, "garmin")
        )
    assert len(boundaries) == 1
    assert await async_get_first_activity_day(hass, "garmin") == BEFORE_BREAK


@pytest.mark.parametrize("offset", range(0, 90, 15))
async def test_activities_before_a_long_break_are_found(hass, run_import, offset):
    today = date(2026, 1, 1) + timedelta(days=offset)
    await run_import(today, [BEFORE_BREAK, BEFORE_BREAK + timedelta(days=530), date(2025, 12, 31)])
    assert len(await async_load_activities(hass, "garmin")) == 3


async def test_chosen_start_date_is_reached_whatever_the_break(hass, run_import):
    first = date(2018, 5, 1)
    await run_import(date(2026, 1, 1), [first, date(2025, 12, 1)], override=first)
    assert await async_get_first_activity_day(hass, "garmin") == first


async def test_first_activity_day_without_activities(hass):
    assert await async_get_first_activity_day(hass, "garmin") is None


async def test_splits_target_is_the_oldest_waiting_activity(hass):
    done, waiting, newest = _activities(date(2024, 1, 1), date(2024, 6, 1), date(2025, 1, 1))
    done.splits = []
    await async_save_activities(hass, "garmin", {a.source_id: a for a in (done, waiting, newest)})
    progress = BackfillProgress()
    source = AsyncMock(async_fetch_splits=AsyncMock(return_value=[]))
    with patch("custom_components.ha_workouts.activity_log.asyncio.sleep", AsyncMock()):
        await async_backfill_activity_splits(hass, "garmin", source, 0, progress, asyncio.Lock())
    assert progress.target_day == date(2024, 6, 1)


async def test_rejected_key_is_a_short_message(hass, run_import, caplog):
    error = WorkoutSourceReauthRequiredError("key rejected")
    assert (await run_import(date(2026, 1, 1), [], error=error)).state == "error"
    await async_save_activities(
        hass, "garmin", {a.source_id: a for a in _activities(date(2025, 1, 1))}
    )
    progress = BackfillProgress()
    source = AsyncMock(async_fetch_splits=AsyncMock(side_effect=error))
    await async_backfill_activity_splits(hass, "garmin", source, 0, progress, asyncio.Lock())
    assert progress.state == "error"
    assert "Traceback" not in caplog.text
    assert caplog.text.count("sign-in details were rejected") == 2
