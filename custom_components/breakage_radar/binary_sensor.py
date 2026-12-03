"""Diagnostic binary sensor showing when a local scan is in flight."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import BreakageRadarCoordinator
from .entity import RadarEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the scan-in-progress diagnostic binary sensor."""
    coordinator: BreakageRadarCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ScanInProgressBinarySensor(coordinator, entry, "scan_in_progress")])


class ScanInProgressBinarySensor(RadarEntity, BinarySensorEntity):
    """Reflect whether Breakage Radar is currently fetching or scanning."""

    _attr_translation_key = "scan_in_progress"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:radar"

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return self.coordinator.is_scanning
