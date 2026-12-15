"""Breakage Radar for Home Assistant.

Tells you which of your installed custom integrations use Home Assistant APIs
that are already scheduled for removal, and in which release they go away.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import (
    ALERT_WINDOW_DAYS,
    CONF_ALERT_WINDOW_DAYS,
    CONF_GITHUB_TOKEN,
    CONF_IGNORED_DOMAINS,
    CONF_MAX_FILE_SIZE_MB,
    CONF_PREVIEW_TARGET,
    CONF_REMOTE_CARD_SOURCE,
    CONF_REPORT_WINDOW_DAYS,
    CONF_SCAN_COMPARISON,
    CONF_SIDEBAR_PANEL,
    CONF_SNOOZED_DOMAINS,
    DEFAULT_MAX_FILE_SIZE_MB,
    DOMAIN,
    REPORT_WINDOW_DAYS,
)
from .coordinator import BreakageRadarCoordinator, baseline_store
from .entity import radar_unique_id
from .panel import async_register_websocket_api, async_sync_sidebar_panel
from .repairs import async_sync_issue
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register Breakage Radar actions once for the domain."""
    async_setup_services(hass)
    async_register_websocket_api(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Breakage Radar from a config entry."""
    async_register_websocket_api(hass)
    coordinator = BreakageRadarCoordinator(
        hass,
        alert_window_days=entry.options.get(
            CONF_ALERT_WINDOW_DAYS, ALERT_WINDOW_DAYS
        ),
        report_window_days=entry.options.get(
            CONF_REPORT_WINDOW_DAYS, REPORT_WINDOW_DAYS
        ),
        ignored_domains=entry.options.get(CONF_IGNORED_DOMAINS) or (),
        snoozed_domains=entry.options.get(CONF_SNOOZED_DOMAINS) or {},
        preview_target=entry.options.get(CONF_PREVIEW_TARGET, ""),
        comparison_enabled=entry.options.get(CONF_SCAN_COMPARISON, False),
        remote_card_source=bool(entry.options.get(CONF_REMOTE_CARD_SOURCE, False)),
        github_token=str(entry.options.get(CONF_GITHUB_TOKEN) or ""),
        max_file_size_mb=int(entry.options.get(CONF_MAX_FILE_SIZE_MB, DEFAULT_MAX_FILE_SIZE_MB)),
    )
    unsub_logs = coordinator.log_correlator.async_subscribe(hass)
    if unsub_logs is not None:
        entry.async_on_unload(unsub_logs)

    _remove_retired_entities(hass, entry)
    if coordinator.comparison_enabled:
        await coordinator.async_load_baseline(entry.entry_id)
    else:
        _sync_comparison_entities(hass, entry, enabled=False)
    await coordinator.async_config_entry_first_refresh()
    if coordinator.comparison_enabled:
        _sync_comparison_entities(hass, entry, enabled=True)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    @callback
    def _handle_update() -> None:
        """Keep the repairs issues in step with every refresh."""
        if coordinator.last_update_success and coordinator.data:
            async_sync_issue(hass, coordinator.data)

    entry.async_on_unload(coordinator.async_add_listener(_handle_update))
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    if coordinator.data:
        async_sync_issue(hass, coordinator.data)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_sync_sidebar_panel(
        hass, enabled=bool(entry.options.get(CONF_SIDEBAR_PANEL, False))
    )
    return True


@callback
def _remove_retired_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop retired diagnostic entities so existing installs do not keep zombies."""
    registry = er.async_get(hass)
    if registry is None or not hasattr(registry, "async_remove"):
        return
    entity_id = registry.async_get_entity_id(
        Platform.SENSOR, DOMAIN, radar_unique_id(entry, "last_complete_check")
    )
    if entity_id is not None:
        registry.async_remove(entity_id)


@callback
def _sync_comparison_entities(hass: HomeAssistant, entry: ConfigEntry, enabled: bool) -> None:
    """Hide existing controls without throwing away their registry settings."""
    registry = er.async_get(hass)
    if registry is None or not hasattr(registry, "async_get_entity_id"):
        return
    disabler = er.RegistryEntryDisabler
    for platform, key in ((Platform.SENSOR, "scan_comparison"), (Platform.BUTTON, "save_scan_baseline")):
        entity_id = registry.async_get_entity_id(platform, DOMAIN, radar_unique_id(entry, key))
        if entity_id is None or (entity := registry.async_get(entity_id)) is None:
            continue
        if not enabled and entity.disabled_by is None:
            registry.async_update_entity(entity_id, disabled_by=disabler.INTEGRATION)
        elif enabled and entity.disabled_by == disabler.INTEGRATION:
            device = dr.async_get(hass).async_get(entity.device_id) if entity.device_id else None
            registry.async_update_entity(entity_id, disabled_by=disabler.DEVICE if device and device.disabled else None)


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply changed options without needing a restart."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    The repairs issues are left in place: Home Assistant keeps a user's
    Ignore as the dismissal version on the issue registry entry, and deleting
    the issue deletes that with it. A non-persistent issue that stops being
    recreated leaves the panel on its own after a restart.
    """
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await async_sync_sidebar_panel(hass, enabled=False)
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if not hass.data.get(DOMAIN):
            hass.data.pop(DOMAIN, None)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the repairs issues when the config entry itself is removed."""
    registry = ir.async_get(hass)
    for issue_domain, issue_id in list(registry.issues):
        if issue_domain == DOMAIN:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    await baseline_store(hass, entry.entry_id).async_remove()
