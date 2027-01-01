"""Wave 1 integration tests covering card discovery/scanning, update.* correlation,
fixable individual repairs, check_domain, upgrade_blockers binary sensor, and
persistent scan cache.
"""

from __future__ import annotations

import ast
import asyncio
import gzip
import json
import os
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import SelectSelector

from custom_components.breakage_radar import async_setup
from custom_components.breakage_radar.config_flow import BreakageRadarOptionsFlow
from custom_components.breakage_radar.const import (
    CONF_IGNORED_DOMAINS,
    CONF_PREVIEW_TARGET,
    CONF_SNOOZE_DAYS,
    CONF_SNOOZE_DOMAINS,
    CONF_SNOOZED_DOMAINS,
    DOMAIN,
    ISSUE_ID,
)
from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
from custom_components.breakage_radar.discovery import (
    discover_card_inventory,
    discover_cards,
)
from custom_components.breakage_radar.repairs import (
    ComponentWarningRepairFlow,
    ManageWarningsRepairFlow,
    async_create_fix_flow,
    async_sync_issue,
    scrub_secrets,
)
from custom_components.breakage_radar.report import build_report
from custom_components.breakage_radar.scanner import MAX_DECOMPRESSED_BYTES, scan_cards
from custom_components.breakage_radar.sensor import PreviewDetailSensor
from custom_components.breakage_radar.services import ATTR_DOMAIN, SERVICE_CHECK_DOMAIN


def _js_rule(rule_id: str = "device-registry-config-entries-field", *, minified_safe: bool = False) -> dict:
    return {
        "id": rule_id,
        "kind": "js",
        "symbol": "config_entries",
        "message": "Deprecated config_entries field.",
        "breaks_in": "2027.8",
        "source": "https://developers.home-assistant.io/blog/",
        "confidence": "medium",
        "matchable": True,
        "match": {
            "type": "js",
            "token": "config_entries",
            **({"minified_safe": True} if minified_safe else {}),
        },
    }


def test_pure_modules_import_no_homeassistant(repo_root):
    base = repo_root / "custom_components" / "breakage_radar"
    for filename in ("discovery.py", "scanner.py", "report.py", "preview.py"):
        tree = ast.parse((base / filename).read_text(encoding="utf-8"), filename=filename)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("homeassistant"), filename
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("homeassistant"), filename


def test_scan_card_rejects_invalid_utf8_without_replace(tmp_path):
    community = tmp_path / "www" / "community"
    card_dir = community / "bad-utf8-card"
    card_dir.mkdir(parents=True)
    (card_dir / "card.js").write_bytes(b"\xff\xfe\xfd const x = 1;\n")

    result = scan_cards(str(community), [_js_rule()], current_version="2026.9")
    card = result["cards"]["bad-utf8-card"]
    assert card["status"] == "unknown"
    assert card["unparsed_files"] == 1
    assert card["files_scanned"] == 0
    assert result["unparsed_files"] == 1


def test_summary_repair_flow_suppresses_and_rescans_together(monkeypatch):
    updated_options = []
    rescanned = []

    class FakeEntries:
        def __init__(self, entry):
            self._entry = entry

        def async_entries(self, domain):
            return [self._entry] if domain == DOMAIN else []

        def async_update_entry(self, entry, *, options):
            entry.options = options
            updated_options.append(options)

    class FakeCoordinator:
        data = {"summarised_domains": ["alpha", "beta"], "summarised_cards": []}

        async def async_request_scan(self):
            rescanned.append(True)

    entry = SimpleNamespace(entry_id="e1", options={})
    tasks = []
    hass = SimpleNamespace(
        data={DOMAIN: {"e1": FakeCoordinator()}},
        config_entries=FakeEntries(entry),
        async_create_task=lambda coro: tasks.append(coro),
    )
    monkeypatch.setattr(ir, "async_get", lambda _: None, raising=False)

    async def run():
        flow = await async_create_fix_flow(hass, ISSUE_ID, {"integrations:alpha": "1.0"})
        assert isinstance(flow, ManageWarningsRepairFlow)
        flow.hass = hass
        flow.issue_id = ISSUE_ID
        result = await flow.async_step_init(
            {
                "ignore_domains": [],
                CONF_SNOOZE_DOMAINS: ["alpha"],
                CONF_SNOOZE_DAYS: "90",
                "rescan": True,
            }
        )
        assert result["type"] == "create_entry"
        assert "alpha" in updated_options[-1][CONF_SNOOZED_DOMAINS]
        # Updating options triggers an entry reload which runs a fresh scan on
        # the new coordinator, so no scan should be scheduled on the old one.
        assert tasks == []
        assert rescanned == []

    asyncio.run(run())


def test_discover_cards_lovelace_resources_and_www(tmp_path):
    www = tmp_path / "www"
    community = www / "community"
    (community / "mini-graph-card").mkdir(parents=True)
    (community / "mini-graph-card" / "mini-graph-card-bundle.js").write_text("export const x = 1;\n", encoding="utf-8")

    # Non-card directory under www/ (images only) must not be discovered as a card.
    images = www / "images"
    images.mkdir(parents=True)
    (images / "floorplan.png").write_bytes(b"png")

    # Custom folder under www/ with JS source + standalone JS file in www/.
    custom_dir = www / "custom-clock"
    custom_dir.mkdir(parents=True)
    (custom_dir / "clock.js").write_text("export const t = 1;\n", encoding="utf-8")
    (www / "standalone-badge.js").write_text("export const b = 1;\n", encoding="utf-8")

    storage = tmp_path / ".storage"
    storage.mkdir()
    resources_path = storage / "lovelace_resources"
    resources_path.write_text(
        json.dumps(
            {
                "version": 1,
                "data": {
                    "items": [
                        {
                            "type": "module",
                            "url": "/hacsfiles/mini-graph-card/mini-graph-card-bundle.js?hacstag=1512800",
                        },
                        {
                            "type": "module",
                            "url": "/local/community/local-comm-card/card.js?hacstag=42",
                        },
                        {
                            "type": "module",
                            "url": "/local/custom-clock/clock.js?hacstag=77",
                        },
                        {
                            "type": "module",
                            "url": "/local/standalone-badge.js",
                        },
                        {
                            "type": "css",
                            "url": "/local/theme.css",
                        },
                        {
                            "type": "module",
                            "url": "/local/../../secrets.yaml",
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    cards = discover_cards(
        str(community),
        www_dir=str(www),
        lovelace_resources_path=str(resources_path),
    )
    assert cards == [
        "custom-clock",
        "local-comm-card",
        "mini-graph-card",
        "standalone-badge",
    ]
    inventory = discover_card_inventory(
        str(community),
        www_dir=str(www),
        lovelace_resources_path=str(resources_path),
    )
    assert inventory["hacstags"] == {
        "mini-graph-card": "1512800",
        "local-comm-card": "42",
        "custom-clock": "77",
    }

    # Scan across all discovered locations cleanly.
    (www / "standalone-badge.js").write_text(
        'const d = hass.callWS({type: "config/device_registry/list"});\nconst e = d.config_entries;\n',
        encoding="utf-8",
    )
    scan = scan_cards(
        str(community),
        [_js_rule()],
        current_version="2026.9",
        www_dir=str(www),
        lovelace_resources_path=str(resources_path),
    )
    assert scan["cards"]["standalone-badge"]["status"] == "affected"
    assert scan["cards"]["standalone-badge"]["findings"][0]["file"] == "www/standalone-badge.js"
    assert scan["cards"]["custom-clock"]["status"] == "clean"
    assert scan["cards"]["local-comm-card"]["status"] == "unknown"
    assert scan["hacstags"]["mini-graph-card"] == "1512800"


def test_scan_card_gzip_under_and_over_4mb_cap(tmp_path):
    community = tmp_path / "www" / "community"
    ok_card = community / "gz-ok"
    ok_card.mkdir(parents=True)
    ok_js = 'const d = hass.callWS({type: "config/device_registry/list"});\nconst e = d.config_entries;\n'
    (ok_card / "card.js.gz").write_bytes(gzip.compress(ok_js.encode("utf-8")))

    over_card = community / "gz-huge"
    over_card.mkdir(parents=True)
    huge_js = ("const ok = 1;\n" * ((MAX_DECOMPRESSED_BYTES // 13) + 50)).encode("utf-8")
    assert len(huge_js) > MAX_DECOMPRESSED_BYTES
    (over_card / "card.js.gz").write_bytes(gzip.compress(huge_js))

    bad_card = community / "gz-corrupt"
    bad_card.mkdir(parents=True)
    (bad_card / "card.js.gz").write_bytes(b"not-valid-gzip")

    scan = scan_cards(str(community), [_js_rule()], current_version="2026.9")
    assert scan["cards"]["gz-ok"]["status"] == "affected"
    assert scan["cards"]["gz-ok"]["files_scanned"] == 1
    assert scan["cards"]["gz-huge"]["status"] == "unknown"
    assert scan["cards"]["gz-huge"]["skipped_compressed"] == 1
    assert scan["cards"]["gz-corrupt"]["status"] == "unknown"
    assert scan["cards"]["gz-corrupt"]["unparsed_files"] == 1


def test_scan_card_sourcemap_sources_content_and_cache_invalidation(tmp_path):
    community = tmp_path / "www" / "community"
    card = community / "mapped-card"
    card.mkdir(parents=True)
    # Minified bundle with long line that would otherwise be skipped.
    (card / "card.min.js").write_text("var a=1;" + ("b=2;" * 200) + "\n", encoding="utf-8")
    map_file = card / "card.min.js.map"
    map_payload = {
        "version": 3,
        "sources": ["webpack:///./src/card.ts", "node_modules/lit/index.js"],
        "sourcesContent": [
            'const list = await hass.callWS({type: "config/device_registry/list"});\nconst e = list.config_entries;\n',
            "export const lit = 1;\n",
        ],
    }
    map_file.write_text(json.dumps(map_payload), encoding="utf-8")

    cache = {}
    first = scan_cards(str(community), [_js_rule()], current_version="2026.9", cache=cache)
    res = first["cards"]["mapped-card"]
    assert res["status"] == "affected"
    assert res["skipped_minified"] == 0
    assert res["findings"][0]["file"] == "www/community/mapped-card/src/card.ts"

    second = scan_cards(str(community), [_js_rule()], current_version="2026.9", cache=cache)
    assert second["cards"]["mapped-card"]["cached"] is True

    # Edit the .js.map to fix the TS source and verify cache invalidates and card becomes clean.
    map_payload["sourcesContent"][0] = "export const cleanCard = true;\n"
    map_file.write_text(json.dumps(map_payload), encoding="utf-8")
    stat = os.stat(map_file)
    os.utime(map_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    third = scan_cards(str(community), [_js_rule()], current_version="2026.9", cache=cache)
    assert third["cards"]["mapped-card"]["cached"] is False
    assert third["cards"]["mapped-card"]["status"] == "clean"


def test_scan_card_minified_safe_rules_never_mark_minified_clean(tmp_path):
    community = tmp_path / "www" / "community"
    hit_card = community / "minified-hit"
    hit_card.mkdir(parents=True)
    (hit_card / "bundle.min.js").write_text(
        'function f(h){return h.callWS({type:"config/device_registry/list"}).then(x=>x.config_entries)}',
        encoding="utf-8",
    )
    miss_card = community / "minified-miss"
    miss_card.mkdir(parents=True)
    (miss_card / "bundle.min.js").write_text("function f(){return 1;}", encoding="utf-8")

    rules = [_js_rule(minified_safe=True)]
    scan = scan_cards(str(community), rules, current_version="2026.9")

    assert scan["cards"]["minified-hit"]["status"] == "affected"
    assert scan["cards"]["minified-hit"]["skipped_minified"] == 1
    assert scan["cards"]["minified-hit"]["findings"][0]["rule_id"] == "device-registry-config-entries-field"

    # Minified-only bundle with 0 hits must NEVER become "clean".
    assert scan["cards"]["minified-miss"]["status"] == "unknown"
    assert scan["cards"]["minified-miss"]["skipped_minified"] == 1


def test_update_entity_correlation_surfaces_updates_and_requires_rescan(
    tmp_path, fixtures_dir, sample_index, monkeypatch
):
    ir.created.clear()
    components = tmp_path / "custom_components"
    shutil.copytree(
        fixtures_dir / "true_positive" / "custom_components" / "fixture_tracker",
        components / "fixture_tracker",
    )
    (components / "fixture_tracker" / "manifest.json").write_text(
        json.dumps({"domain": "fixture_tracker", "version": "0.1.0"}), encoding="utf-8"
    )
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()

    states_map = {
        "update.home_assistant_core_update": SimpleNamespace(
            state="on",
            attributes={"installed_version": "2026.12.0", "latest_version": "2027.5.0"},
        ),
        "update.fixture_tracker_update": SimpleNamespace(
            state="on",
            attributes={"installed_version": "0.1.0", "latest_version": "0.3.0"},
        ),
    }
    fake_registry = SimpleNamespace(
        entities={
            "update.fixture_tracker_update": SimpleNamespace(
                domain="update",
                entity_id="update.fixture_tracker_update",
                config_entry_id="ce-fixture",
            )
        }
    )
    fake_config_entries = SimpleNamespace(
        async_entries=lambda d: [],
        async_get_entry=lambda eid: SimpleNamespace(domain="fixture_tracker") if eid == "ce-fixture" else None,
    )
    monkeypatch.setattr(er, "async_get", lambda _h: fake_registry)

    class HassWithStates:
        def __init__(self):
            self.config = SimpleNamespace(
                path=lambda *parts: str(components)
                if parts and parts[0] == "custom_components"
                else str(tmp_path / "-".join(parts))
            )
            self.states = SimpleNamespace(get=lambda eid: states_map.get(eid))
            self.config_entries = fake_config_entries
            self.data = {}
            self.background_tasks = []
            self.is_stopping = False

        async def async_add_executor_job(self, func, *args):
            return func(*args)

        def async_create_background_task(self, coro, name=None):
            self.background_tasks.append(coro)
            return coro

    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.ha_const.__version__",
        "2027.5.0",
        raising=False,
    )
    hass = HassWithStates()
    coord = BreakageRadarCoordinator(hass, preview_target="2027.5")

    async def fake_fetch():
        return sample_index

    coord._fetch_index = fake_fetch

    async def run():
        await coord._async_update_data()
        await coord.hass.background_tasks.pop()

    asyncio.run(run())
    report = coord.data
    assert report["core_update_version"] == "2027.5.0"
    assert report["available_updates"] == {"fixture_tracker": "0.3.0"}
    assert report["details"][0]["available_update_version"] == "0.3.0"
    blocker = report["upgrade_preview"]["blocker_details"][0]
    assert blocker["available_update_version"] == "0.3.0"
    assert "Update 0.3.0 available" in blocker["evidence"]
    detail_sensor = PreviewDetailSensor(coord, SimpleNamespace(entry_id="test"), "what_needs_attention")
    assert "Update 0.3.0 available" in detail_sensor.extra_state_attributes["blocker_1"]

    # Even if an update is available (or installed_version changes without rescan),
    # Repair remains until local source is updated and rescanned.
    monkeypatch.setattr(
        "custom_components.breakage_radar.repairs.ha_const.__version__", "2027.5.0", raising=False
    )
    async_sync_issue(None, report)
    issue = ir.created[(DOMAIN, "broken_now_fixture_tracker")]
    assert "0.3.0" in issue["translation_placeholders"]["where"]


def test_options_flow_preview_target_uses_select_selector(monkeypatch):
    flow = BreakageRadarOptionsFlow()
    flow.hass = SimpleNamespace(
        data={
            DOMAIN: {
                flow.config_entry.entry_id: SimpleNamespace(
                    data={
                        "index_core_version": "2026.11.0",
                        "core_update_version": "2026.12.1",
                        "schedule": [{"release": "2027.5"}],
                    }
                )
            }
        }
    )
    monkeypatch.setattr(
        "custom_components.breakage_radar.config_flow.ha_const.__version__", "2026.11.0", raising=False
    )
    form = asyncio.run(flow.async_step_init())
    field = next(k for k in form["data_schema"].schema if k == CONF_PREVIEW_TARGET)
    selector = form["data_schema"].schema[field]
    assert isinstance(selector, SelectSelector)
    assert selector.config.custom_value is True
    assert "2026.12" in selector.config.options
    assert "2027.5" in selector.config.options


def test_scrub_secrets_redacts_tokens_and_local_paths():
    raw = (
        "Token ghp_1234567890abcdef and github_pat_abcdef1234567890 "
        "and Bearer secret_bearer_token_12345 at "
        "https://alice:hunter2@example.com/api?token=topsecret123 "
        "in /config/custom_components/my_int/sensor.py and "
        "C:\\Users\\alice\\config\\www\\community\\card\\card.js "
        "contact alice@example.com password=mysecretpass"
    )
    cleaned = scrub_secrets(raw)
    for secret in ("ghp_1234567890abcdef", "github_pat_abcdef1234567890", "secret_bearer_token_12345", "hunter2", "topsecret123", "alice@example.com", "mysecretpass", "/config/"):
        assert secret not in cleaned
    assert "custom_components/my_int/sensor.py" in cleaned
    assert "www/community/card/card.js" in cleaned


def test_individual_repairs_are_fixable_with_scrubbed_issue_draft(sample_index, monkeypatch):
    ir.created.clear()
    entry_data = sample_index["integrations"][0]
    domain = entry_data["domain"]
    finding = dict(entry_data["findings"][0])
    finding["file"] = "/config/custom_components/fixture_tracker/device_tracker.py"
    sample_index["rules"][0]["message"] = "Avoid token=ghp_abc1234567890xyz in legacy platform"

    local = {
        "rules_matchable": 1,
        "domains": {domain: {"status": "affected", "findings": [finding]}},
    }
    report = build_report(
        sample_index,
        {domain: "0.1.0"},
        local,
        current_version="2027.5",
        today=date(2027, 5, 10),
    )
    async_sync_issue(None, report)
    issue_id = f"broken_now_{domain}"
    created = ir.created[(DOMAIN, issue_id)]
    assert created["is_fixable"] is True
    draft = created["translation_placeholders"]["issue_draft"]
    assert "ghp_abc1234567890xyz" not in draft
    assert "/config/" not in draft
    assert "custom_components/fixture_tracker/device_tracker.py:12" in draft

    # Drive ComponentWarningRepairFlow: snooze + rescan in one submission.
    updated_options = []
    rescanned = []
    config_entry = SimpleNamespace(entry_id="e1", options={})
    coordinator = SimpleNamespace(
        data=report,
        async_request_scan=lambda: asyncio.sleep(0, result=rescanned.append(True)),
    )
    tasks = []
    hass = SimpleNamespace(
        data={DOMAIN: {"e1": coordinator}},
        config_entries=SimpleNamespace(
            async_entries=lambda d: [config_entry] if d == DOMAIN else [],
            async_update_entry=lambda e, *, options: (setattr(e, "options", options), updated_options.append(options)),
        ),
        async_create_task=lambda coro: tasks.append(coro),
    )
    monkeypatch.setattr(ir, "async_get", lambda _: SimpleNamespace(
        issues=ir.created,
        async_get_issue=lambda d, i: SimpleNamespace(data=created["data"], translation_placeholders=created["translation_placeholders"]) if (d, i) == (DOMAIN, issue_id) else None,
    ))

    async def run():
        flow = await async_create_fix_flow(hass, issue_id, created["data"])
        assert isinstance(flow, ComponentWarningRepairFlow)
        flow.hass = hass
        flow.issue_id = issue_id

        form = await flow.async_step_init()
        assert form["type"] == "form"
        assert "issue_draft" in form["description_placeholders"]

        err = await flow.async_step_init({"rescan": False})
        assert err["errors"] == {"base": "no_action_selected"}

        done = await flow.async_step_init(
            {"action": "snooze", CONF_SNOOZE_DAYS: "180", "rescan": True}
        )
        assert done["type"] == "create_entry"
        expected_until = (datetime.now(UTC).date() + timedelta(days=180)).isoformat()
        assert updated_options[-1][CONF_SNOOZED_DOMAINS] == {domain: expected_until}
        # Updating options reloads the entry (which runs a fresh scan), so no
        # scan should be scheduled on the old coordinator.
        assert tasks == []
        assert rescanned == []

        rescan_only = await flow.async_step_init({"rescan": True})
        assert rescan_only["type"] == "create_entry"
        assert len(tasks) == 1
        await tasks.pop()
        assert rescanned == [True]

        ignore_done = await flow.async_step_init({"action": "ignore"})
        assert ignore_done["type"] == "create_entry"
        assert updated_options[-1][CONF_IGNORED_DOMAINS] == [domain]

    asyncio.run(run())


def test_check_domain_ignored_snoozed_and_scanning():
    entry = SimpleNamespace(entry_id="e1", options={})
    report = {
        "installed_versions": {"alpha": "1.0", "beta": "2.0"},
        "ignored_domains": ["alpha"],
        "snoozed_domains": {"beta": "2027-06-01"},
        "details": [],
        "scan_coverage": {"integrations": {"components": {}}, "cards": {"components": {}}},
    }
    coord = SimpleNamespace(data=report, is_scanning=False)
    services_reg = {}
    hass = SimpleNamespace(
        services=SimpleNamespace(
            has_service=lambda d, s: (d, s) in services_reg,
            async_register=lambda d, s, h, **kw: services_reg.__setitem__((d, s), h),
        ),
        config_entries=SimpleNamespace(async_entries=lambda d: [entry] if d == DOMAIN else []),
        data={DOMAIN: {"e1": coord}},
    )
    asyncio.run(async_setup(hass, {}))
    handler = services_reg[(DOMAIN, SERVICE_CHECK_DOMAIN)]

    res_ignored = asyncio.run(handler(SimpleNamespace(data={ATTR_DOMAIN: "alpha"}, return_response=True)))
    assert res_ignored["status"] == "ignored"

    res_snoozed = asyncio.run(handler(SimpleNamespace(data={ATTR_DOMAIN: "beta"}, return_response=True)))
    assert res_snoozed["status"] == "snoozed"
    assert res_snoozed["snoozed_until"] == "2027-06-01"

    coord.data = None
    coord.is_scanning = True
    res_scanning = asyncio.run(handler(SimpleNamespace(data={ATTR_DOMAIN: "alpha"}, return_response=True)))
    assert res_scanning["status"] == "scanning"


def test_persistent_scan_cache_survives_restart_and_invalidates(
    tmp_path, fixtures_dir, sample_index, monkeypatch
):
    disk_storage: dict[str, dict] = {}

    class FakeStore:
        def __init__(self, hass, version, key, **kwargs):
            self.key = key

        async def async_load(self):
            return disk_storage.get(self.key)

        async def async_save(self, data):
            disk_storage[self.key] = json.loads(json.dumps(data))

    monkeypatch.setattr("custom_components.breakage_radar.coordinator.Store", FakeStore)

    components = tmp_path / "custom_components"
    shutil.copytree(
        fixtures_dir / "true_positive" / "custom_components" / "fixture_tracker",
        components / "fixture_tracker",
    )
    (components / "fixture_tracker" / "manifest.json").write_text(
        json.dumps({"domain": "fixture_tracker", "version": "0.1.0"}), encoding="utf-8"
    )
    community = tmp_path / "www" / "community"
    card_dir = community / "power-card"
    shutil.copytree(fixtures_dir / "plugins" / "config_entries_card", card_dir)
    manual = json.loads((Path(__file__).resolve().parent.parent / "data/manual_rules.json").read_text(encoding="utf-8"))
    sample_index["rules"] += [
        {**rule, "matchable": True} for rule in manual["rules"]
        if (rule.get("match") or {}).get("type") == "js"
    ]
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()

    def make_hass():
        def path_fn(*parts):
            if not parts:
                return str(tmp_path)
            return str(tmp_path.joinpath(*parts))

        return SimpleNamespace(
            config=SimpleNamespace(path=path_fn),
            config_entries=SimpleNamespace(async_entries=lambda d: [SimpleNamespace(entry_id="entry-1")] if d == DOMAIN else []),
            data={},
            background_tasks=[],
            is_stopping=False,
            async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
            async_create_background_task=lambda coro, name=None: coro,
        )

    def build_coord():
        hass = make_hass()
        tasks = []
        hass.async_create_background_task = lambda coro, name=None: (tasks.append(coro), coro)[1]
        coord = BreakageRadarCoordinator(hass)

        async def fake_fetch():
            return sample_index

        coord._fetch_index = fake_fetch
        return coord, tasks

    # Cold start: populates persistent Store.
    coord1, tasks1 = build_coord()

    async def run_first():
        await coord1._async_update_data()
        await tasks1.pop()

    asyncio.run(run_first())
    assert coord1._local_scan["cached_domains"] == 0
    assert coord1._card_scan["cached_cards"] == 0
    assert f"{DOMAIN}.entry-1.scan_cache" in disk_storage

    # Restart with a fresh coordinator: hits cache on first scan!
    coord2, tasks2 = build_coord()

    async def run_second():
        await coord2._async_update_data()
        await tasks2.pop()

    asyncio.run(run_second())
    assert coord2._local_scan["cached_domains"] == 1
    assert coord2._card_scan["cached_cards"] == 1

    # Rules change invalidates cache on a third restart.
    sample_index["rules"][0]["breaks_in"] = "2027.9"
    coord3, tasks3 = build_coord()

    async def run_third():
        await coord3._async_update_data()
        await tasks3.pop()

    asyncio.run(run_third())
    assert coord3._local_scan["cached_domains"] == 0
    assert coord3._card_scan["cached_cards"] == 0


def test_scan_card_inline_and_relative_sourcemap_and_css_entries(tmp_path):
    """Issue #111: inline base64 and safe relative sourceMappingURL recover TS sources."""
    import base64

    community = tmp_path / "www" / "community"
    inline_card = community / "inline-mapped"
    inline_card.mkdir(parents=True)
    inline_payload = json.dumps(
        {
            "version": 3,
            "sources": ["webpack:///./src/card.ts", "src/styles.css"],
            "sourcesContent": [
                'const devs = await hass.callWS({type: "config/device_registry/list"});\nconst e = devs.config_entries;\n',
                "body{" + ("color:red;" * 600) + "}",
            ],
        }
    ).encode("utf-8")
    b64 = base64.b64encode(inline_payload).decode("ascii")
    (inline_card / "bundle.js").write_text(
        "var x=1;" + ("y=2;" * 1500) + f"\n//# sourceMappingURL=data:application/json;charset=utf-8;base64,{b64}\n",
        encoding="utf-8",
    )

    rel_card = community / "rel-mapped"
    (rel_card / "maps").mkdir(parents=True)
    (rel_card / "bundle.js").write_text(
        "var x=1;" + ("y=2;" * 1500) + "\n//# sourceMappingURL=maps/bundle.js.map\n",
        encoding="utf-8",
    )
    (rel_card / "maps" / "bundle.js.map").write_text(
        json.dumps(
            {
                "version": 3,
                "sources": ["src/clean.ts"],
                "sourcesContent": ["export const ok = true;\n"],
            }
        ),
        encoding="utf-8",
    )

    escaped_card = community / "escaped-map"
    escaped_card.mkdir(parents=True)
    (tmp_path / "outside.map").write_text(
        json.dumps({"version": 3, "sources": ["src/clean.ts"], "sourcesContent": ["export const ok = true;\n"]}),
        encoding="utf-8",
    )
    (escaped_card / "bundle.js").write_text(
        "var x=1;" + ("y=2;" * 1500) + "\n//# sourceMappingURL=../../../outside.map\n",
        encoding="utf-8",
    )

    scan = scan_cards(str(community), [_js_rule()], current_version="2026.9")
    assert scan["cards"]["inline-mapped"]["status"] == "affected"
    assert scan["cards"]["inline-mapped"]["skipped_minified"] == 0
    assert scan["cards"]["inline-mapped"]["findings"][0]["file"] == "www/community/inline-mapped/src/card.ts"

    assert scan["cards"]["rel-mapped"]["status"] == "clean"
    assert scan["cards"]["rel-mapped"]["skipped_minified"] == 0

    assert scan["cards"]["escaped-map"]["status"] == "unknown"
    assert scan["cards"]["escaped-map"]["skipped_minified"] == 1


def test_hacs_repositories_disambiguates_ambiguous_cards(tmp_path, sample_index):
    """Issue #111: .storage/hacs.repositories resolves ambiguous card names safely."""
    from custom_components.breakage_radar.discovery import read_hacs_repositories

    storage = tmp_path / ".storage"
    storage.mkdir()
    hacs_file = storage / "hacs.repositories"
    hacs_file.write_text(
        json.dumps(
            {
                "version": "9",
                "data": {
                    "1": {
                        "full_name": "mlamberts78/weather-chart-card",
                        "category": "plugin",
                        "installed": True,
                        "version_installed": "V2.4.11",
                    },
                    "2": {
                        "full_name": "RayzorST/Universal-Device-Card",
                        "category": "plugin",
                        "installed": True,
                        "version_installed": "1.0.0",
                    },
                    "3": {
                        "full_name": "owner/not-installed-card",
                        "category": "plugin",
                        "installed": False,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    repos = read_hacs_repositories(str(hacs_file))
    assert repos == {
        "weather-chart-card": {"full_name": "mlamberts78/weather-chart-card", "version": "V2.4.11"},
        "universal-device-card": {"full_name": "RayzorST/Universal-Device-Card", "version": "1.0.0"},
    }

    sample_index["rules"] = [_js_rule()]
    sample_index["clean_cards"] = ["weather-chart-card", "universal-device-card"]
    sample_index["ambiguous_card_names"] = ["weather-chart-card", "universal-device-card"]
    sample_index["ambiguous_clean_cards"] = {
        "weather-chart-card": ["mlamberts78/weather-chart-card", "tomtom13/weather-chart-card"],
        "universal-device-card": ["rayzorst/universal-device-card"],
    }
    sample_index["integrations"] = [
        {
            "full_name": "n71154plus/universal-device-card",
            "category": "plugin",
            "domain": "",
            "repo_url": "https://github.com/n71154plus/universal-device-card",
            "findings": [
                {
                    "rule_id": "device-registry-config-entries-field",
                    "breaks_in": "2027.8",
                    "file": "src/UniversalDeviceCard.js",
                    "line": 10,
                    "confidence": "medium",
                }
            ],
        }
    ]

    local_card_scan = {
        "rules_matchable": 1,
        "completed_utc": "2026-12-10T00:00:00+00:00",
        "index_generated_utc": sample_index["generated_utc"],
        "cards": {
            "weather-chart-card": {"status": "unknown", "files_scanned": 0, "skipped_minified": 2, "source_files": 2},
            "universal-device-card": {"status": "unknown", "files_scanned": 0, "skipped_minified": 2, "source_files": 2},
        },
    }
    report = build_report(
        sample_index,
        {},
        cards=["weather-chart-card", "universal-device-card"],
        local_card_scan=local_card_scan,
        current_version="2026.9",
        card_repositories=repos,
    )
    assert report["affected_cards"] == []
    assert report["details"] == []
    cov = report["scan_coverage"]["cards"]["components"]
    assert cov["weather-chart-card"]["index_match"] == "name_only"
    assert cov["universal-device-card"]["index_match"] == "name_only"


def test_discover_cards_skips_readable_asset_only_community_dirs_and_fails_closed(
    tmp_path, monkeypatch
):
    """#123: www/community/cardata image-only dirs are skipped; referenced/unreadable dirs stay."""
    www = tmp_path / "www"
    community = www / "community"

    # Asset-only directory (images, docs, vendor node_modules) without JS card sources.
    cardata = community / "cardata"
    cardata.mkdir(parents=True)
    (cardata / "car.png").write_bytes(b"png")
    (cardata / "README.md").write_text("assets", encoding="utf-8")
    (cardata / "node_modules").mkdir()
    (cardata / "node_modules" / "dep.js").write_text("export const dep = 1;\n", encoding="utf-8")

    # Empty unreferenced directory under www/community.
    (community / "empty-leftover").mkdir()

    # Empty directory that IS referenced by lovelace_resources must stay flagged.
    (community / "referenced-empty").mkdir()

    # Real JS card.
    real_card = community / "real-card"
    real_card.mkdir()
    (real_card / "real-card.js").write_text("export const ok = 1;\n", encoding="utf-8")

    # Directory that hits an unreadable subdirectory error during os.walk.
    unreadable_card = community / "unreadable-card"
    unreadable_card.mkdir()

    storage = tmp_path / ".storage"
    storage.mkdir()
    resources_path = storage / "lovelace_resources"
    resources_path.write_text(
        json.dumps(
            {
                "version": 1,
                "data": {
                    "items": [
                        {"type": "module", "url": "/hacsfiles/referenced-empty/card.js"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    real_walk = os.walk

    def fake_walk(directory, onerror=None, followlinks=False):
        if os.path.normpath(directory) == os.path.normpath(str(unreadable_card)):
            if onerror is not None:
                onerror(PermissionError("denied"))
            return iter(())
        return real_walk(directory, onerror=onerror, followlinks=followlinks)

    monkeypatch.setattr("custom_components.breakage_radar.discovery.os.walk", fake_walk)

    inventory = discover_card_inventory(
        str(community),
        www_dir=str(www),
        lovelace_resources_path=str(resources_path),
    )
    assert inventory["cards"] == ["real-card", "referenced-empty", "unreadable-card"]
    assert "cardata" not in inventory["cards"]
    assert "empty-leftover" not in inventory["cards"]

    monkeypatch.setattr("custom_components.breakage_radar.scanner._walk", lambda path, wanted: (
        ([], 1)
        if os.path.normpath(path) == os.path.normpath(str(unreadable_card))
        else ([], 0)
        if os.path.normpath(path) == os.path.normpath(str(community / "referenced-empty"))
        else ([(str(real_card / "real-card.js"), "real-card.js")], 0)
    ))
    scan = scan_cards(
        str(community),
        [_js_rule()],
        current_version="2026.9",
        www_dir=str(www),
        lovelace_resources_path=str(resources_path),
    )
    assert sorted(scan["cards"]) == ["real-card", "referenced-empty", "unreadable-card"]
    assert scan["cards"]["real-card"]["status"] == "clean"
    assert scan["cards"]["referenced-empty"]["status"] == "unknown"
    assert scan["cards"]["referenced-empty"]["reason"] == "no card source files found"
    assert scan["cards"]["unreadable-card"]["status"] == "unknown"
    assert scan["cards"]["unreadable-card"]["reason"] == "directory could not be fully read"


def test_discover_cards_ignores_non_js_lovelace_resources(tmp_path):
    www = tmp_path / "www"
    community = www / "community"
    (community / "asset-only-dir").mkdir(parents=True)
    (community / "asset-only-dir" / "bg.png").write_bytes(b"png")
    (www / "images").mkdir(parents=True)
    (www / "images" / "photo.png").write_bytes(b"png")

    storage = tmp_path / ".storage"
    storage.mkdir()
    resources_path = storage / "lovelace_resources"
    resources_path.write_text(
        json.dumps(
            {
                "version": 1,
                "data": {
                    "items": [
                        {"type": "module", "url": "/hacsfiles/asset-only-dir/bg.png"},
                        {"type": "module", "url": "/local/images/photo.png"},
                        {"type": "module", "url": "/local/data.json"},
                        {"type": "module", "url": "/local/types.d.ts"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    inventory = discover_card_inventory(
        str(community),
        www_dir=str(www),
        lovelace_resources_path=str(resources_path),
    )
    assert inventory["cards"] == []
    assert inventory["locations"] == {}
