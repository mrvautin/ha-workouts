"""Lactate threshold heart rate, read from the user's Garmin heart rate zones."""
from datetime import date
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_workouts.models import WorkoutData
from custom_components.ha_workouts.sensor import GARMIN_FITNESS_SENSORS
from custom_components.ha_workouts.sources.base import WorkoutSourceError
from custom_components.ha_workouts.sources.garmin import (
    GarminSource,
    _parse_threshold_heart_rate,
)

SENSOR = next(d for d in GARMIN_FITNESS_SENSORS if d.key == "threshold_heart_rate")


def _zones(sport, threshold, method="CUSTOM"):
    return {
        "sport": sport,
        "trainingMethod": method,
        "lactateThresholdHeartRateUsed": threshold,
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ([_zones("DEFAULT", 168)], (168, "CUSTOM")),
        (
            [_zones("DEFAULT", 168), _zones("RUNNING", 172, "LACTATE_THRESHOLD")],
            (172, "LACTATE_THRESHOLD"),
        ),
        ([_zones("RUNNING", None, "HR_MAX"), _zones("DEFAULT", 168)], (168, "CUSTOM")),
        ([_zones("CYCLING", 160)], (None, None)),
        ([_zones("DEFAULT", 0)], (None, None)),
        ([{}], (None, None)),
        ([], (None, None)),
        ({}, (None, None)),
        (None, (None, None)),
    ],
)
def test_parse_threshold_heart_rate(raw, expected):
    assert _parse_threshold_heart_rate(raw) == expected


async def test_sensor_keeps_its_value_when_a_request_fails():
    responses = [[_zones("DEFAULT", 168)], WorkoutSourceError("down"), []]

    async def request(path, params=None):
        if path != "/biometric-service/heartRateZones/v2":
            return {}
        assert params == {"generateDefaults": "false"}
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    source = GarminSource(hass=None, api_key="key")
    source._request = AsyncMock(side_effect=request)
    seen = []
    for _ in range(3):
        data = await source.async_fetch(date(2026, 12, 19))
        seen.append((SENSOR.value_fn(data), SENSOR.attributes_fn(data)["zone_method"]))
    assert seen == [(168, "CUSTOM"), (168, "CUSTOM"), (None, None)]


def test_sensor_without_data():
    assert SENSOR.value_fn(WorkoutData()) is None
    assert SENSOR.attributes_fn(WorkoutData()) == {"zone_method": None}
