"""Config flow: one confirmation step, plus options for the alert window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import const as ha_const
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    ALERT_WINDOW_CHOICES,
    ALERT_WINDOW_DAYS,
    CONF_ALERT_WINDOW_DAYS,
    CONF_CLEAR_GITHUB_TOKEN,
    CONF_GITHUB_TOKEN,
    CONF_IGNORED_DOMAINS,
    CONF_MAX_FILE_SIZE_MB,
    CONF_PREVIEW_TARGET,
    CONF_REMOTE_CARD_SOURCE,
    CONF_REPORT_WINDOW_DAYS,
    CONF_SCAN_COMPARISON,
    CONF_SIDEBAR_PANEL,
    CONF_SNOOZE_DAYS,
    CONF_SNOOZE_DOMAINS,
    CONF_SNOOZED_DOMAINS,
    DEFAULT_MAX_FILE_SIZE_MB,
    DOMAIN,
    INDEX_URL,
    MAX_FILE_SIZE_MB_CHOICES,
    NAME,
    REPORT_WINDOW_CHOICES,
    REPORT_WINDOW_DAYS,
    SNOOZE_DAYS_CHOICES,
    SNOOZE_DAYS_DEFAULT,
)
from .preview import next_stable, valid_target
from .rules_engine import normalise_version, parse_version


async def _validate_github_token(hass: HomeAssistant, token: str) -> str | None:
    """Verify a user-provided GitHub PAT via HA's shared web session."""
    session = async_get_clientsession(hass)
    if session is None:
        return "cannot_connect"
    try:
        async with session.get(
            "https://api.github.com/rate_limit",
            timeout=aiohttp.ClientTimeout(total=10),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "BreakageRadar",
            },
        ) as response:
            if response.status in (401, 403):
                return "invalid_auth"
            if response.status != 200:
                return "cannot_connect"
    except (TimeoutError, aiohttp.ClientError):
        return "cannot_connect"
    return None


class BreakageRadarConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Breakage Radar."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm and create the single entry."""
        if user_input is not None:
            # Claim the unique ID only on submit so an abandoned confirmation
            # dialog never leaves a stuck in-progress flow blocking retries.
            await self.async_set_unique_id(DOMAIN, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=NAME, data={})

        return self.async_show_form(
            step_id="user",
            description_placeholders={"index_url": INDEX_URL},
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> BreakageRadarOptionsFlow:
        return BreakageRadarOptionsFlow()


class BreakageRadarOptionsFlow(OptionsFlow):
    """How far ahead a deadline is worth its own notification, and what to skip."""

    def _active_snoozes(self) -> dict[str, str]:
        today_iso = datetime.now(UTC).date().isoformat()
        raw = self.config_entry.options.get(CONF_SNOOZED_DOMAINS) or {}
        return {
            domain: until
            for domain, until in raw.items()
            if isinstance(domain, str) and isinstance(until, str) and until > today_iso
        }

    def _ignorable_domains(self) -> list[str]:
        """What the ignore/snooze pickers offer: affected domains, plus existing entries.

        An ignored or snoozed domain is dropped from the report, so without the
        union it would disappear from the very picker that manages it.
        """
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        report = getattr(coordinator, "data", None) or {}
        ignored = self.config_entry.options.get(CONF_IGNORED_DOMAINS) or []
        return sorted(
            {
                *report.get("affected_domains", []),
                *report.get("affected_cards", []),
                *report.get("affected_blueprints", []),
                *report.get("affected_config_yaml", []),
                *ignored,
                *self._active_snoozes(),
            }
        )

    def _preview_target_options(self, current_value: str) -> list[str]:
        """Build upcoming Home Assistant release options for the target picker."""
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        report = getattr(coordinator, "data", None) or {}
        running = getattr(ha_const, "__version__", "") or report.get("index_core_version", "")
        seed = next_stable(running)
        if not valid_target(seed):
            today = datetime.now(UTC).date()
            seed = f"{today.year}.{today.month}"

        candidates: set[str] = set()
        cursor = seed
        for _ in range(6):
            if valid_target(cursor):
                candidates.add(cursor)
            cursor = next_stable(cursor)
        if core_update := report.get("core_update_version"):
            normalized = normalise_version(str(core_update))
            if valid_target(normalized):
                candidates.add(normalized)
        for group in report.get("schedule") or ():
            release = str(group.get("release") or "")
            if valid_target(release):
                candidates.add(release)
        if current_value and valid_target(current_value.strip()):
            candidates.add(current_value.strip())
        return sorted(candidates, key=parse_version)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = {}
        active_snoozes = self._active_snoozes()
        if user_input is not None:
            target = user_input.get(CONF_PREVIEW_TARGET, "").strip()
            token = str(user_input.get(CONF_GITHUB_TOKEN) or "").strip()
            clear_token = bool(user_input.get(CONF_CLEAR_GITHUB_TOKEN))
            existing_token = str(self.config_entry.options.get(CONF_GITHUB_TOKEN) or "")
            if target and not valid_target(target):
                errors[CONF_PREVIEW_TARGET] = "invalid_preview_target"
            elif not clear_token and token and token != existing_token:
                if token_err := await _validate_github_token(self.hass, token):
                    errors[CONF_GITHUB_TOKEN] = token_err
            if not errors:
                resolved_token = "" if clear_token else (token or existing_token)
                report_window = int(user_input.get(CONF_REPORT_WINDOW_DAYS, REPORT_WINDOW_DAYS))
                snooze_days = int(user_input.get(CONF_SNOOZE_DAYS, SNOOZE_DAYS_DEFAULT))
                until = (datetime.now(UTC).date() + timedelta(days=snooze_days)).isoformat()
                selected_snoozes = user_input.get(CONF_SNOOZE_DOMAINS) or []
                snoozed = {
                    domain: active_snoozes.get(domain, until)
                    for domain in selected_snoozes
                }
                try:
                    max_file_size_mb = int(
                        user_input.get(CONF_MAX_FILE_SIZE_MB, DEFAULT_MAX_FILE_SIZE_MB)
                    )
                except (TypeError, ValueError):
                    max_file_size_mb = DEFAULT_MAX_FILE_SIZE_MB
                if max_file_size_mb not in MAX_FILE_SIZE_MB_CHOICES:
                    max_file_size_mb = DEFAULT_MAX_FILE_SIZE_MB
                return self.async_create_entry(
                    data={
                        CONF_ALERT_WINDOW_DAYS: int(user_input[CONF_ALERT_WINDOW_DAYS]),
                        **({CONF_REPORT_WINDOW_DAYS: report_window} if report_window else {}),
                        CONF_IGNORED_DOMAINS: user_input.get(CONF_IGNORED_DOMAINS) or [],
                        **({CONF_SNOOZED_DOMAINS: snoozed} if snoozed else {}),
                        **({CONF_PREVIEW_TARGET: target} if target else {}),
                        **({CONF_SCAN_COMPARISON: True} if user_input.get(CONF_SCAN_COMPARISON) else {}),
                        **({CONF_SIDEBAR_PANEL: True} if user_input.get(CONF_SIDEBAR_PANEL) else {}),
                        **({CONF_REMOTE_CARD_SOURCE: True} if user_input.get(CONF_REMOTE_CARD_SOURCE) else {}),
                        **({CONF_GITHUB_TOKEN: resolved_token} if resolved_token else {}),
                        **(
                            {CONF_MAX_FILE_SIZE_MB: max_file_size_mb}
                            if max_file_size_mb != DEFAULT_MAX_FILE_SIZE_MB
                            else {}
                        ),
                    }
                )

        values = self.config_entry.options if user_input is None else user_input
        current = values.get(
            CONF_ALERT_WINDOW_DAYS, ALERT_WINDOW_DAYS
        )
        current_report_window = values.get(CONF_REPORT_WINDOW_DAYS, REPORT_WINDOW_DAYS)
        try:
            current_max_file_size_mb = int(
                values.get(CONF_MAX_FILE_SIZE_MB, DEFAULT_MAX_FILE_SIZE_MB)
            )
        except (TypeError, ValueError):
            current_max_file_size_mb = DEFAULT_MAX_FILE_SIZE_MB
        if current_max_file_size_mb not in MAX_FILE_SIZE_MB_CHOICES:
            current_max_file_size_mb = DEFAULT_MAX_FILE_SIZE_MB
        current_snoozes = (
            sorted(active_snoozes)
            if user_input is None
            else (user_input.get(CONF_SNOOZE_DOMAINS) or [])
        )
        current_snooze_days = (
            SNOOZE_DAYS_DEFAULT
            if user_input is None
            else user_input.get(CONF_SNOOZE_DAYS, SNOOZE_DAYS_DEFAULT)
        )
        has_existing_token = bool(self.config_entry.options.get(CONF_GITHUB_TOKEN))
        domains = self._ignorable_domains()
        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_ALERT_WINDOW_DAYS, default=str(current)
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[str(days) for days in ALERT_WINDOW_CHOICES],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_ALERT_WINDOW_DAYS,
                )
            ),
            vol.Optional(
                CONF_REPORT_WINDOW_DAYS, default=str(current_report_window)
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[str(days) for days in REPORT_WINDOW_CHOICES],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_REPORT_WINDOW_DAYS,
                )
            ),
            vol.Optional(
                CONF_IGNORED_DOMAINS,
                default=values.get(CONF_IGNORED_DOMAINS)
                or [],
            ): SelectSelector(
                SelectSelectorConfig(
                    options=domains,
                    multiple=True,
                    # A domain fixed upstream drops off the affected list.
                    # Without this its stored entry is not a valid option
                    # any more and the selector would silently discard it,
                    # un-ignoring the integration if it ever regresses.
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_SNOOZE_DOMAINS,
                default=current_snoozes,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=domains,
                    multiple=True,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_SNOOZE_DAYS, default=str(current_snooze_days)
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[str(days) for days in SNOOZE_DAYS_CHOICES],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_SNOOZE_DAYS,
                )
            ),
            vol.Optional(
                CONF_PREVIEW_TARGET,
                # A cleared field may be omitted. A schema default would
                # silently restore the old target on submit.
                description={"suggested_value": values.get(CONF_PREVIEW_TARGET, "")},
            ): SelectSelector(
                SelectSelectorConfig(
                    options=self._preview_target_options(
                        str(values.get(CONF_PREVIEW_TARGET, "") or "")
                    ),
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_SCAN_COMPARISON, default=values.get(CONF_SCAN_COMPARISON, False),
            ): bool,
            vol.Optional(
                CONF_SIDEBAR_PANEL, default=values.get(CONF_SIDEBAR_PANEL, False),
            ): bool,
            vol.Optional(
                CONF_REMOTE_CARD_SOURCE, default=values.get(CONF_REMOTE_CARD_SOURCE, False),
            ): bool,
            # Never echo the stored PAT back over WebSocket as a form default.
            vol.Optional(CONF_GITHUB_TOKEN): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        }
        if has_existing_token:
            schema_fields[
                vol.Optional(
                    CONF_CLEAR_GITHUB_TOKEN,
                    default=bool(user_input.get(CONF_CLEAR_GITHUB_TOKEN, False))
                    if user_input is not None
                    else False,
                )
            ] = bool
        schema_fields[
            vol.Optional(
                CONF_MAX_FILE_SIZE_MB, default=str(current_max_file_size_mb)
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=[str(mb) for mb in MAX_FILE_SIZE_MB_CHOICES],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_MAX_FILE_SIZE_MB,
            )
        )
        schema = vol.Schema(schema_fields)
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
