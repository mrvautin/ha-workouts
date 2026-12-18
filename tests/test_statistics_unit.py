"""Distance statistics stored in km or miles, against a real recorder."""
import asyncio
from datetime import date, datetime, timedelta

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import StatisticsMeta
from homeassistant.components.recorder.statistics import get_last_statistics, get_metadata
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts import sensor, statistics_import
from custom_components.ha_workouts.activity_log import async_save_activities
from custom_components.ha_workouts.const import (
    CONF_DISTANCE_UNIT,
    CONF_SOURCE_TYPE,
    CONF_WEBHOOK_ID,
    CONF_WEEK_START_DAY,
    DOMAIN,
)
from custom_components.ha_workouts.models import Activity, ActivityType, WorkoutData
from custom_components.ha_workouts.statistics_import import (
    _async_wait_for_writes,
    _rewrite_metric_series,
    async_apply_activity_deltas,
    async_check_statistics_consistency,
    async_get_lifetime_total,
    async_sync_statistics_unit,
)

ID = "ha_workouts:garmin_running_distance_km"
RUN = ActivityType.RUNNING
KM_PER_MILE = 1.609344


def _run(day: date, km: float) -> Activity:
    start = datetime.combine(day, datetime.min.time()).replace(hour=7)
    return Activity("garmin", str(day), RUN, start, 1800.0, distance_meters=km * 1000)


@pytest.fixture(autouse=True)
def old_recorder(monkeypatch):
    """Drop unit_class where the recorder predates it, like the pinned test HA."""
    if hasattr(StatisticsMeta, "unit_class"):
        return
    add = statistics_import.async_add_external_statistics

    def _add(hass, metadata, rows):
        add(hass, {k: v for k, v in metadata.items() if k != "unit_class"}, rows)

    monkeypatch.setattr(statistics_import, "async_add_external_statistics", _add)


@pytest.fixture(autouse=True)
def fresh_locks(monkeypatch):
    """The locks are module-wide, but each test has its own event loop."""
    monkeypatch.setattr(statistics_import, "_statistic_write_locks", {})


@pytest.fixture
def today():
    return dt_util.now().date()


@pytest.fixture
async def entry(recorder_mock, hass, today):
    """A Garmin source in km with 5, 6 and 7 km on the three days before today."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SOURCE_TYPE: "garmin"})
    entry.add_to_hass(hass)
    runs = [_run(today - timedelta(days=ago), km) for ago, km in ((3, 5), (2, 6), (1, 7))]
    await async_save_activities(hass, "garmin", {r.source_id: r for r in runs})
    await _rewrite(hass, runs)
    return entry


async def _rewrite(hass, runs):
    days = [r.start.date() for r in runs]
    buckets = {r.start.date(): [r] for r in runs}
    await _rewrite_metric_series(
        hass, "garmin", ID, RUN, "distance_km", buckets, min(days), max(days)
    )


def _set_unit(hass, entry, unit):
    hass.config_entries.async_update_entry(entry, options={CONF_DISTANCE_UNIT: unit})


async def _stored(hass, statistic_id=ID):
    """Raw stored (unit, name, sums oldest first), as a chart would read them."""
    await _async_wait_for_writes(hass)

    def _query():
        meta = get_metadata(hass, statistic_ids={statistic_id})[statistic_id][1]
        rows = get_last_statistics(hass, 100, statistic_id, False, {"sum", "state"})[
            statistic_id
        ]
        assert all(r["sum"] == r["state"] for r in rows)
        return meta["unit_of_measurement"], meta["name"], [r["sum"] for r in rows][::-1]

    return await get_instance(hass).async_add_executor_job(_query)


def _miles(*kms):
    return pytest.approx([km / KM_PER_MILE for km in kms])


async def test_convert_to_miles_and_back(hass, entry):
    assert await _stored(hass) == ("km", "Garmin running distance km", [5, 11, 18])

    _set_unit(hass, entry, "mi")
    await async_sync_statistics_unit(hass, "garmin")
    assert await _stored(hass) == ("mi", "Garmin running distance mi", _miles(5, 11, 18))
    # Sensors still get km.
    assert await async_get_lifetime_total(hass, ID) == pytest.approx(18)

    # Running it again must not convert twice.
    await async_sync_statistics_unit(hass, "garmin")
    assert (await _stored(hass))[2] == _miles(5, 11, 18)

    _set_unit(hass, entry, "km")
    await async_sync_statistics_unit(hass, "garmin")
    assert await _stored(hass) == (
        "km",
        "Garmin running distance km",
        pytest.approx([5, 11, 18]),
    )


async def _add_todays_run(hass, today):
    runs = [
        _run(today - timedelta(days=ago), km) for ago, km in ((3, 5), (2, 6), (1, 7), (0, 10))
    ]
    await async_save_activities(hass, "garmin", {r.source_id: r for r in runs})
    await async_apply_activity_deltas(
        hass, "garmin", ID, RUN, "distance_km", {today: [(str(today), 10.0)]}
    )


async def test_new_activity_and_backfill_keep_a_miles_series_in_miles(
    hass, entry, today, caplog
):
    _set_unit(hass, entry, "mi")
    await async_sync_statistics_unit(hass, "garmin")
    await _add_todays_run(hass, today)
    assert await _stored(hass) == ("mi", "Garmin running distance mi", _miles(5, 11, 18, 28))

    # A backfill rewrites part of the series, leaving rows either side of it.
    await _rewrite(hass, [_run(today - timedelta(days=1), 7)])
    assert (await _stored(hass))[2] == _miles(5, 11, 18, 28)

    await async_check_statistics_consistency(hass, "garmin")
    assert "non-monotonic" not in caplog.text


@pytest.mark.parametrize(
    ("yesterday_km", "expected"),
    [(8, [5, 11, 19, 29]), (5, [5, 11, 16, 26]), (7, [5, 11, 18, 28])],
)
async def test_backfill_changing_yesterday_keeps_todays_distance(
    hass, entry, today, yesterday_km, expected
):
    await _add_todays_run(hass, today)
    await _rewrite(hass, [_run(today - timedelta(days=1), yesterday_km)])
    assert (await _stored(hass))[2] == pytest.approx(expected)


async def test_backfill_before_the_first_saved_day(hass, entry, today):
    # Nothing was stored before the 5, 6 and 7 km days, so all three are kept.
    await _rewrite(hass, [_run(today - timedelta(days=4), 2)])
    assert (await _stored(hass))[2] == pytest.approx([2, 7, 13, 20])


async def test_partial_write_before_conversion_uses_the_stored_unit(hass, entry, today):
    # The option has changed but the conversion hasn't run yet.
    _set_unit(hass, entry, "mi")
    await _add_todays_run(hass, today)
    assert await _stored(hass) == ("km", "Garmin running distance km", [5, 11, 18, 28])


async def test_conversion_racing_a_new_activity(hass, entry, today):
    _set_unit(hass, entry, "mi")
    await asyncio.gather(
        async_sync_statistics_unit(hass, "garmin"), _add_todays_run(hass, today)
    )
    assert await _stored(hass) == ("mi", "Garmin running distance mi", _miles(5, 11, 18, 28))


async def test_conversion_cancelled_before_it_commits(hass, entry, today):
    """Reloading the entry cancels the task, but its queued write still lands."""
    _set_unit(hass, entry, "mi")
    instance = get_instance(hass)
    queued = asyncio.Event()
    original = instance.async_import_statistics

    def _import(*args):
        original(*args)
        queued.set()

    instance.async_import_statistics = _import
    task = hass.async_create_task(async_sync_statistics_unit(hass, "garmin"))
    await queued.wait()
    task.cancel()
    await _add_todays_run(hass, today)
    assert task.cancelled()
    assert await _stored(hass) == ("mi", "Garmin running distance mi", _miles(5, 11, 18, 28))


async def test_new_series_starts_in_the_chosen_unit(recorder_mock, hass, today):
    MockConfigEntry(
        domain=DOMAIN, data={CONF_SOURCE_TYPE: "garmin"}, options={CONF_DISTANCE_UNIT: "mi"}
    ).add_to_hass(hass)
    await _rewrite(hass, [_run(today, 5)])
    assert await _stored(hass) == ("mi", "Garmin running distance mi", _miles(5))
    assert await async_get_lifetime_total(hass, ID) == pytest.approx(5)


async def test_choosing_miles_in_the_options_converts_the_charts(recorder_mock, hass, today):
    """End to end, with Apple Health since it needs no network."""
    statistic_id = "ha_workouts:apple_health_running_distance_km"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Apple Health",
        data={CONF_SOURCE_TYPE: "apple_health", CONF_WEBHOOK_ID: "hook"},
    )
    entry.add_to_hass(hass)
    await _rewrite_metric_series(
        hass, "apple_health", statistic_id, RUN, "distance_km", {today: [_run(today, 5)]},
        today, today,
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (await _stored(hass, statistic_id))[0] == "km"

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {CONF_WEEK_START_DAY: "Monday", CONF_DISTANCE_UNIT: "Miles"}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    unit, _, sums = await _stored(hass, statistic_id)
    assert (unit, sums) == ("mi", _miles(5))
    total = hass.states.get("sensor.apple_health_running_distance_km")
    assert total.attributes["unit_of_measurement"] == "mi"
    assert float(total.state) == pytest.approx(5 / KM_PER_MILE, abs=0.1)


async def test_saving_a_workout_does_not_hold_up_startup(recorder_mock, hass, today, monkeypatch):
    """Startup waits for normal tasks, and the recorder waits for startup."""
    started, recorder_ready = asyncio.Event(), asyncio.Event()

    async def _waits_for_recorder(*args):
        started.set()
        await recorder_ready.wait()

    monkeypatch.setattr(sensor, "async_apply_activity_deltas", _waits_for_recorder)
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_SOURCE_TYPE: "apple_health", CONF_WEBHOOK_ID: "hook"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.async_set_updated_data(WorkoutData(activities=[_run(today, 5)]))
    async with asyncio.timeout(5):
        await started.wait()
        await hass.async_block_till_done()
    recorder_ready.set()
    await hass.async_block_till_done(wait_background_tasks=True)
