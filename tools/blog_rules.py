#!/usr/bin/env python3
"""Merge prose-only deprecations into the rule set.

Home Assistant announces plenty of removals that never appear as a
``report_usage(..., breaks_in_ha_version=...)`` call in core -- the legacy
device tracker platform API being the flagship example. Two sources cover them:

1. **The developer blog index** (https://contributors.home-assistant.io/blog/).
   Every post is scanned for sentences naming a Core release, e.g. *"will be
   removed in the Home Assistant 2027.5 release"*. These become **informational**
   rules: they appear on the board so a user can see the deadline, but they carry
   no matcher and never claim a repository is affected.

2. **``data/manual_rules.json``** -- hand-curated rules with real matchers, each
   traceable to one of those posts. This is where the machine-checkable version
   of a prose deprecation lives, because turning English into an AST matcher is
   a judgement call that must not be automated (see README, "How rules are
   chosen").

Reads ``data/rules.json`` (from ``tools/extract_rules.py``) and rewrites it with
the blog and manual rules merged in.

Usage::

    python tools/blog_rules.py [--rules data/rules.json] [--no-network]
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.common import (  # noqa: E402
    DATA_DIR,
    LOGGER,
    http_get,
    read_json,
    setup_logging,
    utc_now_iso,
    write_json,
)
from tools.release import floor_from_payload, next_release  # noqa: E402
from tools.rules_engine import (  # noqa: E402
    MATCHER_TYPES,
    VERSION_RE,
    is_pending,
    normalise_version,
    parse_version,
    reports_before_removal,
)

BLOG_INDEX = "https://contributors.home-assistant.io/blog/"
BLOG_BASE = "https://contributors.home-assistant.io"

#: Sentences that name the release something stops working in, all seen live
#: on the real blog.
REMOVAL_PATTERNS = [
    re.compile(
        r"(?:will be |is )?removed in (?:the )?(?:Home Assistant )?(?:Core )?(\d{4}\.\d+(?:\.\d+)?)",
        re.I,
    ),
    re.compile(
        r"will stop working in (?:the )?(?:Home Assistant )?(?:Core )?(\d{4}\.\d+(?:\.\d+)?)",
        re.I,
    ),
    re.compile(r"Removal in (?:Home Assistant )?Core (\d{4}\.\d+(?:\.\d+)?)", re.I),
]

#: The same deadline said the other way round, naming the last release it still
#: works in. Only read when the sentence does not announce a removal outright:
#: "supported until 2027.4 and removed in 2027.5" is one deadline twice, and
#: this half of it is a release early.
SUPPORT_END_PATTERNS = [
    re.compile(
        r"(?:supported|kept|keeps working) until (?:Home Assistant )?(?:Core )?(\d{4}\.\d+(?:\.\d+)?)",
        re.I,
    ),
]

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_HSPACE_RE = re.compile(r"[^\S\n]+")
_ZERO_WIDTH_RE = re.compile("[\u200b\u200c\u200d\ufeff]")
_LOOSE_PUNCT_RE = re.compile(r" +([.,;:!?])")
#: Both ends of every element that starts a new line of prose. Closing tags on
#: their own leave a nested list or a table cell running into the text beside
#: it. Not ``br``: a line break inside a paragraph is a soft wrap like any
#: other, and a sentence broken over one would be quoted from the break on.
_BLOCK_RE = re.compile(
    r"(?i)</?(?:p|div|li|ul|ol|h[1-6]|table|tr|td|th|blockquote|pre|section"
    r"|article|header|footer|nav|main|aside)\b[^>]*>"
)
_POST_HREF_RE = re.compile(r'href="(/blog/\d{4}/\d{2}/\d{2}/[a-z0-9\-._]+/?)"', re.I)
_ARCHIVE_HREF_RE = re.compile(r'href="(/blog/\d{4}/?)"', re.I)
_ARTICLE_RE = re.compile(r"(?is)<article\b.*?</article>")


def _text(markup: str) -> str:
    """Strip HTML down to readable prose, one block element per line."""
    markup = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup)
    # Source newlines are soft wraps, so they go before the block boundaries do.
    # The other order splits a wrapped sentence down the middle.
    markup = _BLOCK_RE.sub("\n", _WS_RE.sub(" ", markup))
    text = _ZERO_WIDTH_RE.sub("", html.unescape(_TAG_RE.sub(" ", markup)))
    lines = (
        _LOOSE_PUNCT_RE.sub(r"\1", _HSPACE_RE.sub(" ", line)).strip()
        for line in text.split("\n")
    )
    return "\n".join(line for line in lines if line)


def _post_body(markup: str) -> str:
    """The post itself, without the chrome Docusaurus wraps around it.

    The navigation, the recent-posts list and the footer are prose too, and
    they render before the post, so a release named in one of them would be
    quoted instead of the post's own sentence. Falling back to the whole page
    keeps a redesign from quietly producing no rules at all.

    A post page carries one ``article`` today. If a redesign ever wraps the
    listed posts in one each, the longest is still the post being read, where
    spanning from the first to the last would put the chrome back.
    """
    articles = _ARTICLE_RE.findall(markup)
    return max(articles, key=len) if articles else markup


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:70] or "post"


def _origin_base(url: str) -> str:
    """Scheme + host from ``url``, falling back to :data:`BLOG_BASE`."""
    match = re.match(r"^(https?://[^/]+)", url)
    return match.group(1) if match else BLOG_BASE


def _discover_links(
    index_html: str, pattern: re.Pattern[str], *, base: str = BLOG_BASE
) -> list[str]:
    """Return unique normalized absolute URLs matched by ``pattern``."""
    return list(dict.fromkeys(base + path.rstrip("/") + "/" for path in pattern.findall(index_html)))


def discover_posts(index_html: str, *, base: str = BLOG_BASE) -> list[str]:
    """Return absolute URLs of every blog post linked from the index."""
    return _discover_links(index_html, _POST_HREF_RE, base=base)


def discover_archives(index_html: str, *, base: str = BLOG_BASE) -> list[str]:
    """Return yearly archive URLs (``/blog/YYYY/``) linked from the Astro blog index."""
    return _discover_links(index_html, _ARCHIVE_HREF_RE, base=base)


def _sentences(text: str) -> Iterable[str]:
    """Sentence ends, plus the block boundaries :func:`_text` marked.

    A page's navigation carries no full stop, so without the second kind the
    whole sidebar reads as one sentence and lands in a rule message.
    """
    for sentence in re.split(r"(?<=[.!?])[^\S\n]+|\n+", text):
        sentence = sentence.strip()
        if sentence:
            yield sentence


def _releases(sentence: str, patterns: list[re.Pattern[str]]) -> list[str]:
    """Every release one sentence names in these words, in the order named.

    Left to right rather than pattern by pattern: a sentence that says two
    deadlines rarely words both the same way, and grouping by wording would
    hand back the later one first.
    """
    found: dict[str, int] = {}
    for pattern in patterns:
        for match in pattern.finditer(sentence):
            version = normalise_version(match.group(1))
            if VERSION_RE.match(version):
                found.setdefault(version, match.start(1))
    return sorted(found, key=found.__getitem__)


def _warns_a_release_early(version: str, sentences: list[str], index: int) -> bool:
    """Whether a support window ending here is the removal beside it, early.

    Only what a post says around the window counts. Bullets split a schedule
    one paragraph used to say in a sentence, and a schedule can carry a bullet
    that names no release between the two that do, so the removal is within
    two either way. Further than that a post covering two deprecations can end
    one window the release before the other is removed with no connection
    between them. A window that ends at the removal's own release is the same
    deadline said twice, so it is kept and the half the post says first is the
    one quoted.
    """
    nearby = {
        release
        for neighbour in sentences[max(index - 2, 0) : index + 3]
        for release in _releases(neighbour, REMOVAL_PATTERNS)
    }
    return version not in nearby and next_release(version) in nearby


def extract_removals(url: str, text: str) -> list[dict[str, Any]]:
    """Find every 'removed in <release>' sentence in one post's prose.

    Every release a sentence names, not the first: a post that lists two
    removals as hard-wrapped lines of one paragraph reads as a single
    sentence, and the second one is a rule nobody would ever see missing.

    Where a support window ends is a deadline of its own unless the removal
    beside it lands a release later, which makes the window that removal said
    a release too soon, whether the post says both in one sentence or gives
    each its own bullet.
    """
    title_slug = url.rstrip("/").rsplit("/", 1)[-1]
    found: dict[str, dict[str, Any]] = {}

    sentences = list(_sentences(text))

    for index, sentence in enumerate(sentences):
        versions = _releases(sentence, REMOVAL_PATTERNS) or [
            version
            for version in _releases(sentence, SUPPORT_END_PATTERNS)
            if not _warns_a_release_early(version, sentences, index)
        ]
        for version in versions:
            if version in found:
                continue
            trimmed = sentence if len(sentence) <= 400 else sentence[:397] + "..."
            found[version] = {
                "id": f"blog-{_slug(title_slug)}-{version}",
                "kind": "prose",
                "symbol": title_slug.replace("-", " "),
                "message": trimmed,
                "breaks_in": version,
                "source": url,
                "origin": "blog",
                "confidence": "info",
                "matchable": False,
            }
    return list(found.values())


def fetch_blog_rules(
    *, index_url: str = BLOG_INDEX, limit: int = 120, pages: int = 8
) -> list[dict]:
    """Crawl the blog index and yearly/paginated archives for informational rules.

    Never raises: a blog outage degrades the board, it must not fail the crawl.
    """
    base = _origin_base(index_url)
    posts: list[str] = []
    try:
        first_html = http_get(index_url, timeout=60).decode("utf-8", "replace")
    except Exception as err:
        LOGGER.warning("stopping blog fetch at %s: %s", index_url, err)
        return []

    posts.extend(discover_posts(first_html, base=base))
    index_norm = index_url.rstrip("/")
    archives = [
        u for u in discover_archives(first_html, base=base) if u.rstrip("/") != index_norm
    ]

    if archives:
        next_pages = archives[: max(pages - 1, 0)]
    else:
        next_pages = [f"{base}/blog/page/{page}" for page in range(2, pages + 1)]

    for url in next_pages:
        if len(posts) >= limit:
            break
        try:
            index_html = http_get(url, timeout=60).decode("utf-8", "replace")
        except Exception as err:
            LOGGER.warning("stopping blog pagination at %s: %s", url, err)
            break
        found = [p for p in discover_posts(index_html, base=base) if p not in posts]
        if not found and not archives:
            break
        posts.extend(found)

    LOGGER.info("blog index lists %d posts across up to %d pages", len(posts), pages)

    rules: list[dict[str, Any]] = []
    for url in posts[:limit]:
        try:
            body = http_get(url, timeout=60).decode("utf-8", "replace")
        except Exception as err:
            LOGGER.warning("skipping %s: %s", url, err)
            continue
        hits = extract_removals(url, _text(_post_body(body)))
        if hits:
            LOGGER.info(
                "%s -> %s",
                url,
                ", ".join(sorted((h["breaks_in"] for h in hits), key=parse_version)),
            )
        rules.extend(hits)
    return rules


def load_manual_rules(path: Path) -> list[dict[str, Any]]:
    """Read and validate ``data/manual_rules.json``."""
    payload = read_json(path, default=None)
    if payload is None:
        LOGGER.warning("%s not found; no manual rules merged", path)
        return []
    raw = payload.get("rules", []) if isinstance(payload, dict) else payload
    rules: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or "id" not in item or "breaks_in" not in item:
            LOGGER.warning("ignoring malformed manual rule: %r", item)
            continue
        matcher = item.get("match")
        if matcher is not None and matcher.get("type") not in MATCHER_TYPES:
            LOGGER.error(
                "manual rule %s has unknown matcher type %r; dropping the matcher",
                item["id"],
                matcher.get("type"),
            )
            item = {**item, "match": None}
        entry = dict(item)
        entry.setdefault("kind", "call")
        entry.setdefault("origin", "manual")
        entry.setdefault("confidence", "high")
        entry["matchable"] = bool(entry.get("match"))
        entry["breaks_in"] = normalise_version(entry["breaks_in"])
        if "reports_in" in entry:
            entry["reports_in"] = normalise_version(entry["reports_in"])
            # A report release that is not ahead of the removal is not a second
            # date, so it never reaches a renderer and never has to be special
            # cased there.
            if not reports_before_removal(entry["reports_in"], entry["breaks_in"]):
                LOGGER.warning(
                    "manual rule %s reports in %s but is removed in %s; "
                    "dropping the report release",
                    entry["id"],
                    entry["reports_in"],
                    entry["breaks_in"],
                )
                del entry["reports_in"]
        rules.append(entry)
    return rules


def _what_it_matches(match: dict[str, Any]) -> str:
    """The part of a matcher that decides which code it fires on.

    ``allow_unresolved_attribute`` and ``not_awaited`` widen or narrow a
    hand-written rule around the same calls, so they do not make it a
    different rule.
    """
    keys = (
        "type",
        "names",
        "assign_attrs",
        "bases",
        "modules",
        "kwargs",
        "kwarg",
        "arg",
        "arg_index",
        "has_key",
        "value_is_dict",
        "packages",
        "files",
        "in_class_base",
        "container",
        "target",
        "entry_types",
        "pattern",
        "token",
        "tokens",
        "token_patterns",
        "action",
        "param",
        "allow_values",
    )
    return json.dumps({k: match[k] for k in keys if k in match}, sort_keys=True)


def merge(
    core_rules: list[dict[str, Any]],
    manual: list[dict[str, Any]],
    blog: list[dict[str, Any]],
    *,
    pending_floor: str,
) -> list[dict[str, Any]]:
    """Merge the three sources. Manual wins on id collision; blog never does.

    A manual rule also wins over a core rule that matches the same calls: the
    hand-written ``device-registry-async-get-device`` and the extracted
    ``core-call-async-get-device`` would otherwise both fire on every line,
    and one finding reported twice reads as two problems.

    ``supersedes`` is the same idea for the case the matcher cannot see. A
    hand-written matcher for a deprecation announced only in prose leaves the
    prose rule behind, saying the same thing with no matcher and no advice --
    whether that prose came out of core or off the blog. The manual rule names
    the ids it replaces.
    """
    hand_written = {_what_it_matches(rule["match"]) for rule in manual if rule.get("match")}
    superseded = {rule_id for rule in manual for rule_id in rule.get("supersedes", ())}
    merged: dict[str, dict[str, Any]] = {}
    for rule in core_rules:
        if rule.get("match") and _what_it_matches(rule["match"]) in hand_written:
            LOGGER.info("%s is covered by a hand-written rule; dropping it", rule["id"])
            continue
        if rule["id"] in superseded:
            LOGGER.info("%s is superseded by a hand-written rule; dropping it", rule["id"])
            continue
        merged[rule["id"]] = rule

    for rule in manual:
        merged[rule["id"]] = rule

    for rule in blog:
        if rule["id"] in merged or rule["id"] in superseded:
            continue
        merged[rule["id"]] = rule

    for rule in merged.values():
        rule["expired"] = not is_pending(rule["breaks_in"], pending_floor)

    return sorted(
        merged.values(), key=lambda r: (parse_version(r["breaks_in"]), r["id"])
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--rules", type=Path, default=DATA_DIR / "rules.json")
    parser.add_argument("--manual", type=Path, default=DATA_DIR / "manual_rules.json")
    parser.add_argument(
        "--no-network",
        action="store_true",
        help="merge manual rules only; do not crawl the developer blog",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    payload = read_json(args.rules, default=None)
    if payload is None:
        LOGGER.error(
            "%s not found -- run `python tools/extract_rules.py` first", args.rules
        )
        return 2

    floor, _source = floor_from_payload(payload)
    core_rules = [r for r in payload.get("rules", []) if r.get("origin") != "blog"]
    core_rules = [r for r in core_rules if r.get("origin") != "manual"]

    manual = load_manual_rules(args.manual)
    blog = [] if args.no_network else fetch_blog_rules()

    merged = merge(core_rules, manual, blog, pending_floor=floor)

    payload["rules"] = merged
    payload["blog_merged_utc"] = utc_now_iso()
    future = [r for r in merged if not r["expired"]]
    payload["counts"] = {
        **payload.get("counts", {}),
        "total": len(merged),
        "future": len(future),
        "matchable_future": sum(1 for r in future if r.get("matchable")),
        "from_core_ast": sum(1 for r in merged if r.get("origin") == "core-ast"),
        "from_manual": sum(1 for r in merged if r.get("origin") == "manual"),
        "from_blog": sum(1 for r in merged if r.get("origin") == "blog"),
        # Recounted rather than carried over: a hand-written rule that
        # supersedes a retained one takes it out here, and the count is what
        # tells the crawl whether anything still needs writing.
        "retained": sum(1 for r in merged if r.get("retained_since")),
    }
    write_json(args.rules, payload)

    LOGGER.info(
        "wrote %s: %d rules (%d future, %d matchable) "
        "[core-ast %d, manual %d, blog %d]",
        args.rules,
        len(merged),
        len(future),
        payload["counts"]["matchable_future"],
        payload["counts"]["from_core_ast"],
        payload["counts"]["from_manual"],
        payload["counts"]["from_blog"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
