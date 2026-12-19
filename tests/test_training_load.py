"""Training load added up from saved activities."""
from datetime import date, datetime, time, timedelta

import pytest

from custom_components.ha_workouts.models import (
    Activity,
    ActivityType,
    TrainingLoad,
    WorkoutData,
)
from custom_components.ha_workouts.sensor import GARMIN_TRAINING_LOAD_SENSORS
from custom_components.ha_workouts.training_load import calculate_training_load

TODAY = date(2026, 12, 19)


def _activities(loads):
    """One activity per {days ago: load}."""
    return [
        Activity(
            "garmin",
            str(ago),
            ActivityType.RUNNING,
            datetime.combine(TODAY - timedelta(days=ago), time(23, 30)),
            1800.0,
            training_load=load,
        )
        for ago, load in loads.items()
    ]


def _load(loads):
    return calculate_training_load(_activities(loads), TODAY)


def test_counts_exactly_7_and_28_days():
    load = _load({0: 100.0, 6: 50.0, 7: 200.0, 27: 10.0, 28: 5000.0})
    assert load == TrainingLoad(last_7_days=150.0, weekly_average=90.0, ratio=150 / 90)


def test_steady_training_has_a_ratio_of_one():
    assert _load({ago: 60.0 for ago in range(60)}).ratio == 1


@pytest.mark.parametrize(
    ("oldest", "known"), [(5, (False, False)), (6, (True, False)), (26, (True, False)), (27, (True, True))]
)
def test_unknown_until_there_is_enough_history(oldest, known):
    load = _load({0: 100.0, oldest: 100.0})
    assert (load.last_7_days is not None, load.weekly_average is not None) == known
    assert (load.ratio is not None) == known[1]


def test_a_week_off():
    assert _load({10: 100.0, 40: 100.0}) == TrainingLoad(0, 25.0, 0)


def test_a_month_off_has_no_ratio():
    assert _load({40: 100.0}) == TrainingLoad(0, 0, None)


def test_activities_without_a_load():
    assert _load({0: None, 30: None}) == TrainingLoad()
    assert _load({0: None, 1: 80.0, 30: 10.0}).last_7_days == 80.0


def test_sensors_round_and_start_unknown():
    def values(data):
        return [d.value_fn(data) for d in GARMIN_TRAINING_LOAD_SENSORS]

    assert values(WorkoutData()) == [None, None, None]
    assert values(WorkoutData(training_load=TrainingLoad(630.4, 938.6, 0.6716))) == [630, 939, 0.67]
