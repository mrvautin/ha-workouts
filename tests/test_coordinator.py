"""What each poll hands to the sensors."""
from datetime import date, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts.activity_log import async_save_activities
from custom_components.ha_workouts.const import DOMAIN
from custom_components.ha_workouts.coordinator import WorkoutDataUpdateCoordinator
from custom_components.ha_workouts.models import Activity, ActivityType, WorkoutData
from custom_components.ha_workouts.sensor import (
    LAST_ACTIVITY_DETAIL_SENSORS,
    LAST_ACTIVITY_SENSORS,
)


class _Source:
    key = "garmin"

    def __init__(self) -> None:
        self.todays: list[Activity] = []

    async def async_fetch(self, target_day: date) -> WorkoutData:
        return WorkoutData(activities=list(self.todays))


def _run(source_id: str, start: datetime, **kwargs) -> Activity:
    return Activity("garmin", source_id, ActivityType.RUNNING, start, 1800.0, **kwargs)


@pytest.fixture
def coordinator(recorder_mock, hass):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    return WorkoutDataUpdateCoordinator(hass, entry, _Source())


def _values(data: WorkoutData) -> dict[str, object]:
    sensors = LAST_ACTIVITY_SENSORS + LAST_ACTIVITY_DETAIL_SENSORS
    return {d.key.removeprefix("last_activity_"): d.value_fn(data) for d in sensors}


async def test_last_activity_survives_a_rest_day(hass, coordinator):
    newest = _run("new", datetime(2026, 12, 5, 7), name="Long run", training_load=120.0)
    older = _run("old", datetime(2026, 12, 1, 7), name="Easy run")
    # Saved newest first, as Garmin returns them.
    await async_save_activities(hass, "garmin", {"new": newest, "old": older})

    data = await coordinator._async_update_data()
    assert data.activities == []
    values = _values(data)
    assert values["name"] == "Long run"
    assert values["type"] == ActivityType.RUNNING
    assert values["duration"] == 30.0
    assert values["training_load"] == 120.0


async def test_last_activity_is_todays_latest(hass, coordinator):
    await async_save_activities(hass, "garmin", {"old": _run("old", datetime(2026, 12, 1, 7))})
    coordinator.source.todays = [
        _run("evening", datetime(2026, 12, 5, 18), name="Evening"),
        _run("morning", datetime(2026, 12, 5, 7), name="Morning"),
    ]
    assert _values(await coordinator._async_update_data())["name"] == "Evening"


async def test_a_late_upload_of_an_older_workout_is_not_the_last_one(hass, coordinator):
    newest = _run("new", datetime(2026, 12, 5, 7), name="Newest")
    await async_save_activities(hass, "garmin", {"new": newest})
    coordinator.source.todays = [_run("late", datetime(2026, 12, 2, 7), name="Uploaded late")]
    assert _values(await coordinator._async_update_data())["name"] == "Newest"


async def test_no_activities_at_all(coordinator):
    assert set(_values(await coordinator._async_update_data()).values()) == {None}


async def test_training_load_includes_saved_and_new_activities(hass, coordinator):
    now = dt_util.now().replace(tzinfo=None)
    old = _run("old", now - timedelta(days=40), training_load=500.0)
    last_week = _run("last_week", now - timedelta(days=10), training_load=100.0)
    await async_save_activities(hass, "garmin", {"old": old, "last_week": last_week})
    coordinator.source.todays = [_run("today", now, training_load=60.0)]
    load = (await coordinator._async_update_data()).training_load
    assert (load.last_7_days, load.weekly_average) == (60.0, 40.0)
