"""The Home Assistant side: report building, the sensor and the repairs issue.

These exercise the shipped classes. When Home Assistant is not installed,
``tests/conftest.py`` registers minimal stand-ins for the handful of symbols the
integration imports, so this is the real ``BreakageRadarSensor`` -- not a copy of
its logic.
"""

from __future__ import annotations

import json
import re

import pytest
from conftest import FakeCoordinator
from conftest import report_with_confirmed_fixtures as build_report

from custom_components.breakage_radar.const import ATTR_SCHEDULE, MAX_DETAILS
from custom_components.breakage_radar.discovery import discover_installed
from custom_components.breakage_radar.report import validate_index
from custom_components.breakage_radar.sensor import BreakageRadarSensor

# --------------------------------------------------------------------------- #
# discover_installed
# --------------------------------------------------------------------------- #


def test_discover_installed_reads_domain_and_version(tmp_path):
    # Built here rather than committed: hacs/default's validation walks the whole
    # repository for `*manifest.json` and requires exactly one, so a fixture
    # manifest on disk breaks HACS inclusion.
    component = tmp_path / "fixture_tracker"
    component.mkdir()
    (component / "manifest.json").write_text(
        json.dumps({"domain": "fixture_tracker", "version": "0.1.0"}), encoding="utf-8"
    )
    assert discover_installed(str(tmp_path)) == {"fixture_tracker": "0.1.0"}


def test_discover_installed_falls_back_to_the_directory_name(fixtures_dir):
    """A component directory with no manifest still counts as installed."""
    installed = discover_installed(
        str(fixtures_dir / "true_positive" / "custom_components")
    )
    assert installed == {"fixture_tracker": ""}


def test_manifest_json_is_unique_in_the_repository(repo_root):
    """hacs/default rejects a repository containing more than one manifest.json."""
    found = [
        p.relative_to(repo_root).as_posix()
        for p in repo_root.rglob("*manifest.json")
        if ".cache" not in p.parts and "build" not in p.parts
    ]
    assert found == ["custom_components/breakage_radar/manifest.json"], found


def test_pages_root_holds_only_published_artifacts(repo_root):
    """``docs/`` is the GitHub Pages root, not a documentation folder.

    Anything committed there is served publicly, so prose belongs in
    ``guides/``. Keeping the Pages root to exactly the published artifacts also
    means a stray file can never shadow the board or the index.
    """
    published = sorted(p.name for p in (repo_root / "docs").iterdir())
    assert published == [
        ".nojekyll",
        "badges.json",
        "feed.xml",
        "feed.xsl",
        "index.html",
        "index.json",
        "rules-history.json",
    ], published


def test_the_crawl_commits_every_published_artifact(repo_root):
    """Pages serves what is committed, so an artifact the crawl builds but never
    stages is frozen at whatever was committed by hand -- stale, and silently so.
    """
    workflow = (repo_root / ".github" / "workflows" / "crawl.yml").read_text(
        encoding="utf-8"
    )
    add = re.search(r"^\s*git add ((?:.*\\\n)*.*)$", workflow, re.M)
    assert add, "the crawl no longer stages anything"
    staged = set(add.group(1).replace("\\", " ").split())

    published = {f"docs/{p.name}" for p in (repo_root / "docs").iterdir()}
    assert published <= staged, f"never committed: {sorted(published - staged)}"
    # The feed's dates live here; unstaged, every item looks new on every run.
    assert "state/feed.json" in staged


def test_the_crawl_rebases_onto_main_keeping_its_own_side(repo_root):
    """Rebase swaps the names: ours is origin/main, the branch being replayed
    onto, and theirs is the crawl's own commit. `-X ours` on a generated file
    therefore throws away the refresh the run just spent ten minutes on."""
    sources = [
        (repo_root / ".github" / "workflows" / "crawl.yml").read_text(encoding="utf-8"),
        (repo_root / "tools" / "push_crawl.sh").read_text(encoding="utf-8"),
    ]
    onto = [
        line
        for source in sources
        for line in re.findall(r"^.*git rebase.*origin/main.*$", source, re.M)
    ]
    assert onto, "the crawl no longer rebases onto main"
    for line in onto:
        assert "-X theirs" in line, line


def test_every_crawl_commit_goes_through_the_same_push(repo_root):
    """Both steps race the same moving main, and the one that gave up after a
    single rejected push was the one saving work nothing else had kept."""
    workflow = (repo_root / ".github" / "workflows" / "crawl.yml").read_text(
        encoding="utf-8"
    )
    assert "git commit" not in workflow, "a step commits without the shared push"
    assert "bash tools/push_crawl.sh" in workflow
    script = (repo_root / "tools" / "push_crawl.sh").read_text(encoding="utf-8")
    assert "for attempt in 1 2 3" in script, "the shared push stopped retrying"


def test_a_rule_that_landed_mid_crawl_survives_the_rebase(repo_root):
    """Taking the crawl's side is right for the files it generates from the
    catalogue. data/rules.json is generated from manual_rules.json and the
    blog, so a rule merged while the run was going is only in main's copy."""
    script = (repo_root / "tools" / "push_crawl.sh").read_text(encoding="utf-8")
    assert "git checkout origin/main -- data/rules.json" in script
    assert script.index("git checkout origin/main -- data/rules.json") < script.index(
        "git rebase -X theirs origin/main"
    )
    assert "--amend" in script


def test_a_crawl_that_does_not_finish_still_commits_its_progress(repo_root):
    """The scan saves its state every 25 repositories, which buys nothing if
    every step that commits is skipped when the job is cancelled or times out.
    Not when the suite rejected the fresh data, though, and not the index:
    that is rebuilt after the scan and published by a run that got that far."""
    workflow = (repo_root / ".github" / "workflows" / "crawl.yml").read_text(
        encoding="utf-8"
    )
    step = workflow[workflow.index("Save the crawl progress") :]
    assert "always()" in step
    assert "steps.verify.outcome != 'failure'" in step
    assert re.search(r"^\s*id: verify$", workflow, re.M), "no step to check against"
    staged = re.search(r"^\s*git add (.*)$", step, re.M)
    assert staged
    assert set(staged.group(1).split()) == {
        "data/catalog.json",
        "data/findings.json",
        "state/crawl.json",
    }
    # The index carries over from the step that publishes, so the step has to
    # clear it or a commit that died after staging docs/ gets published here.
    reset = re.search(r"^\s*git reset\s*$", step, re.M)
    assert reset and reset.start() < staged.start()


def test_the_author_guide_is_reachable_from_the_readme(repo_root):
    guide = repo_root / "guides" / "for-integration-authors.md"
    assert guide.exists()
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "guides/for-integration-authors.md" in readme
    # The guide links back to a section that has to still exist.
    assert "../README.md#contributing-a-rule" in guide.read_text(encoding="utf-8")
    assert "## Contributing a rule" in readme


def test_discover_installed_on_a_missing_directory_is_empty(tmp_path):
    assert discover_installed(str(tmp_path / "nope")) == {}


def test_discover_installed_survives_a_broken_manifest(tmp_path):
    component = tmp_path / "broken_thing"
    component.mkdir()
    (component / "manifest.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    assert discover_installed(str(tmp_path)) == {"broken_thing": ""}


# --------------------------------------------------------------------------- #
# build_report -- the worked example
# --------------------------------------------------------------------------- #


def test_worked_example_report(sample_index):
    report = build_report(sample_index, {"fixture_tracker": "0.1.0"})
    assert report["affected_count"] == 1
    assert [g["release"] for g in report["schedule"]] == ["2027.5"]
    assert report["schedule"][0]["domains"] == ["fixture_tracker"]
    assert report["details"] == [
        {
            "domain": "fixture_tracker",
            "kind": "integration",
            "rule_id": "legacy-device-tracker-platform",
            "breaks_in": "2027.5",
            "file": "custom_components/fixture_tracker/device_tracker.py",
            "line": 12,
            "confidence": "high",
            "source": "local",
            "when": "upcoming",
            "days_until": None,
            "due": "May 2027",
            "repository": "example/fixture-tracker",
            "scanned_version": "0.1.0",
            "installed_version": "0.1.0",
            "message": sample_index["rules"][0]["message"],
            "learn_more": sample_index["rules"][0]["source"],
        }
    ]
    assert report["index_generated_utc"] == "2026-08-08T09:00:00Z"


def test_index_clean_is_not_installed_clean(sample_index):
    report = build_report(
        sample_index,
        {
            "fixture_tracker": "0.1.0",
            "lookalike_tracker": "2.0.0",
            "something_local": "9.9.9",
            "breakage_radar": "1.0.0",
        },
    )
    assert report["affected_count"] == 1
    assert report["clean_domains"] == []
    assert "installed source was not verified" in report["not_in_index_reasons"]["lookalike_tracker"]
    # Breakage Radar holds itself to the same standard as everything else, so
    # it is counted and reported on like any other installed integration.
    assert report["not_in_index"] == ["breakage_radar", "lookalike_tracker", "something_local"]
    assert report["installed_count"] == 4


def test_empty_installation_gives_an_empty_report(sample_index):
    report = build_report(sample_index, {})
    assert report["affected_count"] == 0
    assert report["schedule"] == []
    assert report["earliest_release"] is None


def test_details_are_capped(sample_index):
    integration = sample_index["integrations"][0]
    finding = integration["findings"][0]
    integration["findings"] = [
        {**finding, "line": n} for n in range(1, MAX_DETAILS + 25)
    ]
    report = build_report(sample_index, {"fixture_tracker": "0.1.0"})
    assert len(report["details"]) == MAX_DETAILS
    assert report["details_truncated"] is True
    assert report["total_findings"] == MAX_DETAILS + 24


def test_garbage_index_produces_an_empty_report_not_an_exception():
    assert build_report({}, {"a": "1"})["affected_count"] == 0
    assert build_report({"integrations": "nope"}, {"a": "1"})["affected_count"] == 0


# --------------------------------------------------------------------------- #
# validate_index
# --------------------------------------------------------------------------- #


def test_validate_index_accepts_the_real_shape(sample_index):
    assert validate_index(sample_index) is None


@pytest.mark.parametrize(
    "payload,fragment",
    [
        ("not a dict", "expected an object"),
        ({"schema": 99, "rules": [], "integrations": []}, "not supported"),
        ({"schema": 1, "rules": []}, "integrations"),
        ({"schema": 1, "integrations": []}, "rules"),
    ],
)
def test_validate_index_rejects_bad_payloads(payload, fragment):
    problem = validate_index(payload)
    assert problem and fragment in problem


# --------------------------------------------------------------------------- #
# sensor
# --------------------------------------------------------------------------- #


def test_sensor_state_and_attributes(sample_index):
    report = build_report(sample_index, {"fixture_tracker": "0.1.0"})
    sensor = BreakageRadarSensor(FakeCoordinator(report))

    assert sensor.native_value == 1
    schedule = sensor.extra_state_attributes[ATTR_SCHEDULE]
    assert [g["release"] for g in schedule] == ["2027.5"]
    assert schedule[0]["domains"] == ["fixture_tracker"]
    assert sensor.entity_id == "sensor.breakage_radar_affected"
    assert sensor.extra_state_attributes["findings"][0]["line"] == 12
    assert sensor.extra_state_attributes["index_generated_utc"] == "2026-08-08T09:00:00Z"
    assert "last_error" not in sensor.extra_state_attributes


def test_the_sensor_carries_the_release_a_finding_starts_warning_in(sample_index):
    """The removal is a year out and the warning is next month, so the warning
    is the date an automation has any reason to fire on. It survives the trim
    the 16 KB attribute limit forces; every other finding carries an empty
    string, which is a handful of bytes and keeps the list templatable."""
    sample_index["rules"][0]["reports_in"] = "2026.10"
    report = build_report(sample_index, {"fixture_tracker": "0.1.0"})
    sensor = BreakageRadarSensor(FakeCoordinator(report))

    (finding,) = sensor.extra_state_attributes["findings"]
    assert finding["breaks_in"] == "2027.5"
    assert finding["reports_in"] == "2026.10"


def test_a_finding_with_one_date_reports_an_empty_warning_release(sample_index):
    report = build_report(sample_index, {"fixture_tracker": "0.1.0"})
    sensor = BreakageRadarSensor(FakeCoordinator(report))
    assert sensor.extra_state_attributes["findings"][0]["reports_in"] == ""


def test_sensor_is_unavailable_and_keeps_the_last_report_on_failure(sample_index):
    report = build_report(sample_index, {"fixture_tracker": "0.1.0"})
    coordinator = FakeCoordinator(report, success=False, error="HTTP 503")
    sensor = BreakageRadarSensor(coordinator)

    assert sensor.available is False
    # The last good numbers are still there for anyone who looks.
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["last_error"] == "HTTP 503"


def test_sensor_with_no_data_yet_has_no_state():
    sensor = BreakageRadarSensor(FakeCoordinator(None))
    assert sensor.native_value is None
    assert sensor.extra_state_attributes[ATTR_SCHEDULE] == []


# --------------------------------------------------------------------------- #
# repairs
# --------------------------------------------------------------------------- #


def test_repairs_issue_is_raised_and_cleared(sample_index):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.const import DOMAIN, ISSUE_ID
    from custom_components.breakage_radar.repairs import async_sync_issue

    if not hasattr(ir, "created"):
        pytest.skip("real Home Assistant installed; covered by HA's own test harness")

    ir.created.clear()
    affected = build_report(sample_index, {"fixture_tracker": "0.1.0"})
    async_sync_issue(None, affected)
    assert (DOMAIN, ISSUE_ID) in ir.created
    placeholders = ir.created[(DOMAIN, ISSUE_ID)]["translation_placeholders"]
    assert placeholders["count"] == "1"
    assert placeholders["earliest"] == "2027.5"
    assert ir.created[(DOMAIN, ISSUE_ID)]["is_fixable"] is True

    async_sync_issue(None, build_report(sample_index, {}))
    assert (DOMAIN, ISSUE_ID) not in ir.created


def test_broken_now_gets_its_own_error_issue_and_clears_on_recovery(sample_index):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.const import DOMAIN, ISSUE_ID
    from custom_components.breakage_radar.repairs import async_sync_issue

    if not hasattr(ir, "created"):
        pytest.skip("real Home Assistant installed; covered by HA's own test harness")

    ir.created.clear()
    # Running the release that removed the API: the finding is broken_now.
    report = build_report(
        sample_index, {"fixture_tracker": "0.1.0"}, current_version="2027.5"
    )
    assert report["broken_now"] == {"fixture_tracker": "2027.5"}
    async_sync_issue(None, report)

    broken_key = (DOMAIN, "broken_now_fixture_tracker")
    assert broken_key in ir.created
    assert ir.created[broken_key]["severity"] == ir.IssueSeverity.ERROR
    placeholders = ir.created[broken_key]["translation_placeholders"]
    assert placeholders["domain"] == "fixture_tracker"
    assert placeholders["release"] == "2027.5"
    assert "example/fixture-tracker" in placeholders["where"]
    # Promoted to its own card, so it is no longer in the summary -- and with
    # nothing left to summarise the aggregate issue goes away entirely.
    assert report["summarised_domains"] == []
    assert (DOMAIN, ISSUE_ID) not in ir.created

    # The integration ships a fix (its findings disappear): both issues clear.
    fixed = json.loads(json.dumps(sample_index))
    fixed["integrations"] = []
    fixed["clean_domains"] = ["fixture_tracker"]
    async_sync_issue(
        None, build_report(fixed, {"fixture_tracker": "0.2.0"}, current_version="2027.5")
    )
    assert broken_key not in ir.created
    assert (DOMAIN, ISSUE_ID) not in ir.created


def test_broken_now_issue_for_an_uninstalled_component_is_swept(sample_index):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.repairs import async_sync_issue

    if not hasattr(ir, "created"):
        pytest.skip("real Home Assistant installed; covered by HA's own test harness")

    ir.created.clear()
    report = build_report(
        sample_index, {"fixture_tracker": "0.1.0"}, current_version="2027.5"
    )
    async_sync_issue(None, report)
    assert (
        "breakage_radar",
        "broken_now_fixture_tracker",
    ) in ir.created

    # The user uninstalls it: the domain vanishes from the report entirely,
    # so only the registry sweep can find the stale issue.
    async_sync_issue(None, build_report(sample_index, {}, current_version="2027.5"))
    assert (
        "breakage_radar",
        "broken_now_fixture_tracker",
    ) not in ir.created


def test_an_ignored_repair_survives_unload_and_setup_again(sample_index):
    """Shutdown unloads the entry and start-up sets it up again, recreating
    the issues against the registry entry that carries the user's Ignore.
    Deleting the issues in between (issue #61) threw that dismissal away, so
    the ignored summary repair came back after every restart.
    """
    import asyncio
    from types import SimpleNamespace

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar import async_unload_entry
    from custom_components.breakage_radar.const import DOMAIN, ISSUE_ID
    from custom_components.breakage_radar.repairs import async_sync_issue

    if not hasattr(ir, "created"):
        pytest.skip("real Home Assistant installed; covered by HA's own test harness")

    async def unload_platforms(entry, platforms):
        return True

    ir.created.clear()
    hass = HomeAssistant()
    hass.config_entries = SimpleNamespace(async_unload_platforms=unload_platforms)
    entry = ConfigEntry()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = object()

    async_sync_issue(hass, build_report(sample_index, {"fixture_tracker": "0.1.0"}))
    assert (DOMAIN, ISSUE_ID) in ir.created

    assert asyncio.run(async_unload_entry(hass, entry)) is True
    # The registry entry must still be there: start-up recreates the issue
    # against it, and that is what keeps the Ignore attached.
    assert (DOMAIN, ISSUE_ID) in ir.created
    assert DOMAIN not in hass.data


def test_removing_the_entry_removes_repairs_and_baseline(sample_index, monkeypatch):
    """Unloading no longer cleans up, so the config entry's removal is where
    the sweep happens -- summary and alert issues alike."""
    import asyncio
    from unittest.mock import AsyncMock

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar import async_remove_entry
    from custom_components.breakage_radar.const import DOMAIN
    from custom_components.breakage_radar.repairs import async_sync_issue

    if not hasattr(ir, "created"):
        pytest.skip("real Home Assistant installed; covered by HA's own test harness")

    ir.created.clear()
    hass = HomeAssistant()
    entry = ConfigEntry()
    storage = AsyncMock()
    monkeypatch.setattr("custom_components.breakage_radar.baseline_store", lambda *_: storage)
    report = build_report(
        sample_index, {"fixture_tracker": "0.1.0"}, current_version="2027.5"
    )
    async_sync_issue(hass, report)
    assert (DOMAIN, "broken_now_fixture_tracker") in ir.created

    asyncio.run(async_remove_entry(hass, entry))
    assert not [key for key in ir.created if key[0] == DOMAIN]
    storage.async_remove.assert_awaited_once()


# --------------------------------------------------------------------------- #
# manifest / packaging
# --------------------------------------------------------------------------- #


def test_manifest_is_hacs_and_hassfest_shaped(repo_root):
    manifest = json.loads(
        (repo_root / "custom_components" / "breakage_radar" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    for key in (
        "domain",
        "name",
        "codeowners",
        "config_flow",
        "documentation",
        "iot_class",
        "issue_tracker",
        "requirements",
        "version",
    ):
        assert key in manifest, f"manifest.json is missing {key!r}"
    assert manifest["domain"] == "breakage_radar"
    assert manifest["requirements"] == [], "the integration must have no runtime deps"
    pyproject = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
    assert manifest["version"] == declared, "manifest and pyproject versions must agree"


def test_translations_match_strings(repo_root):
    base = repo_root / "custom_components" / "breakage_radar"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    english = json.loads(
        (base / "translations" / "en.json").read_text(encoding="utf-8")
    )
    assert strings == english
    assert "integrations_affected" in strings["issues"]


def test_readme_screenshots_exist(repo_root):
    """A README image that 404s on GitHub and inside HACS looks broken."""
    import re

    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    referenced = set(
        re.findall(r"hass-breakage-radar/main/images/([\w.-]+\.png)", readme)
    )
    assert referenced, "the README should show what the integration looks like"
    on_disk = {p.name for p in (repo_root / "images").glob("*.png")}
    assert referenced <= on_disk, f"missing: {sorted(referenced - on_disk)}"


def test_the_repository_ships_exactly_one_manifest(repo_root):
    """hacs/default walks the whole checkout and requires exactly one.

    A fixture manifest committed anywhere fails their Hassfest job 37 ms in,
    with nothing in the log but exit 1, and it is invisible from our own CI.
    """
    found = sorted(
        path.relative_to(repo_root).as_posix()
        for path in repo_root.rglob("*manifest.json")
        if not any(
            part in (".cache", "build", "node_modules", ".git", ".venv")
            for part in path.relative_to(repo_root).parts
        )
        and "egg-info" not in path.relative_to(repo_root).as_posix()
    )
    assert found == ["custom_components/breakage_radar/manifest.json"]
