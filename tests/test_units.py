"""Distance unit option: resolving it, and applying it to real HA entities."""
from datetime import datetime

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts.activity_log import async_save_activities
from custom_components.ha_workouts.const import (
    CONF_DISTANCE_UNIT,
    CONF_SOURCE_TYPE,
    CONF_WEBHOOK_ID,
    CONF_WEEK_START_DAY,
    DOMAIN,
)
from custom_components.ha_workouts.models import (
    Activity,
    ActivityType,
    FitnessAssessment,
    WorkoutData,
)
from custom_components.ha_workouts.sensor import COROS_MCP_SENSORS, WorkoutSensor
from custom_components.ha_workouts.units import format_pace, get_distance_unit

SENSOR = "sensor.apple_health_running_yeartd"


def test_format_pace():
    assert format_pace(333.4, "km") == "5:33/km"
    assert format_pace(300.0, "mi") == "8:03/mi"
    assert format_pace(None, "km") is None
    assert format_pace(0, "km") is None


@pytest.mark.parametrize(
    ("options", "system", "expected"),
    [
        ({}, METRIC_SYSTEM, "km"),
        ({}, US_CUSTOMARY_SYSTEM, "mi"),
        ({CONF_DISTANCE_UNIT: "auto"}, US_CUSTOMARY_SYSTEM, "mi"),
        ({CONF_DISTANCE_UNIT: "mi"}, METRIC_SYSTEM, "mi"),
        ({CONF_DISTANCE_UNIT: "km"}, US_CUSTOMARY_SYSTEM, "km"),
    ],
)
async def test_get_distance_unit(hass, options, system, expected):
    hass.config.units = system
    assert get_distance_unit(hass, MockConfigEntry(domain=DOMAIN, options=options)) == expected


@pytest.fixture
async def entry(recorder_mock, hass):
    """A loaded Apple Health entry (no network) with one 10.55 km run this year."""
    start = datetime.now().replace(month=1, day=1, hour=0, minute=0)
    run = Activity(
        "apple_health", "1", ActivityType.RUNNING, start, 3000.0, distance_meters=10550.0
    )
    await async_save_activities(hass, "apple_health", {"1": run})
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Apple Health",
        data={CONF_SOURCE_TYPE: "apple_health", CONF_WEBHOOK_ID: "hook"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def _shown(hass):
    state = hass.states.get(SENSOR)
    return round(float(state.state), 2), state.attributes["unit_of_measurement"]


async def _choose(hass, entry, label):
    """Pick a unit in the real options flow, which reloads the entry."""
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {CONF_WEEK_START_DAY: "Monday", CONF_DISTANCE_UNIT: label}
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_option_switches_existing_sensors_both_ways(hass, entry):
    assert _shown(hass) == (10.55, "km")
    await _choose(hass, entry, "Miles")
    assert entry.options[CONF_DISTANCE_UNIT] == "mi"
    assert _shown(hass) == (6.56, "mi")
    await _choose(hass, entry, "Automatic (follow Home Assistant)")
    assert _shown(hass) == (10.55, "km")


async def test_users_own_entity_unit_wins(hass, entry):
    er.async_get(hass).async_update_entity_options(
        SENSOR, "sensor", {"unit_of_measurement": "m"}
    )
    await _choose(hass, entry, "Miles")
    assert _shown(hass) == (10550.0, "m")


async def test_automatic_follows_a_unit_system_change(hass, entry):
    await hass.config.async_update(unit_system="us_customary")
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _shown(hass) == (6.56, "mi")


async def test_threshold_pace_uses_the_unit(hass, entry):
    description = next(d for d in COROS_MCP_SENSORS if d.key == "fitness_threshold_pace")
    coordinator = hass.data[DOMAIN][entry.entry_id]
    sensor = WorkoutSensor(coordinator, entry, description)
    sensor.hass = hass
    coordinator.data = WorkoutData(
        fitness_assessment=FitnessAssessment("coros", threshold_pace_seconds_per_km=285.0)
    )
    assert sensor.native_value == "4:45 /km"
    hass.config_entries.async_update_entry(entry, options={CONF_DISTANCE_UNIT: "mi"})
    assert sensor.native_value == "7:39 /mi"
    await hass.async_block_till_done(wait_background_tasks=True)
