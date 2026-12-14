#!/usr/bin/env python3
"""Promote pre-release metadata to the next stable Sunday release.

Reads ``custom_components/breakage_radar/manifest.json`` and ``pyproject.toml``,
strips any PEP 440 or hyphenated pre-release suffix (or increments the patch
version if already stable), consolidates top pre-release/unreleased sections in
``CHANGELOG.md``, and optionally writes GitHub Release notes to ``--notes-out``.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

_VERSION_RE = re.compile(
    r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?P<pre>(?:\.?dev|a|b|rc)[0-9]+|-[A-Za-z0-9.]+)?$"
)
_PYPROJECT_VERSION_RE = re.compile(r'^(version\s*=\s*")([^"]+)(")', re.MULTILINE)
_CHANGELOG_HEADING_RE = re.compile(r"^##\s+([^\r\n]+)$", re.MULTILINE)


def promote_version(current: str) -> str:
    """Return the stable release version for ``current``."""
    stripped = current.strip()
    match = _VERSION_RE.fullmatch(stripped)
    if not match:
        raise ValueError(f"Unsupported version format: {current!r}")
    major, minor, patch = int(match["major"]), int(match["minor"]), int(match["patch"])
    if match["pre"]:
        return f"{major}.{minor}.{patch}"
    return f"{major}.{minor}.{patch + 1}"


def _matches_pending_heading(heading: str, stable_version: str) -> bool:
    label = heading.split(" - ", 1)[0].strip()
    if label.lower() == "unreleased":
        return True
    if label == stable_version:
        return True
    escaped = re.escape(stable_version)
    return (
        re.fullmatch(
            rf"{escaped}(?:(?:\.?dev|a|b|rc)[0-9]+|-[A-Za-z0-9.]+)",
            label,
        )
        is not None
    )


def consolidate_changelog(
    changelog_text: str,
    *,
    stable_version: str,
    release_date: str,
    fallback_notes: str = "",
) -> tuple[str, str]:
    """Merge pending top changelog sections into one stable release section.

    Returns ``(updated_changelog, release_notes_markdown)``.
    """
    matches = list(_CHANGELOG_HEADING_RE.finditer(changelog_text))
    if not matches:
        preamble = changelog_text.rstrip()
        rest = ""
        pending_bodies: list[str] = []
    else:
        preamble = changelog_text[: matches[0].start()].rstrip()
        pending_bodies = []
        split_index = len(matches)
        for idx, match in enumerate(matches):
            if not _matches_pending_heading(match.group(1), stable_version):
                split_index = idx
                break
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(changelog_text)
            pending_bodies.append(changelog_text[match.end() : end].strip())
        rest = (
            changelog_text[matches[split_index].start() :].lstrip()
            if split_index < len(matches)
            else ""
        )

    items: list[str] = []
    seen: set[str] = set()
    for body in pending_bodies:
        if not body:
            continue
        current_item: list[str] = []
        for line in body.splitlines():
            stripped = line.rstrip()
            if stripped.startswith("- "):
                if current_item:
                    block = "\n".join(current_item).strip()
                    if block not in seen:
                        seen.add(block)
                        items.append(block)
                    current_item = []
                current_item.append(stripped)
            elif stripped or current_item:
                current_item.append(stripped)
        if current_item:
            block = "\n".join(current_item).strip()
            if block not in seen:
                seen.add(block)
                items.append(block)

    if not items and fallback_notes.strip():
        for line in fallback_notes.strip().splitlines():
            clean = line.strip()
            if not clean:
                continue
            bullet = clean if clean.startswith("- ") else f"- {clean}"
            if bullet not in seen:
                seen.add(bullet)
                items.append(bullet)

    if not items:
        items = ["- Scheduled Sunday release from `prerelease`."]

    section_body = "\n".join(items)
    new_section = f"## {stable_version} - {release_date}\n\n{section_body}"

    parts = [part for part in (preamble, new_section, rest.rstrip()) if part]
    updated_changelog = "\n\n".join(parts) + "\n"

    release_notes = (
        f"Scheduled Sunday release `v{stable_version}` promoting accumulated changes from `prerelease`.\n\n"
        f"### Highlights\n{section_body}\n\n"
        "Update through Home Assistant Marketplace or HACS, then restart Home Assistant to load the updated integration.\n"
    )
    return updated_changelog, release_notes


def cut_release(
    repo_root: Path,
    *,
    release_date: str | None = None,
    notes_out: Path | None = None,
    fallback_notes: str = "",
    check_only: bool = False,
) -> str:
    """Promote version files and CHANGELOG in ``repo_root``; return target version."""
    manifest_path = repo_root / "custom_components" / "breakage_radar" / "manifest.json"
    pyproject_path = repo_root / "pyproject.toml"
    changelog_path = repo_root / "CHANGELOG.md"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    target_version = promote_version(str(manifest["version"]))
    if check_only:
        return target_version

    effective_date = release_date or datetime.now(UTC).date().isoformat()
    manifest["version"] = target_version
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    updated_pyproject, count = _PYPROJECT_VERSION_RE.subn(
        lambda m: f"{m.group(1)}{target_version}{m.group(3)}",
        pyproject_text,
        count=1,
    )
    if count != 1:
        raise ValueError("Could not update version in pyproject.toml")
    pyproject_path.write_text(updated_pyproject, encoding="utf-8")

    changelog_text = changelog_path.read_text(encoding="utf-8")
    updated_changelog, release_notes = consolidate_changelog(
        changelog_text,
        stable_version=target_version,
        release_date=effective_date,
        fallback_notes=fallback_notes,
    )
    changelog_path.write_text(updated_changelog, encoding="utf-8")

    if notes_out is not None:
        notes_out.parent.mkdir(parents=True, exist_ok=True)
        notes_out.write_text(release_notes, encoding="utf-8")

    return target_version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--date", default="")
    parser.add_argument("--notes-out", type=Path, default=None)
    parser.add_argument("--fallback-notes", default="")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)

    version = cut_release(
        args.repo_root.resolve(),
        release_date=args.date or None,
        notes_out=args.notes_out,
        fallback_notes=args.fallback_notes,
        check_only=args.check_only,
    )
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
