#!/usr/bin/env python3
"""Fetch the catalogue of HACS custom integrations and Lovelace plugins.

Primary sources: ``https://data-v2.hacs.xyz/{category}/data.json`` -- an object
keyed by numeric GitHub repository id, each value carrying ``full_name``,
``last_version``, ``stargazers_count``, ``open_issues`` and ``last_updated``
(integrations also carry ``domain``; plugins have none).

Fallback per category: ``https://raw.githubusercontent.com/hacs/default/master/{category}``
-- a plain JSON array of ``owner/repo`` slugs. The fallback has no domain or
version, so the scanner discovers those from the repository itself.

Writes ``data/catalog.json`` (schema 2: every entry carries ``category``).

Usage::

    python tools/catalog.py [--output data/catalog.json] [--force-fallback]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.common import (  # noqa: E402
    DATA_DIR,
    LOGGER,
    Exclusion,
    http_get_json,
    load_blueprints,
    load_excluded,
    load_extra_repos,
    setup_logging,
    utc_now_iso,
    write_json,
)

#: ``integration`` repos ship Python under ``custom_components/``;
#: ``plugin`` repos are Lovelace cards and other frontend JavaScript.
CATEGORIES = ("integration", "plugin")
ALL_CATEGORIES = ("integration", "plugin", "blueprint")

PRIMARY_URL = "https://data-v2.hacs.xyz/{category}/data.json"
FALLBACK_URL = "https://raw.githubusercontent.com/hacs/default/master/{category}"


def normalise_primary(payload: Any, category: str = "integration") -> list[dict[str, Any]]:
    """Normalise the data-v2 object into ``[{full_name, domain, last_version, ...}]``."""
    if not isinstance(payload, dict):
        raise ValueError(
            f"expected a JSON object keyed by repo id, got {type(payload).__name__}"
        )

    entries: list[dict[str, Any]] = []
    for repo_id, value in payload.items():
        if not isinstance(value, dict):
            continue
        full_name = value.get("full_name")
        if not full_name or "/" not in full_name:
            continue
        entries.append(
            {
                "full_name": full_name,
                "category": category,
                # Plugins have no domain: null, not "", so a consumer joining
                # on domain can tell "none exists" from "not discovered yet".
                "domain": (value.get("domain") or "")
                if category == "integration"
                else None,
                "last_version": value.get("last_version") or "",
                "stargazers_count": int(value.get("stargazers_count") or 0),
                "open_issues": int(value.get("open_issues") or 0),
                "last_updated": value.get("last_updated") or "",
                "repo_id": str(repo_id),
            }
        )
    return entries


def normalise_fallback(payload: Any, category: str = "integration") -> list[dict[str, Any]]:
    """Normalise the hacs/default array of ``owner/repo`` slugs."""
    if not isinstance(payload, list):
        raise ValueError(
            f"expected a JSON array of slugs, got {type(payload).__name__}"
        )
    entries: list[dict[str, Any]] = []
    for slug in payload:
        if not isinstance(slug, str) or "/" not in slug:
            continue
        entries.append(
            {
                "full_name": slug,
                "category": category,
                "domain": "" if category == "integration" else None,
                "last_version": "",
                "stargazers_count": 0,
                "open_issues": 0,
                "last_updated": "",
                "repo_id": "",
            }
        )
    return entries


def fetch_catalog(
    *,
    category: str = "integration",
    primary_url: str | None = None,
    fallback_url: str | None = None,
    force_fallback: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Return ``(entries, source_url)`` for one category, falling back on any
    primary failure."""
    primary_url = primary_url or PRIMARY_URL.format(category=category)
    fallback_url = fallback_url or FALLBACK_URL.format(category=category)
    if not force_fallback:
        try:
            payload = http_get_json(primary_url, timeout=120)
            entries = normalise_primary(payload, category)
            if entries:
                return entries, primary_url
            LOGGER.warning("%s returned zero usable entries", primary_url)
        except Exception as err:  # network, JSON, or shape problem
            LOGGER.warning("primary catalogue %s failed: %s", primary_url, err)

    LOGGER.info("falling back to %s", fallback_url)
    payload = http_get_json(fallback_url, timeout=120)
    entries = normalise_fallback(payload, category)
    if not entries:
        raise RuntimeError(
            f"both {primary_url} and {fallback_url} returned an unusable catalogue"
        )
    return entries, fallback_url


def apply_exclusions(
    entries: list[dict[str, Any]], exclusion: Exclusion
) -> tuple[list[dict[str, Any]], list[str]]:
    """Drop entries whose owner asked to be removed. Returns ``(kept, dropped)``.

    The data-v2 feed keeps listing a repository until HACS processes the
    withdrawal, so the gate has to be ours: what is not in the catalogue is
    never scanned, never counted, and never reaches the published index.
    """
    kept: list[dict[str, Any]] = []
    dropped: list[str] = []
    for entry in entries:
        record = exclusion.record_for(entry["full_name"], entry)
        if record is None:
            kept.append(entry)
        else:
            dropped.append(entry["full_name"])
            LOGGER.info(
                "excluding %s at owner request (%s)",
                entry["full_name"],
                record.get("reference", "no reference recorded"),
            )
    return kept, dropped


def merge_extra_repositories(
    entries: list[dict[str, Any]],
    extra_records: list[dict[str, Any]],
    *,
    source: str = "extra",
) -> tuple[list[dict[str, Any]], int]:
    """Append curated/requested repositories not already present in the feed."""
    seen = {entry["full_name"].lower() for entry in entries}
    added = 0
    merged = list(entries)
    for record in extra_records:
        full_name = record["full_name"].strip()
        if full_name.lower() in seen:
            continue
        seen.add(full_name.lower())
        category = record["category"]
        merged.append(
            {
                "full_name": full_name,
                "category": category,
                "domain": (record.get("domain") or "")
                if category == "integration"
                else None,
                "last_version": str(record.get("last_version") or ""),
                "stargazers_count": int(record.get("stargazers_count") or 0),
                "open_issues": 0,
                "last_updated": "",
                "repo_id": str(record.get("repo_id") or ""),
                "source": source,
            }
        )
        added += 1
    return merged, added


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--output", type=Path, default=DATA_DIR / "catalog.json")
    parser.add_argument(
        "--excluded",
        type=Path,
        default=DATA_DIR / "excluded.json",
        help="owner-requested withdrawals to leave out of the catalogue",
    )
    parser.add_argument(
        "--extra",
        type=Path,
        default=DATA_DIR / "extra_repos.json",
        help="custom repositories requested for inclusion in the public crawl",
    )
    parser.add_argument(
        "--blueprints",
        type=Path,
        default=DATA_DIR / "blueprints.json",
        help="curated public Home Assistant Blueprint repositories",
    )
    parser.add_argument(
        "--force-fallback",
        action="store_true",
        help="skip data-v2.hacs.xyz and use the hacs/default lists",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    exclusion = Exclusion(load_excluded(args.excluded))
    extra_records = load_extra_repos(args.extra)
    blueprint_records = load_blueprints(args.blueprints)

    entries: list[dict[str, Any]] = []
    sources: dict[str, str] = {}
    for category in CATEGORIES:
        try:
            found, source = fetch_catalog(
                category=category, force_fallback=args.force_fallback
            )
        except Exception as err:
            LOGGER.error("could not build the %s catalogue: %s", category, err)
            return 1
        entries.extend(found)
        sources[category] = source

    entries, extra_added = merge_extra_repositories(entries, extra_records)
    if extra_added:
        LOGGER.info("added %d custom repository(s) from %s", extra_added, args.extra)
    entries, bp_added = merge_extra_repositories(
        entries, blueprint_records, source="blueprint"
    )
    if bp_added:
        LOGGER.info("added %d blueprint repository(s) from %s", bp_added, args.blueprints)
    entries.sort(key=lambda e: e["full_name"].lower())
    entries, dropped = apply_exclusions(entries, exclusion)
    extra_count = sum(1 for e in entries if e.get("source") == "extra")
    blueprint_count = sum(1 for e in entries if e.get("source") == "blueprint")
    by_category = {
        category: sum(1 for e in entries if e["category"] == category)
        for category in ALL_CATEGORIES
    }
    with_domain = sum(1 for e in entries if e["domain"])
    with_version = sum(1 for e in entries if e["last_version"])

    write_json(
        args.output,
        {
            "schema": 2,
            "generated_utc": utc_now_iso(),
            "source": sources["integration"],
            "sources": sources,
            "counts": {
                "total": len(entries),
                "hacs": len(entries) - extra_count - blueprint_count,
                "extra": extra_count,
                **by_category,
                "with_domain": with_domain,
                "with_last_version": with_version,
            },
            # Stamped so a consumer can tell "HACS delisted it" (the record
            # simply vanishes) from "the owner asked us to stop" (the record
            # stays visible here, with its reason).
            "excluded": [
                {
                    "full_name": record.get("full_name", ""),
                    "domain": record.get("domain", ""),
                    "reason": record.get("reason", ""),
                    "reference": record.get("reference", ""),
                }
                for record in exclusion.records
            ],
            "integrations": entries,
        },
    )
    LOGGER.info(
        "wrote %s: %d repositories (%d integrations, %d plugins, %d blueprints; "
        "%d with a domain, %d with a version)",
        args.output,
        len(entries),
        by_category["integration"],
        by_category["plugin"],
        by_category["blueprint"],
        with_domain,
        with_version,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
