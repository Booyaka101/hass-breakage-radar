"""Target boundaries and the difference between a clean and an incomplete check."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.breakage_radar.preview import (
    build_preview,
    next_stable,
    target_findings,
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


@pytest.mark.parametrize(("change", "expected"), [
    ("normal", "no_known_blockers"),
    ("pending", "scanning"),
    ("old_index", "index_stale"),
    ("different_index", "incomplete"),
    ("old_scan", "incomplete"),
    ("no_scan", "incomplete"),
    ("failed", "incomplete"),
    ("partial", "incomplete"),
    ("unknown_deadline", "incomplete"),
    ("known_and_partial", "action_needed_incomplete"),
])
def test_coverage_and_freshness(change, expected):
    now = datetime(2026, 12, 2, tzinfo=UTC)
    generated = (now - timedelta(days=4 if change == "old_index" else 0)).isoformat()
    last_scan = None if change == "no_scan" else now - timedelta(days=2 if change == "old_scan" else 0)
    deadlines = {
        "unknown_deadline": [("integration", "example", "TBD")],
        "known_and_partial": [("integration", "example", "2026.12")],
    }.get(change, [])
    preview = build_preview(
        target_findings(deadlines, "2026.12"),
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
    assert preview["coverage_incomplete"] == (change not in {"normal", "pending"})
