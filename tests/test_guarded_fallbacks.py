"""Compatibility fallbacks should not turn unrelated legacy usage invisible."""

from textwrap import dedent

import pytest

from tools.rules_engine import match_source

_DEVICE_RULE = "device-info-via-device"
_ASTRAL_RULE = "core-call-get-astral-location"
_CHECK = 'hasattr(registry, "async_get_device_by_identifier")'
_MODERN_DEVICE = "registry.async_get_or_create(via_device_id=parent.id)"
_OLD_DEVICE = "registry.async_get_or_create(via_device=parent)"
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
    return [
        hit.line
        for hit in match_source("custom_components/example/setup.py", dedent(source), rules)
        if hit.rule_id == rule_id
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (_DEVICE, []),
        (f"if not {_CHECK}:\n    {_OLD_DEVICE}\nelse:\n    {_MODERN_DEVICE}\n", []),
        (f"{_MODERN_DEVICE} if {_CHECK} else {_OLD_DEVICE}", []),
        (_OLD_DEVICE, [1]),
        (_DEVICE.replace("async_get_device_by_identifier", "anything_else"), [5]),
        (_DEVICE.replace("hasattr(registry", "hasattr(other"), [5]),
        (_DEVICE.replace("    " + _OLD_DEVICE, "    " + _OLD_DEVICE.replace("registry", "other")), [5]),
        (_DEVICE.replace(_MODERN_DEVICE, "pass"), [5]),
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
        (_ASTRAL, []),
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
