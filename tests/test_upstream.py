"""Choosing which existing issue, if any, is worth linking someone to.

Searching a deprecated symbol also matches tracebacks pasted into unrelated
bug reports. Measured on real repositories: "Bug: Everything is unavailable"
came back for a symbol search purely because the traceback contained it, so a
raw search hit is not evidence on its own.
"""

from __future__ import annotations

import urllib.error

import pytest

from tools.common import utc_now_iso
from tools.rules_engine import rule_search_term, search_term
from tools.upstream import (
    DEPRECATION_WORDS,
    SEARCH_INTERVAL,
    SearchExhausted,
    _is_expired_deprecation,
    _title_has_other_symbol,
    annotate,
    confirm_fix_pr,
    confirm_report,
    find_fix_pr,
    find_report,
    look_up,
    relevance,
    repo_facts,
)

#: The release core is building, which is what the crawler passes.
NOW = "2026.10"

SOON = {"soon": {"symbol": "setup_scanner"}}
FINDING = [{"rule_id": "soon", "breaks_in": "2027.9"}]


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("DeviceRegistry.async_get_device", "async_get_device"),
        ("async_import_statistics(missing metadata)", "async_import_statistics"),
        ("verify_domain_control", "verify_domain_control"),
        ("", ""),
    ],
)
def test_search_term_reduces_a_symbol_to_what_someone_would_paste(symbol, expected):
    assert search_term(symbol) == expected


@pytest.mark.parametrize(
    "title,symbol,wanted",
    [
        # Real titles, from repositories the crawler has scanned.
        ("Deprecated argument hass was passed to async_extract_config_entry_ids",
         "async_extract_config_entry_ids", True),
        ("The deprecated argument hass was passed to verify_domain_control",
         "verify_domain_control", True),
        ("Scheduled API removals: statistics metadata (2026.11)",
         "async_import_statistics", True),
        ("Specify mean_type when calling async_import_statistics",
         "async_import_statistics", True),
        # The false match that made this gate necessary.
        ("Bug: Everything is unavailable", "async_extract_entity_ids", False),
        ("Add support for the new sensor", "async_get_device", False),
        # A release on its own is not the word: these were both published.
        ("Not working on 2021.12", "devices", False),
        ("Errors with 2022.11.x", "devices", False),
    ],
)
def test_only_titles_that_look_like_the_deprecation_count(title, symbol, wanted):
    assert (relevance(title, symbol, current_version="2026.9") > 0) is wanted


def test_a_release_still_to_come_counts_on_its_own():
    """Maintainers title these by release as often as by word: "Home Assistant
    2027.8 API changes" is the repository answering the deprecation. A release
    that has already shipped is a bug report about that release."""
    named = "setup_scanner"
    now = "2026.9"
    assert relevance("Home Assistant 2027.8 API changes", named, current_version=now) == 1
    assert relevance("Errors with 2022.11.x", named, current_version=now) == 0


def test_a_symbol_in_the_title_outranks_a_generic_deprecation_notice():
    named = relevance("async_get_device is deprecated", "async_get_device", current_version="2026.10")
    generic = relevance("Upcoming breaking changes", "async_get_device", current_version="2026.10")
    assert named > generic > 0


def test_the_finding_looked_up_is_the_one_that_breaks_soonest(monkeypatch):
    """2027.10 is after 2027.9, not before it. Compared as text it wins the
    `min` and the whole repository gets searched for the wrong symbol."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    asked: list[str] = []

    def fake_look_up(full_name, symbol, **kwargs):
        asked.append(symbol)
        return {"archived": False, "issues_enabled": True}

    monkeypatch.setattr("tools.upstream.look_up", fake_look_up)
    records = {
        "a/one": {
            "findings": [
                {"rule_id": "later", "breaks_in": "2027.10"},
                {"rule_id": "soon", "breaks_in": "2027.9"},
            ]
        }
    }
    rules = {"soon": {"symbol": "setup_scanner"}, "later": {"symbol": "async_get_device"}}
    assert annotate(records, rules, current_version=NOW) == 1
    assert asked == ["setup_scanner"]
    assert records["a/one"]["upstream"]["symbol"] == "setup_scanner"


def test_a_repository_with_nothing_left_loses_its_upstream_fact(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    records = {"a/one": {"findings": [], "upstream": {"symbol": "setup_scanner"}}}
    assert annotate(records, {}, current_version=NOW) == 0
    assert "upstream" not in records["a/one"]


def test_a_spent_budget_still_drops_a_fact_with_nothing_left(monkeypatch):
    """A repository can lose its last finding to a rule that retired, and
    what is left is a link about nothing. No lookup decides that, so a run
    that spent its budget before reaching the record clears it all the same.
    """
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up",
        lambda *a, **k: {"archived": False, "issues_enabled": True},
    )
    records = {
        "a/one": {"findings": FINDING, "upstream": {"symbol": "devices"}},
        "b/two": {
            "findings": [],
            "upstream": {"symbol": "devices", "checked_utc": "2026-09-16T00:00:00Z"},
        },
    }
    assert annotate(records, SOON, current_version=NOW, limit=1) == 1
    assert "upstream" not in records["b/two"]


def test_a_rule_can_name_the_term_its_repositories_are_searched_for(monkeypatch):
    """`devices` on its own found 53 reports, 40 of them about something else."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    asked: list[str] = []

    def fake_look_up(full_name, term, **kwargs):
        asked.append(term)
        return {"archived": False, "issues_enabled": True}

    monkeypatch.setattr("tools.upstream.look_up", fake_look_up)
    records = {"a/one": {"findings": [{"rule_id": "mapping", "breaks_in": "2027.9"}]}}
    rules = {
        "mapping": {
            "symbol": "DeviceRegistry.devices",
            "search": "device_registry.devices",
        }
    }
    assert annotate(records, rules, current_version=NOW) == 1
    assert asked == ["device_registry.devices"]
    assert records["a/one"]["upstream"]["symbol"] == "device_registry.devices"


def test_the_lookup_budget_goes_to_the_oldest_facts(monkeypatch):
    """A run looks up a few hundred of the thousands of affected repositories.
    In catalogue order, the same few hundred are the only ones ever refreshed."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    asked: list[str] = []

    def fake_look_up(full_name, term, **kwargs):
        asked.append(full_name)
        return {"archived": False, "issues_enabled": True}

    monkeypatch.setattr("tools.upstream.look_up", fake_look_up)
    records = {
        "a/fresh": {"findings": FINDING, "upstream": {"checked_utc": "2026-09-16T00:00:00Z"}},
        "b/stale": {"findings": FINDING, "upstream": {"checked_utc": "2026-01-01T00:00:00Z"}},
        "c/never": {"findings": FINDING},
    }
    assert annotate(records, SOON, current_version=NOW, limit=2) == 2
    assert asked == ["c/never", "b/stale"]


def test_a_fact_found_for_the_old_term_is_asked_about_before_older_ones(monkeypatch):
    """It is a link found for a search this rule no longer makes, so it is
    wrong rather than merely old, and a budget that stops at 400 against 826
    affected repositories would leave it published for another two days."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    asked: list[str] = []

    def fake_look_up(full_name, term, **kwargs):
        asked.append(full_name)
        return {"archived": False, "issues_enabled": True}

    monkeypatch.setattr("tools.upstream.look_up", fake_look_up)
    records = {
        "a/older": {
            "findings": FINDING,
            "upstream": {
                "symbol": "setup_scanner",
                "checked_utc": "2020-01-01T00:00:00Z",
            },
        },
        "b/re-aimed": {
            "findings": FINDING,
            "upstream": {"symbol": "devices", "checked_utc": "2026-09-16T00:00:00Z"},
        },
    }
    assert annotate(records, SOON, current_version=NOW, limit=1) == 1
    assert asked == ["b/re-aimed"]


def test_a_fact_records_when_it_was_checked(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up",
        lambda *a, **k: {"archived": False, "issues_enabled": True},
    )
    monkeypatch.setattr("tools.upstream.utc_now_iso", lambda: "2026-09-17T12:00:00Z")
    records = {"a/one": {"findings": FINDING}}
    annotate(records, SOON, current_version=NOW)
    assert records["a/one"]["upstream"]["checked_utc"] == "2026-09-17T12:00:00Z"


def _http_error(code, headers):
    return urllib.error.HTTPError("https://api.github.com/x", code, "no", headers, None)


def _raises(error):
    def urlopen(request, timeout=0):
        raise error

    return urlopen


def _raises_in_lookup(error):
    def look_up(full_name, term, **kwargs):
        raise error

    return look_up


def _never_called(*args, **kwargs):
    raise AssertionError("looked a repository up when its fact was still good")


def test_a_fact_that_is_still_good_costs_no_lookup(monkeypatch):
    """Every affected repository is offered on every run, not just the ones
    the slice rescanned, so freshness is what keeps a run finite."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr("tools.upstream.look_up", _never_called)
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {"symbol": "setup_scanner", "checked_utc": utc_now_iso()},
        }
    }
    assert annotate(records, SOON, current_version=NOW) == 0


def test_a_fact_the_rule_no_longer_aims_at_is_refreshed_however_fresh(monkeypatch):
    """The 14 wrong `devices` links were all recorded yesterday. Age alone
    would have kept every one of them published."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up",
        lambda *a, **k: {"archived": False, "issues_enabled": True},
    )
    records = {
        "a/one": {
            "findings": [{"rule_id": "mapping", "breaks_in": "2027.9"}],
            "upstream": {"symbol": "devices", "checked_utc": utc_now_iso()},
        }
    }
    rules = {"mapping": {"symbol": "DeviceRegistry.devices", "search": "device_registry.devices"}}
    assert annotate(records, rules, current_version=NOW) == 1
    assert records["a/one"]["upstream"]["symbol"] == "device_registry.devices"


def test_a_report_found_for_a_later_break_is_not_traded_for_a_sooner_search(
    monkeypatch,
):
    """The scan keeps a fact through its rule being overtaken by one that
    breaks sooner. Aiming the next lookup at the sooner rule instead undid
    that within the week, and a search that answers nothing is worse than the
    link it replaced."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    asked = []

    def fake(full_name, term, **kwargs):
        asked.append(term)
        return {"archived": False, "issues_enabled": True, "symbol": term}

    monkeypatch.setattr("tools.upstream.look_up", fake)
    records = {
        "a/one": {
            "findings": [
                {"rule_id": "later", "breaks_in": "2027.9"},
                {"rule_id": "sooner", "breaks_in": "2027.4"},
            ],
            "upstream": {
                "symbol": "async_get_device",
                "checked_utc": "2026-01-01T00:00:00Z",
                "report": ON_FILE,
            },
        }
    }
    rules = {
        "later": {"symbol": "DeviceRegistry.async_get_device"},
        "sooner": {"symbol": "setup_scanner"},
    }
    assert annotate(records, rules, current_version=NOW) == 1
    assert asked == ["async_get_device"]


def test_a_fact_with_no_timestamp_is_asked_again_not_compared(monkeypatch):
    """The queue reads that field with an `or ""` and the freshness test read
    it raw, so a null one took the whole upstream phase down with it rather
    than costing the repository it was on a lookup."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up",
        lambda *a, **k: {"archived": False, "issues_enabled": True},
    )
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {"symbol": "setup_scanner", "checked_utc": None},
        }
    }
    assert annotate(records, SOON, current_version=NOW) == 1


def test_a_fact_older_than_the_max_age_is_asked_again(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up",
        lambda *a, **k: {"archived": False, "issues_enabled": True},
    )
    fresh = {"symbol": "setup_scanner", "checked_utc": utc_now_iso()}
    records = {"a/one": {"findings": FINDING, "upstream": fresh}}
    assert annotate(records, SOON, current_version=NOW, max_age_days=0) == 1

ON_FILE = {
    "number": 41,
    "url": "https://github.com/a/one/issues/41",
    "state": "open",
    "title": "setup_scanner is deprecated",
    "reactions": 3,
}


def _still_served(**over):
    """GitHub's answer for the report already on file, before a test changes a
    field of it. ``_repository`` fills in the repository it came from."""
    return {
        "number": 41,
        "html_url": "https://github.com/a/one/issues/41",
        "state": "open",
        "title": "setup_scanner is deprecated",
        "reactions": {"total_count": 3},
        **over,
    }


def _look_up():
    """The lookup every test below makes: one repository, one symbol, and the
    report on file as what the last run recorded."""
    return look_up(
        "a/one", "setup_scanner", current_version=NOW, known=ON_FILE, token="x"
    )


def _repository(monkeypatch, issue, *, issues_enabled, search, pr_search=None):
    """A repository whose search answers ``search`` and whose issue 41 answers
    ``issue``, either the payload the API returns or the error it raises."""
    monkeypatch.setattr("tools.upstream.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "tools.upstream.repo_facts",
        lambda *a, **k: {"archived": False, "issues_enabled": issues_enabled},
    )
    monkeypatch.setattr("tools.upstream.find_report", search)
    monkeypatch.setattr("tools.upstream.find_fix_pr", pr_search or (lambda *a, **k: None))

    def api(path, **kwargs):
        assert path == "/repos/a/one/issues/41", path
        if isinstance(issue, Exception):
            raise issue
        return {"repository_url": "https://api.github.com/repos/a/one", **issue}

    monkeypatch.setattr("tools.upstream._api", api)


def _searched(monkeypatch, issue, found=None, found_pr=None):
    """A repository that takes issues, ``found`` as the search's best hit, and
    ``issue`` as the answer to asking for the known report by number."""
    _repository(
        monkeypatch,
        issue,
        issues_enabled=True,
        search=lambda *a, **k: found,
        pr_search=lambda *a, **k: found_pr,
    )


def _search_found_nothing(monkeypatch, issue):
    _searched(monkeypatch, issue)


def _search_errored(monkeypatch, slept, issue=None):
    _searched(monkeypatch, issue if issue is not None else _http_error(502, {}))
    monkeypatch.setattr("tools.upstream.time.sleep", slept.append)

    def failing_search(*args, **kwargs):
        raise _http_error(502, {})

    monkeypatch.setattr("tools.upstream.find_report", failing_search)


def test_a_search_that_fails_is_still_spaced_from_the_next_one(monkeypatch):
    """A 502 costs the same against the secondary rate limit as an answer.
    The caller goes straight to the next repository, so without this a bad
    afternoon at GitHub fires the whole budget back to back."""
    slept: list[float] = []
    _search_errored(monkeypatch, slept)
    look_up("a/one", "setup_scanner", current_version=NOW, token="x")
    assert slept == [SEARCH_INTERVAL]


def test_a_search_that_fails_keeps_what_the_repository_itself_answered(monkeypatch):
    """The repository was asked before the search and answered. Throwing that
    away puts last week's "archived, nothing is coming" back in front of
    everybody for another week, on evidence this run had in hand."""
    slept: list[float] = []
    _search_errored(monkeypatch, slept)
    facts = _look_up()
    assert facts["archived"] is False
    assert facts["issues_enabled"] is True
    assert facts["report"] == ON_FILE


def test_issue_state_can_update_during_a_search_outage(monkeypatch):
    _search_errored(monkeypatch, [], _still_served(state="closed", state_reason="completed"))
    facts = _look_up()
    assert facts["searched"] is False
    assert facts["report"]["state"] == "closed"
    assert facts["report"]["state_reason"] == "completed"


def test_a_report_the_search_missed_is_asked_for_by_number(monkeypatch):
    """The search answers with its own top ten. An issue falling out of that
    is not the issue being gone, and emptying the "already reported" column
    sends everybody off to file a duplicate. The answer is the issue as it
    stands now, so a close or a retitle lands with it."""
    _search_found_nothing(
        monkeypatch,
        {
            "number": 41,
            "html_url": "https://github.com/a/one/issues/41",
            "state": "closed",
            "title": "setup_scanner deprecated, use async_setup_scanner",
            "reactions": {"total_count": 9},
        },
    )
    facts = _look_up()
    assert facts["report"]["state"] == "closed"
    assert facts["report"]["reactions"] == 9


@pytest.mark.parametrize("fresh_state", ["open", "closed"])
def test_a_known_search_hit_is_refreshed_when_search_state_lags(monkeypatch, fresh_state):
    cached = {
        **ON_FILE,
        "state": "closed" if fresh_state == "open" else "open",
        "state_reason": "completed",
    }
    _searched(monkeypatch, _still_served(state=fresh_state, state_reason="not_planned"), found=cached)
    report = _look_up()["report"]
    assert report["state"] == fresh_state
    assert report.get("state_reason") == ("not_planned" if fresh_state == "closed" else None)


def test_failed_confirmation_does_not_replace_last_known_issue_state(monkeypatch):
    stale_hit = {**ON_FILE, "state": "closed", "state_reason": "completed"}
    _searched(monkeypatch, _http_error(502, {}), found=stale_hit)
    assert _look_up()["report"] == ON_FILE


def test_a_report_transferred_to_another_repository_is_not_kept(monkeypatch):
    """GitHub answers for a transferred issue from wherever it went, with that
    repository's numbering. Recording that number here has the next run asking
    for an unrelated issue of ours by the same one."""
    _search_found_nothing(
        monkeypatch,
        _still_served(
            number=7,
            repository_url="https://api.github.com/repos/c/elsewhere",
            html_url="https://github.com/c/elsewhere/issues/7",
        ),
    )
    facts = _look_up()
    assert "report" not in facts


def test_a_report_on_a_renamed_repository_is_kept(monkeypatch):
    """A rename redirects the repository and its issues alike, so both answer
    from the new name. It is the same issue, and the catalogue catches up on
    its own."""
    _search_found_nothing(
        monkeypatch,
        _still_served(
            number=41,
            repository_url="https://api.github.com/repos/a/one-renamed",
            html_url="https://github.com/a/one-renamed/issues/41",
        ),
    )
    monkeypatch.setattr(
        "tools.upstream.repo_facts",
        lambda *a, **k: {
            "archived": False,
            "issues_enabled": True,
            "canonical": "a/one-renamed",
        },
    )
    facts = _look_up()
    assert facts["report"]["number"] == 41
    assert "canonical" not in facts, "the fact is about the repository, not its name"


def test_a_renamed_repository_is_searched_under_its_new_name(monkeypatch):
    """A `repo:` qualifier naming a repository GitHub has retired answers 422,
    not nothing, so a renamed one could never pick up a report. Measured on
    facebook/jest, which is jestjs/jest now."""
    asked: list[str] = []
    pr_asked: list[str] = []
    monkeypatch.setattr("tools.upstream.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "tools.upstream.repo_facts",
        lambda *a, **k: {
            "archived": False,
            "issues_enabled": True,
            "canonical": "a/one-renamed",
        },
    )

    def search(full_name, *args, **kwargs):
        asked.append(full_name)
        return None

    def pr_search(full_name, *args, **kwargs):
        pr_asked.append(full_name)
        return None

    monkeypatch.setattr("tools.upstream.find_report", search)
    monkeypatch.setattr("tools.upstream.find_fix_pr", pr_search)
    look_up("a/one", "setup_scanner", current_version=NOW, token="x")
    assert asked == ["a/one-renamed"]
    assert pr_asked == ["a/one-renamed"]


def test_a_report_transferred_onto_the_same_number_is_not_kept(monkeypatch):
    """A transfer takes the destination's next free number, which is the one
    asked for often enough that the number cannot tell a transfer from a
    rename. Where the answer came from can."""
    _search_found_nothing(
        monkeypatch,
        _still_served(
            number=41,
            repository_url="https://api.github.com/repos/c/elsewhere",
            html_url="https://github.com/c/elsewhere/issues/41",
        ),
    )
    facts = _look_up()
    assert "report" not in facts


def test_a_report_that_is_gone_is_not_carried_forward(monkeypatch):
    """Deleted, transferred, or moved behind a login. Checking the title we
    stored would keep publishing the link for as long as the repository has
    findings."""
    _search_found_nothing(monkeypatch, _http_error(404, {}))
    facts = _look_up()
    assert "report" not in facts


def test_a_report_the_gate_now_rejects_is_not_carried_over(monkeypatch):
    """This is the point of the release gate: "Not working on 2021.12" was
    published as a repository's answer to a 2027 removal."""
    _search_found_nothing(
        monkeypatch, {"number": 41, "title": "Not working on 2021.12", "state": "open"}
    )
    facts = _look_up()
    assert "report" not in facts


def test_a_weaker_hit_does_not_displace_the_report_on_file(monkeypatch):
    """The search ranks its own way. When the known report drops out of the ten
    and something scoring lower is in them, taking the answer at face value
    swaps a real report for an unrelated one, and swaps it back next run."""
    _searched(
        monkeypatch,
        _still_served(),
        found={"number": 77, "title": "Deprecated YAML config", "state": "open"},
    )
    facts = _look_up()
    assert facts["report"]["number"] == 41


def test_a_better_hit_is_taken_without_a_second_request(monkeypatch):
    """A tie goes to the report on file, which is what stops the link flipping
    between two issues that score the same, so this one has to beat it."""
    better = {
        "number": 88,
        "title": "setup_scanner removed in 2027.9",
        "state": "open",
    }
    weaker = {"number": 41, "title": "setup_scanner stopped working", "state": "open"}
    _searched(monkeypatch, AssertionError("asked for nothing"), found=better)
    facts = look_up(
        "a/one", "setup_scanner", current_version=NOW, known=weaker, token="x"
    )
    assert facts["report"] == better


def test_a_weak_hit_is_still_better_than_a_report_that_is_gone(monkeypatch):
    weak = {"number": 77, "title": "Deprecated YAML config", "state": "open"}
    _searched(monkeypatch, _http_error(404, {}), found=weak)
    facts = _look_up()
    assert facts["report"] == weak


def test_the_search_and_the_confirmation_read_the_same_title(monkeypatch):
    """Both score the title as it is stored, which is the whole of it. Scoring
    a cut one has them disagreeing about the same issue and the link flipping
    depending on which found it; cutting it in both throws away a report whose
    title names the symbol late."""
    item = {
        "number": 41,
        "html_url": "https://github.com/a/one/issues/41",
        "state": "open",
        "title": "Bug report about the integration " + "x" * 120 + " setup_scanner",
    }

    def api(path, **kwargs):
        return {"items": [item]} if path == "/search/issues" else item

    monkeypatch.setattr("tools.upstream._api", api)
    found = find_report("a/one", "setup_scanner", current_version=NOW, token="x")
    confirmed = confirm_report(
        "a/one", found, "setup_scanner", current_version=NOW, token="x"
    )
    assert found == confirmed
    assert found["title"] == item["title"]


def test_a_repository_with_no_report_on_file_costs_no_second_request(monkeypatch):
    _search_found_nothing(monkeypatch, AssertionError("asked for nothing"))
    assert look_up("a/one", "setup_scanner", current_version=NOW, token="x") == {
        "archived": False,
        "issues_enabled": True,
    }


def test_the_report_on_file_is_the_one_offered_for_confirmation(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    seen = []

    def look(full_name, term, *, known=None, **kwargs):
        seen.append((full_name, known))
        return {"archived": False, "issues_enabled": True}

    monkeypatch.setattr("tools.upstream.look_up", look)
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {"symbol": "setup_scanner", "report": ON_FILE},
        },
        # Found under a term the rule no longer asks for, so it is not a
        # report about this finding and there is nothing to confirm.
        "b/two": {
            "findings": FINDING,
            "upstream": {"symbol": "devices", "report": ON_FILE},
        },
    }
    assert annotate(records, SOON, current_version=NOW) == 2
    assert dict(seen) == {"a/one": ON_FILE, "b/two": None}


def test_a_failed_lookup_keeps_what_the_repository_already_answered(monkeypatch):
    """One timeout should not blank a good fact for a week, and should not say
    the fact was found for the term the failed search used either. The report
    is the exception when the rule has been re-aimed: it was found for the old
    term."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up", _raises_in_lookup(RuntimeError("timeout"))
    )
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {
                "symbol": "setup_scanner",
                "archived": False,
                "issues_enabled": True,
                "report": ON_FILE,
            },
        },
        "b/two": {
            "findings": FINDING,
            "upstream": {
                "symbol": "devices",
                "archived": True,
                "issues_enabled": False,
                "report": ON_FILE,
            },
        },
    }
    assert annotate(records, SOON, current_version=NOW) == 2
    assert records["a/one"]["upstream"]["report"] == ON_FILE
    assert records["a/one"]["upstream"]["issues_enabled"] is True
    assert "report" not in records["b/two"]["upstream"]
    assert records["b/two"]["upstream"]["archived"] is True
    assert records["b/two"]["upstream"]["symbol"] == "devices"


def test_a_search_that_times_out_keeps_the_term_its_report_was_found_under(
    monkeypatch,
):
    """The same rule as the test below, one layer down. A search that fails
    inside ``look_up`` still returns the repository's own facts, so the caller
    sees a lookup that worked and files it under the term the search never ran
    under. That parks the re-aimed search for a week and drops the report on
    file with it."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr("tools.upstream.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "tools.upstream.repo_facts",
        lambda *a, **k: {"archived": False, "issues_enabled": True},
    )
    monkeypatch.setattr(
        "tools.upstream.find_report", _raises_in_lookup(urllib.error.URLError("x"))
    )
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {
                "symbol": "devices",
                "report": ON_FILE,
                "archived": False,
                "issues_enabled": True,
                "checked_utc": "2026-09-10T00:00:00Z",
            },
        }
    }
    assert annotate(records, SOON, current_version=NOW) == 1
    fact = records["a/one"]["upstream"]
    assert fact["symbol"] == "devices"
    assert fact["report"] == ON_FILE


def test_a_timeout_does_not_pass_for_an_answer_under_the_new_term(monkeypatch):
    """A re-aimed rule wants a search under its new term. Recording the term a
    failed search never ran under would hold that search back for a week."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up", _raises_in_lookup(RuntimeError("timeout"))
    )
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {"symbol": "devices", "checked_utc": "2026-09-01T00:00:00Z"},
        }
    }
    assert annotate(records, SOON, current_version=NOW) == 1

    def fake_look_up(full_name, term, **kwargs):
        return {"report": ON_FILE}

    monkeypatch.setattr("tools.upstream.look_up", fake_look_up)
    assert annotate(records, SOON, current_version=NOW) == 1
    assert records["a/one"]["upstream"]["symbol"] == "setup_scanner"
    assert records["a/one"]["upstream"]["report"] == ON_FILE


@pytest.mark.parametrize(
    ("known", "kept"),
    [
        ({"archived": False, "issues_enabled": True}, {}),
        ({"archived": True, "issues_enabled": True}, {"archived": True}),
        ({"archived": False, "issues_enabled": False}, {"issues_enabled": False}),
    ],
)
def test_a_repository_that_is_gone_keeps_what_says_not_to_report_it(
    monkeypatch, known, kept
):
    """404 is the repository saying it is deleted or private, not a blip. Read
    as one, its "already reported" link stays on the board for good, restamped
    as freshly checked every week by the failure itself. Being archived and
    taking no issues outlive the repository, and a card holding either says so
    rather than sending the reader to a search that 404s too."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up", _raises_in_lookup(_http_error(404, {}))
    )
    monkeypatch.setattr("tools.upstream.utc_now_iso", lambda: "2026-09-17T12:00:00Z")
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {
                "symbol": "setup_scanner",
                **known,
                "report": ON_FILE,
                "checked_utc": "2026-01-01T00:00:00Z",
            },
        }
    }
    assert annotate(records, SOON, current_version=NOW) == 1
    assert records["a/one"]["upstream"] == {
        "symbol": "setup_scanner",
        "checked_utc": "2026-09-17T12:00:00Z",
        **kept,
    }


def test_a_failed_lookup_still_costs_the_budget(monkeypatch):
    """Every affected repository is a candidate now, and a repository renamed
    out from under the catalogue 404s. Counting answers instead of requests
    would let one bad run walk the whole 800."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    asked: list[str] = []

    def fail(full_name, term, **kwargs):
        asked.append(full_name)
        raise RuntimeError("404")

    monkeypatch.setattr("tools.upstream.look_up", fail)
    records = {n: {"findings": FINDING} for n in ("a/one", "b/two", "c/three")}
    assert annotate(records, SOON, current_version=NOW, limit=2) == 2
    assert asked == ["a/one", "b/two"]


def test_a_403_with_the_budget_spent_ends_the_run(monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen", _raises(_http_error(403, {"x-ratelimit-remaining": "0"}))
    )
    with pytest.raises(SearchExhausted):
        repo_facts("a/one", token="x")


def test_a_403_from_a_blocked_repository_is_just_that_repository(monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _raises(_http_error(403, {"x-ratelimit-remaining": "4999"})),
    )
    with pytest.raises(urllib.error.HTTPError):
        repo_facts("a/one", token="x")


def test_a_secondary_limit_ends_the_run_even_without_the_headers(monkeypatch):
    """A secondary limit can arrive with no retry-after and a budget that still
    has thousands left on it. It says so in the body."""
    error = _http_error(403, {"x-ratelimit-remaining": "4999"})
    error.read = lambda size=None: (
        b'{"message": "You have exceeded a secondary rate limit."}'
    )
    monkeypatch.setattr("urllib.request.urlopen", _raises(error))
    with pytest.raises(SearchExhausted):
        repo_facts("a/one", token="x")


def test_a_failure_stops_blocking_the_front_of_the_queue(monkeypatch):
    """403 is both "you asked too often" and "this repository is blocked". Read
    as the first, one blocked repository ends the refresh on every run, and it
    sorts to the front of them because its fact never gets a timestamp."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    calls: list[str] = []

    def blocked(full_name, term, **kwargs):
        calls.append(full_name)
        raise _http_error(403, {"x-ratelimit-remaining": "4999"})

    monkeypatch.setattr("tools.upstream.look_up", blocked)
    fact = {"symbol": "setup_scanner", "checked_utc": "2026-01-01T00:00:00Z"}
    records = {
        "a/one": {"findings": FINDING, "upstream": fact},
        "b/two": {"findings": FINDING},
    }
    assert annotate(records, SOON, current_version=NOW) == 2
    assert calls == ["b/two", "a/one"]
    assert records["a/one"]["upstream"]["checked_utc"] > "2026-01-01T00:00:00Z"
    # The one that never had a fact is the one that would block: it sorts
    # first, so a failure that recorded nothing would put it there forever.
    assert records["b/two"]["upstream"] == {
        "symbol": "setup_scanner",
        "checked_utc": records["b/two"]["upstream"]["checked_utc"],
    }
    assert annotate(records, SOON, current_version=NOW) == 0
    assert calls[2:] == [], "the attempt counted, so both wait their turn"


def test_a_spent_rate_limit_still_ends_the_run(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    calls: list[str] = []

    def limited(full_name, term, **kwargs):
        calls.append(full_name)
        raise SearchExhausted("search: HTTP 403")

    monkeypatch.setattr("tools.upstream.look_up", limited)
    records = {n: {"findings": FINDING} for n in ("a/one", "b/two")}
    assert annotate(records, SOON, current_version=NOW) == 1
    assert calls == ["a/one"]


def _issues_turned_off(monkeypatch, issue):
    """The same repository with its issue tracker off, so nothing searches."""
    _repository(monkeypatch, issue, issues_enabled=False, search=_never_called)


def test_a_report_still_served_survives_issues_being_turned_off(monkeypatch):
    """Whether the issue is still readable is GitHub's answer to give, not
    ours to assume from the flag. Dropping the link on the flag alone turns
    "already reported, here it is" into "there is nowhere to report it"."""
    _issues_turned_off(
        monkeypatch,
        _still_served(),
    )
    facts = _look_up()
    assert facts["report"]["number"] == 41
    assert facts["issues_enabled"] is False


def test_a_report_hidden_with_the_issue_tracker_is_dropped(monkeypatch):
    """410 is what the API answers for an issue on a repository that has
    turned them off, so this settles itself."""
    _issues_turned_off(monkeypatch, _http_error(410, {}))
    facts = _look_up()
    assert "report" not in facts


def test_a_failed_lookup_is_saved_like_any_other(monkeypatch):
    """It writes checked_utc, which is what stops the repository leading every
    run's queue. Losing that to a cancelled job costs the whole point of it."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up", _raises_in_lookup(RuntimeError("timeout"))
    )
    saves: list[int] = []
    records = {f"a/{n:03d}": {"findings": FINDING} for n in range(60)}
    assert (
        annotate(
            records,
            SOON,
            current_version=NOW,
            checkpoint=lambda: saves.append(
                sum(1 for r in records.values() if r.get("upstream"))
            ),
        )
        == 60
    )
    assert saves == [25, 50]


def test_an_archived_repository_does_not_keep_republishing_its_report(monkeypatch):
    """Nothing searched, so there is nothing to have missed the report."""
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(
        "tools.upstream.look_up",
        lambda *a, **k: {"archived": True, "issues_enabled": True},
    )
    records = {
        "a/one": {
            "findings": FINDING,
            "upstream": {
                "symbol": "setup_scanner",
                "report": {"number": 41, "title": "setup_scanner is deprecated"},
            },
        }
    }
    assert annotate(records, SOON, current_version=NOW) == 1
    assert "report" not in records["a/one"]["upstream"]


@pytest.mark.parametrize(
    "rule,expected",
    [
        ({"symbol": "DeviceRegistry.devices", "search": "device_registry.devices"},
         "device_registry.devices"),
        ({"symbol": "DeviceRegistry.async_get_device"}, "async_get_device"),
        ({"symbol": "DeviceRegistry.devices", "search": ""}, "devices"),
        ({}, ""),
    ],
)
def test_the_search_term_is_the_override_or_the_reduced_symbol(rule, expected):
    assert rule_search_term(rule) == expected


def test_footnote_dismissal_naming_another_symbol_does_not_beat_real_report(monkeypatch):
    """#136: #2427 mentioning CONCENTRATION_* in an 'already fixed' footnote must not beat #2308."""
    wrong_issue = {
        "number": 2427,
        "html_url": "https://github.com/greghesp/ha-bambulab/issues/2427",
        "state": "closed",
        "title": '[Bug] Deprecated DeviceInfo["via_device_id"] assignment in coordinator.py (breaks in HA 2027.12)',
        "body": (
            'DeviceInfo["via_device_id"] warning.\n'
            "The CONCENTRATION_MICROGRAMS_PER_CUBIC_METER warning from the same log is already fixed by #2309."
        ),
    }
    right_issue = {
        "number": 2308,
        "html_url": "https://github.com/greghesp/ha-bambulab/issues/2308",
        "state": "closed",
        "title": "[Bug] Deprecated PM2.5 concentration constant warns on Home Assistant startup",
        "body": (
            "Loading the integration emits a deprecation warning because definitions.py imports "
            "CONCENTRATION_MICROGRAMS_PER_CUBIC_METER unconditionally.\n"
            "The deprecated constant CONCENTRATION_MICROGRAMS_PER_CUBIC_METER was used from bambu_lab."
        ),
    }
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [wrong_issue, right_issue]},
    )
    found = find_report(
        "greghesp/ha-bambulab",
        "CONCENTRATION_MICROGRAMS_PER_CUBIC_METER",
        current_version=NOW,
        token="x",
    )
    assert found is not None
    assert found["number"] == 2308

    # Dismissed footnote alone returns None instead of linking an unrelated issue.
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [wrong_issue]},
    )
    assert (
        find_report(
            "greghesp/ha-bambulab",
            "CONCENTRATION_MICROGRAMS_PER_CUBIC_METER",
            current_version=NOW,
            token="x",
        )
        is None
    )

    # Even if wrong_issue is open and has no dismissal sentence, right_issue wins
    # because wrong_issue's title names a different symbol.
    open_wrong = {
        **wrong_issue,
        "state": "open",
        "body": "Mentions CONCENTRATION_MICROGRAMS_PER_CUBIC_METER in passing.",
    }
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [open_wrong, right_issue]},
    )
    found_sym = find_report(
        "greghesp/ha-bambulab",
        "CONCENTRATION_MICROGRAMS_PER_CUBIC_METER",
        current_version=NOW,
        token="x",
    )
    assert found_sym is not None
    assert found_sym["number"] == 2308


def test_term_matching_respects_identifier_boundaries_and_uppercase_constants():
    assert relevance("breaks HA (async_get_devices does not exist)", "async_get_device", current_version="2027.1") == 0
    assert relevance("deprecated device_registry.async_get_device()", "async_get_device", current_version="2027.1") == 3
    assert relevance("deprecated via_device_id in DeviceInfo", "via_device", current_version="2027.1") == 1
    assert relevance("undefined-local-with-nested-import-star-usage", "UNDEFINED", current_version="2027.1") == 0
    assert relevance("UNDEFINED constant deprecated", "UNDEFINED", current_version="2027.1") == 3


def test_comment_only_hits_absent_from_title_and_body_are_rejected(monkeypatch):
    comment_only = {
        "number": 213,
        "repository_url": "https://api.github.com/repos/a/one",
        "html_url": "https://github.com/a/one/issues/213",
        "state": "open",
        "title": "Home Assistant 2027.8 API changes",
        "body": "Updating config flow and coordinator for 2027.8.",
        "reactions": {"total_count": 0},
    }
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [comment_only]} if path == "/search/issues" else comment_only,
    )
    assert find_report("a/one", "async_get_device", current_version="2027.1", token="x") is None
    assert (
        confirm_report(
            "a/one",
            {"number": 213, "title": comment_only["title"], "state": "open"},
            "async_get_device",
            current_version="2027.1",
            token="x",
        )
        is None
    )

    pr_comment_only = {**comment_only, "pull_request": {"merged_at": None}}
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [pr_comment_only]} if path == "/search/issues" else pr_comment_only,
    )
    assert find_fix_pr("a/one", "async_get_device", current_version="2027.1", token="x") is None
    assert (
        confirm_fix_pr(
            "a/one",
            {"number": 213, "title": pr_comment_only["title"], "state": "open"},
            "async_get_device",
            current_version="2027.1",
            token="x",
        )
        is None
    )


def test_tightened_deprecation_words_and_expired_or_empty_signal_rejection(monkeypatch):
    assert not DEPRECATION_WORDS.search("All pet devices are removed on every startup")
    assert not DEPRECATION_WORDS.search("Removed duplicate comment")
    assert DEPRECATION_WORDS.search("async_get_device will be removed in 2027.8")

    assert _is_expired_deprecation("stops working in 2025.12.0", "2027.1") is True
    assert _is_expired_deprecation("removed in Core 2025.5", "2027.1") is True
    assert _is_expired_deprecation("removed in 2025.12 and 2027.8", "2027.1") is False

    items = [
        {
            "number": 30,
            "html_url": "https://github.com/a/one/issues/30",
            "state": "closed",
            "title": '"via_device" will stop working in 2025.12.0',
            "body": "Custom integration calls async_get_or_create referencing a non existing via_device.",
        },
        {
            "number": 100,
            "html_url": "https://github.com/a/one/issues/100",
            "state": "open",
            "title": "Climate 'current_temperature' polling is broken",
            "body": "After updating to HA 2025.11 the sensor stopped polling.",
        },
    ]
    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": items})
    assert find_report("a/one", "via_device", current_version="2027.1", token="x") is None
    assert find_report("a/one", "current_temperature", current_version="2027.1", token="x") is None


@pytest.mark.parametrize(
    "title,term",
    [
        ("HA 2026.10 deprecation warning: DeviceEntry.config_entries", "async_get_device"),
        ('Deprecated "cached_property" alias removed in Core 2025.5', "ATTR_CONNECTIONS"),
        ("TypeError: _async_device_as_dict() missing argument", "async_get_device"),
        ("Deprecated VacuumEntityFeature.BATTERY usage", "battery_level"),
        ("[BUG] Deprecation warning: writes deprecated _attr_temperature_unit", "current_temperature"),
        ("[Bug] Deprecated constant CONN_CLASS_LOCAL_PUSH was used", "CONN_CLASS_CLOUD_POLL"),
    ],
)
def test_issues_naming_other_symbols_in_title_are_rejected_even_alone(monkeypatch, title, term):
    item = {
        "number": 69,
        "repository_url": "https://api.github.com/repos/a/one",
        "html_url": "https://github.com/a/one/issues/69",
        "state": "open",
        "title": title,
        "body": f"Log also mentions deprecated {term} scheduled for 2027.8.",
        "reactions": {"total_count": 0},
    }
    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [item]} if path == "/search/issues" else item,
    )
    assert find_report("a/one", term, current_version="2027.1", token="x") is None
    assert (
        confirm_report(
            "a/one",
            {"number": 69, "title": title, "state": "open"},
            term,
            current_version="2027.1",
            token="x",
        )
        is None
    )


def test_same_symbol_family_and_pr_replacement_titles_are_allowed(monkeypatch):
    assert _title_has_other_symbol("Replace CONCENTRATION_PARTS_PER_* with UnitOfRatio", "CONCENTRATION_PARTS_PER_BILLION") is False
    assert _title_has_other_symbol("Deprecated _attr_temperature_unit", "temperature_unit") is False
    assert _title_has_other_symbol("Deprecated DeviceRegistry.devices usage", "device_registry.devices") is False

    pr_item = {
        "number": 41,
        "html_url": "https://github.com/a/one/pull/41",
        "state": "closed",
        "merged_at": "2026-11-01T00:00:00Z",
        "title": "Use UnitOfDensity instead of deprecated constant",
        "body": "Replaces deprecated CONCENTRATION_MICROGRAMS_PER_CUBIC_METER (removed in 2027.8).",
    }
    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": [pr_item]})
    found = find_fix_pr(
        "a/one",
        "CONCENTRATION_MICROGRAMS_PER_CUBIC_METER",
        current_version="2027.1",
        token="x",
    )
    assert found is not None
    assert found["number"] == 41


def test_closed_unmerged_bot_and_via_device_id_prs_are_rejected(monkeypatch):
    closed_unmerged = {
        "number": 10,
        "repository_url": "https://api.github.com/repos/a/one",
        "html_url": "https://github.com/a/one/pull/10",
        "state": "closed",
        "merged_at": None,
        "title": "Stop calling deprecated async_get_device",
        "body": "Fixes async_get_device deprecation for 2027.8.",
    }
    bot_pr = {
        "number": 21,
        "html_url": "https://github.com/a/one/pull/21",
        "state": "closed",
        "merged_at": "2026-11-01T00:00:00Z",
        "title": "chore(main): release 3.0.0",
        "body": "Fix deprecated UNDEFINED constant (2027.8).",
    }
    sync_pr = {
        "number": 126,
        "html_url": "https://github.com/a/one/pull/126",
        "state": "closed",
        "merged_at": "2026-11-01T00:00:00Z",
        "title": "chore: Sync dev to beta",
        "body": "Fix deprecated async_get_device in 2027.8.",
    }
    via_device_id_pr = {
        "number": 25,
        "html_url": "https://github.com/a/one/pull/25",
        "state": "closed",
        "merged_at": "2026-11-01T00:00:00Z",
        "title": "Link the stations to their massif by device id",
        "body": (
            "The `via_device` of `DeviceInfo` is deprecated (removed in HA 2027.8). "
            "The stations are now linked with `async_update_device(via_device_id=...)`."
        ),
    }
    multiline_via_id_pr = {
        "number": 529,
        "html_url": "https://github.com/a/one/pull/529",
        "state": "closed",
        "merged_at": "2026-11-01T00:00:00Z",
        "title": "vNext: group VRF sub-units under a gateway device",
        "body": (
            "The link is set with `async_update_device(via_device_id=...)`.\n"
            "`async_update_device` has `via_device_id` in both. "
            "Setup reconciles instead of deleting. That line is removed."
        ),
    }

    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [closed_unmerged]} if path == "/search/issues" else closed_unmerged,
    )
    assert find_fix_pr("a/one", "async_get_device", current_version="2027.1", token="x") is None
    assert (
        confirm_fix_pr(
            "a/one",
            {"number": 10, "title": closed_unmerged["title"], "state": "open"},
            "async_get_device",
            current_version="2027.1",
            token="x",
        )
        is None
    )

    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": [bot_pr]})
    assert find_fix_pr("a/one", "UNDEFINED", current_version="2027.1", token="x") is None

    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": [sync_pr]})
    assert find_fix_pr("a/one", "async_get_device", current_version="2027.1", token="x") is None

    monkeypatch.setattr(
        "tools.upstream._api",
        lambda path, **kwargs: {"items": [via_device_id_pr, multiline_via_id_pr]},
    )
    assert find_fix_pr("a/one", "async_update_device", current_version="2027.1", token="x") is None

    feat_fix_pr = {
        "number": 253,
        "html_url": "https://github.com/a/one/pull/253",
        "state": "closed",
        "merged_at": "2026-11-01T00:00:00Z",
        "title": "feat: device hierarchy and improvements",
        "body": "- Fix deprecated `async_get_device` call for HA 2027.8.",
    }
    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": [feat_fix_pr]})
    kept_pr = find_fix_pr("a/one", "async_get_device", current_version="2027.1", token="x")
    assert kept_pr is not None
    assert kept_pr["number"] == 253


def test_expanded_dismissals_feature_titles_and_late_footnotes_rejected(monkeypatch):
    cases = [
        (
            "sensor.py throws AttributeError",
            "Stack trace...\n剩余的 via_device 弃用 WARNING 与本问题无关",
            "via_device",
        ),
        (
            "Setpoint moves by 0.5 C",
            "Bug details.\n**Unrelated, for later:** HA warns that via_device is deprecated in 2027.8.",
            "via_device",
        ),
        (
            "Support RGB color for lights",
            "Feature request. Also figured I'd pass it along: via_device deprecated in 2027.8.",
            "via_device",
        ),
        (
            "[Feature]: Add Voice Remote as sub-device",
            "Proposing to add via_device deprecation support for 2027.8.",
            "via_device",
        ),
        (
            "Entities become unavailable after bridge restart",
            ("x" * 1200) + "\nAlso HA warns via_device is deprecated and stops working in 2027.8.",
            "via_device",
        ),
    ]
    for idx, (title, body, term) in enumerate(cases, start=1):
        item = {
            "number": idx,
            "html_url": f"https://github.com/a/one/issues/{idx}",
            "state": "open",
            "title": title,
            "body": body,
        }
        monkeypatch.setattr("tools.upstream._api", lambda path, _it=item, **kw: {"items": [_it]})
        assert find_report("a/one", term, current_version="2027.1", token="x") is None


def test_resolve_candidate_drops_stale_tied_report_and_compares_full_scores(monkeypatch):
    stale_bad = {
        "number": 479,
        "repository_url": "https://api.github.com/repos/a/one",
        "html_url": "https://github.com/a/one/issues/479",
        "state": "closed",
        "title": "[Bug] Deprecated constant CONN_CLASS_LOCAL_PUSH was used. Will be removed in 2027.5.",
        "body": "Log mentions CONN_CLASS_CLOUD_POLL.",
        "reactions": {"total_count": 0},
    }
    clean_match = {
        "number": 487,
        "repository_url": "https://api.github.com/repos/a/one",
        "html_url": "https://github.com/a/one/issues/487",
        "state": "closed",
        "title": "Remove deprecated Home Assistant constants for 2027.5",
        "body": "Fixes CONN_CLASS_CLOUD_POLL deprecation.",
        "reactions": {"total_count": 0},
    }
    monkeypatch.setattr("tools.upstream.time.sleep", lambda _s: None)

    def make_api(search_item: dict, issue_number: int, issue_payload: dict):
        def _fake(path, *, token, params=None):
            if path == "/repos/a/one":
                return {"archived": False, "has_issues": True, "full_name": "a/one"}
            if path == "/search/issues":
                return {"items": [search_item] if "is:issue" in params["q"] else []}
            if path == f"/repos/a/one/issues/{issue_number}":
                return issue_payload
            raise AssertionError(path)

        return _fake

    monkeypatch.setattr("tools.upstream._api", make_api(clean_match, 479, stale_bad))
    facts = look_up(
        "a/one",
        "CONN_CLASS_CLOUD_POLL",
        current_version="2027.1",
        known={"number": 479, "state": "closed", "title": stale_bad["title"]},
        token="x",
    )
    assert facts["report"]["number"] == 487

    # Two valid tied reports: candidate with more non-dismissed body mentions beats known.
    known_valid = {
        "number": 10,
        "repository_url": "https://api.github.com/repos/a/one",
        "html_url": "https://github.com/a/one/issues/10",
        "state": "open",
        "title": "Home Assistant 2027.8 deprecation warnings",
        "body": "Notice about via_device.",
        "reactions": {"total_count": 1},
    }
    better_tied = {
        "number": 11,
        "repository_url": "https://api.github.com/repos/a/one",
        "html_url": "https://github.com/a/one/issues/11",
        "state": "open",
        "title": "Home Assistant 2027.8 API changes",
        "body": "via_device warning 1.\nvia_device warning 2.\nvia_device warning 3.",
        "reactions": {"total_count": 1},
    }

    monkeypatch.setattr("tools.upstream._api", make_api(better_tied, 10, known_valid))
    facts_tie = look_up(
        "a/one",
        "via_device",
        current_version="2027.1",
        known={"number": 10, "state": "open", "title": known_valid["title"]},
        token="x",
    )
    assert facts_tie["report"]["number"] == 11


def test_confirmed_fix_pr_is_kept_when_upstream_still_applies(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    asked: list[str] = []

    def fake_look_up(full_name, term, **kwargs):
        asked.append(term)
        return {"archived": False, "issues_enabled": True}

    monkeypatch.setattr("tools.upstream.look_up", fake_look_up)
    records = {
        "a/one": {
            "findings": [
                {"rule_id": "later", "breaks_in": "2027.9"},
                {"rule_id": "sooner", "breaks_in": "2027.4"},
            ],
            "upstream": {
                "symbol": "async_get_device",
                "checked_utc": "2026-01-01T00:00:00Z",
                "fix_pr": {
                    "number": 50,
                    "url": "https://github.com/a/one/pull/50",
                    "state": "closed",
                    "merged_at": "2026-10-01T00:00:00Z",
                    "title": "Replace async_get_device",
                },
            },
        }
    }
    rules = {
        "later": {"symbol": "DeviceRegistry.async_get_device"},
        "sooner": {"symbol": "setup_scanner"},
    }
    assert annotate(records, rules, current_version=NOW) == 1
    assert asked == ["async_get_device"]


def test_pr_replacement_context_without_deprecation_word_and_for_later_dismissal(
    monkeypatch,
):
    migrate_pr = {
        "number": 88,
        "html_url": "https://github.com/a/one/pull/88",
        "state": "closed",
        "merged_at": "2026-11-01T00:00:00Z",
        "title": "Migrate get_astral_location",
        "body": "Uses get_astral_observer instead of get_astral_location.",
    }
    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": [migrate_pr]})
    found_pr = find_fix_pr(
        "a/one", "get_astral_location", current_version="2027.1", token="x"
    )
    assert found_pr is not None
    assert found_pr["number"] == 88

    # Without replacement/deprecation cues near the term, a PR with no deprecation signal stays rejected.
    unrelated_pr = {
        **migrate_pr,
        "number": 89,
        "body": "Refactors get_astral_location helper.",
    }
    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": [unrelated_pr]})
    assert find_fix_pr("a/one", "get_astral_location", current_version="2027.1", token="x") is None

    # "for later HA releases" is not a dismissal, while "**Unrelated, for later:**" and "Note for later:" still are.
    valid_issue = {
        "number": 90,
        "html_url": "https://github.com/a/one/issues/90",
        "state": "open",
        "title": "Update integration compatibility",
        "body": "Fix deprecated via_device usage for later HA releases (removed in 2027.8).",
    }
    monkeypatch.setattr("tools.upstream._api", lambda path, **kwargs: {"items": [valid_issue]})
    found_issue = find_report("a/one", "via_device", current_version="2027.1", token="x")
    assert found_issue is not None
    assert found_issue["number"] == 90

    for idx, dismissed_body in enumerate(
        (
            "Bug details.\n**Unrelated, for later:** HA warns that via_device is deprecated in 2027.8.",
            "Bug details.\nNote for later: HA warns that via_device is deprecated in 2027.8.",
        ),
        start=91,
    ):
        dismissed_issue = {
            "number": idx,
            "html_url": f"https://github.com/a/one/issues/{idx}",
            "state": "open",
            "title": "Unrelated bug report",
            "body": dismissed_body,
        }
        monkeypatch.setattr(
            "tools.upstream._api",
            lambda path, _it=dismissed_issue, **kwargs: {"items": [_it]},
        )
        assert find_report("a/one", "via_device", current_version="2027.1", token="x") is None

