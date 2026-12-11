#!/usr/bin/env python3
"""Extract frontend deprecation rules from a home-assistant/frontend tree or tarball.

Scans JavaScript and TypeScript sources for:

1. ``@deprecated`` JSDoc annotations paired with custom elements
   (``@customElement("...")`` or ``customElements.define("...", ...)``),
   exported functions/helpers/classes, or CSS/API deprecation notes.
2. Runtime ``console.warn`` / ``deprecated`` warnings mentioning ``mwc-*``,
   ``ha-*``, ``paper-*``, or ``2026.x``/``2027.x`` removals.

Emits rules using Breakage Radar's declarative ``js`` matcher schema
(``custom_element``, ``ws_command``, ``js_import``, with ``minified_safe: true``
for custom-element tags and WebSocket commands) compatible with
:func:`tools.rules_engine.load_rules` and :func:`tools.rules_engine.match_js_source`.

Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

if __package__ in (None, ""):  # allow `python tools/extract_frontend_rules.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.common import (  # noqa: E402
    CACHE_DIR,
    LOGGER,
    download_to,
    setup_logging,
    utc_now_iso,
    write_json,
)
from tools.rules_engine import (  # noqa: E402
    VERSION_RE,
    Rule,
    normalise_version,
    parse_version,
    strip_js_comments,
)

FRONTEND_TARBALL = (
    "https://codeload.github.com/home-assistant/frontend/tar.gz/refs/heads/{ref}"
)

FRONTEND_EXTENSIONS = frozenset(
    {".ts", ".tsx", ".js", ".mjs", ".mts", ".cjs", ".cts"}
)

SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        "dist",
        "build",
        "coverage",
        "test",
        "tests",
        "__tests__",
        "__mocks__",
        "storybook-static",
        "landing-page",
    }
)

SKIP_FILE_SUFFIXES = (
    ".min.js",
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
)

_REMOVAL_RELEASE_RE = re.compile(
    r"(?:removed|breaks?|dropped|unsupported|end of life|eol)\s+"
    r"(?:in|by|starting(?:\s+in)?|from|after)?\s*"
    r"(?:Home\s+Assistant\s*(?:Core|Frontend)?\s*)?"
    r"(20\d{2}\.\d+(?:\.\d+)?)",
    re.I,
)
_RELEASE_RE = re.compile(r"\b(202[5-9]\.\d+(?:\.\d+)?|203\d\.\d+(?:\.\d+)?)\b")
_SINCE_PREFIX_RE = re.compile(r"(?:\bsince|\bas\s+of|\bfrom)\s+$", re.I)

_REPLACEMENT_RE = re.compile(
    r"(?:[Uu]se|[Rr]eplaced\s+by|[Rr]eplace\s+with|[Mm]igrate\s+to|"
    r"[Ss]witch\s+to|[Pp]refer)\s+(?:the\s+)?(?:new\s+)?"
    r"(?:<([a-z][a-z0-9-]*)>|`([^`\n]+)`|['\"]([^'\"\n]+)['\"]|"
    r"([a-z][a-z0-9]*-[a-z0-9-]+|--[a-z0-9-]+|[A-Za-z_][\w.]*(?:\(\))?))"
    r"(?:\s+instead|\s+from\b|\s+in\b|[.,;\n)]|$)"
)
_REPLACEMENT_TAG_CONTEXT_RE = re.compile(
    r"(?:[Uu]se|[Rr]eplaced\s+by|[Rr]eplace\s+with|[Mm]igrate\s+to|"
    r"[Ss]witch\s+to|[Pp]refer)\s+(?:the\s+)?(?:new\s+)?<?`?['\"]?"
    r"((?:mwc|ha|paper)-[a-z0-9]+(?:-[a-z0-9]+)*)\b",
)

_TAG_NAME_RE = re.compile(r"(?<![\w-])((?:mwc|ha|paper)-[a-z0-9]+(?:-[a-z0-9]+)*)\b")
_CSS_VAR_RE = re.compile(r"(--[a-z0-9]+(?:-[a-z0-9]+)+)")
_WS_CMD_RE = re.compile(r"""["'`]([a-z][a-z0-9_]+/[a-z0-9_/]+)["'`]""")
_WS_CONTEXT_RE = re.compile(
    r"\b(?:ws|websocket|callws|sendmessage(?:promise)?|command)\b", re.I
)
_WS_PREFIXES = (
    "config/",
    "lovelace/",
    "frontend/",
    "recorder/",
    "auth/",
    "system_log/",
    "repairs/",
    "cloud/",
    "hassio/",
    "supervisor/",
    "backup/",
    "energy/",
    "trace/",
)

_CUSTOM_ELEMENT_DECORATOR_RE = re.compile(
    r"""@customElement\s*\(\s*["'`]([a-z0-9]+(?:-[a-z0-9]+)+)["'`]\s*\)"""
)
_CUSTOM_ELEMENTS_DEFINE_RE = re.compile(
    r"""customElements\.define\s*\(\s*["'`]([a-z0-9]+(?:-[a-z0-9]+)+)["'`]\s*"""
    r"""(?:,\s*([A-Za-z_$][\w$]*))?"""
)
_EXPORT_DECL_RE = re.compile(
    r"""^\s*export\s+(?:default\s+)?(?:async\s+)?"""
    r"""(?:function\*?|class|const|let|var|type|interface|enum)\s+([A-Za-z_$][\w$]*)""",
    re.M,
)
_EXPORT_LIST_RE = re.compile(r"""^\s*export\s*\{([^}]+)\}""", re.M)
_MEMBER_DECL_RE = re.compile(
    r"""^\s*(?:public|private|protected|static|readonly|async|get|set|\s)*"""
    r"""([A-Za-z_$][\w$]*)\s*(?:[(:=<]|$)""",
    re.M,
)

_JSDOC_DEPRECATED_RE = re.compile(
    r"/\*\*(?:(?!\*/).)*?@deprecated\b(?:(?!\*/).)*?\*/", re.S | re.I
)
_RUNTIME_CALL_RE = re.compile(
    r"""\b(?:console\.(?:warn|error)|[A-Za-z_$][\w$]*[Dd]eprecat\w*|deprecated)\s*\("""
)
_DEPRECATION_WORD_RE = re.compile(
    r"\b(?:deprecate[ds]?|removed?|removing|removal|obsolete|sunset|replace[ds]?)\b",
    re.I,
)
_FRONTEND_TARGET_YEAR_RE = re.compile(r"\b202[67]\.\d+(?:\.\d+)?\b")

_STOPWORD_REPLACEMENTS = frozenset(
    {"a", "an", "the", "this", "that", "it", "new", "instead", "instead."}
)

_CONFIDENCE_RANK = {"info": 0, "low": 1, "medium": 2, "high": 3}


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:72].rstrip("-") or "rule"


def _should_scan_path(rel_path: str) -> bool:
    pure = PurePosixPath(rel_path)
    if any(part in SKIP_DIRS for part in pure.parts[:-1]):
        return False
    lower = pure.name.lower()
    if any(lower.endswith(suffix) for suffix in SKIP_FILE_SUFFIXES):
        return False
    return pure.suffix.lower() in FRONTEND_EXTENSIONS


_PRESERVED_TOP_DIRS = frozenset(
    {"src", "packages", "hassio", "cast", "gallery", "demo", "components", "lib"}
)


def _strip_archive_root(names: list[str]) -> str:
    """Return a common top-level archive folder prefix (if every path shares one)."""
    roots = {
        name.split("/", 1)[0]
        for name in names
        if name and "/" in name and not name.startswith("./")
    }
    if len(roots) == 1:
        root = next(iter(roots))
        if root in _PRESERVED_TOP_DIRS:
            return ""
        if all(name == root or name.startswith(f"{root}/") for name in names if name):
            return f"{root}/"
    return ""


def _read_package_name_from_bytes(raw: bytes) -> str | None:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    name = doc.get("name") if isinstance(doc, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else None


def frontend_package_name(source: Path) -> str | None:
    """Read ``package.json`` ``name`` from a directory or ``.tar.gz`` tarball."""
    if source.is_dir():
        pkg = source / "package.json"
        if pkg.is_file():
            return _read_package_name_from_bytes(pkg.read_bytes())
        return None
    if source.is_file():
        with tarfile.open(source, "r:*") as archive:
            members = [m for m in archive.getmembers() if m.isfile()]
            prefix = _strip_archive_root([m.name.lstrip("./") for m in members])
            target = f"{prefix}package.json"
            for member in members:
                if member.name.lstrip("./") == target:
                    handle = archive.extractfile(member)
                    return _read_package_name_from_bytes(handle.read()) if handle else None
    return None


def iter_frontend_sources(source: Path) -> Iterator[tuple[str, str]]:
    """Yield ``(relative_posix_path, source_text)`` from a directory or tarball."""
    if source.is_dir():
        paths: list[tuple[str, Path]] = []
        for root, dirs, files in os.walk(source):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            root_path = Path(root)
            for filename in sorted(files):
                full = root_path / filename
                rel = full.relative_to(source).as_posix()
                if _should_scan_path(rel):
                    paths.append((rel, full))
        for rel, full in sorted(paths, key=lambda item: item[0]):
            try:
                yield rel, full.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError) as err:
                LOGGER.debug("skipping unreadable %s: %s", rel, err)
        return

    if source.is_file():
        with tarfile.open(source, "r:*") as archive:
            members = [m for m in archive.getmembers() if m.isfile()]
            prefix = _strip_archive_root([m.name.lstrip("./") for m in members])
            selected: list[tuple[str, tarfile.TarInfo]] = []
            for member in members:
                rel = member.name.lstrip("./")
                if prefix and rel.startswith(prefix):
                    rel = rel[len(prefix) :]
                if rel and _should_scan_path(rel):
                    selected.append((rel, member))
            for rel, member in sorted(selected, key=lambda item: item[0]):
                handle = archive.extractfile(member)
                if handle is None:
                    continue
                try:
                    text = handle.read().decode("utf-8")
                except UnicodeDecodeError as err:
                    LOGGER.debug("skipping non-UTF-8 %s: %s", rel, err)
                    continue
                yield rel, text
        return

    raise FileNotFoundError(f"Frontend source does not exist: {source}")


def _clean_jsdoc(block: str) -> str:
    """Normalise a ``/** ... */`` JSDoc comment block into single-space prose."""
    inner = block.strip()
    if inner.startswith("/**"):
        inner = inner[3:]
    if inner.endswith("*/"):
        inner = inner[:-2]
    lines: list[str] = []
    for raw_line in inner.splitlines():
        cleaned = re.sub(r"^\s*\*?\s?", "", raw_line).strip()
        if cleaned:
            lines.append(cleaned)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def _extract_breaks_in(text: str, default: str = "unscheduled") -> str:
    """Extract a normalised HA release version from deprecation prose, if stated."""
    removal = _REMOVAL_RELEASE_RE.search(text)
    if removal:
        version = normalise_version(removal.group(1))
        if VERSION_RE.match(version):
            return version
    candidates: list[str] = []
    for match in _RELEASE_RE.finditer(text):
        prefix = text[max(0, match.start() - 16) : match.start()]
        if _SINCE_PREFIX_RE.search(prefix):
            continue
        version = normalise_version(match.group(1))
        if VERSION_RE.match(version):
            candidates.append(version)
    if candidates:
        return candidates[-1]
    return default


def _extract_replacement(text: str) -> str | None:
    """Extract a replacement component, CSS token, or API symbol from prose."""
    match = _REPLACEMENT_RE.search(text)
    if not match:
        return None
    raw = next((g for g in match.groups() if g), "").strip().rstrip(".,;:")
    if not raw or raw.lower() in _STOPWORD_REPLACEMENTS:
        return None
    if len(raw) > 120:
        return None
    return raw


def _classify_tags(text: str) -> tuple[list[str], str | None]:
    """Split ``mwc-*``/``ha-*``/``paper-*`` tags into deprecated vs replacement."""
    all_tags: list[str] = []
    for match in _TAG_NAME_RE.finditer(text):
        tag = match.group(1)
        if tag not in all_tags:
            all_tags.append(tag)
    if not all_tags:
        return [], None

    replacement_tags = {m.group(1) for m in _REPLACEMENT_TAG_CONTEXT_RE.finditer(text)}
    extracted_rep = _extract_replacement(text)
    if extracted_rep:
        for rep_tag in _TAG_NAME_RE.findall(extracted_rep):
            replacement_tags.add(rep_tag)

    deprecated = [tag for tag in all_tags if tag not in replacement_tags]
    replacement = next(iter(sorted(replacement_tags)), None) if replacement_tags else None
    return deprecated, replacement


def _extract_ws_command(text: str) -> str | None:
    """Extract a WebSocket command literal when the text clearly names one."""
    has_ctx = bool(_WS_CONTEXT_RE.search(text))
    for match in _WS_CMD_RE.finditer(text):
        cmd = match.group(1)
        if has_ctx or cmd.startswith(_WS_PREFIXES):
            return cmd
    return None


def _module_import_token(rel_path: str, package_name: str | None) -> str:
    """Derive a ``js_import`` module token for a file inside a frontend tree."""
    if package_name and package_name != "home-assistant-frontend":
        return package_name
    stem = rel_path
    for suffix in (".d.ts", ".tsx", ".ts", ".mts", ".cts", ".mjs", ".cjs", ".js"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if stem.endswith("/index"):
        stem = stem[: -len("/index")]
    if stem.startswith("src/"):
        stem = stem[len("src/") :]
    return stem or rel_path


def _extract_call_args(source: str, open_paren_idx: int) -> tuple[str, int]:
    """Return ``(inner_args, end_index)`` for a call starting at ``(``."""
    depth = 0
    quote = ""
    index = open_paren_idx
    length = len(source)
    while index < length:
        ch = source[index]
        if quote:
            if ch == "\\":
                index += 2
                continue
            if ch == quote:
                quote = ""
        else:
            if ch in ("'", '"', "`"):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return source[open_paren_idx + 1 : index], index + 1
        index += 1
    return source[open_paren_idx + 1 :], length


def _extract_string_literals(args_text: str) -> str:
    """Join string and template literals inside call arguments into readable prose."""
    chunks: list[str] = []
    index = 0
    length = len(args_text)
    while index < length:
        ch = args_text[index]
        if ch in ("'", '"', "`"):
            quote = ch
            index += 1
            buf: list[str] = []
            while index < length:
                cur = args_text[index]
                if cur == "\\":
                    if index + 1 < length:
                        buf.append(args_text[index + 1])
                        index += 2
                        continue
                if quote == "`" and cur == "$" and index + 1 < length and args_text[index + 1] == "{":
                    # Replace ${expr} interpolation with a space so adjacent text stays readable.
                    depth = 1
                    index += 2
                    while index < length and depth > 0:
                        if args_text[index] == "{":
                            depth += 1
                        elif args_text[index] == "}":
                            depth -= 1
                        index += 1
                    buf.append(" ")
                    continue
                if cur == quote:
                    index += 1
                    break
                buf.append(cur)
                index += 1
            text = re.sub(r"\s+", " ", "".join(buf)).strip()
            if text:
                chunks.append(text)
            continue
        index += 1
    return " ".join(chunks).strip()


def _following_declaration(source: str, end_offset: int) -> str:
    """Capture decorators and the declaration header right after a JSDoc block."""
    rest = source[end_offset : end_offset + 800]
    next_doc = rest.find("/**")
    if next_doc != -1:
        rest = rest[:next_doc]
    # Stop once we reach a function/class body or statement terminator outside decorators.
    lines: list[str] = []
    for line in rest.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            if lines:
                break
            continue
        lines.append(line)
        if not stripped.startswith("@"):
            if "{" in stripped or ";" in stripped:
                break
            if len(lines) >= 6:
                break
    return "\n".join(lines)


def _record(
    *,
    rule_id: str,
    symbol: str,
    message: str,
    breaks_in: str,
    source_loc: str,
    confidence: str,
    replacement: str | None = None,
    match: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": rule_id,
        "symbol": symbol,
        "message": message,
        "breaks_in": breaks_in,
        "source": source_loc,
        "confidence": confidence,
        "replacement": replacement,
        "match": match,
    }


def _token_js_record(
    token: str,
    *,
    prefix: str,
    pattern: str,
    message: str,
    breaks_in: str,
    source_loc: str,
    confidence: str,
    replacement: str | None,
) -> dict[str, Any]:
    return _record(
        rule_id=f"{prefix}-{_slug(token)}",
        symbol=token,
        message=message,
        breaks_in=breaks_in,
        source_loc=source_loc,
        confidence=confidence,
        replacement=replacement,
        match={
            "type": "js",
            "pattern": pattern,
            "token": token,
            "minified_safe": True,
        },
    )


def _element_record(
    tag: str,
    message: str,
    breaks_in: str,
    source_loc: str,
    confidence: str,
    replacement: str | None,
) -> dict[str, Any]:
    return _token_js_record(
        tag,
        prefix="frontend-element",
        pattern="custom_element",
        message=message,
        breaks_in=breaks_in,
        source_loc=source_loc,
        confidence=confidence,
        replacement=replacement,
    )


def _ws_record(
    cmd: str,
    message: str,
    breaks_in: str,
    source_loc: str,
    confidence: str,
    replacement: str | None,
) -> dict[str, Any]:
    return _token_js_record(
        cmd,
        prefix="frontend-ws",
        pattern="ws_command",
        message=message,
        breaks_in=breaks_in,
        source_loc=source_loc,
        confidence=confidence,
        replacement=replacement,
    )


def _import_record(
    name: str,
    module_token: str,
    message: str,
    breaks_in: str,
    source_loc: str,
    replacement: str | None,
) -> dict[str, Any]:
    return _record(
        rule_id=f"frontend-import-{_slug(module_token)}-{_slug(name)}"[:90],
        symbol=name,
        message=message,
        breaks_in=breaks_in,
        source_loc=source_loc,
        confidence="medium",
        replacement=replacement,
        match={
            "type": "js",
            "pattern": "js_import",
            "token": module_token,
            "names": [name],
            "minified_safe": False,
        },
    )


def _prose_record(
    symbol: str,
    message: str,
    breaks_in: str,
    source_loc: str,
    replacement: str | None,
) -> dict[str, Any]:
    return _record(
        rule_id=f"frontend-prose-{_slug(symbol)}"[:90],
        symbol=symbol,
        message=message,
        breaks_in=breaks_in,
        source_loc=source_loc,
        confidence="info",
        replacement=replacement,
        match=None,
    )


def _exported_names(decl_header: str) -> list[str]:
    names = _EXPORT_DECL_RE.findall(decl_header)
    if names:
        return names
    list_match = _EXPORT_LIST_RE.search(decl_header)
    if list_match:
        out: list[str] = []
        for item in list_match.group(1).split(","):
            part = item.strip()
            if not part:
                continue
            head = re.split(r"\s+as\s+", part, maxsplit=1)[0].strip()
            if head:
                out.append(head)
        return out
    return []


def extract_frontend_from_source(
    rel_path: str,
    source: str | bytes,
    *,
    default_breaks_in: str = "unscheduled",
    package_name: str | None = None,
) -> list[dict[str, Any]]:
    """Extract raw deprecation records from a single JS/TS file."""
    if isinstance(source, bytes):
        try:
            source = source.decode("utf-8")
        except UnicodeDecodeError:
            return []

    records: list[dict[str, Any]] = []
    stripped = strip_js_comments(source)

    # Map class names to custom element tags when registered via customElements.define.
    defined_classes: dict[str, str] = {}
    for def_match in _CUSTOM_ELEMENTS_DEFINE_RE.finditer(stripped):
        tag, cls_name = def_match.group(1), def_match.group(2)
        if cls_name:
            defined_classes[cls_name] = tag

    # 1. @deprecated JSDoc annotations.
    for doc_match in _JSDOC_DEPRECATED_RE.finditer(source):
        line = source.count("\n", 0, doc_match.start()) + 1
        source_loc = f"{rel_path}:{line}"
        doc = _clean_jsdoc(doc_match.group(0))
        breaks_in = _extract_breaks_in(doc, default=default_breaks_in)
        replacement = _extract_replacement(doc)
        decl = _following_declaration(source, doc_match.end())

        # Custom element via @customElement("...") or customElements.define("...", ...).
        ce_match = _CUSTOM_ELEMENT_DECORATOR_RE.search(decl) or _CUSTOM_ELEMENTS_DEFINE_RE.search(
            decl
        )
        exported = _exported_names(decl)
        tag = ce_match.group(1) if ce_match else None
        if tag is None:
            for exp_name in exported:
                if exp_name in defined_classes:
                    tag = defined_classes[exp_name]
                    break

        if tag is not None:
            records.append(
                _element_record(
                    tag,
                    doc,
                    breaks_in,
                    source_loc,
                    "high",
                    replacement,
                )
            )
            continue

        ws_cmd = _extract_ws_command(doc)
        if ws_cmd:
            records.append(
                _ws_record(ws_cmd, doc, breaks_in, source_loc, "high", replacement)
            )
            continue

        css_var = _CSS_VAR_RE.search(doc)
        is_css_note = bool(css_var) or bool(
            re.search(r"\b(?:css|theme variable|custom property|style)\b", doc, re.I)
        )
        if exported and not is_css_note:
            module_token = _module_import_token(rel_path, package_name)
            if len(module_token) >= 3:
                for name in exported:
                    records.append(
                        _import_record(
                            name,
                            module_token,
                            doc,
                            breaks_in,
                            source_loc,
                            replacement,
                        )
                    )
                continue

        # Fallback: CSS/API deprecation note (or class member deprecation).
        deprecated_tags, tag_rep = _classify_tags(doc)
        if deprecated_tags and not is_css_note and not exported:
            for dtag in deprecated_tags:
                records.append(
                    _element_record(
                        dtag,
                        doc,
                        breaks_in,
                        source_loc,
                        "medium",
                        tag_rep or replacement,
                    )
                )
            continue

        member_match = _MEMBER_DECL_RE.search(decl)
        prose_symbol = (
            css_var.group(1)
            if css_var
            else (exported[0] if exported else (member_match.group(1) if member_match else rel_path))
        )
        records.append(
            _prose_record(prose_symbol, doc, breaks_in, source_loc, replacement)
        )

    # 2. Runtime console.warn / deprecated warnings.
    for call_match in _RUNTIME_CALL_RE.finditer(stripped):
        line = stripped.count("\n", 0, call_match.start()) + 1
        source_loc = f"{rel_path}:{line}"
        args_text, _ = _extract_call_args(stripped, call_match.end() - 1)
        warn_text = _extract_string_literals(args_text)
        if not warn_text:
            continue

        deprecated_tags, tag_rep = _classify_tags(warn_text)
        ws_cmd = _extract_ws_command(warn_text)
        has_target_year = bool(_FRONTEND_TARGET_YEAR_RE.search(warn_text))
        has_dep_word = bool(_DEPRECATION_WORD_RE.search(warn_text))
        is_deprecate_helper = not call_match.group(0).startswith("console.")

        if not (deprecated_tags or (has_target_year and (has_dep_word or is_deprecate_helper)) or (ws_cmd and (has_dep_word or is_deprecate_helper))):
            continue
        if call_match.group(0).startswith("console.") and deprecated_tags and not (has_dep_word or has_target_year):
            continue

        breaks_in = _extract_breaks_in(warn_text, default=default_breaks_in)
        replacement = tag_rep or _extract_replacement(warn_text)

        if deprecated_tags:
            conf = "high" if breaks_in != "unscheduled" else "medium"
            for dtag in deprecated_tags:
                records.append(
                    _element_record(dtag, warn_text, breaks_in, source_loc, conf, replacement)
                )
        elif ws_cmd:
            conf = "high" if breaks_in != "unscheduled" else "medium"
            records.append(
                _ws_record(ws_cmd, warn_text, breaks_in, source_loc, conf, replacement)
            )
        else:
            css_var = _CSS_VAR_RE.search(warn_text)
            prose_symbol = css_var.group(1) if css_var else f"{PurePosixPath(rel_path).stem}-L{line}"
            records.append(
                _prose_record(prose_symbol, warn_text, breaks_in, source_loc, replacement)
            )

    return records


def _version_sort_key(breaks_in: str) -> tuple[int, ...]:
    if breaks_in == "unscheduled" or not VERSION_RE.match(breaks_in):
        return (9999, 99)
    return parse_version(normalise_version(breaks_in))


def build_frontend_rules(
    records: list[dict[str, Any]],
    *,
    source_prefix: str = "",
) -> list[dict[str, Any]]:
    """Normalise, deduplicate, and serialise frontend records into Rule dicts."""
    by_id: dict[str, dict[str, Any]] = {}
    for rec in records:
        rule_id = rec["id"]
        breaks_in = rec["breaks_in"]
        existing = by_id.get(rule_id)
        if existing:
            existing["occurrences"] += 1
            if breaks_in != "unscheduled" and (
                existing["breaks_in"] == "unscheduled"
                or _version_sort_key(breaks_in) < _version_sort_key(existing["breaks_in"])
            ):
                existing["breaks_in"] = breaks_in
            if rec.get("match") and not existing.get("match"):
                existing["match"] = rec["match"]
                existing["matchable"] = True
            if _CONFIDENCE_RANK.get(rec["confidence"], 0) > _CONFIDENCE_RANK.get(
                existing["confidence"], 0
            ):
                existing["confidence"] = rec["confidence"]
            if rec.get("replacement") and not existing.get("replacement"):
                existing["replacement"] = rec["replacement"]
            continue

        source_val = f"{source_prefix}{rec['source']}" if source_prefix else rec["source"]
        rule = Rule(
            id=rule_id,
            kind="js",
            symbol=rec["symbol"],
            message=rec["message"],
            breaks_in=breaks_in,
            source=source_val,
            origin="frontend-ast",
            confidence=rec["confidence"],
            match=rec.get("match"),
            replacement=rec.get("replacement"),
        )
        payload = rule.to_dict()
        payload["occurrences"] = 1
        by_id[rule_id] = payload

    return sorted(
        by_id.values(),
        key=lambda r: (_version_sort_key(r["breaks_in"]), r["id"]),
    )


def extract_frontend_rules(
    source: Path,
    *,
    default_breaks_in: str = "unscheduled",
    package_name: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan a frontend directory or tarball and return ``(rules, files_scanned)``."""
    resolved_pkg = package_name if package_name is not None else frontend_package_name(source)
    records: list[dict[str, Any]] = []
    files_scanned = 0
    for rel_path, text in iter_frontend_sources(source):
        files_scanned += 1
        records.extend(
            extract_frontend_from_source(
                rel_path,
                text,
                default_breaks_in=default_breaks_in,
                package_name=resolved_pkg,
            )
        )
    return build_frontend_rules(records), files_scanned


def _build_payload(
    rules: list[dict[str, Any]],
    *,
    files_scanned: int,
    source_desc: str,
    tarball_sha256: str | None = None,
) -> dict[str, Any]:
    pattern_counts = {"custom_element": 0, "ws_command": 0, "js_import": 0, "prose": 0}
    for rule in rules:
        match = rule.get("match") or {}
        pattern = match.get("pattern")
        if pattern in pattern_counts:
            pattern_counts[pattern] += 1
        else:
            pattern_counts["prose"] += 1

    payload: dict[str, Any] = {
        "schema": 1,
        "generated_utc": utc_now_iso(),
        "source": source_desc,
        "counts": {
            "total": len(rules),
            "matchable": sum(1 for r in rules if r.get("matchable")),
            "files_scanned": files_scanned,
            **pattern_counts,
        },
        "rules": rules,
    }
    if tarball_sha256:
        payload["frontend_tarball_sha256"] = tarball_sha256
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=None,
        help="path to a home-assistant/frontend directory or .tar.gz tarball",
    )
    parser.add_argument(
        "--source",
        "--tarball",
        "--dir",
        dest="source_opt",
        type=Path,
        default=None,
        help="explicit path to a home-assistant/frontend directory or .tar.gz tarball",
    )
    parser.add_argument("--ref", default="dev", help="frontend git ref (default: dev)")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="fail instead of downloading if no local path or cached tarball exists",
    )
    parser.add_argument(
        "--default-breaks-in",
        default="unscheduled",
        help="fallback breaks_in when no release version is stated (default: unscheduled)",
    )
    parser.add_argument(
        "--package-name",
        default=None,
        help="override package name for js_import matchers",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="output JSON path (prints to stdout when omitted)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    target = args.source_opt or args.path
    tarball_sha256: str | None = None
    if target is not None:
        if not target.exists():
            LOGGER.error("frontend source %s does not exist", target)
            return 2
        source_desc = str(target)
        if target.is_file():
            tarball_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
    else:
        target = CACHE_DIR / f"frontend-{args.ref}.tar.gz"
        if not target.exists():
            if args.offline:
                LOGGER.error("offline mode and no cached tarball at %s", target)
                return 2
            url = FRONTEND_TARBALL.format(ref=args.ref)
            LOGGER.info("downloading %s", url)
            try:
                download_to(url, target, timeout=300)
            except Exception as err:
                LOGGER.error("could not download frontend source: %s", err)
                return 1
        else:
            LOGGER.info("using cached %s", target)
        tarball_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
        source_desc = FRONTEND_TARBALL.format(ref=args.ref)

    try:
        rules, files_scanned = extract_frontend_rules(
            target,
            default_breaks_in=args.default_breaks_in,
            package_name=args.package_name,
        )
    except Exception as err:
        LOGGER.error("failed to scan %s: %s", target, err)
        return 1

    payload = _build_payload(
        rules,
        files_scanned=files_scanned,
        source_desc=source_desc,
        tarball_sha256=tarball_sha256,
    )
    if args.output is not None:
        write_json(args.output, payload)
        LOGGER.info(
            "wrote %s: %d rules (%d matchable) from %d file(s)",
            args.output,
            payload["counts"]["total"],
            payload["counts"]["matchable"],
            files_scanned,
        )
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
