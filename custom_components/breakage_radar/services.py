"""Home Assistant actions for managing Breakage Radar suppressions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError

from .const import (
    CONF_IGNORED_DOMAINS,
    CONF_SNOOZED_DOMAINS,
    DOMAIN,
    SNOOZE_DAYS_DEFAULT,
)

SERVICE_SNOOZE = "snooze"
SERVICE_UNSNOOZE = "unsnooze"
SERVICE_IGNORE = "ignore"
SERVICE_UNIGNORE = "unignore"

ATTR_DOMAINS = "domains"
ATTR_DAYS = "days"


def _normalize_domains(value: Any) -> list[str]:
    """Accept a single domain string or a sequence of domain strings."""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, Iterable):
        items = list(value)
    else:
        raise vol.Invalid("domains must be a string or list of strings")
    cleaned = [item.strip() for item in items if isinstance(item, str) and item.strip()]
    return list(dict.fromkeys(cleaned))


_DOMAINS_SCHEMA = vol.Schema({vol.Required(ATTR_DOMAINS): _normalize_domains})
_SNOOZE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DOMAINS): _normalize_domains,
        vol.Optional(ATTR_DAYS, default=SNOOZE_DAYS_DEFAULT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=365)
        ),
    }
)


def apply_suppression_options(
    options: Mapping[str, Any],
    *,
    ignore: Iterable[str] = (),
    unignore: Iterable[str] = (),
    snooze: Iterable[str] = (),
    unsnooze: Iterable[str] = (),
    snooze_days: int = SNOOZE_DAYS_DEFAULT,
    today: date | None = None,
) -> dict[str, Any]:
    """Return updated entry options after applying ignore/snooze mutations.

    Permanent ignore always supersedes snooze so a domain never appears in both.
    Expired snoozes are pruned on every update.
    """
    current_day = today or datetime.now(UTC).date()
    today_iso = current_day.isoformat()
    updated = dict(options)

    ignore_set = set(ignore)
    unignore_set = set(unignore)
    unsnooze_set = set(unsnooze)

    existing_ignored = set(updated.get(CONF_IGNORED_DOMAINS) or ())
    new_ignored_set = (existing_ignored | ignore_set) - unignore_set
    updated[CONF_IGNORED_DOMAINS] = sorted(new_ignored_set)

    existing_snoozed = {
        domain: expiry
        for domain, expiry in (updated.get(CONF_SNOOZED_DOMAINS) or {}).items()
        if isinstance(domain, str)
        and isinstance(expiry, str)
        and expiry > today_iso
        and domain not in new_ignored_set
        and domain not in unsnooze_set
    }
    if snooze:
        until = (current_day + timedelta(days=int(snooze_days))).isoformat()
        for domain in snooze:
            if domain not in new_ignored_set:
                existing_snoozed[domain] = until
    if existing_snoozed:
        updated[CONF_SNOOZED_DOMAINS] = existing_snoozed
    else:
        updated.pop(CONF_SNOOZED_DOMAINS, None)
    return updated


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register Breakage Radar actions once at integration setup time."""
    if hass.services.has_service(DOMAIN, SERVICE_SNOOZE):
        return

    def _resolve_entry_and_domains(call: ServiceCall) -> tuple[Any, list[str]]:
        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_configured",
            )
        domains = _normalize_domains(call.data.get(ATTR_DOMAINS))
        if not domains:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="empty_domains",
            )
        return entries[0], domains

    async def _handle(
        call: ServiceCall,
        *,
        action: str,
    ) -> dict[str, Any] | None:
        entry, domains = _resolve_entry_and_domains(call)
        kwargs: dict[str, Any] = {action: domains}
        if action == SERVICE_SNOOZE:
            kwargs["snooze_days"] = int(call.data.get(ATTR_DAYS, SNOOZE_DAYS_DEFAULT))
        updated = apply_suppression_options(entry.options, **kwargs)
        if updated != dict(entry.options):
            hass.config_entries.async_update_entry(entry, options=updated)
        if call.return_response:
            return {
                CONF_IGNORED_DOMAINS: updated.get(CONF_IGNORED_DOMAINS, []),
                CONF_SNOOZED_DOMAINS: updated.get(CONF_SNOOZED_DOMAINS, {}),
            }
        return None

    async def handle_snooze(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_SNOOZE)

    async def handle_unsnooze(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_UNSNOOZE)

    async def handle_ignore(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_IGNORE)

    async def handle_unignore(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_UNIGNORE)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SNOOZE,
        handle_snooze,
        schema=_SNOOZE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UNSNOOZE,
        handle_unsnooze,
        schema=_DOMAINS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_IGNORE,
        handle_ignore,
        schema=_DOMAINS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UNIGNORE,
        handle_unignore,
        schema=_DOMAINS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
