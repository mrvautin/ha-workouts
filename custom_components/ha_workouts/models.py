"""Source-agnostic data models shared by all workout data providers."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum


class ActivityType(StrEnum):
    """Normalized activity types, mapped from each source's native vocabulary."""

    RUNNING = "running"
    CYCLING = "cycling"
    SWIMMING = "swimming"
    WALKING = "walking"
    STRENGTH_TRAINING = "strength_training"
    HIKING = "hiking"
    YOGA = "yoga"
    OTHER = "other"


@dataclass(slots=True)
class ActivitySplit:
    """One auto-lap split within an activity (e.g. one km of a run).

    cumulative_distance_meters/cumulative_elapsed_seconds are the running
    totals AT THE END of this split — i.e. "how far/how long in, by the point
    this split finished" — which is what answers "how long did it take to
    reach the Nth km" directly, without the caller needing to sum prior splits
    themselves.
    """

    index: int
    distance_meters: float
    duration_seconds: float
    elapsed_seconds: float
    cumulative_distance_meters: float
    cumulative_elapsed_seconds: float
    avg_pace_seconds_per_km: float | None = None
    avg_heart_rate: int | None = None
    max_heart_rate: int | None = None
    elevation_gain_meters: float | None = None
    #: How long of this split's elapsed_seconds was NOT spent moving (e.g.
    #: waiting at a traffic light) — elapsed_seconds minus duration_seconds
    #: (moving time), kept as its own field rather than making callers
    #: re-derive it. 0.0, not None, when the source has both figures and
    #: they're equal (genuinely no stopped time), matching
    #: elapsed_seconds/duration_seconds's own non-Optional-ness.
    stopped_seconds: float = 0.0
    avg_power_watts: float | None = None
    #: Running/cycling cadence, normalized to steps-per-minute for running
    #: (matching Activity.avg_running_cadence_spm's convention) — FIT's own
    #: lap-level field is strides/min for running (1 stride = 2 steps,
    #: confirmed against a real activity's whole-activity average), so
    #: _parse_splits_from_fit doubles it before storing here rather than
    #: storing the raw FIT unit and leaving every caller to know that.
    avg_cadence: float | None = None
    avg_ground_contact_time_ms: float | None = None


@dataclass(slots=True)
class HeartRateSample:
    """One recorded heart-rate reading. Fetched on demand, never stored."""

    #: Seconds since recording started, including any paused time.
    elapsed_seconds: int
    heart_rate: int


@dataclass(slots=True)
class StreamSample:
    """One recorded moment of an activity. Fetched on demand, never stored.

    None means the device recorded no value for that metric at that moment.
    """

    #: Seconds since recording started, including any paused time.
    elapsed_seconds: int
    heart_rate: int | None = None
    #: Cumulative, in metres. Starts again at each leg of a multisport activity.
    distance: float | None = None
    #: Metres per second.
    speed: float | None = None
    #: Metres above sea level.
    altitude: float | None = None
    #: Watts.
    power: int | None = None
    #: In ActivityStreams.cadence_unit.
    cadence: float | None = None


@dataclass(slots=True)
class ActivityStreams:
    samples: list[StreamSample]
    #: "spm" (steps per minute) on foot or "rpm" otherwise. Says both for a
    #: multisport activity that mixes the two.
    cadence_unit: str


@dataclass(slots=True)
class Activity:
    """A single logged workout/activity, normalized across sources."""

    source: str
    source_id: str
    activity_type: ActivityType
    start: datetime
    duration_seconds: float
    distance_meters: float | None = None
    calories: float | None = None
    avg_heart_rate: int | None = None
    max_heart_rate: int | None = None
    elevation_gain_meters: float | None = None
    name: str | None = None
    #: Per-km (or per-mile, per the source's own auto-lap config) splits, if
    #: the source provides them and we've fetched them for this activity.
    #: None means "not fetched/not available" — distinct from an empty list,
    #: which would mean "fetched, but the activity genuinely had no laps".
    splits: list[ActivitySplit] | None = None
    #: Seconds spent in each heart-rate zone, zone 1 first (Garmin reports
    #: five). Zone boundaries are the user's own, as set on their device/
    #: Garmin Connect. None when the source doesn't report it.
    hr_time_in_zone_seconds: list[float] | None = None

    # --- Running/cycling form, power, and training-load fields ------------
    # Currently populated only by Garmin's official Personal API (see
    # sources/garmin.py) — these ride along on the SAME activities-list
    # response _parse_activity already reads for every other field above,
    # so there's no extra API cost to carrying them. None for any source/
    # activity that doesn't report a given metric (e.g. cadence fields stay
    # None for a strength-training activity).
    avg_running_cadence_spm: float | None = None
    max_running_cadence_spm: float | None = None
    avg_cycling_cadence_rpm: float | None = None
    max_cycling_cadence_rpm: float | None = None
    avg_power_watts: float | None = None
    max_power_watts: float | None = None
    normalized_power_watts: float | None = None
    avg_vertical_oscillation_cm: float | None = None
    avg_vertical_ratio_percent: float | None = None
    avg_ground_contact_time_ms: float | None = None
    #: Garmin's 0-5 scale rating how much the activity trained the aerobic/
    #: anaerobic system — see aerobic_training_effect_label for the matching
    #: human-readable classification (e.g. "IMPROVING_AEROBIC_ENDURANCE_9").
    aerobic_training_effect: float | None = None
    anaerobic_training_effect: float | None = None
    aerobic_training_effect_label: str | None = None
    anaerobic_training_effect_label: str | None = None
    #: Garmin's single-activity training load figure (feeds into the
    #: account-level acute/chronic load Garmin Connect's own app shows, but
    #: that aggregate isn't available via the Personal API — see
    #: sources/garmin.py's module docstring).
    training_load: float | None = None
    #: Fastest continuous split of each named distance WITHIN this activity,
    #: in seconds — e.g. the fastest 5k during a longer run, not necessarily
    #: the whole activity's distance. None if the activity was shorter than
    #: that distance or the source doesn't report it.
    fastest_split_1km_seconds: float | None = None
    fastest_split_5km_seconds: float | None = None
    fastest_split_10km_seconds: float | None = None
    fastest_split_half_marathon_seconds: float | None = None
    fastest_split_marathon_seconds: float | None = None


@dataclass(slots=True)
class DailySummary:
    """Aggregated per-day stats, normalized across sources."""

    source: str
    day: date
    steps: int | None = None
    resting_heart_rate: int | None = None
    sleep_seconds: float | None = None
    stress_avg: int | None = None
    body_battery_max: int | None = None
    body_battery_min: int | None = None
    active_calories: float | None = None
    floors_climbed: int | None = None
    #: Last night's average HRV reading, in milliseconds (RMSSD) — Garmin's
    #: own "last night" figure, not a same-day-so-far average.
    hrv_last_night_avg: float | None = None
    hrv_weekly_avg: float | None = None
    #: Garmin's own qualitative bucket for the HRV reading above, e.g.
    #: "BALANCED"/"UNBALANCED"/"LOW" — kept as the source's raw string rather
    #: than normalized, since there's no other source to normalize against yet.
    hrv_status: str | None = None
    #: 0-100, from Garmin, Oura, or Coros's MCP querySleepOverview tool — a
    #: genuine numeric score, unlike hrv_status above which has no Coros equivalent.
    sleep_score: int | None = None
    #: Coros's own qualitative bucket, e.g. "Heavy training allowed" — kept
    #: as the source's raw string, same reasoning as hrv_status/
    #: training_readiness_level above.
    recovery_level: str | None = None
    recovery_percent: int | None = None
    recovery_estimated_full_hours: float | None = None
    #: Coros's own MCP queryEvoLab tool (section=trainingLoad) — short-term
    #: (roughly 7-day) and long-term (roughly 28-day) training load, and
    #: their ratio (ACWR-style; >1 means recent load is rising relative to
    #: the longer baseline). No Garmin equivalent field exists to share
    #: this with; Garmin's closest concept (acuteLoad) already only ever
    #: surfaces inside training_readiness_* above, not as its own number.
    training_load_short_term: float | None = None
    training_load_long_term: float | None = None
    #: Oura's own daily readiness score, 1-100 — confirmed via Oura's
    #: published OpenAPI spec (PublicDailyReadiness.score) to be a distinct
    #: figure from sleep_score/activity_score below, not a renamed version
    #: of either. See sources/oura.py.
    readiness_score: int | None = None
    #: Oura's own daily activity score, 1-100 (PublicDailyActivity.score) —
    #: separate from sleep_score (PublicDailySleep.score, shared field above)
    #: and readiness_score above; Oura computes all three independently.
    activity_score: int | None = None
    #: Deep/REM/light sleep stage durations in seconds. Garmin returns them
    #: with the rest of its sleep data; for Oura they come from its
    #: separate "sleep" (session-level) endpoint — NOT available on the same
    #: document as sleep_score above (PublicDailySleep has no duration
    #: fields at all, confirmed via Oura's schema: only id/day/score/
    #: contributors/timestamp). See sources/oura.py's module docstring.
    deep_sleep_seconds: float | None = None
    rem_sleep_seconds: float | None = None
    light_sleep_seconds: float | None = None
    #: Average heart rate variability during sleep, in milliseconds — Oura's
    #: own average_hrv field on the sleep session, distinct from
    #: hrv_last_night_avg above (that field is populated only by Garmin;
    #: kept separate rather than reused since the two sources compute "last
    #: night's HRV" differently and shouldn't be silently merged).
    oura_avg_hrv: float | None = None


@dataclass(slots=True)
class SleepNight:
    """One night's sleep, dated by the day it ended."""

    day: date
    sleep_seconds: float
    #: 0-100.
    score: int | None = None
    deep_seconds: float | None = None
    light_seconds: float | None = None
    rem_seconds: float | None = None


@dataclass(slots=True)
class FitnessAssessment:
    """A point-in-time fitness/race-readiness snapshot, normalized across
    sources — produced by Coros's MCP queryEvoLab tool, section=overview (see
    sources/coros_mcp.py), and by Garmin, which only fills in vo2_max and the
    threshold heart rate fields.

    Deliberately separate from DailySummary: unlike steps/HRV/sleep, which
    are genuinely per-day figures, these are the source's current best estimate
    given ALL of a user's training history — there's no meaningful "today's
    VO2max" the way there's a "today's step count". Fields are individually
    optional since Coros's own tool only returns whichever of these it has
    enough data to compute (confirmed: an account with little training
    history got only threshold_pace_seconds_per_km, with vo2_max and every
    race prediction absent).
    """

    source: str
    vo2_max: float | None = None
    running_performance: float | None = None
    threshold_pace_seconds_per_km: float | None = None
    #: From the user's Garmin heart rate zones, so it can be one they entered.
    threshold_heart_rate: int | None = None
    #: Garmin's name for how those zones were set, e.g. "LACTATE_THRESHOLD" or
    #: "CUSTOM".
    heart_rate_zone_method: str | None = None
    race_prediction_5k_seconds: float | None = None
    race_prediction_10k_seconds: float | None = None
    race_prediction_half_marathon_seconds: float | None = None
    race_prediction_marathon_seconds: float | None = None


@dataclass(slots=True)
class BodyComposition:
    """A single body composition / weigh-in reading, normalized across sources."""

    source: str
    timestamp: datetime
    weight_kg: float
    body_fat_percent: float | None = None
    muscle_mass_kg: float | None = None
    bmi: float | None = None


@dataclass(slots=True)
class TrainingLoad:
    """Recent training load; see training_load.calculate_training_load."""

    last_7_days: float | None = None
    #: Average per week over the last 28 days.
    weekly_average: float | None = None
    #: last_7_days / weekly_average. Above 1 means more training than usual.
    ratio: float | None = None


@dataclass(slots=True)
class WorkoutData:
    """Full payload fetched by a source on each coordinator refresh."""

    activities: list[Activity] = field(default_factory=list)
    #: The most recently started activity in the saved log, whatever day it was
    #: on. Set by the coordinator, not by sources: their activities above only
    #: cover the current poll, so they're empty on a rest day.
    last_activity: Activity | None = None
    #: Set by the coordinator from the saved log, like last_activity.
    training_load: TrainingLoad = field(default_factory=TrainingLoad)
    daily_summary: DailySummary | None = None
    #: Recent nights, oldest first. Nights without recorded sleep are left out.
    sleep_nights: list[SleepNight] = field(default_factory=list)
    body_composition: BodyComposition | None = None
    fitness_assessment: FitnessAssessment | None = None
