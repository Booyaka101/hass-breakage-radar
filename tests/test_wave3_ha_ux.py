"""Tests for Wave 3 HA UX: household blast radius, runtime log correlation, and sidebar panel."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.breakage_radar import (
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.breakage_radar.config_flow import BreakageRadarOptionsFlow
from custom_components.breakage_radar.const import (
    CONF_ALERT_WINDOW_DAYS,
    CONF_SIDEBAR_PANEL,
    DOMAIN,
    PANEL_STATIC_URL,
    PANEL_URL_PATH,
)
from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
from custom_components.breakage_radar.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.breakage_radar.impact import collect_household_impact
from custom_components.breakage_radar.log_correlator import RuntimeLogCorrelator
from custom_components.breakage_radar.panel import WS_GET_REPORT, ws_get_report
from custom_components.breakage_radar.sensor import BreakageRadarSensor


def test_collect_household_impact_tolerates_minimal_stubs():
    assert collect_household_impact(None, ["alpha"]) == {
        "alpha": {
            "entity_count": 0,
            "device_count": 0,
            "config_entries": 0,
            "disabled": False,
        }
    }
    assert collect_household_impact(SimpleNamespace(), []) == {}
    assert collect_household_impact(SimpleNamespace(), ["alpha"]) == {
        "alpha": {
            "entity_count": 0,
            "device_count": 0,
            "config_entries": 0,
            "disabled": False,
        }
    }


def test_collect_household_impact_counts_entities_devices_entries_and_disabled(monkeypatch):
    entries_by_domain = {
        "alpha": [
            SimpleNamespace(entry_id="ce-a1", disabled_by=None),
            SimpleNamespace(entry_id="ce-a2", disabled_by="user"),
        ],
        "beta": [
            SimpleNamespace(entry_id="ce-b1", disabled_by="user"),
        ],
        "yaml_only": [],
    }
    fake_er = SimpleNamespace(
        entities={
            "sensor.a1": SimpleNamespace(platform="alpha", config_entry_id="ce-a1", device_id="dev-1"),
            "sensor.a2": SimpleNamespace(platform=None, config_entry_id="ce-a2", device_id="dev-1"),
            "light.b1": SimpleNamespace(platform="beta", config_entry_id="ce-b1", device_id="dev-2"),
            "switch.y1": SimpleNamespace(platform="yaml_only", config_entry_id=None, device_id="dev-y"),
        }
    )
    fake_dr = SimpleNamespace(
        devices={
            "dev-1": SimpleNamespace(id="dev-1", config_entries={"ce-a1", "ce-a2"}),
            "dev-1b": SimpleNamespace(id="dev-1b", config_entries={"ce-a2"}),
            "dev-2": SimpleNamespace(id="dev-2", config_entries={"ce-b1"}),
            "dev-y": SimpleNamespace(id="dev-y", config_entries=set()),
        }
    )
    monkeypatch.setattr(er, "async_get", lambda _h: fake_er)
    monkeypatch.setattr(dr, "async_get", lambda _h: fake_dr)

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda d: entries_by_domain.get(d, []),
        )
    )
    impact = collect_household_impact(hass, ["alpha", "beta", "yaml_only"])
    assert impact == {
        "alpha": {
            "entity_count": 2,
            "device_count": 2,
            "config_entries": 2,
            "disabled": False,
        },
        "beta": {
            "entity_count": 1,
            "device_count": 1,
            "config_entries": 1,
            "disabled": True,
        },
        "yaml_only": {
            "entity_count": 1,
            "device_count": 1,
            "config_entries": 0,
            "disabled": False,
        },
    }


def test_collect_household_impact_uses_supported_device_registry_helpers(monkeypatch):
    """#135: prefer dr.async_entries_for_config_entry without touching deprecated .devices or .config_entries."""
    entries_by_domain = {
        "alpha": [
            SimpleNamespace(entry_id="ce-a1", disabled_by=None),
            SimpleNamespace(entry_id="ce-a2", disabled_by=None),
        ],
        "yaml_only": [],
    }
    fake_er = SimpleNamespace(
        entities={
            "sensor.a1": SimpleNamespace(platform="alpha", config_entry_id="ce-a1", device_id="dev-1"),
            "switch.y1": SimpleNamespace(platform="yaml_only", config_entry_id=None, device_id="dev-y"),
        }
    )

    class _TrapDeviceEntry:
        def __init__(self, dev_id: str, config_entry_id: str | None) -> None:
            self.id = dev_id
            self.config_entry_id = config_entry_id

        @property
        def config_entries(self):
            raise AssertionError("DeviceEntry.config_entries is deprecated in HA 2027.10")

    devices_by_id = {
        "dev-1": _TrapDeviceEntry("dev-1", "ce-a1"),
        "dev-1b": _TrapDeviceEntry("dev-1b", "ce-a2"),
        "dev-y": _TrapDeviceEntry("dev-y", None),
    }

    class _TrapDeviceRegistry:
        @property
        def devices(self):
            raise AssertionError("device_registry.devices should not be needed when helper API exists")

        def async_get(self, dev_id: str):
            return devices_by_id.get(dev_id)

    def _entries_for_ce(registry, ce_id: str):
        assert isinstance(registry, _TrapDeviceRegistry)
        return [d for d in devices_by_id.values() if d.config_entry_id == ce_id]

    monkeypatch.setattr(er, "async_get", lambda _h: fake_er)
    monkeypatch.setattr(dr, "async_get", lambda _h: _TrapDeviceRegistry())
    monkeypatch.setattr(dr, "async_entries_for_config_entry", _entries_for_ce, raising=False)

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda d: entries_by_domain.get(d, []))
    )
    assert collect_household_impact(hass, ["alpha", "yaml_only"]) == {
        "alpha": {"entity_count": 1, "device_count": 2, "config_entries": 2, "disabled": False},
        "yaml_only": {"entity_count": 1, "device_count": 1, "config_entries": 0, "disabled": False},
    }


def test_collect_household_impact_iterable_devices_and_config_entry_id_fallback(monkeypatch):
    """#135: fallback iteration uses __iter__ (never .values()) and prefers config_entry_id."""
    entries_by_domain = {"alpha": [SimpleNamespace(entry_id="ce-a1", disabled_by=None)]}
    fake_er = SimpleNamespace(entities={})

    class _ModernDevice:
        def __init__(self, dev_id: str, ce_id: str | None) -> None:
            self.id = dev_id
            self.config_entry_id = ce_id

        @property
        def config_entries(self):
            raise AssertionError("DeviceEntry.config_entries must not be accessed")

    class _DeprecatedDevicesView:
        def __init__(self, entries) -> None:
            self._entries = list(entries)

        def __iter__(self):
            return iter(self._entries)

        def __getattr__(self, name: str):
            raise AssertionError(f"Deprecated DeviceRegistry.devices.{name} accessed")

    fake_dr = SimpleNamespace(
        devices=_DeprecatedDevicesView([_ModernDevice("dev-1", "ce-a1")])
    )
    monkeypatch.setattr(er, "async_get", lambda _h: fake_er)
    monkeypatch.setattr(dr, "async_get", lambda _h: fake_dr)
    monkeypatch.setattr(dr, "async_entries_for_config_entry", None, raising=False)

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda d: entries_by_domain.get(d, []))
    )
    assert collect_household_impact(hass, ["alpha"]) == {
        "alpha": {"entity_count": 0, "device_count": 1, "config_entries": 1, "disabled": False}
    }


def test_runtime_log_correlator_matches_deprecation_events_without_raw_logs():
    correlator = RuntimeLogCorrelator(known_domains=["gamma_tracker"])
    assert correlator.async_subscribe(SimpleNamespace()) is None

    # Frame report_usage warning for custom integration 'localtuya'
    matched_frame = correlator.handle_event(
        SimpleNamespace(
            time_fired=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
            data={
                "name": "homeassistant.helpers.frame",
                "message": [
                    "Detected that custom integration 'localtuya' calls async_forward_entry_setup. "
                    "This will stop working in Home Assistant 2026.8."
                ],
                "source": ["custom_components/localtuya/config_flow.py", 12],
                "level": "WARNING",
            },
        )
    )
    assert matched_frame is True

    # Direct logger with breaks_in_ha_version and secret-like token in message (must NOT be stored!)
    matched_direct = correlator.handle_event(
        SimpleNamespace(
            time_fired=datetime(2026, 11, 2, 12, 30, tzinfo=UTC),
            data={
                "name": "custom_components.localtuya.light",
                "message": "Deprecated API token=ghp_supersecret123 breaks_in_ha_version 2026.5",
            },
        )
    )
    assert matched_direct is True

    # Known domain fallback match
    matched_known = correlator.handle_event(
        {
            "name": "homeassistant.helpers.frame",
            "message": "gamma_tracker uses deprecated setup_scanner (breaks in 2027.1)",
            "timestamp": 1793620000.0,
        }
    )
    assert matched_known is True

    # Non-deprecation runtime error must be ignored
    ignored_err = correlator.handle_event(
        SimpleNamespace(
            data={
                "name": "custom_components.localtuya.sensor",
                "message": ["Connection timed out talking to 192.168.1.55"],
                "level": "ERROR",
            }
        )
    )
    assert ignored_err is False

    snap = correlator.snapshot()
    assert set(snap) == {"gamma_tracker", "localtuya"}
    assert snap["localtuya"]["count"] == 2
    assert snap["localtuya"]["last_seen"] == "2026-11-02T12:30:00+00:00"
    assert snap["localtuya"]["releases"] == ["2026.5", "2026.8"]
    assert snap["gamma_tracker"]["count"] == 1
    assert snap["gamma_tracker"]["releases"] == ["2027.1"]

    serialized = json.dumps(snap)
    assert "ghp_supersecret123" not in serialized
    assert "async_forward_entry_setup" not in serialized
    assert "192.168.1.55" not in serialized
    assert set(snap["localtuya"]) == {"count", "last_seen", "releases"}

    # Exclusion filtering respects ignored/snoozed domains
    assert list(correlator.snapshot(exclude_domains={"localtuya"})) == ["gamma_tracker"]


def test_coordinator_and_diagnostics_expose_impact_and_runtime_activity(
    tmp_path, fixtures_dir, sample_index, monkeypatch
):
    components = tmp_path / "custom_components"
    shutil.copytree(
        fixtures_dir / "true_positive" / "custom_components" / "fixture_tracker",
        components / "fixture_tracker",
    )
    (components / "fixture_tracker" / "manifest.json").write_text(
        json.dumps({"domain": "fixture_tracker", "version": "0.1.0"}),
        encoding="utf-8",
    )

    fake_er = SimpleNamespace(
        entities={
            "device_tracker.ft": SimpleNamespace(
                platform="fixture_tracker", config_entry_id="ce-ft", device_id="dev-ft"
            )
        }
    )
    fake_dr = SimpleNamespace(
        devices={"dev-ft": SimpleNamespace(id="dev-ft", config_entries={"ce-ft"})}
    )
    monkeypatch.setattr(er, "async_get", lambda _h: fake_er)
    monkeypatch.setattr(dr, "async_get", lambda _h: fake_dr)

    listeners = {}
    unsubs = []

    def fake_listen(event_type, cb):
        listeners[event_type] = cb
        return lambda: unsubs.append(event_type)

    hass = SimpleNamespace(
        config=SimpleNamespace(
            path=lambda *parts: str(components)
            if parts and parts[0] == "custom_components"
            else str(tmp_path.joinpath(*parts))
        ),
        config_entries=SimpleNamespace(
            async_entries=lambda d: [SimpleNamespace(entry_id="ce-ft", disabled_by=None)]
            if d == "fixture_tracker"
            else ([SimpleNamespace(entry_id="e1", options={})] if d == DOMAIN else []),
            async_forward_entry_setups=lambda e, p: asyncio.sleep(0),
            async_unload_platforms=lambda e, p: asyncio.sleep(0, result=True),
        ),
        services=SimpleNamespace(
            has_service=lambda d, s: False,
            async_register=lambda *a, **kw: None,
        ),
        bus=SimpleNamespace(async_listen=fake_listen),
        states=SimpleNamespace(get=lambda _id: None),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: coro,
    )

    correlator = RuntimeLogCorrelator()
    coord = BreakageRadarCoordinator(hass, log_correlator=correlator)
    coord._fetch_index = lambda: asyncio.sleep(0, result=sample_index)

    unsub = correlator.async_subscribe(hass)
    assert unsub is not None
    listeners["system_log_event"](
        SimpleNamespace(
            time_fired=datetime(2026, 11, 5, 8, 0, tzinfo=UTC),
            data={
                "name": "homeassistant.helpers.frame",
                "message": "Detected that custom integration 'fixture_tracker' uses legacy API (2027.5)",
            },
        )
    )

    # Execute update + drain background scan task cleanly
    tasks = []
    hass.async_create_background_task = lambda coro, name=None: (tasks.append(coro), coro)[1]

    async def run_all():
        await coord._async_update_data()
        await tasks.pop()
        hass.data[DOMAIN] = {"e1": coord}
        diag = await async_get_config_entry_diagnostics(hass, SimpleNamespace(entry_id="e1"))
        return coord.data, diag

    report, diag = asyncio.run(run_all())

    assert report["impact"] == {
        "fixture_tracker": {
            "entity_count": 1,
            "device_count": 1,
            "config_entries": 1,
            "disabled": False,
        }
    }
    assert report["runtime_activity"]["fixture_tracker"]["count"] == 1
    assert report["runtime_activity"]["fixture_tracker"]["releases"] == ["2027.5"]
    assert diag["impact"] == report["impact"]
    assert diag["runtime_activity"] == report["runtime_activity"]

    # Existing sensor native_value and attributes must stay intact
    sensor = BreakageRadarSensor(coord, SimpleNamespace(entry_id="e1"))
    assert sensor.native_value == 1
    assert "impact" not in sensor.extra_state_attributes
    assert "runtime_activity" not in sensor.extra_state_attributes

    unsub()
    assert unsubs == ["system_log_event"]


def test_websocket_get_report_requires_admin_and_bypasses_sensor_caps():
    many_details = [
        {
            "domain": f"comp_{i}",
            "kind": "integration",
            "rule_id": "legacy-api",
            "breaks_in": "2027.5",
            "when": "upcoming",
            "file": f"custom_components/comp_{i}/sensor.py",
            "line": i + 1,
            "confidence": "high",
            "source": "local",
            "message": f"Deprecated symbol usage #{i} token=ghp_1234567890abcdef",
            "learn_more": "https://developers.home-assistant.io/blog/",
        }
        for i in range(55)
    ]
    correlator = RuntimeLogCorrelator()
    correlator.handle_event(
        {
            "name": "custom_components.comp_0",
            "message": "Deprecated breaks_in_ha_version 2027.5",
            "timestamp": 1793620000.0,
        }
    )
    report = {
        "installed_count": 55,
        "affected_count": 55,
        "affected_domains": [f"comp_{i}" for i in range(55)],
        "affected_cards": [],
        "installed_versions": {f"comp_{i}": "1.0.0" for i in range(55)},
        "details": many_details,
        "total_findings": 55,
        "broken_now": {},
        "imminent": {},
        "broken_now_cards": {},
        "imminent_cards": {},
        "links": {},
        "card_links": {},
        "upgrade_preview": {
            "status": "action_needed",
            "target_release": "2027.5",
            "last_scan": "2026-12-13T10:15:00+00:00",
            "last_complete_check": None,
            "full_local_scan": False,
        },
        "impact": {
            "comp_0": {"entity_count": 4, "device_count": 2, "config_entries": 1, "disabled": False}
        },
        "available_updates": {"comp_0": "2.0.0"},
        "core_update_version": "2027.5.0",
        "repair_ignored_domains": (),
    }
    coord = SimpleNamespace(
        data=report,
        log_correlator=correlator,
        is_scanning=False,
        last_update_success=True,
        last_error=None,
        index_url="https://example.invalid/index.json",
    )
    hass = SimpleNamespace(data={DOMAIN: {"e1": coord}})

    results = []
    errors = []

    def make_conn(is_admin):
        return SimpleNamespace(
            user=SimpleNamespace(is_admin=is_admin),
            send_result=lambda msg_id, payload: results.append((msg_id, payload)),
            send_error=lambda msg_id, code, message: errors.append((msg_id, code, message)),
        )

    # Non-admin must be rejected
    ws_get_report(hass, make_conn(False), {"id": 1, "type": WS_GET_REPORT})
    assert errors == [(1, "unauthorized", "Unauthorized")]
    assert results == []

    # Admin receives full 55-row report + impact + live runtime_activity + scrubbed drafts
    ws_get_report(hass, make_conn(True), {"id": 2, "type": WS_GET_REPORT})
    assert len(results) == 1
    msg_id, payload = results[0]
    assert msg_id == 2
    assert len(payload["report"]["details"]) == 55
    assert payload["upgrade_preview"]["status"] == "action_needed"
    assert payload["last_scan"] == "2026-12-13T10:15:00+00:00"
    assert payload["last_complete_check"] is None
    assert payload["full_local_scan"] is False
    assert payload["impact"]["comp_0"]["entity_count"] == 4
    assert payload["runtime_activity"]["comp_0"]["count"] == 1
    assert payload["available_updates"] == {"comp_0": "2.0.0"}
    assert "ghp_1234567890abcdef" not in payload["issue_drafts"]["integration:comp_0"]
    json.dumps(payload)

    # Unconfigured hass returns not_configured error
    errors.clear()
    ws_get_report(SimpleNamespace(data={}), make_conn(True), {"id": 3, "type": WS_GET_REPORT})
    assert errors[0][0] == 3
    assert errors[0][1] == "not_configured"


def test_sidebar_panel_options_and_lifecycle_on_load_reload_unload(
    tmp_path, sample_index, monkeypatch
):
    from custom_components.breakage_radar import panel as panel_mod

    # OptionsFlow defaults to False and persists True/False cleanly
    flow = BreakageRadarOptionsFlow()
    form = asyncio.run(flow.async_step_init())
    field = next(k for k in form["data_schema"].schema if k == CONF_SIDEBAR_PANEL)
    default_val = field.default() if callable(field.default) else field.default
    assert default_val is False

    saved_on = asyncio.run(
        flow.async_step_init({CONF_ALERT_WINDOW_DAYS: "30", CONF_SIDEBAR_PANEL: True})
    )
    assert saved_on["data"][CONF_SIDEBAR_PANEL] is True

    saved_off = asyncio.run(
        flow.async_step_init({CONF_ALERT_WINDOW_DAYS: "30", CONF_SIDEBAR_PANEL: False})
    )
    assert CONF_SIDEBAR_PANEL not in saved_off["data"]

    # Track static, panel, remove, and bus unsub calls
    static_calls = []
    panel_calls = []
    remove_calls = []
    bus_unsubs = []

    async def fake_static(paths):
        static_calls.append(paths)

    async def fake_register_panel(hass, **kwargs):
        panel_calls.append(kwargs)

    def fake_remove_panel(hass, url_path):
        remove_calls.append(url_path)

    monkeypatch.setattr(panel_mod.panel_custom, "async_register_panel", fake_register_panel)
    monkeypatch.setattr(panel_mod.frontend, "async_remove_panel", fake_remove_panel)

    components = tmp_path / "custom_components"
    components.mkdir()

    def make_entry(sidebar_enabled: bool):
        on_unload = []
        return SimpleNamespace(
            entry_id="entry-ux",
            options={CONF_SIDEBAR_PANEL: sidebar_enabled} if sidebar_enabled else {},
            async_on_unload=on_unload.append,
            add_update_listener=lambda cb: (lambda: None),
            _on_unload=on_unload,
        )

    tasks = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(components if parts == ("custom_components",) else tmp_path.joinpath(*parts))),
        config_entries=SimpleNamespace(
            async_entries=lambda d: [],
            async_forward_entry_setups=lambda e, p: asyncio.sleep(0),
            async_unload_platforms=lambda e, p: asyncio.sleep(0, result=True),
        ),
        services=SimpleNamespace(
            has_service=lambda d, s: False,
            async_register=lambda *a, **kw: None,
        ),
        http=SimpleNamespace(async_register_static_paths=fake_static),
        bus=SimpleNamespace(async_listen=lambda ev, cb: (lambda: bus_unsubs.append(ev))),
        states=SimpleNamespace(get=lambda _id: None),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: (tasks.append(coro), coro)[1],
    )

    async def fake_first_refresh(self):
        self.data = await self._async_update_data()
        self.last_update_success = True

    monkeypatch.setattr(
        BreakageRadarCoordinator,
        "_fetch_index",
        lambda self: asyncio.sleep(0, result=sample_index),
    )
    monkeypatch.setattr(
        BreakageRadarCoordinator,
        "async_config_entry_first_refresh",
        fake_first_refresh,
        raising=False,
    )
    monkeypatch.setattr(
        BreakageRadarCoordinator,
        "async_add_listener",
        lambda self, cb: (lambda: None),
        raising=False,
    )

    async def run_lifecycle():
        assert await async_setup(hass, {}) is True
        assert WS_GET_REPORT in hass.data["websocket_api_commands"]

        # 1. Setup with sidebar_panel=False: no static or panel registration
        entry_off = make_entry(False)
        assert await async_setup_entry(hass, entry_off) is True
        for task in tasks:
            await task
        tasks.clear()
        assert static_calls == []
        assert panel_calls == []
        assert len(entry_off._on_unload) == 3  # log_correlator unsub + listener + update listener
        assert await async_unload_entry(hass, entry_off) is True
        assert DOMAIN not in hass.data
        assert remove_calls == []

        # 2. Setup with sidebar_panel=True: registers static path + panel
        entry_on = make_entry(True)
        assert await async_setup_entry(hass, entry_on) is True
        for task in tasks:
            await task
        tasks.clear()
        assert len(static_calls) == 1
        assert static_calls[0][0].url_path == PANEL_STATIC_URL
        assert len(panel_calls) == 1
        assert panel_calls[0]["frontend_url_path"] == PANEL_URL_PATH
        from custom_components.breakage_radar.const import INTEGRATION_VERSION

        assert panel_calls[0]["module_url"] == f"{PANEL_STATIC_URL}?v={INTEGRATION_VERSION}"
        assert panel_calls[0]["require_admin"] is True

        # 3. Unload removes sidebar panel, keeps static path guarded across reload
        assert await async_unload_entry(hass, entry_on) is True
        assert remove_calls == [PANEL_URL_PATH]
        assert DOMAIN not in hass.data

        # 4. Reload back with sidebar_panel=True: static path NOT re-registered, panel IS
        entry_reload = make_entry(True)
        assert await async_setup_entry(hass, entry_reload) is True
        for task in tasks:
            await task
        tasks.clear()
        assert len(static_calls) == 1
        assert len(panel_calls) == 2

    asyncio.run(run_lifecycle())


def test_manifest_translations_and_frontend_js_validity(repo_root):
    base = repo_root / "custom_components" / "breakage_radar"
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["dependencies"] == ["http", "panel_custom", "websocket_api"]
    keys_after_name = list(manifest.keys())[2:]
    assert keys_after_name == sorted(keys_after_name)

    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    english = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings == english
    assert CONF_SIDEBAR_PANEL in strings["options"]["step"]["init"]["data"]
    assert CONF_SIDEBAR_PANEL in strings["options"]["step"]["init"]["data_description"]

    js_path = base / "frontend" / "breakage-radar-panel.js"
    assert js_path.exists()
    js_src = js_path.read_text(encoding="utf-8")
    assert "\u2014" not in js_src
    assert "breakage-radar-panel" in js_src
    assert "breakage_radar/get_report" in js_src
    assert "callService" in js_src
    assert "available_update_version" in js_src
    assert "coverage_counts" in js_src
    assert "unchecked_details" in js_src
    assert "escapeHtml" in js_src

    node_check = subprocess.run(
        ["node", "--check", str(js_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert node_check.returncode == 0, node_check.stderr


def test_panel_renders_full_coverage_breakdown_and_escapes_html(repo_root):
    js_path = repo_root / "custom_components" / "breakage_radar" / "frontend" / "breakage-radar-panel.js"
    unchecked_rows = [
        {
            "kind": "cards",
            "name": f"card-gap-{i}",
            "state": "not_checked" if i < 4 else ("partial_local" if i < 8 else "public_index_only"),
            "reason": "0/2 files checked. Only minified bundles were available to scan",
            "index_match": (
                "unverified" if i == 0
                else "hash_mismatch" if i == 1
                else "none" if i < 4
                else "ambiguous" if i == 4
                else "hash_match" if i == 8
                else "name_only"
            ),
            "has_local_source": True,
        }
        for i in range(16)
    ]
    unchecked_rows.append(
        {
            "kind": "integrations",
            "name": "xss_<img src=x onerror=alert(1)>",
            "state": "partial_local",
            "reason": "205/206 files checked. <script>bad()</script>",
            "index_match": "none",
        }
    )
    payload = {
        "configured": True,
        "has_report": True,
        "is_scanning": False,
        "last_update_success": True,
        "report": {
            "installed_count": 52,
            "affected_count": 0,
            "broken_now_count": 0,
            "imminent_count": 0,
            "cards_installed_count": 20,
            "total_findings": 0,
            "details": [],
            "scan_coverage": {
                "cards": {
                    "components": {
                        "custom-remote-card": {
                            "status": "clean",
                            "verification_source": "github_archive",
                            "remote_repo": "owner/custom-remote-card",
                            "remote_ref": "1.2.3",
                        }
                    }
                }
            },
        },
        "upgrade_preview": {
            "target_release": "2027.1",
            "status": "no_blockers_limited",
            "coverage_state": "limited",
            "coverage_counts": {
                "locally_checked": 35,
                "partial_local": 4,
                "public_index_only": 9,
                "not_checked": 4,
            },
            "unchecked_details": unchecked_rows,
        },
    }
    driver = """
const fs = require("fs");
let registeredCtor = null;
global.HTMLElement = class {
  attachShadow() {
    this.shadowRoot = {
      innerHTML: "",
      getElementById() { return null; },
      querySelectorAll() { return []; },
    };
    return this.shadowRoot;
  }
};
global.customElements = {
  get() { return undefined; },
  define(_name, ctor) { registeredCtor = ctor; },
};
eval(fs.readFileSync(process.env.PANEL_JS, "utf8"));
const el = new registeredCtor();
el._payload = JSON.parse(process.env.PANEL_PAYLOAD);
el._render();
process.stdout.write(el.shadowRoot.innerHTML);
"""
    proc = subprocess.run(
        ["node", "-e", driver],
        env={
            **os.environ,
            "PANEL_JS": str(js_path),
            "PANEL_PAYLOAD": json.dumps(payload),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    html = proc.stdout
    assert "Coverage breakdown" in html
    assert "Checked locally" in html
    assert "Public index only (not checked locally)" in html
    assert ">35<" in html
    assert ">9<" in html
    assert "17 coverage gaps" in html
    for i in range(16):
        assert f"card-gap-{i}" in html
    assert "Public source verified (hash match)" in html
    assert "Public index: hash mismatch" in html
    assert "Public index: unverified (minified)" in html
    assert "Public source passed (name match)" in html
    assert "Public index: ambiguous match" in html
    assert "Local files found" in html
    assert "Integration" in html
    assert "xss_&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;script&gt;bad()&lt;/script&gt;" in html
    assert "<script>bad()</script>" not in html
    assert "<img src=x" not in html
    assert "Verified via GitHub source archive at installed version" in html
    assert "custom-remote-card (owner/custom-remote-card@1.2.3)" in html
    assert html.index("</table>") < html.index('<details class="remote-provenance">')
    assert "@container radar-root" in html
    assert "@media (pointer: coarse)" in html
    assert ":focus-visible" in html
    assert 'data-label="Component"' in html
    assert 'role="region"' in html
    assert 'aria-label="Search integrations, cards, file paths, rules, or messages"' in html
    assert "<ha-menu-button>" not in html


def test_panel_renders_menu_button_only_when_narrow_and_syncs_props(repo_root):
    js_path = repo_root / "custom_components" / "breakage_radar" / "frontend" / "breakage-radar-panel.js"
    driver = """
const fs = require("fs");
let registeredCtor = null;
const menuEl = { hass: null, narrow: false };
global.HTMLElement = class {
  attachShadow() {
    this.shadowRoot = {
      innerHTML: "",
      getElementById() { return null; },
      querySelector(sel) { return sel === "ha-menu-button" ? menuEl : null; },
      querySelectorAll() { return []; },
    };
    return this.shadowRoot;
  }
};
global.customElements = {
  get() { return undefined; },
  define(_name, ctor) { registeredCtor = ctor; },
};
eval(fs.readFileSync(process.env.PANEL_JS, "utf8"));
const el = new registeredCtor();
const fakeHass = { states: {}, callWS: async () => ({}) };
el.narrow = true;
const narrowHtml = el.shadowRoot.innerHTML;
el.hass = fakeHass;
process.stdout.write(JSON.stringify({
  hasMenu: narrowHtml.includes("<ha-menu-button></ha-menu-button>"),
  hassSynced: menuEl.hass === fakeHass,
  narrowSynced: menuEl.narrow === true,
}));
"""
    proc = subprocess.run(
        ["node", "-e", driver],
        env={**os.environ, "PANEL_JS": str(js_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result == {"hasMenu": True, "hassSynced": True, "narrowSynced": True}


def test_panel_renders_last_scan_and_honest_full_coverage_states(repo_root):
    js_path = repo_root / "custom_components" / "breakage_radar" / "frontend" / "breakage-radar-panel.js"
    driver = """
const fs = require("fs");
let registeredCtor = null;
global.HTMLElement = class {
  attachShadow() {
    this.shadowRoot = {
      innerHTML: "",
      getElementById() { return null; },
      querySelectorAll() { return []; },
    };
    return this.shadowRoot;
  }
};
global.customElements = {
  get() { return undefined; },
  define(_name, ctor) { registeredCtor = ctor; },
};
eval(fs.readFileSync(process.env.PANEL_JS, "utf8"));

function render(payload) {
  const el = new registeredCtor();
  el._payload = payload;
  el._render();
  return el.shadowRoot.innerHTML;
}

const limitedHtml = render({
  configured: true,
  has_report: true,
  is_scanning: false,
  last_update_success: true,
  report: { details: [] },
  upgrade_preview: {
    target_release: "2027.1",
    status: "no_blockers_limited",
    coverage_state: "limited",
    last_scan: "2026-12-13T10:30:00+00:00",
    last_complete_check: null,
    full_local_scan: false,
  },
});

const completeHtml = render({
  configured: true,
  has_report: true,
  is_scanning: false,
  last_update_success: true,
  report: { details: [] },
  upgrade_preview: {
    target_release: "2027.1",
    status: "no_known_blockers",
    coverage_state: "complete",
    last_scan: "2026-12-13T10:30:00+00:00",
    last_complete_check: "2026-12-13T10:30:00+00:00",
    full_local_scan: true,
  },
});

const initialHtml = render({
  configured: true,
  has_report: true,
  is_scanning: true,
  last_update_success: true,
  report: { details: [] },
  upgrade_preview: {
    target_release: "2027.1",
    status: "scanning",
    coverage_state: "checking",
    last_scan: null,
    last_complete_check: null,
    full_local_scan: false,
  },
});

process.stdout.write(JSON.stringify({ limitedHtml, completeHtml, initialHtml }));
"""
    proc = subprocess.run(
        ["node", "-e", driver],
        env={**os.environ, "PANEL_JS": str(js_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    limited = out["limitedHtml"]
    assert "Last full scan: Never" not in limited
    assert "Last scan:" in limited
    assert '<time datetime="2026-12-13T10:30:00+00:00">' in limited
    assert "Full coverage: <strong>Not reached (limited)</strong>" in limited

    complete = out["completeHtml"]
    assert complete.count('<time datetime="2026-12-13T10:30:00+00:00">') == 2
    assert "Not reached" not in complete

    initial = out["initialHtml"]
    assert "Last scan: <strong>Not yet</strong>" in initial
    assert "Full coverage: <strong>Not yet</strong>" in initial


def test_ws_payload_falls_back_to_coordinator_timestamps():
    from custom_components.breakage_radar.panel import build_ws_report_payload

    scan_dt = datetime(2026, 12, 13, 9, 45, tzinfo=UTC)
    coord = SimpleNamespace(
        data={"details": [], "upgrade_preview": {"status": "no_known_blockers", "full_local_scan": True}},
        log_correlator=None,
        is_scanning=False,
        last_update_success=True,
        last_error=None,
        index_url="https://example.invalid/index.json",
        _last_scan=scan_dt,
        _last_complete_check=scan_dt,
    )
    payload = build_ws_report_payload(SimpleNamespace(data={}), None, coord)
    assert payload["last_scan"] == scan_dt.isoformat()
    assert payload["last_complete_check"] == scan_dt.isoformat()
    assert payload["full_local_scan"] is True


def test_panel_button_unique_id_lookup_target_release_and_sensor_sort(repo_root):
    from custom_components.breakage_radar.panel import _resolve_scan_button_entity_id
    from custom_components.breakage_radar.sensor import _checklist_attributes

    seen_lookups = []

    class _FakeER:
        def async_get_entity_id(self, domain, platform, unique_id):
            seen_lookups.append((domain, platform, unique_id))
            if unique_id == f"{DOMAIN}_entry-9_scan_now":
                return "button.custom_renamed_scan"
            return None

    orig_get = er.async_get
    try:
        er.async_get = lambda _hass: _FakeER()
        resolved = _resolve_scan_button_entity_id(SimpleNamespace(), "entry-9")
    finally:
        er.async_get = orig_get
    assert resolved == "button.custom_renamed_scan"
    assert seen_lookups == [("button", DOMAIN, f"{DOMAIN}_entry-9_scan_now")]

    attrs = _checklist_attributes(
        {
            "target_release": "2027.8",
            "coverage_state": "limited",
            "next_step": "review_unchecked_files",
            "unchecked_details": [
                {"kind": "cards", "name": "z-plain", "has_local_source": True, "index_match": "none"},
                {"kind": "cards", "name": "a-hashed", "has_local_source": True, "index_match": "hash_match"},
            ],
        }
    )
    assert attrs["plan_test"].startswith("a-hashed")

    js_path = repo_root / "custom_components" / "breakage_radar" / "frontend" / "breakage-radar-panel.js"
    driver = """
const fs = require("fs");
let registeredCtor = null;
global.HTMLElement = class {
  attachShadow() {
    this.shadowRoot = {
      innerHTML: "",
      getElementById() { return null; },
      querySelectorAll() { return []; },
    };
    return this.shadowRoot;
  }
};
global.customElements = {
  get() { return undefined; },
  define(_name, ctor) { registeredCtor = ctor; },
};
eval(fs.readFileSync(process.env.PANEL_JS, "utf8"));
const el = new registeredCtor();
el._payload = {
  configured: true,
  has_report: true,
  is_scanning: false,
  last_update_success: true,
  report: { earliest_release: "2027.6", details: [] },
  upgrade_preview: { target_release: "", status: "incomplete", coverage_state: "limited" },
};
el._render();
process.stdout.write(el.shadowRoot.innerHTML);
"""
    proc = subprocess.run(
        ["node", "-e", driver],
        env={**os.environ, "PANEL_JS": str(js_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Target release: <strong>Not set</strong>" in proc.stdout
    assert "Target release: <strong>2027.6</strong>" not in proc.stdout


def _run_panel_node(repo_root, body_js: str) -> str:
    """Evaluate breakage-radar-panel.js under a minimal Node DOM stub and run body_js."""
    js_path = (
        repo_root / "custom_components" / "breakage_radar" / "frontend" / "breakage-radar-panel.js"
    )
    harness = """
const fs = require("fs");
let registeredCtor = null;
global.HTMLElement = class {
  attachShadow() {
    this.shadowRoot = {
      innerHTML: "",
      getElementById() { return null; },
      querySelectorAll() { return []; },
    };
    return this.shadowRoot;
  }
};
global.customElements = {
  get() { return undefined; },
  define(_name, ctor) { registeredCtor = ctor; },
};
eval(fs.readFileSync(process.env.PANEL_JS, "utf8"));
""" + body_js
    proc = subprocess.run(
        ["node", "-e", harness],
        env={**os.environ, "PANEL_JS": str(js_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_panel_ux_improvements_ws_scan_errors_and_repairs_draft_polish(repo_root):
    from custom_components.breakage_radar.panel import build_ws_report_payload
    from custom_components.breakage_radar.repairs import build_issue_draft

    # 1. panel.py surfaces non-empty scan_errors
    coord = SimpleNamespace(
        data={"details": [], "upgrade_preview": {"status": "incomplete"}},
        log_correlator=None,
        is_scanning=False,
        last_update_success=True,
        last_error=None,
        scan_errors={"cards": "Card directory unreadable", "integrations": ""},
        index_url="https://example.invalid/index.json",
    )
    ws_payload = build_ws_report_payload(SimpleNamespace(data={}), None, coord)
    assert ws_payload["scan_errors"] == {"cards": "Card directory unreadable"}

    # 2. repairs.py sanitizes triple backticks and notes > MAX_DRAFT_FINDINGS
    many_details = [
        {
            "domain": "sample_comp",
            "kind": "integration",
            "rule_id": f"rule-{i}",
            "breaks_in": "2027.5",
            "file": "custom_components/sample_comp/init.py",
            "line": i + 1,
            "message": "bad ```code``` block" if i == 0 else f"msg {i}",
        }
        for i in range(7)
    ]
    draft = build_issue_draft({"details": many_details}, "sample_comp", "integration", "2027.5")
    assert "```" not in draft
    assert "'''code'''" in draft
    assert "...and 2 more findings" in draft

    # 3. Node tests for panel.js UX improvements
    out_raw = _run_panel_node(
        repo_root,
        """
// A: Initial error state renders retry card and omits all-zero stats
const errEl = new registeredCtor();
errEl._error = "WS failed";
errEl._render();
const errHtml = errEl.shadowRoot.innerHTML;

// B: Truncation, semantic badges, next_step, options hints, live filter count, empty filter reset, scrubDraftText
const okEl = new registeredCtor();
okEl._remoteProvenanceOpen = true;
okEl._filters.search = "nonexistent-filter-term";
okEl._payload = {
  configured: true,
  has_report: true,
  is_scanning: false,
  last_update_success: true,
  scan_errors: { cards: "Permission denied on www/community" },
  report: {
    total_findings: 250,
    details_truncated: true,
    details: [
      {
        domain: "my_comp",
        kind: "integration",
        when: "imminent",
        breaks_in: "2027.5",
        file: "custom_components/my_comp/init.py",
        line: 10,
        rule_id: "r1",
        message: "Uses deprecated API",
      },
    ],
    scan_coverage: {
      cards: {
        components: {
          "remote-card": {
            status: "clean",
            verification_source: "github_archive",
            remote_repo: "owner/remote-card",
            remote_ref: "1.0.0",
          },
        },
      },
    },
  },
  upgrade_preview: {
    target_release: "",
    status: "action_needed_incomplete",
    coverage_state: "limited",
    next_step: "review_unchecked_files",
    coverage_counts: { locally_checked: 1, partial_local: 1, public_index_only: 1, not_checked: 1 },
    unchecked_details: [
      { kind: "cards", name: "c1", state: "public_index_only", reason: "ok", index_match: "hash_match", has_local_source: true },
      { kind: "cards", name: "c2", state: "not_checked", reason: "individual files over the byte limit", index_match: "hash_mismatch", has_local_source: true },
      { kind: "cards", name: "c3", state: "not_checked", reason: "none", index_match: "none", has_local_source: true },
    ],
  },
};
okEl._render();
const okHtml = okEl.shadowRoot.innerHTML;

// C: Non-empty table scroll, busy disabled buttons, Starting scan..., Copied!
okEl._filters.search = "";
okEl._busyAction = "button.press";
okEl._copiedKey = "integration:my_comp";
okEl._render();
const busyHtml = okEl.shadowRoot.innerHTML;
const scrubbed = scrubDraftText("Bearer secret_token_12345 sk-1234567890abcdef1234 /home/alice/config/custom_components/x/a.py");

process.stdout.write(JSON.stringify({ errHtml, okHtml, busyHtml, scrubbed }));
""",
    )
    out = json.loads(out_raw)

    err_html = out["errHtml"]
    assert "retry-card" in err_html
    assert 'data-action="retry-fetch"' in err_html
    assert "Installed integrations" not in err_html
    assert "No compatibility findings reported." not in err_html

    ok_html = out["okHtml"]
    assert "Local scan issues: Permission denied on www/community" in ok_html
    assert "Showing the first 1 of 250 findings" in ok_html
    assert "Configure in Options" in ok_html
    assert "Next step:" in ok_html
    assert "Review coverage gaps below before upgrading" in ok_html
    assert "Adjust scan limits or GitHub source in Options" in ok_html
    assert '<span class="badge badge-info">Public source verified (hash match)</span>' in ok_html
    assert '<span class="badge badge-warn">Public index: hash mismatch</span>' in ok_html
    assert '<span class="badge badge-muted">Public index: no match</span>' in ok_html
    assert 'role="status" aria-live="polite">Showing 0 of 1 findings' in ok_html
    assert 'data-action="reset-filters"' in ok_html
    assert '<h2 class="section-title">Compatibility findings</h2>' in ok_html
    assert '<div class="table-wrap table-scroll" tabindex="0">' not in ok_html  # empty filtered state
    assert '<details class="remote-provenance" open>' in ok_html

    busy_html = out["busyHtml"]
    assert '<div class="table-wrap table-scroll" tabindex="0">' in busy_html
    assert "Starting scan..." in busy_html
    assert ">Copied!</button>" in busy_html
    assert 'data-action="snooze" data-domain="my_comp" aria-label="Snooze my_comp for 30 days" disabled' in busy_html

    scrubbed = out["scrubbed"]
    assert "secret_token_12345" not in scrubbed
    assert "sk-1234567890abcdef1234" not in scrubbed
    assert "/home/alice" not in scrubbed


def test_panel_deadline_column_does_not_split_words(repo_root):
    """Deadline badges and release tags keep single words on one line (#141)."""
    js_path = (
        repo_root / "custom_components" / "breakage_radar" / "frontend" / "breakage-radar-panel.js"
    )
    js_text = js_path.read_text(encoding="utf-8")
    assert 'unconfirmed: "Unconfirmed"' in js_text
    assert ".badge-nowrap {\n          white-space: nowrap;\n          overflow-wrap: normal;" in js_text
    assert ".release-num {\n          font-weight: 600;\n          white-space: nowrap;\n          overflow-wrap: normal;" in js_text
    assert '@container radar-root (width >= 760px)' in js_text
    assert '.findings-table td[data-label="Deadline"]' in js_text

    rendered = _run_panel_node(
        repo_root,
        """
const el = new registeredCtor();
el._payload = {
  configured: true,
  has_report: true,
  is_scanning: false,
  last_update_success: true,
  report: {
    details: [
      {
        domain: "solcast_solar",
        kind: "integration",
        when: "unconfirmed",
        breaks_in: "upcoming",
        file: "custom_components/solcast_solar/very_long_module_name_with_path/coordinator.py",
        line: 88,
        rule_id: "very-long-rule-identifier-name",
        message: "A very wide compatibility finding description that fills horizontal table space across the row",
      },
    ],
  },
  upgrade_preview: { target_release: "2027.8", status: "action_needed" },
};
el._render();
process.stdout.write(el.shadowRoot.innerHTML);
""",
    )
    assert '<span class="badge badge-info badge-nowrap">Unconfirmed</span>' in rendered
    assert '<span class="release-num">upcoming</span>' in rendered
    assert '<option value="unconfirmed"' in rendered


def test_panel_suppressed_jump_link_and_window_hint(repo_root):
    base = repo_root / "custom_components" / "breakage_radar"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    descs = strings["options"]["step"]["init"]["data_description"]
    assert "All deadlines" in descs["alert_window_days"]
    assert "0" in descs["alert_window_days"]
    assert "Defaults to 0" in descs["report_window_days"]
    assert "alert" in descs["report_window_days"].lower() or "Alert me this far ahead" in descs["report_window_days"]

    out_raw = _run_panel_node(
        repo_root,
        """
function render(report) {
  const el = new registeredCtor();
  el._payload = {
    configured: true,
    has_report: true,
    is_scanning: false,
    last_update_success: true,
    report,
    upgrade_preview: { target_release: "2027.1", status: "no_known_blockers" },
  };
  el._render();
  return el.shadowRoot.innerHTML;
}

const ignoredOnlyHtml = render({
  details: [],
  ignored_domains: ["alpha"],
  snoozed_domains: {},
});

const snoozedOverlapHtml = render({
  details: [],
  ignored_domains: ["beta"],
  snoozed_domains: { beta: "2027-02-01" },
});

const bothAndHintHtml = render({
  alert_window_days: 60,
  report_window_days: 0,
  details: [
    { domain: "near", kind: "integration", when: "imminent", days_until: 20, breaks_in: "2027.1", file: "a.py", line: 1, rule_id: "r1", message: "m1" },
    { domain: "far1", kind: "integration", when: "upcoming", days_until: 240, breaks_in: "2027.8", file: "b.py", line: 2, rule_id: "r2", message: "m2" },
    { domain: "far2", kind: "integration", when: "upcoming", days_until: 300, breaks_in: "2027.10", file: "c.py", line: 3, rule_id: "r3", message: "m3" },
  ],
  ignored_domains: ["alpha", "beta"],
  snoozed_domains: { beta: "2027-02-01" },
});

const cappedWindowHtml = render({
  alert_window_days: 60,
  report_window_days: 365,
  details: [
    { domain: "far1", kind: "integration", when: "upcoming", days_until: 240, breaks_in: "2027.8", file: "b.py", line: 2, rule_id: "r2", message: "m2" },
  ],
  ignored_domains: [],
  snoozed_domains: {},
});

const omittedWindowHtml = render({
  alert_window_days: 60,
  details: [
    { domain: "far1", kind: "integration", when: "upcoming", days_until: 240, breaks_in: "2027.8", file: "b.py", line: 2, rule_id: "r2", message: "m2" },
  ],
  ignored_domains: [],
  snoozed_domains: {},
});

// Verify jump-suppressed handler scrolls and focuses heading
const jumpEl = new registeredCtor();
let scrolled = false;
let focused = null;
const sectionStub = { scrollIntoView(opts) { scrolled = Boolean(opts && opts.block === "start"); }, focus() {} };
const headingStub = { focus(opts) { focused = Boolean(opts && opts.preventScroll === true); } };
const clickHandlers = {};
jumpEl.shadowRoot = {
  innerHTML: "",
  getElementById(id) {
    if (id === "suppressed-components") return sectionStub;
    if (id === "suppressed-components-heading") return headingStub;
    return null;
  },
  querySelector() { return null; },
  querySelectorAll(sel) {
    if (sel === "[data-action]") {
      return [{
        getAttribute(name) { return name === "data-action" ? "jump-suppressed" : null; },
        addEventListener(evt, fn) { clickHandlers[evt] = fn; },
      }];
    }
    return [];
  },
};
jumpEl._payload = {
  configured: true,
  has_report: true,
  is_scanning: false,
  last_update_success: true,
  report: { details: [], ignored_domains: ["alpha"], snoozed_domains: {} },
  upgrade_preview: { target_release: "2027.1", status: "no_known_blockers" },
};
jumpEl._render();
clickHandlers.click();

process.stdout.write(JSON.stringify({
  ignoredOnlyHtml,
  snoozedOverlapHtml,
  bothAndHintHtml,
  cappedWindowHtml,
  omittedWindowHtml,
  scrolled,
  focused,
}));
""",
    )
    out = json.loads(out_raw)
    assert 'data-action="jump-suppressed"' in out["ignoredOnlyHtml"]
    assert "1 suppressed · Show ignored" in out["ignoredOnlyHtml"]
    assert 'id="suppressed-components"' in out["ignoredOnlyHtml"]
    assert 'id="suppressed-components-heading" tabindex="-1"' in out["ignoredOnlyHtml"]

    assert "1 suppressed · Show snoozed" in out["snoozedOverlapHtml"]
    assert "2 suppressed" not in out["snoozedOverlapHtml"]
    assert "beta (ignored)" not in out["snoozedOverlapHtml"]
    assert "beta (until 2027-02-01)" in out["snoozedOverlapHtml"]

    assert "2 suppressed · Show ignored &amp; snoozed" in out["bothAndHintHtml"]
    assert "beta (ignored)" not in out["bothAndHintHtml"]
    assert "alpha (ignored)" in out["bothAndHintHtml"]
    assert 'class="window-hint muted"' in out["bothAndHintHtml"]
    assert '2 shown findings are past your 60-day alert window' in out["bothAndHintHtml"]
    assert 'All deadlines (0)' in out["bothAndHintHtml"]

    assert 'class="window-hint muted"' not in out["cappedWindowHtml"]
    assert 'data-action="jump-suppressed"' not in out["cappedWindowHtml"]
    assert 'class="window-hint muted"' not in out["omittedWindowHtml"]
    assert out["scrolled"] is True
    assert out["focused"] is True


