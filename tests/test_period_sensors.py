"""Week/month/year-to-date totals and the monthly totals action."""
from datetime import date, datetime

import pytest

from custom_components.ha_workouts.activity_log import async_save_activities
from custom_components.ha_workouts.models import Activity, ActivityType
from custom_components.ha_workouts.period_sensors import (
    _period_start,
    _sum_activities,
    async_get_monthly_totals,
    async_get_period_totals,
)

SLUG = "garmin"
WEDNESDAY = date(2026, 12, 9)


@pytest.mark.parametrize(
    ("week_start_day", "expected"),
    [
        (0, date(2026, 12, 7)),  # Monday
        (6, date(2026, 12, 6)),  # Sunday
        (2, WEDNESDAY),  # week starts today
        (3, date(2026, 12, 3)),  # Thursday: previous week's
    ],
)
def test_week_start(week_start_day, expected):
    assert _period_start(WEDNESDAY, "week", week_start_day) == expected


def test_month_and_year_start():
    assert _period_start(WEDNESDAY, "month", 0) == date(2026, 12, 1)
    assert _period_start(WEDNESDAY, "year", 0) == date(2026, 1, 1)


def test_unknown_period():
    with pytest.raises(ValueError):
        _period_start(WEDNESDAY, "fortnight", 0)


def _activity(source_id, start, activity_type=ActivityType.RUNNING, **kwargs) -> Activity:
    defaults = {"duration_seconds": 1800.0, "distance_meters": 5000.0, "calories": 400.0}
    return Activity("garmin", source_id, activity_type, start, **{**defaults, **kwargs})


def test_sum_activities_treats_missing_values_as_zero():
    totals = _sum_activities(
        [
            _activity("1", datetime(2026, 12, 1)),
            _activity("2", datetime(2026, 12, 2), distance_meters=None, calories=None),
        ]
    )
    assert totals.distance_km == 5.0
    assert totals.duration_minutes == 60.0
    assert totals.calories == 400.0
    assert totals.activity_count == 2


async def _save(hass, activities):
    await async_save_activities(hass, SLUG, {a.source_id: a for a in activities})


async def test_period_totals(hass):
    await _save(
        hass,
        [
            _activity("this-week", datetime(2026, 12, 8, 7)),
            _activity("today", datetime(2026, 12, 9, 7)),
            _activity("last-week", datetime(2026, 12, 6, 7)),
            _activity("ride", datetime(2026, 12, 8, 17), ActivityType.CYCLING),
        ],
    )
    week = await async_get_period_totals(hass, SLUG, ActivityType.RUNNING, "week", WEDNESDAY, 0)
    month = await async_get_period_totals(hass, SLUG, ActivityType.RUNNING, "month", WEDNESDAY, 0)
    assert week.activity_count == 2
    assert week.distance_km == 10.0
    assert month.activity_count == 3


async def test_monthly_totals(hass):
    await _save(
        hass,
        [
            _activity("1", datetime(2025, 3, 10)),
            _activity("2", datetime(2025, 3, 20), distance_meters=2500.0),
            _activity("3", datetime(2026, 1, 5)),
            _activity("ride", datetime(2026, 1, 6), ActivityType.CYCLING),
        ],
    )
    result = await async_get_monthly_totals(
        hass, SLUG, ActivityType.RUNNING, "distance_km", [2026, 2025], date(2026, 2, 15)
    )
    assert list(result) == ["2025", "2026"]
    assert result["2025"][2] == 7.5
    assert result["2025"][0] == 0.0
    assert result["2026"][:2] == [5.0, 0.0]
    # Months after the current one are None so charts stop at today.
    assert result["2026"][2:] == [None] * 10

    miles = await async_get_monthly_totals(
        hass, SLUG, ActivityType.RUNNING, "distance_mi", [2025], date(2026, 2, 15)
    )
    assert miles["2025"][2] == 4.66
