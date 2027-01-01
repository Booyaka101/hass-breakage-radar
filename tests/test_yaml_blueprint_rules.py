"""Tests for YAML and Blueprint scanning rules and local integration wiring."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from custom_components.breakage_radar.discovery import discover_yaml_inventory
from custom_components.breakage_radar.panel import _build_issue_drafts
from custom_components.breakage_radar.preview import build_preview, target_findings
from custom_components.breakage_radar.report import build_report
from custom_components.breakage_radar.scanner import scan_yaml_files
from tools.blog_rules import load_manual_rules
from tools.check_local import read_yaml
from tools.rules_engine import (
    ENGINE_VERSION,
    Rule,
    ScanStats,
    match_yaml_source,
    scan_sources,
)

EXPECTED_YAML_RULES = {
    "yaml-netatmo-deprecated-webhook-service": "2027.2",
    "yaml-device-tracker-see-action": "2027.5",
    "yaml-remember-the-milk-action": "2027.5",
    "yaml-zwave-js-ping-action": "2027.6",
    "yaml-izone-deprecated-airflow-action": "2027.6",
    "yaml-synology-dsm-deprecated-action": "2027.6",
    "yaml-light-white-brightness": "2027.7",
    "yaml-smartthings-button-event": "2027.7",
    "yaml-vallox-deprecated-action": "2027.7",
}


@pytest.fixture(scope="module")
def manual_yaml_rules_raw() -> list[dict]:
    entries = load_manual_rules(
        Path(__file__).resolve().parent.parent / "data" / "manual_rules.json"
    )
    return [entry for entry in entries if (entry.get("match") or {}).get("type") == "yaml"]


@pytest.fixture(scope="module")
def manual_yaml_rules(manual_yaml_rules_raw: list[dict]) -> list[Rule]:
    return [Rule.from_dict(entry) for entry in manual_yaml_rules_raw]


def test_engine_version_bumped_and_rules_present(
    manual_yaml_rules_raw: list[dict],
):
    assert ENGINE_VERSION >= 34
    by_id = {entry["id"]: entry for entry in manual_yaml_rules_raw}
    assert set(EXPECTED_YAML_RULES) <= set(by_id)
    for rule_id, breaks_in in EXPECTED_YAML_RULES.items():
        entry = by_id[rule_id]
        assert entry["breaks_in"] == breaks_in
        assert entry["source"].startswith("https://github.com/home-assistant/core/")
        assert entry["match"]["type"] == "yaml"


def test_yaml_action_and_service_true_positives(manual_yaml_rules: list[Rule]):
    source = (
        "- alias: Presence fallback\n"
        "  actions:\n"
        "    - action: device_tracker.see # legacy tracker\n"
        "      data:\n"
        "        dev_id: phone\n"
        "    - service: 'zwave_js.ping'\n"
        "    - action: \"synology_dsm.reboot\"\n"
        "    - action: remember_the_milk.personal_create_task\n"
        "    - action: netatmo.register_webhook\n"
        "    - action: izone.airflow_min\n"
        "    - action: vallox.set_profile\n"
    )
    stats = ScanStats()
    hits = match_yaml_source("automations.yaml", source, manual_yaml_rules, stats)
    assert stats.files_scanned == 1
    assert [(h.rule_id, h.line) for h in hits] == [
        ("yaml-device-tracker-see-action", 3),
        ("yaml-zwave-js-ping-action", 6),
        ("yaml-synology-dsm-deprecated-action", 7),
        ("yaml-remember-the-milk-action", 8),
        ("yaml-netatmo-deprecated-webhook-service", 9),
        ("yaml-izone-deprecated-airflow-action", 10),
        ("yaml-vallox-deprecated-action", 11),
    ]


def test_yaml_event_type_inline_and_list(manual_yaml_rules: list[Rule]):
    source = (
        "triggers:\n"
        "  - trigger: event\n"
        "    event_type: smartthings.button\n"
        "  - trigger: event\n"
        "    event_type:\n"
        "      - other.event\n"
        "      - smartthings.button\n"
    )
    hits = match_yaml_source("automations.yaml", source, manual_yaml_rules)
    assert [(h.rule_id, h.line) for h in hits] == [
        ("yaml-smartthings-button-event", 3),
        ("yaml-smartthings-button-event", 7),
    ]


def test_yaml_light_white_brightness_scopes_correctly(manual_yaml_rules: list[Rule]):
    source = (
        "actions:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.kitchen\n"
        "    data:\n"
        "      white: 180\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        "      white: true\n"
        "      brightness: 180\n"
        "  - action: script.turn_on\n"
        "    data:\n"
        "      white: 180\n"
        "action: light.turn_on\n"
        "data:\n"
        "  white: 90\n"
    )
    hits = match_yaml_source("scripts.yaml", source, manual_yaml_rules)
    assert [(h.rule_id, h.line) for h in hits] == [
        ("yaml-light-white-brightness", 6),
        ("yaml-light-white-brightness", 16),
    ]


def test_yaml_ignores_comments_strings_and_blueprint_block_scalars(
    manual_yaml_rules: list[Rule],
):
    blueprint = (
        "blueprint:\n"
        "  name: Example blueprint\n"
        "  description: |\n"
        "    Replaces legacy patterns such as:\n"
        "      action: device_tracker.see\n"
        "      event_type: smartthings.button\n"
        "    Migrated from zwave_js.ping.\n"
        "  domain: automation\n"
        "  input:\n"
        "    target_light: !input my_light\n"
        "# action: device_tracker.see\n"
        "actions:\n"
        "  - action: notify.persistent_notification\n"
        "    data:\n"
        "      message: \"Removed device_tracker.see in old config\"\n"
    )
    assert match_yaml_source("blueprints/automation/me/safe.yaml", blueprint, manual_yaml_rules) == []


def test_scan_sources_runs_yaml_pass(manual_yaml_rules: list[Rule]):
    hits = scan_sources(
        (),
        (),
        manual_yaml_rules,
        yaml_sources=[("automations.yaml", "- action: zwave_js.ping\n")],
    )
    assert [h.rule_id for h in hits] == ["yaml-zwave-js-ping-action"]


def test_discovery_and_local_scan_skip_secrets_and_cache(
    tmp_path: Path, manual_yaml_rules_raw: list[dict]
):
    bp_dir = tmp_path / "blueprints" / "automation" / "author"
    bp_dir.mkdir(parents=True)
    bp_file = bp_dir / "ping.yaml"
    bp_file.write_text(
        "blueprint:\n"
        "  name: Ping\n"
        "actions:\n"
        "  - action: zwave_js.ping\n",
        encoding="utf-8",
    )
    (tmp_path / "automations.yaml").write_text(
        "- action: device_tracker.see\n",
        encoding="utf-8",
    )
    (tmp_path / "secrets.yaml").write_text(
        "action: device_tracker.see\napi_key: super-secret-value\n",
        encoding="utf-8",
    )
    (tmp_path / "secrets_local.yaml").write_text(
        "action: device_tracker.see\n",
        encoding="utf-8",
    )
    pkg_dir = tmp_path / "packages"
    pkg_dir.mkdir()
    (pkg_dir / "bad_utf8.yaml").write_bytes(b"\xff\xfe\x00\x00")

    inv = discover_yaml_inventory(str(tmp_path))
    assert [item["name"] for item in inv["blueprints"]] == [
        "blueprints/automation/author/ping.yaml"
    ]
    assert [item["name"] for item in inv["config_yaml"]] == [
        "automations.yaml",
        "packages/bad_utf8.yaml",
    ]

    cache: dict = {}
    first = scan_yaml_files(
        str(tmp_path),
        manual_yaml_rules_raw,
        current_version="2026.12",
        cache=cache,
    )
    assert first["rules_matchable"] == len(manual_yaml_rules_raw)
    assert first["blueprints"]["blueprints/automation/author/ping.yaml"]["status"] == "affected"
    assert first["config_yaml"]["automations.yaml"]["status"] == "affected"
    assert first["config_yaml"]["packages/bad_utf8.yaml"]["status"] == "unknown"
    assert first["cached_yaml"] == 0

    second = scan_yaml_files(
        str(tmp_path),
        manual_yaml_rules_raw,
        current_version="2026.12",
        cache=cache,
    )
    # Valid files are cached; unreadable/unparseable files are retried every scan.
    assert second["cached_yaml"] == 2


def test_report_does_not_regress_preview_when_no_yaml_rules_shipped():
    index = {
        "schema": 1,
        "generated_utc": "2026-12-30T00:00:00+00:00",
        "core_version": "2026.12",
        "integrations": [],
        "rules": [],
    }
    yaml_scan = {
        "blueprints": {
            "blueprints/automation/a/b.yaml": {
                "status": "unknown",
                "reason": "the index shipped no YAML or blueprint rules",
                "findings": [],
                "files_scanned": 1,
                "unparsed_files": 0,
                "unreadable_directories": 0,
                "skipped_files": 0,
                "file_count_skips": 0,
                "file_size_skips": 0,
                "source_files": 1,
            }
        },
        "config_yaml": {},
        "files_scanned": 1,
        "unparsed_files": 0,
        "skipped_files": 0,
        "rules_matchable": 0,
        "completed_utc": "2026-12-30T00:00:00+00:00",
        "index_generated_utc": "2026-12-30T00:00:00+00:00",
    }
    report = build_report(
        index,
        {},
        current_version="2026.12",
        today=date(2026, 12, 30),
        now=datetime(2026, 12, 30, tzinfo=UTC),
        local_yaml_scan=yaml_scan,
        preview_target="2027.1",
    )
    assert "blueprints" not in report["scan_coverage"]
    preview = build_preview(
        report["target_findings"],
        report["scan_coverage"],
        index_generated=report["index_generated_utc"],
        now=datetime(2026, 12, 30, tzinfo=UTC),
        pending=False,
        last_scan=datetime(2026, 12, 30, tzinfo=UTC),
        scan_failed=False,
    )
    assert preview["status"] == "no_known_blockers"


def test_report_preview_and_panel_drafts_handle_yaml_findings(
    manual_yaml_rules_raw: list[dict],
):
    index = {
        "schema": 1,
        "generated_utc": "2026-12-30T00:00:00+00:00",
        "core_version": "2026.12",
        "integrations": [],
        "rules": manual_yaml_rules_raw,
    }
    yaml_scan = {
        "blueprints": {
            "blueprints/automation/me/test.yaml": {
                "status": "affected",
                "reason": "",
                "findings": [
                    {
                        "rule_id": "yaml-zwave-js-ping-action",
                        "breaks_in": "2027.6",
                        "file": "blueprints/automation/me/test.yaml",
                        "line": 4,
                        "confidence": "high",
                    }
                ],
                "files_scanned": 1,
                "unparsed_files": 0,
                "unreadable_directories": 0,
                "skipped_files": 0,
                "file_count_skips": 0,
                "file_size_skips": 0,
                "source_files": 1,
            }
        },
        "config_yaml": {
            "automations.yaml": {
                "status": "affected",
                "reason": "",
                "findings": [
                    {
                        "rule_id": "yaml-device-tracker-see-action",
                        "breaks_in": "2027.5",
                        "file": "automations.yaml",
                        "line": 1,
                        "confidence": "high",
                    }
                ],
                "files_scanned": 1,
                "unparsed_files": 0,
                "unreadable_directories": 0,
                "skipped_files": 0,
                "file_count_skips": 0,
                "file_size_skips": 0,
                "source_files": 1,
            }
        },
        "files_scanned": 2,
        "unparsed_files": 0,
        "skipped_files": 0,
        "rules_matchable": len(manual_yaml_rules_raw),
        "completed_utc": "2026-12-30T00:00:00+00:00",
        "index_generated_utc": "2026-12-30T00:00:00+00:00",
    }
    report = build_report(
        index,
        {},
        current_version="2026.12",
        today=date(2026, 12, 30),
        now=datetime(2026, 12, 30, tzinfo=UTC),
        local_yaml_scan=yaml_scan,
        preview_target="2027.6",
    )
    assert report["affected_blueprints"] == ["blueprints/automation/me/test.yaml"]
    assert report["affected_config_yaml"] == ["automations.yaml"]
    assert report["affected_count"] == 0
    assert report["target_findings"]["blocker_count"] == 2
    assert "blueprints" in report["scan_coverage"]
    assert "config_yaml" in report["scan_coverage"]
    assert _build_issue_drafts(report) == {}

    labels = target_findings(
        [
            ("blueprint", "my_bp.yaml", "2027.6"),
            ("config", "automations.yaml", "2027.5"),
        ],
        "2027.6",
    )
    assert labels["blockers"] == [
        "automations.yaml (2027.5)",
        "my_bp.yaml blueprint (2027.6)",
    ]


def test_check_local_read_yaml_skips_secrets(tmp_path: Path):
    (tmp_path / "automations.yaml").write_text("- action: zwave_js.ping\n", encoding="utf-8")
    (tmp_path / "secrets.yaml").write_text("token: abcdefghij\n", encoding="utf-8")
    skipped = {
        "capped": 0, "too_big": 0, "unreadable": 0, "minified": 0,
        "unreadable_directories": 0, "no_matchers": 0, "undecodable": 0,
    }
    collected = read_yaml(tmp_path, skipped, has_matchers=True)
    assert [name for name, _ in collected] == ["automations.yaml"]


def test_public_blueprint_catalog_scan_and_board(manual_yaml_rules_raw: list[dict], manual_yaml_rules: list[Rule]):
    import io
    import tarfile

    from tools.build_index import build_payload, render_html, validate_index
    from tools.catalog import merge_extra_repositories
    from tools.common import load_blueprints
    from tools.scan import iter_yaml, scan_repo

    records = load_blueprints()
    assert len(records) >= 10
    assert all(r["category"] == "blueprint" and "/" in r["full_name"] for r in records)

    merged, added = merge_extra_repositories([], records[:2], source="blueprint")
    assert added == 2
    assert merged[0]["category"] == "blueprint"
    assert merged[0]["domain"] is None
    assert merged[0]["source"] == "blueprint"
    assert merged[0]["stargazers_count"] == records[0]["stargazers_count"]

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for path, body in (
            ("repo-main/blueprints/automation/ping.yaml", b"actions:\n  - action: zwave_js.ping\n"),
            ("repo-main/secrets.yaml", b"action: device_tracker.see\n"),
            ("repo-main/.github/workflows/ci.yml", b"action: device_tracker.see\n"),
            ("repo-main/tests/fixture.yaml", b"action: device_tracker.see\n"),
        ):
            info = tarfile.TarInfo(name=path)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    tarball = buf.getvalue()

    assert [name for name, _ in iter_yaml(tarball)] == ["blueprints/automation/ping.yaml"]
    entry = {
        "full_name": "example/bp-pack",
        "category": "blueprint",
        "source": "blueprint",
        "stargazers_count": 42,
    }
    rec, found = scan_repo(entry, manual_yaml_rules, fetched=(tarball, "refs/heads/main"))
    assert rec["category"] == "blueprint"
    assert rec["status"] == "scanned"
    assert [f.rule_id for f in found] == ["yaml-zwave-js-ping-action"]

    rules_doc = {"core_version": "2027.1", "core_ref": "dev", "rules": manual_yaml_rules_raw, "counts": {}}
    catalog_doc = {"integrations": [entry], "counts": {"total": 1, "hacs": 0, "extra": 0}}
    findings_doc = {"repos": {"example/bp-pack": rec}}
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-30T00:00:00+00:00")
    assert validate_index(payload) == []
    assert payload["coverage"]["by_category"]["blueprint"]["affected"] == 1
    board_html = render_html(payload)
    assert "affected blueprints" in board_html
    assert '<option value="blueprint">Blueprints only</option>' in board_html
    assert '<span class="cat">blueprint</span>' in board_html
    assert "<b>0</b><span>in HACS catalogue</span>" in board_html
    assert "<b>1</b><span>blueprint repo</span>" in board_html


def test_yaml_commented_and_quoted_block_scalars_do_not_hide_findings(
    manual_yaml_rules: list[Rule],
):
    source = (
        "# description: >\n"
        "actions:\n"
        "  - action: notify.persistent_notification\n"
        "    data:\n"
        "      message: \"example: |\"\n"
        "  - action: zwave_js.ping\n"
        "# - lambda: |-\n"
        "  - action: device_tracker.see\n"
    )
    hits = match_yaml_source("blueprints/automation/me/comments.yaml", source, manual_yaml_rules)
    assert [(h.rule_id, h.line) for h in hits] == [
        ("yaml-zwave-js-ping-action", 6),
        ("yaml-device-tracker-see-action", 8),
    ]


def test_yaml_same_indent_event_list_and_nested_data_param(
    manual_yaml_rules: list[Rule],
):
    source = (
        "triggers:\n"
        "  - trigger: event\n"
        "    event_type:\n"
        "    - smartthings.button\n"
        "    event_data:\n"
        "      click_type: single\n"
        "actions:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        "      variables:\n"
        "        white: 180\n"
        "      white: 200\n"
    )
    hits = match_yaml_source("automations.yaml", source, manual_yaml_rules)
    assert [(h.rule_id, h.line) for h in hits] == [
        ("yaml-smartthings-button-event", 4),
        ("yaml-light-white-brightness", 12),
    ]


def test_blog_rules_distinguishes_yaml_matchers(manual_yaml_rules_raw: list[dict]):
    from tools.blog_rules import _what_it_matches

    keys = {_what_it_matches(rule["match"]) for rule in manual_yaml_rules_raw}
    assert len(keys) == len(manual_yaml_rules_raw)


def test_check_local_read_yaml_skips_test_fixtures(tmp_path: Path):
    fixtures = tmp_path / "tests" / "fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "legacy.yaml").write_text("- action: device_tracker.see\n", encoding="utf-8")
    (tmp_path / "automations.yaml").write_text("- action: zwave_js.ping\n", encoding="utf-8")
    skipped = {
        "capped": 0, "too_big": 0, "unreadable": 0, "minified": 0,
        "unreadable_directories": 0, "no_matchers": 0, "undecodable": 0,
    }
    collected = read_yaml(tmp_path, skipped, has_matchers=True)
    assert [name for name, _ in collected] == ["automations.yaml"]


def test_yaml_suppressions_and_service_coverage_gaps(manual_yaml_rules_raw: list[dict]):
    from custom_components.breakage_radar.services import (
        _build_coverage_gaps,
        build_domain_check_response,
    )

    index = {
        "schema": 1,
        "generated_utc": "2026-12-30T00:00:00+00:00",
        "core_version": "2026.12",
        "integrations": [],
        "rules": manual_yaml_rules_raw,
    }
    yaml_scan = {
        "blueprints": {
            "blueprints/automation/me/ignored.yaml": {
                "status": "affected",
                "reason": "",
                "findings": [
                    {
                        "rule_id": "yaml-zwave-js-ping-action",
                        "breaks_in": "2027.6",
                        "file": "blueprints/automation/me/ignored.yaml",
                        "line": 4,
                        "confidence": "high",
                    }
                ],
                "files_scanned": 1,
                "unparsed_files": 0,
                "unreadable_directories": 0,
                "skipped_files": 0,
                "file_count_skips": 0,
                "file_size_skips": 0,
                "source_files": 1,
            },
            "blueprints/automation/me/broken.yaml": {
                "status": "unknown",
                "reason": "YAML file could not be read as UTF-8",
                "findings": [],
                "files_scanned": 0,
                "unparsed_files": 1,
                "unreadable_directories": 0,
                "skipped_files": 0,
                "file_count_skips": 0,
                "file_size_skips": 0,
                "source_files": 1,
            },
        },
        "config_yaml": {
            "automations.yaml": {
                "status": "affected",
                "reason": "",
                "findings": [
                    {
                        "rule_id": "yaml-device-tracker-see-action",
                        "breaks_in": "2027.5",
                        "file": "automations.yaml",
                        "line": 1,
                        "confidence": "high",
                    }
                ],
                "files_scanned": 1,
                "unparsed_files": 0,
                "unreadable_directories": 0,
                "skipped_files": 0,
                "file_count_skips": 0,
                "file_size_skips": 0,
                "source_files": 1,
            }
        },
        "files_scanned": 2,
        "unparsed_files": 1,
        "skipped_files": 0,
        "rules_matchable": len(manual_yaml_rules_raw),
        "completed_utc": "2026-12-30T00:00:00+00:00",
        "index_generated_utc": "2026-12-30T00:00:00+00:00",
    }
    report = build_report(
        index,
        {},
        current_version="2026.12",
        today=date(2026, 12, 30),
        now=datetime(2026, 12, 30, tzinfo=UTC),
        ignored_domains=["blueprints/automation/me/ignored.yaml"],
        snoozed_domains={"automations.yaml": "2027-02-01"},
        local_yaml_scan=yaml_scan,
        preview_target="2027.6",
    )
    assert report["affected_blueprints"] == []
    assert report["affected_config_yaml"] == []
    assert report["target_findings"]["blocker_count"] == 0
    assert "blueprints/automation/me/ignored.yaml" in report["ignored_domains"]
    assert "automations.yaml" in report["snoozed_domains"]
    assert "blueprints/automation/me/ignored.yaml" not in report["scan_coverage"]["blueprints"]["components"]
    assert "config_yaml" not in report["scan_coverage"]

    preview = build_preview(
        report["target_findings"],
        report["scan_coverage"],
        index_generated=report["index_generated_utc"],
        now=datetime(2026, 12, 30, tzinfo=UTC),
        pending=False,
        last_scan=datetime(2026, 12, 30, tzinfo=UTC),
        scan_failed=False,
    )
    gaps = _build_coverage_gaps(preview, report)
    assert len(gaps) == 1
    assert gaps[0]["kind"] == "blueprint"
    assert gaps[0]["unparsed_files"] == 1
    assert gaps[0]["source_files"] == 1

    unsuppressed = build_report(
        index,
        {},
        current_version="2026.12",
        today=date(2026, 12, 30),
        now=datetime(2026, 12, 30, tzinfo=UTC),
        local_yaml_scan=yaml_scan,
        preview_target="2027.6",
    )
    check = build_domain_check_response(unsuppressed, "automations.yaml")
    assert check["kind"] == "config"
    assert check["status"] == "affected"
    assert check["findings"]
    assert check["installed_version"] == ""
    assert check["available_update_version"] == ""


def test_build_index_splits_hacs_custom_and_blueprint_counts():
    from tools.build_index import build_payload, render_html, validate_index

    rules_doc = {"core_version": "2027.1", "core_ref": "dev", "rules": [], "counts": {}}
    catalog_doc = {
        "integrations": [
            {"full_name": "a/int", "category": "integration", "domain": "a", "stargazers_count": 1},
            {"full_name": "b/extra", "category": "integration", "domain": "b", "stargazers_count": 0, "source": "extra"},
            {"full_name": "c/bp1", "category": "blueprint", "domain": None, "stargazers_count": 5, "source": "blueprint"},
            {"full_name": "d/bp2", "category": "blueprint", "domain": None, "stargazers_count": 2, "source": "blueprint"},
        ],
        "counts": {"total": 4, "hacs": 1, "extra": 1, "blueprint": 2},
    }
    findings_doc = {"repos": {}}
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-30T00:00:00+00:00")
    assert validate_index(payload) == []
    board = render_html(payload)
    assert "<b>1</b><span>in HACS catalogue</span>" in board
    assert "<b>1</b><span>custom repo</span>" in board
    assert "<b>2</b><span>blueprint repos</span>" in board


def test_discovery_includes_template_blueprints_and_scenes_safely(tmp_path: Path):
    import os

    from custom_components.breakage_radar.discovery import discover_yaml_inventory

    (tmp_path / "blueprints" / "template").mkdir(parents=True)
    (tmp_path / "blueprints" / "template" / "solar_calc.yaml").write_text(
        "blueprint:\n  domain: template\n", encoding="utf-8"
    )
    (tmp_path / "scenes.yaml").write_text("- name: Evening\n", encoding="utf-8")
    (tmp_path / "secrets.yaml").write_text("api_key: supersecret\n", encoding="utf-8")
    (tmp_path / "blueprints" / "template" / "secrets_extra.yaml").write_text(
        "tok: hidden\n", encoding="utf-8"
    )
    outside = tmp_path / "outside.yaml"
    outside.write_text("- action: device_tracker.see\n", encoding="utf-8")
    symlink_target = tmp_path / "blueprints" / "template" / "linked.yaml"
    try:
        os.symlink(outside, symlink_target)
    except (OSError, NotImplementedError):
        pass

    inventory = discover_yaml_inventory(str(tmp_path))
    bp_names = [item["name"] for item in inventory["blueprints"]]
    cfg_names = [item["name"] for item in inventory["config_yaml"]]
    assert "blueprints/template/solar_calc.yaml" in bp_names
    assert all("secrets" not in name for name in bp_names + cfg_names)
    assert "blueprints/template/linked.yaml" not in bp_names
    assert "scenes.yaml" in cfg_names
    assert inventory["discovery_incomplete"] is False

    # Missing blueprint subdirectories are handled gracefully.
    empty_inv = discover_yaml_inventory(str(tmp_path / "does_not_exist"))
    assert empty_inv == {"blueprints": [], "config_yaml": [], "discovery_incomplete": False}


def test_yaml_blueprint_end_to_end_wiring_report_repairs_service_sensor_options(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.config_flow import BreakageRadarOptionsFlow
    from custom_components.breakage_radar.const import (
        CONF_IGNORED_DOMAINS,
        CONF_SNOOZE_DOMAINS,
        DOMAIN,
        ISSUE_ID,
    )
    from custom_components.breakage_radar.repairs import (
        BROKEN_BLUEPRINT_PREFIX,
        BROKEN_CONFIG_PREFIX,
        IMMINENT_BLUEPRINT_PREFIX,
        IMMINENT_CONFIG_PREFIX,
        ComponentWarningRepairFlow,
        ManageWarningsRepairFlow,
        async_create_fix_flow,
        async_sync_issue,
        build_issue_draft,
        extract_repair_patch_pack,
    )
    from custom_components.breakage_radar.sensor import BreakageRadarSensor
    from custom_components.breakage_radar.services import build_domain_check_response

    rules = [
        {
            "id": "yaml-2026-12-removed",
            "breaks_in": "2026.12",
            "message": "Removed in 2026.12.",
            "source": "https://contributors.home-assistant.io/blog/",
            "confidence": "high",
            "matchable": True,
            "match": {"type": "yaml", "action": ["demo.broken"]},
        },
        {
            "id": "yaml-2027-2-imminent",
            "breaks_in": "2027.2",
            "message": "Removed in 2027.2.",
            "source": "https://contributors.home-assistant.io/blog/?token=secret_query_val",
            "confidence": "high",
            "matchable": True,
            "match": {"type": "yaml", "action": ["demo.soon"]},
        },
        {
            "id": "yaml-2027-9-later",
            "breaks_in": "2027.9",
            "message": "Removed in 2027.9.",
            "source": "https://contributors.home-assistant.io/blog/",
            "confidence": "high",
            "matchable": True,
            "match": {"type": "yaml", "action": ["demo.later"]},
        },
    ]
    index = {
        "schema": 1,
        "generated_utc": "2027-01-01T00:00:00+00:00",
        "core_version": "2026.12",
        "integrations": [],
        "rules": rules,
    }

    def _entry(status: str, rule_id: str | None = None, breaks_in: str = "", path: str = "") -> dict:
        findings = (
            [
                {
                    "rule_id": rule_id,
                    "breaks_in": breaks_in,
                    "file": path,
                    "line": 7,
                    "confidence": "high",
                }
            ]
            if rule_id
            else []
        )
        return {
            "status": status,
            "reason": "",
            "findings": findings,
            "files_scanned": 1,
            "unparsed_files": 0,
            "unreadable_directories": 0,
            "skipped_files": 0,
            "file_count_skips": 0,
            "file_size_skips": 0,
            "source_files": 1,
        }

    yaml_scan = {
        "blueprints": {
            "blueprints/template/solar_calc.yaml": _entry(
                "affected", "yaml-2027-2-imminent", "2027.2", "blueprints/template/solar_calc.yaml"
            ),
            "blueprints/automation/broken.yaml": _entry(
                "affected", "yaml-2026-12-removed", "2026.12", "blueprints/automation/broken.yaml"
            ),
            "blueprints/script/later.yaml": _entry(
                "affected", "yaml-2027-9-later", "2027.9", "blueprints/script/later.yaml"
            ),
            "blueprints/template/clean.yaml": _entry("clean"),
        },
        "config_yaml": {
            "scenes.yaml": _entry("affected", "yaml-2026-12-removed", "2026.12", "scenes.yaml"),
            "automations.yaml": _entry("affected", "yaml-2027-2-imminent", "2027.2", "automations.yaml"),
            "packages/later.yaml": _entry("affected", "yaml-2027-9-later", "2027.9", "packages/later.yaml"),
            "scripts.yaml": _entry("clean"),
        },
        "files_scanned": 8,
        "unparsed_files": 0,
        "skipped_files": 0,
        "rules_matchable": len(rules),
        "completed_utc": "2027-01-01T00:00:00+00:00",
        "index_generated_utc": "2027-01-01T00:00:00+00:00",
    }

    report = build_report(
        index,
        {},
        current_version="2026.12",
        today=date(2027, 1, 1),
        now=datetime(2027, 1, 1, tzinfo=UTC),
        alert_window_days=45,
        local_yaml_scan=yaml_scan,
        preview_target="2027.2",
    )
    assert report["summarised_blueprints"] == ["blueprints/script/later.yaml"]
    assert report["summarised_config_yaml"] == ["packages/later.yaml"]
    assert "blueprints/template/solar_calc.yaml" in report["imminent_blueprints"]
    assert "blueprints/automation/broken.yaml" in report["broken_now_blueprints"]
    assert "scenes.yaml" in report["broken_now_config_yaml"]
    assert "automations.yaml" in report["imminent_config_yaml"]

    # Service check_domain parity
    bp_imminent = build_domain_check_response(report, "blueprints/template/solar_calc.yaml")
    assert bp_imminent["kind"] == "blueprint"
    assert bp_imminent["status"] == "imminent"
    assert len(bp_imminent["findings"]) == 1
    assert build_domain_check_response(report, "blueprints/template/clean.yaml")["status"] == "clean"
    assert build_domain_check_response(report, "scenes.yaml")["kind"] == "config"
    assert build_domain_check_response(report, "scenes.yaml")["status"] == "broken_now"
    assert build_domain_check_response(report, "scripts.yaml")["status"] == "clean"

    # Sensor attribute parity
    coord = SimpleNamespace(data=report, index_url="https://example.invalid/index.json", last_error=None)
    attrs = BreakageRadarSensor(coord).extra_state_attributes
    assert attrs["affected_blueprints"] == report["affected_blueprints"]
    assert attrs["affected_config_yaml"] == report["affected_config_yaml"]
    assert attrs["broken_now_blueprints"] == report["broken_now_blueprints"]
    assert attrs["broken_now_config_yaml"] == report["broken_now_config_yaml"]

    # OptionsFlow ignore/snooze picker parity
    flow = BreakageRadarOptionsFlow()
    flow.config_entry = SimpleNamespace(entry_id="e1", options={})
    flow.hass = SimpleNamespace(data={DOMAIN: {"e1": coord}})
    form = asyncio.run(flow.async_step_init())
    ignore_key = next(k for k in form["data_schema"].schema if k == CONF_IGNORED_DOMAINS)
    ignore_opts = form["data_schema"].schema[ignore_key].config.options
    assert "blueprints/template/solar_calc.yaml" in ignore_opts
    assert "scenes.yaml" in ignore_opts
    snooze_key = next(k for k in form["data_schema"].schema if k == CONF_SNOOZE_DOMAINS)
    assert "blueprints/template/solar_calc.yaml" in form["data_schema"].schema[snooze_key].config.options

    # Repairs alert + summary parity and stale cleanup
    created = {}
    monkeypatch.setattr(ir, "created", created, raising=False)
    monkeypatch.setattr(
        ir,
        "async_create_issue",
        lambda _hass, domain, issue_id, **kw: created.__setitem__((domain, issue_id), kw),
    )
    monkeypatch.setattr(
        ir,
        "async_delete_issue",
        lambda _hass, domain, issue_id: created.pop((domain, issue_id), None),
    )
    monkeypatch.setattr(
        ir,
        "async_get",
        lambda _hass: SimpleNamespace(
            issues=created,
            async_get_issue=lambda d, i: SimpleNamespace(**created[(d, i)]) if (d, i) in created else None,
        ),
    )
    hass = SimpleNamespace(
        data={DOMAIN: {"e1": coord}},
        config_entries=SimpleNamespace(
            async_entries=lambda d: [SimpleNamespace(entry_id="e1")] if d == DOMAIN else []
        ),
    )
    async_sync_issue(hass, report)

    assert (DOMAIN, f"{BROKEN_BLUEPRINT_PREFIX}blueprints/automation/broken.yaml") in created
    assert (DOMAIN, f"{IMMINENT_BLUEPRINT_PREFIX}blueprints/template/solar_calc.yaml") in created
    assert (DOMAIN, f"{BROKEN_CONFIG_PREFIX}scenes.yaml") in created
    assert (DOMAIN, f"{IMMINENT_CONFIG_PREFIX}automations.yaml") in created
    bp_issue = created[(DOMAIN, f"{IMMINENT_BLUEPRINT_PREFIX}blueprints/template/solar_calc.yaml")]
    assert bp_issue["translation_key"] == "blueprint_imminent"
    assert "issue_draft" not in bp_issue["translation_placeholders"]
    assert "blueprints/template/solar_calc.yaml:7" in bp_issue["translation_placeholders"]["where"]
    assert "secret_query_val" not in bp_issue["translation_placeholders"]["where"]
    assert build_issue_draft(report, "blueprints/template/solar_calc.yaml", "blueprint", "2027.2") == ""
    assert extract_repair_patch_pack({"patch_packs": {"scenes.yaml": {}}}, "scenes.yaml", "config") is None

    summary = created[(DOMAIN, ISSUE_ID)]
    assert "blueprints:blueprints/script/later.yaml" in summary["data"]
    assert "config_yaml:packages/later.yaml" in summary["data"]
    assert summary["translation_placeholders"]["noun"] == "blueprints and YAML files"

    # Repair flows resolve blueprint/config identities and skip dead placeholders
    async def check_flows():
        bp_flow = await async_create_fix_flow(
            hass,
            f"{IMMINENT_BLUEPRINT_PREFIX}blueprints/template/solar_calc.yaml",
            None,
        )
        assert isinstance(bp_flow, ComponentWarningRepairFlow)
        assert bp_flow._target_identity() == ("blueprints/template/solar_calc.yaml", "blueprint")
        bp_flow.hass = hass
        bp_flow.issue_id = f"{IMMINENT_BLUEPRINT_PREFIX}blueprints/template/solar_calc.yaml"
        bp_form = await bp_flow.async_step_init()
        assert "issue_draft" not in bp_form["description_placeholders"]
        assert "patch_pack" not in bp_form["description_placeholders"]

        summary_flow = ManageWarningsRepairFlow({})
        assert summary_flow._open_items(coord) == [
            "blueprints/script/later.yaml",
            "packages/later.yaml",
        ]

    asyncio.run(check_flows())

    # Removing findings deletes stale blueprint and config alert issues
    cleared_report = {
        **report,
        "broken_now_blueprints": {},
        "imminent_blueprints": {},
        "broken_now_config_yaml": {},
        "imminent_config_yaml": {},
        "summarised_blueprints": [],
        "summarised_config_yaml": [],
    }
    async_sync_issue(hass, cleared_report)
    assert not any(
        issue_id.startswith(
            (BROKEN_BLUEPRINT_PREFIX, IMMINENT_BLUEPRINT_PREFIX, BROKEN_CONFIG_PREFIX, IMMINENT_CONFIG_PREFIX)
        )
        for _, issue_id in created
    )
    assert (DOMAIN, ISSUE_ID) not in created


def test_ha_2027_hardening_pat_registry_timeout_and_diagnostics(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from homeassistant import const as ha_const
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er

    from custom_components.breakage_radar.config_flow import BreakageRadarOptionsFlow
    from custom_components.breakage_radar.const import (
        CONF_ALERT_WINDOW_DAYS,
        CONF_CLEAR_GITHUB_TOKEN,
        CONF_GITHUB_TOKEN,
        CONF_SIDEBAR_PANEL,
        DOMAIN,
        INTEGRATION_VERSION,
    )
    from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
    from custom_components.breakage_radar.diagnostics import async_get_config_entry_diagnostics

    # 1. PAT is never echoed over WebSocket; blank keeps it; clear removes it
    flow = BreakageRadarOptionsFlow()
    flow.config_entry = SimpleNamespace(
        entry_id="e1",
        options={CONF_ALERT_WINDOW_DAYS: 30, CONF_GITHUB_TOKEN: "ghp_supersecret123"},
    )
    flow.hass = SimpleNamespace(data={DOMAIN: {}})
    validated = []

    async def fake_validate(_hass, token):
        validated.append(token)
        return None

    monkeypatch.setattr(
        "custom_components.breakage_radar.config_flow._validate_github_token",
        fake_validate,
    )

    form = asyncio.run(flow.async_step_init())
    pat_key = next(k for k in form["data_schema"].schema if k == CONF_GITHUB_TOKEN)
    assert "ghp_supersecret123" not in repr(pat_key.default)
    assert "ghp_supersecret123" not in repr(pat_key.description)
    assert any(k == CONF_CLEAR_GITHUB_TOKEN for k in form["data_schema"].schema)

    kept = asyncio.run(flow.async_step_init({CONF_ALERT_WINDOW_DAYS: "30", CONF_GITHUB_TOKEN: ""}))
    assert kept["data"][CONF_GITHUB_TOKEN] == "ghp_supersecret123"
    assert validated == []

    cleared = asyncio.run(
        flow.async_step_init(
            {CONF_ALERT_WINDOW_DAYS: "30", CONF_CLEAR_GITHUB_TOKEN: True}
        )
    )
    assert CONF_GITHUB_TOKEN not in cleared["data"]
    assert CONF_CLEAR_GITHUB_TOKEN not in cleared["data"]

    replaced = asyncio.run(
        flow.async_step_init(
            {CONF_ALERT_WINDOW_DAYS: "30", CONF_GITHUB_TOKEN: "ghp_newtoken456"}
        )
    )
    assert replaced["data"][CONF_GITHUB_TOKEN] == "ghp_newtoken456"
    assert validated == ["ghp_newtoken456"]

    # 2. Non-dict Iterable entity registry works in _collect_update_entities
    update_entry = SimpleNamespace(
        domain="update",
        entity_id="update.demo_update",
        config_entry_id="ce1",
    )
    fake_state = SimpleNamespace(
        state="on",
        attributes={"latest_version": "2.0.0", "installed_version": "1.0.0"},
    )
    fake_hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda eid: fake_state if eid == "update.demo_update" else None),
        config_entries=SimpleNamespace(
            async_get_entry=lambda cid: SimpleNamespace(domain="demo") if cid == "ce1" else None
        ),
        data={},
    )
    monkeypatch.setattr(
        er,
        "async_get",
        lambda _hass: SimpleNamespace(entities=[update_entry]),
    )
    coord = BreakageRadarCoordinator(
        fake_hass,
        preview_target="2027.2",
        comparison_enabled=True,
        max_file_size_mb=10,
        github_token="ghp_supersecret123",
    )
    coord._installed = {"demo": "1.0.0"}
    coord._index = {"integrations": []}
    core_upd, updates = coord._collect_update_entities()
    assert core_upd == ""
    assert updates == {"demo": "2.0.0"}

    # 3. async_scan_and_wait raises translated scan_timeout error
    async def wait_timeout():
        coord._local_scan_running = True
        with pytest.raises(HomeAssistantError) as exc_info:
            await coord.async_scan_and_wait(timeout=0.01)
        assert exc_info.value.translation_domain == DOMAIN
        assert exc_info.value.translation_key == "scan_timeout"

    asyncio.run(wait_timeout())

    # 4. diagnostics includes required fields and never leaks PAT
    coord.data = {}
    coord.last_update_success = True
    entry = SimpleNamespace(entry_id="e1", options={CONF_SIDEBAR_PANEL: True})
    diag = asyncio.run(
        async_get_config_entry_diagnostics(
            SimpleNamespace(data={DOMAIN: {"e1": coord}}),
            entry,
        )
    )
    assert diag["integration_version"] == INTEGRATION_VERSION
    assert diag["home_assistant_version"] == str(getattr(ha_const, "__version__", "") or "")
    assert diag["settings"]["preview_target"] == "2027.2"
    assert diag["settings"]["scan_comparison"] is True
    assert diag["settings"]["sidebar_panel"] is True
    assert diag["settings"]["max_file_size_mb"] == 10
    assert diag["settings"]["github_token_configured"] is True
    assert "ghp_supersecret123" not in repr(diag)
