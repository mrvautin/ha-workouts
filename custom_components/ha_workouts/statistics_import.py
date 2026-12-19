"""Backfills per-activity-type long-term statistics from historical activity data.

Imports lifetime-cumulative running totals (distance/duration/calories per
ActivityType, never resetting) into HA's recorder statistics tables as EXTERNAL
statistics (statistic_id like "ha_workouts:garmin_running_distance_km", source=
DOMAIN) via async_add_external_statistics — the same mechanism the Energy
dashboard uses for non-entity data sources — so Statistics Graph cards have
useful history immediately after setup instead of growing from zero.

External, rather than entity-attached (sensor.*) statistics, is a deliberate
choice, not the original design: an entity-attached statistic_id is expected by
HA's recorder to be driven by that entity's own state_class (see
homeassistant/components/sensor/recorder.py's compile_statistics), which
auto-compiles its OWN competing sum from live state history the moment
state_class is set — independently of, and inconsistent with, statistics we
import ourselves. Leaving state_class unset avoids that auto-compile, but then
trips a *different* built-in mechanism: sensor/recorder.py's
update_statistics_issues creates a permanent "entity no longer has a state
class" repair notice for any sensor.* statistic_id that still has metadata with
source="recorder" but no live state_class — which is unavoidable for us, since
async_import_statistics requires source to equal "recorder" for any
entity-shaped statistic_id. There's no supported way to have both a
state_class-free entity AND a clean repair-free entity-attached statistic.
External statistics sidestep this entirely: HA's compile_statistics and the
repair check both only ever look at real sensor.* entity states, so a
colon-separated statistic_id is invisible to both, permanently — see
homeassistant/components/kitchen_sink/__init__.py's own use of this same
pattern (energy_consumption_kwh, gas_consumption_m3, etc.) for the sanctioned
precedent. The sensor.* entity itself (see sensor.py's CumulativeActivitySensor)
still exists and shows the live running total, but carries no statistics of its
own — statistic_id_slug() below is what backs the actual chartable history.

IMPORTANT: `sum` must be genuinely cumulative-forever, not a per-day or per-period
total. HA's Statistics Graph card computes both its "Sum" and "Change" stat types
as a pure diff of the `sum` column between two points (see
homeassistant/components/recorder/statistics.py, `_augment_result_with_change` and
the frontend's statistics-chart-data.ts) — neither mode consults `last_reset` at
read time; that field only affects how the recorder accumulates `sum` from a live
entity's changing *state* during compilation, and has no effect on how already-
stored `sum` values are diffed back out for a chart. A `sum` that resets to ~0 each
day will therefore always show a large spurious negative "change" spike on every
reset boundary, no matter what `last_reset` is set to. The correct pattern (per HA's
own sensor entity docs) is a monotonically non-decreasing `sum`, like a utility
meter's lifetime total — Change mode's period-boundary diffing is what turns that
into "how much this day/week/month" bars, not resets baked into the stored data.

The live per-activity-type sensors (sensor.py's CumulativeActivitySensor) match
this: they report a running lifetime total, seeded from this backfill's last
imported value on first start, not "today's total from scratch".

The import is gap-aware: it checks whether the full requested range [floor_day,
yesterday] is already covered by statistics for each sensor. If it's fully covered,
nothing is re-fetched — this makes re-running the backfill (e.g. after extending the
configured depth) cheap. If ANY gap exists anywhere in the range — not just at the
oldest edge — the entire range is re-fetched and the complete cumulative series is
rewritten from scratch (running total recomputed day-by-day over the whole range).

This "recompute whole range on any gap" design, rather than trying to detect and
patch individual holes by anchoring new segments onto their neighbors, is
deliberately simple: a gap can appear anywhere (e.g. if HA restarts mid-backfill,
interrupting a long multi-chunk fetch after only some chunks were processed — the
accumulated activities for the whole run are only imported once ALL chunks finish,
so an interruption silently drops the entire in-progress range with no partial
statistics written). Anchoring a new segment onto one existing neighbor only works
when the gap is at the series' edge; a mid-series hole has real data on both sides,
which an anchor-and-prepend approach can't reconcile without risking a different
kind of inconsistency. Recomputing the whole series from re-fetched activity data
is self-healing after any such interruption, at the cost of more API calls when a
gap does need filling (never on a fully-covered re-run).

Runs as a background task (kicked off from sensor.async_setup_entry) and reports its
own progress via BackfillProgress so a status sensor can surface it to the user.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.const import UnitOfLength
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .activity_log import (
    async_get_activities_in_range,
    async_get_activity_refresh_revision,
    async_load_activities,
    async_record_activities,
    async_set_activity_refresh_revision,
    async_wipe_activity_log,
)
from .backfill_progress import BackfillProgress
from .const import ACTIVITY_REFRESH_REVISION, DOMAIN
from .models import Activity, ActivityType
from .personal_bests import (
    async_has_scanned_history_for_bests,
    async_mark_history_scanned_for_bests,
    async_update_personal_bests,
    async_wipe_personal_bests,
    async_wipe_personal_bests_scanned_flag,
)
from .sleep_history import async_wipe_sleep_history, sleep_statistic_ids
from .sources.base import (
    WorkoutSource,
    WorkoutSourceRateLimitedError,
    WorkoutSourceReauthRequiredError,
)
from .units import METERS_PER_KM, METERS_PER_MILE, get_source_distance_unit

_LOGGER = logging.getLogger(__name__)

#: Activity types that get a distance sensor in addition to duration/calories.
DISTANCE_ACTIVITY_TYPES = {
    ActivityType.RUNNING,
    ActivityType.CYCLING,
    ActivityType.SWIMMING,
    ActivityType.WALKING,
    ActivityType.HIKING,
}

# Both sources paginate in a handful of requests per chunk (Garmin: 20
# activities/request; Strava: up to 200/request but with a tighter 100
# reads/15min budget). 90-day chunks cuts a 5-year backfill to ~21 outer
# requests instead of ~61. The pause between chunks is per-source (see
# WorkoutSource.backfill_chunk_pause_seconds) since Garmin's undocumented
# limit warrants more headroom than Strava's published one.
_CHUNK_DAYS = 90
# If the source still rate-limits us despite the pacing above, back off and
# retry rather than aborting a multi-year import over one transient 429.
_RATE_LIMIT_RETRY_DELAYS = (60, 300, 900)  # 1 min, 5 min, 15 min

# For "All available history" (backfill_days=0, start_day=1970-01-01): once
# at least one activity has been seen, stop walking further back after this
# many consecutive empty chunks. Without this, an account with a real
# history of only, say, a few months would still walk chunk-by-chunk all the
# way back to 1970 — every one of those chunks genuinely empty, but each one
# still costs a full request + backfill_chunk_pause_seconds wait, for no
# benefit. This is a real bug that was hit in practice: a real account's
# backfill was still fetching chunks back to 2018 with zero real data past
# ~Feb 2026. 6 consecutive empty chunks means a break of up to 18 months
# MID-HISTORY (e.g. an injury) never stops the walk, wherever the chunk edges
# fall, while still cutting off a many-years-long walk through empty history.
#
# Deliberately gated on "at least one activity has been seen" (see
# seen_any_activity below) rather than counting from the very first chunk —
# originally it counted unconditionally, which meant an account whose most
# RECENT ~270+ days were empty (e.g. returning after a long break, or a
# freshly-connected account idle since last season) would hit this early-
# stop before ever reaching any real activity, permanently caching that
# recent boundary as "the earliest known day" and walling off all genuine
# older history on every future run (GitHub issue #1 — confirmed reproducible
# and fixed by this gating). The looser threshold below
# (_CONSECUTIVE_EMPTY_CHUNKS_BEFORE_ANY_ACTIVITY) still protects a genuinely
# empty/new account from grinding all the way to 1970.
_CONSECUTIVE_EMPTY_CHUNKS_TO_STOP = 6

# Looser counterpart to _CONSECUTIVE_EMPTY_CHUNKS_TO_STOP above, used ONLY
# before any activity has been seen at all (seen_any_activity is still
# False) — has to tolerate however long someone's trailing inactivity has
# been (could genuinely be a year or more between an old account's last
# activity and today) without falsely giving up before reaching their real,
# older history. 20 consecutive empty chunks is ~5 years of zero activity
# with nothing found yet; past that, it's reasonable to conclude the account
# genuinely has no history at all. Unlike the post-activity case, reaching
# this threshold does NOT cache anything via async_set_earliest_known_activity_day
# — "no activity found anywhere in the walked range" is not a confirmed
# boundary the way "empty chunks immediately behind real activity" is, so
# there's nothing safe to persist; the next run will walk it again (bounded,
# so this is an acceptable repeated cost for a genuinely history-less account).
_CONSECUTIVE_EMPTY_CHUNKS_BEFORE_ANY_ACTIVITY = 20

# Serializes async_apply_activity_deltas calls per statistic_id. Each call reads
# the latest stored sum, computes a new running total, then writes it back —
# a classic read-modify-write race if two calls for the SAME statistic_id ever
# overlap (observed in production: HA startup can fire a CumulativeActivitySensor's
# coordinator listener more than once in quick succession — e.g. its own explicit
# post-seed call plus a coordinator refresh scheduled by listener registration —
# each spawning an unawaited hass.async_create_task(async_apply_activity_deltas(...))
# for the same statistic_id). Without this lock, both calls read the same
# baseline before either writes, so the same day's activity gets added to the
# running total twice — a real, confirmed double-count bug, not hypothetical.
# A plain dict (not weak-keyed) is fine: the number of distinct statistic_ids is
# small and fixed per config entry, so this never grows unbounded.
_statistic_write_locks: dict[str, asyncio.Lock] = {}


def _lock_for(statistic_id: str) -> asyncio.Lock:
    lock = _statistic_write_locks.get(statistic_id)
    if lock is None:
        lock = asyncio.Lock()
        _statistic_write_locks[statistic_id] = lock
    return lock


# Persisted, cross-instance record of which activity source_ids have already
# had their delta applied to each statistic_id. The lock above only prevents
# two writes for the same statistic_id from corrupting each other's read — it
# does NOT stop the same activity's delta being added twice if it's genuinely
# presented to async_apply_activity_deltas more than once (e.g. by two
# separately-constructed CumulativeActivitySensor instances for the same
# statistic_id, each with their own independent in-memory
# _counted_source_ids, coexisting briefly if HA runs async_setup_entry more
# than once for a slow-starting config entry — observed in production via a
# "Setup timed out for bootstrap" warning with multiple concurrent
# async_apply_activity_deltas tasks pending for the same statistic). Each
# entity's own _counted_source_ids remains the fast-path check to avoid
# calling this function at all for activities it's already seen locally; this
# store is the durable backstop that makes a genuine double-call a no-op
# regardless of what caused it. Keyed by statistic_id (not shared across
# metrics) since each metric's write is independent.
_STORAGE_VERSION = 1


class _WritesCommittedTask(RecorderTask):
    """Runs once everything queued before it is committed.

    The recorder has its own SynchronizeTask for this, but what it takes
    differs between Home Assistant versions.
    """

    def __init__(self, done: asyncio.Event) -> None:
        self._done = done

    def run(self, instance: Recorder) -> None:
        instance.hass.loop.call_soon_threadsafe(self._done.set)


async def _async_wait_for_writes(hass: HomeAssistant) -> None:
    """Wait until every statistics write queued so far is committed.

    Not the recorder's own async_block_till_done: that returns straight away if
    its queue is empty, even while the last write is still being committed.
    """
    done = asyncio.Event()
    get_instance(hass).queue_task(_WritesCommittedTask(done))
    await done.wait()


@asynccontextmanager
async def _locked_series(hass: HomeAssistant, statistic_id: str) -> AsyncIterator[None]:
    """Hold _lock_for(statistic_id), with every earlier write already committed.

    The wait matters if a previous holder was cancelled (e.g. the entry was
    reloaded) after queueing a write but before it landed: reading the old
    unit and then writing would leave a series that's part km, part miles.

    Only for background work: the recorder commits nothing until Home Assistant
    has finished starting, so waiting here during setup would block startup.
    """
    async with _lock_for(statistic_id):
        await _async_wait_for_writes(hass)
        yield


def _applied_source_ids_store(hass: HomeAssistant, statistic_id: str) -> Store[list[str]]:
    # statistic_id already only contains slug-safe characters (see
    # statistic_id_slug) other than ":", which Store's key must not contain.
    key = f"ha_workouts_applied_source_ids_{statistic_id.replace(':', '_')}"
    return Store(hass, _STORAGE_VERSION, key)


def entity_id_slug(entry_slug: str, activity_type: ActivityType, metric: str) -> str:
    """Build the entity_id for a per-activity-type live sensor.

    Purely a display entity now — see module docstring. Its entity_id is
    otherwise unrelated to where its statistics are stored (statistic_id_slug).
    """
    return f"sensor.{entry_slug}_{activity_type.value}_{metric}"


def statistic_id_slug(entry_slug: str, activity_type: ActivityType, metric: str) -> str:
    """Build the external statistic_id backing a per-activity-type sensor's history.

    Deliberately NOT entity-shaped (see module docstring for why): this is what
    both the backfill and the live sensor's incremental updates read/write, and
    what Statistics Graph cards should be pointed at for charting.
    """
    return f"{DOMAIN}:{entry_slug}_{activity_type.value}_{metric}"


def _metrics_for(activity_type: ActivityType) -> list[str]:
    metrics = ["duration_minutes", "calories"]
    if activity_type in DISTANCE_ACTIVITY_TYPES:
        metrics.append("distance_km")
    return metrics


_EARLIEST_DAY_STORAGE_VERSION = 1


def _earliest_known_activity_day_store(hass: HomeAssistant, entry_slug: str) -> Store[str]:
    # Not the older "earliest_day" key: those dates came from a shorter stopping
    # rule and moved forward over time, so they're worked out again once.
    return Store(hass, _EARLIEST_DAY_STORAGE_VERSION, f"ha_workouts_history_boundary_{entry_slug}")


async def async_get_earliest_known_activity_day(hass: HomeAssistant, entry_slug: str) -> date | None:
    """Where the history import stopped looking, if it has found that point.

    Lets later imports skip the empty years before it. This is some way before
    the first activity; see activity_log.async_get_first_activity_day for that.
    """
    raw = await _earliest_known_activity_day_store(hass, entry_slug).async_load()
    return date.fromisoformat(raw) if raw else None


async def async_set_earliest_known_activity_day(
    hass: HomeAssistant, entry_slug: str, day: date
) -> None:
    await _earliest_known_activity_day_store(hass, entry_slug).async_save(day.isoformat())


async def async_wipe_source_data(
    hass: HomeAssistant, entry_slug: str, entity_ids: list[str] = []  # noqa: B006
) -> None:
    """Permanently delete every piece of this source's imported data:
    the activity log, the earliest-known-day cache, the per-statistic
    dedup ledgers, the personal-bests record (see personal_bests.py), and
    the recorder's own compiled statistics — both this integration's own
    external ha_workouts:* series AND the plain entity-attached (sensor.*)
    statistics HA auto-compiles for any of our sensors that carry a
    state_class (steps, HRV, recovery, training load, etc.) — entity_ids
    should be every entity_id this config entry ever had, captured BEFORE
    unloading (see __init__.py's async_unload_entry) since the entity
    registry has already forgotten them by the time this runs; omitting
    them just leaves those orphaned statistics behind with a "no state
    available" repair notice instead of failing anything.

    entry_slug is a static per-source-type string (e.g. "coros"), NOT tied to
    any one config entry's id (see sensor.py's async_setup_entry) — so this
    data would otherwise silently survive a delete+re-add of the integration
    forever, which is exactly what happened when a real Coros day-bucketing
    bug (activities parsed in UTC instead of local time) got fixed in code
    but left already-imported activities/statistics stuck under their old,
    wrong dates: _range_fully_covered below considers a day "done" once ANY
    statistics row exists for it, so a plain re-add silently kept the stale,
    wrong data forever instead of re-importing it correctly. Called from
    __init__.py's async_remove_entry, but ONLY when the entry being removed
    is the last one for its source type — see that function for why.
    """
    statistic_ids = [
        statistic_id_slug(entry_slug, activity_type, metric)
        for activity_type in ActivityType
        for metric in _metrics_for(activity_type)
    ] + sleep_statistic_ids(entry_slug) + list(entity_ids)

    # NOT get_instance(hass).async_add_executor_job(lambda: clear_statistics(...)):
    # the recorder's statistics tables may only be touched from the recorder's
    # own dedicated worker thread, not an arbitrary executor thread — calling
    # the low-level clear_statistics directly like that raises "Detected
    # unsafe call not in recorder thread" (confirmed by hitting exactly this
    # in testing). Recorder.async_clear_statistics is the correct entry
    # point: a plain @callback (safe from the event loop) that queues the
    # actual deletion onto the recorder thread — on_done lets us await it
    # actually finishing rather than firing-and-forgetting.
    #
    # on_done is invoked directly from the recorder's worker thread (see
    # ClearStatisticsTask.run), NOT the event loop — asyncio.Event.set isn't
    # thread-safe to call from there, hence call_soon_threadsafe rather than
    # passing done.set directly.
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    get_instance(hass).async_clear_statistics(
        statistic_ids, on_done=lambda: loop.call_soon_threadsafe(done.set)
    )
    await done.wait()
    for statistic_id in statistic_ids:
        await _applied_source_ids_store(hass, statistic_id).async_remove()
    await _earliest_known_activity_day_store(hass, entry_slug).async_remove()
    await Store(
        hass, _EARLIEST_DAY_STORAGE_VERSION, f"ha_workouts_earliest_day_{entry_slug}"
    ).async_remove()
    await async_wipe_activity_log(hass, entry_slug)
    await async_wipe_sleep_history(hass, entry_slug)
    await async_wipe_personal_bests(hass, entry_slug)
    await async_wipe_personal_bests_scanned_flag(hass, entry_slug)


async def async_backfill_activity_statistics(
    hass: HomeAssistant,
    entry_slug: str,
    source: WorkoutSource,
    backfill_days: int,
    progress: BackfillProgress,
    request_lock: asyncio.Lock,
    earliest_override: date | None = None,
) -> None:
    """Ensure statistics fully cover [backfill_days ago, yesterday] for every sensor.

    If the range is already fully covered (checked day-by-day, not just at the
    oldest edge — see module docstring for why), nothing is re-fetched: cheap to
    call again after extending the configured depth. If any gap exists anywhere in
    the range, the whole range is re-fetched and every sensor's cumulative series
    is rewritten from scratch, so a hole left by e.g. an interrupted previous run
    is always self-healing rather than permanent.

    request_lock is held only around each individual chunk fetch (not the whole,
    potentially multi-hour, backfill) — shared with the coordinator's periodic poll
    so the two never send concurrent request streams to the source, while still
    letting the coordinator's poll interleave between backfill chunks rather than
    being blocked for the run's full duration.

    earliest_override (see const.py's CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE) is a
    user-supplied date that, when set, becomes start_day directly — skipping both
    the cached-earliest-day lookup below AND the consecutive-empty-chunks
    auto-detection in the walk itself (the loop's own
    `while chunk_end >= start_day` condition simply stops there). Lets a user who
    already knows their real history's start skip the walk, and doubles as a
    manual fix for anyone whose cached earliest-day value was wrong because of a
    bug in the auto-detection logic that's since been corrected (GitHub issue #1).
    """
    today = dt_util.now().date()
    end_day = today - timedelta(days=1)
    start_day = date(1970, 1, 1) if backfill_days == 0 else today - timedelta(days=backfill_days)

    # Once the start is known, always walk all the way to it. Chunks are counted
    # back from yesterday, so stopping early again would land on a later day
    # each time.
    start_is_known = earliest_override is not None
    if earliest_override is not None:
        start_day = max(start_day, earliest_override)
    else:
        # If a previous run already walked back through empty history and hit
        # the early-stop below, don't re-walk that same confirmed-empty range
        # again — start from whichever is later: the requested depth, or the
        # previously discovered real boundary. Only relevant for "All
        # available history"; for a fixed depth start_day is already bounded
        # and this is a no-op. Skipped entirely when earliest_override is set
        # above — the override is explicitly meant to bypass this cache,
        # including a stale/wrong value cached by the pre-fix bug.
        cached_earliest = await async_get_earliest_known_activity_day(hass, entry_slug)
        start_is_known = cached_earliest is not None
        if cached_earliest is not None and cached_earliest > start_day:
            start_day = cached_earliest

    progress.state = "running"
    # 1970 only means "as far back as there is", so don't show it as a date.
    progress.target_day = start_day if start_day.year > 1970 else None
    progress.days_imported_this_run = 0
    progress.notify()

    try:
        if start_day > end_day:
            progress.state = "complete"
            progress.notify()
            return

        if await _range_fully_covered(hass, entry_slug, start_day, end_day):
            _LOGGER.debug(
                "No backfill gap for %s; [%s, %s] already covered",
                entry_slug,
                start_day,
                end_day,
            )
            progress.state = "complete"
            progress.oldest_day_imported = start_day
            progress.notify()
            return

        by_type_and_day: dict[ActivityType, dict[date, list[Activity]]] = defaultdict(
            lambda: defaultdict(list)
        )

        # Tracks where the fetch loop actually stopped, which becomes the
        # real start_day passed to _rewrite_metric_series below — see the
        # early-stop logic further down for why this can end up later than
        # the originally-requested start_day.
        earliest_day_reached = end_day
        consecutive_empty_chunks = 0
        # Gates which early-stop threshold/behavior applies — see
        # _CONSECUTIVE_EMPTY_CHUNKS_BEFORE_ANY_ACTIVITY's docstring for why
        # this distinction exists (GitHub issue #1).
        seen_any_activity = False

        chunk_end = end_day
        while chunk_end >= start_day:
            chunk_start = max(start_day, chunk_end - timedelta(days=_CHUNK_DAYS - 1))
            activities = await _fetch_chunk_with_backoff(
                source, chunk_start, chunk_end, progress, request_lock
            )
            for activity in activities:
                by_type_and_day[activity.activity_type][activity.start.date()].append(
                    activity
                )
            if activities:
                await async_update_personal_bests(hass, entry_slug, activities)

            earliest_day_reached = chunk_start
            progress.days_imported_this_run += (chunk_end - chunk_start).days + 1
            progress.oldest_day_imported = chunk_start
            progress.notify()
            _LOGGER.debug(
                "Backfill fetched %s to %s for %s (%d days so far)",
                chunk_start,
                chunk_end,
                entry_slug,
                progress.days_imported_this_run,
            )

            if activities:
                consecutive_empty_chunks = 0
                seen_any_activity = True
            else:
                consecutive_empty_chunks += 1
                threshold = (
                    _CONSECUTIVE_EMPTY_CHUNKS_TO_STOP
                    if seen_any_activity
                    else _CONSECUTIVE_EMPTY_CHUNKS_BEFORE_ANY_ACTIVITY
                )
                if not start_is_known and consecutive_empty_chunks >= threshold:
                    if seen_any_activity:
                        # A confirmed gap BEHIND real activity already found
                        # — e.g. an injury break mid-history, or genuinely no
                        # history before this point. Safe to cache: a future
                        # run can skip re-walking this confirmed-empty range.
                        _LOGGER.debug(
                            "Stopping backfill for %s after %d consecutive "
                            "empty chunks — assuming no history before %s",
                            entry_slug,
                            consecutive_empty_chunks,
                            chunk_start,
                        )
                        await async_set_earliest_known_activity_day(
                            hass, entry_slug, earliest_day_reached
                        )
                    else:
                        # No activity found ANYWHERE in the walked range yet
                        # — could still be a long recent inactive stretch
                        # with real older history just beyond this point, so
                        # this is NOT a confirmed boundary and must NOT be
                        # cached (that was the bug — see GitHub issue #1).
                        # Giving up here (rather than continuing to 1970)
                        # only protects THIS run's pacing cost; a future run
                        # will walk this same range again.
                        _LOGGER.debug(
                            "Stopping backfill for %s after %d consecutive "
                            "empty chunks with no activity found at all — "
                            "not caching, will re-check on next run",
                            entry_slug,
                            consecutive_empty_chunks,
                        )
                    break

            chunk_end = chunk_start - timedelta(days=1)
            if chunk_end >= start_day:
                await asyncio.sleep(source.backfill_chunk_pause_seconds)

        for activity_type in ActivityType:
            day_buckets = by_type_and_day.get(activity_type, {})
            for metric in _metrics_for(activity_type):
                statistic_id = statistic_id_slug(entry_slug, activity_type, metric)
                await _rewrite_metric_series(
                    hass,
                    entry_slug,
                    statistic_id,
                    activity_type,
                    metric,
                    day_buckets,
                    earliest_day_reached,
                    end_day,
                )

        # Also persist every fetched activity into the activity log (see
        # activity_log.py) — without this, the log only ever contains
        # activities seen via the live daily poll (today's), so a user
        # running the opt-in splits backfill (activity_log's
        # async_backfill_activity_splits) right after their first setup would
        # find nothing to backfill: there'd be no historical activity RECORDS
        # for it to fill splits into yet, even though the statistics tables
        # above already have the aggregated distance/duration/calories.
        all_activities = [
            activity
            for day_bucket in by_type_and_day.values()
            for activities_on_day in day_bucket.values()
            for activity in activities_on_day
        ]
        if all_activities:
            await async_record_activities(hass, entry_slug, all_activities)

        progress.state = "complete"
        progress.target_day = earliest_day_reached
        progress.notify()
    except WorkoutSourceReauthRequiredError as err:
        # Entering new details reloads the entry, which starts this again.
        _LOGGER.warning(
            "History import for %s stopped: the sign-in details were rejected", entry_slug
        )
        progress.state = "error"
        progress.error = str(err)
        progress.notify()
    except Exception as err:  # surfaced to the status sensor, not raised
        _LOGGER.exception("Backfill failed for %s", entry_slug)
        progress.state = "error"
        progress.error = str(err)
        progress.notify()


async def async_backfill_personal_bests(
    hass: HomeAssistant,
    entry_slug: str,
    source: WorkoutSource,
    backfill_days: int,
    request_lock: asyncio.Lock,
    earliest_override: date | None = None,
) -> None:
    """Walk full activity history ONCE ever (per source, until a full wipe —
    see personal_bests.async_wipe_personal_bests_scanned_flag) folding every
    activity's fastest_split_* fields into the persisted personal-bests
    record (personal_bests.py).

    Deliberately a SEPARATE pass from async_backfill_activity_statistics
    above, not a side effect of it: that function's own gap-check
    (_range_fully_covered) skips re-fetching activities entirely once
    statistics are already imported — which is exactly the state a
    pre-existing account is in the moment this feature first ships, so
    folding this into that function would leave such accounts with their
    personal bests permanently stuck at whatever the live daily poll has
    happened to see, never actually scanning their real history (a real
    gap caught in testing: an account whose genuine 5K PB was 19:17, sitting
    in an activity from weeks earlier, showed nothing until this ran).

    No per-day statistics bucketing, no activity_log writes. For "All
    available history" (backfill_days=0), this deliberately does NOT
    independently walk all the way back to 1970 looking for an early-stop
    the way async_backfill_activity_statistics does — that function has
    almost certainly already run (it's kicked off first, see sensor.py's
    async_setup_entry) and already discovered the account's real earliest
    activity day via its own consecutive-empty-chunks early-stop; this
    reuses that result as the lower bound instead of re-deriving it, which
    would otherwise mean walking ~50+ years of guaranteed-empty 90-day
    chunks at a full backfill_chunk_pause_seconds each — confirmed as a
    real, reproduced bug in testing (this function was still running,
    stuck in empty history, many minutes after the main backfill had long
    since finished). If the earliest day genuinely isn't known yet (e.g.
    this races ahead of the main backfill finishing), falls back to a
    bounded 2-year lookback rather than the unbounded 1970 walk — good
    enough for a personal-bests scan, which self-heals next restart anyway
    since nothing here is marked complete until a real bound was used.

    earliest_override, when set, takes priority over both of the above —
    same meaning as async_backfill_activity_statistics's own parameter of
    the same name (see its docstring).
    """
    if await async_has_scanned_history_for_bests(hass, entry_slug):
        return

    today = dt_util.now().date()
    end_day = today
    used_fallback_bound = False
    if earliest_override is not None:
        start_day = earliest_override
    elif backfill_days == 0:
        cached_earliest = await async_get_earliest_known_activity_day(hass, entry_slug)
        if cached_earliest is not None:
            start_day = cached_earliest
        else:
            start_day = today - timedelta(days=730)
            used_fallback_bound = True
    else:
        start_day = today - timedelta(days=backfill_days)

    # Progress isn't surfaced to its own status sensor (unlike the main
    # backfill/splits backfill) — this is a one-time, best-effort pass with
    # no user-facing depth setting of its own; it reuses whatever depth the
    # main backfill is configured for. A throwaway BackfillProgress still
    # gets _fetch_chunk_with_backoff's rate-limit backoff/retry behavior,
    # which needs one to signal into, without needing a real sensor.
    throwaway_progress = BackfillProgress()
    _LOGGER.debug(
        "Starting personal-bests history scan for %s: %s to %s%s",
        entry_slug,
        start_day,
        end_day,
        " (fallback bound, may retry later)" if used_fallback_bound else "",
    )

    try:
        chunk_end = end_day
        while chunk_end >= start_day:
            chunk_start = max(start_day, chunk_end - timedelta(days=_CHUNK_DAYS - 1))
            activities = await _fetch_chunk_with_backoff(
                source, chunk_start, chunk_end, throwaway_progress, request_lock
            )
            if activities:
                await async_update_personal_bests(hass, entry_slug, activities)
            _LOGGER.debug(
                "Personal-bests scan fetched %s to %s for %s", chunk_start, chunk_end, entry_slug
            )
            chunk_end = chunk_start - timedelta(days=1)
            if chunk_end >= start_day:
                await asyncio.sleep(source.backfill_chunk_pause_seconds)
        # Only mark complete if a real (not the 2-year fallback) bound was
        # used — the fallback means the main backfill's early-stop hadn't
        # discovered the account's real earliest day yet, so this scan may
        # have missed genuinely older history; next restart should retry
        # with (by then, hopefully) a real bound rather than being
        # permanently stuck believing an incomplete scan was the full one.
        if not used_fallback_bound:
            await async_mark_history_scanned_for_bests(hass, entry_slug)
    except Exception:  # best-effort: never blocks setup or the main backfill
        _LOGGER.exception("Personal-bests history scan failed for %s", entry_slug)


async def async_refresh_activity_log(
    hass: HomeAssistant,
    entry_slug: str,
    source: WorkoutSource,
    request_lock: asyncio.Lock,
) -> None:
    """Re-fetch every saved activity once per const.ACTIVITY_REFRESH_REVISION
    bump, so an existing install picks up fields its saved log is missing.

    Needed because nothing else re-fetches already-imported history: the
    statistics backfill skips any range whose statistics are covered (see
    _range_fully_covered), and the live poll only ever fetches today.

    Covers exactly the span the log already holds (its earliest saved
    activity to today) in the same paced 90-day chunks as the main backfill —
    a handful of requests for most accounts. async_record_activities merges
    rather than replaces, so splits and anything else this bulk fetch doesn't
    return survive.

    A new install (empty log) has nothing stale to fix — the first history
    import fetches everything fresh — so it's just marked current. The
    revision is only saved once every chunk succeeded; a failure part-way
    retries the whole refresh on the next start.
    """
    revision = await async_get_activity_refresh_revision(hass, entry_slug)
    if revision >= ACTIVITY_REFRESH_REVISION:
        return

    saved_days = [
        activity.start.date()
        for activity in (await async_load_activities(hass, entry_slug)).values()
        # Garmin's parser falls back to datetime.min for a missing start;
        # letting that set the range would walk ~2,000 years of chunks.
        if activity.start.year >= 1970
    ]
    if not saved_days:
        await async_set_activity_refresh_revision(hass, entry_slug, ACTIVITY_REFRESH_REVISION)
        return

    start_day = min(saved_days)
    end_day = dt_util.now().date()
    _LOGGER.info(
        "Refreshing saved %s activities from %s to %s (refresh revision %d -> %d)",
        entry_slug,
        start_day,
        end_day,
        revision,
        ACTIVITY_REFRESH_REVISION,
    )
    # No status sensor of its own — see async_backfill_personal_bests's
    # identical throwaway BackfillProgress for why one is still needed.
    throwaway_progress = BackfillProgress()
    try:
        chunk_end = end_day
        while chunk_end >= start_day:
            chunk_start = max(start_day, chunk_end - timedelta(days=_CHUNK_DAYS - 1))
            activities = await _fetch_chunk_with_backoff(
                source, chunk_start, chunk_end, throwaway_progress, request_lock
            )
            if activities:
                await async_record_activities(hass, entry_slug, activities)
            chunk_end = chunk_start - timedelta(days=1)
            if chunk_end >= start_day:
                await asyncio.sleep(source.backfill_chunk_pause_seconds)
        await async_set_activity_refresh_revision(hass, entry_slug, ACTIVITY_REFRESH_REVISION)
        _LOGGER.info("Finished refreshing saved %s activities", entry_slug)
    except Exception:  # best-effort: retried next start, never blocks setup
        _LOGGER.exception("Refreshing saved %s activities failed", entry_slug)


async def _fetch_chunk_with_backoff(
    source: WorkoutSource,
    chunk_start: date,
    chunk_end: date,
    progress: BackfillProgress,
    request_lock: asyncio.Lock,
) -> list[Activity]:
    """Fetch one date-range chunk, retrying with increasing delays on rate limiting.

    Neither Garmin's unofficial API nor Strava's documents a reliable retry-after
    for this case; the fixed delays here are a conservative guess. Any other error
    (auth failure, network) still raises immediately rather than retrying, since
    backing off won't fix those.

    request_lock is only held around the actual request, not the (up to 15-minute)
    backoff sleep — otherwise the coordinator's periodic poll would be blocked for
    the full backoff duration instead of just interleaving between chunks.
    """
    for attempt, delay in enumerate((0, *_RATE_LIMIT_RETRY_DELAYS)):
        if delay:
            progress.state = "backing_off"
            progress.notify()
            _LOGGER.warning(
                "Source rate-limited the backfill; waiting %ds before retrying "
                "%s to %s (attempt %d)",
                delay,
                chunk_start,
                chunk_end,
                attempt + 1,
            )
            await asyncio.sleep(delay)
            progress.state = "running"
            progress.notify()

        try:
            async with request_lock:
                return await source.async_fetch_activities_range(chunk_start, chunk_end)
        except WorkoutSourceRateLimitedError:
            if attempt == len(_RATE_LIMIT_RETRY_DELAYS):
                raise

    return []  # unreachable, satisfies type checking


async def _range_fully_covered(
    hass: HomeAssistant, entry_slug: str, start_day: date, end_day: date
) -> bool:
    """Check whether every day in [start_day, end_day] has a statistics row for
    every one of this entry's sensors — not just whether the oldest edge is
    covered. A single day missing anywhere (e.g. a hole left by an interrupted
    previous run) means the range is not fully covered.
    """
    statistic_ids = {
        statistic_id_slug(entry_slug, activity_type, metric)
        for activity_type in ActivityType
        for metric in _metrics_for(activity_type)
    }
    expected_days = (end_day - start_day).days + 1

    def _query() -> bool:
        rows = statistics_during_period(
            hass,
            datetime.combine(start_day, datetime.min.time(), tzinfo=UTC),
            datetime.combine(end_day, datetime.max.time(), tzinfo=UTC),
            statistic_ids,
            "day",
            None,
            {"sum"},
        )
        if len(rows) < len(statistic_ids):
            return False
        return all(len(series) >= expected_days for series in rows.values())

    return await get_instance(hass).async_add_executor_job(_query)


#: More rows than any series can have (one per day).
_ALL_ROWS = 1_000_000

_METRIC_UNITS: dict[str, tuple[str, str | None]] = {
    "distance_km": ("km", "distance"),
    "duration_minutes": ("min", None),
    "calories": ("kcal", None),
}


def _stored_unit(hass: HomeAssistant, statistic_id: str) -> str | None:
    """The unit this series is stored in, or None if it doesn't exist yet.

    Blocking; run in the recorder's executor.
    """
    stored = get_metadata(hass, statistic_ids={statistic_id}).get(statistic_id)
    return stored[1]["unit_of_measurement"] if stored else None


def _last_rows(hass: HomeAssistant, count: int, statistic_id: str) -> list[tuple[date, float]]:
    """The latest (day, sum) rows, newest first, with distances always in km.

    Every read of a stored sum must go through here, since a distance series
    may be stored in miles. Blocking; run in the recorder's executor.
    """
    unit = _stored_unit(hass, statistic_id)
    while True:
        rows = get_last_statistics(hass, count, statistic_id, False, {"sum"})
        # Read again if a conversion landed between reading the unit and the rows.
        if (unit_now := _stored_unit(hass, statistic_id)) == unit:
            break
        unit = unit_now
    to_km = METERS_PER_MILE / METERS_PER_KM if unit == UnitOfLength.MILES else 1.0
    return [
        (dt_util.utc_from_timestamp(row["start"]).date(), (row["sum"] or 0.0) * to_km)
        for row in rows.get(statistic_id, [])
    ]


def _write_rows(
    hass: HomeAssistant,
    statistic_id: str,
    activity_type: ActivityType,
    metric: str,
    unit: str,
    rows: list[tuple[date, float]],
) -> None:
    """Queue (day, sum) rows, with distances given in km, to be stored in `unit`.

    `unit` must be the unit the series is already stored in, unless `rows`
    covers all of it.
    """
    from_km = METERS_PER_KM / METERS_PER_MILE if unit == UnitOfLength.MILES else 1.0
    async_add_external_statistics(
        hass,
        _build_metric_metadata(statistic_id, activity_type, metric, unit),
        [
            StatisticData(
                # Noon avoids DST-boundary ambiguity when the recorder
                # truncates to the hour.
                start=datetime.combine(day, datetime.min.time(), tzinfo=UTC).replace(hour=12),
                sum=total * from_km,
                state=total * from_km,
            )
            for day, total in rows
        ],
    )


async def _async_unit_for_write(
    hass: HomeAssistant, entry_slug: str, statistic_id: str, metric: str
) -> str:
    """The unit to write part of a series in: whatever it's already stored in.

    Only a new series uses the entry's option directly. Changing an existing
    one is async_sync_statistics_unit's job, as it has to convert every row.
    """
    if metric != "distance_km":
        return _METRIC_UNITS[metric][0]
    stored = await get_instance(hass).async_add_executor_job(_stored_unit, hass, statistic_id)
    return stored or get_source_distance_unit(hass, entry_slug)


async def async_get_lifetime_total(hass: HomeAssistant, statistic_id: str) -> float | None:
    """The latest stored sum (distances in km), or None if there isn't one.

    Sensors call this while being added, so it must not use _locked_series.
    """
    rows = await get_instance(hass).async_add_executor_job(_last_rows, hass, 1, statistic_id)
    return rows[0][1] if rows else None


async def async_sync_statistics_unit(hass: HomeAssistant, entry_slug: str) -> None:
    """Convert stored distance statistics to the entry's distance unit.

    Charts read statistics directly and can't convert them, so the stored rows
    have to change. Home Assistant's own unit converter only accepts statistics
    it recorded itself, not imported ones. All of a series' rows and its unit
    go in one import, which the recorder commits as one transaction.
    """
    unit = get_source_distance_unit(hass, entry_slug)
    instance = get_instance(hass)
    for activity_type in ActivityType:
        if activity_type not in DISTANCE_ACTIVITY_TYPES:
            continue
        statistic_id = statistic_id_slug(entry_slug, activity_type, "distance_km")
        async with _locked_series(hass, statistic_id):
            stored = await instance.async_add_executor_job(_stored_unit, hass, statistic_id)
            if stored is None or stored == unit:
                continue
            rows = await instance.async_add_executor_job(
                _last_rows, hass, _ALL_ROWS, statistic_id
            )
            _write_rows(hass, statistic_id, activity_type, "distance_km", unit, rows)
            await _async_wait_for_writes(hass)
            _LOGGER.debug("Converted %d days of %s to %s", len(rows), statistic_id, unit)


def _build_metric_metadata(
    statistic_id: str, activity_type: ActivityType, metric: str, unit: str
) -> StatisticMetaData:
    unit_class = _METRIC_UNITS[metric][1]
    # Lead the name with the source (e.g. "Garmin running distance km"), so
    # each source's statistic can be told apart in the Statistics Graph
    # card's picker. statistic_id is always built by statistic_id_slug, so
    # stripping its known prefix and suffix gives back the entry_slug exactly.
    entry_slug = statistic_id.removeprefix(f"{DOMAIN}:").removesuffix(
        f"_{activity_type.value}_{metric}"
    )
    source_name = entry_slug.replace("_", " ").title()
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=(
            f"{source_name} {activity_type.value.replace('_', ' ')} "
            f"{f'distance {unit}' if metric == 'distance_km' else metric.replace('_', ' ')}"
        ),
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=unit_class,
        unit_of_measurement=unit,
    )


async def _rewrite_metric_series(
    hass: HomeAssistant,
    entry_slug: str,
    statistic_id: str,
    activity_type: ActivityType,
    metric: str,
    day_buckets: dict[date, list[Activity]],
    start_day: date,
    end_day: date,
) -> None:
    """Recompute and overwrite the [start_day, end_day] cumulative series.

    Rewrites every day IN this range from scratch based on freshly-fetched
    activities (see module docstring for why: async_add_external_statistics
    upserts per-day rows, so this always produces one self-consistent,
    genuinely monotonic series across the range, whether or not a gap
    previously existed anywhere in it).

    Critically, this does NOT assume start_day is the true beginning of all
    history — for any fixed backfill depth (not "All available history",
    backfill_days=0), start_day is just the current edge of a ROLLING window
    (today minus the configured depth), which moves forward by one day every
    single day. Starting `running` at 0.0 unconditionally, as an earlier
    version of this function did, meant every re-run of the backfill —
    which happens on essentially every restart once at least a day has
    passed, since _range_fully_covered always finds "yesterday" freshly
    uncovered — silently overwrote whatever real cumulative total already
    existed at the new start_day with 0, permanently severing continuity
    with every earlier, out-of-window day. This was a real, confirmed bug:
    a statistics consistency check caught a series dropping from a real
    value straight to 0.00 exactly 365 days before "today", repeating on
    every subsequent day as the window rolled forward.
    (`existing_by_day` is the same lookup technique
    async_apply_activity_deltas uses, and for the same reason: get_last_statistics
    returns raw, unreduced rows, keyed by their real noon-UTC timestamp's
    `.date()`, which round-trips safely regardless of the recorder's local
    timezone — see that function's docstring for the timezone bug this avoids.)
    """
    if start_day > end_day:
        return

    # Shares _lock_for(statistic_id) with async_apply_activity_deltas — without
    # this, the two could race: the live poll reads a baseline before this
    # rewrite lands, writes today's row on top of it, and then this rewrite
    # raises an EARLIER day's total using fresher fetched data without
    # touching today's already-written row — leaving today's cumulative sum
    # stuck lower than yesterday's. Confirmed in production: a backfill run
    # raised yesterday's total after the live poll had already stamped
    # today's total using the old, lower baseline, producing a negative
    # "change" for today. See async_apply_activity_deltas's own lock comment
    # for the analogous same-process bug this same lock already prevents.
    async with _locked_series(hass, statistic_id):
        await _rewrite_metric_series_locked(
            hass,
            entry_slug,
            statistic_id,
            activity_type,
            metric,
            day_buckets,
            start_day,
            end_day,
        )


async def _rewrite_metric_series_locked(
    hass: HomeAssistant,
    entry_slug: str,
    statistic_id: str,
    activity_type: ActivityType,
    metric: str,
    day_buckets: dict[date, list[Activity]],
    start_day: date,
    end_day: date,
) -> None:
    unit = await _async_unit_for_write(hass, entry_slug, statistic_id, metric)

    rows_needed = (end_day - start_day).days + 30

    def _query_baseline() -> float:
        # Deliberately NOT get_last_statistics(hass, 1, ...): that returns
        # the single most recent row in the WHOLE table, which — critically
        # — is very often already inside [start_day, end_day] itself (e.g.
        # yesterday's row from the previous backfill run, which this very
        # call is about to overwrite). That was a real bug in an earlier
        # version of this fix: it silently returned 0.0 as "no genuine
        # baseline" even when perfectly good older history existed, because
        # the wrong row was being inspected. What's actually needed is the
        # latest row STRICTLY BEFORE start_day.
        #
        # Also deliberately NOT statistics_during_period(..., period="day",
        # ...): that reduces/re-labels rows onto LOCAL-timezone day
        # boundaries (see async_apply_activity_deltas's docstring for the
        # exact, previously-hit bug this causes — a noon-UTC row can get
        # mislabeled a day off in a non-zero-UTC-offset timezone). Since this
        # baseline lookup needs to draw a precise line at exactly start_day,
        # that mislabeling risk is unacceptable here.
        #
        # Instead: request enough of the most recent RAW (unreduced) rows to
        # be certain of reaching past start_day even for a multi-year
        # backfill depth, then filter to the one immediately before
        # start_day by its real noon-UTC timestamp's .date() — the same
        # safe technique used throughout this module.
        for day, total in _last_rows(hass, rows_needed, statistic_id):
            if day < start_day:
                return total
        return 0.0

    def _query_tail() -> tuple[float, dict[date, float]]:
        # Rows the live poll (async_apply_activity_deltas) already wrote AFTER
        # end_day — typically just "today", since the backfill's end_day is
        # always yesterday. These were each stamped as (baseline-at-poll-time
        # + that day's own delta), using whatever end_day's total was BEFORE
        # this rewrite potentially raises it (e.g. a fresh backfill fetch
        # finding more of yesterday's activity than the live poll had seen).
        # Left alone, a tail row would stay stuck at its old, now-too-low
        # absolute sum — producing a negative "change" for today once
        # end_day's total moves past it. Re-stamping each tail day's own
        # contribution on top of the freshly rewritten running total keeps
        # the whole series monotonic across the rewrite boundary.
        #
        # Also returns the total the first tail row was stamped on top of, as
        # it was before this rewrite. Measuring that row against the rewritten
        # total instead would change its contribution by however much end_day's
        # total moved.
        tail: dict[date, float] = {}
        for day, total in _last_rows(hass, rows_needed, statistic_id):
            if day <= end_day:
                return total, tail
            tail[day] = total
        return 0.0, tail

    baseline = await get_instance(hass).async_add_executor_job(_query_baseline)
    prior_tail_total, tail_by_day = await get_instance(hass).async_add_executor_job(
        _query_tail
    )

    # sum must be a genuinely lifetime-cumulative running total (never resets) —
    # see module docstring for why: HA's Statistics Graph "Change" mode computes
    # daily/weekly/monthly bars as a pure diff between period sums, with no
    # awareness of last_reset, so a value that resets would produce large
    # spurious negative spikes there.
    new_rows: list[tuple[date, float]] = []
    running = baseline
    day = start_day
    while day <= end_day:
        running += _sum_metric(day_buckets.get(day, []), metric)
        new_rows.append((day, running))
        day += timedelta(days=1)

    for tail_day in sorted(tail_by_day):
        running += max(tail_by_day[tail_day] - prior_tail_total, 0.0)
        new_rows.append((tail_day, running))
        prior_tail_total = tail_by_day[tail_day]

    _write_rows(hass, statistic_id, activity_type, metric, unit, new_rows)
    # async_add_external_statistics only QUEUES the write on the recorder's
    # background thread — it returns immediately, before the row is actually
    # committed. This was a real, repeatedly-hit bug: the backfill task would
    # resolve as "done" (see async_backfill_activity_statistics) and
    # immediately trigger creating the live CumulativeActivitySensor, whose
    # seeding query (get_last_statistics, called from async_added_to_hass)
    # would then run before this write had actually landed — finding nothing
    # and seeding at 0, permanently disconnecting the live sensor's running
    # total from the backfill's correct value. Waiting for the recorder to
    # drain its queue here makes the write actually durable before this
    # function (and therefore the backfill task) reports completion.
    await _async_wait_for_writes(hass)
    _LOGGER.debug(
        "Rewrote %d days of statistics for %s", len(new_rows), statistic_id
    )


async def async_apply_activity_deltas(
    hass: HomeAssistant,
    entry_slug: str,
    statistic_id: str,
    activity_type: ActivityType,
    metric: str,
    deltas_by_day: dict[date, list[tuple[str, float]]],
) -> None:
    """Fold newly-seen activities into the statistics series, keyed by each
    activity's own real calendar date — not "now".

    This is the ONLY way live per-activity-type sensor updates should reach the
    statistics table. statistic_id here is always the EXTERNAL statistic_id
    from statistic_id_slug() (e.g. "ha_workouts:garmin_running_distance_km"),
    never the sensor.* entity_id itself — see module docstring for why.

    deltas_by_day maps each day to a list of (Activity.source_id, value) pairs
    rather than a single pre-summed float — each entry is individually checked
    against a persisted "already applied" ledger (see
    _applied_source_ids_store) before being folded into that day's total. This
    is what makes the whole call idempotent: calling it twice with the exact
    same activities is a safe no-op the second time, which matters because the
    caller's own dedup (CumulativeActivitySensor._counted_source_ids) is
    per-entity-instance, in-memory state — it can't protect against two
    separate entity instances for the same statistic_id both believing the
    same activity is new (observed in production: HA can run
    async_setup_entry more than once for a slow-starting config entry,
    producing two CumulativeActivitySensor instances that each independently
    scheduled an async_apply_activity_deltas call for the same activity,
    double-counting its distance).

    Keying by real date matters most for Apple Health: workouts arrive via
    webhook, in whatever order and however long after the fact the user's
    Shortcut happens to run (a whole history's worth can land within the same
    second). An earlier version of this function wrote every update at
    dt_util.utcnow(), stamping the entire lifetime total onto a single "right
    now" bucket with no rows on any of the real activity dates — a Statistics
    Graph card then had nothing to diff day-by-day against: one big number on
    one day, nothing before it. Backfilled sources (Garmin/Strava) never call
    this with a non-today date, since their full history already arrives via
    _rewrite_metric_series; this function gives Apple Health the same "one row
    per real day" shape, incrementally, as each webhook delivery lands.

    async_add_external_statistics can only overwrite a bucket's absolute sum,
    not apply a relative delta, so inserting a delta on a past day requires
    re-stamping every day from that point forward with the shifted cumulative
    total — otherwise later days would still show their old (too-low) sum and
    the series would appear to dip back down the next day.

    Each affected day's OWN contribution is derived fresh from the activity
    log (async_get_activities_in_range), the same source of truth
    _rewrite_metric_series uses — deliberately NOT inferred by diffing this
    day's previously-stored sum against the previous day's (an earlier
    version did exactly that). That diff is only valid if neither stored
    value has changed since it was written, which doesn't hold here: this
    function runs concurrently with the backfill's _rewrite_metric_series
    (see the shared _lock_for(statistic_id) above), which can raise an
    EARLIER day's stored sum after this function already stamped a LATER
    day's total on top of the old, lower value — a real, confirmed bug: a
    backfill run corrected yesterday's total upward using freshly-fetched
    data without anything then re-deriving today's, permanently leaving
    today's cumulative sum stuck below yesterday's (a negative day-over-day
    "change"). Recomputing every affected day's contribution from the
    activity log itself, rather than from a potentially-stale prior write,
    makes this self-healing across that race instead of just avoiding it.

    (Historical note: an earlier version wrote to the sensor.* entity's own
    statistic_id with state_class set, letting HA's recorder auto-compile its
    own statistics for the same statistic_id independently of these writes —
    re-establishing its own "zero point" from the live state on every HA
    restart. That produced two competing sum sequences that diverged by a
    fixed offset, seen as a spurious spike in Statistics Graph cards. Moving
    to a separate external statistic_id — see module docstring — eliminates
    the conflict at the source rather than working around it.)
    """
    if not deltas_by_day:
        return

    # See _lock_for's docstring: this makes the read-modify-write below atomic
    # per statistic_id, so two overlapping calls for the same statistic_id
    # (e.g. from a coordinator listener firing more than once in quick
    # succession at startup) can't both read the same stale baseline and each
    # add their delta on top of it — a real, confirmed double-count bug.
    async with _locked_series(hass, statistic_id):
        store = _applied_source_ids_store(hass, statistic_id)
        already_applied: set[str] = set(await store.async_load() or [])

        # Filter out any (source_id, value) pair already recorded as applied —
        # see the docstring above for why this de-dup can't rely solely on the
        # caller's in-memory tracking.
        deduped_by_day: dict[date, float] = {}
        newly_applied: list[str] = []
        for day, entries in deltas_by_day.items():
            day_total = 0.0
            for source_id, value in entries:
                if source_id in already_applied:
                    continue
                day_total += value
                newly_applied.append(source_id)
            if day_total:
                deduped_by_day[day] = day_total

        if not deduped_by_day:
            return

        earliest_day = min(deduped_by_day)
        today = dt_util.now().date()

        def _query_baseline() -> float:
            # The latest stored row STRICTLY BEFORE earliest_day, whatever
            # date it's actually stamped on — the live-write path only ever
            # writes a row on a day that had a genuine delta (unlike the
            # backfill, it does NOT guarantee a row for every single day, e.g.
            # a rest day), so a same-day-only or "yesterday only" lookup was a
            # real, repeatedly-hit bug: it silently fell back to 0.0 whenever
            # the most recent prior write wasn't exactly the day before,
            # discarding the entire running total built up by every earlier
            # write and every backfilled day. Same technique as
            # _rewrite_metric_series's _query_baseline, for the same reason.
            rows_needed = (today - earliest_day).days + 30
            for day, total in _last_rows(hass, rows_needed, statistic_id):
                if day < earliest_day:
                    return total
            return 0.0

        baseline = await get_instance(hass).async_add_executor_job(_query_baseline)

        # async_get_activities_in_range is itself async (reads a Store via
        # hass's own executor internally), so call it directly rather than
        # wrapping it in another executor job.
        activities = await async_get_activities_in_range(hass, entry_slug, earliest_day, today)
        activities_by_day: dict[date, list[Activity]] = {}
        for activity in activities:
            if activity.activity_type == activity_type:
                activities_by_day.setdefault(activity.start.date(), []).append(activity)

        unit = await _async_unit_for_write(hass, entry_slug, statistic_id, metric)
        new_rows: list[tuple[date, float]] = []
        running = baseline
        day = earliest_day
        while day <= today:
            # Each day's own contribution comes from the activity log itself
            # (see docstring for why this replaced diffing old stored sums) —
            # NOT from deltas_by_day, which only holds newly-applied source_ids
            # for days that happened to have one this call; a day already
            # fully reflected by a previous call still needs its real total
            # here so the whole [earliest_day, today] tail stays correct.
            running += _sum_metric(activities_by_day.get(day, []), metric)
            new_rows.append((day, running))
            day += timedelta(days=1)

        _write_rows(hass, statistic_id, activity_type, metric, unit, new_rows)
        # See _rewrite_metric_series for why this wait matters:
        # async_add_external_statistics only queues the write, it doesn't
        # block until it's committed. Still inside the lock: the next waiting
        # call must not start its own read until this write has actually
        # landed, or it would read the same stale baseline anyway.
        await _async_wait_for_writes(hass)

        # Record these source_ids as applied only now that the write has
        # actually landed — if this task were cancelled or HA crashed before
        # this point, the next attempt should still see these activities as
        # unapplied and retry them, rather than silently losing them.
        already_applied.update(newly_applied)
        await store.async_save(list(already_applied))


async def async_check_statistics_consistency(hass: HomeAssistant, entry_slug: str) -> None:
    """Periodic safety net: log a loud warning if any statistic for this entry
    is no longer monotonically non-decreasing.

    This is a detector, not a fixer — it never modifies data. The lock and
    persisted dedup ledger in async_apply_activity_deltas are the actual
    prevention for the race that caused a real double-counting bug (see that
    function's docstring); this exists in case some other, currently-unknown
    bug corrupts a series in the future. A monotonicity violation is a hard,
    unambiguous invariant violation for these series (see module docstring:
    sum must be genuinely cumulative-forever) — cheap to check (no source API
    calls, just a read of already-stored statistics) and catches corruption
    from a stray write, a manual "Adjust a statistic" mistake, or any other
    cause, without needing to know the specific mechanism in advance.

    Deliberately does NOT attempt to auto-correct: a wrong automatic "fix"
    based on incomplete information is how the original double-counting bug
    happened in the first place. A logged warning at least surfaces the
    problem promptly instead of leaving it to be discovered by chance when
    someone happens to look at a graph.
    """
    statistic_ids = {
        statistic_id_slug(entry_slug, activity_type, metric)
        for activity_type in ActivityType
        for metric in _metrics_for(activity_type)
    }

    def _check() -> list[str]:
        problems: list[str] = []
        for statistic_id in statistic_ids:
            prev_sum: float | None = None
            for day, current in reversed(_last_rows(hass, 400, statistic_id)):
                if prev_sum is not None and current < prev_sum - 1e-6:
                    problems.append(
                        f"{statistic_id}: sum dropped from {prev_sum:.2f} to "
                        f"{current:.2f} at {day}"
                    )
                prev_sum = current
        return problems

    problems = await get_instance(hass).async_add_executor_job(_check)
    for problem in problems:
        _LOGGER.warning(
            "Statistics consistency check found a non-monotonic series "
            "(likely corrupted data — consider using Developer Tools > "
            "Statistics > Adjust a statistic to fix it): %s",
            problem,
        )


def _sum_metric(activities: list[Activity], metric: str) -> float:
    if metric == "distance_km":
        return sum((a.distance_meters or 0) for a in activities) / 1000
    if metric == "duration_minutes":
        return sum((a.duration_seconds or 0) for a in activities) / 60
    if metric == "calories":
        return sum((a.calories or 0) for a in activities)
    return 0.0
