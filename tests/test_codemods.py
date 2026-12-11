"""Tests for deterministic stdlib codemods (tools/codemods.py)."""

from __future__ import annotations

import json

from tools.codemods import is_valid_dotted_symbol, rewrite_source
from tools.rules_engine import Rule, load_rules


def _hass_arg_rule() -> Rule:
    return Rule.from_dict(
        {
            "id": "core-call-async-extract-entity-ids",
            "breaks_in": "2026.10",
            "symbol": "async_extract_entity_ids",
            "message": "Drop hass argument.",
            "confidence": "high",
            "match": {
                "type": "call_hass_argument",
                "names": ["async_extract_entity_ids", "verify_domain_control"],
                "modules": ["homeassistant.helpers.service"],
            },
        }
    )


def _device_info_rules() -> list[Rule]:
    return load_rules(
        [
            {
                "id": "device-info-via-device",
                "breaks_in": "2027.8",
                "symbol": "via_device",
                "replacement": "via_device_id",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["via_device"],
                },
            },
            {
                "id": "device-info-default-manufacturer",
                "breaks_in": "2027.9",
                "symbol": "default_manufacturer",
                "replacement": "manufacturer",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["default_manufacturer"],
                },
            },
            {
                "id": "device-info-default-model",
                "breaks_in": "2027.9",
                "symbol": "default_model",
                "replacement": "model",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["default_model"],
                },
            },
            {
                "id": "device-info-default-name",
                "breaks_in": "2027.9",
                "symbol": "default_name",
                "replacement": "name",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["default_name"],
                },
            },
            {
                "id": "device-info-created-at",
                "breaks_in": "2027.9",
                "symbol": "created_at",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["created_at"],
                },
            },
            {
                "id": "device-info-modified-at",
                "breaks_in": "2027.9",
                "symbol": "modified_at",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["modified_at"],
                },
            },
        ]
    )


def test_call_hass_argument_drops_leading_and_kwarg_hass():
    src = (
        "from homeassistant.helpers.service import async_extract_entity_ids, verify_domain_control\n"
        "\n"
        "def run(hass, call):\n"
        "    a = async_extract_entity_ids(hass, call)\n"
        "    b = async_extract_entity_ids(self.hass, call)\n"
        "    c = async_extract_entity_ids(call=call, hass=hass)\n"
        "    d = async_extract_entity_ids(call)\n"
        "    verify_domain_control(hass)\n"
    )
    res = rewrite_source("custom_components/demo/sensor.py", src, [_hass_arg_rule()])
    assert res.changed
    assert res.rewritten == (
        "from homeassistant.helpers.service import async_extract_entity_ids, verify_domain_control\n"
        "\n"
        "def run(hass, call):\n"
        "    a = async_extract_entity_ids(call)\n"
        "    b = async_extract_entity_ids(call)\n"
        "    c = async_extract_entity_ids(call=call)\n"
        "    d = async_extract_entity_ids(call)\n"
        "    verify_domain_control()\n"
    )
    assert "--- a/custom_components/demo/sensor.py" in res.unified_diff()


def test_import_from_module_swap_preserves_multiline_comments():
    rule = Rule.from_dict(
        {
            "id": "core-import-config-entry-scannerentity",
            "breaks_in": "2027.5",
            "symbol": "ScannerEntity",
            "replacement": "homeassistant.components.device_tracker.ScannerEntity",
            "confidence": "high",
            "match": {
                "type": "import_from",
                "modules": ["homeassistant.components.device_tracker.config_entry"],
                "names": ["ScannerEntity"],
            },
        }
    )
    src = (
        "from homeassistant.components.device_tracker.config_entry import (\n"
        "    ScannerEntity,  # keep comment\n"
        ")\n"
    )
    res = rewrite_source("custom_components/demo/device_tracker.py", src, [rule])
    assert res.rewritten == (
        "from homeassistant.components.device_tracker import (\n"
        "    ScannerEntity,  # keep comment\n"
        ")\n"
    )


def test_import_from_splits_partial_import_and_aliases_renamed_symbol():
    rules = load_rules(
        [
            {
                "id": "core-import-config-entry-scannerentity",
                "breaks_in": "2027.5",
                "symbol": "ScannerEntity",
                "replacement": "homeassistant.components.device_tracker.ScannerEntity",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.components.device_tracker.config_entry"],
                    "names": ["ScannerEntity"],
                },
            },
            {
                "id": "core-import-typing-undefined",
                "breaks_in": "2027.12",
                "symbol": "UNDEFINED",
                "replacement": "homeassistant.helpers.typing.Undefined",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.helpers.typing"],
                    "names": ["UNDEFINED"],
                },
            },
        ]
    )
    src = (
        "from homeassistant.components.device_tracker.config_entry import OtherThing, ScannerEntity\n"
        "from homeassistant.helpers.typing import UNDEFINED\n"
    )
    res = rewrite_source("custom_components/demo/__init__.py", src, rules)
    assert res.rewritten == (
        "from homeassistant.components.device_tracker.config_entry import OtherThing\n"
        "from homeassistant.components.device_tracker import ScannerEntity\n"
        "from homeassistant.helpers.typing import Undefined as UNDEFINED\n"
    )


def test_import_from_skips_raw_string_replacements():
    assert not is_valid_dotted_symbol("assumed")
    assert not is_valid_dotted_symbol("p/m³")
    assert is_valid_dotted_symbol("homeassistant.helpers.typing.Undefined")

    rules = load_rules(
        [
            {
                "id": "core-import-config-entries-conn-class-assumed",
                "breaks_in": "2027.5",
                "symbol": "CONN_CLASS_ASSUMED",
                "replacement": "assumed",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.config_entries"],
                    "names": ["CONN_CLASS_ASSUMED"],
                },
            },
            {
                "id": "core-import-const-attr-manufacturer",
                "breaks_in": "2027.12",
                "symbol": "ATTR_MANUFACTURER",
                "replacement": "manufacturer",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.const"],
                    "names": ["ATTR_MANUFACTURER"],
                },
            },
        ]
    )
    src = (
        "from homeassistant.config_entries import CONN_CLASS_ASSUMED\n"
        "from homeassistant.const import ATTR_MANUFACTURER\n"
    )
    res = rewrite_source("custom_components/demo/config_flow.py", src, rules)
    assert not res.changed


def test_device_info_kwarg_renames_and_drops():
    src = (
        "from homeassistant.helpers.device_registry import DeviceInfo\n"
        "\n"
        "info = DeviceInfo(\n"
        "    identifiers={('demo', '1')},\n"
        "    via_device=('demo', 'hub'),\n"
        "    default_manufacturer='Acme',\n"
        "    default_model='X1',\n"
        "    default_name='Sensor',\n"
        "    created_at=123,\n"
        "    modified_at=456,\n"
        ")\n"
    )
    res = rewrite_source("custom_components/demo/sensor.py", src, _device_info_rules())
    assert res.changed
    assert res.rewritten == (
        "from homeassistant.helpers.device_registry import DeviceInfo\n"
        "\n"
        "info = DeviceInfo(\n"
        "    identifiers={('demo', '1')},\n"
        "    via_device_id=('demo', 'hub'),\n"
        "    manufacturer='Acme',\n"
        "    model='X1',\n"
        "    name='Sensor',\n"
        ")\n"
    )


def test_device_info_does_not_create_duplicate_keyword():
    src = "info = DeviceInfo(name='Real', default_name='Fallback')\n"
    res = rewrite_source("custom_components/demo/sensor.py", src, _device_info_rules())
    assert not res.changed


def test_shipped_rules_json_smoke_test(repo_root):
    payload = json.loads((repo_root / "data" / "rules.json").read_text(encoding="utf-8"))
    rules = [r for r in load_rules(payload["rules"]) if r.matchable]
    src = (
        "from homeassistant.config_entries import CONN_CLASS_ASSUMED\n"
        "from homeassistant.components.device_tracker.config_entry import ScannerEntity\n"
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "from homeassistant.helpers.device_registry import DeviceInfo\n"
        "\n"
        "def f(hass, call):\n"
        "    ids = async_extract_entity_ids(hass, call)\n"
        "    return DeviceInfo(via_device=('a', 'b'), created_at=1)\n"
    )
    res = rewrite_source("custom_components/demo/device_tracker.py", src, rules)
    assert "CONN_CLASS_ASSUMED" in res.rewritten
    assert "from homeassistant.components.device_tracker import ScannerEntity" in res.rewritten
    assert "async_extract_entity_ids(call)" in res.rewritten
    assert "DeviceInfo(via_device_id=('a', 'b'))" in res.rewritten
