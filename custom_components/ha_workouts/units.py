"""Distance unit (km or miles) used for display.

Everything is stored in metres and seconds per km. Only what's shown to the
user is converted, so changing the option never touches saved history.
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfLength
from homeassistant.core import HomeAssistant

from .const import CONF_DISTANCE_UNIT, DEFAULT_DISTANCE_UNIT, DISTANCE_UNIT_AUTO

METERS_PER_KM = 1000.0
METERS_PER_MILE = 1609.344


def get_distance_unit(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the unit this entry shows distances in: "km" or "mi"."""
    unit = entry.options.get(CONF_DISTANCE_UNIT, DEFAULT_DISTANCE_UNIT)
    if unit == DISTANCE_UNIT_AUTO:
        unit = hass.config.units.length_unit
    return UnitOfLength.MILES if unit == UnitOfLength.MILES else UnitOfLength.KILOMETERS


def meters_per_unit(unit: str) -> float:
    return METERS_PER_MILE if unit == UnitOfLength.MILES else METERS_PER_KM


def format_distance(meters: float, unit: str) -> str:
    """Format a distance, e.g. "5.00 km" or "3.11 mi"."""
    return f"{meters / meters_per_unit(unit):.2f} {unit}"


def format_pace(seconds_per_km: float | None, unit: str) -> str | None:
    """Format a pace the way runners read it, e.g. "4:45/km" or "7:39/mi"."""
    if not seconds_per_km:
        return None
    seconds_per_unit = seconds_per_km * meters_per_unit(unit) / METERS_PER_KM
    minutes, seconds = divmod(round(seconds_per_unit), 60)
    return f"{minutes}:{seconds:02d}/{unit}"
