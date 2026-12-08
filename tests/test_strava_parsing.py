"""Strava response parsing."""
from datetime import datetime

import pytest

from custom_components.ha_workouts.models import ActivityType
from custom_components.ha_workouts.sources.strava import StravaSource, _map_activity_type


@pytest.mark.parametrize(
    ("strava_type", "expected"),
    [
        ("Run", ActivityType.RUNNING),
        ("TrailRun", ActivityType.RUNNING),
        ("VirtualRun", ActivityType.RUNNING),
        ("VirtualRide", ActivityType.CYCLING),
        ("EBikeRide", ActivityType.CYCLING),  # issue #17
        ("EMountainBikeRide", ActivityType.CYCLING),
        ("Handcycle", ActivityType.CYCLING),
        ("Velomobile", ActivityType.CYCLING),
        ("Swim", ActivityType.SWIMMING),
        ("WeightTraining", ActivityType.STRENGTH_TRAINING),
        ("Kitesurf", ActivityType.OTHER),
        (None, ActivityType.OTHER),
    ],
)
def test_map_activity_type(strava_type, expected):
    assert _map_activity_type(strava_type) == expected


def _parse(item, calories=None):
    return StravaSource(session=None)._parse_activity(item, calories=calories)


def test_parse_activity():
    activity = _parse(
        {
            "id": 987,
            "name": "Morning Run",
            "sport_type": "Run",
            "type": "Ride",  # sport_type wins
            "start_date_local": "2026-12-06T07:30:00Z",
            "moving_time": 1800,
            "distance": 5000.0,
            "average_heartrate": 151.6,
            "max_heartrate": 170.2,
            "total_elevation_gain": 42.0,
        },
        calories=400,
    )
    assert activity.source_id == "987"
    assert activity.activity_type == ActivityType.RUNNING
    assert activity.duration_seconds == 1800.0
    assert activity.calories == 400
    assert activity.avg_heart_rate == 152
    assert activity.max_heart_rate == 170
    assert activity.elevation_gain_meters == 42.0


def test_start_is_naive_local_time():
    # Issue #10: start_date_local is local wall-clock time with a misleading
    # "Z". It must stay naive, or the calendar adds the UTC offset again.
    activity = _parse({"id": 1, "start_date_local": "2026-12-06T07:30:00Z"})
    assert activity.start == datetime(2026, 12, 6, 7, 30)
    assert activity.start.tzinfo is None


def test_parse_activity_without_hr_or_type():
    activity = _parse({"id": 1, "start_date_local": "2026-12-06T07:30:00Z"})
    assert activity.activity_type == ActivityType.OTHER
    assert activity.avg_heart_rate is None
    assert activity.duration_seconds == 0.0
