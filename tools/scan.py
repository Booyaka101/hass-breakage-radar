#!/usr/bin/env python3
"""Scan HACS custom integrations for use of soon-to-be-removed Home Assistant APIs.

For each repository in ``data/catalog.json`` this downloads
``https://codeload.github.com/{full_name}/tar.gz/refs/tags/{last_version}``
(falling back to ``v``-prefixed tags, then ``refs/heads/main``, then
``refs/heads/master``), reads every ``custom_components/**/*.py`` member
**straight out of the tarball** without extracting anything, and runs the rule
matchers over it.

A tag tarball never changes, so every one downloaded is kept under
``.cache/tarballs/`` and read from there next time. A rules or engine change
requeues the whole catalogue, and with the cache warm that rescan is a local
job of minutes rather than a day of downloads. Downloads run ``--workers``
at a time, ahead of the scan, because a slice is almost entirely waiting on
the network.

Designed to be interrupted. A slice always ends with ``state/crawl.json`` and
``data/findings.json`` written, so the next run resumes where this one stopped:

* tarball 404 on every ref  -> ``status: unreachable``, recorded, continue
* no ``custom_components/`` -> ``status: no_custom_components``, recorded, continue
* ``SyntaxError`` in a file -> counted, that file skipped, the run continues
* HTTP 429 / rate limit     -> stop the slice cleanly with state committed

Usage::

    python tools/scan.py --limit 25
    python tools/scan.py --limit 400 --only dave-code-ruiz/elkbledom
    python tools/scan.py --limit 4009 --workers 16      # a full local rescan
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import io
import json
import posixpath
import re
import sys
import tarfile
import time
from collections import deque
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.common import (  # noqa: E402
    CACHE_DIR,
    DATA_DIR,
    LOGGER,
    STATE_DIR,
    Exclusion,
    NotFound,
    RateLimited,
    http_get,
    load_excluded,
    read_json,
    setup_logging,
    utc_now_iso,
    write_json,
)
from tools.release import floor_from_payload  # noqa: E402
from tools.rules_engine import (  # noqa: E402
    ENGINE_VERSION,
    JS_SUFFIXES,
    VENDOR_DIRECTORIES,
    Finding,
    Rule,
    ScanStats,
    dedupe_js_findings,
    load_rules,
    looks_minified_js,
    match_js_source,
    matchable_rules,
    scan_sources,
)
from tools.upstream import (  # noqa: E402
    FACT_MAX_AGE_DAYS,
    LOOKUP_LIMIT,
    annotate,
    upstream_still_applies,
)

CODELOAD = "https://codeload.github.com/{full_name}/tar.gz/{ref}"

#: Refuse to buffer a source tarball larger than this. Some HACS repos vendor
#: firmware blobs; the Python we care about is always tiny.
MAX_TARBALL_BYTES = 80 * 1024 * 1024

#: Skip vendored third-party code shipped inside a custom component. Tarball
#: paths are filtered by substring, so the shared name list becomes markers.
VENDOR_MARKERS = tuple(f"/{name}/" for name in sorted(VENDOR_DIRECTORIES))

#: Archive selection changes invalidate crawler results independently of matchers.
SCAN_VERSION = 5
MAX_DECOMPRESSED_BYTES = 4 * 1024 * 1024
TEST_DIRECTORIES = frozenset(
    {"test", "tests", "testing", "fixtures", "__tests__", "__fixtures__"}
)
_SOURCE_DIRECTORIES = frozenset({"src", "source", "lib", "app", "components", "elements"})
_BUILD_DIRECTORIES = frozenset({"dist", "build", "out", "release", "www"})
_SOURCEMAP_URL_RE = re.compile(r"(?://|/\*)[#@]\s*sourceMappingURL=([^\s*]+)")


def _is_test_path(relative: str) -> bool:
    return bool(TEST_DIRECTORIES.intersection(relative.split("/")[:-1]))


def _component_path(relative: str) -> str | None:
    # Check before trimming: tests/fixtures/custom_components is not installed code.
    if _is_test_path(relative):
        return None
    parts = relative.split("/")
    try:
        index = parts.index("custom_components")
    except ValueError:
        return None
    return "/".join(parts[index:])


def candidate_refs(last_version: str) -> list[str]:
    """Git refs to try, most specific first."""
    refs: list[str] = []
    version = (last_version or "").strip()
    if version:
        refs.append(f"refs/tags/{version}")
        if not version.startswith("v"):
            refs.append(f"refs/tags/v{version}")
        else:
            refs.append(f"refs/tags/{version.lstrip('v')}")
    refs.extend(["refs/heads/main", "refs/heads/master"])
    seen: set[str] = set()
    return [r for r in refs if not (r in seen or seen.add(r))]


#: Where tag tarballs are kept between runs. Only tags are cached: a branch
#: moves, a tag does not, so a cached tag is right for as long as the
#: catalogue points at it. ``tests/conftest.py`` redirects this per test.
TARBALL_CACHE_DIR = CACHE_DIR / "tarballs"

#: How many tarballs to download at once. The scan itself is CPU-bound and
#: stays on the main thread; this only overlaps the waiting.
DEFAULT_WORKERS = 8

_UNSAFE_IN_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


def cache_path(cache_dir: Path, full_name: str, ref: str) -> Path:
    """A readable, collision-free file name for one repository at one ref."""
    key = f"{full_name}@{ref}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return cache_dir / f"{_UNSAFE_IN_FILENAME.sub('_', key)[:120]}-{digest}.tar.gz"


def fetch_tarball(
    full_name: str, last_version: str, cache_dir: Path | None = None
) -> tuple[bytes, str]:
    """Download the first ref that exists. Raises :class:`NotFound` if none do.

    With ``cache_dir`` set, a tag tarball is read from disk when it is there
    and written there when it is not. Branch refs are never cached.
    """
    last_error: Exception | None = None
    for ref in candidate_refs(last_version):
        cached = (
            cache_path(cache_dir, full_name, ref)
            if cache_dir is not None and ref.startswith("refs/tags/")
            else None
        )
        if cached is not None and cached.is_file():
            return cached.read_bytes(), ref
        url = CODELOAD.format(full_name=full_name, ref=ref)
        try:
            body = http_get(url, timeout=180)
        except NotFound as err:
            last_error = err
            continue
        if len(body) > MAX_TARBALL_BYTES:
            raise RuntimeError(
                f"{full_name}@{ref} is {len(body) // 1024 // 1024} MB; skipping"
            )
        if cached is not None:
            cached.parent.mkdir(parents=True, exist_ok=True)
            partial = cached.with_name(cached.name + ".part")
            partial.write_bytes(body)
            partial.replace(cached)
        return body, ref
    raise NotFound(f"no downloadable ref for {full_name}: {last_error}")


def prefetch(
    entries: Iterable[dict[str, Any]],
    *,
    workers: int,
    cache_dir: Path | None,
) -> Iterator[tuple[dict[str, Any], tuple[bytes, str] | BaseException]]:
    """Yield ``(entry, fetched)`` in catalogue order, downloading ahead.

    ``fetched`` is the tarball and ref, or the exception the download raised,
    handed to :func:`scan_repo` to judge exactly as it would have judged its
    own download. At most ``2 * workers`` tarballs are held at once, so a
    4 000-repository slice does not buffer the catalogue in memory. Closing
    the generator cancels whatever is still queued, which is how the caller
    ends a slice on a rate limit without issuing the rest of the window.
    """
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    window: deque[tuple[dict[str, Any], Future]] = deque()
    upcoming = iter(entries)

    def submit_next() -> None:
        entry = next(upcoming, None)
        if entry is not None:
            future = pool.submit(
                fetch_tarball, entry["full_name"], entry.get("last_version", ""), cache_dir
            )
            window.append((entry, future))

    try:
        for _ in range(2 * max(1, workers)):
            submit_next()
        while window:
            entry, future = window.popleft()
            try:
                fetched: tuple[bytes, str] | BaseException = future.result()
            except BaseException as err:  # noqa: BLE001 - scan_repo classifies it
                fetched = err
            submit_next()
            yield entry, fetched
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def iter_component_python(
    body: bytes, coverage: dict[str, int] | None = None, *, release_domain: str = ""
) -> Iterator[tuple[str, bytes]]:
    """Yield ``(custom_components/... path, source)`` from a repo tarball."""
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member in archive:
            if not member.name.endswith(".py") and not (member.issym() or member.islnk()):
                continue
            _, _, relative = member.name.partition("/")
            path = _component_path(relative)
            if path is None or any(marker in "/" + path for marker in VENDOR_MARKERS):
                continue
            # A linked directory can also hide Python files. Leave the scan
            # itself unchanged, but do not use it as negative evidence.
            handle = (
                archive.extractfile(member)
                if member.isfile() and member.size <= 4 * 1024 * 1024
                else None
            )
            if handle is None:
                if coverage is not None:
                    coverage["skipped"] += 1
                continue
            if coverage is not None and path.startswith(f"custom_components/{release_domain}/"):
                coverage["read"] += 1
            yield path, handle.read()


def _normalize_sourcemap_path(source_name: str) -> str | None:
    """Clean bundler prefixes and reject vendor, declaration, or non-JS entries."""
    cleaned = source_name.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("\x00"):
        return None
    for prefix in ("webpack:///./", "webpack:///", "vite:///", "rollup:///", "file:///"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    parts = [
        part
        for part in posixpath.normpath(cleaned).split("/")
        if part not in ("", ".", "..")
    ]
    if not parts:
        return None
    if any(part in VENDOR_DIRECTORIES or part == "webpack" for part in parts):
        return None
    rel = "/".join(parts)
    if rel.endswith(".d.ts") or not rel.endswith(JS_SUFFIXES):
        return None
    return rel


def _extract_sourcemap_data(
    raw: bytes, max_bytes: int = MAX_DECOMPRESSED_BYTES
) -> tuple[list[tuple[str, str]], bool]:
    """Extract ``sourcesContent`` entries from raw sourcemap JSON bytes."""
    if len(raw) > max_bytes:
        return [], False
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return [], False
    if not isinstance(data, dict):
        return [], False
    sources = data.get("sources")
    contents = data.get("sourcesContent")
    if not isinstance(sources, list) or not isinstance(contents, list):
        return [], False

    extracted: list[tuple[str, str]] = []
    total_bytes = 0
    fully_covered = True
    for index, source_name in enumerate(sources):
        if not isinstance(source_name, str):
            continue
        rel = _normalize_sourcemap_path(source_name)
        if rel is None:
            continue
        content = contents[index] if index < len(contents) else None
        if not isinstance(content, str):
            fully_covered = False
            continue
        encoded_len = len(content.encode("utf-8"))
        if total_bytes + encoded_len > max_bytes:
            fully_covered = False
            break
        total_bytes += encoded_len
        extracted.append((rel, content))

    return extracted, bool(extracted) and fully_covered


def _sourcemap_sources_for_tarball(
    path: str, text: str, map_blobs: dict[str, bytes]
) -> tuple[list[tuple[str, str]], bool]:
    """Recover ``sourcesContent`` from companion, relative, or inline sourcemaps."""
    companion = f"{path}.map"
    if companion in map_blobs:
        return _extract_sourcemap_data(map_blobs[companion])
    matches = _SOURCEMAP_URL_RE.findall(text)
    if not matches:
        return [], False
    target = matches[-1].strip()
    if target.startswith("data:") and ";base64," in target:
        payload = target.split(";base64,", 1)[1]
        if len(payload) > ((MAX_DECOMPRESSED_BYTES // 3) + 1) * 4 + 4:
            return [], False
        try:
            raw = base64.b64decode(payload, validate=True)
        except (ValueError, binascii.Error):
            return [], False
        return _extract_sourcemap_data(raw)
    if "://" in target or target.startswith("/"):
        return [], False
    rel_target = target.split("?", 1)[0].split("#", 1)[0]
    if not rel_target:
        return [], False
    base_dir = posixpath.dirname(path)
    joined = posixpath.normpath(f"{base_dir}/{rel_target}" if base_dir else rel_target)
    if joined == ".." or joined.startswith("../"):
        return [], False
    if joined in map_blobs:
        return _extract_sourcemap_data(map_blobs[joined])
    return [], False


def _is_js_config_file(path: str) -> bool:
    """True for build/tooling config files rather than card source code."""
    base = path.rsplit("/", 1)[-1].lower()
    return (
        ".config." in base
        or base.startswith(("gulpfile.", "gruntfile.", ".eslintrc.", ".prettierrc.", "tsconfig."))
    )


def _is_build_bundle_path(path: str) -> bool:
    """True for root bundles or outputs inside standard build directories."""
    if "/" not in path:
        return True
    return path.split("/", 1)[0].lower() in _BUILD_DIRECTORIES


def _has_verified_plugin_source(
    unminified_paths: list[str], unverified_minified_paths: list[str]
) -> bool:
    """True when scanned unminified source covers a repo's committed bundle(s)."""
    if not unverified_minified_paths:
        return bool(unminified_paths)
    if len(unverified_minified_paths) > 4 or not all(
        _is_build_bundle_path(path) for path in unverified_minified_paths
    ):
        return False
    source_paths = [p for p in unminified_paths if not _is_js_config_file(p)]
    if not source_paths:
        return False
    return any(
        p.endswith((".ts", ".tsx", ".jsx"))
        or bool(_SOURCE_DIRECTORIES.intersection(p.split("/")[:-1]))
        for p in source_paths
    )


def iter_javascript(
    body: bytes,
    skipped: dict[str, int],
    *,
    whole_repo: bool,
    telemetry: dict[str, Any] | None = None,
) -> Iterator[tuple[str, str]]:
    """Yield ``(path, text)`` for every scannable ``.js``/``.ts``/``.mjs``.

    Plugin repositories keep their card anywhere (``src/``, ``dist/``, the
    root), so ``whole_repo`` walks everything; integration repositories only
    ship frontend files inside ``custom_components/``. Vendored paths and
    unverified minified bundles are skipped and counted in ``skipped``,
    while companion/inline sourcemaps are unpacked when available.
    """
    js_entries: list[tuple[str, str]] = []
    map_blobs: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.size > MAX_DECOMPRESSED_BYTES:
                continue
            _, _, relative = member.name.partition("/")
            if _is_test_path(relative):
                continue
            if whole_repo:
                path = relative
            else:
                path = _component_path(relative)
                if path is None:
                    continue
            if path.endswith(".map"):
                if any(marker in "/" + path for marker in VENDOR_MARKERS):
                    continue
                handle = archive.extractfile(member)
                if handle is not None:
                    map_blobs[path] = handle.read()
                continue
            if not path.endswith(JS_SUFFIXES) or path.endswith(".d.ts"):
                continue
            if any(marker in "/" + path for marker in VENDOR_MARKERS):
                skipped["skipped_vendor"] += 1
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            text = handle.read().decode("utf-8", "replace")
            js_entries.append((path, text))

    unminified_paths: list[str] = []
    unverified_minified_paths: list[str] = []
    minified_fallback: list[tuple[str, str]] = []

    for path, text in js_entries:
        if not looks_minified_js(path, text):
            unminified_paths.append(path)
            yield path, text
            continue

        extracted, map_complete = _sourcemap_sources_for_tarball(path, text, map_blobs)
        bundle_verified = False
        if extracted:
            bundle_verified = map_complete
            for src_rel, src_text in extracted:
                if looks_minified_js(src_rel, src_text):
                    bundle_verified = False
                    minified_fallback.append((src_rel, src_text))
                else:
                    unminified_paths.append(src_rel)
                    yield src_rel, src_text
        if not bundle_verified:
            skipped["skipped_minified"] += 1
            unverified_minified_paths.append(path)
            minified_fallback.append((path, text))

    if telemetry is not None:
        telemetry["unminified_paths"] = unminified_paths
        telemetry["unverified_minified_paths"] = unverified_minified_paths
        telemetry["minified_fallback"] = minified_fallback


def _iter_component_manifest_records(
    body: bytes,
) -> Iterator[tuple[str, str, str, str]]:
    """Yield ``(domain, version, path, text)`` for each readable component manifest."""
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.size > 512 * 1024:
                continue
            _, _, relative = member.name.partition("/")
            path = _component_path(relative)
            if (
                path is None
                or len(path.split("/")) != 3
                or not path.endswith("/manifest.json")
            ):
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            text = handle.read().decode("utf-8", "replace")
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            domain = payload.get("domain")
            version = payload.get("version")
            yield (
                domain if isinstance(domain, str) and domain else path.split("/")[1],
                version if isinstance(domain, str) and domain and isinstance(version, str) else "",
                path,
                text,
            )


def iter_component_manifests(body: bytes) -> Iterator[tuple[str, str]]:
    """Domain and version for each readable component manifest."""
    for domain, version, _path, _text in _iter_component_manifest_records(body):
        yield domain, version


def iter_manifest_domains(body: bytes) -> list[str]:
    """Domains declared by ``custom_components/*/manifest.json`` in the tarball."""
    return sorted({domain for domain, _ in iter_component_manifests(body)})


def warn_if_older_python(extractor_python: str | None) -> bool:
    """Say so when this interpreter cannot parse what the rule set's could.

    Third-party integrations track the newest CPython syntax as fast as core
    does, and a file this interpreter cannot parse is skipped and counted, not
    matched. Measured on the 1.12.0 rescan: run on 3.11 instead of the 3.14
    that extracted the rules, 1 519 files failed to parse and 216 findings
    on unchanged tags silently vanished. Returns True when it warned.
    """
    if not extractor_python:
        return False
    try:
        wanted = tuple(int(part) for part in extractor_python.split("."))
    except ValueError:
        return False
    if sys.version_info[: len(wanted)] >= wanted:
        return False
    LOGGER.warning(
        "running on Python %d.%d but the rules were extracted with %s; files "
        "using newer syntax will fail to parse and be skipped. Rescan on %s "
        "before publishing the result.",
        sys.version_info[0],
        sys.version_info[1],
        extractor_python,
        extractor_python,
    )
    return True


def findings_hash(findings: list[dict[str, Any]]) -> str:
    blob = json.dumps(findings, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def rules_hash(rules: list[Rule]) -> str:
    """Identity of a scan: rules, matcher semantics and archive selection."""
    blob = json.dumps(
        [
            {"engine": ENGINE_VERSION, "scan": SCAN_VERSION},
            *[
                {"id": r.id, "breaks_in": r.breaks_in, "match": r.match}
                for r in sorted(rules, key=lambda r: r.id)
            ],
        ],
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def scan_repo(
    entry: dict[str, Any],
    rules: list[Rule],
    fetched: tuple[bytes, str] | BaseException | None = None,
) -> tuple[dict[str, Any], list[Finding]]:
    """Scan one repository. Returns ``(record, findings)``.

    :class:`RateLimited` propagates -- the caller ends the slice. Every other
    failure is captured in ``record["status"]``. ``fetched`` is a download
    :func:`prefetch` already made, or the exception it raised; without it the
    tarball is fetched here.
    """
    full_name = entry["full_name"]
    category = entry.get("category") or "integration"
    record: dict[str, Any] = {
        "domain": entry.get("domain") or "",
        "category": category,
        "version": entry.get("last_version") or "",
        "ref": "",
        "status": "scanned",
        "scanned_utc": utc_now_iso(),
        "files_scanned": 0,
        "syntax_errors": 0,
        "skipped_minified": 0,
        "skipped_vendor": 0,
        "stargazers_count": entry.get("stargazers_count", 0),
        "findings": [],
    }

    try:
        if fetched is None:
            fetched = fetch_tarball(full_name, entry.get("last_version", ""))
        if isinstance(fetched, BaseException):
            raise fetched
        body, ref = fetched
    except NotFound as err:
        record["status"] = "unreachable"
        record["error"] = str(err)[:200]
        return record, []
    except RateLimited:
        raise
    except Exception as err:
        record["status"] = "error"
        record["error"] = f"{type(err).__name__}: {err}"[:200]
        return record, []

    record["ref"] = ref
    skipped = {"skipped_minified": 0, "skipped_vendor": 0}
    python_coverage = {"read": 0, "skipped": 0}

    try:
        stats = ScanStats()
        # A plugin repository keeps its card anywhere, so the whole tree is
        # walked and there is no Python to read. An integration ships frontend
        # modules inside custom_components/, where they break on the WebSocket
        # rules the same way a standalone card does.
        plugin = category == "plugin"
        manifest_records = [] if plugin else list(_iter_component_manifest_records(body))
        manifests = [(domain, version) for domain, version, _path, _text in manifest_records]
        manifest_sources = [(path, text) for _domain, _version, path, text in manifest_records]
        domains = sorted({domain for domain, _ in manifests})
        release_domain = manifests[0][0] if len(manifests) == 1 else ""
        js_telemetry: dict[str, Any] = {}
        findings = scan_sources(
            () if plugin else iter_component_python(body, python_coverage, release_domain=release_domain),
            iter_javascript(body, skipped, whole_repo=plugin, telemetry=js_telemetry),
            rules,
            stats,
            manifest_sources=manifest_sources,
        )
        minified_rules = [
            rule for rule in rules if rule.matchable and rule.match and rule.match.get("type") == "js" and rule.minified_safe
        ]
        if minified_rules and js_telemetry.get("minified_fallback"):
            extra_js = [
                finding
                for m_path, m_text in js_telemetry["minified_fallback"]
                for finding in match_js_source(m_path, m_text, minified_rules, None, minified_only=True)
            ]
            if extra_js:
                non_js = [f for f in findings if not f.file.endswith(JS_SUFFIXES)]
                js_only = [f for f in findings if f.file.endswith(JS_SUFFIXES)]
                findings = non_js + dedupe_js_findings(js_only + extra_js)
    except tarfile.TarError as err:
        record["status"] = "error"
        record["error"] = f"bad tarball: {err}"[:200]
        return record, []

    if domains:
        # Prefer the domain the repository itself declares.
        record["domain"] = domains[0] if len(domains) == 1 else record["domain"]
        record["domains"] = domains
        if not record["domain"]:
            record["domain"] = domains[0]
    elif category == "integration" and stats.files_scanned == 0:
        record["status"] = "no_custom_components"

    record["files_scanned"] = stats.files_scanned
    record["syntax_errors"] = len(stats.syntax_errors)
    record["skipped_minified"] = skipped["skipped_minified"]
    record["skipped_vendor"] = skipped["skipped_vendor"]
    if plugin and skipped["skipped_minified"] > 0 and _has_verified_plugin_source(
        js_telemetry.get("unminified_paths", ()),
        js_telemetry.get("unverified_minified_paths", ()),
    ):
        record["source_verified"] = True
    record["findings"] = [f.to_dict() for f in findings]
    if (
        len(manifests) == 1
        and manifests[0][1]
        and ref.startswith("refs/tags/")
        and python_coverage["read"]
        and not python_coverage["skipped"]
        and not stats.syntax_errors
    ):
        record["release_scan"] = {"version": manifests[0][1]}
    return record, findings


def prune_retired_findings(repos: dict[str, Any], active_ids: set[str]) -> int:
    """Drop hits the active rule set can no longer produce, return how many.

    A rule retires the moment its release lands in core's dev branch. That
    changes rules_hash, so every repository is queued for a rescan, but a slice
    only covers a few hundred a day -- and until a repository comes round, its
    record still carries hits for a rule the index no longer publishes, which
    the schema check rejects. Same reasoning as folding ENGINE_VERSION into the
    hash: never keep findings the current engine would not produce.
    """
    retired = 0
    for record in repos.values():
        findings = record.get("findings") or []
        kept = [f for f in findings if f.get("rule_id") in active_ids]
        retired += len(findings) - len(kept)
        if len(kept) != len(findings):
            record["findings"] = kept
    return retired


def prune_excluded(
    repos: dict[str, Any], state: dict[str, Any], exclusion: Exclusion
) -> list[str]:
    """Delete findings and crawl state for withdrawn repositories.

    A repository delisted from HACS keeps its record on purpose (issue #65's
    predecessor in spirit: the crawl's memory is the point); a repository its
    owner withdrew is the opposite, and both of its names -- the rename leaves
    the old one behind in both files -- have to go. Returns the names purged.
    """
    purged = []
    for name in sorted(exclusion.names()):
        if name in repos or name in state:
            repos.pop(name, None)
            state.pop(name, None)
            purged.append(name)
            LOGGER.info("purged %s from findings and crawl state at owner request", name)
    return purged


def purge_cached_tarballs(cache_dir: Path, names: Iterable[str]) -> int:
    """Delete cached tag tarballs for ``names``, return how many files went.

    Every cache file for a repository starts with the sanitised repository
    name (see :func:`cache_path`), so a prefix glob reaches them all without
    knowing the refs. The cache is disposable: the worst an over-broad glob
    costs is a re-download.
    """
    purged = 0
    for name in names:
        # cache_path truncates the sanitised name@ref key at 120 characters,
        # so a very long name can be cut inside the glob's own prefix. Match
        # on what is guaranteed to survive the cut.
        prefix = _UNSAFE_IN_FILENAME.sub("_", name)[:100]
        for path in cache_dir.glob(f"{prefix}*"):
            path.unlink(missing_ok=True)
            purged += 1
    return purged


def select_slice(
    catalog: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    limit: int,
    current_rules_hash: str,
    force: bool,
) -> list[dict[str, Any]]:
    """Least-recently-scanned first, skipping repos with nothing new."""
    pending: list[dict[str, Any]] = []
    for entry in catalog:
        previous = state.get(entry["full_name"])
        if previous and not force:
            same_version = previous.get("last_version_scanned", "") == (
                entry.get("last_version") or ""
            )
            same_rules = previous.get("rules_hash") == current_rules_hash
            if same_version and same_rules:
                continue
        pending.append(entry)

    def sort_key(entry: dict[str, Any]) -> tuple[int, str, str]:
        previous = state.get(entry["full_name"])
        if not previous:
            return (0, "", entry["full_name"])
        return (1, previous.get("last_scanned_utc", ""), entry["full_name"])

    pending.sort(key=sort_key)
    return pending


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--limit", type=int, default=400, help="repos per run, scanned and looked up"
    )
    parser.add_argument("--catalog", type=Path, default=DATA_DIR / "catalog.json")
    parser.add_argument("--rules", type=Path, default=DATA_DIR / "rules.json")
    parser.add_argument("--findings", type=Path, default=DATA_DIR / "findings.json")
    parser.add_argument("--state", type=Path, default=STATE_DIR / "crawl.json")
    parser.add_argument(
        "--excluded",
        type=Path,
        default=DATA_DIR / "excluded.json",
        help="owner-requested withdrawals, never scanned and purged when found",
    )
    parser.add_argument(
        "--only", action="append", default=None, help="scan only these owner/repo"
    )
    parser.add_argument(
        "--force", action="store_true", help="rescan even if nothing changed"
    )
    parser.add_argument(
        "--no-upstream",
        action="store_true",
        help="skip looking up existing issues on the scanned repositories",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.0,
        help="seconds to pause between repositories",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help="tarballs to download at once (default %(default)s)",
    )
    parser.add_argument(
        "--tarball-cache",
        type=Path,
        default=None,
        help="where tag tarballs are kept between runs (default .cache/tarballs)",
    )
    parser.add_argument(
        "--no-tarball-cache",
        action="store_true",
        help="always download; for a runner whose cache is not worth filling",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    rules_payload = read_json(args.rules, default=None)
    if rules_payload is None:
        LOGGER.error("%s not found -- run tools/extract_rules.py first", args.rules)
        return 2
    current_version = rules_payload.get("core_version", "2026.9")
    warn_if_older_python(rules_payload.get("extractor_python"))
    floor, floor_source = floor_from_payload(rules_payload)
    all_rules = load_rules(rules_payload.get("rules", []))
    active = matchable_rules(all_rules, current_version=floor)
    if not active:
        LOGGER.error("no matchable pending rules; refusing to scan")
        return 2
    rhash = rules_hash(active)
    rules_by_id = {
        rule.id: {"symbol": rule.symbol, "search": rule.search} for rule in active
    }
    LOGGER.info(
        "%d matchable rules (core dev %s, pending from %s via %s, rules_hash %s)",
        len(active),
        current_version,
        floor,
        floor_source,
        rhash,
    )

    catalog_payload = read_json(args.catalog, default=None)
    if catalog_payload is None:
        LOGGER.error("%s not found -- run tools/catalog.py first", args.catalog)
        return 2
    catalog = catalog_payload.get("integrations", [])
    if not catalog:
        LOGGER.error("%s contains no integrations", args.catalog)
        return 2

    # Defensive double of catalog.py's gate: a stale or hand-edited catalogue
    # must not put a withdrawn repository back into the rotation, least of all
    # as never-scanned, which is the front of the queue.
    exclusion = Exclusion(load_excluded(args.excluded))
    kept_catalog = [
        entry
        for entry in catalog
        if exclusion.record_for(entry["full_name"], entry) is None
    ]
    if len(kept_catalog) != len(catalog):
        LOGGER.info(
            "skipped %d catalogue entr(y/ies) withdrawn at owner request",
            len(catalog) - len(kept_catalog),
        )
        catalog = kept_catalog

    if args.only:
        wanted = set(args.only)
        catalog = [e for e in catalog if e["full_name"] in wanted]
        missing = wanted - {e["full_name"] for e in catalog}
        for name in sorted(missing):
            LOGGER.warning("%s is not in the catalogue; skipping", name)
        if not catalog:
            LOGGER.error("none of --only matched the catalogue")
            return 2

    state: dict[str, Any] = read_json(args.state, default={}) or {}
    findings_doc = read_json(args.findings, default=None) or {
        "schema": 1,
        "repos": {},
    }
    repos: dict[str, Any] = findings_doc.setdefault("repos", {})

    def checkpoint() -> None:
        """Persist progress mid-slice.

        A long crawl that only writes at the end is indistinguishable from a
        hung one, and loses everything if the runner is killed.
        """
        findings_doc["schema"] = 1
        findings_doc["updated_utc"] = utc_now_iso()
        findings_doc["rules_hash"] = rhash
        findings_doc["core_version"] = current_version
        write_json(args.findings, findings_doc)
        write_json(args.state, state)

    retired = prune_retired_findings(repos, {rule.id for rule in active})
    if retired:
        LOGGER.info("dropped %d finding(s) whose rule has retired", retired)
        checkpoint()

    if prune_excluded(repos, state, exclusion):
        checkpoint()

    pending = select_slice(
        catalog,
        state,
        limit=args.limit,
        current_rules_hash=rhash,
        force=args.force or bool(args.only),
    )
    todo = pending[: args.limit]
    LOGGER.info(
        "%d/%d repositories need a scan; this slice takes %d, %d download(s) at a time%s",
        len(pending),
        len(catalog),
        len(todo),
        args.workers,
        "" if args.no_tarball_cache else f", tag tarballs cached under {args.tarball_cache or TARBALL_CACHE_DIR}",
    )
    if not todo:
        # Not a reason to return: the upstream facts below age out on their own
        # clock, and a quiet day is exactly when there is room to refresh them.
        LOGGER.info("nothing to scan -- every repository is up to date")

    started = time.time()
    counters = {
        "scanned": 0,
        "unreachable": 0,
        "no_custom_components": 0,
        "error": 0,
        "with_findings": 0,
        "findings": 0,
        "skipped_minified": 0,
        "skipped_vendor": 0,
    }
    stopped_early = False

    cache_dir = None if args.no_tarball_cache else (args.tarball_cache or TARBALL_CACHE_DIR)
    if cache_dir is not None:
        # CI keeps no cache, so this only bites on a maintainer's machine --
        # exactly where the copies the owner asked to have deleted live.
        purged_cache = purge_cached_tarballs(cache_dir, exclusion.names())
        if purged_cache:
            LOGGER.info(
                "deleted %d cached tarball(s) for withdrawn repositories", purged_cache
            )
    downloads = prefetch(todo, workers=args.workers, cache_dir=cache_dir)
    # Closing the generator is what cancels the queued downloads. Breaking out
    # of the loop alone would leave it referenced here and the pool running,
    # so a rate limit would keep issuing requests on the way out.
    for index, (entry, fetched) in enumerate(downloads, start=1):
        full_name = entry["full_name"]
        try:
            record, findings = scan_repo(entry, active, fetched)
        except RateLimited as err:
            LOGGER.warning("rate limited (%s) -- ending slice cleanly at %d/%d", err, index - 1, len(todo))
            stopped_early = True
            break
        except KeyboardInterrupt:
            LOGGER.warning("interrupted -- committing state")
            stopped_early = True
            break

        counters[record["status"]] = counters.get(record["status"], 0) + 1
        if findings:
            counters["with_findings"] += 1
            counters["findings"] += len(findings)
        counters["skipped_minified"] += record.get("skipped_minified", 0)
        counters["skipped_vendor"] += record.get("skipped_vendor", 0)

        if "release_scan" in record:
            record["release_scan"]["rules_hash"] = rhash
        previous = repos.get(full_name)
        if (
            previous
            and previous.get("upstream")
            and upstream_still_applies(
                previous["upstream"], record["findings"], rules_by_id
            )
        ):
            # The upstream report is about the deprecation, not about when we
            # last looked. An engine bump requeues every repository, and the
            # search API allows 30 lookups a minute, so discarding a fact that
            # is still true would empty the board's "already reported" column
            # for a week.
            record["upstream"] = previous["upstream"]
        repos[full_name] = record
        state[full_name] = {
            "last_version_scanned": entry.get("last_version") or "",
            "last_scanned_release_tag": record["ref"],
            "last_scanned_utc": record["scanned_utc"],
            "status": record["status"],
            "findings_hash": findings_hash(record["findings"]),
            "rules_hash": rhash,
        }

        LOGGER.info(
            "[%d/%d] %-52s %-20s %2d finding(s)%s",
            index,
            len(todo),
            full_name[:52],
            record["status"],
            len(record["findings"]),
            f"  {record['ref']}" if record["ref"] else "",
        )
        if index % 25 == 0:
            checkpoint()
        if args.sleep:
            time.sleep(args.sleep)

    downloads.close()
    checkpoint()

    if not args.no_upstream:
        # A repository delisted from HACS keeps its findings and stays in the
        # index, so it keeps its upstream fact too. --only is for looking at
        # one repository; it should not spend the run's lookups elsewhere.
        wanted = set(args.only or ())
        known = {n: r for n, r in repos.items() if not wanted or n in wanted}
        looked_up = annotate(
            known,
            rules_by_id,
            # The floor, not dev: a title naming the release in RC is about a
            # removal nobody has run into yet, same as the rules are.
            current_version=floor,
            # One flag for the whole run, but a lookup costs a two second wait
            # and a scan of 4000 repositories fits in the job while 4000
            # lookups would sleep out its timeout on their own.
            limit=min(args.limit, LOOKUP_LIMIT),
            # Naming a repository is asking about that repository. A fact that
            # is merely young is not a reason to answer nothing.
            max_age_days=0 if wanted else FACT_MAX_AGE_DAYS,
            checkpoint=checkpoint,
        )
        if looked_up:
            LOGGER.info("looked up upstream issues for %d repo(s)", looked_up)
        # A run that asked about nothing can still have dropped facts a rule no
        # longer covers, and those are only in memory until this.
        checkpoint()

    LOGGER.info(
        "slice done in %.0fs: %s | state has %d repos, findings file has %d repos%s",
        time.time() - started,
        ", ".join(f"{k}={v}" for k, v in counters.items() if v),
        len(state),
        len(repos),
        " (ENDED EARLY)" if stopped_early else "",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
