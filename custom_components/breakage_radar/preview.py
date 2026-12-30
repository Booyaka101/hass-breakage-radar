"""Local, target-specific interpretation of the scan, without Home Assistant I/O."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

_MONTH = r"20[0-9]{2}\.(?:[1-9]|1[0-2])"
_RELEASE = re.compile(rf"(?P<month>{_MONTH})(?:\.[0-9]+)?(?P<pre>(?:\.?dev|a|b|rc)[0-9]+)?")
_INDEX_MAX_AGE = timedelta(days=3)
_COVERAGE_GAPS = (
    "unparsed_files", "skipped_files", "skipped_minified", "skipped_compressed",
    "unreadable_directories",
)
PREVIEW_STATES = (
    "scanning", "action_needed", "action_needed_incomplete", "incomplete", "no_known_blockers",
    "no_blockers_limited", "index_stale", "index_unavailable",
)
NEXT_STEPS = (
    "wait_for_scan", "review_blockers", "recheck_after_updates", "choose_target",
    "retry_download", "wait_for_index", "check_logs", "update_radar",
    "review_unchecked_files", "review_unknown_deadlines", "rescan", "inventory_changed",
    "review_unconfirmed",
)
DETAIL_ROWS = 4
_GAP_ORDER = {"not_checked": 0, "partial_local": 1, "public_index_only": 2}


def valid_target(value: str) -> bool:
    """Accept a stable Home Assistant series, not an individual patch or beta."""
    return re.fullmatch(_MONTH, value) is not None


def next_stable(running: str) -> str:
    """Preview this month's stable release on beta, otherwise the next month."""
    match = _RELEASE.fullmatch(running)
    if not match:
        return ""
    month = match["month"]
    if match["pre"]:
        return month
    year, number = _key(month)
    return f"{year + (number == 12)}.{number % 12 + 1}"


def _key(month: str) -> tuple[int, int]:
    year, number = month.split(".")
    return int(year), int(number)


def _release_key(release: str) -> tuple[int, int] | None:
    match = _RELEASE.fullmatch(release)
    return _key(match["month"]) if match else None


def deadline_in_scope(release: str, target: str) -> bool:
    """Unscheduled removals cannot be ruled out for a selected target."""
    deadline = _release_key(release)
    return deadline is None or deadline <= _key(target)


def has_coverage_gaps(item: dict) -> bool:
    return any(item.get(field) for field in _COVERAGE_GAPS)


def _format_blocker_label(kind: str, name: str, year: int, month: int) -> str:
    clipped = name[:45]
    if kind == "card":
        return f"{clipped} card ({year}.{month})"
    if kind == "blueprint":
        return f"{clipped} blueprint ({year}.{month})"
    if kind == "config":
        return f"{clipped} ({year}.{month})"
    return f"{clipped} ({year}.{month})"


def target_findings(
    deadlines: Iterable[tuple[str, str, str]], target: str
) -> dict[str, Any]:
    """Group by installed component before the report's findings are truncated."""
    blockers: dict[tuple[str, str], tuple[int, int]] = {}
    unknown = set()
    later = set()
    if valid_target(target):
        limit = _key(target)
        for kind, domain, release in deadlines:
            component = kind, domain
            month = _release_key(release)
            if month is None:
                unknown.add(component)
            elif month <= limit:
                blockers[component] = min(month, blockers.get(component, month))
            else:
                later.add(component)
    names = [
        _format_blocker_label(kind, name, year, month)
        for (kind, name), (year, month) in sorted(blockers.items(), key=lambda item: (item[1], item[0]))[:8]
    ]
    return {
        "target_release": target,
        "blocker_count": len(blockers),
        "blockers": names,
        "other_blockers": len(blockers) - len(names),
        "unknown_deadlines": len(unknown),
        "later_deadlines": len(later),
    }


def _web_link(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 512:
        return ""
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and not url.username and not url.password:
            return value
    except ValueError:
        pass
    return ""


def blocker_details(
    findings: Iterable[tuple[str, dict]], target: str,
) -> list[dict[str, str]]:
    """One entry per target blocker, prioritising its earliest removal."""
    if not valid_target(target):
        return []
    ranked = {}
    limit = _key(target)
    for release, finding in findings:
        month = _release_key(release)
        if month is None or month > limit:
            continue
        component = finding["kind"], finding["domain"]
        hint = finding.get("release_hint") or {}
        upstream = finding.get("upstream_report") or {}
        link = ""
        evidence = ""
        rank = 4
        if link := _web_link(hint.get("url")):
            evidence = f"One finding absent in checked tag {hint['tag']}; no verified fix."
            rank = 0
        elif link := _web_link(upstream.get("url")):
            evidence = "Upstream report; no verified fix."
            rank = 1
        elif link := _web_link(finding.get("repo_url")):
            evidence = "Project repository; no verified fix."
            rank = 2
        elif link := _web_link(finding.get("learn_more")):
            evidence = "Removal notice; no verified fix."
            rank = 3
        else:
            evidence = "No verified fix."
        priority = month, rank
        if avail_update := str(finding.get("available_update_version") or "").strip():
            evidence = f"Update {avail_update} available. {evidence}"
        if component not in ranked or priority < ranked[component][0]:
            row_data: dict[str, str] = {
                "kind": component[0],
                "name": component[1],
                "deadline": f"{month[0]}.{month[1]}",
                "installed_version": finding.get("installed_version") or "",
                "scanned_version": finding.get("scanned_version") or "",
                "source": finding["source"],
                "evidence": evidence,
                "url": link,
            }
            if avail_update:
                row_data["available_update_version"] = avail_update
            ranked[component] = priority, row_data
    return [
        row for _, (_, row) in sorted(
            ranked.items(), key=lambda item: (item[1][0][0], item[0]),
        )
    ]


def index_is_current(generated: str, now: datetime) -> bool:
    try:
        stamp = datetime.fromisoformat(generated)
        return stamp.tzinfo is not None and timedelta(0) <= now - stamp <= _INDEX_MAX_AGE
    except (ValueError, TypeError):
        return False


def unchecked_components(part: dict, index_generated: str) -> set[str]:
    """The names for which absence of a finding is not evidence of a fix."""
    items = part["components"]
    if (
        not part["rules_matchable"]
        or not part["completed_utc"]
        or part["index_generated_utc"] != index_generated
    ):
        return set(items)
    return {
        name for name, item in items.items()
        if item["status"] not in {"clean", "affected"}
        or has_coverage_gaps(item)
    }


def _format_bytes(size: int) -> str:
    if size >= 1_000_000:
        return f"{size / 1_000_000:.1f} MB"
    if size >= 1_000:
        return f"{size / 1_000:.0f} KB"
    return f"{size} B"


def unchecked_details(
    coverage: dict, index_generated: str, discovery_issues: dict[str, set[str]],
    incomplete_discovery: set[str], *, index_stale: bool = False,
) -> list[dict[str, Any]]:
    """Explain local gaps without exposing file paths in the UI."""
    rows = []
    for kind, part in coverage.items():
        items = part["components"]
        mismatches = discovery_issues.get(kind, set())
        unchecked = unchecked_components(part, index_generated) | mismatches
        if kind in incomplete_discovery:
            unchecked.update(items)
        for name in sorted(unchecked):
            item = items.get(name, {})
            index_match = item.get("index_match", "none")
            current = part["index_generated_utc"] == index_generated and part["completed_utc"]
            checked = item.get("files_scanned") or 0
            state = "not_checked"
            if name in mismatches:
                reason = "Installed inventory changed or could not be confirmed"
            elif kind in incomplete_discovery:
                reason = "Local scan could not verify this component"
            elif not current:
                reason = "Not yet checked against this index"
            elif not part["rules_matchable"]:
                reason = "No compatible rules to check"
            else:
                if checked:
                    state = "partial_local"
                size_skip_label = "individual files over the byte limit"
                if item.get("file_size_skips") and item.get("largest_skipped_file"):
                    largest_name = str(item["largest_skipped_file"])
                    largest_bytes = int(item.get("largest_skipped_bytes") or 0)
                    size_info = f", {_format_bytes(largest_bytes)}" if largest_bytes else ""
                    size_skip_label = f"{size_skip_label} (largest: {largest_name}{size_info})"
                minified_skip_label = "minified bundles skipped"
                if item.get("skipped_minified") and item.get("extra_unverified_files"):
                    extra_names = [str(f) for f in item["extra_unverified_files"]]
                    listed = ", ".join(extra_names[:3]) + (
                        f" (+{len(extra_names) - 3} more)" if len(extra_names) > 3 else ""
                    )
                    extra_count = int(
                        item.get("extra_unverified_count")
                        or item.get("skipped_minified")
                        or len(extra_names)
                    )
                    plural = "" if extra_count == 1 else "s"
                    minified_skip_label = (
                        f"{extra_count} extra minified bundle{plural} not in the GitHub release "
                        f"({listed}); remove leftover files or reinstall the card"
                    )
                gaps = [
                    label for field, label in (
                        ("unreadable_directories", "unreadable directories"),
                        ("unparsed_files", "unreadable or unparseable files"),
                        ("skipped_minified", minified_skip_label),
                        ("skipped_compressed", "compressed bundles skipped"),
                        ("file_count_skips", "file-count limit reached"),
                        ("file_size_skips", size_skip_label),
                    ) if item.get(field)
                ]
                if item.get("skipped_files") and not any(
                    item.get(field) for field in ("file_count_skips", "file_size_skips")
                ):
                    gaps.append("files skipped by scan limits")
                if gaps == ["minified bundles skipped"] and not checked:
                    gaps = ["only minified bundles were available to scan"]
                reason = ", ".join(gaps) or item.get("reason") or "No compatible rules or local result"
                reason = reason[0].upper() + reason[1:]
                if item.get("source_files") and gaps:
                    reason = f"{checked}/{item['source_files']} files checked. {reason}"
            if state == "not_checked" and index_match in {"name_only", "hash_match"} and not index_stale:
                state = "public_index_only"
            if (
                state in ("not_checked", "partial_local")
                and index_match == "hash_mismatch"
                and not index_stale
                and "hash mismatch" not in reason.lower()
            ):
                reason = f"{reason.rstrip('.')}. Public index hash mismatch (local files differ)"
            row: dict[str, Any] = {
                "kind": kind, "name": name, "state": state, "reason": reason,
                "index_match": "stale" if index_stale and index_match in {"name_only", "hash_match"} else index_match,
            }
            if kind == "cards" and current and item.get("source_files"):
                row["has_local_source"] = True
            rows.append(row)
    return sorted(rows, key=lambda row: _GAP_ORDER[row["state"]])


def build_preview(
    target_report: dict,
    coverage: dict,
    *,
    index_generated: str,
    now: datetime,
    pending: bool,
    last_scan: datetime | None,
    scan_failed: bool,
    discovery_issues: dict[str, set[str]] | None = None,
    incomplete_discovery: set[str] = frozenset(),
) -> dict[str, Any]:
    """A known blocker stays visible even when other coverage is incomplete."""
    index_stale = not index_is_current(index_generated, now)
    discovery_issues = discovery_issues or {}
    rows = [] if pending else unchecked_details(
        coverage, index_generated, discovery_issues, incomplete_discovery, index_stale=index_stale,
    )
    counts = dict.fromkeys(("partial_local", "public_index_only", "not_checked"), 0)
    locally_checked = sum(len(part["components"]) for part in coverage.values())
    for row in rows:
        counts[row["state"]] += 1
        locally_checked -= row["name"] in coverage[row["kind"]]["components"]
    inventory_changed = any(discovery_issues.values())
    scan_stale = last_scan is None or now - last_scan > timedelta(days=1) or any(
        part["components"] and part["index_generated_utc"] != index_generated
        for part in coverage.values()
    )
    # Show the first actionable reason without hiding the verdict or blockers.
    reason = next((reason for applies, reason in (
        (not target_report["target_release"], "choose_target"),
        (index_stale, "wait_for_index"),
        (scan_failed, "check_logs"),
        (inventory_changed, "inventory_changed"),
        (target_report.get("unchecked_rules"), "update_radar"),
        (scan_stale, "rescan"),
        (target_report["unknown_deadlines"], "review_unknown_deadlines"),
        (target_report.get("unconfirmed_count"), "review_unconfirmed"),
        (rows, "review_unchecked_files"),
    ) if applies), None)
    incomplete = reason is not None and not pending
    unsupported = target_report.get("unsupported_rule_count", target_report.get("unchecked_rules", 0))
    coverage_limited = rows or unsupported or target_report.get("unconfirmed_count")
    if pending:
        status = "scanning"
    elif target_report["blocker_count"]:
        status = "action_needed_incomplete" if incomplete else "action_needed"
    elif index_stale:
        status = "index_stale"
    elif reason == "review_unchecked_files" and (
        locally_checked or counts["partial_local"] or counts["public_index_only"]
    ):
        status = "no_blockers_limited"
    elif incomplete:
        status = "incomplete"
    else:
        status = "no_known_blockers"

    return {
        **target_report,
        "status": status,
        "next_step": (
            "wait_for_scan" if pending else
            "review_blockers" if target_report["blocker_count"] and reason == "review_unchecked_files" else reason
            or ("review_blockers" if target_report["blocker_count"] else "recheck_after_updates")
        ),
        "coverage_incomplete": incomplete,
        "coverage_state": (
            "checking" if pending else "failed" if scan_failed else
            "stale" if index_stale or scan_stale else "limited" if coverage_limited else "complete"
        ),
        "coverage_counts": {
            "locally_checked": locally_checked,
            **counts,
        } if not pending else None,
        "unchecked_details": rows,
        "full_local_scan": not (
            pending or scan_failed or index_stale or scan_stale or coverage_limited
        ),
        "index_stale": index_stale,
        "last_scan": last_scan.isoformat() if last_scan else None,
    }


def format_coverage_summary(preview: Mapping[str, Any]) -> str:
    """Return a concise human-readable coverage summary for sensors and actions."""
    coverage_state = preview.get("coverage_state")
    if coverage_state in ("stale", "failed"):
        return "Out of date" if coverage_state == "stale" else "Check failed"
    counts = preview.get("coverage_counts")
    if not isinstance(counts, Mapping):
        return ""
    summary = " · ".join(
        f"{counts[key]} {label}"
        for key, label in (
            ("locally_checked", "checked locally"),
            ("partial_local", "partially checked"),
            ("public_index_only", "public index only (not checked locally)"),
            ("not_checked", "not checked"),
        )
        if counts.get(key)
    )
    return summary or "No custom integrations or cards to check"
