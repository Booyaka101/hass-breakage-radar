"""The js matcher: device-registry WebSocket deprecations in Lovelace cards."""

from __future__ import annotations

import io
import json
import shutil
import tarfile

from tools.rules_engine import (
    Rule,
    dedupe_js_findings,
    load_rules,
    looks_minified_js,
    match_js_source,
    match_source,
    strip_js_comments,
)
from tools.scan import scan_repo


def _js_rules(repo_root) -> list[Rule]:
    payload = json.loads(
        (repo_root / "data" / "manual_rules.json").read_text(encoding="utf-8")
    )
    rules = load_rules(payload["rules"])
    return [r for r in rules if r.match and r.match.get("type") == "js"]


def _read_fixture(fixtures_dir, *parts) -> str:
    return fixtures_dir.joinpath("plugins", *parts).read_text(encoding="utf-8")


def test_worked_example_produces_exactly_one_finding(repo_root, fixtures_dir):
    """The brief's worked example, byte for byte the committed fixture."""
    source = _read_fixture(fixtures_dir, "config_entries_card", "power-card.js")
    findings = match_js_source("src/power-card.js", source, _js_rules(repo_root))
    assert len(findings) == 1
    finding = findings[0]
    assert finding.rule_id == "device-registry-config-entries-field"
    assert finding.breaks_in == "2027.8"
    assert finding.file == "src/power-card.js"
    assert finding.line == 4
    rule = next(
        r for r in _js_rules(repo_root) if r.id == "device-registry-config-entries-field"
    )
    assert rule.replacement == "config_entry_id"


def test_comment_only_mention_produces_zero_findings(repo_root, fixtures_dir):
    source = _read_fixture(fixtures_dir, "comment_only_card", "card.js")
    assert match_js_source("card.js", source, _js_rules(repo_root)) == []


def test_all_four_rules_fire_on_their_own_token(repo_root, fixtures_dir):
    rules = _js_rules(repo_root)
    ts = _read_fixture(fixtures_dir, "ts_plus_bundle", "src", "card.ts")
    ids = {f.rule_id for f in match_js_source("src/card.ts", ts, rules)}
    assert ids == {
        "device-registry-primary-config-entry-field",
        "device-registry-config-entries-subentries-field",
    }
    command = _read_fixture(fixtures_dir, "remove_command_card", "admin-card.ts")
    ids = {f.rule_id for f in match_js_source("admin-card.ts", command, rules)}
    assert ids == {"device-registry-remove-config-entry-command"}
    replacements = {
        r.id: (r.replacement, r.breaks_in)
        for r in rules
        if r.id.startswith("device-registry-")
    }
    assert replacements == {
        "device-registry-config-entries-field": ("config_entry_id", "2027.8"),
        "device-registry-config-entries-subentries-field": ("config_subentry_id", "2027.8"),
        "device-registry-primary-config-entry-field": ("config_entry_id", "2027.8"),
        "device-registry-remove-config-entry-command": ("config/device_registry/remove", "2027.9"),
    }


def test_config_entries_token_does_not_match_the_longer_field(repo_root):
    source = 'hass.callWS({type: "config/device_registry/list"});\nd.config_entries_subentries;\n'
    ids = {f.rule_id for f in match_js_source("c.js", source, _js_rules(repo_root))}
    assert "device-registry-config-entries-field" not in ids
    assert "device-registry-config-entries-subentries-field" in ids


def test_no_websocket_context_means_no_finding(repo_root):
    source = "const entries = device.config_entries;\nfetchSomething(entries);\n"
    assert match_js_source("c.js", source, _js_rules(repo_root)) == []


def test_short_tokens_are_refused_whatever_the_rule_claims():
    rule = Rule(
        id="too-short",
        kind="js",
        symbol="id",
        message="",
        breaks_in="2027.8",
        source="",
        match={"type": "js", "token": "id"},
    )
    assert match_js_source("c.js", 'hass.callWS({type: "config/device_registry/list"}); x.id;', [rule]) == []


def test_python_matcher_never_sees_a_js_rule_and_vice_versa(repo_root):
    js_rules = _js_rules(repo_root)
    python = "class C:\n    def f(self, device):\n        return device.config_entries\n"
    assert match_source("f.py", python, js_rules) == []


def test_strip_js_comments_preserves_strings_and_line_numbers():
    source = 'const url = "https://x/y"; // config_entries here\n/* primary_config_entry */\nconst a = 1;\n'
    stripped = strip_js_comments(source)
    assert '"https://x/y"' in stripped
    assert "config_entries" not in stripped
    assert stripped.count("\n") == source.count("\n")


def test_minified_detection(fixtures_dir):
    assert looks_minified_js("dist/bundle.min.js", "const a=1;")
    long_line = _read_fixture(fixtures_dir, "minified_card", "dist-bundle.js")
    assert looks_minified_js("dist-bundle.js", long_line)
    assert not looks_minified_js("src/card.ts", "const a = 1;\n")


def test_dedupe_prefers_the_source_file_over_the_bundle(repo_root, fixtures_dir):
    rules = _js_rules(repo_root)
    findings = []
    for path in ("src/card.ts", "dist/card.js"):
        text = fixtures_dir.joinpath("plugins", "ts_plus_bundle", *path.split("/")).read_text(
            encoding="utf-8"
        )
        findings.extend(match_js_source(path, text, rules))
    deduped = dedupe_js_findings(findings)
    assert len(deduped) == 2
    assert all(f.file == "src/card.ts" for f in deduped)


def _plugin_tarball(fixtures_dir, tmp_path) -> bytes:
    root = tmp_path / "repo-1.0.0"
    shutil.copytree(fixtures_dir / "plugins" / "ts_plus_bundle", root / "code")
    shutil.copytree(fixtures_dir / "plugins" / "minified_card", root / "build")
    vendor = root / "node_modules" / "home-assistant-js-websocket"
    vendor.mkdir(parents=True)
    (vendor / "index.js").write_text(
        'export const x = (c) => c.sendMessagePromise({type: "config/device_registry/list"}); // d.config_entries\n',
        encoding="utf-8",
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        archive.add(root, arcname="repo-1.0.0")
    return buffer.getvalue()


def test_plugin_repo_scan_dedupes_and_counts_skips(
    repo_root, fixtures_dir, tmp_path, monkeypatch
):
    from tools import scan as scan_module

    body = _plugin_tarball(fixtures_dir, tmp_path)
    monkeypatch.setattr(scan_module, "http_get", lambda url, **kwargs: body)
    entry = {
        "full_name": "someone/some-card",
        "category": "plugin",
        "domain": None,
        "last_version": "1.0.0",
    }
    record, findings = scan_repo(entry, _js_rules(repo_root))
    assert record["status"] == "scanned"
    assert record["category"] == "plugin"
    assert record["skipped_minified"] == 2, "the .min.js and the long-line bundle"
    assert record["skipped_vendor"] == 1
    rule_ids = sorted(f["rule_id"] for f in record["findings"])
    assert rule_ids == [
        "device-registry-config-entries-subentries-field",
        "device-registry-primary-config-entry-field",
    ]
    assert all(f["file"].endswith("src/card.ts") for f in record["findings"])


def test_card_scanner_and_report_raise_a_card_issue(repo_root, fixtures_dir, tmp_path, sample_index):
    from custom_components.breakage_radar.report import build_report
    from custom_components.breakage_radar.scanner import scan_cards

    community = tmp_path / "www" / "community"
    shutil.copytree(
        fixtures_dir / "plugins" / "config_entries_card", community / "power-card"
    )
    shutil.copytree(
        fixtures_dir / "plugins" / "minified_card", community / "bundle-only-card"
    )
    manual = json.loads(
        (repo_root / "data" / "manual_rules.json").read_text(encoding="utf-8")
    )
    rules_payload = [
        {**r, "matchable": True} for r in manual["rules"] if (r.get("match") or {}).get("type") == "js"
    ]
    scan = scan_cards(str(community), rules_payload, current_version="2026.9")
    assert scan["cards"]["power-card"]["status"] == "affected"
    assert scan["cards"]["bundle-only-card"]["status"] == "unknown"
    assert scan["skipped_minified"] == 2

    sample_index["rules"] = rules_payload
    report = build_report(
        sample_index,
        {},
        cards=["power-card", "bundle-only-card"],
        local_card_scan=scan,
        current_version="2026.9",
    )
    assert report["affected_cards"] == ["power-card"]
    assert report["cards_installed_count"] == 2
    assert "bundle-only-card" in report["cards_not_analysed"]
    detail = next(d for d in report["details"] if d["kind"] == "card")
    assert detail["domain"] == "power-card"
    assert detail["rule_id"] == "device-registry-config-entries-field"
    assert detail["source"] == "local"
    assert detail["when"] == "upcoming", "core derives the old fields until 2027.8"
    assert "power-card" in report["summarised_cards"]
    assert report["broken_now_cards"] == {}


def test_url_path_segment_is_not_the_field(repo_root):
    """Measured on a real card: ADNPolymerase/ha-pluviometer-card v0.4.2 calls
    the config-entries REST flow API from a file that also uses callWS. The
    path segment must never satisfy the field rule."""
    source = (
        'if (this._hass.callWS) {\n'
        '  const list = await this._hass.callWS({ type: "config/entity_registry/list" });\n'
        '}\n'
        'const flow = await this._hass.callApi("POST", "config/config_entries/flow", {});\n'
        'await this._hass.callApi("POST", "config/config_entries/flow/" + flow.flow_id, {});\n'
    )
    assert match_js_source("dist/card.js", source, _js_rules(repo_root)) == []


def test_a_type_declaration_is_not_a_read(repo_root):
    """Measured on a real card: MindFreeze/ha-sankey-chart v6.3.0 declares
    config_entries in its own DeviceRegistryEntry interface, in the same file
    that calls callWS, and never reads the field at runtime. A declaration or
    an object-literal key must stay silent; a real read must not."""
    rules = _js_rules(repo_root)
    declaration = (
        'export interface DeviceRegistryEntry {\n'
        '  id: string;\n'
        '  config_entries: string[];\n'
        '  primary_config_entry?: string;\n'
        '}\n'
        'export const getDevices = (hass) => hass.callWS({ type: "config/device_registry/list" });\n'
    )
    assert match_js_source("src/hass.ts", declaration, rules) == []
    read = (
        'const devices = await hass.callWS({ type: "config/device_registry/list" });\n'
        'const mine = cond ? device.config_entries : [];\n'
    )
    ids = {f.rule_id for f in match_js_source("src/hass.ts", read, rules)}
    assert ids == {"device-registry-config-entries-field"}


def test_card_repairs_issues_carry_the_card_name_and_clear(repo_root, sample_index):
    import pytest
    from conftest import report_with_confirmed_fixtures as build_report
    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.const import DOMAIN
    from custom_components.breakage_radar.repairs import async_sync_issue

    if not hasattr(ir, "created"):
        pytest.skip("real Home Assistant installed; covered by HA's own test harness")

    manual = json.loads(
        (repo_root / "data" / "manual_rules.json").read_text(encoding="utf-8")
    )
    js_rules = [
        {**r, "matchable": True}
        for r in manual["rules"]
        if (r.get("match") or {}).get("type") == "js"
    ]
    sample_index["rules"] = js_rules
    sample_index["integrations"] = [
        {
            "full_name": "someone/power-card",
            "category": "plugin",
            "domain": "",
            "repo_url": "https://github.com/someone/power-card",
            "findings": [
                {
                    "rule_id": "device-registry-config-entries-field",
                    "breaks_in": "2027.8",
                    "file": "src/power-card.js",
                    "line": 4,
                    "confidence": "medium",
                }
            ],
        }
    ]

    ir.created.clear()
    # Running 2027.8: the card's deadline has arrived.
    report = build_report(
        sample_index, {}, cards=["power-card"], current_version="2027.8"
    )
    assert report["broken_now_cards"] == {"power-card": "2027.8"}
    async_sync_issue(None, report)
    broken_key = (DOMAIN, "card_broken_power-card")
    assert broken_key in ir.created
    assert ir.created[broken_key]["translation_key"] == "card_broken"
    assert (
        ir.created[broken_key]["translation_placeholders"]["domain"] == "power-card"
    )

    # Card uninstalled: the issue clears.
    async_sync_issue(None, build_report(sample_index, {}, current_version="2027.8"))
    assert broken_key not in ir.created

    # Inside the alert window instead: a WARNING with the card wording.
    from datetime import date

    report = build_report(
        sample_index,
        {},
        cards=["power-card"],
        current_version="2026.9",
        today=date(2027, 7, 20),
    )
    assert "power-card" in report["imminent_cards"]
    async_sync_issue(None, report)
    imminent_key = (DOMAIN, "card_imminent_power-card")
    assert imminent_key in ir.created
    assert ir.created[imminent_key]["translation_key"] == "card_imminent"


def test_a_partly_skipped_card_says_what_was_skipped(repo_root, tmp_path):
    """A card shipping source alongside a bundle is neither fully scanned nor
    bundle-only, and that verdict has to name its cause: the reason string is
    what a user sees when an integration is reported unknown."""
    from custom_components.breakage_radar.scanner import scan_cards

    manual = json.loads(
        (repo_root / "data" / "manual_rules.json").read_text(encoding="utf-8")
    )
    rules = [
        {**r, "matchable": True}
        for r in manual["rules"]
        if (r.get("match") or {}).get("type") == "js"
    ]
    card = tmp_path / "community" / "mixed-card"
    card.mkdir(parents=True)
    (card / "card.js").write_text("export const hello = 1;\n", encoding="utf-8")
    (card / "card.min.js").write_text("const a=1;\n", encoding="utf-8")

    result = scan_cards(str(card.parent), rules, current_version="2026.9")["cards"][
        "mixed-card"
    ]
    assert result["status"] == "unknown"
    assert result["reason"] == "scan truncated: 1 minified of 2 card file(s) skipped"
    assert result["files_scanned"] == 1 and result["skipped_minified"] == 1


def test_minified_detection_ignores_embedded_data_uris(repo_root, fixtures_dir):
    """Issue #110: formatted JS with embedded data:...;base64,... or SVG data URIs
    must not be flagged as minified, while real minified bundles still are."""
    rules = _js_rules(repo_root)
    b64_payload = "A" * 8000
    shutter_like = (
        "class ShutterCard extends HTMLElement {\n"
        "  render() {\n"
        f'    return `background-image: url(data:@file/png;base64,{b64_payload});`;\n'
        "  }\n"
        "}\n"
    )
    assert not looks_minified_js("hass-shutter-card.js", shutter_like)

    shutter_with_finding = (
        shutter_like
        + 'const d = await hass.callWS({type: "config/device_registry/list"});\n'
        + "const e = d.config_entries;\n"
    )
    assert not looks_minified_js("hass-shutter-card.js", shutter_with_finding)
    hits = match_js_source("hass-shutter-card.js", shutter_with_finding, rules)
    assert [f.rule_id for f in hits] == ["device-registry-config-entries-field"]

    inline_map_comment = (
        "export const clean = true;\n"
        f"//# sourceMappingURL=data:application/json;charset=utf-8;base64,{b64_payload}\n"
    )
    assert not looks_minified_js("dist/card.js", inline_map_comment)

    svg_line = f'const icon = "data:image/svg+xml,<svg>{b64_payload}</svg>";\n'
    assert not looks_minified_js("src/icons.js", svg_line)

    minified_with_data_uri = (
        f'const icon="data:image/png;base64,{b64_payload}";'
        + "a=1;" * 1500
    )
    assert looks_minified_js("dist/card.js", minified_with_data_uri)

    long_line = _read_fixture(fixtures_dir, "minified_card", "dist-bundle.js")
    assert looks_minified_js("dist-bundle.js", long_line)
    assert looks_minified_js("dist/bundle.min.js", "const a = 1;\n")


def test_js_and_js_gz_unminified_with_data_uri_scan_clean_and_dedupe(repo_root, tmp_path):
    """Issue #110: .js + .js.gz pairs with data:...;base64,... scan cleanly and dedupe."""
    import gzip

    from custom_components.breakage_radar.scanner import scan_cards

    manual = json.loads(
        (repo_root / "data" / "manual_rules.json").read_text(encoding="utf-8")
    )
    rules = [
        {**r, "matchable": True}
        for r in manual["rules"]
        if (r.get("match") or {}).get("type") == "js"
    ]
    community = tmp_path / "www" / "community"
    card_dir = community / "hass-shutter-card"
    card_dir.mkdir(parents=True)

    clean_src = (
        "const style = `\n"
        f"  background-image: url(data:@file/png;base64,{'B' * 8200});\n"
        "`;\n"
    )
    (card_dir / "hass-shutter-card.js").write_text(clean_src, encoding="utf-8")
    (card_dir / "hass-shutter-card.js.gz").write_bytes(gzip.compress(clean_src.encode("utf-8")))

    clean_res = scan_cards(str(community), rules, current_version="2026.9")["cards"]["hass-shutter-card"]
    assert clean_res["status"] == "clean"
    assert clean_res["files_scanned"] == 2
    assert clean_res["skipped_minified"] == 0
    assert clean_res["skipped_compressed"] == 0

    affected_src = (
        clean_src
        + 'const devs = await hass.callWS({type: "config/device_registry/list"});\n'
        + "const mine = devs.config_entries;\n"
    )
    (card_dir / "hass-shutter-card.js").write_text(affected_src, encoding="utf-8")
    (card_dir / "hass-shutter-card.js.gz").write_bytes(gzip.compress(affected_src.encode("utf-8")))

    affected_res = scan_cards(str(community), rules, current_version="2026.9")["cards"]["hass-shutter-card"]
    assert affected_res["status"] == "affected"
    assert affected_res["files_scanned"] == 2
    assert affected_res["skipped_minified"] == 0
    assert len(affected_res["findings"]) == 1
    assert affected_res["findings"][0]["rule_id"] == "device-registry-config-entries-field"


def test_strip_js_comments_preserves_template_literals_with_comment_markers():
    """Template literals containing /* or // must not trigger comment stripping."""
    source = (
        "const cssText = `\n"
        "  /* keep this CSS comment */\n"
        "  background: url(https://example.com/a.png);\n"
        "`; // real trailing comment\n"
        "const unclosed = `/* unclosed marker inside template`;\n"
        "const after = device.config_entries;\n"
    )
    stripped = strip_js_comments(source)
    assert "/* keep this CSS comment */" in stripped
    assert "https://example.com/a.png" in stripped
    assert "/* unclosed marker inside template" in stripped
    assert "real trailing comment" not in stripped
    assert "const after = device.config_entries;" in stripped
    assert stripped.count("\n") == source.count("\n")


def test_minified_detection_distinguishes_readable_cards_from_minified_bundles(repo_root):
    """Issue #126: readable multi-line cards with long HTML/CSS template lines
    are not minified, while real minified bundles remain flagged."""
    # 1) Multi-line readable card shaped like Statistics-Graph-Chart-Card:
    #    many short lines + several >5000-char HTML/CSS template lines containing /* and //.
    short_lines = [f"  const item_{i} = state.value_{i} ?? 0;" for i in range(600)]
    long_css = "const styles = css`" + ".row{display:flex;color:red}/* c */" * 200 + "`;"
    long_html = (
        "const tpl = html`"
        + '<div class="wrap" data-url="https://example.com">'
        + "<span>item</span>" * 350
        + "</div>`;"
    )
    readable_card = "\n".join(
        [
            "import { LitElement, html, css } from 'lit';",
            long_css,
            *short_lines[:300],
            long_html,
            *short_lines[300:],
            "const url = `/* unclosed inside template // still safe`;",
        ]
    )
    assert not looks_minified_js("statistics-graph-chart-card.js", readable_card)

    # Findings in readable cards with long template lines are still reported.
    readable_with_finding = (
        readable_card
        + '\nconst devs = await hass.callWS({type: "config/device_registry/list"});\n'
        + "const e = devs.config_entries;\n"
    )
    assert not looks_minified_js("statistics-graph-chart-card.js", readable_with_finding)
    hits = match_js_source(
        "statistics-graph-chart-card.js", readable_with_finding, _js_rules(repo_root)
    )
    assert [f.rule_id for f in hits] == ["device-registry-config-entries-field"]

    # 2) Huge comment line in an otherwise readable file is not minified.
    huge_comment_file = "// " + ("x" * 6000) + "\nexport const ok = true;\n"
    assert not looks_minified_js("src/commented.js", huge_comment_file)

    # 3) Single-line minified bundle -> True.
    assert looks_minified_js("dist/single.js", "var a=1;" + ("b=2;" * 1500))

    # 4) License banner + minified bundle -> True.
    license_banner = "\n".join(["/*"] + [f" * License line {i}" for i in range(40)] + [" */"])
    assert looks_minified_js(
        "dist/banner-bundle.js",
        license_banner + "\n" + ("var a=1;" + ("b=2;" * 1500)),
    )

    # 5) ESM header + minified chunk -> True.
    esm_header = "\n".join(
        [
            'import { LitElement as t, html as e } from "lit";',
            'import { customElement as n } from "lit/decorators.js";',
        ]
    )
    assert looks_minified_js(
        "dist/esm-bundle.js",
        esm_header + "\n" + ("export const c=()=>" + ("a=2," * 1500) + "0;"),
    )

    # 6) 1-line Lit HTML minified bundle -> True.
    lit_bundle = (
        'import{LitElement as t,html as e}from"lit";class A extends t{render(){return e`<div>'
        + ("<span>x</span>" * 450)
        + "</div>`}}"
    )
    assert looks_minified_js("dist/lit-bundle.js", lit_bundle)

    # 7) Packed multi-line bundle (>500 mean chars on non-long lines + >5000 line) -> True.
    packed_lines = [("a=1;" * 200) for _ in range(30)] + [("b=2;" * 1400)]
    assert looks_minified_js("dist/packed.js", "\n".join(packed_lines))


def test_js_field_rules_skip_non_device_context_string_literals_hass_and_compat(
    repo_root,
):
    rules = _js_rules(repo_root)

    # String literal array item with callWS + device_registry elsewhere is skipped.
    str_lit = (
        'const x = hass.callWS({ type: "config/device_registry/list" });\n'
        "const fams = [['template', 'Templates'], ['config_entries', 'Integrations']];\n"
    )
    assert match_js_source("card.js", str_lit, rules) == []

    # Bracket property access and template interpolation still fire.
    bracket_and_tpl = (
        'const devs = await hass.callWS({ type: "config/device_registry/list" });\n'
        'const a = devs[0]["config_entries"];\n'
        'const b = `${devs[0].primary_config_entry}`;\n'
    )
    assert {f.rule_id for f in match_js_source("card.js", bracket_and_tpl, rules)} == {
        "device-registry-config-entries-field",
        "device-registry-primary-config-entry-field",
    }

    # hass.config_entries and non-device-registry WS callers stay silent.
    hass_entries = (
        'const d = await this.hass.callWS({ type: "config/device_registry/list" });\n'
        "const mine = (this.hass.config_entries || []).find((e) => e.entry_id === id);\n"
    )
    assert match_js_source("eb-entity-picker.js", hass_entries, rules) == []

    non_device_panel = (
        'const info = await this._hass.callWS({ type: "integration_pins/list" });\n'
        "const entries = info.config_entries || 0;\n"
    )
    assert match_js_source("integration-pins-panel.js", non_device_panel, rules) == []

    panel_js_path = (
        repo_root / "custom_components" / "breakage_radar" / "frontend" / "breakage-radar-panel.js"
    )
    assert (
        match_js_source(
            "frontend/breakage-radar-panel.js",
            panel_js_path.read_text(encoding="utf-8"),
            rules,
        )
        == []
    )

    # config_entry_id-first fallbacks are suppressed, while reverse order / !== && stay flagged.
    compat_ok = (
        'const devs = await hass.callWS({ type: "config/device_registry/list" });\n'
        'function getId(device) {\n'
        '  if (typeof device.config_entry_id === "string" && device.config_entry_id.length > 0) {\n'
        '    return device.config_entry_id;\n'
        '  }\n'
        '  return device.config_entries[0];\n'
        '}\n'
        'const eid = devs[0]?.config_entry_id ?? devs[0]?.primary_config_entry ?? devs[0]?.config_entries?.[0];\n'
    )
    assert match_js_source("compat.js", compat_ok, rules) == []

    reverse_order = (
        'const devs = await hass.callWS({ type: "config/device_registry/list" });\n'
        "const eid = devs[0]?.primary_config_entry ?? devs[0]?.config_entries?.[0] ?? devs[0]?.config_entry_id;\n"
    )
    assert {f.rule_id for f in match_js_source("bad.js", reverse_order, rules)} == {
        "device-registry-config-entries-field",
        "device-registry-primary-config-entry-field",
    }

    neq_and = (
        'const devs = await hass.callWS({ type: "config/device_registry/list" });\n'
        "const miss = devs[0].config_entry_id !== entryId && !(devs[0].config_entries || []).includes(entryId);\n"
    )
    assert {f.rule_id for f in match_js_source("tibber.js", neq_and, rules)} == {
        "device-registry-config-entries-field",
    }


def test_extract_js_receiver_linear_and_edge_cases():
    import time

    from tools.rules_engine import _extract_js_receiver

    assert _extract_js_receiver("devs[  i + 1  ]?.items[ 'k' ] . ") == "devs[i+1]?.items['k']"
    assert _extract_js_receiver("const x = obj [ \"") == "obj"
    assert _extract_js_receiver("a.b['") == "b"
    assert _extract_js_receiver("devs[" + "x" * 30 + "].") == "devs[" + "x" * 30 + "]"
    assert _extract_js_receiver("devs[" + "x" * 31 + "].") is None
    assert _extract_js_receiver("a[b[0]].") is None
    assert _extract_js_receiver("a[b[0]].c.") == "c"
    assert _extract_js_receiver("1foo.") == "foo"
    assert _extract_js_receiver("devs[].") is None
    assert _extract_js_receiver("foo[bar][baz].") is None

    witness = "$.$[" + " ].$[" * 1000
    t0 = time.perf_counter()
    assert _extract_js_receiver(witness) is None
    assert (time.perf_counter() - t0) < 0.05


def test_minified_data_exemptions_and_tarball_bundle_filtering():
    from tools.rules_engine import has_verified_plugin_source, iter_tarball_javascript

    # Inline <svg>, single-line JSON i18n dict, and raw base64 blob are not minified.
    svg_src = "export const icon = () => `\n" + "<svg><circle r='1'/>" + ("<path d='M0 0'/>" * 500) + "</svg>\n`;\n"
    assert not looks_minified_js("src/core/svg/vmc.js", svg_src)

    i18n_src = (
        "export const ZCL_NAMES = {"
        + ",".join(f'"{i}":["Basic_{i}"]' for i in range(400))
        + "};\nexport const ok = 1;\n"
    )
    assert not looks_minified_js("src/backends/zcl-names.js", i18n_src)

    b64_src = "export const FONT = '" + ("A" * 8000) + "';\nexport const ok = true;\n"
    assert not looks_minified_js("src/cards/fonts.js", b64_src)

    # Chunk cap raised to <= 256.
    chunks = [f"dist/chunk-{i}.js" for i in range(20)]
    assert has_verified_plugin_source(["src/card.ts"], chunks)

    # Dot-dirs, coverage, docs, bin are skipped; case-insensitive suffixes & >64 bundle_hashes work.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        def add(rel: str, text: str) -> None:
            raw = text.encode("utf-8")
            info = tarfile.TarInfo(name=f"repo-1.0.0/{rel}")
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))

        add("src/Card.TS", "export const ok = 1;\n")
        add(".hass_dev/www/vendor.js", "a=1;" * 1500)
        add("coverage/prettify.js", "a=1;" * 1500)
        add("docs/demo.js", "a=1;" * 1500)
        add("bin/cli.cjs", "a=1;" * 1500)
        for i in range(75):
            add(f"dist/chunk-{i:03d}.JS", f"export const c{i} = {i};\n")

    skipped: dict[str, int] = {}
    telemetry: dict = {}
    scanned = list(
        iter_tarball_javascript(buf.getvalue(), skipped, whole_repo=True, telemetry=telemetry)
    )
    assert len(scanned) == 76
    assert skipped.get("skipped_minified", 0) == 0
    assert len(telemetry["bundle_hashes"]) == 75
    assert has_verified_plugin_source(
        telemetry["unminified_paths"], telemetry["unverified_minified_paths"]
    )


def test_js_string_scanner_tracks_templates_regexes_and_single_line_quotes(repo_root):
    """Stateful JS lexical scanning prevents quote-parity inversion and nested-template desync."""
    rules = _js_rules(repo_root)

    # Nested ${...} template literals (including inner backticks/quotes/comments) preserve later URLs.
    nested_tpl = (
        "const html = `<div>${items.map((x) => `<span>${x} /* keep */</span>`).join('')}</div>`;\n"
        'const inner = `${foo("a`b") /* strip me */}`;\n'
        'const re = /[/*]"\'/g;\n'
        'const url = "https://example.com/api"; // strip trailing comment\n'
    )
    stripped = strip_js_comments(nested_tpl)
    assert "/* keep */" in stripped
    assert "strip me" not in stripped
    assert "strip trailing comment" not in stripped
    assert '"https://example.com/api"' in stripped
    assert "/[/*]\"'/g" in stripped
    assert stripped.count("\n") == nested_tpl.count("\n")

    # Earlier quotes inside regexes, templates, or unterminated single-line strings must not swallow code.
    parity_trap = (
        'const devices = await hass.callWS({ type: "config/device_registry/list" });\n'
        'const re = /["\']/g;\n'
        "const label = `can't break parity`;\n"
        'const brokenLine = "unterminated\n'
        'const entries = devices[0].config_entries;\n'
        'const suffix = "sensor.grok_bot_last_reply";\n'
    )
    assert {f.rule_id for f in match_js_source("grok-bot-card.js", parity_trap, rules)} == {
        "device-registry-config-entries-field",
    }

    # JSX closing tags must not be parsed as regex literals, and regexes with slashes/classes work.
    jsx_and_regex = (
        'const devices = await hass.callWS({ type: "config/device_registry/list" });\n'
        "const node = <span>a</span><span title=\"x\">b</span>;\n"
        "const hasQuote = /[/\"']/.test(str);\n"
        "const sub = devices[0].config_entries_subentries;\n"
    )
    assert {f.rule_id for f in match_js_source("card.tsx", jsx_and_regex, rules)} == {
        "device-registry-config-entries-subentries-field",
    }

    # Inside template ${...}: string literal array items stay skipped, while code accesses still fire.
    tpl_nested_string_and_code = (
        'const devs = await hass.callWS({ type: "config/device_registry/list" });\n'
        "const ui = `${[['template', 'Templates'], ['config_entries', 'Integrations']].length}`;\n"
        "const text = `literal config_entries mention`;\n"
    )
    assert match_js_source("ha-entity-renamer.js", tpl_nested_string_and_code, rules) == []

    tpl_code_access = (
        'const devs = await hass.callWS({ type: "config/device_registry/list" });\n'
        "const out = `${devs.map((d) => d.primary_config_entry).join(',')}`;\n"
    )
    assert {f.rule_id for f in match_js_source("gridhunt-card.js", tpl_code_access, rules)} == {
        "device-registry-primary-config-entry-field",
    }

