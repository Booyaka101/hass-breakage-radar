import json
from types import SimpleNamespace

import pytest

from custom_components.breakage_radar.preview import DETAIL_ROWS
from custom_components.breakage_radar.sensor import (
    LastCheckedSensor,
    PreviewDetailSensor,
    PreviewNextStepSensor,
    UpgradePreviewSensor,
)


def preview_sensor(cls, preview, *, index_available=True, key="preview"):
    coordinator = SimpleNamespace(
        last_update_success=index_available, data={"upgrade_preview": preview},
    )
    return cls(coordinator, SimpleNamespace(entry_id="test"), key)


def coverage_row(name, kind="cards"):
    return {"kind": kind, "name": name, "index_match": "none", "reason": "No source"}


@pytest.mark.parametrize("overflow", [0, 2])
def test_coverage_diagnostics_hint_only_appears_when_rows_are_omitted(overflow):
    rows = [coverage_row(f"card-{i}") for i in range(DETAIL_ROWS + overflow)]
    sensor = preview_sensor(UpgradePreviewSensor, {"unchecked_details": rows})
    attrs = sensor.extra_state_attributes
    assert sum(key.startswith("unchecked_") for key in attrs) == DETAIL_ROWS
    assert attrs.get("additional_unchecked") == (overflow or None)
    assert ("Download diagnostics" in attrs.get("coverage_details", "")) == bool(overflow)


def test_coverage_summary_clarifies_public_index_only_is_not_checked_locally():
    rows = [coverage_row(f"card-{i}") for i in range(17)]
    sensor = preview_sensor(
        UpgradePreviewSensor,
        {
            "coverage_state": "limited",
            "coverage_counts": {
                "locally_checked": 35,
                "partial_local": 4,
                "public_index_only": 9,
                "not_checked": 4,
            },
            "unchecked_details": rows,
        },
    )
    attrs = sensor.extra_state_attributes
    assert attrs["coverage_summary"] == (
        "35 checked locally · 4 partially checked · "
        "9 public index only (not checked locally) · 4 not checked"
    )
    assert sum(key.startswith("unchecked_") for key in attrs) == DETAIL_ROWS
    assert attrs["additional_unchecked"] == 17 - DETAIL_ROWS


def test_next_step_keeps_state_key_and_translates_label(repo_root):
    step = "review_unchecked_files"
    sensor = preview_sensor(PreviewNextStepSensor, {"next_step": step})
    assert sensor.native_value == step
    assert step in sensor._attr_options
    component = repo_root / "custom_components/breakage_radar"
    for name in ("strings.json", "translations/en.json"):
        sensors = json.loads((component / name).read_text(encoding="utf-8"))["entity"]["sensor"]
        assert sensors["next_step"]["state"][step] == "See what wasn't checked in Preview details"
        attrs = sensors["upgrade_preview"]["state_attributes"]
        assert attrs["coverage_details"]["name"] == "Where to find the full list"
        assert {"plan_review", "plan_test", "plan_recheck"} <= attrs.keys()
        assert sensors["what_needs_attention"]["state_attributes"]["blocker_details"] == attrs["coverage_details"]


@pytest.mark.parametrize("overflow", [0, 2])
def test_blocker_overflow_points_to_the_full_diagnostics(overflow):
    rows = [
        {"kind": "integration", "name": f"fixture-{i}", "deadline": "2026.12",
         "installed_version": "1.0", "scanned_version": "1.0", "source": "local",
         "evidence": "No verified fix.", "url": ""}
        for i in range(DETAIL_ROWS + overflow)
    ]
    sensor = preview_sensor(PreviewDetailSensor, {
        "status": "action_needed", "blocker_count": len(rows), "blocker_details": rows,
    }, key="what_needs_attention")
    attrs = sensor.extra_state_attributes
    assert sensor.native_value == str(len(rows))
    assert sum(f"blocker_{i}" in attrs for i in range(1, len(rows) + 1)) == DETAIL_ROWS
    assert attrs.get("additional_blockers") == (overflow or None)
    assert ("Download diagnostics" in attrs.get("blocker_details", "")) == bool(overflow)


def test_checklist_separates_blockers_from_manual_tests_and_bounds_both():
    blockers = [
        {"kind": "integration", "name": "first", "deadline": "2026.9"},
        {"kind": "card", "name": "second", "deadline": "2026.10"},
        *[{"kind": "integration", "name": f"other-{i}", "deadline": "2026.12"} for i in range(3)],
    ]
    sensor = preview_sensor(UpgradePreviewSensor, {
        "target_release": "2026.12",
        "status": "action_needed_incomplete",
        "coverage_state": "limited",
        "blocker_details": blockers,
        "unchecked_details": [
            coverage_row("unchecked-integration", "integrations"),
            *[coverage_row(f"folder-{i}") for i in range(4)],
            {**coverage_row("index-match"), "index_match": "name_only"},
            {**coverage_row("local-bundle"), "has_local_source": True},
        ],
    })
    attrs = sensor.extra_state_attributes
    assert sensor.native_value == "action_needed_incomplete"
    assert attrs["plan_review"] == (
        "first (HA 2026.9) · second (card, HA 2026.10) · other-0 (HA 2026.12) · other-1 (HA 2026.12) · 1 more"
    )
    assert attrs["plan_test"] == "local-bundle · index-match · folder-0 · folder-1 · 2 more"
    assert attrs["unchecked_2"].startswith("folder-0")
    assert "Scan now" in attrs["plan_recheck"]


@pytest.mark.parametrize(("target", "coverage", "step", "available", "rows", "shown"), [
    ("2026.12", "limited", "review_unchecked_files", True, [coverage_row("card")], True),
    ("2026.12", "limited", "review_unchecked_files", True, [coverage_row("only", "integrations")], False),
    ("2026.12", "complete", "recheck_after_updates", True, [], False),
    ("2026.12", "stale", "rescan", True, [coverage_row("old")], False),
    ("2026.12", "failed", "check_logs", True, [coverage_row("old")], False),
    ("2026.12", "checking", "wait_for_scan", True, [coverage_row("old")], False),
    ("2026.12", "limited", "inventory_changed", True, [coverage_row("old")], False),
    ("2026.12", "limited", "review_unchecked_files", False, [coverage_row("old")], False),
    (None, "limited", "choose_target", True, [coverage_row("card")], False),
])
def test_checklist_requires_current_actionable_evidence(target, coverage, step, available, rows, shown):
    sensor = preview_sensor(UpgradePreviewSensor, {
        "target_release": target,
        "coverage_state": coverage,
        "next_step": step,
        "unchecked_details": rows,
    }, index_available=available)
    assert {key for key in sensor.extra_state_attributes if key.startswith("plan_")} == (
        {"plan_test", "plan_recheck"} if shown else set()
    )


@pytest.mark.parametrize(("preview", "index_available", "expected"), [
    ({"full_local_scan": True, "coverage_state": "complete"}, True, None),
    ({"coverage_state": "checking"}, True, "still running"),
    ({"coverage_state": "failed"}, True, "failed"),
    ({"coverage_state": "stale", "index_stale": True}, True, "out of date"),
    ({"coverage_state": "stale", "index_stale": False}, True, "Scan now"),
    (
        {
            "coverage_state": "limited",
            "unchecked_details": [coverage_row("card-a"), coverage_row("card-b")],
            "unconfirmed_count": 1,
            "unsupported_rule_count": 1,
        },
        True,
        "2 components not fully checked locally, 1 unconfirmed match, 1 unsupported rule",
    ),
    ({"coverage_state": "complete"}, False, "index download failed"),
])
def test_last_checked_explains_full_local_scan_status(preview, index_available, expected):
    sensor = preview_sensor(
        LastCheckedSensor, preview, index_available=index_available, key="last_checked",
    )
    attrs = sensor.extra_state_attributes
    assert attrs["last_full_local_scan"] == "Not yet"
    if expected is None:
        assert "reason" not in attrs
    else:
        assert expected in attrs["reason"]


def test_last_checked_attributes_and_binary_sensor_are_translated(repo_root):
    component = repo_root / "custom_components/breakage_radar"
    for name in ("strings.json", "translations/en.json"):
        entity = json.loads((component / name).read_text(encoding="utf-8"))["entity"]
        attrs = entity["sensor"]["last_checked"]["state_attributes"]
        assert attrs["last_full_local_scan"]["name"]
        assert attrs["coverage_state"]["name"]
        assert attrs["reason"]["name"]
        assert "last_complete_check" not in entity["sensor"]
        assert entity["binary_sensor"]["scan_in_progress"]["name"]
        assert entity["binary_sensor"]["upgrade_blockers"]["name"]


def test_scan_in_progress_feedback_across_entities():
    import asyncio

    from homeassistant.const import Platform

    from custom_components.breakage_radar import PLATFORMS
    from custom_components.breakage_radar.binary_sensor import (
        ScanInProgressBinarySensor,
        UpgradeBlockersBinarySensor,
    )
    from custom_components.breakage_radar.binary_sensor import (
        async_setup_entry as setup_binary_sensor,
    )
    from custom_components.breakage_radar.button import ScanNowButton
    from custom_components.breakage_radar.const import DOMAIN

    assert Platform.BINARY_SENSOR in PLATFORMS
    entry = SimpleNamespace(entry_id="test")
    coordinator = SimpleNamespace(
        last_update_success=True,
        is_scanning=True,
        data={
            "upgrade_preview": {
                "target_release": "2027.5",
                "status": "no_known_blockers",
                "next_step": "recheck_after_updates",
                "coverage_state": "complete",
                "full_local_scan": True,
                "last_complete_check": "2026-12-03T12:00:00+00:00",
                "blocker_count": 0,
            },
        },
    )
    added = []
    hass = SimpleNamespace(data={DOMAIN: {"test": coordinator}})
    asyncio.run(setup_binary_sensor(hass, entry, added.extend))
    assert len(added) == 2
    assert isinstance(added[0], ScanInProgressBinarySensor)
    assert isinstance(added[1], UpgradeBlockersBinarySensor)
    binary = added[0]
    blockers_binary = added[1]
    assert blockers_binary.entity_id == "binary_sensor.breakage_radar_upgrade_blockers"
    button = ScanNowButton(coordinator, entry, "scan_now")
    preview = UpgradePreviewSensor(coordinator, entry, "upgrade_preview")
    detail = PreviewDetailSensor(coordinator, entry, "what_needs_attention")
    step = PreviewNextStepSensor(coordinator, entry, "next_step")
    checked = LastCheckedSensor(coordinator, entry, "last_checked")

    assert binary.available is True
    assert binary.is_on is True
    assert blockers_binary.available is False
    assert button.available is False
    assert preview.native_value == "scanning"
    assert preview.extra_state_attributes == {"target_release": "2027.5", "coverage_state": "checking"}
    assert detail.native_value is None
    assert step.native_value == "wait_for_scan"
    assert "still running" in checked.extra_state_attributes["reason"]

    coordinator.is_scanning = False
    assert binary.is_on is False
    assert blockers_binary.available is True
    assert blockers_binary.is_on is False
    assert button.available is True
    assert preview.native_value == "no_known_blockers"
    assert detail.native_value == "0"
    assert step.native_value == "recheck_after_updates"
    assert checked.extra_state_attributes == {
        "last_full_local_scan": "2026-12-03T12:00:00+00:00",
        "coverage_state": "complete",
    }

    coordinator.last_update_success = False
    assert binary.available is True
    assert blockers_binary.available is False
    assert button.available is True
    assert preview.native_value == "index_unavailable"
    assert detail.native_value is None
    assert step.native_value == "retry_download"


@pytest.mark.parametrize(
    ("preview", "expected_available", "expected_on"),
    [
        ({"status": "action_needed", "blocker_count": 2, "full_local_scan": True, "coverage_state": "complete"}, True, True),
        ({"status": "action_needed_incomplete", "blocker_count": 1, "full_local_scan": False, "coverage_state": "limited"}, True, True),
        ({"status": "no_known_blockers", "blocker_count": 0, "full_local_scan": True, "coverage_state": "complete"}, True, False),
        ({"status": "no_blockers_limited", "blocker_count": 0, "full_local_scan": False, "coverage_state": "limited"}, True, None),
        ({"status": "incomplete", "blocker_count": 0, "full_local_scan": False, "coverage_state": "limited"}, True, None),
        ({"status": "incomplete", "blocker_count": 0, "full_local_scan": False, "coverage_state": "failed"}, False, None),
        ({"status": "index_stale", "blocker_count": 1, "full_local_scan": False, "coverage_state": "stale"}, False, True),
        ({"status": "index_stale", "blocker_count": 0, "full_local_scan": False, "coverage_state": "stale"}, False, None),
        ({"status": "scanning", "blocker_count": 0, "full_local_scan": False, "coverage_state": "checking"}, False, None),
    ],
)
def test_upgrade_blockers_binary_sensor_guardrail(preview, expected_available, expected_on):
    from custom_components.breakage_radar.binary_sensor import UpgradeBlockersBinarySensor

    coordinator = SimpleNamespace(
        last_update_success=True,
        is_scanning=False,
        data={"upgrade_preview": preview},
    )
    sensor = UpgradeBlockersBinarySensor(coordinator, SimpleNamespace(entry_id="test"))
    assert sensor.available is expected_available
    assert sensor.is_on is expected_on


def test_upgrade_blockers_binary_sensor_unavailable_on_scanning_or_download_failure():
    from custom_components.breakage_radar.binary_sensor import UpgradeBlockersBinarySensor

    limited_preview = {
        "status": "no_blockers_limited",
        "blocker_count": 0,
        "full_local_scan": False,
        "coverage_state": "limited",
    }
    coordinator = SimpleNamespace(
        last_update_success=True,
        is_scanning=False,
        data={"upgrade_preview": limited_preview},
    )
    sensor = UpgradeBlockersBinarySensor(coordinator, SimpleNamespace(entry_id="test"))
    assert sensor.available is True
    assert sensor.is_on is None
    assert sensor.extra_state_attributes["coverage_state"] == "limited"

    coordinator.is_scanning = True
    assert sensor.available is False

    coordinator.is_scanning = False
    coordinator.last_update_success = False
    assert sensor.available is False


def test_setup_removes_retired_last_complete_check_entity(monkeypatch):
    from homeassistant.helpers import entity_registry as er

    from custom_components.breakage_radar import _remove_retired_entities
    from custom_components.breakage_radar.entity import radar_unique_id

    removed = []
    entry = SimpleNamespace(entry_id="entry-1")
    expected_uid = radar_unique_id(entry, "last_complete_check")

    class FakeRegistry:
        def async_get_entity_id(self, platform, domain, unique_id):
            if platform == "sensor" and unique_id == expected_uid:
                return "sensor.breakage_radar_last_full_local_scan"
            return None

        def async_remove(self, entity_id):
            removed.append(entity_id)

    monkeypatch.setattr(er, "async_get", lambda hass: FakeRegistry())
    _remove_retired_entities(SimpleNamespace(), entry)
    assert removed == ["sensor.breakage_radar_last_full_local_scan"]


def test_upgrade_preview_sensor_dedupes_hash_mismatch_and_keeps_advice():
    from custom_components.breakage_radar.sensor import UpgradePreviewSensor

    long_reason = (
        "4/8 files checked. 4 extra minified bundles not in the GitHub release "
        "(leaflet.js.gz, leaflet.toolbar.min.js); remove leftover files or reinstall the card. "
        "Public index hash mismatch (local files differ)"
    )
    rows = [
        {
            "kind": "cards",
            "name": "weather-radar-card",
            "state": "partial_local",
            "reason": long_reason,
            "index_match": "hash_mismatch",
        }
    ]
    sensor = preview_sensor(UpgradePreviewSensor, {"unchecked_details": rows})
    attrs = sensor.extra_state_attributes
    val = attrs["unchecked_1"]
    assert "remove leftover files or reinstall the card" in val
    assert val.lower().count("hash mismatch") == 1
    assert "Installed files do not match the public index hash." not in val
