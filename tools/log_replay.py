"""Cross-reference runtime Home Assistant deprecation logs with static findings.

Implements Issue #25: parses ``home-assistant.log`` for ``report_usage`` and
deprecation warnings, scans a local integration checkout via
:func:`tools.rules_engine.scan_sources`, and produces a 3-way diff:

1. Confirmed in both (runtime log matches a static finding)
2. Log-only (observed at runtime, missed by static rules)
3. Static-only (flagged statically, unexercised at runtime or false positive)

Usage::

    python tools/log_replay.py home-assistant.log /path/to/repo --rules data/rules.json
    python tools/log_replay.py home-assistant.log . --format json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover - direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.check_local import (  # noqa: E402
    INDEX_URL,
    collect_checkout_sources,
    load_and_filter_rules,
)
from tools.common import LOGGER, setup_logging  # noqa: E402
from tools.rules_engine import (  # noqa: E402
    Finding,
    Rule,
    ScanStats,
    normalise_version,
    parse_version,
    scan_sources,
    search_term,
)

_LOG_LINE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+)?"
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+"
    r"(?:\([^)]+\)\s+)?"
    r"(?:\[(?P<logger>[^\]]+)\]\s+)?"
    r"(?P<body>.+)$"
)
_CUSTOM_INTEGRATION_RE = re.compile(
    r"custom integration ['\"]([a-zA-Z0-9_.-]+)['\"]"
)
_COMPONENT_PATH_RE = re.compile(
    r"(custom_components/([a-zA-Z0-9_.-]+)/[^\s,:;)'\"]+)"
)
_LOGGER_COMPONENT_RE = re.compile(r"^custom_components\.([a-zA-Z0-9_.-]+)(?:\.|$)")
_SOURCE_LINE_RE = re.compile(
    r"(?:custom_components/[^\s,:;)'\"]+(?:,\s*line\s+|:)(\d+))"
)
_BREAKS_IN_RE = re.compile(
    r"(?:Home Assistant(?:\s+Core)?)\s+(\d{4}\.\d+(?:\.\d+)?)"
)
_DEPRECATION_SIGNAL_RE = re.compile(
    r"\b(?:deprecated|will stop working|will be removed|stops working|"
    r"breaks in Home Assistant|report_usage)\b"
    r"|Detected (?:that custom integration|code that)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LogWarning:
    """One deduplicated deprecation / ``report_usage`` entry from a log."""

    log_line: int
    logger: str
    domain: str | None
    file: str | None
    source_line: int | None
    breaks_in: str | None
    message: str
    matched_rule_ids: tuple[str, ...] = ()
    occurrences: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "log_line": self.log_line,
            "logger": self.logger,
            "domain": self.domain,
            "file": self.file,
            "source_line": self.source_line,
            "breaks_in": self.breaks_in,
            "message": self.message,
            "matched_rule_ids": list(self.matched_rule_ids),
            "occurrences": self.occurrences,
        }


@dataclass(frozen=True)
class ConfirmedMatch:
    """A static finding confirmed by one or more runtime log warnings."""

    finding: Finding
    warnings: tuple[LogWarning, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding": self.finding.to_dict(),
            "warnings": [w.to_dict() for w in self.warnings],
        }


@dataclass(frozen=True)
class ReplayDiff:
    """Three-way comparison between runtime log warnings and static findings."""

    confirmed: tuple[ConfirmedMatch, ...]
    log_only: tuple[LogWarning, ...]
    static_only: tuple[Finding, ...]


def _rule_keywords(rule: Rule) -> set[str]:
    candidates: set[str] = set()
    for raw in (rule.symbol, search_term(rule.symbol)):
        cleaned = raw.strip()
        if len(cleaned) >= 4:
            candidates.add(cleaned)
    matcher = rule.match or {}
    for key in ("names", "kwargs"):
        for item in matcher.get(key, ()):
            if isinstance(item, str) and len(item) >= 4:
                candidates.add(item)
    for key in ("kwarg", "token"):
        val = matcher.get(key)
        if isinstance(val, str) and len(val) >= 4:
            candidates.add(val)
    return candidates


def _match_rules_for_warning(
    body: str, breaks_in: str | None, rules: Iterable[Rule]
) -> tuple[str, ...]:
    exact_matches: list[str] = []
    version_agnostic_matches: list[str] = []
    for rule in rules:
        if rule.id in body:
            matched = True
        else:
            matched = any(
                re.search(rf"(?<![A-Za-z0-9_]){re.escape(kw)}(?![A-Za-z0-9_])", body)
                for kw in _rule_keywords(rule)
            )
        if not matched:
            continue
        version_agnostic_matches.append(rule.id)
        if breaks_in and normalise_version(rule.breaks_in) == breaks_in:
            exact_matches.append(rule.id)
    chosen = exact_matches or version_agnostic_matches
    return tuple(dict.fromkeys(chosen))


def parse_log_warnings(
    log_text: str, rules: Iterable[Rule] = ()
) -> list[LogWarning]:
    """Extract and deduplicate ``report_usage`` / deprecation warnings."""
    rule_list = list(rules)
    grouped: dict[tuple[str | None, str | None, int | None, str | None, str], LogWarning] = {}

    for line_no, raw_line in enumerate(log_text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        match = _LOG_LINE_RE.match(line)
        if match:
            level = match.group("level")
            logger = (match.group("logger") or "").strip()
            body = match.group("body").strip()
            is_frame = logger == "homeassistant.helpers.frame" or logger.endswith(".frame")
            if level not in ("WARNING", "ERROR") and not is_frame:
                continue
            if not is_frame and not _DEPRECATION_SIGNAL_RE.search(body):
                continue
        else:
            logger = ""
            body = line
            if not _DEPRECATION_SIGNAL_RE.search(body):
                continue

        path_match = _COMPONENT_PATH_RE.search(body)
        file_path = path_match.group(1) if path_match else None

        domain: str | None = None
        if dom_match := _CUSTOM_INTEGRATION_RE.search(body):
            domain = dom_match.group(1)
        elif path_match:
            domain = path_match.group(2)
        elif logger_dom := _LOGGER_COMPONENT_RE.match(logger):
            domain = logger_dom.group(1)

        source_line: int | None = None
        if src_line_match := _SOURCE_LINE_RE.search(body):
            source_line = int(src_line_match.group(1))

        breaks_in: str | None = None
        if ver_match := _BREAKS_IN_RE.search(body):
            breaks_in = normalise_version(ver_match.group(1))

        dedupe_key = (domain, file_path, source_line, breaks_in, body)
        if dedupe_key in grouped:
            prev = grouped[dedupe_key]
            grouped[dedupe_key] = LogWarning(
                log_line=prev.log_line,
                logger=prev.logger,
                domain=prev.domain,
                file=prev.file,
                source_line=prev.source_line,
                breaks_in=prev.breaks_in,
                message=prev.message,
                matched_rule_ids=prev.matched_rule_ids,
                occurrences=prev.occurrences + 1,
            )
            continue

        matched_ids = _match_rules_for_warning(body, breaks_in, rule_list)
        grouped[dedupe_key] = LogWarning(
            log_line=line_no,
            logger=logger,
            domain=domain,
            file=file_path,
            source_line=source_line,
            breaks_in=breaks_in,
            message=body,
            matched_rule_ids=matched_ids,
            occurrences=1,
        )

    return list(grouped.values())


def _warnings_match_finding(
    warn: LogWarning, finding: Finding, *, same_location_count: int
) -> bool:
    if warn.domain and "/" in finding.file:
        parts = finding.file.split("/")
        if len(parts) >= 3 and parts[0] == "custom_components" and parts[1] != warn.domain:
            return False

    if warn.file is not None and warn.source_line is not None:
        if (warn.file, warn.source_line) == (finding.file, finding.line):
            if not warn.matched_rule_ids or finding.rule_id in warn.matched_rule_ids:
                return True
            if same_location_count == 1:
                return True

    if finding.rule_id in warn.matched_rule_ids:
        if warn.file is None or warn.file == finding.file:
            return True
    return False


def diff_findings(
    log_warnings: Iterable[LogWarning],
    findings: Iterable[Finding],
    *,
    domain: str | None = None,
) -> ReplayDiff:
    """Compute the 3-way diff between runtime warnings and static findings."""
    warn_list = [
        w for w in log_warnings if domain is None or w.domain in (None, domain)
    ]
    finding_list = [
        f
        for f in findings
        if domain is None
        or not f.file.startswith("custom_components/")
        or f.file.startswith(f"custom_components/{domain}/")
    ]
    finding_list.sort(key=lambda f: (parse_version(f.breaks_in), f.file, f.line))

    location_counts: dict[tuple[str, int], int] = {}
    for finding in finding_list:
        loc = (finding.file, finding.line)
        location_counts[loc] = location_counts.get(loc, 0) + 1

    matched_warn_indices: set[int] = set()
    confirmed: list[ConfirmedMatch] = []
    static_only: list[Finding] = []

    for finding in finding_list:
        loc_count = location_counts[(finding.file, finding.line)]
        matched: list[LogWarning] = []
        for idx, warn in enumerate(warn_list):
            if _warnings_match_finding(warn, finding, same_location_count=loc_count):
                matched.append(warn)
                matched_warn_indices.add(idx)
        if matched:
            confirmed.append(ConfirmedMatch(finding=finding, warnings=tuple(matched)))
        else:
            static_only.append(finding)

    log_only = tuple(
        warn for idx, warn in enumerate(warn_list) if idx not in matched_warn_indices
    )
    return ReplayDiff(
        confirmed=tuple(confirmed),
        log_only=log_only,
        static_only=tuple(static_only),
    )


def build_json_report(
    log_file: Path,
    target: Path,
    stats: ScanStats,
    warnings: list[LogWarning],
    findings: list[Finding],
    diff: ReplayDiff,
) -> dict[str, Any]:
    return {
        "schema": 1,
        "log_file": str(log_file),
        "target": str(target),
        "files_scanned": stats.files_scanned,
        "log_warnings_total": len(warnings),
        "static_findings_total": len(findings),
        "confirmed": [item.to_dict() for item in diff.confirmed],
        "log_only": [item.to_dict() for item in diff.log_only],
        "static_only": [item.to_dict() for item in diff.static_only],
    }


def render_text_report(diff: ReplayDiff) -> None:
    print()
    print(f"Confirmed in both ({len(diff.confirmed)}):")
    for item in diff.confirmed:
        f = item.finding
        hits = sum(w.occurrences for w in item.warnings)
        print(f"  [confirmed] {f.file}:{f.line} ({f.rule_id}, breaks in {f.breaks_in}) - {hits} log hit(s)")

    print()
    print(f"Log-only - missed by static ({len(diff.log_only)}):")
    for w in diff.log_only:
        loc = f"{w.file}:{w.source_line}" if w.file and w.source_line else (w.file or w.domain or "unknown")
        deadline = f" [breaks in {w.breaks_in}]" if w.breaks_in else ""
        print(f"  [log-only] {loc}{deadline}: {w.message}")

    print()
    print(f"Static-only - unexercised or FP ({len(diff.static_only)}):")
    for f in diff.static_only:
        print(f"  [static-only] {f.file}:{f.line} ({f.rule_id}, breaks in {f.breaks_in})")
    print()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("log_file", type=Path, help="path to home-assistant.log")
    parser.add_argument(
        "target",
        nargs="?",
        default=".",
        type=Path,
        help="local integration checkout or custom_components directory",
    )
    parser.add_argument("--index", default=INDEX_URL, help="published index URL")
    parser.add_argument(
        "--rules",
        type=Path,
        default=None,
        help="local rules.json instead of fetching the index",
    )
    parser.add_argument(
        "--ha-version",
        default=None,
        help="only load rules still ahead of this Home Assistant release",
    )
    parser.add_argument(
        "--domain",
        default=None,
        help="optional integration domain filter",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (text or json)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    log_path = args.log_file.expanduser().resolve()
    if not log_path.is_file():
        LOGGER.error("%s is not a readable log file", args.log_file)
        return 2

    target = args.target.expanduser().resolve()
    if not target.is_dir():
        LOGGER.error("%s is not a directory", args.target)
        return 2

    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as err:
        LOGGER.error("could not read %s: %s", log_path, err)
        return 2

    try:
        loaded = load_and_filter_rules(
            args.rules, args.index, ha_version=args.ha_version
        )
    except (OSError, ValueError, TypeError, KeyError) as err:
        LOGGER.error("could not load rules: %s", err)
        return 2
    if loaded is None:
        return 2
    rules, _messages, _payload, _label = loaded

    collected = collect_checkout_sources(target, rules)
    if collected is None:
        return 2
    python_sources, js_sources, _skipped, _components = collected

    stats = ScanStats()
    findings = scan_sources(python_sources, js_sources, rules, stats)
    warnings = parse_log_warnings(log_text, rules)
    diff = diff_findings(warnings, findings, domain=args.domain)

    if args.format == "json":
        payload = build_json_report(log_path, target, stats, warnings, findings, diff)
        print(json.dumps(payload, indent=2))
    else:
        render_text_report(diff)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
