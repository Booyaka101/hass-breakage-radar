"""Finds the custom integrations and Lovelace cards installed on this system.

Blocking I/O, so call from an executor. The domain a component declares in its
manifest is the key the scan, the index lookup and the report all join on; a
fork can have a directory name that differs from it, so it is resolved here
and nowhere else.
"""

from __future__ import annotations

import json
import os
import posixpath
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

IGNORED_DIRECTORIES = frozenset({"__pycache__", ".git", ".github"})
CARD_SOURCE_EXTENSIONS = (".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx")
CARD_VENDOR_DIRECTORIES = IGNORED_DIRECTORIES | frozenset(
    {"site-packages", "node_modules", "vendor"}
)
_LOVELACE_PREFIXES = (
    ("/hacsfiles/", "community"),
    ("/local/community/", "community"),
    ("/local/", "www"),
)


def discover_installed(custom_components_dir: str) -> dict[str, str]:
    """Return ``{domain: version}`` for every custom integration on disk.

    A component whose manifest is missing or malformed still counts as
    installed, with an empty version.
    """
    installed: dict[str, str] = {}
    try:
        entries = sorted(os.scandir(custom_components_dir), key=lambda e: e.name)
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
        return installed

    for entry in entries:
        try:
            if not entry.is_dir() or entry.name in IGNORED_DIRECTORIES:
                continue
            if entry.name.startswith("."):
                continue
        except OSError:
            continue

        domain, version = _manifest_identity(entry.path, entry.name)
        installed[domain] = version
    return installed


def _is_card_source_name(name: str) -> bool:
    """True for JS/TS/gzipped card bundles, excluding TypeScript declarations."""
    source = name.lower().removesuffix(".gz")
    return source.endswith(CARD_SOURCE_EXTENSIONS) and not source.endswith(".d.ts")


def _card_name_from_filename(filename: str) -> str:
    """Derive a stable card identifier from a standalone file name."""
    stem = filename[:-3] if filename.lower().endswith(".gz") else filename
    lower_stem = stem.lower()
    for ext in CARD_SOURCE_EXTENSIONS:
        if lower_stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    if stem.lower().endswith(".min") and len(stem) > 4:
        stem = stem[:-4]
    return stem or filename


def _safe_relative_url_path(raw_path: str) -> str:
    """Return a clean POSIX relative path or empty string if unsafe."""
    decoded = unquote(raw_path).replace("\\", "/").lstrip("/")
    if not decoded:
        return ""
    parts = [part for part in posixpath.normpath(decoded).split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return ""
    return "/".join(parts)


def read_lovelace_resources(resources_path: str) -> list[dict[str, str]]:
    """Parse ``.storage/lovelace_resources`` for local/HACS JS card entries.

    Extracts ``/hacsfiles/``, ``/local/community/``, and ``/local/`` URLs along
    with any ``?hacstag=`` version hint. Never raises on missing or malformed files.
    """
    try:
        with open(resources_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []

    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    items = data.get("items") if isinstance(data, dict) else payload.get("items")
    if not isinstance(items, list):
        return []

    parsed_items: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        res_type = str(item.get("type") or "").lower()
        if res_type == "css":
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        parts = urlsplit(url.strip())
        path = parts.path
        if path.lower().endswith(".css"):
            continue
        matched_kind = ""
        rel = ""
        for prefix, kind in _LOVELACE_PREFIXES:
            if path.startswith(prefix):
                matched_kind = kind
                rel = _safe_relative_url_path(path[len(prefix) :])
                break
        if not matched_kind or not rel:
            continue
        if not _is_card_source_name(posixpath.basename(rel)):
            continue
        first, _, rest = rel.partition("/")
        if first.startswith("."):
            continue
        card_name = first if rest else _card_name_from_filename(first)
        if not card_name:
            continue
        query = parse_qs(parts.query)
        hacstag = (query.get("hacstag") or [""])[0].strip()
        parsed_items.append(
            {
                "card_name": card_name,
                "kind": matched_kind,
                "relative_path": rel,
                "url": url.strip(),
                "hacstag": hacstag,
            }
        )
    return parsed_items


def read_installed_repositories(*storage_paths: str) -> dict[str, dict[str, str]]:
    """Parse Marketplace / HACS repository storage for installed Lovelace plugins.

    Accepts one or more storage paths (for example ``.storage/marketplace.repositories``
    and ``.storage/hacs.repositories``) in priority order. Maps lower-cased
    repository basename to ``{"full_name", "version", "installed_commit"}`` so
    ambiguous card names and remote source archives resolve to the exact repo
    and installed ref. Colliding installed basenames are omitted. Never raises.
    """
    by_name: dict[str, dict[str, str] | None] = {}
    for storage_path in storage_paths:
        if not storage_path:
            continue
        try:
            with open(storage_path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue

        if not isinstance(payload, dict):
            continue
        data = payload.get("data")
        if isinstance(data, dict):
            entries = list(data.values())
        elif isinstance(data, list):
            entries = data
        else:
            continue

        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("installed"):
                continue
            if str(entry.get("category") or "").lower() != "plugin":
                continue
            full_name = str(entry.get("full_name") or "").strip()
            if "/" not in full_name:
                continue
            basename = full_name.rsplit("/", 1)[-1].lower()
            if not basename:
                continue
            version = str(
                entry.get("version_installed") or entry.get("installed_version") or ""
            ).strip()
            installed_commit = str(entry.get("installed_commit") or "").strip()
            existing = by_name.get(basename)
            if basename in by_name:
                if existing is None or existing["full_name"].lower() != full_name.lower():
                    by_name[basename] = None
                elif not existing.get("version") and version:
                    existing["version"] = version
                if existing is not None and not existing.get("installed_commit") and installed_commit:
                    existing["installed_commit"] = installed_commit
                continue
            by_name[basename] = {
                "full_name": full_name,
                "version": version,
                **({"installed_commit": installed_commit} if installed_commit else {}),
            }

    return {k: v for k, v in by_name.items() if v is not None}


def read_hacs_repositories(hacs_path: str) -> dict[str, dict[str, str]]:
    """Backwards-compatible single-path wrapper for :func:`read_installed_repositories`."""
    return read_installed_repositories(hacs_path)


def _dir_has_card_source(directory: str) -> bool:
    """True when ``directory`` has a JS/TS card file or cannot be fully read."""
    had_error = False

    def _on_error(_err: OSError) -> None:
        nonlocal had_error
        had_error = True

    for root, dirnames, filenames in os.walk(
        directory, onerror=_on_error, followlinks=False
    ):
        if had_error:
            return True
        kept_dirs: list[str] = []
        for d in dirnames:
            if d in CARD_VENDOR_DIRECTORIES or d.startswith("."):
                continue
            try:
                if os.path.islink(os.path.join(root, d)):
                    continue
            except OSError:
                return True
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        if any(_is_card_source_name(name) for name in filenames):
            return True
    return had_error


def _resolve_resource_location(
    base_dir: str | None, rel_path: str, prefix_root: str
) -> dict[str, Any] | None:
    """Resolve a Lovelace resource path onto ``base_dir`` without escaping it."""
    if not base_dir:
        return None
    base_real = os.path.realpath(base_dir)
    parts = rel_path.split("/")
    if len(parts) > 1:
        candidate_dir = os.path.join(base_dir, parts[0])
        try:
            if os.path.isdir(candidate_dir) and os.path.realpath(candidate_dir).startswith(
                base_real + os.sep
            ):
                return {
                    "path": candidate_dir,
                    "root_prefix": f"{prefix_root}/{parts[0]}",
                    "is_file": False,
                }
        except OSError:
            return None
    candidate_file = os.path.join(base_dir, *parts)
    try:
        if os.path.isfile(candidate_file) and os.path.realpath(candidate_file).startswith(
            base_real + os.sep
        ):
            return {
                "path": candidate_file,
                "root_prefix": prefix_root,
                "is_file": True,
            }
    except OSError:
        return None
    return None


def discover_card_inventory(
    community_dir: str,
    *,
    www_dir: str | None = None,
    lovelace_resources_path: str | None = None,
) -> dict[str, Any]:
    """Discover installed Lovelace cards across ``www/community``, ``www/``,
    and ``.storage/lovelace_resources`` without duplicates.
    """
    locations: dict[str, dict[str, Any] | None] = {}
    hacstags: dict[str, str] = {}
    resources: dict[str, list[str]] = {}
    seen_realpaths: set[str] = set()
    discovery_incomplete = False

    lovelace_entries = (
        read_lovelace_resources(lovelace_resources_path) if lovelace_resources_path else []
    )
    referenced_community = {
        entry["card_name"] for entry in lovelace_entries if entry["kind"] == "community"
    }
    referenced_www = {
        entry["card_name"] for entry in lovelace_entries if entry["kind"] == "www"
    }

    try:
        community_entries = sorted(os.scandir(community_dir), key=lambda e: e.name)
        seen_realpaths.add(os.path.realpath(community_dir))
    except FileNotFoundError:
        community_entries = []
    except (NotADirectoryError, PermissionError, OSError):
        community_entries = []
        discovery_incomplete = True

    for entry in community_entries:
        try:
            if entry.name.startswith(".") or entry.name in IGNORED_DIRECTORIES:
                continue
            if entry.is_dir():
                if entry.name in referenced_community or _dir_has_card_source(entry.path):
                    locations[entry.name] = {
                        "path": entry.path,
                        "root_prefix": f"www/community/{entry.name}",
                        "is_file": False,
                    }
                    seen_realpaths.add(os.path.realpath(entry.path))
            elif entry.is_file() and _is_card_source_name(entry.name):
                name = _card_name_from_filename(entry.name)
                if name not in locations:
                    locations[name] = {
                        "path": entry.path,
                        "root_prefix": "www/community",
                        "is_file": True,
                    }
                    seen_realpaths.add(os.path.realpath(entry.path))
        except OSError:
            discovery_incomplete = True
            continue

    if www_dir:
        try:
            www_entries = sorted(os.scandir(www_dir), key=lambda e: e.name)
        except FileNotFoundError:
            www_entries = []
        except (NotADirectoryError, PermissionError, OSError):
            www_entries = []
            discovery_incomplete = True

        for entry in www_entries:
            try:
                if entry.name.startswith(".") or entry.name in IGNORED_DIRECTORIES:
                    continue
                if entry.name == "community":
                    continue
                real = os.path.realpath(entry.path)
                if real in seen_realpaths:
                    continue
                if entry.is_dir():
                    if entry.name in locations:
                        continue
                    if entry.name in referenced_www or _dir_has_card_source(entry.path):
                        locations[entry.name] = {
                            "path": entry.path,
                            "root_prefix": f"www/{entry.name}",
                            "is_file": False,
                        }
                        seen_realpaths.add(real)
                elif entry.is_file() and _is_card_source_name(entry.name):
                    name = _card_name_from_filename(entry.name)
                    if name not in locations:
                        locations[name] = {
                            "path": entry.path,
                            "root_prefix": "www",
                            "is_file": True,
                        }
                        seen_realpaths.add(real)
            except OSError:
                discovery_incomplete = True
                continue

    for res in lovelace_entries:
        name = res["card_name"]
        resources.setdefault(name, []).append(res["url"])
        if res["hacstag"] and name not in hacstags:
            hacstags[name] = res["hacstag"]
        if name not in locations:
            base_dir = community_dir if res["kind"] == "community" else www_dir
            prefix_root = "www/community" if res["kind"] == "community" else "www"
            locations[name] = _resolve_resource_location(
                base_dir, res["relative_path"], prefix_root
            )

    return {
        "cards": sorted(locations),
        "locations": locations,
        "hacstags": hacstags,
        "resources": resources,
        "discovery_incomplete": discovery_incomplete,
    }


def discover_cards(
    community_dir: str,
    www_dir: str | None = None,
    lovelace_resources_path: str | None = None,
) -> list[str]:
    """Card identifiers under ``www/community`` and optional ``www/`` / Lovelace resources."""
    return discover_card_inventory(
        community_dir,
        www_dir=www_dir,
        lovelace_resources_path=lovelace_resources_path,
    )["cards"]


def read_component_manifest(directory: str, fallback: str) -> tuple[str, str, str | None]:
    """Read ``manifest.json`` once for domain identity, version, and raw text."""
    try:
        with open(os.path.join(directory, "manifest.json"), encoding="utf-8") as handle:
            text = handle.read()
        manifest = json.loads(text)
        if isinstance(manifest, dict):
            domain = manifest.get("domain")
            return (
                domain if isinstance(domain, str) and domain else fallback,
                str(manifest.get("version") or ""),
                text,
            )
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    return fallback, "", None


def _manifest_identity(directory: str, fallback: str) -> tuple[str, str]:
    """The manifest domain and version, with the folder as a domain fallback."""
    domain, version, _ = read_component_manifest(directory, fallback)
    return domain, version


YAML_EXTENSIONS = (".yaml", ".yml")
CONFIG_YAML_FILENAMES = (
    "configuration.yaml",
    "automations.yaml",
    "scripts.yaml",
    "scenes.yaml",
    "templates.yaml",
)
_IGNORED_YAML_BASENAMES = frozenset({"secrets.yaml", "secrets.yml"})


def _is_scannable_yaml(name: str) -> bool:
    low = name.lower()
    if low in _IGNORED_YAML_BASENAMES or low.startswith("."):
        return False
    if low.startswith("secrets") and low.endswith(YAML_EXTENSIONS):
        return False
    return low.endswith(YAML_EXTENSIONS)


def _walk_yaml_files(directory: str, prefix: str) -> tuple[list[dict[str, str]], bool]:
    """Collect YAML files under ``directory`` without following symlinks."""
    entries: list[dict[str, str]] = []
    incomplete = False
    if not os.path.isdir(directory):
        return entries, False

    def _on_error(_err: OSError) -> None:
        nonlocal incomplete
        incomplete = True

    for root, dirnames, filenames in os.walk(
        directory, onerror=_on_error, followlinks=False
    ):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in IGNORED_DIRECTORIES
            and not d.startswith(".")
            and not os.path.islink(os.path.join(root, d))
        )
        rel_root = os.path.relpath(root, directory)
        for name in sorted(filenames):
            if not _is_scannable_yaml(name):
                continue
            full_path = os.path.join(root, name)
            try:
                if os.path.islink(full_path) or not os.path.isfile(full_path):
                    continue
            except OSError:
                incomplete = True
                continue
            rel = name if rel_root == "." else os.path.join(rel_root, name)
            rel_posix = f"{prefix}/{rel.replace(os.sep, '/')}"
            entries.append(
                {
                    "name": rel_posix,
                    "path": full_path,
                    "relative_path": rel_posix,
                }
            )
    return entries, incomplete


def discover_yaml_inventory(config_dir: str) -> dict[str, Any]:
    """Discover installed Blueprints and top-level/package YAML files.

    Never reads ``secrets.yaml`` or follows symlinks. Returns relative POSIX
    paths suitable for caching and reporting without exposing the host root.
    """
    blueprints: list[dict[str, str]] = []
    config_yaml: list[dict[str, str]] = []
    incomplete = False

    for bp_kind in ("automation", "script", "template"):
        found, bp_incomplete = _walk_yaml_files(
            os.path.join(config_dir, "blueprints", bp_kind),
            f"blueprints/{bp_kind}",
        )
        blueprints.extend(found)
        incomplete = incomplete or bp_incomplete

    for filename in CONFIG_YAML_FILENAMES:
        candidate = os.path.join(config_dir, filename)
        try:
            if not os.path.islink(candidate) and os.path.isfile(candidate):
                config_yaml.append(
                    {
                        "name": filename,
                        "path": candidate,
                        "relative_path": filename,
                    }
                )
        except OSError:
            incomplete = True

    pkg_found, pkg_incomplete = _walk_yaml_files(
        os.path.join(config_dir, "packages"),
        "packages",
    )
    config_yaml.extend(pkg_found)
    incomplete = incomplete or pkg_incomplete

    return {
        "blueprints": sorted(blueprints, key=lambda item: item["name"]),
        "config_yaml": sorted(config_yaml, key=lambda item: item["name"]),
        "discovery_incomplete": incomplete,
    }
