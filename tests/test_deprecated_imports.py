"""Core's second removal mechanism: ``_DEPRECATED_X = DeprecatedAlias(...)``.

Found by the #25 audit. A real Home Assistant container warned that `leafspy`
imports `TrackerEntity` from the deprecated path, and no rule covered it,
because the extractor only ever read ``report_usage(breaks_in_ha_version=)``.

The declarations quoted here are verbatim from home-assistant/core dev at the
version `data/rules.json` was built from.
"""

from __future__ import annotations

from tools.extract_rules import build_rules, extract_deprecated_constants
from tools.rules_engine import Rule, ScanStats, match_source

CONFIG_ENTRY_PY = b'''
from functools import partial

from homeassistant.helpers.deprecation import (
    DeprecatedAlias,
    check_if_deprecated_constant,
)

_DEPRECATED_TrackerEntity = DeprecatedAlias(
    _TrackerEntity, "homeassistant.components.device_tracker.TrackerEntity", "2027.6"
)
_DEPRECATED_ScannerEntity = DeprecatedAlias(
    _ScannerEntity, "homeassistant.components.device_tracker.ScannerEntity", "2027.6"
)

__getattr__ = partial(check_if_deprecated_constant, module_globals=globals())
'''

CONST_PY = b'''
from homeassistant.helpers.deprecation import DeprecatedConstant, DeprecatedConstantEnum

_DEPRECATED_CONCENTRATION_PARTS_PER_MILLION = DeprecatedConstantEnum(
    UnitOfConcentration.PARTS_PER_MILLION, "2027.8"
)
_DEPRECATED_CONCENTRATION_PARTS_PER_CUBIC_METER = DeprecatedConstant(
    "p/m3", "CONCENTRATION_PARTS_PER_CUBIC_METER", "2027.8"
)
'''


def _records(path: str, source: bytes) -> list[dict]:
    return list(extract_deprecated_constants(path, source))


# --------------------------------------------------------------------------- #
# extraction
# --------------------------------------------------------------------------- #


def test_deprecated_aliases_are_extracted_with_their_release():
    records = _records(
        "homeassistant/components/device_tracker/config_entry.py", CONFIG_ENTRY_PY
    )
    assert [(r["symbol"], r["version"]) for r in records] == [
        ("TrackerEntity", "2027.6"),
        ("ScannerEntity", "2027.6"),
    ]
    assert records[0]["module"] == "homeassistant.components.device_tracker.config_entry"
    assert (
        records[0]["replacement"]
        == "homeassistant.components.device_tracker.TrackerEntity"
    )


def test_the_release_is_found_whatever_the_argument_count():
    """DeprecatedConstantEnum takes two arguments, DeprecatedConstant three,
    and the replacement path is a string too."""
    records = _records("homeassistant/const.py", CONST_PY)
    assert [(r["symbol"], r["version"]) for r in records] == [
        ("CONCENTRATION_PARTS_PER_MILLION", "2027.8"),
        ("CONCENTRATION_PARTS_PER_CUBIC_METER", "2027.8"),
    ]
    assert all(r["module"] == "homeassistant.const" for r in records)


def test_a_declaration_with_no_release_label_is_skipped():
    source = b'_DEPRECATED_Thing = DeprecatedAlias(_Thing, "some.other.Thing")\n'
    assert _records("homeassistant/thing.py", source) == []


def test_only_module_level_declarations_count():
    source = b'''
def factory():
    _DEPRECATED_Nested = DeprecatedAlias(_X, "a.b.C", "2027.6")
    return _DEPRECATED_Nested
'''
    assert _records("homeassistant/thing.py", source) == []


def test_ordinary_assignments_are_not_deprecations():
    source = b'ALIAS = DeprecatedAlias(_X, "a.b.C", "2027.6")\n'
    assert _records("homeassistant/thing.py", source) == []


def test_a_file_the_interpreter_cannot_parse_is_recorded_not_swallowed():
    unparsed: list[str] = []
    assert list(
        extract_deprecated_constants(
            "homeassistant/broken.py", b"_DEPRECATED_X = (\n", unparsed
        )
    ) == []
    assert unparsed and "broken.py" in unparsed[0]


# --------------------------------------------------------------------------- #
# the rules that come out
# --------------------------------------------------------------------------- #


def test_the_rule_is_an_import_from_matcher_at_high_confidence():
    records = _records(
        "homeassistant/components/device_tracker/config_entry.py", CONFIG_ENTRY_PY
    )
    rules = {r["id"]: r for r in build_rules(records, "2026.9")}
    rule = rules["core-import-config-entry-trackerentity"]

    assert rule["kind"] == "import"
    assert rule["breaks_in"] == "2027.6"
    # A named import from an exact module: nothing to infer, nothing to confuse.
    assert rule["confidence"] == "high"
    assert rule["matchable"] is True
    assert rule["match"] == {
        "type": "import_from",
        "modules": ["homeassistant.components.device_tracker.config_entry"],
        "names": ["TrackerEntity"],
    }
    assert "Import it from homeassistant.components.device_tracker instead" in (
        rule["message"]
    )


# --------------------------------------------------------------------------- #
# the matcher
# --------------------------------------------------------------------------- #


def _rule() -> Rule:
    records = _records(
        "homeassistant/components/device_tracker/config_entry.py", CONFIG_ENTRY_PY
    )
    payload = next(
        r
        for r in build_rules(records, "2026.9")
        if r["id"] == "core-import-config-entry-trackerentity"
    )
    return Rule.from_dict(payload)


def _hits(source: str) -> list[tuple[str, int]]:
    findings = match_source("custom_components/x/device_tracker.py", source, [_rule()], ScanStats())
    return [(f.rule_id, f.line) for f in findings]


def test_importing_from_the_deprecated_module_is_a_finding():
    assert _hits(
        "from homeassistant.components.device_tracker.config_entry import TrackerEntity\n"
    ) == [("core-import-config-entry-trackerentity", 1)]


def test_the_replacement_path_is_correct_code_and_must_not_match():
    """`colota` and `comma_ai` in the audit sample import it this way and
    Home Assistant logged nothing for them."""
    assert _hits("from homeassistant.components.device_tracker import TrackerEntity\n") == []


def test_a_different_name_from_the_deprecated_module_does_not_match():
    assert _hits(
        "from homeassistant.components.device_tracker.config_entry import ScannerEntity\n"
    ) == []


def test_an_aliased_import_is_still_the_deprecated_import():
    assert _hits(
        "from homeassistant.components.device_tracker.config_entry import "
        "TrackerEntity as TE\n"
    ) == [("core-import-config-entry-trackerentity", 1)]


def test_a_relative_import_cannot_name_the_deprecating_module():
    assert _hits("from .config_entry import TrackerEntity\n") == []


def test_a_same_named_class_of_your_own_is_not_a_finding():
    assert _hits("from .entities import TrackerEntity\n\nclass TrackerEntity:\n    pass\n") == []


def test_one_import_line_reports_once_per_name():
    hits = _hits(
        "from homeassistant.components.device_tracker.config_entry import (\n"
        "    TrackerEntity,\n"
        "    ScannerEntity,\n"
        ")\n"
    )
    assert hits == [("core-import-config-entry-trackerentity", 1)]


def test_import_matcher_and_skip_import_error_guard():
    rule = Rule(
        id="python-stdlib-audioop",
        kind="import",
        symbol="audioop",
        message="audioop removed",
        breaks_in="2026.3",
        source="https://peps.python.org/pep-0594/",
        match={
            "type": "import",
            "modules": ["audioop"],
            "skip_import_error_guard": True,
        },
    )
    unguarded = (
        "import audioop\n"
        "from audioop import mul\n"
    )
    guarded_try = (
        "try:\n"
        "    import audioop\n"
        "except (ImportError, ModuleNotFoundError):\n"
        "    import audioop_lts as audioop\n"
    )
    guarded_except = (
        "try:\n"
        "    import audioop_lts as audioop\n"
        "except ModuleNotFoundError:\n"
        "    import audioop\n"
    )
    reraises = (
        "try:\n"
        "    import audioop\n"
        "except ImportError:\n"
        "    raise\n"
    )
    wrong_exc = (
        "try:\n"
        "    import audioop\n"
        "except ValueError:\n"
        "    pass\n"
    )
    relative = "from . import audioop\nfrom .audioop import mul\n"

    assert [f.line for f in match_source("custom_components/x/a.py", unguarded, [rule])] == [1, 2]
    assert match_source("custom_components/x/b.py", guarded_try, [rule]) == []
    assert match_source("custom_components/x/c.py", guarded_except, [rule]) == []
    assert [f.line for f in match_source("custom_components/x/d.py", reraises, [rule])] == [2]
    assert [f.line for f in match_source("custom_components/x/e.py", wrong_exc, [rule])] == [2]
    assert match_source("custom_components/x/f.py", relative, [rule]) == []


def test_deprecated_constant_replacement_never_reads_value_slot():
    """DeprecatedConstant(value, replacement, breaks_in) puts a string value in
    slot 0, which must never be emitted as 'Import it from <value> instead.'."""
    source = b'''
from homeassistant.helpers.deprecation import DeprecatedConstant, DeprecatedConstantEnum

_DEPRECATED_ATTR_MODEL = DeprecatedConstant("model", None, "2027.12")
_DEPRECATED_ATTR_VIA_DEVICE = DeprecatedConstant("via_device", "via_device_id", "2027.8")
_DEPRECATED_CONCENTRATION_PARTS_PER_CUBIC_METER = DeprecatedConstant(
    "p/m\xc2\xb3", "p/m\xc2\xb3", "2027.8"
)
_DEPRECATED_KW_ONLY = DeprecatedConstant(
    value="legacy", replacement="modern_field", breaks_in_ha_version="2027.12"
)
_DEPRECATED_ENUM = DeprecatedConstantEnum(UnitOfDensity.GRAMS_PER_CUBIC_METER, "2027.8")
'''
    records = _records("homeassistant/const.py", source)
    by_sym = {r["symbol"]: r for r in records}
    assert by_sym["ATTR_MODEL"]["replacement"] == ""
    assert by_sym["ATTR_VIA_DEVICE"]["replacement"] == "via_device_id"
    assert by_sym["CONCENTRATION_PARTS_PER_CUBIC_METER"]["replacement"] == "p/m³"
    assert by_sym["KW_ONLY"]["replacement"] == "modern_field"
    assert by_sym["ENUM"]["replacement"] == ""

    rules = {r["symbol"]: r for r in build_rules(records, "2026.12")}
    assert "Import it from" not in rules["ATTR_MODEL"]["message"]
    assert rules["ATTR_MODEL"]["message"].endswith("removed in Home Assistant 2027.12.")
    assert "Use via_device_id instead." in rules["ATTR_VIA_DEVICE"]["message"]
    assert "Import it from" not in rules["ATTR_VIA_DEVICE"]["message"]
    assert "Use p/m³ instead." in rules["CONCENTRATION_PARTS_PER_CUBIC_METER"]["message"]
    assert "Use modern_field instead." in rules["KW_ONLY"]["message"]
    assert "Import it from" not in rules["ENUM"]["message"]


def test_same_module_import_rename_uses_full_symbol_advice():
    from tools.extract_rules import _import_rule

    same_mod = _import_rule(
        {
            "symbol": "UNDEFINED",
            "module": "homeassistant.helpers.typing",
            "replacement": "homeassistant.helpers.typing.Undefined",
        },
        "2027.12",
    )
    assert same_mod["message"].endswith(
        "Use homeassistant.helpers.typing.Undefined instead."
    )
    assert "Import it from" not in same_mod["message"]

    moved_mod = _import_rule(
        {
            "symbol": "ScannerEntity",
            "module": "homeassistant.components.device_tracker.config_entry",
            "replacement": "homeassistant.components.device_tracker.ScannerEntity",
        },
        "2027.5",
    )
    assert moved_mod["message"].endswith(
        "Import it from homeassistant.components.device_tracker instead."
    )


def test_deprecated_constant_reexported_from_platform_package_matches():
    from tools.extract_rules import _entity_package_exports
    from tools.rules_engine import Rule, match_source

    const_source = b"""
_DEPRECATED_ATTR_CODE_ARM_REQUIRED = DeprecatedConstantEnum(
    AlarmControlPanelEntityStateAttribute.CODE_ARM_REQUIRED, "2028.2.0"
)
"""
    init_source = b"""
from functools import partial
from homeassistant.helpers.deprecation import check_if_deprecated_constant
from .const import (
    _DEPRECATED_ATTR_CODE_ARM_REQUIRED as _DEPRECATED_ATTR_CODE_ARM_REQUIRED,
)
__getattr__ = partial(check_if_deprecated_constant, module_globals=globals())
"""
    exports: dict[str, list[str]] = {}
    for canonical, exported in _entity_package_exports(
        "homeassistant/components/alarm_control_panel/__init__.py",
        init_source,
    ):
        exports.setdefault(canonical, []).append(exported)

    records = _records(
        "homeassistant/components/alarm_control_panel/const.py", const_source
    )
    rules = {r["symbol"]: r for r in build_rules(records, "2026.12", entity_exports=exports)}
    rule = rules["ATTR_CODE_ARM_REQUIRED"]
    assert rule["match"]["modules"] == [
        "homeassistant.components.alarm_control_panel.const",
        "homeassistant.components.alarm_control_panel",
    ]
    compiled = [Rule.from_dict(rule)]
    assert match_source(
        "custom_components/alarmo/alarm_control_panel.py",
        "from homeassistant.components.alarm_control_panel import ATTR_CODE_ARM_REQUIRED\n",
        compiled,
    )
    assert match_source(
        "custom_components/alarmo/alarm_control_panel.py",
        "from homeassistant.components.alarm_control_panel.const import ATTR_CODE_ARM_REQUIRED\n",
        compiled,
    )
    assert not match_source(
        "custom_components/alarmo/alarm_control_panel.py",
        "from homeassistant.components.alarm_control_panel import AlarmControlPanelState\n",
        compiled,
    )
    assert not match_source(
        "custom_components/other/__init__.py",
        "from homeassistant.components.other import ATTR_CODE_ARM_REQUIRED\n",
        compiled,
    )


def test_deprecated_reexport_requires_check_if_deprecated_constant():
    from tools.extract_rules import _entity_package_exports

    init_without_getattr = b"""
from .const import (
    _DEPRECATED_ATTR_CODE_ARM_REQUIRED as _DEPRECATED_ATTR_CODE_ARM_REQUIRED,
)
"""
    assert (
        list(
            _entity_package_exports(
                "homeassistant/components/alarm_control_panel/__init__.py",
                init_without_getattr,
            )
        )
        == []
    )

