"""Deterministic, stdlib-only codemods for mechanically safe HA deprecations.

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
"""

from __future__ import annotations

import ast
import difflib
import io
import keyword
import tokenize
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from tools.rules_engine import (
    Finding,
    Rule,
    build_import_map,
    match_source,
)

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


def _looks_like_hass(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id in ("hass", "_hass")
    if isinstance(node, ast.Attribute):
        return node.attr in ("hass", "_hass")
    return False


def _module_matches(matcher: dict, node: ast.Call, name: str, imports: dict[str, str]) -> bool:
    modules = matcher.get("modules")
    if not modules:
        return True
    allowed = set(modules)
    if isinstance(node.func, ast.Name):
        fq = imports.get(node.func.id)
        if fq is None:
            return False
        mod = fq.rsplit(".", 1)[0] if "." in fq else ""
        return mod in allowed
    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        fq = imports.get(node.func.value.id)
        return fq in allowed
    return False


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


def rewrite_source(
    path: str,
    source: str | bytes,
    rules: Iterable[Rule],
    *,
    findings: Iterable[Finding] | None = None,
) -> CodemodResult:
    """Compute deterministic codemod edits for one Python file.

    When ``findings`` is provided, only findings matching ``path`` (by rule id
    and line number) are rewritten, which preserves inline suppressions and
    CLI filters such as ``--ha-version`` or ``--diff-base``. When omitted,
    :func:`tools.rules_engine.match_source` is run over ``rules`` directly.
    """
    if isinstance(source, bytes):
        text = source.decode("utf-8")
    else:
        text = source

    if not path.endswith(".py"):
        return CodemodResult(path=path, original=text, rewritten=text, edits=())

    rule_list = [rule for rule in rules if rule.matchable]
    if not rule_list:
        return CodemodResult(path=path, original=text, rewritten=text, edits=())

    if findings is None:
        active_findings = match_source(path, text, rule_list)
    else:
        active_findings = [f for f in findings if f.file == path]

    if not active_findings:
        return CodemodResult(path=path, original=text, rewritten=text, edits=())

    allowed_by_line_rule = {(f.line, f.rule_id) for f in active_findings}
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError:
        return CodemodResult(path=path, original=text, rewritten=text, edits=())

    tokens = _tokenize_source(text)
    if not tokens:
        return CodemodResult(path=path, original=text, rewritten=text, edits=())

    to_offset = _line_byte_mapper(text)
    imports = build_import_map(tree)

    hass_rules = [
        r for r in rule_list
        if (r.match or {}).get("type") == "call_hass_argument"
    ]
    import_rules = [
        r for r in rule_list
        if (r.match or {}).get("type") == "import_from"
        and is_valid_dotted_symbol(r.replacement)
    ]
    kwarg_rules = [
        r for r in rule_list
        if (r.match or {}).get("type") == "call_kwarg"
    ]

    edits: list[CodemodEdit] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and import_rules and not node.level and node.module:
            swaps: dict[str, tuple[str, str, str]] = {}
            for rule in import_rules:
                if (node.lineno, rule.id) not in allowed_by_line_rule:
                    continue
                matcher = rule.match or {}
                if node.module not in set(matcher.get("modules", ())):
                    continue
                target_names = set(matcher.get("names", ()))
                new_mod, new_sym = rule.replacement.rsplit(".", 1)  # type: ignore[union-attr]
                for alias in node.names:
                    if alias.name in target_names and alias.name not in swaps:
                        swaps[alias.name] = (new_mod, new_sym, rule.id)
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
        drop_indices: set[int] = set()
        rule_id_for_drop: dict[int, str] = {}
        rename_map: dict[int, tuple[str, str, str]] = {}

        for rule in hass_rules:
            if (node.lineno, rule.id) not in allowed_by_line_rule:
                continue
            matcher = rule.match or {}
            if called not in set(matcher.get("names", ())):
                continue
            if not _module_matches(matcher, node, called, imports):
                continue
            for idx, arg_node in enumerate(ordered_nodes):
                if isinstance(arg_node, ast.keyword) and arg_node.arg == "hass":
                    drop_indices.add(idx)
                    rule_id_for_drop[idx] = rule.id
                elif (
                    node.args
                    and arg_node is node.args[0]
                    and _looks_like_hass(arg_node)
                ):
                    drop_indices.add(idx)
                    rule_id_for_drop[idx] = rule.id

        existing_kw_names = {k.arg for k in node.keywords if k.arg is not None}
        for rule in kwarg_rules:
            if (node.lineno, rule.id) not in allowed_by_line_rule:
                continue
            matcher = rule.match or {}
            if called not in set(matcher.get("names", ())):
                continue
            if not _module_matches(matcher, node, called, imports):
                continue
            wanted_kws = set(matcher.get("kwargs", ()))
            if matcher.get("kwarg"):
                wanted_kws.add(matcher["kwarg"])
            for idx, arg_node in enumerate(ordered_nodes):
                if not isinstance(arg_node, ast.keyword) or arg_node.arg not in wanted_kws:
                    continue
                ok, new_kw = _device_info_kwarg_target(rule, arg_node.arg)
                if not ok:
                    continue
                if new_kw is None:
                    drop_indices.add(idx)
                    rule_id_for_drop[idx] = rule.id
                elif new_kw not in existing_kw_names:
                    rename_map[idx] = (arg_node.arg, new_kw, rule.id)
                    existing_kw_names.add(new_kw)

        if drop_indices or rename_map:
            edits.extend(
                _plan_call_edits(
                    node, tokens, to_offset, drop_indices, rename_map, rule_id_for_drop
                )
            )

    if not edits:
        return CodemodResult(path=path, original=text, rewritten=text, edits=())

    rewritten = _apply_edits(text, edits)
    try:
        ast.parse(rewritten, filename=path)
    except SyntaxError:
        return CodemodResult(path=path, original=text, rewritten=text, edits=())

    applied = tuple(sorted(edits, key=lambda e: (e.start, e.end)))
    return CodemodResult(path=path, original=text, rewritten=rewritten, edits=applied)
