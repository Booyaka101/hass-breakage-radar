"""Looks up what an integration's own repository already says about a finding.

A user told "this breaks" needs to know whether it is already reported before
doing anything. Asking every user's Home Assistant to search GitHub would need
a token from each of them and would hit the 30 requests per minute search
limit immediately, so the crawler does it once and publishes the answer.

Only reports that look like they are about the deprecation are returned. A
search for the symbol also matches tracebacks pasted into unrelated bug
reports, and linking someone to "Bug: everything is unavailable" as though it
were the report would be worse than saying nothing.
"""

from __future__ import annotations

import functools
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

from tools.common import LOGGER, utc_now_iso
from tools.rules_engine import parse_version, rule_search_term

API = "https://api.github.com"

#: The search API allows 30 requests a minute, authenticated or not.
SEARCH_INTERVAL = 2.1

#: Words that suggest an issue is about a scheduled removal.
DEPRECATION_WORDS = re.compile(
    r"deprecat|устаревш|breaking\s+change|stops?\s+working"
    r"|scheduled\s+(?:for\s+)?removal|(?:will\s+be|is)\s+removed"
    r"|removed\s+(?:in|from)\b|removed\s+on\s+(?:(?:home\s*assistant|ha|core)\b|20\d\d\.\d+)"
    r"|removal\s+(?:in|on)\b",
    re.I,
)

#: A core release named in a title, which is how a lot of these reports are
#: worded. Only a release core has not shipped yet counts: a title naming one
#: users are already running is a bug in that release, not an answer to a
#: removal still in the future.
RELEASE_MENTION = re.compile(r"\b20\d\d\.\d+\b")

#: Explicit removal release phrases so old 2024-2025 warnings are rejected.
_EXPLICIT_REMOVAL_RELEASE = re.compile(
    r"(?:removed|stops?\s+working)\s+(?:in|from|on)\s+"
    r"(?:(?:home\s*assistant|ha|core)\s+)*(20\d\d\.\d+)",
    re.I,
)

#: Title cues indicating a compatibility/migration issue even without the symbol name.
_GENERIC_COMPAT_TITLE_RE = re.compile(
    r"deprecat|warning|warn|устаревш|предупрежден|native_|migrate|compat|api\s+change"
    r"|core\s+logs?|ha\s+20\d\d\.\d+|home\s+assistant\s+20\d\d\.\d+|20\d\d\.\d+\+"
    r"|stop\s+using\b|use\s+\S+\s+instead\b|replace\s+.*\b(?:with|instead)\b",
    re.I,
)

#: Bot, release-please, and branch-sync PR titles that only list changelogs.
_BOT_OR_RELEASE_PR_RE = re.compile(
    r"^(?:chore\((?:deps(?:-dev)?|release|main)\)|build\(deps\)|bump\s+.+\s+from\s+"
    r"|chore:\s*.*sync\s+\S+\s+to\s+\S+)",
    re.I,
)

#: Feature-request / feat prefixes that rarely represent a deprecation report.
_FEATURE_TITLE_RE = re.compile(
    r"^(?:\[?feature\]?:?|feat(?:\([^)]+\))?:|support\s+)",
    re.I,
)

#: Replacement cues accepted near a symbol in a PR body fallback.
_PR_REPLACEMENT_WORDS = re.compile(
    r"\b(?:instead\s+of|replaces?|legacy|old\s+api)\b",
    re.I,
)

#: Maximum number of search items inspected in body fallback, and max chars per body.
BODY_FALLBACK_LIMIT = 5
BODY_FALLBACK_CHARS = 4000

#: Maximum offset in body for a rel == 0 issue match without generic compat cues.
_LATE_FOOTNOTE_MAX_OFFSET = 1000

#: Window around a PR body match checked for local deprecation/replacement cues.
_PR_CONTEXT_WINDOW = 250

#: Explicit code-symbol patterns in a title so a report naming another API does
#: not tie with a report whose body directly describes the searched symbol.
_OTHER_SYMBOL_RE = re.compile(
    r"`[^`]+`|\b[A-Za-z_][A-Za-z0-9_]*\[['\"][^'\"]+['\"]\]"
    r"|\"[a-z_][a-z0-9_]{3,}\""
    r"|\b[A-Z]{2,}_(?:[A-Z0-9_]*\*|[A-Z0-9_]+\b)"
    r"|\b_?[a-z]+_[a-z0-9_]+\(\)"
    r"|\basync_[a-z0-9_]+\b|\b_attr_[a-z0-9_]+\b"
    r"|\b[A-Z][A-Za-z0-9]+\.[A-Za-z_][A-Za-z0-9_]*\b"
    r"|\b(?:via_device|via_device_id|temperature_unit|current_temperature"
    r"|target_temperature|config_entries|primary_config_entry"
    r"|battery_level|location_name|setup_scanner)\b"
)

#: Paragraph-level exclusion cues (e.g. a "Not in this PR" section).
_SECTION_DISMISSAL_RE = re.compile(
    r"(?:^|\n)#+\s*not\s+in\s+this\s+pr\b|need\s+a\s+compatible\s+change\s+of\s+their\s+own",
    re.I,
)

#: Phrases indicating a body mentions the searched symbol only to exclude it.
_DISMISSAL_RE = re.compile(
    r"\b(?:already\s+fixed|fixed\s+(?:by|in)|separate\s+(?:issue|pr|fix)"
    r"|own\s+pull\s+request|unrelated(?:\s+to|\b[,:])|not\s+about|not\s+related"
    r"|don['’]?t\s+believe\s+it['’]?s\s+related|for\s+later(?=\s*(?:$|[.,:;!?*)\]\r\n-]))"
    r"|figured\s+i['’]?d\s+pass\s+it\s+along|the\s+only\s+other\b"
    r"|need\s+a\s+compatible\s+change\s+of\s+their\s+own"
    r"|also\s+occurred\s+on\s+the\s+original\s+head"
    r"|none\s+from\s+the\s+integration|not\s+the\s+deprecated)\b"
    r"|与本问题无关|无关",
    re.I,
)

#: Per-lookup store of full search/confirmation score tuples for tie resolution.
_ACTIVE_SCORES: ContextVar[dict[tuple[bool, int], tuple[Any, ...]] | None] = (
    ContextVar("upstream_active_scores", default=None)
)

#: GitHub's own cap on an issue title, so a fact stores the whole of one. A
#: shorter cut here is a cut in what the relevance score reads, and an issue
#: that names the symbol late in a long title is a report, not a near miss.
TITLE_LIMIT = 256

#: How long a recorded fact is trusted before the repository is asked again.
#: An issue gets closed, renamed, or opened after the crawl last looked.
FACT_MAX_AGE_DAYS = 7

#: How many repositories one run asks about. At SEARCH_INTERVAL apart this is
#: about a quarter of an hour of the crawl job's ninety minutes, and up to three
#: REST calls each against the token's hourly budget.
LOOKUP_LIMIT = 400


class SearchExhausted(RuntimeError):
    """The search rate limit is spent; stop looking things up this run."""


def _token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def _throttled(err: urllib.error.HTTPError) -> bool:
    """Whether a 403 is the API saying "later" rather than "not this one".

    GitHub answers 403 both for a spent budget and for a repository it has
    blocked. The headers say which on a primary limit; a secondary one can
    arrive with neither header, and says so in the body instead.
    """
    if err.headers.get("retry-after") is not None:
        return True
    if err.headers.get("x-ratelimit-remaining") == "0":
        return True
    try:
        return "rate limit" in err.read(2000).decode("utf-8", "replace").lower()
    except OSError:
        return False


def _api(path: str, *, token: str, params: dict[str, str] | None = None) -> Any:
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "breakage-radar",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        # Treating a blocked repository as a spent budget ends the refresh on
        # every run from then on, so the two 403s are told apart.
        if err.code == 429 or (err.code == 403 and _throttled(err)):
            raise SearchExhausted(f"{path}: HTTP {err.code}") from err
        raise


@functools.lru_cache(maxsize=256)
def _term_pattern(term: str) -> re.Pattern[str]:
    """Compiled boundary-aware pattern for matching ``term`` as an identifier."""
    flags = (
        0
        if (term.isupper() and "_" not in term and any(c.isalpha() for c in term))
        else re.I
    )
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])", flags)


def _contains_term(text: str, term: str) -> bool:
    """Whether ``text`` contains ``term`` at identifier boundaries."""
    return bool(term and text and _term_pattern(term).search(text))


def _has_future_release(text: str, current_version: str) -> bool:
    """Whether ``text`` mentions any Core release >= ``current_version``."""
    current = parse_version(current_version)
    return any(parse_version(rel) >= current for rel in RELEASE_MENTION.findall(text))


def _is_expired_deprecation(text: str, current_version: str) -> bool:
    """Whether ``text`` only cites removal in releases older than ``current_version``."""
    if _has_future_release(text, current_version):
        return False
    explicit = _EXPLICIT_REMOVAL_RELEASE.findall(text)
    if not explicit:
        return False
    current = parse_version(current_version)
    return all(parse_version(ver) < current for ver in explicit)


def _has_deprecation_signal(text: str, current_version: str) -> bool:
    """Whether ``text`` has a deprecation phrase or future Core release mention."""
    return bool(
        DEPRECATION_WORDS.search(text) or _has_future_release(text, current_version)
    )


def _same_symbol_family(tok: str, term: str) -> bool:
    """Whether a title symbol token belongs to the same API family as ``term``."""
    tok_l = tok.lower()
    term_l = term.lower()
    if tok_l == term_l:
        return True
    if "*" in tok_l:
        prefix = tok_l.split("*", 1)[0]
        if prefix and term_l.startswith(prefix):
            return True
    if tok_l.removeprefix("_attr_") == term_l.removeprefix("_attr_"):
        return True
    return "." in term_l and tok_l.replace("_", "") == term_l.replace("_", "")


def _title_has_other_symbol(title: str, term: str) -> bool:
    """Whether ``title`` omits ``term`` and explicitly names a different symbol."""
    if _contains_term(title, term):
        return False
    for match in _OTHER_SYMBOL_RE.finditer(title):
        token = match.group(0).strip('`"').rstrip("()")
        if not _same_symbol_family(token, term):
            return True
    return False


def _body_chunk_stats(body: str, term: str) -> tuple[int, int]:
    """Return ``(not_dismissed, non_dismissed_mentions)`` for ``body``."""
    if not term or not body:
        return (1, 0)
    pat = _term_pattern(term)
    if not pat.search(body):
        return (1, 0)
    non_dismissed: list[str] = []
    matched_any = False
    for paragraph in re.split(r"\r?\n\s*\r?\n", body):
        if not pat.search(paragraph):
            continue
        if _SECTION_DISMISSAL_RE.search(paragraph):
            matched_any = True
            continue
        chunks = re.split(r"(?:\r?\n|(?<=[.!?])\s+)", paragraph)
        for chunk in chunks:
            if not pat.search(chunk):
                continue
            matched_any = True
            if not _DISMISSAL_RE.search(chunk):
                non_dismissed.append(chunk)
    not_dismissed = 0 if matched_any and not non_dismissed else 1
    return (not_dismissed, min(len(non_dismissed), 5))


def _has_local_deprecation_context(
    body_head: str, term: str, *, current_version: str
) -> bool:
    """Whether a PR body places deprecation/replacement cues near ``term``."""
    pat = _term_pattern(term)
    is_async_update_device = term.lower() == "async_update_device"
    for match in pat.finditer(body_head):
        # Calling async_update_device(via_device_id=...) fixes via_device, not async_update_device.
        if re.match(r"\s*\(\s*via_device_id\b", body_head[match.end() :], re.I):
            continue
        if is_async_update_device:
            line_start = body_head.rfind("\n", 0, match.start()) + 1
            line_end = body_head.find("\n", match.end())
            line = body_head[line_start : len(body_head) if line_end == -1 else line_end]
            if "via_device_id" in line and "remove_config_entry_id" not in line:
                continue
        window = body_head[
            max(0, match.start() - _PR_CONTEXT_WINDOW) : match.end() + _PR_CONTEXT_WINDOW
        ]
        if _has_deprecation_signal(window, current_version) or _PR_REPLACEMENT_WORDS.search(
            window
        ):
            return True
    return False


def relevance(title: str, term: str, *, current_version: str) -> int:
    """How much an issue title looks like it is about this deprecation.

    ``current_version`` is the oldest release that has not shipped, so a title
    naming it is about something nobody is running yet. Ranking against dev
    instead reads a release still in RC as already out.
    """
    score = 0
    if _contains_term(title, term):
        score += 2
    if DEPRECATION_WORDS.search(title):
        score += 1
    elif _has_future_release(title, current_version):
        score += 1
    return score


def _body_relevance(item: dict[str, Any], term: str, *, current_version: str) -> int:
    """Fallback relevance check against an issue or PR body.

    Requires both the searched symbol and an explicit deprecation or future
    release signal so unrelated bug reports containing tracebacks stay rejected.
    """
    if not term:
        return 0
    body = (item.get("body") or "")[:BODY_FALLBACK_CHARS]
    if not _contains_term(body, term):
        return 0
    combined = f"{item.get('title') or ''}\n{body}"
    return 1 if _has_deprecation_signal(combined, current_version) else 0


def _report(item: dict[str, Any]) -> dict[str, Any]:
    """The part of an issue the board and a Repairs notice show."""
    reason = item.get("state_reason")
    return {
        "number": item.get("number"),
        "url": item.get("html_url", ""),
        "state": item.get("state", ""),
        "title": (item.get("title") or "")[:TITLE_LIMIT],
        "reactions": (item.get("reactions") or {}).get("total_count", 0),
        **({"state_reason": reason} if item.get("state") == "closed" and isinstance(reason, str) else {}),
    }


def _fix_pr(item: dict[str, Any]) -> dict[str, Any]:
    """The part of a pull request the board and integration surface."""
    pr_meta = item.get("pull_request")
    merged_at = item.get("merged_at") or (
        pr_meta.get("merged_at") if isinstance(pr_meta, dict) else None
    )
    return {
        "number": item.get("number"),
        "url": item.get("html_url", ""),
        "state": item.get("state", ""),
        "merged_at": merged_at or None,
        "title": (item.get("title") or "")[:TITLE_LIMIT],
    }


def _rank(
    report: dict[str, Any] | None, term: str, *, current_version: str
) -> tuple[int, bool]:
    """How much this one looks like the report, or nothing at all.

    Over the title as :func:`_report` stores it, which is the whole one, so a
    hit and the fact made from it are never scored differently. An open issue
    wins a tie: it is the one worth adding a reaction to.
    """
    if not report:
        return (0, False)
    return (
        relevance(report.get("title", ""), term, current_version=current_version),
        report.get("state") == "open",
    )


def _pr_rank(
    pr: dict[str, Any] | None, term: str, *, current_version: str
) -> tuple[int, bool, bool]:
    """Rank a fix PR candidate, preferring merged and open PRs on ties."""
    if not pr:
        return (0, False, False)
    return (
        relevance(pr.get("title", ""), term, current_version=current_version),
        bool(pr.get("merged_at")),
        pr.get("state") == "open",
    )


def _search_tiebreak(item: dict[str, Any], term: str) -> tuple[int, int, int]:
    """Break ties when ``term`` is absent from an issue title.

    Returns ``(no_other_symbol, not_dismissed, body_mentions)`` so an issue
    whose title names a different API or whose body only dismisses ``term`` as
    already fixed elsewhere does not beat an actual report about ``term``.
    """
    title = item.get("title") or ""
    if _contains_term(title, term):
        return (1, 1, 1)
    no_other_symbol = 0 if _title_has_other_symbol(title, term) else 1
    body = (item.get("body") or "")[:BODY_FALLBACK_CHARS]
    not_dismissed, mentions = _body_chunk_stats(body, term)
    return (no_other_symbol, not_dismissed, mentions)


def _is_eligible_item(
    item: dict[str, Any],
    candidate: dict[str, Any],
    term: str,
    *,
    is_pr: bool,
    current_version: str,
    rel: int,
) -> bool:
    """Apply false-positive rejection rules to a search hit or confirmed item."""
    if not term:
        return False
    if is_pr and candidate.get("state") == "closed" and not candidate.get("merged_at"):
        return False
    title = item.get("title") or ""
    body_head = (item.get("body") or "")[:BODY_FALLBACK_CHARS]
    pat = _term_pattern(term)
    in_title = bool(pat.search(title))
    body_match = pat.search(body_head)
    if not in_title and not body_match:
        return False
    combined = f"{title}\n{body_head}"
    if _is_expired_deprecation(combined, current_version):
        return False
    has_signal = _has_deprecation_signal(combined, current_version) or (
        is_pr
        and bool(body_match)
        and _has_local_deprecation_context(
            body_head, term, current_version=current_version
        )
    )
    if body_head.strip() and not has_signal:
        return False
    if in_title:
        return True
    not_dismissed, _ = _body_chunk_stats(body_head, term)
    if not_dismissed == 0:
        return False
    if not is_pr and _title_has_other_symbol(title, term):
        return False
    if is_pr and _BOT_OR_RELEASE_PR_RE.search(title):
        return False
    if _FEATURE_TITLE_RE.search(title) and not _GENERIC_COMPAT_TITLE_RE.search(title):
        if not is_pr:
            return False
        fix_dep_re = re.compile(rf"fix\s+deprecated\s+[`'\"]?{re.escape(term)}", re.I)
        if not any(
            fix_dep_re.search(body_head[max(0, m.start() - 120) : m.end() + 120])
            for m in pat.finditer(body_head)
        ):
            return False
    if rel == 0:
        if not is_pr:
            if (
                not _GENERIC_COMPAT_TITLE_RE.search(title)
                and body_match.start() > _LATE_FOOTNOTE_MAX_OFFSET
            ):
                return False
        elif not _has_local_deprecation_context(
            body_head, term, current_version=current_version
        ):
            return False
    return True


def _score_item(
    item: dict[str, Any],
    candidate: dict[str, Any],
    term: str,
    *,
    is_pr: bool,
    current_version: str,
    ranker: Callable[[dict[str, Any]], tuple[Any, ...]],
    allow_body_fallback: bool,
) -> tuple[Any, ...] | None:
    """Return full search score tuple if ``item`` passes eligibility, else None."""
    rank = ranker(candidate)
    if rank[0] <= 0 and (
        not allow_body_fallback
        or _body_relevance(item, term, current_version=current_version) <= 0
    ):
        return None
    if not _is_eligible_item(
        item,
        candidate,
        term,
        is_pr=is_pr,
        current_version=current_version,
        rel=rank[0],
    ):
        return None
    no_other_symbol, _, mentions = _search_tiebreak(item, term)
    return (rank[0], no_other_symbol, *rank[1:], mentions)


def _record_item_score(is_pr: bool, number: Any, score: tuple[Any, ...]) -> None:
    scores = _ACTIVE_SCORES.get()
    if scores is not None and isinstance(number, int):
        scores[(is_pr, number)] = score


def _search_best(
    full_name: str,
    term: str,
    *,
    qualifier: str,
    current_version: str,
    token: str,
    builder: Callable[[dict[str, Any]], dict[str, Any]],
    ranker: Callable[[dict[str, Any]], tuple[Any, ...]],
) -> dict[str, Any] | None:
    """Search GitHub issues or PRs, falling back to bounded body matching."""
    if not term:
        return None
    is_pr = qualifier == "is:pr"
    payload = _api(
        "/search/issues",
        token=token,
        params={"q": f'repo:{full_name} {qualifier} "{term}"', "per_page": "10"},
    )
    items = payload.get("items", [])
    best: tuple[tuple[Any, ...], dict[str, Any]] | None = None
    for item in items:
        candidate = builder(item)
        score = _score_item(
            item,
            candidate,
            term,
            is_pr=is_pr,
            current_version=current_version,
            ranker=ranker,
            allow_body_fallback=False,
        )
        if score is not None and (best is None or score > best[0]):
            best = (score, candidate)
    if best is None:
        # Fallback when title search yields no match, strictly bounded to avoid rate-limit bloat.
        for item in items[:BODY_FALLBACK_LIMIT]:
            candidate = builder(item)
            score = _score_item(
                item,
                candidate,
                term,
                is_pr=is_pr,
                current_version=current_version,
                ranker=ranker,
                allow_body_fallback=True,
            )
            if score is not None and (best is None or score > best[0]):
                best = (score, candidate)
    if best is None:
        return None
    _record_item_score(is_pr, best[1].get("number"), best[0])
    return best[1]


def find_report(
    full_name: str, term: str, *, current_version: str, token: str
) -> dict[str, Any] | None:
    """The most relevant existing issue matching ``term``, or None."""
    return _search_best(
        full_name,
        term,
        qualifier="is:issue",
        current_version=current_version,
        token=token,
        builder=_report,
        ranker=lambda candidate: _rank(candidate, term, current_version=current_version),
    )


def find_fix_pr(
    full_name: str, term: str, *, current_version: str, token: str
) -> dict[str, Any] | None:
    """The most relevant pull request matching ``term``, or None."""
    return _search_best(
        full_name,
        term,
        qualifier="is:pr",
        current_version=current_version,
        token=token,
        builder=_fix_pr,
        ranker=lambda candidate: _pr_rank(candidate, term, current_version=current_version),
    )


def _owner_repo(api_url: str) -> str:
    """The ``owner/name`` an API url points at."""
    return "/".join(api_url.rstrip("/").split("/")[-2:])


def _confirm_item(
    full_name: str,
    known: dict[str, Any],
    term: str,
    *,
    current_version: str,
    token: str,
    canonical: str = "",
    is_pr: bool = False,
    builder: Callable[[dict[str, Any]], dict[str, Any]],
    ranker: Callable[[dict[str, Any]], tuple[Any, ...]],
) -> dict[str, Any] | None:
    """Confirm a previously recorded issue or PR by number, or return None."""
    number = known.get("number")
    if not number:
        return None
    try:
        item = _api(f"/repos/{full_name}/issues/{number}", token=token)
    except urllib.error.HTTPError as err:
        if err.code in (404, 410):
            return None
        raise
    where = _owner_repo(item.get("repository_url") or "")
    if item.get("number") != number or (where and where != (canonical or full_name)):
        # A transferred issue answers from the repository it went to, so it is
        # that repository's report now and linking it here sends people
        # somewhere the integration is not. A rename answers from the new name,
        # which is where ``canonical`` comes from: the repository lookup this
        # run already made followed the same redirect.
        return None
    current = builder(item)
    score = _score_item(
        item,
        current,
        term,
        is_pr=is_pr,
        current_version=current_version,
        ranker=ranker,
        allow_body_fallback=True,
    )
    if score is None:
        return None
    _record_item_score(is_pr, current.get("number"), score)
    return current


def confirm_report(
    full_name: str,
    report: dict[str, Any],
    term: str,
    *,
    current_version: str,
    token: str,
    canonical: str = "",
) -> dict[str, Any] | None:
    """The report already on file, as the repository has it now, or None.

    A search answers with its own top ten ranked its own way, so a known issue
    falls out of the answer without anything having happened to it. Asking for
    it by number is what tells that apart from an issue that is gone, and it
    picks up a retitle or a close on the way.
    """
    return _confirm_item(
        full_name,
        report,
        term,
        current_version=current_version,
        token=token,
        canonical=canonical,
        builder=_report,
        ranker=lambda candidate: _rank(candidate, term, current_version=current_version),
    )


def confirm_fix_pr(
    full_name: str,
    fix_pr: dict[str, Any],
    term: str,
    *,
    current_version: str,
    token: str,
    canonical: str = "",
) -> dict[str, Any] | None:
    """The fix PR already on file, as the repository has it now, or None."""
    return _confirm_item(
        full_name,
        fix_pr,
        term,
        current_version=current_version,
        token=token,
        canonical=canonical,
        is_pr=True,
        builder=_fix_pr,
        ranker=lambda candidate: _pr_rank(candidate, term, current_version=current_version),
    )


def repo_facts(full_name: str, *, token: str) -> dict[str, Any]:
    """Whether the repository still accepts reports at all."""
    data = _api(f"/repos/{full_name}", token=token)
    facts: dict[str, Any] = {
        "archived": bool(data.get("archived")),
        "issues_enabled": bool(data.get("has_issues")),
        # The name it answers under, which is the new one when the repository
        # has been renamed since the catalogue listed it. Not part of the fact
        # that gets stored; :func:`look_up` takes it out again.
        "canonical": data.get("full_name") or full_name,
    }
    pushed_at = data.get("pushed_at")
    if isinstance(pushed_at, str) and pushed_at:
        facts["pushed_at"] = pushed_at
    default_branch = data.get("default_branch")
    if isinstance(default_branch, str) and default_branch:
        facts["default_branch"] = default_branch
    return facts


def _resolve_candidate(
    candidate: dict[str, Any] | None,
    known: dict[str, Any] | None,
    *,
    ranker: Callable[[dict[str, Any] | None], tuple[Any, ...]],
    refresher: Callable[[dict[str, Any]], dict[str, Any] | None],
    scorer: Callable[[dict[str, Any] | None], tuple[Any, ...] | None] | None = None,
) -> dict[str, Any] | None:
    """Keep or refresh a known report/PR unless search found a strictly better one."""
    found_rank = ranker(candidate)
    if known and (not candidate or candidate.get("number") == known.get("number")):
        return refresher(known)
    if known and ranker(known) >= found_rank:
        current = refresher(known)
        if current:
            current_rank = ranker(current)
            if current_rank > found_rank:
                return current
            if current_rank == found_rank:
                if scorer is not None:
                    current_score = scorer(current)
                    found_score = scorer(candidate)
                    if current_score is not None and found_score is not None:
                        return current if current_score >= found_score else candidate
                return current
    return candidate


def _lookup_with_scores(
    full_name: str,
    term: str,
    *,
    current_version: str,
    known: dict[str, Any] | None,
    known_pr: dict[str, Any] | None,
    token: str,
) -> dict[str, Any]:
    facts = repo_facts(full_name, token=token)
    canonical = facts.pop("canonical", full_name)
    score_map = _ACTIVE_SCORES.get()

    def refresh_item(
        confirm_fn: Callable[..., dict[str, Any] | None], item: dict[str, Any]
    ) -> dict[str, Any] | None:
        return _confirmed(
            confirm_fn,
            full_name,
            item,
            term,
            current_version=current_version,
            token=token,
            canonical=canonical,
        )

    def full_scorer(is_pr: bool) -> Callable[[dict[str, Any] | None], tuple[Any, ...] | None]:
        def _get(item: dict[str, Any] | None) -> tuple[Any, ...] | None:
            if score_map is None or not item:
                return None
            number = item.get("number")
            return score_map.get((is_pr, number)) if isinstance(number, int) else None

        return _get

    if known and not facts["issues_enabled"] and not facts["archived"]:
        # Turning issues off hides the existing ones, and the API answers 404
        # or 410 for them, which is what drops the link. Saying "nowhere to
        # report it" while the report is still there to read would be worse.
        current = refresh_item(confirm_report, known)
        if current:
            facts["report"] = current
    if known_pr and not facts["issues_enabled"] and not facts["archived"]:
        current_pr = refresh_item(confirm_fix_pr, known_pr)
        if current_pr:
            facts["fix_pr"] = current_pr
    if facts["issues_enabled"] and not facts["archived"]:
        search_ok = True
        try:
            # Under the name GitHub answers to now: a `repo:` qualifier naming
            # a repository that has been renamed is a 422, not an empty
            # answer, so a renamed one could never pick up a report.
            report = find_report(
                canonical, term, current_version=current_version, token=token
            )
        except (urllib.error.HTTPError, OSError) as err:
            # The repository itself answered, and that answer is worth
            # recording whatever the search did: a run that drops it here puts
            # last week's "archived, nothing is coming" back in front of
            # everybody for another week on evidence it already had. The
            # lookup still counts, so a repository whose search keeps failing
            # waits its turn like the rest rather than sorting to the front of
            # every run for good.
            LOGGER.debug("search failed for %s: %s", full_name, err)
            report = None
            search_ok = False
            # Not part of the fact that gets stored; :func:`annotate` takes it
            # out again, the same way the canonical name is taken out above.
            facts["searched"] = False
        finally:
            # Spacing the searches, not their answers. A search that 502s costs
            # the same against the secondary rate limit as one that works, and
            # a caller that logs the failure and moves on would otherwise fire
            # the whole budget of them back to back.
            time.sleep(SEARCH_INTERVAL)

        fix_pr = None
        if search_ok:
            try:
                fix_pr = find_fix_pr(
                    canonical, term, current_version=current_version, token=token
                )
            except (urllib.error.HTTPError, OSError) as err:
                LOGGER.debug("PR search failed for %s: %s", full_name, err)
            finally:
                time.sleep(SEARCH_INTERVAL)

        report = _resolve_candidate(
            report,
            known,
            ranker=lambda c: _rank(c, term, current_version=current_version),
            refresher=lambda item: refresh_item(confirm_report, item),
            scorer=full_scorer(False),
        )
        if report:
            facts["report"] = report

        fix_pr = _resolve_candidate(
            fix_pr,
            known_pr,
            ranker=lambda c: _pr_rank(c, term, current_version=current_version),
            refresher=lambda item: refresh_item(confirm_fix_pr, item),
            scorer=full_scorer(True),
        )
        if fix_pr:
            facts["fix_pr"] = fix_pr
    return facts


def look_up(
    full_name: str,
    term: str,
    *,
    current_version: str,
    known: dict[str, Any] | None = None,
    known_pr: dict[str, Any] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Repository facts plus any existing report and fix PR. Never raises except
    when the rate limit is spent, which the caller uses to stop early.

    ``known`` is the report already on file and ``known_pr`` is the fix PR
    already on file. Unless search finds a better candidate, confirm them by
    number: search results can lag changes or drop a relevant item from the
    first page.
    """
    token = token or _token()
    if not token:
        return {}
    token_ctx = _ACTIVE_SCORES.set({})
    try:
        return _lookup_with_scores(
            full_name,
            term,
            current_version=current_version,
            known=known,
            known_pr=known_pr,
            token=token,
        )
    finally:
        _ACTIVE_SCORES.reset(token_ctx)


def _confirmed(
    confirmer: Callable[..., dict[str, Any] | None],
    full_name: str,
    known: dict[str, Any],
    term: str,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Confirm helper with the known item standing in on a transient failure.

    Dropping a good link because the one extra call came back 502 costs a week
    of "nobody has reported this" on a repository where somebody has.
    """
    try:
        return confirmer(full_name, known, term, **kwargs)
    except (urllib.error.HTTPError, OSError) as err:
        LOGGER.debug("could not confirm %s #%s: %s", full_name, known.get("number"), err)
        return known


def upstream_still_applies(
    upstream: dict[str, Any],
    findings: list[dict[str, Any]],
    rules_by_id: dict[str, Any],
) -> bool:
    """Whether a recorded upstream fact is still about what a repository has.

    The fact is the repository's own issue about one deprecated symbol. It
    stays true while the repository still uses that symbol, which survives the
    rule being re-dated, renamed, or overtaken by one that breaks sooner.
    """
    symbol = upstream.get("symbol")
    return bool(symbol) and any(
        rule_search_term(rules_by_id.get(f.get("rule_id")) or {}) == symbol
        for f in findings
    )


def _wanted(record: dict[str, Any], rules_by_id: dict[str, Any]) -> str:
    """What to search this repository for: the term its soonest break asks.

    A report already found is the exception. It was filed under the term it
    was found with, and the scan keeps such a fact through a rule being
    overtaken by one that breaks sooner. Re-aiming it here would undo that
    within the week and trade a link somebody can open for a search that may
    well answer nothing.
    """
    findings = record.get("findings") or []
    if not findings:
        return ""
    fact = record.get("upstream") or {}
    if (fact.get("report") or fact.get("fix_pr")) and upstream_still_applies(
        fact, findings, rules_by_id
    ):
        return str(fact["symbol"])
    earliest = min(findings, key=lambda f: parse_version(f.get("breaks_in", "")))
    return rule_search_term(rules_by_id.get(earliest.get("rule_id"), {}))


def _staleness(item: tuple[str, Any, str]) -> tuple[bool, str]:
    """Sort key: never looked up first, then wrong facts, then the oldest.

    A run stops at ``limit`` lookups and there are more affected repositories
    than that, so without this the budget goes to whichever ones sort first by
    name, every single day. A fact filed under a term its rule no longer asks
    for shares the front of the queue: it is a link found for a search this
    rule no longer makes, which is worse than an old one and would otherwise
    wait behind every fact older than it.
    """
    fact = item[1].get("upstream") or {}
    return (fact.get("symbol") == item[2], fact.get("checked_utc") or "")


def annotate(
    records: dict[str, Any],
    rules_by_id: dict[str, Any],
    *,
    current_version: str,
    limit: int = LOOKUP_LIMIT,
    max_age_days: int = FACT_MAX_AGE_DAYS,
    checkpoint: Callable[[], None] | None = None,
) -> int:
    """Add upstream facts to scan records that have findings.

    Offer every affected repository, not just the ones a slice rescanned: a
    repository that cuts no release is otherwise never looked up again and its
    fact stays published however wrong it has gone. A fact younger than
    ``max_age_days`` that is still filed under the term its rule asks for is
    left alone, so a run spends its lookups on the rules that have been re-aimed
    since and then on the oldest facts.

    Returns how many repositories were asked, failures included: the budget is
    asking, not answering. Anything that fails is skipped rather than allowed
    to fail the crawl, because this is extra context, not the product.

    ``checkpoint`` is called every 25 lookups. A full run of them takes about
    a quarter of an hour, and a cancelled job that saved none of it has spent
    the rate limit for nothing.
    """
    token = _token()
    if not token:
        LOGGER.info("no GITHUB_TOKEN; skipping upstream issue lookup")
        return 0

    # A fact is the repository's own issue about a finding, so a record the
    # scan pruned back to none has nothing left for it to be about. That is
    # free to decide and a run that spends its budget first would otherwise
    # never reach the ones at the back of the queue.
    for record in records.values():
        if not record.get("findings"):
            record.pop("upstream", None)

    stale_before = (
        datetime.now(UTC) - timedelta(days=max_age_days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    asked = 0
    queue = sorted(
        ((name, record, _wanted(record, rules_by_id)) for name, record in records.items()),
        key=_staleness,
    )
    for full_name, record, term in queue:
        if asked >= limit:
            break
        if not record.get("findings"):
            continue
        fact = record.get("upstream") or {}
        if fact.get("symbol") == term and (fact.get("checked_utc") or "") > stale_before:
            continue
        asked += 1
        on_file = fact.get("report") if fact.get("symbol") == term else None
        on_file_pr = fact.get("fix_pr") if fact.get("symbol") == term else None
        try:
            facts = look_up(
                full_name,
                term,
                current_version=current_version,
                known=on_file,
                known_pr=on_file_pr,
                token=token,
            )
        except SearchExhausted as err:
            LOGGER.warning("upstream lookup stopped early: %s", err)
            break
        except Exception as err:  # noqa: BLE001 - context is optional
            LOGGER.debug("upstream lookup failed for %s: %s", full_name, err)
            # Record the attempt, so the repository comes round again with the
            # rest of them rather than sorting to the front of every run's
            # budget for good.
            gone = isinstance(err, urllib.error.HTTPError) and err.code in (404, 410)
            # A repository that answers 404 is deleted, private or gone
            # somewhere the crawl cannot follow. Its findings stay in the index
            # on purpose, but nothing on file about its issue tracker is
            # evidence any more, so it is dropped rather than republished
            # every week off the back of a failure. The two facts that say
            # there is nowhere to report it survive, because a repository
            # going away does not undo either and the card would otherwise
            # offer a search on a URL that 404s as well.
            if gone:
                carried = {}
                if fact.get("archived"):
                    carried["archived"] = True
                if fact.get("issues_enabled") is False:
                    carried["issues_enabled"] = False
            else:
                carried = dict(fact)
            if not on_file:
                # Whatever was on file was found for a term this rule no longer
                # asks for. The rest of it is still true about the repository.
                carried.pop("report", None)
            if not on_file_pr:
                carried.pop("fix_pr", None)
            # A 404 is an answer about the repository, so it is recorded
            # under the term that got it. Anything else answered nothing, and
            # saying the fact was found for this term would hold the right
            # search back for a week over one timeout.
            record["upstream"] = {
                **carried,
                "symbol": term if gone else fact.get("symbol") or term,
                "checked_utc": utc_now_iso(),
            }
        else:
            if facts:
                # The repository answered even when its search did not, so its
                # own facts are fresh either way. A search that never ran found
                # nothing under this term, though, so the report stays filed
                # under the term that did find it and gets asked again next run.
                searched = facts.pop("searched", True)
                if not searched and fact.get("symbol") and fact["symbol"] != term:
                    if fact.get("report"):
                        facts["report"] = fact["report"]
                    if fact.get("fix_pr"):
                        facts["fix_pr"] = fact["fix_pr"]
                    facts["symbol"] = fact["symbol"]
                else:
                    facts["symbol"] = term
                facts["checked_utc"] = utc_now_iso()
                record["upstream"] = facts
        if checkpoint and asked % 25 == 0:
            checkpoint()
    return asked
