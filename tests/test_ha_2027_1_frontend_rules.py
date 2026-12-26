"""Tests for HA 2027.1 lazy hass.states / provideHass rules and 2026.12 mwc-* removal."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.blog_rules import load_manual_rules
from tools.rules_engine import Rule, match_js_source, scan_sources

PROVIDE_HASS_RULE = "ha-2027-1-provide-hass-root-states"
LAZY_STATES_ADVISORY = "ha-2027-1-lazy-hass-states-advisory"
MWC_REMOVED_RULE = "frontend-element-mwc-removed"
MWC_PROGRESS_RULE = "frontend-element-mwc-progress-bar"


@pytest.fixture(scope="module")
def manual_rules_raw() -> list[dict]:
    return load_manual_rules(
        Path(__file__).resolve().parent.parent / "data" / "manual_rules.json"
    )


@pytest.fixture(scope="module")
def manual_rule_map(manual_rules_raw: list[dict]) -> dict[str, Rule]:
    return {entry["id"]: Rule.from_dict(entry) for entry in manual_rules_raw}


# --------------------------------------------------------------------------- #
# HA 2027.1 PR #57067: provideHass() on root <home-assistant> / <hc-main>
# --------------------------------------------------------------------------- #


def test_provide_hass_flags_root_calls_including_optional_chaining_and_minified(
    manual_rule_map: dict[str, Rule],
):
    rule = manual_rule_map[PROVIDE_HASS_RULE]
    assert rule.breaks_in == "2027.1"
    assert rule.minified_safe

    direct = 'document.querySelector("home-assistant").provideHass(popupEl);\n'
    hits = match_js_source("src/popup.js", direct, [rule])
    assert [(h.rule_id, h.breaks_in, h.line, h.symbol) for h in hits] == [
        (PROVIDE_HASS_RULE, "2027.1", 1, "provideHass")
    ]

    optional_chain = (
        "const host = document.querySelector('hc-main');\n"
        "host?.provideHass(this);\n"
    )
    hits = match_js_source("src/overlay.ts", optional_chain, [rule])
    assert [(h.rule_id, h.line) for h in hits] == [(PROVIDE_HASS_RULE, 2)]

    minified = (
        "/* bundle */"
        + "a=1;" * 600
        + "async function Me(e){(await Te()).provideHass(e)}"
    )
    hits = match_js_source("dist/browser_mod.min.js", minified, [rule])
    assert [(h.rule_id, h.symbol) for h in hits] == [(PROVIDE_HASS_RULE, "provideHass")]


def test_provide_hass_ignores_compliant_cards_oneshot_reads_comments_and_definitions(
    manual_rule_map: dict[str, Rule],
):
    rule = manual_rule_map[PROVIDE_HASS_RULE]

    standard_card = (
        "class MyCard extends HTMLElement {\n"
        "  set hass(hass) {\n"
        "    this._state = hass.states[this._config.entity];\n"
        "  }\n"
        "}\n"
    )
    assert match_js_source("src/my-card.js", standard_card, [rule]) == []

    oneshot_read = (
        'const states = document.querySelector("home-assistant")?.hass?.states || {};\n'
        "console.log(Object.keys(states).length);\n"
    )
    assert match_js_source("src/check.mjs", oneshot_read, [rule]) == []

    local_def = (
        "export function provideHass(el) { return el; }\n"
        "class Wrapper { provideHass(el) { this.el = el; } }\n"
        "// document.querySelector('home-assistant').provideHass(el);\n"
        'const doc = "call root.provideHass(el) in older HA";\n'
    )
    assert match_js_source("src/compat.js", local_def, [rule]) == []


@pytest.mark.parametrize(
    "migration_snippet",
    [
        'this.dispatchEvent(new CustomEvent("context-request", { bubbles: true, composed: true }));',
        "import { subscribeEntities } from 'home-assistant-js-websocket';",
        "const sub = new ContextSubscriptionController(this, statesContext, cb);",
        "const hub = entityStatesHubContext;",
    ],
)
def test_provide_hass_exempts_files_and_repos_migrated_to_context_or_subscribe(
    manual_rule_map: dict[str, Rule], migration_snippet: str
):
    rule = manual_rule_map[PROVIDE_HASS_RULE]
    same_file = (
        'document.querySelector("home-assistant").provideHass(el);\n'
        f"{migration_snippet}\n"
    )
    assert match_js_source("src/migrated.js", same_file, [rule]) == []

    # Cross-file repo migration via scan_sources().
    findings = scan_sources(
        python=(),
        javascript=[
            ("src/legacy-helper.js", 'document.querySelector("home-assistant").provideHass(el);'),
            ("src/dialog-mount.ts", migration_snippet),
        ],
        rules=[rule],
    )
    assert findings == []


def test_lazy_hass_states_advisory_is_informational_only(
    manual_rule_map: dict[str, Rule],
):
    advisory = manual_rule_map[LAZY_STATES_ADVISORY]
    assert advisory.breaks_in == "2027.1"
    assert not advisory.matchable
    assert advisory.confidence == "info"
    assert match_js_source("src/any.js", "const x = hass.states;", [advisory]) == []


# --------------------------------------------------------------------------- #
# HA 2026.12: Material Web Components (mwc-*) removal
# --------------------------------------------------------------------------- #


def test_mwc_removed_flags_unbundled_elements_in_source_and_minified_bundles(
    manual_rule_map: dict[str, Rule],
):
    rule = manual_rule_map[MWC_REMOVED_RULE]
    assert rule.breaks_in == "2026.12"
    assert rule.minified_safe

    editor = 'const tpl = html`<mwc-list-item .value=${v}>${v}</mwc-list-item>`;\n'
    hits = match_js_source("src/editor.ts", editor, [rule])
    assert [(h.rule_id, h.breaks_in, h.symbol) for h in hits] == [
        (MWC_REMOVED_RULE, "2026.12", "mwc-list-item")
    ]

    minified = "x=1;" * 600 + 'document.createElement("mwc-ripple");'
    hits = match_js_source("dist/card.min.js", minified, [rule])
    assert [(h.rule_id, h.symbol) for h in hits] == [(MWC_REMOVED_RULE, "mwc-ripple")]


def test_mwc_removed_exempts_self_bundled_and_self_defined_elements(
    manual_rule_map: dict[str, Rule],
):
    rule = manual_rule_map[MWC_REMOVED_RULE]

    same_file_import = (
        'import "@material/mwc-button";\n'
        "const tpl = html`<mwc-button>Save</mwc-button>`;\n"
    )
    assert match_js_source("src/panel.ts", same_file_import, [rule]) == []

    same_file_define = (
        'customElements.define("mwc-button", MyButton);\n'
        "const tpl = html`<mwc-button>Save</mwc-button>`;\n"
    )
    assert match_js_source("dist/bundle.js", same_file_define, [rule]) == []

    # Cross-file @material/mwc-* import in another repo file exempts the repo.
    repo_bundled = scan_sources(
        python=(),
        javascript=[
            ("elements/button.ts", 'import "@material/mwc-button/mwc-button";'),
            ("src/editor.ts", "html`<mwc-button>Save</mwc-button>`;"),
        ],
        rules=[rule],
    )
    assert repo_bundled == []


def test_mwc_removed_keeps_flagging_undefined_elements_when_another_is_defined(
    manual_rule_map: dict[str, Rule],
):
    rule = manual_rule_map[MWC_REMOVED_RULE]
    findings = scan_sources(
        python=(),
        javascript=[
            ("src/ripple.ts", 'customElements.define("mwc-ripple", LocalRipple);'),
            (
                "src/editor.ts",
                "html`<mwc-ripple></mwc-ripple><mwc-list-item>A</mwc-list-item>`;",
            ),
        ],
        rules=[rule],
    )
    assert [(f.rule_id, f.symbol) for f in findings] == [
        (MWC_REMOVED_RULE, "mwc-list-item")
    ]


def test_mwc_progress_bar_does_not_double_fire_on_mwc_removed(
    manual_rule_map: dict[str, Rule],
):
    rules = [manual_rule_map[MWC_PROGRESS_RULE], manual_rule_map[MWC_REMOVED_RULE]]
    hits = match_js_source("src/bar.js", "html`<mwc-progress-bar></mwc-progress-bar>`;", rules)
    assert [h.rule_id for h in hits] == [MWC_PROGRESS_RULE]


def test_shipped_rules_json_includes_new_frontend_rules():
    root = Path(__file__).resolve().parent.parent
    rules_by_id = {
        r["id"]: r
        for r in json.loads((root / "data" / "rules.json").read_text(encoding="utf-8"))["rules"]
    }
    assert PROVIDE_HASS_RULE in rules_by_id
    assert rules_by_id[PROVIDE_HASS_RULE]["matchable"] is True
    assert LAZY_STATES_ADVISORY in rules_by_id
    assert rules_by_id[LAZY_STATES_ADVISORY]["matchable"] is False
    assert MWC_REMOVED_RULE in rules_by_id
    assert rules_by_id[MWC_REMOVED_RULE]["matchable"] is True
