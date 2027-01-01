"""Tests for Home Assistant actions (services) managing snooze and ignore."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.breakage_radar import async_setup
from custom_components.breakage_radar.const import (
    CONF_IGNORED_DOMAINS,
    CONF_SNOOZED_DOMAINS,
    DOMAIN,
)
from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
from custom_components.breakage_radar.services import (
    ATTR_DAYS,
    ATTR_DOMAIN,
    ATTR_DOMAINS,
    ATTR_TARGET,
    ATTR_TIMEOUT,
    SERVICE_CHECK_DOMAIN,
    SERVICE_IGNORE,
    SERVICE_SCAN,
    SERVICE_SNOOZE,
    SERVICE_UNIGNORE,
    SERVICE_UNSNOOZE,
)


class _FakeServices:
    def __init__(self) -> None:
        self.registered: dict[tuple[str, str], dict] = {}

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self.registered

    def async_register(self, domain, service, handler, schema=None, supports_response=None):
        self.registered[(domain, service)] = {
            "handler": handler,
            "schema": schema,
            "supports_response": supports_response,
        }


class _FakeEntries:
    def __init__(self, entries: list) -> None:
        self._entries = entries

    def async_entries(self, domain: str) -> list:
        return self._entries if domain == DOMAIN else []

    def async_update_entry(self, entry, *, options):
        entry.options = options


def _make_hass(entry=None):
    return SimpleNamespace(
        services=_FakeServices(),
        config_entries=_FakeEntries([entry] if entry is not None else []),
    )


def _call(data: dict, *, return_response: bool = False):
    return SimpleNamespace(data=data, return_response=return_response)


def test_async_setup_registers_all_actions_with_optional_response():
    hass = _make_hass()
    assert asyncio.run(async_setup(hass, {})) is True
    # Calling async_setup again is idempotent.
    assert asyncio.run(async_setup(hass, {})) is True
    for name in (SERVICE_SNOOZE, SERVICE_UNSNOOZE, SERVICE_IGNORE, SERVICE_UNIGNORE, SERVICE_SCAN):
        info = hass.services.registered[(DOMAIN, name)]
        assert info["supports_response"] == SupportsResponse.OPTIONAL
    assert hass.services.registered[(DOMAIN, SERVICE_CHECK_DOMAIN)]["supports_response"] == SupportsResponse.ONLY


def test_snooze_unsnooze_ignore_and_unignore_actions():
    today = datetime.now(UTC).date()
    entry = SimpleNamespace(
        entry_id="entry-1",
        options={CONF_SNOOZED_DOMAINS: {"expired": "2020-01-01"}},
    )
    hass = _make_hass(entry)
    asyncio.run(async_setup(hass, {}))

    async def invoke(service: str, data: dict, *, return_response: bool = False):
        handler = hass.services.registered[(DOMAIN, service)]["handler"]
        return await handler(_call(data, return_response=return_response))

    async def run():
        # Snooze accepts a single string or list, and returns updated state when requested.
        resp = await invoke(SERVICE_SNOOZE, {ATTR_DOMAINS: "localtuya", ATTR_DAYS: 90}, return_response=True)
        until_90 = (today + timedelta(days=90)).isoformat()
        assert resp == {
            CONF_IGNORED_DOMAINS: [],
            CONF_SNOOZED_DOMAINS: {"localtuya": until_90},
        }
        assert entry.options[CONF_SNOOZED_DOMAINS] == {"localtuya": until_90}

        # Permanent ignore supersedes snooze and omits response when not requested.
        none_resp = await invoke(SERVICE_IGNORE, {ATTR_DOMAINS: ["localtuya", "meross_cloud"]})
        assert none_resp is None
        assert entry.options[CONF_IGNORED_DOMAINS] == ["localtuya", "meross_cloud"]
        assert CONF_SNOOZED_DOMAINS not in entry.options

        # Unignore removes only the named domain.
        resp = await invoke(SERVICE_UNIGNORE, {ATTR_DOMAINS: ["localtuya"]}, return_response=True)
        assert resp == {CONF_IGNORED_DOMAINS: ["meross_cloud"], CONF_SNOOZED_DOMAINS: {}}

        # Snoozing an already-permanently-ignored domain leaves it ignored (not snoozed).
        resp = await invoke(SERVICE_SNOOZE, {ATTR_DOMAINS: ["meross_cloud"]}, return_response=True)
        assert resp == {CONF_IGNORED_DOMAINS: ["meross_cloud"], CONF_SNOOZED_DOMAINS: {}}

        # Snooze + unsnooze round-trip.
        await invoke(SERVICE_SNOOZE, {ATTR_DOMAINS: ["ef_ble", "anker_solix"]})
        until_30 = (today + timedelta(days=30)).isoformat()
        assert entry.options[CONF_SNOOZED_DOMAINS] == {"ef_ble": until_30, "anker_solix": until_30}
        resp = await invoke(SERVICE_UNSNOOZE, {ATTR_DOMAINS: "ef_ble"}, return_response=True)
        assert resp[CONF_SNOOZED_DOMAINS] == {"anker_solix": until_30}

    asyncio.run(run())


def test_actions_raise_service_validation_error_when_unconfigured_or_empty():
    hass = _make_hass(entry=None)
    asyncio.run(async_setup(hass, {}))
    snooze = hass.services.registered[(DOMAIN, SERVICE_SNOOZE)]["handler"]

    with pytest.raises(ServiceValidationError) as err:
        asyncio.run(snooze(_call({ATTR_DOMAINS: ["localtuya"]})))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "not_configured"

    hass_with_entry = _make_hass(entry=SimpleNamespace(entry_id="e1", options={}))
    asyncio.run(async_setup(hass_with_entry, {}))
    ignore = hass_with_entry.services.registered[(DOMAIN, SERVICE_IGNORE)]["handler"]

    with pytest.raises(ServiceValidationError) as err:
        asyncio.run(ignore(_call({ATTR_DOMAINS: ["   "]})))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "empty_domains"


def test_services_yaml_and_translations_agree(repo_root):
    base = repo_root / "custom_components" / "breakage_radar"
    services_yaml = yaml.safe_load((base / "services.yaml").read_text(encoding="utf-8"))
    expected = {
        SERVICE_SNOOZE,
        SERVICE_UNSNOOZE,
        SERVICE_IGNORE,
        SERVICE_UNIGNORE,
        SERVICE_CHECK_DOMAIN,
        SERVICE_SCAN,
    }
    assert set(services_yaml) == expected
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((base / name).read_text(encoding="utf-8"))
        assert set(strings["services"]) == expected
        for svc, spec in services_yaml.items():
            assert set(strings["services"][svc]["fields"]) == set(spec["fields"])
        assert {"not_configured", "empty_domains"} <= set(strings["exceptions"])


def test_check_domain_returns_structured_status_findings_and_coverage():
    entry = SimpleNamespace(entry_id="entry-1", options={})
    report = {
        "installed_versions": {"fixture_tracker": "0.1.0", "clean_one": "1.2.0"},
        "broken_now": {"fixture_tracker": "2027.5"},
        "imminent": {},
        "affected_domains": ["fixture_tracker"],
        "clean_domains": ["clean_one"],
        "not_in_index": [],
        "ignored_domains": [],
        "snoozed_domains": {},
        "affected_cards": [],
        "clean_cards": ["power-card"],
        "cards_not_analysed": [],
        "broken_now_cards": {},
        "imminent_cards": {},
        "links": {"fixture_tracker": {"available_update_version": "0.2.0"}},
        "card_links": {},
        "details": [
            {
                "domain": "fixture_tracker",
                "kind": "integration",
                "rule_id": "legacy-device-tracker-platform",
                "breaks_in": "2027.5",
                "file": "custom_components/fixture_tracker/device_tracker.py",
                "line": 12,
                "available_update_version": "0.2.0",
            }
        ],
        "scan_coverage": {
            "integrations": {
                "components": {
                    "fixture_tracker": {"status": "affected", "files_scanned": 1},
                    "clean_one": {"status": "clean", "files_scanned": 2},
                }
            },
            "cards": {
                "components": {
                    "power-card": {"status": "clean", "files_scanned": 1},
                }
            },
        },
    }
    hass = SimpleNamespace(
        services=_FakeServices(),
        config_entries=_FakeEntries([entry]),
        data={DOMAIN: {"entry-1": SimpleNamespace(data=report, is_scanning=False)}},
    )
    asyncio.run(async_setup(hass, {}))
    handler = hass.services.registered[(DOMAIN, SERVICE_CHECK_DOMAIN)]["handler"]

    res = asyncio.run(handler(_call({ATTR_DOMAIN: " fixture_tracker "}, return_response=True)))
    assert res["domain"] == "fixture_tracker"
    assert res["kind"] == "integration"
    assert res["status"] == "broken_now"
    assert res["installed_version"] == "0.1.0"
    assert res["available_update_version"] == "0.2.0"
    assert len(res["findings"]) == 1
    assert res["coverage"]["files_scanned"] == 1

    card_res = asyncio.run(handler(_call({ATTR_DOMAIN: "power-card"}, return_response=True)))
    assert card_res["kind"] == "card"
    assert card_res["status"] == "clean"
    assert card_res["findings"] == []

    missing_res = asyncio.run(handler(_call({ATTR_DOMAIN: "unknown_comp"}, return_response=True)))
    assert missing_res["status"] == "not_installed"


def test_scan_service_starts_joins_and_returns_structured_response(tmp_path):
    (tmp_path / "custom_components" / "early_break").mkdir(parents=True)
    (tmp_path / "custom_components" / "early_break" / "manifest.json").write_text(
        json.dumps({"domain": "early_break", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (tmp_path / "custom_components" / "early_break" / "__init__.py").write_text(
        "async def async_setup(hass, config):\n    hass.old_helper()\n    return True\n",
        encoding="utf-8",
    )

    sample_index = {
        "schema": 1,
        "generated_utc": datetime.now(UTC).isoformat(),
        "core_version": "2026.12",
        "rules": [
            {
                "id": "r-2027-8",
                "kind": "breaking_change",
                "symbol": "old_helper",
                "breaks_in": "2027.8",
                "message": "removed in 2027.8",
                "source": "https://example.com",
                "matchable": True,
                "match": {"type": "call", "names": ["old_helper"]},
            }
        ],
        "integrations": [],
    }

    pending_tasks: list[asyncio.Task] = []
    hass = SimpleNamespace(
        services=_FakeServices(),
        config_entries=_FakeEntries([SimpleNamespace(entry_id="entry-1", options={})]),
        states=SimpleNamespace(get=lambda _eid: None),
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: pending_tasks.append(
            asyncio.create_task(coro)
        )
        or pending_tasks[-1],
    )
    coord = BreakageRadarCoordinator(hass, preview_target="2027.5")
    coord._fetch_index = lambda: asyncio.sleep(0, result=sample_index)

    async def refresh_hook():
        coord.data = await coord._async_update_data()

    coord.async_request_refresh = refresh_hook
    hass.data[DOMAIN] = {"entry-1": coord}

    asyncio.run(async_setup(hass, {}))
    handler = hass.services.registered[(DOMAIN, SERVICE_SCAN)]["handler"]

    async def exercise():
        # 1. Start a fresh scan and wait for completion (default target 2027.5 has 0 blockers).
        res = await handler(_call({}, return_response=True))
        assert res["status"] == "no_known_blockers"
        assert res["target_release"] == "2027.5"
        assert res["target_blocker_count"] == 0
        assert res["coverage_state"] == "complete"
        assert "1 checked locally" in res["coverage_summary"]
        assert res["full_local_scan"] is True
        assert res["affected_count"] == 1
        assert res["last_scan"] is not None
        assert res["last_complete_check"] == res["last_scan"]

        # 2. Target override re-evaluates against 2027.10 without mutating options/target.
        res_later = await handler(_call({ATTR_TARGET: "2027.10"}, return_response=True))
        assert res_later["target_release"] == "2027.10"
        assert res_later["status"] == "action_needed"
        assert res_later["target_blocker_count"] == 1
        assert res_later["target_blockers"] == ["early_break (2027.8)"]
        assert res_later["next_step"] == "review_blockers"
        assert coord.preview_target == "2027.5"

        # 3. Joining an already-active scan waits instead of rejecting or relaunching.
        request_calls = 0
        orig_request = coord.async_request_scan

        async def counted_request():
            nonlocal request_calls
            request_calls += 1
            return await orig_request()

        coord.async_request_scan = counted_request
        coord._refresh_requests = 1
        coord._ensure_scan_event().clear()

        async def finish_active_scan():
            await asyncio.sleep(0.02)
            coord._refresh_requests = 0
            coord._ensure_scan_event().set()

        finisher = asyncio.create_task(finish_active_scan())
        joined = await handler(_call({}, return_response=True))
        await finisher
        assert request_calls == 0
        assert joined["target_release"] == "2027.5"

        # 4. Calling with return_response=False still runs/waits and returns None.
        assert await handler(_call({}, return_response=False)) is None
        assert request_calls == 1

    asyncio.run(exercise())


def test_scan_service_validation_timeout_and_unavailable(tmp_path):
    entry = SimpleNamespace(entry_id="entry-1", options={})

    class _FailedFetchCoordinator:
        last_update_success = False
        last_error = "HTTP 503"

        async def async_scan_and_wait(self, *, timeout: float = 120.0):
            return {}

    hang_hass = SimpleNamespace(
        services=_FakeServices(),
        config_entries=_FakeEntries([entry]),
        states=SimpleNamespace(get=lambda _eid: None),
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        data={},
        is_stopping=False,
    )
    hanging_coord = BreakageRadarCoordinator(hang_hass)
    hanging_coord._refresh_requests = 1
    hang_hass.data[DOMAIN] = {"entry-1": hanging_coord}
    asyncio.run(async_setup(hang_hass, {}))
    handler = hang_hass.services.registered[(DOMAIN, SERVICE_SCAN)]["handler"]

    with pytest.raises(ServiceValidationError) as err:
        asyncio.run(handler(_call({ATTR_TARGET: "2027.13"}, return_response=True)))
    assert err.value.translation_key == "invalid_target"

    with pytest.raises(HomeAssistantError) as timeout_err:
        asyncio.run(handler(_call({ATTR_TIMEOUT: 0.02}, return_response=True)))
    assert timeout_err.value.translation_domain == DOMAIN
    assert timeout_err.value.translation_key == "scan_timeout"

    hang_hass.data[DOMAIN]["entry-1"] = _FailedFetchCoordinator()
    failed = asyncio.run(handler(_call({}, return_response=True)))
    assert failed["status"] == "index_unavailable"
    assert failed["last_update_success"] is False
    assert failed["last_error"] == "HTTP 503"
    assert failed["coverage_gaps"] == []


def test_build_scan_response_includes_coverage_gaps_and_metrics(repo_root):
    from custom_components.breakage_radar.services import build_scan_response

    base = repo_root / "custom_components" / "breakage_radar"
    assert (base / "strings.json").read_bytes() == (base / "translations" / "en.json").read_bytes()
    services_yaml = yaml.safe_load((base / "services.yaml").read_text(encoding="utf-8"))
    assert "response" not in services_yaml["scan"]

    report = {
        "affected_count": 0,
        "broken_now": {},
        "broken_now_cards": {},
        "imminent": {},
        "imminent_cards": {},
        "scan_coverage": {
            "integrations": {
                "components": {
                    "unparsed_int": {
                        "files_scanned": 0,
                        "source_files": 2,
                        "skipped_minified": 0,
                        "skipped_files": 1,
                        "unparsed_files": 1,
                    }
                }
            },
            "cards": {
                "components": {
                    "partial-card": {
                        "files_scanned": 2,
                        "source_files": 3,
                        "skipped_minified": 1,
                        "skipped_files": 0,
                        "unparsed_files": 0,
                    }
                }
            },
        },
        "upgrade_preview": {
            "status": "no_blockers_limited",
            "target_release": "2027.8",
            "blocker_count": 0,
            "blockers": [],
            "next_step": "review_unchecked_files",
            "coverage_state": "limited",
            "coverage_counts": {
                "locally_checked": 4,
                "partial_local": 1,
                "public_index_only": 0,
                "not_checked": 2,
            },
            "full_local_scan": False,
            "unchecked_details": [
                {
                    "kind": "integrations",
                    "name": "unparsed_int",
                    "state": "not_checked",
                    "reason": "1 of 2 files could not be parsed",
                    "index_match": "none",
                },
                {
                    "kind": "integrations",
                    "name": "missing_comp",
                    "state": "not_checked",
                    "reason": "Installed inventory changed or could not be confirmed",
                    "index_match": "none",
                },
                {
                    "kind": "cards",
                    "name": "partial-card",
                    "state": "partial_local",
                    "reason": "2/3 files checked. Minified bundles skipped",
                    "index_match": "hash_match",
                    "has_local_source": True,
                },
            ],
        },
    }
    resp = build_scan_response(report, SimpleNamespace(last_update_success=True, last_error=None))
    assert resp["coverage_gaps"] == [
        {
            "kind": "integration",
            "name": "unparsed_int",
            "state": "not_checked",
            "reason": "1 of 2 files could not be parsed",
            "index_match": "none",
            "files_scanned": 0,
            "source_files": 2,
            "skipped_minified": 0,
            "skipped_files": 1,
            "unparsed_files": 1,
        },
        {
            "kind": "integration",
            "name": "missing_comp",
            "state": "not_checked",
            "reason": "Installed inventory changed or could not be confirmed",
            "index_match": "none",
        },
        {
            "kind": "card",
            "name": "partial-card",
            "state": "partial_local",
            "reason": "2/3 files checked. Minified bundles skipped",
            "index_match": "hash_match",
            "has_local_source": True,
            "files_scanned": 2,
            "source_files": 3,
            "skipped_minified": 1,
            "skipped_files": 0,
            "unparsed_files": 0,
        },
    ]


def test_check_domain_scopes_by_kind_and_avoids_false_not_installed():
    from custom_components.breakage_radar.services import build_domain_check_response

    report = {
        "installed_versions": {"my_widget": "1.0.0", "windowed_int": "2.0.0"},
        "clean_domains": ["my_widget"],
        "affected_domains": [],
        "not_in_index": [],
        "broken_now": {},
        "imminent": {},
        "affected_cards": ["my_widget"],
        "broken_now_cards": {"my_widget": "2027.5"},
        "imminent_cards": {},
        "clean_cards": [],
        "cards_not_analysed": [],
        "details": [
            {
                "domain": "my_widget",
                "kind": "card",
                "rule_id": "js-rule",
                "breaks_in": "2027.5",
                "file": "www/community/my_widget/card.js",
                "line": 10,
            }
        ],
        "scan_coverage": {
            "integrations": {
                "components": {
                    "my_widget": {"status": "clean", "files_scanned": 2},
                    "windowed_int": {"status": "affected", "files_scanned": 1},
                }
            },
            "cards": {
                "components": {
                    "my_widget": {"status": "affected", "files_scanned": 1},
                }
            },
        },
    }
    res = build_domain_check_response(report, "my_widget")
    assert res["kind"] == "integration"
    assert res["status"] == "clean"
    assert res["findings"] == []
    assert res["coverage"]["files_scanned"] == 2

    windowed = build_domain_check_response(report, "windowed_int")
    assert windowed["kind"] == "integration"
    assert windowed["status"] == "unknown"
    assert windowed["installed_version"] == "2.0.0"
