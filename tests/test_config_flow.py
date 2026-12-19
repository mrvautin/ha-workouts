"""Replacing a source's key, token or password on an existing entry."""
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_workouts.config_flow import _credential_unique_id
from custom_components.ha_workouts.const import DOMAIN
from custom_components.ha_workouts.sources.base import (
    WorkoutSourceAuthError,
    WorkoutSourceError,
    WorkoutSourceReauthRequiredError,
)
from custom_components.ha_workouts.sources.garmin import _BASE_URL, _TOKEN_PATH, GarminSource

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "recorder_mock")

SOURCES = {
    "garmin": ("garmin_api_key", "garmin.GarminSource"),
    "oura": ("oura_access_token", "oura.OuraSource"),
    "coros": ("password", "coros.CorosSource"),
}


def _entry(hass, source_type, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{source_type}_old",
        data={"source_type": source_type, **data},
        options={"distance_unit": "mi"},
    )
    entry.add_to_hass(hass)
    return entry


async def _start(hass, entry, flow_source):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": flow_source, "entry_id": entry.entry_id}, data=entry.data
    )


async def _submit(hass, flow, source_type, value, error=None):
    field, path = SOURCES[source_type]
    with (
        patch(
            f"custom_components.ha_workouts.sources.{path}.async_authenticate", side_effect=error
        ),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {field: value})
    return result, reload


@pytest.mark.parametrize("flow_source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.parametrize("source_type", list(SOURCES))
async def test_replace_credential(hass, source_type, flow_source):
    field = SOURCES[source_type][0]
    entry = _entry(hass, source_type, **{field: "old", "email": "a@example.com"})
    flow = await _start(hass, entry, flow_source)
    assert flow["type"] is FlowResultType.FORM

    # Nothing is saved until the source accepts it.
    for error, message in (
        (WorkoutSourceAuthError("x"), "invalid_auth"),
        (WorkoutSourceError("x"), "cannot_connect"),
    ):
        result, reload = await _submit(hass, flow, source_type, "bad", error)
        assert result["errors"] == {"base": message}
        assert entry.data[field] == "old"
        reload.assert_not_called()

    result, reload = await _submit(hass, flow, source_type, "new")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == (
        "reauth_successful" if flow_source == SOURCE_REAUTH else "reconfigure_successful"
    )
    assert entry.data == {"source_type": source_type, field: "new", "email": "a@example.com"}
    assert entry.options == {"distance_unit": "mi"}
    assert entry.unique_id == (
        "coros_old" if source_type == "coros" else _credential_unique_id(source_type, "new")
    )
    reload.assert_called_once_with(entry.entry_id)


async def test_key_already_used_by_another_entry(hass):
    entry = _entry(hass, "garmin", garmin_api_key="old")
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=_credential_unique_id("garmin", "taken"),
        data={"source_type": "garmin", "garmin_api_key": "taken"},
    ).add_to_hass(hass)
    flow = await _start(hass, entry, SOURCE_RECONFIGURE)
    result, _ = await _submit(hass, flow, "garmin", "taken")
    assert result["reason"] == "already_configured"
    assert entry.data["garmin_api_key"] == "old"


@pytest.mark.parametrize("source_type", ["strava", "apple_health"])
async def test_nothing_to_reconfigure(hass, source_type):
    flow = await _start(hass, _entry(hass, source_type), SOURCE_RECONFIGURE)
    assert flow["reason"] == "reconfigure_not_supported"


@pytest.mark.parametrize("status", [401, 404])
async def test_garmin_rejects_a_bad_or_deleted_key(hass, aioclient_mock, status):
    aioclient_mock.post(f"{_BASE_URL}{_TOKEN_PATH}", status=status)
    with pytest.raises(WorkoutSourceReauthRequiredError):
        await GarminSource(hass, "key").async_authenticate()


async def test_garmin_outage_is_not_a_rejected_key(hass, aioclient_mock):
    aioclient_mock.post(f"{_BASE_URL}{_TOKEN_PATH}", status=503)
    with (
        patch("custom_components.ha_workouts.sources.garmin._NETWORK_ERROR_BACKOFF_SECONDS", 0),
        pytest.raises(WorkoutSourceError),
    ):
        await GarminSource(hass, "key").async_authenticate()
