"""Actions for looking up stored activities and what was recorded during them.

get_activities reads only the persisted activity log, details included.
get_activity_heart_rate and get_activity_streams download the activity's
original file from Garmin each time they're called; the samples are returned to
the caller and never stored.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import timedelta

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .activity_log import async_get_activities_in_range, async_load_activities
from .const import CONF_SOURCE_TYPE, DOMAIN, SOURCE_GARMIN, SOURCE_TYPES
from .models import Activity, ActivityType, HeartRateSample, StreamSample
from .sources.base import (
    WorkoutSourceAuthError,
    WorkoutSourceError,
    WorkoutSourceRateLimitedError,
)
from .sources.garmin import GarminSource

SERVICE_GET_ACTIVITIES = "get_activities"
SERVICE_GET_ACTIVITY_HEART_RATE = "get_activity_heart_rate"
SERVICE_GET_ACTIVITY_STREAMS = "get_activity_streams"

#: StreamSample field: unit. Cadence's depends on the activity.
STREAM_METRICS: dict[str, str | None] = {
    "heart_rate": "bpm",
    "distance": "m",
    "speed": "m/s",
    "altitude": "m",
    "power": "W",
    "cadence": None,
}

DEFAULT_ACTIVITIES_DAYS = 30
DEFAULT_SAMPLE_SPACING_SECONDS = 10

GET_ACTIVITIES_SCHEMA = vol.Schema(
    {
        vol.Required("source"): vol.In(SOURCE_TYPES),
        vol.Optional("activity_type"): vol.In([t.value for t in ActivityType]),
        vol.Optional("start_date"): cv.date,
        vol.Optional("end_date"): cv.date,
        vol.Optional("include_details", default=False): cv.boolean,
    }
)

GET_ACTIVITY_HEART_RATE_SCHEMA = vol.Schema(
    {
        vol.Required("activity_id"): cv.string,
        vol.Optional("start_seconds", default=0): cv.positive_int,
        vol.Optional("end_seconds"): cv.positive_int,
        vol.Optional(
            "min_spacing_seconds", default=DEFAULT_SAMPLE_SPACING_SECONDS
        ): cv.positive_int,
    }
)

GET_ACTIVITY_STREAMS_SCHEMA = GET_ACTIVITY_HEART_RATE_SCHEMA.extend(
    {
        vol.Optional("metrics", default=list(STREAM_METRICS)): vol.All(
            cv.ensure_list, [vol.In(STREAM_METRICS)], vol.Length(min=1)
        ),
    }
)


def get_loaded_entry(hass: HomeAssistant, source: str) -> ConfigEntry:
    """The loaded config entry for a source type, or a user-facing error."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if entry.data.get(CONF_SOURCE_TYPE) == source:
            return entry
    raise ServiceValidationError(f"No loaded ha_workouts entry for source '{source}'")


def _describe_activity(activity: Activity) -> dict:
    return {
        "id": activity.source_id,
        "name": activity.name,
        "activity_type": activity.activity_type.value,
        "start": activity.start.isoformat(),
        "duration_seconds": activity.duration_seconds,
        "distance_meters": activity.distance_meters,
        "avg_heart_rate": activity.avg_heart_rate,
        "max_heart_rate": activity.max_heart_rate,
    }


def _describe_activity_details(activity: Activity) -> dict:
    """Everything saved for an activity, splits included. Never fetches anything.

    A value the source doesn't report is None. splits is None when they haven't
    been fetched, and [] when the activity has no laps.
    """
    details = asdict(activity)
    # The caller already knows the source, and source_id is returned as id.
    del details["source"], details["source_id"]
    return {
        **details,
        **_describe_activity(activity),
        # duration_seconds is moving time. Only splits record the total
        # including stops, so there's no elapsed time without them.
        "elapsed_seconds": (
            activity.splits[-1].cumulative_elapsed_seconds if activity.splits else None
        ),
    }


def select_samples[T: (HeartRateSample, StreamSample)](
    samples: list[T],
    start_seconds: int,
    end_seconds: int | None,
    min_spacing_seconds: int,
) -> list[T]:
    """Samples inside the window (inclusive), dropping any recorded less than
    min_spacing_seconds after the last one kept. Never averages or
    interpolates: everything returned is a real recorded reading.
    """
    selected: list[T] = []
    for sample in samples:
        if sample.elapsed_seconds < start_seconds:
            continue
        if end_seconds is not None and sample.elapsed_seconds > end_seconds:
            continue
        if (
            selected
            and sample.elapsed_seconds - selected[-1].elapsed_seconds < min_spacing_seconds
        ):
            continue
        selected.append(sample)
    return selected


async def _async_require_admin(hass: HomeAssistant, call: ServiceCall) -> None:
    """Reject non-admin users. Calls with no user (automations) are allowed,
    matching Home Assistant's own async_register_admin_service, which can't be
    used here because it doesn't support actions that return a response.
    """
    if call.context.user_id is None:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    if not user.is_admin:
        raise Unauthorized(context=call.context)


@callback
def async_register_activity_actions(hass: HomeAssistant) -> None:
    async def _handle_get_activities(call: ServiceCall) -> ServiceResponse:
        source = call.data["source"]
        get_loaded_entry(hass, source)
        end = call.data.get("end_date") or dt_util.now().date()
        start = call.data.get("start_date") or end - timedelta(days=DEFAULT_ACTIVITIES_DAYS)
        if start > end:
            raise ServiceValidationError("start_date must not be after end_date")
        activity_type = call.data.get("activity_type")
        activities = await async_get_activities_in_range(hass, source, start, end)
        describe = (
            _describe_activity_details if call.data["include_details"] else _describe_activity
        )
        return {
            "activities": [
                describe(activity)
                for activity in activities
                if activity_type is None or activity.activity_type == activity_type
            ]
        }

    async def _async_download[T](
        call: ServiceCall, what: str, fetch: Callable[[GarminSource, str], Awaitable[T]]
    ) -> tuple[Activity, T]:
        """Check the caller and the request, then download from Garmin."""
        await _async_require_admin(hass, call)
        activity_id = call.data["activity_id"]
        end_seconds = call.data.get("end_seconds")
        if end_seconds is not None and end_seconds < call.data["start_seconds"]:
            raise ServiceValidationError("end_seconds must not be before start_seconds")

        entry = get_loaded_entry(hass, SOURCE_GARMIN)
        # Only ever ask Garmin for activities we already know about.
        activity = (await async_load_activities(hass, SOURCE_GARMIN)).get(activity_id)
        if activity is None:
            raise ServiceValidationError(
                f"No stored Garmin activity with ID '{activity_id}'. "
                f"Use {DOMAIN}.{SERVICE_GET_ACTIVITIES} to find one."
            )

        coordinator = hass.data[DOMAIN][entry.entry_id]
        try:
            async with coordinator.request_lock:
                return activity, await fetch(coordinator.source, activity_id)
        except WorkoutSourceRateLimitedError as err:
            raise HomeAssistantError("Garmin is rate limiting requests; try again later") from err
        except WorkoutSourceAuthError as err:
            raise HomeAssistantError(f"Garmin authentication failed: {err}") from err
        except (WorkoutSourceError, TimeoutError) as err:
            raise HomeAssistantError(
                f"Could not get {what} for activity '{activity_id}': "
                f"{str(err) or 'request timed out'}"
            ) from err

    def _select[T: (HeartRateSample, StreamSample)](
        call: ServiceCall, samples: list[T]
    ) -> list[T]:
        return select_samples(
            samples,
            call.data["start_seconds"],
            call.data.get("end_seconds"),
            call.data["min_spacing_seconds"],
        )

    async def _handle_get_activity_heart_rate(call: ServiceCall) -> ServiceResponse:
        activity, samples = await _async_download(
            call, "heart rate", lambda source, id_: source.async_fetch_heart_rate(id_)
        )
        if not samples:
            raise HomeAssistantError(
                f"Activity '{activity.source_id}' has no recorded heart rate"
            )
        return {
            "activity": _describe_activity(activity),
            "samples": [
                [sample.elapsed_seconds, sample.heart_rate]
                for sample in _select(call, samples)
            ],
        }

    async def _handle_get_activity_streams(call: ServiceCall) -> ServiceResponse:
        activity, streams = await _async_download(
            call, "streams", lambda source, id_: source.async_fetch_streams(id_)
        )
        requested = [metric for metric in STREAM_METRICS if metric in call.data["metrics"]]
        recorded = [
            metric
            for metric in requested
            if any(getattr(sample, metric) is not None for sample in streams.samples)
        ]
        if not recorded:
            raise HomeAssistantError(
                f"Activity '{activity.source_id}' has no recorded {', '.join(requested)}"
            )
        # Before applying the spacing, so a moment with none of the requested
        # metrics can't crowd out a nearby one that has them.
        samples = [
            sample
            for sample in streams.samples
            if any(getattr(sample, metric) is not None for metric in recorded)
        ]
        units = {**STREAM_METRICS, "cadence": streams.cadence_unit}
        return {
            "activity": _describe_activity(activity),
            "fields": ["elapsed_seconds", *recorded],
            "units": {"elapsed_seconds": "s", **{metric: units[metric] for metric in recorded}},
            "not_recorded": [metric for metric in requested if metric not in recorded],
            "samples": [
                [sample.elapsed_seconds, *(getattr(sample, metric) for metric in recorded)]
                for sample in _select(call, samples)
            ],
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_ACTIVITIES,
        _handle_get_activities,
        schema=GET_ACTIVITIES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_ACTIVITY_HEART_RATE,
        _handle_get_activity_heart_rate,
        schema=GET_ACTIVITY_HEART_RATE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_ACTIVITY_STREAMS,
        _handle_get_activity_streams,
        schema=GET_ACTIVITY_STREAMS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
