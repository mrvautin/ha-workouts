"""Garmin Connect data source, backed by Garmin's official "Personal API"
program (https://developer.garmin.com/gc-developer-program/personal/), NOT
the unofficial garminconnect library this integration used previously.

The Personal API is a genuinely self-serve, individual-use program: a user
generates their own long-lived API key at
connect.garmin.com/app/settings/personalApiToken (expiry of their choosing,
up to 1 year) and that key alone authenticates every request — no app
registration, no OAuth client_id/secret, no approval queue (unlike Garmin's
separate, paused, multi-user "Connect Developer Program"). This sidesteps
the previous approach's real downsides: storing the user's actual Garmin
account password, and depending on a reverse-engineered, unsupported login
flow that could break at any time.

Auth is a simple, non-OAuth bearer-token exchange (confirmed against
Garmin's own official sample client, github.com/garmin/connect-personal-api-python):
POST the API key (as `Authorization: ApiKey <key>`) to a token endpoint,
get back a plain-text (NOT JSON) bearer token good for 24h or until the
underlying key expires, whichever is sooner. There is no refresh token —
"refreshing" just means repeating the same exchange with the same API key.
When the key itself expires (up to 1 year after creation), every exchange
starts failing and the user must generate a new key in Garmin Connect and
re-enter it via this integration's Reconfigure flow; there is no way to
renew a key in place.

Confirmed via Garmin's own published OpenAPI spec (extracted from
developer.garmin.com/gc-developer-program/personal/swagger-docs/) plus live
calls against a real account:
- Daily summary, HRV (with status classification), sleep (with stage
  breakdown), body battery, fitness age, heart rate zones: all present,
  often richer than the old garminconnect library exposed.
- Per-km/mile splits: NOT present in ActivitySummaryDTO.splitSummaries,
  despite that field's splitType enum formally including MARKER_KILOMETER/
  MARKER_MILE — confirmed by direct testing that Garmin's API never
  actually populates those values for real activities (checked 11 real
  running activities, each with 6-16 genuine on-device laps per their own
  lapCount field, zero MARKER_KILOMETER entries returned by any of them;
  splitSummaries only ever contained whole-activity-level buckets like
  INTERVAL_ACTIVE/RWD_RUN/RWD_WALK). The real per-lap data only exists in
  the original recorded .FIT file, downloadable via
  GET /download-service/files/activity/{id} (a zipped .fit) — see
  _parse_splits_from_fit below, which parses that file's `lap` messages
  directly (via the fitdecode library) rather than trying to get this from
  any JSON endpoint.
- VO2 max: from GET /metrics-service/metrics/maxmet/daily/{start}/{end},
  which Garmin added in late 2026 and which returned real values for a live
  account. Only days with a measurement are included. Don't use
  SummarizedActivityDTO.vO2MaxValue on the activities list: it was empty for
  all 50 real activities checked.
- Training Readiness (score/level/feedback): genuinely absent, despite Garmin
  Connect's own app showing it. It lives in an internal Garmin service that
  rejects the Personal API's bearer token, so there's no sensor for it.
- Training status, acute/chronic load, lactate threshold pace and race
  predictions: not in the published spec, and their Garmin Connect paths
  return nothing here (checked December 2026). training_load.py works out load
  from each activity instead.
"""
from __future__ import annotations

import asyncio
import io
import logging
import zipfile
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp
import fitdecode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..models import (
    Activity,
    ActivitySplit,
    ActivityStreams,
    ActivityType,
    DailySummary,
    FitnessAssessment,
    HeartRateSample,
    SleepNight,
    StreamSample,
    WorkoutData,
)
from .base import (
    WorkoutSource,
    WorkoutSourceAuthError,
    WorkoutSourceError,
    WorkoutSourceRateLimitedError,
    WorkoutSourceReauthRequiredError,
)

_LOGGER = logging.getLogger(__name__)

_BASE_URL = "https://personal.connectapi.garmin.com"
_TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"

#: Garmin's sleep endpoint has been seen to hang. Without a limit of our own,
#: that would hold up the whole poll for aiohttp's default five minutes.
_OPTIONAL_REQUEST_TIMEOUT_SECONDS = 20

#: Garmin only returns days with a new VO2 max measurement, so look back far
#: enough to find the latest one.
_VO2_MAX_LOOKBACK = timedelta(days=27)

#: 31 days including today, the most Garmin allows in one request.
_SLEEP_LOOKBACK = timedelta(days=30)

#: Pause after a network-level failure exchanging the Personal API key (DNS,
#: timeout, connection refused — NOT a rejected key or rate limit, both
#: handled separately) before surfacing the error — see CorosSource's
#: identical constant/reasoning.
_NETWORK_ERROR_BACKOFF_SECONDS = 30.0

# Garmin's own activity type keys, mapped to our normalized ActivityType.
_ACTIVITY_TYPE_MAP: dict[str, ActivityType] = {
    "running": ActivityType.RUNNING,
    "indoor_running": ActivityType.RUNNING,
    "treadmill_running": ActivityType.RUNNING,
    "trail_running": ActivityType.RUNNING,
    "cycling": ActivityType.CYCLING,
    "road_biking": ActivityType.CYCLING,
    "mountain_biking": ActivityType.CYCLING,
    "e_bike_mountain": ActivityType.CYCLING,
    "lap_swimming": ActivityType.SWIMMING,
    "open_water_swimming": ActivityType.SWIMMING,
    "walking": ActivityType.WALKING,
    "hiking": ActivityType.HIKING,
    "strength_training": ActivityType.STRENGTH_TRAINING,
    "yoga": ActivityType.YOGA,
}


#: Fallback for type keys missing from _ACTIVITY_TYPE_MAP: Garmin gives each
#: variant (treadmill_running, indoor_running...) a parentTypeId pointing at
#: its top-level type's typeId, so a variant we haven't listed still lands in
#: the right category instead of OTHER. Only ids confirmed against a real
#: account's history are listed (top-level types themselves have parent 17,
#: "all", which is deliberately absent).
_PARENT_TYPE_ID_MAP: dict[int, ActivityType] = {
    1: ActivityType.RUNNING,
    2: ActivityType.CYCLING,
    9: ActivityType.WALKING,
}


def _map_activity_type(activity_type: dict[str, Any]) -> ActivityType:
    """Map an activities-list entry's activityType object to ActivityType."""
    type_key = (activity_type.get("typeKey") or "").lower()
    if type_key in _ACTIVITY_TYPE_MAP:
        return _ACTIVITY_TYPE_MAP[type_key]
    return _PARENT_TYPE_ID_MAP.get(activity_type.get("parentTypeId"), ActivityType.OTHER)


def _parse_sleep_nights(raw: dict[str, Any] | list[Any]) -> list[SleepNight]:
    """Every night with recorded sleep, oldest first."""
    nights: dict[date, SleepNight] = {}
    for row in raw if isinstance(raw, list) else []:
        # 0 or missing means no sleep was recorded, not a night of 0 minutes.
        if not (seconds := row.get("sleepTimeSeconds")) or not row.get("calendarDate"):
            continue
        day = date.fromisoformat(row["calendarDate"])
        nights[day] = SleepNight(
            day=day,
            sleep_seconds=seconds,
            score=((row.get("sleepScores") or {}).get("overall") or {}).get("value"),
            deep_seconds=row.get("deepSleepSeconds"),
            light_seconds=row.get("lightSleepSeconds"),
            # A device that can't detect REM hasn't measured 0 minutes of it.
            rem_seconds=(
                None if row.get("deviceRemCapable") is False else row.get("remSleepSeconds")
            ),
        )
    return [nights[day] for day in sorted(nights)]


def _parse_vo2_max(raw: dict[str, Any] | list[Any] | None) -> float | None:
    """The most recent running/walking VO2 max, or None without a measurement.

    Cycling and rowing have their own values, which aren't comparable.
    """
    latest_day, latest = "", None
    for row in raw if isinstance(raw, list) else []:
        measured = row.get("generic") or {}
        value = measured.get("vo2MaxPreciseValue") or measured.get("vo2MaxValue")
        day = measured.get("calendarDate") or ""
        if value and day >= latest_day:
            latest_day, latest = day, value
    return latest


def _parse_threshold_heart_rate(
    raw: dict[str, Any] | list[Any] | None,
) -> tuple[int | None, str | None]:
    """(lactate threshold heart rate, how the zones were set) from the user's zones.

    The running zones if they have their own threshold, otherwise the default
    ones. Other sports have different thresholds, so they're not used.
    """
    zones = {zone.get("sport"): zone for zone in raw} if isinstance(raw, list) else {}
    for sport in ("RUNNING", "DEFAULT"):
        zone = zones.get(sport) or {}
        if threshold := zone.get("lactateThresholdHeartRateUsed"):
            return threshold, zone.get("trainingMethod")
    return None, None


def _parse_hrv(raw: dict[str, Any] | None) -> tuple[float | None, float | None, str | None]:
    """Extract (last_night_avg, weekly_avg, status) from GET /hrv-service/hrv/{date}.

    Returns all-None for a day with no overnight HRV reading yet (e.g. the
    watch wasn't worn overnight, or hasn't synced) — the endpoint can return
    a 200 with no "hrvSummary" block in that case, which is normal, not an
    error.
    """
    summary = (raw or {}).get("hrvSummary") or {}
    return (
        summary.get("lastNightAvg"),
        summary.get("weeklyAvg"),
        summary.get("status"),
    )


def _parse_hr_time_in_zones(item: dict[str, Any]) -> list[float] | None:
    """Read hrTimeInZone_1..5 (seconds) off an activities-list entry.

    Present on the same SummarizedActivityDTO response as every other
    activity field (confirmed against a real account), so no extra request.
    None when Garmin sent none of them, e.g. an activity recorded without HR.
    """
    zones = [item.get(f"hrTimeInZone_{zone}") for zone in range(1, 6)]
    if all(value is None for value in zones):
        return None
    return [float(value or 0.0) for value in zones]


def _unzip_fit(fit_zip_bytes: bytes) -> bytes | None:
    """The first .fit file in a downloaded archive, or None if there isn't one."""
    try:
        with zipfile.ZipFile(io.BytesIO(fit_zip_bytes)) as zf:
            fit_names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            return zf.read(fit_names[0]) if fit_names else None
    except zipfile.BadZipFile:
        return None


#: Sports whose FIT cadence counts strides, which are two steps each.
#: "transition" is the time between two legs of a multisport activity.
_ON_FOOT_SPORTS = {"running", "walking", "hiking", "transition"}


def _convert_cadence(
    samples: list[StreamSample],
    timestamps: list[datetime],
    legs: list[tuple[datetime, str | None]],
    sport: str | None,
) -> str:
    """Turn strides into steps wherever the sport was on foot; return the unit.

    legs is (start, sport) for each session: one normally, several for a
    multisport activity. sport is the fallback for a file without any.
    """
    legs = sorted(legs, key=lambda leg: leg[0])
    units = set()
    for sample, timestamp in zip(samples, timestamps, strict=True):
        if sample.cadence is None:
            continue
        current = legs[0][1] if legs else sport
        for start, leg_sport in legs:
            if start <= timestamp:
                current = leg_sport
        on_foot = current in _ON_FOOT_SPORTS
        sample.cadence = round(sample.cadence * (2 if on_foot else 1), 1)
        units.add("spm" if on_foot else "rpm")
    return units.pop() if len(units) == 1 else "spm on foot, otherwise rpm"


def _parse_streams_from_fit(fit_zip_bytes: bytes) -> ActivityStreams:
    """Every `record` message in a downloaded .FIT file. Position is left out.

    Unlike _parse_splits_from_fit, an unreadable file raises rather than
    returning nothing: this backs an explicit user request, where "nothing
    recorded" would be the wrong answer.
    """
    fit_bytes = _unzip_fit(fit_zip_bytes)
    if fit_bytes is None:
        raise WorkoutSourceError("Garmin's download did not contain a FIT file")

    samples: list[StreamSample] = []
    timestamps: list[datetime] = []
    sport: str | None = None
    legs: list[tuple[datetime, str | None]] = []
    try:
        with fitdecode.FitReader(io.BytesIO(fit_bytes)) as fit:
            for frame in fit:
                if not isinstance(frame, fitdecode.FitDataMessage):
                    continue
                if frame.name == "sport":
                    sport = sport or _fit_field(frame, "sport")
                if frame.name == "session":
                    start = _fit_field(frame, "start_time")
                    if isinstance(start, datetime):
                        legs.append((start, _fit_field(frame, "sport")))
                if frame.name != "record":
                    continue
                timestamp = _fit_field(frame, "timestamp")
                if not isinstance(timestamp, datetime):
                    continue
                timestamps.append(timestamp)
                cadence = _fit_field(frame, "cadence")
                if cadence is not None:
                    cadence += _fit_field(frame, "fractional_cadence") or 0
                samples.append(
                    StreamSample(
                        # From the first record even if it has no readings, so a
                        # sensor that connects late doesn't shift later samples.
                        elapsed_seconds=int((timestamp - timestamps[0]).total_seconds()),
                        # 0 means no contact, not a reading.
                        heart_rate=_fit_field(frame, "heart_rate") or None,
                        distance=_rounded(_fit_field(frame, "distance"), 2),
                        speed=_rounded(_first_fit_field(frame, "enhanced_speed", "speed"), 3),
                        altitude=_rounded(
                            _first_fit_field(frame, "enhanced_altitude", "altitude"), 1
                        ),
                        power=_fit_field(frame, "power"),
                        cadence=cadence,
                    )
                )
    except fitdecode.FitError as err:
        raise WorkoutSourceError(f"Could not read the activity's FIT file: {err}") from err

    # Only now, since sessions come at the end of the file.
    return ActivityStreams(samples, _convert_cadence(samples, timestamps, legs, sport))


def _parse_heart_rate_from_fit(fit_zip_bytes: bytes) -> list[HeartRateSample]:
    """Every heart-rate reading in a downloaded .FIT file."""
    return [
        HeartRateSample(sample.elapsed_seconds, sample.heart_rate)
        for sample in _parse_streams_from_fit(fit_zip_bytes).samples
        if sample.heart_rate is not None
    ]


def _parse_splits_from_fit(fit_zip_bytes: bytes) -> list[ActivitySplit]:
    """Parse per-km/mile auto-lap splits out of a downloaded .FIT file's
    `lap` messages — see module docstring for why this, rather than any
    JSON endpoint, is the only place this data actually exists.

    fit_zip_bytes is the raw response body of GET
    /download-service/files/activity/{id} — a zip archive. Confirmed by
    direct testing that a single-activity download always contains exactly
    one .fit entry (observed name: "{activityId}_ACTIVITY.fit"), but the
    exact filename isn't documented anywhere, so this matches by extension
    rather than assuming a name.

    Every field read from a lap message is optional per the FIT spec
    itself (sparse/extensible by design) — a device without a barometric
    altimeter, for instance, simply omits total_ascent. avg_speed is
    notably NOT reliably present (confirmed absent on a real device/
    activity in testing) despite being a documented lap field, so pace is
    always derived here from distance/time instead of trusted from the
    file directly.

    Cadence: FIT's lap-level field is sport-specific — avg_running_cadence
    for running (in STRIDES/min; doubled here to match steps/min, the same
    convention Activity.avg_running_cadence_spm already uses — confirmed
    empirically: a lap's avg_running_cadence x2 lines up with the
    activity's own JSON-reported average), avg_cadence for cycling (in
    RPM already, no conversion needed). Read from each lap message's own
    `sport` field rather than threading ActivityType through the whole
    call chain from async_fetch_splits — a multi-sport FIT file could in
    principle vary per lap, though that's not a case this integration
    otherwise handles specially.
    """
    fit_bytes = _unzip_fit(fit_zip_bytes)
    if fit_bytes is None:
        return []

    splits: list[ActivitySplit] = []
    cumulative_distance = 0.0
    cumulative_elapsed = 0.0
    try:
        with fitdecode.FitReader(io.BytesIO(fit_bytes)) as fit:
            for frame in fit:
                if not (
                    isinstance(frame, fitdecode.FitDataMessage) and frame.name == "lap"
                ):
                    continue
                distance = _fit_field(frame, "total_distance") or 0.0
                duration = _fit_field(frame, "total_timer_time") or 0.0
                elapsed = _fit_field(frame, "total_elapsed_time") or duration
                cumulative_distance += distance
                cumulative_elapsed += elapsed

                pace_seconds_per_km = (duration / (distance / 1000)) if distance else None

                sport = _fit_field(frame, "sport")
                if sport == "running":
                    running_cadence = _fit_field(frame, "avg_running_cadence")
                    cadence = running_cadence * 2 if running_cadence is not None else None
                elif sport == "cycling":
                    cadence = _fit_field(frame, "avg_cadence")
                else:
                    cadence = None

                splits.append(
                    ActivitySplit(
                        index=len(splits) + 1,
                        distance_meters=distance,
                        duration_seconds=duration,
                        elapsed_seconds=elapsed,
                        cumulative_distance_meters=cumulative_distance,
                        cumulative_elapsed_seconds=cumulative_elapsed,
                        avg_pace_seconds_per_km=pace_seconds_per_km,
                        avg_heart_rate=_fit_field(frame, "avg_heart_rate"),
                        max_heart_rate=_fit_field(frame, "max_heart_rate"),
                        elevation_gain_meters=_fit_field(frame, "total_ascent"),
                        stopped_seconds=max(elapsed - duration, 0.0),
                        avg_power_watts=_fit_field(frame, "avg_power"),
                        avg_cadence=cadence,
                        avg_ground_contact_time_ms=_fit_field(frame, "avg_stance_time"),
                    )
                )
    except fitdecode.FitError:
        # A malformed/unexpected FIT file (e.g. a chained multi-session
        # file fitdecode can't fully walk) degrades to "no splits for this
        # activity" rather than failing the whole fetch — see
        # async_fetch_splits's caller in async_fetch, which already treats
        # splits as supplementary, non-critical per-activity detail.
        return []
    return splits


def _fit_field(frame: Any, field_name: str) -> Any:
    try:
        return frame.get_value(field_name)
    except KeyError:
        return None


def _rounded(value: float | None, digits: int) -> float | None:
    """Drop floating-point noise, at the precision FIT stores the field in."""
    return None if value is None else round(value, digits)


def _first_fit_field(frame: Any, *field_names: str) -> Any:
    """The first of these fields with a value. Newer devices write "enhanced_"
    fields in place of the originals, or alongside them.
    """
    for field_name in field_names:
        if (value := _fit_field(frame, field_name)) is not None:
            return value
    return None


def _parse_garmin_datetime(value: str | None) -> datetime:
    """Parse Garmin's 'YYYY-MM-DD HH:MM:SS' local-time strings into a naive datetime.

    Deliberately naive: Garmin's API returns this in the account's local time
    with no offset, and we have no way to know what timezone that is from the
    string alone (guessing UTC would be actively wrong, not just imprecise).
    Only .date() is ever read from this downstream (see
    sensor.py/statistics_import.py), so the missing tzinfo doesn't affect
    correctness there.
    """
    if not value:
        return datetime.min  # noqa: DTZ901
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007


class GarminSource(WorkoutSource):
    """Fetches activity and daily summary data from Garmin's official Personal API."""

    key = "garmin"
    # Officially documented program, but with no published rate limit — pace
    # conservatively, matching this integration's existing convention for
    # every other unofficial/undocumented-limit source.
    backfill_chunk_pause_seconds = 15.0

    def __init__(self, hass: HomeAssistant, api_key: str) -> None:
        self._hass = hass
        self._api_key = api_key
        self._access_token: str | None = None
        # Serializes concurrent token exchanges the same way CorosSource's
        # _mcp_lock/_auth_lock do — the coordinator's periodic poll and the
        # background history backfill share one GarminSource instance, so an
        # expired-token moment during a long backfill could otherwise trigger
        # two concurrent exchanges for no reason.
        self._auth_lock = asyncio.Lock()
        self._sleep_nights: list[SleepNight] = []
        self._threshold_heart_rate: tuple[int | None, str | None] = (None, None)
        # Set once Garmin has rejected this API key — unlike Coros's token,
        # there is no "session expired, a relogin fixes it" case for this key
        # at all (see module docstring: no refresh token exists), so ANY
        # rejection means the key itself needs regenerating. Once True, every
        # subsequent call short-circuits to re-raising
        # WorkoutSourceReauthRequiredError without hitting Garmin's token
        # endpoint again — see CorosSource's identical flag for why (repeated
        # failed exchanges against a known-bad credential, every backfill
        # chunk and every poll). Only reset by constructing a fresh
        # GarminSource with a new key (i.e. after a successful reauth).
        self._reauth_required = False

    def _client(self) -> aiohttp.ClientSession:
        return async_get_clientsession(self._hass)

    async def async_authenticate(self) -> None:
        if self._reauth_required:
            # Already confirmed bad — don't hit Garmin's token endpoint again
            # until the user supplies a new key via reauth (see __init__'s
            # _reauth_required docstring).
            raise WorkoutSourceReauthRequiredError(
                "Garmin Personal API key was previously rejected; "
                "reauthentication is required"
            )

        async with self._auth_lock:
            if self._access_token is not None:
                # Another caller already re-authenticated while we were waiting.
                return
            await self._async_exchange_token()

    async def _async_exchange_token(self) -> None:
        """Exchange the long-lived Personal API key for a bearer access
        token. Not a "login" in the traditional sense — there's no session,
        just this bearer token, valid up to 24h or until the underlying key
        itself expires (see module docstring)."""
        try:
            async with self._client().post(
                f"{_BASE_URL}{_TOKEN_PATH}",
                headers={"Accept": "*/*", "Authorization": f"ApiKey {self._api_key}"},
            ) as resp:
                # 404 is what Garmin returns for a key that has been deleted, and
                # 401 for one that never existed.
                if resp.status in (401, 404):
                    # Unlike the bearer token (which simply re-exchanges on
                    # expiry — see _request below), the underlying API key
                    # itself has no refresh mechanism at all (see module
                    # docstring): any rejection here means it's genuinely
                    # expired/revoked and needs regenerating.
                    self._reauth_required = True
                    raise WorkoutSourceReauthRequiredError(
                        "Garmin Personal API key was rejected — it may have expired or been "
                        "revoked. Generate a new key at Garmin Connect's Personal API Key "
                        "settings page and reconnect this integration."
                    )
                if resp.status == 429:
                    raise WorkoutSourceRateLimitedError("Garmin Personal API rate limited us")
                resp.raise_for_status()
                # Response is the raw bearer token as plain text, NOT JSON —
                # confirmed against Garmin's own official sample client.
                token = (await resp.text()).strip()
        except aiohttp.ClientError as err:
            # Transient connectivity issue, not a bad key — a short pause
            # keeps a brief network blip from being hammered on every
            # subsequent chunk fetch in a tight backfill loop (see
            # CorosSource's identical backoff for the same reasoning).
            await asyncio.sleep(_NETWORK_ERROR_BACKOFF_SECONDS)
            raise WorkoutSourceError(f"Could not connect to Garmin Personal API: {err}") from err

        if not token:
            raise WorkoutSourceAuthError("Garmin Personal API token exchange returned no token")
        self._access_token = token

    async def _async_ensure_authenticated(self) -> None:
        if self._access_token is None:
            await self.async_authenticate()

    async def _request(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | list[Any]:
        """GET one endpoint, retrying once with a fresh token on a 401.

        A 401 here means the bearer token itself expired mid-session (normal
        — it's only valid up to 24h) rather than the underlying API key
        being bad; _async_exchange_token distinguishes the "key rejected"
        case at exchange time, above.
        """
        await self._async_ensure_authenticated()
        assert self._access_token is not None

        for attempt in range(2):
            try:
                async with self._client().get(
                    f"{_BASE_URL}{path}",
                    headers={
                        "Accept": "application/json",
                        "Authorization": f"Bearer {self._access_token}",
                    },
                    params=params,
                ) as resp:
                    if resp.status == 401 and attempt == 0:
                        self._access_token = None
                        await self._async_exchange_token()
                        continue
                    if resp.status == 401:
                        # The key exchange above succeeded (got a fresh
                        # bearer token) but the API call was still rejected
                        # — not the normal "bearer token simply expired"
                        # case (that's already handled by the retry above),
                        # so there's nothing a plain retry can fix here.
                        self._reauth_required = True
                        raise WorkoutSourceReauthRequiredError(
                            "Garmin Personal API rejected the request even after refreshing "
                            "the token — the underlying API key has likely expired."
                        )
                    if resp.status == 404:
                        return {}
                    if resp.status == 429:
                        raise WorkoutSourceRateLimitedError("Garmin Personal API rate limited us")
                    resp.raise_for_status()
                    return await resp.json()
            except aiohttp.ClientError as err:
                raise WorkoutSourceError(
                    f"Error communicating with Garmin Personal API: {err}"
                ) from err
        raise WorkoutSourceError("Garmin Personal API request failed after token refresh")

    async def _download_fit(self, activity_id: str) -> bytes | None:
        """Download one activity's original recorded file (a zipped .FIT —
        see _parse_splits_from_fit) — same auth/retry shape as _request,
        but the response body is binary, not JSON, so it can't share that
        method directly.
        """
        await self._async_ensure_authenticated()
        assert self._access_token is not None

        for attempt in range(2):
            try:
                async with self._client().get(
                    f"{_BASE_URL}/download-service/files/activity/{activity_id}",
                    headers={"Authorization": f"Bearer {self._access_token}"},
                ) as resp:
                    if resp.status == 401 and attempt == 0:
                        self._access_token = None
                        await self._async_exchange_token()
                        continue
                    if resp.status == 401:
                        # See _request's identical case above for why this
                        # is reauth-worthy, not a plain retry-later error.
                        self._reauth_required = True
                        raise WorkoutSourceReauthRequiredError(
                            "Garmin Personal API rejected the request even after refreshing "
                            "the token — the underlying API key has likely expired."
                        )
                    if resp.status == 404:
                        return None
                    if resp.status == 429:
                        raise WorkoutSourceRateLimitedError("Garmin Personal API rate limited us")
                    resp.raise_for_status()
                    return await resp.read()
            except aiohttp.ClientError as err:
                raise WorkoutSourceError(
                    f"Error communicating with Garmin Personal API: {err}"
                ) from err
        raise WorkoutSourceError("Garmin Personal API request failed after token refresh")

    async def async_fetch(self, target_day: date) -> WorkoutData:
        day_str = target_day.isoformat()

        raw_activities = await self._request(
            "/activitylist-service/activities/search/activities",
            {"start": 0, "limit": 20, "startDate": day_str, "endDate": day_str},
        )
        raw_summary = await self._request(
            "/usersummary-service/v2/dailysummaries",
            {"startDate": day_str, "endDate": day_str},
        )
        raw_hrv = await self._request(f"/hrv-service/hrv/{day_str}")
        raw_sleep = await self._async_request_optional(
            "/sleep-service/sleep/dailySleepSummariesByDate",
            {"startDate": (target_day - _SLEEP_LOOKBACK).isoformat(), "endDate": day_str},
        )
        if raw_sleep is not None:
            self._sleep_nights = _parse_sleep_nights(raw_sleep)
        # Otherwise the request failed, so keep what the last one returned.
        raw_vo2_max = await self._async_request_optional(
            "/metrics-service/metrics/maxmet/daily/"
            f"{(target_day - _VO2_MAX_LOOKBACK).isoformat()}/{day_str}"
        )
        raw_zones = await self._async_request_optional(
            # Without "false", Garmin makes up zones for users who have none.
            "/biometric-service/heartRateZones/v2",
            {"generateDefaults": "false"},
        )
        if raw_zones is not None:
            self._threshold_heart_rate = _parse_threshold_heart_rate(raw_zones)
        threshold_heart_rate, zone_method = self._threshold_heart_rate

        activities = [self._parse_activity(item) for item in raw_activities or []]
        summary = self._parse_daily_summary(raw_summary, target_day, raw_hrv)

        # Splits are one extra API call per activity — cheap here since a
        # single day's poll only ever returns a handful of new activities at
        # most (unlike async_fetch_activities_range's backfill, which can
        # return hundreds; see sources/base.py's WorkoutSource docstring and
        # statistics_import.py's splits backfill job for why that path
        # deliberately does NOT fetch splits inline).
        for activity in activities:
            activity.splits = await self.async_fetch_splits(activity.source_id)

        return WorkoutData(
            activities=activities,
            daily_summary=summary,
            sleep_nights=list(self._sleep_nights),
            fitness_assessment=FitnessAssessment(
                source=self.key,
                vo2_max=_parse_vo2_max(raw_vo2_max),
                threshold_heart_rate=threshold_heart_rate,
                heart_rate_zone_method=zone_method,
            ),
        )

    async def _async_request_optional(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | list[Any] | None:
        """GET an endpoint only some sensors need, or None if it failed.

        A failure or a slow response here must not cost the user every other
        sensor, so only problems that affect all requests (auth, rate limiting)
        are raised.
        """
        try:
            async with asyncio.timeout(_OPTIONAL_REQUEST_TIMEOUT_SECONDS):
                return await self._request(path, params)
        except WorkoutSourceRateLimitedError:
            raise
        except (WorkoutSourceError, TimeoutError) as err:
            _LOGGER.debug("Could not fetch %s from Garmin: %r", path, err)
            return None

    async def async_fetch_sleep_range(self, start: date, end: date) -> list[SleepNight]:
        """Nights ending on these days, at most 31 of them. For the history import."""
        return _parse_sleep_nights(
            await self._request(
                "/sleep-service/sleep/dailySleepSummariesByDate",
                {"startDate": start.isoformat(), "endDate": end.isoformat()},
            )
        )

    async def async_fetch_splits(self, source_id: str) -> list[ActivitySplit]:
        """Fetch per-km/mile auto-lap splits for one activity.

        Used both for today's newly-seen activities (see async_fetch above)
        and by the opt-in historical splits backfill job (see
        statistics_import.async_backfill_activity_splits). Downloads and
        parses the activity's original .FIT file — see module docstring and
        _parse_splits_from_fit for why no JSON endpoint actually has this
        data, despite Garmin's own OpenAPI spec formally documenting a
        splitType value that looks like it should.
        """
        fit_zip_bytes = await self._download_fit(source_id)
        if fit_zip_bytes is None:
            return []
        # Decompression + pure-Python FIT parsing of a full activity file is
        # enough CPU work to stall the event loop for every other
        # integration while it runs — this fires on every poll that sees a
        # new activity, and once per activity during the splits backfill, so
        # it needs to run off the event loop rather than inline.
        return await self._hass.async_add_executor_job(_parse_splits_from_fit, fit_zip_bytes)

    async def async_fetch_heart_rate(self, source_id: str) -> list[HeartRateSample]:
        """Download one activity's .FIT file and return its heart-rate readings.

        Empty if the activity was recorded without heart rate.
        """
        return await self._async_parse_recording(source_id, _parse_heart_rate_from_fit)

    async def async_fetch_streams(self, source_id: str) -> ActivityStreams:
        """Download one activity's .FIT file and return everything recorded in it."""
        return await self._async_parse_recording(source_id, _parse_streams_from_fit)

    async def _async_parse_recording[T](
        self, source_id: str, parse: Callable[[bytes], T]
    ) -> T:
        fit_zip_bytes = await self._download_fit(source_id)
        if fit_zip_bytes is None:
            raise WorkoutSourceError("Garmin has no original file for this activity")
        return await self._hass.async_add_executor_job(parse, fit_zip_bytes)

    async def async_fetch_activities_range(
        self, start_day: date, end_day: date
    ) -> list[Activity]:
        """Fetch all activities between start_day and end_day (inclusive). Used for backfill."""
        activities: list[Activity] = []
        start = 0
        page_size = 100
        while True:
            raw_activities = await self._request(
                "/activitylist-service/activities/search/activities",
                {
                    "start": start,
                    "limit": page_size,
                    "startDate": start_day.isoformat(),
                    "endDate": end_day.isoformat(),
                },
            )
            items = raw_activities if isinstance(raw_activities, list) else []
            activities.extend(self._parse_activity(item) for item in items)
            if len(items) < page_size:
                break
            start += page_size
        return activities

    def _parse_activity(self, item: dict[str, Any]) -> Activity:
        return Activity(
            source=self.key,
            source_id=str(item.get("activityId")),
            activity_type=_map_activity_type(item.get("activityType") or {}),
            start=_parse_garmin_datetime(item.get("startTimeLocal")),
            duration_seconds=float(item.get("duration") or 0),
            distance_meters=item.get("distance"),
            calories=item.get("calories"),
            avg_heart_rate=item.get("averageHR"),
            max_heart_rate=item.get("maxHR"),
            elevation_gain_meters=item.get("elevationGain"),
            name=item.get("activityName"),
            hr_time_in_zone_seconds=_parse_hr_time_in_zones(item),
            # All of the below ride on this same SummarizedActivityDTO
            # response — no extra API call, see models.py's Activity docstring.
            avg_running_cadence_spm=item.get("averageRunningCadenceInStepsPerMinute"),
            max_running_cadence_spm=item.get("maxRunningCadenceInStepsPerMinute"),
            avg_cycling_cadence_rpm=item.get("averageBikingCadenceInRevPerMinute"),
            max_cycling_cadence_rpm=item.get("maxBikingCadenceInRevPerMinute"),
            avg_power_watts=item.get("avgPower"),
            max_power_watts=item.get("maxPower"),
            normalized_power_watts=item.get("normPower"),
            avg_vertical_oscillation_cm=item.get("avgVerticalOscillation"),
            avg_vertical_ratio_percent=item.get("avgVerticalRatio"),
            avg_ground_contact_time_ms=item.get("avgGroundContactTime"),
            aerobic_training_effect=item.get("aerobicTrainingEffect"),
            anaerobic_training_effect=item.get("anaerobicTrainingEffect"),
            aerobic_training_effect_label=item.get("aerobicTrainingEffectMessage"),
            anaerobic_training_effect_label=item.get("anaerobicTrainingEffectMessage"),
            training_load=item.get("activityTrainingLoad"),
            fastest_split_1km_seconds=item.get("fastestSplit_1000"),
            fastest_split_5km_seconds=item.get("fastestSplit_5000"),
            fastest_split_10km_seconds=item.get("fastestSplit_10000"),
            fastest_split_half_marathon_seconds=item.get("fastestSplit_21098"),
            fastest_split_marathon_seconds=item.get("fastestSplit_42195"),
        )

    def _parse_daily_summary(
        self,
        raw_summary: dict[str, Any] | list[Any],
        target_day: date,
        raw_hrv: dict[str, Any] | list[Any],
    ) -> DailySummary:
        summary_days = raw_summary.get("data") if isinstance(raw_summary, dict) else None
        day_summary = (summary_days or [{}])[-1] if summary_days else {}
        movement = day_summary.get("movement") or {}
        calories = day_summary.get("calories") or {}
        heart_rate = day_summary.get("heartRate") or {}
        stress = day_summary.get("stress") or {}
        body_battery = day_summary.get("bodyBattery") or {}

        hrv_last_night_avg, hrv_weekly_avg, hrv_status = _parse_hrv(
            raw_hrv if isinstance(raw_hrv, dict) else None
        )

        return DailySummary(
            source=self.key,
            day=target_day,
            steps=(movement.get("steps") or {}).get("value"),
            resting_heart_rate=heart_rate.get("restingValue"),
            active_calories=calories.get("burnedActive"),
            floors_climbed=(movement.get("floorsAscended") or {}).get("value"),
            stress_avg=stress.get("avgLevel"),
            body_battery_max=body_battery.get("maxValue"),
            body_battery_min=body_battery.get("minValue"),
            hrv_last_night_avg=hrv_last_night_avg,
            hrv_weekly_avg=hrv_weekly_avg,
            hrv_status=hrv_status,
        )

    @classmethod
    def config_schema_fields(cls) -> dict[str, Any]:
        return {"api_key": str}
