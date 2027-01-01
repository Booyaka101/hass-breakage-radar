"""Sensor platform: how many of my custom integrations are going to break."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .comparison import COMPARISON_STATES
from .const import (
    ATTR_DETAILS,
    ATTR_INDEX_GENERATED,
    ATTR_SCHEDULE,
    DOMAIN,
    MAX_SENSOR_FINDINGS,
)
from .coordinator import BreakageRadarCoordinator
from .entity import RadarEntity
from .preview import DETAIL_ROWS, NEXT_STEPS, PREVIEW_STATES, format_coverage_summary, valid_target

_DIAGNOSTICS_HINT = (
    "On the Breakage Radar integration page, open the entry menu and choose Download diagnostics."
)


def _checklist_attributes(preview: dict[str, Any]) -> dict[str, str]:
    """A bounded checklist from current evidence, not a compatibility verdict."""
    if (
        not valid_target(preview.get("target_release") or "")
        or preview.get("coverage_state") not in {"complete", "limited"}
        or preview.get("next_step") == "inventory_changed"
    ):
        return {}

    def summarize(items: list[dict[str, Any]], label: Callable[[dict[str, Any]], str]) -> str:
        names = [label(item) for item in items[:DETAIL_ROWS]]
        if len(items) > DETAIL_ROWS:
            names.append(f"{len(items) - DETAIL_ROWS} more")
        return " · ".join(names)

    attrs = {}
    if blockers := preview.get("blocker_details"):
        attrs["plan_review"] = summarize(
            blockers,
            lambda row: (
                f"{row['name'][:48]} ({'card, ' if row['kind'] == 'card' else ''}HA {row['deadline']})"
            ),
        )
    if cards := [row for row in preview.get("unchecked_details", []) if row["kind"] == "cards"]:
        # Prefer folders with source, then index matches, without assuming
        # that a folder lacking either signal is not a card.
        cards.sort(
            key=lambda row: (
                not row.get("has_local_source"),
                row["index_match"] not in {"hash_match", "name_only"},
            )
        )
        attrs["plan_test"] = summarize(cards, lambda row: row["name"][:48])
    if attrs:
        attrs["plan_recheck"] = "After changing installed integrations or cards, press Scan now."
    return attrs


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the existing count and the target-specific preview."""
    coordinator: BreakageRadarCoordinator = hass.data[DOMAIN][entry.entry_id]
    sensors = [
        BreakageRadarSensor(coordinator, entry),
        UpgradePreviewSensor(coordinator, entry, "upgrade_preview"),
        PreviewDetailSensor(coordinator, entry, "target_release"),
        PreviewDetailSensor(coordinator, entry, "what_needs_attention"),
        LastCheckedSensor(coordinator, entry, "last_checked"),
        PreviewNextStepSensor(coordinator, entry, "next_step"),
    ]
    if coordinator.comparison_enabled:
        sensors.append(ScanComparisonSensor(coordinator, entry, "scan_comparison"))
    async_add_entities(sensors)


class BreakageRadarSensor(RadarEntity, SensorEntity):
    """Number of installed custom integrations with a locally verified finding."""

    _attr_translation_key = "affected"
    _attr_icon = "mdi:radar"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "integrations"

    def __init__(
        self, coordinator: BreakageRadarCoordinator, entry: ConfigEntry | None = None
    ) -> None:
        super().__init__(coordinator, entry, "affected")
        self.entity_id = f"sensor.{DOMAIN}_affected"

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if not data:
            return None
        return int(data.get("affected_count", 0))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """A compact summary of the report.

        Home Assistant's recorder drops state attributes over 16 KB, and the
        full finding list went past that on a system with nine affected
        integrations. Each finding is trimmed to the fields worth templating
        on; the messages, links and versions are in the downloadable
        diagnostics instead.
        """
        data = self.coordinator.data or {}
        findings = [
            {
                "domain": detail["domain"],
                "breaks_in": detail["breaks_in"],
                # Empty on all but the few APIs that warn before they go. The
                # warning is the near date, so it is the one an automation has
                # any reason to fire on.
                "reports_in": detail.get("reports_in", ""),
                "when": detail["when"],
                "file": detail["file"],
                "line": detail["line"],
                "confidence": detail["confidence"],
                "rule_id": detail["rule_id"],
            }
            for detail in data.get("details", [])[:MAX_SENSOR_FINDINGS]
        ]
        attributes: dict[str, Any] = {
            "count_scope": "Integrations with locally verified findings across all deadlines. Cards are not counted here.",
            ATTR_SCHEDULE: data.get("schedule", []),
            ATTR_DETAILS: findings,
            ATTR_INDEX_GENERATED: data.get("index_generated_utc", ""),
            "affected_domains": data.get("affected_domains", []),
            "broken_now": data.get("broken_now", {}),
            "broken_now_count": data.get("broken_now_count", 0),
            "imminent": data.get("imminent", {}),
            "imminent_count": data.get("imminent_count", 0),
            "earliest_release": data.get("earliest_release"),
            "alert_window_days": data.get("alert_window_days", 0),
            "report_window_days": data.get("report_window_days", 0),
            "ignored_domains": data.get("ignored_domains", []),
            "snoozed_domains": data.get("snoozed_domains", {}),
            "total_findings": data.get("total_findings", 0),
            "details_truncated": data.get("total_findings", 0) > len(findings),
            "installed_count": data.get("installed_count", 0),
            "cards_installed_count": data.get("cards_installed_count", 0),
            "affected_cards": data.get("affected_cards", []),
            "cards_not_analysed": data.get("cards_not_analysed", []),
            "affected_blueprints": data.get("affected_blueprints", []),
            "affected_config_yaml": data.get("affected_config_yaml", []),
            "broken_now_blueprints": data.get("broken_now_blueprints", {}),
            "broken_now_config_yaml": data.get("broken_now_config_yaml", {}),
            "skipped_minified_files": data.get("skipped_minified_files", 0),
            "clean_count": len(data.get("clean_domains", [])),
            "not_analysed": data.get("not_in_index", []),
            "files_scanned": data.get("files_scanned", 0),
            "unparsed_files": data.get("unparsed_files", 0),
            "skipped_files": data.get("skipped_files", 0),
            "index_core_version": data.get("index_core_version", ""),
            "index_url": self.coordinator.index_url,
        }
        if self.coordinator.last_error:
            attributes["last_error"] = self.coordinator.last_error
        return attributes


class PreviewEntity(RadarEntity, SensorEntity):
    """Keep the preview visible even when the index cannot be fetched."""

    @property
    def available(self) -> bool:
        return True

    @property
    def _preview(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("upgrade_preview", {})

    @property
    def _scanning(self) -> bool:
        return bool(getattr(self.coordinator, "is_scanning", False))


class UpgradePreviewSensor(PreviewEntity):
    """Result of checking known removals against a target HA release."""

    _attr_translation_key = "upgrade_preview"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(PREVIEW_STATES)
    _attr_icon = "mdi:update"

    @property
    def native_value(self) -> str:
        if self._scanning:
            return "scanning"
        if not self.coordinator.last_update_success:
            return "index_unavailable"
        return self._preview.get("status", "scanning")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = {"target_release": self._preview.get("target_release")}
        if self._scanning:
            attributes["coverage_state"] = "checking"
            return attributes
        if not self.coordinator.last_update_success:
            return attributes
        attributes.update(_checklist_attributes(self._preview))
        if coverage_state := self._preview.get("coverage_state"):
            attributes["coverage_state"] = coverage_state
        for key in ("unchecked_rules", "unknown_deadlines", "later_deadlines", "unconfirmed_count"):
            if self._preview.get(key):
                attributes[key] = self._preview[key]
        for number, row in enumerate(self._preview.get("unconfirmed_details", [])[:DETAIL_ROWS], 1):
            kind = " (card)" if row["kind"] == "card" else ""
            attributes[f"unconfirmed_{number}"] = f"{row['name'][:72]}{kind}: {row['reason'][:150]}"
        if self._preview.get("coverage_counts"):
            attributes["coverage_summary"] = format_coverage_summary(self._preview)
        if not self._preview.get("last_complete_check"):
            attributes["full_local_scan_history"] = "Not yet"
        rows = self._preview.get("unchecked_details", [])
        for number, row in enumerate(rows[:DETAIL_ROWS], 1):
            kind = " (card)" if row["kind"] == "cards" else ""
            evidence = {
                "hash_match": " Verified against public source scan by file hash.",
                "hash_mismatch": " Installed files do not match the public index hash.",
                "name_only": " Public source scan passed (match by name only).",
                "unverified": " Public index also skipped minified bundles for this card.",
                "ambiguous": " Public index match is ambiguous.",
                "zero_files": " The public index checked no files for this name.",
                "stale": " Public index match is out of date.",
            }.get(row["index_match"], "")
            reason = row["reason"][:240].rstrip(".")
            if (
                row["index_match"] == "hash_mismatch"
                and "hash mismatch" in reason.lower()
            ):
                evidence = ""
            attributes[f"unchecked_{number}"] = f"{row['name'][:72]}{kind}: {reason}.{evidence}"
        if len(rows) > DETAIL_ROWS:
            attributes["additional_unchecked"] = len(rows) - DETAIL_ROWS
            attributes["coverage_details"] = _DIAGNOSTICS_HINT
        return attributes


class ScanComparisonSensor(PreviewEntity):
    """Show a compact before-and-after comparison without changing the verdict."""

    _attr_translation_key = "scan_comparison"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(COMPARISON_STATES)
    _attr_icon = "mdi:compare"

    @property
    def native_value(self) -> str:
        return self.coordinator.scan_comparison["status"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result = self.coordinator.scan_comparison
        attrs = {key: result[key] for key in ("target", "baseline_scan", "current_scan", "reason") if key in result}
        evidence = {
            "local": "local", "public_index": "public index", "not_reported": "not reported",
            "unconfirmed": "unconfirmed local match",
        }
        groups = ("new", "still_reported", "not_found", "unverified")
        for key in groups:
            if rows := result.get(key):
                shown = []
                for row in rows[:DETAIL_ROWS]:
                    label = row["name"][:48] + (" (card)" if row["kind"] == "card" else "")
                    if row["rule"]:
                        label += f": {row['rule'][:64]}"
                    if key == "unverified":
                        before = evidence[row["baseline_evidence"]]
                        if row["current_evidence"] == "not_compared":
                            label += f" (saved: {before})"
                        else:
                            after = evidence[row["current_evidence"]]
                            if {before, after} & {"public index", "unconfirmed local match"}:
                                label += f" (saved: {before}; latest: {after})"
                            else:
                                label += f" (saved: {before}; latest: {after}; incomplete local check)"
                    shown.append(label)
                if len(rows) > DETAIL_ROWS:
                    shown.append(f"{len(rows) - DETAIL_ROWS} more in diagnostics")
                    attrs["comparison_details"] = (
                        "On the Breakage Radar integration page, open the entry menu and choose Download diagnostics."
                    )
                attrs[key] = f"{len(rows)}: " + " · ".join(shown)
        if "current_scan" in attrs and not any(result[key] for key in groups):
            attrs["summary"] = "Neither scan reported findings for this target. See Upgrade Preview for coverage."
        return attrs


class PreviewNextStepSensor(PreviewEntity):
    """Place actionable guidance alongside the verdict on the service page."""

    _attr_translation_key = "next_step"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(NEXT_STEPS)
    _attr_icon = "mdi:arrow-right-circle-outline"

    @property
    def native_value(self) -> str:
        if self._scanning:
            return "wait_for_scan"
        if not self.coordinator.last_update_success:
            return "retry_download"
        return self._preview.get("next_step", "wait_for_scan")


class PreviewDetailSensor(PreviewEntity):
    """Show essential preview details natively on the service page."""

    def __init__(
        self, coordinator: BreakageRadarCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        super().__init__(coordinator, entry, key)
        self._attr_translation_key = key
        self._attr_icon = "mdi:calendar-month" if key == "target_release" else "mdi:clipboard-list-outline"

    @property
    def native_value(self) -> str | None:
        if self._attr_translation_key == "target_release":
            return self._preview.get("target_release") or None
        if self._scanning or not self.coordinator.last_update_success or self._preview.get("status") == "scanning":
            return None
        count = self._preview.get("blocker_count", 0)
        if not count:
            return "0" if self._preview.get("status") in {"no_known_blockers", "no_blockers_limited"} else None
        return str(count)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._attr_translation_key == "target_release":
            return None
        attributes: dict[str, Any] = {
            "count_scope": "Integrations and cards with findings due by the selected Home Assistant release.",
        }
        if self._scanning or not self.coordinator.last_update_success or self._preview.get("status") == "scanning":
            return attributes
        rows = self._preview.get("blocker_details", [])
        for number, row in enumerate(rows[:DETAIL_ROWS], 1):
            kind = " (card)" if row["kind"] == "card" else ""
            version = row["installed_version"][:40] or "not detected"
            source = ""
            if row["source"] == "index":
                source = " Index finding, not confirmed locally."
            elif row["kind"] == "integration" and row["scanned_version"] != row["installed_version"]:
                scanned = row["scanned_version"][:40] or "unknown version"
                source = f" Scanned: {scanned}."
            attributes[f"blocker_{number}"] = (
                f"{row['name'][:72]}{kind} · Installed: {version} · HA {row['deadline']}.{source} "
                f"{row['evidence']}"
            )
            if row["url"]:
                attributes[f"evidence_{number}"] = row["url"]
        if len(rows) > DETAIL_ROWS:
            attributes["additional_blockers"] = len(rows) - DETAIL_ROWS
            attributes["blocker_details"] = _DIAGNOSTICS_HINT
        return attributes


class LastCheckedSensor(PreviewEntity):
    """Use Home Assistant's native local date and time rendering."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(
        self, coordinator: BreakageRadarCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        super().__init__(coordinator, entry, key)
        self._attr_translation_key = key

    @property
    def native_value(self) -> datetime | None:
        stamp = self._preview.get("last_scan")
        return datetime.fromisoformat(stamp) if stamp else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        preview = self._preview
        attrs: dict[str, Any] = {
            "last_full_local_scan": preview.get("last_complete_check") or "Not yet",
        }
        if self._scanning:
            attrs["coverage_state"] = "checking"
            attrs["reason"] = "A local scan is still running."
            return attrs
        if not self.coordinator.last_update_success:
            attrs["reason"] = "The latest index download failed."
            return attrs
        coverage = preview.get("coverage_state")
        if coverage:
            attrs["coverage_state"] = coverage
        if preview.get("full_local_scan"):
            return attrs
        if not preview or coverage == "checking":
            reason = "A local scan is still running."
        elif coverage == "failed":
            reason = "The latest local scan failed. Check Home Assistant logs."
        elif preview.get("index_stale"):
            reason = "The public index is out of date."
        elif coverage == "stale":
            reason = "No current local scan has finished yet. Press Scan now."
        elif coverage == "limited":
            parts = []
            if unchecked := len(preview.get("unchecked_details") or ()):
                parts.append(f"{unchecked} {'component' if unchecked == 1 else 'components'} not fully checked locally")
            if unconfirmed := preview.get("unconfirmed_count", 0):
                parts.append(f"{unconfirmed} unconfirmed {'match' if unconfirmed == 1 else 'matches'}")
            if unsupported := preview.get("unsupported_rule_count", preview.get("unchecked_rules", 0)):
                parts.append(f"{unsupported} unsupported {'rule' if unsupported == 1 else 'rules'}")
            detail = f" ({', '.join(parts)})" if parts else ""
            reason = (
                f"Latest scan had coverage gaps{detail}. "
                "Full local scan only updates when every component is checked locally; see Upgrade preview details."
            )
        else:
            reason = "No full local scan has completed since Radar loaded."
        attrs["reason"] = reason
        return attrs
