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
<title>Breakage Radar for Home Assistant</title>
<meta name="description" content="Which HACS custom integrations stop working, and in which Home Assistant release.">
<link rel="alternate" type="application/rss+xml" title="Breakage Radar: announced removals" href="feed.xml">
<style>
:root {{
  color-scheme: light dark;
  --bg: #0f1216; --panel: #171c22; --line: #262d36; --ink: #e6edf3;
  --muted: #8b98a5; --accent: #38bdf8; --warn: #f59e0b; --bad: #ef4444;
  --ok: #22c55e; --pill-bg: #f59e0b; --pill-ink: #000;
}}
@media (prefers-color-scheme: light) {{
  :root {{ --bg:#f6f8fa; --panel:#fff; --line:#d8dee4; --ink:#1f2328;
           --muted:#57606a; --accent:#0969da; --warn:#9a5b00; --bad:#cf222e;
           --ok:#1a7f37; }}
}}
* {{ box-sizing: border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink); overflow-wrap:break-word;
  font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; }}
:where(a, code, td.mono) {{ overflow-wrap: anywhere; }}
:where(a, button, input, select, textarea, summary, [tabindex]):focus-visible {{
  outline: 2px solid var(--accent); outline-offset: 2px;
}}
header {{ padding:clamp(20px, 4vw, 32px) clamp(14px, 3vw, 20px) 12px; max-width:1180px; margin:0 auto; }}
h1 {{ margin:0 0 6px; font-size:clamp(22px, 4vw, 28px); letter-spacing:-.02em; text-wrap:balance; }}
h2 {{ text-wrap:balance; }}
.sub {{ color:var(--muted); margin:0 0 18px; max-width:70ch; }}
main {{ max-width:1180px; margin:0 auto; padding:0 clamp(14px, 3vw, 20px) max(50px, env(safe-area-inset-bottom, 0px)); }}
.stats {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(min(155px, 100%), 1fr)); gap:10px; margin:18px 0 26px; }}
.stat {{ background:var(--panel); border:1px solid var(--line); border-radius:10px;
  padding:10px 14px; }}
.stat b {{ display:block; font-size:22px; }}
.stat span {{ color:var(--muted); font-size:12px; text-transform:uppercase;
  letter-spacing:.06em; }}
.controls {{ display:grid; grid-template-columns:minmax(0, 2fr) repeat(3, minmax(0, 1fr)); gap:10px; margin-bottom:10px; }}
.controls > * {{ min-width:0; }}
input, select {{ background:var(--panel); color:var(--ink); border:1px solid var(--line);
  border-radius:8px; padding:9px 12px; font:inherit; width:100%; min-block-size:38px; }}
select {{ text-overflow:ellipsis; }}
.filter-bar {{ display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; margin:0 0 18px; min-height:22px; }}
.filter-bar .note {{ margin:0; }}
.btn-link {{ background:transparent; border:1px solid var(--line); color:var(--accent);
  border-radius:6px; padding:4px 10px; font:inherit; font-size:12.5px; cursor:pointer; }}
.btn-link:hover {{ border-color:var(--accent); }}
#filter-empty button {{ background:var(--panel); color:var(--ink); border:1px solid var(--line);
  border-radius:8px; padding:6px 12px; font:inherit; cursor:pointer; margin-left:8px; }}
#filter-empty button:hover {{ border-color:var(--accent); }}
section.release {{ margin-bottom:34px; content-visibility:auto; contain-intrinsic-size:auto 420px; }}
section.release > h2 {{ font-size:19px; margin:0 0 4px;
  display:flex; flex-wrap:wrap; align-items:center; gap:10px; }}
.pill {{ font-size:12px; font-weight:600; padding:2px 9px; border-radius:999px;
  background:var(--pill-bg); color:var(--pill-ink); }}
.rulelist {{ margin:6px 0 14px; padding:0; list-style:none; color:var(--muted);
  font-size:13px; }}
.rulelist li {{ margin:3px 0; }}
.rulelist code {{ color:var(--ink); }}
.reports {{ display:block; color:var(--warn); }}
.table-wrap {{ container: table-wrap / inline-size; max-inline-size:100%; overflow-x:auto;
  border:1px solid var(--line); border-radius:10px; background:var(--panel); }}
table {{ width:100%; border-collapse:collapse; background:var(--panel); }}
th, td {{ text-align:left; padding:9px 12px; border-bottom:1px solid var(--line);
  vertical-align:top; font-size:14px; }}
th {{ user-select:none; font-size:12px; text-transform:uppercase;
  letter-spacing:.05em; color:var(--muted); white-space:nowrap; }}
.th-sort {{ background:none; border:0; padding:0; font:inherit; text-transform:inherit;
  letter-spacing:inherit; color:inherit; cursor:pointer; display:inline-flex;
  align-items:center; gap:4px; }}
.th-sort:hover, th[aria-sort="ascending"] .th-sort, th[aria-sort="descending"] .th-sort {{ color:var(--ink); }}
th[aria-sort="ascending"] .th-sort::after {{ content:"▲"; font-size:10px; }}
th[aria-sort="descending"] .th-sort::after {{ content:"▼"; font-size:10px; }}
@media (min-width: 960px) {{
  .table-wrap {{ overflow-x:clip; }}
  thead th {{ position:sticky; top:0; background:var(--panel); z-index:2;
    box-shadow:inset 0 -1px 0 var(--line); }}
}}
tr:last-child td {{ border-bottom:none; }}
td.mono, code {{ font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  font-size:12.5px; }}
a {{ color:var(--accent); text-decoration:none; }}
a:hover {{ text-decoration:underline; }}
.hit {{ display:block; color:var(--muted); }}
.empty {{ color:var(--muted); padding:18px; background:var(--panel);
  border:1px solid var(--line); border-radius:10px; }}
footer {{ max-width:1180px; margin:0 auto; padding:0 clamp(14px, 3vw, 20px) max(50px, env(safe-area-inset-bottom, 0px)); color:var(--muted);
  font-size:13px; }}
.conf-high {{ color:var(--bad); }} .conf-medium {{ color:var(--warn); }}
.conf-low {{ color:var(--muted); }}
.conf-tag {{ font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:.04em; opacity:.9; margin-left:3px; }}
.cat {{ font-size:11px; font-weight:600; padding:1px 7px; border-radius:999px;
  border:1px solid var(--line); color:var(--muted); margin:3px 6px 0 0;
  text-transform:uppercase; letter-spacing:.05em; display:inline-block; }}
.badge {{ font-size:11px; font-weight:600; padding:2px 8px; border-radius:999px;
  border:1px solid var(--line); color:var(--muted); margin:3px 6px 0 0;
  display:inline-flex; align-items:center; vertical-align:middle; }}
td[data-label="Repository"] > a {{ margin-right:6px; }}
.badge-archived {{ color:var(--bad); border-color:var(--bad); }}
.badge-issue {{ color:var(--warn); border-color:var(--warn); }}
.badge-pr {{ color:var(--ok); border-color:var(--ok); }}
.badge-closed {{ color:var(--muted); border-color:var(--line); border-style:dashed; }}
.badge-draft {{ color:var(--accent); border-color:var(--accent); background:transparent; cursor:pointer; font-family:inherit; min-block-size:24px; }}
.replacement {{ display:block; color:var(--ok); margin-top:2px; }}
.hint {{ color:var(--ok); }}
.stack-panel {{ background:var(--panel); border:1px solid var(--line);
  border-radius:10px; padding:14px 16px; margin:0 0 18px; }}
.stack-panel summary {{ cursor:pointer; font-weight:600; padding:4px 0; }}
.stack-panel textarea {{ width:100%; background:var(--bg); color:var(--ink);
  border:1px solid var(--line); border-radius:8px; padding:8px 10px;
  font:inherit; margin:8px 0; resize:vertical; }}
.stack-actions {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; }}
.stack-actions select {{ width:auto; min-width:190px; }}
.stack-actions button {{ background:var(--panel); color:var(--ink);
  border:1px solid var(--line); border-radius:8px; padding:7px 12px;
  font:inherit; cursor:pointer; min-block-size:36px; }}
.stack-actions button:hover {{ border-color:var(--accent); }}
.verdict {{ margin-top:10px; padding:10px 12px; border-radius:8px;
  border:1px solid var(--line); font-size:13.5px; }}
.verdict.ok {{ border-color:var(--ok); }}
.verdict.warn {{ border-color:var(--warn); }}
.hero {{ margin:-8px 0 0; font-size:16px; }}
.hero b {{ color:var(--warn); font-size:18px; }}
.cta {{ margin:14px 0 0; max-width:70ch; }}
.bucket-h {{ font-size:22px; letter-spacing:-.01em; margin:38px 0 16px;
  padding-bottom:8px; border-bottom:1px solid var(--line); }}
details.bucket {{ margin:38px 0 34px; }}
details.bucket > summary {{ cursor:pointer; font-size:22px; font-weight:600;
  letter-spacing:-.01em; padding-bottom:8px; border-bottom:1px solid var(--line);
  list-style-position:outside; }}
details.bucket[open] > summary {{ margin-bottom:16px; }}
.note {{ color:var(--muted); font-size:13px; margin:0 0 14px; }}
@media (max-width: 900px) {{
  .controls {{ grid-template-columns:repeat(3, minmax(0, 1fr)); }}
  .controls #q {{ grid-column:1 / -1; }}
}}
@media (max-width: 540px) {{
  .controls {{ grid-template-columns:1fr; }}
  .stack-actions select, .stack-actions button {{ width:100%; }}
}}
@container table-wrap (width < 720px) {{
  .table-wrap {{ border:none; background:transparent; }}
  table, thead, tbody, td {{ display:block; width:100%; }}
  thead {{ display:none; }}
  table {{ background:transparent; }}
  tr {{ display:grid; grid-template-columns:repeat(3, minmax(0, 1fr)); gap:6px 12px;
    width:100%; background:var(--panel); border:1px solid var(--line); border-radius:10px;
    padding:10px 12px; margin-bottom:10px; }}
  tr:last-child {{ margin-bottom:0; }}
  td {{ border-bottom:none; padding:3px 0; min-width:0; }}
  td:nth-child(1), td:nth-child(2), td:nth-child(6) {{ grid-column:1 / -1; }}
  td[data-label]::before {{ content:attr(data-label); display:block; font-size:11px;
    font-weight:600; text-transform:uppercase; letter-spacing:.05em;
    color:var(--muted); margin-bottom:2px; }}
}}
@media (pointer: coarse) {{
  input, select, .stack-actions button, .stack-panel summary, details.bucket > summary, .btn-link, #filter-empty button, .th-sort {{
    min-block-size:44px;
  }}
  .badge-draft {{
    min-block-size:32px;
    padding:4px 10px;
  }}
}}
</style>
</head>
<body>
<header>
  <h1>Breakage Radar for Home Assistant</h1>
  <p class="sub">Which HACS custom integrations and Lovelace cards use Home
  Assistant APIs that are already scheduled for removal &mdash; and exactly
  which release removes them.
  Generated from a real crawl of the HACS catalogue and requested custom repositories; nothing here is hand-entered or simulated.</p>
  <div class="stats">{stats}</div>
  {hero}
  <p class="cta">This page is the whole catalogue. To see only what is installed on
  your own box, with a Repairs notice as each deadline nears,
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=Booyaka101&amp;repository=hass-breakage-radar&amp;category=integration">add
  the companion integration to HACS</a>, or read the
  <a href="https://github.com/Booyaka101/hass-breakage-radar">source and the rules</a>.</p>
</header>
<main>
  <details class="stack-panel" id="my-stack">
    <summary>My Installed Stack &amp; Upgrade Check ("Safe to Upgrade to 2027.X?")</summary>
    <p class="note">Runs 100% in your browser with zero uploads. Paste integration domains, <code>owner/repo</code> slugs, or Breakage Radar diagnostics JSON.</p>
    <textarea id="stack-input" rows="2" placeholder="Paste domains (e.g. ble_monitor, hacs), owner/repo slugs, or Breakage Radar diagnostics JSON..." aria-label="My Installed Stack"></textarea>
    <div class="stack-actions">
      <select id="target-release" aria-label="Safe to Upgrade Target">
        <option value="">Any target release</option>
        {target_options}
      </select>
      <button type="button" id="stack-apply">Apply Stack</button>
      <button type="button" id="stack-clear">Clear</button>
      <button type="button" id="stack-share">Copy Share Link</button>
      <span id="stack-share-status" class="note" aria-live="polite" style="margin:0;"></span>
    </div>
    <div id="stack-verdict" class="verdict" role="status" aria-live="polite" hidden></div>
  </details>
  <div class="controls">
    <input id="q" type="search" placeholder="Filter by repository, domain or rule&hellip; (press /)"
           aria-label="Filter">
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
  </div>
  <div id="filter-bar" class="filter-bar"><span id="filter-status" class="note" aria-live="polite"></span><button type="button" id="filters-reset" class="btn-link" hidden>Reset filters</button></div>
{sections}
  <div id="filter-empty" class="empty" hidden>No repositories or announced removals match the active filters.<button type="button" id="empty-reset">Reset all filters</button></div>
</main>
<footer>
  <p>Index generated <strong>{generated}</strong> against Home Assistant core
  <strong>{core}</strong>. Machine-readable:
  <a href="index.json">index.json</a> (schema 1).</p>
  <p>Source, rules and install steps:
  <a href="https://github.com/Booyaka101/hass-breakage-radar">Booyaka101/hass-breakage-radar</a>
  &middot; <a href="https://github.com/sponsors/Booyaka101">Sponsor on GitHub</a>.</p>
  <p>A finding is a static-analysis result, not a guarantee of breakage. Rules
  marked <span class="conf-medium">medium</span> can match a same-named symbol
  from a different module when the receiver is only known at runtime.</p>
  <p>{gap}</p>
</footer>
<script id="radar-stack-meta" type="application/json">{stack_meta}</script>
<script>
const q = document.getElementById('q'), conf = document.getElementById('conf');
const cat = document.getElementById('cat');
const ruleFilter = document.getElementById('rule-filter');
const stackInput = document.getElementById('stack-input');
const targetRelease = document.getElementById('target-release');
const stackVerdict = document.getElementById('stack-verdict');
const stackPanel = document.getElementById('my-stack');
const stackMeta = JSON.parse(document.getElementById('radar-stack-meta').textContent || '{{}}');
const RANK = {{high: 3, medium: 2, low: 1, info: 0}};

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
  const filterKeys = ['stack', 'target', 'rule', 'q', 'cat', 'conf'];
  const hasHash = filterKeys.some(k => params.has(k));
  if (hasHash || fromHashChange) {{
    if (stackInput) stackInput.value = params.get('stack') || '';
    if (targetRelease) targetRelease.value = params.get('target') || '';
    if (ruleFilter) ruleFilter.value = params.get('rule') || '';
    if (q) q.value = params.get('q') || '';
    if (cat) cat.value = params.get('cat') || '';
    if (conf) conf.value = params.get('conf') || '';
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
  const needle = q.value.trim().toLowerCase();
  const floor = conf.value ? RANK[conf.value] : 0;
  const wantedRule = ruleFilter ? ruleFilter.value : '';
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
      const okStack = !stackTokens.size ||
        stackTokens.has(row.domain) ||
        stackTokens.has(row.repo) ||
        stackTokens.has(row.card);
      const okTarget = !target || (row.hasValidRel && cmpVer(row.release, target) <= 0);
      const visible = okText && okConf && okCat && okRule && okStack && okTarget;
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
  // Nothing under these matched a repository, and both dropdowns are about
  // matches, so either one narrows the board past what this bucket can answer.
  const deadlines = !cat.value && !conf.value;
  const extraFiltersClear = !wantedRule && !stackTokens.size && !target;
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
  const hasAnyFilter = Boolean(stackTokens.size || target || wantedRule || needle || cat.value || conf.value);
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
  if (filtersReset) filtersReset.hidden = !hasAnyFilter;
  const allBucketsHidden = bucketEls.length > 0 && bucketEls.every(b => b.el.hidden);
  if (filterEmpty) filterEmpty.hidden = !(hasAnyFilter && allBucketsHidden);
  updateVerdict(stackTokens, target, matchedRepos);
}}
function resetAllFilters() {{
  if (q) q.value = '';
  if (cat) cat.value = '';
  if (conf) conf.value = '';
  if (ruleFilter) ruleFilter.value = '';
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
if (ruleFilter) ruleFilter.addEventListener('change', () => {{ saveStackState(); apply(true); }});
if (targetRelease) targetRelease.addEventListener('change', () => {{ saveStackState(); apply(true); }});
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
document.addEventListener('keydown', ev => {{
  if (ev.key !== '/' || ev.ctrlKey || ev.metaKey || ev.altKey) return;
  const tag = (ev.target && ev.target.tagName || '').toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (ev.target && ev.target.isContentEditable)) return;
  ev.preventDefault();
  q.focus();
  q.select();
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


def _stat(value: Any, label: str) -> str:
    return f'<div class="stat"><b>{html.escape(str(value))}</b><span>{html.escape(label)}</span></div>'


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
        f"<code>{html.escape(rule_id)}</code> &mdash; "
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
            ),
            _stat(plugin_cov.get("affected", 0), "affected cards"),
            *(
                [_stat(blueprint_cov.get("affected", 0), "affected blueprints")]
                if blueprint_cov.get("scanned", 0) > 0
                else []
            ),
            _stat(coverage["findings_total"], "findings"),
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
            rows.append(
                f'<tr data-search="{html.escape(search)}" data-conf="{html.escape(best)}"'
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
                f'<td data-label="Where">{detail}</td></tr>'
            )

        return (
            f'<section class="release" id="release-{html.escape(release)}">'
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

    return PAGE_TEMPLATE.format(
        stats=stats,
        gap=coverage_gap_note(coverage),
        hero=hero,
        sections="\n".join(groups),
        generated=html.escape(payload["generated_utc"]),
        core=html.escape(payload["core_version"]),
        rule_options=rule_options,
        target_options=target_options,
        stack_meta=stack_meta,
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
