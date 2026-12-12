"""Binary sensors for scan state and upgrade-blocker guardrails."""

from __future__ import annotations

from typing import Any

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
    """Add the scan-in-progress and upgrade-blockers binary sensors."""
    coordinator: BreakageRadarCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            ScanInProgressBinarySensor(coordinator, entry, "scan_in_progress"),
            UpgradeBlockersBinarySensor(coordinator, entry, "upgrade_blockers"),
        ]
    )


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


class UpgradeBlockersBinarySensor(RadarEntity, BinarySensorEntity):
    """Guardrail problem sensor for target Home Assistant upgrade readiness."""

    _attr_translation_key = "upgrade_blockers"
    _attr_device_class = getattr(BinarySensorDeviceClass, "PROBLEM", "problem")
    _attr_icon = "mdi:shield-alert-outline"

    def __init__(
        self,
        coordinator: BreakageRadarCoordinator,
        entry: ConfigEntry | None = None,
        key: str = "upgrade_blockers",
    ) -> None:
        super().__init__(coordinator, entry, key)
        self.entity_id = f"binary_sensor.{DOMAIN}_upgrade_blockers"

    @property
    def _preview(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("upgrade_preview") or {}

    @property
    def available(self) -> bool:
        if getattr(self.coordinator, "is_scanning", False):
            return False
        if not getattr(self.coordinator, "last_update_success", False):
            return False
        preview = self._preview
        if not preview or preview.get("status") == "scanning":
            return False
        if preview.get("coverage_state") in ("checking", "stale", "failed"):
            return False
        blocker_count = preview.get("blocker_count")
        if isinstance(blocker_count, int) and not isinstance(blocker_count, bool) and blocker_count > 0:
            return True
        if blocker_count == 0:
            return bool(preview.get("full_local_scan")) or preview.get("coverage_state") == "limited"
        return False

    @property
    def is_on(self) -> bool | None:
        preview = self._preview
        blocker_count = preview.get("blocker_count")
        if isinstance(blocker_count, int) and not isinstance(blocker_count, bool) and blocker_count > 0:
            return True
        if blocker_count == 0 and bool(preview.get("full_local_scan")):
            return False
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        preview = self._preview
        attrs: dict[str, Any] = {
            "target_release": preview.get("target_release"),
            "blocker_count": preview.get("blocker_count"),
            "coverage_state": (
                "checking"
                if getattr(self.coordinator, "is_scanning", False)
                else preview.get("coverage_state")
            ),
            "full_local_scan": bool(preview.get("full_local_scan")),
            "next_step": preview.get("next_step"),
            "blockers": preview.get("blockers") or [],
        }
        if core_update := preview.get("core_update_version"):
            attrs["core_update_version"] = core_update
        return attrs
