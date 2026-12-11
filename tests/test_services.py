"""Tests for Home Assistant actions (services) managing snooze and ignore."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError

from custom_components.breakage_radar import async_setup
from custom_components.breakage_radar.const import (
    CONF_IGNORED_DOMAINS,
    CONF_SNOOZED_DOMAINS,
    DOMAIN,
)
from custom_components.breakage_radar.services import (
    ATTR_DAYS,
    ATTR_DOMAIN,
    ATTR_DOMAINS,
    SERVICE_CHECK_DOMAIN,
    SERVICE_IGNORE,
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
    for name in (SERVICE_SNOOZE, SERVICE_UNSNOOZE, SERVICE_IGNORE, SERVICE_UNIGNORE):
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
    expected = {SERVICE_SNOOZE, SERVICE_UNSNOOZE, SERVICE_IGNORE, SERVICE_UNIGNORE, SERVICE_CHECK_DOMAIN}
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
