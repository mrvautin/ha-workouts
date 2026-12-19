"""Constants for the ha_workouts integration."""
from datetime import timedelta

DOMAIN = "ha_workouts"

CONF_SOURCE_TYPE = "source_type"
CONF_BACKFILL_DAYS = "backfill_days"

#: Optional manual override for "All available history" (CONF_BACKFILL_DAYS
#: stored as 0) — a user-supplied date to walk statistics/personal-bests
#: backfill back to directly, bypassing the consecutive-empty-chunks
#: auto-detection entirely (see statistics_import.py's
#: _CONSECUTIVE_EMPTY_CHUNKS_TO_STOP / _CONSECUTIVE_EMPTY_CHUNKS_BEFORE_ANY_ACTIVITY
#: docstrings). Exists for two reasons: (1) a user who already knows exactly
#: how far back their real history goes can skip the auto-detection walk
#: entirely and jump straight there, and (2) it doubles as a manual fix for
#: anyone who hit the pre-fix bug (GitHub issue #1) and has a bad cached
#: earliest-day value from before the auto-detection logic was corrected —
#: setting this explicitly overrides that cached value on the next backfill
#: run. Stored as an ISO date string ("YYYY-MM-DD"), matching what HA's
#: DateSelector submits; None/absent means "no override, use auto-detection".
CONF_EARLIEST_ACTIVITY_DATE_OVERRIDE = "earliest_activity_date_override"

#: Garmin's official "Personal API" key (see sources/garmin.py's module
#: docstring) — a single long-lived credential the user generates themselves
#: at connect.garmin.com/app/settings/personalApiToken, replacing the
#: email/password login the old unofficial garminconnect library used. No
#: refresh token exists for this program; the key itself simply expires
#: (user-chosen, up to 1 year) and must be regenerated and re-entered via
#: Reconfigure when that happens.
CONF_GARMIN_API_KEY = "garmin_api_key"

#: Oura Personal Access Token (see sources/oura.py's module docstring) — a
#: single long-lived bearer token the user generates themselves at
#: cloud.ouraring.com/personal-access-tokens. Same shape as
#: CONF_GARMIN_API_KEY above: no OAuth client/secret, no refresh token, the
#: token simply works until revoked.
CONF_OURA_ACCESS_TOKEN = "oura_access_token"

SOURCE_GARMIN = "garmin"
SOURCE_STRAVA = "strava"
SOURCE_APPLE_HEALTH = "apple_health"
SOURCE_COROS = "coros"
SOURCE_OURA = "oura"
SOURCE_TYPES = [SOURCE_GARMIN, SOURCE_STRAVA, SOURCE_APPLE_HEALTH, SOURCE_COROS, SOURCE_OURA]

#: Coros account region — determines which regional API host a login token is
#: valid on (a token from one region is rejected by the others). See
#: sources/coros.py's module docstring for why this can't be auto-detected.
#:
#: "us" is Coros's global default host (teamapi.coros.com) — confirmed by
#: direct testing that an Australian account's token is only accepted there,
#: NOT on the "Asia" (teamcnapi) host as its geography might suggest. "eu"
#: and "cn" are the two real regional exceptions (European and Mainland
#: China accounts respectively); every other account, regardless of actual
#: location, uses the "us"/default host. Labeled accordingly below so the
#: picker doesn't mislead users the way "Europe/Americas/Asia" originally did
#: (a real, user-hit bug — an Australian account failed against both
#: "Europe" and "Asia" before this was traced to needing "Global").
CONF_COROS_REGION = "coros_region"
COROS_REGION_OPTIONS: dict[str, str] = {
    "Global (default)": "us",
    "Europe": "eu",
    "China": "cn",
}
DEFAULT_COROS_REGION = "us"

CONF_WEBHOOK_ID = "webhook_id"

#: Coros MCP (see sources/coros_mcp.py) is an OPTIONAL second connection on
#: top of the Coros entry's existing Training Hub login above — entirely
#: separate credentials/session, only ever present in a config entry's data
#: if the user chose to connect it during setup or via Reconfigure. Absence
#: of CONF_COROS_MCP_ACCESS_TOKEN means "not connected", not an error.
CONF_COROS_MCP_CLIENT_ID = "coros_mcp_client_id"
CONF_COROS_MCP_ACCESS_TOKEN = "coros_mcp_access_token"
CONF_COROS_MCP_REFRESH_TOKEN = "coros_mcp_refresh_token"
CONF_COROS_MCP_EXPIRES_AT = "coros_mcp_expires_at"

#: Strava OAuth scopes needed to read activity list, activity detail (calories),
#: and athlete stats.
STRAVA_OAUTH_SCOPES = "activity:read_all,read"

DEFAULT_UPDATE_INTERVAL = timedelta(minutes=15)

#: How often to run the background statistics consistency check (see
#: statistics_import.async_check_statistics_consistency) — deliberately much
#: less frequent than the data poll above, since it's a safety net for rare
#: corruption, not something that needs near-real-time detection.
CONSISTENCY_CHECK_INTERVAL = timedelta(hours=12)

#: Options offered for how far back to import history. "all" is stored as 0 and
#: means "no lower bound" — fetch back to whatever Garmin has.
BACKFILL_DAYS_OPTIONS: dict[str, int] = {
    "90 days": 90,
    "1 year": 365,
    "2 years": 730,
    "5 years": 1825,
    "All available history": 0,
}
DEFAULT_BACKFILL_DAYS = 365

#: Pause between each activity's splits request during the historical splits
#: backfill — far more conservative than the main backfill's per-CHUNK pause
#: (statistics_import._CHUNK_DAYS's pacing), since this job makes one request
#: PER ACTIVITY rather than per multi-month chunk; hundreds of historical
#: activities at one request every 45s still finishes within a few hours
#: without ever bursting Garmin's rate limits.
SPLITS_BACKFILL_PAUSE_SECONDS = 45.0
#: How long to wait instead when Garmin is rate limiting us or seems to be down.
SPLITS_BACKFILL_BACKOFF_SECONDS = 900.0

#: Bump this (never lower it) in a release that needs every existing install
#: to re-fetch its saved activity history ONCE after upgrading — e.g. a new
#: Activity field the saved log should gain, or a fix to badly stored data.
#: Leave it alone otherwise: the refresh only runs on an install whose saved
#: revision is lower than this, then records this value so it won't run again
#: until the next bump. See statistics_import.async_refresh_activity_log.
ACTIVITY_REFRESH_REVISION = 2

CONF_WEEK_START_DAY = "week_start_day"

#: HA has no system-wide "first day of week" setting an integration can read
#: (it's only a per-card option in Statistics Graph/Statistic card YAML, e.g.
#: period.calendar.first_weekday — see
#: homeassistant/components/recorder/util.py). So week-to-date sensors
#: (period_sensors.py) need their own config. Values are Python's
#: date.weekday() convention (Monday=0 .. Sunday=6).
WEEK_START_DAY_OPTIONS: dict[str, int] = {
    "Monday": 0,
    "Sunday": 6,
}
DEFAULT_WEEK_START_DAY = 0  # Monday

CONF_DISTANCE_UNIT = "distance_unit"

#: "auto" follows Home Assistant's own unit system. The explicit choices exist
#: because that isn't enough for everyone: UK users typically run Home
#: Assistant in metric but think of running in miles. See units.py.
DISTANCE_UNIT_AUTO = "auto"
DISTANCE_UNIT_OPTIONS: dict[str, str] = {
    "Automatic (follow Home Assistant)": DISTANCE_UNIT_AUTO,
    "Kilometres": "km",
    "Miles": "mi",
}
DEFAULT_DISTANCE_UNIT = DISTANCE_UNIT_AUTO
