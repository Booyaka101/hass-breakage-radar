"""Wave 1 engine v22, extractor fixes, and PEP 594 stdlib removal tests."""

from __future__ import annotations

from tools.blog_rules import load_manual_rules
from tools.extract_rules import (
    _entity_package_exports,
    _what_text,
    build_rules,
    extract_from_source,
    retain_vanished,
)
from tools.rules_engine import (
    ENGINE_VERSION,
    Rule,
    load_rules,
    match_js_source,
    match_source,
)

PEP594_MODULES = (
    "distutils",
    "cgi",
    "cgitb",
    "telnetlib",
    "aifc",
    "audioop",
    "imghdr",
    "sndhdr",
    "sunau",
    "uu",
    "xdrlib",
    "pipes",
    "mailcap",
    "chunk",
    "crypt",
    "spwd",
    "nis",
    "nntplib",
    "ossaudiodev",
)


def test_engine_version_is_22_and_vendored_copy_matches(repo_root):
    assert ENGINE_VERSION >= 22
    tools_copy = (repo_root / "tools" / "rules_engine.py").read_bytes()
    vendored_copy = (
        repo_root / "custom_components" / "breakage_radar" / "rules_engine.py"
    ).read_bytes()
    assert tools_copy == vendored_copy


def test_deprecated_substitute_extracts_and_matches_end_to_end():
    core_src = (
        b"class FlowHelper:\n"
        b'    @deprecated_substitute("FlowHelper.new_method", breaks_in_ha_version="2027.9")\n'
        b"    def legacy_method(self):\n"
        b"        return 1\n"
    )
    records = list(extract_from_source("homeassistant/helpers/flow_helper.py", core_src))
    rules = load_rules(build_rules(records, "2026.1"))
    assert len(rules) == 1
    assert rules[0].matchable is True
    assert rules[0].symbol == "FlowHelper.legacy_method"
    assert rules[0].replacement == "FlowHelper.new_method"

    integration_src = (
        "from homeassistant.helpers.flow_helper import FlowHelper\n\n"
        "def run():\n"
        "    return FlowHelper.legacy_method(None)\n"
    )
    hits = match_source("custom_components/x/__init__.py", integration_src, rules)
    assert [(f.rule_id, f.line) for f in hits] == [("core-call-flowhelper-legacy-method", 4)]


def test_infrared_entity_reexport_pin_matches_package_and_module_imports():
    pkg_init = b"from .entity import InfraredEntity\n"
    entity_src = (
        b'@deprecated_class("homeassistant.components.infrared.InfraredEmitterEntity", '
        b'breaks_in_ha_version="2027.6")\n'
        b"class InfraredEntity:\n    pass\n"
    )
    exports: dict[str, list[str]] = {}
    for canonical, exported in _entity_package_exports(
        "homeassistant/components/infrared/__init__.py", pkg_init
    ):
        exports.setdefault(canonical, []).append(exported)
    records = list(extract_from_source("homeassistant/components/infrared/entity.py", entity_src))
    rules = load_rules(build_rules(records, "2026.1", entity_exports=exports))
    assert rules[0].match == {
        "type": "classbase",
        "bases": ["InfraredEntity"],
        "modules": [
            "homeassistant.components.infrared.entity",
            "homeassistant.components.infrared",
        ],
    }

    pkg_consumer = (
        "from homeassistant.components.infrared import InfraredEntity\n"
        "class MyIR(InfraredEntity[str]):\n    pass\n"
    )
    local_consumer = "class InfraredEntity:\n    pass\nclass MyIR(InfraredEntity):\n    pass\n"
    assert [f.line for f in match_source("custom_components/x/ir.py", pkg_consumer, rules)] == [2]
    assert match_source("custom_components/x/ir.py", local_consumer, rules) == []


def test_what_text_rejects_name_and_retain_vanished_records_metadata():
    import ast

    call = ast.parse("report_usage(what, breaks_in_ha_version='2027.12')").body[0].value
    assert _what_text(call) == ""

    prev = {
        "core_version": "2026.12",
        "rules": [
            {
                "id": "core-call-old-api",
                "kind": "call",
                "symbol": "old_api_very_long_name",
                "message": "m",
                "breaks_in": "2027.8",
                "source": "homeassistant/helpers/foo.py:10",
                "origin": "core-ast",
                "matchable": True,
                "match": {"type": "call", "names": ["old_api_very_long_name"]},
            },
            {
                "id": "core-call-old-kwarg",
                "kind": "call",
                "symbol": "fn(a=...)",
                "message": "m",
                "breaks_in": "2027.8",
                "source": "homeassistant/helpers/bar.py:20",
                "origin": "core-ast",
                "matchable": True,
                "match": {"type": "call_kwarg", "names": ["fn"], "kwargs": ["a"]},
            },
        ],
    }
    kept = retain_vanished(
        [],
        prev,
        floor="2026.12",
        core_version="2027.1",
        discarded=[
            {"symbol": "a", "reason": "not_a_keyword", "source": "homeassistant/helpers/bar.py:20"}
        ],
        retained_date="2027-01-05",
    )
    by_id = {r["id"]: r for r in kept}
    assert by_id["core-call-old-api"]["retain_reason"] == "core_deleted"
    assert by_id["core-call-old-api"]["retained_date"] == "2027-01-05"
    assert by_id["core-call-old-kwarg"]["retain_reason"] == "gate_rejected"


def test_declarative_js_patterns_and_minified_safe():
    rules = [
        Rule(
            id="js-mwc-button",
            kind="js",
            symbol="mwc-button",
            message="mwc-button removed",
            breaks_in="2027.6",
            source="t",
            match={
                "type": "js",
                "pattern": "custom_element",
                "token": "mwc-button",
                "minified_safe": True,
            },
        ),
        Rule(
            id="js-ws-cmd",
            kind="js",
            symbol="lovelace/deprecated_cmd",
            message="ws cmd removed",
            breaks_in="2027.6",
            source="t",
            match={
                "type": "js",
                "pattern": "ws_command",
                "token": "lovelace/deprecated_cmd",
                "minified_safe": True,
            },
        ),
        Rule(
            id="js-custom-card-helpers",
            kind="js",
            symbol="custom-card-helpers",
            message="import removed",
            breaks_in="2027.6",
            source="t",
            match={
                "type": "js",
                "pattern": "js_import",
                "token": "custom-card-helpers",
                "names": ["getLovelace"],
                "minified_safe": False,
            },
        ),
        Rule(
            id="js-legacy-field",
            kind="js",
            symbol="config_entries",
            message="legacy",
            breaks_in="2027.8",
            source="t",
            match={"type": "js", "token": "config_entries"},
        ),
    ]
    assert [r.minified_safe for r in rules] == [True, True, False, False]

    ts_src = (
        'import { getLovelace, fireEvent } from "custom-card-helpers";\n'
        "// <mwc-button> in comment must be ignored\n"
        "const render = () => html`<mwc-button label='Go'></mwc-button>`;\n"
        'const run = (hass) => hass.callWS({ type: "lovelace/deprecated_cmd" });\n'
    )
    hits = match_js_source("src/card.ts", ts_src, rules)
    assert [(f.rule_id, f.line, f.uncertainty) for f in hits] == [
        ("js-custom-card-helpers", 1, ""),
        ("js-mwc-button", 3, ""),
        ("js-ws-cmd", 4, ""),
    ]

    # Non-matching CSS selector or longer custom element tag must stay silent.
    benign = (
        'import { otherHelper } from "custom-card-helpers";\n'
        'document.querySelector(".mwc-button");\n'
        "const el = html`<mwc-button-base></mwc-button-base>`;\n"
    )
    assert match_js_source("src/safe.ts", benign, rules) == []

    # On a minified bundle, only minified_safe=True rules fire.
    minified = (
        'import{getLovelace}from"custom-card-helpers";'
        'const a=html`<mwc-button>x</mwc-button>`;'
        'hass.callWS({type:"lovelace/deprecated_cmd"});'
        "x.config_entries;"
    )
    min_hits = match_js_source("dist/card.min.js", minified, rules)
    assert [f.rule_id for f in min_hits] == ["js-mwc-button", "js-ws-cmd"]
    assert match_js_source("src/card.ts", ts_src, rules, minified_only=True) == [
        hits[1],
        hits[2],
    ]


def test_pep594_manual_rules_cover_all_19_modules_and_respect_guards(repo_root):
    manual = {r["id"]: r for r in load_manual_rules(repo_root / "data" / "manual_rules.json")}
    loaded = []
    for mod in PEP594_MODULES:
        rule_id = f"python-stdlib-{mod}"
        assert rule_id in manual, f"missing {rule_id}"
        entry = manual[rule_id]
        assert entry["breaks_in"] == "2026.3"
        assert entry["match"] == {
            "type": "import",
            "modules": [mod],
            "skip_import_error_guard": True,
        }
        assert "\u2014" not in entry["message"]
        loaded.append(Rule.from_dict(entry))

    source = (
        "import telnetlib\n"
        "from distutils.version import LooseVersion\n"
        "from . import cgi\n"
        "try:\n"
        "    import aifc\n"
        "except (ImportError, ModuleNotFoundError):\n"
        "    aifc = None\n"
    )
    hits = match_source("custom_components/x/__init__.py", source, loaded)
    assert [(f.rule_id, f.line) for f in hits] == [
        ("python-stdlib-telnetlib", 1),
        ("python-stdlib-distutils", 2),
    ]
