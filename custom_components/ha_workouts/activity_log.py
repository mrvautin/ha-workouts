"""Persisted, per-config-entry log of individual activities (with splits, when
available), queryable by date range.

This exists because HA's CalendarEntity (see calendar.py) must answer "what
happened between date A and date B" — the coordinator only ever holds
whatever a single poll returned, never a queryable history. The long-term
statistics tables (statistics_import.py) aren't a substitute either: they
store per-activity-type cumulative totals for charting, not individual
activity records, and have no per-km split detail at all.

Uses HA's Store helper (a debounced-write JSON file under .storage/) rather
than the recorder database — this data isn't a time-series metric the
recorder's statistics/history machinery is built for, and Store's
load-everything-into-memory model is a fine fit for what's realistically a few
hundred to a few thousand activities over the life of an install.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, fields, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .backfill_progress import BackfillProgress
from .const import SPLITS_BACKFILL_BACKOFF_SECONDS, SPLITS_BACKFILL_PAUSE_SECONDS
from .models import Activity, ActivitySplit, ActivityType
from .sources.base import WorkoutSourceRateLimitedError, WorkoutSourceReauthRequiredError

if TYPE_CHECKING:
    from .sources.garmin import GarminSource

_LOGGER = logging.getLogger(__name__)

_STORAGE_VERSION = 1

#: One failure is probably that activity; several in a row, Garmin itself.
_SPLITS_FAILURES_BEFORE_BACKING_OFF = 3


def _store(hass: HomeAssistant, entry_slug: str) -> Store[list[dict]]:
    return Store(hass, _STORAGE_VERSION, f"ha_workouts_activity_log_{entry_slug}")


def _activity_to_dict(activity: Activity) -> dict:
    data = asdict(activity)
    data["activity_type"] = activity.activity_type.value
    data["start"] = activity.start.isoformat()
    # splits is already a list of plain dicts via asdict()'s recursion into
    # the nested ActivitySplit dataclasses — no further conversion needed.
    return data


def _known_fields(cls: type, data: dict) -> dict:
    """The subset of data whose keys are fields of the dataclass cls.

    Loading by field name (rather than listing each field by hand) means a
    field added to Activity/ActivitySplit later round-trips through the log
    automatically. A hand-written list used to sit here and silently dropped
    every field it didn't name — and since each save rewrites the whole log
    from what was loaded, those fields were then erased from disk too. Keys
    for fields that no longer exist are ignored so old saved data still loads.
    """
    names = {f.name for f in fields(cls)}
    return {key: value for key, value in data.items() if key in names}


def _activity_from_dict(data: dict) -> Activity:
    splits_data = data.get("splits")
    splits = (
        [ActivitySplit(**_known_fields(ActivitySplit, split)) for split in splits_data]
        if splits_data is not None
        else None
    )
    start = datetime.fromisoformat(data["start"])
    if data["source"] == "strava" and start.tzinfo is not None:
        # Strava activities saved before the fix for issue #10 carry a bogus
        # "+00:00" on what is really local wall-clock time. Strip it so they
        # match newly fetched (naive) ones: mixing the two would make sorting
        # by start raise TypeError, and the calendar would show them an
        # offset late.
        start = start.replace(tzinfo=None)
    return Activity(
        **{
            **_known_fields(Activity, data),
            "activity_type": ActivityType(data["activity_type"]),
            "start": start,
            "splits": splits,
        }
    )


async def async_load_activities(hass: HomeAssistant, entry_slug: str) -> dict[str, Activity]:
    """Load the full persisted log, keyed by Activity.source_id."""
    raw = await _store(hass, entry_slug).async_load()
    if not raw:
        return {}
    activities = (_activity_from_dict(item) for item in raw)
    return {activity.source_id: activity for activity in activities}


async def async_get_first_activity_day(hass: HomeAssistant, entry_slug: str) -> date | None:
    """The day of the oldest saved activity, or None if there aren't any."""
    activities = await async_load_activities(hass, entry_slug)
    return min((a.start.date() for a in activities.values()), default=None)


async def async_save_activities(
    hass: HomeAssistant, entry_slug: str, activities: dict[str, Activity]
) -> None:
    """Overwrite the persisted log with the given full set of activities."""
    await _store(hass, entry_slug).async_save([_activity_to_dict(a) for a in activities.values()])


async def async_wipe_activity_log(hass: HomeAssistant, entry_slug: str) -> None:
    """Permanently delete the persisted activity log for entry_slug.

    Used when the last config entry for a source type is removed (see
    __init__.py's async_remove_entry / statistics_import.async_wipe_source_data)
    so a later re-add starts genuinely fresh instead of silently reusing old
    data — entry_slug is a static per-source-type string (e.g. "coros"), not
    tied to any one config entry's id, so this data would otherwise survive
    delete+re-add indefinitely.
    """
    await _store(hass, entry_slug).async_remove()
    await _refresh_revision_store(hass, entry_slug).async_remove()


def _refresh_revision_store(hass: HomeAssistant, entry_slug: str) -> Store[int]:
    return Store(
        hass, _STORAGE_VERSION, f"ha_workouts_activity_refresh_revision_{entry_slug}"
    )


async def async_get_activity_refresh_revision(hass: HomeAssistant, entry_slug: str) -> int:
    """The const.ACTIVITY_REFRESH_REVISION this source's log was last
    refreshed to; 0 if never (any install from before the mechanism existed).
    """
    return await _refresh_revision_store(hass, entry_slug).async_load() or 0


async def async_set_activity_refresh_revision(
    hass: HomeAssistant, entry_slug: str, revision: int
) -> None:
    await _refresh_revision_store(hass, entry_slug).async_save(revision)


async def async_record_activities(
    hass: HomeAssistant, entry_slug: str, new_activities: list[Activity]
) -> None:
    """Merge new_activities into the persisted log (upsert by source_id) and save.

    Upserting rather than only-inserting matters for splits specifically: an
    activity can first be recorded via the live daily poll (with splits, if
    GarminSource.async_fetch fetched them successfully) and later be
    re-encountered by the splits backfill job, or vice-versa if the live fetch
    failed to get splits but the backfill job later fills them in — the later
    write should win rather than the log getting stuck with an incomplete
    first-seen copy forever.
    """
    if not new_activities:
        return
    existing = await async_load_activities(hass, entry_slug)
    for activity in new_activities:
        previous = existing.get(activity.source_id)
        existing[activity.source_id] = (
            _fill_missing_from(activity, previous) if previous else activity
        )
    await async_save_activities(hass, entry_slug, existing)


def _fill_missing_from(incoming: Activity, previous: Activity) -> Activity:
    """incoming, with any field it has no value for (None) taken from previous.

    Different fetch paths return different subsets of an activity: a history
    import never fetches splits (they come from a separate, slow per-activity
    job), and Strava's bulk list has no calories (only its per-day detail call
    does). Replacing the saved record wholesale would wipe those — e.g. every
    history import used to erase all saved splits, forcing the splits backfill
    to re-download them all. A field that genuinely needs clearing must go
    through async_save_activities directly.
    """
    fills = {
        f.name: getattr(previous, f.name)
        for f in fields(Activity)
        if getattr(incoming, f.name) is None and getattr(previous, f.name) is not None
    }
    return replace(incoming, **fills) if fills else incoming


async def async_get_activities_in_range(
    hass: HomeAssistant, entry_slug: str, start_day: date, end_day: date
) -> list[Activity]:
    """Return activities whose start date falls within [start_day, end_day], sorted by start."""
    activities = await async_load_activities(hass, entry_slug)
    in_range = [a for a in activities.values() if start_day <= a.start.date() <= end_day]
    in_range.sort(key=lambda a: a.start)
    return in_range


async def async_get_latest_activity(hass: HomeAssistant, entry_slug: str) -> Activity | None:
    """The most recently started activity in the log, or None if it's empty."""
    activities = await async_load_activities(hass, entry_slug)
    return max(activities.values(), key=lambda a: a.start, default=None)


async def _async_pause_splits_backfill(progress: BackfillProgress, seconds: float) -> None:
    """Wait before the next download, showing a longer wait as backing off."""
    backing_off = seconds > SPLITS_BACKFILL_PAUSE_SECONDS
    if backing_off:
        progress.state = "backing_off"
        progress.notify()
    await asyncio.sleep(seconds)
    if backing_off:
        progress.state = "running"
        progress.notify()


async def async_backfill_activity_splits(
    hass: HomeAssistant,
    entry_slug: str,
    source: GarminSource,
    backfill_days: int,
    progress: BackfillProgress,
    request_lock: asyncio.Lock,
) -> None:
    """Background job: fetch per-km splits for past activities that don't have them yet.

    Garmin-only (the only source with a splits API right now — see
    sources/garmin.py). Shares its depth with the main activity/statistics
    backfill (CONF_BACKFILL_DAYS/"History to import") rather than having its
    own separate setting — deliberately simple, one knob for "how much
    history", even though this job is far more slowly paced than
    async_backfill_activity_statistics: that job fetches whole date ranges in
    a handful of requests, this one needs ONE request PER ACTIVITY, since
    Garmin's API has no batch/bulk splits endpoint. SPLITS_BACKFILL_PAUSE_SECONDS
    between each keeps this well clear of Garmin's rate limits even for a full
    multi-year history, at the cost of the job taking hours for a large depth.

    request_lock is shared with the coordinator's periodic poll and the main
    statistics backfill (see coordinator.py/statistics_import.py) so none of
    them ever send concurrent request streams to Garmin.
    """
    today = dt_util.now().date()
    start_day = date(1970, 1, 1) if backfill_days == 0 else today - timedelta(
        days=backfill_days
    )

    activities = await async_load_activities(hass, entry_slug)
    # splits is None means "never fetched" — see models.Activity's docstring
    # for why that's distinct from an empty list ("fetched, no laps").
    pending = sorted(
        (
            a
            for a in activities.values()
            if a.splits is None and start_day <= a.start.date() <= today
        ),
        key=lambda a: a.start,
        reverse=True,  # most recent first — most likely to matter to the user sooner
    )

    if not pending:
        progress.state = "complete"
        progress.notify()
        return

    progress.state = "running"
    progress.target_day = pending[-1].start.date()
    progress.days_imported_this_run = 0
    progress.notify()

    retrying: set[str] = set()
    not_fetched = failures_in_a_row = 0
    pause = SPLITS_BACKFILL_PAUSE_SECONDS
    try:
        # A failed activity is added to the end of this list, for one more try
        # once everything else is done.
        for i, activity in enumerate(pending):
            if i:
                await _async_pause_splits_backfill(progress, pause)
            pause = SPLITS_BACKFILL_PAUSE_SECONDS
            try:
                async with request_lock:
                    activity.splits = await source.async_fetch_splits(activity.source_id)
            except WorkoutSourceReauthRequiredError:
                # Nothing will work until the user enters a new key, and doing
                # that reloads the entry, which starts this job again.
                raise
            except Exception as err:  # one bad activity must not stop the rest
                _LOGGER.warning(
                    "Could not fetch splits for %s activity %s: %r",
                    entry_slug,
                    activity.source_id,
                    err,
                )
                failures_in_a_row += 1
                if (
                    isinstance(err, WorkoutSourceRateLimitedError)
                    or failures_in_a_row >= _SPLITS_FAILURES_BEFORE_BACKING_OFF
                ):
                    pause = SPLITS_BACKFILL_BACKOFF_SECONDS
                if activity.source_id in retrying:
                    # Still None in the log, so the next start tries it again.
                    not_fetched += 1
                else:
                    retrying.add(activity.source_id)
                    pending.append(activity)
                continue
            failures_in_a_row = 0
            # async_record_activities, NOT a hand-rolled save of the
            # `activities` dict loaded once at the top of this function —
            # this job can run for hours (one request per activity,
            # SPLITS_BACKFILL_PAUSE_SECONDS apart), so that dict is a
            # long-stale snapshot by the time later iterations save. Writing
            # it back wholesale on every iteration was a real, confirmed
            # bug: it silently clobbered fresher data the live coordinator
            # poll wrote for the SAME activity after this job's snapshot was
            # taken (e.g. corrected splits from a bug fix deployed mid-run)
            # right back to the stale pre-snapshot value, repeatedly, for
            # the rest of the job. async_record_activities re-loads the
            # CURRENT on-disk state immediately before merging and saving
            # just this one activity, so a concurrent fresher write always
            # wins rather than being silently overwritten — see its own
            # docstring, which already documents this exact guarantee.
            await async_record_activities(hass, entry_slug, [activity])

            progress.days_imported_this_run += 1
            day = activity.start.date()
            # A retried activity is newer than ones already done.
            if progress.days_imported_this_run == 1 or day < progress.oldest_day_imported:
                progress.oldest_day_imported = day
            progress.notify()

        if not_fetched:
            _LOGGER.warning(
                "Could not fetch splits for %d %s activities; will try again after a restart",
                not_fetched,
                entry_slug,
            )
        progress.state = "complete"
        progress.notify()
    except WorkoutSourceReauthRequiredError as err:
        _LOGGER.warning(
            "Splits import for %s stopped: the sign-in details were rejected", entry_slug
        )
        progress.state = "error"
        progress.error = str(err)
        progress.notify()
    except Exception as err:  # surfaced to the status sensor, not raised
        _LOGGER.exception("Splits backfill failed for %s", entry_slug)
        progress.state = "error"
        progress.error = str(err)
        progress.notify()
