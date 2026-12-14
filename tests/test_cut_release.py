"""Tests for tools.cut_release pre-release promotion and changelog consolidation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.cut_release import consolidate_changelog, cut_release, promote_version


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        ("1.30.0b1", "1.30.0"),
        ("1.30.0b12", "1.30.0"),
        ("1.30.0rc1", "1.30.0"),
        ("1.30.0a2", "1.30.0"),
        ("1.30.0.dev3", "1.30.0"),
        ("1.30.0-beta.1", "1.30.0"),
        ("1.29.4", "1.29.5"),
    ],
)
def test_promote_version(current: str, expected: str):
    assert promote_version(current) == expected


def test_consolidate_changelog_merges_multiple_betas():
    raw = (
        "# Changelog\n\nAll notable changes.\n\n"
        "## 1.30.0b2 - 2026-12-16\n\n"
        "- Fix B (#131)\n\n"
        "## 1.30.0b1 - 2026-12-14\n\n"
        "- Add `breakage_radar.scan` (#129)\n\n"
        "## 1.29.4 - 2026-12-14\n\n"
        "- Previous release (#128)\n"
    )
    updated, notes = consolidate_changelog(
        raw, stable_version="1.30.0", release_date="2026-12-20"
    )
    assert "## 1.30.0 - 2026-12-20" in updated
    assert "## 1.30.0b1" not in updated
    assert "## 1.30.0b2" not in updated
    assert "- Fix B (#131)" in updated
    assert "- Add `breakage_radar.scan` (#129)" in updated
    assert "## 1.29.4 - 2026-12-14" in updated
    assert "Scheduled Sunday release `v1.30.0`" in notes
    assert "- Fix B (#131)" in notes
    assert "\u2014" not in updated
    assert "\u2014" not in notes


def test_cut_release_updates_files_and_writes_notes(tmp_path: Path):
    comp = tmp_path / "custom_components" / "breakage_radar"
    comp.mkdir(parents=True)
    (comp / "manifest.json").write_text(
        json.dumps({"domain": "breakage_radar", "version": "1.30.0b1"}, indent=2) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "hass-breakage-radar"\nversion = "1.30.0b1"\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## 1.30.0b1 - 2026-12-14\n\n- Add scan action (#129)\n",
        encoding="utf-8",
    )
    notes_file = tmp_path / "out" / "notes.md"

    target = cut_release(tmp_path, release_date="2026-12-20", notes_out=notes_file)

    assert target == "1.30.0"
    assert json.loads((comp / "manifest.json").read_text(encoding="utf-8"))["version"] == "1.30.0"
    assert 'version = "1.30.0"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert "## 1.30.0 - 2026-12-20" in (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "- Add scan action (#129)" in notes_file.read_text(encoding="utf-8")
