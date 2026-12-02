"""Native button for checking again after an update."""

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import RadarEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add Scan now to the Breakage Radar device."""
    async_add_entities([ScanNowButton(hass.data[DOMAIN][entry.entry_id], entry, "scan_now")])


class ScanNowButton(RadarEntity, ButtonEntity):
    """Request the normal fetch, discovery and background scan."""

    _attr_translation_key = "scan_now"
    _attr_icon = "mdi:refresh"

    @property
    def available(self) -> bool:
        """Allow recovering an unavailable index without waiting for the timer."""
        return True

    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()
