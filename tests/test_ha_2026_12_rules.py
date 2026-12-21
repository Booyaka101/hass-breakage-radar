"""Tests for Home Assistant 2026.10-2026.12 deprecation rules:
- device-info-mapping (2027.12)
- repairs-flow-set-issue-id (2027.12)
- conversation-tool-result-content-tool-result (2027.11)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.blog_rules import load_manual_rules
from tools.rules_engine import Rule, match_source

DEVICE_INFO_RULE = "device-info-mapping"
REPAIRS_ISSUE_ID_RULE = "repairs-flow-set-issue-id"
TOOL_RESULT_RULE = "conversation-tool-result-content-tool-result"


@pytest.fixture(scope="module")
def manual_rule_map() -> dict[str, Rule]:
    raw = load_manual_rules(Path(__file__).resolve().parent.parent / "data" / "manual_rules.json")
    return {entry["id"]: Rule.from_dict(entry) for entry in raw if entry.get("match")}


def _hits(source: str, rule: Rule, path: str = "custom_components/x/entity.py") -> list[tuple[int, str, bool]]:
    return [(f.line, f.symbol, bool(f.uncertainty)) for f in match_source(path, source, [rule])]


# --------------------------------------------------------------------------- #
# DeviceInfo / ChildDeviceInfo dict-style mapping access (2027.12)
# --------------------------------------------------------------------------- #


def test_device_info_mapping_flags_every_deprecated_dict_operation(manual_rule_map):
    rule = manual_rule_map[DEVICE_INFO_RULE]
    source = (
        "from homeassistant.helpers.device_registry import ChildDeviceInfo, DeviceInfo\n"
        "\n"
        "def inspect(child: ChildDeviceInfo, sink):\n"
        "    info = DeviceInfo(identifiers={('demo', '1')}, name='Pump')\n"
        "    m = info['model']\n"
        "    info['sw_version'] = '1.2.3'\n"
        "    g = info.get('manufacturer')\n"
        "    k = info.keys()\n"
        "    it = info.items()\n"
        "    info.update({'hw_version': '2'})\n"
        "    has_name = 'name' in info\n"
        "    merged = {**info, 'extra': 1}\n"
        "    sink(**info)\n"
        "    as_plain = dict(info)\n"
        "    child_name = child['name']\n"
        "    return m, g, k, it, has_name, merged, as_plain, child_name\n"
    )
    assert _hits(source, rule) == [
        (5, "DeviceInfo[...]", False),
        (6, "DeviceInfo[...] =", False),
        (7, "DeviceInfo.get", False),
        (8, "DeviceInfo.keys", False),
        (9, "DeviceInfo.items", False),
        (10, "DeviceInfo.update", False),
        (11, "DeviceInfo in", False),
        (12, "**DeviceInfo", False),
        (13, "**DeviceInfo", False),
        (14, "dict(DeviceInfo)", False),
        (15, "DeviceInfo[...]", False),
    ]


def test_device_info_mapping_tracks_class_attributes_and_properties(manual_rule_map):
    rule = manual_rule_map[DEVICE_INFO_RULE]
    source = (
        "from homeassistant.helpers.entity import DeviceInfo\n"
        "\n"
        "class MyEntity:\n"
        "    def __init__(self):\n"
        "        self._attr_device_info = DeviceInfo(identifiers={('d', '1')})\n"
        "\n"
        "    @property\n"
        "    def device_info(self) -> DeviceInfo:\n"
        "        return self._attr_device_info\n"
        "\n"
        "    def read(self):\n"
        "        self._attr_device_info.update({'model': 'X'})\n"
        "        return self.device_info.get('model')\n"
    )
    assert _hits(source, rule) == [
        (12, "DeviceInfo.update", False),
        (13, "DeviceInfo.get", False),
    ]


def test_device_info_mapping_ignores_supported_uses_plain_dicts_and_dict_guards(manual_rule_map):
    rule = manual_rule_map[DEVICE_INFO_RULE]
    source = (
        "from homeassistant.helpers.device_registry import DeviceInfo\n"
        "\n"
        "def safe(info: DeviceInfo, vendor_payload: dict):\n"
        "    plain = {'model': 'A'}\n"
        "    typed_plain: DeviceInfo = {'model': 'B'}\n"
        "    x = plain['model']\n"
        "    typed_plain['sw_version'] = '1.0'\n"
        "    y = vendor_payload.get('model')\n"
        "    z = info.model\n"
        "    info.sw_version = '2.0'\n"
        "    as_d = info.as_dict()\n"
        "    if isinstance(info, dict):\n"
        "        compat = info.get('model')\n"
        "        compat2 = info['model']\n"
        "    else:\n"
        "        compat = info.model\n"
        "        compat2 = None\n"
        "    if isinstance(info, DeviceInfo):\n"
        "        compat3 = info.model\n"
        "    else:\n"
        "        compat3 = info.get('model')\n"
        "    return x, y, z, as_d, compat, compat2, compat3\n"
    )
    assert _hits(source, rule) == []


def test_device_info_mapping_ignores_non_ha_device_info(manual_rule_map):
    rule = manual_rule_map[DEVICE_INFO_RULE]
    source = (
        "from my_sdk import DeviceInfo\n"
        "\n"
        "def f():\n"
        "    info = DeviceInfo()\n"
        "    return info['model'], info.get('name')\n"
    )
    assert _hits(source, rule) == []


# --------------------------------------------------------------------------- #
# RepairsFlow setting self.issue_id directly (2027.12)
# --------------------------------------------------------------------------- #


def test_repairs_flow_set_issue_id_fires_on_direct_and_local_subclass(manual_rule_map):
    rule = manual_rule_map[REPAIRS_ISSUE_ID_RULE]
    source = (
        "from homeassistant.components.repairs import RepairsFlow\n"
        "\n"
        "class DirectFlow(RepairsFlow):\n"
        "    def __init__(self, issue_id: str) -> None:\n"
        "        self.issue_id = issue_id\n"
        "\n"
        "class BaseFlow(RepairsFlow):\n"
        "    pass\n"
        "\n"
        "class ChildFlow(BaseFlow):\n"
        "    def __init__(self, issue_id: str) -> None:\n"
        "        self.issue_id: str = issue_id\n"
    )
    assert _hits(source, rule, path="custom_components/x/repairs.py") == [
        (5, "issue_id", False),
        (12, "issue_id", False),
    ]


def test_repairs_flow_set_issue_id_ignores_reads_private_attrs_and_other_classes(manual_rule_map):
    rule = manual_rule_map[REPAIRS_ISSUE_ID_RULE]
    source = (
        "from homeassistant.components.repairs import RepairsFlow\n"
        "\n"
        "class CleanFlow(RepairsFlow):\n"
        "    issue_id: str\n"
        "\n"
        "    def __init__(self, issue_id: str) -> None:\n"
        "        self._target_issue_id = issue_id\n"
        "        self.issue_id: str\n"
        "\n"
        "    async def async_step_init(self):\n"
        "        return self.issue_id\n"
        "\n"
        "class Unrelated:\n"
        "    def __init__(self, issue_id: str) -> None:\n"
        "        self.issue_id = issue_id\n"
    )
    assert _hits(source, rule, path="custom_components/x/repairs.py") == []


def test_repairs_flow_set_issue_id_ignores_non_ha_repairs_flow(manual_rule_map):
    rule = manual_rule_map[REPAIRS_ISSUE_ID_RULE]
    source = (
        "from thirdparty import RepairsFlow\n"
        "\n"
        "class ForeignFlow(RepairsFlow):\n"
        "    def __init__(self, issue_id: str) -> None:\n"
        "        self.issue_id = issue_id\n"
    )
    assert _hits(source, rule, path="custom_components/x/repairs.py") == []


# --------------------------------------------------------------------------- #
# ToolResultContent.tool_result (2027.11)
# --------------------------------------------------------------------------- #


def test_tool_result_content_fires_on_isinstance_annotations_and_lists(manual_rule_map):
    rule = manual_rule_map[TOOL_RESULT_RULE]
    source = (
        "from homeassistant.components import conversation\n"
        "from homeassistant.components.conversation.chat_log import ToolResultContent\n"
        "\n"
        "def render(items, content: ToolResultContent, parts: list[conversation.ToolResultContent]):\n"
        "    a = content.tool_result\n"
        "    b = [p.tool_result for p in parts]\n"
        "    c = [x.tool_result for x in items if isinstance(x, conversation.ToolResultContent)]\n"
        "    for item in items:\n"
        "        if isinstance(item, conversation.ToolResultContent):\n"
        "            d = item.tool_result\n"
        "        if isinstance(item, ToolResultContent) and item.tool_result:\n"
        "            pass\n"
        "        if not isinstance(item, ToolResultContent):\n"
        "            continue\n"
        "        e = item.tool_result\n"
        "    return a, b, c, d, e\n"
        "\n"
        "def asserted(item):\n"
        "    assert isinstance(item, ToolResultContent)\n"
        "    return item.tool_result\n"
    )
    assert _hits(source, rule, path="custom_components/x/conversation.py") == [
        (5, "tool_result", False),
        (6, "tool_result", False),
        (7, "tool_result", False),
        (10, "tool_result", False),
        (11, "tool_result", False),
        (15, "tool_result", False),
        (20, "tool_result", False),
    ]


def test_tool_result_content_ignores_negated_assert_outside_branch_and_unrelated(manual_rule_map):
    rule = manual_rule_map[TOOL_RESULT_RULE]
    source = (
        "from homeassistant.components import conversation\n"
        "\n"
        "def safe(content, other):\n"
        "    assert not isinstance(content, conversation.ToolResultContent)\n"
        "    _ = content.tool_result\n"
        "    if isinstance(other, (conversation.ToolResultContent, conversation.UserContent)):\n"
        "        _ = other.tool_result\n"
        "    if isinstance(other, conversation.ToolResultContent):\n"
        "        _ = other.result\n"
        "    _ = other.tool_result\n"
    )
    assert _hits(source, rule, path="custom_components/x/conversation.py") == []


# --------------------------------------------------------------------------- #
# Regression: nested scopes inside if blocks when narrowing is disabled
# --------------------------------------------------------------------------- #


def test_registry_container_rule_still_binds_nested_def_inside_if(manual_rule_map):
    rule = manual_rule_map["device-registry-devices-mapping"]
    source = (
        "from homeassistant.helpers import device_registry as dr\n"
        "\n"
        "async def async_setup_entry(hass, entry, flag):\n"
        "    if flag:\n"
        "        async def handle_service(call):\n"
        "            dev_reg = dr.async_get(hass)\n"
        "            return list(dev_reg.devices.values())\n"
        "        return handle_service\n"
        "    else:\n"
        "        async def fallback(call):\n"
        "            device_registry = dr.async_get(hass)\n"
        "            return device_registry.devices[call.data['id']]\n"
        "        return fallback\n"
    )
    assert _hits(source, rule, path="custom_components/x/__init__.py") == [
        (7, "devices.values", False),
        (12, "devices[...]", False),
    ]


def test_module_level_if_preserves_contract_parameter_for_entry_rule(manual_rule_map):
    rule = manual_rule_map["device-entry-config-entries"]
    source = (
        "if True:\n"
        "    async def async_remove_config_entry_device(hass, config_entry, device_entry):\n"
        "        return bool(device_entry.config_entries)\n"
    )
    assert _hits(source, rule, path="custom_components/x/__init__.py") == [
        (3, "config_entries", False),
    ]
