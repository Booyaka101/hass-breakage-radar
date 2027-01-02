"""Index assembly, schema-1 validation and the static board."""

from __future__ import annotations

import copy
import json

import pytest

from tools.build_index import build_payload, main, render_html, validate_index

RULES_DOC = {
    "schema": 1,
    "core_version": "2026.9",
    "core_tarball_sha256": "deadbeef",
    "rules": [
        {
            "id": "legacy-device-tracker-platform",
            "kind": "moduledef",
            "symbol": "setup_scanner",
            "message": "Legacy device tracker platform API.",
            "breaks_in": "2027.5",
            "source": "https://developers.home-assistant.io/blog/2026/04/20/legacy-device-tracker-deprecation/",
            "origin": "manual",
            "confidence": "high",
            "matchable": True,
        },
        {
            "id": "already-gone",
            "kind": "call",
            "symbol": "old_thing",
            "message": "Removed long ago.",
            "breaks_in": "2024.1",
            "source": "homeassistant/x.py:1",
            "origin": "core-ast",
            "confidence": "medium",
            "matchable": True,
        },
    ],
}

FINDINGS_DOC = {
    "schema": 1,
    "repos": {
        "example/affected": {
            "domain": "fixture_tracker",
            "version": "0.1.0",
            "ref": "refs/tags/0.1.0",
            "status": "scanned",
            "scanned_utc": "2026-08-08T08:00:00Z",
            "findings": [
                {
                    "rule_id": "legacy-device-tracker-platform",
                    "breaks_in": "2027.5",
                    "file": "custom_components/fixture_tracker/device_tracker.py",
                    "line": 12,
                    "confidence": "high",
                }
            ],
        },
        "example/clean": {
            "domain": "lookalike_tracker",
            "version": "2.0.0",
            "status": "scanned",
            "findings": [],
        },
        "example/gone": {
            "domain": "gone_away",
            "status": "unreachable",
            "findings": [],
        },
    },
}

CATALOG_DOC = {
    "schema": 1,
    "source": "https://data-v2.hacs.xyz/integration/data.json",
    "integrations": [
        {"full_name": "example/affected", "domain": "fixture_tracker", "stargazers_count": 3},
        {"full_name": "example/clean", "domain": "lookalike_tracker", "stargazers_count": 1},
        {"full_name": "example/gone", "domain": "gone_away", "stargazers_count": 0},
    ],
}


@pytest.fixture
def payload():
    return build_payload(RULES_DOC, FINDINGS_DOC, CATALOG_DOC)


def test_payload_validates_against_schema_1(payload):
    assert payload["schema"] == 1
    assert validate_index(payload) == []


@pytest.mark.parametrize("field", [[], {"example": "tag"}, {"example": ["repo", "tag", 1]}])
def test_invalid_optional_release_scan_metadata_is_rejected(payload, field):
    assert validate_index({**payload, "release_scans": field})


def test_expired_rules_are_not_published(payload):
    assert [rule["id"] for rule in payload["rules"]] == [
        "legacy-device-tracker-platform"
    ]


def test_a_removal_landing_in_the_dev_release_is_still_published():
    """core_version comes from dev, which carries the release being built. A
    removal scheduled for it has reached nobody yet, so dropping it would both
    lose the most urgent warning the tool has and strand the findings naming
    it -- which is a schema violation, not a quiet omission."""
    rules_doc = copy.deepcopy(RULES_DOC)
    rules_doc["core_version"] = "2027.5"
    payload = build_payload(rules_doc, FINDINGS_DOC, CATALOG_DOC)
    assert [rule["id"] for rule in payload["rules"]] == [
        "legacy-device-tracker-platform"
    ]
    assert validate_index(payload) == []


def _rc_rules_doc():
    """The #46 window: 2026.8 is the newest release on PyPI, 2026.9 is in RC,
    and dev already carries 2026.10."""
    rules_doc = copy.deepcopy(RULES_DOC)
    rules_doc["core_version"] = "2026.10"
    rules_doc["latest_release"] = "2026.8"
    rules_doc["pending_floor"] = "2026.9"
    rules_doc["pending_floor_source"] = "pypi"
    rules_doc["rules"][1] = {
        **rules_doc["rules"][1],
        "id": "removed-in-the-rc-release",
        "breaks_in": "2026.9",
    }
    return rules_doc


def test_rules_for_the_release_in_rc_stay_published():
    """Compared against dev, a 2026.9 rule reads as shipped a week before
    2026.9 exists. Against the released floor it stays on the board."""
    payload = build_payload(_rc_rules_doc(), FINDINGS_DOC, CATALOG_DOC)
    assert sorted(rule["id"] for rule in payload["rules"]) == [
        "legacy-device-tracker-platform",
        "removed-in-the-rc-release",
    ]
    assert payload["latest_release"] == "2026.8"
    assert validate_index(payload) == []


def test_the_rc_rules_drop_out_once_the_release_ships():
    rules_doc = _rc_rules_doc()
    rules_doc["latest_release"] = "2026.9"
    rules_doc["pending_floor"] = "2026.10"
    payload = build_payload(rules_doc, FINDINGS_DOC, CATALOG_DOC)
    assert [rule["id"] for rule in payload["rules"]] == [
        "legacy-device-tracker-platform"
    ]


def test_a_normal_period_publishes_exactly_what_it_used_to():
    """dev one ahead of stable is the ordinary case: the PyPI floor equals
    dev, so the payload is identical to the pre-floor comparison."""
    when = "2026-08-28T00:00:00Z"
    baseline = build_payload(RULES_DOC, FINDINGS_DOC, CATALOG_DOC, now=when)
    rules_doc = copy.deepcopy(RULES_DOC)
    rules_doc["latest_release"] = "2026.8"
    rules_doc["pending_floor"] = "2026.9"
    rules_doc["pending_floor_source"] = "pypi"
    payload = build_payload(rules_doc, FINDINGS_DOC, CATALOG_DOC, now=when)

    provenance = {"latest_release", "rc_release", "pending_floor", "pending_floor_source"}
    assert {k: v for k, v in payload.items() if k not in provenance} == {
        k: v for k, v in baseline.items() if k not in provenance
    }
    assert payload["pending_floor"] == "2026.9"


def test_coverage_counts(payload):
    assert payload["coverage"] == {
        "catalog_total": 3,
        "hacs_catalog_total": 3,
        "custom_repos": 0,
        "repos_scanned": 3,
        "repos_delisted": 0,
        "repos_affected": 1,
        "repos_clean": 1,
        "repos_unreachable": 1,
        "findings_total": 1,
        "rules_published": 1,
        "rules_matchable": 1,
        "markers_discarded": 0,
        "discarded_symbols": [],
        "skipped_minified_files": 0,
        "skipped_vendor_files": 0,
        "by_category": {
            "integration": {
                "catalog": 3,
                "scanned": 3,
                "affected": 1,
                "clean": 1,
                "unreachable": 1,
            },
            "plugin": {
                "catalog": 0,
                "scanned": 0,
                "affected": 0,
                "clean": 0,
                "unreachable": 0,
            },
        },
    }


def test_clean_and_unreachable_domains_are_listed(payload):
    assert payload["clean_domains"] == ["lookalike_tracker"]
    assert payload["unreachable_domains"] == ["gone_away"]


def test_releases_index(payload):
    assert payload["releases"] == {"2027.5": ["fixture_tracker"]}


def test_rule_hit_rates_are_recorded(payload):
    rule = payload["rules"][0]
    assert rule["hits"] == 1
    assert rule["repos_hit"] == 1


def test_validator_catches_a_dangling_rule_reference(payload):
    payload["integrations"][0]["findings"][0]["rule_id"] = "nope"
    problems = validate_index(payload)
    assert any("unknown rule" in p for p in problems)


def test_validator_catches_a_missing_finding_key(payload):
    del payload["integrations"][0]["findings"][0]["line"]
    assert any("'line'" in p for p in validate_index(payload))


def test_html_board_has_a_non_empty_table(payload):
    html = render_html(payload)
    assert "<table>" in html
    assert "example/affected" in html
    assert "Home Assistant 2027.5" in html
    assert "<tbody><tr" in html
    assert html.count("<tr") >= 2  # header + at least one data row


def test_html_board_states_the_undetectable_removals(payload):
    payload["coverage"]["rules_published"] = 97
    payload["coverage"]["rules_matchable"] = 41
    board = render_html(payload)
    assert "<b>56</b><span>removals with no detector</span>" in board
    assert "41 of the 97 announced removals" in board
    assert "has not been checked against them" in board


def test_html_board_says_so_when_every_removal_has_a_matcher(payload):
    board = render_html(payload)  # fixture ships 1 published, 1 matchable
    assert "All 1 announced removals tracked here have a matcher" in board


def test_a_core_rule_links_the_blob_rather_than_its_own_path(payload):
    rule = payload["rules"][0]
    rule["source"] = "homeassistant/helpers/service.py:418"
    rule["source_url"] = "https://github.com/home-assistant/core/blob/dev/homeassistant/helpers/service.py#L418"
    board = render_html(payload)
    assert 'href="https://github.com/home-assistant/core/blob/dev/homeassistant/helpers/service.py#L418"' in board
    assert 'href="homeassistant/' not in board


def test_a_rule_whose_source_is_a_path_is_not_a_link(payload):
    rule = payload["rules"][0]
    rule["source"] = "homeassistant/helpers/service.py:418"
    rule.pop("source_url", None)
    board = render_html(payload)
    assert "<code>homeassistant/helpers/service.py:418</code>" in board
    assert 'href="homeassistant/' not in board


def _no_detector_rule():
    """An announced removal with nothing to match it on, which is what puts a
    rule in the deadline bucket rather than in a repository table."""
    return {
        "id": "blog-configurator-removal-2027.6",
        "kind": "prose",
        "symbol": "configurator",
        "message": "The configurator integration is removed.",
        "breaks_in": "2027.6",
        "source": "https://developers.home-assistant.io/blog/post/",
        "origin": "blog",
        "confidence": "medium",
        "matchable": False,
    }


def test_the_board_lists_the_removals_no_matcher_covers(payload):
    payload["rules"].append(_no_detector_rule())
    board = render_html(payload)
    assert "Announced removals with no detector (1)" in board
    assert "blog-configurator-removal-2027.6" in board
    assert "The configurator integration is removed." in board
    assert "Home Assistant 2027.6 - 2 June 2027" in board
    # Nothing to filter by repository, so the repository filter has to skip it.
    assert '<section class="release deadline">' in board
    assert "section.release:not(.deadline)" in board


def test_the_no_detector_bucket_answers_the_dropdowns_too(payload):
    """Skipping the repository filter is not skipping the other two. A bucket
    that sat still under them would read as the only thing left matching."""
    board = render_html(payload)
    assert "const deadlines = !cat.value && !conf.value;" in board
    assert "const visible = deadlines &&" in board


def test_a_filtered_no_detector_release_recounts_its_heading(payload):
    """The heading carries the count, and a release section one loop up keeps
    its own in step. One that says 12 above a single item is the stale one."""
    board = render_html(payload)
    assert "shown + ' removal' + (shown === 1 ? '' : 's')" in board


def test_the_no_detector_list_is_searched_on_its_own_field(payload):
    """The word "source" is on every one of these rows, and the tables above
    them search a field rather than their own markup for exactly that reason."""
    payload["rules"].append(_no_detector_rule())
    board = render_html(payload)
    assert (
        '<li data-search="blog-configurator-removal-2027.6 configurator '
        'the configurator integration is removed.">' in board
    )
    assert "item.dataset.search.includes(needle)" in board


def test_the_board_leaves_out_an_empty_no_detector_list(payload):
    assert "no-detector" not in render_html(payload)


def test_html_board_handles_an_empty_crawl():
    empty = build_payload(RULES_DOC, {"schema": 1, "repos": {}}, CATALOG_DOC)
    html = render_html(empty)
    assert "No affected integrations" in html


def test_cli_writes_all_three_artifacts(tmp_path):
    rules = tmp_path / "rules.json"
    findings = tmp_path / "findings.json"
    catalog = tmp_path / "catalog.json"
    rules.write_text(json.dumps(RULES_DOC), encoding="utf-8")
    findings.write_text(json.dumps(FINDINGS_DOC), encoding="utf-8")
    catalog.write_text(json.dumps(CATALOG_DOC), encoding="utf-8")
    out = tmp_path / "docs"

    assert (
        main(
            [
                "--rules", str(rules),
                "--findings", str(findings),
                "--catalog", str(catalog),
                "--output-dir", str(out),
            ]
        )
        == 0
    )
    assert (out / "index.json").exists()
    assert (out / "index.html").exists()
    assert (out / ".nojekyll").exists()
    assert json.loads((out / "index.json").read_text(encoding="utf-8"))["schema"] == 1


def test_cli_reports_missing_inputs(tmp_path):
    assert (
        main(
            [
                "--rules", str(tmp_path / "a.json"),
                "--findings", str(tmp_path / "b.json"),
                "--catalog", str(tmp_path / "c.json"),
                "--output-dir", str(tmp_path / "docs"),
            ]
        )
        == 2
    )


def test_published_index_is_valid_and_real(repo_root):
    """Acceptance check 4, asserted against the committed published index."""
    path = repo_root / "docs" / "index.json"
    if not path.exists():
        pytest.skip("docs/index.json not built yet")
    published = json.loads(path.read_text(encoding="utf-8"))
    assert validate_index(published) == []
    assert published["coverage"]["repos_scanned"] > 0
    assert published["catalog_source"].startswith("https://")
    # No placeholder data may ship: every listed repo must be a real slug.
    for integration in published["integrations"]:
        assert "/" in integration["full_name"]
        assert not integration["full_name"].startswith("example/")


def test_coverage_never_claims_more_scanned_than_the_catalogue_holds():
    """A repository that is renamed or delisted keeps its findings record, so
    counting the findings file made repos_scanned exceed catalog_total.

    Seen live: drake69/NeverDry became never-dry/NeverDry, and the crawl
    reported 3089 scanned against a 3088 repository catalogue.
    """
    from tools.build_index import build_payload

    rules_doc = {"core_version": "2026.9", "rules": []}
    catalog_doc = {"integrations": [{"full_name": "owner/still-listed", "domain": "a"}]}
    findings_doc = {
        "repos": {
            "owner/still-listed": {"status": "scanned", "domain": "a", "findings": []},
            "owner/renamed-away": {"status": "scanned", "domain": "b", "findings": []},
        }
    }

    coverage = build_payload(rules_doc, findings_doc, catalog_doc)["coverage"]
    assert coverage["repos_scanned"] == 1
    assert coverage["repos_delisted"] == 1
    assert coverage["repos_scanned"] <= coverage["catalog_total"]


def test_confidence_comes_from_the_rule_not_the_crawl_record():
    """A re-rating has to reach the board without a full rescan.

    ``rules_hash`` deliberately ignores confidence, so raising or lowering a
    rule's rating never invalidates a cached scan and the stored findings keep
    whatever they were rated when that repository was last visited.
    """
    rules = copy.deepcopy(RULES_DOC)
    findings = copy.deepcopy(FINDINGS_DOC)
    findings["repos"]["example/affected"]["findings"][0]["confidence"] = "medium"

    payload = build_payload(rules, findings, CATALOG_DOC)
    assert payload["integrations"][0]["findings"][0]["confidence"] == "high"


def test_a_finding_whose_rule_vanished_keeps_its_own_confidence():
    rules = copy.deepcopy(RULES_DOC)
    rules["rules"] = [r for r in rules["rules"] if r["id"] != "legacy-device-tracker-platform"]
    payload = build_payload(rules, copy.deepcopy(FINDINGS_DOC), CATALOG_DOC)

    assert payload["integrations"][0]["findings"][0]["confidence"] == "high"


# --------------------------------------------------------------------------- #
# release dates on the index and the three-way split on the board (#3)
# --------------------------------------------------------------------------- #

NOW = "2026-08-22T03:39:23Z"


def _docs(repos):
    """One affected repo per ``(name, releases)`` pair, one rule per release."""
    releases = sorted({r for _, rs in repos for r in rs})
    rules = {
        "schema": 1,
        "core_version": "2026.9",
        "rules": [
            {
                "id": f"rule-{release}",
                "kind": "call",
                "symbol": f"symbol_{i}",
                "message": "m",
                "breaks_in": release,
                "source": "https://example.test/rule",
                "origin": "manual",
                "confidence": "high",
                "matchable": True,
            }
            for i, release in enumerate(releases)
        ],
    }
    findings = {
        "schema": 1,
        "repos": {
            name: {
                "domain": name.split("/")[1],
                "version": "1.0.0",
                "status": "scanned",
                "findings": [
                    {
                        "rule_id": f"rule-{release}",
                        "breaks_in": release,
                        "file": "x.py",
                        "line": 1,
                        "confidence": "high",
                    }
                    for release in releases_hit
                ],
            }
            for name, releases_hit in repos
        },
    }
    catalog = {
        "schema": 1,
        "source": "https://example.test/catalog",
        "integrations": [
            {"full_name": name, "domain": name.split("/")[1], "stargazers_count": 1}
            for name, _ in repos
        ],
    }
    return rules, findings, catalog


def _payload(repos, now=NOW):
    return build_payload(*_docs(repos), now=now)


THREE_WAY = [
    ("example/past", ["2026.8"]),
    ("example/near", ["2026.10"]),
    ("example/far", ["2027.8"]),
]


def test_release_dates_are_reproducible_from_generated_utc():
    payload = _payload(THREE_WAY)
    assert payload["generated_utc"] == NOW

    by_name = {i["full_name"]: i for i in payload["integrations"]}
    assert by_name["example/past"]["release_date"] == "2026-08-05"
    assert by_name["example/past"]["days_until"] == -17
    assert by_name["example/near"]["release_date"] == "2026-10-07"
    assert by_name["example/near"]["days_until"] == 46
    assert by_name["example/far"]["release_date"] == "2027-08-04"
    assert by_name["example/far"]["days_until"] == 347

    assert payload["release_dates"] == {
        "2026.8": {"release_date": "2026-08-05", "days_until": -17},
        "2026.10": {"release_date": "2026-10-07", "days_until": 46},
        "2027.8": {"release_date": "2027-08-04", "days_until": 347},
    }


def test_board_splits_into_three_ordered_buckets():
    board = render_html(_payload(THREE_WAY))
    broken = board.index('id="already-broken"')
    soon = board.index('id="within-90-days"')
    later = board.index('id="later"')
    assert broken < soon < later
    # Collapsed by default: no open attribute on the details.
    assert '<details class="bucket" id="later"><summary>Later ' in board
    assert "Later (1 repository)" in board


def test_release_headings_carry_version_date_and_remaining_time():
    board = render_html(_payload(THREE_WAY))
    assert "Home Assistant 2026.10 - 7 October 2026 - in 46 days" in board
    assert "Home Assistant 2026.8 - 5 August 2026 - 17 days ago" in board
    assert "Home Assistant 2027.8 - 4 August 2027 - in 347 days" in board


def test_the_hero_and_later_counts_use_the_earliest_deadline_per_repo():
    """A repo breaking in 2026.10 and again in 2027.8 is one repo breaking
    within 90 days -- summing the per-release table rows would count it twice."""
    board = render_html(
        _payload(
            [
                ("example/both", ["2026.10", "2027.8"]),
                ("example/late", ["2027.8"]),
            ]
        )
    )
    assert "<b>1</b> integration breaks within the next 90 days" in board
    assert "Later (1 repository)" in board
    # The 2027.8 table itself still lists both repos.
    assert '<span class="pill">2 repositories</span>' in board


def test_an_empty_bucket_renders_no_heading():
    board = render_html(_payload([("example/far", ["2027.8"])]))
    assert 'id="already-broken"' not in board
    assert 'id="within-90-days"' not in board
    assert 'id="later"' in board


def test_a_release_exactly_90_days_out_counts_as_within_the_window():
    board = render_html(
        _payload([("example/edge", ["2026.12"])], now="2026-09-03T00:00:00Z")
    )
    assert 'id="within-90-days"' in board
    assert 'id="later"' not in board
    assert "Home Assistant 2026.12 - 2 December 2026 - in 90 days" in board
    assert "<b>1</b> integration breaks within the next 90 days" in board


def test_already_broken_sorts_newest_broken_first():
    board = render_html(
        _payload([("example/old", ["2026.5"]), ("example/new", ["2026.8"])])
    )
    assert board.index("Home Assistant 2026.8") < board.index("Home Assistant 2026.5")


def test_an_unparseable_release_is_listed_with_a_note_not_dropped():
    """Same rule as everywhere else: nothing silently disappears."""
    payload = _payload([("example/odd", ["unknown"]), ("example/near", ["2026.10"])])
    by_name = {i["full_name"]: i for i in payload["integrations"]}
    assert by_name["example/odd"]["release_date"] is None
    assert by_name["example/odd"]["days_until"] is None

    board = render_html(payload)
    assert 'id="unscheduled"' in board
    assert "did not map to a calendar date" in board
    assert "Home Assistant unknown - release date unknown" in board
    # And it never leaks into the dated counts.
    assert "<b>1</b> integration breaks within the next 90 days" in board


def test_discarded_markers_reach_the_board_minus_what_a_rule_covers():
    """A symbol the gate dropped but a hand-written rule matches is not a gap."""
    rules_doc = copy.deepcopy(RULES_DOC)
    rules_doc["rules"][0]["match"] = {
        "type": "moduledef",
        "names": ["setup_scanner"],
    }
    rules_doc["discarded_markers"] = [
        {
            "symbol": "setup_scanner",
            "reason": "too_short",
            "breaks_in": "2027.5",
            "source": "homeassistant/components/device_tracker/legacy.py:292",
        },
        {
            "symbol": "is_closed",
            "reason": "too_short",
            "breaks_in": "2027.10",
            "source": "homeassistant/components/cover/__init__.py:95",
        },
        {
            "symbol": "gone_already",
            "reason": "too_short",
            "breaks_in": "2024.1",
            "source": "homeassistant/x.py:1",
        },
    ]
    payload = build_payload(rules_doc, FINDINGS_DOC, CATALOG_DOC)
    assert payload["coverage"]["markers_discarded"] == 1
    assert payload["coverage"]["discarded_symbols"] == ["is_closed"]
    assert "is_closed" in render_html(payload)


def test_a_lovelace_card_counts_as_clean_and_as_unreachable():
    """Cards have no domain, and the clean and unreachable tallies used to be
    the length of two lists keyed by domain, so every card fell out of both."""
    findings = copy.deepcopy(FINDINGS_DOC)
    findings["repos"]["example/clean-card"] = {
        "category": "plugin",
        "version": "1.0.0",
        "status": "scanned",
        "findings": [],
    }
    findings["repos"]["example/gone-card"] = {
        "category": "plugin",
        "status": "unreachable",
        "findings": [],
    }
    catalog = copy.deepcopy(CATALOG_DOC)
    catalog["integrations"] += [
        {"full_name": "example/clean-card", "category": "plugin"},
        {"full_name": "example/gone-card", "category": "plugin"},
    ]
    coverage = build_payload(RULES_DOC, findings, catalog)["coverage"]

    assert coverage["by_category"]["plugin"]["clean"] == 1
    assert coverage["by_category"]["plugin"]["unreachable"] == 1
    assert coverage["repos_clean"] == 2
    assert coverage["repos_unreachable"] == 2


def test_card_name_collision_is_exported_even_if_one_repository_is_unreachable():
    findings = {"repos": {
        "one/example": {"category": "plugin", "status": "scanned", "findings": []},
        "two/Example": {"category": "plugin", "status": "unreachable", "findings": []},
    }}
    payload = build_payload(RULES_DOC, findings, CATALOG_DOC)
    assert payload["clean_cards"] == ["example"]
    assert payload["ambiguous_card_names"] == ["example"]


def test_card_index_distinguishes_zero_files_from_positive_or_legacy_counts():
    findings = {"repos": {
        f"example/{name}": {"category": "plugin", "status": "scanned", "findings": [], **stats}
        for name, stats in (
            ("bundled", {"files_scanned": 0, "skipped_minified": 1}),
            ("sources", {"files_scanned": 2}),
            ("legacy", {}),
        )
    }}
    payload = build_payload(RULES_DOC, findings, CATALOG_DOC)
    assert payload["clean_cards"] == ["legacy", "sources"]
    assert payload["unverified_minified_cards"] == ["bundled"]
    assert payload["zero_file_card_scans"] == ["bundled"]


def test_source_verified_plugin_and_ambiguous_clean_cards():
    """Issue #111: source_verified plugins promote to clean_cards and ambiguous clean repos are indexed."""
    findings = {"repos": {
        "thomasloven/lovelace-auto-entities": {
            "category": "plugin",
            "status": "scanned",
            "files_scanned": 18,
            "skipped_minified": 1,
            "source_verified": True,
            "findings": [],
        },
        "owner/config-only": {
            "category": "plugin",
            "status": "scanned",
            "files_scanned": 1,
            "skipped_minified": 1,
            "findings": [],
        },
        "mlamberts78/weather-chart-card": {
            "category": "plugin",
            "status": "scanned",
            "files_scanned": 5,
            "skipped_minified": 1,
            "source_verified": True,
            "findings": [],
        },
        "tomtom13/weather-chart-card": {
            "category": "plugin",
            "status": "scanned",
            "files_scanned": 9,
            "skipped_minified": 1,
            "source_verified": True,
            "findings": [],
        },
    }}
    payload = build_payload(RULES_DOC, findings, CATALOG_DOC)
    assert "lovelace-auto-entities" in payload["clean_cards"]
    assert "config-only" in payload["unverified_minified_cards"]
    assert "lovelace-auto-entities" not in payload["unverified_minified_cards"]
    assert payload["ambiguous_card_names"] == ["weather-chart-card"]
    assert payload["ambiguous_clean_cards"] == {
        "weather-chart-card": [
            "mlamberts78/weather-chart-card",
            "tomtom13/weather-chart-card",
        ]
    }
    from tools.build_index import build_badges

    assert validate_index(payload) == []
    badges = build_badges(payload, findings)
    assert badges["repos"]["thomasloven/lovelace-auto-entities"]["status"] == "clean"
    assert badges["repos"]["owner/config-only"]["status"] == "unverified_minified"


def test_render_html_includes_responsive_table_and_accessibility_hooks():
    payload = build_payload(RULES_DOC, {
        "schema": 1,
        "repos": {
            "owner/repo": {
                "category": "integration",
                "domain": "example",
                "status": "scanned",
                "files_scanned": 1,
                "findings": [
                    {
                        "rule_id": "core-call-x",
                        "breaks_in": "2027.5",
                        "file": "custom_components/example/sensor.py",
                        "line": 10,
                        "confidence": "high",
                    }
                ],
            }
        },
    }, CATALOG_DOC)
    page = render_html(payload)
    assert '<meta name="color-scheme" content="light dark">' in page
    assert "@container table-wrap" in page
    assert "@media (pointer: coarse)" in page
    assert '<div class="table-wrap" tabindex="0" role="region"' in page
    assert 'data-label="Repository"' in page


def test_custom_repos_split_in_coverage_and_rendered_stats():
    catalog = copy.deepcopy(CATALOG_DOC)
    catalog["integrations"].append(
        {
            "full_name": "jdeath/Hubspace-Homeassistant",
            "category": "integration",
            "domain": "hubspace",
            "stargazers_count": 0,
            "source": "extra",
        }
    )
    findings = copy.deepcopy(FINDINGS_DOC)
    findings["repos"]["jdeath/Hubspace-Homeassistant"] = {
        "domain": "hubspace",
        "version": "1.0.0",
        "status": "scanned",
        "findings": [],
    }
    payload = build_payload(RULES_DOC, findings, catalog)
    assert validate_index(payload) == []
    cov = payload["coverage"]
    assert cov["catalog_total"] == 4
    assert cov["hacs_catalog_total"] == 3
    assert cov["custom_repos"] == 1
    assert cov["repos_scanned"] == 4

    board_one = render_html(payload)
    assert "<b>3</b><span>in HACS catalogue</span>" in board_one
    assert "<b>1</b><span>custom repo</span>" in board_one
    assert "<b>4</b><span>repos scanned</span>" in board_one
    assert (
        "Generated from a real crawl of the HACS catalogue and requested custom "
        "repositories; nothing here is hand-entered or simulated."
    ) in board_one

    catalog["integrations"].append(
        {
            "full_name": "example/custom-card",
            "category": "plugin",
            "stargazers_count": 0,
            "source": "extra",
        }
    )
    payload_two = build_payload(RULES_DOC, findings, catalog)
    assert validate_index(payload_two) == []
    assert payload_two["coverage"]["hacs_catalog_total"] == 3
    assert payload_two["coverage"]["custom_repos"] == 2
    board_two = render_html(payload_two)
    assert "<b>3</b><span>in HACS catalogue</span>" in board_two
    assert "<b>2</b><span>custom repos</span>" in board_two

    baseline = render_html(build_payload(RULES_DOC, FINDINGS_DOC, CATALOG_DOC))
    assert "<b>3</b><span>in HACS catalogue</span>" in baseline
    assert "<span>custom repo</span>" not in baseline
    assert "<span>custom repos</span>" not in baseline


def test_html_board_footer_links_github_sponsors(payload):
    board = render_html(payload)
    assert 'href="https://github.com/Booyaka101/hass-breakage-radar"' in board
    assert 'href="https://github.com/sponsors/Booyaka101">Sponsor on GitHub</a>' in board


def test_html_board_ux_fixes_single_draft_listener_contrast_sorting_and_filters(payload):
    payload["rules"].append(
        {
            "id": "zero-hit-matchable-rule",
            "kind": "call",
            "symbol": "unused_api",
            "message": "Unused rule.",
            "breaks_in": "2027.7",
            "source": "https://example.test/unused",
            "origin": "manual",
            "confidence": "medium",
            "matchable": True,
            "hits": 0,
            "repos_hit": 0,
        }
    )
    payload["integrations"][0]["upstream"] = {
        "issues_enabled": True,
        "archived": False,
        "fix_pr": {
            "number": 42,
            "state": "closed",
            "merged_at": None,
            "url": "https://github.com/example/affected/pull/42",
        },
    }
    board = render_html(payload)

    # 1. Single delegated draft-issue click handler (not 6 nested copies) and accessible aria-label.
    assert board.count("button.badge-draft[data-draft]") == 1
    assert "Draft GitHub Issue" not in board  # fix_pr present on fixture row
    payload["integrations"][0]["upstream"] = {"issues_enabled": True, "archived": False}
    board_with_draft = render_html(payload)
    assert board_with_draft.count("Draft GitHub Issue") == 1
    assert 'aria-label="Open pre-filled GitHub issue for example/affected (opens in new tab)"' in board_with_draft
    assert "buildDraftIssueUrl" in board_with_draft

    # 2. Booyaka v3 Pure Paper / Crisp Obsidian semantic tokens.
    assert "--bg: #f8f8f9;" in board
    assert "--bg: #0c0c0d;" in board
    assert "--accent: #d94e2a;" in board
    assert "--accent: #f06a43;" in board
    assert "--crimson: #dc2626;" in board
    assert "--ochre: #b45309;" in board
    assert "--forest: #15803d;" in board
    assert "--steel: #0369a1;" in board
    assert "accent-color: var(--accent);" in board

    # 3. Desktop controls grid overflow guard and ellipsis select.
    assert "grid-template-columns: minmax(0, 2fr) repeat(3, minmax(0, 1fr));" in board
    assert ".controls > * { min-width: 0; }" in board

    # 4. Filter bar, live regions, empty state + reset, and hash sync.
    assert 'id="filter-bar"' in board
    assert 'id="filter-status" class="note" aria-live="polite"' in board
    assert 'id="filters-reset"' in board
    assert 'id="filter-empty"' in board
    assert 'id="empty-reset"' in board
    assert 'id="stack-share-status" class="note" aria-live="polite"' in board
    assert 'id="stack-verdict" class="verdict" role="status" aria-live="polite"' in board
    assert "window.addEventListener('hashchange'" in board
    assert "cat.value || conf.value" in board

    # 5. Keyboard-accessible table sorting and semver numeric localeCompare.
    assert '<th scope="col" aria-sort="none"><button type="button" class="th-sort">Repository</button></th>' in board
    assert "localeCompare(String(y), undefined, {numeric: true, sensitivity: 'base'})" in board
    assert "document.createDocumentFragment()" in board

    # 6. Confidence tag, closed PR/issue badges, unknown stack token handling, optgroups.
    assert '<span class="conf-tag">high</span>' in board
    assert 'class="badge badge-pr badge-closed"' in board
    assert 'title="Closed without merge"' in board
    assert "not found in HACS index" in board
    assert '<optgroup label="Matched in catalogue (1)">' in board
    assert '<optgroup label="Matchable rules with 0 hits (1)">' in board
    assert "content-visibility: auto" in board


def test_closed_upstream_issue_renders_closed_modifier(payload):
    payload["integrations"][0]["upstream"] = {
        "issues_enabled": True,
        "archived": False,
        "report": {
            "number": 9,
            "state": "closed",
            "url": "https://github.com/example/affected/issues/9",
        },
    }
    board = render_html(payload)
    assert 'class="badge badge-issue badge-closed"' in board
    assert 'title="Closed upstream issue"' in board
