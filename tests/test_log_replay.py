"""Tests for runtime log replay CLI (tools/log_replay.py)."""

from __future__ import annotations

import json

from tools.log_replay import diff_findings, main, parse_log_warnings
from tools.rules_engine import load_rules


def _sample_rules():
    return load_rules(
        [
            {
                "id": "core-call-async-extract-entity-ids",
                "breaks_in": "2026.10",
                "symbol": "async_extract_entity_ids",
                "message": "Passes hass argument to async_extract_entity_ids.",
                "confidence": "high",
                "match": {
                    "type": "call_hass_argument",
                    "names": ["async_extract_entity_ids"],
                    "modules": ["homeassistant.helpers.service"],
                },
            },
            {
                "id": "legacy-device-tracker-platform",
                "breaks_in": "2027.5",
                "symbol": "setup_scanner",
                "message": "Legacy device tracker platform.",
                "confidence": "high",
                "match": {
                    "type": "moduledef",
                    "names": ["setup_scanner"],
                    "files": ["device_tracker.py"],
                },
            },
        ]
    )


def test_parse_log_warnings_extracts_and_deduplicates():
    rules = _sample_rules()
    log_text = (
        "2026-10-01 12:00:00.100 INFO (MainThread) [homeassistant.core] Starting Home Assistant\n"
        "2026-10-01 12:00:01.000 WARNING (MainThread) [homeassistant.helpers.frame] "
        "Detected that custom integration 'demo' calls async_extract_entity_ids with a hass argument "
        "at custom_components/demo/sensor.py, line 6: async_extract_entity_ids(hass, call). "
        "This will stop working in Home Assistant 2026.10\n"
        "2026-10-01 12:00:02.000 WARNING (MainThread) [homeassistant.helpers.frame] "
        "Detected that custom integration 'demo' calls async_extract_entity_ids with a hass argument "
        "at custom_components/demo/sensor.py, line 6: async_extract_entity_ids(hass, call). "
        "This will stop working in Home Assistant 2026.10\n"
        "2026-10-01 12:00:03.000 WARNING (MainThread) [homeassistant.helpers.frame] "
        "Detected that custom integration 'demo' uses undocumented_foo which is deprecated and "
        "will stop working in Home Assistant 2027.8\n"
    )
    warnings = parse_log_warnings(log_text, rules)
    assert len(warnings) == 2
    first, second = warnings
    assert first.domain == "demo"
    assert first.file == "custom_components/demo/sensor.py"
    assert first.source_line == 6
    assert first.breaks_in == "2026.10"
    assert first.occurrences == 2
    assert "core-call-async-extract-entity-ids" in first.matched_rule_ids

    assert second.domain == "demo"
    assert second.file is None
    assert second.breaks_in == "2027.8"
    assert second.matched_rule_ids == ()


def test_three_way_diff_confirmed_log_only_and_static_only(tmp_path, capsys):
    comp = tmp_path / "repo" / "custom_components" / "demo"
    comp.mkdir(parents=True)
    (comp / "sensor.py").write_text(
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "\n"
        "def handle(hass, call):\n"
        "    return async_extract_entity_ids(hass, call)\n",
        encoding="utf-8",
    )
    (comp / "device_tracker.py").write_text(
        "def setup_scanner(hass, config, see):\n"
        "    return True\n",
        encoding="utf-8",
    )
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "core-call-async-extract-entity-ids",
                        "breaks_in": "2026.10",
                        "symbol": "async_extract_entity_ids",
                        "message": "Drop hass arg.",
                        "confidence": "high",
                        "match": {
                            "type": "call_hass_argument",
                            "names": ["async_extract_entity_ids"],
                            "modules": ["homeassistant.helpers.service"],
                        },
                    },
                    {
                        "id": "legacy-device-tracker-platform",
                        "breaks_in": "2027.5",
                        "symbol": "setup_scanner",
                        "message": "Legacy tracker.",
                        "confidence": "high",
                        "match": {
                            "type": "moduledef",
                            "names": ["setup_scanner"],
                            "files": ["device_tracker.py"],
                        },
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    log_path = tmp_path / "home-assistant.log"
    log_path.write_text(
        "2026-10-01 12:00:01.000 WARNING (MainThread) [homeassistant.helpers.frame] "
        "Detected that custom integration 'demo' calls async_extract_entity_ids "
        "at custom_components/demo/sensor.py, line 4: async_extract_entity_ids(hass, call). "
        "This will stop working in Home Assistant 2026.10\n"
        "2026-10-01 12:00:02.000 WARNING (MainThread) [homeassistant.helpers.frame] "
        "Detected that custom integration 'demo' accesses legacy_prose_only which is deprecated "
        "and will stop working in Home Assistant 2027.9\n",
        encoding="utf-8",
    )

    code = main(
        [
            str(log_path),
            str(tmp_path / "repo"),
            "--rules",
            str(rules_path),
            "--format",
            "json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["files_scanned"] == 2
    assert len(report["confirmed"]) == 1
    assert report["confirmed"][0]["finding"]["rule_id"] == "core-call-async-extract-entity-ids"
    assert len(report["log_only"]) == 1
    assert "legacy_prose_only" in report["log_only"][0]["message"]
    assert len(report["static_only"]) == 1
    assert report["static_only"][0]["rule_id"] == "legacy-device-tracker-platform"

    text_code = main([str(log_path), str(tmp_path / "repo"), "--rules", str(rules_path)])
    assert text_code == 0
    text_out = capsys.readouterr().out
    assert "Confirmed in both (1):" in text_out
    assert "Log-only - missed by static (1):" in text_out
    assert "Static-only - unexercised or FP (1):" in text_out


def test_domain_filter_excludes_other_integrations():
    rules = _sample_rules()
    warnings = parse_log_warnings(
        "WARNING (MainThread) [homeassistant.helpers.frame] "
        "Detected that custom integration 'alpha' uses async_extract_entity_ids "
        "in Home Assistant 2026.10\n"
        "WARNING (MainThread) [homeassistant.helpers.frame] "
        "Detected that custom integration 'beta' uses something deprecated "
        "in Home Assistant 2027.5\n",
        rules,
    )
    diff = diff_findings(warnings, [], domain="alpha")
    assert len(diff.log_only) == 1
    assert diff.log_only[0].domain == "alpha"


def test_missing_log_or_target_exits_2(tmp_path):
    assert main([str(tmp_path / "missing.log"), str(tmp_path)]) == 2
    log_file = tmp_path / "ha.log"
    log_file.write_text("", encoding="utf-8")
    assert main([str(log_file), str(tmp_path / "missing_dir")]) == 2
