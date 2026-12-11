"""Tests for Wave 1 platform enhancements: upstream PRs/bodies, honest index, sidecars, interactive HTML, and JSON Feed."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

from tools.build_index import (
    build_badges,
    build_payload,
    build_rules_history,
    render_html,
    validate_index,
)
from tools.build_index import (
    main as build_index_main,
)
from tools.feed import JSON_FEED_URL, build_json_feed
from tools.feed import build as build_rss
from tools.upstream import (
    BODY_FALLBACK_CHARS,
    BODY_FALLBACK_LIMIT,
    confirm_fix_pr,
    confirm_report,
    find_fix_pr,
    find_report,
    look_up,
    repo_facts,
)

NOW = "2026-10-01"


# --------------------------------------------------------------------------- #
# upstream.py: PR search, repo_facts metadata, and bounded body fallback
# --------------------------------------------------------------------------- #


def test_repo_facts_keeps_pushed_at_and_default_branch(monkeypatch):
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kw: {
            "archived": False,
            "has_issues": True,
            "full_name": "owner/repo",
            "pushed_at": "2026-09-25T14:00:00Z",
            "default_branch": "develop",
        },
    )
    facts = repo_facts("owner/repo", token="x")
    assert facts == {
        "archived": False,
        "issues_enabled": True,
        "canonical": "owner/repo",
        "pushed_at": "2026-09-25T14:00:00Z",
        "default_branch": "develop",
    }


def test_find_fix_pr_queries_is_pr_and_prefers_merged_over_closed(monkeypatch):
    queries: list[str] = []

    def fake_api(path, *, token, params=None):
        queries.append(params["q"])
        return {
            "items": [
                {
                    "number": 10,
                    "html_url": "https://github.com/a/one/pull/10",
                    "state": "closed",
                    "title": "Fix setup_scanner",
                    "pull_request": {"merged_at": None},
                },
                {
                    "number": 12,
                    "html_url": "https://github.com/a/one/pull/12",
                    "state": "closed",
                    "title": "Replace setup_scanner",
                    "pull_request": {"merged_at": "2026-09-20T00:00:00Z"},
                },
            ]
        }

    monkeypatch.setattr("tools.upstream._api", fake_api)
    pr = find_fix_pr("a/one", "setup_scanner", current_version="2026.10", token="x")
    assert queries == ['repo:a/one is:pr "setup_scanner"']
    assert pr == {
        "number": 12,
        "url": "https://github.com/a/one/pull/12",
        "state": "closed",
        "merged_at": "2026-09-20T00:00:00Z",
        "title": "Replace setup_scanner",
    }


def test_look_up_publishes_fix_pr_and_repo_facts_alongside_report(monkeypatch):
    monkeypatch.setattr("tools.upstream.time.sleep", lambda _s: None)

    def fake_api(path, *, token, params=None):
        if path == "/repos/a/one":
            return {
                "archived": False,
                "has_issues": True,
                "full_name": "a/one",
                "pushed_at": "2026-09-30T10:00:00Z",
                "default_branch": "main",
            }
        if path == "/search/issues":
            q = params["q"]
            if "is:issue" in q:
                return {
                    "items": [
                        {
                            "number": 41,
                            "html_url": "https://github.com/a/one/issues/41",
                            "state": "open",
                            "title": "setup_scanner is deprecated",
                            "reactions": {"total_count": 2},
                        }
                    ]
                }
            if "is:pr" in q:
                return {
                    "items": [
                        {
                            "number": 42,
                            "html_url": "https://github.com/a/one/pull/42",
                            "state": "open",
                            "title": "Migrate setup_scanner to async_setup_scanner",
                            "pull_request": {"merged_at": None},
                        }
                    ]
                }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr("tools.upstream._api", fake_api)
    facts = look_up("a/one", "setup_scanner", current_version="2026.10", token="x")
    assert facts["pushed_at"] == "2026-09-30T10:00:00Z"
    assert facts["default_branch"] == "main"
    assert facts["report"]["number"] == 41
    assert facts["fix_pr"] == {
        "number": 42,
        "url": "https://github.com/a/one/pull/42",
        "state": "open",
        "merged_at": None,
        "title": "Migrate setup_scanner to async_setup_scanner",
    }


def test_confirm_fix_pr_picks_up_merge_and_rejects_transfer(monkeypatch):
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kw: {
            "number": 42,
            "repository_url": "https://api.github.com/repos/a/one",
            "html_url": "https://github.com/a/one/pull/42",
            "state": "closed",
            "title": "Migrate setup_scanner",
            "pull_request": {"merged_at": "2026-10-01T12:00:00Z"},
        },
    )
    pr = confirm_fix_pr(
        "a/one",
        {"number": 42, "title": "Migrate setup_scanner", "state": "open"},
        "setup_scanner",
        current_version="2026.10",
        token="x",
    )
    assert pr is not None
    assert pr["state"] == "closed"
    assert pr["merged_at"] == "2026-10-01T12:00:00Z"

    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kw: {
            "number": 42,
            "repository_url": "https://api.github.com/repos/other/repo",
            "html_url": "https://github.com/other/repo/pull/42",
            "state": "open",
            "title": "Migrate setup_scanner",
        },
    )
    assert (
        confirm_fix_pr(
            "a/one",
            {"number": 42, "title": "Migrate setup_scanner", "state": "open"},
            "setup_scanner",
            current_version="2026.10",
            token="x",
        )
        is None
    )


def test_body_fallback_matches_deprecation_context_and_rejects_tracebacks(monkeypatch):
    items = [
        {
            "number": 5,
            "html_url": "https://github.com/a/one/issues/5",
            "state": "open",
            "title": "Bug: Everything is unavailable",
            "body": "Traceback (most recent call last): call to setup_scanner failed",
            "reactions": {"total_count": 0},
        },
        {
            "number": 6,
            "html_url": "https://github.com/a/one/issues/6",
            "state": "open",
            "title": "Compatibility update",
            "body": "The deprecated setup_scanner API will be removed in 2027.5.",
            "reactions": {"total_count": 1},
        },
    ]
    monkeypatch.setattr("tools.upstream._api", lambda *a, **kw: {"items": items})
    report = find_report("a/one", "setup_scanner", current_version="2026.10", token="x")
    assert report is not None
    assert report["number"] == 6

    # Traceback only without deprecation or future release words stays rejected.
    monkeypatch.setattr("tools.upstream._api", lambda *a, **kw: {"items": [items[0]]})
    assert find_report("a/one", "setup_scanner", current_version="2026.10", token="x") is None

    # Confirmation keeps a valid body-matched issue.
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda *a, **kw: {"repository_url": "https://api.github.com/repos/a/one", **items[1]},
    )
    assert (
        confirm_report("a/one", report, "setup_scanner", current_version="2026.10", token="x")
        is not None
    )


def test_body_fallback_is_strictly_bounded(monkeypatch):
    filler = [
        {
            "number": i,
            "html_url": f"https://github.com/a/one/issues/{i}",
            "state": "open",
            "title": "Unrelated bug",
            "body": "nothing relevant here",
        }
        for i in range(BODY_FALLBACK_LIMIT)
    ]
    filler.append(
        {
            "number": 99,
            "html_url": "https://github.com/a/one/issues/99",
            "state": "open",
            "title": "Compatibility update",
            "body": "Deprecated setup_scanner removal",
        }
    )
    monkeypatch.setattr("tools.upstream._api", lambda *a, **kw: {"items": filler})
    assert find_report("a/one", "setup_scanner", current_version="2026.10", token="x") is None

    too_long = {
        "number": 100,
        "html_url": "https://github.com/a/one/issues/100",
        "state": "open",
        "title": "Compatibility update",
        "body": ("x" * BODY_FALLBACK_CHARS) + " deprecated setup_scanner",
    }
    monkeypatch.setattr("tools.upstream._api", lambda *a, **kw: {"items": [too_long]})
    assert find_report("a/one", "setup_scanner", current_version="2026.10", token="x") is None


# --------------------------------------------------------------------------- #
# build_index.py: honest coverage, card split, lean JSON, sidecars, HTML
# --------------------------------------------------------------------------- #


def _sample_docs():
    rules_doc = {
        "schema": 1,
        "core_version": "2027.1",
        "latest_release": "2026.12",
        "rules": [
            {
                "id": "expired-rule",
                "kind": "call",
                "symbol": "old_api",
                "message": "Old API removed.",
                "breaks_in": "2025.4",
                "source": "homeassistant/core.py:10",
                "origin": "core-ast",
                "confidence": "medium",
                "matchable": True,
            },
            {
                "id": "rule-soon",
                "kind": "moduledef",
                "symbol": "setup_scanner",
                "message": "Legacy device tracker API.",
                "breaks_in": "2027.2",
                "source": "https://developers.home-assistant.io/blog/legacy/",
                "origin": "manual",
                "confidence": "high",
                "replacement": "ScannerEntity",
                "matchable": True,
            },
            {
                "id": "rule-later",
                "kind": "call",
                "symbol": "async_get_device",
                "message": "Use async_get instead.",
                "breaks_in": "2027.9",
                "source": "homeassistant/helpers/device_registry.py:42",
                "source_url": "https://github.com/home-assistant/core/blob/dev/homeassistant/helpers/device_registry.py#L42",
                "origin": "core-ast",
                "confidence": "medium",
                "replacement": "DeviceRegistry.async_get(device_id)",
                "matchable": True,
            },
        ],
    }
    catalog_doc = {
        "schema": 1,
        "source": "https://data-v2.hacs.xyz/integration/data.json",
        "integrations": [
            {"full_name": "owner/int-soon", "domain": "int_soon", "category": "integration", "stargazers_count": 20},
            {"full_name": "owner/int-later", "domain": "int_later", "category": "integration", "stargazers_count": 5},
            {"full_name": "owner/card-clean", "category": "plugin", "stargazers_count": 10},
            {"full_name": "owner/card-minified", "category": "plugin", "stargazers_count": 8},
        ],
    }
    findings_doc = {
        "schema": 1,
        "repos": {
            "owner/int-soon": {
                "domain": "int_soon",
                "category": "integration",
                "version": "1.2.3",
                "ref": "refs/tags/v1.2.3",
                "status": "scanned",
                "scanned_utc": "2026-12-10T01:00:00Z",
                "findings": [
                    {
                        "rule_id": "rule-soon",
                        "breaks_in": "2027.2",
                        "file": "custom_components/int_soon/device_tracker.py",
                        "line": 15,
                        "confidence": "high",
                    }
                ],
                "upstream": {
                    "archived": False,
                    "issues_enabled": True,
                    "default_branch": "main",
                },
            },
            "owner/int-later": {
                "domain": "int_later",
                "category": "integration",
                "version": "0.5.0",
                "ref": "",
                "status": "scanned",
                "findings": [
                    {
                        "rule_id": "rule-later",
                        "breaks_in": "2027.9",
                        "file": "custom_components/int_later/__init__.py",
                        "line": 88,
                        "confidence": "medium",
                    }
                ],
                "upstream": {
                    "archived": False,
                    "issues_enabled": True,
                    "default_branch": "main",
                    "report": {
                        "number": 7,
                        "url": "https://github.com/owner/int-later/issues/7",
                        "state": "open",
                        "title": "async_get_device deprecated",
                    },
                    "fix_pr": {
                        "number": 8,
                        "url": "https://github.com/owner/int-later/pull/8",
                        "state": "closed",
                        "merged_at": "2026-12-01T00:00:00Z",
                        "title": "Replace async_get_device",
                    },
                },
            },
            "owner/card-clean": {
                "category": "plugin",
                "status": "scanned",
                "files_scanned": 3,
                "skipped_minified": 0,
                "findings": [],
            },
            "owner/card-minified": {
                "category": "plugin",
                "status": "scanned",
                "files_scanned": 1,
                "skipped_minified": 1,
                "findings": [],
            },
            "owner/delisted-card": {
                "category": "plugin",
                "status": "scanned",
                "files_scanned": 2,
                "skipped_minified": 0,
                "findings": [],
            },
        },
    }
    return rules_doc, findings_doc, catalog_doc


def test_delisted_plugins_do_not_inflate_plugin_clean_coverage():
    rules_doc, findings_doc, catalog_doc = _sample_docs()
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-10T02:00:00Z")
    plugin_cov = payload["coverage"]["by_category"]["plugin"]
    assert plugin_cov["catalog"] == 2
    assert plugin_cov["scanned"] == 2
    assert plugin_cov["clean"] == 2
    assert payload["coverage"]["repos_delisted"] == 1
    assert payload["coverage"]["repos_clean"] == 2
    assert payload["clean_cards"] == ["card-clean", "delisted-card"]
    assert payload["unverified_minified_cards"] == ["card-minified"]
    assert validate_index(payload) == []


def test_lean_index_omits_empty_optional_fields():
    rules_doc, findings_doc, catalog_doc = _sample_docs()
    del findings_doc["repos"]["owner/card-minified"]
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-10T02:00:00Z")
    assert "rc_release" not in payload
    assert "unverified_minified_cards" not in payload
    assert "zero_file_card_scans" not in payload
    assert "ambiguous_card_names" not in payload
    assert "release_scans" not in payload
    by_name = {entry["full_name"]: entry for entry in payload["integrations"]}
    assert "domains" not in by_name["owner/int-soon"]
    assert "ref" not in by_name["owner/int-later"]
    assert "scanned_utc" not in by_name["owner/int-later"]
    assert validate_index(payload) == []
    assert any("unverified_minified_cards" in p for p in validate_index({**payload, "unverified_minified_cards": [1]}))


def test_rules_history_and_badges_sidecars_and_cli(tmp_path):
    rules_doc, findings_doc, catalog_doc = _sample_docs()
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-10T02:00:00Z")

    history = build_rules_history(rules_doc, now="2026-12-10T02:00:00Z")
    assert history["rules_count"] == 1
    assert [r["id"] for r in history["rules"]] == ["expired-rule"]

    badges = build_badges(payload, findings_doc)
    assert badges["repos"]["owner/int-soon"]["color"] == "orange"
    assert badges["repos"]["owner/int-soon"]["status"] == "affected"
    assert badges["repos"]["owner/int-later"]["color"] == "yellow"
    assert badges["repos"]["owner/card-clean"]["color"] == "brightgreen"
    assert badges["repos"]["owner/card-clean"]["status"] == "clean"
    assert badges["repos"]["owner/card-minified"]["color"] == "lightgrey"
    assert badges["repos"]["owner/card-minified"]["status"] == "unverified_minified"

    rules_path = tmp_path / "rules.json"
    findings_path = tmp_path / "findings.json"
    catalog_path = tmp_path / "catalog.json"
    out_dir = tmp_path / "docs"
    rules_path.write_text(json.dumps(rules_doc), encoding="utf-8")
    findings_path.write_text(json.dumps(findings_doc), encoding="utf-8")
    catalog_path.write_text(json.dumps(catalog_doc), encoding="utf-8")

    rc = build_index_main(
        [
            "--rules", str(rules_path),
            "--findings", str(findings_path),
            "--catalog", str(catalog_path),
            "--output-dir", str(out_dir),
            "--first-seen", str(tmp_path / "feed.json"),
        ]
    )
    assert rc == 0
    assert (out_dir / "rules-history.json").is_file()
    assert (out_dir / "badges.json").is_file()
    written_history = json.loads((out_dir / "rules-history.json").read_text(encoding="utf-8"))
    written_badges = json.loads((out_dir / "badges.json").read_text(encoding="utf-8"))
    assert written_history["rules_count"] == 1
    assert "owner/int-soon" in written_badges["repos"]


def test_render_html_permalinks_upstream_badges_draft_issue_and_stack_controls():
    rules_doc, findings_doc, catalog_doc = _sample_docs()
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-10T02:00:00Z")
    board = render_html(payload)

    # Permalink uses ref when present and default_branch fallback when ref is missing.
    assert "https://github.com/owner/int-soon/blob/v1.2.3/custom_components/int_soon/device_tracker.py#L15" in board
    assert "https://github.com/owner/int-later/blob/main/custom_components/int_later/__init__.py#L88" in board

    # Upstream badges and replacement guidance.
    assert "issue #7 (open)" in board
    assert "PR #8 (merged)" in board
    assert "Replacement: <code>ScannerEntity</code>" in board
    assert "Replacement: <code>DeviceRegistry.async_get(device_id)</code>" in board

    # Opt-in Draft GitHub Issue link appears ONLY for owner/int-soon (issues_enabled=True, no report/fix_pr).
    assert board.count("Draft GitHub Issue") == 1
    assert "https://github.com/owner/int-soon/issues/new?" in board
    assert "https://github.com/owner/int-later/issues/new?" not in board

    # Interactive My Installed Stack, Safe to Upgrade target, and Rule Explorer controls.
    assert 'id="my-stack"' in board
    assert 'id="stack-input"' in board
    assert 'id="target-release"' in board
    assert 'id="rule-filter"' in board
    assert 'id="stack-verdict"' in board
    assert 'id="radar-stack-meta"' in board
    assert "localStorage" in board
    assert "location.hash" in board


@pytest.mark.parametrize(
    "upstream_patch",
    [
        {"archived": True, "issues_enabled": True},
        {"archived": False, "issues_enabled": False},
        {"archived": False},
    ],
)
def test_render_html_omits_draft_issue_when_disallowed(upstream_patch):
    rules_doc, findings_doc, catalog_doc = _sample_docs()
    findings_doc["repos"] = {"owner/int-soon": findings_doc["repos"]["owner/int-soon"]}
    findings_doc["repos"]["owner/int-soon"]["upstream"] = upstream_patch
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-10T02:00:00Z")
    board = render_html(payload)
    assert "Draft GitHub Issue" not in board
    if upstream_patch.get("archived"):
        assert "badge-archived" in board


# --------------------------------------------------------------------------- #
# feed.py: replacement guidance in feed.xml and JSON Feed 1.1 helper
# --------------------------------------------------------------------------- #


def test_feed_includes_replacement_guidance_and_json_feed_1_1():
    rules_doc, findings_doc, catalog_doc = _sample_docs()
    payload = build_payload(rules_doc, findings_doc, catalog_doc, now="2026-12-10T02:00:00Z")
    payload["rules"][0]["replacement"] = "https://developers.home-assistant.io/docs/entity/"
    seen = {"rule-soon": "2026-12-01T00:00:00Z", "rule-later": "2026-12-02T00:00:00Z"}

    rss = build_rss(payload, seen)
    ET.fromstring(rss)
    assert "Replacement:" in rss
    assert "https://developers.home-assistant.io/docs/entity/" in rss
    assert "<code>DeviceRegistry.async_get(device_id)</code>" in rss

    jf = build_json_feed(payload, seen)
    assert jf["version"] == "https://jsonfeed.org/version/1.1"
    assert jf["feed_url"] == JSON_FEED_URL
    assert len(jf["items"]) == 2
    assert jf["items"][0]["tags"] == ["2027.9"]
    assert "DeviceRegistry.async_get(device_id)" in jf["items"][0]["content_html"]
    assert jf["items"][1]["date_published"] == "2026-12-01T00:00:00Z"
