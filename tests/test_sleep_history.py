"""Nightly sleep statistics and the import of past nights, against a real recorder."""
import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import StatisticsMeta
from homeassistant.components.recorder.statistics import get_last_statistics, get_metadata
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts import sleep_history
from custom_components.ha_workouts.const import DOMAIN
from custom_components.ha_workouts.coordinator import WorkoutDataUpdateCoordinator
from custom_components.ha_workouts.models import SleepNight, WorkoutData
from custom_components.ha_workouts.sleep_history import (
    async_backfill_sleep,
    async_record_recent_sleep,
    async_write_sleep_statistics,
)
from custom_components.ha_workouts.sources.base import (
    WorkoutSourceError,
    WorkoutSourceRateLimitedError,
    WorkoutSourceReauthRequiredError,
)
from custom_components.ha_workouts.statistics_import import (
    _async_wait_for_writes,
    async_wipe_source_data,
)

pytestmark = pytest.mark.usefixtures("recorder_mock")

SCORE = "ha_workouts:garmin_sleep_score"


@pytest.fixture(autouse=True)
def old_recorder(monkeypatch):
    """Drop unit_class where the recorder predates it, like the pinned test HA."""
    if hasattr(StatisticsMeta, "unit_class"):
        return
    add = sleep_history.async_add_external_statistics

    def _add(hass, metadata, rows):
        add(hass, {k: v for k, v in metadata.items() if k != "unit_class"}, rows)

    monkeypatch.setattr(sleep_history, "async_add_external_statistics", _add)


@pytest.fixture
def today(hass):
    return dt_util.now().date()


def _night(day: date, score=80) -> SleepNight:
    return SleepNight(day, 27000, score, 5400, 15600, None)


async def _stored(hass, statistic_id=SCORE) -> dict[date, float]:
    await _async_wait_for_writes(hass)
    rows = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 5000, statistic_id, False, {"mean", "min", "max"}
    )
    assert all(r["mean"] == r["min"] == r["max"] for r in rows.get(statistic_id, []))
    return {
        dt_util.as_local(dt_util.utc_from_timestamp(r["start"])).date(): r["mean"]
        for r in rows.get(statistic_id, [])
    }


class _Source:
    """Has sleep for every night from `first` on."""

    key = "garmin"
    backfill_chunk_pause_seconds = 0.0

    def __init__(self, first: date, errors=()) -> None:
        self.first = first
        self.errors = list(errors)
        self.requests: list[tuple[date, date]] = []

    async def async_fetch_sleep_range(self, start, end):
        self.requests.append((start, end))
        assert (end - start).days < 31
        if self.errors and (error := self.errors.pop(0)):
            raise error
        days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
        return [_night(day) for day in days if day >= self.first]


async def _backfill(hass, source, days=0):
    with patch.object(sleep_history.asyncio, "sleep", AsyncMock()) as sleep:
        await async_backfill_sleep(hass, "garmin", source, days, asyncio.Lock())
    return [call.args[0] for call in sleep.await_args_list if call.args[0]]


@pytest.mark.parametrize(
    "time_zone",
    ["UTC", "Australia/Adelaide", "America/Los_Angeles", "Pacific/Auckland", "Pacific/Honolulu"],
)
async def test_one_value_per_night_on_the_day_it_ended(hass, time_zone):
    await hass.config.async_set_time_zone(time_zone)
    async_write_sleep_statistics(
        hass, "garmin", [_night(date(2026, 1, 5), 70), _night(date(2026, 7, 6), 90)]
    )
    assert await _stored(hass) == {date(2026, 1, 5): 70, date(2026, 7, 6): 90}
    duration = await _stored(hass, "ha_workouts:garmin_sleep_duration_minutes")
    assert duration == {date(2026, 1, 5): 450, date(2026, 7, 6): 450}
    # Nothing recorded for REM, so there's no empty statistic for it either.
    meta = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_source=DOMAIN)
    )
    assert "ha_workouts:garmin_rem_sleep_minutes" not in meta
    assert meta[SCORE][1]["name"] == "Garmin sleep score"


async def test_writing_a_night_again_replaces_it(hass):
    for score in (70, 75):
        async_write_sleep_statistics(hass, "garmin", [_night(date(2026, 1, 5), score)])
    assert await _stored(hass) == {date(2026, 1, 5): 75}


async def test_import_stops_once_there_is_nothing_older(hass, today):
    source = _Source(first=today - timedelta(days=99))
    await _backfill(hass, source)
    assert len(await _stored(hass)) == 100
    # 4 requests with sleep, then a year of nothing.
    assert len(source.requests) == 16

    # Nothing left to do after a restart.
    source.requests.clear()
    await _backfill(hass, source)
    assert source.requests == []


async def test_import_goes_no_further_than_the_chosen_depth(hass, today):
    source = _Source(first=date(2000, 1, 1))
    await _backfill(hass, source, 90)
    assert min(await _stored(hass)) == today - timedelta(days=90)

    # Choosing more history only fetches the extra days.
    source.requests.clear()
    await _backfill(hass, source, 120)
    assert source.requests == [(today - timedelta(days=120), today - timedelta(days=91))]
    assert len(await _stored(hass)) == 121


async def test_import_retries_then_carries_on_after_a_restart(hass, today):
    down = WorkoutSourceError("504")
    source = _Source(date(2000, 1, 1), [None, WorkoutSourceRateLimitedError("429"), None])
    assert await _backfill(hass, source, 92) == [60]
    assert len(await _stored(hass)) == 93

    source = _Source(date(2000, 1, 1), [None, down, down, TimeoutError(), down])
    assert await _backfill(hass, source, 200) == [60, 300, 900]
    reached = min(await _stored(hass))
    assert reached == today - timedelta(days=123)
    source.requests.clear()
    await _backfill(hass, source, 200)
    assert source.requests[0][1] == reached - timedelta(days=1)
    assert len(await _stored(hass)) == 201


async def test_import_stops_for_a_rejected_key(hass, today, caplog):
    source = _Source(date(2000, 1, 1), [WorkoutSourceReauthRequiredError("bad key")])
    assert await _backfill(hass, source, 90) == []
    assert len(source.requests) == 1
    assert "Traceback" not in caplog.text


async def test_a_long_time_switched_off_imports_again(hass, today):
    source = _Source(first=date(2000, 1, 1))
    await _backfill(hass, source, 60)
    source.requests.clear()

    # A poll 20 days later overlaps what's there; one 60 days later doesn't.
    later = today + timedelta(days=20)
    await async_record_recent_sleep(hass, "garmin", [_night(later)], later)
    assert await sleep_history._async_imported_back_to(hass, "garmin", later) is not None
    much_later = later + timedelta(days=60)
    await async_record_recent_sleep(hass, "garmin", [_night(much_later)], much_later)
    assert await sleep_history._async_imported_back_to(hass, "garmin", much_later) is None


async def test_polls_save_new_nights_and_corrections(hass, today):
    entry = MockConfigEntry(domain=DOMAIN, data={"source_type": "garmin"})
    entry.add_to_hass(hass)
    source = AsyncMock(key="garmin")
    coordinator = WorkoutDataUpdateCoordinator(hass, entry, source)
    yesterday = today - timedelta(days=1)
    for nights, expected in (
        ([_night(yesterday, 70)], {yesterday: 70}),
        ([_night(yesterday, 72), _night(today, 81)], {yesterday: 72, today: 81}),
    ):
        source.async_fetch.return_value = WorkoutData(sleep_nights=nights)
        await coordinator._async_update_data()
        assert await _stored(hass) == expected

    with patch.object(sleep_history, "async_add_external_statistics") as add:
        await coordinator._async_update_data()
    add.assert_not_called()


async def test_removing_the_source_removes_its_sleep(hass, today):
    source = _Source(first=date(2000, 1, 1))
    await _backfill(hass, source, 30)
    assert await _stored(hass)
    await async_wipe_source_data(hass, "garmin")
    assert await _stored(hass) == {}
    assert await sleep_history._async_imported_back_to(hass, "garmin", today) is None
