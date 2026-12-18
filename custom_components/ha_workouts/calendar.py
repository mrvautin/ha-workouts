"""Calendar entities: one per activity type (running, cycling, ...), each
showing that type's logged activities with pace/split detail.

One calendar per type, rather than one calendar for everything, so a
dashboard can show just the type(s) someone actually cares about — e.g. only
running — instead of every activity type mixed into a single calendar with no
way to filter it down.

Backed by activity_log.py's persisted, per-entry activity log rather than the
coordinator's live data (which only ever holds the most recent poll) — a
calendar has to answer "what happened between date A and date B", which needs
real queryable history.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .activity_log import async_get_activities_in_range
from .const import DOMAIN
from .coordinator import WorkoutDataUpdateCoordinator
from .models import Activity, ActivitySplit, ActivityType
from .units import (
    METERS_PER_KM,
    METERS_PER_MILE,
    format_distance,
    format_elevation,
    format_pace,
    get_distance_unit,
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: WorkoutDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            ActivityTypeCalendar(coordinator, entry, activity_type)
            for activity_type in ActivityType
        ]
    )
    # Same stale-entity cleanup as sensor.py's _async_remove_stale_entities
    # — here unconditionally one-per-ActivityType today, so this is a no-op
    # unless/until ActivityType itself ever shrinks, but kept consistent
    # with sensor.py rather than silently relying on that never happening.
    current_unique_ids = {
        f"{entry.entry_id}_{activity_type.value}_calendar" for activity_type in ActivityType
    }
    registry = er.async_get(hass)
    for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            registry_entry.platform == DOMAIN
            and registry_entry.domain == "calendar"
            and registry_entry.unique_id not in current_unique_ids
        ):
            registry.async_remove(registry_entry.entity_id)


def _format_duration(total_seconds: float) -> str:
    total_seconds = round(total_seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _build_description(activity: Activity, unit: str) -> str:
    lines: list[str] = []
    if activity.distance_meters:
        lines.append(f"Distance: {format_distance(activity.distance_meters, unit)}")
    lines.append(f"Duration: {_format_duration(activity.duration_seconds)}")
    # Moving vs elapsed only differ when at least one split actually
    # recorded stopped time (e.g. waiting at a light) — splits are the only
    # place this integration has elapsed time at all; Activity itself only
    # ever carries moving/timer duration (see models.py), so there's
    # nothing to show here when there's no split detail to derive it from.
    if activity.splits:
        total_elapsed = activity.splits[-1].cumulative_elapsed_seconds
        total_stopped = total_elapsed - activity.duration_seconds
        if total_stopped > 1:
            lines.append(
                f"Moving time: {_format_duration(activity.duration_seconds)} "
                f"(+{_format_duration(total_stopped)} stopped, "
                f"{_format_duration(total_elapsed)} elapsed)"
            )
    if activity.distance_meters and activity.duration_seconds:
        avg_pace = format_pace(activity.duration_seconds / (activity.distance_meters / 1000), unit)
        if avg_pace:
            lines.append(f"Average pace: {avg_pace}")
    if activity.calories:
        lines.append(f"Calories: {activity.calories:.0f}")
    if activity.avg_heart_rate:
        hr_part = f"Average heart rate: {activity.avg_heart_rate:.0f} bpm"
        if activity.max_heart_rate:
            hr_part += f" (max {activity.max_heart_rate:.0f})"
        lines.append(hr_part)
    lines.extend(
        _format_hr_zone_lines(activity.hr_time_in_zone_seconds, activity.duration_seconds)
    )
    if activity.elevation_gain_meters:
        lines.append(f"Elevation gain: {format_elevation(activity.elevation_gain_meters, unit)}")

    if activity.splits:
        lines.append("")
        lines.append("Splits:")
        lap_name = _lap_name(activity.splits)
        for split in activity.splits:
            lines.append(_format_split_line(split, lap_name, unit))
    elif activity.splits is None:
        lines.append("")
        lines.append(
            "(Pace/split detail not fetched for this activity yet — see the "
            "\"Pace/splits import status\" sensor, or Configure to backfill it.)"
        )

    return "\n".join(lines)


def _format_hr_zone_lines(zone_seconds: list[float] | None, duration_seconds: float) -> list[str]:
    zoned = sum(zone_seconds or [])
    if zoned <= 0:
        return []
    # Percentages are of the whole workout, not of the zoned time: Garmin
    # doesn't count time below zone 1, so the zones can cover well under the
    # full duration (a real 31-min run had only 18 min zoned) and their share
    # of each other would overstate every zone. max() keeps any rounding
    # where the zones slightly exceed the duration from going past 100%.
    total = max(duration_seconds, zoned)
    lines = ["Time in HR zones:"]
    for zone, seconds in enumerate(zone_seconds, start=1):
        lines.append(f"  Zone {zone}: {_format_duration(seconds)} ({seconds / total:.0%})")
    # Not "below zone 1": time with no HR reading at all (e.g. a dropout on
    # an indoor run) is also in no zone, and the data can't tell them apart.
    unzoned = total - zoned
    if unzoned >= 60:
        lines.append(
            f"  No zone (below zone 1 or no HR): {_format_duration(unzoned)} "
            f"({unzoned / total:.0%})"
        )
    return lines


def _lap_name(splits: list[ActivitySplit]) -> str:
    """What to call each split: "km", "mile", or just "lap".

    The watch decides where laps fall (auto-lap every km or mile, or the lap
    button), whatever unit we display in. The last split is ignored when there
    are others, since it's usually a partial one.
    """
    full_laps = splits[:-1] or splits
    for name, lap_meters in (("km", METERS_PER_KM), ("mile", METERS_PER_MILE)):
        if all(abs(s.distance_meters - lap_meters) <= lap_meters * 0.05 for s in full_laps):
            return name
    return "lap"


def _format_split_line(split: ActivitySplit, lap_name: str, unit: str) -> str:
    pace = format_pace(split.avg_pace_seconds_per_km, unit)
    pace_part = f", {pace}" if pace else ""
    # Partial final split (e.g. a 14.23 km run's last entry is 0.23 km, not
    # a full km) — flagged so it doesn't read as a genuinely slow/fast km.
    # A plain "lap" can be any length, so it always shows its distance.
    full_meters = {"km": METERS_PER_KM, "mile": METERS_PER_MILE}.get(lap_name)
    show_distance = full_meters is None or split.distance_meters < full_meters * 0.95
    label = f"{lap_name} {split.index}" + (
        f" ({format_distance(split.distance_meters, unit)})" if show_distance else ""
    )

    detail_parts: list[str] = []
    if split.avg_heart_rate:
        detail_parts.append(f"{split.avg_heart_rate:.0f} bpm")
    if split.elevation_gain_meters:
        detail_parts.append(f"+{format_elevation(split.elevation_gain_meters, unit)}")
    if split.avg_power_watts:
        detail_parts.append(f"{split.avg_power_watts:.0f} W")
    if split.avg_cadence:
        detail_parts.append(f"{split.avg_cadence:.0f} spm")
    if split.avg_ground_contact_time_ms:
        detail_parts.append(f"{split.avg_ground_contact_time_ms:.0f} ms GCT")
    detail = f" · {' · '.join(detail_parts)}" if detail_parts else ""

    stopped = f" (+{_format_duration(split.stopped_seconds)} stopped)" if split.stopped_seconds > 1 else ""

    return (
        f"  {label}: {_format_duration(split.elapsed_seconds)}{pace_part}{detail}{stopped} "
        f"(at {_format_duration(split.cumulative_elapsed_seconds)})"
    )


class ActivityTypeCalendar(CalendarEntity):
    """One calendar of logged activities for a single activity type (running,
    cycling, ...) within this config entry.

    Split out per type (rather than one calendar mixing every type together)
    so a dashboard can show just the type(s) someone actually wants — e.g. add
    only the Running calendar, leave Cycling off it entirely.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "activity_type_calendar"

    def __init__(
        self,
        coordinator: WorkoutDataUpdateCoordinator,
        entry: ConfigEntry,
        activity_type: ActivityType,
    ) -> None:
        self._hass = coordinator.hass
        self._entry = entry
        self._entry_slug = coordinator.source.key
        self._activity_type = activity_type
        self._attr_unique_id = f"{entry.entry_id}_{activity_type.value}_calendar"
        self._attr_translation_placeholders = {"activity_type": activity_type.value}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer=coordinator.source.key.capitalize(),
        )

    @property
    def event(self) -> CalendarEvent | None:
        # Activities are always in the past — there is no "next upcoming
        # event" for a workout log, so this is always None. HA's calendar
        # dashboard/API still work fine via async_get_events below; this
        # property is only used for the "next event" style summary card.
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        activities = await async_get_activities_in_range(
            hass, self._entry_slug, start_date.date(), end_date.date()
        )
        return [
            self._to_event(activity)
            for activity in activities
            if activity.activity_type == self._activity_type
        ]

    def _to_event(self, activity: Activity) -> CalendarEvent:
        unit = get_distance_unit(self._hass, self._entry)
        # as_local on a naive datetime just attaches the local tzinfo without
        # converting — correct here since Activity.start is already the
        # source's own local wall-clock time (see e.g.
        # sources/garmin.py's _parse_garmin_datetime), not UTC.
        start = dt_util.as_local(activity.start)
        end = start + timedelta(seconds=activity.duration_seconds)
        return CalendarEvent(
            start=start,
            end=end,
            summary=_build_summary(activity, unit),
            description=_build_description(activity, unit),
            uid=activity.source_id,
        )


def _build_summary(activity: Activity, unit: str) -> str:
    # HA's CalendarEvent has no attributes bag (only summary/description/
    # location, all plain text — see homeassistant.components.calendar), so
    # key stats are packed into the summary itself rather than left buried in
    # description, which needs opening the event to read. The activity type
    # is implied by which calendar this is, so it's left out here.
    parts = [activity.name] if activity.name else []
    if activity.distance_meters:
        parts.append(format_distance(activity.distance_meters, unit))
    if activity.distance_meters and activity.duration_seconds:
        avg_pace = format_pace(activity.duration_seconds / (activity.distance_meters / 1000), unit)
        if avg_pace:
            parts.append(avg_pace)
    if not parts:
        parts.append("Workout")
    return " — ".join(parts)
