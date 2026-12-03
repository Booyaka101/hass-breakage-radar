"""Render the shipped dashboard with representative Radar sensor states."""

import json
from datetime import datetime

import pytest

jinja = pytest.importorskip("jinja2", reason="Jinja is a dashboard test dependency")
yaml = pytest.importorskip("yaml", reason="PyYAML is a dashboard test dependency")

PREFIX = "sensor.breakage_radar_"


@pytest.fixture
def dashboard(repo_root):
    return yaml.safe_load(
        (repo_root / "examples/upgrade-preview-dashboard.yaml").read_text(encoding="utf-8")
    )


@pytest.fixture
def render(repo_root, dashboard):
    labels = json.loads(
        (repo_root / "custom_components/breakage_radar/strings.json").read_text(encoding="utf-8")
    )["entity"]["sensor"]

    def render_views(status, step, count=None, *, attrs=None, legacy=False, other=None):
        step_id = "what_to_do_next" if legacy else "next_step"
        blockers_id = "blockers_by_target" if legacy else "target_blockers"
        entity_data = {
            "upgrade_preview": (status, {"target_release": "2026.12", **(attrs or {})}),
            step_id: (step, {}),
            blockers_id: (count if count is not None else "unknown", {
                "blocker_1": "one <two> · Installed: 0.2.0 · HA 2026.12.",
                "evidence_1": "https://example.org/a?x=1&y=2",
                "additional_blockers": 1,
            }),
            **(other or {}),
        }

        class States:
            def __getitem__(self, entity_id):
                return entity_data.get(entity_id.removeprefix(PREFIX))

            def __call__(self, entity_id):
                return (self[entity_id] or ("unknown", {}))[0]

        states = States()

        def translated(entity_id):
            key = entity_id.removeprefix(PREFIX)
            return labels["next_step" if key == step_id else key]["state"][states(entity_id)]

        env = jinja.Environment(undefined=jinja.StrictUndefined)
        env.globals.update(
            states=states,
            state_attr=lambda entity_id, attr: (states[entity_id] or ("unknown", {}))[1].get(attr),
            has_value=lambda entity_id: states(entity_id) not in ("unknown", "unavailable"),
            state_translated=translated,
            as_datetime=lambda state, default: datetime.fromisoformat(state) if "T" in state else default,
            as_local=lambda stamp: stamp,
        )
        return tuple(
            env.from_string(view["cards"][0]["content"]).render() for view in dashboard["views"]
        )

    return render_views


@pytest.mark.parametrize(("status", "step", "label", "link"), [
    ("scanning", "wait_for_scan", "Checking installed code", "Scan history and scope"),
    ("action_needed", "review_blockers", "Blockers found", "See findings"),
    ("action_needed_incomplete", "review_blockers", "coverage incomplete", "See findings"),
    ("incomplete", "update_radar", "Check incomplete", "See findings"),
    ("no_blockers_limited", "review_unchecked_files", "No blockers found in available checks", "See coverage details"),
    ("index_stale", "wait_for_index", "Index is out of date", "See findings"),
    ("index_unavailable", "retry_download", "Could not download index", "Scan history and scope"),
    ("no_known_blockers", "recheck_after_updates", "No known blockers", "Scan history and scope"),
    ("unavailable", "unavailable", "Preview unavailable", "Scan history and scope"),
])
def test_verdicts(render, status, step, label, link):
    headline, findings = render(status, step, "1")
    assert label in headline
    assert f"[{link}](/radar-preview/findings)" in headline
    assert ("1 target blocker" in headline) == status.startswith("action_needed")
    assert ("Installed: 0.2.0" in findings) == status.startswith("action_needed")
    assert ("No known blockers" in findings) == (status == "no_known_blockers")
    assert ("earlier warnings in Repairs" in headline) == (status == "index_unavailable")
    assert ("Unchecked code could still contain blockers" in findings) == (status == "no_blockers_limited")
    assert "**Last full local scan:** Not yet" in findings
    _, with_full = render(
        status, step, "1",
        other={"last_checked": ("2026-12-03T12:00:00+00:00", {"last_full_local_scan": "2026-12-03T12:00:00+00:00"})},
    )
    assert "**Last full local scan:** 2026-12-03 12:00" in with_full


@pytest.mark.parametrize("legacy", [False, True])
def test_partial_details(render, legacy):
    _, findings = render(
        "action_needed_incomplete", "wait_for_index", "1", legacy=legacy,
        attrs={
            "unchecked_1": "fixture: unreadable",
            "unchecked_5": "omit me",
            "additional_unchecked": 2,
            "unknown_deadlines": 1,
            "unchecked_rules": 2,
            "later_deadlines": 3,
        },
    )
    assert "index is out of date" in findings
    assert "one &lt;two&gt;" in findings
    assert 'href="https://example.org/a?x=1&amp;y=2"' in findings
    assert "fixture: unreadable" in findings
    assert "omit me" not in findings
    assert "2 more. Choose **Download diagnostics**" in findings
    assert "**Unknown removal dates:** 1" in findings
    assert "**Unsupported rules:** 2" in findings
    assert "**Later removal dates:** 3" in findings


def test_checklist_appears_before_findings_when_present(render):
    headline, findings = render("action_needed_incomplete", "review_blockers", "1", attrs={
        "plan_review": "review <this> (2026.12)",
        "plan_test": "test <this>",
        "plan_recheck": "Press Scan now after making changes.",
    })
    assert "Upgrade checklist" not in headline
    assert findings.index("### Upgrade checklist") < findings.index("### Target blockers")
    assert "review &lt;this&gt; (2026.12)" in findings
    assert "test &lt;this&gt;" in findings
    assert "Open dashboards that use them" in findings
    assert "Press Scan now after making changes." in findings
    assert "Upgrade checklist" not in render("no_known_blockers", "recheck_after_updates", "0")[1]


@pytest.mark.parametrize("count", ["0", None])
def test_existing_blocker_sensor_does_not_fall_back_to_old_count(render, count):
    headline, findings = render(
        "action_needed_incomplete", "review_unchecked_files", count,
        other={"blockers_by_target": ("9", {"blocker_1": "old row"})},
    )
    assert "9 target blockers" not in headline
    assert "old row" not in findings


@pytest.mark.parametrize(("state", "step", "summary", "message"), [
    ("stale", "rescan", "Out of date", "Local coverage is out of date"),
    ("failed", "check_logs", "Check failed", "The local check failed"),
])
def test_unusable_coverage_is_distinct_from_known_blockers(render, state, step, summary, message):
    headline, findings = render(
        "action_needed_incomplete", step, "1",
        attrs={"coverage_state": state, "coverage_summary": summary},
    )
    assert f"**Coverage:** {summary}" in headline
    assert message in findings
    assert "Installed: 0.2.0" in findings


def test_dashboard_navigation_and_scan(dashboard):
    preview, findings = dashboard["views"]
    assert [preview["path"], findings["path"]] == ["preview", "findings"]
    assert findings["subview"] and findings["back_path"] == "/radar-preview/preview"
    button = preview["cards"][1]
    assert button["tap_action"]["perform_action"] == "button.press"
    assert button["tap_action"]["target"]["entity_id"] == button["entity"]
