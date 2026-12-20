"""Verified codemod engine (LibCST with stdlib fallback) for safe HA deprecations.

Only 100% semantically invariant rewrites are included:

* ``call_hass_argument``: drop the redundant ``hass`` leading positional or
  keyword argument.
* ``import_from``: 1:1 swaps where ``rule.replacement`` is a valid dotted
  Python ``module.symbol`` path (skipping raw string replacements such as
  ``CONN_CLASS_*`` or ``ATTR_*``).
* ``DeviceInfo`` / ``async_get_or_create`` keyword renames and no-op drops:
  ``via_device`` -> ``via_device_id``,
  ``default_manufacturer`` -> ``manufacturer``,
  ``default_model`` -> ``model``,
  ``default_name`` -> ``name``,
  and dropping ``created_at`` / ``modified_at``.

Every patch is verified before emission (syntax/AST parse + closed-loop re-scan
confirming targeted findings clear without regressions, plus an optional
ephemeral container verification hook). Local Home Assistant Repairs patch packs
are the default output; any outbound PR draft helper is strictly gated behind an
explicit user-provided repository allowlist (``--allowlist``).
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import io
import json
import keyword
import re
import subprocess
import tempfile
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import libcst as cst
    from libcst.metadata import MetadataWrapper, PositionProvider

    HAS_LIBCST = True
except ImportError:  # pragma: no cover - verified by explicit stdlib tests
    cst = None  # type: ignore[assignment]
    MetadataWrapper = None  # type: ignore[assignment]
    PositionProvider = None  # type: ignore[assignment]
    HAS_LIBCST = False

from tools.rules_engine import (
    Finding,
    Rule,
    _looks_like_hass,
    build_import_map,
    match_source,
)

BACKEND_AUTO = "auto"
BACKEND_LIBCST = "libcst"
BACKEND_STDLIB = "stdlib"
PATCH_PACK_SCHEMA = 1
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HASS_ATTR_NAMES = frozenset({"hass", "_hass"})

#: Exact keyword renames/drops allowed for DeviceInfo / async_get_or_create.
#: None means the keyword had no runtime effect and is safe to drop.
DEVICE_INFO_KWARG_TRANSFORMS: dict[str, str | None] = {
    "via_device": "via_device_id",
    "default_manufacturer": "manufacturer",
    "default_model": "model",
    "default_name": "name",
    "created_at": None,
    "modified_at": None,
}
_DEVICE_INFO_CALLEES = frozenset({"DeviceInfo", "async_get_or_create"})


class AllowlistError(PermissionError):
    """Raised when an outbound PR target is not explicitly allowlisted."""


@dataclass(frozen=True)
class CodemodEdit:
    """One non-overlapping character-span replacement in a Python file."""

    start: int
    end: int
    replacement: str
    rule_id: str
    description: str


@dataclass(frozen=True)
class CodemodResult:
    """Rewritten source and the edits applied to produce it."""

    path: str
    original: str
    rewritten: str
    edits: tuple[CodemodEdit, ...]
    backend: str = BACKEND_STDLIB

    @property
    def changed(self) -> bool:
        return self.rewritten != self.original

    def unified_diff(self) -> str:
        if not self.changed:
            return ""
        return "".join(
            difflib.unified_diff(
                self.original.splitlines(keepends=True),
                self.rewritten.splitlines(keepends=True),
                fromfile=f"a/{self.path}",
                tofile=f"b/{self.path}",
            )
        )


@dataclass(frozen=True)
class VerificationReport:
    """Closed-loop verification status for one rewritten file."""

    syntax_ok: bool
    rescan_ok: bool
    cleared_rules: tuple[str, ...]
    remaining_findings: int
    introduced_findings: int
    container_verified: bool | None = None
    container_detail: str = "skipped"
    failure_reason: str = ""

    @property
    def verified(self) -> bool:
        return (
            self.syntax_ok
            and self.rescan_ok
            and self.container_verified is not False
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "syntax_ok": self.syntax_ok,
            "rescan_ok": self.rescan_ok,
            "cleared_rules": list(self.cleared_rules),
            "remaining_findings": self.remaining_findings,
            "introduced_findings": self.introduced_findings,
            "container_verified": self.container_verified,
            "container_detail": self.container_detail,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class VerifiedCodemodResult:
    """A codemod rewrite paired with its closed-loop verification outcome."""

    result: CodemodResult
    verification: VerificationReport
    sha256_before: str
    sha256_after: str

    @property
    def verified(self) -> bool:
        return self.result.changed and self.verification.verified

    def to_patch_entry(self) -> dict[str, Any]:
        return {
            "path": self.result.path,
            "backend": self.result.backend,
            "sha256_before": self.sha256_before,
            "sha256_after": self.sha256_after,
            "edits": [
                {"rule_id": edit.rule_id, "description": edit.description}
                for edit in self.result.edits
            ],
            "unified_diff": self.result.unified_diff(),
            "verification": self.verification.to_dict(),
        }


def select_backend(preferred: str = BACKEND_AUTO) -> str:
    """Choose the codemod rewriting backend (``libcst`` when available, else ``stdlib``)."""
    if preferred == BACKEND_AUTO:
        return BACKEND_LIBCST if HAS_LIBCST else BACKEND_STDLIB
    if preferred == BACKEND_LIBCST:
        if not HAS_LIBCST:
            raise RuntimeError(
                "LibCST backend requested but 'libcst' is not installed. "
                "Install with: pip install 'hass-breakage-radar[codemods]'"
            )
        return BACKEND_LIBCST
    if preferred == BACKEND_STDLIB:
        return BACKEND_STDLIB
    raise ValueError(f"Unknown codemod backend {preferred!r}; expected auto, libcst, or stdlib")


def _line_byte_mapper(text: str):
    """Map 1-based ``(lineno, utf8_byte_col)`` pairs to character offsets."""
    lines = text.splitlines(keepends=True)
    line_starts: list[int] = [0]
    for line in lines:
        line_starts.append(line_starts[-1] + len(line))

    def to_offset(lineno: int, byte_col: int) -> int:
        if lineno < 1 or lineno > len(lines):
            return len(text)
        line_bytes = lines[lineno - 1].encode("utf-8")
        char_col = len(line_bytes[:byte_col].decode("utf-8"))
        return line_starts[lineno - 1] + char_col

    return to_offset


def _tokenize_source(text: str) -> list[tokenize.TokenInfo]:
    """Tokenize Python source using UTF-8, returning an empty list on error."""
    try:
        return list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return []


def is_valid_dotted_symbol(value: str | None) -> bool:
    """True when ``value`` is a valid Python ``module.symbol`` path."""
    if not value or "." not in value:
        return False
    parts = value.split(".")
    return all(part.isidentifier() and not keyword.iskeyword(part) for part in parts)


def _called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _module_matches(matcher: dict, func: Any, imports: dict[str, str]) -> bool:
    """True when ``func`` (AST or LibCST callee) resolves to an allowed module."""
    modules = matcher.get("modules")
    if not modules:
        return True
    allowed = set(modules)
    direct: str | None = None
    owner: str | None = None
    if isinstance(func, ast.Name):
        direct = func.id
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        owner = func.value.id
    elif cst is not None and isinstance(func, cst.Name):
        direct = func.value
    elif cst is not None and isinstance(func, cst.Attribute) and isinstance(func.value, cst.Name):
        owner = func.value.value
    if direct is not None:
        fq = imports.get(direct)
        if fq is None:
            return False
        mod = fq.rsplit(".", 1)[0] if "." in fq else ""
        return mod in allowed
    if owner is not None:
        return imports.get(owner) in allowed
    return False


def _collect_import_swaps(
    mod_name: str,
    alias_names: Sequence[str],
    lineno: int,
    import_rules: Sequence[Rule],
    allowed_by_line_rule: set[tuple[int, str]],
) -> dict[str, tuple[str, str, str]]:
    """Map deprecated imported symbol names to ``(new_mod, new_sym, rule_id)``."""
    swaps: dict[str, tuple[str, str, str]] = {}
    for rule in import_rules:
        if (lineno, rule.id) not in allowed_by_line_rule:
            continue
        matcher = rule.match or {}
        if mod_name not in set(matcher.get("modules", ())):
            continue
        target_names = set(matcher.get("names", ()))
        new_mod, new_sym = rule.replacement.rsplit(".", 1)  # type: ignore[union-attr]
        for sym in alias_names:
            if sym in target_names and sym not in swaps:
                swaps[sym] = (new_mod, new_sym, rule.id)
    return swaps


def _collect_call_actions(
    called: str,
    lineno: int,
    arg_specs: Sequence[tuple[int, str | None, bool]],
    module_matches_fn: Callable[[dict], bool],
    hass_rules: Sequence[Rule],
    kwarg_rules: Sequence[Rule],
    allowed_by_line_rule: set[tuple[int, str]],
) -> tuple[set[int], dict[int, str], dict[int, tuple[str, str, str]]]:
    """Plan argument drops and keyword renames for one call site.

    ``arg_specs`` holds ``(index, keyword_name_or_none, is_leading_hass_positional)``.
    """
    drop_indices: set[int] = set()
    rule_id_for_drop: dict[int, str] = {}
    rename_map: dict[int, tuple[str, str, str]] = {}

    for rule in hass_rules:
        if (lineno, rule.id) not in allowed_by_line_rule:
            continue
        matcher = rule.match or {}
        if called not in set(matcher.get("names", ())) or not module_matches_fn(matcher):
            continue
        for idx, kw_name, is_leading_hass in arg_specs:
            if kw_name == "hass" or is_leading_hass:
                drop_indices.add(idx)
                rule_id_for_drop[idx] = rule.id

    existing_kw_names = {kw_name for _, kw_name, _ in arg_specs if kw_name is not None}
    for rule in kwarg_rules:
        if (lineno, rule.id) not in allowed_by_line_rule:
            continue
        matcher = rule.match or {}
        if called not in set(matcher.get("names", ())) or not module_matches_fn(matcher):
            continue
        wanted_kws = set(matcher.get("kwargs", ()))
        if matcher.get("kwarg"):
            wanted_kws.add(matcher["kwarg"])
        for idx, kw_name, _ in arg_specs:
            if kw_name is None or kw_name not in wanted_kws:
                continue
            ok, new_kw = _device_info_kwarg_target(rule, kw_name)
            if not ok:
                continue
            if new_kw is None:
                drop_indices.add(idx)
                rule_id_for_drop[idx] = rule.id
            elif new_kw not in existing_kw_names:
                rename_map[idx] = (kw_name, new_kw, rule.id)
                existing_kw_names.add(new_kw)

    return drop_indices, rule_id_for_drop, rename_map


def _call_argument_slots(
    tokens: Sequence[tokenize.TokenInfo],
    to_offset,
    call: ast.Call,
) -> tuple[int, int, list[tuple[int, int, list[tokenize.TokenInfo]]], bool] | None:
    """Locate the outer ``( ... )`` and per-argument token slots for ``call``.

    Returns ``(lparen_end, rparen_start, slots, has_internal_comments)`` where each
    slot is ``(code_start, code_end, slot_tokens)`` in character offsets.
    """
    if call.func.end_lineno is None or call.func.end_col_offset is None:
        return None
    if call.end_lineno is None or call.end_col_offset is None:
        return None
    func_end = to_offset(call.func.end_lineno, call.func.end_col_offset)
    call_end = to_offset(call.end_lineno, call.end_col_offset)

    lparen_idx: int | None = None
    lparen_end = -1
    rparen_idx: int | None = None
    rparen_start = -1
    depth = 0
    for idx, tok in enumerate(tokens):
        start = to_offset(*tok.start)
        end = to_offset(*tok.end)
        if lparen_idx is None:
            if start >= func_end and tok.type == tokenize.OP and tok.string == "(":
                lparen_idx = idx
                lparen_end = end
                depth = 1
            continue
        if end > call_end:
            break
        if tok.type == tokenize.OP:
            if tok.string in "([{":
                depth += 1
            elif tok.string in ")]}":
                depth -= 1
                if depth == 0 and tok.string == ")":
                    rparen_idx = idx
                    rparen_start = start
                    break

    if lparen_idx is None or rparen_idx is None:
        return None

    inner = tokens[lparen_idx + 1 : rparen_idx]
    has_comments = any(t.type == tokenize.COMMENT for t in inner)
    slots_tokens: list[list[tokenize.TokenInfo]] = [[]]
    depth = 0
    for tok in inner:
        if tok.type in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT):
            slots_tokens[-1].append(tok)
            continue
        if tok.type == tokenize.OP:
            if tok.string in "([{":
                depth += 1
            elif tok.string in ")]}":
                depth -= 1
            elif tok.string == "," and depth == 0:
                slots_tokens.append([])
                continue
        slots_tokens[-1].append(tok)

    slots: list[tuple[int, int, list[tokenize.TokenInfo]]] = []
    for chunk in slots_tokens:
        code_toks = [
            t for t in chunk
            if t.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT)
        ]
        if not code_toks:
            continue
        s = to_offset(*code_toks[0].start)
        e = to_offset(*code_toks[-1].end)
        slots.append((s, e, code_toks))
    return lparen_end, rparen_start, slots, has_comments


def _plan_call_edits(
    call: ast.Call,
    tokens: Sequence[tokenize.TokenInfo],
    to_offset,
    drop_indices: set[int],
    rename_map: dict[int, tuple[str, str, str]],
    rule_id_for_drop: dict[int, str],
) -> list[CodemodEdit]:
    """Build non-overlapping edits for one ``ast.Call`` node."""
    ordered_nodes = sorted(
        list(call.args) + list(call.keywords),
        key=lambda item: (item.lineno, item.col_offset),
    )
    if not ordered_nodes:
        return []
    parsed = _call_argument_slots(tokens, to_offset, call)
    if parsed is None:
        return []
    lparen_end, rparen_start, slots, has_comments = parsed
    if len(slots) != len(ordered_nodes):
        return []

    edits: list[CodemodEdit] = []
    if drop_indices:
        if has_comments:
            return []
        kept = [i for i in range(len(slots)) if i not in drop_indices]
        if not kept:
            first_drop = min(drop_indices)
            edits.append(
                CodemodEdit(
                    start=lparen_end,
                    end=rparen_start,
                    replacement="",
                    rule_id=rule_id_for_drop[first_drop],
                    description="drop deprecated argument(s)",
                )
            )
            return edits

        # Group contiguous dropped indices so adjacent drops produce a single
        # non-overlapping deletion span.
        sorted_drops = sorted(drop_indices)
        runs: list[list[int]] = [[sorted_drops[0]]]
        for idx in sorted_drops[1:]:
            if idx == runs[-1][-1] + 1:
                runs[-1].append(idx)
            else:
                runs.append([idx])

        for run in runs:
            first, last = run[0], run[-1]
            next_kept = next((k for k in kept if k > last), None)
            prev_kept = max((k for k in kept if k < first), default=None)
            rule_id = rule_id_for_drop[first]
            if next_kept is not None:
                edits.append(
                    CodemodEdit(
                        start=slots[first][0],
                        end=slots[next_kept][0],
                        replacement="",
                        rule_id=rule_id,
                        description="drop deprecated argument",
                    )
                )
            elif prev_kept is not None:
                edits.append(
                    CodemodEdit(
                        start=slots[prev_kept][1],
                        end=slots[last][1],
                        replacement="",
                        rule_id=rule_id,
                        description="drop deprecated argument",
                    )
                )

    for idx, (old_kw, new_kw, rule_id) in rename_map.items():
        if idx in drop_indices:
            continue
        code_toks = slots[idx][2]
        if len(code_toks) < 2 or code_toks[0].type != tokenize.NAME or code_toks[0].string != old_kw:
            continue
        if code_toks[1].type != tokenize.OP or code_toks[1].string != "=":
            continue
        edits.append(
            CodemodEdit(
                start=to_offset(*code_toks[0].start),
                end=to_offset(*code_toks[0].end),
                replacement=new_kw,
                rule_id=rule_id,
                description=f"rename keyword {old_kw} -> {new_kw}",
            )
        )
    return edits


def _format_alias(new_sym: str, asname: str | None, orig_name: str) -> str:
    if asname:
        return f"{new_sym} as {asname}"
    if new_sym != orig_name:
        return f"{new_sym} as {orig_name}"
    return new_sym


def _plan_import_edit(
    node: ast.ImportFrom,
    text: str,
    tokens: Sequence[tokenize.TokenInfo],
    to_offset,
    swaps: dict[str, tuple[str, str, str]],
) -> CodemodEdit | None:
    """Plan a rewrite for an ``ast.ImportFrom`` node, or return None if unsafe."""
    if node.level or node.module is None or node.end_lineno is None or node.end_col_offset is None:
        return None
    start = to_offset(node.lineno, node.col_offset)
    end = to_offset(node.end_lineno, node.end_col_offset)
    line_start = text.rfind("\n", 0, start) + 1
    prefix = text[line_start:start]
    if prefix.strip():
        # Another statement precedes this import on the same line (e.g. `a = 1; from ...`).
        return None

    node_tokens = [
        tok for tok in tokens
        if to_offset(*tok.start) >= start and to_offset(*tok.end) <= end
    ]
    moved: list[tuple[ast.alias, str, str, str]] = []
    kept: list[ast.alias] = []
    for alias in node.names:
        if alias.name in swaps:
            new_mod, new_sym, rule_id = swaps[alias.name]
            moved.append((alias, new_mod, new_sym, rule_id))
        else:
            kept.append(alias)
    if not moved:
        return None

    # Fast path: every alias moves to the exact same module with the exact same name.
    target_modules = {m[1] for m in moved}
    if not kept and len(target_modules) == 1 and all(m[2] == m[0].name for m in moved):
        new_mod = moved[0][1]
        mod_tokens: list[tokenize.TokenInfo] = []
        seen_from = False
        for tok in node_tokens:
            if not seen_from:
                if tok.type == tokenize.NAME and tok.string == "from":
                    seen_from = True
                continue
            if tok.type == tokenize.NAME and tok.string == "import":
                break
            if tok.type in (tokenize.NAME, tokenize.OP):
                mod_tokens.append(tok)
        if not mod_tokens:
            return None
        return CodemodEdit(
            start=to_offset(*mod_tokens[0].start),
            end=to_offset(*mod_tokens[-1].end),
            replacement=new_mod,
            rule_id=moved[0][3],
            description=f"rewrite import module {node.module} -> {new_mod}",
        )

    # Otherwise rewrite the import statement cleanly if it contains no comments.
    if any(tok.type == tokenize.COMMENT for tok in node_tokens):
        return None

    indent = prefix
    statements: list[str] = []
    if kept:
        kept_str = ", ".join(
            f"{a.name} as {a.asname}" if a.asname else a.name for a in kept
        )
        statements.append(f"from {node.module} import {kept_str}")

    by_module: dict[str, list[str]] = {}
    for alias, new_mod, new_sym, _rule_id in moved:
        by_module.setdefault(new_mod, []).append(
            _format_alias(new_sym, alias.asname, alias.name)
        )
    for new_mod, formatted_names in by_module.items():
        statements.append(f"from {new_mod} import {', '.join(formatted_names)}")

    replacement = f"\n{indent}".join(statements)
    return CodemodEdit(
        start=start,
        end=end,
        replacement=replacement,
        rule_id=moved[0][3],
        description=f"rewrite import from {node.module}",
    )


def _device_info_kwarg_target(rule: Rule, kwarg: str) -> tuple[bool, str | None]:
    """Return ``(supported, replacement_kwarg_or_none_to_drop)``."""
    if kwarg not in DEVICE_INFO_KWARG_TRANSFORMS:
        return False, None
    matcher = rule.match or {}
    names = set(matcher.get("names", ()))
    if not names or not (names <= _DEVICE_INFO_CALLEES):
        return False, None
    expected = DEVICE_INFO_KWARG_TRANSFORMS[kwarg]
    if expected is not None and rule.replacement and rule.replacement != expected:
        return False, None
    return True, expected


def _apply_edits(text: str, edits: Sequence[CodemodEdit]) -> str:
    """Apply non-overlapping edits from end to start."""
    ordered = sorted(edits, key=lambda e: (e.start, e.end))
    filtered: list[CodemodEdit] = []
    last_end = -1
    for edit in ordered:
        if edit.start < last_end:
            # Overlapping edits are dropped rather than corrupting syntax.
            continue
        filtered.append(edit)
        last_end = edit.end

    out = text
    for edit in reversed(filtered):
        out = out[: edit.start] + edit.replacement + out[edit.end :]
    return out


def _partition_codemod_rules(
    rule_list: Sequence[Rule],
) -> tuple[list[Rule], list[Rule], list[Rule]]:
    hass_rules = [
        r for r in rule_list if (r.match or {}).get("type") == "call_hass_argument"
    ]
    import_rules = [
        r
        for r in rule_list
        if (r.match or {}).get("type") == "import_from"
        and is_valid_dotted_symbol(r.replacement)
    ]
    kwarg_rules = [
        r for r in rule_list if (r.match or {}).get("type") == "call_kwarg"
    ]
    return hass_rules, import_rules, kwarg_rules


def _cst_dotted_name(node: Any) -> str | None:
    if cst is None:
        return None
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        base = _cst_dotted_name(node.value)
        if base:
            return f"{base}.{node.attr.value}"
    return None


def _cst_looks_like_hass(node: Any) -> bool:
    if cst is None:
        return False
    if isinstance(node, cst.Name):
        return node.value in _HASS_ATTR_NAMES
    if isinstance(node, cst.Attribute):
        return node.attr.value in _HASS_ATTR_NAMES
    return False


def _cst_contains_comment(node: Any) -> bool:
    if cst is None:
        return False

    class _CommentFinder(cst.CSTVisitor):
        def __init__(self) -> None:
            self.found = False

        def visit_Comment(self, _node: Any) -> bool:
            self.found = True
            return False

    finder = _CommentFinder()
    node.visit(finder)
    return finder.found


if HAS_LIBCST:

    class _HaCodemodTransformer(cst.CSTTransformer):
        METADATA_DEPENDENCIES = (PositionProvider,)

        def __init__(
            self,
            imports: dict[str, str],
            allowed_by_line_rule: set[tuple[int, str]],
            hass_rules: Sequence[Rule],
            import_rules: Sequence[Rule],
            kwarg_rules: Sequence[Rule],
        ) -> None:
            self._imports = imports
            self._allowed = allowed_by_line_rule
            self._hass_rules = hass_rules
            self._import_rules = import_rules
            self._kwarg_rules = kwarg_rules
            self.edits: list[CodemodEdit] = []

        def leave_SimpleStatementLine(self, original_node: Any, updated_node: Any) -> Any:
            if not self._import_rules or len(original_node.body) != 1:
                return updated_node
            orig_imp = original_node.body[0]
            if (
                not isinstance(orig_imp, cst.ImportFrom)
                or orig_imp.relative
                or orig_imp.module is None
                or isinstance(orig_imp.names, cst.ImportStar)
            ):
                return updated_node
            mod_name = _cst_dotted_name(orig_imp.module)
            if not mod_name:
                return updated_node
            lineno = self.get_metadata(PositionProvider, orig_imp).start.line
            alias_syms = [
                sym for alias in orig_imp.names if (sym := _cst_dotted_name(alias.name))
            ]
            swaps = _collect_import_swaps(
                mod_name, alias_syms, lineno, self._import_rules, self._allowed
            )
            if not swaps:
                return updated_node

            moved: list[tuple[str, str | None, str, str, str]] = []
            kept: list[tuple[str, str | None]] = []
            for alias in orig_imp.names:
                sym = _cst_dotted_name(alias.name)
                if not sym:
                    return updated_node
                asname = (
                    alias.asname.name.value
                    if alias.asname is not None and isinstance(alias.asname.name, cst.Name)
                    else None
                )
                if sym in swaps:
                    new_mod, new_sym, rule_id = swaps[sym]
                    moved.append((sym, asname, new_mod, new_sym, rule_id))
                else:
                    kept.append((sym, asname))

            target_modules = {m[2] for m in moved}
            if not kept and len(target_modules) == 1 and all(m[3] == m[0] for m in moved):
                new_mod = moved[0][2]
                new_imp = updated_node.body[0].with_changes(
                    module=cst.parse_expression(new_mod)
                )
                self.edits.append(
                    CodemodEdit(
                        start=lineno,
                        end=lineno,
                        replacement=new_mod,
                        rule_id=moved[0][4],
                        description=f"rewrite import module {mod_name} -> {new_mod}",
                    )
                )
                return updated_node.with_changes(body=[new_imp])

            if _cst_contains_comment(original_node):
                return updated_node

            raw_lines: list[str] = []
            if kept:
                kept_str = ", ".join(
                    f"{sym} as {asname}" if asname else sym for sym, asname in kept
                )
                raw_lines.append(f"from {mod_name} import {kept_str}")
            by_module: dict[str, list[str]] = {}
            for sym, asname, new_mod, new_sym, _rule_id in moved:
                by_module.setdefault(new_mod, []).append(
                    _format_alias(new_sym, asname, sym)
                )
            for new_mod, formatted_names in by_module.items():
                raw_lines.append(f"from {new_mod} import {', '.join(formatted_names)}")

            stmt_lines = [cst.parse_statement(line) for line in raw_lines]
            if stmt_lines:
                stmt_lines[0] = stmt_lines[0].with_changes(
                    leading_lines=updated_node.leading_lines
                )
                stmt_lines[-1] = stmt_lines[-1].with_changes(
                    trailing_whitespace=updated_node.trailing_whitespace
                )
            self.edits.append(
                CodemodEdit(
                    start=lineno,
                    end=lineno,
                    replacement="\n".join(raw_lines),
                    rule_id=moved[0][4],
                    description=f"rewrite import from {mod_name}",
                )
            )
            return cst.FlattenSentinel(stmt_lines)

        def leave_Call(self, original_node: Any, updated_node: Any) -> Any:
            if not (self._hass_rules or self._kwarg_rules):
                return updated_node
            if isinstance(original_node.func, cst.Name):
                called = original_node.func.value
            elif isinstance(original_node.func, cst.Attribute):
                called = original_node.func.attr.value
            else:
                return updated_node

            lineno = self.get_metadata(PositionProvider, original_node).start.line
            arg_specs = [
                (
                    idx,
                    arg.keyword.value if arg.keyword is not None else None,
                    idx == 0
                    and arg.keyword is None
                    and not arg.star
                    and _cst_looks_like_hass(arg.value),
                )
                for idx, arg in enumerate(original_node.args)
            ]
            drop_indices, drop_rule_ids, rename_map = _collect_call_actions(
                called,
                lineno,
                arg_specs,
                lambda matcher: _module_matches(matcher, original_node.func, self._imports),
                self._hass_rules,
                self._kwarg_rules,
                self._allowed,
            )
            if not drop_indices and not rename_map:
                return updated_node
            if drop_indices and _cst_contains_comment(original_node):
                drop_indices.clear()
                if not rename_map:
                    return updated_node

            orig_last_comma = (
                original_node.args[-1].comma if original_node.args else cst.MaybeSentinel.DEFAULT
            )
            new_args: list[Any] = []
            for idx, arg in enumerate(updated_node.args):
                if idx in drop_indices:
                    self.edits.append(
                        CodemodEdit(
                            start=lineno,
                            end=lineno,
                            replacement="",
                            rule_id=drop_rule_ids[idx],
                            description="drop deprecated argument",
                        )
                    )
                    continue
                if idx in rename_map:
                    old_kw, new_kw, rule_id = rename_map[idx]
                    arg = arg.with_changes(keyword=arg.keyword.with_changes(value=new_kw))
                    self.edits.append(
                        CodemodEdit(
                            start=lineno,
                            end=lineno,
                            replacement=new_kw,
                            rule_id=rule_id,
                            description=f"rename keyword {old_kw} -> {new_kw}",
                        )
                    )
                new_args.append(arg)

            if not new_args:
                return updated_node.with_changes(
                    args=(),
                    whitespace_before_args=cst.SimpleWhitespace(""),
                )
            if drop_indices:
                new_args[-1] = new_args[-1].with_changes(comma=orig_last_comma)
            return updated_node.with_changes(args=tuple(new_args))


def _rewrite_with_libcst(
    path: str,
    text: str,
    imports: dict[str, str],
    allowed_by_line_rule: set[tuple[int, str]],
    hass_rules: Sequence[Rule],
    import_rules: Sequence[Rule],
    kwarg_rules: Sequence[Rule],
) -> CodemodResult:
    """Rewrite Python source using LibCST to preserve formatting and comments."""
    try:
        module = cst.parse_module(text)
    except cst.ParserSyntaxError:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=BACKEND_LIBCST
        )

    transformer = _HaCodemodTransformer(
        imports, allowed_by_line_rule, hass_rules, import_rules, kwarg_rules
    )
    rewritten = MetadataWrapper(module).visit(transformer).code
    if not transformer.edits or rewritten == text:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=BACKEND_LIBCST
        )
    try:
        ast.parse(rewritten, filename=path)
    except SyntaxError:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=BACKEND_LIBCST
        )
    return CodemodResult(
        path=path,
        original=text,
        rewritten=rewritten,
        edits=tuple(transformer.edits),
        backend=BACKEND_LIBCST,
    )


def rewrite_source(
    path: str,
    source: str | bytes,
    rules: Iterable[Rule],
    *,
    findings: Iterable[Finding] | None = None,
    backend: str = BACKEND_AUTO,
) -> CodemodResult:
    """Compute deterministic codemod edits for one Python file.

    Uses LibCST when available (preserving formatting, whitespace, and comments)
    and falls back to the stdlib span-preserving token rewriter when ``libcst``
    is absent or ``backend="stdlib"`` is selected.

    When ``findings`` is provided, only findings matching ``path`` (by rule id
    and line number) are rewritten, which preserves inline suppressions and
    CLI filters such as ``--ha-version`` or ``--diff-base``. When omitted,
    :func:`tools.rules_engine.match_source` is run over ``rules`` directly.
    """
    chosen_backend = select_backend(backend)
    if isinstance(source, bytes):
        text = source.decode("utf-8")
    else:
        text = source

    if not path.endswith(".py"):
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=chosen_backend
        )

    rule_list = [rule for rule in rules if rule.matchable]
    if not rule_list:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=chosen_backend
        )

    if findings is None:
        active_findings = match_source(path, text, rule_list)
    else:
        active_findings = [f for f in findings if f.file == path]

    if not active_findings:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=chosen_backend
        )

    allowed_by_line_rule = {(f.line, f.rule_id) for f in active_findings}
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=chosen_backend
        )

    imports = build_import_map(tree)
    hass_rules, import_rules, kwarg_rules = _partition_codemod_rules(rule_list)

    if chosen_backend == BACKEND_LIBCST:
        return _rewrite_with_libcst(
            path,
            text,
            imports,
            allowed_by_line_rule,
            hass_rules,
            import_rules,
            kwarg_rules,
        )

    tokens = _tokenize_source(text)
    if not tokens:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=BACKEND_STDLIB
        )

    to_offset = _line_byte_mapper(text)

    edits: list[CodemodEdit] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and import_rules and not node.level and node.module:
            swaps = _collect_import_swaps(
                node.module,
                [alias.name for alias in node.names],
                node.lineno,
                import_rules,
                allowed_by_line_rule,
            )
            if swaps:
                edit = _plan_import_edit(node, text, tokens, to_offset, swaps)
                if edit is not None:
                    edits.append(edit)
            continue

        if not isinstance(node, ast.Call):
            continue
        called = _called_name(node)
        if called is None:
            continue

        ordered_nodes = sorted(
            list(node.args) + list(node.keywords),
            key=lambda item: (item.lineno, item.col_offset),
        )
        arg_specs = [
            (
                idx,
                arg_node.arg if isinstance(arg_node, ast.keyword) else None,
                bool(node.args and arg_node is node.args[0] and _looks_like_hass(arg_node)),
            )
            for idx, arg_node in enumerate(ordered_nodes)
        ]
        drop_indices, rule_id_for_drop, rename_map = _collect_call_actions(
            called,
            node.lineno,
            arg_specs,
            lambda matcher, _f=node.func: _module_matches(matcher, _f, imports),
            hass_rules,
            kwarg_rules,
            allowed_by_line_rule,
        )

        if drop_indices or rename_map:
            edits.extend(
                _plan_call_edits(
                    node, tokens, to_offset, drop_indices, rename_map, rule_id_for_drop
                )
            )

    if not edits:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=BACKEND_STDLIB
        )

    rewritten = _apply_edits(text, edits)
    try:
        ast.parse(rewritten, filename=path)
    except SyntaxError:
        return CodemodResult(
            path=path, original=text, rewritten=text, edits=(), backend=BACKEND_STDLIB
        )

    applied = tuple(sorted(edits, key=lambda e: (e.start, e.end)))
    return CodemodResult(
        path=path,
        original=text,
        rewritten=rewritten,
        edits=applied,
        backend=BACKEND_STDLIB,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_container_verification(
    staged_dir: Path,
    rel_path: str,
    *,
    image: str,
    command: Sequence[str] | None = None,
    timeout: int = 60,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[bool, str]:
    """Run an ephemeral read-only container check against ``staged_dir``."""
    if not image or not image.strip():
        return False, "empty container image"
    inner_cmd = (
        list(command)
        if command is not None
        else ["python3", "-m", "py_compile", f"/workspace/{rel_path}"]
    )
    docker_argv = [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "-v",
        f"{staged_dir}:/workspace:ro",
        image.strip(),
        *inner_cmd,
    ]
    try:
        proc = runner(
            docker_argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"container verification error: {exc}"
    if proc.returncode == 0:
        return True, f"container {image.strip()} passed"
    stderr = (proc.stderr or proc.stdout or "").strip()
    detail = stderr.splitlines()[-1] if stderr else f"exit code {proc.returncode}"
    return False, f"container {image.strip()} failed: {detail}"


def verify_codemod_result(
    result: CodemodResult,
    rules: Iterable[Rule],
    *,
    original_findings: Iterable[Finding] | None = None,
    container_verifier: Callable[[Path, CodemodResult], tuple[bool, str]] | None = None,
    container_image: str | None = None,
    container_command: Sequence[str] | None = None,
    container_timeout: int = 60,
) -> VerifiedCodemodResult:
    """Verify one codemod result via AST parse, closed-loop re-scan, and optional container hook."""
    sha_before = _sha256_text(result.original)
    sha_after = _sha256_text(result.rewritten)
    rule_list = [rule for rule in rules if rule.matchable]

    if not result.changed:
        return VerifiedCodemodResult(
            result=result,
            verification=VerificationReport(
                syntax_ok=True,
                rescan_ok=False,
                cleared_rules=(),
                remaining_findings=0,
                introduced_findings=0,
                failure_reason="no edits applied",
            ),
            sha256_before=sha_before,
            sha256_after=sha_after,
        )

    try:
        ast.parse(result.rewritten, filename=result.path)
    except SyntaxError as exc:
        return VerifiedCodemodResult(
            result=result,
            verification=VerificationReport(
                syntax_ok=False,
                rescan_ok=False,
                cleared_rules=(),
                remaining_findings=0,
                introduced_findings=0,
                failure_reason=f"syntax error: {exc.msg}",
            ),
            sha256_before=sha_before,
            sha256_after=sha_after,
        )

    before = (
        match_source(result.path, result.original, rule_list)
        if original_findings is None
        else [f for f in original_findings if f.file == result.path]
    )
    after = match_source(result.path, result.rewritten, rule_list)
    before_counts = Counter(f.rule_id for f in before)
    after_counts = Counter(f.rule_id for f in after)

    edited_rules = sorted({edit.rule_id for edit in result.edits})
    cleared_rules = tuple(
        rid for rid in edited_rules if after_counts[rid] < before_counts[rid]
    )
    introduced = sum(
        max(0, count - before_counts[rid]) for rid, count in after_counts.items()
    )
    rescan_ok = bool(
        edited_rules
        and len(cleared_rules) == len(edited_rules)
        and introduced == 0
    )
    failure_reason = ""
    if not rescan_ok:
        if introduced:
            failure_reason = f"re-scan introduced {introduced} new finding(s)"
        else:
            uncleared = [rid for rid in edited_rules if rid not in cleared_rules]
            failure_reason = f"re-scan did not clear targeted rule(s): {', '.join(uncleared)}"

    container_verified: bool | None = None
    container_detail = "skipped"
    if rescan_ok and (container_verifier is not None or container_image):
        with tempfile.TemporaryDirectory(prefix="breakage-radar-verify-") as tmp:
            staged_root = Path(tmp)
            staged_file = staged_root / result.path
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            staged_file.write_text(result.rewritten, encoding="utf-8")
            if container_verifier is not None:
                container_verified, container_detail = container_verifier(
                    staged_root, result
                )
            elif container_image:
                container_verified, container_detail = run_container_verification(
                    staged_root,
                    result.path,
                    image=container_image,
                    command=container_command,
                    timeout=container_timeout,
                )
            if container_verified is False and not failure_reason:
                failure_reason = container_detail

    return VerifiedCodemodResult(
        result=result,
        verification=VerificationReport(
            syntax_ok=True,
            rescan_ok=rescan_ok,
            cleared_rules=cleared_rules,
            remaining_findings=len(after),
            introduced_findings=introduced,
            container_verified=container_verified,
            container_detail=container_detail,
            failure_reason=failure_reason,
        ),
        sha256_before=sha_before,
        sha256_after=sha_after,
    )


def verify_and_rewrite_source(
    path: str,
    source: str | bytes,
    rules: Iterable[Rule],
    *,
    findings: Iterable[Finding] | None = None,
    backend: str = BACKEND_AUTO,
    container_verifier: Callable[[Path, CodemodResult], tuple[bool, str]] | None = None,
    container_image: str | None = None,
    container_command: Sequence[str] | None = None,
    container_timeout: int = 60,
) -> VerifiedCodemodResult:
    """Rewrite one Python file and run closed-loop verification on the patch."""
    rule_list = list(rules)
    result = rewrite_source(path, source, rule_list, findings=findings, backend=backend)
    return verify_codemod_result(
        result,
        rule_list,
        original_findings=findings,
        container_verifier=container_verifier,
        container_image=container_image,
        container_command=container_command,
        container_timeout=container_timeout,
    )


def build_repairs_patch_pack(
    domain: str,
    verified_results: Iterable[VerifiedCodemodResult],
    *,
    target_release: str = "",
    ha_version: str = "",
    repository: str = "",
) -> dict[str, Any]:
    """Build a local Home Assistant Repairs patch pack from verified patches only."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    cleared_rules: set[str] = set()
    backends: set[str] = set()

    for item in verified_results:
        if not item.result.changed:
            continue
        if item.verified:
            accepted.append(item.to_patch_entry())
            cleared_rules.update(item.verification.cleared_rules)
            backends.add(item.result.backend)
        else:
            rejected.append(
                {
                    "path": item.result.path,
                    "backend": item.result.backend,
                    "reason": item.verification.failure_reason or "verification failed",
                    "verification": item.verification.to_dict(),
                }
            )

    return {
        "schema": PATCH_PACK_SCHEMA,
        "kind": "local_repairs_patch_pack",
        "domain": domain,
        "repository": repository,
        "target_release": target_release,
        "ha_version": ha_version,
        "outbound_pr_enabled": False,
        "verified_files": len(accepted),
        "cleared_rules": sorted(cleared_rules),
        "backends": sorted(backends),
        "patches": accepted,
        "rejected": rejected,
    }


def write_repairs_patch_pack(pack: dict[str, Any], out_path: Path) -> Path:
    """Write a local Home Assistant Repairs patch pack JSON file on disk."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(pack, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return out_path


def parse_repo_allowlist(raw: Iterable[str] | str | Path | None) -> frozenset[str]:
    """Parse an explicit ``owner/repo`` allowlist, rejecting wildcards and invalid entries."""
    if raw is None:
        return frozenset()
    tokens: list[str] = []
    if isinstance(raw, Path):
        if not raw.is_file():
            raise AllowlistError(f"Allowlist file not found: {raw}")
        for line in raw.read_text(encoding="utf-8").splitlines():
            cleaned = line.split("#", 1)[0].strip()
            if cleaned:
                tokens.append(cleaned)
    elif isinstance(raw, str):
        tokens.extend(part.strip() for part in raw.split(",") if part.strip())
    else:
        for item in raw:
            candidate_path = Path(item)
            if "/" not in item and "\\" not in item and candidate_path.is_file():
                tokens.extend(parse_repo_allowlist(candidate_path))
                continue
            if item.endswith((".txt", ".list")) and candidate_path.is_file():
                tokens.extend(parse_repo_allowlist(candidate_path))
                continue
            tokens.extend(part.strip() for part in item.split(",") if part.strip())

    allowed: set[str] = set()
    for token in tokens:
        if "*" in token or not _REPO_SLUG_RE.match(token):
            raise AllowlistError(
                f"Invalid allowlist entry {token!r}: explicit 'owner/repo' entries only "
                "(wildcards are forbidden)."
            )
        allowed.add(token.lower())
    return frozenset(allowed)


def require_allowlisted_repo(
    repo_full_name: str, allowlist: Iterable[str] | str | Path | None
) -> str:
    """Enforce that outbound PR generation targets only an explicitly allowlisted repo."""
    normalized = (repo_full_name or "").strip()
    if "*" in normalized or not _REPO_SLUG_RE.match(normalized):
        raise AllowlistError(
            f"Invalid target repository {repo_full_name!r}; expected explicit 'owner/repo'."
        )
    allowed = parse_repo_allowlist(allowlist)
    if not allowed:
        raise AllowlistError(
            "Outbound PR helper is disabled by default; pass an explicit --allowlist "
            f"containing '{normalized}' to opt in. Local Repairs patch packs require no allowlist."
        )
    if normalized.lower() not in allowed:
        raise AllowlistError(
            f"Repository '{normalized}' is not in the explicit --allowlist; "
            "refusing to prepare an unsolicited third-party PR."
        )
    return normalized


def build_allowlisted_pr_draft(
    repo_full_name: str,
    patch_pack: dict[str, Any],
    *,
    allowlist: Iterable[str] | str | Path | None,
) -> dict[str, Any]:
    """Prepare a dry-run PR draft payload strictly for an explicitly allowlisted repo."""
    repo = require_allowlisted_repo(repo_full_name, allowlist)
    patches = list(patch_pack.get("patches") or ())
    if patch_pack.get("schema") != PATCH_PACK_SCHEMA or not patches:
        raise ValueError("Cannot build PR draft without verified patches in patch_pack.")
    if not all((p.get("verification") or {}).get("verified") is True for p in patches):
        raise ValueError("Refusing to build PR draft from unverified patches.")

    cleared = list(patch_pack.get("cleared_rules") or ())
    domain = str(patch_pack.get("domain") or repo.split("/", 1)[1])
    combined_diff = "".join(str(p.get("unified_diff") or "") for p in patches)
    title = f"Fix Home Assistant deprecated API usage in {domain}"
    body_lines = [
        "## Summary",
        "",
        f"Applies {len(patches)} verified deterministic codemod patch(es) for `{domain}`.",
        "",
        "### Cleared rules",
        *(f"- `{rule_id}`" for rule_id in cleared),
        "",
        "### Verification",
        "- Syntax/AST parse check passed.",
        "- Closed-loop Breakage Radar re-scan confirmed targeted findings cleared with zero regressions.",
    ]
    return {
        "schema": PATCH_PACK_SCHEMA,
        "repo": repo,
        "allowlisted": True,
        "auto_submitted": False,
        "title": title,
        "body": "\n".join(body_lines) + "\n",
        "cleared_rules": cleared,
        "verified_files": len(patches),
        "unified_diff": combined_diff,
    }
