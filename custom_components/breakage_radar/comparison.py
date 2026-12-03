"""Compare one saved scan without treating missing evidence as a fix."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .preview import deadline_in_scope, index_is_current, valid_target

COMPARISON_STATES = (
    "no_baseline", "scan_again", "rechecking", "compared", "comparison_limited", "recheck_unavailable",
    "storage_unavailable",
)
_KINDS = {"integration": "integrations", "card": "cards"}


def _source(evidence: bool | str | None) -> str:
    if evidence is None:
        return "not_reported"
    if evidence == "unconfirmed":
        return evidence
    return "local" if evidence else "public_index"


def snapshot(
    report: dict[str, Any], rules: str, ignored: tuple[str, ...],
) -> dict[str, Any] | None:
    """Capture bounded, line-independent rule findings from a current scan."""
    preview = report["upgrade_preview"]
    target = preview["target_release"]
    details = report["details"]
    if (
        not valid_target(target)
        or preview["coverage_state"] not in {"complete", "limited"}
        or preview["next_step"] == "inventory_changed"
        or not preview["last_scan"]
        or report["details_truncated"]
        or len(details) != report["total_findings"]
    ):
        return None

    inventory = {
        kind: sorted(report["scan_coverage"][plural]["components"])
        for kind, plural in _KINDS.items()
    }
    unchecked = {(row["kind"], row["name"]) for row in preview["unchecked_details"]}
    checked = {
        kind: [name for name in names if (_KINDS[kind], name) not in unchecked]
        for kind, names in inventory.items()
    }
    findings: dict[tuple[str, str, str, str], bool | str] = {}
    for item in details:
        release = item["breaks_in"]
        if deadline_in_scope(release, target):
            key = (item["kind"], item["domain"], item["rule_id"], release)
            evidence = (
                False if item["source"] != "local" else
                "unconfirmed" if item.get("uncertainty") else True
            )
            if key not in findings or evidence is True or (
                evidence == "unconfirmed" and findings[key] is False
            ):
                findings[key] = evidence
    return {
        "target": target,
        "scan": preview["last_scan"],
        "limited": preview["coverage_state"] == "limited",
        "index": report["index_generated_utc"],
        "rules": rules,
        "ignored": sorted(set(ignored)),
        "inventory": inventory,
        "checked": checked,
        "findings": [[*key, local] for key, local in sorted(findings.items())],
    }


def valid_baseline(value: Any) -> bool:
    """Reject incomplete saved data instead of trusting an invalid baseline."""
    if not isinstance(value, dict) or not isinstance(value.get("limited"), bool) or not all(
        isinstance(value.get(key), str) and value[key] for key in ("index", "scan", "target", "rules")
    ):
        return False
    try:
        if datetime.fromisoformat(value["scan"]).utcoffset() is None:
            return False
    except ValueError:
        return False

    def names(items):
        return isinstance(items, list) and all(isinstance(item, str) for item in items)

    if not valid_target(value["target"]) or not names(value.get("ignored")):
        return False
    for key in ("inventory", "checked"):
        group = value.get(key)
        if not isinstance(group, dict) or not all(names(group.get(kind)) for kind in _KINDS):
            return False
    if any(not set(value["checked"][kind]) <= set(value["inventory"][kind]) for kind in _KINDS):
        return False
    findings = value.get("findings")
    return isinstance(findings, list) and all(
        isinstance(row, list) and len(row) == 5 and names(row[:4])
        and row[0] in _KINDS and row[1] in value["inventory"][row[0]]
        and (isinstance(row[4], bool) or row[4] == "unconfirmed")
        for row in findings
    )


def fresh_scan(candidate: dict[str, Any] | None, now: datetime) -> bool:
    """Do not use a formerly current snapshot after it ages out."""
    return candidate is not None and index_is_current(candidate["index"], now) and timedelta(0) <= (
        now - datetime.fromisoformat(candidate["scan"])
    ) <= timedelta(days=1)


def compare(
    baseline: dict[str, Any] | None, current: dict[str, Any] | None, now: datetime,
    *, pending: bool = False, unavailable_reason: str = "",
) -> dict[str, Any]:
    """Missing findings need local evidence on both sides of the comparison."""
    if baseline is None:
        return {"status": "no_baseline", **({"reason": unavailable_reason} if unavailable_reason and not pending else {})}
    result = {
        "baseline_scan": baseline["scan"],
        "target": baseline["target"],
        "new": [],
        "still_reported": [],
        "not_found": [],
        "unverified": [],
    }
    if pending:
        return {**result, "status": "rechecking"}
    reason = ""
    if not fresh_scan(current, now):
        reason = unavailable_reason or "No current scan with a complete findings list. Run Scan now."
    elif datetime.fromisoformat(current["scan"]) <= datetime.fromisoformat(baseline["scan"]):
        return {**result, "status": "scan_again"}
    elif current["target"] != baseline["target"]:
        reason = "The Home Assistant target changed."
    elif current["rules"] != baseline["rules"]:
        reason = "The scan rules or matching engine changed."
    elif any(current[key] != baseline[key] for key in ("inventory", "ignored")):
        reason = "The component inventory or ignore settings changed."

    def details(key, before: str, after: str):
        kind, name, rule, release = key
        return {
            "kind": kind, "name": name, "rule": rule, "deadline": release,
            "baseline_evidence": before, "current_evidence": after,
        }

    if reason:
        return {
            **result, "status": "recheck_unavailable", "reason": reason,
            "unverified": [
                details(row[:4], _source(row[4]), "not_compared") for row in baseline["findings"]
            ],
        }

    result["current_scan"] = current["scan"]
    old = {tuple(row[:4]): row[4] for row in baseline["findings"]}
    new = {tuple(row[:4]): row[4] for row in current["findings"]}
    comparable = {
        kind: set(baseline["checked"][kind]) & set(current["checked"][kind])
        for kind in _KINDS
    }
    for key in sorted(old.keys() | new.keys()):
        kind, name, _, _ = key
        reason = ""
        before, after = old.get(key), new.get(key)
        if before is True and after is True:
            group = "still_reported"
        elif "unconfirmed" in (before, after):
            group = "unverified"
            reason = "At least one scan could not verify the local match."
        elif before is False or after is False:
            group = "unverified"
            reason = (
                "Evidence changed between local files and the public index."
                if before or after else "Public index evidence only."
            )
        elif name not in comparable[kind]:
            group = "unverified"
            reason = "Local coverage was incomplete in one or both scans."
        else:
            group = "not_found" if key in old else "new"
        row = details(key, _source(before), _source(after))
        if reason:
            row["reason"] = reason
        result[group].append(row)
    return {
        **result,
        "status": (
            "comparison_limited" if result["unverified"] or baseline["limited"] or current["limited"]
            else "compared"
        ),
    }
