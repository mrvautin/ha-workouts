"""One-time activity log refresh (const.ACTIVITY_REFRESH_REVISION) and the
rate-limit backoff it shares with the history import."""
import asyncio
from datetime import date, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ha_workouts import statistics_import
from custom_components.ha_workouts.activity_log import (
    async_get_activity_refresh_revision,
    async_load_activities,
    async_save_activities,
    async_set_activity_refresh_revision,
)
from custom_components.ha_workouts.const import ACTIVITY_REFRESH_REVISION
from custom_components.ha_workouts.models import Activity, ActivitySplit, ActivityType
from custom_components.ha_workouts.sources.base import WorkoutSourceRateLimitedError
from custom_components.ha_workouts.statistics_import import (
    _fetch_chunk_with_backoff,
    async_refresh_activity_log,
)

SLUG = "garmin"
SPLIT = ActivitySplit(1, 1000.0, 300.0, 300.0, 1000.0, 300.0)


def _at(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time())


class FakeSource:
    """Returns a fully-populated bulk-fetch Activity (no splits, no calories,
    as a real history fetch would) for each day in `days`."""

    backfill_chunk_pause_seconds = 0

    def __init__(self, days, fail=False):
        self.days = days
        self.fail = fail
        self.calls = []

    async def async_fetch_activities_range(self, start, end):
        self.calls.append((start, end))
        if self.fail:
            raise RuntimeError("network down")
        return [
            Activity(
                "garmin",
                str(i),
                ActivityType.RUNNING,
                _at(day),
                1800.0,
                5000.0,
                training_load=80.0,
                hr_time_in_zone_seconds=[1.0, 2.0, 3.0, 4.0, 5.0],
            )
            for i, day in enumerate(self.days)
            if start <= day <= end
        ]


def _ha_today() -> date:
    # HA's own "today" (the test harness runs in US/Pacific), which is what
    # the refresh uses, not the machine's local date.
    return dt_util.now().date()


@pytest.fixture
def days(hass):
    today = _ha_today()
    return [today, today - timedelta(days=100), today - timedelta(days=400)]


async def _save_stale(hass, days):
    """Saved activities as the old loader left them: detail lost, but with
    splits and calories that the refresh must keep."""
    stale = [
        Activity("garmin", str(i), ActivityType.RUNNING, _at(day), 1800.0, 5000.0,
                 calories=400.0, splits=[SPLIT])
        for i, day in enumerate(days)
    ]
    await async_save_activities(hass, SLUG, {a.source_id: a for a in stale})


async def test_new_install_is_marked_current_without_fetching(hass, days):
    source = FakeSource(days)
    await async_refresh_activity_log(hass, SLUG, source, asyncio.Lock())
    assert source.calls == []
    assert await async_get_activity_refresh_revision(hass, SLUG) == ACTIVITY_REFRESH_REVISION


async def test_refresh_restores_fields_and_keeps_splits(hass, days):
    await _save_stale(hass, days)
    source = FakeSource(days)
    await async_refresh_activity_log(hass, SLUG, source, asyncio.Lock())

    stored = await async_load_activities(hass, SLUG)
    for activity in stored.values():
        assert activity.training_load == 80.0
        assert activity.hr_time_in_zone_seconds == [1.0, 2.0, 3.0, 4.0, 5.0]
        assert activity.splits == [SPLIT]
        assert activity.calories == 400.0
    assert await async_get_activity_refresh_revision(hass, SLUG) == ACTIVITY_REFRESH_REVISION


async def test_refresh_covers_saved_span_in_90_day_chunks(hass, days):
    await _save_stale(hass, days)
    source = FakeSource(days)
    await async_refresh_activity_log(hass, SLUG, source, asyncio.Lock())

    # Newest chunk first, ending at today; oldest chunk starts at the
    # earliest saved activity; chunks are contiguous and at most 90 days.
    assert source.calls[0][1] == _ha_today()
    assert source.calls[-1][0] == min(days)
    for (start, _end), (_, next_end) in zip(source.calls, source.calls[1:], strict=False):
        assert next_end == start - timedelta(days=1)
    assert all((end - start).days < 90 for start, end in source.calls)


async def test_refresh_ignores_missing_start_dates(hass, days):
    # Garmin's parser uses datetime.min for a missing start; that must not
    # send the refresh walking back ~2,000 years.
    await _save_stale(hass, days)
    stored = await async_load_activities(hass, SLUG)
    stored["no-start"] = Activity("garmin", "no-start", ActivityType.OTHER, datetime.min, 0.0)
    await async_save_activities(hass, SLUG, stored)

    source = FakeSource(days)
    await async_refresh_activity_log(hass, SLUG, source, asyncio.Lock())
    assert source.calls[-1][0] == min(days)


async def test_failed_refresh_does_not_save_revision(hass, days):
    await _save_stale(hass, days)
    await async_refresh_activity_log(hass, SLUG, FakeSource(days, fail=True), asyncio.Lock())
    assert await async_get_activity_refresh_revision(hass, SLUG) == 0


async def test_refresh_runs_once_per_revision(hass, days, monkeypatch):
    await _save_stale(hass, days)
    await async_refresh_activity_log(hass, SLUG, FakeSource(days), asyncio.Lock())

    again = FakeSource(days)
    await async_refresh_activity_log(hass, SLUG, again, asyncio.Lock())
    assert again.calls == []

    # A release bumping the revision makes it run once more.
    monkeypatch.setattr(
        statistics_import, "ACTIVITY_REFRESH_REVISION", ACTIVITY_REFRESH_REVISION + 1
    )
    bumped = FakeSource(days)
    await async_refresh_activity_log(hass, SLUG, bumped, asyncio.Lock())
    assert bumped.calls
    assert await async_get_activity_refresh_revision(hass, SLUG) == ACTIVITY_REFRESH_REVISION + 1


async def test_refresh_skipped_when_already_ahead(hass, days):
    await _save_stale(hass, days)
    await async_set_activity_refresh_revision(hass, SLUG, ACTIVITY_REFRESH_REVISION + 5)
    source = FakeSource(days)
    await async_refresh_activity_log(hass, SLUG, source, asyncio.Lock())
    assert source.calls == []


class RateLimitedSource:
    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    async def async_fetch_activities_range(self, start, end):
        self.calls += 1
        if self.calls <= self.failures:
            raise WorkoutSourceRateLimitedError("429")
        return ["ok"]


@pytest.fixture
def fast_backoff(monkeypatch):
    monkeypatch.setattr(statistics_import, "_RATE_LIMIT_RETRY_DELAYS", (0.001, 0.001, 0.001))


async def test_backoff_retries_after_rate_limit(fast_backoff):
    source = RateLimitedSource(failures=2)
    progress = statistics_import.BackfillProgress()
    result = await _fetch_chunk_with_backoff(
        source, date(2026, 1, 1), date(2026, 3, 31), progress, asyncio.Lock()
    )
    assert result == ["ok"]
    assert source.calls == 3
    assert progress.state == "running"


async def test_backoff_gives_up_after_last_retry(fast_backoff):
    source = RateLimitedSource(failures=10)
    with pytest.raises(WorkoutSourceRateLimitedError):
        await _fetch_chunk_with_backoff(
            source, date(2026, 1, 1), date(2026, 3, 31),
            statistics_import.BackfillProgress(), asyncio.Lock(),
        )
    assert source.calls == 4  # first try + 3 retries
