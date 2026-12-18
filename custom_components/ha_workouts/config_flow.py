"""Config flow for ha_workouts. Supports Garmin Connect (email/password), Coros
(email/password, plus a region picker — see sources/coros.py), Strava (OAuth2
via Home Assistant's Application Credentials system), and Apple Health (a
generated webhook URL for an iOS Shortcut to POST workouts to).

A user can add any combination of Garmin, Coros, Strava, and Apple Health
entries — each is a separate config entry, so sensors from any source can be
added independently and coexist (their entity_ids are prefixed by source key,
see statistics_import.py).
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components import webhook
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    DateSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    BACKFILL_DAYS_OPTIONS,
    CONF_BACKFILL_DAYS,
    CONF_COROS_MCP_ACCESS_TOKEN,
    CONF_COROS_MCP_CLIENT_ID,
    CONF_COROS_MCP_EXPIRES_AT,
    CONF_COROS_MCP_REFRESH_TOKEN,
    CONF_COROS_REGION,
    CONF_DISTANCE_UNIT,
    CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE,
    CONF_GARMIN_API_KEY,
    CONF_OURA_ACCESS_TOKEN,
    CONF_SOURCE_TYPE,
    CONF_WEBHOOK_ID,
    CONF_WEEK_START_DAY,
    COROS_REGION_OPTIONS,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_COROS_REGION,
    DEFAULT_DISTANCE_UNIT,
    DEFAULT_WEEK_START_DAY,
    DISTANCE_UNIT_OPTIONS,
    DOMAIN,
    SOURCE_APPLE_HEALTH,
    SOURCE_COROS,
    SOURCE_GARMIN,
    SOURCE_OURA,
    SOURCE_STRAVA,
    STRAVA_OAUTH_SCOPES,
    WEEK_START_DAY_OPTIONS,
)
from .sources.base import WorkoutSourceAuthError, WorkoutSourceError
from .sources.coros import CorosSource
from .sources.coros_mcp import CorosMcpClient, McpTokenSet
from .sources.garmin import GarminSource
from .sources.oura import OuraSource

_LOGGER = logging.getLogger(__name__)

STEP_GARMIN_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_GARMIN_API_KEY): str,
    }
)

STEP_OURA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_OURA_ACCESS_TOKEN): str,
    }
)

_SOURCE_PICKER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SOURCE_TYPE): vol.In(
            [SOURCE_GARMIN, SOURCE_STRAVA, SOURCE_APPLE_HEALTH, SOURCE_COROS, SOURCE_OURA]
        )
    }
)


def _label_selector(options: dict[str, Any]) -> SelectSelector:
    """Build a SelectSelector showing each dict key as its own display label.

    vol.In(options) on a label -> int dict looks correct in isolation, but HA's
    frontend renders a plain vol.In(dict) selector using the dict's VALUES as
    both the submitted value and the displayed label — falling back to raw
    numbers like "0"/"1825"/"6" instead of "All available history"/"5 years"/
    "Sunday" (a real, user-reported bug). SelectOptionDict's explicit
    value/label pair is what actually renders friendly text; the label string
    itself is still what's submitted back in user_input, matching the
    label-keyed lookups (e.g. BACKFILL_DAYS_OPTIONS[user_input[...]]) already
    used throughout this module.
    """
    return SelectSelector(
        SelectSelectorConfig(
            options=[SelectOptionDict(value=label, label=label) for label in options],
            mode=SelectSelectorMode.LIST,
        )
    )


_BACKFILL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_BACKFILL_DAYS, default="1 year"): _label_selector(
            BACKFILL_DAYS_OPTIONS
        ),
        # Optional — only meaningful for "All available history"; see
        # const.py's CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE docstring. Shown
        # for every backfill depth rather than conditionally, same as every
        # other field in this schema — a fixed depth already bounds start_day
        # on its own, so setting this alongside one is harmless (it simply
        # has no effect; see async_backfill_activity_statistics's use of
        # max(start_day, earliest_override)).
        vol.Optional(CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE): DateSelector(),
    }
)

#: Reauth only ever needs a new password — email/region are properties of
#: the account itself, not something that goes stale the way a password
#: does, so re-asking for them would just be friction (and region in
#: particular can't be validated by this step at all; getting it wrong would
#: silently reintroduce the account-locked-to-a-region trap sources/coros.py's
#: module docstring describes).
_STEP_COROS_REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})

_STEP_COROS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_COROS_REGION, default="Global (default)"): _label_selector(
            COROS_REGION_OPTIONS
        ),
    }
)

#: Not a HA-provided const (there's no CONF_ equivalent for an ad hoc
#: boolean field) — deliberately a plain string local to this module.
_CONNECT_MCP_FIELD = "connect_mcp"

_STEP_COROS_MCP_SCHEMA = vol.Schema({vol.Required(_CONNECT_MCP_FIELD, default=True): bool})


class HaWorkoutsConfigFlow(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Handle a config flow for ha_workouts.

    Composed with AbstractOAuth2FlowHandler for the Strava path, but Garmin
    (plain email/password) bypasses OAuth machinery entirely via its own steps.
    """

    VERSION = 1
    DOMAIN = DOMAIN

    def __init__(self) -> None:
        super().__init__()
        self._email: str | None = None
        self._password: str | None = None
        self._garmin_api_key: str | None = None
        self._oura_access_token: str | None = None
        self._coros_region: str | None = None
        self._coros_mcp_tokens: McpTokenSet | None = None
        self._pending_oauth_data: dict[str, Any] | None = None
        self._pending_title: str | None = None
        self._apple_health_webhook_id: str | None = None
        # Set by async_step_reauth, read by async_step_reauth_confirm — the
        # existing entry's data (source type + its current, now-rejected
        # credentials), so reauth_confirm knows which source's form to show
        # and can pre-fill anything that isn't the actual bad credential
        # (e.g. Coros's email/region, which reauth doesn't need to change).
        self._reauth_entry_data: Mapping[str, Any] | None = None

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    @property
    def extra_authorize_data(self) -> dict:
        # force: Strava silently reuses a previous, possibly narrower grant for
        # this app + user if approval_prompt=auto and they've authorized before
        # (e.g. during earlier testing) — force always shows the consent screen
        # so the requested scopes are actually (re-)granted.
        return {"scope": STRAVA_OAUTH_SCOPES, "approval_prompt": "force"}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First step: choose which source to add."""
        if user_input is not None:
            if user_input[CONF_SOURCE_TYPE] == SOURCE_GARMIN:
                return await self.async_step_garmin()
            if user_input[CONF_SOURCE_TYPE] == SOURCE_APPLE_HEALTH:
                return await self.async_step_apple_health()
            if user_input[CONF_SOURCE_TYPE] == SOURCE_COROS:
                return await self.async_step_coros()
            if user_input[CONF_SOURCE_TYPE] == SOURCE_OURA:
                return await self.async_step_oura()
            return await self.async_step_pick_implementation()

        return self.async_show_form(step_id="user", data_schema=_SOURCE_PICKER_SCHEMA)

    # --- Garmin: Personal API key form --------------------------------------

    async def async_step_garmin(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            api_key = user_input[CONF_GARMIN_API_KEY]

            # Unique per key, not per account email (which this flow never
            # collects) — a short, non-reversible hash so the raw key itself
            # never ends up stored as the entry's unique_id (visible in
            # diagnostics/logs more readily than entry.data). Re-entering the
            # SAME key (e.g. re-running setup by mistake) is correctly caught
            # as already-configured; generating a genuinely new key for the
            # same account is treated as a distinct entry, same as it would
            # be for any other source's credential rotation.
            await self.async_set_unique_id(
                f"{SOURCE_GARMIN}_{hashlib.sha256(api_key.encode()).hexdigest()}"
            )
            self._abort_if_unique_id_configured()

            source = GarminSource(self.hass, api_key)
            try:
                await source.async_authenticate()
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating Garmin API key")
                errors["base"] = "unknown"
            else:
                self._garmin_api_key = api_key
                return await self.async_step_backfill()

        return self.async_show_form(
            step_id="garmin", data_schema=STEP_GARMIN_SCHEMA, errors=errors
        )

    # --- Oura: Personal Access Token form -----------------------------------

    async def async_step_oura(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            access_token = user_input[CONF_OURA_ACCESS_TOKEN]

            # Unique per token, not per account (which this flow never
            # collects directly) — same reasoning as Garmin's API key
            # above: avoids ever storing the raw token as the entry's
            # unique_id.
            await self.async_set_unique_id(
                f"{SOURCE_OURA}_{hashlib.sha256(access_token.encode()).hexdigest()}"
            )
            self._abort_if_unique_id_configured()

            source = OuraSource(self.hass, access_token)
            try:
                await source.async_authenticate()
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating Oura access token")
                errors["base"] = "unknown"
            else:
                self._oura_access_token = access_token
                return await self.async_step_backfill()

        return self.async_show_form(
            step_id="oura", data_schema=STEP_OURA_SCHEMA, errors=errors
        )

    # --- Coros: plain email/password form, plus a region picker ------------
    # (a Coros login token is only valid on its own account's regional API
    # host — see sources/coros.py's module docstring)

    async def async_step_coros(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]
            region = COROS_REGION_OPTIONS[user_input[CONF_COROS_REGION]]

            await self.async_set_unique_id(f"{SOURCE_COROS}_{email.lower()}")
            self._abort_if_unique_id_configured()

            source = CorosSource(self.hass, email, password, region)
            try:
                await source.async_authenticate()
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating Coros credentials")
                errors["base"] = "unknown"
            else:
                self._email = email
                self._password = password
                self._coros_region = region
                return await self.async_step_coros_mcp()

        return self.async_show_form(
            step_id="coros", data_schema=_STEP_COROS_SCHEMA, errors=errors
        )

    # --- Coros MCP: optional second connection for steps/sleep/recovery/---
    # --- fitness assessment/training load (see sources/coros_mcp.py) ------

    async def async_step_coros_mcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to also connect Coros MCP, using the SAME email/password
        already collected in async_step_coros — a different login mechanism
        against the same account (see sources/coros_mcp.py's module
        docstring), not a second set of credentials to ask for.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            if not user_input.get(_CONNECT_MCP_FIELD, False):
                return await self.async_step_backfill()

            assert self._email is not None
            assert self._password is not None
            session = async_get_clientsession(self.hass)
            mcp_client = CorosMcpClient(session)
            try:
                tokens = await mcp_client.async_login(self._email, self._password)
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error connecting Coros MCP")
                errors["base"] = "unknown"
            else:
                self._coros_mcp_tokens = tokens
                return await self.async_step_backfill()

        return self.async_show_form(
            step_id="coros_mcp", data_schema=_STEP_COROS_MCP_SCHEMA, errors=errors
        )

    # --- Reauth: Garmin key / Oura token / Coros password rejected --------
    # (triggered by coordinator.py raising ConfigEntryAuthFailed — see
    # sources/base.py's WorkoutSourceReauthRequiredError. Strava isn't
    # covered here: its OAuth2Session refreshes tokens transparently via
    # AbstractOAuth2FlowHandler, which has no equivalent "credential is just
    # permanently wrong" failure mode the way a static key/token/password
    # does — a revoked Strava grant surfaces as a 401 on the next API call,
    # which the user resolves by re-authorizing through Strava's own consent
    # screen, not by typing in a new credential here.)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        self._reauth_entry_data = entry_data
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._reauth_entry_data is not None
        source_type = self._reauth_entry_data[CONF_SOURCE_TYPE]

        if source_type == SOURCE_GARMIN:
            return await self._async_step_reauth_garmin(user_input)
        if source_type == SOURCE_OURA:
            return await self._async_step_reauth_oura(user_input)
        if source_type == SOURCE_COROS:
            return await self._async_step_reauth_coros(user_input)
        # Strava/Apple Health never raise ConfigEntryAuthFailed (see this
        # section's own comment above), so HA should never actually route
        # here for them — this exists only so a future source type that
        # forgets to add its own reauth branch fails loudly during
        # development rather than silently 500ing on a real user's account.
        raise ValueError(f"No reauth flow implemented for source type: {source_type}")

    async def _async_step_reauth_garmin(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            api_key = user_input[CONF_GARMIN_API_KEY]
            source = GarminSource(self.hass, api_key)
            try:
                await source.async_authenticate()
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating Garmin API key during reauth")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_GARMIN_API_KEY: api_key},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_GARMIN_SCHEMA,
            errors=errors,
            description_placeholders={"source_name": "Garmin"},
        )

    async def _async_step_reauth_oura(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            access_token = user_input[CONF_OURA_ACCESS_TOKEN]
            source = OuraSource(self.hass, access_token)
            try:
                await source.async_authenticate()
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating Oura access token during reauth")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_OURA_ACCESS_TOKEN: access_token},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_OURA_SCHEMA,
            errors=errors,
            description_placeholders={"source_name": "Oura"},
        )

    async def _async_step_reauth_coros(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._reauth_entry_data is not None

        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            # Email and region are read from the existing entry, not
            # re-asked — see _STEP_COROS_REAUTH_SCHEMA's own comment.
            source = CorosSource(
                self.hass,
                self._reauth_entry_data[CONF_EMAIL],
                password,
                self._reauth_entry_data.get(CONF_COROS_REGION, DEFAULT_COROS_REGION),
            )
            try:
                await source.async_authenticate()
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating Coros credentials during reauth")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_PASSWORD: password},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_STEP_COROS_REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={
                "source_name": f"Coros ({self._reauth_entry_data[CONF_EMAIL]})",
            },
        )

    # --- Apple Health: no auth, just generate & display a webhook URL ------

    async def async_step_apple_health(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Generate a webhook URL for the user to paste into their iOS Shortcut.

        No backfill step: Apple Health has no historical archive to pull from
        (see sources/apple_health.py) — only workouts pushed after setup ever
        appear, so there's no depth to choose.
        """
        if user_input is not None:
            return self.async_create_entry(
                title="Apple Health",
                data={
                    CONF_SOURCE_TYPE: SOURCE_APPLE_HEALTH,
                    CONF_WEBHOOK_ID: self._apple_health_webhook_id,
                },
            )

        if self._apple_health_webhook_id is None:
            self._apple_health_webhook_id = webhook.async_generate_id()

        webhook_url = webhook.async_generate_url(self.hass, self._apple_health_webhook_id)
        return self.async_show_form(
            step_id="apple_health",
            data_schema=vol.Schema({}),
            description_placeholders={
                "webhook_url": webhook_url,
                "toolbox_pro_url": "[Toolbox Pro](https://apps.apple.com/app/id1476205977)",
            },
        )

    # --- Strava: OAuth2, picks up after AbstractOAuth2FlowHandler's dance --

    async def async_step_pick_implementation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Override purely to inject description_placeholders.

        AbstractOAuth2FlowHandler's own version of this step (which this calls
        into via super()) renders the "pick_implementation" form without any
        placeholders — hassfest forbids literal URLs baked into strings.json,
        so the Strava setup link has to arrive as a placeholder instead. With
        only one Application Credentials implementation registered (the normal
        case here), the base class actually skips this form entirely and goes
        straight to async_step_auth — but hassfest validates strings.json
        statically regardless of whether the form is ever shown at runtime, so
        the placeholder still has to be supplied here.
        """
        result = await super().async_step_pick_implementation(user_input)
        if (
            result.get("type") == FlowResultType.FORM
            and result.get("step_id") == "pick_implementation"
        ):
            result["description_placeholders"] = {
                "strava_api_url": "[strava.com/settings/api](https://www.strava.com/settings/api)",
            }
        return result

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Called by AbstractOAuth2FlowHandler once the OAuth2 token exchange succeeds.

        Fetches the athlete profile directly (not via OAuth2Session, since no
        config entry exists yet for it to read/refresh the token against) purely
        to build a readable title and a stable unique_id.
        """
        _LOGGER.debug("Strava token exchange granted scope: %s", data["token"].get("scope"))

        try:
            http = async_get_clientsession(self.hass)
            resp = await http.get(
                "https://www.strava.com/api/v3/athlete",
                headers={"Authorization": f"Bearer {data['token']['access_token']}"},
            )
            async with resp:
                if resp.status == 403:
                    body = await resp.text()
                    _LOGGER.error(
                        "Strava returned 403 for /athlete right after token exchange. "
                        "Granted scope was %r. Response body: %s",
                        data["token"].get("scope"),
                        body,
                    )
                    # Since Strava's June 2026 developer program change, this is
                    # almost always an unsubscribed app owner account (status
                    # "Inactive"), not a scope problem — see oauth_scope_missing
                    # string for the full explanation shown to the user.
                    if '"Inactive"' in body:
                        _LOGGER.error(
                            "Strava app is Inactive — the account that owns this "
                            "API application needs an active Strava subscription"
                        )
                    return self.async_abort(reason="oauth_scope_missing")
                resp.raise_for_status()
                profile = await resp.json()
        except Exception:
            _LOGGER.exception("Failed to fetch Strava athlete profile after auth")
            return self.async_abort(reason="oauth_failed")

        athlete_id = profile.get("id")
        name = " ".join(filter(None, [profile.get("firstname"), profile.get("lastname")]))

        await self.async_set_unique_id(f"{SOURCE_STRAVA}_{athlete_id}")
        self._abort_if_unique_id_configured()

        self._pending_oauth_data = {**data, CONF_SOURCE_TYPE: SOURCE_STRAVA}
        self._pending_title = f"Strava ({name or athlete_id})"
        return await self.async_step_backfill()

    # --- Shared: history depth, then create the entry -----------------------

    async def async_step_backfill(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            backfill_days = BACKFILL_DAYS_OPTIONS[user_input[CONF_BACKFILL_DAYS]]
            options: dict[str, Any] = {CONF_BACKFILL_DAYS: backfill_days}
            if earliest_override := user_input.get(CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE):
                options[CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE] = earliest_override
            if self._pending_oauth_data is not None:
                return self.async_create_entry(
                    title=self._pending_title,
                    data=self._pending_oauth_data,
                    options=options,
                )
            if self._coros_region is not None:
                data: dict[str, Any] = {
                    CONF_SOURCE_TYPE: SOURCE_COROS,
                    CONF_EMAIL: self._email,
                    CONF_PASSWORD: self._password,
                    CONF_COROS_REGION: self._coros_region,
                }
                if self._coros_mcp_tokens is not None:
                    data[CONF_COROS_MCP_CLIENT_ID] = self._coros_mcp_tokens.client_id
                    data[CONF_COROS_MCP_ACCESS_TOKEN] = self._coros_mcp_tokens.access_token
                    data[CONF_COROS_MCP_REFRESH_TOKEN] = self._coros_mcp_tokens.refresh_token
                    data[CONF_COROS_MCP_EXPIRES_AT] = self._coros_mcp_tokens.expires_at_epoch
                return self.async_create_entry(
                    # See the Garmin branch below for why this is deliberately
                    # just "Coros", not "Coros (email)".
                    title="Coros",
                    data=data,
                    options=options,
                )
            if self._oura_access_token is not None:
                return self.async_create_entry(
                    # Same reasoning as the Garmin/Coros titles above.
                    title="Oura",
                    data={
                        CONF_SOURCE_TYPE: SOURCE_OURA,
                        CONF_OURA_ACCESS_TOKEN: self._oura_access_token,
                    },
                    options=options,
                )
            return self.async_create_entry(
                # Deliberately just "Garmin", not "Garmin (account)": this
                # title becomes every entity's device name, and HA slugifies
                # that into entity_ids. If a second Garmin account is ever
                # added, HA auto-suffixes the colliding device name (e.g.
                # "Garmin 2") rather than erroring.
                title="Garmin",
                data={
                    CONF_SOURCE_TYPE: SOURCE_GARMIN,
                    CONF_GARMIN_API_KEY: self._garmin_api_key,
                },
                options=options,
            )

        return self.async_show_form(step_id="backfill", data_schema=_BACKFILL_SCHEMA)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HaWorkoutsOptionsFlow()


def _current_week_start_label(options: dict[str, Any]) -> str:
    current = options.get(CONF_WEEK_START_DAY, DEFAULT_WEEK_START_DAY)
    return next(
        (label for label, day in WEEK_START_DAY_OPTIONS.items() if day == current),
        "Monday",
    )


def _current_distance_unit_label(options: dict[str, Any]) -> str:
    current = options.get(CONF_DISTANCE_UNIT, DEFAULT_DISTANCE_UNIT)
    return next(label for label, unit in DISTANCE_UNIT_OPTIONS.items() if unit == current)


def _source_specific_backfill_note(source_type: str | None) -> str:
    """The "{source_specific_note}" slot in the options flow's "init" step
    description (strings.json) — this dialog is shared by every source that
    has a backfill depth (Garmin/Coros/Strava), but the splits-backfill
    explanation only applies to Garmin, so it must not appear for the
    others (a real, user-reported bug: this text used to be a single fixed
    string mentioning Garmin regardless of which source's Configure dialog
    was actually open). Empty string renders as nothing, not a stray blank
    paragraph, since the surrounding "\n\n" already supplies the spacing.
    """
    if source_type == SOURCE_GARMIN:
        return (
            "For Garmin, this depth also controls how far back per-km pace/split "
            "data is backfilled. Garmin has no bulk endpoint for splits, so it "
            "fetches them one activity at a time in the background — a large "
            "depth can take a while to fully catch up, but new activities "
            "always get splits right away regardless.\n\n"
        )
    return ""


class HaWorkoutsOptionsFlow(OptionsFlow):
    """Configure options after setup.

    For Garmin/Coros/Strava: lets the user change how far back history is
    imported. Increasing the depth triggers the coordinator to fetch and
    import only the newly-uncovered older gap the next time it refreshes; it
    does not re-import days already covered by existing statistics. For
    Garmin, the same depth also drives the pace/splits backfill (see
    activity_log.async_backfill_activity_splits) — deliberately one setting
    for "how much history", not a separate control to configure twice. Coros
    has no equivalent splits backfill yet (see sources/coros.py).

    Every source also gets a "week starts on" option, driving the
    week-to-date sensors (see period_sensors.py) — HA has no system-wide first-
    day-of-week setting an integration can read, only a per-card option in
    Statistics Graph/Statistic card YAML, so this needs to be our own setting.

    Every source also gets a distance unit option (see units.py).

    For Apple Health: also re-displays the webhook URL (there's no backfill
    depth to configure — see sources/apple_health.py). This is the only way to
    see the URL again after initial setup, e.g. to set up the Shortcut on a
    second phone or after forgetting it — the config flow only shows it once,
    during setup.
    """

    def __init__(self) -> None:
        super().__init__()
        # Held between async_step_init and async_step_connect_coros_mcp
        # (Coros-only, MCP-connect sub-step) so the backfill/week-start/
        # unit choice already made isn't lost while that extra step runs.
        self._pending_backfill_days: int | None = None
        self._pending_week_start_day: int | None = None
        self._pending_distance_unit: str | None = None
        self._pending_earliest_override: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self.config_entry.data.get(CONF_SOURCE_TYPE) == SOURCE_APPLE_HEALTH:
            return await self.async_step_apple_health_webhook()

        if user_input is not None:
            backfill_days = BACKFILL_DAYS_OPTIONS[user_input[CONF_BACKFILL_DAYS]]
            week_start_day = WEEK_START_DAY_OPTIONS[user_input[CONF_WEEK_START_DAY]]
            distance_unit = DISTANCE_UNIT_OPTIONS[user_input[CONF_DISTANCE_UNIT]]
            earliest_override = user_input.get(CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE)
            if user_input.get(_CONNECT_MCP_FIELD):
                self._pending_backfill_days = backfill_days
                self._pending_week_start_day = week_start_day
                self._pending_distance_unit = distance_unit
                self._pending_earliest_override = earliest_override
                return await self.async_step_connect_coros_mcp()
            options: dict[str, Any] = {
                CONF_BACKFILL_DAYS: backfill_days,
                CONF_WEEK_START_DAY: week_start_day,
                CONF_DISTANCE_UNIT: distance_unit,
            }
            if earliest_override:
                options[CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE] = earliest_override
            return self.async_create_entry(data=options)

        current_days = self.config_entry.options.get(
            CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS
        )
        current_backfill_label = next(
            (label for label, days in BACKFILL_DAYS_OPTIONS.items() if days == current_days),
            "1 year",
        )
        schema_fields = {
            vol.Required(
                CONF_BACKFILL_DAYS, default=current_backfill_label
            ): _label_selector(BACKFILL_DAYS_OPTIONS),
            vol.Required(
                CONF_WEEK_START_DAY,
                default=_current_week_start_label(self.config_entry.options),
            ): _label_selector(WEEK_START_DAY_OPTIONS),
            vol.Required(
                CONF_DISTANCE_UNIT,
                default=_current_distance_unit_label(self.config_entry.options),
            ): _label_selector(DISTANCE_UNIT_OPTIONS),
        }
        # Same optional override field as initial setup (_BACKFILL_SCHEMA) —
        # also lets someone fix a bad cached earliest-day value from before
        # this bug was corrected (see const.py's
        # CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE docstring) without having to
        # remove and re-add the integration. Pre-filled with the currently
        # stored override, if any, so reopening this dialog doesn't silently
        # clear it.
        current_override = self.config_entry.options.get(
            CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE
        )
        schema_fields[
            vol.Optional(CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE, default=current_override)
            if current_override
            else vol.Optional(CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE)
        ] = DateSelector()
        # Offer to connect Coros MCP here too — not just at initial setup
        # (async_step_coros_mcp) — for a Coros entry that skipped it then,
        # or was created before this option existed at all. Not shown once
        # already connected: nothing more to offer, and reconnecting isn't
        # a meaningful action (see async_step_connect_coros_mcp).
        if (
            self.config_entry.data.get(CONF_SOURCE_TYPE) == SOURCE_COROS
            and self.config_entry.data.get(CONF_COROS_MCP_ACCESS_TOKEN) is None
        ):
            schema_fields[vol.Optional(_CONNECT_MCP_FIELD, default=False)] = bool
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema_fields),
            description_placeholders={
                "source_specific_note": _source_specific_backfill_note(
                    self.config_entry.data.get(CONF_SOURCE_TYPE)
                )
            },
        )

    async def async_step_connect_coros_mcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect Coros MCP to an EXISTING entry from Reconfigure — the
        options-flow counterpart to async_step_coros_mcp (initial setup),
        reusing the email/password already stored on the entry rather than
        asking again.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            mcp_client = CorosMcpClient(session)
            try:
                tokens = await mcp_client.async_login(
                    self.config_entry.data[CONF_EMAIL], self.config_entry.data[CONF_PASSWORD]
                )
            except WorkoutSourceAuthError:
                errors["base"] = "invalid_auth"
            except WorkoutSourceError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error connecting Coros MCP")
                errors["base"] = "unknown"
            else:
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data={
                        **self.config_entry.data,
                        CONF_COROS_MCP_CLIENT_ID: tokens.client_id,
                        CONF_COROS_MCP_ACCESS_TOKEN: tokens.access_token,
                        CONF_COROS_MCP_REFRESH_TOKEN: tokens.refresh_token,
                        CONF_COROS_MCP_EXPIRES_AT: tokens.expires_at_epoch,
                    },
                )
                options: dict[str, Any] = {
                    CONF_BACKFILL_DAYS: self._pending_backfill_days,
                    CONF_WEEK_START_DAY: self._pending_week_start_day,
                    CONF_DISTANCE_UNIT: self._pending_distance_unit,
                }
                if self._pending_earliest_override:
                    options[CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE] = (
                        self._pending_earliest_override
                    )
                return self.async_create_entry(data=options)

        return self.async_show_form(step_id="connect_coros_mcp", errors=errors)

    async def async_step_apple_health_webhook(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            week_start_day = WEEK_START_DAY_OPTIONS[user_input[CONF_WEEK_START_DAY]]
            distance_unit = DISTANCE_UNIT_OPTIONS[user_input[CONF_DISTANCE_UNIT]]
            return self.async_create_entry(
                data={
                    CONF_WEEK_START_DAY: week_start_day,
                    CONF_DISTANCE_UNIT: distance_unit,
                }
            )

        webhook_id = self.config_entry.data[CONF_WEBHOOK_ID]
        webhook_url = webhook.async_generate_url(self.hass, webhook_id)
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_WEEK_START_DAY,
                    default=_current_week_start_label(self.config_entry.options),
                ): _label_selector(WEEK_START_DAY_OPTIONS),
                vol.Required(
                    CONF_DISTANCE_UNIT,
                    default=_current_distance_unit_label(self.config_entry.options),
                ): _label_selector(DISTANCE_UNIT_OPTIONS),
            }
        )
        return self.async_show_form(
            step_id="apple_health_webhook",
            data_schema=schema,
            description_placeholders={"webhook_url": webhook_url},
        )
