"""Activity log persistence: save/load round trip, merge-on-save, revision."""
from datetime import date, datetime

from custom_components.ha_workouts.activity_log import (
    _activity_from_dict,
    _activity_to_dict,
    async_get_activities_in_range,
    async_get_activity_refresh_revision,
    async_load_activities,
    async_record_activities,
    async_reset_single_whole_activity_splits,
    async_save_activities,
    async_set_activity_refresh_revision,
    async_wipe_activity_log,
)
from custom_components.ha_workouts.models import Activity, ActivitySplit, ActivityType

SLUG = "garmin"


def _split(**kwargs) -> ActivitySplit:
    defaults = {
        "index": 1,
        "distance_meters": 1000.0,
        "duration_seconds": 300.0,
        "elapsed_seconds": 300.0,
        "cumulative_distance_meters": 1000.0,
        "cumulative_elapsed_seconds": 300.0,
    }
    return ActivitySplit(**{**defaults, **kwargs})


def _activity(source_id="1", **kwargs) -> Activity:
    defaults = {
        "source": "garmin",
        "source_id": source_id,
        "activity_type": ActivityType.RUNNING,
        "start": datetime(2026, 12, 6, 7, 0),
        "duration_seconds": 1800.0,
        "distance_meters": 5000.0,
    }
    return Activity(**{**defaults, **kwargs})


def test_round_trip_keeps_every_field():
    # Regression: the loader used to rebuild only a hand-written list of
    # fields, silently dropping cadence, power, training effect, etc.
    activity = _activity(
        calories=400.0,
        avg_heart_rate=150,
        name="Run",
        splits=[_split(avg_cadence=170.0, avg_power_watts=250.0)],
        hr_time_in_zone_seconds=[1.0, 2.0, 3.0, 4.0, 5.0],
        avg_running_cadence_spm=172.0,
        avg_power_watts=255.0,
        aerobic_training_effect=3.1,
        aerobic_training_effect_label="IMPROVING_AEROBIC_BASE_8",
        training_load=88.5,
        fastest_split_5km_seconds=1500.0,
    )
    assert _activity_from_dict(_activity_to_dict(activity)) == activity


def test_load_old_format_record():
    # Saved before newer fields existed, and with a field since removed.
    data = {
        "source": "garmin",
        "source_id": "1",
        "activity_type": "cycling",
        "start": "2025-06-04T19:21:48",
        "duration_seconds": 1859.0,
        "removed_field": 1,
        "splits": [{**_activity_to_dict(_activity(splits=[_split()]))["splits"][0], "legacy": 2}],
    }
    activity = _activity_from_dict(data)
    assert activity.activity_type == ActivityType.CYCLING
    assert activity.training_load is None
    assert activity.hr_time_in_zone_seconds is None
    assert len(activity.splits) == 1


def test_load_strips_legacy_strava_utc_offset():
    # Issue #10: older Strava records carry a bogus +00:00.
    data = _activity_to_dict(_activity(source="strava"))
    data["start"] = "2026-12-06T07:00:00+00:00"
    activity = _activity_from_dict(data)
    assert activity.start == datetime(2026, 12, 6, 7, 0)
    assert activity.start.tzinfo is None


def test_load_keeps_offset_for_other_sources():
    data = _activity_to_dict(_activity())
    data["start"] = "2026-12-06T07:00:00+00:00"
    assert _activity_from_dict(data).start.tzinfo is not None


async def test_save_and_load(hass):
    activity = _activity(training_load=80.0)
    await async_save_activities(hass, SLUG, {activity.source_id: activity})
    assert await async_load_activities(hass, SLUG) == {"1": activity}


async def test_load_empty(hass):
    assert await async_load_activities(hass, SLUG) == {}


async def test_record_keeps_saved_values_missing_from_new_fetch(hass):
    # A history import never fetches splits, and Strava's bulk list has no
    # calories; neither may wipe what's already saved.
    saved = _activity(calories=400.0, splits=[_split()])
    await async_record_activities(hass, SLUG, [saved])

    refetched = _activity(training_load=80.0)  # calories/splits None
    await async_record_activities(hass, SLUG, [refetched])

    stored = (await async_load_activities(hass, SLUG))["1"]
    assert stored.calories == 400.0
    assert stored.splits == [_split()]
    assert stored.training_load == 80.0


async def test_record_new_values_win(hass):
    await async_record_activities(hass, SLUG, [_activity(calories=400.0, name="Old")])
    await async_record_activities(hass, SLUG, [_activity(calories=410.0, name="New")])
    stored = (await async_load_activities(hass, SLUG))["1"]
    assert (stored.calories, stored.name) == (410.0, "New")


async def test_record_reclassifies_activity_type(hass):
    # A newly mapped type (e.g. Strava EBikeRide, issue #17) must replace
    # the OTHER saved before the mapping existed.
    await async_record_activities(hass, SLUG, [_activity(activity_type=ActivityType.OTHER)])
    await async_record_activities(hass, SLUG, [_activity(activity_type=ActivityType.CYCLING)])
    assert (await async_load_activities(hass, SLUG))["1"].activity_type == ActivityType.CYCLING


async def test_record_keeps_empty_splits_as_fetched_no_laps(hass):
    # [] means "fetched, no laps", which is a value and must not be replaced.
    await async_record_activities(hass, SLUG, [_activity(splits=[_split()])])
    await async_record_activities(hass, SLUG, [_activity(splits=[])])
    assert (await async_load_activities(hass, SLUG))["1"].splits == []


async def test_record_does_not_mutate_callers_activity(hass):
    await async_record_activities(hass, SLUG, [_activity(calories=400.0)])
    incoming = _activity()
    await async_record_activities(hass, SLUG, [incoming])
    assert incoming.calories is None


async def test_record_nothing_is_a_no_op(hass):
    await async_record_activities(hass, SLUG, [])
    assert await async_load_activities(hass, SLUG) == {}


async def test_reset_single_whole_activity_splits(hass):
    stale = _activity("stale", splits=[_split(distance_meters=5000.0)])  # old bug signature
    real_single = _activity("short", distance_meters=1200.0, splits=[_split()])
    multi = _activity("multi", distance_meters=2000.0, splits=[_split(), _split(index=2)])
    await async_save_activities(hass, SLUG, {a.source_id: a for a in (stale, real_single, multi)})

    assert await async_reset_single_whole_activity_splits(hass, SLUG) == 1
    stored = await async_load_activities(hass, SLUG)
    assert stored["stale"].splits is None
    assert stored["short"].splits is not None
    assert len(stored["multi"].splits) == 2
    # Running again finds nothing more to reset.
    assert await async_reset_single_whole_activity_splits(hass, SLUG) == 0


async def test_activities_in_range_sorted_and_inclusive(hass):
    activities = [
        _activity("c", start=datetime(2026, 12, 3, 9)),
        _activity("a", start=datetime(2026, 12, 1, 6)),
        _activity("out", start=datetime(2026, 11, 30, 23)),
        _activity("b", start=datetime(2026, 12, 1, 18)),
    ]
    await async_save_activities(hass, SLUG, {a.source_id: a for a in activities})
    found = await async_get_activities_in_range(hass, SLUG, date(2026, 12, 1), date(2026, 12, 3))
    assert [a.source_id for a in found] == ["a", "b", "c"]


async def test_refresh_revision_defaults_to_zero(hass):
    assert await async_get_activity_refresh_revision(hass, SLUG) == 0


async def test_wipe_clears_log_and_revision(hass):
    await async_save_activities(hass, SLUG, {"1": _activity()})
    await async_set_activity_refresh_revision(hass, SLUG, 3)
    assert await async_get_activity_refresh_revision(hass, SLUG) == 3

    await async_wipe_activity_log(hass, SLUG)
    assert await async_load_activities(hass, SLUG) == {}
    assert await async_get_activity_refresh_revision(hass, SLUG) == 0
