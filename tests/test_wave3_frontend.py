"""Wave 3 tests for frontend rule extraction and confirmed UI component rules."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

from tools.blog_rules import load_manual_rules
from tools.extract_frontend_rules import (
    extract_frontend_from_source,
    extract_frontend_rules,
)
from tools.extract_frontend_rules import (
    main as frontend_main,
)
from tools.rules_engine import load_rules, match_js_source, matchable_rules


def _build_synthetic_frontend_tree(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps({"name": "custom-card-helpers", "version": "1.0.0"}),
        encoding="utf-8",
    )

    comp_dir = root / "src" / "components"
    comp_dir.mkdir(parents=True)
    (comp_dir / "legacy-progress.ts").write_text(
        "/**\n"
        " * Legacy progress indicator.\n"
        " * @deprecated Use <ha-progress-bar> instead. Removed in 2026.5.\n"
        " */\n"
        "@localized()\n"
        '@customElement("mwc-progress-bar")\n'
        "export class MwcProgressBar {\n"
        "  connectedCallback() {\n"
        '    console.warn("mwc-progress-bar is deprecated and will be removed in 2026.5; use ha-progress-bar");\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    (comp_dir / "paper-panel.js").write_text(
        "/**\n"
        " * @deprecated Use ha-panel instead (removed in 2027.1).\n"
        " */\n"
        "export class PaperPanel {}\n"
        'customElements.define("paper-legacy-panel", PaperPanel);\n',
        encoding="utf-8",
    )

    helpers_dir = root / "src" / "helpers"
    helpers_dir.mkdir(parents=True)
    (helpers_dir / "legacy-helpers.ts").write_text(
        "/**\n"
        " * @deprecated Use `computeNewDomain` instead. Removed in 2027.3.\n"
        " */\n"
        "export function legacyComputeDomain(entityId: string): string {\n"
        '  return entityId.split(".")[0];\n'
        "}\n"
        "/**\n"
        " * @deprecated WebSocket command `lovelace/legacy_config` will be removed in 2027.4. Use `lovelace/config` instead.\n"
        " */\n"
        "export function fetchLegacyConfig(hass: any) {\n"
        '  return hass.callWS({ type: "lovelace/legacy_config" });\n'
        "}\n"
        "/**\n"
        " * @deprecated CSS variable `--mdc-list-item-height` has no effect in 2026.12; use `--ha-row-item-height`.\n"
        " */\n"
        "export const LEGACY_STYLE_NOTE = true;\n"
        "// console.warn('ha-ignored-comment is deprecated in 2026.5');\n"
        "export function logRuntime(ok: boolean) {\n"
        "  if (!ok) {\n"
        '    console.warn("Connection lost, retrying...");\n'
        "    console.warn(\n"
        '      "ha-legacy-banner is deprecated and removed in 2026.9; use ha-alert"\n'
        "    );\n"
        '    deprecated("ha-old-chip is deprecated in 2027.2, migrate to ha-assist-chip");\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    # Ignored directories / files must never produce rules.
    vendor = root / "node_modules" / "some-pkg"
    vendor.mkdir(parents=True)
    (vendor / "index.ts").write_text(
        '/** @deprecated Removed in 2026.5 */\n@customElement("mwc-vendor-tag")\nexport class V {}\n',
        encoding="utf-8",
    )
    tests_dir = root / "test"
    tests_dir.mkdir(parents=True)
    (tests_dir / "card.test.ts").write_text(
        'console.warn("mwc-test-only is deprecated in 2026.5");\n',
        encoding="utf-8",
    )
    (comp_dir / "bundle.min.js").write_text(
        'console.warn("mwc-minified-only is deprecated in 2026.5");\n',
        encoding="utf-8",
    )


def _pack_tarball(src_dir: Path, tar_path: Path) -> None:
    with tarfile.open(tar_path, "w:gz") as archive:
        archive.add(src_dir, arcname="home-assistant-frontend-dev")


def test_extractor_scans_directory_and_tarball_identically(tmp_path):
    tree = tmp_path / "frontend"
    _build_synthetic_frontend_tree(tree)
    tarball = tmp_path / "frontend-dev.tar.gz"
    _pack_tarball(tree, tarball)

    dir_rules, dir_count = extract_frontend_rules(tree)
    tar_rules, tar_count = extract_frontend_rules(tarball)

    assert dir_count == tar_count == 3
    assert dir_rules == tar_rules

    by_id = {rule["id"]: rule for rule in tar_rules}
    assert "frontend-element-mwc-vendor-tag" not in by_id
    assert "frontend-element-mwc-test-only" not in by_id
    assert "frontend-element-mwc-minified-only" not in by_id
    assert "frontend-element-ha-ignored-comment" not in by_id

    # JSDoc + console.warn for mwc-progress-bar deduplicated into one rule.
    prog = by_id["frontend-element-mwc-progress-bar"]
    assert prog["breaks_in"] == "2026.5"
    assert prog["replacement"] == "ha-progress-bar"
    assert prog["occurrences"] == 2
    assert prog["match"] == {
        "type": "js",
        "pattern": "custom_element",
        "token": "mwc-progress-bar",
        "minified_safe": True,
    }

    # customElements.define pairing with exported class JSDoc.
    panel = by_id["frontend-element-paper-legacy-panel"]
    assert panel["breaks_in"] == "2027.1"
    assert panel["replacement"] == "ha-panel"
    assert panel["match"]["minified_safe"] is True

    # Exported helper function -> js_import (not minified_safe).
    helper = by_id["frontend-import-custom-card-helpers-legacycomputedomain"]
    assert helper["breaks_in"] == "2027.3"
    assert helper["replacement"] == "computeNewDomain"
    assert helper["match"] == {
        "type": "js",
        "pattern": "js_import",
        "token": "custom-card-helpers",
        "names": ["legacyComputeDomain"],
        "minified_safe": False,
    }

    # WS command deprecation.
    ws_rule = by_id["frontend-ws-lovelace-legacy-config"]
    assert ws_rule["breaks_in"] == "2027.4"
    assert ws_rule["replacement"] == "lovelace/config"
    assert ws_rule["match"] == {
        "type": "js",
        "pattern": "ws_command",
        "token": "lovelace/legacy_config",
        "minified_safe": True,
    }

    # CSS variable deprecation -> prose-only (unmatchable info rule).
    css_rule = by_id["frontend-prose-mdc-list-item-height"]
    assert css_rule["breaks_in"] == "2026.12"
    assert css_rule["replacement"] == "--ha-row-item-height"
    assert css_rule["matchable"] is False
    assert css_rule["confidence"] == "info"

    # Runtime console.warn and deprecated() helper signals.
    banner = by_id["frontend-element-ha-legacy-banner"]
    assert banner["breaks_in"] == "2026.9"
    assert banner["replacement"] == "ha-alert"
    chip = by_id["frontend-element-ha-old-chip"]
    assert chip["breaks_in"] == "2027.2"
    assert chip["replacement"] == "ha-assist-chip"


def test_extracted_rules_run_through_rules_engine(tmp_path):
    tree = tmp_path / "frontend"
    _build_synthetic_frontend_tree(tree)
    rules_dicts, _ = extract_frontend_rules(tree)
    rules = load_rules(rules_dicts)

    card_ts = (
        'import { legacyComputeDomain } from "custom-card-helpers";\n'
        "// <mwc-progress-bar> in comment should not fire\n"
        "const tpl = html`<mwc-progress-bar indeterminate></mwc-progress-bar>`;\n"
        'const el = document.createElement("paper-legacy-panel");\n'
        'hass.callWS({ type: "lovelace/legacy_config" });\n'
    )
    hits = match_js_source("src/my-card.ts", card_ts, rules)
    assert [(h.rule_id, h.line) for h in hits] == [
        ("frontend-import-custom-card-helpers-legacycomputedomain", 1),
        ("frontend-element-mwc-progress-bar", 3),
        ("frontend-element-paper-legacy-panel", 4),
        ("frontend-ws-lovelace-legacy-config", 5),
    ]

    minified = (
        'import{legacyComputeDomain}from"custom-card-helpers";'
        'const x=html`<mwc-progress-bar></mwc-progress-bar>`;'
        'hass.callWS({type:"lovelace/legacy_config"});'
    )
    min_hits = match_js_source("dist/my-card.min.js", minified, rules)
    assert [h.rule_id for h in min_hits] == [
        "frontend-element-mwc-progress-bar",
        "frontend-ws-lovelace-legacy-config",
    ]


def test_extractor_handles_optional_breaks_in_and_runtime_api_warning():
    src = (
        "/**\n"
        " * @deprecated Legacy helper without explicit removal release.\n"
        " */\n"
        "export function unnamedDeadlineHelper() {}\n"
        'console.warn("Legacy theme variable --paper-item-icon-color will be removed in 2026.11");\n'
        'console.warn("Unrelated network hiccup");\n'
    )
    records = extract_frontend_from_source(
        "src/common/helpers.ts", src, default_breaks_in="unscheduled"
    )
    assert len(records) == 2
    assert records[0]["breaks_in"] == "unscheduled"
    assert records[0]["match"]["pattern"] == "js_import"
    assert records[1]["breaks_in"] == "2026.11"
    assert records[1]["symbol"] == "--paper-item-icon-color"
    assert records[1]["match"] is None


def test_extractor_cli_writes_valid_payload_and_handles_missing_source(tmp_path):
    tree = tmp_path / "frontend"
    _build_synthetic_frontend_tree(tree)
    tarball = tmp_path / "frontend.tar.gz"
    _pack_tarball(tree, tarball)
    out_json = tmp_path / "out" / "frontend_rules.json"

    assert frontend_main(["--tarball", str(tarball), "--output", str(out_json)]) == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["schema"] == 1
    assert payload["counts"]["files_scanned"] == 3
    assert payload["counts"]["custom_element"] == 4
    assert payload["counts"]["ws_command"] == 1
    assert payload["counts"]["js_import"] == 1
    assert payload["counts"]["prose"] == 1
    assert "frontend_tarball_sha256" in payload

    # Verify load_rules compatibility on CLI output.
    loaded = load_rules(payload["rules"])
    assert len(loaded) == payload["counts"]["total"]

    # Missing source returns exit code 2 cleanly.
    assert (
        frontend_main(
            ["--tarball", str(tmp_path / "missing.tar.gz"), "--offline"]
        )
        == 2
    )


def test_manual_frontend_rules_metadata_and_no_em_dashes(repo_root):
    manual = {
        r["id"]: r
        for r in load_manual_rules(repo_root / "data" / "manual_rules.json")
    }
    expected = {
        "frontend-element-mwc-progress-bar": (
            "2026.5",
            "ha-progress-bar",
            {"mwc-progress-bar"},
        ),
        "frontend-element-ha-textfield": (
            "2026.5",
            "ha-input",
            {"ha-textfield", "ha-outlined-text-field"},
        ),
        "frontend-element-ha-md-list": (
            "2026.11",
            "ha-list-base / ha-list-item-base / ha-list-item-button",
            {"ha-md-list", "ha-md-list-item"},
        ),
        "frontend-element-ha-list": (
            "2026.12",
            "ha-list-base / ha-list-item-base",
            {"ha-list", "ha-list-item", "ha-check-list-item", "ha-radio-list-item"},
        ),
    }

    for rule_id, (breaks_in, replacement, tokens) in expected.items():
        assert rule_id in manual, f"missing {rule_id}"
        entry = manual[rule_id]
        assert entry["kind"] == "js"
        assert entry["breaks_in"] == breaks_in
        assert entry["replacement"] == replacement
        assert entry["source"].startswith("https://developers.home-assistant.io/blog/")
        assert "\u2014" not in entry["message"]
        matcher = entry["match"]
        assert matcher["type"] == "js"
        assert matcher["pattern"] == "custom_element"
        assert matcher["minified_safe"] is True
        actual_tokens = set(matcher.get("tokens") or [matcher["token"]])
        assert actual_tokens == tokens


def test_manual_frontend_rules_match_unminified_and_minified_without_false_positives(
    repo_root,
):
    manual = load_manual_rules(repo_root / "data" / "manual_rules.json")
    frontend_rules = [
        r for r in load_rules(manual) if r.id.startswith("frontend-element-")
    ]

    # All five are pending for a laggard upgrader on HA 2026.4.
    pending_2026_4 = {
        r.id for r in matchable_rules(frontend_rules, current_version="2026.4")
    }
    assert pending_2026_4 == {
        "frontend-element-mwc-progress-bar",
        "frontend-element-ha-textfield",
        "frontend-element-ha-md-list",
        "frontend-element-ha-list",
        "frontend-element-mwc-removed",
    }

    unminified_card = (
        "const render = () => html`\n"
        "  <mwc-progress-bar indeterminate></mwc-progress-bar>\n"
        "  <ha-outlined-text-field label='Name'></ha-outlined-text-field>\n"
        "  <ha-md-list><ha-md-list-item>Row</ha-md-list-item></ha-md-list>\n"
        "  <ha-list><ha-check-list-item>Opt</ha-check-list-item></ha-list>\n"
        "`;\n"
    )
    hits = match_js_source("src/legacy-card.ts", unminified_card, frontend_rules)
    assert [(h.rule_id, h.line) for h in hits] == [
        ("frontend-element-mwc-progress-bar", 2),
        ("frontend-element-ha-textfield", 3),
        ("frontend-element-ha-md-list", 4),
        ("frontend-element-ha-list", 5),
    ]

    # Minified bundle triggers all four because minified_safe is True.
    minified_bundle = (
        'const r=()=>html`<mwc-progress-bar></mwc-progress-bar>'
        '<ha-textfield></ha-textfield>'
        '<ha-md-list-item></ha-md-list-item>'
        '<ha-radio-list-item></ha-radio-list-item>`;'
    )
    min_hits = match_js_source(
        "dist/legacy-card.min.js", minified_bundle, frontend_rules
    )
    assert {h.rule_id for h in min_hits} == {
        "frontend-element-mwc-progress-bar",
        "frontend-element-ha-textfield",
        "frontend-element-ha-md-list",
        "frontend-element-ha-list",
    }

    # Modern replacement elements, CSS class selectors, and comments must stay silent.
    modern_card = (
        "// <mwc-progress-bar> <ha-textfield> <ha-md-list> <ha-list>\n"
        'const q = document.querySelector(".ha-list");\n'
        "const render = () => html`\n"
        "  <ha-progress-bar></ha-progress-bar>\n"
        "  <ha-input label='Name'></ha-input>\n"
        "  <ha-list-base>\n"
        "    <ha-list-item-base>Static</ha-list-item-base>\n"
        "    <ha-list-item-button>Click</ha-list-item-button>\n"
        "  </ha-list-base>\n"
        "`;\n"
    )
    assert match_js_source("src/modern-card.ts", modern_card, frontend_rules) == []


def test_tarball_handles_missing_root_folder(tmp_path):
    """Tarballs without a single top-level wrapper folder still scan cleanly."""
    tar_path = tmp_path / "flat.tar.gz"
    content = (
        b"/** @deprecated Removed in 2026.12. Use ha-list-base. */\n"
        b'@customElement("ha-list")\n'
        b"export class HaList {}\n"
    )
    with tarfile.open(tar_path, "w:gz") as archive:
        info = tarfile.TarInfo(name="src/ha-list.ts")
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))

    rules, count = extract_frontend_rules(tar_path)
    assert count == 1
    assert rules[0]["id"] == "frontend-element-ha-list"
    assert rules[0]["source"] == "src/ha-list.ts:1"
