"""Runs the rule matchers over installed integrations' own source.

Blocking I/O, so call from an executor. This is what gives forked, renamed and
non-HACS integrations a real verdict instead of "not in the index".

Problems are counted, never raised. A domain whose files cannot be parsed comes
back ``unknown`` with a reason, and a truncated scan never reads as ``clean``:
a scan that checked nothing has proven nothing.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import posixpath
import tarfile
import zlib
from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

from .discovery import (
    IGNORED_DIRECTORIES,
    discover_card_inventory,
    discover_yaml_inventory,
    read_component_manifest,
)
from .rules_engine import (
    ENGINE_VERSION,
    JS_SUFFIXES,
    MAX_SOURCEMAP_BYTES,
    ScanStats,
    apply_minified_js_fallback,
    decode_inline_sourcemap,
    dedupe_js_findings,
    extract_sourcemap_data,
    has_verified_plugin_source,
    iter_tarball_javascript,
    load_rules,
    looks_minified_js,
    match_js_source,
    match_yaml_source,
    scan_sources,
    short_sha256,
    sourcemap_comment_target,
    tree_digest,
)

#: Strict upper bound for in-memory .js.gz decompression and .js.map reads.
MAX_DECOMPRESSED_BYTES = MAX_SOURCEMAP_BYTES

#: Matches the crawler's VENDOR_MARKERS so both sides judge the same files.
UNSCANNED_DIRECTORIES = IGNORED_DIRECTORIES | frozenset(
    {"site-packages", "node_modules", "vendor"}
)


def rules_fingerprint(rules_payload: list[dict[str, Any]], current_version: str) -> str:
    """Cache key covering everything that can change a scan's outcome.

    A rules update, an engine change or a Home Assistant upgrade all invalidate
    it, so a cached result can never outlive the rules that produced it.
    """
    digest = hashlib.sha256()
    digest.update(f"engine={ENGINE_VERSION};current={current_version};".encode())
    # The public index updates these counts as repositories are rescanned.
    # They never affect which findings the local scanner returns.
    rules = [
        {key: value for key, value in rule.items() if key not in ("hits", "repos_hit")}
        for rule in rules_payload
    ]
    digest.update(json.dumps(rules, sort_keys=True, default=str).encode())
    return digest.hexdigest()[:16]


def _walk(directory: str, wanted: Callable[[str], bool]) -> tuple[list[tuple[str, str]], int]:
    """Every file ``wanted`` accepts, as ``(absolute, relative)``, plus a count
    of directories the walk could not enter.

    Symlinked subdirectories are skipped so a link pointing back up the tree
    cannot loop the scan.
    """
    files: list[tuple[str, str]] = []
    unreadable_dirs = 0

    def _on_error(_err: OSError) -> None:
        nonlocal unreadable_dirs
        unreadable_dirs += 1

    for root, dirnames, filenames in os.walk(
        directory, onerror=_on_error, followlinks=False
    ):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in UNSCANNED_DIRECTORIES
            and not d.startswith(".")
            and not os.path.islink(os.path.join(root, d))
        )
        relative_root = os.path.relpath(root, directory)
        for name in sorted(filenames):
            if not wanted(name):
                continue
            relative = name if relative_root == "." else os.path.join(relative_root, name)
            files.append(
                (os.path.join(root, name), relative.replace(os.sep, "/"))
            )
    return files, unreadable_dirs


def _is_python(name: str) -> bool:
    return name.endswith(".py")


def _is_card_source(name: str) -> bool:
    # A .d.ts declares the API rather than calling it, so it can only produce
    # a finding nobody can act on.
    lower_name = name.lower()
    source = lower_name.removesuffix(".gz")
    return source.endswith(JS_SUFFIXES) and not source.endswith(".d.ts")


def _signature(
    files: list[tuple[str, str]],
    unreadable_dirs: int,
    fingerprint: str,
    max_files: int,
    max_bytes: int,
) -> tuple[Any, ...]:
    """What a cached result stays valid for: the same files, rules and caps."""
    stamps = []
    for absolute, relative in files:
        try:
            stat = os.stat(absolute)
        except OSError:
            stamps.append((absolute, relative, None))
            continue
        # Aggregate size and newest mtime miss same-size edits to older files
        # and renames. Paths also matter because findings contain file names.
        stamps.append(
            (absolute, relative, stat.st_mtime_ns, stat.st_ctime_ns,
             stat.st_size, stat.st_mode, stat.st_ino)
        )
    return (
        tuple(stamps),
        unreadable_dirs,
        fingerprint,
        max_files,
        max_bytes,
    )


def _content_digest(
    files: list[tuple[str, str]],
    *,
    scope: str = "",
    max_files: int,
    max_bytes: int,
) -> str | None:
    """Compute a deterministic tree digest over files within scan limits."""
    entries: list[tuple[str, str]] = [("__scope__", scope)] if scope else []
    cap = max(max_bytes, 1_000_000)
    for position, (absolute, relative) in enumerate(files):
        if position >= max_files:
            break
        try:
            with open(absolute, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if size > cap:
                    entries.append((relative, f"oversized:{size}"))
                    continue
                digest = hashlib.sha256()
                read_bytes = 0
                while chunk := handle.read(65536):
                    read_bytes += len(chunk)
                    if read_bytes > cap:
                        entries.append((relative, f"oversized:{read_bytes}"))
                        break
                    digest.update(chunk)
                else:
                    entries.append((relative, digest.hexdigest()[:16]))
        except OSError:
            return None
    return tree_digest(entries)


def _cached(
    cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] | None,
    key: str,
    signature: tuple[Any, ...],
    compute: Callable[[], dict[str, Any]],
    *,
    content_sig_files: list[tuple[str, str]] | None = None,
    content_scope: str = "",
    max_files: int = 0,
    max_bytes: int = 0,
) -> tuple[dict[str, Any], bool]:
    """Reuse the stored result while its metadata or content hash holds."""
    if cache is not None and key in cache:
        cached_sig, cached_res = cache[key]
        if cached_sig == signature:
            result = dict(cached_res)
            result.pop("_content_hash", None)
            result["cached"] = True
            return result, True
        expected_hash = cached_res.get("_content_hash")
        if (
            isinstance(expected_hash, str)
            and expected_hash
            and content_sig_files is not None
            and isinstance(cached_sig, tuple)
            and len(cached_sig) >= 5
            and cached_sig[1:] == signature[1:]
        ):
            actual_hash = _content_digest(
                content_sig_files,
                scope=content_scope,
                max_files=max_files,
                max_bytes=max_bytes,
            )
            if actual_hash == expected_hash:
                stored = dict(cached_res)
                cache[key] = (signature, stored)
                result = dict(stored)
                result.pop("_content_hash", None)
                result["cached"] = True
                return result, True

    result = compute()
    if cache is not None:
        # Read failures can recover without a metadata change. Retry rather
        # than persisting a partial result under an otherwise valid signature.
        if result.get("unparsed_files") or result.get("unreadable_directories"):
            cache.pop(key, None)
        else:
            stored = dict(result)
            if content_sig_files is not None:
                content_hash = _content_digest(
                    content_sig_files,
                    scope=content_scope,
                    max_files=max_files,
                    max_bytes=max_bytes,
                )
                if content_hash:
                    stored["_content_hash"] = content_hash
            cache[key] = (signature, stored)
    return result, False


def _record_size_skip(counts: dict[str, Any], relative: str, size: int) -> None:
    counts["file_size_skips"] += 1
    if size > int(counts.get("largest_skipped_bytes") or 0):
        counts["largest_skipped_file"] = relative.replace("\\", "/")
        counts["largest_skipped_bytes"] = size


def _read_files(
    files: list[tuple[str, str]],
    *,
    max_files: int,
    max_bytes: int,
    counts: dict[str, Any],
) -> Iterator[tuple[str, bytes]]:
    """Yield ``(relative, raw bytes)`` for every file inside the caps.

    Count the two limits separately so a user can tell which one was reached.
    A truncated scan is never allowed to read as a clean one, so the caller
    turns those counts into a verdict.
    """
    for position, (absolute, relative) in enumerate(files):
        if position >= max_files:
            counts["file_count_skips"] += len(files) - position
            return
        try:
            with open(absolute, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if size > max_bytes:
                    _record_size_skip(counts, relative, size)
                    continue
                raw = handle.read(max_bytes + 1)
        except OSError:
            counts["unreadable"] += 1
            continue
        if len(raw) > max_bytes:
            _record_size_skip(counts, relative, len(raw))
            continue
        # Outside the try: an OSError raised downstream is not a read failure.
        yield relative, raw


def _scan_domain(
    directory_name: str,
    files: list[tuple[str, str]],
    unreadable_dirs: int,
    rules: list[Any],
    *,
    max_files: int,
    max_bytes: int,
    manifest_sources: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    """Run the matchers over one component directory. Never raises.

    ``directory_name`` is the on-disk name, used in finding paths. The caller
    keys the result by the manifest domain, which can differ in a fork.
    """
    stats = ScanStats()
    counts: dict[str, Any] = {"file_count_skips": 0, "file_size_skips": 0, "unreadable": 0}

    sources = (
        (f"custom_components/{directory_name}/{relative}", source)
        for relative, source in _read_files(
            files, max_files=max_files, max_bytes=max_bytes, counts=counts
        )
    )
    findings = [
        finding.to_dict()
        for finding in scan_sources(
            sources, (), rules, stats, manifest_sources=manifest_sources
        )
    ]

    skipped_files = counts["file_count_skips"] + counts["file_size_skips"]
    unparsed = len(stats.syntax_errors) + counts["unreadable"]
    reason = ""
    if findings:
        status = "affected"
    elif not rules:
        # Nothing to look for means nothing was proven, so a degraded index
        # can never launder an installation as clean.
        status = "unknown"
        reason = "the index shipped no matchable rules"
    elif unreadable_dirs:
        status = "unknown"
        reason = "directory could not be fully read"
    elif unparsed:
        status = "unknown"
        reason = (
            f"{unparsed} of {len(files)} Python file(s) could not be parsed"
        )
    elif skipped_files:
        status = "unknown"
        reason = (
            f"scan truncated: {skipped_files} of {len(files)} Python file(s) "
            "skipped by the scan limits"
        )
    elif stats.files_scanned == 0:
        status = "unknown"
        reason = "no Python source files found"
    else:
        status = "clean"

    return {
        "status": status,
        "reason": reason,
        "findings": findings,
        "files_scanned": stats.files_scanned,
        "unparsed_files": unparsed,
        "unreadable_directories": unreadable_dirs,
        "skipped_files": skipped_files,
        "file_count_skips": counts["file_count_skips"],
        "file_size_skips": counts["file_size_skips"],
        "source_files": len(files),
        "cached": False,
        **(
            {
                "largest_skipped_file": counts["largest_skipped_file"],
                "largest_skipped_bytes": counts["largest_skipped_bytes"],
            }
            if counts["file_size_skips"] and counts.get("largest_skipped_file")
            else {}
        ),
    }


def scan_installed(
    custom_components_dir: str,
    rules_payload: list[dict[str, Any]],
    *,
    current_version: str,
    max_files: int = 2000,
    max_bytes: int = 5_000_000,
    cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Scan every installed integration's source against the index rules.

    Results are keyed by manifest domain, so a fork with a renamed directory
    still lines up with discovery and the index. Rules are applied regardless
    of tense; build_report levels them against the running version, since a
    deadline that has already passed is the most urgent thing to report.

    A symlinked component directory is followed (the dev-checkout pattern),
    its symlinked subdirectories are not. ``cache`` maps domain to
    (signature, result), keyed on each file's path and metadata plus the rules
    fingerprint, so a refresh re-parses only what changed.
    """
    fingerprint = rules_fingerprint(rules_payload, current_version)
    rules = [
        rule for rule in load_rules(rules_payload)
        if rule.matchable and rule.match.get("type") not in ("js", "yaml")
    ]

    domains: dict[str, dict[str, Any]] = {}
    versions: dict[str, str] = {}
    totals = {"files_scanned": 0, "unparsed_files": 0, "skipped_files": 0}
    cached_domains = 0

    discovery_incomplete = False
    try:
        entries = sorted(os.scandir(custom_components_dir), key=lambda e: e.name)
    except FileNotFoundError:
        entries = []
    except OSError:
        entries = []
        discovery_incomplete = True

    for entry in entries:
        try:
            if (
                not entry.is_dir()
                or entry.name in IGNORED_DIRECTORIES
                or entry.name.startswith(".")
            ):
                continue
        except OSError:
            discovery_incomplete = True
            continue

        domain, version, manifest_text = read_component_manifest(entry.path, entry.name)
        files, unreadable_dirs = _walk(entry.path, _is_python)
        sig_files = list(files)
        manifest_sources: tuple[tuple[str, str], ...] = ()
        if manifest_text is not None:
            sig_files.append((os.path.join(entry.path, "manifest.json"), "manifest.json"))
            manifest_sources = (
                (f"custom_components/{entry.name}/manifest.json", manifest_text),
            )
        result, was_cached = _cached(
            cache,
            domain,
            _signature(sig_files, unreadable_dirs, fingerprint, max_files, max_bytes),
            partial(
                _scan_domain,
                entry.name,
                files,
                unreadable_dirs,
                rules,
                max_files=max_files,
                max_bytes=max_bytes,
                manifest_sources=manifest_sources,
            ),
            content_sig_files=sig_files,
            content_scope=entry.name,
            max_files=max_files,
            max_bytes=max_bytes,
        )
        cached_domains += was_cached

        domains[domain] = result
        versions[domain] = version
        totals["files_scanned"] += result["files_scanned"]
        totals["unparsed_files"] += result["unparsed_files"]
        totals["skipped_files"] += result["skipped_files"]

    return {
        "domains": domains,
        "manifest_versions": versions,
        "discovery_incomplete": discovery_incomplete,
        "files_scanned": totals["files_scanned"],
        "unparsed_files": totals["unparsed_files"],
        "skipped_files": totals["skipped_files"],
        "cached_domains": cached_domains,
        "rules_matchable": len(rules),
        # Which rules this engine could actually run. A "clean" verdict only
        # speaks for these; report.py keeps an index finding whose rule is not
        # in here, which is what happens when the index ships a matcher type
        # this vendored engine predates.
        "rule_ids": sorted(rule.id for rule in rules),
        "rules_fingerprint": fingerprint,
        "engine_version": ENGINE_VERSION,
    }


def _is_minified_safe(rule: Any) -> bool:
    """True when a rule can run reliably on minified JS bundles."""
    if getattr(rule, "minified_safe", False):
        return True
    match = getattr(rule, "match", None)
    return isinstance(match, dict) and bool(match.get("minified_safe"))


def _companion_map_path(absolute_path: str) -> str | None:
    """Return an existing ``.map`` companion path for a JS or gzipped JS file."""
    candidates = (
        [f"{absolute_path[:-3]}.map", f"{absolute_path}.map"]
        if absolute_path.lower().endswith(".gz")
        else [f"{absolute_path}.map"]
    )
    for candidate in candidates:
        try:
            if os.path.isfile(candidate):
                return candidate
        except OSError:
            continue
    return None


def _card_signature_files(files: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Include companion and sibling ``.map`` files in the cache signature."""
    entries = list(files)
    seen = {absolute for absolute, _ in files}
    dirs_checked: set[str] = set()
    for absolute, relative in files:
        if map_path := _companion_map_path(absolute):
            if map_path not in seen:
                seen.add(map_path)
                entries.append((map_path, f"{relative}.map"))
        parent = os.path.dirname(absolute)
        if parent and parent not in dirs_checked:
            dirs_checked.add(parent)
            try:
                for name in sorted(os.listdir(parent)):
                    if not name.lower().endswith(".map"):
                        continue
                    candidate = os.path.join(parent, name)
                    if candidate not in seen and os.path.isfile(candidate):
                        seen.add(candidate)
                        rel_dir = posixpath.dirname(relative)
                        rel_map = f"{rel_dir}/{name}" if rel_dir else name
                        entries.append((candidate, rel_map))
            except OSError:
                continue
    return entries


def _decode_card_payload(
    raw: bytes, *, compressed: bool, max_decompressed: int = MAX_DECOMPRESSED_BYTES
) -> tuple[bytes | None, str | None, str]:
    """Decompress optional gzip and decode UTF-8 strictly, returning ``(bytes, text, error_kind)``."""
    payload = raw
    if compressed:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                payload = gz.read(max_decompressed + 1)
        except (gzip.BadGzipFile, EOFError, OSError, zlib.error):
            return None, None, "unreadable"
        if len(payload) > max_decompressed:
            return None, None, "compressed_cap"
    try:
        return payload, payload.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, None, "unreadable"


def _decode_card_bytes(
    raw: bytes, *, compressed: bool, max_decompressed: int = MAX_DECOMPRESSED_BYTES
) -> tuple[str | None, str]:
    """Decompress optional gzip and decode UTF-8 strictly.

    Returns ``(text, error_kind)`` where ``error_kind`` is ``""``,
    ``"compressed_cap"``, or ``"unreadable"``.
    """
    _payload, text, error_kind = _decode_card_payload(
        raw, compressed=compressed, max_decompressed=max_decompressed
    )
    return text, error_kind


def _read_sourcemap_sources(
    map_path: str, max_bytes: int = MAX_DECOMPRESSED_BYTES
) -> tuple[list[tuple[str, str]], bool]:
    """Read ``sourcesContent`` entries from a ``.js.map`` within ``max_bytes``.

    Returns ``(extracted_sources, fully_covered)``.
    """
    try:
        with open(map_path, "rb") as handle:
            if os.fstat(handle.fileno()).st_size > max_bytes:
                return [], False
            raw = handle.read(max_bytes + 1)
    except OSError:
        return [], False
    return extract_sourcemap_data(
        raw, max_bytes=max_bytes, excluded_dirs=UNSCANNED_DIRECTORIES
    )


def _sourcemap_from_comment(
    text: str,
    abs_path: str,
    card_root: str,
    max_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> tuple[list[tuple[str, str]], bool]:
    """Resolve inline data-URI or safe relative ``sourceMappingURL`` comments."""
    target = sourcemap_comment_target(text)
    if not target:
        return [], False
    if target.startswith("data:") and ";base64," in target:
        return decode_inline_sourcemap(
            target, max_bytes=max_bytes, excluded_dirs=UNSCANNED_DIRECTORIES
        )
    if "://" in target or target.startswith("/") or not abs_path or not card_root:
        return [], False
    rel_target = target.split("?", 1)[0].split("#", 1)[0]
    if not rel_target or rel_target.startswith("/"):
        return [], False
    candidate = os.path.normpath(os.path.join(os.path.dirname(abs_path), rel_target))
    try:
        root_real = os.path.realpath(card_root)
        cand_real = os.path.realpath(candidate)
        if not cand_real.startswith(root_real + os.sep):
            return [], False
        if not os.path.isfile(cand_real):
            return [], False
    except OSError:
        return [], False
    return _read_sourcemap_sources(cand_real, max_bytes)


def _scan_card(
    card_name: str,
    files: list[tuple[str, str]],
    unreadable_dirs: int,
    rules: list[Any],
    *,
    max_files: int,
    max_bytes: int,
    root_prefix: str | None = None,
) -> dict[str, Any]:
    """Run the js matchers over one installed card. Never raises.

    Supports UTF-8 strict decoding, gzip-compressed bundles up to a 4 MB
    decompressed cap, ``.js.map`` ``sourcesContent`` recovery, and
    ``minified_safe`` rules on minified bundles without marking minified-only
    bundles clean.
    """
    stats = ScanStats()
    findings: list[Any] = []
    counts: dict[str, Any] = {"file_count_skips": 0, "file_size_skips": 0, "unreadable": 0}
    skipped_minified = 0
    skipped_compressed = 0
    prefix = root_prefix or f"www/community/{card_name}"
    abs_by_rel = {relative: absolute for absolute, relative in files}
    minified_safe_rules = [rule for rule in rules if _is_minified_safe(rule)]
    card_hashes: dict[str, tuple[int, str]] = {}
    exact_rel_hashes: dict[str, str] = {}
    minified_hashes: dict[str, tuple[int, str]] = {}
    minified_file_counts: dict[str, int] = {}
    minified_plain_bases: set[str] = set()
    file_hash_conflict = False

    for relative, raw in _read_files(
        files, max_files=max_files, max_bytes=max_bytes, counts=counts
    ):
        lower_rel = relative.lower()
        is_gz = lower_rel.endswith(".gz")
        inner_rel = relative[:-3] if is_gz else relative
        lower_inner_rel = inner_rel.lower()
        scan_path = f"{prefix}/{inner_rel}"
        payload_bytes, text, decode_err = _decode_card_payload(
            raw, compressed=is_gz, max_decompressed=MAX_DECOMPRESSED_BYTES
        )
        if decode_err == "compressed_cap":
            skipped_compressed += 1
            continue
        if decode_err == "unreadable" or text is None:
            counts["unreadable"] += 1
            continue
        file_digest: str | None = None
        base = ""
        depth = 0
        if payload_bytes is not None and lower_inner_rel.endswith((".js", ".mjs", ".cjs")):
            base = lower_inner_rel.rsplit("/", 1)[-1]
            depth = lower_inner_rel.count("/")
            file_digest = short_sha256(payload_bytes)
            prev_exact = exact_rel_hashes.get(lower_inner_rel)
            if prev_exact is not None and prev_exact != file_digest:
                file_hash_conflict = True
            else:
                exact_rel_hashes[lower_inner_rel] = file_digest
            prev = card_hashes.get(base)
            if prev is None or depth < prev[0]:
                card_hashes[base] = (depth, file_digest)

        if not looks_minified_js(scan_path, text):
            findings.extend(match_js_source(scan_path, text, rules, stats))
            continue

        abs_path = abs_by_rel.get(relative, "")
        map_path = _companion_map_path(abs_path)
        if map_path:
            extracted, map_complete = _read_sourcemap_sources(
                map_path, MAX_DECOMPRESSED_BYTES
            )
        else:
            card_root = (
                abs_path[: -len(relative)].rstrip("/\\")
                if abs_path.replace("\\", "/").endswith(relative) and len(abs_path) > len(relative)
                else os.path.dirname(abs_path)
            )
            extracted, map_complete = _sourcemap_from_comment(
                text, abs_path, card_root, MAX_DECOMPRESSED_BYTES
            )
        bundle_verified = False
        if extracted:
            bundle_verified = map_complete
            for src_rel, src_text in extracted:
                src_scan_path = f"{prefix}/{src_rel}"
                if looks_minified_js(src_scan_path, src_text):
                    bundle_verified = False
                    if minified_safe_rules:
                        findings.extend(
                            match_js_source(src_scan_path, src_text, minified_safe_rules, None)
                        )
                else:
                    findings.extend(match_js_source(src_scan_path, src_text, rules, stats))
        if not bundle_verified:
            skipped_minified += 1
            if file_digest is not None:
                if not is_gz:
                    minified_plain_bases.add(base)
                minified_file_counts[base] = minified_file_counts.get(base, 0) + 1
                prev_min = minified_hashes.get(base)
                if prev_min is None or depth < prev_min[0]:
                    minified_hashes[base] = (depth, file_digest)
                elif depth == prev_min[0] and prev_min[1] != file_digest:
                    file_hash_conflict = True
            if minified_safe_rules:
                findings.extend(
                    match_js_source(scan_path, text, minified_safe_rules, None)
                )

    findings = [finding.to_dict() for finding in dedupe_js_findings(findings)]
    skipped_files = counts["file_count_skips"] + counts["file_size_skips"]
    unparsed = len(stats.syntax_errors) + counts["unreadable"]
    reason = ""
    if findings:
        status = "affected"
    elif not rules:
        status = "unknown"
        reason = "the index shipped no card rules"
    elif skipped_minified and not (
        stats.files_scanned or skipped_files or unparsed or unreadable_dirs or skipped_compressed
    ):
        status = "unknown"
        reason = (
            f"only minified bundles installed ({skipped_minified} skipped); "
            "installed files were not verified"
        )
    elif unreadable_dirs:
        status = "unknown"
        reason = "directory could not be fully read"
    elif unparsed:
        status = "unknown"
        reason = f"{unparsed} of {len(files)} card file(s) could not be read"
    elif skipped_minified or skipped_compressed or skipped_files:
        status = "unknown"
        skipped = []
        if skipped_minified:
            skipped.append(f"{skipped_minified} minified")
        if skipped_compressed:
            skipped.append(f"{skipped_compressed} compressed")
        if skipped_files:
            skipped.append(f"{skipped_files} over the scan limits")
        reason = (
            f"scan truncated: {' and '.join(skipped)} of {len(files)} "
            "card file(s) skipped"
        )
    elif stats.files_scanned == 0:
        status = "unknown"
        reason = "no card source files found"
    else:
        status = "clean"

    minified_gz_only = (
        sorted(
            fname
            for fname in sorted(minified_hashes)[:600]
            if fname not in minified_plain_bases
        )
        if minified_hashes
        else []
    )

    return {
        "status": status,
        "reason": reason,
        "findings": findings,
        "files_scanned": stats.files_scanned,
        "unparsed_files": unparsed,
        "unreadable_directories": unreadable_dirs,
        "skipped_files": skipped_files,
        "file_count_skips": counts["file_count_skips"],
        "file_size_skips": counts["file_size_skips"],
        "source_files": len(files),
        "skipped_minified": skipped_minified,
        "skipped_compressed": skipped_compressed,
        "cached": False,
        **(
            {
                "largest_skipped_file": counts["largest_skipped_file"],
                "largest_skipped_bytes": counts["largest_skipped_bytes"],
            }
            if counts["file_size_skips"] and counts.get("largest_skipped_file")
            else {}
        ),
        **(
            {"file_hash_conflict": True}
            if file_hash_conflict
            else {}
        ),
        **(
            {
                "file_hashes": {
                    fname: digest for fname, (_, digest) in sorted(card_hashes.items())[:600]
                }
            }
            if card_hashes
            else {}
        ),
        **(
            {
                "minified_file_hashes": {
                    fname: digest for fname, (_, digest) in sorted(minified_hashes.items())[:600]
                },
                "minified_file_counts": {
                    fname: minified_file_counts[fname]
                    for fname in sorted(minified_hashes)[:600]
                    if fname in minified_file_counts
                },
                **(
                    {"minified_gz_only": minified_gz_only}
                    if minified_gz_only
                    else {}
                ),
            }
            if minified_hashes
            else {}
        ),
    }


def scan_cards(
    community_dir: str,
    rules_payload: list[dict[str, Any]],
    *,
    current_version: str,
    max_files: int = 600,
    max_bytes: int = 5_000_000,
    cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] | None = None,
    www_dir: str | None = None,
    lovelace_resources_path: str | None = None,
) -> dict[str, Any]:
    """Scan installed Lovelace cards under ``www/community`` and optional ``www/``
    / ``.storage/lovelace_resources``.
    """
    fingerprint = rules_fingerprint(rules_payload, current_version)
    rules = [
        rule
        for rule in load_rules(rules_payload)
        if rule.matchable and rule.match.get("type") == "js"
    ]

    cards: dict[str, dict[str, Any]] = {}
    totals = {
        "files_scanned": 0,
        "unparsed_files": 0,
        "skipped_files": 0,
        "skipped_minified": 0,
        "skipped_compressed": 0,
    }
    cached_cards = 0
    hacstags: dict[str, str] = {}

    if www_dir is None and lovelace_resources_path is None:
        discovery_incomplete = False
        try:
            entries = sorted(os.scandir(community_dir), key=lambda e: e.name)
        except FileNotFoundError:
            entries = []
        except OSError:
            entries = []
            discovery_incomplete = True

        card_targets: list[tuple[str, str, bool, str]] = []
        for entry in entries:
            try:
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
            except OSError:
                discovery_incomplete = True
                continue
            card_targets.append(
                (entry.name, entry.path, False, f"www/community/{entry.name}")
            )
    else:
        inventory = discover_card_inventory(
            community_dir,
            www_dir=www_dir,
            lovelace_resources_path=lovelace_resources_path,
        )
        discovery_incomplete = bool(inventory["discovery_incomplete"])
        hacstags = dict(inventory["hacstags"])
        card_targets = []
        for name in inventory["cards"]:
            loc = inventory["locations"].get(name)
            if loc is None:
                card_targets.append((name, "", False, f"www/community/{name}"))
            else:
                card_targets.append(
                    (name, loc["path"], bool(loc["is_file"]), loc["root_prefix"])
                )

    for name, path, is_file, root_prefix in card_targets:
        if not path:
            files, unreadable_dirs = [], 0
        elif is_file:
            files = [(path, os.path.basename(path))] if _is_card_source(os.path.basename(path)) else []
            unreadable_dirs = 0
        else:
            files, unreadable_dirs = _walk(path, _is_card_source)

        sig_files = _card_signature_files(files)
        result, was_cached = _cached(
            cache,
            # Namespaced: the integration scan shares this cache, and a card
            # can be named after a domain.
            f"card:{name}",
            _signature(sig_files, unreadable_dirs, fingerprint, max_files, max_bytes),
            partial(
                _scan_card,
                name,
                files,
                unreadable_dirs,
                rules,
                max_files=max_files,
                max_bytes=max_bytes,
                root_prefix=root_prefix,
            ),
            content_sig_files=sig_files,
            content_scope=root_prefix,
            max_files=max_files,
            max_bytes=max_bytes,
        )
        cached_cards += was_cached

        cards[name] = result
        for key in totals:
            totals[key] += result.get(key, 0)

    return {
        "cards": cards,
        "discovery_incomplete": discovery_incomplete,
        **totals,
        "cached_cards": cached_cards,
        "rules_matchable": len(rules),
        "rule_ids": sorted(rule.id for rule in rules),
        "rules_fingerprint": fingerprint,
        "engine_version": ENGINE_VERSION,
        **({"hacstags": hacstags} if hacstags else {}),
    }


def scan_remote_card_tarball(
    card_name: str,
    body: bytes,
    rules_payload: list[dict[str, Any]],
    *,
    current_version: str,
    full_name: str,
    ref: str,
    max_members: int = 20_000,
) -> dict[str, Any]:
    """Scan a downloaded GitHub repository tarball for a minified-only card.

    Runs the same JS/sourcemap/minified_safe pipeline as the crawler without
    extracting anything to disk. Never marks a bundle-only repo as clean.
    """
    _ = current_version
    rules = [
        rule
        for rule in load_rules(rules_payload)
        if rule.matchable and rule.match.get("type") == "js"
    ]
    stats = ScanStats()
    skipped = {"skipped_minified": 0, "skipped_vendor": 0}
    js_telemetry: dict[str, Any] = {}
    ref_label = ref.removeprefix("refs/tags/")

    try:
        findings = scan_sources(
            (),
            iter_tarball_javascript(
                body,
                skipped,
                whole_repo=True,
                telemetry=js_telemetry,
                max_members=max_members,
                max_member_bytes=MAX_DECOMPRESSED_BYTES,
            ),
            rules,
            stats,
        )
        if js_telemetry.get("minified_fallback"):
            findings = apply_minified_js_fallback(
                findings, rules, js_telemetry["minified_fallback"]
            )
    except (tarfile.TarError, EOFError, OSError, zlib.error):
        return {
            "status": "unknown",
            "reason": f"Could not read GitHub source archive for {full_name}@{ref_label}",
            "findings": [],
            "files_scanned": 0,
            "unparsed_files": 0,
            "unreadable_directories": 0,
            "skipped_files": 0,
            "file_count_skips": 0,
            "file_size_skips": 0,
            "source_files": 0,
            "skipped_minified": 0,
            "skipped_compressed": 0,
            "cached": False,
            "verification_source": "github_archive",
            "remote_repo": full_name,
            "remote_ref": ref_label,
        }

    source_verified = has_verified_plugin_source(
        js_telemetry.get("unminified_paths", ()),
        js_telemetry.get("unverified_minified_paths", ()),
    )
    findings_dicts = [f.to_dict() for f in findings]
    reason = ""
    if findings_dicts:
        status = "affected"
    elif not rules:
        status = "unknown"
        reason = "the index shipped no card rules"
    elif source_verified and stats.files_scanned > 0:
        status = "clean"
    else:
        status = "unknown"
        reason = f"GitHub source archive for {full_name}@{ref_label} had only minified bundles"

    return {
        "status": status,
        "reason": reason,
        "findings": findings_dicts,
        "files_scanned": stats.files_scanned,
        "unparsed_files": len(stats.syntax_errors),
        "unreadable_directories": 0,
        "skipped_files": 0,
        "file_count_skips": 0,
        "file_size_skips": 0,
        "source_files": stats.files_scanned + skipped["skipped_minified"],
        "skipped_minified": 0 if (status == "clean" or source_verified) else skipped["skipped_minified"],
        "skipped_compressed": 0,
        "cached": False,
        "verification_source": "github_archive",
        "remote_repo": full_name,
        "remote_ref": ref_label,
        **(
            {"bundle_hashes": dict(js_telemetry["bundle_hashes"])}
            if js_telemetry.get("bundle_hashes")
            else {}
        ),
    }


def _scan_one_yaml(
    relative_path: str,
    absolute_path: str,
    rules: list[Any],
    *,
    max_bytes: int,
) -> dict[str, Any]:
    """Run ``yaml`` rules over one blueprint or config YAML file."""
    stats = ScanStats()
    counts: dict[str, Any] = {"file_count_skips": 0, "file_size_skips": 0, "unreadable": 0}
    findings: list[dict[str, Any]] = []
    for rel, raw in _read_files(
        [(absolute_path, relative_path)],
        max_files=1,
        max_bytes=max_bytes,
        counts=counts,
    ):
        findings.extend(
            finding.to_dict()
            for finding in match_yaml_source(rel, raw, rules, stats)
        )

    skipped_files = counts["file_count_skips"] + counts["file_size_skips"]
    unparsed = len(stats.syntax_errors) + counts["unreadable"]
    reason = ""
    if findings:
        status = "affected"
    elif not rules:
        status = "unknown"
        reason = "the index shipped no YAML or blueprint rules"
    elif unparsed:
        status = "unknown"
        reason = "YAML file could not be read as UTF-8"
    elif skipped_files:
        status = "unknown"
        reason = "YAML file exceeded the scan size limit"
    else:
        status = "clean"

    return {
        "status": status,
        "reason": reason,
        "findings": findings,
        "files_scanned": stats.files_scanned,
        "unparsed_files": unparsed,
        "unreadable_directories": 0,
        "skipped_files": skipped_files,
        "file_count_skips": counts["file_count_skips"],
        "file_size_skips": counts["file_size_skips"],
        "source_files": 1,
        "cached": False,
        **(
            {
                "largest_skipped_file": counts["largest_skipped_file"],
                "largest_skipped_bytes": counts["largest_skipped_bytes"],
            }
            if counts["file_size_skips"] and counts.get("largest_skipped_file")
            else {}
        ),
    }


def scan_yaml_files(
    config_dir: str,
    rules_payload: list[dict[str, Any]],
    *,
    current_version: str,
    max_files: int = 600,
    max_bytes: int = 5_000_000,
    cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Scan installed Blueprints and local HA YAML files against ``yaml`` rules."""
    fingerprint = rules_fingerprint(rules_payload, current_version)
    rules = [
        rule
        for rule in load_rules(rules_payload)
        if rule.matchable and rule.match.get("type") == "yaml"
    ]
    inventory = discover_yaml_inventory(config_dir)
    discovery_incomplete = bool(inventory["discovery_incomplete"])
    blueprints: dict[str, dict[str, Any]] = {}
    config_yaml: dict[str, dict[str, Any]] = {}
    totals = {"files_scanned": 0, "unparsed_files": 0, "skipped_files": 0}
    cached_items = 0

    for bucket_key, target_map, items in (
        ("blueprint", blueprints, inventory["blueprints"]),
        ("config", config_yaml, inventory["config_yaml"]),
    ):
        for position, item in enumerate(items):
            name = item["name"]
            if position >= max_files:
                result = {
                    "status": "unknown",
                    "reason": f"scan truncated: file-count limit ({max_files}) reached",
                    "findings": [],
                    "files_scanned": 0,
                    "unparsed_files": 0,
                    "unreadable_directories": 0,
                    "skipped_files": 1,
                    "file_count_skips": 1,
                    "file_size_skips": 0,
                    "source_files": 1,
                    "cached": False,
                }
            else:
                sig_files = [(item["path"], name)]
                result, was_cached = _cached(
                    cache,
                    f"{bucket_key}:{name}",
                    _signature(sig_files, 0, fingerprint, 1, max_bytes),
                    partial(
                        _scan_one_yaml,
                        name,
                        item["path"],
                        rules,
                        max_bytes=max_bytes,
                    ),
                    content_sig_files=sig_files,
                    content_scope=bucket_key,
                    max_files=1,
                    max_bytes=max_bytes,
                )
                cached_items += was_cached
            target_map[name] = result
            for key in totals:
                totals[key] += result.get(key, 0)

    return {
        "blueprints": blueprints,
        "config_yaml": config_yaml,
        "discovery_incomplete": discovery_incomplete,
        **totals,
        "cached_yaml": cached_items,
        "rules_matchable": len(rules),
        "rule_ids": sorted(rule.id for rule in rules),
        "rules_fingerprint": fingerprint,
        "engine_version": ENGINE_VERSION,
    }
