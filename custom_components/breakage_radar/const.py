"""Constants for the Breakage Radar integration."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Final

DOMAIN: Final = "breakage_radar"
NAME: Final = "Breakage Radar"

_MANIFEST_PATH = Path(__file__).parent / "manifest.json"
try:
    INTEGRATION_VERSION: Final = str(
        json.loads(_MANIFEST_PATH.read_text(encoding="utf-8")).get("version") or "0"
    )
except (OSError, ValueError):
    INTEGRATION_VERSION: Final = "0"

#: The published index, rebuilt daily by the crawler in this same repository.
INDEX_URL: Final = "https://booyaka101.github.io/hass-breakage-radar/index.json"

#: Schema version this integration knows how to read.
SUPPORTED_SCHEMA: Final = 1

UPDATE_INTERVAL: Final = timedelta(hours=12)

#: Network timeout for one index fetch, in seconds.
FETCH_TIMEOUT: Final = 30

#: Findings kept in the report. Everything beyond this is counted but not
#: listed; the full set is in the downloadable diagnostics.
MAX_DETAILS: Final = 200

#: Findings put on the sensor. The recorder drops state attributes over 16 KB,
#: so this stays well inside it even with long file paths.
MAX_SENSOR_FINDINGS: Final = 40

#: Deadlines inside this many days get their own notification; everything else
#: is listed in the summary. Configurable per entry via the options flow.
ALERT_WINDOW_DAYS: Final = 30

CONF_ALERT_WINDOW_DAYS: Final = "alert_window_days"

#: Offered in the options flow, in days.
ALERT_WINDOW_CHOICES: Final = (30, 60, 90, 180, 365)

#: Optional horizon for Repairs and affected counts (0 = report all deadlines).
REPORT_WINDOW_DAYS: Final = 0
CONF_REPORT_WINDOW_DAYS: Final = "report_window_days"
REPORT_WINDOW_CHOICES: Final = (0, 90, 180, 270, 365)

#: Domains the user does not want reported at all. Empty by default; nothing is
#: ever excluded on their behalf.
CONF_IGNORED_DOMAINS: Final = "ignored_domains"
#: Temporary per-domain suppressions stored as ``{domain: "YYYY-MM-DD"}``.
CONF_SNOOZED_DOMAINS: Final = "snoozed_domains"
CONF_SNOOZE_DOMAINS: Final = "snooze_domains"
CONF_SNOOZE_DAYS: Final = "snooze_days"
SNOOZE_DAYS_DEFAULT: Final = 30
SNOOZE_DAYS_CHOICES: Final = (30, 60, 90, 180)
CONF_PREVIEW_TARGET: Final = "preview_target"
CONF_SCAN_COMPARISON: Final = "scan_comparison"
CONF_SIDEBAR_PANEL: Final = "sidebar_panel"
CONF_REMOTE_CARD_SOURCE: Final = "remote_card_source"
CONF_GITHUB_TOKEN: Final = "github_token"
CONF_CLEAR_GITHUB_TOKEN: Final = "clear_github_token"
CONF_MAX_FILE_SIZE_MB: Final = "max_file_size_mb"
DEFAULT_MAX_FILE_SIZE_MB: Final = 5
MAX_FILE_SIZE_MB_CHOICES: Final = (2, 5, 10, 20)
PANEL_URL_PATH: Final = "breakage-radar"
PANEL_STATIC_URL: Final = "/breakage_radar_panel"

#: However wide the window, only the nearest few deadlines get their own
#: notification. The rest stay in the summary, which lists every date anyway.
MAX_ALERT_CARDS: Final = 5

ISSUE_ID: Final = "integrations_affected"

ATTR_SCHEDULE: Final = "schedule"
ATTR_DETAILS: Final = "findings"
ATTR_INDEX_GENERATED: Final = "index_generated_utc"
