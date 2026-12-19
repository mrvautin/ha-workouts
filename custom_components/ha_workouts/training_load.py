"""Recent training load, added up from each activity's own load.

Garmin's acute and chronic load aren't in its Personal API, so these are plain
totals and won't exactly match the numbers in Garmin Connect.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta

from .models import Activity, TrainingLoad


def calculate_training_load(activities: Iterable[Activity], today: date) -> TrainingLoad:
    """Load over the 7 and 28 days up to and including today.

    A value stays None until the activities go back far enough to cover its
    days. Otherwise a new user's ratio would look dangerously high.
    """
    loads = [(a.start.date(), a.training_load) for a in activities if a.training_load is not None]
    first_day = min((day for day, _ in loads), default=None)

    def total(days: int) -> float | None:
        start = today - timedelta(days=days - 1)
        if first_day is None or first_day > start:
            return None
        return sum(load for day, load in loads if start <= day <= today)

    last_7_days, last_28_days = total(7), total(28)
    weekly_average = None if last_28_days is None else last_28_days / 4
    return TrainingLoad(
        last_7_days=last_7_days,
        weekly_average=weekly_average,
        ratio=last_7_days / weekly_average if weekly_average else None,
    )
