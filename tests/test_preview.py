"""Target boundaries and the difference between a clean and an incomplete check."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.breakage_radar.preview import (
    NEXT_STEPS,
    blocker_details,
    build_preview,
    next_stable,
    target_findings,
    unchecked_details,
    valid_target,
)


@pytest.mark.parametrize(("running", "expected"), [
    ("2026.11.4", "2026.12"),
    ("2026.12.0", "2027.1"),
    ("2027.1.0b2", "2027.1"),
    ("2027.1.0.dev0", "2027.1"),
    ("unknown", ""),
])
def test_next_stable(running, expected):
    assert next_stable(running) == expected


@pytest.mark.parametrize("value", ["2027.0", "2027.13", "2027.5.1", "2027.5b1", "2027.05"])
def test_only_stable_release_series_are_targets(value):
    assert not valid_target(value)


def test_target_is_inclusive_and_kinds_are_distinct():
    deadlines = [
        ("integration", "same", "2026.12"),
        ("integration", "same", "2027.1"),
        ("card", "same", "2027.1.0"),
        ("integration", "later", "2027.2"),
        ("integration", "unscheduled", "TBD"),
    ]
    report = target_findings(deadlines, "2027.1")
    assert report["blockers"] == ["same (2026.12)", "same card (2027.1)"]
    assert report["blocker_count"] == 2
    assert report["later_deadlines"] == 1
    assert report["unknown_deadlines"] == 1


@pytest.mark.parametrize(("change", "expected", "next_step"), [
    ("normal", "no_known_blockers", "recheck_after_updates"),
    ("pending", "scanning", "wait_for_scan"),
    ("old_index", "index_stale", "wait_for_index"),
    ("different_index", "incomplete", "rescan"),
    ("old_scan", "incomplete", "rescan"),
    ("no_scan", "incomplete", "rescan"),
    ("failed", "incomplete", "check_logs"),
    ("partial", "incomplete", "review_unchecked_files"),
    ("unknown_deadline", "incomplete", "review_unknown_deadlines"),
    ("unsupported", "incomplete", "update_radar"),
    ("known", "action_needed", "review_blockers"),
    ("known_and_partial", "action_needed_incomplete", "review_unchecked_files"),
    ("invalid_target", "incomplete", "choose_target"),
])
def test_coverage_and_freshness(change, expected, next_step):
    now = datetime(2026, 12, 2, tzinfo=UTC)
    generated = (now - timedelta(days=4 if change == "old_index" else 0)).isoformat()
    last_scan = None if change == "no_scan" else now - timedelta(days=2 if change == "old_scan" else 0)
    deadlines = {
        "unknown_deadline": [("integration", "example", "TBD")],
        "known": [("integration", "example", "2026.12")],
        "known_and_partial": [("integration", "example", "2026.12")],
    }.get(change, [])
    preview = build_preview(
        {
            **target_findings(deadlines, "" if change == "invalid_target" else "2026.12"),
            "unchecked_rules": int(change == "unsupported"),
        },
        {"integrations": {
            "rules_matchable": 1,
            "completed_utc": now.isoformat(),
            "index_generated_utc": "" if change == "different_index" else generated,
            "components": {"example": {
                "status": "affected" if deadlines else "clean",
                "unparsed_files": int(change in {"partial", "known_and_partial"}),
                "skipped_files": 0,
                "skipped_minified": 0,
                "unreadable_directories": 0,
            }},
        }},
        index_generated=generated,
        now=now,
        pending=change == "pending",
        last_scan=last_scan,
        scan_failed=change == "failed",
    )
    assert preview["status"] == expected
    assert preview["next_step"] == next_step
    assert preview["coverage_incomplete"] == (change not in {"normal", "known", "pending"})


def test_next_steps_are_all_translated(repo_root):
    component = repo_root / "custom_components" / "breakage_radar"
    for path in (component / "strings.json", component / "translations" / "en.json"):
        labels = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]["next_step"]
        assert set(labels["state"]) == set(NEXT_STEPS)


def test_blocker_details_choose_earliest_and_prefer_checked_evidence():
    finding = {
        "kind": "integration", "domain": "example", "installed_version": "1.0.0",
        "source": "local", "repo_url": "https://github.com/example/project",
    }
    issue = {"url": "https://github.com/example/project/issues/1", "state": "closed"}
    hint = {"tag": "v2.0.0", "url": "https://github.com/example/project/tree/v2.0.0"}
    details = blocker_details([
        ("2027.2", {**finding, "release_hint": hint}),
        ("2027.1", {**finding, "upstream_report": issue}),
        ("2027.1", {**finding, "domain": "second", "upstream_report": issue}),
        ("2027.1.0", {**finding, "domain": "second", "release_hint": hint}),
        ("2027.1", {**finding, "kind": "card", "installed_version": "",
                   "repo_url": "javascript:alert(1)"}),
        ("2027.3", {**finding, "domain": "later"}),
        ("TBD", {**finding, "domain": "unscheduled"}),
    ], "2027.2")
    assert [(row["kind"], row["name"], row["deadline"]) for row in details] == [
        ("card", "example", "2027.1"),
        ("integration", "example", "2027.1"),
        ("integration", "second", "2027.1"),
    ]
    assert details[0]["installed_version"] == details[0]["url"] == ""
    assert details[1]["installed_version"] == "1.0.0"
    assert details[1]["url"] == issue["url"]
    assert details[1]["evidence"] == "Upstream report; no verified fix."
    assert details[2]["url"] == hint["url"]
    assert "One finding absent" in details[2]["evidence"]


def test_unchecked_details_distinguish_partial_matches_minified_and_discovery():
    coverage = {
        "integrations": {
            "rules_matchable": 1, "completed_utc": "now", "index_generated_utc": "index",
            "components": {"good": {"status": "clean"},
                           "partial": {"status": "affected", "unparsed_files": 1}},
        },
        "cards": {
            "rules_matchable": 1, "completed_utc": "now", "index_generated_utc": "index",
            "components": {"example": {"status": "unknown", "skipped_minified": 2}},
        },
    }
    rows = unchecked_details(coverage, "index", {"integrations": {"missing"}}, set())
    assert {row["name"]: row["reason"] for row in rows} == {
        "missing": "Installed inventory changed or could not be confirmed",
        "partial": "Unreadable or unparseable files",
        "example": "Only minified bundles were available to scan",
    }
