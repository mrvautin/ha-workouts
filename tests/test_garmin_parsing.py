"""Garmin response parsing: activity types, HR zones, activities, FIT splits."""
import asyncio
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_workouts.models import ActivityType, WorkoutData
from custom_components.ha_workouts.sensor import GARMIN_FITNESS_SENSORS, GARMIN_SLEEP_SENSORS
from custom_components.ha_workouts.sources import garmin
from custom_components.ha_workouts.sources.base import (
    WorkoutSourceError,
    WorkoutSourceRateLimitedError,
    WorkoutSourceReauthRequiredError,
)
from custom_components.ha_workouts.sources.garmin import (
    GarminSource,
    _map_activity_type,
    _parse_garmin_datetime,
    _parse_hr_time_in_zones,
    _parse_hrv,
    _parse_splits_from_fit,
    _parse_vo2_max,
)

from .fit_builder import build_fit, zip_fit


@pytest.mark.parametrize(
    ("type_key", "parent_id", "expected"),
    [
        ("running", 17, ActivityType.RUNNING),
        ("indoor_running", 1, ActivityType.RUNNING),
        ("treadmill_running", 1, ActivityType.RUNNING),
        ("e_bike_mountain", 2, ActivityType.CYCLING),
        ("lap_swimming", 26, ActivityType.SWIMMING),
        ("yoga", 17, ActivityType.YOGA),
        ("RUNNING", 17, ActivityType.RUNNING),  # case-insensitive
        # Unlisted variants fall back to their parent type.
        ("virtual_run", 1, ActivityType.RUNNING),
        ("indoor_cycling", 2, ActivityType.CYCLING),
        ("casual_walking", 9, ActivityType.WALKING),
        # Unknown key and unknown/top-level parent stays OTHER.
        ("mystery_sport", 99, ActivityType.OTHER),
        ("mystery_sport", 17, ActivityType.OTHER),
    ],
)
def test_map_activity_type(type_key, parent_id, expected):
    assert _map_activity_type({"typeKey": type_key, "parentTypeId": parent_id}) == expected


def test_map_activity_type_missing():
    assert _map_activity_type({}) == ActivityType.OTHER


def test_hr_time_in_zones():
    item = {f"hrTimeInZone_{i}": float(i * 60) for i in range(1, 6)}
    assert _parse_hr_time_in_zones(item) == [60.0, 120.0, 180.0, 240.0, 300.0]


def test_hr_time_in_zones_partial_fills_zero():
    assert _parse_hr_time_in_zones({"hrTimeInZone_2": 90}) == [0.0, 90.0, 0.0, 0.0, 0.0]


def test_hr_time_in_zones_absent_is_none():
    # e.g. an activity recorded without HR
    assert _parse_hr_time_in_zones({"averageHR": None}) is None


def test_parse_garmin_datetime():
    assert _parse_garmin_datetime("2026-12-06 07:51:27") == datetime(2026, 12, 6, 7, 51, 27)
    assert _parse_garmin_datetime(None) == datetime.min


def test_parse_hrv():
    raw = {"hrvSummary": {"lastNightAvg": 48, "weeklyAvg": 52, "status": "BALANCED"}}
    assert _parse_hrv(raw) == (48, 52, "BALANCED")
    assert _parse_hrv({}) == (None, None, None)
    assert _parse_hrv(None) == (None, None, None)


def _source() -> GarminSource:
    return GarminSource(hass=None, api_key="unused")


def test_parse_activity():
    item = {
        "activityId": 25304379792,
        "activityName": "Adelaide - Base",
        "activityType": {"typeKey": "running", "parentTypeId": 17},
        "startTimeLocal": "2026-12-06 07:51:27",
        "duration": 2880.3,
        "distance": 8660.0,
        "calories": 610,
        "averageHR": 137,
        "maxHR": 148,
        "averageRunningCadenceInStepsPerMinute": 172.0,
        "activityTrainingLoad": 88.5,
        "aerobicTrainingEffect": 3.1,
        "fastestSplit_5000": 1500.0,
        "hrTimeInZone_1": 30.0,
        "hrTimeInZone_2": 402.0,
        "hrTimeInZone_3": 2433.0,
        "hrTimeInZone_4": 0.0,
        "hrTimeInZone_5": 0.0,
    }
    activity = _source()._parse_activity(item)
    assert activity.source == "garmin"
    assert activity.source_id == "25304379792"
    assert activity.activity_type == ActivityType.RUNNING
    assert activity.start == datetime(2026, 12, 6, 7, 51, 27)
    assert activity.duration_seconds == 2880.3
    assert activity.distance_meters == 8660.0
    assert activity.avg_heart_rate == 137
    assert activity.avg_running_cadence_spm == 172.0
    assert activity.training_load == 88.5
    assert activity.aerobic_training_effect == 3.1
    assert activity.fastest_split_5km_seconds == 1500.0
    assert activity.hr_time_in_zone_seconds == [30.0, 402.0, 2433.0, 0.0, 0.0]
    # Splits aren't on the list response; None means "not fetched yet".
    assert activity.splits is None


def test_parse_activity_minimal():
    activity = _source()._parse_activity({"activityId": 1})
    assert activity.activity_type == ActivityType.OTHER
    assert activity.duration_seconds == 0.0
    assert activity.hr_time_in_zone_seconds is None


def test_parse_daily_summary():
    raw_summary = {
        "data": [
            {
                "movement": {"steps": {"value": 12000}, "floorsAscended": {"value": 9}},
                "calories": {"burnedActive": 650},
                "heartRate": {"restingValue": 48},
                "stress": {"avgLevel": 25},
                "bodyBattery": {"maxValue": 90, "minValue": 20},
            }
        ]
    }
    raw_hrv = {"hrvSummary": {"lastNightAvg": 48, "weeklyAvg": 52, "status": "BALANCED"}}
    summary = _source()._parse_daily_summary(raw_summary, date(2026, 12, 6), raw_hrv)
    assert summary.day == date(2026, 12, 6)
    assert summary.steps == 12000
    assert summary.floors_climbed == 9
    assert summary.active_calories == 650
    assert summary.resting_heart_rate == 48
    assert summary.body_battery_max == 90
    assert summary.hrv_status == "BALANCED"


def test_parse_daily_summary_empty():
    summary = _source()._parse_daily_summary({}, date(2026, 12, 6), {})
    assert summary.steps is None
    assert summary.hrv_last_night_avg is None


# --- Sleep -------------------------------------------------------------------

_SLEEP = {
    "calendarDate": "2026-12-06",
    "sleepTimeSeconds": 27000,
    "deepSleepSeconds": 5400,
    "lightSleepSeconds": 15600,
    "remSleepSeconds": 6000,
    "deviceRemCapable": True,
    "sleepScores": {"overall": {"value": 82, "qualifierKey": "GOOD"}},
}


_HANGS = object()


TODAY = date(2026, 12, 6)


async def _fetch_with_sleep(*responses) -> WorkoutData:
    """One poll per response, where only the daily summary and sleep have data."""
    remaining = list(responses)

    async def request(path, params=None):
        if path == "/sleep-service/sleep/dailySleepSummariesByDate":
            assert params == {"startDate": "2026-11-06", "endDate": "2026-12-06"}
            sleep = remaining.pop(0)
            if sleep is _HANGS:
                await asyncio.Event().wait()
            if isinstance(sleep, Exception):
                raise sleep
            return sleep
        if path == "/usersummary-service/v2/dailysummaries":
            return {"data": [{"movement": {"steps": {"value": 12000}}}]}
        return {}

    source = _source()
    source._request = AsyncMock(side_effect=request)
    for _ in responses:
        data = await source.async_fetch(TODAY)
    return data


def _night(days_ago, score=80, hours=8) -> dict:
    return {
        "calendarDate": (TODAY - timedelta(days=days_ago)).isoformat(),
        "sleepTimeSeconds": hours * 3600,
        "sleepScores": {"overall": {"value": score}},
    }


def _sleep_values(data: WorkoutData) -> dict[str, object]:
    return {d.key: d.value_fn(data) for d in GARMIN_SLEEP_SENSORS}


def _sleep_attributes(data: WorkoutData, key: str) -> dict[str, object]:
    return next(d for d in GARMIN_SLEEP_SENSORS if d.key == key).attributes_fn(data)


async def test_last_night():
    data = await _fetch_with_sleep([_SLEEP, _night(1)])
    values = _sleep_values(data)
    assert values["sleep_score"] == 82
    assert values["sleep_duration"] == 450.0
    assert values["deep_sleep_duration"] == 90.0
    assert values["rem_sleep_duration"] == 100.0
    assert values["light_sleep_duration"] == 260.0
    assert _sleep_attributes(data, "sleep_score") == {"night_ending": "2026-12-06"}


async def test_last_night_is_kept_until_the_next_one():
    not_synced = {"calendarDate": "2026-12-06", "sleepTimeSeconds": None}
    data = await _fetch_with_sleep([not_synced, _night(1, score=71), _night(2)])
    assert _sleep_values(data)["sleep_score"] == 71
    assert _sleep_attributes(data, "sleep_score") == {"night_ending": "2026-12-05"}


async def test_sleep_without_rem_or_score():
    sleep = {**_SLEEP, "deviceRemCapable": False, "remSleepSeconds": 0, "sleepScores": None}
    values = _sleep_values(await _fetch_with_sleep([sleep]))
    assert values["rem_sleep_duration"] is None
    assert values["sleep_score"] is None
    assert values["sleep_score_7_day_average"] is None
    assert values["sleep_duration"] == 450.0


async def test_sleep_averages():
    # 90 and 9 h for the last 7 nights, 60 and 6 h for the 24 before.
    nights = [_night(n, 90 if n < 7 else 60, 9 if n < 7 else 6) for n in range(31)]
    data = await _fetch_with_sleep(nights)
    values = _sleep_values(data)
    assert values["sleep_score_7_day_average"] == 90
    assert values["sleep_duration_7_day_average"] == 540
    assert values["sleep_score_30_day_average"] == 67
    assert values["sleep_duration_30_day_average"] == 402
    assert _sleep_attributes(data, "sleep_score_30_day_average") == {"nights": 30}

    # Before last night has synced, the same number of nights still count.
    data = await _fetch_with_sleep(nights[1:])
    assert _sleep_attributes(data, "sleep_score_7_day_average") == {"nights": 7}
    assert _sleep_attributes(data, "sleep_score_30_day_average") == {"nights": 30}


async def test_sleep_averages_skip_missing_nights():
    data = await _fetch_with_sleep([_night(0, 90), _night(3, 70), _night(20, 50)])
    values = _sleep_values(data)
    assert values["sleep_score_7_day_average"] == 80
    assert values["sleep_score_30_day_average"] == 70
    assert _sleep_attributes(data, "sleep_score_7_day_average") == {"nights": 2}


_FAILURES = [WorkoutSourceError("server error"), TimeoutError(), _HANGS]


@pytest.mark.parametrize("sleep", [{}, [], [{"sleepTimeSeconds": 0}], *_FAILURES])
async def test_no_sleep_leaves_the_other_sensors_alone(sleep, monkeypatch):
    monkeypatch.setattr(garmin, "_OPTIONAL_REQUEST_TIMEOUT_SECONDS", 0.01)
    data = await _fetch_with_sleep(sleep)
    assert set(_sleep_values(data).values()) == {None}
    assert data.daily_summary.steps == 12000


@pytest.mark.parametrize("failure", _FAILURES)
async def test_a_failed_sleep_request_keeps_the_previous_values(failure, monkeypatch):
    monkeypatch.setattr(garmin, "_OPTIONAL_REQUEST_TIMEOUT_SECONDS", 0.01)
    assert _sleep_values(await _fetch_with_sleep([_SLEEP], failure))["sleep_score"] == 82


@pytest.mark.parametrize("error", [WorkoutSourceRateLimitedError, WorkoutSourceReauthRequiredError])
async def test_sleep_does_not_hide_account_wide_errors(error):
    with pytest.raises(error):
        await _fetch_with_sleep(error("x"))


# --- VO2 max -----------------------------------------------------------------


def _vo2(day, precise, rounded=None, kind="generic") -> dict:
    values = {"calendarDate": day, "vo2MaxPreciseValue": precise, "vo2MaxValue": rounded}
    return {"generic": None, "cycling": None, "rowing": None, kind: values}


def test_parse_vo2_max_uses_the_latest_measurement():
    rows = [
        _vo2("2026-12-05", 55.1, 55.0),
        _vo2("2026-12-01", 54.2, 54.0),
        _vo2("2026-12-06", None),
        _vo2("2026-12-06", 60.0, kind="cycling"),
    ]
    assert _parse_vo2_max(rows) == 55.1
    assert _parse_vo2_max([_vo2("2026-12-05", None, 55.0)]) == 55.0


@pytest.mark.parametrize("raw", [None, {}, [], [{}], [_vo2("2026-12-06", 60.0, kind="cycling")]])
def test_parse_vo2_max_without_a_measurement(raw):
    assert _parse_vo2_max(raw) is None


@pytest.mark.parametrize(
    ("response", "expected"), [([_vo2("2026-12-01", 55.1)], 55.1), (WorkoutSourceError("x"), None)]
)
async def test_vo2_max_sensor(response, expected):
    async def request(path, params=None):
        if path == "/metrics-service/metrics/maxmet/daily/2026-11-09/2026-12-06":
            if isinstance(response, Exception):
                raise response
            return response
        if path == "/usersummary-service/v2/dailysummaries":
            return {"data": [{"movement": {"steps": {"value": 12000}}}]}
        return {}

    source = _source()
    source._request = AsyncMock(side_effect=request)
    data = await source.async_fetch(date(2026, 12, 6))
    vo2_max = next(d for d in GARMIN_FITNESS_SENSORS if d.key == "vo2_max")
    assert vo2_max.value_fn(data) == expected
    assert data.daily_summary.steps == 12000


# --- FIT splits -------------------------------------------------------------


def _lap(**overrides) -> dict:
    lap = {
        "total_distance": 1000.0,
        "total_timer_time": 300.0,
        "total_elapsed_time": 300.0,
        "avg_heart_rate": 150,
        "max_heart_rate": 160,
        "total_ascent": 5,
        "sport": "running",
        "avg_cadence": 85,
        "avg_power": 250,
        "avg_stance_time": 245.5,
    }
    lap.update(overrides)
    return lap


def test_splits_from_fit():
    fit = build_fit(
        [
            _lap(),
            _lap(total_timer_time=290.0, total_elapsed_time=310.0),
            _lap(total_distance=230.0, total_timer_time=70.0, total_elapsed_time=70.0),
        ]
    )
    splits = _parse_splits_from_fit(zip_fit(fit))

    assert [s.index for s in splits] == [1, 2, 3]
    first, second, last = splits
    assert first.distance_meters == pytest.approx(1000.0)
    assert first.avg_pace_seconds_per_km == pytest.approx(300.0)
    assert first.avg_heart_rate == 150
    assert first.max_heart_rate == 160
    assert first.elevation_gain_meters == 5
    assert first.avg_power_watts == 250
    assert first.avg_ground_contact_time_ms == pytest.approx(245.5)
    # FIT running cadence is strides/min; stored as steps/min.
    assert first.avg_cadence == 170
    assert first.stopped_seconds == 0.0

    # Pace uses moving (timer) time; stopped time is elapsed minus moving.
    assert second.avg_pace_seconds_per_km == pytest.approx(290.0)
    assert second.stopped_seconds == pytest.approx(20.0)

    # Cumulative totals are as at the end of each split.
    assert second.cumulative_distance_meters == pytest.approx(2000.0)
    assert second.cumulative_elapsed_seconds == pytest.approx(610.0)
    assert last.cumulative_distance_meters == pytest.approx(2230.0)
    assert last.cumulative_elapsed_seconds == pytest.approx(680.0)
    assert last.avg_pace_seconds_per_km == pytest.approx(70.0 / 0.23)


def test_splits_from_fit_cycling_cadence_not_doubled():
    fit = build_fit([_lap(sport="cycling", avg_cadence=88)])
    (split,) = _parse_splits_from_fit(zip_fit(fit))
    assert split.avg_cadence == 88


def test_splits_from_fit_missing_optional_fields():
    # A device without HR or a barometer simply omits those fields.
    fit = build_fit([{"total_distance": 1000.0, "total_timer_time": 300.0}])
    (split,) = _parse_splits_from_fit(zip_fit(fit))
    assert split.elapsed_seconds == pytest.approx(300.0)  # falls back to timer time
    assert split.avg_heart_rate is None
    assert split.elevation_gain_meters is None
    assert split.avg_cadence is None


def test_splits_from_fit_zero_distance_lap_has_no_pace():
    fit = build_fit([_lap(total_distance=0.0)])
    (split,) = _parse_splits_from_fit(zip_fit(fit))
    assert split.avg_pace_seconds_per_km is None


def test_splits_from_fit_bad_inputs_return_empty():
    assert _parse_splits_from_fit(b"not a zip") == []
    assert _parse_splits_from_fit(zip_fit(b"x", name="readme.txt")) == []
    assert _parse_splits_from_fit(zip_fit(b"garbage that is not a fit file")) == []
