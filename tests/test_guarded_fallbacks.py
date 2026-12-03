"""Compatibility fallbacks should not turn unrelated legacy usage invisible."""

import json
from textwrap import dedent

import pytest
from conftest import scan_components

from custom_components.breakage_radar.report import build_report
from tools import rules_engine
from tools.rules_engine import match_source

_DEVICE_RULE = "device-info-via-device"
_ASTRAL_RULE = "core-call-get-astral-location"
_CHECK = 'hasattr(registry, "async_get_device_by_identifier")'
_MODERN_DEVICE = "registry.async_get_or_create(via_device_id=parent.id)"
_OLD_DEVICE = "registry.async_get_or_create(via_device=parent)"
_IMPORT_REGISTRY = "from homeassistant.helpers.device_registry import DeviceRegistry\n"
_RETURN_DEVICE = (
    f"def register(registry: DeviceRegistry, parent):\n    if {_CHECK}:\n        return {_MODERN_DEVICE}\n"
    f"    return {_OLD_DEVICE}\n"
)
_DEVICE = f"""\
if {_CHECK}:
    if parent:
        {_MODERN_DEVICE}
else:
    {_OLD_DEVICE}
"""
_ASTRAL = """\
try:
    from astral.sun import azimuth as az, elevation as elev
    from homeassistant.helpers.sun import get_astral_observer as observe
    USE_OBSERVER = True
except ImportError:
    from homeassistant.helpers.sun import get_astral_location
    USE_OBSERVER = False

def locate(hass):
    return observe(hass) if USE_OBSERVER else get_astral_location(hass)[0]
"""


def _hits(source, rule_id, rules):
    source = dedent(source)
    prefix = ""
    if rule_id == _DEVICE_RULE:
        prefix = _IMPORT_REGISTRY
        if not source.startswith("def register("):
            prefix += "registry: DeviceRegistry = registry_factory()\n"
    return [
        hit.line - prefix.count("\n")
        for hit in match_source("custom_components/example/setup.py", prefix + source, rules)
        if hit.rule_id == rule_id
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (_DEVICE, []),
        (_DEVICE.replace(
            '"async_get_device_by_identifier"', '"async_get_device_" "by_identifier"',
        ), []),
        (f"if not {_CHECK}:\n    {_OLD_DEVICE}\nelse:\n    {_MODERN_DEVICE}\n", []),
        (f"{_MODERN_DEVICE} if {_CHECK} else {_OLD_DEVICE}", []),
        (_OLD_DEVICE, [1]),
        (_DEVICE.replace("async_get_device_by_identifier", "anything_else"), [5]),
        (_DEVICE.replace("hasattr(registry", "hasattr(other"), [5]),
        (_DEVICE.replace("    " + _OLD_DEVICE, "    " + _OLD_DEVICE.replace("registry", "other")), [5]),
        (_DEVICE.replace(_MODERN_DEVICE, "pass"), [5]),
        (_DEVICE.replace("if parent:", "if False:"), [5]),
        (_DEVICE.replace(_MODERN_DEVICE, f"False and {_MODERN_DEVICE}"), [5]),
        (_DEVICE.replace(_MODERN_DEVICE, f"raise RuntimeError()\n        {_MODERN_DEVICE}"), [6]),
        (_DEVICE.replace(
            _MODERN_DEVICE, "registry.async_get_or_create(via_device_id=parent.id, **kwargs)",
        ), [5]),
        (_DEVICE.replace(_MODERN_DEVICE, _OLD_DEVICE), [3, 5]),
        (_DEVICE.replace("else:\n", "else:\n    registry = other\n"), [6]),
        ("hasattr = custom_test\n" + _DEVICE, [6]),
        ("from unknown import *\n" + _DEVICE, [6]),
        (_DEVICE.replace("    " + _OLD_DEVICE, "    def later():\n        " + _OLD_DEVICE), [6]),
        (f"({_MODERN_DEVICE} if {_CHECK} else {_OLD_DEVICE}, {_OLD_DEVICE})", [1]),
        (f"({_MODERN_DEVICE} if {_CHECK} else {_OLD_DEVICE}, DeviceInfo(via_device=parent))", [1]),
        (f"if {_CHECK}:\n    {_OLD_DEVICE}\nelse:\n    {_MODERN_DEVICE}", [2]),
    ],
)
def test_device_registry_capability_guards(source, expected, shipped_matchable_rules):
    assert _hits(source, _DEVICE_RULE, shipped_matchable_rules) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (_RETURN_DEVICE, []),
        (_RETURN_DEVICE.replace(": DeviceRegistry", ""), [4]),
        (_RETURN_DEVICE.replace("if hasattr", "if not hasattr"), [4]),
        (_RETURN_DEVICE.replace("return " + _MODERN_DEVICE, _MODERN_DEVICE), [4]),
        (_RETURN_DEVICE.replace(f"    return {_OLD_DEVICE}", f"    log()\n    return {_OLD_DEVICE}"), [5]),
        (_RETURN_DEVICE.replace(
            f"return {_MODERN_DEVICE}", f"if parent:\n            return {_MODERN_DEVICE}",
        ), [5]),
        (_DEVICE.replace("else:\n", "else:\n    [(registry := other) for _ in items]\n"), [6]),
        (_DEVICE.replace("else:\n", "else:\n    def rebind():\n        global registry\n"
                       "        registry = other\n    rebind()\n"), [9]),
    ],
)
def test_device_guard_does_not_hide_a_reachable_fallback(source, expected, shipped_matchable_rules):
    assert _hits(source, _DEVICE_RULE, shipped_matchable_rules) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (_ASTRAL, []),
        (_ASTRAL.replace(
            "return observe(hass) if USE_OBSERVER else get_astral_location(hass)[0]",
            "if USE_OBSERVER:\n        return observe(hass)\n    return get_astral_location(hass)[0]",
        ), []),
        (_ASTRAL.replace(
            "return observe(hass) if USE_OBSERVER else get_astral_location(hass)[0]",
            "if not USE_OBSERVER:\n        return get_astral_location(hass)[0]\n"
            "    else:\n        return observe(hass)",
        ), []),
        (_ASTRAL.replace("if USE_OBSERVER", "if other_flag"), [10]),
        (_ASTRAL.replace("if USE_OBSERVER", "if not USE_OBSERVER"), [10]),
        (_ASTRAL.replace("except ImportError", "except Exception"), [10]),
        (_ASTRAL.replace("    USE_OBSERVER = True", "    import optional_dependency\n    USE_OBSERVER = True"), [11]),
        (_ASTRAL.replace("    USE_OBSERVER = False", "    USE_OBSERVER = True"), [10]),
        (_ASTRAL + "\nUSE_OBSERVER = False\n", [10]),
        (_ASTRAL + "\nfrom unknown import *\n", [10]),
        (_ASTRAL.replace("def locate(hass):", "def locate(hass, USE_OBSERVER):"), [10]),
        (_ASTRAL.replace("    return observe", "    return fallback"), [10]),
        (_ASTRAL.replace("observe(hass) if", "(False and observe(hass)) if"), [10]),
        (_ASTRAL.replace(
            "return observe(hass) if USE_OBSERVER else get_astral_location(hass)[0]",
            "if USE_OBSERVER:\n        return None\n        observe(hass)\n"
            "    else:\n        return get_astral_location(hass)[0]",
        ), [14]),
        (_ASTRAL.replace(
            "return observe(hass) if USE_OBSERVER else get_astral_location(hass)[0]",
            "return (observe(hass) if USE_OBSERVER else get_astral_location(hass)[0], "
            "get_astral_location(hass))",
        ), [10]),
        (_ASTRAL + "\nget_astral_location(other_hass)\n", [12]),
    ],
)
def test_astral_import_fallback_guards(source, expected, shipped_matchable_rules):
    assert _hits(source, _ASTRAL_RULE, shipped_matchable_rules) == expected


def test_fallback_analysis_only_runs_for_a_matching_call(monkeypatch, shipped_matchable_rules):
    def unexpected(*_):
        pytest.fail("No finding means there is no fallback to classify.")

    monkeypatch.setattr(rules_engine._MatchEvidence, "paired_fallback", unexpected)
    assert not _hits(_DEVICE.replace(_OLD_DEVICE, "pass"), _DEVICE_RULE, shipped_matchable_rules)
    assert not _hits(
        _ASTRAL.replace("get_astral_location(hass)[0]", "None"),
        _ASTRAL_RULE,
        shipped_matchable_rules,
    )


def test_installed_scan_supersedes_stale_fallback_but_keeps_an_unguarded_call(
    tmp_path, sample_index, shipped_matchable_rules
):
    domain = "fixture_tracker"
    relative = f"custom_components/{domain}/device_tracker.py"
    sample_index["rules"] = [
        rule.to_dict() for rule in shipped_matchable_rules if rule.id == _DEVICE_RULE
    ]
    sample_index["integrations"][0]["findings"] = [
        {"rule_id": _DEVICE_RULE, "breaks_in": "2027.8", "file": relative, "line": 4}
    ]
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    (source.parent / "manifest.json").write_text(
        json.dumps({"domain": domain, "version": "0.1.0"}), encoding="utf-8"
    )
    source.write_text(_IMPORT_REGISTRY + _RETURN_DEVICE, encoding="utf-8")
    installed = {domain: "0.1.0"}
    components = tmp_path / "custom_components"
    cache = {}

    assert build_report(sample_index, installed)["details"][0]["source"] == "index"
    checked = scan_components(components, sample_index, cache=cache)
    assert build_report(sample_index, installed, checked)["details"] == []

    source.write_text(_IMPORT_REGISTRY + _RETURN_DEVICE + f"\n{_OLD_DEVICE}\n", encoding="utf-8")
    checked = scan_components(components, sample_index, cache=cache)
    details = build_report(sample_index, installed, checked)["details"]
    assert [(item["rule_id"], item["source"], item["line"]) for item in details] == [
        (_DEVICE_RULE, "local", 7)
    ]
