"""Sensors must come back after the entry is reloaded, even during an import."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts.config_flow import _credential_unique_id
from custom_components.ha_workouts.const import DOMAIN
from custom_components.ha_workouts.models import WorkoutData
from custom_components.ha_workouts.sources.garmin import GarminSource

pytestmark = pytest.mark.usefixtures("recorder_mock")

SENSORS = ("sensor.garmin_cycling_distance_km", "sensor.garmin_running_yeartd")


@pytest.fixture
def garmin():
    """A Garmin account with no activities. Yields the history request's mock."""
    with (
        patch("custom_components.ha_workouts.statistics_import.asyncio.sleep", AsyncMock()),
        patch.object(GarminSource, "async_authenticate", AsyncMock()),
        patch.object(GarminSource, "async_fetch", AsyncMock(return_value=WorkoutData())),
        patch.object(GarminSource, "async_fetch_sleep_range", AsyncMock(return_value=[])),
        patch.object(
            GarminSource, "async_fetch_activities_range", AsyncMock(return_value=[])
        ) as history,
    ):
        yield history


@pytest.fixture
async def entry(hass, garmin):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=_credential_unique_id("garmin", "old"),
        data={"source_type": "garmin", "garmin_api_key": "old"},
        options={"backfill_days": 30},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    _assert_available(hass)
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _assert_available(hass):
    states = {entity_id: hass.states.get(entity_id) for entity_id in SENSORS}
    assert all(s is not None and s.state != "unavailable" for s in states.values()), states


async def _enter_key(hass, entry, key):
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"garmin_api_key": key}
    )
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.parametrize("key", ["new", "old"])
async def test_entering_a_key_reloads_once(hass, entry, caplog, key):
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload:
        await _enter_key(hass, entry, key)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data["garmin_api_key"] == key
    reload.assert_awaited_once()
    _assert_available(hass)
    assert "does not generate unique IDs" not in caplog.text


async def test_entering_a_key_when_setup_had_failed(hass, entry):
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _enter_key(hass, entry, "new")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    _assert_available(hass)


async def test_changing_options_during_an_import(hass, entry, garmin, caplog):
    started = asyncio.Event()

    async def never_finishes(*_args):
        started.set()
        await asyncio.Event().wait()

    garmin.side_effect = never_finishes
    hass.config_entries.async_update_entry(entry, options={"backfill_days": 365})
    async with asyncio.timeout(5):
        await started.wait()
    await hass.async_block_till_done()

    garmin.side_effect = None
    hass.config_entries.async_update_entry(entry, options={"backfill_days": 90})
    await hass.async_block_till_done(wait_background_tasks=True)
    _assert_available(hass)
    assert "does not generate unique IDs" not in caplog.text
