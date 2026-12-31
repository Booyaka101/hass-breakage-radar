"""Check a checkout on this machine against the published breakage index.

This is the self-check for integration and card *authors*: the daily crawler
only visits repositories listed in the HACS catalogue, so a fork, a private
integration or an unreleased branch can never be answered by the board. This
runs the exact same matchers over a directory you point it at.

    python tools/check_local.py .
    python tools/check_local.py ~/src/my-integration --ha-version 2027.5
    python tools/check_local.py . --rules data/rules.json    # offline

It accepts a repository checkout, or a ``custom_components`` directory itself.
A checkout with ``custom_components/`` is read as an integration: its Python,
plus any frontend module shipped alongside. A checkout without one is read as
a Lovelace card repository and its JavaScript is scanned wherever it lives.

Exit codes are the contract, because this runs in an author's own CI:

* ``0`` nothing to report
* ``1`` findings, and ``--fail-on`` says they are worth failing over
* ``2`` could not check, which is never the same thing as clean

``--fail-on`` defaults to ``any``, so the default is the release gate it has
always been. ``--format github`` turns the findings into workflow annotations
and a job summary; ``action.yml`` in the repository root is a thin wrapper
around exactly that. ``--require-complete`` additionally exits 2 for a partial
source scan, regardless of the findings policy.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tokenize
import tomllib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover - direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.codemods import (  # noqa: E402
    BACKEND_AUTO,
    BACKEND_LIBCST,
    BACKEND_STDLIB,
    AllowlistError,
    build_allowlisted_pr_draft,
    build_repairs_patch_pack,
    require_allowlisted_repo,
    verify_and_rewrite_source,
    write_repairs_patch_pack,
)
from tools.common import (  # noqa: E402
    LOGGER,
    http_get_json,
    read_json,
    setup_logging,
    write_json,
)
from tools.release_version import release_key  # noqa: E402
from tools.rules_engine import (  # noqa: E402
    JS_SUFFIXES,
    VENDOR_DIRECTORIES,
    Finding,
    Rule,
    ScanStats,
    clip,
    is_future,
    is_test_path,
    load_rules,
    looks_minified_js,
    parse_version,
    reports_before_removal,
    scan_sources,
)
from tools.schedule import days_until, describe_report, describe_when  # noqa: E402

INDEX_URL = "https://booyaka101.github.io/hass-breakage-radar/index.json"
GUIDE_URL = (
    "https://github.com/Booyaka101/hass-breakage-radar/blob/main/"
    "guides/for-integration-authors.md"
)
SARIF_SCHEMA_URL = "https://json.schemastore.org/sarif-2.1.0.json"

#: Mirrors the integration's own caps (scanner.py) so local and HA scans agree.
MAX_FILES = 2000
MAX_BYTES = 5_000_000
CARD_MAX_FILES = 600
CARD_MAX_BYTES = 5_000_000

#: How far ahead ``--fail-on imminent`` still counts as imminent. The board
#: leads with the same 90 days.
WINDOW_DAYS = 90

#: Mirrors scan.py TEST_DIRECTORIES so test/fixture trees are never flagged.
TEST_DIRECTORIES = frozenset(
    {"test", "tests", "testing", "fixtures", "__tests__", "__fixtures__"}
)

_SKIP_DIRECTORIES = (
    frozenset({"__pycache__", ".git", ".github"}) | VENDOR_DIRECTORIES | TEST_DIRECTORIES
)

_INLINE_IGNORE_RE = re.compile(r"\bbreakage-radar\s*:\s*ignore(?:\[([^\]]+)\])?")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def find_components_dir(target: Path) -> Path | None:
    """Accept either a repo checkout or the ``custom_components`` dir itself."""
    if target.name == "custom_components" and target.is_dir():
        return target
    candidate = target / "custom_components"
    if candidate.is_dir():
        return candidate
    return None


def _source_files(
    root: Path, suffixes: tuple[str, ...], skipped: dict[str, int] | None = None
) -> list[tuple[Path, str]]:
    """Prune excluded directories and surface walk errors, unlike Path.rglob.

    Dotted files remain source. Symlinked subdirectories are not followed, but
    a symlinked root still works for development checkouts.
    """
    def on_error(err: OSError) -> None:
        LOGGER.warning("could not walk %s: %s", root, err)
        if skipped is not None:
            skipped["unreadable_directories"] += 1

    files = []
    for directory, dirnames, filenames in os.walk(root, onerror=on_error, followlinks=False):
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in _SKIP_DIRECTORIES and not name.startswith(".")
        )
        for name in filenames:
            if name.endswith(suffixes):
                path = Path(directory) / name
                files.append((path, path.relative_to(root).as_posix()))
    return sorted(files)


def iter_python_files(
    domain_dir: Path, skipped: dict[str, int] | None = None
) -> list[tuple[Path, str]]:
    """``[(path, posix path relative to the component directory)]``."""
    return _source_files(domain_dir, (".py",), skipped)


def read_python(
    components: Path, skipped: dict[str, int], *, has_matchers: bool
) -> list[tuple[str, bytes]]:
    """``(custom_components/... path, source)`` for every component on disk."""
    collected: list[tuple[str, bytes]] = []
    for domain_dir in _component_dirs(components):
        files = iter_python_files(domain_dir, skipped)
        if not has_matchers:
            skipped["no_matchers"] += len(files)
            continue
        for position, (path, relative) in enumerate(files):
            if position >= MAX_FILES:
                skipped["capped"] += len(files) - position
                break
            source = _read_bytes(path, skipped)
            if source is not None:
                collected.append((f"custom_components/{domain_dir.name}/{relative}", source))
    return collected


def read_manifests(
    components: Path, skipped: dict[str, int] | None = None
) -> list[tuple[str, str]]:
    """``(custom_components/<dir>/manifest.json, text)`` for each component."""
    collected: list[tuple[str, str]] = []
    for domain_dir in _component_dirs(components):
        manifest_path = domain_dir / "manifest.json"
        if not manifest_path.is_file():
            continue
        if skipped is not None:
            raw = _read_bytes(manifest_path, skipped)
            if raw is None:
                continue
        else:
            try:
                raw = manifest_path.read_bytes()
            except OSError:
                continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            if skipped is not None:
                skipped["undecodable"] += 1
            continue
        collected.append((f"custom_components/{domain_dir.name}/manifest.json", text))
    return collected


def _read_text_candidates(
    candidates: list[tuple[Path, str]],
    skipped: dict[str, int],
    *,
    prefix: str = "",
    skip_minified: bool = False,
) -> list[tuple[str, str]]:
    """Read UTF-8 text sources under the card/YAML caps."""
    collected: list[tuple[str, str]] = []
    for position, (path, name) in enumerate(candidates):
        if position >= CARD_MAX_FILES:
            skipped["capped"] += len(candidates) - position
            break
        source = _read_bytes(path, skipped, max_bytes=CARD_MAX_BYTES)
        if source is None:
            continue
        try:
            text = source.decode("utf-8")
        except UnicodeDecodeError:
            LOGGER.warning("could not decode %s as UTF-8", path)
            skipped["undecodable"] += 1
            continue
        if skip_minified and looks_minified_js(name, text):
            skipped["minified"] += 1
            continue
        collected.append((prefix + name, text))
    return collected


def read_javascript(
    root: Path, skipped: dict[str, int], *, has_matchers: bool
) -> list[tuple[str, str]]:
    """``(path, text)`` for every scannable frontend file below ``root``.

    A ``.d.ts`` declares the API rather than calling it, and a bundle is never
    guessed at: it is counted so a card repository whose only file is minified
    reads as *not analysed* instead of clean.
    """
    prefix = "custom_components/" if root.name == "custom_components" else ""
    candidates = [
        (path, name)
        for path, name in _source_files(root, JS_SUFFIXES, skipped)
        if not name.endswith(".d.ts")
    ]
    if not has_matchers:
        skipped["no_matchers"] += len(candidates)
        return []
    return _read_text_candidates(candidates, skipped, prefix=prefix, skip_minified=True)


def _component_dirs(components: Path) -> list[Path]:
    return sorted(
        entry
        for entry in components.iterdir()
        if entry.is_dir()
        and entry.name not in _SKIP_DIRECTORIES
        and not entry.name.startswith(".")
    )


def _read_bytes(
    path: Path, skipped: dict[str, int], *, max_bytes: int | None = None
) -> bytes | None:
    limit = MAX_BYTES if max_bytes is None else max_bytes
    try:
        if path.stat().st_size > limit:
            skipped["too_big"] += 1
            return None
        return path.read_bytes()
    except OSError as err:
        LOGGER.warning("could not read %s: %s", path, err)
        skipped["unreadable"] += 1
        return None


_IGNORED_YAML_NAMES = frozenset({"secrets.yaml", "secrets.yml"})


def read_yaml(
    root: Path, skipped: dict[str, int], *, has_matchers: bool
) -> list[tuple[str, str]]:
    """``(path, text)`` for scannable YAML/Blueprint files below ``root``.

    Skips ``secrets*.yaml`` so credentials are never read into memory.
    """
    if not has_matchers:
        return []
    candidates = [
        (path, name)
        for path, name in _source_files(root, (".yaml", ".yml"), skipped)
        if path.name.lower() not in _IGNORED_YAML_NAMES
        and not path.name.lower().startswith("secrets")
        and not is_test_path(name)
    ]
    return _read_text_candidates(candidates, skipped)


def collect_checkout_sources(
    target: Path, rules: Iterable[Rule]
) -> tuple[list[tuple[str, bytes]], list[tuple[str, str]], dict[str, int], Path | None] | None:
    """Collect Python and JavaScript sources for ``target``.

    Returns ``None`` when ``custom_components/`` exists but holds no component
    directories.
    """
    components = find_components_dir(target)
    skipped = {
        "capped": 0, "too_big": 0, "unreadable": 0, "minified": 0,
        "unreadable_directories": 0, "no_matchers": 0, "undecodable": 0,
    }
    matcher_types = {rule.match["type"] for rule in rules if rule.match}
    if components is None:
        python_sources: list[tuple[str, bytes]] = []
    elif not _component_dirs(components):
        LOGGER.error("%s contains no component directories", components)
        return None
    else:
        python_sources = read_python(
            components, skipped, has_matchers=bool(matcher_types - {"js", "yaml"})
        )
    js_sources = read_javascript(
        components or target, skipped, has_matchers="js" in matcher_types
    )
    return python_sources, js_sources, skipped, components


# --------------------------------------------------------------------------- #
# Inline suppressions, diff-base filtering, and hash-keyed baselines
# --------------------------------------------------------------------------- #


def _record_ignore_match(
    ignores: dict[int, set[str] | None], line: int, raw_rules: str | None
) -> None:
    if raw_rules is None:
        ignores[line] = None
        return
    parsed = {part.strip() for part in raw_rules.split(",") if part.strip()}
    if not parsed:
        ignores[line] = None
        return
    existing = ignores.get(line)
    if existing is None and line in ignores:
        return
    ignores.setdefault(line, set()).update(parsed)  # type: ignore[union-attr]


def _inline_ignores_for_python(text: str) -> dict[int, set[str] | None]:
    """Extract ``# breakage-radar: ignore[rule-id]`` comments via stdlib tokenize."""
    ignores: dict[int, set[str] | None] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                match = _INLINE_IGNORE_RE.search(tok.string)
                if match:
                    _record_ignore_match(ignores, tok.start[0], match.group(1))
    except (tokenize.TokenError, IndentationError):
        pass
    return ignores


def _inline_ignores_for_js(text: str) -> dict[int, set[str] | None]:
    """Extract ``// breakage-radar: ignore`` or ``/* ... */`` comments in JS/TS."""
    ignores: dict[int, set[str] | None] = {}
    i = 0
    line = 1
    n = len(text)
    quote: str | None = None
    in_line_comment = False
    in_block_comment = False
    comment_buf: list[str] = []
    comment_line = 1

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                match = _INLINE_IGNORE_RE.search("".join(comment_buf))
                if match:
                    _record_ignore_match(ignores, comment_line, match.group(1))
                in_line_comment = False
                comment_buf.clear()
                line += 1
            else:
                comment_buf.append(ch)
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                match = _INLINE_IGNORE_RE.search("".join(comment_buf))
                if match:
                    _record_ignore_match(ignores, comment_line, match.group(1))
                in_block_comment = False
                comment_buf.clear()
                i += 2
                continue
            comment_buf.append(ch)
            if ch == "\n":
                line += 1
            i += 1
            continue
        if quote is not None:
            if ch == "\\" and i + 1 < n:
                if nxt == "\n":
                    line += 1
                i += 2
                continue
            if ch == quote:
                quote = None
            elif ch == "\n":
                line += 1
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            comment_line = line
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            comment_line = line
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "\n":
            line += 1
        i += 1

    if in_line_comment and comment_buf:
        match = _INLINE_IGNORE_RE.search("".join(comment_buf))
        if match:
            _record_ignore_match(ignores, comment_line, match.group(1))
    return ignores


def collect_inline_ignores(path: str, text: str) -> dict[int, set[str] | None]:
    if path.endswith(".py"):
        return _inline_ignores_for_python(text)
    if path.endswith(JS_SUFFIXES):
        return _inline_ignores_for_js(text)
    return {}


def filter_inline_ignores(
    findings: list[Finding], sources_text: dict[str, str]
) -> tuple[list[Finding], int]:
    """Drop findings suppressed on their line by ``breakage-radar: ignore``."""
    cache: dict[str, dict[int, set[str] | None]] = {}
    kept: list[Finding] = []
    suppressed = 0
    for finding in findings:
        if finding.file not in cache:
            cache[finding.file] = collect_inline_ignores(
                finding.file, sources_text.get(finding.file, "")
            )
        rules_on_line = cache[finding.file].get(finding.line, False)
        if rules_on_line is False:
            kept.append(finding)
        elif rules_on_line is None or finding.rule_id in rules_on_line:
            suppressed += 1
        else:
            kept.append(finding)
    return kept, suppressed


def _git_changed_lines(target: Path, diff_base: str) -> tuple[Path, dict[str, set[int]]]:
    """Return ``(git_root, {posix_rel_path: set_of_changed_1based_lines})``."""
    top = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if top.returncode != 0:
        detail = (top.stderr or top.stdout).strip() or "not a git repository"
        raise ValueError(f"--diff-base failed: {detail}")
    git_root = Path(top.stdout.strip()).resolve()

    diff = subprocess.run(
        ["git", "-C", str(git_root), "-c", "core.quotepath=false", "diff", "-U0", diff_base],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if diff.returncode != 0:
        detail = (diff.stderr or diff.stdout).strip() or f"invalid git ref {diff_base!r}"
        raise ValueError(f"--diff-base failed: {detail}")

    changed: dict[str, set[int]] = {}
    current_file: str | None = None
    for raw_line in diff.stdout.splitlines():
        if raw_line.startswith("+++ "):
            target_path = raw_line[4:].strip()
            if target_path == "/dev/null":
                current_file = None
            else:
                current_file = target_path[2:] if target_path.startswith("b/") else target_path
                changed.setdefault(current_file, set())
            continue
        if current_file is None:
            continue
        hunk = _HUNK_RE.match(raw_line)
        if hunk:
            start = int(hunk.group(1))
            count = 1 if hunk.group(2) is None else int(hunk.group(2))
            if count > 0:
                changed[current_file].update(range(start, start + count))
    return git_root, changed


def filter_diff_base(
    findings: list[Finding],
    base_dir: Path,
    git_root: Path,
    changed: dict[str, set[int]],
) -> tuple[list[Finding], int]:
    """Keep only findings whose file and line appear in ``changed``."""
    kept: list[Finding] = []
    filtered_out = 0
    for finding in findings:
        try:
            rel_to_git = (base_dir / finding.file).resolve().relative_to(git_root).as_posix()
        except ValueError:
            filtered_out += 1
            continue
        if finding.line in changed.get(rel_to_git, ()):
            kept.append(finding)
        else:
            filtered_out += 1
    return kept, filtered_out


def line_content_hash(source_text: str, line: int) -> str:
    """Stable short hash of the trimmed source line at 1-based ``line``."""
    lines = source_text.splitlines()
    raw = lines[line - 1].strip() if 1 <= line <= len(lines) else ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def baseline_key(finding: Finding, sources_text: dict[str, str]) -> tuple[str, str, str, str]:
    """Key ``(rule_id, file, symbol, line_content_hash)`` for a baseline entry."""
    return (
        finding.rule_id,
        finding.file,
        finding.symbol,
        line_content_hash(sources_text.get(finding.file, ""), finding.line),
    )


def load_baseline(path: Path) -> Counter[tuple[str, str, str, str]]:
    """Load baseline JSON into a multiset counter of keys."""
    if not path.is_file():
        raise ValueError(f"baseline file not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ValueError(f"could not parse baseline {path}: {err}") from err
    if isinstance(payload, dict):
        entries = payload.get("entries")
    elif isinstance(payload, list):
        entries = payload
    else:
        entries = None
    if not isinstance(entries, list):
        raise ValueError(f"invalid baseline format in {path}")
    counts: Counter[tuple[str, str, str, str]] = Counter()
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError(f"invalid baseline entry in {path}")
        try:
            key = (
                str(item["rule_id"]),
                str(item["file"]),
                str(item.get("symbol", "")),
                str(item["line_content_hash"]),
            )
        except KeyError as err:
            raise ValueError(f"baseline entry missing {err} in {path}") from err
        counts[key] += 1
    return counts


def write_baseline(
    path: Path, findings: list[Finding], sources_text: dict[str, str]
) -> None:
    """Write ``findings`` as a deterministic hash-keyed baseline file."""
    entries = [
        {
            "rule_id": key[0],
            "file": key[1],
            "symbol": key[2],
            "line_content_hash": key[3],
        }
        for key in sorted(baseline_key(finding, sources_text) for finding in findings)
    ]
    write_json(path, {"schema": 1, "entries": entries})


def filter_baseline(
    findings: list[Finding],
    baseline_counts: Counter[tuple[str, str, str, str]],
    sources_text: dict[str, str],
) -> tuple[list[Finding], int]:
    """Suppress findings matching ``baseline_counts``."""
    remaining = Counter(baseline_counts)
    kept: list[Finding] = []
    suppressed = 0
    for finding in findings:
        key = baseline_key(finding, sources_text)
        if remaining[key] > 0:
            remaining[key] -= 1
            suppressed += 1
        else:
            kept.append(finding)
    return kept, suppressed


# --------------------------------------------------------------------------- #
# Target gate & reporting
# --------------------------------------------------------------------------- #


def _deadline_month(value: str) -> tuple[int, int] | None:
    try:
        return release_key(value)[:2]
    except ValueError:
        return None


def _target_status(breaks_in: str, target: tuple[int, int]) -> str:
    deadline = _deadline_month(breaks_in)
    if deadline is None:
        # An unknown deadline cannot be shown to fall after the target.
        return "unknown_deadline"
    return "due_by_target" if deadline <= target else "after_target"


@dataclass(frozen=True)
class TargetGateReport:
    target_version: str
    current_version: str | None
    statuses: list[str]

    def label(self, index: int) -> str:
        return {
            "unknown_deadline": "Blocks: unknown deadline",
            "due_by_target": "Blocks: due by target",
            "after_target": "Warning: after target",
        }[self.statuses[index]]

    def summary(self, count: int) -> str:
        summary = f"Target: Home Assistant {self.target_version}. {count} blocking finding(s)."
        if self.current_version:
            summary += f" Deadlines through {self.current_version} are excluded."
        return summary


def is_blocking(breaks_in: str, policy: str, window_days: int, today: date) -> bool:
    """Whether this finding should fail the job under ``policy``.

    ``imminent`` forms no opinion about a release label that does not map to a
    date, the same way the integration refuses to guess one. It is still
    reported, just not fatal.
    """
    if policy == "never":
        return False
    if policy == "any":
        return True
    days = days_until(breaks_in, today)
    return days is not None and days <= window_days


def _escape(value: str, *, property_value: bool = False) -> str:
    """Workflow-command escaping. Property values need the separators too."""
    out = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if property_value:
        out = out.replace(":", "%3A").replace(",", "%2C")
    return out


def _reports_from(rule: Rule | None, today: date) -> str:
    """When the rule warns before it breaks, the sentence saying so."""
    if rule is None or not reports_before_removal(rule.reports_in, rule.breaks_in):
        return ""
    return describe_report(rule.reports_in, days_until(rule.reports_in, today))


def _describe(
    finding: Finding, rule: Rule | None, today: date, *, unknown_deadline: bool = False,
) -> tuple[str, str]:
    """``(title, one-line message)`` for a workflow annotation."""
    if unknown_deadline:
        title = "Unknown Home Assistant removal deadline"
    else:
        when = describe_when(finding.breaks_in, days_until(finding.breaks_in, today))
        title = f"Breaks in Home Assistant {finding.breaks_in} ({when})"
    parts = [clip((rule.message if rule else "").strip(), 400) or finding.symbol]
    if reports := _reports_from(rule, today):
        parts.append(f"{reports}.")
    parts.append(f"[{finding.confidence} confidence, rule {finding.rule_id}]")
    if rule and rule.source:
        parts.append(rule.source)
    return title, " ".join(part for part in parts if part)


def _rule_help_uri(rule: Rule | None) -> str:
    if rule and rule.source:
        src = rule.source.strip()
        if src.startswith(("http://", "https://")):
            return src
        if src.startswith("homeassistant/"):
            path_part, _, line_part = src.partition(":")
            anchor = f"#L{line_part}" if line_part.isdigit() else ""
            return f"https://github.com/home-assistant/core/blob/dev/{path_part}{anchor}"
    return GUIDE_URL


def render_text(
    findings: list[Finding], rules: dict[str, Rule], today: date,
    *, gate: TargetGateReport | None = None,
) -> None:
    print()
    for index, finding in enumerate(findings):
        rule = rules.get(finding.rule_id)
        print(f"{finding.file}:{finding.line}")
        deadline = f"breaks in Home Assistant {finding.breaks_in}"
        if gate and gate.statuses[index] == "unknown_deadline":
            deadline = "unknown Home Assistant removal deadline"
        print(
            f"    {deadline} ({finding.confidence} confidence, rule {finding.rule_id})"
        )
        if gate:
            print(f"    {gate.label(index)}")
        if reports := _reports_from(rule, today):
            print(f"    {reports[0].lower()}{reports[1:]}")
        if rule and rule.message:
            print(f"    {clip(rule.message, 200)}")
        if rule and rule.source:
            print(f"    {rule.source}")
        print()
    print(f"{len(findings)} finding(s).")


def build_json_payload(
    findings: list[Finding],
    rules: dict[str, Rule],
    stats: ScanStats,
    skipped: dict[str, int],
    blocking: set[int],
    exit_code: int,
    *,
    gate: TargetGateReport | None = None,
) -> dict[str, Any]:
    """Construct the schema-1 JSON report dictionary."""
    payload: dict[str, Any] = {
        "schema": 1,
        "exit_code": exit_code,
        "complete": is_complete(stats, skipped),
        "files_scanned": stats.files_scanned,
        "unparsed_files": len(stats.syntax_errors),
        "syntax_errors": stats.syntax_errors,
        "skipped": skipped,
        "blocking_count": len(blocking),
        "findings": [
            {
                **finding.to_dict(),
                "message": rules[finding.rule_id].message,
                "source": rules[finding.rule_id].source,
                "blocking": index in blocking,
            }
            for index, finding in enumerate(findings)
        ],
    }
    if gate:
        payload["target_gate"] = {
            "target_version": gate.target_version,
            "current_version": gate.current_version,
        }
        for row, finding, status in zip(payload["findings"], findings, gate.statuses, strict=True):
            row["deadline_label"] = rules[finding.rule_id].breaks_in
            row["target_status"] = status
    return payload


def render_json(
    findings: list[Finding],
    rules: dict[str, Rule],
    stats: ScanStats,
    skipped: dict[str, int],
    blocking: set[int],
    exit_code: int,
    *,
    gate: TargetGateReport | None = None,
) -> None:
    """One machine-readable result; logs stay on stderr, not in the JSON."""
    payload = build_json_payload(
        findings, rules, stats, skipped, blocking, exit_code, gate=gate
    )
    print(json.dumps(payload, indent=2))


def build_sarif_payload(
    findings: list[Finding],
    rules: dict[str, Rule],
    today: date,
    blocking: set[int],
    *,
    gate: TargetGateReport | None = None,
) -> dict[str, Any]:
    """Construct a SARIF 2.1.0 report dictionary."""
    driver_rules: list[dict[str, Any]] = []
    rule_index_by_id: dict[str, int] = {}
    results: list[dict[str, Any]] = []

    for index, finding in enumerate(findings):
        rule = rules.get(finding.rule_id)
        if finding.rule_id not in rule_index_by_id:
            rule_index_by_id[finding.rule_id] = len(driver_rules)
            short_text = clip(
                (rule.symbol if rule and rule.symbol else finding.rule_id), 200
            )
            full_text = (
                rule.message if rule and rule.message else short_text
            )
            descriptor: dict[str, Any] = {
                "id": finding.rule_id,
                "shortDescription": {"text": short_text},
                "fullDescription": {"text": full_text},
                "helpUri": _rule_help_uri(rule),
                "properties": {
                    "breaks_in": rule.breaks_in if rule else finding.breaks_in,
                    "confidence": finding.confidence,
                },
            }
            driver_rules.append(descriptor)

        unknown = gate is not None and gate.statuses[index] == "unknown_deadline"
        title, message = _describe(finding, rule, today, unknown_deadline=unknown)
        if gate:
            message = f"{gate.label(index)}. {message}"
        result: dict[str, Any] = {
            "ruleId": finding.rule_id,
            "ruleIndex": rule_index_by_id[finding.rule_id],
            "level": "error" if index in blocking else "warning",
            "message": {"text": f"{title}: {message}"},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {
                            "uri": finding.file,
                            "uriBaseId": "%SRCROOT%",
                        },
                        "region": {"startLine": finding.line},
                    }
                }
            ],
        }
        if gate:
            result["properties"] = {"target_status": gate.statuses[index]}
        results.append(result)

    return {
        "$schema": SARIF_SCHEMA_URL,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "Home Assistant Breakage Radar",
                        "informationUri": GUIDE_URL,
                        "rules": driver_rules,
                    }
                },
                "results": results,
            }
        ],
    }


def render_sarif(
    findings: list[Finding],
    rules: dict[str, Rule],
    today: date,
    blocking: set[int],
    *,
    gate: TargetGateReport | None = None,
) -> None:
    payload = build_sarif_payload(findings, rules, today, blocking, gate=gate)
    print(json.dumps(payload, indent=2))


def is_complete(stats: ScanStats, skipped: dict[str, int]) -> bool:
    """Source coverage, not a claim that every announced removal has a rule."""
    return bool(stats.files_scanned) and not stats.syntax_errors and not any(skipped.values())


def render_github(
    findings: list[Finding],
    rules: dict[str, Rule],
    today: date,
    blocking: set[int],
    stats: ScanStats,
    skipped: dict[str, int],
    *,
    gate: TargetGateReport | None = None,
) -> None:
    """Workflow annotations, plus the whole list as a job summary.

    Both, because GitHub only displays 10 annotations per level per step and
    50 per job. A repository with thirty findings would otherwise show ten and
    read as though that was all of them.
    """
    for index, finding in enumerate(findings):
        title, message = _describe(
            finding, rules.get(finding.rule_id), today,
            unknown_deadline=gate is not None and gate.statuses[index] == "unknown_deadline",
        )
        if gate:
            message = f"{gate.label(index)}. {message}"
        level = "error" if index in blocking else "warning"
        print(
            f"::{level} file={_escape(finding.file, property_value=True)},"
            f"line={finding.line},"
            f"title={_escape(title, property_value=True)}::{_escape(message)}"
        )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = [
        "## Home Assistant Breakage Radar",
        "",
    ]
    if gate:
        lines.extend([gate.summary(len(blocking)), ""])
    if is_complete(stats, skipped):
        lines.append(f"{len(findings)} finding(s) in this checkout.")
    else:
        lines.append(
            f"**Scan incomplete:** {stats.files_scanned} file(s) scanned, "
            f"{len(findings)} finding(s) in the scanned source."
        )
        labels = {
            "capped": "over file limit",
            "too_big": "over size limit",
            "unreadable": "unreadable files",
            "undecodable": "invalid UTF-8",
            "minified": "minified files",
            "unreadable_directories": "unreadable directories",
            "no_matchers": "no applicable matchers",
        }
        reasons = [
            f"{labels[key]}: {count}" for key, count in skipped.items() if count
        ]
        if stats.syntax_errors:
            reasons.append(f"unparseable files: {len(stats.syntax_errors)}")
        if reasons:
            lines.extend(["", "Coverage gaps: " + "; ".join(reasons) + "."])
    if findings:
        heading = "| Breaks in | When | File | Rule | Confidence |"
        divider = "| --- | --- | --- | --- | --- |"
        if gate:
            heading += " Target gate |"
            divider += " --- |"
        lines.extend([
            "",
            heading,
            divider,
        ])
    for index, finding in enumerate(findings):
        rule = rules.get(finding.rule_id)
        # An earlier report release goes in the same cell rather than a column
        # of its own, which most rows would leave empty.
        breaks = finding.breaks_in
        when = describe_when(breaks, days_until(breaks, today))
        if gate and gate.statuses[index] == "unknown_deadline":
            breaks, when = "Unknown", "No stable date"
        elif rule and reports_before_removal(rule.reports_in, rule.breaks_in):
            breaks += f" (warns from {rule.reports_in})"
        status = f" {gate.label(index)} |" if gate else ""
        lines.append(
            f"| {breaks} | {when} | `{finding.file}:{finding.line}` "
            f"| {finding.rule_id} | {finding.confidence} |{status}"
        )
    lines.extend(
        [
            "",
            "A finding is a static-analysis result, not a guarantee of breakage. "
            f"Full detail, and how to report one you think is wrong: <{GUIDE_URL}>",
            "",
        ]
    )
    try:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
    except OSError as err:  # pragma: no cover - the runner always provides it
        LOGGER.warning("could not write the job summary: %s", err)


def _load_rules_payload(rules_path: Path | None, index_url: str) -> tuple[dict, str] | None:
    if rules_path:
        payload = read_json(rules_path, default=None)
        if payload is None:
            LOGGER.error("could not load valid JSON from %s", rules_path)
            return None
        return (payload if isinstance(payload, dict) else {"rules": payload}), str(rules_path)
    try:
        index = http_get_json(index_url)
    except Exception as err:  # noqa: BLE001 - any transport problem is fatal here
        LOGGER.error(
            "could not fetch %s (%s). Use --rules data/rules.json to run offline.",
            index_url,
            err,
        )
        return None
    return index, index_url


def coverage_note(payload: dict, rules: list[Rule]) -> str:
    """What this check could not look for, so "clean" is read at its true size.

    ``index.json`` counts the gate's discards in ``coverage`` and ``rules.json``
    in ``counts``, pending ones only; an older file of either kind carries
    neither and gets no number.
    """
    listed = payload.get("rules", [])
    matchable = sum(1 for rule in rules if rule.matchable)
    note = f"{matchable} of {len(listed)} announced removals have a matcher"
    counts = payload.get("counts", {})
    discarded = payload.get("coverage", {}).get(
        "markers_discarded", counts.get("markers_discarded_pending")
    )
    if discarded:
        note += f"; {discarded} marker(s) too vague to match"
    return note


def _validate_rules_payload(payload: dict) -> None:
    """Reject malformed rule records before a partial set can look clean."""
    if not isinstance(payload, dict) or not isinstance(payload.get("rules"), list):
        raise ValueError("rules payload must contain a rules array")
    seen = set()
    for item in payload["rules"]:
        if not isinstance(item, dict):
            raise ValueError("each rule must be an object")
        for key in ("id", "breaks_in"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise ValueError(f"rule {key} must be a nonempty string")
        if item["id"] in seen:
            raise ValueError(f"duplicate rule id: {item['id']}")
        seen.add(item["id"])
        for key in ("kind", "symbol", "message", "source", "origin", "confidence"):
            if key in item and not isinstance(item[key], str):
                raise ValueError(f"rule {item['id']}: {key} must be a string")
        matcher = item.get("match")
        if matcher is not None and (
            not isinstance(matcher, dict)
            or (bool(matcher) and not isinstance(matcher.get("type"), str))
        ):
            raise ValueError(f"rule {item['id']}: match must be an object with a type")


def load_and_filter_rules(
    rules_path: Path | None,
    index_url: str,
    *,
    ha_version: str | None = None,
    current_release: tuple[int, int] | None = None,
) -> tuple[list[Rule], dict[str, Rule], dict, str] | None:
    """Load, validate, and filter matchable rules by version."""
    rules_source = _load_rules_payload(rules_path, index_url)
    if rules_source is None:
        return None
    payload, source_label = rules_source
    _validate_rules_payload(payload)
    rules_payload = payload.get("rules", [])

    all_rules = load_rules(rules_payload)
    rules = [rule for rule in all_rules if rule.matchable]
    if current_release is not None:
        # Keep unknown deadlines visible rather than guessing that they passed.
        rules = [
            r for r in rules
            if (deadline := _deadline_month(r.breaks_in)) is None or deadline > current_release
        ]
    elif ha_version:
        rules = [r for r in rules if is_future(r.breaks_in, ha_version)]
    if not rules:
        LOGGER.error("no matchable rules in %s -- nothing could be checked", source_label)
        return None
    LOGGER.info("%d matchable rule(s) from %s", len(rules), source_label)
    LOGGER.info("%s", coverage_note(payload, all_rules))
    return rules, {rule.id: rule for rule in all_rules}, payload, source_label


# --------------------------------------------------------------------------- #
# pyproject.toml configuration
# --------------------------------------------------------------------------- #


def _find_pyproject(target: Path) -> Path | None:
    resolved = target.expanduser().resolve()
    candidates = [resolved / "pyproject.toml"]
    if resolved.name == "custom_components":
        candidates.append(resolved.parent / "pyproject.toml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _load_pyproject_defaults(
    target: Path, parser: argparse.ArgumentParser
) -> dict[str, Any]:
    """Read ``[tool.breakage-radar]`` from ``pyproject.toml`` if present."""
    pyproject_path = _find_pyproject(target)
    if pyproject_path is None:
        return {}
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ValueError(f"could not read {pyproject_path}: {err}") from err
    tool_cfg = data.get("tool")
    if not isinstance(tool_cfg, dict) or "breakage-radar" not in tool_cfg:
        return {}
    cfg = tool_cfg["breakage-radar"]
    if not isinstance(cfg, dict):
        raise ValueError(f"[tool.breakage-radar] in {pyproject_path} must be a table")

    normalized: dict[str, Any] = {}
    for raw_key, value in cfg.items():
        key = raw_key.replace("-", "_")
        if key in ("index", "ha_version", "target_version", "diff_base"):
            if not isinstance(value, str):
                raise ValueError(f"[tool.breakage-radar].{raw_key} must be a string")
            normalized[key] = value
        elif key in ("format", "fail_on"):
            if not isinstance(value, str):
                raise ValueError(f"[tool.breakage-radar].{raw_key} must be a string")
            flag = f"--{key.replace('_', '-')}"
            choices = next(
                act.choices for act in parser._actions if flag in act.option_strings
            )
            if choices is not None and value not in choices:
                raise ValueError(
                    f"[tool.breakage-radar].{raw_key} must be one of {sorted(choices)}"
                )
            normalized[key] = value
        elif key in ("rules", "baseline"):
            if not isinstance(value, str):
                raise ValueError(f"[tool.breakage-radar].{raw_key} must be a path string")
            path = Path(value)
            if not path.is_absolute():
                path = pyproject_path.parent / path
            normalized[key] = path
        elif key == "window_days":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"[tool.breakage-radar].{raw_key} must be an integer")
            normalized[key] = value
        elif key == "require_complete":
            if not isinstance(value, bool):
                raise ValueError(f"[tool.breakage-radar].{raw_key} must be a boolean")
            normalized[key] = value
    return normalized


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "target",
        nargs="?",
        default=".",
        type=Path,
        help="repository checkout, or a custom_components directory",
    )
    parser.add_argument(
        "--index", default=INDEX_URL, help="published index URL to take rules from"
    )
    parser.add_argument(
        "--rules",
        type=Path,
        default=None,
        help="use a local rules.json instead of fetching the index (offline)",
    )
    parser.add_argument(
        "--ha-version",
        default=None,
        help="only report removals still ahead of this Home Assistant release",
    )
    parser.add_argument(
        "--format",
        choices=("text", "github", "json", "sarif"),
        default="text",
        help="github emits workflow annotations; json or sarif emit machine-readable reports",
    )
    parser.add_argument(
        "--fail-on",
        choices=("never", "imminent", "any", "target"),
        default="any",
        help="which findings exit 1; target gates on --target-version",
    )
    parser.add_argument(
        "--target-version",
        help="stable Home Assistant release to gate on with --fail-on target, e.g. 2027.5",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=WINDOW_DAYS,
        help=f"how far ahead --fail-on imminent reaches (default {WINDOW_DAYS})",
    )
    parser.add_argument(
        "--require-complete",
        action="store_true",
        help="exit 2 if any source could not be scanned, regardless of --fail-on",
    )
    parser.add_argument(
        "--diff-base",
        default=None,
        help="git ref to filter findings to changed files and lines via git diff -U0",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="baseline JSON file of previously accepted findings to suppress",
    )
    parser.add_argument(
        "--write-baseline",
        type=Path,
        default=None,
        help="write active findings to a hash-keyed baseline JSON file",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="optional path to also write the schema-1 JSON report",
    )
    parser.add_argument(
        "--sarif-out",
        type=Path,
        default=None,
        help="optional path to also write the SARIF 2.1.0 report",
    )
    codemod_group = parser.add_mutually_exclusive_group()
    codemod_group.add_argument(
        "--diff",
        action="store_true",
        help="show unified diff for verified codemods without modifying files",
    )
    codemod_group.add_argument(
        "--fix",
        action="store_true",
        help="apply verified deterministic codemods and re-scan to verify",
    )
    parser.add_argument(
        "--codemod-backend",
        choices=(BACKEND_AUTO, BACKEND_LIBCST, BACKEND_STDLIB),
        default=BACKEND_AUTO,
        help="codemod rewriting backend (default auto: prefers LibCST with stdlib fallback)",
    )
    parser.add_argument(
        "--patch-pack-out",
        type=Path,
        default=None,
        help="write verified patches to a local Home Assistant Repairs patch pack JSON file",
    )
    parser.add_argument(
        "--container-image",
        default=None,
        help="optional Docker image for ephemeral read-only container verification of codemod patches",
    )
    parser.add_argument(
        "--pr-repo",
        default=None,
        help="optional owner/repo target for a dry-run PR draft (requires explicit --allowlist)",
    )
    parser.add_argument(
        "--allowlist",
        action="append",
        default=None,
        help="explicit owner/repo allowlist entry or file path required before preparing any PR draft",
    )
    parser.add_argument(
        "--pr-draft-out",
        type=Path,
        default=None,
        help="optional path to write the allowlisted dry-run PR draft JSON",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    # Pre-parse target so [tool.breakage-radar] in target's pyproject.toml can
    # supply defaults before CLI overrides are parsed.
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    pre_args, _ = parser.parse_known_args(raw_argv)
    try:
        toml_defaults = _load_pyproject_defaults(pre_args.target, parser)
    except ValueError as err:
        setup_logging(False)
        LOGGER.error("could not check: %s", err)
        return 2

    if toml_defaults:
        parser.set_defaults(**toml_defaults)
    args = parser.parse_args(raw_argv)

    if (
        "target_version" in toml_defaults
        and args.fail_on != "target"
        and "--target-version" not in raw_argv
        and not any(item.startswith("--target-version=") for item in raw_argv)
    ):
        # A CLI --fail-on override should not trip over a target_version from pyproject.toml.
        args.target_version = None

    if args.window_days < 0:
        parser.error("--window-days must be zero or greater")
    if args.fail_on == "target" and args.target_version is None:
        parser.error("--fail-on target requires --target-version")
    if args.target_version is not None and args.fail_on != "target":
        parser.error("--target-version requires --fail-on target")
    args.target_release = args.current_release = None
    if args.target_version is not None:
        try:
            args.target_release = release_key(args.target_version)[:2]
            if args.ha_version:
                args.current_release = release_key(args.ha_version)[:2]
        except ValueError as err:
            parser.error(str(err))
        if args.current_release is not None and args.target_release <= args.current_release:
            parser.error("--target-version must be a later release month than --ha-version")
    setup_logging(args.verbose)
    try:
        return _check(args)
    except (AllowlistError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as err:
        LOGGER.error("could not check: %s", err)
        return 2


def _decode_python_texts(python_sources: list[tuple[str, bytes]]) -> dict[str, str]:
    texts: dict[str, str] = {}
    for rel_path, raw in python_sources:
        try:
            texts[rel_path] = raw.decode("utf-8")
        except UnicodeDecodeError:
            texts[rel_path] = raw.decode("latin-1", "replace")
    return texts


def _run_scan_and_filter(
    python_sources: list[tuple[str, bytes]],
    js_sources: list[tuple[str, str]],
    rules: list[Rule],
    *,
    sources_text: dict[str, str],
    base_dir: Path,
    diff_info: tuple[Path, dict[str, set[int]]] | None,
    baseline_counts: Counter[tuple[str, str, str, str]] | None,
    write_baseline_path: Path | None,
    manifest_sources: Iterable[tuple[str, str]] = (),
    yaml_sources: Iterable[tuple[str, str]] = (),
) -> tuple[list[Finding], ScanStats]:
    stats = ScanStats()
    findings = scan_sources(
        python_sources,
        js_sources,
        rules,
        stats,
        manifest_sources=manifest_sources,
        yaml_sources=yaml_sources,
    )
    findings, inline_suppressed = filter_inline_ignores(findings, sources_text)
    if inline_suppressed:
        LOGGER.info("suppressed %d finding(s) via inline ignore comment", inline_suppressed)

    if diff_info is not None:
        git_root, changed = diff_info
        findings, diff_filtered = filter_diff_base(findings, base_dir, git_root, changed)
        if diff_filtered:
            LOGGER.info("filtered %d finding(s) outside --diff-base", diff_filtered)

    if write_baseline_path is not None:
        write_baseline(write_baseline_path, findings, sources_text)
        LOGGER.info("wrote %d finding(s) to baseline %s", len(findings), write_baseline_path)

    if baseline_counts is not None:
        findings, baseline_suppressed = filter_baseline(findings, baseline_counts, sources_text)
        if baseline_suppressed:
            LOGGER.info("suppressed %d finding(s) matched by baseline", baseline_suppressed)

    findings.sort(key=lambda f: (parse_version(f.breaks_in), f.file, f.line))
    return findings, stats


def _evaluate_findings(
    findings: list[Finding],
    messages: dict[str, Rule],
    args: argparse.Namespace,
    stats: ScanStats,
    skipped: dict[str, int],
    today: date,
) -> tuple[TargetGateReport | None, set[int], int]:
    gate = None
    if args.target_release is not None:
        statuses = [
            _target_status(messages[finding.rule_id].breaks_in, args.target_release)
            for finding in findings
        ]
        gate = TargetGateReport(args.target_version, args.ha_version or None, statuses)
        blocking = {index for index, status in enumerate(statuses) if status != "after_target"}
    else:
        blocking = {
            index for index, finding in enumerate(findings)
            if is_blocking(finding.breaks_in, args.fail_on, args.window_days, today)
        }
    incomplete = stats.files_scanned == 0 or (
        args.require_complete and not is_complete(stats, skipped)
    )
    exit_code = 2 if incomplete else (1 if blocking else 0)
    return gate, blocking, exit_code


def _check(args: argparse.Namespace) -> int:
    target = args.target.expanduser().resolve()
    if not target.is_dir():
        LOGGER.error("%s is not a directory", args.target)
        return 2

    loaded = load_and_filter_rules(
        args.rules,
        args.index,
        ha_version=args.ha_version,
        current_release=args.current_release,
    )
    if loaded is None:
        return 2
    rules, messages, _payload, _source_label = loaded

    baseline_counts = load_baseline(args.baseline) if args.baseline is not None else None
    diff_info = _git_changed_lines(target, args.diff_base) if args.diff_base else None

    collected = collect_checkout_sources(target, rules)
    if collected is None:
        return 2
    python_sources, js_sources, skipped, components = collected
    base_dir = components.parent if components is not None else target

    if components is None:
        # No custom_components: read it as a Lovelace card repository, whose
        # card can live anywhere in the tree.
        LOGGER.info("no custom_components/ in %s; scanning as a card repository", target)

    sources_text = _decode_python_texts(python_sources)
    sources_text.update(js_sources)
    has_manifest_matchers = any(
        rule.match and rule.match.get("type") == "manifest_requirement"
        for rule in rules
    )
    manifest_sources = (
        read_manifests(components, skipped)
        if components is not None and has_manifest_matchers
        else []
    )
    sources_text.update(manifest_sources)
    has_yaml_matchers = any(
        rule.match and rule.match.get("type") == "yaml"
        for rule in rules
    )
    yaml_sources = read_yaml(base_dir, skipped, has_matchers=has_yaml_matchers)
    sources_text.update(yaml_sources)

    findings, stats = _run_scan_and_filter(
        python_sources,
        js_sources,
        rules,
        sources_text=sources_text,
        base_dir=base_dir,
        diff_info=diff_info,
        baseline_counts=baseline_counts,
        write_baseline_path=args.write_baseline if not args.fix else None,
        manifest_sources=manifest_sources,
        yaml_sources=yaml_sources,
    )

    if args.pr_repo:
        # Fail closed before running codemods if outbound PR target is not allowlisted.
        require_allowlisted_repo(args.pr_repo, args.allowlist)

    need_codemods = bool(args.diff or args.fix or args.patch_pack_out or args.pr_repo)
    verified_results = []
    if need_codemods:
        for rel_path, _raw in python_sources:
            verified_results.append(
                verify_and_rewrite_source(
                    rel_path,
                    sources_text[rel_path],
                    rules,
                    findings=findings,
                    backend=args.codemod_backend,
                    container_image=args.container_image,
                )
            )

    if args.patch_pack_out is not None or args.pr_repo:
        domain_name = (
            _component_dirs(components)[0].name
            if components is not None and _component_dirs(components)
            else target.name
        )
        patch_pack = build_repairs_patch_pack(
            domain_name,
            verified_results,
            target_release=args.target_version or "",
            ha_version=args.ha_version or "",
            repository=args.pr_repo or "",
        )
        if args.patch_pack_out is not None:
            write_repairs_patch_pack(patch_pack, args.patch_pack_out)
            LOGGER.info(
                "wrote local Repairs patch pack (%d verified file(s)) to %s",
                patch_pack["verified_files"],
                args.patch_pack_out,
            )
        if args.pr_repo:
            pr_draft = build_allowlisted_pr_draft(
                args.pr_repo, patch_pack, allowlist=args.allowlist
            )
            if args.pr_draft_out is not None:
                write_json(args.pr_draft_out, pr_draft)
            else:
                print(json.dumps(pr_draft, indent=2))

    if args.diff:
        diffs = [
            item.result.unified_diff()
            for item in verified_results
            if item.verified
        ]
        if diffs:
            print("".join(diffs), end="")
        today = date.today()
        _gate, _blocking, exit_code = _evaluate_findings(
            findings, messages, args, stats, skipped, today
        )
        return exit_code

    if args.fix:
        by_path = {item.result.path: item for item in verified_results}
        updated_python: list[tuple[str, bytes]] = []
        fixed_files = 0
        for rel_path, raw in python_sources:
            item = by_path.get(rel_path)
            if item is not None and item.verified:
                (base_dir / rel_path).write_text(item.result.rewritten, encoding="utf-8")
                sources_text[rel_path] = item.result.rewritten
                updated_python.append((rel_path, item.result.rewritten.encode("utf-8")))
                fixed_files += 1
            else:
                if item is not None and item.result.changed:
                    LOGGER.warning(
                        "skipped unverified codemod for %s: %s",
                        rel_path,
                        item.verification.failure_reason,
                    )
                updated_python.append((rel_path, raw))
        python_sources = updated_python
        if fixed_files:
            LOGGER.info("applied verified codemods to %d file(s); re-scanning to verify", fixed_files)
        findings, stats = _run_scan_and_filter(
            python_sources,
            js_sources,
            rules,
            sources_text=sources_text,
            base_dir=base_dir,
            diff_info=diff_info,
            baseline_counts=baseline_counts,
            write_baseline_path=args.write_baseline,
            manifest_sources=manifest_sources,
            yaml_sources=yaml_sources,
        )

    LOGGER.info(
        "scanned %d file(s); %d unparseable, %d source item(s) skipped",
        stats.files_scanned,
        len(stats.syntax_errors),
        sum(skipped.values()),
    )
    for problem in stats.syntax_errors:
        LOGGER.warning("could not parse %s", problem)
    if skipped["no_matchers"]:
        matcher_types = {rule.match["type"] for rule in rules if rule.match}
        LOGGER.warning(
            "skipped %d source file(s): no applicable %s matchers in the selected rules",
            skipped["no_matchers"],
            "Python" if not (matcher_types - {"js", "yaml"}) else "JavaScript/TypeScript",
        )

    today = date.today()
    gate, blocking, exit_code = _evaluate_findings(
        findings, messages, args, stats, skipped, today
    )

    if args.json_out is not None:
        write_json(
            args.json_out,
            build_json_payload(
                findings, messages, stats, skipped, blocking, exit_code, gate=gate
            ),
        )
    if args.sarif_out is not None:
        write_json(
            args.sarif_out,
            build_sarif_payload(findings, messages, today, blocking, gate=gate),
        )

    if args.format == "json":
        render_json(findings, messages, stats, skipped, blocking, exit_code, gate=gate)
        return exit_code
    if args.format == "sarif":
        render_sarif(findings, messages, today, blocking, gate=gate)
        return exit_code

    if stats.files_scanned == 0:
        # Nothing was read, so nothing was proved. Reporting this as clean is
        # the one failure mode this tool exists to avoid.
        LOGGER.error(
            "no scannable source in %s (%d source item(s) skipped) -- nothing was checked",
            target,
            sum(skipped.values()),
        )
    elif args.require_complete and exit_code == 2:
        LOGGER.error("source scan is incomplete; --require-complete requires exit 2")
        if args.format == "github":
            print("::error::Source scan is incomplete (--require-complete). See the scan logs.")

    if args.format == "text" and gate:
        print(gate.summary(len(blocking)))
    if args.format == "github":
        render_github(findings, messages, today, blocking, stats, skipped, gate=gate)
    elif not stats.files_scanned:
        return exit_code
    elif not findings:
        # Plain ASCII: a Windows console defaults to cp1252 and raises on
        # anything fancier.
        if is_complete(stats, skipped):
            print("OK - no scheduled removals found in this checkout.")
        else:
            print("No scheduled removals found in the scanned source; scan incomplete.")
    else:
        render_text(findings, messages, today, gate=gate)

    if not blocking and findings:
        LOGGER.info(
            "%d finding(s), none of them fatal under --fail-on %s",
            len(findings),
            args.fail_on,
        )
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
