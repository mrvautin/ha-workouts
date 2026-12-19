"""The background job that downloads splits for past activities."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ha_workouts.activity_log import (
    async_backfill_activity_splits,
    async_load_activities,
    async_save_activities,
)
from custom_components.ha_workouts.backfill_progress import BackfillProgress
from custom_components.ha_workouts.const import (
    SPLITS_BACKFILL_BACKOFF_SECONDS as BACKOFF,
)
from custom_components.ha_workouts.const import (
    SPLITS_BACKFILL_PAUSE_SECONDS as PAUSE,
)
from custom_components.ha_workouts.models import Activity, ActivityType
from custom_components.ha_workouts.sources.base import (
    WorkoutSourceError,
    WorkoutSourceRateLimitedError,
    WorkoutSourceReauthRequiredError,
)

DOWN = WorkoutSourceError("504 Gateway Timeout")


async def _run(hass, count, failures):
    """Import splits for activities "1" (newest) to count, with these errors per activity in turn."""
    now = dt_util.now().replace(tzinfo=None, microsecond=0)
    activities = {
        str(n): Activity("garmin", str(n), ActivityType.CYCLING, now - timedelta(days=n), 60.0)
        for n in range(1, count + 1)
    }
    await async_save_activities(hass, "garmin", activities)
    asked = []

    async def fetch(source_id):
        asked.append(source_id)
        if failures.get(source_id):
            raise failures[source_id].pop(0)
        return []

    progress = BackfillProgress()
    states = []
    progress.listeners.append(lambda: states.append(progress.state))
    source = AsyncMock(async_fetch_splits=fetch)
    with patch(
        "custom_components.ha_workouts.activity_log.asyncio.sleep", AsyncMock()
    ) as sleep:
        await async_backfill_activity_splits(hass, "garmin", source, 30, progress, asyncio.Lock())
    saved = await async_load_activities(hass, "garmin")
    missing = [source_id for source_id, a in saved.items() if a.splits is None]
    return asked, missing, [call.args[0] for call in sleep.await_args_list], progress, states


@pytest.mark.parametrize("error", [DOWN, TimeoutError(), ValueError("unreadable file")])
async def test_one_failure_does_not_stop_the_rest(hass, error):
    asked, missing, pauses, progress, states = await _run(hass, 3, {"2": [error]})
    assert asked == ["1", "2", "3", "2"]
    assert missing == []
    assert pauses == [PAUSE] * 3
    assert progress.state == "complete"
    assert progress.days_imported_this_run == 3
    assert progress.oldest_day_imported == dt_util.now().date() - timedelta(days=3)
    assert "backing_off" not in states


async def test_an_activity_that_keeps_failing_is_left_for_next_time(hass):
    asked, missing, _, progress, _ = await _run(hass, 3, {"2": [DOWN, DOWN]})
    assert asked == ["1", "2", "3", "2"]
    assert missing == ["2"]
    assert progress.state == "complete"
    assert progress.days_imported_this_run == 2


async def test_rate_limiting_waits_longer(hass):
    asked, missing, pauses, _, states = await _run(
        hass, 2, {"1": [WorkoutSourceRateLimitedError("429")]}
    )
    assert asked == ["1", "2", "1"]
    assert missing == []
    assert pauses == [BACKOFF, PAUSE]
    assert states[:3] == ["running", "backing_off", "running"]


async def test_an_outage_waits_longer_until_it_recovers(hass):
    failures = {str(n): [DOWN] for n in range(1, 5)}
    asked, missing, pauses, progress, _ = await _run(hass, 5, failures)
    assert asked == ["1", "2", "3", "4", "5", "1", "2", "3", "4"]
    assert missing == []
    assert pauses == [PAUSE, PAUSE, BACKOFF, BACKOFF, PAUSE, PAUSE, PAUSE, PAUSE]
    assert progress.state == "complete"


async def test_a_rejected_key_stops_the_import(hass):
    asked, missing, _, progress, _ = await _run(
        hass, 3, {"2": [WorkoutSourceReauthRequiredError("bad key")]}
    )
    assert asked == ["1", "2"]
    assert missing == ["2", "3"]
    assert progress.state == "error"
