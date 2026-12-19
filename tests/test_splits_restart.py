"""Saved splits must survive a restart."""
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts.activity_log import async_load_activities, async_save_activities
from custom_components.ha_workouts.const import DOMAIN
from custom_components.ha_workouts.models import Activity, ActivitySplit, ActivityType, WorkoutData
from custom_components.ha_workouts.sources.garmin import GarminSource


@pytest.mark.usefixtures("enable_custom_integrations", "recorder_mock")
async def test_single_lap_splits_are_not_downloaded_again(hass):
    """A ride without auto-lap has one lap covering its whole distance."""
    start = (dt_util.now() - timedelta(days=2)).replace(tzinfo=None, microsecond=0)
    lap = ActivitySplit(1, 20000.0, 3000.0, 3100.0, 20000.0, 3100.0)
    ride = Activity(
        "garmin", "1", ActivityType.CYCLING, start, 3000.0, distance_meters=20000.0, splits=[lap]
    )
    not_fetched = Activity("garmin", "2", ActivityType.CYCLING, start, 3000.0)
    await async_save_activities(hass, "garmin", {"1": ride, "2": not_fetched})

    entry = MockConfigEntry(
        domain=DOMAIN, data={"source_type": "garmin", "garmin_api_key": "key", "backfill_days": 30}
    )
    entry.add_to_hass(hass)
    with (
        # Skip the pauses that pace requests to Garmin.
        patch("custom_components.ha_workouts.activity_log.asyncio.sleep", AsyncMock()),
        patch.object(GarminSource, "async_authenticate", AsyncMock()),
        patch.object(GarminSource, "async_fetch", AsyncMock(return_value=WorkoutData())),
        patch.object(GarminSource, "async_fetch_activities_range", AsyncMock(return_value=[])),
        patch.object(GarminSource, "async_fetch_sleep_range", AsyncMock(return_value=[])),
        patch.object(GarminSource, "async_fetch_splits", AsyncMock(return_value=[])) as fetch,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        fetch.assert_awaited_once_with("2")
        assert (await async_load_activities(hass, "garmin"))["1"].splits == [lap]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
