"""Apple Health webhook payload parsing."""
from datetime import datetime

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ha_workouts.models import ActivityType
from custom_components.ha_workouts.sources.apple_health import (
    AppleHealthSource,
    _parse_apple_datetime,
    _parse_calories_kcal,
    _parse_distance_meters,
    _parse_localized_number,
)


@pytest.fixture
def rome_time_zone():
    """HA configured for Italy, as in issue #19."""
    original = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/Rome"))
    yield
    dt_util.set_default_time_zone(original)


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-09T07:44:10+01:00",  # Shortcuts' Format Date → ISO 8601
        "2026-12-09T06:44:10Z",
        "2026-12-09T06:44:10.000Z",
        "2026-12-09 07:44:10 +0100",
    ],
)
def test_iso_dates_become_local_wall_clock(rome_time_zone, value):
    assert _parse_apple_datetime(value) == datetime(2026, 12, 9, 7, 44, 10)


def test_iso_date_without_offset_is_kept_as_is():
    assert _parse_apple_datetime("2026-12-09T07:44:10") == datetime(2026, 12, 9, 7, 44, 10)


@pytest.mark.parametrize(
    "value",
    [
        "16 Aug 2026 at 9:34 am",
        "16 Aug 2026 at 9:34 am",  # narrow no-break space before am/pm
        "16 August 2026 at 9:34 am",
    ],
)
def test_english_shortcuts_default_format_still_works(value):
    assert _parse_apple_datetime(value) == datetime(2026, 8, 16, 9, 34)


@pytest.mark.parametrize("value", ["9 dic 2026, 07:44", "04/12/26, 17:10", "", None])
def test_unparseable_dates(value):
    assert _parse_apple_datetime(value) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("11.4", 11.4),
        ("11,4", 11.4),  # Italian decimal comma
        ("1,234", 1234.0),  # English thousands separator
        ("1,234.5", 1234.5),
        ("1.234,5", 1234.5),  # Italian thousands + decimal
        ("1,234,567", 1234567.0),
        ("724", 724.0),
    ],
)
def test_localized_numbers(text, expected):
    assert _parse_localized_number(text) == pytest.approx(expected)


def test_distance_and_calories_with_decimal_comma():
    assert _parse_distance_meters("11,4 km") == pytest.approx(11400.0)
    assert _parse_distance_meters("3,2 mi") == pytest.approx(3.2 * 1609.344)
    assert _parse_calories_kcal("724 kcal") == pytest.approx(724.0)


def test_ingest_italian_payload(rome_time_zone):
    source = AppleHealthSource()
    accepted = source.ingest_webhook_payload(
        {
            "id": "283029CC-46AA-4890-A5ED-D61251D92218",
            "type": "Running",
            "startDate": "2026-12-09T07:44:10+01:00",
            "endDate": "2026-12-09T08:42:22+01:00",
            "duration": "58,2",
            "distance": "11,4 km",
            "calories": "724 kcal",
        }
    )
    assert accepted
    [activity] = source._pending
    assert activity.activity_type == ActivityType.RUNNING
    assert activity.start == datetime(2026, 12, 9, 7, 44, 10)
    assert activity.duration_seconds == pytest.approx(58.2 * 60)
    assert activity.distance_meters == pytest.approx(11400.0)
    assert activity.calories == pytest.approx(724.0)


def test_ingest_rejects_unparseable_start():
    source = AppleHealthSource()
    assert not source.ingest_webhook_payload({"id": "1", "startDate": "9 dic 2026, 07:44"})
    assert source._pending == []


def test_ingest_ignores_duplicate_ids():
    source = AppleHealthSource()
    payload = {"id": "1", "startDate": "2026-12-09T07:44:10", "duration": "30"}
    assert source.ingest_webhook_payload(payload)
    assert not source.ingest_webhook_payload(payload)
