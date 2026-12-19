"""Nightly sleep values as long-term statistics, for charts.

The sleep sensors show the last recorded night until the next one syncs, so
the statistics Home Assistant compiles from them mix two nights in a day. These
have exactly one value per night, dated by the day the night ended, and go back
to before the integration was installed.

Every value stands alone, unlike the running totals in statistics_import.py, so
writing a night twice just replaces it.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .models import SleepNight
from .sources.base import WorkoutSourceError, WorkoutSourceReauthRequiredError

if TYPE_CHECKING:
    from .sources.garmin import GarminSource

_LOGGER = logging.getLogger(__name__)

_STORAGE_VERSION = 1

#: The most Garmin returns in one request. Each poll fetches this many too.
_CHUNK = timedelta(days=31)

#: About a year without any sleep: assume there's nothing older.
_EMPTY_CHUNKS_TO_STOP = 12

_RETRY_DELAYS = (60, 300, 900)
_REQUEST_TIMEOUT_SECONDS = 60


def _minutes(seconds: float | None) -> float | None:
    return None if seconds is None else seconds / 60


_METRICS: dict[str, tuple[str | None, str | None, Callable[[SleepNight], float | None]]] = {
    "sleep_score": (None, None, lambda night: night.score),
    "sleep_duration_minutes": (
        UnitOfTime.MINUTES, "duration", lambda night: _minutes(night.sleep_seconds)
    ),
    "deep_sleep_minutes": (
        UnitOfTime.MINUTES, "duration", lambda night: _minutes(night.deep_seconds)
    ),
    "rem_sleep_minutes": (
        UnitOfTime.MINUTES, "duration", lambda night: _minutes(night.rem_seconds)
    ),
    "light_sleep_minutes": (
        UnitOfTime.MINUTES, "duration", lambda night: _minutes(night.light_seconds)
    ),
}


def sleep_statistic_ids(entry_slug: str) -> list[str]:
    return [f"{DOMAIN}:{entry_slug}_{metric}" for metric in _METRICS]


def _statistic_start(day: date) -> datetime:
    """Midday, so the night is on the right day. Statistics need a whole UTC hour."""
    midday = datetime.combine(day, time(12), tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(midday).replace(minute=0)


def async_write_sleep_statistics(
    hass: HomeAssistant, entry_slug: str, nights: list[SleepNight]
) -> None:
    """Queue one value per night for each metric that has any."""
    for metric, (unit, unit_class, value) in _METRICS.items():
        rows = [
            StatisticData(start=_statistic_start(night.day), mean=v, min=v, max=v)
            for night in nights
            if (v := value(night)) is not None
        ]
        if not rows:
            continue
        async_add_external_statistics(
            hass,
            StatisticMetaData(
                mean_type=StatisticMeanType.ARITHMETIC,
                has_sum=False,
                name=f"{entry_slug.replace('_', ' ').title()} {metric.replace('_', ' ')}",
                source=DOMAIN,
                statistic_id=f"{DOMAIN}:{entry_slug}_{metric}",
                unit_class=unit_class,
                unit_of_measurement=unit,
            ),
            rows,
        )


def _coverage_store(hass: HomeAssistant, entry_slug: str) -> Store[dict[str, str]]:
    """The first and last day of the unbroken stretch imported so far."""
    return Store(hass, _STORAGE_VERSION, f"ha_workouts_sleep_history_{entry_slug}")


async def _async_imported_back_to(
    hass: HomeAssistant, entry_slug: str, today: date
) -> date | None:
    """The oldest day imported, or None to start again.

    Each poll covers the last 31 days. If Home Assistant was off for longer than
    that there's a gap, and importing everything again is the simple way to fill it.
    """
    stored = await _coverage_store(hass, entry_slug).async_load()
    if not stored or date.fromisoformat(stored["to"]) < today - _CHUNK:
        return None
    return date.fromisoformat(stored["from"])


async def _async_set_coverage(
    hass: HomeAssistant, entry_slug: str, start: date, end: date
) -> None:
    await _coverage_store(hass, entry_slug).async_save(
        {"from": start.isoformat(), "to": end.isoformat()}
    )


async def async_wipe_sleep_history(hass: HomeAssistant, entry_slug: str) -> None:
    """Forget what was imported. The statistics themselves are cleared by the caller."""
    await _coverage_store(hass, entry_slug).async_remove()


async def async_record_recent_sleep(
    hass: HomeAssistant, entry_slug: str, nights: list[SleepNight], today: date
) -> None:
    """Save the nights a poll returned."""
    async_write_sleep_statistics(hass, entry_slug, nights)
    oldest = await _async_imported_back_to(hass, entry_slug, today)
    if oldest is not None:
        await _async_set_coverage(hass, entry_slug, oldest, today)


async def _async_fetch_with_retries(
    source: GarminSource, start: date, end: date, request_lock: asyncio.Lock
) -> list[SleepNight]:
    for delay in (*_RETRY_DELAYS, None):
        try:
            async with request_lock, asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
                return await source.async_fetch_sleep_range(start, end)
        except (WorkoutSourceError, TimeoutError) as err:
            if delay is None:
                raise
            _LOGGER.debug("Sleep import failed, retrying in %d s: %r", delay, err)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def async_backfill_sleep(
    hass: HomeAssistant,
    entry_slug: str,
    source: GarminSource,
    backfill_days: int,
    request_lock: asyncio.Lock,
) -> None:
    """Background job: import past nights, newest first.

    Saves how far it got after every request, so a restart carries on from
    there, and does nothing once it has reached the chosen depth.
    """
    today = dt_util.now().date()
    start_day = (
        date(1970, 1, 1) if backfill_days == 0 else today - timedelta(days=backfill_days)
    )
    oldest = await _async_imported_back_to(hass, entry_slug, today)
    end = today if oldest is None else oldest - timedelta(days=1)
    empty_chunks = 0
    try:
        while end >= start_day:
            start = max(end - _CHUNK + timedelta(days=1), start_day)
            nights = await _async_fetch_with_retries(source, start, end, request_lock)
            async_write_sleep_statistics(hass, entry_slug, nights)
            empty_chunks = 0 if nights else empty_chunks + 1
            if empty_chunks >= _EMPTY_CHUNKS_TO_STOP:
                start = start_day
            await _async_set_coverage(hass, entry_slug, start, today)
            end = start - timedelta(days=1)
            if end >= start_day:
                await asyncio.sleep(source.backfill_chunk_pause_seconds)
    except WorkoutSourceReauthRequiredError:
        # The poll asks for a new key, and entering one starts this job again.
        _LOGGER.debug("Sleep import for %s stopped: the key was rejected", entry_slug)
    except Exception:
        _LOGGER.exception(
            "Sleep import for %s stopped; will carry on after a restart", entry_slug
        )
