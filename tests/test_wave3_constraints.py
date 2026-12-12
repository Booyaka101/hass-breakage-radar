"""Wave 3 tests for PEP 440 manifest requirement checking and Core constraints extraction."""

from __future__ import annotations

import ast
import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from custom_components.breakage_radar.scanner import scan_installed
from tools import check_local
from tools import scan as scan_cli
from tools.extract_rules import (
    build_rules,
    extract_from_tarball,
    extract_package_constraints,
)
from tools.extract_rules import (
    main as extract_main,
)
from tools.rules_engine import (
    ENGINE_VERSION,
    MATCHER_TYPES,
    Rule,
    ScanStats,
    load_rules,
    match_manifest_source,
    normalize_package_name,
    parse_pep440_version,
    scan_sources,
)


def _constraint_rule(
    constraints: dict[str, str],
    *,
    breaks_in: str = "2027.1",
    rule_id: str = "core-package-constraints",
) -> Rule:
    return Rule(
        id=rule_id,
        kind="manifest",
        symbol="package_constraints.txt",
        message=f"Conflicts with Home Assistant {breaks_in} package_constraints.txt.",
        breaks_in=breaks_in,
        source="homeassistant/package_constraints.txt:1",
        origin="core-ast",
        confidence="high",
        match={"type": "manifest_requirement", "constraints": constraints},
    )


def _targz(files: dict[str, bytes], prefix: str = "repo-1.0") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for rel, data in files.items():
            info = tarfile.TarInfo(f"{prefix}/{rel}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# Engine version, vendored sync, and scanner isolation
# --------------------------------------------------------------------------- #


def test_engine_version_is_23_and_vendored_copy_matches(repo_root: Path):
    assert ENGINE_VERSION >= 23
    assert "manifest_requirement" in MATCHER_TYPES
    tools_copy = (repo_root / "tools" / "rules_engine.py").read_bytes()
    vendored_copy = (
        repo_root / "custom_components" / "breakage_radar" / "rules_engine.py"
    ).read_bytes()
    assert tools_copy == vendored_copy


def test_scanner_remains_free_of_homeassistant_imports(repo_root: Path):
    scanner_src = (
        repo_root / "custom_components" / "breakage_radar" / "scanner.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(scanner_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("homeassistant")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("homeassistant")


# --------------------------------------------------------------------------- #
# PEP 440 parsing and normalization
# --------------------------------------------------------------------------- #


def test_normalize_package_name():
    assert normalize_package_name("PyYAML") == "pyyaml"
    assert normalize_package_name("ha_ffmpeg") == "ha-ffmpeg"
    assert normalize_package_name("foo.bar__baz-1") == "foo-bar-baz-1"


def test_pep440_version_ordering_and_trailing_zeros():
    ordered = [
        "1.0.dev1",
        "1.0a1.dev1",
        "1.0a1",
        "1.0a1.post1",
        "1.0b1",
        "1.0rc1",
        "1.0",
        "1.0.post1.dev1",
        "1.0.post1",
        "1!0.1",
    ]
    parsed = [parse_pep440_version(v) for v in ordered]
    assert all(p is not None for p in parsed)
    keys = [p.cmp_key for p in parsed if p is not None]
    assert keys == sorted(keys)
    assert len(set(keys)) == len(keys)

    v_short = parse_pep440_version("1.2")
    v_long = parse_pep440_version("1.2.0")
    assert v_short is not None and v_long is not None
    assert v_short.cmp_key == v_long.cmp_key


# --------------------------------------------------------------------------- #
# manifest_requirement matcher
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("requirement", "core_ver", "should_flag"),
    [
        # == exact and trailing zero equivalence
        ("requests==2.30.0", "2.31.0", True),
        ("requests==2.31.0", "2.31.0", False),
        ("requests==2.31", "2.31.0", False),
        ("requests==2.31.0", "2.31", False),
        # == wildcard prefix
        ("requests==2.30.*", "2.31.0", True),
        ("requests==2.31.*", "2.31.5", False),
        ("requests==2.31.*", "2.31", False),
        # === arbitrary equality
        ("requests===2.31", "2.31.0", True),
        ("requests===2.31.0", "2.31.0", False),
        # < and <=
        ("requests<2.31.0", "2.31.0", True),
        ("requests<2.32.0", "2.31.0", False),
        ("requests<=2.30.9", "2.31.0", True),
        ("requests<=2.31.0", "2.31.0", False),
        # ~= compatible release
        ("requests~=2.30.0", "2.31.0", True),
        ("requests~=2.32.0", "2.31.0", True),
        ("requests~=2.31.0", "2.31.5", False),
        ("requests~=2.31", "2.99.0", False),
        ("requests~=2.31", "3.0.0", True),
        # Compound specifiers
        ("requests>=2.28.0,<2.31.0", "2.31.0", True),
        ("requests>=2.28.0,<3.0.0", "2.31.0", False),
        # Extras, case/separator normalization, parenthesized specifiers
        ("Requests[security]==2.28.0", "2.31.0", True),
        ("Requests[security] (==2.28.0)", "2.31.0", True),
        # Ignored operators and unprovable cases (0 false positives)
        ("requests>=2.99.0", "2.31.0", False),
        ("requests>2.99.0", "2.31.0", False),
        ("requests!=2.31.0", "2.31.0", False),
        ("requests>=2.28.0,!=2.31.0", "2.31.0", False),
        ("requests", "2.31.0", False),
        ("requests[security]", "2.31.0", False),
        ("requests==2.28.0; python_version < '3.12'", "2.31.0", False),
        ("requests @ https://example.com/requests-2.28.0.whl", "2.31.0", False),
        ("git+https://github.com/psf/requests.git@v2.28.0", "2.31.0", False),
    ],
)
def test_manifest_requirement_specifier_matrix(
    requirement: str, core_ver: str, should_flag: bool
):
    rule = _constraint_rule({"requests": core_ver})
    manifest = json.dumps({"domain": "demo", "requirements": [requirement]}, indent=2)
    stats = ScanStats()
    hits = match_manifest_source(
        "custom_components/demo/manifest.json", manifest, [rule], stats
    )
    assert stats.files_scanned == 0
    if should_flag:
        assert len(hits) == 1
        assert hits[0].rule_id == "core-package-constraints"
        assert hits[0].file == "custom_components/demo/manifest.json"
        assert hits[0].line == 4
        assert hits[0].symbol == requirement
    else:
        assert hits == []


def test_match_manifest_source_ignores_invalid_inputs_and_preserves_line_numbers():
    rule = _constraint_rule({"my-pkg": "2.0.0", "aiohttp": "3.11.11"})

    assert match_manifest_source("custom_components/a/manifest.json", "{bad json", [rule]) == []
    assert match_manifest_source("custom_components/a/manifest.json", "[]", [rule]) == []
    assert match_manifest_source(
        "custom_components/a/manifest.json",
        json.dumps({"domain": "a", "requirements": "not-a-list"}),
        [rule],
    ) == []
    assert match_manifest_source("custom_components/a/manifest.json", b"\xff\xfe", [rule]) == []

    manifest = (
        '{\n'
        '  "domain": "demo",\n'
        '  "requirements": [\n'
        '    "My_Pkg==1.4.1",\n'
        '    123,\n'
        '    "aiohttp<3.11.0"\n'
        '  ]\n'
        '}\n'
    )
    hits = match_manifest_source("custom_components/demo/manifest.json", manifest, [rule])
    assert [(h.line, h.symbol) for h in hits] == [
        (4, "My_Pkg==1.4.1"),
        (6, "aiohttp<3.11.0"),
    ]


def test_scan_sources_accepts_manifest_sources_with_backwards_compat():
    rule = _constraint_rule({"pyyaml": "6.0.2"})
    stats_without = ScanStats()
    assert scan_sources([("custom_components/demo/__init__.py", "X = 1\n")], (), [rule], stats_without) == []
    assert stats_without.files_scanned == 1

    stats_with = ScanStats()
    manifest = json.dumps({"domain": "demo", "requirements": ["PyYAML==5.4.1"]})
    hits = scan_sources(
        [("custom_components/demo/__init__.py", "X = 1\n")],
        (),
        [rule],
        stats_with,
        manifest_sources=[("custom_components/demo/manifest.json", manifest)],
    )
    assert stats_with.files_scanned == 1
    assert [(h.rule_id, h.file) for h in hits] == [
        ("core-package-constraints", "custom_components/demo/manifest.json")
    ]


# --------------------------------------------------------------------------- #
# package_constraints.txt extractor
# --------------------------------------------------------------------------- #


def test_extract_package_constraints_parses_and_filters_lines():
    raw = (
        b"# Core constraints\n"
        b"\n"
        b"-r requirements.txt\n"
        b"-c other_constraints.txt\n"
        b"PyYAML==6.0.2  # inline comment; ignored semicolon\n"
        b"ha_ffmpeg == 3.2.0\n"
        b"numpy==2.1.3; python_version >= '3.13'\n"
        b"aiohttp>=3.11.0\n"
        b"pillow==11.0.*\n"
        b"custom @ https://example.com/custom.whl\n"
        b"attrs==\\\n"
        b"  24.2.0\n"
    )
    assert extract_package_constraints("homeassistant/other.txt", raw) == []
    records = extract_package_constraints(
        "homeassistant/package_constraints.txt", raw, core_version="2027.1.0"
    )
    assert len(records) == 1
    assert records[0]["constraints"] == {
        "attrs": "24.2.0",
        "ha-ffmpeg": "3.2.0",
        "pyyaml": "6.0.2",
    }

    rules = build_rules(records, "2026.12", core_version="2027.1.0")
    assert len(rules) == 1
    rule = rules[0]
    assert rule["id"] == "core-package-constraints"
    assert rule["breaks_in"] == "2027.1"
    assert rule["confidence"] == "high"
    assert rule["matchable"] is True
    assert rule["expired"] is False
    assert rule["match"] == {
        "type": "manifest_requirement",
        "constraints": {
            "attrs": "24.2.0",
            "ha-ffmpeg": "3.2.0",
            "pyyaml": "6.0.2",
        },
    }
    loaded = load_rules([rule])
    assert loaded[0].matchable is True


def test_extract_from_tarball_and_main_emit_package_constraints(
    tmp_path: Path, monkeypatch
):
    tarball = tmp_path / "core.tar.gz"
    tarball.write_bytes(
        _targz(
            {
                "homeassistant/const.py": b"MAJOR_VERSION = 2027\nMINOR_VERSION = 2\n",
                "homeassistant/package_constraints.txt": (
                    b"# pinned\n"
                    b"PyYAML==6.0.2\n"
                    b"tzdata==2024.2; sys_platform == 'win32'\n"
                ),
            },
            prefix="core-dev",
        )
    )

    records, exports, unparsed, counts = extract_from_tarball(tarball)
    assert exports == {}
    assert unparsed == []
    assert counts["constraints"] == 1
    assert len(records) == 1

    from tools.release import ReleaseFloor

    monkeypatch.setattr(
        "tools.extract_rules.resolve_latest_release",
        lambda current, offline=False: ReleaseFloor(
            latest="2027.1", rc=None, floor="2027.1", source="test"
        ),
    )
    out = tmp_path / "rules.json"
    assert extract_main(["--tarball", str(tarball), "--output", str(out), "--offline"]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    by_id = {r["id"]: r for r in payload["rules"]}
    assert "core-package-constraints" in by_id
    rule = by_id["core-package-constraints"]
    assert rule["breaks_in"] == "2027.2"
    assert rule["confidence"] == "high"
    assert rule["matchable"] is True
    assert rule["match"] == {
        "type": "manifest_requirement",
        "constraints": {"pyyaml": "6.0.2"},
    }


# --------------------------------------------------------------------------- #
# End-to-end across all three scanners
# --------------------------------------------------------------------------- #


def test_check_local_flags_manifest_conflict_without_inflating_files_scanned(
    tmp_path: Path, capsys
):
    comp = tmp_path / "custom_components" / "demo"
    comp.mkdir(parents=True)
    (comp / "__init__.py").write_text("DOMAIN = 'demo'\n", encoding="utf-8")
    manifest = comp / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "domain": "demo",
                "name": "Demo",
                "version": "1.0.0",
                "requirements": ["requests==2.28.0"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    rules_file = tmp_path / "rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "core_version": "2026.12",
                "rules": [_constraint_rule({"requests": "2.32.3"}).to_dict()],
            }
        ),
        encoding="utf-8",
    )

    rc = check_local.main([str(tmp_path), "--rules", str(rules_file), "--format", "json"])
    assert rc == 1
    report = json.loads(capsys.readouterr().out)
    assert report["files_scanned"] == 1
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["rule_id"] == "core-package-constraints"
    assert finding["file"] == "custom_components/demo/manifest.json"
    assert finding["line"] == 6

    # Relaxing to >= resolves the conflict and exits 0 with identical files_scanned.
    manifest.write_text(
        json.dumps(
            {
                "domain": "demo",
                "name": "Demo",
                "version": "1.0.0",
                "requirements": ["requests>=2.28.0"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    rc_clean = check_local.main([str(tmp_path), "--rules", str(rules_file), "--format", "json"])
    assert rc_clean == 0
    clean_report = json.loads(capsys.readouterr().out)
    assert clean_report["files_scanned"] == 1
    assert clean_report["findings"] == []


def test_crawler_scan_repo_flags_manifest_conflict():
    body = _targz(
        {
            "custom_components/demo/__init__.py": b"DOMAIN = 'demo'\n",
            "custom_components/demo/manifest.json": json.dumps(
                {
                    "domain": "demo",
                    "version": "1.2.3",
                    "requirements": ["pyyaml==5.4.1"],
                },
                indent=2,
            ).encode("utf-8"),
        }
    )
    rule = _constraint_rule({"pyyaml": "6.0.2"})
    record, findings = scan_cli.scan_repo(
        {"full_name": "author/demo", "category": "integration", "last_version": "1.2.3"},
        [rule],
        fetched=(body, "refs/tags/1.2.3"),
    )
    assert record["status"] == "scanned"
    assert record["files_scanned"] == 1
    assert record["domain"] == "demo"
    assert len(findings) == 1
    assert findings[0].rule_id == "core-package-constraints"
    assert findings[0].file == "custom_components/demo/manifest.json"
    assert findings[0].line == 5


def test_ha_scanner_scan_installed_flags_manifest_and_invalidates_cache(tmp_path: Path):
    components = tmp_path / "custom_components"
    demo = components / "demo"
    demo.mkdir(parents=True)
    (demo / "__init__.py").write_text("DOMAIN = 'demo'\n", encoding="utf-8")
    manifest = demo / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "domain": "demo",
                "version": "1.0.0",
                "requirements": ["aiohttp<3.10.0"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    rules_payload = [_constraint_rule({"aiohttp": "3.11.11"}).to_dict()]
    cache: dict = {}

    first = scan_installed(
        str(components), rules_payload, current_version="2026.12", cache=cache
    )
    assert first["files_scanned"] == 1
    domain_res = first["domains"]["demo"]
    assert domain_res["status"] == "affected"
    assert domain_res["files_scanned"] == 1
    assert domain_res["source_files"] == 1
    assert domain_res["findings"] == [
        {
            "rule_id": "core-package-constraints",
            "breaks_in": "2027.1",
            "file": "custom_components/demo/manifest.json",
            "line": 5,
            "confidence": "high",
        }
    ]

    second = scan_installed(
        str(components), rules_payload, current_version="2026.12", cache=cache
    )
    assert second["cached_domains"] == 1
    assert second["domains"]["demo"]["cached"] is True

    # Editing manifest.json to resolve the conflict must invalidate the cache.
    old_stat = os.stat(manifest)
    manifest.write_text(
        json.dumps(
            {
                "domain": "demo",
                "version": "1.0.0",
                "requirements": ["aiohttp>=3.10.0"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    os.utime(manifest, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))

    third = scan_installed(
        str(components), rules_payload, current_version="2026.12", cache=cache
    )
    assert third["cached_domains"] == 0
    assert third["domains"]["demo"]["cached"] is False
    assert third["domains"]["demo"]["status"] == "clean"
    assert third["domains"]["demo"]["findings"] == []
