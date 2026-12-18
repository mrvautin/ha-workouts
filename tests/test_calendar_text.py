"""Calendar event summary/description text."""
from datetime import datetime

import pytest

from custom_components.ha_workouts.calendar import (
    _build_description,
    _build_summary,
    _format_duration,
    _format_hr_zone_lines,
    _format_split_line,
    _lap_name,
)
from custom_components.ha_workouts.models import Activity, ActivitySplit, ActivityType


def _activity(**kwargs) -> Activity:
    defaults = {
        "source": "garmin",
        "source_id": "1",
        "activity_type": ActivityType.RUNNING,
        "start": datetime(2026, 12, 6, 7, 0),
        "duration_seconds": 1800.0,
    }
    return Activity(**{**defaults, **kwargs})


def _split(index=1, **kwargs) -> ActivitySplit:
    defaults = {
        "index": index,
        "distance_meters": 1000.0,
        "duration_seconds": 300.0,
        "elapsed_seconds": 300.0,
        "cumulative_distance_meters": 1000.0 * index,
        "cumulative_elapsed_seconds": 300.0 * index,
        "avg_pace_seconds_per_km": 300.0,
    }
    return ActivitySplit(**{**defaults, **kwargs})


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0:00"), (59.6, "1:00"), (305, "5:05"), (3600, "1:00:00"), (3725, "1:02:05")],
)
def test_format_duration(seconds, expected):
    assert _format_duration(seconds) == expected


def test_hr_zone_lines_are_shares_of_whole_workout():
    # Real case: 31-min run with only ~18 min zoned (HR dropout). Zone 4 is
    # 47% of the workout, not 82% of the zoned time.
    lines = _format_hr_zone_lines([0.0, 169.0, 27.0, 877.0, 0.0], 1859.5)
    assert lines == [
        "Time in HR zones:",
        "  Zone 1: 0:00 (0%)",
        "  Zone 2: 2:49 (9%)",
        "  Zone 3: 0:27 (1%)",
        "  Zone 4: 14:37 (47%)",
        "  Zone 5: 0:00 (0%)",
        "  No zone (below zone 1 or no HR): 13:06 (42%)",
    ]


def test_hr_zone_lines_no_unzoned_line_under_a_minute():
    lines = _format_hr_zone_lines([30.0, 402.0, 2433.0, 0.0, 0.0], 2880.3)
    assert not any("No zone" in line for line in lines)


def test_hr_zone_lines_never_exceed_100_percent():
    # Zones can add up to slightly more than the duration.
    lines = _format_hr_zone_lines([100.0, 200.0, 0.0, 0.0, 0.0], 290.0)
    assert lines[1:3] == ["  Zone 1: 1:40 (33%)", "  Zone 2: 3:20 (67%)"]


@pytest.mark.parametrize("zones", [None, [0.0] * 5])
def test_hr_zone_lines_empty(zones):
    assert _format_hr_zone_lines(zones, 600.0) == []


def test_summary():
    activity = _activity(name="Morning Run", distance_meters=5000.0, duration_seconds=1500.0)
    assert _build_summary(activity, "km") == "Morning Run — 5.00 km — 5:00/km"


def test_summary_without_details():
    assert _build_summary(_activity(name=None), "km") == "Workout"


def test_description_full():
    activity = _activity(
        distance_meters=2000.0,
        duration_seconds=590.0,
        calories=150.0,
        avg_heart_rate=150,
        max_heart_rate=165,
        elevation_gain_meters=12.0,
        hr_time_in_zone_seconds=[0.0, 290.0, 300.0, 0.0, 0.0],
        splits=[
            _split(1),
            _split(
                2,
                duration_seconds=290.0,
                elapsed_seconds=310.0,
                stopped_seconds=20.0,
                cumulative_elapsed_seconds=610.0,
            ),
        ],
    )
    text = _build_description(activity, "km")
    assert "Distance: 2.00 km" in text
    assert "Average heart rate: 150 bpm (max 165)" in text
    assert "Time in HR zones:" in text
    assert "Elevation gain: 12 m" in text
    # Stopped time only comes from splits.
    assert "Moving time: 9:50 (+0:20 stopped, 10:10 elapsed)" in text
    assert "Splits:" in text
    assert "  km 2: 5:10, 5:00/km (+0:20 stopped) (at 10:10)" in text


def test_description_splits_not_fetched():
    text = _build_description(_activity(splits=None), "km")
    assert "Pace/split detail not fetched" in text


def test_description_no_laps():
    text = _build_description(_activity(splits=[]), "km")
    assert "Splits:" not in text
    assert "not fetched" not in text


def test_split_line_partial_final_split_and_details():
    split = _split(
        3,
        distance_meters=230.0,
        elapsed_seconds=70.0,
        avg_pace_seconds_per_km=304.3,
        avg_heart_rate=158,
        elevation_gain_meters=2.0,
        avg_power_watts=260.0,
        avg_cadence=172.0,
        avg_ground_contact_time_ms=240.0,
        cumulative_elapsed_seconds=670.0,
    )
    assert _format_split_line(split, "km", "km") == (
        "  km 3 (0.23 km): 1:10, 5:04/km · 158 bpm · +2 m · 260 W · 172 spm · 240 ms GCT (at 11:10)"
    )


def test_miles():
    activity = _activity(
        name="Morning Run",
        distance_meters=5000.0,
        duration_seconds=1500.0,
        elevation_gain_meters=100.0,
        splits=[_split(1, elevation_gain_meters=10.0), _split(2), _split(3, distance_meters=500.0)],
    )
    assert _build_summary(activity, "mi") == "Morning Run — 3.11 mi — 8:03/mi"
    text = _build_description(activity, "mi")
    assert "Distance: 3.11 mi" in text
    assert "Average pace: 8:03/mi" in text
    # The watch lapped every km, so the splits are still km.
    assert "  km 1: 5:00, 8:03/mi · +33 ft" in text
    assert "Elevation gain: 328 ft" in text
    assert "  km 3 (0.31 mi): 5:00" in text


@pytest.mark.parametrize(
    ("distances", "expected"),
    [
        ([1000.0, 1001.5, 230.0], "km"),
        ([1609.3, 1610.0, 400.0], "mile"),
        ([1609.3], "mile"),
        ([400.0, 400.0, 400.0], "lap"),
        ([1000.0, 620.0, 1000.0, 50.0], "lap"),
        ([5000.0], "lap"),
        ([0.0], "lap"),
    ],
)
def test_lap_name(distances, expected):
    splits = [_split(i, distance_meters=d) for i, d in enumerate(distances, start=1)]
    assert _lap_name(splits) == expected


def test_mile_and_manual_lap_lines():
    mile = _split(2, distance_meters=1609.344)
    assert _format_split_line(mile, "mile", "mi").startswith("  mile 2: 5:00, 8:03/mi")
    partial = _split(3, distance_meters=1200.0)
    assert _format_split_line(partial, "mile", "mi").startswith("  mile 3 (0.75 mi):")
    lap = _split(1, distance_meters=5000.0)
    assert _format_split_line(lap, "lap", "km").startswith("  lap 1 (5.00 km):")
