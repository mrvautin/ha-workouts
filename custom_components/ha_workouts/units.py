"""Distance unit (km or miles) used for display.

Activities are stored in metres and seconds per km, and converted when shown.
The exception is the distance statistics, which charts read directly: those
are stored in the chosen unit (see statistics_import.async_sync_statistics_unit).
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfLength
from homeassistant.core import HomeAssistant

from .const import (
    CONF_DISTANCE_UNIT,
    CONF_SOURCE_TYPE,
    DEFAULT_DISTANCE_UNIT,
    DISTANCE_UNIT_AUTO,
    DOMAIN,
)

METERS_PER_KM = 1000.0
METERS_PER_MILE = 1609.344
METERS_PER_FOOT = 0.3048


def get_distance_unit(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the unit this entry shows distances in: "km" or "mi"."""
    unit = entry.options.get(CONF_DISTANCE_UNIT, DEFAULT_DISTANCE_UNIT)
    if unit == DISTANCE_UNIT_AUTO:
        unit = hass.config.units.length_unit
    return UnitOfLength.MILES if unit == UnitOfLength.MILES else UnitOfLength.KILOMETERS


def get_source_distance_unit(hass: HomeAssistant, source_type: str) -> str:
    """Return the unit for data shared by every entry of a source type.

    Two accounts of one source share the same statistics, so the first entry
    decides; otherwise they could keep converting them back and forth.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(CONF_SOURCE_TYPE) == source_type:
            return get_distance_unit(hass, entry)
    return UnitOfLength.KILOMETERS


def meters_per_unit(unit: str) -> float:
    return METERS_PER_MILE if unit == UnitOfLength.MILES else METERS_PER_KM


def format_distance(meters: float, unit: str) -> str:
    """Format a distance, e.g. "5.00 km" or "3.11 mi"."""
    return f"{meters / meters_per_unit(unit):.2f} {unit}"


def format_elevation(meters: float, unit: str) -> str:
    """Format a climb: metres alongside km, feet alongside miles."""
    if unit == UnitOfLength.MILES:
        return f"{meters / METERS_PER_FOOT:.0f} ft"
    return f"{meters:.0f} m"


def format_pace(seconds_per_km: float | None, unit: str) -> str | None:
    """Format a pace the way runners read it, e.g. "4:45/km" or "7:39/mi"."""
    if not seconds_per_km:
        return None
    seconds_per_unit = seconds_per_km * meters_per_unit(unit) / METERS_PER_KM
    minutes, seconds = divmod(round(seconds_per_unit), 60)
    return f"{minutes}:{seconds:02d}/{unit}"
