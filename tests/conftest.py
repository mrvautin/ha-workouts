"""Shared fixtures. pytest-homeassistant-custom-component provides `hass`."""
import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request):
    """Let HA load custom_components/ha_workouts in every test."""
    # The recorder's database has to be prepared before hass exists, and
    # enable_custom_integrations creates hass.
    if "recorder_mock" in request.fixturenames:
        request.getfixturevalue("recorder_db_url")
    request.getfixturevalue("enable_custom_integrations")
    yield
