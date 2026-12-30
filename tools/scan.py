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
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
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
    MAX_SOURCEMAP_BYTES,
    VENDOR_MARKERS,
    Finding,
    Rule,
    ScanStats,
    apply_minified_js_fallback,
    component_path,
    has_verified_plugin_source,
    is_test_path,
    iter_tarball_javascript,
    load_rules,
    matchable_rules,
    scan_sources,
    short_sha256,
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

#: Archive selection changes invalidate crawler results independently of matchers.
SCAN_VERSION = 7
MAX_DECOMPRESSED_BYTES = MAX_SOURCEMAP_BYTES


def _is_test_path(relative: str) -> bool:
    return is_test_path(relative)


def _component_path(relative: str) -> str | None:
    return component_path(relative)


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


def iter_javascript(
    body: bytes,
    skipped: dict[str, int],
    *,
    whole_repo: bool,
    telemetry: dict[str, Any] | None = None,
) -> Iterator[tuple[str, str]]:
    """Yield ``(path, text)`` for every scannable JS/TS file in a repo tarball."""
    return iter_tarball_javascript(
        body,
        skipped,
        whole_repo=whole_repo,
        telemetry=telemetry,
        max_member_bytes=MAX_DECOMPRESSED_BYTES,
    )


def iter_yaml(body: bytes) -> Iterator[tuple[str, bytes]]:
    """Yield ``(relative_path, raw_bytes)`` for scannable YAML files in a tarball."""
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.size > MAX_DECOMPRESSED_BYTES:
                continue
            _, _, relative = member.name.partition("/")
            if not relative:
                continue
            norm = relative.replace("\\", "/").lstrip("/")
            low = norm.lower()
            if not low.endswith((".yaml", ".yml")):
                continue
            parts = norm.split("/")
            if any(part.startswith(".") or part in VENDOR_MARKERS for part in parts[:-1]):
                continue
            if _is_test_path(norm):
                continue
            basename = parts[-1].lower()
            if basename.startswith(".") or basename.startswith("secrets"):
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            yield norm, handle.read()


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
        blueprint = category == "blueprint"
        manifest_records = (
            [] if (plugin or blueprint) else list(_iter_component_manifest_records(body))
        )
        manifests = [(domain, version) for domain, version, _path, _text in manifest_records]
        manifest_sources = [(path, text) for _domain, _version, path, text in manifest_records]
        domains = sorted({domain for domain, _ in manifests})
        release_domain = manifests[0][0] if len(manifests) == 1 else ""
        js_telemetry: dict[str, Any] = {}
        findings = scan_sources(
            ()
            if (plugin or blueprint)
            else iter_component_python(body, python_coverage, release_domain=release_domain),
            ()
            if blueprint
            else iter_javascript(body, skipped, whole_repo=plugin, telemetry=js_telemetry),
            rules,
            stats,
            manifest_sources=manifest_sources,
            yaml_sources=iter_yaml(body) if blueprint else (),
        )
        if js_telemetry.get("minified_fallback"):
            findings = apply_minified_js_fallback(
                findings, rules, js_telemetry["minified_fallback"]
            )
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
    if plugin and js_telemetry.get("bundle_hashes"):
        record["file_hashes"] = dict(js_telemetry["bundle_hashes"])
    if plugin and skipped["skipped_minified"] > 0 and has_verified_plugin_source(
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


_JS_ASSET_SUFFIXES = (".js", ".mjs", ".cjs")
_GZ_JS_ASSET_SUFFIXES = (".js.gz", ".mjs.gz", ".cjs.gz")
_MAX_RELEASE_ASSET_BYTES = 10 * 1024 * 1024
_MAX_FALLBACK_ASSET_DOWNLOADS = 16
_MAX_CARD_HASH_ENTRIES = 600


def _safe_github_download_url(url: str) -> bool:
    if not isinstance(url, str) or len(url) > 1024:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() == "github.com"
        and not parsed.username
        and not parsed.password
        and "/releases/download/" in parsed.path
    )


def _fetch_release_asset_hashes(
    full_name: str,
    ref: str,
    *,
    token: str | None,
    status_out: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    """Return ``{basename: short_sha256}`` from GitHub release assets, or ``None`` if rate-limited."""
    if not token or not ref.startswith("refs/tags/"):
        return {}
    tag = urllib.parse.quote(ref.removeprefix("refs/tags/"), safe="")
    url = f"https://api.github.com/repos/{full_name}/releases/tags/{tag}"
    headers = {
        "User-Agent": "hass-breakage-radar/1.0.0",
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as err:
        err.close()
        if err.code in (403, 429):
            return None
        if err.code >= 500 and status_out is not None:
            status_out["transient_error"] = True
        return {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        if status_out is not None:
            status_out["transient_error"] = True
        return {}
    if not isinstance(payload, dict):
        return {}
    assets = payload.get("assets")
    if not isinstance(assets, list):
        return {}
    repo_base = full_name.rsplit("/", 1)[-1].lower()
    repo_tokens = tuple(
        tok
        for tok in (
            repo_base,
            repo_base.removeprefix("lovelace-"),
            repo_base.removeprefix("ha-"),
        )
        if tok
    )
    hashes: dict[str, str] = {}
    plain_candidates: list[tuple[str, bool, str]] = []
    gz_candidates: list[tuple[str, bool, str]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip().lower()
        is_plain = name.endswith(_JS_ASSET_SUFFIXES)
        is_gz = name.endswith(_GZ_JS_ASSET_SUFFIXES)
        if not is_plain and not is_gz:
            continue
        digest = str(asset.get("digest") or "").strip().lower()
        if is_plain and digest.startswith("sha256:"):
            hex_part = digest.removeprefix("sha256:")
            if len(hex_part) >= 16:
                hashes[name] = hex_part[:16]
                continue
        size = asset.get("size")
        if isinstance(size, int) and size > _MAX_RELEASE_ASSET_BYTES:
            continue
        dl_url = str(asset.get("browser_download_url") or "").strip()
        if not _safe_github_download_url(dl_url):
            continue
        inner_name = name.removesuffix(".gz")
        (plain_candidates if is_plain else gz_candidates).append((inner_name, is_gz, dl_url))

    def _candidate_rank(item: tuple[str, bool, str]) -> tuple[int, int, int, str]:
        inner_name, is_gz, _dl_url = item
        stem = inner_name.rsplit(".", 1)[0]
        is_root_bundle = stem in repo_tokens or any(tok in stem for tok in repo_tokens)
        return (1 if is_gz else 0, 0 if is_root_bundle else 1, len(inner_name), inner_name)

    downloads = 0
    for inner_name, is_gz, dl_url in sorted(plain_candidates + gz_candidates, key=_candidate_rank):
        if inner_name in hashes:
            continue
        if downloads >= _MAX_FALLBACK_ASSET_DOWNLOADS:
            break
        downloads += 1
        try:
            asset_req = urllib.request.Request(
                dl_url, headers={"User-Agent": "hass-breakage-radar/1.0.0"}
            )
            with urllib.request.urlopen(asset_req, timeout=15) as asset_resp:
                raw = asset_resp.read(_MAX_RELEASE_ASSET_BYTES + 1)
        except urllib.error.HTTPError as err:
            err.close()
            if err.code in (403, 429):
                return None
            if err.code >= 500 and status_out is not None:
                status_out["transient_error"] = True
            continue
        except (urllib.error.URLError, TimeoutError, OSError):
            if status_out is not None:
                status_out["transient_error"] = True
            continue
        if len(raw) > _MAX_RELEASE_ASSET_BYTES:
            continue
        data = raw
        if is_gz:
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                    data = gz.read(MAX_SOURCEMAP_BYTES + 1)
            except (gzip.BadGzipFile, EOFError, OSError, zlib.error):
                continue
            if len(data) > MAX_SOURCEMAP_BYTES:
                continue
        hashes[inner_name] = short_sha256(data)
    return dict(sorted(hashes.items())[:_MAX_CARD_HASH_ENTRIES])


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
    release_asset_budget_exhausted = False
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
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
            record.get("category") == "plugin"
            and record.get("status") == "scanned"
            and record.get("ref", "").startswith("refs/tags/")
        ):
            cached_assets = None
            asset_status: dict[str, Any] = {}
            if (
                previous
                and previous.get("release_asset_hashes_ref") == record["ref"]
                and isinstance(previous.get("release_asset_hashes"), dict)
                and previous.get("release_asset_hashes_v") == 3
            ):
                cached_assets = previous["release_asset_hashes"]
            elif not args.no_upstream and not release_asset_budget_exhausted:
                fetched_assets = _fetch_release_asset_hashes(
                    full_name, record["ref"], token=gh_token, status_out=asset_status
                )
                if fetched_assets is None:
                    release_asset_budget_exhausted = True
                else:
                    cached_assets = fetched_assets
            if cached_assets is not None:
                if not asset_status.get("transient_error"):
                    record["release_asset_hashes"] = cached_assets
                    record["release_asset_hashes_ref"] = record["ref"]
                    record["release_asset_hashes_v"] = 3
                merged = {**(record.get("file_hashes") or {}), **cached_assets}
                if merged:
                    record["file_hashes"] = dict(sorted(merged.items())[:_MAX_CARD_HASH_ENTRIES])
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
