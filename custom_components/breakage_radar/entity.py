"""Shared device grouping for the local Radar controls and results."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME
from .coordinator import BreakageRadarCoordinator


def radar_unique_id(entry: ConfigEntry | None, key: str) -> str:
    return f"{DOMAIN}_{entry.entry_id if entry else 'default'}_{key}"


class RadarEntity(CoordinatorEntity[BreakageRadarCoordinator]):
    """An entity belonging to the Breakage Radar service device."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: BreakageRadarCoordinator, entry: ConfigEntry | None, key: str
    ) -> None:
        super().__init__(coordinator)
        unique_suffix = entry.entry_id if entry else "default"
        self._attr_unique_id = radar_unique_id(entry, key)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, unique_suffix)},
            name=NAME,
            manufacturer="Breakage Radar",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://booyaka101.github.io/hass-breakage-radar/",
        )
