"""A fallback, a reachable use and an unresolved match are different evidence."""

from datetime import date, datetime, timedelta
from textwrap import dedent

import pytest

from custom_components.breakage_radar.preview import build_preview
from custom_components.breakage_radar.report import build_report
from tools.rules_engine import match_js_source, match_source

_REGISTRY = "device-registry-async-get-device"
_UPDATE = "device-registry-config-entry-mutation-params"
_ENTRY = "device-entry-primary-config-entry"
_IMPORT = "core-import-config-entry-scannerentity"
_CONCENTRATION = "core-import-const-concentration-parts-per-million"

_LOOKUP = """\
from homeassistant.helpers import device_registry as dr

def lookup(registry: dr.DeviceRegistry, identifier, entry_id):
    modern_lookup = getattr(registry, "async_get_device_by_identifier", None)
    if modern_lookup is not None:
        return modern_lookup(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})
"""
_MUTATION = """\
import inspect
from homeassistant.helpers.device_registry import DeviceRegistry

def move(registry: DeviceRegistry, device_id, entry_id, subentry):
    params = inspect.signature(registry.async_update_device).parameters
    if "new_config_entry_id" in params:
        registry.async_update_device(device_id, new_config_entry_id=entry_id)
        return
    registry.async_update_device(device_id, add_config_entry_id=entry_id)
    registry.async_update_device(device_id, remove_config_subentry_id=subentry)
"""
_SINGLE_OWNER = """\
from homeassistant.helpers import device_registry as dr

def single_owner(device):
    return hasattr(device, "config_entry_id")

def owner(device: dr.DeviceEntry):
    if single_owner(device):
        return device.config_entry_id
    return device.primary_config_entry
"""
_TRACKER_IMPORT = """\
try:
    from homeassistant.components.device_tracker import ScannerEntity as Scanner
except ImportError:
    from homeassistant.components.device_tracker.config_entry import ScannerEntity as Scanner
"""
_UNIT_IMPORT = """\
try:
    from homeassistant.const import UnitOfRatio
    PPM = UnitOfRatio.PARTS_PER_MILLION
except ImportError:
    from homeassistant.const import CONCENTRATION_PARTS_PER_MILLION as PPM
"""
_VERSION_GATE = """\
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION

if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 7):
    from homeassistant.const import UnitOfRatio
    PPM = UnitOfRatio.PARTS_PER_MILLION
else:
    from homeassistant.const import CONCENTRATION_PARTS_PER_MILLION as PPM
"""


@pytest.mark.parametrize(("rule_id", "source", "change", "uncertain"), [
    (_REGISTRY, _LOOKUP, ("modern_lookup is not None", "modern_lookup is None"), False),
    (_REGISTRY, _LOOKUP, ("registry: dr.DeviceRegistry", "registry"), True),
    (_REGISTRY, _LOOKUP, ("modern_lookup is not None", "modern_lookup is not None and entry_id"), False),
    (_UPDATE, _MUTATION, ("new_config_entry_id\" in", "unrelated\" in"), False),
    (_UPDATE, _MUTATION, ("inspect.signature(registry.", "inspect.signature(other."), False),
    (_ENTRY, _SINGLE_OWNER, ("hasattr(device", "hasattr(other"), False),
    (_IMPORT, _TRACKER_IMPORT, ("import ScannerEntity as Scanner\nexcept", "import ScannerEntity as Scanner, Other\nexcept"), False),
    (_CONCENTRATION, _UNIT_IMPORT, ("except ImportError", "except Exception"), False),
    (_CONCENTRATION, _VERSION_GATE, ("(2026, 7)", "(2028, 7)"), False),
    (_CONCENTRATION, _VERSION_GATE, (">=", "<"), False),
])
def test_modern_fallback_and_reachable_or_unproved_counterpart(
    rule_id, source, change, uncertain, shipped_matchable_rules,
):
    def hits(text):
        return [
            hit for hit in match_source("custom_components/example/setup.py", text, shipped_matchable_rules)
            if hit.rule_id == rule_id
        ]
    assert not hits(source)
    result = hits(source.replace(*change))
    assert result and all(bool(hit.uncertainty) is uncertain for hit in result)


def test_runtime_guards_are_node_local(shipped_matchable_rules):
    source = dedent("""\
        from typing import TYPE_CHECKING as CHECK
        from homeassistant.helpers import sun

        if CHECK:
            from homeassistant.components.device_tracker.config_entry import ScannerEntity
        value = sun.get_astral_location(hass) if False else sun.get_astral_location(hass)
    """)
    findings = match_source("custom_components/example/setup.py", source, shipped_matchable_rules)
    assert [(f.rule_id, f.line) for f in findings] == [("core-call-get-astral-location", 6)]
    assert not findings[0].uncertainty


def test_modern_registry_walrus_requires_the_same_registry(shipped_matchable_rules):
    source = dedent("""\
        from homeassistant.helpers.device_registry import DeviceRegistry

        def get(registry: DeviceRegistry, other: DeviceRegistry, ids):
            if (modern := getattr(registry, "async_get_devices", None)) is not None:
                return modern(identifiers=ids)
            return registry.async_get_device(identifiers=ids)
    """)
    path = "custom_components/example/setup.py"
    assert not match_source(path, source, shipped_matchable_rules)
    hits = match_source(path, source.replace("getattr(registry", "getattr(other"), shipped_matchable_rules)
    assert [(f.rule_id, f.uncertainty) for f in hits] == [(_REGISTRY, "")]


@pytest.mark.parametrize(("source", "uncertain"), [
    ('return connection.sendMessagePromise({ type: "config/device_registry/remove_config_entry" })', False),
    ('const msg = "config/device_registry/remove_config_entry"; other.callWS({type: "ping"});', True),
    ('const msg = `connection.callWS({type: "config/device_registry/remove_config_entry"})`;', True),
    ('return hass.callWS({type: "config/device_registry/remove_config_entry" + suffix});', True),
])
def test_ws_token_is_not_automatically_a_command(source, uncertain, shipped_matchable_rules):
    [finding] = match_js_source("card.js", source, shipped_matchable_rules)
    assert bool(finding.uncertainty) is uncertain


@pytest.mark.parametrize("current, day, expected", [
    ("2027.9", date(2027, 9, 1), "broken_now"),
    ("2027.7", date(2027, 7, 31), "imminent"),
    ("2026.12", date(2026, 12, 1), "upcoming"),
])
def test_each_repair_level_requires_local_confirmed_evidence(
    sample_index, current, day, expected,
):
    domain = sample_index["integrations"][0]["domain"]
    [finding] = sample_index["integrations"][0]["findings"]
    finding["breaks_in"] = sample_index["rules"][0]["breaks_in"] = "2027.8"
    installed = {domain: "1.0"}

    def report(local=None):
        return build_report(sample_index, installed, local, current_version=current,
                            today=day, preview_target="2027.8")

    def local(evidence):
        return {
            "rules_matchable": 1,
            "domains": {domain: {"status": "affected", "findings": [evidence]}},
        }

    def buckets(r):
        return list(r["broken_now"]) + list(r["imminent"]) + r["summarised_domains"]

    for advisory in (report(), report(local({**finding, "uncertainty": "Unresolved receiver"}))):
        assert buckets(advisory) == []
        assert advisory["details"][0]["when"] == "unconfirmed"
        assert advisory["target_findings"]["blocker_count"] == 0
        assert advisory["target_findings"]["unconfirmed_count"] == 1
        assert domain not in advisory["clean_domains"]
    confirmed = report(local(finding))
    assert buckets(confirmed) == [domain]
    assert confirmed["details"][0]["when"] == expected
    assert confirmed["target_findings"]["blocker_count"] == 1


def test_uncertainty_does_not_look_like_a_clean_preview():
    now = datetime.fromisoformat("2026-12-03T12:00:00+00:00")
    preview = build_preview(
        {"target_release": "2026.12", "blocker_count": 0, "unknown_deadlines": 0,
         "unconfirmed_count": 1},
        {}, index_generated=now.isoformat(), now=now, last_scan=now,
        pending=False, scan_failed=False,
    )
    assert preview["status"] == "incomplete"
    assert preview["next_step"] == "review_unconfirmed"


@pytest.mark.parametrize("condition", ["fresh", "aged", "failed", "changed_rules"])
def test_old_local_hits_are_not_new_repairs_and_do_not_mask_the_index(sample_index, condition):
    now = datetime.fromisoformat("2026-12-03T12:00:00+00:00")
    entry = sample_index["integrations"][0]
    domain = entry["domain"]
    sample_index["generated_utc"] = now.isoformat()
    completed = now - timedelta(days=2 if condition == "aged" else 0)
    local = {
        "domains": {domain: {"status": "affected", "findings": entry["findings"]}},
        "rules_matchable": 1,
        "completed_utc": completed.isoformat(),
        "index_generated_utc": sample_index["generated_utc"],
        **({"rules_fingerprint": "different"} if condition == "changed_rules" else {}),
    }
    report = build_report(
        sample_index, {domain: entry["version"]}, local, now=now, preview_target="2027.5",
        unavailable_scans={"integrations"} if condition == "failed" else (),
    )
    coverage = report["scan_coverage"]["integrations"]["components"][domain]
    if condition == "fresh":
        assert report["affected_domains"] == [domain]
        assert coverage["status"] == "affected"
        assert {item["source"] for item in report["details"]} == {"local"}
    else:
        assert not report["affected_domains"]
        assert coverage["status"] == "unknown"
        assert {item["source"] for item in report["details"]} == {"index", "local"}
        assert {item["when"] for item in report["details"]} == {"unconfirmed"}
