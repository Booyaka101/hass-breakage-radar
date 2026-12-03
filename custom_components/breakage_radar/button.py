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
    coordinator = hass.data[DOMAIN][entry.entry_id]
    buttons = [ScanNowButton(coordinator, entry, "scan_now")]
    if coordinator.comparison_enabled:
        buttons.append(SaveScanBaselineButton(coordinator, entry, "save_scan_baseline"))
    async_add_entities(buttons)


class ScanNowButton(RadarEntity, ButtonEntity):
    """Request the normal fetch, discovery and background scan."""

    _attr_translation_key = "scan_now"
    _attr_icon = "mdi:refresh"

    @property
    def available(self) -> bool:
        """Allow recovering an unavailable index, while preventing overlapping scans."""
        return not getattr(self.coordinator, "is_scanning", False)

    async def async_press(self) -> None:
        await self.coordinator.async_request_scan()


class SaveScanBaselineButton(RadarEntity, ButtonEntity):
    """Save the latest usable scan as the only local comparison baseline."""

    _attr_translation_key = "save_scan_baseline"
    _attr_icon = "mdi:content-save-outline"

    @property
    def available(self) -> bool:
        return self.coordinator.can_save_baseline

    async def async_press(self) -> None:
        await self.coordinator.async_save_baseline()
