"""Turns the index and the local scan into the sensor's state.

Free of any ``homeassistant`` import and of I/O, so the code that runs on a
real system can be tested without one. Discovery lives in :mod:`.discovery`,
scanning in :mod:`.scanner`.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

from .const import (
    ALERT_WINDOW_DAYS,
    MAX_ALERT_CARDS,
    MAX_DETAILS,
    SUPPORTED_SCHEMA,
)
from .preview import (
    blocker_details,
    deadline_in_scope,
    has_coverage_gaps,
    target_findings,
    valid_target,
)
from .rules_engine import (
    MATCHER_TYPES,
    clip,
    is_future,
    parse_version,
    reports_before_removal,
    rule_search_term,
)
from .scanner import rules_fingerprint

# describe_when and release_estimated_date are re-exported: the repairs card
# and the tests reach them through this module.
from .schedule import days_until as _schedule_days_until
from .schedule import describe_when, release_estimated_date  # noqa: F401

#: An upstream issue title as a Repairs card shows it. The crawler stores the
#: whole one, because that is what it scores relevance on.
REPORT_TITLE_CHARS = 140
PYTHON_MATCHER_TYPES = MATCHER_TYPES - {"js", "yaml"}


def _index_by_domain(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    for integration in index.get("integrations", []):
        if not isinstance(integration, dict):
            continue
        domains = integration.get("domains") or []
        if integration.get("domain"):
            domains = [integration["domain"], *domains]
        for domain in domains:
            if domain and domain not in mapping:
                mapping[domain] = integration
    return mapping


def _shown(report: dict[str, Any]) -> dict[str, Any]:
    """An upstream report with its title cut to what a card can carry."""
    if not isinstance(report, dict) or not report.get("number") or not report.get("url"):
        return {}
    title = report.get("title")
    return {**report, "title": clip(title if isinstance(title, str) else "", REPORT_TITLE_CHARS)}


def _stable_version(value: Any) -> tuple[int, ...]:
    if not isinstance(value, str) or not re.fullmatch(r"v?[0-9]{1,9}(?:\.[0-9]{1,9}){1,3}", value):
        return ()
    parts = tuple(int(part) for part in value.removeprefix("v").split("."))
    return parts + (0,) * (4 - len(parts))


def _release_hint(
    scan: Any, installed_version: str, entry: dict[str, Any] | None, *, clean: bool
) -> dict[str, str]:
    """A comparable, newer tagged source scan, not a compatibility verdict."""
    if not isinstance(scan, list) or len(scan) != 3:
        return {}
    repository, tag, version = scan
    installed = _stable_version(installed_version)
    if (
        not installed
        or _stable_version(version) <= installed
        or not _stable_version(tag)
        or not isinstance(repository, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository)
        or repository.rsplit("/", 1)[1] in {".", ".."}
        or (
            (repository != entry.get("full_name") or f"refs/tags/{tag}" != entry.get("ref"))
            if entry is not None
            else not clean
        )
    ):
        return {}
    return {
        "repository": repository,
        "tag": tag,
        "version": version,
        "url": f"https://github.com/{repository}/tree/{tag}",
    }


def _index_by_card(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Plugin entries keyed by repository basename, lower-cased.

    HACS installs a card to ``www/community/<repository basename>``, so that
    directory name is the join key an installed card has in common with the
    index's plugin entry.
    """
    mapping: dict[str, dict[str, Any]] = {}
    for entry in index.get("integrations", []):
        if not isinstance(entry, dict):
            continue
        if (entry.get("category") or "integration") != "plugin":
            continue
        name = str(entry.get("full_name") or "").rsplit("/", 1)[-1].lower()
        if name and name not in mapping:
            mapping[name] = entry
    return mapping


def _index_by_card_full_name(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Plugin entries keyed by lower-cased ``owner/repo`` full name."""
    mapping: dict[str, dict[str, Any]] = {}
    for entry in index.get("integrations", []):
        if not isinstance(entry, dict):
            continue
        if (entry.get("category") or "integration") != "plugin":
            continue
        full_name = str(entry.get("full_name") or "").lower()
        if full_name and full_name not in mapping:
            mapping[full_name] = entry
    return mapping


def _index_names(index: dict, key: str) -> set[str]:
    names = index.get(key)
    return {name for name in names if isinstance(name, str)} if isinstance(names, list) else set()


def _scan_coverage(
    scan: dict[str, Any] | None, key: str, names: Iterable[str],
    index_matches: set[str], ambiguous_matches: set[str] = frozenset(),
    zero_file_matches: set[str] = frozenset(),
    *,
    outdated: dict[str, str] | None = None,
    unverified_matches: set[str] = frozenset(),
    hash_statuses: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Export local coverage without copying findings or installed source."""
    results = (scan or {}).get(key, {})
    names = sorted(names)
    hash_statuses = hash_statuses or {}
    return {
        "rules_matchable": (scan or {}).get("rules_matchable") if names else 0,
        "completed_utc": (scan or {}).get("completed_utc") if names else None,
        "index_generated_utc": (scan or {}).get("index_generated_utc") if names else None,
        "discovered_versions": {
            name: (scan or {}).get("discovered_versions", {}).get(name)
            for name in names
        } if key == "domains" else None,
        "components": {
            name: {
                **{
                    field: results.get(name, {}).get(field)
                    for field in (
                        "status", "reason", "files_scanned", "unparsed_files",
                         "skipped_files", "skipped_minified", "skipped_compressed", "file_count_skips",
                        "file_size_skips", "source_files", "unreadable_directories",
                    )
                },
                **{
                    field: results.get(name, {}).get(field)
                    for field in (
                        "verification_source", "remote_repo", "remote_ref",
                        "largest_skipped_file", "largest_skipped_bytes",
                        "extra_unverified_files", "extra_unverified_count",
                    )
                    if results.get(name, {}).get(field) is not None
                },
                **({"status": "unknown", "reason": outdated[name]} if outdated and name in outdated else {}),
                "index_match": (
                    hash_statuses[name] if name in hash_statuses
                    else "ambiguous" if name.lower() in ambiguous_matches
                    else "zero_files" if name.lower() in zero_file_matches
                    else "name_only" if name.lower() in index_matches
                    else "unverified" if name.lower() in unverified_matches
                    else "none"
                ),
            }
            for name in names
        },
    }


def build_report(
    index: dict[str, Any],
    installed: dict[str, str],
    local_scan: dict[str, Any] | None = None,
    *,
    current_version: str = "",
    today: date | None = None,
    now: datetime | None = None,
    alert_window_days: int = ALERT_WINDOW_DAYS,
    report_window_days: int = 0,
    ignored_domains: Iterable[str] = (),
    snoozed_domains: Mapping[str, str] | None = None,
    cards: Iterable[str] = (),
    local_card_scan: dict[str, Any] | None = None,
    local_yaml_scan: dict[str, Any] | None = None,
    preview_target: str = "",
    unavailable_scans: Collection[str] = (),
    available_updates: Mapping[str, str] | None = None,
    core_update_version: str = "",
    card_repositories: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Match installed custom integrations against the published index.

    Local scan results replace the index's for the same domain, since they
    describe the bytes actually installed. A domain the scan could not read
    falls back to the index for context, not for Repairs or confirmed blockers.
    A local "clean" reached with no rules never overrides an index finding.

    Findings are levelled as ``broken_now`` (running version has reached the
    deadline, decided by version comparison so it is exact), ``imminent``
    (release estimated within ``alert_window_days``) or ``upcoming``. Without
    a version or a date everything degrades to ``upcoming``.

    Domains in ``ignored_domains`` are dropped before anything is levelled, so
    the user's own choice never shows up as a finding, a notification or a count.

    A malformed index gives an empty report rather than raising.
    """
    # Before any other work, so every count downstream agrees on what is in play.
    installed_cards = sorted(set(cards))
    today_iso = today.isoformat() if today is not None else ""
    active_snoozes = {
        domain: until
        for domain, until in (snoozed_domains or {}).items()
        if isinstance(domain, str) and isinstance(until, str)
        and (not today_iso or until > today_iso)
    }
    raw_yaml_blueprints = (local_yaml_scan or {}).get("blueprints") or {}
    raw_yaml_config_files = (local_yaml_scan or {}).get("config_yaml") or {}
    ignored = (set(ignored_domains) | active_snoozes.keys()) & (
        installed.keys()
        | set(installed_cards)
        | raw_yaml_blueprints.keys()
        | raw_yaml_config_files.keys()
    )
    installed = {
        domain: version
        for domain, version in installed.items()
        if domain not in ignored
    }
    installed_cards = [name for name in installed_cards if name not in ignored]
    yaml_blueprints = {
        name: res for name, res in raw_yaml_blueprints.items() if name not in ignored
    }
    yaml_config_files = {
        name: res for name, res in raw_yaml_config_files.items() if name not in ignored
    }

    rules = {
        rule["id"]: rule
        for rule in index.get("rules", [])
        if isinstance(rule, dict) and "id" in rule
    }
    affected_by_domain = _index_by_domain(index)
    affected_by_card = _index_by_card(index)
    affected_by_card_repo = _index_by_card_full_name(index)
    clean_domains = set(index.get("clean_domains") or [])
    release_scans = index.get("release_scans")
    if not isinstance(release_scans, dict):
        release_scans = {}
    index_clean_cards = _index_names(index, "clean_cards")
    ambiguous_cards = _index_names(index, "ambiguous_card_names")
    raw_ambiguous_clean = index.get("ambiguous_clean_cards")
    ambiguous_clean_cards = (
        {
            k.lower(): {str(r).lower() for r in v if isinstance(r, str)}
            for k, v in raw_ambiguous_clean.items()
            if isinstance(k, str) and isinstance(v, list)
        }
        if isinstance(raw_ambiguous_clean, dict)
        else {}
    )
    resolved_card_matches: set[str] = set()
    mismatched_repo_cards: set[str] = set()
    zero_file_cards = (_index_names(index, "zero_file_card_scans") & index_clean_cards) - affected_by_card.keys()
    unverified_cards = _index_names(index, "unverified_minified_cards")
    raw_card_hashes = index.get("card_hashes")
    card_hashes_by_repo: dict[str, dict[str, Any]] = {}
    hashes_by_basename: dict[str, list[dict[str, Any]]] = {}
    hash_repos_by_basename: dict[str, set[str]] = {}
    if isinstance(raw_card_hashes, dict):
        for repo_key, info in raw_card_hashes.items():
            if not isinstance(repo_key, str) or not isinstance(info, dict):
                continue
            files = info.get("files")
            if not isinstance(files, dict) or not files:
                continue
            norm_info = {
                "version": str(info.get("version") or "").strip(),
                "files": {
                    str(k).lower(): str(v).lower()
                    for k, v in files.items()
                    if isinstance(k, str) and isinstance(v, str) and v
                },
            }
            if not norm_info["files"]:
                continue
            repo_lower = repo_key.lower()
            card_hashes_by_repo[repo_lower] = norm_info
            base = repo_lower.rsplit("/", 1)[-1]
            hashes_by_basename.setdefault(base, []).append(norm_info)
            hash_repos_by_basename.setdefault(base, set()).add(repo_lower)
    card_hashes_by_name = {
        base: items[0]
        for base, items in hashes_by_basename.items()
        if len(items) == 1 and base not in ambiguous_cards
    }
    card_hash_statuses: dict[str, str] = {}
    seen_cards: set[str] = set()
    for entry in index.get("integrations", []):
        if isinstance(entry, dict) and entry.get("category") == "plugin":
            basename = str(entry.get("full_name") or "").rsplit("/", 1)[-1].lower()
            if basename in seen_cards or basename in index_clean_cards:
                ambiguous_cards.add(basename)
            seen_cards.add(basename)
    scanned_locally = (local_scan or {}).get("domains", {})
    rules_in_play = (local_scan or {}).get("rules_matchable", 0)
    cards_scanned_locally = (local_card_scan or {}).get("cards", {})
    card_rules_in_play = (local_card_scan or {}).get("rules_matchable", 0)

    def _unchecked(
        index_findings: list[dict[str, Any]], scan: dict[str, Any] | None,
        local: dict[str, Any], *, stale: bool = False,
    ) -> list[dict[str, Any]]:
        """Index findings the local scan was never able to look for.

        A local "clean" only speaks for the rules the local engine could run.
        When the index ships a rule whose matcher type this vendored engine
        predates, the engine silently drops it and reports clean anyway --
        and without this the index's finding would be discarded, telling the
        user an integration is fine while the index says it breaks.

        A scan that does not report ``rule_ids`` is from an engine that
        predates the field; there is nothing to compare against, so it keeps
        the old behaviour rather than resurrecting every index finding.
        """
        if stale:
            return index_findings
        if has_coverage_gaps(local):
            # A hit does not disprove other rules when some source was skipped.
            found = {f.get("rule_id") for f in local.get("findings", [])}
            return [f for f in index_findings if f.get("rule_id") not in found]
        ran = (scan or {}).get("rule_ids")
        if ran is None:
            return []
        known = set(ran)
        return [f for f in index_findings if f.get("rule_id") not in known]

    by_release: dict[str, list[str]] = {}
    details: list[dict[str, Any]] = []
    preview_deadlines: set[tuple[str, str, str]] = set()
    preview_findings: list[tuple[str, dict[str, Any]]] = []
    preview_uncertain: dict[tuple[str, str], dict[str, str]] = {}
    affected: list[str] = []
    clean: list[str] = []
    unknown: list[str] = []
    unknown_reasons: dict[str, str] = {}
    broken_now: dict[str, str] = {}
    imminent: dict[str, dict[str, Any]] = {}
    affected_cards: list[str] = []
    clean_cards: list[str] = []
    unknown_cards: list[str] = []
    broken_now_cards: dict[str, str] = {}
    imminent_cards: dict[str, dict[str, Any]] = {}
    card_reasons: dict[str, str] = {}
    affected_blueprints: list[str] = []
    affected_config_yaml: list[str] = []
    broken_now_blueprints: dict[str, str] = {}
    imminent_blueprints: dict[str, dict[str, Any]] = {}
    broken_now_config_yaml: dict[str, str] = {}
    imminent_config_yaml: dict[str, dict[str, Any]] = {}
    outdated_integrations: dict[str, str] = {}
    outdated_cards: dict[str, str] = {}
    updates_map = {
        str(k): str(v)
        for k, v in (available_updates or {}).items()
        if isinstance(k, str) and v
    }
    links: dict[str, dict[str, Any]] = {}
    card_links: dict[str, dict[str, Any]] = {}
    link_ranks: dict[tuple[str, str], tuple[tuple[int, ...], int]] = {}
    local_versions = (local_scan or {}).get("discovered_versions") or {}
    scanned_index = (local_scan or {}).get("index_generated_utc")
    expected_rules = rules_fingerprint(
        index.get("rules", []), current_version or index.get("core_version", ""),
    )

    def _same_scan_rules(scan: dict[str, Any] | None) -> bool:
        fingerprint = (scan or {}).get("rules_fingerprint")
        if fingerprint:
            return fingerprint == expected_rules
        scanned = (scan or {}).get("index_generated_utc")
        return not scanned or scanned == index.get("generated_utc")

    def _outdated_reason(kind: str, scan: dict[str, Any] | None) -> str:
        if kind in unavailable_scans:
            return "The latest local scan failed"
        if not _same_scan_rules(scan):
            return "Scan rules or the running Home Assistant version changed"
        if now and (completed := (scan or {}).get("completed_utc")):
            try:
                if timedelta(0) <= now - datetime.fromisoformat(completed) <= timedelta(days=1):
                    return ""
            except (TypeError, ValueError):
                pass
            return "The local scan is out of date"
        return ""

    integration_scan_reason = _outdated_reason("integrations", local_scan)
    card_scan_reason = _outdated_reason("cards", local_card_scan)

    # Today's index need not have different rules from yesterday's. Compare
    # the scan input, not just the timestamp, when the scanner provides it.
    comparable_scan = bool(release_scans and local_versions) and (
        _same_scan_rules(local_scan)
        if (local_scan or {}).get("rules_fingerprint")
        else not scanned_index or scanned_index == index.get("generated_utc")
    )

    def _days_until(release: str) -> int | None:
        if today is None:
            return None
        return _schedule_days_until(release, today)

    def _when(release: str) -> str:
        if release_estimated_date(release) is None:
            return "unscheduled"
        if current_version and not is_future(release, current_version):
            return "broken_now"
        days = _days_until(release)
        if days is not None and days <= alert_window_days:
            return "imminent"
        return "upcoming"

    def _add_details(
        domain: str,
        findings: list[dict[str, Any]],
        source: str,
        entry: dict[str, Any] | None,
        kind: str = "integration",
        *, outdated_reason: str = "",
    ) -> None:
        if kind == "card":
            affected_names = affected_cards
            broken_bucket, imminent_bucket = broken_now_cards, imminent_cards
        elif kind == "blueprint":
            affected_names = affected_blueprints
            broken_bucket, imminent_bucket = broken_now_blueprints, imminent_blueprints
        elif kind == "config":
            affected_names = affected_config_yaml
            broken_bucket, imminent_bucket = broken_now_config_yaml, imminent_config_yaml
        else:
            affected_names = affected
            broken_bucket, imminent_bucket = broken_now, imminent
        installed_version = installed.get(domain, "") if kind == "integration" else ""
        candidate = {}
        if (
            kind == "integration"
            and source == "local"
            and comparable_scan
            and local_versions.get(domain) == installed_version
        ):
            candidate = _release_hint(
                release_scans.get(domain), installed_version, entry, clean=domain in clean_domains
            )
        tagged_hits = {
            hit.get("rule_id") for hit in (entry or {}).get("findings", [])
            if isinstance(hit, dict)
        } if candidate else set()
        for finding in findings:
            release = str(finding.get("breaks_in", ""))
            uncertainty = (
                "Public index match; installed source did not confirm it" if source == "index"
                else outdated_reason if outdated_reason
                else finding.get("uncertainty", "")
            )
            when = "unconfirmed" if uncertainty else _when(release)
            days = _days_until(release)
            beyond_horizon = bool(
                report_window_days > 0
                and when != "broken_now"
                and days is not None
                and days > report_window_days
            )
            if not uncertainty and not beyond_horizon:
                if domain not in affected_names:
                    affected_names.append(domain)
                bucket = by_release.setdefault(release, [])
                if domain not in bucket:
                    bucket.append(domain)
            rule = rules.get(finding.get("rule_id"), {})
            rule_deadline = str(rule.get("breaks_in", release))
            if not uncertainty and preview_target:
                preview_deadlines.add((kind, domain, rule_deadline))
            elif uncertainty and valid_target(preview_target) and deadline_in_scope(rule_deadline, preview_target):
                preview_uncertain.setdefault((kind, domain), {
                    "kind": kind, "name": domain, "reason": uncertainty,
                })
            symbol = rule_search_term(rule)
            upstream = (entry or {}).get("upstream") or {}
            upstream_report = (
                _shown(upstream.get("report") or {})
                if not upstream.get("symbol") or upstream["symbol"] == symbol
                else {}
            )
            scanned_version = (entry or {}).get("version", "")
            if source == "local":
                # Discovery may have changed while the background scan ran.
                # Cards only report a scanned version when verified from a tagged GitHub archive.
                scanned_version = (
                    local_versions.get(domain, installed_version)
                    if kind == "integration"
                    else str((cards_scanned_locally.get(domain) or {}).get("remote_ref") or "")
                    if kind == "card"
                    else ""
                )
            release_hint = {**candidate, "symbol": rule.get("symbol") or symbol or ""} if (
                candidate and not uncertainty
                and rule.get("matchable")
                and (rule.get("match") or {}).get("type") in PYTHON_MATCHER_TYPES
                and finding.get("rule_id") not in tagged_hits
            ) else {}
            avail_update = updates_map.get(domain, "")
            if not beyond_horizon:
                if when == "broken_now":
                    previous = broken_bucket.get(domain)
                    if previous is None or parse_version(release) < parse_version(previous):
                        broken_bucket[domain] = release
                elif when == "imminent":
                    previous_entry = imminent_bucket.get(domain)
                    if previous_entry is None or parse_version(release) < parse_version(
                        previous_entry["release"]
                    ):
                        imminent_bucket[domain] = {
                            "release": release,
                            "days": days if days is not None else 0,
                        }
                link_key = (kind, domain)
                link_rank = (parse_version(release), -(2 * bool(release_hint) + bool(upstream_report)))
                if when in ("broken_now", "imminent") and (
                    link_key not in link_ranks or link_rank < link_ranks[link_key]
                ):
                    # What the notification needs to point somewhere useful.
                    link_ranks[link_key] = link_rank
                    if kind in ("integration", "card"):
                        target_links = card_links if kind == "card" else links
                        target_links[domain] = {
                            "repository": (entry or {}).get("full_name", ""),
                            "repo_url": (entry or {}).get("repo_url", ""),
                            "symbol": symbol,
                            # source can be a bare "file.py:418" reference.
                            "learn_more": rule.get("source_url") or rule.get("source") or "",
                            "archived": bool(upstream.get("archived")),
                            "issues_enabled": upstream.get("issues_enabled"),
                            "report": upstream_report,
                            **({"release_hint": release_hint} if release_hint else {}),
                            **({"available_update_version": avail_update} if avail_update else {}),
                        }
            detail = {
                "domain": domain,
                "kind": kind,
                "rule_id": finding.get("rule_id", ""),
                "breaks_in": release,
                "file": finding.get("file", ""),
                "line": finding.get("line", 0),
                "confidence": finding.get("confidence", ""),
                "source": source,
                "when": when,
                "days_until": days,
                "due": (
                    "Needs verification" if uncertainty else
                    "Removal date unknown" if when == "unscheduled" else describe_when(release, days)
                ),
                "repository": (
                    (entry or {}).get("full_name")
                    or release_hint.get("repository")
                    or (
                        str((cards_scanned_locally.get(domain) or {}).get("remote_repo") or "")
                        if kind == "card" else ""
                    )
                ),
                "scanned_version": scanned_version,
                "installed_version": installed_version,
                "message": clip(rule.get("message") or "", 300),
                "learn_more": rule.get("source", ""),
            }
            if uncertainty:
                detail["uncertainty"] = uncertainty
            # Only carried when the API warns before it is removed, so a
            # consumer never has to decide when two dates are really one.
            if reports_before_removal(rule.get("reports_in"), rule.get("breaks_in", "")):
                detail["reports_in"] = rule["reports_in"]
            if upstream_report:
                detail["upstream_report"] = upstream_report
            if release_hint:
                detail["release_hint"] = release_hint
            if avail_update:
                detail["available_update_version"] = avail_update
            if not beyond_horizon:
                details.append(detail)
            if preview_target and not uncertainty:
                preview_findings.append((rule_deadline, {
                    **detail,
                    "repo_url": (entry or {}).get("repo_url", ""),
                    "learn_more": rule.get("source_url") or detail["learn_more"],
                }))

    for domain in sorted(installed):
        # Breakage Radar is reported on like anything else.
        entry = affected_by_domain.get(domain)
        index_findings = [
            f for f in (entry or {}).get("findings", []) if isinstance(f, dict)
        ]
        local = scanned_locally.get(domain)

        version_changed = domain in local_versions and local_versions[domain] != installed[domain]
        outdated_reason = (
            "Installed integration version changed" if version_changed else integration_scan_reason
        )
        if outdated_reason and local:
            outdated_integrations[domain] = outdated_reason
        unchecked = (
            _unchecked(index_findings, local_scan, local, stale=bool(outdated_reason)) if local else []
        )
        if local and local.get("status") == "affected":
            _add_details(domain, local.get("findings", []), "local", entry, outdated_reason=outdated_reason)
            if unchecked:
                _add_details(domain, unchecked, "index", entry)
        elif local and not outdated_reason and local.get("status") == "clean" and rules_in_play > 0:
            if unchecked:
                _add_details(domain, unchecked, "index", entry)
            else:
                clean.append(domain)
        elif index_findings:
            _add_details(domain, index_findings, "index", entry)
        else:
            unknown.append(domain)
            reason = outdated_reason or (local or {}).get("reason")
            if not reason and (entry is not None or domain in clean_domains):
                reason = "The public index has no findings; installed source was not verified"
            if reason:
                unknown_reasons[domain] = reason

    for card in installed_cards:
        card_key = card.lower()
        repo_info = (card_repositories or {}).get(card_key) or (card_repositories or {}).get(card)
        repo_full_name = str((repo_info or {}).get("full_name") or "").lower()
        if repo_full_name:
            if repo_full_name in affected_by_card_repo:
                entry = affected_by_card_repo[repo_full_name]
                resolved_card_matches.add(card_key)
            elif card_key in ambiguous_cards:
                entry = None
                if (
                    repo_full_name in ambiguous_clean_cards.get(card_key, ())
                    or repo_full_name in card_hashes_by_repo
                ):
                    resolved_card_matches.add(card_key)
            else:
                cand = affected_by_card.get(card_key)
                cand_repo = str((cand or {}).get("full_name") or "").lower()
                known_other_repo = (
                    (cand is not None and bool(cand_repo) and cand_repo != repo_full_name)
                    or (
                        card_key in hash_repos_by_basename
                        and repo_full_name not in hash_repos_by_basename[card_key]
                    )
                    or (
                        card_key in ambiguous_clean_cards
                        and repo_full_name not in ambiguous_clean_cards[card_key]
                    )
                )
                if known_other_repo:
                    entry = None
                    mismatched_repo_cards.add(card_key)
                else:
                    entry = cand
                    if cand is not None:
                        resolved_card_matches.add(card_key)
        else:
            entry = affected_by_card.get(card_key)
        index_findings = [
            f for f in (entry or {}).get("findings", []) if isinstance(f, dict)
        ]
        local = cards_scanned_locally.get(card)

        if card_scan_reason and local:
            outdated_cards[card] = card_scan_reason
        unchecked = (
            _unchecked(index_findings, local_card_scan, local, stale=bool(card_scan_reason)) if local else []
        )
        if local and local.get("status") == "affected":
            _add_details(card, local.get("findings", []), "local", entry, kind="card",
                         outdated_reason=card_scan_reason)
            if unchecked:
                _add_details(card, unchecked, "index", entry, kind="card")
        elif local and not card_scan_reason and local.get("status") == "clean" and card_rules_in_play > 0:
            if unchecked:
                _add_details(card, unchecked, "index", entry, kind="card")
            else:
                clean_cards.append(card)
        elif index_findings:
            _add_details(card, index_findings, "index", entry, kind="card")
        else:
            unknown_cards.append(card)
            reason = card_scan_reason or (local or {}).get("reason")
            if not reason and (
                entry is not None
                or (card_key in index_clean_cards and card_key not in mismatched_repo_cards)
                or card_key in resolved_card_matches
            ):
                reason = "The public index has no findings; installed source was not verified"
            if reason:
                card_reasons[card] = reason

        if local and not card_scan_reason:
            if local.get("remote_hash_mismatch") or local.get("file_hash_conflict"):
                card_hash_statuses[card] = "hash_mismatch"
                if repo_full_name and card_key in ambiguous_cards:
                    resolved_card_matches.add(card_key)
            elif (
                (
                    local.get("status") in ("unknown", "partial")
                    or (local.get("status") == "affected" and has_coverage_gaps(local))
                )
                and (
                    (card_key in index_clean_cards and card_key not in mismatched_repo_cards)
                    or card_key in resolved_card_matches
                    or repo_full_name in card_hashes_by_repo
                    or entry is not None
                )
            ):
                hash_info = (
                    card_hashes_by_repo.get(repo_full_name)
                    if repo_full_name
                    else card_hashes_by_name.get(card_key)
                )
                local_hashes = (
                    local.get("file_hashes")
                    if isinstance(local.get("file_hashes"), dict)
                    else {}
                )
                minified_hashes = (
                    local.get("minified_file_hashes")
                    if isinstance(local.get("minified_file_hashes"), dict)
                    else {}
                )
                local_version = str((repo_info or {}).get("version") or "").strip().lstrip("vV")
                entry_version = str((hash_info or {}).get("version") or "").strip().lstrip("vV")
                version_compatible = bool(local_version) and (
                    not entry_version or local_version == entry_version
                )
                if hash_info and version_compatible and (minified_hashes or local_hashes):
                    pub_files = hash_info["files"]
                    norm_local = {
                        str(fname).lower(): str(digest).lower()
                        for fname, digest in local_hashes.items()
                    }
                    norm_min = {
                        str(fname).lower(): str(digest).lower()
                        for fname, digest in minified_hashes.items()
                    }
                    overlap_mismatch = any(
                        pub_files[fname] != digest
                        for fname, digest in norm_local.items()
                        if fname in pub_files
                    )
                    min_overlap_mismatch = any(
                        pub_files[fname] != digest
                        for fname, digest in norm_min.items()
                        if fname in pub_files
                    )
                    required = norm_min or norm_local
                    has_partial_match = any(
                        pub_files.get(fname) == digest
                        for fname, digest in required.items()
                    )
                    if (local.get("files_scanned") or 0) == 0:
                        all_match = (
                            bool(required)
                            and not overlap_mismatch
                            and all(
                                pub_files.get(fname) == digest
                                for fname, digest in required.items()
                            )
                        )
                        if all_match:
                            card_hash_statuses[card] = "hash_match"
                        elif overlap_mismatch or not has_partial_match:
                            card_hash_statuses[card] = "hash_mismatch"
                    elif overlap_mismatch or min_overlap_mismatch or not has_partial_match:
                        card_hash_statuses[card] = "hash_mismatch"
                    if card in card_hash_statuses and repo_full_name and card_key in ambiguous_cards:
                        resolved_card_matches.add(card_key)

    yaml_scan_reason = _outdated_reason("yaml", local_yaml_scan)
    yaml_rules_matchable = int((local_yaml_scan or {}).get("rules_matchable") or 0)
    for yaml_kind, yaml_bucket in (
        ("blueprint", yaml_blueprints),
        ("config", yaml_config_files),
    ):
        for name in sorted(yaml_bucket):
            local_res = yaml_bucket.get(name) or {}
            findings = local_res.get("findings") or []
            if findings:
                _add_details(
                    name,
                    findings,
                    "local",
                    None,
                    kind=yaml_kind,
                    outdated_reason=yaml_scan_reason,
                )

    details.sort(
        key=lambda d: (bool(d.get("uncertainty")), parse_version(d["breaks_in"]), d["domain"], d["file"], d["line"])
    )
    truncated = len(details) > MAX_DETAILS

    # A component already broken gets one alert, even if another rule is imminent.
    for name in broken_now:
        imminent.pop(name, None)
    for name in broken_now_cards:
        imminent_cards.pop(name, None)
    for name in broken_now_blueprints:
        imminent_blueprints.pop(name, None)
    for name in broken_now_config_yaml:
        imminent_config_yaml.pop(name, None)

    # A wide window on a system with many affected integrations would other-
    # wise raise a notification for each one. Keep the nearest few; the rest
    # are in the summary, which carries every date anyway. Cards share the
    # same budget: the cap exists for the Repairs panel, which shows both.
    if (
        len(imminent)
        + len(imminent_cards)
        + len(imminent_blueprints)
        + len(imminent_config_yaml)
        > MAX_ALERT_CARDS
    ):
        nearest = sorted(
            [("integration", k, v) for k, v in imminent.items()]
            + [("card", k, v) for k, v in imminent_cards.items()]
            + [("blueprint", k, v) for k, v in imminent_blueprints.items()]
            + [("config", k, v) for k, v in imminent_config_yaml.items()],
            key=lambda item: item[2]["days"],
        )[:MAX_ALERT_CARDS]
        imminent = {k: v for kind, k, v in nearest if kind == "integration"}
        imminent_cards = {k: v for kind, k, v in nearest if kind == "card"}
        imminent_blueprints = {k: v for kind, k, v in nearest if kind == "blueprint"}
        imminent_config_yaml = {k: v for kind, k, v in nearest if kind == "config"}

    schedule = []
    for release, domains in sorted(
        by_release.items(), key=lambda item: (_when(item[0]) == "unscheduled", parse_version(item[0]))
    ):
        days = _days_until(release)
        when = _when(release)
        schedule.append(
            {
                "release": release,
                "due": describe_when(release, days) if when != "unscheduled" else "Removal date unknown",
                "days_until": days,
                "when": when,
                "domains": sorted(domains),
                "count": len(domains),
            }
        )

    target = target_findings(preview_deadlines, preview_target)
    target["blocker_details"] = blocker_details(preview_findings, preview_target)
    target["unconfirmed_count"] = len(preview_uncertain)
    target["unconfirmed_details"] = list(preview_uncertain.values())
    # Advisory-only rules do not claim to be machine-checkable. A rule
    # published as matchable but newer than this engine is a coverage gap.
    unsupported_rules = [
        rule for rule in rules.values()
        if rule.get("matchable")
        and (rule.get("match") or {}).get("type") not in MATCHER_TYPES
    ] if installed or installed_cards else []
    target["unsupported_rule_count"] = len(unsupported_rules)
    target["unchecked_rules"] = sum(
        deadline_in_scope(str(rule.get("breaks_in", "")), preview_target)
        for rule in unsupported_rules
    ) if valid_target(preview_target) else 0

    scan_coverage: dict[str, Any] = {
        "integrations": _scan_coverage(
            local_scan, "domains", installed, affected_by_domain.keys() | clean_domains,
            outdated=outdated_integrations,
        ),
        "cards": _scan_coverage(
            local_card_scan, "cards", installed_cards,
            ((affected_by_card.keys() | index_clean_cards) - mismatched_repo_cards) | resolved_card_matches,
            ambiguous_cards - resolved_card_matches,
            zero_file_cards - mismatched_repo_cards,
            outdated=outdated_cards,
            unverified_matches=unverified_cards - affected_by_card.keys() - index_clean_cards - resolved_card_matches - zero_file_cards - mismatched_repo_cards,
            hash_statuses=card_hash_statuses,
        ),
    }
    if local_yaml_scan is not None and (
        yaml_rules_matchable > 0 or affected_blueprints or affected_config_yaml
    ):
        if yaml_blueprints:
            scan_coverage["blueprints"] = _scan_coverage(
                local_yaml_scan, "blueprints", yaml_blueprints.keys(), set(),
            )
        if yaml_config_files:
            scan_coverage["config_yaml"] = _scan_coverage(
                local_yaml_scan, "config_yaml", yaml_config_files.keys(), set(),
            )

    return {
        "affected_count": len(affected),
        "affected_domains": affected,
        "details": details[:MAX_DETAILS],
        "details_truncated": truncated,
        "total_findings": len(details),
        "target_findings": target,
        "installed_count": len(installed),
        "clean_domains": clean,
        "not_in_index": unknown,
        "not_in_index_reasons": unknown_reasons,
        "broken_now": broken_now,
        "broken_now_count": len(broken_now),
        "imminent": imminent,
        "imminent_count": len(imminent),
        "cards_installed_count": len(installed_cards),
        "affected_cards": affected_cards,
        "clean_cards": clean_cards,
        "cards_not_analysed": unknown_cards,
        "cards_not_analysed_reasons": card_reasons,
        "broken_now_cards": broken_now_cards,
        "imminent_cards": imminent_cards,
        "summarised_cards": sorted(
            set(affected_cards) - set(broken_now_cards) - set(imminent_cards)
        ),
        "blueprints_installed_count": len(yaml_blueprints),
        "affected_blueprints": affected_blueprints,
        "broken_now_blueprints": broken_now_blueprints,
        "imminent_blueprints": imminent_blueprints,
        "summarised_blueprints": sorted(
            set(affected_blueprints)
            - set(broken_now_blueprints)
            - set(imminent_blueprints)
        ),
        "config_yaml_installed_count": len(yaml_config_files),
        "affected_config_yaml": affected_config_yaml,
        "broken_now_config_yaml": broken_now_config_yaml,
        "imminent_config_yaml": imminent_config_yaml,
        "summarised_config_yaml": sorted(
            set(affected_config_yaml)
            - set(broken_now_config_yaml)
            - set(imminent_config_yaml)
        ),
        "yaml_files_scanned": (local_yaml_scan or {}).get("files_scanned", 0),
        "yaml_unparsed_files": (local_yaml_scan or {}).get("unparsed_files", 0),
        "yaml_skipped_files": (local_yaml_scan or {}).get("skipped_files", 0),
        "links": card_links | links,
        "card_links": card_links,
        "schedule": schedule,
        "summarised_domains": sorted(
            set(affected) - set(broken_now) - set(imminent)
        ),
        "alert_window_days": alert_window_days,
        "report_window_days": report_window_days,
        "ignored_domains": sorted(ignored),
        "snoozed_domains": dict(sorted(active_snoozes.items())),
        "files_scanned": (local_scan or {}).get("files_scanned", 0),
        "unparsed_files": (local_scan or {}).get("unparsed_files", 0),
        "skipped_files": (local_scan or {}).get("skipped_files", 0),
        "card_files_scanned": (local_card_scan or {}).get("files_scanned", 0),
        "card_unparsed_files": (local_card_scan or {}).get("unparsed_files", 0),
        "card_skipped_files": (local_card_scan or {}).get("skipped_files", 0),
        "skipped_minified_files": (local_card_scan or {}).get("skipped_minified", 0),
        "skipped_compressed_files": (local_card_scan or {}).get("skipped_compressed", 0),
        "scan_coverage": scan_coverage,
        "installed_versions": installed,
        "local_scan_enabled": local_scan is not None,
        "index_generated_utc": index.get("generated_utc", ""),
        "index_core_version": index.get("core_version", ""),
        "index_schema": index.get("schema"),
        **({"available_updates": updates_map} if updates_map else {}),
        **({"core_update_version": core_update_version} if core_update_version else {}),
        "earliest_release": next(
            (group["release"] for group in schedule if group["when"] != "unscheduled"), None,
        ),
    }


def validate_index(payload: Any) -> str | None:
    """Return an error string if ``payload`` is not a usable schema-1 index."""
    if not isinstance(payload, dict):
        return f"index is {type(payload).__name__}, expected an object"
    schema = payload.get("schema")
    if schema != SUPPORTED_SCHEMA:
        return f"index schema {schema!r} is not supported (need {SUPPORTED_SCHEMA})"
    if not isinstance(payload.get("integrations"), list):
        return "index has no 'integrations' list"
    if not isinstance(payload.get("rules"), list):
        return "index has no 'rules' list"
    return None
