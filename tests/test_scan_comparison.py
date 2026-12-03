"""The saved scan is evidence of what was checked, not a compatibility verdict."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.breakage_radar.comparison import compare, snapshot, valid_baseline
from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
FOUND = {
    "kind": "integration", "domain": "example", "rule_id": "removed-api",
    "breaks_in": "2026.12", "file": "first.py", "line": 16, "source": "local",
}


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
        coordinator = BreakageRadarCoordinator(None)
        store = coordinator._baseline_store = AsyncMock()
        coordinator.async_update_listeners = Mock()
        now = datetime.now(UTC).isoformat()
        data = report([FOUND])
        data["index_generated_utc"] = data["upgrade_preview"]["last_scan"] = now
        candidate = coordinator._comparison_snapshot = snapshot(data, "rules", ())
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


def test_unreadable_store_does_not_enable_overwriting_it(monkeypatch):
    store = AsyncMock()
    store.async_load.side_effect = HomeAssistantError("Cannot open baseline")
    monkeypatch.setattr("custom_components.breakage_radar.coordinator.baseline_store", lambda *_: store)

    async def run():
        coordinator = BreakageRadarCoordinator(None)
        await coordinator.async_load_baseline("fixture")
        assert not coordinator.can_save_baseline
        assert coordinator.scan_comparison["status"] == "no_baseline"

    asyncio.run(run())
