"""The coordinator's update flow, issue #1 in particular.

Setup waits on the first update, so the first update must never wait on the
local scan. These drive the real BreakageRadarCoordinator with a fake hass
that records what was scheduled where.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.breakage_radar.button import ScanNowButton
from custom_components.breakage_radar.const import DOMAIN, ISSUE_ID
from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
from custom_components.breakage_radar.repairs import async_sync_issue


class FakeConfig:
    def __init__(self, components_dir):
        self._dir = str(components_dir)

    def path(self, *parts):
        # The real hass.config.path resolves relative to the config dir; here
        # only custom_components exists, so www/community resolves to a path
        # that does not, the way a box with no cards installed looks.
        if parts and parts[0] == "custom_components":
            return self._dir
        return self._dir + "-" + "-".join(p.replace("/", "-") for p in parts)


class FakeHass:
    """Just enough hass: an executor and a background task queue."""

    def __init__(self, components_dir):
        self.config = FakeConfig(components_dir)
        self.background_tasks = []

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_background_task(self, coro, name=None):
        self.background_tasks.append(coro)
        return coro


@pytest.fixture
def coordinator(tmp_path, fixtures_dir, sample_index):
    """A coordinator over a tmp custom_components with the true-positive
    fixture installed, index fetch stubbed out."""
    components = tmp_path / "custom_components"
    source = fixtures_dir / "true_positive" / "custom_components" / "fixture_tracker"
    shutil.copytree(source, components / "fixture_tracker")
    (components / "fixture_tracker" / "manifest.json").write_text(
        json.dumps({"domain": "fixture_tracker", "version": "0.1.0"}),
        encoding="utf-8",
    )

    coordinator = BreakageRadarCoordinator(FakeHass(components))

    async def fake_fetch():
        return sample_index

    coordinator._fetch_index = fake_fetch
    return coordinator


def test_first_update_does_not_wait_for_the_scan(coordinator, monkeypatch):
    """The bug behind issue #1: the scan ran inside the first update, so
    config entry setup sat waiting on it and got cancelled."""
    scanned = []
    monkeypatch.setattr(
        coordinator,
        "_scan_local",
        lambda *args: scanned.append(args) or None,
    )

    report = asyncio.run(coordinator._async_update_data())

    # The update finished without the scan having run...
    assert scanned == []
    # ...but scheduled it in the background,
    assert len(coordinator.hass.background_tasks) == 1
    # and still produced a usable index-based report meanwhile.
    assert report["affected_domains"] == []
    assert report["details"][0]["source"] == "index"
    assert report["local_scan_enabled"] is False
    assert report["upgrade_preview"]["status"] == "scanning"
    for task in coordinator.hass.background_tasks:
        task.close()


def test_background_scan_publishes_local_results(coordinator):
    async def run():
        await coordinator._async_update_data()
        for task in coordinator.hass.background_tasks:
            await task

    asyncio.run(run())

    report = coordinator.data
    assert report["local_scan_enabled"] is True
    assert report["details"][0]["source"] == "local"
    assert report["details"][0]["line"] == 12
    assert report["files_scanned"] == 1


def test_scan_button_rechecks_installed_update(coordinator, monkeypatch, sample_index):
    coordinator.preview_target = "2027.5"
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    tracker = coordinator.hass.config.path("custom_components") + "/fixture_tracker"

    async def refresh():
        pending = await coordinator._async_update_data()
        assert pending["upgrade_preview"]["status"] == "scanning"
        await coordinator.hass.background_tasks.pop()

    monkeypatch.setattr(coordinator, "async_request_refresh", refresh, raising=False)

    async def run():
        await refresh()
        first = coordinator.data["upgrade_preview"]
        assert first["status"] == "action_needed"
        await ScanNowButton(coordinator, SimpleNamespace(entry_id="test"), "scan_now").async_press()
        assert coordinator._local_scan["cached_domains"] == 1
        assert coordinator._comparison_snapshot is None
        coordinator.comparison_enabled = True
        await ScanNowButton(coordinator, SimpleNamespace(entry_id="test"), "scan_now").async_press()
        coordinator._baseline = coordinator._comparison_snapshot
        await refresh()
        assert coordinator._local_scan["cached_domains"] == 1
        assert coordinator.scan_comparison["status"] == "recheck_unavailable"
        assert "cached" in coordinator.scan_comparison["reason"]
        await ScanNowButton(coordinator, SimpleNamespace(entry_id="test"), "scan_now").async_press()
        assert coordinator._local_scan["cached_domains"] == 0
        assert coordinator.scan_comparison["still_reported"]
        path = Path(tracker)
        (path / "device_tracker.py").write_text("VALUE = 1\n", encoding="utf-8")
        (path / "manifest.json").write_text(
            json.dumps({"domain": "fixture_tracker", "version": "0.2.0"}),
            encoding="utf-8",
        )
        await ScanNowButton(coordinator, SimpleNamespace(entry_id="test"), "scan_now").async_press()
        updated = coordinator.data["upgrade_preview"]
        assert updated["status"] == "no_known_blockers"
        assert updated["last_scan"] > first["last_scan"]
        assert coordinator.data["affected_count"] == 0

    asyncio.run(run())


@pytest.mark.parametrize(("deadline", "status", "missing"), [
    ("2027.5", "incomplete", 1),
    ("2027.6", "no_known_blockers", 0),
    ("TBD", "incomplete", 1),
])
def test_preview_discloses_unsupported_rules(coordinator, sample_index, deadline, status, missing):
    coordinator.preview_target = "2027.5"
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["integrations"] = []
    sample_index["rules"].append({
        "id": "future-matcher", "kind": "call", "symbol": "example",
        "breaks_in": deadline, "matchable": True, "match": {"type": "future_matcher"},
    })
    path = Path(coordinator.hass.config.path("custom_components"))
    (path / "fixture_tracker" / "device_tracker.py").write_text("VALUE = 1\n", encoding="utf-8")

    async def run():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()

    asyncio.run(run())
    preview = coordinator.data["upgrade_preview"]
    assert preview["status"] == status
    assert preview["unchecked_rules"] == missing


def test_partial_local_hit_does_not_hide_a_different_index_match(coordinator, sample_index):
    coordinator.preview_target = "2027.5"
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["rules"].append({
        "id": "earlier", "kind": "call", "symbol": "earlier_api", "breaks_in": "2027.4",
        "matchable": True, "match": {"type": "call", "names": ["earlier_api"]},
    })
    sample_index["rules"][0]["breaks_in"] = "2027.6"
    sample_index["integrations"][0]["findings"] = [
        {"rule_id": "earlier", "breaks_in": "2027.4", "file": "unreadable.py", "line": 1},
        {**sample_index["integrations"][0]["findings"][0], "breaks_in": "2027.6"},
    ]
    path = Path(coordinator.hass.config.path("custom_components")) / "fixture_tracker"
    unreadable = path / "unreadable.py"
    unreadable.write_text("def incomplete(\n", encoding="utf-8")

    async def refresh():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()

    async def run():
        await refresh()
        report = coordinator.data
        assert report["upgrade_preview"]["status"] == "incomplete"
        assert report["upgrade_preview"]["unconfirmed_count"] == 1
        assert [(d["breaks_in"], d["source"]) for d in report["details"]] == [
            ("2027.6", "local"), ("2027.4", "index"),
        ]

        unreadable.write_text("VALUE = 1\n", encoding="utf-8")
        await refresh()
        report = coordinator.data
        assert report["upgrade_preview"]["status"] == "no_known_blockers"
        assert [(d["breaks_in"], d["source"]) for d in report["details"]] == [
            ("2027.6", "local"),
        ]

    asyncio.run(run())


@pytest.mark.parametrize("index_age_days", [0, 5])
def test_discovery_disagreement_cannot_clear_a_repair(
    coordinator, sample_index, monkeypatch, index_age_days,
):
    from homeassistant.helpers import issue_registry as ir

    if not hasattr(ir, "created"):
        pytest.skip("requires the lightweight issue registry")
    ir.created.clear()
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    components = Path(coordinator.hass.config.path("custom_components"))
    key = (DOMAIN, ISSUE_ID)

    async def refresh():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        async_sync_issue(None, coordinator.data)

    async def run():
        await refresh()
        assert key in ir.created
        sample_index["generated_utc"] = (datetime.now(UTC) - timedelta(days=index_age_days)).isoformat()
        with monkeypatch.context() as patch:
            patch.setattr("custom_components.breakage_radar.coordinator.discover_installed", lambda _: {})
            await refresh()
        expected_status = "index_stale" if index_age_days else "incomplete"
        assert coordinator.data["upgrade_preview"]["status"] == expected_status
        assert "Not yet rechecked" in ir.created[key]["translation_placeholders"]["resolution_summary"]
        shutil.rmtree(components / "fixture_tracker")
        await refresh()
        assert key not in ir.created

    asyncio.run(run())


@pytest.mark.parametrize(("running", "issue_id", "note_field"), [
    ("2026.11", ISSUE_ID, "resolution_summary"),
    ("2027.5", "broken_now_fixture_tracker", "where"),
])
def test_partial_recheck_keeps_repair_until_that_component_is_verified(
    coordinator, sample_index, monkeypatch, running, issue_id, note_field,
):
    from homeassistant import const
    from homeassistant.helpers import issue_registry as ir

    if not hasattr(ir, "created"):
        pytest.skip("requires the lightweight issue registry")
    ir.created.clear()
    monkeypatch.setattr(const, "__version__", running, raising=False)
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["integrations"] = []
    path = Path(coordinator.hass.config.path("custom_components"))
    source = path / "fixture_tracker" / "device_tracker.py"
    key = (DOMAIN, issue_id)

    async def refresh():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        async_sync_issue(None, coordinator.data)

    async def run():
        await refresh()
        assert key in ir.created

        source.write_text("def incomplete(\n", encoding="utf-8")
        for _ in range(2):
            await refresh()
            assert ir.created[key]["translation_placeholders"][note_field].count("Not yet rechecked") == 1

        source.write_text("VALUE = 1\n", encoding="utf-8")
        unrelated = path / "other"
        unrelated.mkdir()
        (unrelated / "__init__.py").write_text("def incomplete(\n", encoding="utf-8")
        await refresh()
        assert coordinator.data["upgrade_preview"]["status"] == "no_blockers_limited"
        assert key not in ir.created

    asyncio.run(run())


@pytest.mark.parametrize(("bundle_name", "files_checked"), [
    ("card.min.js", 0),
    ("card.js.gz", 0),
    ("card.js.gz", 1),
])
def test_unverified_card_bundle_does_not_clear_repair(
    coordinator, sample_index, repo_root, fixtures_dir, monkeypatch, bundle_name, files_checked,
):
    from homeassistant import const
    from homeassistant.helpers import issue_registry as ir

    if not hasattr(ir, "created"):
        pytest.skip("requires the lightweight issue registry")
    ir.created.clear()
    monkeypatch.setattr(const, "__version__", "2027.8", raising=False)
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    manual = json.loads((repo_root / "data/manual_rules.json").read_text(encoding="utf-8"))
    sample_index["rules"] += [
        {**rule, "matchable": True} for rule in manual["rules"]
        if (rule.get("match") or {}).get("type") == "js"
    ]
    sample_index["clean_cards"] = ["power-card"]
    card = Path(coordinator.hass.config.path("www/community")) / "power-card"
    shutil.copytree(fixtures_dir / "plugins/config_entries_card", card)
    repair_key = (DOMAIN, "card_broken_power-card")

    async def refresh():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        async_sync_issue(None, coordinator.data)
        return coordinator.data["upgrade_preview"]

    async def run():
        full = await refresh()
        assert repair_key in ir.created
        assert full["last_complete_check"] == full["last_scan"]
        shutil.rmtree(card)
        card.mkdir()
        bundle = card / bundle_name
        source = b"const x = 1;\n"
        # Exceed the 4 MB decompressed cap so .js.gz stays an unverified compressed bundle.
        gz_payload = b"const x = 1;\n" * 400_000
        bundle.write_bytes(gzip.compress(gz_payload) if bundle_name.endswith(".gz") else source)
        script = card / "card.js"
        if files_checked:
            script.write_bytes(source)
        partial = await refresh()
        assert partial["status"] == "action_needed_incomplete"  # fixture_tracker is still affected
        assert partial["coverage_counts"]["partial_local" if files_checked else "public_index_only"] == 1
        row, = partial["unchecked_details"]
        assert row["reason"].startswith(f"{files_checked}/{files_checked + 1} files checked.")
        assert ("compressed bundles skipped" in row["reason"].lower()) == bundle_name.endswith(".gz")
        assert partial["last_scan"] > full["last_scan"]
        assert partial["last_complete_check"] == full["last_complete_check"]
        assert "Not yet rechecked" in ir.created[repair_key]["translation_placeholders"]["where"]
        bundle.unlink()
        script.write_bytes(source)
        recovered = await refresh()
        assert repair_key not in ir.created
        assert recovered["last_complete_check"] == recovered["last_scan"] > partial["last_scan"]

    asyncio.run(run())


@pytest.mark.parametrize("zero_files", [False, True])
def test_minified_card_requires_usable_public_index_evidence(
    coordinator, sample_index, repo_root, zero_files,
):
    coordinator.ignored_domains = ("fixture_tracker",)
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    manual = json.loads((repo_root / "data/manual_rules.json").read_text(encoding="utf-8"))
    rule = next(rule for rule in manual["rules"] if (rule.get("match") or {}).get("type") == "js")
    sample_index["rules"].append({**rule, "matchable": True})
    sample_index["clean_cards"] = ["bundle-card"]
    if zero_files:
        sample_index["zero_file_card_scans"] = ["bundle-card"]
    card = Path(coordinator.hass.config.path("www/community")) / "bundle-card"
    card.mkdir(parents=True)
    (card / "card.min.js").write_text("const x = 1;\n", encoding="utf-8")

    async def run():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        return coordinator.data

    report = asyncio.run(run())
    preview = report["upgrade_preview"]
    row, = preview["unchecked_details"]
    assert (row["state"], row["index_match"], preview["status"]) == (
        ("not_checked", "zero_files", "incomplete") if zero_files
        else ("public_index_only", "name_only", "no_blockers_limited")
    )
    assert preview["last_scan"] is not None
    assert preview["last_complete_check"] is None
    assert report["repair_verification"]["cards"]["unchecked"] == ["bundle-card"]


def test_a_failed_scan_keeps_the_index_results(coordinator, monkeypatch):
    monkeypatch.setattr(coordinator, "_scan_local", lambda *args: None)

    async def run():
        report = await coordinator._async_update_data()
        for task in coordinator.hass.background_tasks:
            await task
        return report

    report = asyncio.run(run())
    assert report["affected_domains"] == []
    assert report["details"][0]["source"] == "index"
    # Keep the index evidence, but don't leave the preview stuck on "Checking".
    assert coordinator.data["details"] == report["details"]
    assert coordinator.data["upgrade_preview"]["status"] != "scanning"
    assert coordinator.data["upgrade_preview"]["coverage_incomplete"]
    assert coordinator.data["upgrade_preview"]["last_scan"] is None


def test_failed_recheck_keeps_last_checked_and_recovery_advances_it(coordinator, monkeypatch):
    async def refresh():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        return coordinator.data["upgrade_preview"]["last_scan"]

    async def run():
        checked = await refresh()
        assert checked is not None
        with monkeypatch.context() as patch:
            patch.setattr(coordinator, "_scan_local_cards", lambda *args: None)
            assert await refresh() == checked
            assert coordinator.data["upgrade_preview"]["coverage_incomplete"]
        assert await refresh() > checked

    asyncio.run(run())


def test_partial_scan_advances_last_checked_but_not_last_complete(coordinator, sample_index):
    path = Path(coordinator.hass.config.path("custom_components")) / "fixture_tracker"
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    source = path / "device_tracker.py"

    async def refresh():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        return coordinator.data["upgrade_preview"]

    async def run():
        first = await refresh()
        assert first["last_complete_check"] == first["last_scan"]
        source.write_text("def incomplete(\n", encoding="utf-8")
        partial = await refresh()
        assert partial["last_scan"] > first["last_scan"]
        assert partial["last_complete_check"] == first["last_complete_check"]
        assert partial["unchecked_details"] == [{
            "kind": "integrations", "name": "fixture_tracker",
            "reason": "0/1 files checked. Unreadable or unparseable files",
            "state": "public_index_only", "index_match": "name_only",
        }]
        source.write_text("VALUE = 1\n", encoding="utf-8")
        done = await refresh()
        assert done["last_complete_check"] == done["last_scan"] > partial["last_scan"]
        assert not done["unchecked_details"]

    asyncio.run(run())


def test_version_change_after_discovery_cannot_hide_index_warning(coordinator, sample_index):
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    coordinator.preview_target = "2027.5"
    path = Path(coordinator.hass.config.path("custom_components")) / "fixture_tracker"

    async def run():
        await coordinator._async_update_data()
        (path / "manifest.json").write_text(
            '{"domain":"fixture_tracker","version":"0.2.0"}', encoding="utf-8",
        )
        (path / "device_tracker.py").write_text("VALUE = 1\n", encoding="utf-8")
        await coordinator.hass.background_tasks.pop()
        preview = coordinator.data["upgrade_preview"]
        assert preview["status"] == "incomplete"
        assert preview["next_step"] == "inventory_changed"
        assert preview["blocker_count"] == 0
        assert preview["unconfirmed_details"][0]["name"] == "fixture_tracker"
        assert preview["last_complete_check"] is None
        assert coordinator.data["scan_coverage"]["integrations"]["discovered_versions"] == {
            "fixture_tracker": "0.2.0",
        }

        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        preview = coordinator.data["upgrade_preview"]
        assert preview["status"] == "no_known_blockers"
        assert preview["last_complete_check"] is not None

    asyncio.run(run())


def test_unknown_removal_date_does_not_create_already_broken_repair(
    coordinator, sample_index, monkeypatch,
):
    from homeassistant import const
    from homeassistant.helpers import issue_registry as ir

    if not hasattr(ir, "created"):
        pytest.skip("requires the lightweight issue registry")
    ir.created.clear()
    monkeypatch.setattr(const, "__version__", "2026.11", raising=False)
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["rules"][0]["breaks_in"] = "TBD"

    async def run():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        report = coordinator.data
        assert report["upgrade_preview"]["next_step"] == "review_unknown_deadlines"
        assert report["broken_now"] == {}
        assert report["earliest_release"] is None
        async_sync_issue(None, report)
        issue = ir.created[DOMAIN, ISSUE_ID]
        assert issue["translation_key"] == "integrations_affected_incomplete"
        assert "**Removal date unknown**" in issue["translation_placeholders"]["schedule"]

    asyncio.run(run())


def test_summary_drops_verified_fix_while_retaining_an_unchecked_warning(
    coordinator, sample_index,
):
    from homeassistant.helpers import issue_registry as ir

    if not hasattr(ir, "created"):
        pytest.skip("requires the lightweight issue registry")
    ir.created.clear()
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["integrations"] = []
    path = Path(coordinator.hass.config.path("custom_components"))
    tracker = path / "fixture_tracker"
    other = path / "other_tracker"
    shutil.copytree(tracker, other)
    (other / "manifest.json").unlink()
    key = DOMAIN, ISSUE_ID

    async def refresh():
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        async_sync_issue(None, coordinator.data)
        return ir.created.get(key)

    async def run():
        assert (await refresh())["translation_placeholders"]["count"] == "2"
        (tracker / "device_tracker.py").write_text("VALUE = 1\n", encoding="utf-8")
        (other / "device_tracker.py").write_text("def incomplete(\n", encoding="utf-8")
        issue = await refresh()
        assert issue["translation_key"] == "integrations_affected_incomplete"
        assert issue["data"] == {"integrations:other_tracker": 2}
        assert issue["translation_placeholders"]["count"] == "1"
        assert "fixture_tracker" not in issue["translation_placeholders"]["resolution_summary"]
        (other / "device_tracker.py").write_text("VALUE = 1\n", encoding="utf-8")
        assert await refresh() is None

    asyncio.run(run())


def test_scan_before_any_index_is_a_no_op(coordinator):
    asyncio.run(coordinator.async_run_local_scan())
    assert coordinator.data is None


def test_next_refresh_reuses_the_last_scan_without_waiting(coordinator, monkeypatch):
    async def run():
        await coordinator._async_update_data()
        for task in coordinator.hass.background_tasks:
            await task
        coordinator.hass.background_tasks.clear()

        # Second refresh: the scan from last time is used immediately, and a
        # new background scan is scheduled rather than awaited.
        monkeypatch.setattr(
            coordinator, "_scan_local", lambda *args: pytest.fail("waited on scan")
        )
        report = await coordinator._async_update_data()
        for task in coordinator.hass.background_tasks:
            task.close()
        return report

    report = asyncio.run(run())
    assert report["details"][0]["source"] == "local"
    assert report["local_scan_enabled"] is True


def test_scan_context_is_retained_when_index_and_discovery_change(coordinator):
    async def run():
        await coordinator._async_update_data()
        for task in coordinator.hass.background_tasks:
            await task

    asyncio.run(run())
    first = coordinator.data["scan_coverage"]["integrations"]
    assert first["completed_utc"]
    assert first["discovered_versions"] == {"fixture_tracker": "0.1.0"}
    index = {**coordinator._index, "generated_utc": "2027-01-01T00:00:00Z"}
    report = coordinator._compose(index, {"fixture_tracker": "0.2.0"}, coordinator._local_scan)
    assert report["index_generated_utc"] != first["index_generated_utc"]
    coverage = report["scan_coverage"]["integrations"]
    assert coverage == {
        **first, "components": {"fixture_tracker": {
            **first["components"]["fixture_tracker"],
            "status": "unknown", "reason": "Installed integration version changed",
        }},
    }
    assert report["installed_versions"] == {"fixture_tracker": "0.2.0"}
    local, = [item for item in report["details"] if item["source"] == "local"]
    assert local["scanned_version"] == "0.1.0"
    assert local["installed_version"] == "0.2.0"
    assert local["when"] == "unconfirmed"
    assert any(item["source"] == "index" for item in report["details"])


@pytest.mark.parametrize("kind,method,scanner", [
    ("integrations", "_scan_local", "scan_installed"),
    ("cards", "_scan_local_cards", "scan_cards"),
])
def test_scan_failure_health_clears_only_after_a_success(coordinator, monkeypatch, kind, method, scanner):
    def fail(*args, **kwargs):
        raise OSError("source inaccessible")

    monkeypatch.setattr(f"custom_components.breakage_radar.coordinator.{scanner}", fail)
    run_scan = getattr(coordinator, method)
    assert run_scan("unused", {}, "2026.11") is None
    assert coordinator.scan_errors[kind]
    monkeypatch.setattr(f"custom_components.breakage_radar.coordinator.{scanner}", lambda *args, **kwargs: {})
    assert run_scan("unused", {}, "2026.11") == {}
    assert coordinator.scan_errors[kind] is None


def test_background_scan_cannot_roll_back_a_newer_index(coordinator, monkeypatch):
    async def run():
        await coordinator._async_update_data()
        first_index = coordinator._index
        latest_index = {**first_index, "generated_utc": "2027-01-01T00:00:00Z"}
        real_scan = coordinator._scan_local

        def scan_and_refresh(*args):
            result = real_scan(*args)
            coordinator._index = latest_index
            return result

        monkeypatch.setattr(coordinator, "_scan_local", scan_and_refresh)
        for task in coordinator.hass.background_tasks:
            await task
        assert coordinator.data["index_generated_utc"] == latest_index["generated_utc"]
        assert coordinator.data["scan_coverage"]["integrations"]["index_generated_utc"] == first_index["generated_utc"]

    asyncio.run(run())


def test_background_scan_cannot_clear_a_failed_index_refresh(coordinator, monkeypatch):
    from homeassistant.helpers.update_coordinator import UpdateFailed

    async def run():
        initial = await coordinator._async_update_data()
        coordinator.data = initial

        async def fail_fetch():
            raise UpdateFailed("index unavailable")

        monkeypatch.setattr(coordinator, "_fetch_index", fail_fetch)
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        # Home Assistant sets this when its refresh wrapper catches UpdateFailed.
        coordinator.last_update_success = False
        for task in coordinator.hass.background_tasks:
            await task
        assert coordinator.last_update_success is False
        assert coordinator.last_error == "index unavailable"
        assert coordinator.data is initial
        assert coordinator._local_scan is not None

        async def recover_fetch():
            return coordinator._index

        monkeypatch.setattr(coordinator, "_fetch_index", recover_fetch)
        recovered = await coordinator._async_update_data()
        assert recovered["local_scan_enabled"] is True
        assert coordinator.last_error is None
        await coordinator.hass.background_tasks[-1]
        assert coordinator.last_update_success is True

    asyncio.run(run())


def test_old_scan_cannot_publish_during_recovery_inventory(coordinator, monkeypatch):
    async def run():
        initial = await coordinator._async_update_data()
        coordinator.data = initial
        coordinator.last_error = "index unavailable"
        coordinator.last_update_success = False
        original_executor = coordinator.hass.async_add_executor_job
        old_scan = coordinator.hass.background_tasks.pop()

        async def run_old_during_discovery(func, *args):
            if func.__name__ == "discover_installed":
                await old_scan
                assert coordinator.data is initial
                assert not coordinator.last_update_success
                assert coordinator._last_scan is None
            return await original_executor(func, *args)

        monkeypatch.setattr(coordinator.hass, "async_add_executor_job", run_old_during_discovery)
        await coordinator._async_update_data()
        await coordinator.hass.background_tasks.pop()
        assert coordinator.last_update_success

    asyncio.run(run())


def test_request_scan_exposes_scanning_state_until_local_scan_finishes(coordinator, monkeypatch):
    states: list[bool] = []
    monkeypatch.setattr(
        coordinator, "async_update_listeners", lambda: states.append(coordinator.is_scanning)
    )
    orig_set = coordinator.async_set_updated_data

    def record_set(data):
        states.append(coordinator.is_scanning)
        orig_set(data)

    monkeypatch.setattr(coordinator, "async_set_updated_data", record_set)

    async def fake_refresh():
        assert coordinator.is_scanning is True
        coordinator.data = await coordinator._async_update_data()

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    async def run():
        assert coordinator.is_scanning is False
        await coordinator.async_request_scan()
        assert states == [True]
        assert coordinator.is_scanning is True
        await coordinator.hass.background_tasks.pop()
        assert coordinator.is_scanning is False
        assert states == [True, False]

    asyncio.run(run())


def test_failed_request_scan_clears_scanning_state(coordinator, monkeypatch):
    states: list[bool] = []
    monkeypatch.setattr(
        coordinator, "async_update_listeners", lambda: states.append(coordinator.is_scanning)
    )

    async def failing_refresh():
        assert coordinator.is_scanning is True
        coordinator.last_error = "network error"
        coordinator.last_update_success = False

    monkeypatch.setattr(coordinator, "async_request_refresh", failing_refresh)

    async def run():
        await coordinator.async_request_scan()
        assert coordinator.is_scanning is False
        assert states == [True, False]

    asyncio.run(run())


def test_report_window_and_snoozed_domains_filter_repairs_without_hiding_preview(sample_index):
    from datetime import date

    from custom_components.breakage_radar.report import build_report

    entry = sample_index["integrations"][0]
    domain = entry["domain"]
    finding = entry["findings"][0]
    local = {"domains": {domain: {"status": "affected", "findings": [finding]}}}

    # Deadline is 2027.5 (~150+ days from 2026-12-03). A 90-day report window
    # hides it from Repairs/affected counts while keeping Upgrade preview intact.
    hidden = build_report(
        sample_index, {domain: "1.0"}, local,
        current_version="2026.12.0", today=date(2026, 12, 3),
        report_window_days=90, preview_target="2027.5",
    )
    assert hidden["affected_domains"] == []
    assert hidden["details"] == []
    assert hidden["target_findings"]["blocker_count"] == 1
    assert hidden["report_window_days"] == 90

    # Within a 180-day report window, it is reported normally.
    shown = build_report(
        sample_index, {domain: "1.0"}, local,
        current_version="2026.12.0", today=date(2026, 12, 3),
        report_window_days=180, preview_target="2027.5",
    )
    assert shown["affected_domains"] == [domain]

    # Active snooze hides the domain; expired snooze lets it reappear automatically.
    snoozed = build_report(
        sample_index, {domain: "1.0"}, local,
        current_version="2026.12.0", today=date(2026, 12, 3),
        snoozed_domains={domain: "2027-01-15"},
    )
    assert snoozed["affected_domains"] == []
    assert snoozed["snoozed_domains"] == {domain: "2027-01-15"}

    expired = build_report(
        sample_index, {domain: "1.0"}, local,
        current_version="2026.12.0", today=date(2027, 1, 15),
        snoozed_domains={domain: "2027-01-15"},
    )
    assert expired["affected_domains"] == [domain]
    assert expired["snoozed_domains"] == {}
