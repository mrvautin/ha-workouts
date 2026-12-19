"""The get_activities, get_activity_heart_rate and get_activity_streams actions."""
import asyncio
import json
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts import async_setup
from custom_components.ha_workouts.activity_actions import select_samples
from custom_components.ha_workouts.activity_log import async_save_activities
from custom_components.ha_workouts.const import CONF_SOURCE_TYPE, DOMAIN
from custom_components.ha_workouts.models import Activity, ActivitySplit, ActivityType, HeartRateSample
from custom_components.ha_workouts.sources.base import (
    WorkoutSourceError,
    WorkoutSourceRateLimitedError,
    WorkoutSourceReauthRequiredError,
)
from custom_components.ha_workouts.sources.garmin import (
    GarminSource,
    _parse_heart_rate_from_fit,
    _parse_streams_from_fit,
)

from .fit_builder import build_fit, zip_fit

T0 = 1_100_000_000
NO_READING = 255


def _fit(readings: list[tuple[int, int]]) -> bytes:
    records = [{"timestamp": T0 + t, "heart_rate": hr} for t, hr in readings]
    return zip_fit(build_fit([{"total_distance": 1000}], records))


def _activity(source_id, start, activity_type=ActivityType.RUNNING) -> Activity:
    return Activity("garmin", source_id, activity_type, start, 1800.0, distance_meters=5000.0)


@pytest.fixture
async def source(hass):
    """A loaded Garmin entry with two stored activities and a fake download."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SOURCE_TYPE: "garmin"})
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    source = GarminSource(hass, "key")
    source._download_fit = AsyncMock(
        return_value=_fit([(0, 100), (5, 110), (10, 120), (15, 130), (20, 140)])
    )
    coordinator = SimpleNamespace(source=source, request_lock=asyncio.Lock())
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    activities = [
        _activity("1", datetime(2026, 12, 1, 7)),
        _activity("2", datetime(2026, 12, 5, 7), ActivityType.CYCLING),
    ]
    await async_save_activities(hass, "garmin", {a.source_id: a for a in activities})
    assert await async_setup(hass, {})
    return source


async def _call(hass, action, data, context=None):
    return await hass.services.async_call(
        DOMAIN, action, data, blocking=True, return_response=True, context=context
    )


async def _heart_rate(hass, context=None, **data):
    return await _call(
        hass, "get_activity_heart_rate", {"activity_id": "1", **data}, context
    )


def test_parse_heart_rate_skips_missing_but_keeps_the_clock():
    samples = _parse_heart_rate_from_fit(
        _fit([(0, NO_READING), (3, 101), (4, 0), (60, 150)])
    )
    assert samples == [HeartRateSample(3, 101), HeartRateSample(60, 150)]


def test_parse_heart_rate_rejects_unreadable_files():
    fit = build_fit([], [{"timestamp": T0, "heart_rate": 100}])
    for bad in (b"not a zip", zip_fit(fit, "activity.gpx"), zip_fit(fit[:-6])):
        with pytest.raises(WorkoutSourceError):
            _parse_heart_rate_from_fit(bad)


@pytest.mark.parametrize(
    ("start", "end", "spacing", "expected"),
    [
        (0, None, 0, [0, 1, 2, 3, 10, 11]),
        (0, None, 2, [0, 2, 10]),
        (1, 10, 0, [1, 2, 3, 10]),
        (50, None, 0, []),
    ],
)
def test_select_samples(start, end, spacing, expected):
    samples = [HeartRateSample(t, 100) for t in (0, 1, 2, 3, 10, 11)]
    result = select_samples(samples, start, end, spacing)
    assert [s.elapsed_seconds for s in result] == expected


async def test_get_activities_filters(hass, source):
    both = {"source": "garmin", "start_date": "2026-12-01", "end_date": "2026-12-05"}
    result = await _call(hass, "get_activities", both)
    assert [a["id"] for a in result["activities"]] == ["1", "2"]
    assert result["activities"][0]["start"] == "2026-12-01T07:00:00"
    assert result["activities"][0]["activity_type"] == "running"

    result = await _call(hass, "get_activities", {**both, "activity_type": "cycling"})
    assert [a["id"] for a in result["activities"]] == ["2"]

    # start_date defaults to 30 days before end_date.
    result = await _call(hass, "get_activities", {"source": "garmin", "end_date": date(2026, 12, 2)})
    assert [a["id"] for a in result["activities"]] == ["1"]


async def test_get_activities_details(hass, source):
    laps = [
        ActivitySplit(
            index=i,
            distance_meters=1000.0,
            duration_seconds=300.0,
            elapsed_seconds=310.0,
            cumulative_distance_meters=1000.0 * i,
            cumulative_elapsed_seconds=310.0 * i,
            avg_power_watts=250.0,
        )
        for i in (1, 2)
    ]
    run = replace(
        _activity("1", datetime(2026, 12, 1, 7)),
        splits=laps,
        training_load=88.5,
        hr_time_in_zone_seconds=[0.0, 600.0, 1200.0, 0.0, 0.0],
    )
    no_laps = replace(_activity("2", datetime(2026, 12, 2, 7)), splits=[])
    not_fetched = _activity("3", datetime(2026, 12, 3, 7))
    saved = {a.source_id: a for a in (run, no_laps, not_fetched)}
    await async_save_activities(hass, "garmin", saved)
    query = {"source": "garmin", "start_date": "2026-12-01", "end_date": "2026-12-05"}

    basic = (await _call(hass, "get_activities", query))["activities"]
    detailed = (await _call(hass, "get_activities", {**query, "include_details": True}))[
        "activities"
    ]
    # Details only add to the basic response.
    for short, full in zip(basic, detailed, strict=True):
        assert "splits" not in short
        assert short.items() <= full.items()
        assert "source_id" not in full

    first, second, third = detailed
    assert first["training_load"] == 88.5
    assert first["hr_time_in_zone_seconds"] == [0.0, 600.0, 1200.0, 0.0, 0.0]
    assert first["avg_power_watts"] is None
    assert [lap["avg_power_watts"] for lap in first["splits"]] == [250.0, 250.0]
    assert first["elapsed_seconds"] == 620.0
    assert (second["splits"], second["elapsed_seconds"]) == ([], None)
    assert (third["splits"], third["elapsed_seconds"]) == (None, None)
    # The action's response has to survive being sent as JSON.
    assert json.loads(json.dumps(detailed)) == detailed
    source._download_fit.assert_not_awaited()


async def test_get_activities_errors(hass, source):
    with pytest.raises(ServiceValidationError, match="start_date"):
        await _call(
            hass,
            "get_activities",
            {"source": "garmin", "start_date": "2026-12-05", "end_date": "2026-12-01"},
        )
    with pytest.raises(ServiceValidationError, match="No loaded"):
        await _call(hass, "get_activities", {"source": "strava"})


async def test_heart_rate(hass, source):
    result = await _heart_rate(hass)
    assert result["activity"]["id"] == "1"
    assert result["samples"] == [[0, 100], [10, 120], [20, 140]]
    source._download_fit.assert_awaited_once_with("1")

    # An unquoted ID in YAML arrives as a number.
    result = await _heart_rate(
        hass, activity_id=1, start_seconds=5, end_seconds=15, min_spacing_seconds=0
    )
    assert result["samples"] == [[5, 110], [10, 120], [15, 130]]


async def test_heart_rate_only_downloads_known_activities(hass, source):
    with pytest.raises(ServiceValidationError, match="No stored Garmin activity"):
        await _heart_rate(hass, activity_id="../999")
    with pytest.raises(ServiceValidationError, match="end_seconds"):
        await _heart_rate(hass, start_seconds=10, end_seconds=5)
    with pytest.raises(vol.Invalid):
        await _heart_rate(hass, min_spacing_seconds=-1)
    source._download_fit.assert_not_awaited()


async def test_heart_rate_waits_for_the_request_lock(hass, source):
    coordinator = next(iter(hass.data[DOMAIN].values()))
    async with coordinator.request_lock:
        task = hass.async_create_task(_heart_rate(hass))
        for _ in range(20):
            await asyncio.sleep(0.01)
        source._download_fit.assert_not_awaited()
    assert (await task)["samples"]


async def test_heart_rate_is_admin_only(hass, source, hass_admin_user, hass_read_only_user):
    with pytest.raises(Unauthorized):
        await _heart_rate(hass, Context(user_id=hass_read_only_user.id))
    source._download_fit.assert_not_awaited()
    assert await _heart_rate(hass, Context(user_id=hass_admin_user.id))


@pytest.mark.parametrize(
    ("download", "message"),
    [
        ({"return_value": None}, "no original file"),
        ({"return_value": _fit([(0, NO_READING)])}, "no recorded heart rate"),
        ({"side_effect": WorkoutSourceRateLimitedError("x")}, "rate limiting"),
        ({"side_effect": WorkoutSourceReauthRequiredError("x")}, "authentication failed"),
        ({"side_effect": TimeoutError()}, "timed out"),
    ],
)
async def test_heart_rate_failures(hass, source, download, message):
    source._download_fit = AsyncMock(**download)
    with pytest.raises(HomeAssistantError, match=message):
        await _heart_rate(hass)


def _streams_fit(sport="running") -> bytes:
    """Power never recorded; heart rate connects late; nothing at all at 15 s."""
    records = [
        {"timestamp": T0, "distance": 0, "speed": 0, "altitude": -12.4, "cadence": 0},
        {"timestamp": T0 + 10, "heart_rate": 120, "distance": 30.5, "enhanced_speed": 3.05,
         "enhanced_altitude": 101.2, "cadence": 85, "fractional_cadence": 0.5},
        {"timestamp": T0 + 15},
        {"timestamp": T0 + 20, "heart_rate": NO_READING, "distance": 61.25, "speed": 3.1,
         "altitude": 102, "cadence": 86},
    ]
    return zip_fit(build_fit([{"total_distance": 1000}], records, sport))


async def _streams(hass, context=None, **data):
    return await _call(hass, "get_activity_streams", {"activity_id": "1", **data}, context)


async def test_streams(hass, source):
    source._download_fit = AsyncMock(return_value=_streams_fit())
    result = await _streams(hass)
    assert result["activity"]["id"] == "1"
    assert result["fields"] == [
        "elapsed_seconds", "heart_rate", "distance", "speed", "altitude", "cadence",
    ]
    assert result["units"] == {
        "elapsed_seconds": "s", "heart_rate": "bpm", "distance": "m", "speed": "m/s",
        "altitude": "m", "cadence": "spm",
    }
    assert result["not_recorded"] == ["power"]
    # Standing still is a real 0, a missing reading is None, and the empty
    # moment at 15 s is left out.
    assert result["samples"] == [
        [0, None, 0.0, 0.0, -12.4, 0],
        [10, 120, 30.5, 3.05, 101.2, 171.0],
        [20, None, 61.25, 3.1, 102.0, 172],
    ]
    source._download_fit.assert_awaited_once_with("1")


async def test_streams_chosen_metrics_window_and_spacing(hass, source):
    source._download_fit = AsyncMock(return_value=_streams_fit())
    result = await _streams(hass, metrics=["distance", "power"], start_seconds=5, end_seconds=15)
    assert result["fields"] == ["elapsed_seconds", "distance"]
    assert result["samples"] == [[10, 30.5]]
    result = await _streams(hass, metrics="distance", min_spacing_seconds=15)
    assert result["samples"] == [[0, 0.0], [20, 61.25]]
    # The start has no heart rate, so it doesn't count towards the spacing.
    result = await _streams(hass, metrics="heart_rate", min_spacing_seconds=15)
    assert result["samples"] == [[10, 120]]


async def test_streams_errors(hass, source, hass_read_only_user):
    source._download_fit = AsyncMock(return_value=_streams_fit())
    with pytest.raises(HomeAssistantError, match="no recorded power"):
        await _streams(hass, metrics=["power"])
    source._download_fit.reset_mock()
    for metrics in (["position"], []):
        with pytest.raises(vol.Invalid):
            await _streams(hass, metrics=metrics)
    with pytest.raises(Unauthorized):
        await _streams(hass, Context(user_id=hass_read_only_user.id))
    with pytest.raises(ServiceValidationError, match="No stored Garmin activity"):
        await _streams(hass, activity_id="999")
    source._download_fit.assert_not_awaited()


@pytest.mark.parametrize("sport", ["cycling", None])
def test_streams_cadence_is_not_doubled_off_foot(sport):
    streams = _parse_streams_from_fit(_streams_fit(sport))
    assert streams.cadence_unit == "rpm"
    assert [s.cadence for s in streams.samples] == [0, 85.5, None, 86]


def test_streams_multisport_cadence_follows_each_leg():
    records = [{"timestamp": T0 + t, "cadence": 80} for t in (0, 10, 20, 30)]
    sessions = [
        {"start_time": T0 + start, "sport": sport}
        for start, sport in ((5, "generic"), (10, "cycling"), (20, "transition"), (30, "running"))
    ]
    streams = _parse_streams_from_fit(zip_fit(build_fit([], records, sessions=sessions)))
    assert [s.cadence for s in streams.samples] == [80, 80, 160, 160]
    assert streams.cadence_unit == "spm on foot, otherwise rpm"

    running = [{"start_time": T0, "sport": "running"}]
    streams = _parse_streams_from_fit(zip_fit(build_fit([], records, sessions=running)))
    assert [s.cadence for s in streams.samples] == [160] * 4
    assert streams.cadence_unit == "spm"
