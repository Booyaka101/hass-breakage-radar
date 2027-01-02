#!/usr/bin/env python3
"""Merge rules + crawl findings into the public index and the static board.

Writes:

* ``docs/index.json`` -- schema 1, the machine-readable index the Home Assistant
  integration consumes.
* ``docs/index.html`` -- a dependency-free sortable board grouped by the Home
  Assistant release that does the removing.
* ``docs/feed.xml`` -- RSS of the announced removals, so following the project
  does not mean polling the index and diffing it yourself.
* ``docs/.nojekyll`` -- so GitHub Pages serves the JSON untouched.

Usage::

    python tools/build_index.py [--output-dir docs]
"""

from __future__ import annotations

import argparse
import collections
import html
import json
import sys
import urllib.parse
from datetime import date
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.common import (  # noqa: E402
    DATA_DIR,
    DOCS_DIR,
    LOGGER,
    STATE_DIR,
    Exclusion,
    load_excluded,
    read_json,
    setup_logging,
    utc_now_iso,
    write_json,
)
from tools.feed import build as build_feed  # noqa: E402
from tools.feed import update_first_seen
from tools.release import floor_from_payload  # noqa: E402
from tools.rules_engine import (  # noqa: E402
    clip,
    is_pending,
    load_rules,
    matchable_rules,
    parse_version,
    reports_before_removal,
)
from tools.scan import candidate_refs, rules_hash  # noqa: E402
from tools.schedule import (  # noqa: E402
    days_until,
    describe_report,
    long_date,
    release_estimated_date,
)

SCHEMA_VERSION = 1
INDEX_URL = "https://booyaka101.github.io/hass-breakage-radar/index.json"

REQUIRED_TOP_LEVEL = ("schema", "generated_utc", "rules", "integrations")
REQUIRED_FINDING_KEYS = ("rule_id", "breaks_in", "file", "line", "confidence")


def validate_index(payload: dict[str, Any]) -> list[str]:
    """Return a list of schema-1 violations. Empty means valid."""
    problems: list[str] = []
    for key in REQUIRED_TOP_LEVEL:
        if key not in payload:
            problems.append(f"missing top-level key {key!r}")
    if payload.get("schema") != SCHEMA_VERSION:
        problems.append(f"schema must be {SCHEMA_VERSION}, got {payload.get('schema')!r}")
    if not isinstance(payload.get("rules"), list):
        problems.append("rules must be a list")
    if not isinstance(payload.get("integrations"), list):
        problems.append("integrations must be a list")
    release_scans = payload.get("release_scans", {})
    if not isinstance(release_scans, dict):
        problems.append("release_scans must be an object")
    else:
        for domain, scan in release_scans.items():
            if not domain or not isinstance(scan, list) or len(scan) != 3 or not all(
                isinstance(value, str) and value for value in scan
            ):
                problems.append(f"invalid release scan for {domain!r}")
    for optional_list in ("unverified_minified_cards", "zero_file_card_scans", "ambiguous_card_names"):
        if optional_list in payload:
            items = payload[optional_list]
            if not isinstance(items, list) or not all(isinstance(v, str) for v in items):
                problems.append(f"{optional_list} must be a list of strings")
    if "ambiguous_clean_cards" in payload:
        ambiguous_clean = payload["ambiguous_clean_cards"]
        if not isinstance(ambiguous_clean, dict) or not all(
            isinstance(k, str)
            and isinstance(v, list)
            and all(isinstance(item, str) for item in v)
            for k, v in ambiguous_clean.items()
        ):
            problems.append("ambiguous_clean_cards must map card names to lists of strings")
    if "card_hashes" in payload:
        card_hashes = payload["card_hashes"]
        if not isinstance(card_hashes, dict) or not all(
            isinstance(repo, str)
            and isinstance(info, dict)
            and isinstance(info.get("version"), str)
            and isinstance(info.get("files"), dict)
            and all(
                isinstance(fname, str) and isinstance(digest, str)
                for fname, digest in info["files"].items()
            )
            for repo, info in card_hashes.items()
        ):
            problems.append("card_hashes must map repos to version/files digest dicts")

    rule_ids = {r.get("id") for r in payload.get("rules", []) if isinstance(r, dict)}
    for rule in payload.get("rules", []):
        for key in ("id", "breaks_in", "message", "source"):
            if key not in rule:
                problems.append(f"rule {rule.get('id')!r} missing {key!r}")

    for integration in payload.get("integrations", []):
        for key in ("full_name", "domain", "findings"):
            if key not in integration:
                problems.append(
                    f"integration {integration.get('full_name')!r} missing {key!r}"
                )
        for finding in integration.get("findings", []):
            for key in REQUIRED_FINDING_KEYS:
                if key not in finding:
                    problems.append(
                        f"{integration.get('full_name')} finding missing {key!r}"
                    )
            if finding.get("rule_id") not in rule_ids:
                problems.append(
                    f"{integration.get('full_name')} references unknown rule "
                    f"{finding.get('rule_id')!r}"
                )
    return problems


def _is_unverified_plugin(record: dict[str, Any]) -> bool:
    """True when a clean plugin scan lacks verified unminified coverage."""
    return (
        record.get("files_scanned") == 0
        or (
            not record.get("source_verified")
            and (record.get("skipped_minified") or 0) > 0
        )
    )


def _as_of(generated_utc: str) -> date:
    """The UTC date the index was generated, which every days_until counts
    from -- anyone recomputing from ``generated_utc`` gets the same integers."""
    return date.fromisoformat(generated_utc[:10])


def _dated(release: str, today: date) -> dict[str, Any]:
    when = release_estimated_date(release)
    return {
        "release_date": when.isoformat() if when else None,
        "days_until": (when - today).days if when else None,
    }


def build_payload(
    rules_doc: dict[str, Any],
    findings_doc: dict[str, Any],
    catalog_doc: dict[str, Any],
    *,
    now: str | None = None,
    excluded: Exclusion | None = None,
) -> dict[str, Any]:
    generated = now or utc_now_iso()
    today = _as_of(generated)
    current = rules_doc.get("core_version", "2026.9")
    floor, floor_source = floor_from_payload(rules_doc)
    pending_rules = [
        rule
        for rule in rules_doc.get("rules", [])
        if is_pending(rule["breaks_in"], floor)
    ]

    catalog_by_name = {
        entry["full_name"]: entry
        for entry in catalog_doc.get("integrations", [])
        if isinstance(entry, dict)
    }
    custom_repos = sum(
        1 for entry in catalog_by_name.values() if entry.get("source") == "extra"
    )
    blueprint_repos = sum(
        1 for entry in catalog_by_name.values() if entry.get("source") == "blueprint"
    )
    hacs_catalog_total = len(catalog_by_name) - custom_repos - blueprint_repos

    # Confidence is a property of the rule, not of the hit. A crawl record
    # keeps whatever it was rated when that repository was last scanned, and
    # rules_hash deliberately ignores confidence, so a re-rating never triggers
    # a rescan. Read it from the rule and it applies on the next build.
    confidence_by_rule = {
        rule["id"]: rule["confidence"]
        for rule in rules_doc.get("rules", [])
        if rule.get("confidence")
    }

    repos: dict[str, Any] = findings_doc.get("repos", {})
    release_scans: dict[str, list[str]] = {}
    domain_repos: dict[str, set[str]] = collections.defaultdict(set)
    for name, entry in catalog_by_name.items():
        if (entry.get("category") or "integration") == "integration" and entry.get("domain"):
            domain_repos[entry["domain"]].add(name)
    scan_rules_hash = (
        rules_hash(matchable_rules(load_rules(pending_rules), current_version=floor))
        if any(record.get("release_scan") for record in repos.values())
        else ""
    )
    integrations: list[dict[str, Any]] = []
    clean_domains: list[str] = []
    clean_cards: list[str] = []
    clean_card_repos_by_name: dict[str, set[str]] = collections.defaultdict(set)
    unverified_minified_cards: list[str] = []
    zero_file_card_scans: set[str] = set()
    card_repos: dict[str, set[str]] = collections.defaultdict(set)
    card_hashes: dict[str, dict[str, Any]] = {}
    unreachable: list[str] = []
    rule_hits: collections.Counter[str] = collections.Counter()
    rule_repos: collections.Counter[str] = collections.Counter()
    by_category: dict[str, collections.Counter[str]] = {
        "integration": collections.Counter(),
        "plugin": collections.Counter(),
    }
    for entry in catalog_by_name.values():
        by_category.setdefault(entry.get("category") or "integration", collections.Counter())
    skipped = {"skipped_minified": 0, "skipped_vendor": 0}

    for full_name in sorted(repos):
        record = repos[full_name]
        if excluded is not None and excluded.record_for(full_name, record) is not None:
            # scan.py purges these on sight, so this is the belt to that
            # braces: a findings file it has not run over yet must not put a
            # withdrawn repository back on the board.
            LOGGER.info(
                "leaving %s out of the index at owner request", full_name
            )
            continue
        catalog_entry = catalog_by_name.get(full_name, {})
        domain = record.get("domain") or catalog_entry.get("domain") or ""
        category = record.get("category") or catalog_entry.get("category") or "integration"
        if category == "plugin":
            card_repos[full_name.rsplit("/", 1)[-1].lower()].add(full_name.lower())
        if category == "integration":
            for declared in [domain, *(record.get("domains") or [])]:
                if declared:
                    domain_repos[declared].add(full_name)
        counts = by_category.setdefault(category, collections.Counter())
        if full_name in catalog_by_name:
            counts["scanned"] += 1
        for key in skipped:
            skipped[key] += record.get(key, 0)
        findings = [
            {key: finding[key] for key in REQUIRED_FINDING_KEYS}
            | {
                "confidence": confidence_by_rule.get(
                    finding["rule_id"], finding["confidence"]
                )
            }
            for finding in record.get("findings", [])
        ]

        if record.get("status") in ("unreachable", "error"):
            counts["unreachable"] += 1
            if domain:
                unreachable.append(domain)
            continue

        if category == "plugin" and (findings or not _is_unverified_plugin(record)):
            raw_hashes = record.get("file_hashes")
            if isinstance(raw_hashes, dict):
                clean_files = {
                    str(fname).lower(): str(digest).lower()
                    for fname, digest in sorted(raw_hashes.items())
                    if isinstance(fname, str) and isinstance(digest, str) and digest
                }
                if clean_files:
                    card_hashes[full_name.lower()] = {
                        "version": str(
                            (record.get("ref") or "").removeprefix("refs/tags/")
                            or record.get("version")
                            or ""
                        ),
                        "files": clean_files,
                    }

        release_scan = record.get("release_scan") or {}
        prefix = "refs/tags/"
        ref = record.get("ref") or ""
        catalog_version = catalog_entry.get("last_version")
        if (
            category == "integration"
            and record.get("domains") == [domain]
            and record.get("status") == "scanned"
            and scan_rules_hash
            and release_scan.get("rules_hash") == scan_rules_hash
            and release_scan.get("version")
            and catalog_version
            and ref.startswith(prefix)
            and ref in candidate_refs(catalog_version)
        ):
            release_scans[domain] = [full_name, ref.removeprefix(prefix), release_scan["version"]]

        if not findings:
            if full_name in catalog_by_name:
                counts["clean"] += 1
            if domain:
                clean_domains.append(domain)
            elif category == "plugin":
                # Cards have no domain; the installed-card lookup joins on the
                # repository basename, which is the directory HACS installs to.
                basename = full_name.rsplit("/", 1)[-1].lower()
                if _is_unverified_plugin(record):
                    unverified_minified_cards.append(basename)
                    if record.get("files_scanned") == 0:
                        zero_file_card_scans.add(basename)
                else:
                    clean_cards.append(basename)
                    clean_card_repos_by_name[basename].add(full_name.lower())
            continue

        counts["affected"] += 1
        for finding in findings:
            rule_hits[finding["rule_id"]] += 1
        for rule_id in {f["rule_id"] for f in findings}:
            rule_repos[rule_id] += 1

        findings.sort(key=lambda f: (parse_version(f["breaks_in"]), f["file"], f["line"]))
        domains = record.get("domains") or ([domain] if domain else [])
        entry: dict[str, Any] = {
            "full_name": full_name,
            "category": category,
            "domain": domain,
            "stargazers_count": catalog_entry.get(
                "stargazers_count", record.get("stargazers_count", 0)
            ),
            "repo_url": f"https://github.com/{full_name}",
            "earliest_breaks_in": findings[0]["breaks_in"],
            **_dated(findings[0]["breaks_in"], today),
            "findings": findings,
        }
        if domains and domains != ([domain] if domain else []):
            entry["domains"] = domains
        if record.get("version"):
            entry["version"] = record["version"]
        if record.get("ref"):
            entry["ref"] = record["ref"]
        if record.get("scanned_utc"):
            entry["scanned_utc"] = record["scanned_utc"]
        if record.get("upstream"):
            upstream_clean = {
                k: v for k, v in record["upstream"].items() if v is not None and v != ""
            }
            if upstream_clean:
                entry["upstream"] = upstream_clean
        integrations.append(entry)

    integrations.sort(
        key=lambda i: (
            parse_version(i["earliest_breaks_in"]),
            -int(i.get("stargazers_count") or 0),
            i["full_name"].lower(),
        )
    )

    published_rules = []
    for rule in pending_rules:
        entry = {k: v for k, v in rule.items() if v is not None and v != ""}
        entry["hits"] = rule_hits.get(rule["id"], 0)
        entry["repos_hit"] = rule_repos.get(rule["id"], 0)
        published_rules.append(entry)
    published_rules.sort(key=lambda r: (parse_version(r["breaks_in"]), r["id"]))

    discarded = uncovered_discarded_markers(rules_doc, published_rules, floor)

    by_release: dict[str, list[str]] = collections.defaultdict(list)
    for integration in integrations:
        for release in sorted({f["breaks_in"] for f in integration["findings"]}):
            by_release[release].append(integration["domain"] or integration["full_name"])

    current_release_scans = {
        domain: scan for domain, scan in release_scans.items() if len(domain_repos[domain]) == 1
    }
    ambiguous_cards = sorted(name for name, names in card_repos.items() if len(names) > 1)
    ambiguous_clean_cards = {
        name: sorted(clean_card_repos_by_name[name])
        for name in ambiguous_cards
        if clean_card_repos_by_name.get(name)
    }
    core_sha = rules_doc.get("core_tarball_sha256", "")
    catalog_source = catalog_doc.get("source", "")
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "generated_utc": generated,
        "index_url": INDEX_URL,
        "core_version": current,
        **({"latest_release": rules_doc["latest_release"]} if rules_doc.get("latest_release") else {}),
        **({"rc_release": rules_doc["rc_release"]} if rules_doc.get("rc_release") else {}),
        # Published so a consumer can tell a floor resolved from PyPI from one
        # that degraded to a heuristic, rather than that only reaching whoever
        # reads the crawl log.
        "pending_floor": floor,
        "pending_floor_source": floor_source,
        **({"core_tarball_sha256": core_sha} if core_sha else {}),
        **({"catalog_source": catalog_source} if catalog_source else {}),
        "coverage": {
            "catalog_total": len(catalog_by_name),
            "hacs_catalog_total": hacs_catalog_total,
            "custom_repos": custom_repos,
            # Only repositories still in the catalogue. A renamed or delisted
            # repository keeps its findings record, so counting the file
            # itself can exceed catalog_total and read as nonsense.
            "repos_scanned": len(set(repos) & set(catalog_by_name)),
            "repos_delisted": len(set(repos) - set(catalog_by_name)),
            "repos_affected": len(integrations),
            # Counted off by_category, not off clean_domains and unreachable:
            # those two are keyed by domain and a Lovelace card has none, so
            # taking their length silently dropped every card.
            "repos_clean": sum(c["clean"] for c in by_category.values()),
            "repos_unreachable": sum(c["unreachable"] for c in by_category.values()),
            "findings_total": sum(len(i["findings"]) for i in integrations),
            "rules_published": len(published_rules),
            "rules_matchable": sum(1 for r in published_rules if r.get("matchable")),
            # Announced removals the extractor saw a symbol for and refused to
            # match on, because the bare name is too short or too common. The
            # size of that blind spot belongs on the board, not in a comment.
            "markers_discarded": len(discarded),
            "discarded_symbols": sorted({d["symbol"] for d in discarded}),
            # Bundles the scan refused to guess at, so the plugin coverage
            # number can be read honestly: many card repos publish only a
            # minified dist file.
            "skipped_minified_files": skipped["skipped_minified"],
            "skipped_vendor_files": skipped["skipped_vendor"],
            "by_category": {
                category: {
                    "catalog": sum(
                        1
                        for entry in catalog_by_name.values()
                        if (entry.get("category") or "integration") == category
                    ),
                    **{
                        key: counts.get(key, 0)
                        for key in ("scanned", "affected", "clean", "unreachable")
                    },
                }
                for category, counts in sorted(by_category.items())
            },
        },
        "releases": {
            release: sorted(set(domains))
            for release, domains in sorted(
                by_release.items(), key=lambda kv: parse_version(kv[0])
            )
        },
        "release_dates": {
            release: _dated(release, today)
            for release in sorted(by_release, key=parse_version)
        },
        "rules": published_rules,
        "integrations": integrations,
        **({"release_scans": current_release_scans} if current_release_scans else {}),
        "clean_domains": sorted(set(clean_domains)),
        "clean_cards": sorted(set(clean_cards)),
        **({"unverified_minified_cards": sorted(set(unverified_minified_cards))} if unverified_minified_cards else {}),
        **({"zero_file_card_scans": sorted(zero_file_card_scans)} if zero_file_card_scans else {}),
        **({"ambiguous_card_names": ambiguous_cards} if ambiguous_cards else {}),
        **({"ambiguous_clean_cards": ambiguous_clean_cards} if ambiguous_clean_cards else {}),
        **({"card_hashes": card_hashes} if card_hashes else {}),
        "unreachable_domains": sorted(set(unreachable)),
    }
    return payload


def build_rules_history(
    rules_doc: dict[str, Any],
    *,
    now: str | None = None,
) -> dict[str, Any]:
    """Build the expired-rules archive sidecar for laggard upgraders."""
    generated = now or utc_now_iso()
    floor, floor_source = floor_from_payload(rules_doc)
    expired_rules = [
        {k: v for k, v in rule.items() if v is not None and v != ""}
        for rule in rules_doc.get("rules", [])
        if not is_pending(rule["breaks_in"], floor)
    ]
    expired_rules.sort(key=lambda r: (parse_version(r["breaks_in"]), r["id"]))
    return {
        "schema": SCHEMA_VERSION,
        "generated_utc": generated,
        "core_version": rules_doc.get("core_version", ""),
        "pending_floor": floor,
        "pending_floor_source": floor_source,
        "rules_count": len(expired_rules),
        "rules": expired_rules,
    }


def write_rules_history(output_dir: Path, payload: dict[str, Any]) -> Path:
    """Write ``rules-history.json`` to ``output_dir``."""
    return write_json(output_dir / "rules-history.json", payload, indent=1)


def build_badges(
    payload: dict[str, Any],
    findings_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact Shields.io-ready per-repository summary."""
    repos: dict[str, dict[str, Any]] = {}
    for entry in payload.get("integrations", []):
        full_name = entry["full_name"]
        count = len(entry.get("findings") or [])
        earliest = entry.get("earliest_breaks_in", "")
        days = entry.get("days_until")
        if days is not None and days < 0:
            color = "red"
        elif days is not None and days <= 90:
            color = "orange"
        else:
            color = "yellow"
        repos[full_name] = {
            "schemaVersion": 1,
            "label": "breakage radar",
            "message": f"{earliest} ({count} finding{'s' if count != 1 else ''})",
            "color": color,
            "status": "affected",
            "breaks_in": earliest,
            "findings": count,
        }
    if findings_doc is not None:
        for full_name, record in sorted(findings_doc.get("repos", {}).items()):
            if full_name in repos or record.get("status") != "scanned" or record.get("findings"):
                continue
            category = record.get("category") or "integration"
            is_unverified = category == "plugin" and _is_unverified_plugin(record)
            if is_unverified:
                repos[full_name] = {
                    "schemaVersion": 1,
                    "label": "breakage radar",
                    "message": "unverified (minified)",
                    "color": "lightgrey",
                    "status": "unverified_minified",
                }
            else:
                repos[full_name] = {
                    "schemaVersion": 1,
                    "label": "breakage radar",
                    "message": "clean",
                    "color": "brightgreen",
                    "status": "clean",
                }
    return {
        "schema": SCHEMA_VERSION,
        "generated_utc": payload.get("generated_utc") or utc_now_iso(),
        "repos": dict(sorted(repos.items())),
    }


def write_badges(output_dir: Path, payload: dict[str, Any]) -> Path:
    """Write ``badges.json`` to ``output_dir``."""
    return write_json(output_dir / "badges.json", payload, indent=None)


# --------------------------------------------------------------------------- #
# static board
# --------------------------------------------------------------------------- #

PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<script>
(function () {{
  try {{
    var p = new URLSearchParams(window.location.search);
    if (p.get("embed") === "1") document.documentElement.dataset.embed = "1";
    var t = window.localStorage.getItem("booyaka:theme");
    if (t === "dark" || t === "light") {{
      document.documentElement.dataset.theme = t;
      var m = document.querySelector('meta[name="color-scheme"]');
      if (m) m.content = t;
    }}
  }} catch (_e) {{}}
}})();
</script>
<title>Breakage Radar for Home Assistant</title>
<meta name="description" content="Which HACS custom integrations stop working, and in which Home Assistant release.">
<link rel="alternate" type="application/rss+xml" title="Breakage Radar: announced removals" href="feed.xml">
<style>
/* Booyaka Design System v3 - Pure Paper / Crisp Obsidian - Shell A (Radar / Audit) */
:root {{
  color-scheme: light dark;
  --bg: #f8f8f9;
  --surface: #ffffff;
  --surface-2: #ffffff;
  --surface-subtle: #f1f1f3;
  --surface-hover: #e8e8ec;
  --border: rgba(15, 15, 20, 0.08);
  --border-strong: rgba(15, 15, 20, 0.16);
  --ink: #111113;
  --ink-2: #52525b;
  --ink-3: #71717a;

  --accent: #d94e2a;
  --accent-hover: #c2411f;
  --accent-soft: rgba(217, 78, 42, 0.10);
  --accent-ink: #9f3216;
  --on-accent: #ffffff;

  --forest: #15803d;
  --forest-soft: rgba(21, 128, 61, 0.10);
  --forest-ink: #14532d;

  --ochre: #b45309;
  --ochre-soft: rgba(180, 83, 9, 0.11);
  --ochre-ink: #78350f;

  --crimson: #dc2626;
  --crimson-soft: rgba(220, 38, 38, 0.10);
  --crimson-ink: #991b1b;

  --steel: #0369a1;
  --steel-soft: rgba(3, 105, 161, 0.10);
  --steel-ink: #0c4a6e;

  --pause: #52525b;
  --pause-soft: #f1f1f3;
  --pause-ink: #27272a;

  --switch-off: #d4d4d8;
  --switch-thumb: #ffffff;
  --scrim: rgba(15, 15, 20, 0.34);

  --shadow-sm: 0 1px 2px rgba(15, 15, 20, 0.05);
  --shadow-md: 0 10px 28px rgba(15, 15, 20, 0.10);
  --radius-sm: 6px;
  --radius: 10px;
  --topbar-h: 46px;
  --radar-header-h: 88px;
  --font-ui: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  --font-prose: ui-serif, Georgia, "Iowan Old Style", Cambria, serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;

  accent-color: var(--accent);
}}
:root:has(> head > meta[name="color-scheme"][content="dark"]) {{ color-scheme: dark; }}
:root:has(> head > meta[name="color-scheme"][content="light"]) {{ color-scheme: light; }}

@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --bg: #0c0c0d;
    --surface: #131315;
    --surface-2: #1a1a1d;
    --surface-subtle: #1f1f23;
    --surface-hover: #27272c;
    --border: rgba(255, 255, 255, 0.08);
    --border-strong: rgba(255, 255, 255, 0.15);
    --ink: #f4f4f6;
    --ink-2: #a1a1aa;
    --ink-3: #7c7c86;

    --accent: #f06a43;
    --accent-hover: #f5805d;
    --accent-soft: rgba(240, 106, 67, 0.14);
    --accent-ink: #ffb39b;
    --on-accent: #0c0c0d;

    --forest: #34d399;
    --forest-soft: rgba(52, 211, 153, 0.13);
    --forest-ink: #a7f3d0;

    --ochre: #fbbf24;
    --ochre-soft: rgba(251, 191, 36, 0.14);
    --ochre-ink: #fde68a;

    --crimson: #f87171;
    --crimson-soft: rgba(248, 113, 113, 0.14);
    --crimson-ink: #fecaca;

    --steel: #60a5fa;
    --steel-soft: rgba(96, 165, 250, 0.14);
    --steel-ink: #bfdbfe;

    --pause: #a1a1aa;
    --pause-soft: #1f1f23;
    --pause-ink: #d4d4d8;

    --switch-off: #323238;
    --switch-thumb: #f4f4f6;
    --scrim: rgba(0, 0, 0, 0.56);

    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35), 0 1px 0 rgba(255, 255, 255, 0.04) inset;
    --shadow-md: 0 12px 32px rgba(0, 0, 0, 0.50);
  }}
}}

html[data-theme="dark"] {{
  color-scheme: dark;
  --bg: #0c0c0d;
  --surface: #131315;
  --surface-2: #1a1a1d;
  --surface-subtle: #1f1f23;
  --surface-hover: #27272c;
  --border: rgba(255, 255, 255, 0.08);
  --border-strong: rgba(255, 255, 255, 0.15);
  --ink: #f4f4f6;
  --ink-2: #a1a1aa;
  --ink-3: #7c7c86;

  --accent: #f06a43;
  --accent-hover: #f5805d;
  --accent-soft: rgba(240, 106, 67, 0.14);
  --accent-ink: #ffb39b;
  --on-accent: #0c0c0d;

  --forest: #34d399;
  --forest-soft: rgba(52, 211, 153, 0.13);
  --forest-ink: #a7f3d0;

  --ochre: #fbbf24;
  --ochre-soft: rgba(251, 191, 36, 0.14);
  --ochre-ink: #fde68a;

  --crimson: #f87171;
  --crimson-soft: rgba(248, 113, 113, 0.14);
  --crimson-ink: #fecaca;

  --steel: #60a5fa;
  --steel-soft: rgba(96, 165, 250, 0.14);
  --steel-ink: #bfdbfe;

  --pause: #a1a1aa;
  --pause-soft: #1f1f23;
  --pause-ink: #d4d4d8;

  --switch-off: #323238;
  --switch-thumb: #f4f4f6;
  --scrim: rgba(0, 0, 0, 0.56);

  --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35), 0 1px 0 rgba(255, 255, 255, 0.04) inset;
  --shadow-md: 0 12px 32px rgba(0, 0, 0, 0.50);
}}

* {{ box-sizing: border-box; }}
html, body {{ margin: 0; padding: 0; }}
body {{
  background: var(--bg);
  color: var(--ink);
  overflow-wrap: break-word;
  font: 13.5px/1.45 var(--font-ui);
  -webkit-font-smoothing: antialiased;
}}
button, input, select, textarea {{ font: inherit; color: inherit; }}
:where(a, code, td.mono) {{ overflow-wrap: anywhere; }}
:where(a, button, input, select, textarea, summary, [tabindex]):focus-visible {{
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}}
.hidden {{ display: none !important; }}
.mono {{ font-family: var(--font-mono); font-variant-numeric: tabular-nums; }}
.prose {{ font: 15.5px/1.65 var(--font-prose); color: var(--ink); }}

a {{
  color: var(--accent-ink);
  text-decoration: none;
}}
a:hover {{ text-decoration: underline; text-decoration-color: var(--accent); text-underline-offset: 2px; }}

/* Sticky Top Instrument Bar + Metric Ledger */
.radar-header {{
  position: sticky;
  top: 0;
  z-index: 30;
  background: var(--surface);
  box-shadow: var(--shadow-sm);
}}
.topbar {{
  height: var(--topbar-h);
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  align-items: center;
  padding: 0 16px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  gap: 12px;
}}
.topbar-left {{
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}}
.brand-mark {{
  display: block;
  width: 16px;
  height: 16px;
  color: var(--ink);
  flex-shrink: 0;
}}
.brand-name {{
  font-size: 14px;
  font-weight: 650;
  letter-spacing: -0.025em;
  color: var(--ink);
  line-height: 1;
  white-space: nowrap;
  text-decoration: none;
}}
.brand-name:hover {{ text-decoration: none; color: var(--ink); }}
.brand-sep {{
  color: var(--border-strong);
  font-family: var(--font-mono);
  font-size: 11px;
}}
.brand-sub {{
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: var(--ink-3);
  white-space: nowrap;
}}
.brand-ver {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 10.5px;
  color: var(--ink-3);
  padding: 1px 6px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  white-space: nowrap;
}}
.topbar-tabs {{
  display: flex;
  align-items: stretch;
  height: var(--topbar-h);
  gap: 2px;
}}
.mode-tab {{
  position: relative;
  border: 0;
  background: transparent;
  color: var(--ink-2);
  padding: 0 14px;
  height: 100%;
  display: inline-flex;
  align-items: center;
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  cursor: pointer;
  white-space: nowrap;
  text-decoration: none;
  transition: color 0.12s ease, background 0.12s ease;
}}
.mode-tab:hover {{
  color: var(--ink);
  background: var(--surface-subtle);
  text-decoration: none;
}}
.mode-tab.active {{
  color: var(--ink);
  box-shadow: inset 0 -2px 0 var(--accent);
}}
.topbar-right {{
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  min-width: 0;
}}
.telemetry-btn {{
  display: inline-flex;
  align-items: center;
  padding: 0;
  height: 28px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  cursor: pointer;
  overflow: hidden;
  transition: border-color 0.12s ease, background 0.12s ease;
}}
.telemetry-btn:hover {{
  border-color: var(--border-strong);
  background: var(--surface-hover);
}}
.telem-seg {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 0 9px;
  height: 100%;
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.03em;
  color: var(--ink-2);
  white-space: nowrap;
}}
.telem-seg + .telem-seg {{ border-left: 1px solid var(--border); }}
.telem-dot {{
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ink-3);
  flex-shrink: 0;
}}
.telem-ok {{ color: var(--forest-ink); }}
.telem-ok .telem-dot {{ background: var(--forest); }}
.telem-warn {{ color: var(--ochre-ink); }}
.telem-warn .telem-dot {{ background: var(--ochre); }}
.telem-err {{ color: var(--crimson-ink); }}
.telem-err .telem-dot {{ background: var(--crimson); }}

.icon-btn {{
  width: 28px;
  height: 28px;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink-2);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  flex-shrink: 0;
  transition: color 0.12s ease, border-color 0.12s ease, background 0.12s ease;
}}
.icon-btn:hover {{
  color: var(--ink);
  border-color: var(--border-strong);
  background: var(--surface-subtle);
}}

/* Inline Hairline Metric Ledger */
.metric-bar {{
  display: flex;
  align-items: center;
  padding: 0 16px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  overflow-x: auto;
  scrollbar-width: thin;
}}
.metric-ledger.stats {{
  display: inline-flex;
  align-items: stretch;
  flex-wrap: nowrap;
  gap: 0;
  margin: 0;
  padding: 0;
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}}
.metric-ledger .stat {{
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  padding: 8px 14px;
  white-space: nowrap;
  background: transparent;
  border: 0;
  border-radius: 0;
}}
.metric-ledger .stat:first-child {{ padding-left: 0; }}
.metric-ledger .stat + .stat {{ border-left: 1px solid var(--border); }}
.metric-ledger .stat b {{
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ink);
  line-height: 1.2;
}}
.metric-ledger .stat span {{
  font-size: 10px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.07em;
  color: var(--ink-3);
}}
.metric-ledger .stat.tone-err b {{ color: var(--crimson); }}
.metric-ledger .stat.tone-warn b {{ color: var(--ochre); }}
.metric-ledger .stat.tone-ok b {{ color: var(--forest); }}
.metric-ledger .stat.tone-info b {{ color: var(--steel); }}

/* Main Content Container */
.radar-main {{
  max-width: 1220px;
  margin: 0 auto;
  padding: 18px clamp(14px, 3vw, 22px) max(48px, env(safe-area-inset-bottom, 0px));
}}
.intro-strip {{
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 16px;
  align-items: center;
  padding: 14px 16px;
  margin-bottom: 14px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow-sm);
}}
.intro-title {{
  margin: 0 0 4px;
  font-size: 18px;
  font-weight: 650;
  letter-spacing: -0.025em;
  color: var(--ink);
  text-wrap: balance;
}}
.sub {{
  color: var(--ink-2);
  margin: 0;
  font-size: 13px;
  max-width: 78ch;
}}
.cta {{
  margin: 6px 0 0;
  font-size: 12.5px;
  color: var(--ink-2);
}}
.hero-callout {{
  padding: 10px 14px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  border-left: 3px solid var(--ochre);
  background: var(--ochre-soft);
  color: var(--ochre-ink);
  white-space: nowrap;
  text-align: right;
}}
.hero-callout.hero-clear {{
  border-left-color: var(--forest);
  background: var(--forest-soft);
  color: var(--forest-ink);
}}
.hero {{
  margin: 0;
  font-size: 12.5px;
  font-weight: 500;
}}
.hero b {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 18px;
  font-weight: 700;
  display: block;
  line-height: 1.1;
  margin-bottom: 2px;
  color: inherit;
}}

/* Section Headers */
.sec-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 0 0 10px;
}}
.sec-title {{
  margin: 0;
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.09em;
  text-transform: uppercase;
  color: var(--ink-3);
}}
.field-hint {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11px;
  color: var(--ink-3);
}}

/* Stack Upgrade Check Panel */
.stack-panel {{
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow-sm);
  padding: 10px 14px;
  margin: 0 0 16px;
}}
.stack-panel summary {{
  cursor: pointer;
  font-weight: 600;
  font-size: 13px;
  padding: 2px 0;
  color: var(--ink);
  list-style-position: inside;
}}
.stack-panel[open] summary {{ margin-bottom: 6px; }}
.stack-panel textarea {{
  width: 100%;
  background: var(--bg);
  color: var(--ink);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  font-family: var(--font-mono);
  font-size: 12px;
  margin: 6px 0 8px;
  resize: vertical;
}}
.stack-actions {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}}
.stack-actions select {{
  width: auto;
  min-width: 180px;
}}
.bar-btn {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  padding: 5px 11px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  font-size: 12px;
  font-weight: 600;
  text-decoration: none;
  cursor: pointer;
  white-space: nowrap;
  min-block-size: 32px;
  transition: background 0.12s ease, border-color 0.12s ease;
}}
.bar-btn:hover:not(:disabled) {{
  background: var(--surface-subtle);
  border-color: var(--ink-3);
  text-decoration: none;
}}
.bar-btn-primary {{
  background: var(--accent);
  border-color: var(--accent);
  color: var(--on-accent);
}}
.bar-btn-primary:hover:not(:disabled) {{
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}}
.bar-btn-xs {{
  padding: 3px 8px;
  min-block-size: 26px;
  font-size: 11.5px;
}}
.verdict {{
  margin-top: 10px;
  padding: 8px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  border-left: 3px solid var(--border-strong);
  background: var(--surface-subtle);
  font-size: 12.5px;
}}
.verdict.ok {{
  border-left-color: var(--forest);
  background: var(--forest-soft);
  color: var(--forest-ink);
}}
.verdict.warn {{
  border-left-color: var(--ochre);
  background: var(--ochre-soft);
  color: var(--ochre-ink);
}}

/* Single-Line Filter Toolbar */
.toolbar {{
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin: 0 0 8px;
}}
.seg-bar {{
  display: inline-flex;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  padding: 2px;
  gap: 2px;
  flex-shrink: 0;
}}
.seg-opt {{
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-2);
  padding: 3px 10px;
  border-radius: 4px;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.1s ease, color 0.1s ease, border-color 0.1s ease;
}}
.seg-opt:hover {{ color: var(--ink); }}
.seg-opt.active {{
  background: var(--surface);
  color: var(--ink);
  border-color: var(--border-strong);
  box-shadow: var(--shadow-sm);
}}
.toggle-chip {{
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-2);
  padding: 4px 10px 4px 7px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  cursor: pointer;
  user-select: none;
  flex-shrink: 0;
  transition: border-color 0.12s ease, color 0.12s ease;
}}
.toggle-chip:hover {{ border-color: var(--border-strong); color: var(--ink); }}
.sw-control {{
  position: relative;
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
}}
.sw-input {{
  position: absolute;
  opacity: 0;
  width: 28px;
  height: 16px;
  margin: 0;
  cursor: pointer;
}}
.sw-track {{
  width: 28px;
  height: 16px;
  border-radius: 999px;
  background: var(--switch-off);
  border: 1px solid var(--border-strong);
  position: relative;
  transition: background 0.14s ease, border-color 0.14s ease;
}}
.sw-thumb {{
  position: absolute;
  top: 1px;
  left: 1px;
  width: 12px;
  height: 12px;
  border-radius: 50%;
  background: var(--switch-thumb);
  transition: transform 0.14s cubic-bezier(0.2, 0.8, 0.2, 1);
}}
.sw-input:checked + .sw-track {{
  background: var(--accent);
  border-color: var(--accent);
}}
.sw-input:checked + .sw-track .sw-thumb {{ transform: translateX(12px); }}
.sw-input:focus-visible + .sw-track {{ outline: 2px solid var(--accent); outline-offset: 2px; }}

.controls {{
  display: grid;
  grid-template-columns: minmax(0, 2fr) repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 8px;
}}
.controls > * {{ min-width: 0; }}
.toolbar .search-input {{
  margin-left: auto;
  flex: 1 1 240px;
  min-width: 180px;
}}
input[type="search"], select {{
  background: var(--surface);
  color: var(--ink);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  padding: 5px 10px;
  font: inherit;
  font-size: 12.5px;
  width: 100%;
  min-block-size: 32px;
}}
select {{
  text-overflow: ellipsis;
  padding-right: 26px;
  appearance: none;
  -webkit-appearance: none;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 16 16' fill='none'%3E%3Cpath d='M4 6l4 4 4-4' stroke='%2371717a' stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 8px center;
  cursor: pointer;
}}
.filter-bar {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 0 0 16px;
  min-height: 22px;
}}
.filter-bar .note {{ margin: 0; font-family: var(--font-mono); font-variant-numeric: tabular-nums; font-size: 11.5px; }}
.btn-link {{
  background: var(--surface);
  border: 1px solid var(--border-strong);
  color: var(--accent-ink);
  border-radius: var(--radius-sm);
  padding: 3px 9px;
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}}
.btn-link:hover {{ border-color: var(--accent); background: var(--accent-soft); }}
#filter-empty button {{
  background: var(--surface);
  color: var(--ink);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  padding: 5px 11px;
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  margin-left: 8px;
}}
#filter-empty button:hover {{ border-color: var(--accent); color: var(--accent-ink); }}

/* Buckets & Release Sections */
.bucket-h {{
  font-size: 16px;
  font-weight: 650;
  letter-spacing: -0.02em;
  margin: 28px 0 14px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border);
  color: var(--ink);
}}
details.bucket {{ margin: 28px 0 24px; }}
details.bucket > summary {{
  cursor: pointer;
  font-size: 16px;
  font-weight: 650;
  letter-spacing: -0.02em;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border);
  list-style-position: outside;
  color: var(--ink);
}}
details.bucket[open] > summary {{ margin-bottom: 14px; }}

section.release {{
  margin-bottom: 26px;
  content-visibility: auto;
  contain-intrinsic-size: auto 420px;
}}
section.release > h2 {{
  font-size: 14.5px;
  font-weight: 650;
  letter-spacing: -0.015em;
  margin: 0 0 6px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  color: var(--ink);
  text-wrap: balance;
}}
.pill {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  color: var(--ink-2);
}}
section.release[data-urgency="err"] > h2 .pill {{ background: var(--crimson-soft); color: var(--crimson-ink); }}
section.release[data-urgency="warn"] > h2 .pill {{ background: var(--ochre-soft); color: var(--ochre-ink); }}
section.release[data-urgency="info"] > h2 .pill {{ background: var(--steel-soft); color: var(--steel-ink); }}
section.release[data-urgency="ok"] > h2 .pill {{ background: var(--forest-soft); color: var(--forest-ink); }}

.rulelist {{
  margin: 6px 0 12px;
  padding: 8px 12px;
  list-style: none;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  color: var(--ink-2);
  font-size: 12.5px;
}}
.rulelist li {{ padding: 4px 0; border-bottom: 1px solid var(--border); }}
.rulelist li:last-child {{ border-bottom: 0; padding-bottom: 0; }}
.rulelist li:first-child {{ padding-top: 0; }}
.rulelist code {{ color: var(--ink); font-family: var(--font-mono); font-size: 12px; }}
.reports {{ display: block; color: var(--ochre-ink); font-size: 12px; }}
.replacement {{ display: block; color: var(--forest-ink); margin-top: 2px; font-size: 12px; }}
.hint {{ color: var(--forest-ink); }}

/* Hairline Ledger Table with 3px Left Semantic Bars */
.table-wrap {{
  container: table-wrap / inline-size;
  max-inline-size: 100%;
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface);
  box-shadow: var(--shadow-sm);
}}
table {{ width: 100%; border-collapse: collapse; background: var(--surface); }}
th, td {{
  text-align: left;
  padding: 8px 11px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
  font-size: 12.5px;
}}
th {{
  user-select: none;
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--ink-3);
  background: var(--surface-subtle);
  white-space: nowrap;
}}
tbody tr {{ transition: background 0.08s ease; }}
tbody tr:hover {{ background: var(--surface-subtle); }}
tbody tr[data-severity="err"] td:first-child {{ box-shadow: inset 3px 0 0 var(--crimson); }}
tbody tr[data-severity="warn"] td:first-child {{ box-shadow: inset 3px 0 0 var(--ochre); }}
tbody tr[data-severity="info"] td:first-child {{ box-shadow: inset 3px 0 0 var(--steel); }}
tbody tr[data-severity="ok"] td:first-child {{ box-shadow: inset 3px 0 0 var(--forest); }}
tbody tr:last-child td {{ border-bottom: none; }}
.th-sort {{
  background: none;
  border: 0;
  padding: 0;
  font: inherit;
  text-transform: inherit;
  letter-spacing: inherit;
  color: inherit;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}}
.th-sort:hover, th[aria-sort="ascending"] .th-sort, th[aria-sort="descending"] .th-sort {{ color: var(--ink); }}
th[aria-sort="ascending"] .th-sort::after {{ content: "\\25B2"; font-size: 9px; color: var(--accent); }}
th[aria-sort="descending"] .th-sort::after {{ content: "\\25BC"; font-size: 9px; color: var(--accent); }}
@media (min-width: 960px) {{
  .table-wrap {{ overflow-x: clip; }}
  thead th {{
    position: sticky;
    top: var(--radar-header-h, 88px);
    background: var(--surface-subtle);
    z-index: 2;
    box-shadow: inset 0 -1px 0 var(--border);
  }}
}}
td.mono, code {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11.5px;
}}
td[data-label="Stars"] {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--ink-2);
  white-space: nowrap;
}}
td[data-label="Findings"] {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}}
td[data-label="Actions"] {{
  width: 72px;
  text-align: right;
  white-space: nowrap;
}}
.hit {{ display: block; color: var(--ink-2); line-height: 1.5; }}
.hit code {{ color: var(--ink); }}
.empty {{
  color: var(--ink-2);
  padding: 20px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  font-size: 13px;
}}

/* Status Badges & Semantic Confidence Pills */
.conf-high {{ color: var(--crimson-ink); }}
.conf-medium {{ color: var(--ochre-ink); }}
.conf-low, .conf-info {{ color: var(--steel-ink); }}
.conf-tag {{
  display: inline-block;
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  padding: 1px 6px;
  border-radius: 4px;
  margin-left: 4px;
  vertical-align: middle;
}}
.conf-high .conf-tag {{ background: var(--crimson-soft); color: var(--crimson-ink); }}
.conf-medium .conf-tag {{ background: var(--ochre-soft); color: var(--ochre-ink); }}
.conf-low .conf-tag, .conf-info .conf-tag {{ background: var(--steel-soft); color: var(--steel-ink); }}

.cat {{
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 700;
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: var(--ink-2);
  margin: 3px 5px 0 0;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  display: inline-block;
}}
.badge {{
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: var(--ink-2);
  margin: 3px 5px 0 0;
  display: inline-flex;
  align-items: center;
  vertical-align: middle;
  text-decoration: none;
}}
td[data-label="Repository"] > a {{ margin-right: 6px; font-weight: 600; }}
.badge-archived {{
  background: var(--crimson-soft);
  color: var(--crimson-ink);
  border-color: transparent;
}}
.badge-issue {{
  background: var(--ochre-soft);
  color: var(--ochre-ink);
  border-color: transparent;
}}
.badge-pr {{
  background: var(--forest-soft);
  color: var(--forest-ink);
  border-color: transparent;
}}
.badge-closed {{
  background: var(--pause-soft);
  color: var(--pause-ink);
  border: 1px dashed var(--border-strong);
}}
.badge-draft {{
  background: var(--accent-soft);
  color: var(--accent-ink);
  border: 1px solid transparent;
  cursor: pointer;
  font-family: var(--font-mono);
  min-block-size: 22px;
}}
.badge-draft:hover {{ border-color: var(--accent); }}

/* Footer */
.radar-footer {{
  max-width: 1220px;
  margin: 0 auto;
  padding: 16px clamp(14px, 3vw, 22px) max(42px, env(safe-area-inset-bottom, 0px));
  border-top: 1px solid var(--border);
  color: var(--ink-3);
  font-size: 12px;
  display: grid;
  gap: 6px;
}}
.radar-footer p {{ margin: 0; }}
.footer-meta {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11px;
  color: var(--ink-3);
}}
.note {{ color: var(--ink-3); font-size: 12.5px; margin: 0 0 12px; }}

/* Slide-Over Detail Drawer */
.drawer-scrim {{
  position: fixed;
  inset: 0;
  background: var(--scrim);
  z-index: 60;
}}
.slide-drawer {{
  position: fixed;
  top: 0;
  right: 0;
  bottom: 0;
  width: min(460px, 100vw);
  background: var(--surface);
  border-left: 1px solid var(--border-strong);
  box-shadow: var(--shadow-md);
  z-index: 70;
  display: flex;
  flex-direction: column;
  transform: translateX(100%);
  transition: transform 0.18s cubic-bezier(0.2, 0.8, 0.2, 1);
}}
.slide-drawer.open {{ transform: translateX(0); }}
.drawer-head {{
  height: var(--topbar-h);
  padding: 0 14px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-shrink: 0;
}}
.drawer-head h2 {{
  margin: 0;
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.drawer-summary {{
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  border-bottom: 1px solid var(--border);
  background: var(--surface-subtle);
  flex-shrink: 0;
}}
.drawer-stat {{
  padding: 10px 14px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}}
.drawer-stat + .drawer-stat {{ border-left: 1px solid var(--border); }}
.drawer-stat-k {{
  font-family: var(--font-mono);
  font-size: 10px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-3);
}}
.drawer-stat-v {{
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 12px;
  font-weight: 650;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.drawer-body {{
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}}
.drawer-prose {{
  margin: 0;
  padding: 11px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg);
  font-size: 14px;
}}
.drawer-findings {{
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg);
  padding: 10px 12px;
  display: grid;
  gap: 6px;
  font-size: 12.5px;
}}
.drawer-links {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.code-pre {{
  margin: 0;
  padding: 12px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11.5px;
  line-height: 1.55;
  overflow-x: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--ink-2);
}}

/* Keyboard Shortcuts Popover */
kbd {{
  font-family: var(--font-mono);
  font-size: 11px;
  padding: 1px 5px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  background: var(--surface-subtle);
  color: var(--ink);
}}
.shortcuts-popover {{
  position: fixed;
  right: 16px;
  top: 54px;
  width: 280px;
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  box-shadow: var(--shadow-md);
  padding: 12px 14px;
  z-index: 55;
}}
.shortcuts-popover h2 {{
  margin: 0 0 8px;
  padding-bottom: 7px;
  border-bottom: 1px solid var(--border);
  font-family: var(--font-mono);
  font-size: 11px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-2);
  display: flex;
  justify-content: space-between;
  align-items: center;
}}
.shortcut-row {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 4px 0;
  font-size: 12px;
  color: var(--ink-2);
}}

/* Embed Mode (?embed=1) */
html[data-embed="1"] [data-hide-embed] {{ display: none !important; }}

/* Responsive Layout */
@media (max-width: 900px) {{
  .intro-strip {{ grid-template-columns: 1fr; }}
  .hero-callout {{ text-align: left; white-space: normal; }}
  .controls {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
  .controls #q {{ grid-column: 1 / -1; }}
  .toolbar .search-input {{ margin-left: 0; flex: 1 1 100%; }}
}}
@media (max-width: 720px) {{
  .topbar {{ grid-template-columns: 1fr auto; height: auto; padding: 8px 12px 0; }}
  .topbar-tabs {{ grid-column: 1 / -1; order: 3; height: 38px; margin-top: 4px; border-top: 1px solid var(--border); overflow-x: auto; }}
  .brand-ver {{ display: none; }}
}}
@media (max-width: 540px) {{
  .controls {{ grid-template-columns: 1fr; }}
  .stack-actions select, .stack-actions button {{ width: 100%; }}
}}
@container table-wrap (width < 720px) {{
  .table-wrap {{ border: none; background: transparent; box-shadow: none; }}
  table, thead, tbody, td {{ display: block; width: 100%; }}
  thead {{ display: none; }}
  table {{ background: transparent; }}
  tbody tr {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 6px 12px;
    width: 100%;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 10px 12px;
    margin-bottom: 10px;
    box-shadow: var(--shadow-sm);
  }}
  tbody tr[data-severity="err"] {{ border-left: 3px solid var(--crimson); }}
  tbody tr[data-severity="warn"] {{ border-left: 3px solid var(--ochre); }}
  tbody tr[data-severity="info"] {{ border-left: 3px solid var(--steel); }}
  tbody tr[data-severity="ok"] {{ border-left: 3px solid var(--forest); }}
  tbody tr[data-severity] td:first-child {{ box-shadow: none; }}
  tr:last-child {{ margin-bottom: 0; }}
  td {{ border-bottom: none; padding: 2px 0; min-width: 0; }}
  td:nth-child(1), td:nth-child(2), td:nth-child(6), td:nth-child(7) {{ grid-column: 1 / -1; }}
  td[data-label="Actions"] {{ width: auto; text-align: left; padding-top: 6px; }}
  td[data-label]::before {{
    content: attr(data-label);
    display: block;
    font-family: var(--font-mono);
    font-size: 10px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--ink-3);
    margin-bottom: 2px;
  }}
  td[data-label="Actions"]::before {{ display: none; }}
}}
@media (pointer: coarse) {{
  input, select, .stack-actions button, .stack-panel summary, details.bucket > summary, .btn-link, #filter-empty button, .th-sort, .seg-opt, .bar-btn {{
    min-block-size: 44px;
  }}
  .badge-draft {{ min-block-size: 32px; padding: 4px 10px; }}
}}
</style>
</head>
<body>
<div class="radar-header" id="radar-header">
  <header class="topbar">
    <div class="topbar-left" data-hide-embed>
      <svg class="brand-mark" width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <rect x="0.75" y="0.75" width="14.5" height="14.5" rx="2" stroke="currentColor" stroke-width="1.25"/>
        <rect x="3" y="3" width="5.5" height="5.5" rx="0.75" fill="var(--accent)"/>
        <line x1="10.25" y1="3.5" x2="13" y2="3.5" stroke="currentColor" stroke-width="1.25" stroke-linecap="square"/>
        <line x1="10.25" y1="6.5" x2="13" y2="6.5" stroke="currentColor" stroke-width="1.25" stroke-linecap="square"/>
        <line x1="3" y1="11.5" x2="13" y2="11.5" stroke="currentColor" stroke-width="1.25" stroke-linecap="square"/>
      </svg>
      <a href="#findings-top" class="brand-name">breakage-radar</a>
      <span class="brand-sep" aria-hidden="true">/</span>
      <span class="brand-sub">RADAR</span>
      <span class="brand-ver">HA {latest_or_core}</span>
    </div>

    <nav class="topbar-tabs" aria-label="Audit views">
      <a href="#findings-top" class="mode-tab active" data-nav="findings">Findings</a>
      <a href="#my-stack" class="mode-tab" data-nav="stack">Upgrade check</a>
      {deadlines_nav}
      <a href="feed.xml" class="mode-tab" data-hide-embed>RSS</a>
    </nav>

    <div class="topbar-right">
      <button type="button" class="telemetry-btn" id="open-summary" title="Scan snapshot metadata">
        <span class="telem-seg {hero_telem_class}"><span class="telem-dot"></span>SNAPSHOT</span>
        <span class="telem-seg">{generated_date}</span>
      </button>
      <button type="button" class="icon-btn" id="shortcuts-toggle" aria-label="Keyboard shortcuts" title="Keyboard shortcuts (?)">?</button>
      <button type="button" class="icon-btn" id="theme-toggle" data-hide-embed aria-label="Switch light/dark theme" title="Switch light/dark theme">
        <svg id="icon-sun" class="hidden" width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <circle cx="8" cy="8" r="3" stroke="currentColor" stroke-width="1.35"/>
          <path d="M8 1.75v1.5M8 12.75v1.5M1.75 8h1.5M12.75 8h1.5M3.6 3.6l1.05 1.05M11.35 11.35l1.05 1.05M12.4 3.6l-1.05 1.05M4.65 11.35L3.6 12.4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>
        </svg>
        <svg id="icon-moon" width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M12.75 9.9A5.25 5.25 0 0 1 6.1 3.25a5.5 5.5 0 1 0 6.65 6.65z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>
        </svg>
      </button>
    </div>
  </header>

  <div class="metric-bar" aria-label="Audit metrics">
    <div class="metric-ledger stats">{stats}</div>
  </div>
</div>

<main class="radar-main" id="findings-top">
  <div class="intro-strip">
    <div>
      <h1 class="intro-title">Breakage Radar for Home Assistant</h1>
      <p class="sub">Which HACS custom integrations and Lovelace cards use Home Assistant APIs that are already scheduled for removal, and exactly which release removes them. Generated from a real crawl of the HACS catalogue and requested custom repositories; nothing here is hand-entered or simulated.</p>
      <p class="cta">This page is the whole catalogue. To see only what is installed on your own box, with a Repairs notice as each deadline nears, <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=Booyaka101&amp;repository=hass-breakage-radar&amp;category=integration">add the companion integration to HACS</a>, or read the <a href="https://github.com/Booyaka101/hass-breakage-radar">source and the rules</a>.</p>
    </div>
    <div class="hero-callout {hero_callout_class}">
      {hero}
    </div>
  </div>

  <details class="stack-panel" id="my-stack">
    <summary>My Installed Stack &amp; Upgrade Check ("Safe to Upgrade to 2027.X?")</summary>
    <p class="note">Runs 100% in your browser with zero uploads. Paste integration domains, <code>owner/repo</code> slugs, or Breakage Radar diagnostics JSON.</p>
    <textarea id="stack-input" rows="2" placeholder="Paste domains (e.g. ble_monitor, hacs), owner/repo slugs, or Breakage Radar diagnostics JSON..." aria-label="My Installed Stack"></textarea>
    <div class="stack-actions">
      <select id="target-release" aria-label="Safe to Upgrade Target">
        <option value="">Any target release</option>
        {target_options}
      </select>
      <button type="button" class="bar-btn bar-btn-primary" id="stack-apply">Apply Stack</button>
      <button type="button" class="bar-btn" id="stack-clear">Clear</button>
      <button type="button" class="bar-btn" id="stack-share">Copy Share Link</button>
      <span id="stack-share-status" class="note" aria-live="polite" style="margin:0;"></span>
    </div>
    <div id="stack-verdict" class="verdict" role="status" aria-live="polite" hidden></div>
  </details>

  <div class="sec-head">
    <h2 class="sec-title">01 / Compatibility Findings</h2>
    <span class="field-hint" id="header-match-hint"></span>
  </div>

  <div class="toolbar">
    <div class="seg-bar" role="group" aria-label="Severity filter">
      <button type="button" class="seg-opt active" data-conf-seg="" aria-pressed="true">All</button>
      <button type="button" class="seg-opt" data-conf-seg="high" aria-pressed="false">High</button>
      <button type="button" class="seg-opt" data-conf-seg="medium" aria-pressed="false">Med+</button>
    </div>

    <label class="toggle-chip">
      <span class="sw-control">
        <input type="checkbox" class="sw-input" id="hide-archived">
        <span class="sw-track" aria-hidden="true"><span class="sw-thumb"></span></span>
      </span>
      <span>Hide archived</span>
    </label>

    <input id="q" class="search-input" type="search" placeholder="Filter by repository, domain, or rule (press /)" aria-label="Filter">
  </div>

  <div class="controls">
    <select id="cat" aria-label="Category">
      <option value="">All categories</option>
      <option value="integration">Integrations only</option>
      <option value="plugin">Cards only</option>
      <option value="blueprint">Blueprints only</option>
    </select>
    <select id="conf" aria-label="Minimum confidence">
      <option value="">All confidences</option>
      <option value="high">High only</option>
      <option value="medium">High + medium</option>
    </select>
    <select id="rule-filter" aria-label="Rule Explorer">
      <option value="">All rules (Rule Explorer)</option>
      {rule_options}
    </select>
    <button type="button" class="bar-btn" id="jump-later" style="justify-content:center;">Expand all groups</button>
  </div>

  <div id="filter-bar" class="filter-bar"><span id="filter-status" class="note" aria-live="polite"></span><button type="button" id="filters-reset" class="btn-link" hidden>Reset filters</button></div>
{sections}
  <div id="filter-empty" class="empty" hidden>No repositories or announced removals match the active filters.<button type="button" id="empty-reset">Reset all filters</button></div>
</main>

<footer class="radar-footer" data-hide-embed>
  <p class="footer-meta">Index generated <strong>{generated}</strong> against Home Assistant core <strong>{core}</strong> &middot; Machine-readable: <a href="index.json">index.json</a> (schema 1) &middot; Zero CDN offline-first HTML.</p>
  <p>Christo Bosch / Booyaka101 &middot; <a href="https://github.com/Booyaka101/hass-breakage-radar">Booyaka101/hass-breakage-radar</a> &middot; <a href="https://github.com/sponsors/Booyaka101">Sponsor on GitHub</a>.</p>
  <p>A finding is a static-analysis result, not a guarantee of breakage. Rules marked <span class="conf-medium">medium</span> can match a same-named symbol from a different module when the receiver is only known at runtime.</p>
  <p>{gap}</p>
</footer>

<div class="drawer-scrim hidden" id="drawer-scrim"></div>
<aside class="slide-drawer" id="detail-drawer" role="dialog" aria-modal="true" aria-label="Finding details" aria-hidden="true">
  <div class="drawer-head">
    <h2 id="drawer-heading">Finding Detail</h2>
    <button type="button" class="icon-btn" id="drawer-close" aria-label="Close detail drawer">&times;</button>
  </div>
  <div class="drawer-summary">
    <div class="drawer-stat">
      <span class="drawer-stat-k" id="drawer-k1">Repository / Domain</span>
      <span class="drawer-stat-v" id="drawer-v1">-</span>
    </div>
    <div class="drawer-stat">
      <span class="drawer-stat-k" id="drawer-k2">Release / Severity</span>
      <span class="drawer-stat-v" id="drawer-v2">-</span>
    </div>
  </div>
  <div class="drawer-body">
    <p class="prose drawer-prose hidden" id="drawer-excerpt"></p>
    <div id="drawer-findings-wrap" class="hidden">
      <div class="sec-head"><h3 class="sec-title">01 / Matched Locations</h3></div>
      <div class="drawer-findings" id="drawer-findings"></div>
    </div>
    <div id="drawer-links-wrap" class="hidden">
      <div class="sec-head"><h3 class="sec-title">02 / Actions &amp; Links</h3></div>
      <div class="drawer-links" id="drawer-links"></div>
    </div>
    <div>
      <div class="sec-head"><h3 class="sec-title">Diagnostic Payload</h3></div>
      <pre class="code-pre" id="drawer-pre"></pre>
    </div>
  </div>
</aside>

<div class="shortcuts-popover hidden" id="shortcuts-popover" role="dialog" aria-label="Keyboard shortcuts">
  <h2><span>Shortcuts</span><button type="button" class="icon-btn" id="shortcuts-close" aria-label="Close shortcuts">&times;</button></h2>
  <div class="shortcut-row"><span>Focus filter search</span><kbd>/</kbd></div>
  <div class="shortcut-row"><span>Toggle shortcuts</span><kbd>?</kbd></div>
  <div class="shortcut-row"><span>Close drawer or popover</span><kbd>Esc</kbd></div>
</div>

<script id="radar-stack-meta" type="application/json">{stack_meta}</script>
<script id="radar-snapshot-meta" type="application/json">{snapshot_meta}</script>
<script>
const radarHeader = document.getElementById('radar-header');
function syncHeaderHeight() {{
  if (radarHeader) {{
    document.documentElement.style.setProperty('--radar-header-h', radarHeader.offsetHeight + 'px');
  }}
}}
syncHeaderHeight();
window.addEventListener('resize', syncHeaderHeight);

// Shared booyaka:theme persistence + cross-tab + same-origin postMessage sync
const themeBtn = document.getElementById('theme-toggle');
const iconSun = document.getElementById('icon-sun');
const iconMoon = document.getElementById('icon-moon');
const colorSchemeMeta = document.querySelector('meta[name="color-scheme"]');
function writeStorage(k, v) {{ try {{ window.localStorage.setItem(k, v); }} catch (_e) {{}} }}
function currentTheme() {{
  const t = document.documentElement.dataset.theme;
  if (t === 'dark' || t === 'light') return t;
  return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}}
function applyTheme(t, persist) {{
  if (t === 'dark' || t === 'light') {{
    document.documentElement.dataset.theme = t;
    if (colorSchemeMeta) colorSchemeMeta.content = t;
    if (persist) writeStorage('booyaka:theme', t);
  }} else {{
    delete document.documentElement.dataset.theme;
    if (colorSchemeMeta) colorSchemeMeta.content = 'light dark';
  }}
  syncThemeUI();
}}
function syncThemeUI() {{
  const dark = currentTheme() === 'dark';
  if (iconSun) iconSun.classList.toggle('hidden', !dark);
  if (iconMoon) iconMoon.classList.toggle('hidden', dark);
  if (themeBtn) themeBtn.title = dark ? 'Switch to Pure Paper (light)' : 'Switch to Crisp Obsidian (dark)';
}}
syncThemeUI();
if (themeBtn) {{
  themeBtn.addEventListener('click', () => {{
    applyTheme(currentTheme() === 'dark' ? 'light' : 'dark', true);
  }});
}}
window.addEventListener('storage', ev => {{
  if (ev.key === 'booyaka:theme') applyTheme(ev.newValue, false);
}});
window.addEventListener('message', ev => {{
  if (ev.origin !== window.location.origin) return;
  const msg = ev.data;
  if (msg && msg.type === 'booyaka:theme' && (msg.theme === 'dark' || msg.theme === 'light')) {{
    applyTheme(msg.theme, false);
  }}
}});

// Topbar quick nav active indicator
const navTabs = Array.from(document.querySelectorAll('.topbar-tabs .mode-tab[data-nav]'));
navTabs.forEach(tab => {{
  tab.addEventListener('click', () => {{
    navTabs.forEach(t => t.classList.toggle('active', t === tab));
    const href = tab.getAttribute('href') || '';
    if (href.startsWith('#')) {{
      const el = document.getElementById(href.slice(1));
      if (el && el.tagName === 'DETAILS') el.open = true;
    }}
  }});
}});

const q = document.getElementById('q'), conf = document.getElementById('conf');
const cat = document.getElementById('cat');
const ruleFilter = document.getElementById('rule-filter');
const hideArchived = document.getElementById('hide-archived');
const confSegBtns = Array.from(document.querySelectorAll('[data-conf-seg]'));
const stackInput = document.getElementById('stack-input');
const targetRelease = document.getElementById('target-release');
const stackVerdict = document.getElementById('stack-verdict');
const stackPanel = document.getElementById('my-stack');
const stackMeta = JSON.parse(document.getElementById('radar-stack-meta').textContent || '{{}}');
const snapshotMeta = JSON.parse(document.getElementById('radar-snapshot-meta').textContent || '{{}}');
const headerMatchHint = document.getElementById('header-match-hint');
const jumpLaterBtn = document.getElementById('jump-later');
const RANK = {{high: 3, medium: 2, low: 1, info: 0}};

function syncConfSeg() {{
  const val = conf ? conf.value : '';
  confSegBtns.forEach(btn => {{
    const on = btn.dataset.confSeg === val;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', String(on));
  }});
}}
function parseVer(v) {{
  return String(v || '').split('.').map(p => {{
    const m = /^\\d+/.exec(p);
    return m ? parseInt(m[0], 10) : 9999;
  }});
}}
function cmpVer(a, b) {{
  const pa = parseVer(a), pb = parseVer(b);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i++) {{
    const da = pa[i] || 0, db = pb[i] || 0;
    if (da !== db) return da - db;
  }}
  return 0;
}}
function parseStackTokens(raw) {{
  const text = (raw || '').trim();
  const tokens = new Set();
  if (!text) return tokens;
  if (text.startsWith('{{')) {{
    try {{
      const parsed = JSON.parse(text);
      const data = (parsed && typeof parsed.data === 'object') ? parsed.data : parsed;
      const addKey = v => {{ if (typeof v === 'string' && v.trim()) tokens.add(v.trim().toLowerCase()); }};
      if (data && typeof data === 'object') {{
        const installed = data.summary && data.summary.installed_versions;
        if (installed && typeof installed === 'object') Object.keys(installed).forEach(addKey);
        ['not_analysed', 'clean'].forEach(k => {{
          if (data.summary && Array.isArray(data.summary[k])) data.summary[k].forEach(addKey);
          if (data.cards && Array.isArray(data.cards[k])) data.cards[k].forEach(addKey);
        }});
        if (data.cards && Array.isArray(data.cards.affected)) data.cards.affected.forEach(addKey);
        if (Array.isArray(data.findings)) data.findings.forEach(f => {{ if (f) addKey(f.domain); }});
        if (data.coverage && data.coverage.integrations && data.coverage.integrations.components) {{
          Object.keys(data.coverage.integrations.components).forEach(addKey);
        }}
        if (data.coverage && data.coverage.cards && data.coverage.cards.components) {{
          Object.keys(data.coverage.cards.components).forEach(addKey);
        }}
      }}
      if (tokens.size > 0) return tokens;
    }} catch (_err) {{}}
  }}
  text.split(/[\\s,;]+/).forEach(part => {{
    const clean = part.trim().toLowerCase();
    if (clean) tokens.add(clean);
  }});
  return tokens;
}}
function saveStackState() {{
  try {{
    localStorage.setItem('hbr_installed_stack', stackInput.value);
    localStorage.setItem('hbr_target_release', targetRelease.value);
    if (ruleFilter) localStorage.setItem('hbr_rule_filter', ruleFilter.value);
  }} catch (_err) {{}}
}}
const cleanSet = new Set([...(stackMeta.clean_domains || []), ...(stackMeta.clean_cards || [])]);
const minSet = new Set(stackMeta.unverified_minified_cards || []);
const unreachSet = new Set(stackMeta.unreachable_domains || []);
const affectedTokenSet = new Set();
const allRepoKeys = new Set();
let totalRows = 0;
const releaseSections = Array.from(document.querySelectorAll('section.release:not(.deadline)')).map(section => {{
  const rows = Array.from(section.querySelectorAll('tbody tr')).map(row => {{
    const rulesArr = (row.dataset.rules || '').split(' ').filter(Boolean);
    const domain = row.dataset.domain || '';
    const repo = row.dataset.repo || '';
    const card = row.dataset.card || '';
    const repoKey = repo || domain;
    if (domain) affectedTokenSet.add(domain);
    if (repo) affectedTokenSet.add(repo);
    if (card) affectedTokenSet.add(card);
    if (repoKey) allRepoKeys.add(repoKey);
    totalRows++;
    return {{
      el: row,
      search: row.dataset.search || '',
      confRank: RANK[row.dataset.conf] || 0,
      cat: row.dataset.cat || '',
      archived: row.dataset.archived === '1',
      rulesSet: new Set(rulesArr),
      release: row.dataset.release || '',
      hasValidRel: /^\\d{{4}}\\.\\d+/.test(row.dataset.release || ''),
      domain,
      repo,
      card,
      repoKey
    }};
  }});
  return {{ el: section, pill: section.querySelector('.pill'), rows }};
}});
const totalRepos = allRepoKeys.size;
let totalRemovals = 0;
const deadlineSections = Array.from(document.querySelectorAll('section.deadline')).map(section => {{
  const items = Array.from(section.querySelectorAll('li'));
  totalRemovals += items.length;
  return {{ el: section, pill: section.querySelector('.pill'), items }};
}});
const bucketEls = Array.from(document.querySelectorAll('.bucket')).map(bucket => ({{
  el: bucket,
  isDetails: bucket.tagName === 'DETAILS',
  sections: Array.from(bucket.querySelectorAll('section.release'))
}}));
const shareStatus = document.getElementById('stack-share-status');
const filterStatus = document.getElementById('filter-status');
const filtersReset = document.getElementById('filters-reset');
const filterEmpty = document.getElementById('filter-empty');
const emptyReset = document.getElementById('empty-reset');

function buildFilterParams() {{
  const params = new URLSearchParams();
  if (stackInput && stackInput.value.trim()) params.set('stack', stackInput.value.trim());
  if (targetRelease && targetRelease.value) params.set('target', targetRelease.value);
  if (ruleFilter && ruleFilter.value) params.set('rule', ruleFilter.value);
  if (q && q.value.trim()) params.set('q', q.value.trim());
  if (cat && cat.value) params.set('cat', cat.value);
  if (conf && conf.value) params.set('conf', conf.value);
  if (hideArchived && hideArchived.checked) params.set('no_arch', '1');
  return params;
}}
function syncHashFromFilters() {{
  const next = buildFilterParams().toString();
  const nextHash = next ? ('#' + next) : '';
  if (nextHash !== location.hash) {{
    history.replaceState(null, '', nextHash || (location.pathname + location.search));
  }}
}}
function loadStackState(fromHashChange) {{
  const rawHash = location.hash.replace(/^#/, '');
  if (fromHashChange && rawHash && !rawHash.includes('=')) return;
  const params = new URLSearchParams(rawHash);
  const filterKeys = ['stack', 'target', 'rule', 'q', 'cat', 'conf', 'no_arch'];
  const hasHash = filterKeys.some(k => params.has(k));
  if (hasHash || fromHashChange) {{
    if (stackInput) stackInput.value = params.get('stack') || '';
    if (targetRelease) targetRelease.value = params.get('target') || '';
    if (ruleFilter) ruleFilter.value = params.get('rule') || '';
    if (q) q.value = params.get('q') || '';
    if (cat) cat.value = params.get('cat') || '';
    if (conf) conf.value = params.get('conf') || '';
    if (hideArchived) hideArchived.checked = params.get('no_arch') === '1';
  }} else {{
    try {{
      const savedStack = localStorage.getItem('hbr_installed_stack');
      const savedTarget = localStorage.getItem('hbr_target_release');
      const savedRule = localStorage.getItem('hbr_rule_filter');
      if (savedStack && stackInput) stackInput.value = savedStack;
      if (savedTarget && targetRelease) targetRelease.value = savedTarget;
      if (savedRule && ruleFilter) ruleFilter.value = savedRule;
    }} catch (_err) {{}}
  }}
  if ((stackInput && stackInput.value.trim()) || (targetRelease && targetRelease.value)) {{
    if (stackPanel) stackPanel.open = true;
  }}
  syncConfSeg();
}}
function updateVerdict(tokens, target, matchedRepos) {{
  if (!tokens.size && !target) {{
    stackVerdict.hidden = true;
    stackVerdict.className = 'verdict';
    stackVerdict.textContent = '';
    return;
  }}
  let cleanHits = 0, minHits = 0, unreachHits = 0, affectedInIndex = 0, unknownHits = 0;
  tokens.forEach(t => {{
    const tail = t.includes('/') ? t.split('/').pop() : t;
    if (affectedTokenSet.has(t) || affectedTokenSet.has(tail)) affectedInIndex++;
    else if (cleanSet.has(t) || cleanSet.has(tail)) cleanHits++;
    else if (minSet.has(t) || minSet.has(tail)) minHits++;
    else if (unreachSet.has(t) || unreachSet.has(tail)) unreachHits++;
    else unknownHits++;
  }});
  stackVerdict.hidden = false;
  const scopeLabel = target ? ('up to Home Assistant ' + target) : 'across tracked releases';
  if (matchedRepos.size === 0) {{
    const hasCaveat = unknownHits > 0 || minHits > 0 || unreachHits > 0;
    stackVerdict.className = hasCaveat ? 'verdict warn' : 'verdict ok';
    const extra = [];
    if (cleanHits) extra.push(cleanHits + ' clean in index');
    if (affectedInIndex) extra.push(affectedInIndex + ' affected outside active filters/target');
    if (minHits) extra.push(minHits + ' unverified minified card(s) (minified JS could not be fully checked)');
    if (unreachHits) extra.push(unreachHits + ' unreachable in index');
    if (unknownHits) extra.push(unknownHits + ' not found in HACS index');
    const detail = extra.length ? ' (' + extra.join(', ') + ')' : '';
    if (tokens.size && unknownHits === tokens.size) {{
      stackVerdict.textContent = tokens.size + ' stack item(s) not found in HACS index (' + scopeLabel + '). Check spelling or custom repos; nothing was verified as clean.';
    }} else {{
      stackVerdict.textContent = (tokens.size
        ? 'No known index blockers for your ' + tokens.size + ' stack item(s) ' + scopeLabel + detail + '.'
        : 'No known index blockers ' + scopeLabel + '.')
        + ' Note: static index coverage is not a guarantee for local or unverified code.';
    }}
  }} else {{
    stackVerdict.className = 'verdict warn';
    const unknownNote = unknownHits ? ' (' + unknownHits + ' not found in HACS index)' : '';
    stackVerdict.textContent = matchedRepos.size + ' affected repositor'
      + (matchedRepos.size === 1 ? 'y' : 'ies') + ' found ' + scopeLabel
      + (tokens.size ? ' matching your ' + tokens.size + ' stack item(s)' : '') + '.' + unknownNote;
  }}
}}
function apply(syncHash) {{
  if (syncHash) syncHashFromFilters();
  syncConfSeg();
  const needle = q.value.trim().toLowerCase();
  const floor = conf.value ? RANK[conf.value] : 0;
  const wantedRule = ruleFilter ? ruleFilter.value : '';
  const noArch = Boolean(hideArchived && hideArchived.checked);
  const stackTokens = parseStackTokens(stackInput ? stackInput.value : '');
  const target = targetRelease ? targetRelease.value : '';
  const matchedRepos = new Set();
  let shownRows = 0;
  releaseSections.forEach(section => {{
    let shown = 0;
    section.rows.forEach(row => {{
      const okText = !needle || row.search.includes(needle);
      const okConf = row.confRank >= floor;
      const okCat = !cat.value || row.cat === cat.value;
      const okRule = !wantedRule || row.rulesSet.has(wantedRule);
      const okArch = !noArch || !row.archived;
      const okStack = !stackTokens.size ||
        stackTokens.has(row.domain) ||
        stackTokens.has(row.repo) ||
        stackTokens.has(row.card);
      const okTarget = !target || (row.hasValidRel && cmpVer(row.release, target) <= 0);
      const visible = okText && okConf && okCat && okRule && okArch && okStack && okTarget;
      row.el.hidden = !visible;
      if (visible) {{
        shown++;
        shownRows++;
        matchedRepos.add(row.repoKey);
      }}
    }});
    section.el.hidden = shown === 0;
    if (section.pill) section.pill.textContent = shown + ' repositor' + (shown === 1 ? 'y' : 'ies');
  }});
  const deadlines = !cat.value && !conf.value;
  const extraFiltersClear = !wantedRule && !stackTokens.size && !target && !noArch;
  let shownRemovals = 0;
  deadlineSections.forEach(section => {{
    let shown = 0;
    section.items.forEach(item => {{
      const visible = deadlines && extraFiltersClear &&
        (!needle || item.dataset.search.includes(needle));
      item.hidden = !visible;
      if (visible) {{ shown++; shownRemovals++; }}
    }});
    section.el.hidden = shown === 0;
    if (section.pill) section.pill.textContent = shown + ' removal' + (shown === 1 ? '' : 's');
  }});
  const hasAnyFilter = Boolean(stackTokens.size || target || wantedRule || needle || cat.value || conf.value || noArch);
  bucketEls.forEach(bucket => {{
    bucket.el.hidden = bucket.sections.length > 0 &&
      bucket.sections.every(s => s.hidden);
    if (bucket.isDetails && hasAnyFilter && !bucket.el.hidden) {{
      bucket.el.open = true;
    }}
  }});
  if (filterStatus) {{
    if (totalRows > 0) {{
      if (hasAnyFilter) {{
        let msg = 'Showing ' + shownRows.toLocaleString() + ' of ' + totalRows.toLocaleString()
          + ' rows (' + matchedRepos.size.toLocaleString() + ' ' + (matchedRepos.size === 1 ? 'repository' : 'repositories') + ')';
        if (shownRows === 0 && shownRemovals > 0) {{
          msg = 'Showing 0 of ' + totalRows.toLocaleString() + ' rows (' + shownRemovals + ' announced removal' + (shownRemovals === 1 ? '' : 's') + ')';
        }}
        filterStatus.textContent = msg;
      }} else {{
        filterStatus.textContent = 'Showing all ' + totalRows.toLocaleString()
          + ' rows (' + totalRepos.toLocaleString() + ' ' + (totalRepos === 1 ? 'repository' : 'repositories') + ')';
      }}
    }} else if (totalRemovals > 0) {{
      filterStatus.textContent = hasAnyFilter
        ? ('Showing ' + shownRemovals + ' of ' + totalRemovals + ' announced removals')
        : ('Showing all ' + totalRemovals + ' announced removals');
    }} else {{
      filterStatus.textContent = '';
    }}
  }}
  if (headerMatchHint) {{
    headerMatchHint.textContent = totalRows > 0 ? (shownRows.toLocaleString() + ' visible') : '';
  }}
  if (filtersReset) filtersReset.hidden = !hasAnyFilter;
  const allBucketsHidden = bucketEls.length > 0 && bucketEls.every(b => b.el.hidden);
  if (filterEmpty) filterEmpty.hidden = !(hasAnyFilter && allBucketsHidden);
  syncJumpLater();
  updateVerdict(stackTokens, target, matchedRepos);
}}
function resetAllFilters() {{
  if (q) q.value = '';
  if (cat) cat.value = '';
  if (conf) conf.value = '';
  if (ruleFilter) ruleFilter.value = '';
  if (hideArchived) hideArchived.checked = false;
  if (stackInput) stackInput.value = '';
  if (targetRelease) targetRelease.value = '';
  saveStackState();
  if (shareStatus) shareStatus.textContent = '';
  if (location.hash) history.replaceState(null, '', location.pathname + location.search);
  apply(false);
}}
loadStackState(false);
let qTimer = null;
q.addEventListener('input', () => {{
  if (qTimer) clearTimeout(qTimer);
  qTimer = setTimeout(() => {{ qTimer = null; apply(true); }}, 100);
}});
cat.addEventListener('change', () => apply(true));
conf.addEventListener('change', () => apply(true));
confSegBtns.forEach(btn => {{
  btn.addEventListener('click', () => {{
    if (conf) conf.value = btn.dataset.confSeg || '';
    apply(true);
  }});
}});
if (hideArchived) hideArchived.addEventListener('change', () => apply(true));
if (ruleFilter) ruleFilter.addEventListener('change', () => {{ saveStackState(); apply(true); }});
if (targetRelease) targetRelease.addEventListener('change', () => {{ saveStackState(); apply(true); }});
const bucketDetails = Array.from(document.querySelectorAll('details.bucket'));
function syncJumpLater() {{
  if (!jumpLaterBtn) return;
  jumpLaterBtn.hidden = bucketDetails.length === 0;
  if (!bucketDetails.length) return;
  const anyClosed = bucketDetails.some(d => !d.open);
  jumpLaterBtn.textContent = anyClosed ? 'Expand all groups' : 'Collapse groups';
}}
if (jumpLaterBtn) {{
  jumpLaterBtn.addEventListener('click', () => {{
    const anyClosed = bucketDetails.some(d => !d.open);
    bucketDetails.forEach(d => {{ d.open = anyClosed; }});
    syncJumpLater();
  }});
  bucketDetails.forEach(d => d.addEventListener('toggle', syncJumpLater));
}}
syncJumpLater();
document.getElementById('stack-apply').addEventListener('click', () => {{ saveStackState(); apply(true); }});
document.getElementById('stack-clear').addEventListener('click', () => {{
  stackInput.value = '';
  targetRelease.value = '';
  if (ruleFilter) ruleFilter.value = '';
  saveStackState();
  if (shareStatus) shareStatus.textContent = '';
  apply(true);
}});
document.getElementById('stack-share').addEventListener('click', () => {{
  saveStackState();
  const next = buildFilterParams().toString();
  if (next) {{
    location.hash = next;
  }} else if (location.hash) {{
    history.replaceState(null, '', location.pathname + location.search);
  }}
  if (shareStatus) {{
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(location.href).then(
        () => {{ shareStatus.textContent = 'Link copied to clipboard.'; }},
        () => {{ shareStatus.textContent = 'URL hash updated.'; }}
      );
    }} else {{
      shareStatus.textContent = 'URL hash updated.';
    }}
  }}
  apply(false);
}});
if (filtersReset) filtersReset.addEventListener('click', resetAllFilters);
if (emptyReset) emptyReset.addEventListener('click', resetAllFilters);
window.addEventListener('hashchange', () => {{
  loadStackState(true);
  apply(false);
}});

// Slide-over detail drawer & shortcuts popover
const scrim = document.getElementById('drawer-scrim');
const drawer = document.getElementById('detail-drawer');
const drawerHeading = document.getElementById('drawer-heading');
const drawerK1 = document.getElementById('drawer-k1');
const drawerV1 = document.getElementById('drawer-v1');
const drawerK2 = document.getElementById('drawer-k2');
const drawerV2 = document.getElementById('drawer-v2');
const drawerExcerpt = document.getElementById('drawer-excerpt');
const drawerFindingsWrap = document.getElementById('drawer-findings-wrap');
const drawerFindings = document.getElementById('drawer-findings');
const drawerLinksWrap = document.getElementById('drawer-links-wrap');
const drawerLinks = document.getElementById('drawer-links');
const drawerPre = document.getElementById('drawer-pre');
const drawerCloseBtn = document.getElementById('drawer-close');
const shortcutsPop = document.getElementById('shortcuts-popover');
const shortcutsToggleBtn = document.getElementById('shortcuts-toggle');
let lastDrawerTrigger = null;

function openDrawer() {{
  lastDrawerTrigger = document.activeElement;
  scrim.classList.remove('hidden');
  drawer.classList.add('open');
  drawer.setAttribute('aria-hidden', 'false');
  if (drawerCloseBtn) drawerCloseBtn.focus();
}}
function closeDrawer() {{
  if (!drawer.classList.contains('open')) return;
  scrim.classList.add('hidden');
  drawer.classList.remove('open');
  drawer.setAttribute('aria-hidden', 'true');
  if (lastDrawerTrigger && typeof lastDrawerTrigger.focus === 'function') {{
    lastDrawerTrigger.focus();
  }}
  lastDrawerTrigger = null;
}}
function toggleShortcuts(force) {{
  const next = typeof force === 'boolean' ? force : shortcutsPop.classList.contains('hidden');
  shortcutsPop.classList.toggle('hidden', !next);
  if (shortcutsToggleBtn) shortcutsToggleBtn.setAttribute('aria-expanded', String(next));
}}
function openSnapshotDrawer() {{
  drawerHeading.textContent = 'Scan Snapshot Metadata';
  drawerK1.textContent = 'Generated UTC';
  drawerV1.textContent = snapshotMeta.generated_utc || '-';
  drawerK2.textContent = 'Home Assistant';
  drawerV2.textContent = (snapshotMeta.latest_release || snapshotMeta.core_version || '-') + (snapshotMeta.rc_release ? (' (RC ' + snapshotMeta.rc_release + ')') : '');
  drawerExcerpt.textContent = snapshotMeta.coverage_note || '';
  drawerExcerpt.classList.toggle('hidden', !drawerExcerpt.textContent);
  drawerFindingsWrap.classList.add('hidden');
  drawerLinksWrap.classList.remove('hidden');
  drawerLinks.replaceChildren();
  [['index.json (schema 1)', 'index.json'], ['RSS feed', 'feed.xml'], ['Source & rules', 'https://github.com/Booyaka101/hass-breakage-radar']].forEach(pair => {{
    const a = document.createElement('a');
    a.className = 'bar-btn';
    a.href = pair[1];
    a.textContent = pair[0];
    drawerLinks.appendChild(a);
  }});
  const lines = [
    'author: Christo Bosch (Booyaka101)',
    'generated_utc: ' + (snapshotMeta.generated_utc || ''),
    'core_version: ' + (snapshotMeta.core_version || ''),
    'latest_release: ' + (snapshotMeta.latest_release || ''),
    'rc_release: ' + (snapshotMeta.rc_release || 'none'),
    'repos_scanned: ' + (snapshotMeta.repos_scanned ?? ''),
    'repos_affected: ' + (snapshotMeta.repos_affected ?? ''),
    'findings_total: ' + (snapshotMeta.findings_total ?? ''),
    'rules_matchable: ' + (snapshotMeta.rules_matchable ?? ''),
    'rules_published: ' + (snapshotMeta.rules_published ?? ''),
    'skipped_minified_files: ' + (snapshotMeta.skipped_minified_files ?? ''),
    'markers_discarded: ' + (snapshotMeta.markers_discarded ?? '')
  ];
  drawerPre.textContent = lines.join('\\n');
  openDrawer();
}}
function openRowDrawer(row) {{
  const repoLink = row.cells[0] && row.cells[0].querySelector('a');
  const repoName = repoLink ? repoLink.textContent.trim() : (row.dataset.repo || '-');
  const domain = row.dataset.domain || '-';
  const version = (row.cells[2] && row.cells[2].textContent || '').trim() || '-';
  const stars = (row.cells[3] && row.cells[3].textContent || '').trim() || '0';
  const release = row.dataset.release || '-';
  const confLabel = (row.dataset.conf || 'unknown').toUpperCase();
  const catLabel = row.dataset.cat || 'integration';
  const ruleIds = (row.dataset.rules || '').split(' ').filter(Boolean);

  drawerHeading.textContent = repoName;
  drawerK1.textContent = 'Domain / Version';
  drawerV1.textContent = domain + ' / ' + version;
  drawerK2.textContent = 'Release / Confidence';
  drawerV2.textContent = release + ' / ' + confLabel;
  drawerExcerpt.classList.add('hidden');

  drawerFindings.replaceChildren();
  const hitEls = Array.from(row.cells[5] ? row.cells[5].querySelectorAll('.hit') : []);
  hitEls.forEach(el => {{
    const clone = el.cloneNode(true);
    drawerFindings.appendChild(clone);
  }});
  drawerFindingsWrap.classList.toggle('hidden', hitEls.length === 0);

  drawerLinks.replaceChildren();
  if (repoLink) {{
    const a = document.createElement('a');
    a.className = 'bar-btn';
    a.href = repoLink.href;
    a.textContent = 'Open repository';
    drawerLinks.appendChild(a);
  }}
  row.cells[0].querySelectorAll('a.badge').forEach(badge => {{
    const a = document.createElement('a');
    a.className = 'bar-btn';
    a.href = badge.href;
    a.textContent = badge.textContent.trim();
    drawerLinks.appendChild(a);
  }});
  const draftBtn = row.cells[0].querySelector('button[data-draft]');
  if (draftBtn) {{
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'bar-btn bar-btn-primary';
    b.textContent = draftBtn.textContent.trim();
    b.addEventListener('click', () => draftBtn.click());
    drawerLinks.appendChild(b);
  }}
  drawerLinksWrap.classList.toggle('hidden', drawerLinks.childNodes.length === 0);

  const lines = [
    'repository: ' + repoName,
    'category: ' + catLabel,
    'domain: ' + domain,
    'version: ' + version,
    'stars: ' + stars,
    'breaks_in: ' + release,
    'confidence: ' + confLabel.toLowerCase(),
    'archived: ' + (row.dataset.archived === '1' ? 'true' : 'false'),
    'rules: ' + (ruleIds.join(', ') || '-')
  ];
  ruleIds.forEach(rid => {{
    const meta = (stackMeta.rules && stackMeta.rules[rid]) || {{}};
    if (meta.replacement) lines.push('replacement[' + rid + ']: ' + meta.replacement);
  }});
  drawerPre.textContent = lines.join('\\n');
  openDrawer();
}}

document.getElementById('open-summary').addEventListener('click', openSnapshotDrawer);
if (drawerCloseBtn) drawerCloseBtn.addEventListener('click', closeDrawer);
scrim.addEventListener('click', closeDrawer);
if (shortcutsToggleBtn) {{
  shortcutsToggleBtn.setAttribute('aria-expanded', 'false');
  shortcutsToggleBtn.addEventListener('click', () => toggleShortcuts());
}}
document.getElementById('shortcuts-close').addEventListener('click', () => toggleShortcuts(false));

document.addEventListener('keydown', ev => {{
  if (ev.key === 'Escape') {{
    closeDrawer();
    toggleShortcuts(false);
    return;
  }}
  if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
  const tag = (ev.target && ev.target.tagName || '').toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (ev.target && ev.target.isContentEditable)) return;
  if (ev.key === '/') {{
    ev.preventDefault();
    q.focus();
    q.select();
  }} else if (ev.key === '?') {{
    ev.preventDefault();
    toggleShortcuts();
  }}
}});

document.querySelectorAll('table').forEach(table => {{
  const headers = Array.from(table.querySelectorAll('th'));
  headers.forEach((th, column) => {{
    const btn = th.querySelector('.th-sort');
    if (!btn) return;
    btn.addEventListener('click', () => {{
      const body = table.tBodies[0];
      const rows = Array.from(body.rows);
      const desc = th.getAttribute('aria-sort') !== 'descending';
      headers.forEach(o => o.setAttribute('aria-sort', 'none'));
      th.setAttribute('aria-sort', desc ? 'descending' : 'ascending');
      const useNumeric = rows.some(r => r.cells[column] && r.cells[column].dataset.sort !== undefined);
      rows.sort((a, b) => {{
        const cellA = a.cells[column];
        const cellB = b.cells[column];
        const x = cellA.dataset.sort ?? cellA.textContent.trim();
        const y = cellB.dataset.sort ?? cellB.textContent.trim();
        const cmp = useNumeric
          ? (Number(x) || 0) - (Number(y) || 0)
          : String(x).localeCompare(String(y), undefined, {{numeric: true, sensitivity: 'base'}});
        return desc ? -cmp : cmp;
      }});
      const frag = document.createDocumentFragment();
      rows.forEach(r => frag.appendChild(r));
      body.appendChild(frag);
    }});
  }});
}});

function buildDraftIssueUrl(repoUrl, title, findingLines, extraLines) {{
  const base = repoUrl + '/issues/new?title=' + encodeURIComponent(title) + '&body=';
  const makeUrl = bodyLines => base + encodeURIComponent(bodyLines.join('\\n'));
  let url = makeUrl(findingLines.concat(extraLines));
  if (url.length <= 7500) return url;
  const trimmedExtra = extraLines.slice();
  while (trimmedExtra.length > 0) {{
    trimmedExtra.pop();
    url = makeUrl(findingLines.concat(trimmedExtra, ['', '(Additional rule details truncated to fit GitHub URL limit.)']));
    if (url.length <= 7500) return url;
  }}
  const trimmedFindings = findingLines.slice();
  while (trimmedFindings.length > 4) {{
    trimmedFindings.pop();
    url = makeUrl(trimmedFindings.concat(['- ... (truncated to fit GitHub URL limit)']));
    if (url.length <= 7500) return url;
  }}
  return url.slice(0, 7500);
}}

document.addEventListener('click', ev => {{
  const inspectBtn = ev.target && ev.target.closest ? ev.target.closest('button[data-inspect]') : null;
  if (inspectBtn) {{
    const row = inspectBtn.closest('tr');
    if (row) openRowDrawer(row);
    return;
  }}
  const btn = ev.target && ev.target.closest ? ev.target.closest('button.badge-draft[data-draft]') : null;
  if (!btn) return;
  const row = btn.closest('tr');
  if (!row) return;
  const repoLink = row.cells[0] && row.cells[0].querySelector('a');
  const repoUrl = repoLink ? repoLink.href.replace(/\\/+$/, '') : '';
  if (!repoUrl) return;
  const release = row.dataset.release || '';
  const version = (row.cells[2] && row.cells[2].textContent || '').trim();
  const hitEls = Array.from(row.cells[5] ? row.cells[5].querySelectorAll('.hit') : []);
  const ruleIds = (row.dataset.rules || '').split(' ').filter(Boolean);
  const firstId = ruleIds[0] || '';
  const firstMeta = (stackMeta.rules && stackMeta.rules[firstId]) || {{}};
  const symbol = firstMeta.symbol || firstId || 'deprecated API';
  const title = 'Home Assistant ' + release + ' removal: ' + symbol + (ruleIds.length > 1 ? ' (+' + (ruleIds.length - 1) + ' more)' : '');
  const findingLines = [
    'Static analysis by Breakage Radar flagged API usage scheduled for removal in Home Assistant **' + release + '**.',
    ''
  ];
  if (version) findingLines.push('Scanned version: `' + version + '`');
  findingLines.push('', 'Findings:');
  hitEls.forEach(el => {{
    const code = el.querySelector('code');
    const a = el.querySelector('a');
    if (code && a) {{
      findingLines.push('- `' + code.textContent + '` at [' + a.textContent + '](' + a.href + ')');
    }} else if (el.textContent) {{
      findingLines.push('- ' + el.textContent.trim());
    }}
  }});
  const extraLines = [];
  ruleIds.forEach(rid => {{
    const meta = (stackMeta.rules && stackMeta.rules[rid]) || {{}};
    if (!meta.message && !meta.replacement && !meta.source) return;
    if (ruleIds.length > 1) extraLines.push('', '**' + rid + '**');
    else extraLines.push('');
    if (meta.message) extraLines.push('Details: ' + meta.message);
    if (meta.replacement) extraLines.push('Suggested replacement: `' + meta.replacement + '`');
    if (meta.source) extraLines.push('Reference: ' + meta.source);
  }});
  window.open(buildDraftIssueUrl(repoUrl, title, findingLines, extraLines), '_blank', 'noopener');
}});
apply(false);
</script>
</body>
</html>
"""


def _stat(value: Any, label: str, tone: str = "") -> str:
    cls = f"stat tone-{tone}" if tone else "stat"
    return f'<div class="{cls}"><b>{html.escape(str(value))}</b><span>{html.escape(label)}</span></div>'


def uncovered_discarded_markers(
    rules_doc: dict[str, Any],
    published_rules: list[dict[str, Any]],
    floor: str,
) -> list[dict[str, Any]]:
    """Markers the symbol gate dropped that nothing else ended up covering.

    A hand-written rule often names the same symbol -- ``async_get_device`` is
    dropped by the gate and matched by ``device-registry-async-get-device`` --
    and counting those as a blind spot would overstate it.
    """
    covered = {
        name
        for rule in published_rules
        if rule.get("matchable")
        for name in (rule.get("match") or {}).get("names", ())
    }
    return [
        entry
        for entry in rules_doc.get("discarded_markers", [])
        if is_pending(entry["breaks_in"], floor) and entry["symbol"] not in covered
    ]


def coverage_gap_note(coverage: dict[str, Any]) -> str:
    """State how many announced removals ship no matcher.

    Without it the "active rules" tile reads as the whole rule set, and a
    repository with no findings reads as clean.
    """
    published = coverage["rules_published"]
    matchable = coverage["rules_matchable"]
    discarded = coverage.get("markers_discarded", 0)
    symbols = coverage.get("discarded_symbols") or []
    gap = published - matchable
    if gap <= 0:
        note = (
            f"All {published} announced removals tracked here have a matcher "
            "behind them."
        )
    else:
        note = (
            f"{matchable} of the {published} announced removals tracked here have a "
            f"matcher behind them. The other {gap} are listed for their deadline "
            "only: some are core's own internal migrations that no custom "
            "integration calls, the rest are announced behaviour changes with no "
            "reliable static signal to anchor a rule on. No repository is ever "
            f"listed under those {gap}, so a repository with no findings has not "
            "been checked against them."
        )
    if not discarded:
        return note
    shown = symbols[:6]
    named = ", ".join(f"<code>{html.escape(name)}</code>" for name in shown)
    if len(symbols) > len(shown):
        named += ", and others"
    return (
        f"{note} {discarded} of them name a symbol ({named}) too short or too "
        "common to match on its own. A symbol deprecated on a Home Assistant "
        "entity base class is matched anyway, scoped to that class; the rest "
        "wait for a hand-written rule."
    )


def _relative(days: int) -> str:
    if days > 1:
        return f"in {days} days"
    if days == 1:
        return "tomorrow"
    if days == 0:
        return "today"
    if days == -1:
        return "yesterday"
    return f"{-days} days ago"


def _replacement_markup(rule: dict[str, Any]) -> str:
    replacement = str(rule.get("replacement") or "").strip()
    if not replacement:
        return ""
    if replacement.startswith(("http://", "https://")):
        return f'<a href="{html.escape(replacement)}">{html.escape(replacement)}</a>'
    return f"<code>{html.escape(replacement)}</code>"


def _finding_permalink(integration: dict[str, Any], finding: dict[str, Any]) -> str:
    """Build a GitHub blob permalink for a finding when ref and file are known."""
    repo_url = (integration.get("repo_url") or "").rstrip("/")
    raw_ref = integration.get("ref") or ""
    if raw_ref.startswith("refs/tags/"):
        tree_ref = raw_ref.removeprefix("refs/tags/")
    elif raw_ref.startswith("refs/heads/"):
        tree_ref = raw_ref.removeprefix("refs/heads/")
    else:
        tree_ref = raw_ref or ((integration.get("upstream") or {}).get("default_branch") or "")
    file_path = str(finding.get("file") or "").lstrip("/")
    if not (repo_url and tree_ref and file_path):
        return ""
    encoded_ref = urllib.parse.quote(tree_ref, safe="/")
    encoded_file = urllib.parse.quote(file_path, safe="/")
    line = finding.get("line")
    anchor = f"#L{line}" if isinstance(line, int) and line > 0 else ""
    return f"{repo_url}/blob/{encoded_ref}/{encoded_file}{anchor}"


def _draft_issue_url(
    integration: dict[str, Any],
    release: str,
    hits: list[dict[str, Any]],
    rules_by_id: dict[str, Any],
) -> str:
    """Build an opt-in pre-filled GitHub new-issue URL for a human to review."""
    repo_url = (integration.get("repo_url") or "").rstrip("/")
    first = hits[0]
    first_rule = rules_by_id.get(first.get("rule_id"), {})
    symbol = first_rule.get("symbol") or first.get("rule_id") or "deprecated API"
    title = f"Home Assistant {release} removal: {symbol}"
    lines = [
        f"Static analysis by Breakage Radar flagged API usage scheduled for removal in Home Assistant **{release}**.",
        "",
    ]
    if integration.get("version"):
        lines.append(f"Scanned version: `{integration['version']}`")
    lines.append("")
    lines.append("Findings:")
    for hit in hits[:5]:
        link = _finding_permalink(integration, hit)
        loc = f"[{hit['file']}:{hit['line']}]({link})" if link else f"`{hit['file']}:{hit['line']}`"
        lines.append(f"- `{hit['rule_id']}` at {loc}")
    if len(hits) > 5:
        lines.append(f"- ... and {len(hits) - 5} more")
    if first_rule.get("message"):
        lines.extend(["", f"Details: {clip(str(first_rule['message']), 300)}"])
    if first_rule.get("replacement"):
        lines.append(f"Suggested replacement: `{first_rule['replacement']}`")
    source = first_rule.get("source_url") or first_rule.get("source")
    if source:
        lines.append(f"Reference: {source}")
    query = urllib.parse.urlencode({"title": title, "body": "\n".join(lines)})
    return f"{repo_url}/issues/new?{query}"


def _upstream_badges(
    integration: dict[str, Any],
    release: str,
    hits: list[dict[str, Any]],
    rules_by_id: dict[str, Any],
) -> str:
    """Render upstream issue, fix PR, archived, or opt-in draft issue badges."""
    upstream = integration.get("upstream")
    if not isinstance(upstream, dict) or not upstream:
        return ""
    parts: list[str] = []
    if upstream.get("archived"):
        parts.append('<span class="badge badge-archived">archived</span>')
    report = upstream.get("report")
    if isinstance(report, dict) and report.get("url") and report.get("number"):
        raw_state = str(report.get("state") or "open")
        state = html.escape(raw_state)
        is_closed = raw_state.lower() == "closed"
        cls = "badge badge-issue badge-closed" if is_closed else "badge badge-issue"
        title_attr = ' title="Closed upstream issue"' if is_closed else ""
        parts.append(
            f'<a class="{cls}" href="{html.escape(str(report["url"]))}"{title_attr}>'
            f'issue #{report["number"]} ({state})</a>'
        )
    fix_pr = upstream.get("fix_pr")
    if isinstance(fix_pr, dict) and fix_pr.get("url") and fix_pr.get("number"):
        pr_state = "merged" if fix_pr.get("merged_at") else str(fix_pr.get("state") or "open")
        is_closed_unmerged = not fix_pr.get("merged_at") and pr_state.lower() == "closed"
        cls = "badge badge-pr badge-closed" if is_closed_unmerged else "badge badge-pr"
        title_attr = ' title="Closed without merge"' if is_closed_unmerged else ""
        parts.append(
            f'<a class="{cls}" href="{html.escape(str(fix_pr["url"]))}"{title_attr}>'
            f'PR #{fix_pr["number"]} ({html.escape(pr_state)})</a>'
        )
    if (
        upstream.get("issues_enabled") is True
        and not upstream.get("archived")
        and not report
        and not fix_pr
        and hits
    ):
        repo_name = html.escape(str(integration.get("full_name") or ""))
        parts.append(
            f'<button type="button" class="badge badge-draft" data-draft="1" '
            f'aria-label="Open pre-filled GitHub issue for {repo_name} (opens in new tab)" '
            'title="Open a pre-filled GitHub issue">Draft GitHub Issue</button>'
        )
    return "".join(parts)


def rule_item(rule_id: str, rule: dict[str, Any], today: date) -> str:
    """One entry in a release section's rule list.

    A deprecation that starts logging a warning before the release it is
    removed in carries that release too, because a user reading "2027.10" has
    no other way to learn their log fills up next month.
    """
    reports_in = rule.get("reports_in") or ""
    note = ""
    if reports_before_removal(reports_in, rule.get("breaks_in", "")):
        said = describe_report(reports_in, days_until(reports_in, today))
        note = f'<span class="reports">{html.escape(said)}</span>'
    rep_markup = _replacement_markup(rule)
    rep_note = f'<span class="replacement">Replacement: {rep_markup}</span>' if rep_markup else ""
    # A core rule cites a file and a line, which is not a link, and the
    # GitHub blob it does carry is the one worth following.
    source = rule.get("source_url") or rule.get("source") or ""
    if source.startswith("http"):
        where = f'<a href="{html.escape(source)}">source</a>'
    else:
        where = f"<code>{html.escape(source)}</code>"
    message = clip(rule.get("message") or "", 200)
    # What the box filters on, the way a repository row carries its own field:
    # the word "source" and the markup around it are on every one of these.
    search_parts = [rule_id, str(rule.get("symbol") or ""), message]
    if rule.get("replacement"):
        search_parts.append(str(rule["replacement"]))
    search = " ".join(search_parts).lower()
    return (
        f'<li data-search="{html.escape(search)}">'
        f"<code>{html.escape(rule_id)}</code> - "
        f"{html.escape(message)} "
        f"{where}{rep_note}{note}</li>"
    )


def release_heading(release: str, today: date) -> str:
    """'Home Assistant 2026.10 - 7 October 2026 - in 46 days'."""
    when = release_estimated_date(release)
    if when is None:
        return f"Home Assistant {release} - release date unknown"
    return (
        f"Home Assistant {release} - {long_date(when)} - "
        f"{_relative((when - today).days)}"
    )


def deadline_only_section(rules: list[dict[str, Any]], today: date) -> str:
    """The announced removals no matcher covers, listed by release.

    The coverage note counts them and nothing on the page showed them, so the
    dates they were published for were readable only in the JSON index.
    """
    unmatched = [rule for rule in rules if not rule.get("matchable")]
    if not unmatched:
        return ""

    by_release: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for rule in unmatched:
        by_release[rule["breaks_in"]].append(rule)

    sections: list[str] = []
    for release in sorted(by_release, key=parse_version):
        found = sorted(by_release[release], key=lambda rule: rule["id"])
        items = "".join(rule_item(rule["id"], rule, today) for rule in found)
        sections.append(
            '<section class="release deadline">'
            f"<h2>{html.escape(release_heading(release, today))}"
            f'<span class="pill">{len(found)} '
            f'{"removal" if len(found) == 1 else "removals"}</span></h2>'
            f'<ul class="rulelist">{items}</ul></section>'
        )

    return (
        '<details class="bucket" id="no-detector"><summary>'
        f"Announced removals with no detector ({len(unmatched)})"
        "</summary>\n"
        '<p class="note">No repository is ever listed under these, so they are '
        "here for the deadline itself. Some are core's own internal migrations "
        "that no custom integration calls, the rest are behaviour changes with "
        "no reliable static signal to anchor a rule on.</p>\n"
        + "\n".join(sections)
        + "\n</details>"
    )


def render_html(payload: dict[str, Any]) -> str:
    coverage = payload["coverage"]
    by_category = coverage.get("by_category", {})
    integration_cov = by_category.get("integration", {})
    plugin_cov = by_category.get("plugin", {})
    blueprint_cov = by_category.get("blueprint", {})
    custom_repos = int(coverage.get("custom_repos") or 0)
    blueprint_catalog = int(blueprint_cov.get("catalog") or 0)
    hacs_catalog_total = coverage.get("hacs_catalog_total")
    if hacs_catalog_total is None:
        hacs_catalog_total = max(
            0, coverage["catalog_total"] - custom_repos - blueprint_catalog
        )
    stats = "".join(
        [
            _stat(
                integration_cov.get("affected", coverage["repos_affected"]),
                "affected integrations",
                tone="warn" if integration_cov.get("affected", coverage["repos_affected"]) else "ok",
            ),
            _stat(plugin_cov.get("affected", 0), "affected cards", tone="warn" if plugin_cov.get("affected", 0) else ""),
            *(
                [_stat(blueprint_cov.get("affected", 0), "affected blueprints", tone="warn" if blueprint_cov.get("affected", 0) else "")]
                if blueprint_cov.get("scanned", 0) > 0
                else []
            ),
            _stat(coverage["findings_total"], "findings", tone="err" if coverage["findings_total"] else "ok"),
            _stat(coverage["repos_scanned"], "repos scanned"),
            *(
                [
                    _stat(hacs_catalog_total, "in HACS catalogue"),
                    *(
                        [
                            _stat(
                                custom_repos,
                                "custom repo" if custom_repos == 1 else "custom repos",
                            )
                        ]
                        if custom_repos > 0
                        else []
                    ),
                    *(
                        [
                            _stat(
                                blueprint_catalog,
                                "blueprint repo" if blueprint_catalog == 1 else "blueprint repos",
                            )
                        ]
                        if blueprint_catalog > 0
                        else []
                    ),
                ]
                if custom_repos > 0 or blueprint_catalog > 0
                else [_stat(coverage["catalog_total"], "in HACS catalogue")]
            ),
            _stat(
                coverage.get("skipped_minified_files", 0), "minified bundles skipped"
            ),
            _stat(coverage["rules_matchable"], "active rules"),
            _stat(
                coverage["rules_published"] - coverage["rules_matchable"],
                "removals with no detector",
            ),
            _stat(coverage.get("markers_discarded", 0), "markers too vague to match"),
            # The board reader runs the released version; core_version is the
            # dev branch the rules were read from and names a release nobody
            # can install yet.
            _stat(
                payload.get("latest_release") or payload["core_version"],
                "latest Home Assistant"
                if payload.get("latest_release")
                else "core version",
            ),
            *(
                [_stat(payload["rc_release"], "in release candidate")]
                if payload.get("rc_release")
                else []
            ),
        ]
    )

    rules_by_id = {rule["id"]: rule for rule in payload["rules"]}
    by_release: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for integration in payload["integrations"]:
        for release in sorted({f["breaks_in"] for f in integration["findings"]}):
            by_release[release].append(integration)

    today = _as_of(payload["generated_utc"])

    def _section(release: str) -> str:
        entries = by_release[release]
        release_rules = sorted(
            {
                f["rule_id"]
                for integration in entries
                for f in integration["findings"]
                if f["breaks_in"] == release
            }
        )
        rule_items = "".join(
            rule_item(rid, rules_by_id.get(rid, {}), today) for rid in release_rules
        )

        rows: list[str] = []
        for integration in entries:
            hits = [f for f in integration["findings"] if f["breaks_in"] == release]
            best = max(
                (f["confidence"] for f in hits),
                key=lambda c: {"high": 3, "medium": 2, "low": 1, "info": 0}.get(c, 0),
                default="medium",
            )
            severity = "err" if best == "high" else "warn" if best == "medium" else "info"
            is_archived = bool(isinstance(integration.get("upstream"), dict) and integration["upstream"].get("archived"))
            category = integration.get("category") or "integration"
            badge = (
                '<span class="cat">card</span>'
                if category == "plugin"
                else '<span class="cat">blueprint</span>'
                if category == "blueprint"
                else ""
            )
            upstream_html = _upstream_badges(integration, release, hits, rules_by_id)
            rule_ids_for_row = sorted({f["rule_id"] for f in hits})
            card_name = integration["full_name"].rsplit("/", 1)[-1].lower() if category == "plugin" else ""
            search = " ".join(
                [integration["full_name"], integration["domain"], category]
                + [f["rule_id"] for f in hits]
            ).lower()
            hit_parts: list[str] = []
            for f in hits[:6]:
                permalink = _finding_permalink(integration, f)
                loc_text = f'{html.escape(f["file"])}:{f["line"]}'
                loc_html = (
                    f'<a href="{html.escape(permalink)}">{loc_text}</a>'
                    if permalink
                    else loc_text
                )
                rep = _replacement_markup(rules_by_id.get(f["rule_id"], {}))
                hint = f' <span class="hint">(&rarr; {rep})</span>' if rep else ""
                hit_parts.append(
                    f'<span class="hit"><code>{html.escape(f["rule_id"])}</code> '
                    f"&middot; {loc_html}{hint}</span>"
                )
            detail = "".join(hit_parts)
            if len(hits) > 6:
                detail += f'<span class="hit">&hellip; and {len(hits) - 6} more</span>'
            archived_attr = ' data-archived="1"' if is_archived else ""
            rows.append(
                f'<tr data-search="{html.escape(search)}" data-conf="{html.escape(best)}"'
                f' data-severity="{severity}"{archived_attr}'
                f' data-cat="{html.escape(category)}"'
                f' data-rules="{html.escape(" ".join(rule_ids_for_row))}"'
                f' data-release="{html.escape(release)}"'
                f' data-domain="{html.escape(integration["domain"].lower())}"'
                f' data-repo="{html.escape(integration["full_name"].lower())}"'
                f' data-card="{html.escape(card_name)}">'
                f'<td data-label="Repository"><a href="{html.escape(integration["repo_url"])}">'
                f'{html.escape(integration["full_name"])}</a>{badge}{upstream_html}</td>'
                f'<td class="mono" data-label="Domain">{html.escape(integration["domain"])}</td>'
                f'<td class="mono" data-label="Version">{html.escape(integration.get("version", ""))}</td>'
                f'<td data-sort="{int(integration.get("stargazers_count") or 0)}" data-label="Stars">'
                f'{integration.get("stargazers_count") or 0}</td>'
                f'<td data-sort="{len(hits)}" class="conf-{html.escape(best)}" data-label="Findings">'
                f'{len(hits)} <span class="conf-tag">{html.escape(best)}</span></td>'
                f'<td data-label="Where">{detail}</td>'
                '<td data-label="Actions"><button type="button" class="bar-btn bar-btn-xs" data-inspect="1">Inspect</button></td></tr>'
            )

        rel_days = days_until(release, today)
        pill_urgency = (
            "err"
            if rel_days is not None and rel_days < 0
            else "warn"
            if rel_days is not None and rel_days <= 90
            else "info"
        )
        return (
            f'<section class="release" data-urgency="{pill_urgency}" id="release-{html.escape(release)}">'
            f"<h2>{html.escape(release_heading(release, today))}"
            f'<span class="pill">{len(entries)} '
            f'{"repository" if len(entries) == 1 else "repositories"}</span></h2>'
            f'<ul class="rulelist">{rule_items}</ul>'
            f'<div class="table-wrap" tabindex="0" role="region" aria-label="{html.escape(f"Affected repositories for {release}")}">'
            "<table><thead><tr>"
            '<th scope="col" aria-sort="none"><button type="button" class="th-sort">Repository</button></th>'
            '<th scope="col" aria-sort="none"><button type="button" class="th-sort">Domain</button></th>'
            '<th scope="col" aria-sort="none"><button type="button" class="th-sort">Version</button></th>'
            '<th scope="col" aria-sort="none"><button type="button" class="th-sort">Stars</button></th>'
            '<th scope="col" aria-sort="none"><button type="button" class="th-sort">Findings</button></th>'
            '<th scope="col" aria-sort="none"><button type="button" class="th-sort">Where</button></th>'
            '<th scope="col">Details</th>'
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>"
        )

    # Three ordered buckets by the release's estimated date (#3): what is
    # already broken, what breaks within 90 days, and everything later behind
    # a collapsed details. A label with no date is listed, never dropped --
    # the same rule as the index: nothing silently reads as clean.
    broken: list[str] = []
    soon: list[str] = []
    later: list[str] = []
    undated: list[str] = []
    for release in sorted(by_release, key=parse_version):
        days = days_until(release, today)
        if days is None:
            undated.append(release)
        elif days < 0:
            broken.append(release)
        elif days <= 90:
            soon.append(release)
        else:
            later.append(release)
    broken.sort(key=parse_version, reverse=True)  # newest-broken first

    # The bucket summaries count each repository once, by its earliest
    # deadline; the tables inside keep listing a repository under every
    # release it has a finding in, so summing table rows would double-count.
    earliest_days = [
        entry.get("days_until")
        for entry in payload["integrations"]
        if entry.get("days_until") is not None
    ]
    hero_count = sum(1 for days in earliest_days if 0 <= days <= 90)
    later_count = sum(1 for days in earliest_days if days > 90)

    hero = (
        f'<p class="hero"><b>{hero_count}</b> '
        f'{"integration breaks" if hero_count == 1 else "integrations break"} '
        "within the next 90 days</p>"
    )

    def _bucket(anchor: str, heading: str, releases: list[str], note: str = "") -> str:
        return (
            f'<section class="bucket" id="{anchor}">'
            f'<h2 class="bucket-h">{heading}</h2>\n{note}'
            + "\n".join(_section(release) for release in releases)
            + "\n</section>"
        )

    groups: list[str] = []
    if broken:
        groups.append(_bucket("already-broken", "Already broken", broken))
    if soon:
        groups.append(_bucket("within-90-days", "Breaking within 90 days", soon))
    if later:
        groups.append(
            '<details class="bucket" id="later"><summary>Later '
            f'({later_count} {"repository" if later_count == 1 else "repositories"})'
            "</summary>\n"
            + "\n".join(_section(release) for release in later)
            + "\n</details>"
        )
    if undated:
        groups.append(
            _bucket(
                "unscheduled",
                "No release date",
                undated,
                '<p class="note">These release labels did not map to a calendar '
                "date. The deadlines are still real, so they are listed here "
                "rather than dropped.</p>\n",
            )
        )

    if not groups:
        groups.append(
            '<p class="empty">No affected integrations in the crawled slice yet. '
            "The daily crawl widens coverage automatically.</p>"
        )

    deadlines = deadline_only_section(payload["rules"], today)
    if deadlines:
        groups.append(deadlines)

    matchable_rules_sorted = sorted(
        (
            rule
            for rule in payload["rules"]
            if rule.get("matchable") or rule.get("repos_hit")
        ),
        key=lambda r: (-int(r.get("repos_hit") or 0), r["id"]),
    )
    matched_rules = [r for r in matchable_rules_sorted if int(r.get("repos_hit") or 0) > 0]
    unmatched_rules = [r for r in matchable_rules_sorted if int(r.get("repos_hit") or 0) == 0]

    def _rule_opt(rule: dict[str, Any]) -> str:
        hits_count = int(rule.get("repos_hit") or 0)
        return (
            f'<option value="{html.escape(rule["id"])}">'
            f'{html.escape(rule["id"])} ({hits_count} repo{"s" if hits_count != 1 else ""})'
            "</option>"
        )

    rule_option_groups: list[str] = []
    if matched_rules:
        rule_option_groups.append(
            f'<optgroup label="Matched in catalogue ({len(matched_rules)})">'
            + "".join(_rule_opt(r) for r in matched_rules)
            + "</optgroup>"
        )
    if unmatched_rules:
        rule_option_groups.append(
            f'<optgroup label="Matchable rules with 0 hits ({len(unmatched_rules)})">'
            + "".join(_rule_opt(r) for r in unmatched_rules)
            + "</optgroup>"
        )
    rule_options = "".join(rule_option_groups)
    all_releases = sorted(
        {
            *by_release.keys(),
            *(rule["breaks_in"] for rule in payload["rules"] if rule.get("breaks_in")),
        },
        key=parse_version,
    )
    target_options = "".join(
        f'<option value="{html.escape(rel)}">{html.escape(rel)}</option>'
        for rel in all_releases
        if release_estimated_date(rel) is not None
    )
    active_rule_meta = {
        rule["id"]: {
            k: v
            for k, v in {
                "symbol": rule.get("symbol") or "",
                "message": clip(str(rule.get("message") or ""), 300),
                "replacement": str(rule.get("replacement") or ""),
                "source": str(rule.get("source_url") or rule.get("source") or ""),
            }.items()
            if v
        }
        for rule in payload["rules"]
        if rule.get("repos_hit")
    }
    stack_meta = json.dumps(
        {
            "clean_domains": payload.get("clean_domains", []),
            "clean_cards": payload.get("clean_cards", []),
            "unverified_minified_cards": payload.get("unverified_minified_cards", []),
            "unreachable_domains": payload.get("unreachable_domains", []),
            "rules": active_rule_meta,
        },
        separators=(",", ":"),
    ).replace("</", "<\\/")

    snapshot_meta = json.dumps(
        {
            "generated_utc": payload["generated_utc"],
            "core_version": payload["core_version"],
            "latest_release": payload.get("latest_release") or "",
            "rc_release": payload.get("rc_release") or "",
            "repos_scanned": coverage["repos_scanned"],
            "repos_affected": coverage["repos_affected"],
            "findings_total": coverage["findings_total"],
            "rules_matchable": coverage["rules_matchable"],
            "rules_published": coverage["rules_published"],
            "skipped_minified_files": coverage.get("skipped_minified_files", 0),
            "markers_discarded": coverage.get("markers_discarded", 0),
            "coverage_note": (
                f"{coverage['rules_matchable']} of {coverage['rules_published']} announced removals "
                "have a static matcher behind them. A finding is a static-analysis result, not a "
                "guarantee of breakage."
            ),
        },
        separators=(",", ":"),
    ).replace("</", "<\\/")
    broken_count = sum(1 for days in earliest_days if days < 0)
    hero_telem_class = "telem-err" if broken_count > 0 else "telem-warn" if hero_count > 0 else "telem-ok"
    hero_callout_class = "" if hero_count > 0 else "hero-clear"

    deadlines_nav = (
        '<a href="#no-detector" class="mode-tab" data-nav="deadlines">Deadlines</a>'
        if deadlines
        else ""
    )

    return PAGE_TEMPLATE.format(
        stats=stats,
        gap=coverage_gap_note(coverage),
        hero=hero,
        hero_telem_class=hero_telem_class,
        hero_callout_class=hero_callout_class,
        deadlines_nav=deadlines_nav,
        sections="\n".join(groups),
        generated=html.escape(payload["generated_utc"]),
        generated_date=html.escape(payload["generated_utc"][:10]),
        core=html.escape(payload["core_version"]),
        latest_or_core=html.escape(payload.get("latest_release") or payload["core_version"]),
        rule_options=rule_options,
        target_options=target_options,
        stack_meta=stack_meta,
        snapshot_meta=snapshot_meta,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--rules", type=Path, default=DATA_DIR / "rules.json")
    parser.add_argument("--findings", type=Path, default=DATA_DIR / "findings.json")
    parser.add_argument("--catalog", type=Path, default=DATA_DIR / "catalog.json")
    parser.add_argument("--output-dir", type=Path, default=DOCS_DIR)
    parser.add_argument("--first-seen", type=Path, default=STATE_DIR / "feed.json")
    parser.add_argument(
        "--excluded",
        type=Path,
        default=DATA_DIR / "excluded.json",
        help="owner-requested withdrawals, never published however stale the data",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    rules_doc = read_json(args.rules, default=None)
    findings_doc = read_json(args.findings, default=None)
    catalog_doc = read_json(args.catalog, default=None)

    missing = [
        str(path)
        for path, doc in (
            (args.rules, rules_doc),
            (args.findings, findings_doc),
            (args.catalog, catalog_doc),
        )
        if doc is None
    ]
    if missing:
        LOGGER.error(
            "missing input(s): %s -- run extract_rules.py, catalog.py and scan.py first",
            ", ".join(missing),
        )
        return 2

    payload = build_payload(
        rules_doc,
        findings_doc,
        catalog_doc,
        excluded=Exclusion(load_excluded(args.excluded)),
    )

    problems = validate_index(payload)
    if problems:
        for problem in problems[:20]:
            LOGGER.error("schema violation: %s", problem)
        LOGGER.error("%d schema violation(s); refusing to publish", len(problems))
        return 1

    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_json(args.output_dir / "index.json", payload, indent=1)
    (args.output_dir / "index.html").write_text(
        render_html(payload), encoding="utf-8", newline="\n"
    )
    (args.output_dir / ".nojekyll").write_text("", encoding="utf-8")
    write_rules_history(
        args.output_dir,
        build_rules_history(rules_doc, now=payload["generated_utc"]),
    )
    write_badges(args.output_dir, build_badges(payload, findings_doc))

    seen = update_first_seen(
        payload["rules"],
        read_json(args.first_seen, default={}) or {},
        now=payload["generated_utc"],
    )
    write_json(args.first_seen, seen, indent=1)
    (args.output_dir / "feed.xml").write_text(
        build_feed(payload, seen), encoding="utf-8", newline="\n"
    )

    coverage = payload["coverage"]
    LOGGER.info(
        "wrote %s and index.html: %d affected of %d scanned (%d findings, %d rules)",
        args.output_dir / "index.json",
        coverage["repos_affected"],
        coverage["repos_scanned"],
        coverage["findings_total"],
        coverage["rules_published"],
    )
    for release, domains in payload["releases"].items():
        LOGGER.info("  %s: %d integration(s)", release, len(domains))
    LOGGER.info("rule hit-rates (repos hit / repos scanned):")
    for rule in sorted(payload["rules"], key=lambda r: -r["repos_hit"]):
        if rule["repos_hit"]:
            LOGGER.info(
                "  %-58s %4d repo(s)  %5.1f%%",
                rule["id"][:58],
                rule["repos_hit"],
                100.0 * rule["repos_hit"] / max(1, coverage["repos_scanned"]),
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
