"""Constants for the MyMeter integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "mymeter"

CONF_PORTAL_URL = "portal_url"
CONF_TIMEZONE = "timezone"
CONF_UTILITY_NAME = "utility_name"
CONF_SELECTED_METERS = "selected_meters"
CONF_WATER_COST = "water_cost"

DEFAULT_WATER_COST = 0.0
DEFAULT_UPDATE_INTERVAL = timedelta(hours=12)

# Backfill and incremental refresh windows
INITIAL_BACKFILL_DAYS = 365 * 3
BACKFILL_CHUNK_DAYS = 365
RECORDER_OVERLAP_DAYS = 7
STATS_LOOKBACK_DAYS = 32
CSV_BOUNDARY_PAD_DAYS = 1

# MyMeter portal form values
FORMAT_GREEN_BUTTON = "1"
FORMAT_CSV = "2"

INTERVAL_HOURLY = "5"
INTERVAL_DAILY = "6"
INTERVAL_BILLING = "7"
INTERVAL_WEEKLY = "8"

USAGE_TYPE_CONSUMPTION = "1"
USAGE_TYPE_DOLLAR = "3"

DEFAULT_REQUEST_TIMEOUT = 60
MAX_LOGIN_ACTION_TASKS = 15
