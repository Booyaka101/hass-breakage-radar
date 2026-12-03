"""The saved scan is evidence of what was checked, not a compatibility verdict."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.breakage_radar import _sync_comparison_entities, button, sensor
from custom_components.breakage_radar.comparison import compare, snapshot, valid_baseline
from custom_components.breakage_radar.const import DOMAIN
from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
from custom_components.breakage_radar.diagnostics import async_get_config_entry_diagnostics
from custom_components.breakage_radar.entity import radar_unique_id
from custom_components.breakage_radar.sensor import ScanComparisonSensor

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
FOUND = {
    "kind": "integration", "domain": "example", "rule_id": "removed-api",
    "breaks_in": "2026.12", "file": "first.py", "line": 16, "source": "local",
}


@pytest.mark.parametrize("enabled", [False, True])
def test_comparison_controls_and_diagnostics_follow_opt_in(enabled):
    async def run():
        entry = SimpleNamespace(entry_id="test")
        coordinator = BreakageRadarCoordinator(None, comparison_enabled=enabled)
        hass = SimpleNamespace(data={DOMAIN: {entry.entry_id: coordinator}})
        entities = []
        await button.async_setup_entry(hass, entry, entities.extend)
        await sensor.async_setup_entry(hass, entry, entities.extend)
        keys = {entity._attr_translation_key for entity in entities}
        assert {"scan_now", "upgrade_preview"} <= keys
        assert ("save_scan_baseline" in keys) is enabled
        assert ("scan_comparison" in keys) is enabled
        export = await async_get_config_entry_diagnostics(hass, entry)
        assert ("scan_comparison" in export) is enabled

    asyncio.run(run())


def test_opt_out_keeps_registry_settings_and_respects_manual_disable(monkeypatch):
    disabler = er.RegistryEntryDisabler
    entry = SimpleNamespace(entry_id="test")
    sensor_id = "sensor.my_renamed_comparison"
    button_id = "button.my_renamed_baseline"
    records = {
        sensor_id: SimpleNamespace(disabled_by=None, device_id="device", name="Before and after"),
        button_id: SimpleNamespace(disabled_by=disabler.USER, device_id=None),
    }
    device = SimpleNamespace(disabled=False)
    registry = Mock()
    ids = {
        ("sensor", DOMAIN, radar_unique_id(entry, "scan_comparison")): sensor_id,
        ("button", DOMAIN, radar_unique_id(entry, "save_scan_baseline")): button_id,
    }
    registry.async_get_entity_id.side_effect = lambda platform, domain, key: ids.get((platform, domain, key))
    registry.async_get.side_effect = records.get
    registry.async_update_entity.side_effect = lambda entity_id, **changes: vars(records[entity_id]).update(changes)
    monkeypatch.setattr(er, "async_get", lambda hass: registry)
    monkeypatch.setattr(dr, "async_get", lambda hass: SimpleNamespace(async_get=lambda _: device))

    _sync_comparison_entities(None, entry, enabled=False)
    assert records[sensor_id].disabled_by == disabler.INTEGRATION
    _sync_comparison_entities(None, entry, enabled=True)
    assert records[sensor_id].disabled_by is None
    assert records[sensor_id].name == "Before and after"
    assert records[button_id].disabled_by == disabler.USER
    registry.async_remove.assert_not_called()

    _sync_comparison_entities(None, entry, enabled=False)
    device.disabled = True
    _sync_comparison_entities(None, entry, enabled=True)
    assert records[sensor_id].disabled_by == disabler.DEVICE


def report(findings=(), *, before=False, unchecked=()):
    return {
        "index_generated_utc": (NOW - timedelta(hours=1)).isoformat(),
        "upgrade_preview": {
            "target_release": "2026.12",
            "coverage_state": "limited" if unchecked else "complete",
            "next_step": "recheck_after_updates",
            "last_scan": (NOW - timedelta(minutes=15) if before else NOW).isoformat(),
            "unchecked_details": [{"kind": kind, "name": name} for kind, name in unchecked],
        },
        "scan_coverage": {
            "integrations": {"components": {"example": {}, "other": {}}},
            "cards": {"components": {"minified": {}}},
        },
        "details": list(findings),
        "details_truncated": False,
        "total_findings": len(findings),
    }


def test_line_moves_and_duplicate_calls_are_not_missing_findings():
    baseline = snapshot(report([FOUND, {**FOUND, "line": 27}], before=True), "rules", ())
    moved = {**FOUND, "file": "moved.py", "line": 98}
    result = compare(baseline, snapshot(report([moved]), "rules", ()), NOW)
    assert len(result["still_reported"]) == 1
    assert result["not_found"] == result["new"] == []


@pytest.mark.parametrize("other", [[], [FOUND]])
def test_unconfirmed_local_evidence_does_not_prove_a_change(other):
    before = snapshot(report(other, before=True), "rules", ())
    ambiguous = {**FOUND, "uncertainty": "Unresolved receiver"}
    after = snapshot(report([ambiguous]), "rules", ())
    assert valid_baseline(after)
    result = compare(before, after, NOW)
    assert result["status"] == "comparison_limited"
    assert not any(result[group] for group in ("new", "not_found", "still_reported"))
    assert result["unverified"][0]["current_evidence"] == "unconfirmed"


def test_local_rule_absence_and_new_findings_can_be_reported_independently():
    unrelated_gap = [("cards", "minified")]
    baseline = snapshot(report([FOUND], before=True, unchecked=unrelated_gap), "rules", ())
    new = {**FOUND, "domain": "other", "rule_id": "different-api"}
    current = snapshot(report([new], unchecked=unrelated_gap), "rules", ())
    result = compare(baseline, current, NOW)
    assert result["status"] == "comparison_limited"
    assert [row["rule"] for row in result["not_found"]] == ["removed-api"]
    assert [row["rule"] for row in result["new"]] == ["different-api"]
    assert result["unverified"] == []


@pytest.mark.parametrize("cause", ["target", "rules", "inventory", "ignored", "failed", "stale_index", "truncated"])
def test_changed_scope_or_unavailable_evidence_cannot_verify_absence(cause):
    baseline = snapshot(report([FOUND], before=True), "rules", ())
    input_report = report()
    current = snapshot(input_report, "rules", ())
    if cause == "target":
        current["target"] = "2027.1"
    elif cause == "rules":
        current["rules"] = "new-rules"
    elif cause == "inventory":
        current["inventory"]["integration"].remove("other")
    elif cause == "ignored":
        current["ignored"] = ["other"]
    elif cause == "failed":
        input_report["upgrade_preview"]["coverage_state"] = "failed"
        current = snapshot(input_report, "rules", ())
    elif cause == "stale_index":
        current["index"] = (NOW - timedelta(days=4)).isoformat()
    else:
        input_report["details_truncated"] = True
        current = snapshot(input_report, "rules", ())
    result = compare(baseline, current, NOW)
    assert result["status"] == "recheck_unavailable"
    assert result["not_found"] == []
    assert [row["rule"] for row in result["unverified"]] == ["removed-api"]
    assert result["unverified"][0]["baseline_evidence"] == "local"
    assert result["unverified"][0]["current_evidence"] == "not_compared"


@pytest.mark.parametrize("gap", ["old", "new", "index"])
def test_absence_needs_two_local_checks_for_that_component(gap):
    unchecked = [("integrations", "example")]
    found = {**FOUND, "source": "index" if gap == "index" else "local"}
    before = report([found], before=True, unchecked=unchecked if gap == "old" else [])
    after = report(unchecked=unchecked if gap == "new" else [])
    result = compare(snapshot(before, "rules", ()), snapshot(after, "rules", ()), NOW)
    assert result["status"] == "comparison_limited"
    assert result["not_found"] == []
    assert [row["rule"] for row in result["unverified"]] == ["removed-api"]


def test_later_removals_are_out_of_scope_and_saved_payload_is_validated():
    later = {**FOUND, "rule_id": "later", "breaks_in": "2027.1"}
    unscheduled = {**FOUND, "rule_id": "unscheduled", "breaks_in": ""}
    saved = snapshot(report([later, unscheduled, FOUND]), "rules", ())
    assert valid_baseline(saved)
    assert {row[2] for row in saved["findings"]} == {"removed-api", "unscheduled"}
    assert compare(saved, saved, NOW)["status"] == "scan_again"
    pending = compare(saved, None, NOW, pending=True)
    assert pending["status"] == "rechecking"
    assert pending["unverified"] == []
    corrupt = deepcopy(saved)
    corrupt["findings"][0][0] = "unknown"
    assert not valid_baseline(corrupt)
    assert not valid_baseline({**saved, "scan": "2026-12-03"})


def test_save_requires_fresh_evidence_and_does_not_overwrite_on_failed_check():
    async def run():
        coordinator = BreakageRadarCoordinator(SimpleNamespace(is_stopping=False))
        store = coordinator._baseline_store = AsyncMock()
        coordinator.async_update_listeners = Mock()
        now = datetime.now(UTC).isoformat()
        data = report([FOUND])
        data["index_generated_utc"] = data["upgrade_preview"]["last_scan"] = now
        candidate = coordinator._comparison_snapshot = snapshot(data, "rules", ())
        store.async_load.return_value = candidate
        assert coordinator.can_save_baseline
        await coordinator.async_save_baseline()
        store.async_save.assert_awaited_once_with(candidate)
        assert coordinator.scan_comparison["status"] == "scan_again"
        coordinator.last_update_success = False
        assert not coordinator.can_save_baseline
        with pytest.raises(HomeAssistantError):
            await coordinator.async_save_baseline()
        assert coordinator._baseline == candidate
        comparison = coordinator.scan_comparison
        assert comparison["status"] == "recheck_unavailable"
        assert "download failed" in comparison["reason"]

    asyncio.run(run())


def test_failed_persistence_keeps_existing_baseline():
    async def run():
        coordinator = BreakageRadarCoordinator(SimpleNamespace(is_stopping=False))
        store = coordinator._baseline_store = AsyncMock()
        coordinator.async_update_listeners = Mock()
        now = datetime.now(UTC).isoformat()
        before = snapshot(report([FOUND], before=True), "rules", ())
        data = report()
        data["index_generated_utc"] = data["upgrade_preview"]["last_scan"] = now
        coordinator._baseline = before
        coordinator._comparison_snapshot = snapshot(data, "rules", ())
        store.async_load.return_value = before
        with pytest.raises(HomeAssistantError, match="Could not save"):
            await coordinator.async_save_baseline()
        assert coordinator._baseline == before
        coordinator.async_update_listeners.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("before", "after", "baseline_evidence", "current_evidence"),
    [
        ("local", "index", "local", "public_index"),
        ("index", "local", "public_index", "local"),
        ("index", "index", "public_index", "public_index"),
        (None, "index", "not_reported", "public_index"),
        ("index", None, "public_index", "not_reported"),
    ],
)
def test_public_index_evidence_never_counts_as_a_local_result(before, after, baseline_evidence, current_evidence):
    def for_source(source):
        return [{**FOUND, "source": source}] if source else []

    baseline = snapshot(report(for_source(before), before=True), "rules", ())
    current = snapshot(report(for_source(after)), "rules", ())
    result = compare(baseline, current, NOW)
    assert result["status"] == "comparison_limited"
    assert result["still_reported"] == result["not_found"] == result["new"] == []
    [row] = result["unverified"]
    assert "public index" in row["reason"].lower()
    assert row["baseline_evidence"] == baseline_evidence
    assert row["current_evidence"] == current_evidence


def test_native_details_explain_gaps_and_point_to_overflow():
    rows = [
        {
            "kind": "card", "name": f"card-{i}", "rule": "api",
            "baseline_evidence": "local", "current_evidence": "public_index",
        }
        for i in range(6)
    ]
    coordinator = SimpleNamespace(scan_comparison={"status": "comparison_limited", "unverified": rows})
    sensor = ScanComparisonSensor(coordinator, None, "scan_comparison")
    attrs = sensor.extra_state_attributes
    assert sensor.native_value == "comparison_limited"
    assert "card-0 (card): api (saved: local; latest: public index)" in attrs["unverified"]
    assert "card-4" not in attrs["unverified"]
    assert "2 more" in attrs["unverified"]
    assert "Download diagnostics" in attrs["comparison_details"]
    rows.pop()
    rows.pop()
    assert "comparison_details" not in sensor.extra_state_attributes


def test_empty_comparison_points_to_coverage_without_claiming_compatibility():
    gaps = [("cards", "minified")]
    baseline = snapshot(report(before=True, unchecked=gaps), "rules", ())
    current = snapshot(report(unchecked=gaps), "rules", ())
    result = compare(baseline, current, NOW)
    sensor = ScanComparisonSensor(SimpleNamespace(scan_comparison=result), None, "scan_comparison")
    assert sensor.native_value == "comparison_limited"
    assert sensor.extra_state_attributes["summary"] == (
        "Neither scan reported findings for this target. See Upgrade Preview for coverage."
    )


def test_unreadable_store_does_not_enable_overwriting_it(monkeypatch):
    store = AsyncMock()
    store.async_load.side_effect = HomeAssistantError("Cannot open baseline")
    monkeypatch.setattr("custom_components.breakage_radar.coordinator.baseline_store", lambda *_: store)

    async def run():
        coordinator = BreakageRadarCoordinator(None)
        await coordinator.async_load_baseline("fixture")
        assert not coordinator.can_save_baseline
        result = coordinator.scan_comparison
        assert result["status"] == "storage_unavailable"
        assert "could not read the saved baseline" in result["reason"]

    asyncio.run(run())
