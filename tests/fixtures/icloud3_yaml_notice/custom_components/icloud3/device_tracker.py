"""Minimal model of the two setup paths in iCloud3 v3.8.0."""

from homeassistant.components.device_tracker import TrackerEntity

from .global_variables import GlobalVariables as Gb

async def async_setup_scanner(hass, config, see, discovery_info=None):
    """Warn about the obsolete YAML statement."""
    Gb.ha_config_platform_stmt = True if config.get('platform') == 'icloud3' else False
    return True


async def async_setup_entry(hass, entry, async_add_entities):
    Gb.async_add_entities_device_tracker = async_add_entities


class iCloud3_DeviceTracker(TrackerEntity):
    pass
