"""The AST matching engine.

A *rule* says "this piece of Python stops working in Home Assistant release X".
A *matcher* is the machine-checkable half of a rule.  :func:`match_source` runs
every matcher over one parsed file and yields findings.

Twelve matcher types cover every deprecation Breakage Radar currently ships,
plus JavaScript and manifest requirement checks:

``moduledef``          a module-level ``def``/``async def`` with one of ``names``
``classbase``          a ``class`` whose base list mentions one of ``bases``
``attr``               a property or ``_attr_`` assignment named in ``names``
``entity_member``      a class member in ``names`` on a subclass of an exact
                       imported base, unless it also provides a replacement
``attr_access``        reading ``something.<name>`` for a name in ``names``
``attr_access_typed``  ``attr_access`` restricted to receivers proved, by
                       single-file inference, to hold an object from the
                       helper module the matcher names
``container_use``      a *deprecated use* of a container attribute on such a
                       proved receiver -- subscription, a lookup method or
                       string membership on ``registry.devices``, where
                       iterating the very same container is still supported
``call``               a call to one of ``names`` (bare or attribute access)
``call_kwarg``         a call to one of ``names`` passing any keyword in ``kwargs``
``call_missing_kwarg`` a call to one of ``names`` *not* passing keyword ``kwarg``,
                       optionally only where every keyword in ``requires`` *is*
                       passed -- core arms some of these checks conditionally
``call_missing_arg_key``
                       a call to one of ``names`` whose mapping argument (``arg``,
                       ``arg_index``) provably does not set ``key``. For options
                       core takes inside a ``TypedDict`` argument rather than as
                       keywords, where a missing key is not visible on the call
``call_hass_argument`` a call to one of ``names`` that passes ``hass`` (first
                       positional or keyword) -- for ``@deprecated_hass_argument``,
                       where the *argument* is deprecated, not the function
``import_from``        ``from <module in modules> import <name in names>`` --
                       for ``_DEPRECATED_X = DeprecatedAlias(...)``, where the
                       import itself is what breaks and the module is the rule
``js``                 an anchored ``token`` in JavaScript/TypeScript source --
                       for the device-registry WebSocket API, which breaks
                       Lovelace cards rather than Python integrations. Handled
                       by :func:`match_js_source`, never by :func:`match_source`
``manifest_requirement``
                       a conflicting Python package pin in ``manifest.json``
                       ``requirements`` against Core ``package_constraints.txt``.
                       Handled by :func:`match_manifest_source`

Every matcher may additionally be constrained with ``files`` (a list of exact
basenames, e.g. ``["device_tracker.py"]``), ``attr`` matchers with
``in_class_base`` (the enclosing class must derive from one of these names,
resolved through the file's import aliases and through one level of local
subclassing), and ``call`` matchers with ``not_awaited`` (skip awaited calls,
for symbols Home Assistant defines with a plain ``def``). Those constraints
are what keep the false-positive rate at zero on lookalike code -- see
``tests/test_scanner.py``.

Standard library only: this module is imported by the crawler and vendored
byte-for-byte at ``custom_components/breakage_radar/rules_engine.py``, where the
Home Assistant integration runs the exact same matchers over the user's own
installed code. ``tests/test_local_scan.py`` asserts the two copies never drift.
"""

from __future__ import annotations

import ast
import base64
import binascii
import hashlib
import io
import json
import posixpath
import re
import tarfile
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

MATCHER_TYPES = frozenset(
    {
        "moduledef",
        "classbase",
        "attr",
        "entity_member",
        "attr_access",
        "attr_access_typed",
        "container_use",
        "call",
        "call_kwarg",
        "call_missing_kwarg",
        "call_missing_arg_key",
        "call_hass_argument",
        "import",
        "import_from",
        "js",
        "manifest_requirement",
    }
)

#: Bumped whenever matching semantics change. It is folded into the crawl's
#: rules hash, so an engine change forces a rescan instead of leaving stale
#: findings that the current engine would no longer produce.
ENGINE_VERSION = 27

VERSION_RE = re.compile(r"^\d{4}\.\d+(?:\.\d+)?$")


@dataclass(frozen=True)
class Rule:
    """One "X breaks in release Y" statement."""

    id: str
    kind: str
    symbol: str
    message: str
    breaks_in: str
    source: str
    origin: str = "core-ast"
    confidence: str = "medium"
    match: dict[str, Any] | None = None
    replacement: str | None = None
    #: Release from which the deprecated API reports at runtime -- a logged
    #: warning for a custom integration. Only set when it is earlier than
    #: ``breaks_in``; ``breaks_in`` stays the one release that orders, buckets
    #: and retires a rule.
    reports_in: str | None = None
    #: What to paste into the upstream issue search instead of the reduced
    #: symbol. Set it when that reduction is a word repositories use for
    #: something else: "devices" finds every unrelated device bug there is.
    search: str | None = None

    @property
    def matchable(self) -> bool:
        return bool(self.match) and self.match.get("type") in MATCHER_TYPES

    @property
    def minified_safe(self) -> bool:
        return bool(self.match and self.match.get("minified_safe"))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "symbol": self.symbol,
            "message": self.message,
            "breaks_in": self.breaks_in,
            "source": self.source,
            "origin": self.origin,
            "confidence": self.confidence,
            "matchable": self.matchable,
        }
        if self.replacement:
            payload["replacement"] = self.replacement
        if self.reports_in:
            payload["reports_in"] = self.reports_in
        if self.search:
            payload["search"] = self.search
        if self.match:
            payload["match"] = self.match
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Rule:
        return cls(
            id=payload["id"],
            kind=payload.get("kind", "call"),
            symbol=payload.get("symbol", ""),
            message=payload.get("message", ""),
            breaks_in=payload["breaks_in"],
            source=payload.get("source", ""),
            origin=payload.get("origin", "core-ast"),
            confidence=payload.get("confidence", "medium"),
            match=payload.get("match"),
            replacement=payload.get("replacement"),
            reports_in=payload.get("reports_in"),
            search=payload.get("search"),
        )


@dataclass(frozen=True)
class Finding:
    rule_id: str
    breaks_in: str
    file: str
    line: int
    confidence: str
    symbol: str = ""
    uncertainty: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "breaks_in": self.breaks_in,
            "file": self.file,
            "line": self.line,
            "confidence": self.confidence,
            **({"uncertainty": self.uncertainty} if self.uncertainty else {}),
        }


def clip(text: str, limit: int) -> str:
    """``text`` shortened to a whole word, with an ellipsis when it was cut.

    Rule messages quote the post they came from, so a hard cut lands inside a
    quotation often enough to be what a reader sees.
    """
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:.") + "..."


def search_term(symbol: str) -> str:
    """The searchable part of a rule symbol.

    ``DeviceRegistry.async_get_device`` and
    ``async_import_statistics(missing metadata)`` both reduce to the bare
    function name, which is what someone would paste into an issue.
    """
    return symbol.split("(")[0].strip().split(".")[-1].strip()


def rule_search_term(rule: dict[str, Any]) -> str:
    """What to search an integration's own repository for, given a rule payload."""
    return (rule.get("search") or "").strip() or search_term(rule.get("symbol") or "")


@dataclass
class ScanStats:
    """Counters a caller can surface instead of silently swallowing problems."""

    files_scanned: int = 0
    syntax_errors: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# version helpers
# --------------------------------------------------------------------------- #


def parse_version(version: str) -> tuple[int, ...]:
    """``"2027.5.0"`` -> ``(2027, 5, 0)``. Unparseable input sorts last."""
    parts: list[int] = []
    for chunk in version.split("."):
        digits = re.match(r"\d+", chunk)
        parts.append(int(digits.group()) if digits else 0)
    if not parts:
        return (9999,)
    return tuple(parts)


def normalise_version(version: str) -> str:
    """Collapse ``2027.8.0`` to the release label ``2027.8``."""
    parts = version.split(".")
    if len(parts) >= 2:
        return f"{parts[0]}.{parts[1]}"
    return version


def _release_key(version: str) -> tuple[int, ...]:
    """Sortable key for a release label, ignoring any patch part."""
    return parse_version(normalise_version(version))


def is_future(breaks_in: str, current: str) -> bool:
    """True when ``breaks_in`` is a release strictly after ``current``."""
    return _release_key(breaks_in) > _release_key(current)


def is_pending(breaks_in: str, core_version: str) -> bool:
    """True when the removal has not reached the version compared against.

    The crawler passes the earliest release nobody runs yet (resolved from the
    newest release on PyPI, or dev minus one without a network -- see
    ``tools/release.py``), so a removal landing in that release is still ahead
    of every user and the most urgent thing the tool has. The local scan passes
    the running version, so a removal landing in it is already biting and must
    stay matched. Compare a *running* version's future with :func:`is_future`.
    """
    return _release_key(breaks_in) >= _release_key(core_version)


def reports_before_removal(reports_in: str | None, breaks_in: str) -> bool:
    """True when a rule names a runtime-report release ahead of its removal.

    An API that starts logging a warning in one release and disappears in a
    later one has two dates worth showing. One that only reports in the
    release it is removed in has one, and renders as every other rule does.
    """
    return bool(reports_in) and _release_key(reports_in) < _release_key(breaks_in)


# --------------------------------------------------------------------------- #
# matching
# --------------------------------------------------------------------------- #


def _basename(path: str) -> str:
    return PurePosixPath(path).name


def base_names(node: ast.ClassDef, imports: dict[str, str] | None = None) -> set[str]:
    """Names in a class's base list, both ``Foo`` and ``mod.Foo`` forms.

    ``imports`` adds the name a base was imported under upstream, so
    ``from homeassistant.components.vacuum import StateVacuumEntity as Base``
    followed by ``class MyVacuum(Base)`` still names ``StateVacuumEntity``.
    """
    names: set[str] = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
        elif isinstance(base, ast.Subscript):  # Generic[...] style bases
            inner = base.value
            if isinstance(inner, ast.Name):
                names.add(inner.id)
            elif isinstance(inner, ast.Attribute):
                names.add(inner.attr)
    if imports:
        for name in sorted(names):
            dotted = imports.get(name)
            # A relative import is the repository's own class, never core's,
            # however suggestive the name it was bound to.
            if dotted and not dotted.startswith("."):
                names.add(dotted.rsplit(".", 1)[-1])
    return names


def _called_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _dotted(node: ast.expr) -> str | None:
    """``a.b.c`` -> ``"a.b.c"``; anything dynamic -> ``None``."""
    parts: list[str] = []
    current: ast.expr = node
    while True:
        if isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        elif isinstance(current, ast.NamedExpr):
            current = current.target
        else:
            break
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def resolve_imported_name(node: ast.expr, bindings: dict[str, str]) -> str | None:
    if (dotted := _dotted(node)) is None:
        return None
    head, dot, tail = dotted.partition(".")
    return f"{bindings[head]}{dot}{tail}" if head in bindings else None


def build_import_map(tree: ast.Module, *, top_level: bool = False) -> dict[str, str]:
    """Map every locally bound name to the dotted path it refers to.

    ``from homeassistant.helpers.entity import async_generate_entity_id``
        -> ``{"async_generate_entity_id": "homeassistant.helpers.entity.async_generate_entity_id"}``
    ``from homeassistant.helpers import entity_registry as er``
        -> ``{"er": "homeassistant.helpers.entity_registry"}``

    This is what lets a rule distinguish ``entity_registry.async_generate_entity_id``
    (deprecated in 2027.2) from ``entity.async_generate_entity_id`` (not
    deprecated) -- two different functions that share a name.

    ``top_level`` limits the map to module imports and discards bindings that
    later statements can replace. Use it when proving a module's exports.
    """
    if not top_level:
        return _import_bindings(ast.walk(tree))
    bindings: dict[str, str] = {}
    def resolve(expr: ast.expr) -> str | None:
        return resolve_imported_name(expr, bindings)

    for stmt in _runtime_statements(tree.body, resolve):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            bindings.update(_import_bindings([stmt]))
        else:
            names = (
                _namespace_changes(stmt)
                if isinstance(stmt, (*_CONDITIONAL_SCOPE, ast.Delete, ast.AugAssign))
                else _class_namespace_names(stmt)
            )
            for name in names:
                bindings.pop(name, None)
    return bindings


def _import_bindings(nodes: Iterable[ast.AST]) -> dict[str, str]:
    bindings: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bindings[alias.asname] = alias.name
                else:
                    bindings.setdefault(alias.name.split(".")[0], alias.name.split(".")[0])
                bindings.setdefault(alias.name, alias.name)
        elif isinstance(node, ast.ImportFrom):
            # A relative import is recorded with its leading dots so it resolves
            # to something that can never equal a Home Assistant module -- that
            # is what makes ``from .my_registry import async_get_device`` a
            # non-match instead of an unresolved guess.
            module = ("." * node.level) + (node.module or "")
            for alias in node.names:
                bindings[alias.asname or alias.name] = (
                    f"{module}.{alias.name}" if module else alias.name
                )
    return bindings


def _resolve_callable_module(
    func: ast.expr, symbol: str, imports: dict[str, str]
) -> str | None:
    """Fully-qualified path of a callable expression, or ``None`` if dynamic."""
    if isinstance(func, ast.Name):
        return imports.get(func.id)
    if isinstance(func, ast.Attribute):
        dotted = _dotted(func.value)
        if dotted is None:
            return None
        head, _, tail = dotted.partition(".")
        base = imports.get(head)
        if base is None:
            return None
        prefix = f"{base}.{tail}" if tail else base
        return f"{prefix}.{symbol}"
    return None


def _resolve_call_module(
    node: ast.Call, symbol: str, imports: dict[str, str]
) -> str | None:
    """Fully-qualified path of the thing being called, or ``None`` if dynamic."""
    return _resolve_callable_module(node.func, symbol, imports)


def _callable_module_allowed(
    matcher: dict[str, Any],
    func: ast.expr,
    symbol: str,
    imports: dict[str, str],
) -> bool:
    """Enforce a matcher's optional ``modules`` constraint for a callable."""
    modules = matcher.get("modules")
    if not modules:
        return True
    resolved = _resolve_callable_module(func, symbol, imports)
    if resolved is None:
        if isinstance(func, ast.Name):
            # A bare ``foo(...)`` that is not imported from the deprecated
            # module is a local definition or a relative import: not our symbol.
            return False
        # e.g. ``registry.async_get_device(...)`` -- the receiver is a runtime
        # object, so the import graph cannot prove anything either way.
        return bool(matcher.get("allow_unresolved_attribute"))
    return any(
        resolved == f"{module}.{symbol}" or resolved == module for module in modules
    )


def _module_allowed(
    matcher: dict[str, Any], node: ast.Call, symbol: str, imports: dict[str, str]
) -> bool:
    """Enforce a matcher's optional ``modules`` constraint."""
    return _callable_module_allowed(matcher, node.func, symbol, imports)


def _iter_classes(tree: ast.Module) -> Iterator[ast.ClassDef]:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            yield node


def _file_allowed(matcher: dict[str, Any], path: str) -> bool:
    allowed = matcher.get("files")
    if not allowed:
        return True
    return _basename(path) in set(allowed)


def decorated_as_property(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name) and target.id in (
            "property",
            "cached_property",
        ):
            return True
        if isinstance(target, ast.Attribute) and target.attr in (
            "property",
            "cached_property",
            "setter",
        ):
            return True
    return False


def _match_moduledef(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.stmt, str]]:
    names = set(matcher.get("names", ()))
    for node in tree.body:  # direct children only -> never a method
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in names:
                yield node, node.name


_ICLOUD3_YAML_NOTICE = tuple(
    ast.dump(statement)
    for statement in ast.parse(
        "Gb.ha_config_platform_stmt = True if config.get('platform') == 'icloud3' else False\n"
        "return True\n"
    ).body
)
_ICLOUD3_ENTITY_CALLBACK = ast.dump(
    ast.parse("Gb.async_add_entities_device_tracker = async_add_entities").body[0]
)


def _single_plain_async_def(
    tree: ast.Module, name: str, args: tuple[str, ...]
) -> ast.AsyncFunctionDef | None:
    definitions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    if len(definitions) != 1:
        return None
    node = definitions[0]
    if (
        not isinstance(node, ast.AsyncFunctionDef)
        or node.decorator_list
        or node.args.posonlyargs
        or node.args.kwonlyargs
        or node.args.vararg
        or node.args.kwarg
        or tuple(arg.arg for arg in node.args.args) != args
    ):
        return None
    return node


def _icloud3_yaml_notice_line(tree: ast.Module) -> int | None:
    """Recognize the audited v3.8.0 YAML notice, not arbitrary dual-mode trackers."""
    entry = _single_plain_async_def(tree, "async_setup_entry", ("hass", "entry", "async_add_entities"))
    notice = _single_plain_async_def(
        tree, "async_setup_scanner", ("hass", "config", "see", "discovery_info")
    )
    imports = _import_bindings(tree.body)
    if (
        entry is None
        or notice is None
        or imports.get("Gb") != ".global_variables.GlobalVariables"
        or imports.get("TrackerEntity") != "homeassistant.components.device_tracker.TrackerEntity"
        or not any(
            isinstance(node, ast.ClassDef)
            and any(isinstance(base, ast.Name) and base.id == "TrackerEntity" for base in node.bases)
            for node in tree.body
        )
    ):
        return None
    body = notice.body[1:] if ast.get_docstring(notice) is not None else notice.body
    if tuple(map(ast.dump, body)) != _ICLOUD3_YAML_NOTICE:
        return None
    for statement in entry.body:
        if isinstance(statement, (ast.Return, ast.Raise)):
            break
        if ast.dump(statement) == _ICLOUD3_ENTITY_CALLBACK:
            return notice.lineno
    return None


def _match_classbase(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.ClassDef, str]]:
    wanted = sorted(set(matcher.get("bases", ())))
    modules = set(matcher.get("modules", ()))
    for node in _iter_classes(tree):
        if not modules:
            hit = base_names(node, imports) & set(wanted)
            if hit:
                yield node, sorted(hit)[0]
            continue
        for base in node.bases:
            target = base.value if isinstance(base, ast.Subscript) else base
            resolved = resolve_imported_name(target, imports)
            if resolved is None:
                continue
            hit_name = next(
                (
                    name
                    for name in wanted
                    if any(
                        resolved == f"{module}.{name}" or resolved == module
                        for module in modules
                    )
                ),
                None,
            )
            if hit_name is not None:
                yield node, hit_name
                break


def _inherited_bases(tree: ast.Module, imports: dict[str, str]) -> dict[str, set[str]]:
    """Base names per class, following a base defined in the same file once.

    ``class Middle(StateVacuumEntity)`` then ``class MyVacuum(Middle)`` puts
    ``StateVacuumEntity`` on ``MyVacuum`` too. One level only: a chain that
    leaves the file cannot be resolved from the file, and undercounting is the
    side to be wrong on.
    """
    direct = {node.name: base_names(node, imports) for node in _iter_classes(tree)}
    return {
        name: bases | set().union(*(direct.get(b, set()) for b in bases if b != name))
        for name, bases in direct.items()
    }


def _match_attr(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.stmt, str]]:
    names = set(matcher.get("names", ()))
    methods = set(matcher.get("methods", ()))
    attr_names = {f"_attr_{name}" for name in names}
    required_bases = set(matcher.get("in_class_base", ()))
    inherited = _inherited_bases(tree, imports) if required_bases else {}

    for node in _iter_classes(tree):
        if required_bases and not (inherited.get(node.name, set()) & required_bases):
            continue
        body_defs = {
            id(stmt)
            for stmt in node.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for child in ast.walk(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name in names and decorated_as_property(child):
                    yield child, child.name
                elif (
                    id(child) in body_defs
                    and child.name in methods
                    and not decorated_as_property(child)
                ):
                    yield child, child.name
            elif isinstance(child, ast.Assign):
                for target in child.targets:
                    name = _assign_target_name(target)
                    if name and name in attr_names:
                        yield child, name
            elif isinstance(child, ast.AnnAssign):
                name = _assign_target_name(child.target)
                if name and name in attr_names:
                    yield child, name


def _assign_target_name(target: ast.expr) -> str | None:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _class_namespace_names(node: ast.stmt) -> Iterator[str]:
    """Names bound by a direct statement, not annotations or instance writes."""
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        yield node.name
    elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            yield from _bound_target_names(target)
    elif isinstance(node, ast.AugAssign):
        yield from _bound_target_names(node.target)
    elif isinstance(node, ast.TypeAlias):
        yield node.name.id
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        for alias in node.names:
            if alias.name != "*":
                yield alias.asname or alias.name.partition(".")[0]


def _bound_target_names(target: ast.expr) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            yield from _bound_target_names(item)
    elif isinstance(target, ast.Starred):
        yield from _bound_target_names(target.value)


def _namespace_changes(node: ast.AST) -> Iterator[str]:
    """Bindings possibly changed by a conditional statement in this scope."""
    pending = [node]
    while pending:
        child = pending.pop()
        if isinstance(child, ast.stmt):
            yield from _class_namespace_names(child)
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(child, (ast.For, ast.AsyncFor, ast.NamedExpr, ast.AugAssign)):
            yield from _bound_target_names(child.target)
        elif isinstance(child, ast.Delete):
            for target in child.targets:
                yield from _bound_target_names(target)
        elif isinstance(child, ast.withitem) and child.optional_vars:
            yield from _bound_target_names(child.optional_vars)
        elif isinstance(child, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and child.name:
            yield child.name
        elif isinstance(child, ast.MatchMapping) and child.rest:
            yield child.rest
        pending.extend(ast.iter_child_nodes(child))


_CONDITIONAL_SCOPE = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.Match
)


def _runtime_statements(
    statements: list[ast.stmt], resolve: Callable[[ast.expr], object],
) -> Iterator[ast.stmt]:
    """Flatten only branches with a provable runtime truth value."""
    for stmt in statements:
        if isinstance(stmt, ast.If):
            test = stmt.test
            negate = False
            while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                negate = not negate
                test = test.operand
            if isinstance(test, ast.Constant) and isinstance(test.value, bool):
                test_value = test.value
            elif resolve(test) == "typing.TYPE_CHECKING":
                test_value = False
            else:
                yield stmt
                continue
            yield from _runtime_statements(stmt.body if test_value != negate else stmt.orelse, resolve)
        else:
            yield stmt


@dataclass(eq=False)
class _EntityClass:
    path: str
    bases: tuple[_EntityRef, ...]
    members: dict[str, int]
    uncertain: set[str]
    generic: bool
    custom_subscription: bool


@dataclass(frozen=True)
class _EntitySubscription:
    origin: _EntityClass | str


type _EntityRef = _EntityClass | _EntitySubscription | str
_GENERIC_BASE = "typing.Generic"


class _EntityMemberScan:
    """Project class bindings, without retaining trees or importing user code."""

    def __init__(self, rules: list[Rule]) -> None:
        self.rules = [
            rule for rule in rules
            if (match := rule.match)
            and match.get("type") == "entity_member"
            and all(match.get(key) for key in ("names", "native_names", "bases"))
        ]
        self.aliases = {
            base: m["bases"][0] for r in self.rules if (m := r.match) for base in m["bases"]
        }
        self.names = {
            name for r in self.rules if (m := r.match)
            for name in (*m["names"], *m["native_names"])
        }
        self.classes: list[_EntityClass] = []
        self.modules: dict[str, dict[str, _EntityRef]] = {}

    def collect(self, path: str, tree: ast.Module) -> None:
        parts = PurePosixPath(path).with_suffix("").parts
        package = parts[:-1]
        module = ".".join(package if parts[-1:] == ("__init__",) else parts)
        bindings: dict[str, _EntityRef] = {}

        def resolve(expr: ast.expr) -> _EntityRef | None:
            if isinstance(expr, ast.Subscript) and not isinstance(expr.value, ast.Subscript):
                origin = resolve(expr.value)
                if isinstance(origin, (_EntityClass, str)):
                    return _EntitySubscription(origin)
                return None
            if (dotted := _dotted(expr)) is None:
                return None
            head, dot, tail = dotted.partition(".")
            bound = bindings.get(head)
            if dot:
                return f"{bound}.{tail}" if isinstance(bound, str) else None
            return bound

        for node in _runtime_statements(tree.body, resolve):
            if isinstance(node, ast.ImportFrom) and node.level:
                if node.level > len(package):
                    continue
                prefix = ".".join(package[: len(package) - node.level + 1])
                parent = f"{prefix}.{node.module}" if node.module else prefix
                bindings.update(
                    (a.asname or a.name, f"{parent}.{a.name}")
                    for a in node.names if a.name != "*"
                )
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                bindings.update(_import_bindings([node]))
            elif isinstance(node, ast.ClassDef):
                bases = tuple(
                    resolve(base) or f"?{path}:{node.lineno}:{i}"
                    for i, base in enumerate(node.bases)
                    if not (isinstance(base, ast.Name) and base.id == "object" and "object" not in bindings)
                )
                standard_generic = _EntitySubscription(_GENERIC_BASE) in bases
                if node.type_params and not standard_generic:
                    bases += (_GENERIC_BASE,)
                members: dict[str, int] = {}
                uncertain: set[str] = set()
                class_imports = {name: value for name, value in bindings.items() if isinstance(value, str)}
                special = "__class_getitem__"
                custom_subscription = bool(node.decorator_list) or any(
                    kw.arg in {"metaclass", None} for kw in node.keywords
                )

                def resolve_class_import(expr: ast.expr, class_imports=class_imports) -> str | None:
                    return resolve_imported_name(expr, class_imports)

                for stmt in _runtime_statements(node.body, resolve_class_import):
                    for name in _class_namespace_names(stmt):
                        class_imports.pop(name, None)
                        custom_subscription |= name == special
                        if name in self.names:
                            members[name] = stmt.lineno
                            uncertain.discard(name)
                    if isinstance(stmt, ast.Delete):
                        for target in stmt.targets:
                            for name in _bound_target_names(target):
                                members.pop(name, None)
                                uncertain.discard(name)
                                class_imports.pop(name, None)
                    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        class_imports.update(_import_bindings([stmt]))
                    elif isinstance(stmt, _CONDITIONAL_SCOPE):
                        changed = set(_namespace_changes(stmt))
                        uncertain.update(self.names.intersection(changed))
                        custom_subscription |= special in changed
                        for name in changed:
                            class_imports.pop(name, None)
                cls = _EntityClass(
                    path, bases, members, uncertain, bool(node.type_params) or standard_generic, custom_subscription,
                )
                self.classes.append(cls)
                # Core sees the class before decorators run, but a decorator
                # can replace the object subsequently exported under that name.
                if node.decorator_list:
                    bindings.pop(node.name, None)
                else:
                    bindings[node.name] = cls
            else:
                value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
                alias = resolve(value) if value is not None else None
                for name in _class_namespace_names(node):
                    if alias is None:
                        bindings.pop(name, None)
                    else:
                        bindings[name] = alias
                if isinstance(node, ast.Delete):
                    for target in node.targets:
                        for name in _bound_target_names(target):
                            bindings.pop(name, None)
                elif isinstance(node, _CONDITIONAL_SCOPE):
                    for name in _namespace_changes(node):
                        bindings.pop(name, None)
        # A module and package can map to the same dotted name. Do not select
        # one based on traversal order.
        self.modules[module] = {} if module in self.modules else bindings

    def findings(self) -> list[Finding]:
        def resolve(ref: _EntityRef) -> _EntityClass | str:
            visiting: set[str] = set()
            while isinstance(ref, str) and ref not in visiting:
                if ref in self.aliases:
                    return self.aliases[ref]
                visiting.add(ref)
                module, _, name = ref.rpartition(".")
                target = self.modules.get(module, {}).get(name)
                if target is None:
                    break
                ref = target
            if isinstance(ref, _EntitySubscription):
                origin = resolve(ref.origin)
                if origin == _GENERIC_BASE:
                    return _GENERIC_BASE
                if isinstance(origin, _EntityClass) and origin.generic:
                    parents = lineage(origin)
                    if parents and all(
                        not node.custom_subscription if isinstance(node, _EntityClass)
                        else node in self.aliases or node == _GENERIC_BASE
                        for node in parents
                    ):
                        return origin
                return f"?subscription:{id(ref)}"
            return ref

        cache: dict[_EntityClass, tuple[_EntityClass | str, ...]] = {}

        def lineage(cls: _EntityClass) -> tuple[_EntityClass | str, ...]:
            if cls in cache:
                return cache[cls]
            cache[cls] = ()  # An import or inheritance cycle proves nothing.
            bases = [resolve(base) for base in cls.bases]
            if len(set(bases)) != len(bases):
                return ()
            parents = [lineage(b) if isinstance(b, _EntityClass) else (b,) for b in bases]
            if not all(parents):
                return ()
            # C3, the same ordering Python uses for multiple inheritance.
            chains = [list(chain) for chain in (*parents, bases) if chain]
            order: list[_EntityClass | str] = [cls]
            while chains:
                head = next(
                    (chain[0] for chain in chains if not any(chain[0] in other[1:] for other in chains)),
                    None,
                )
                if head is None:
                    return ()
                order.append(head)
                for chain in chains:
                    if chain[0] == head:
                        chain.pop(0)
                chains = [chain for chain in chains if chain]
            cache[cls] = tuple(order)
            return cache[cls]

        def proven_providers(
            order: tuple[_EntityClass | str, ...], cls: _EntityClass
        ) -> set[_EntityClass]:
            opaque = {item for item in order if isinstance(item, str)} - self.aliases.keys() - {_GENERIC_BASE}
            if not opaque:
                return {item for item in order if isinstance(item, _EntityClass)}

            # An unknown base may inherit the same mixin and move it back in
            # the real C3 order. Only explicit ordering constraints survive
            # adding those unknown edges.
            before: dict[_EntityClass | str, set[_EntityClass | str]] = {}
            for item in order:
                if isinstance(item, _EntityClass):
                    chain = (item, *(resolve(base) for base in item.bases))
                    for left, right in zip(chain, chain[1:], strict=False):
                        before.setdefault(right, set()).add(left)

            sure = set(order)
            for base in opaque:
                precedes: set[_EntityClass | str] = set()
                pending = list(before.get(base, ()))
                while pending:
                    node = pending.pop()
                    if node not in precedes:
                        precedes.add(node)
                        pending.extend(before.get(node, ()))
                sure.intersection_update(precedes)
            return {cls} | {item for item in sure if isinstance(item, _EntityClass)}

        results: dict[tuple[str, str, int], Finding] = {}
        for cls in self.classes:
            try:
                order = lineage(cls)
            except RecursionError:  # Unusually deep or malformed inheritance.
                continue
            providers = None
            for rule in self.rules:
                match = rule.match
                base = match["bases"][0]
                if base not in order:
                    continue
                for name in match["names"]:
                    for provider in order:
                        if isinstance(provider, str):
                            if provider == _GENERIC_BASE:
                                continue
                            # The core descriptor ends the search. An opaque
                            # external base anywhere before it may also shadow.
                            break
                        if name in provider.uncertain or any(
                            n in provider.members or n in provider.uncertain
                            for n in match["native_names"]
                        ):
                            break
                        if name in provider.members:
                            if providers is None:
                                providers = proven_providers(order, cls)
                            if provider in providers and _file_allowed(match, provider.path):
                                line = provider.members[name]
                                results[rule.id, provider.path, line] = Finding(
                                    rule_id=rule.id, breaks_in=normalise_version(rule.breaks_in),
                                    file=provider.path, line=line, confidence=rule.confidence, symbol=name,
                                )
                            break
        return sorted(results.values(), key=lambda f: (f.file, f.line, f.rule_id))


def _awaited_calls(tree: ast.Module) -> set[int]:
    """Calls that are directly awaited.

    ``async_`` in Home Assistant means callback-safe, not coroutine, so several
    deprecated helpers are plain ``def``. Awaiting one is proof it is somebody
    else's method that merely shares the name.
    """
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
    }


def _match_call(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Call, str]]:
    names = set(matcher.get("names", ()))
    awaited = _awaited_calls(tree) if matcher.get("not_awaited") else frozenset()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and id(node) not in awaited:
            name = _called_name(node)
            if name in names and _module_allowed(matcher, node, name, imports):
                yield node, name


def _match_attr_access(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Attribute, str]]:
    names = set(matcher.get("names", ()))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in names
            and isinstance(node.ctx, ast.Load)
        ):
            yield node, node.attr


def _module_matches(module_name: str, wanted: Collection[str]) -> bool:
    return any(
        module_name == mod or module_name.startswith(f"{mod}.")
        for mod in wanted
    )


def _match_import(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.stmt, str]]:
    """``import <mod>`` / ``import <mod>.<sub>`` / ``from <mod>[.<sub>] import ...``."""
    modules = set(matcher.get("modules", ()))
    if not modules:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _module_matches(alias.name, modules):
                    yield node, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level or node.module is None:
                continue
            if _module_matches(node.module, modules):
                yield node, node.module


def _match_import_from(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.ImportFrom, str]]:
    """``from <deprecating module> import <name>``.

    Core's second removal mechanism, ``_DEPRECATED_X = DeprecatedAlias(...)``
    behind a module ``__getattr__``, fires on the import itself. The module is
    the whole rule: the same name imported from the replacement path is the
    fix, so matching on the name alone would flag correct code. A relative
    import cannot name the deprecating module, so it is never a match.
    """
    modules = set(matcher.get("modules", ()))
    names = set(matcher.get("names", ()))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level or node.module is None:
            continue
        if node.module not in modules:
            continue
        for alias in node.names:
            if alias.name in names:
                yield node, f"{node.module}.{alias.name}"


def _annotation_resolves(
    annotation: ast.expr | None, imports: dict[str, str], wanted: set[str]
) -> bool:
    """True when an annotation names one of ``wanted`` fully-qualified types.

    Handles ``DeviceEntry`` (through the import map, so a bare name that was
    never imported from the right module does not count), ``dr.DeviceEntry``,
    ``DeviceEntry | None``, ``Optional[DeviceEntry]`` and string annotations.
    """
    if annotation is None:
        return False
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        # Same guard as the top-level parse: third-party code decides what is
        # in here, and no annotation is worth aborting a crawl over.
        try:
            annotation = ast.parse(annotation.value.strip(), mode="eval").body
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return False
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _annotation_resolves(
            annotation.left, imports, wanted
        ) or _annotation_resolves(annotation.right, imports, wanted)
    if isinstance(annotation, ast.Subscript):
        base = _dotted(annotation.value)
        if base and base.rsplit(".", 1)[-1] == "Optional":
            return _annotation_resolves(annotation.slice, imports, wanted)
        return False
    if isinstance(annotation, ast.Name):
        return imports.get(annotation.id) in wanted
    if isinstance(annotation, ast.Attribute):
        dotted = _dotted(annotation)
        if dotted is None:
            return False
        head, _, tail = dotted.partition(".")
        base = imports.get(head)
        return bool(base and tail) and f"{base}.{tail}" in wanted
    return False


def _all_args(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.arg]:
    return [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]


def _bound_names(node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> list[str]:
    """Plain-``Name`` targets; attribute targets go through
    :func:`_factory_attributes`, which scopes them to the class."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _is_factory_call(
    matcher: dict[str, Any], node: ast.Call, imports: dict[str, str]
) -> bool:
    name = _called_name(node)
    if name is None:
        return False
    factory = f"{matcher.get('module', '')}.{matcher.get('registry_factory', '')}"
    return _resolve_call_module(node, name, imports) == factory


def _factory_attributes(
    matcher: dict[str, Any], node: ast.ClassDef, imports: dict[str, str]
) -> set[str]:
    """Attributes a class assigns the registry to, e.g. ``self._registry``.

    Collected across the whole class because the assignment usually sits in
    ``__init__`` and the lookups sit in other methods. An attribute is safe to
    prove that widely where a bare local name is not: it belongs to the class
    rather than to whichever function happened to reuse the spelling.
    """
    found: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, (ast.Assign, ast.AnnAssign)):
            continue
        if not (
            isinstance(child.value, ast.Call)
            and _is_factory_call(matcher, child.value, imports)
        ):
            continue
        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
        for target in targets:
            dotted = _dotted(target) if isinstance(target, ast.Attribute) else None
            if dotted:
                found.add(dotted)
    return found


def _scope_nodes(body: list[ast.stmt]) -> tuple[list[ast.AST], list[ast.AST]]:
    """Split a scope's own nodes from the nested scopes inside it.

    ``device`` is one of the commonest local names in this ecosystem, so a
    binder that proved names file-wide would carry a proof out of the function
    that earned it and into an unrelated function that happens to reuse the
    name.
    """
    own: list[ast.AST] = []
    nested: list[ast.AST] = []
    stack = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nested.append(node)
            continue
        own.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return own, nested


def _entry_call(
    matcher: dict[str, Any],
    node: ast.Call,
    imports: dict[str, str],
    receivers: set[str],
) -> bool:
    """True when ``node`` provably returns entry objects.

    Either a method from ``entry_methods`` on a proved receiver -- a local
    name, an attribute such as ``self._registry``, or the factory call
    chained directly -- or a module-level function from ``entry_functions``
    that the import map pins to the matcher module.
    """
    name = _called_name(node)
    if name is None:
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and name in set(
        matcher.get("entry_methods", ())
    ):
        receiver = func.value
        if _dotted(receiver) in receivers:
            return True
        return isinstance(receiver, ast.Call) and _is_factory_call(
            matcher, receiver, imports
        )
    if isinstance(func, ast.Attribute) and name in ("get", "values"):
        return _is_entry_container(matcher, func.value, imports, receivers)
    if name in set(matcher.get("entry_functions", ())):
        module = matcher.get("module", "")
        return _resolve_call_module(node, name, imports) == f"{module}.{name}"
    return False


def _is_registry_container(
    matcher: dict[str, Any],
    node: ast.expr,
    imports: dict[str, str],
    receivers: set[str],
    containers: Collection[str],
) -> bool:
    """``registry.devices`` and friends: a proved registry's own container.

    The receiver counts either because the scope bound it from the factory
    (``reg = dr.async_get(hass)``) or because the factory call is chained
    straight into the read.
    """
    if not (isinstance(node, ast.Attribute) and node.attr in containers):
        return False
    if _dotted(node.value) in receivers:
        return True
    return isinstance(node.value, ast.Call) and _is_factory_call(
        matcher, node.value, imports
    )


def _is_entry_container(
    matcher: dict[str, Any],
    node: ast.expr,
    imports: dict[str, str],
    receivers: set[str],
) -> bool:
    """The containers an ``attr_access_typed`` matcher says hold entries."""
    return _is_registry_container(
        matcher, node, imports, receivers, matcher.get("entry_containers") or ()
    )


def _yields_entry(
    matcher: dict[str, Any],
    node: ast.expr,
    imports: dict[str, str],
    receivers: set[str],
) -> bool:
    """True when evaluating ``node`` gives an entry, or entries to iterate."""
    if isinstance(node, ast.Call):
        return _entry_call(matcher, node, imports, receivers)
    if isinstance(node, ast.Subscript):
        return _is_entry_container(matcher, node.value, imports, receivers)
    return False


def _scope_bindings(
    matcher: dict[str, Any],
    func: ast.AST | None,
    nodes: list[ast.AST],
    imports: dict[str, str],
    receivers: set[str],
    entries: set[str],
) -> tuple[set[str], set[str]]:
    """Names this scope proves, on top of the ones it inherits.

    Registry-typed names are settled first, because an entry lookup only
    counts when it happens on a receiver that is already proved.
    """
    module = matcher.get("module", "")
    registry_types = {f"{module}.{n}" for n in matcher.get("registry_types", ())}
    entry_types = {f"{module}.{n}" for n in matcher.get("entry_types", ())}
    receivers, entries = set(receivers), set(entries)

    if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = _all_args(func)
        # A parameter shadows whatever the enclosing scope proved about the name.
        shadowed = {arg.arg for arg in args}
        receivers -= shadowed
        entries -= shadowed
        for arg in args:
            if _annotation_resolves(arg.annotation, imports, registry_types):
                receivers.add(arg.arg)
            elif _annotation_resolves(arg.annotation, imports, entry_types):
                entries.add(arg.arg)

    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            if isinstance(node.value, ast.Call) and _is_factory_call(
                matcher, node.value, imports
            ):
                receivers.update(_bound_names(node))
            if isinstance(node, ast.AnnAssign):
                if _annotation_resolves(node.annotation, imports, registry_types):
                    receivers.update(_bound_names(node))
                elif _annotation_resolves(node.annotation, imports, entry_types):
                    entries.update(_bound_names(node))

    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            # An awaited value is wrapped in ``ast.Await`` and never binds:
            # every entry method here is a plain ``def`` in core, so an await
            # is somebody else's method of the same name.
            if _yields_entry(matcher, node.value, imports, receivers):
                entries.update(_bound_names(node))
        elif isinstance(node, (ast.For, ast.comprehension)):
            # `for x in async_entries_for_area(...)` proves the same thing
            # whether it is a statement or the generator of a comprehension.
            if isinstance(node.target, ast.Name) and _yields_entry(
                matcher, node.iter, imports, receivers
            ):
                entries.add(node.target.id)
    return receivers, entries


def _contract_parameter(
    matcher: dict[str, Any], func: ast.AST, module_level: bool
) -> str | None:
    """The parameter a platform contract types for us, if this is one.

    Home Assistant calls ``async_remove_config_entry_device(hass, entry,
    device)`` itself, so its third parameter is an entry whether or not the
    author annotated it, and that function is where integrations most often
    read the deprecated attribute.
    """
    entry_params = matcher.get("entry_params") or {}
    if not (module_level and isinstance(func, ast.AsyncFunctionDef)):
        return None
    index = entry_params.get(func.name)
    if index is None:
        return None
    params = [*func.args.posonlyargs, *func.args.args]
    return params[index - 1].arg if 0 <= index - 1 < len(params) else None


def _walk_typed_scopes(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.AST, set[str], set[str]]]:
    """Every node of the file, paired with what its scope proves.

    Yields ``(node, receivers, entries)``: the registry-typed names in scope
    and the entry-typed ones. Inference is per scope and flow-insensitive: a
    name proved anywhere in a function counts everywhere in it, and nested
    scopes inherit what encloses them, the way a closure really does read
    those names. A registry assigned to an attribute is proved for its whole
    class, because that assignment lives in ``__init__`` and the lookups do
    not.

    Both receiver-aware matchers walk here. Which node shapes count as a
    finding is the only part that differs between them.
    """

    def visit(
        func: ast.AST | None,
        body: list[ast.stmt],
        receivers: set[str],
        entries: set[str],
        contracted: str | None,
        module_level: bool,
    ) -> Iterator[tuple[ast.AST, set[str], set[str]]]:
        own, nested = _scope_nodes(body)
        receivers, entries = _scope_bindings(
            matcher, func, own, imports, receivers, entries
        )
        if contracted:  # after shadowing: it is this function's own parameter
            entries.add(contracted)
        for node in own:
            yield node, receivers, entries
        for child in nested:
            inherited = receivers
            if isinstance(child, ast.ClassDef):
                inherited = receivers | _factory_attributes(matcher, child, imports)
            yield from visit(
                child,
                child.body,
                inherited,
                entries,
                _contract_parameter(matcher, child, module_level),
                False,
            )

    yield from visit(None, tree.body, set(), set(), None, True)


def _match_attr_access_typed(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Attribute, str]]:
    """``attr_access`` gated on proving what the receiver is.

    Exists for ``DeviceEntry.config_entries``, whose name collides with the
    ubiquitous ``hass.config_entries``: a plain ``attr_access`` matcher would
    fire on nearly every integration ever written. This one is an allowlist of
    proven receivers -- an attribute read fires only off a name proved in the
    scope that reads it, or chained straight off a registry lookup. Everything
    else, ``hass.config_entries`` included, never matches.
    """
    names = set(matcher.get("names", ()))
    for node, receivers, entries in _walk_typed_scopes(matcher, tree, imports):
        if not (
            isinstance(node, ast.Attribute)
            and node.attr in names
            and isinstance(node.ctx, ast.Load)
        ):
            continue
        value = node.value
        target = value.target if isinstance(value, ast.NamedExpr) else value
        if isinstance(target, ast.Name) and target.id in entries:
            yield node, node.attr
        elif _yields_entry(matcher, value, imports, receivers):
            yield node, node.attr


def _reads_like_a_key(node: ast.expr) -> bool:
    """Whether ``x`` in ``x in registry.devices`` reads like a device id.

    Core's ``__contains__`` reports only when the operand is a ``str``;
    ``some_entry in registry.devices`` is the supported value membership and
    has to stay silent. Nothing in a single file proves the type, so the test
    is the spelling: a string literal, or a name or attribute ending ``_id``,
    which covers the ``device_id`` and ``entry_id`` this ecosystem writes.
    Undercounting is the side to be wrong on.
    """
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("_id")
    return isinstance(node, ast.Name) and node.id.endswith("_id")


def _module_in_reach(matcher: dict[str, Any], imports: dict[str, str]) -> bool:
    """Whether anything the file imports could resolve to the matcher's module.

    A ``container_use`` receiver is proved only through the import map -- the
    factory call or a registry annotation -- so a file that binds nothing on
    that path cannot prove one, and walking it is wasted work on the user's own
    Home Assistant. The test is a shared prefix, not equality, because plain
    ``import homeassistant`` binds the package root and still reaches the
    module through it.

    ``attr_access_typed`` deliberately does not use this: ``entry_params``
    proves a parameter from the platform contract, with no import at all.
    """
    module = matcher.get("module", "")
    if not module:
        return True
    return any(
        target == module
        or target.startswith(f"{module}.")
        or module.startswith(f"{target}.")
        for target in imports.values()
    )


def _match_container_use(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.AST, str]]:
    """Deprecated *use* of a container attribute on a proved registry object.

    ``DeviceRegistry.devices`` is not deprecated. It is a view whose
    ``__getitem__``, ``__contains__`` and ``__getattr__`` report, while
    ``__iter__`` and ``__len__`` do not, so ``reg.devices[device_id]``,
    ``reg.devices.get(x)`` and ``.values()`` break in 2027.9 while
    ``for device in reg.devices``, ``len(reg.devices)`` and handing the view
    to somebody else stay supported. Naming the attribute would therefore be
    wrong on most real call sites, which is why the *use* is what this
    matcher names. ``uses: ["any"]`` is the other case, where the attribute
    is deprecated outright: ``deleted_devices``.

    The receiver is proved the way ``attr_access_typed`` proves one, and for
    the same reason: ``devices`` is a field on half the coordinators in the
    ecosystem.
    """
    container = matcher.get("container")
    if not container or not _module_in_reach(matcher, imports):
        return
    containers = (container,)
    uses = set(matcher.get("uses", ()))
    methods = set(matcher.get("methods") or ())

    def deprecated_use(node: ast.AST, receivers: set[str]) -> str | None:
        """The symbol for the deprecated use at ``node``, or None."""

        def on_registry(value: ast.AST) -> bool:
            return isinstance(value, ast.expr) and _is_registry_container(
                matcher, value, imports, receivers, containers
            )

        if "any" in uses:
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, ast.Load)
                and on_registry(node)
            ):
                return container
            return None
        if (
            "subscript" in uses
            and isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and on_registry(node.value)
        ):
            return f"{container}[...]"
        if (
            "method" in uses
            and isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and node.attr in methods
            and on_registry(node.value)
        ):
            return f"{container}.{node.attr}"
        if "membership" in uses and isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for index, op in enumerate(node.ops):
                if (
                    isinstance(op, (ast.In, ast.NotIn))
                    and on_registry(operands[index + 1])
                    and _reads_like_a_key(operands[index])
                ):
                    return f"{container} in"
        return None

    for node, receivers, _entries in _walk_typed_scopes(matcher, tree, imports):
        symbol = deprecated_use(node, receivers)
        if symbol:
            yield node, symbol


def _matcher_kwargs(matcher: dict[str, Any]) -> set[str]:
    wanted = set(matcher.get("kwargs", ()))
    if matcher.get("kwarg"):
        wanted.add(matcher["kwarg"])
    return wanted


def _match_call_kwarg(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Call, str]]:
    names = set(matcher.get("names", ()))
    wanted = _matcher_kwargs(matcher)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called_name(node) in names:
            if not _module_allowed(matcher, node, _called_name(node), imports):
                continue
            hit = sorted({k.arg for k in node.keywords if k.arg in wanted})
            if hit:
                yield node, f"{_called_name(node)}({hit[0]}=...)"


def _match_call_missing_kwarg(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Call, str]]:
    """A call that omits a keyword core now requires.

    ``requires`` is the rest of core's own guard.
    ``async_update_statistics_metadata`` only warns about a missing
    ``new_unit_class`` when ``new_unit_of_measurement`` is passed too, so a
    call that passes neither is healthy and has to stay silent.
    """
    names = set(matcher.get("names", ()))
    kwarg = matcher.get("kwarg")
    requires = set(matcher.get("requires", ()))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called_name(node) in names:
            if not _module_allowed(matcher, node, _called_name(node), imports):
                continue
            # ``**kwargs`` (arg is None) could supply it -- do not guess.
            if any(keyword.arg is None for keyword in node.keywords):
                continue
            passed = {keyword.arg for keyword in node.keywords}
            if not requires <= passed:
                continue
            if kwarg not in passed:
                yield node, f"{_called_name(node)}(no {kwarg})"


#: Methods that add keys out of sight of the assignment that built the mapping.
#: One of these on the name and the file can no longer say what it holds.
MAPPING_MUTATORS = frozenset({"update", "setdefault", "pop", "popitem", "clear"})


def _parents(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    return {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }


def _enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST | None:
    """The function or module whose body ``node`` sits in."""
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            return current
        current = parents.get(current)
    return None


def _binds(target: ast.expr, name: str) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == name for node in ast.walk(target)
    )


def _mapping_keys(node: ast.expr, constructors: Collection[str]) -> set[str] | None:
    """The keys a mapping expression sets, or ``None`` when it cannot be read.

    A key counts as set wherever it is written, whatever the value: core tests
    for the key itself, so ``{"unit_class": None}`` satisfies it.
    """
    if isinstance(node, ast.Dict):
        keys = set()
        for key in node.keys:
            # ``{**base, "unit_class": x}``: ``base`` is not readable here.
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                return None
            keys.add(key.value)
        return keys
    if isinstance(node, ast.Call):
        # The TypedDict's own constructor, ``StatisticMetaData(unit_class=...)``.
        if _called_name(node) not in constructors or node.args:
            return None
        if any(keyword.arg is None for keyword in node.keywords):
            return None
        return {keyword.arg for keyword in node.keywords}
    return None


def _keys_bound_in(
    name: str, scope: ast.AST, constructors: Collection[str]
) -> tuple[bool, set[str] | None]:
    """``(bound, keys)`` for ``name`` in ``scope``; ``keys`` is None if unreadable.

    Deliberately flow-insensitive and inclusive: every assignment anywhere in
    the scope counts, nested scopes included. Over-collecting keys only ever
    silences a finding, which is the side to be wrong on here. Anything that
    could set a key out of sight -- a computed subscript, unpacking, a mutator
    method, the name being a parameter -- reads as unreadable rather than as
    empty.
    """
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        arguments = scope.args
        if name in {
            arg.arg
            for arg in (*_all_args(scope), arguments.vararg, arguments.kwarg)
            if arg is not None
        }:
            return True, None

    keys: set[str] = set()
    bound = False
    for node in ast.walk(scope):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == name:
                    if node.value is None:  # a bare ``x: SomeType`` annotation
                        return True, None
                    from_value = _mapping_keys(node.value, constructors)
                    if from_value is None:
                        return True, None
                    keys |= from_value
                    bound = True
                elif (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == name
                ):
                    if not (
                        isinstance(target.slice, ast.Constant)
                        and isinstance(target.slice.value, str)
                    ):
                        return True, None
                    keys.add(target.slice.value)
                    bound = True
                elif isinstance(target, (ast.Tuple, ast.List)) and _binds(target, name):
                    return True, None
        elif isinstance(node, ast.AugAssign) and _binds(node.target, name):
            return True, None
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and _binds(
            node.target, name
        ):
            return True, None
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            if _binds(node.optional_vars, name):
                return True, None
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return True, None
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == name
                and func.attr in MAPPING_MUTATORS
            ):
                return True, None
    return bound, keys


def _mapping_argument(node: ast.Call, matcher: dict[str, Any]) -> ast.expr | None:
    """The mapping this call passes, positionally or by keyword."""
    index = matcher.get("arg_index")
    if index is not None and len(node.args) > index:
        # A ``*args`` ahead of the slot moves whatever lands in it.
        if any(isinstance(arg, ast.Starred) for arg in node.args[: index + 1]):
            return None
        return node.args[index]
    return next(
        (k.value for k in node.keywords if k.arg and k.arg == matcher.get("arg")),
        None,
    )


def _resolve_mapping_name(
    name: str,
    node: ast.Call,
    parents: dict[ast.AST, ast.AST],
    constructors: Collection[str],
) -> set[str] | None:
    """Follow a name to the keys it holds, innermost scope outwards."""
    scope = _enclosing_scope(node, parents)
    while scope is not None:
        bound, keys = _keys_bound_in(name, scope, constructors)
        if bound:
            return keys
        scope = _enclosing_scope(scope, parents)
    return None


def _match_call_missing_arg_key(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Call, str]]:
    """A call whose mapping argument provably does not set a required key.

    Core's statistics helpers take their options inside ``metadata``, not as
    keywords, so ``async_add_external_statistics(hass, metadata, stats)`` can
    never pass ``unit_class=`` at all. Reading that guard as a keyword shipped
    99 wrong findings over 96 integrations in 1.11.0 and was reported twice
    (ReikanYsora/Helios-Forecast#38,
    barisdemirdelen/homeassistant-greenchoice#66), both on code that sets the
    key correctly. This one reads the mapping instead, and a mapping it cannot
    read in full is never a finding.
    """
    names = set(matcher.get("names", ()))
    key = matcher.get("key")
    constructors = matcher.get("constructors", ())
    parents: dict[ast.AST, ast.AST] | None = None

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _called_name(node) in names):
            continue
        if not _module_allowed(matcher, node, _called_name(node), imports):
            continue
        argument = _mapping_argument(node, matcher)
        if argument is None:
            continue
        keys = _mapping_keys(argument, constructors)
        if keys is None and isinstance(argument, ast.Name):
            if parents is None:
                parents = _parents(tree)
            keys = _resolve_mapping_name(argument.id, node, parents, constructors)
        if keys is not None and key not in keys:
            yield node, f"{_called_name(node)}(no {key})"


def _looks_like_hass(node: ast.expr) -> bool:
    """``hass``, ``self.hass``, ``self._hass`` -- the usual spellings."""
    if isinstance(node, ast.Name):
        return node.id in ("hass", "_hass")
    if isinstance(node, ast.Attribute):
        return node.attr in ("hass", "_hass")
    return False


def _expr_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _match_call_hass_argument(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Call, str]]:
    """Only fire when ``hass`` is actually passed.

    ``@deprecated_hass_argument`` marks the *first argument* as ignored, so
    ``async_extract_entity_ids(call)`` is healthy while
    ``async_extract_entity_ids(hass, call)`` is not. Flagging both was a real
    false positive measured on AlexxIT/YandexStation, which does both on
    consecutive lines. Also catches ``functools.partial(fn, hass, ...)`` and
    ``hass.async_add_executor_job(fn, hass, ...)``.
    """
    names = set(matcher.get("names", ()))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node)
        if name in names:
            target_func = node.func
            pos_args = node.args
            kw_args = node.keywords
            target_name = name
        elif (
            resolve_imported_name(node.func, imports) == "functools.partial"
            and node.args
            and (target_name := _expr_name(node.args[0])) in names
        ):
            target_func = node.args[0]
            pos_args = node.args[1:]
            kw_args = node.keywords
        elif (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "async_add_executor_job"
            and node.args
            and (target_name := _expr_name(node.args[0])) in names
        ):
            target_func = node.args[0]
            pos_args = node.args[1:]
            kw_args = []
        else:
            continue
        if not _callable_module_allowed(matcher, target_func, target_name, imports):
            continue
        passes_hass = any(k.arg == "hass" for k in kw_args) or (
            bool(pos_args) and _looks_like_hass(pos_args[0])
        )
        if passes_hass:
            yield node, f"{target_name}(hass, ...)"


# --------------------------------------------------------------------------- #
# JavaScript / TypeScript matching
# --------------------------------------------------------------------------- #

#: Extensions the ``js`` matcher applies to. ``.d.ts`` files are excluded by
#: the callers: a type declaration describes the API, it does not call it.
JS_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx")

#: Directory names holding somebody else's code. A finding in here is not the
#: repository's to fix. Every walker -- tarball, checkout, installed tree --
#: takes the list from here so all three judge the same files.
VENDOR_DIRECTORIES = frozenset({"site-packages", "node_modules", ".venv", "vendor"})

#: A single line longer than this is a bundler's output, not source.
JS_MAX_LINE_LENGTH = 5000

#: Same idea as the extractor's MIN_AUTO_SYMBOL_LEN guard: a token this short
#: is too common to match on, whatever the rule claims. The shortest real
#: token is ``config_entries`` (14), which also needs the WebSocket context.
JS_MIN_TOKEN_LENGTH = 12

#: A ``js`` rule fires only in a file that demonstrably talks to the
#: WebSocket API: ``hass.callWS(`` (any receiver, so ``this.hass!.callWS``
#: counts), ``connection.sendMessagePromise(``, ``subscribeDeviceRegistry``,
#: or a string literal starting ``config/device_registry``. A card that merely
#: names a field can never match.
_JS_CONTEXT_RE = re.compile(
    r"\.\s*callWS\s*\(|\.\s*sendMessagePromise\s*\(|subscribeDeviceRegistry|[\"'`]config/device_registry"
)
_JS_WS_SEND_RE = re.compile(r"\.\s*(?:callWS|sendMessagePromise|sendMessage)\s*\(")

_JS_TOKEN_RES: dict[str, re.Pattern[str]] = {}
_JS_CUSTOM_ELEMENT_RES: dict[str, tuple[re.Pattern[str], re.Pattern[str]]] = {}
_JS_IMPORT_RES: dict[str, tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]] = {}


def _js_custom_element_res(token: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    patterns = _JS_CUSTOM_ELEMENT_RES.get(token)
    if patterns is None:
        escaped = re.escape(token)
        tag_re = re.compile(
            rf"""<(?:/\s*)?(?P<token>{escaped})(?![\w$-])(?=[\s>/`"'\\])"""
        )
        api_re = re.compile(
            r"""\b(?:createElement|get|whenDefined|define|querySelector|querySelectorAll|closest)"""
            rf"""\s*\(\s*(?P<quote>["'`])(?P<token>{escaped})(?P=quote)"""
        )
        patterns = (tag_re, api_re)
        _JS_CUSTOM_ELEMENT_RES[token] = patterns
    return patterns


def _js_import_res(token: str) -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]:
    patterns = _JS_IMPORT_RES.get(token)
    if patterns is None:
        escaped = re.escape(token)
        mod = rf"(?P<token>{escaped}(?:/[^\"']*)?)"
        from_re = re.compile(
            rf"""\b(?:import|export)\b(?P<clause>[^;\n]*?)\bfrom\s*(?P<quote>["']){mod}(?P=quote)"""
        )
        side_re = re.compile(rf"""\bimport\s*(?P<quote>["']){mod}(?P=quote)""")
        dyn_re = re.compile(
            rf"""\b(?:import|require)\s*\(\s*(?P<quote>["']){mod}(?P=quote)\s*\)"""
        )
        patterns = (from_re, side_re, dyn_re)
        _JS_IMPORT_RES[token] = patterns
    return patterns


def _js_import_names_match(clause: str, names: Collection[str]) -> bool:
    if not names:
        return True
    brace = re.search(r"\{([^}]*)\}", clause)
    if not brace:
        return False
    imported: set[str] = set()
    for part in brace.group(1).split(","):
        spec = part.strip()
        if not spec:
            continue
        if spec.startswith("type "):
            spec = spec[5:].strip()
        head = re.split(r"\s+as\s+", spec, maxsplit=1)[0].strip()
        if head:
            imported.add(head)
    return bool(imported & set(names))


def _js_ws_command_hit(text: str, token: str) -> tuple[int, str] | None:
    escaped = re.escape(token)
    direct = re.search(
        r"""\.(?:callWS|sendMessagePromise|sendMessage)\s*\(\s*\{[^}]{0,200}?"""
        r"""(?:type|["']type["'])\s*:\s*"""
        rf"""(?P<quote>["'`])(?P<token>{escaped})(?P=quote)(?=\s*[,}}])""",
        text,
    )
    if direct:
        return direct.start("token"), ""
    literal = re.search(
        rf"""(?P<quote>["'`])(?P<token>{escaped})(?P=quote)""",
        text,
    )
    if literal:
        return (
            literal.start("token"),
            "JavaScript WebSocket command not directly in a callWS/sendMessage call",
        )
    return None


def _js_declarative_hit(
    pattern: str, text: str, token: str, matcher: dict[str, Any], has_ws: bool
) -> tuple[int, str] | None:
    if pattern == "ws_command":
        if not (has_ws or _JS_WS_SEND_RE.search(text)):
            return None
        if len(token) < JS_MIN_TOKEN_LENGTH and "/" not in token:
            return None
        return _js_ws_command_hit(text, token)
    if pattern == "custom_element":
        if "-" not in token:
            return None
        for regex in _js_custom_element_res(token):
            hit = regex.search(text)
            if hit:
                return hit.start("token"), ""
        return None
    if pattern == "js_import":
        if len(token) < 3:
            return None
        names = matcher.get("names") or ()
        from_re, side_re, dyn_re = _js_import_res(token)
        for hit in from_re.finditer(text):
            if _js_import_names_match(hit.group("clause"), names):
                return hit.start("token"), ""
        if not names:
            for regex in (side_re, dyn_re):
                hit = regex.search(text)
                if hit:
                    return hit.start("token"), ""
        return None
    return None


def _js_token_re(token: str) -> re.Pattern[str]:
    pattern = _JS_TOKEN_RES.get(token)
    if pattern is None:
        # ``$`` is a JS identifier character, so \b alone would match
        # ``$config_entries``; ``config_entries_subentries`` must not satisfy
        # a ``config_entries`` rule either, which the trailing guard settles.
        # ``/`` is excluded too: measured on a real card, ``config_entries``
        # inside the REST path "config/config_entries/flow" is not the
        # device-registry field. An immediate ``:`` or ``?:`` is a TypeScript
        # interface member (or an object-literal key), not a read -- also
        # measured, on a card that types the field but never touches it.
        pattern = re.compile(
            r"(?<![\w$/])" + re.escape(token) + r"(?![\w$/]|\??:)"
        )
        _JS_TOKEN_RES[token] = pattern
    return pattern


_DATA_BASE64_URI_RE = re.compile(
    r"data:[^\"'`\r\n()<>\\{}\[\],:]*?;base64,[A-Za-z0-9+/=%_-]+"
)
_DATA_SVG_URI_RE = re.compile(
    r"([\"'`])data:image/svg\+xml(?:\\.|(?!\1)[^\\\r\n])*\1"
)
_SOURCEMAP_URL_RE = re.compile(r"(?://|/\*)[#@]\s*sourceMappingURL=([^\s*]+)")
MAX_SOURCEMAP_BYTES = 4 * 1024 * 1024
TEST_DIRECTORIES = frozenset(
    {"test", "tests", "testing", "fixtures", "__tests__", "__fixtures__"}
)
VENDOR_MARKERS = tuple(f"/{name}/" for name in sorted(VENDOR_DIRECTORIES))
_SOURCE_DIRECTORIES = frozenset({"src", "source", "lib", "app", "components", "elements"})
_BUILD_DIRECTORIES = frozenset({"dist", "build", "out", "release", "www"})


def looks_minified_js(path: str, text: str) -> bool:
    """A ``.min.js`` name or minified bundler output. Skipped and counted by
    the callers, because matching a 200 KB single-line bundle proves nothing
    about which source line is responsible."""
    if _basename(path).endswith(".min.js"):
        return True
    if max((len(line) for line in text.splitlines()), default=0) <= JS_MAX_LINE_LENGTH:
        return False
    cleaned = _DATA_SVG_URI_RE.sub(r"\1\1", _DATA_BASE64_URI_RE.sub("", text))
    if max((len(line) for line in cleaned.splitlines()), default=0) <= JS_MAX_LINE_LENGTH:
        return False
    stripped = strip_js_comments(cleaned)
    code_lines = [line for line in stripped.splitlines() if line.strip()]
    long_lines = [line for line in code_lines if len(line) > JS_MAX_LINE_LENGTH]
    if not long_lines:
        return False
    total_chars = sum(len(line) for line in code_lines)
    long_chars = sum(len(line) for line in long_lines)
    non_long = [line for line in code_lines if len(line) <= JS_MAX_LINE_LENGTH]
    return (
        long_chars / total_chars >= 0.5
        or len(long_lines) / len(code_lines) >= 0.1
        or (bool(non_long) and sum(len(line) for line in non_long) / len(non_long) > 500)
    )


def normalize_sourcemap_path(
    source_name: str, excluded_dirs: Collection[str] = VENDOR_DIRECTORIES
) -> str | None:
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
    if any(part in excluded_dirs or part == "webpack" for part in parts):
        return None
    rel = "/".join(parts)
    if rel.endswith(".d.ts") or not rel.endswith(JS_SUFFIXES):
        return None
    return rel


def extract_sourcemap_data(
    raw: bytes,
    max_bytes: int = MAX_SOURCEMAP_BYTES,
    excluded_dirs: Collection[str] = VENDOR_DIRECTORIES,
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
        rel = normalize_sourcemap_path(source_name, excluded_dirs=excluded_dirs)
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


def sourcemap_comment_target(text: str) -> str:
    """Return the last ``sourceMappingURL`` target in ``text``, or ``""``."""
    matches = _SOURCEMAP_URL_RE.findall(text)
    return matches[-1].strip() if matches else ""


def decode_inline_sourcemap(
    target: str,
    max_bytes: int = MAX_SOURCEMAP_BYTES,
    excluded_dirs: Collection[str] = VENDOR_DIRECTORIES,
) -> tuple[list[tuple[str, str]], bool]:
    """Decode an inline ``data:...;base64,...`` sourcemap target."""
    if not (target.startswith("data:") and ";base64," in target):
        return [], False
    payload = target.split(";base64,", 1)[1]
    # Base64 expands 4 chars per 3 bytes; reject oversized payloads before decoding.
    if len(payload) > ((max_bytes // 3) + 1) * 4 + 4:
        return [], False
    try:
        raw = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error):
        return [], False
    return extract_sourcemap_data(raw, max_bytes=max_bytes, excluded_dirs=excluded_dirs)


def is_test_path(relative: str) -> bool:
    """True when ``relative`` sits inside a test/fixture directory."""
    return bool(TEST_DIRECTORIES.intersection(relative.split("/")[:-1]))


def component_path(relative: str) -> str | None:
    """Extract ``custom_components/...`` outside test directories, else ``None``."""
    if is_test_path(relative):
        return None
    parts = relative.split("/")
    try:
        index = parts.index("custom_components")
    except ValueError:
        return None
    return "/".join(parts[index:])


def short_sha256(data: bytes) -> str:
    """Return a compact 16-hex-char SHA-256 prefix for content comparison."""
    return hashlib.sha256(data).hexdigest()[:16]


def tree_digest(entries: Iterable[tuple[str, bytes | str]]) -> str:
    """Compute a deterministic digest across ``(relative_path, bytes_or_hex)`` pairs."""
    digest = hashlib.sha256()
    normalized = []
    for path, value in entries:
        item_hash = value if isinstance(value, str) else short_sha256(value)
        normalized.append((path.replace("\\", "/"), item_hash))
    for path, item_hash in sorted(normalized):
        digest.update(path.encode("utf-8", "replace"))
        digest.update(b"\0")
        digest.update(item_hash.encode("ascii", "replace"))
        digest.update(b"\n")
    return digest.hexdigest()[:16]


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


def has_verified_plugin_source(
    unminified_paths: Collection[str], unverified_minified_paths: Collection[str]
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


def sourcemap_sources_for_tarball(
    path: str,
    text: str,
    map_blobs: Mapping[str, bytes],
    max_bytes: int = MAX_SOURCEMAP_BYTES,
) -> tuple[list[tuple[str, str]], bool]:
    """Recover ``sourcesContent`` from companion, relative, or inline sourcemaps."""
    companion = f"{path}.map"
    if companion in map_blobs:
        return extract_sourcemap_data(map_blobs[companion], max_bytes=max_bytes)
    target = sourcemap_comment_target(text)
    if not target:
        return [], False
    if target.startswith("data:") and ";base64," in target:
        return decode_inline_sourcemap(target, max_bytes=max_bytes)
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
        return extract_sourcemap_data(map_blobs[joined], max_bytes=max_bytes)
    return [], False


def iter_tarball_javascript(
    body: bytes,
    skipped: dict[str, int],
    *,
    whole_repo: bool,
    telemetry: dict[str, Any] | None = None,
    max_members: int = 50_000,
    max_member_bytes: int = MAX_SOURCEMAP_BYTES,
) -> Iterator[tuple[str, str]]:
    """Yield ``(path, text)`` for scannable JS/TS files inside a repo ``.tar.gz``."""
    js_entries: list[tuple[str, str]] = []
    map_blobs: dict[str, bytes] = {}
    bundle_hashes: dict[str, tuple[int, str]] = {}
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member_count, member in enumerate(archive, 1):
            if member_count > max_members:
                raise tarfile.TarError(f"tarball exceeds {max_members} members")
            if not member.isfile() or member.size < 0 or member.size > max_member_bytes:
                continue
            _, _, relative = member.name.partition("/")
            if is_test_path(relative):
                continue
            if whole_repo:
                path = relative
            else:
                path = component_path(relative)
                if path is None:
                    continue
            if path.endswith(".map"):
                if any(marker in "/" + path for marker in VENDOR_MARKERS):
                    continue
                handle = archive.extractfile(member)
                if handle is not None:
                    map_blobs[path] = handle.read(max_member_bytes + 1)[:max_member_bytes]
                continue
            if not path.endswith(JS_SUFFIXES) or path.endswith(".d.ts"):
                continue
            if any(marker in "/" + path for marker in VENDOR_MARKERS):
                skipped["skipped_vendor"] = skipped.get("skipped_vendor", 0) + 1
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            raw_bytes = handle.read(max_member_bytes + 1)
            if (
                telemetry is not None
                and whole_repo
                and len(raw_bytes) <= max_member_bytes
                and _is_build_bundle_path(path)
                and path.endswith((".js", ".mjs", ".cjs"))
                and not _is_js_config_file(path)
            ):
                base = path.rsplit("/", 1)[-1].lower()
                # Prefer root-level bundle files (depth 0) over nested dist copies.
                depth = path.count("/")
                prev = bundle_hashes.get(base)
                if prev is None or depth < prev[0]:
                    bundle_hashes[base] = (depth, short_sha256(raw_bytes))
            text = raw_bytes[:max_member_bytes].decode("utf-8", "replace")
            js_entries.append((path, text))

    unminified_paths: list[str] = []
    unverified_minified_paths: list[str] = []
    minified_fallback: list[tuple[str, str]] = []

    for path, text in js_entries:
        if not looks_minified_js(path, text):
            unminified_paths.append(path)
            yield path, text
            continue

        extracted, map_complete = sourcemap_sources_for_tarball(
            path, text, map_blobs, max_bytes=max_member_bytes
        )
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
            skipped["skipped_minified"] = skipped.get("skipped_minified", 0) + 1
            unverified_minified_paths.append(path)
            minified_fallback.append((path, text))

    if telemetry is not None:
        telemetry["unminified_paths"] = unminified_paths
        telemetry["unverified_minified_paths"] = unverified_minified_paths
        telemetry["minified_fallback"] = minified_fallback
        if bundle_hashes:
            telemetry["bundle_hashes"] = {
                name: digest for name, (_, digest) in sorted(bundle_hashes.items())[:64]
            }


def apply_minified_js_fallback(
    findings: list[Finding],
    rules: Iterable[Rule],
    fallback_entries: Iterable[tuple[str, str]],
) -> list[Finding]:
    """Run ``minified_safe`` JS rules on skipped bundles and dedupe JS findings."""
    minified_rules = [
        rule
        for rule in rules
        if rule.matchable
        and rule.match
        and rule.match.get("type") == "js"
        and rule.minified_safe
    ]
    if not minified_rules:
        return findings
    extra_js = [
        finding
        for m_path, m_text in fallback_entries
        for finding in match_js_source(m_path, m_text, minified_rules, None, minified_only=True)
    ]
    if not extra_js:
        return findings
    non_js = [f for f in findings if not f.file.endswith(JS_SUFFIXES)]
    js_only = [f for f in findings if f.file.endswith(JS_SUFFIXES)]
    return non_js + dedupe_js_findings(js_only + extra_js)


def strip_js_comments(source: str) -> str:
    """Blank ``//`` and ``/* */`` comments, preserving line numbers.

    String and template literals are honoured, so ``"https://..."`` does not
    lose its tail. A ``/`` starting a regex literal is read as code, which at
    worst treats ``/* inside a regex */`` as a comment -- a shape not seen in
    any real card.
    """
    out: list[str] = []
    state = ""  # "", "line", "block", or the open quote character
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        nxt = source[index + 1] if index + 1 < length else ""
        if state == "":
            if char == "/" and nxt == "/":
                state = "line"
                out.append("  ")
                index += 2
                continue
            if char == "/" and nxt == "*":
                state = "block"
                out.append("  ")
                index += 2
                continue
            if char in "'\"`":
                state = char
            out.append(char)
        elif state == "line":
            if char == "\n":
                state = ""
                out.append("\n")
            else:
                out.append(" ")
        elif state == "block":
            if char == "*" and nxt == "/":
                state = ""
                out.append("  ")
                index += 2
                continue
            out.append("\n" if char == "\n" else " ")
        else:  # inside a string or template literal
            if char == "\\":
                out.append(char)
                if nxt:
                    out.append(nxt)
                    index += 2
                    continue
            elif char == state or (char == "\n" and state != "`"):
                # An unterminated ' or " string ends at the line, the way the
                # parser it was written for would have rejected it anyway.
                state = ""
                out.append(char)
            else:
                out.append(char)
        index += 1
    return "".join(out)


def match_js_source(
    path: str,
    source: str | bytes,
    rules: Iterable[Rule],
    stats: ScanStats | None = None,
    *,
    minified_only: bool = False,
) -> list[Finding]:
    """Run every ``js`` rule over one JavaScript/TypeScript file.

    Text matching, not parsing: one finding per rule at its first occurrence,
    comments stripped first. Legacy WS rules require ``_JS_CONTEXT_RE``;
    declarative ``pattern`` rules support ``ws_command``, ``custom_element``,
    and ``js_import``, with ``minified_safe`` enabling scanning on minified
    bundles. Non-``js`` rules are ignored, the mirror of :func:`match_source`
    ignoring ``js`` ones.
    """
    if isinstance(source, bytes):
        try:
            source = source.decode("utf-8")
        except UnicodeDecodeError:
            if stats:
                stats.syntax_errors.append(f"{path}: undecodable")
            return []

    if stats:
        stats.files_scanned += 1

    text = strip_js_comments(source)
    is_minified = minified_only or looks_minified_js(path, text)
    has_ws_context = bool(_JS_CONTEXT_RE.search(text))

    findings: list[Finding] = []
    for rule in rules:
        matcher = rule.match
        if not matcher or matcher.get("type") != "js":
            continue
        if not _file_allowed(matcher, path):
            continue
        if is_minified and not matcher.get("minified_safe"):
            continue
        pattern = matcher.get("pattern") or matcher.get("pattern_type")
        tokens = matcher.get("tokens") or (
            [matcher["token"]] if matcher.get("token") else []
        )
        if not tokens:
            continue
        if pattern is None:
            if not has_ws_context:
                continue
            for token in tokens:
                if len(token) < JS_MIN_TOKEN_LENGTH:
                    continue
                hit = _js_token_re(token).search(text)
                if hit is None:
                    continue
                evidence = _js_registry_use(text, token)
                offset = evidence.start("token") if evidence else hit.start()
                uncertainty = (
                    ""
                    if evidence
                    else "JavaScript token not tied to a device registry operation"
                )
                findings.append(
                    Finding(
                        rule_id=rule.id,
                        breaks_in=normalise_version(rule.breaks_in),
                        file=path,
                        line=text.count("\n", 0, offset) + 1,
                        confidence=rule.confidence,
                        symbol=token,
                        uncertainty=uncertainty,
                    )
                )
                break
            continue

        for token in tokens:
            result = _js_declarative_hit(pattern, text, token, matcher, has_ws_context)
            if result is None:
                continue
            offset, uncertainty = result
            findings.append(
                Finding(
                    rule_id=rule.id,
                    breaks_in=normalise_version(rule.breaks_in),
                    file=path,
                    line=text.count("\n", 0, offset) + 1,
                    confidence=rule.confidence,
                    symbol=token,
                    uncertainty=uncertainty,
                )
            )
            break

    findings.sort(key=lambda f: (f.file, f.line, f.rule_id))
    return findings


def _js_registry_use(text: str, token: str) -> re.Match[str] | None:
    """Recognise a direct WS send or a field read in an immediate list callback."""
    ws = r"""\.(?:callWS|sendMessagePromise)\s*\(\s*\{\s*(?:type|["']type["'])\s*:\s*"""
    identifier = r"[A-Za-z_$][\w$]*"
    if "/" in token:
        pattern = rf"""{ws}(?P<quote>["'])(?P<token>{re.escape(token)})(?P=quote)(?=\s*[,}}])"""
    else:
        pattern = (
            rf"\bconst\s+(?P<devices>{identifier})\s*=\s*await\s+{identifier}{ws}"
            r"""["']config/device_registry/list["']\s*}\s*\);\s*(?:return\s+)?"""
            rf"(?P=devices)\.(?:filter|find|map|some|every)\(\s*\(?(?P<device>{identifier})"
            rf"\)?\s*=>\s*(?P=device)\.(?P<token>{re.escape(token)})(?![\w$])"
        )
    strings = re.compile(r"""(["'`])(?:\\[\s\S]|(?!\1)[^\\])*\1""")
    literals = list(strings.finditer(text))
    return next((
        hit for hit in re.finditer(pattern, text)
        if not any(literal.start() <= hit.start() < literal.end() for literal in literals)
    ), None)


def dedupe_js_findings(findings: list[Finding]) -> list[Finding]:
    """One finding per rule across a repository.

    A TypeScript card usually ships its compiled bundle too, so the same token
    matches in ``src/card.ts`` and ``dist/card.js``. Both point at the same
    fix; the source file is the one worth a maintainer's click.
    """

    def rank(finding: Finding) -> tuple[bool, bool, str, int]:
        in_dist = ("/" + finding.file).find("/dist/") != -1
        return (bool(finding.uncertainty), in_dist, finding.file, finding.line)

    best: dict[str, Finding] = {}
    for finding in findings:
        current = best.get(finding.rule_id)
        if current is None or rank(finding) < rank(current):
            best[finding.rule_id] = finding
    return sorted(best.values(), key=lambda f: (f.file, f.line, f.rule_id))


def _needles(matcher: dict[str, Any]) -> list[str]:
    """Identifiers a file has to contain before ``matcher`` is worth running.

    Every Python matcher fires on an identifier from its own list -- ``names``,
    ``bases`` or the ``container`` -- and an identifier the parser saw is a
    substring of the text it parsed, so a file with none of them cannot match.
    That is checked on the source string before any walk, because the
    receiver-aware matchers cost more than the parse did. Every shipped
    identifier is ASCII, which is what makes the text test sound.
    """
    container = matcher.get("container")
    if container:
        return [container]
    if matcher.get("names") or matcher.get("methods"):
        return [*(matcher.get("names") or ()), *(matcher.get("methods") or ())]
    if matcher.get("bases"):
        return list(matcher["bases"])
    if matcher.get("type") == "import" and matcher.get("modules"):
        return [module.split(".")[0] for module in matcher["modules"]]
    return []


_DISPATCH = {
    "moduledef": _match_moduledef,
    "classbase": _match_classbase,
    "attr": _match_attr,
    "attr_access": _match_attr_access,
    "attr_access_typed": _match_attr_access_typed,
    "container_use": _match_container_use,
    "call": _match_call,
    "call_kwarg": _match_call_kwarg,
    "call_missing_kwarg": _match_call_missing_kwarg,
    "call_missing_arg_key": _match_call_missing_arg_key,
    "call_hass_argument": _match_call_hass_argument,
    "import": _match_import,
    "import_from": _match_import_from,
}


_FALLBACK_SCOPES = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
)


def _binding_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return node.id
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, ast.alias):
        return node.asname or node.name.split(".")[0]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                         ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def _modern_calls(branch: ast.AST | list[ast.stmt]) -> Iterator[ast.Call]:
    """Find direct replacement calls, not mentions in deferred or dead code."""
    pending = [branch]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            for statement in node:
                pending.append(statement)
                if isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                    break
        elif isinstance(node, (ast.If, ast.IfExp)):
            if isinstance(node.test, ast.Constant):
                pending.append(node.body if node.test.value else node.orelse)
            else:
                pending.extend((node.body, node.orelse))
        elif isinstance(node, ast.Call):
            yield node
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Return, ast.Await)):
            if node.value is not None:
                pending.append(node.value)


def _branch_bindings(branch: ast.AST | list[ast.stmt]) -> Iterator[str | None]:
    # A walrus in a comprehension can bind in the containing scope. Walking
    # the whole branch also conservatively catches nested global/nonlocal writes.
    roots = branch if isinstance(branch, list) else [branch]
    for root in roots:
        yield from map(_binding_name, ast.walk(root))


def _has_keyword(call: ast.Call, keyword: str) -> bool:
    return any(item.arg == keyword for item in call.keywords)


def _receiver_call(call: ast.Call, receiver: str, method: str) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute) and func.attr == method
        and isinstance(func.value, ast.Name) and func.value.id == receiver
    )


def _via_device_fallback(
    call: ast.Call,
    test: ast.expr,
    old_branch: ast.AST | list[ast.stmt],
    modern_branch: ast.AST | list[ast.stmt],
) -> bool:
    if (
        not isinstance(test, ast.Call) or not isinstance(test.func, ast.Name)
        or test.func.id != "hasattr" or len(test.args) != 2 or test.keywords
    ):
        return False
    receiver, feature = test.args
    if (
        not isinstance(receiver, ast.Name) or not isinstance(feature, ast.Constant)
        or feature.value != "async_get_device_by_identifier"
        or not _receiver_call(call, receiver.id, "async_get_or_create")
    ):
        return False
    # The same registry object must be used on both sides of the capability test.
    if receiver.id in _branch_bindings(old_branch) or receiver.id in _branch_bindings(modern_branch):
        return False
    return any(
        _receiver_call(node, receiver.id, "async_get_or_create")
        and _has_keyword(node, "via_device_id")
        and not any(keyword.arg in {None, "via_device"} for keyword in node.keywords)
        for node in _modern_calls(modern_branch)
    )


def _imported_name(node: ast.AST, module: str, symbol: str) -> ast.alias | None:
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module:
        return next((item for item in node.names if item.name == symbol), None)
    return None


def _astral_fallback_flags(tree: ast.Module, bindings: dict[str, list[ast.AST]]) -> dict[str, tuple[str, str]]:
    """Return boolean guards bound by a paired HA import fallback."""
    result = {}
    if "ImportError" in bindings:
        return result
    for block in tree.body:
        if (
            not isinstance(block, ast.Try) or block.orelse or block.finalbody
            or len(block.handlers) != 1
        ):
            continue
        handler = block.handlers[0]
        if not isinstance(handler.type, ast.Name) or handler.type.id != "ImportError":
            continue
        modern = flag = None
        for statement in block.body[:-1]:
            new_import = _imported_name(statement, "homeassistant.helpers.sun", "get_astral_observer")
            if (
                isinstance(statement, ast.ImportFrom) and new_import
                and len(statement.names) == 1 and modern is None
            ):
                modern = new_import
            # HA's Astral dependency supplies these helpers. Arbitrary imports
            # in the try could select the fallback even on a modern HA release.
            elif not (
                isinstance(statement, ast.ImportFrom) and statement.level == 0
                and statement.module == "astral.sun"
                and {item.name for item in statement.names} <= {"azimuth", "elevation"}
            ):
                break
        else:
            tail = block.body[-1]
            if (
                modern and isinstance(tail, ast.Assign) and len(tail.targets) == 1
                and isinstance(tail.targets[0], ast.Name)
                and isinstance(tail.value, ast.Constant) and tail.value.value is True
            ):
                flag = tail.targets[0]
        if flag is None or modern is None or len(handler.body) < 2:
            continue
        old = _imported_name(handler.body[0], "homeassistant.helpers.sun", "get_astral_location")
        fallback = handler.body[1]
        if not (
            old and isinstance(fallback, ast.Assign) and len(fallback.targets) == 1
            and isinstance(fallback.targets[0], ast.Name) and fallback.targets[0].id == flag.id
            and isinstance(fallback.value, ast.Constant) and fallback.value.value is False
        ):
            continue
        new_name, old_name = modern.asname or modern.name, old.asname or old.name
        if (
            set(bindings.get(flag.id, ())) == {flag, fallback.targets[0]}
            and bindings.get(new_name) == [modern] and bindings.get(old_name) == [old]
        ):
            result[flag.id] = (new_name, old_name)
    return result


def _fallback_branches(
    call: ast.AST, parents: dict[ast.AST, tuple[ast.AST, str]], *, immediate: bool = True,
) -> Iterator[tuple[ast.expr, ast.AST | list[ast.stmt], ast.AST | list[ast.stmt]]]:
    """Yield an absence branch or an immediate fallback after a modern return."""
    current: ast.AST = call
    while current in parents:
        parent, field = parents[current]
        if isinstance(parent, _FALLBACK_SCOPES):
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and field == "body":
                index = parent.body.index(current)
                guards = parent.body[max(0, index - 1):index] if immediate else parent.body[:index]
                for guard in guards:
                    if (
                        isinstance(guard, ast.If) and not guard.orelse
                        and isinstance(guard.body[-1], ast.Return)
                        and (not immediate or len(guard.body) == 1)
                        and not (
                            isinstance(guard.test, ast.UnaryOp) and isinstance(guard.test.op, ast.Not)
                        )
                    ):
                        yield guard.test, current if immediate else parent.body[
                            parent.body.index(guard) + 1:index + 1
                        ], guard.body
            return
        if isinstance(parent, (ast.If, ast.IfExp)):
            test = parent.test
            if field == "body" and isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                yield test.operand, parent.body, parent.orelse
            elif field == "orelse" and not (
                isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
            ):
                yield test, parent.orelse, parent.body
        current = parent


def _source_context(
    nodes: Iterable[ast.AST],
) -> tuple[dict[str, list[ast.AST]], dict[ast.AST, tuple[ast.AST, str]]]:
    bindings: dict[str, list[ast.AST]] = {}
    parents: dict[ast.AST, tuple[ast.AST, str]] = {}
    for node in nodes:
        if (name := _binding_name(node)) is not None:
            bindings.setdefault(name, []).append(node)
        for field_name, value in ast.iter_fields(node):
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    parents[child] = (node, field_name)
    return bindings, parents


_REGISTRY_MODULE = "homeassistant.helpers.device_registry"
_REGISTRY_TYPES = {
    "module": _REGISTRY_MODULE,
    "registry_factory": "async_get",
    "registry_types": ["DeviceRegistry"],
    "entry_types": ["DeviceEntry", "DeletedDeviceEntry", "ChildDeviceEntry"],
    "entry_methods": ["async_get", "async_get_device", "async_get_device_by_identifier",
                      "async_get_device_by_connection", "async_get_or_create"],
    "entry_functions": ["async_entries_for_config_entry", "async_entries_for_area",
                        "async_entries_for_label", "async_entries_for_parent_device"],
    "entry_containers": ["devices", "deleted_devices"],
    "entry_params": {"async_remove_config_entry_device": 3},
}
_TRACKER_MODULE = "homeassistant.components.device_tracker"
_CONCENTRATION_MEMBERS = {
    "CONCENTRATION_MICROGRAMS_PER_CUBIC_METER": "UnitOfDensity.MICROGRAMS_PER_CUBIC_METER",
    "CONCENTRATION_PARTS_PER_MILLION": "UnitOfRatio.PARTS_PER_MILLION",
}
_REGISTRY_FEATURES = {
    # (known Core capability, fallback receiver type). A name or comment
    # suggesting compatibility is not evidence that the capability exists.
    "device-registry-async-get-device": ("async_get_device_by_identifier", "registry"),
    "device-registry-config-entry-mutation-params": ("new_config_entry_id", "registry"),
    "device-entry-primary-config-entry": ("config_entry_id", "entry"),
    "device-entry-config-entries": ("config_entry_id", "entry"),
}


def _simple_assign(stmt: ast.stmt) -> tuple[str, ast.expr] | None:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        return stmt.targets[0].id, stmt.value
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
        return stmt.target.id, stmt.value
    return None


def _module_location(path: str) -> tuple[tuple[str, ...], str]:
    parts = PurePosixPath(path).with_suffix("").parts
    if not parts:
        return (), ""
    package = parts[:-1]
    module = ".".join(package if parts[-1] == "__init__" else parts)
    return package, module


def _inline_version_kind(node: ast.expr, resolve: Callable[[ast.expr], str | None]) -> str | None:
    if isinstance(node, ast.Tuple) and len(node.elts) == 2 and [
        resolve(part) for part in node.elts
    ] == ["homeassistant.const.MAJOR_VERSION", "homeassistant.const.MINOR_VERSION"]:
        return "tuple"
    if (
        isinstance(node, ast.Call) and resolve(node.func) == "awesomeversion.AwesomeVersion"
        and len(node.args) == 1 and not node.keywords
        and resolve(node.args[0]) == "homeassistant.const.__version__"
    ):
        return "awesome"
    return None


def _extract_version_symbols(
    path: str, tree: ast.Module, imports: dict[str, str], bindings: dict[str, list[ast.AST]],
) -> dict[str, str]:
    """Record module-level aliases of Home Assistant's version tuple or AwesomeVersion."""
    if "*" in bindings:
        return {}
    _, module = _module_location(path)
    if not module:
        return {}

    def stable(node: ast.expr) -> str | None:
        if not (name := _dotted(node)):
            return None
        bound = bindings.get(name.split(".")[0], [])
        if len(bound) == 1 and isinstance(bound[0], ast.alias):
            return resolve_imported_name(node, imports)
        return None

    found: dict[str, str] = {}
    for stmt in tree.body:
        pair = _simple_assign(stmt)
        if pair and len(bindings.get(pair[0], ())) == 1:
            if kind := _inline_version_kind(pair[1], stable):
                found[f"{module}.{pair[0]}"] = kind
    return found


class _MatchEvidence:
    """Prove only small, local absence guards. Keep other matches visible."""

    def __init__(
        self, tree: ast.Module, imports: dict[str, str], *,
        path: str = "", version_symbols: dict[str, str] | None = None,
    ) -> None:
        self.tree = tree
        self.imports = imports
        self.bindings, self.parents = _source_context(ast.walk(tree))
        self.package, self.module = _module_location(path)
        self.version_symbols = dict(version_symbols or {})
        self.version_symbols.update(_extract_version_symbols(path, tree, imports, self.bindings))
        self.external_bindings = {
            name for node in self.parents if isinstance(node, (ast.Global, ast.Nonlocal))
            for name in node.names
        }
        self.types: dict[ast.AST, tuple[set[str], set[str]]] | None = None
        self.type_imports: dict[str, str] = {}
        self.astral_flags: dict[str, tuple[str, str]] | None = None

    def _stable_import(self, node: ast.expr) -> str | None:
        if "*" in self.bindings or not (name := _dotted(node)):
            return None
        bindings = self.bindings.get(name.split(".")[0], [])
        if len(bindings) == 1 and isinstance(bindings[0], ast.alias):
            return resolve_imported_name(node, self.imports)
        return None

    def _resolve_symbol(self, node: ast.expr) -> str | None:
        if "*" in self.bindings or not (name := _dotted(node)):
            return None
        if isinstance(node, ast.Name) and len(self.bindings.get(node.id, ())) == 1:
            if self.module and f"{self.module}.{node.id}" in self.version_symbols:
                return f"{self.module}.{node.id}"
        head, dot, tail = name.partition(".")
        bindings = self.bindings.get(head, [])
        if len(bindings) == 1 and isinstance(bindings[0], ast.alias):
            stmt, _ = self.parents.get(bindings[0], (None, ""))
            if isinstance(stmt, ast.ImportFrom) and stmt.level:
                if stmt.level > len(self.package):
                    return None
                prefix = ".".join(self.package[: len(self.package) - stmt.level + 1])
                base = f"{prefix}.{stmt.module}" if stmt.module else prefix
                full = f"{base}.{bindings[0].name}"
                return f"{full}.{tail}" if dot else full
            return resolve_imported_name(node, self.imports)
        return None

    def _version_kind(self, node: ast.expr) -> str | None:
        if kind := _inline_version_kind(node, self._stable_import):
            return kind
        symbol = self._resolve_symbol(node)
        return self.version_symbols.get(symbol) if symbol else None

    def inactive(self, node: ast.AST, rule: Rule | None = None) -> bool:
        current = node
        while current in self.parents:
            parent, field = self.parents[current]
            if isinstance(parent, (ast.If, ast.IfExp)) and field in {"body", "orelse"}:
                test = parent.test
                negate = False
                while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                    test, negate = test.operand, not negate
                value = (
                    test.value if isinstance(test, ast.Constant) and isinstance(test.value, bool)
                    else False if self._stable_import(test) == "typing.TYPE_CHECKING" else None
                )
                if value is not None and (value != negate) != (field == "body"):
                    return True
                # Only prune older-version branches. A future branch that
                # still uses a deprecated API is not a compatibility fallback.
                if rule and self._older_version_branch(test, field, negate, rule.breaks_in):
                    return True
            current = parent
        if rule and isinstance(node, (ast.Import, ast.ImportFrom)):
            if (rule.match or {}).get("skip_import_error_guard") and self._import_error_guarded(node):
                return True
            if isinstance(node, ast.ImportFrom):
                return self._modern_import_first(node, rule)
        return False

    def _is_import_error_handler(self, handler: ast.ExceptHandler) -> bool:
        if handler.type is None:
            return False
        if (
            "ImportError" in self.bindings
            or "ModuleNotFoundError" in self.bindings
            or "*" in self.bindings
        ):
            return False
        if len(handler.body) == 1 and isinstance(handler.body[0], ast.Raise):
            return False
        if isinstance(handler.type, ast.Name):
            return handler.type.id in ("ImportError", "ModuleNotFoundError")
        if isinstance(handler.type, ast.Tuple):
            return any(
                isinstance(elt, ast.Name)
                and elt.id in ("ImportError", "ModuleNotFoundError")
                for elt in handler.type.elts
            )
        return False

    def _import_error_guarded(self, node: ast.AST) -> bool:
        current = node
        while current in self.parents:
            parent, field = self.parents[current]
            if isinstance(parent, _FALLBACK_SCOPES):
                return False
            if isinstance(parent, ast.Try) and field == "body":
                if any(self._is_import_error_handler(h) for h in parent.handlers):
                    return True
            elif isinstance(parent, ast.ExceptHandler) and field == "body":
                block, _ = self.parents.get(parent, (None, ""))
                if (
                    isinstance(block, ast.Try)
                    and block.body
                    and self._is_import_error_handler(parent)
                ):
                    return True
            current = parent
        return False

    def paired_fallback(self, rule: Rule, call: ast.AST) -> bool:
        if not isinstance(call, ast.Call) or "*" in self.bindings:
            return False
        via_device = rule.id == "device-info-via-device"
        if via_device:
            if "hasattr" in self.bindings:
                return False
        elif rule.id != "core-call-get-astral-location":
            return False
        elif self.astral_flags is None:
            self.astral_flags = _astral_fallback_flags(self.tree, self.bindings)

        for test, fallback, modern in _fallback_branches(call, self.parents):
            if via_device and _via_device_fallback(call, test, fallback, modern):
                receiver = call.func.value
                if self._unrebound_name(call, receiver.id) and self._receiver(call, receiver, "registry"):
                    return True
            if isinstance(test, ast.Name) and self.astral_flags and test.id in self.astral_flags:
                new_name, old_name = self.astral_flags[test.id]
                if isinstance(call.func, ast.Name) and call.func.id == old_name and any(
                    isinstance(node.func, ast.Name) and node.func.id == new_name
                    for node in _modern_calls(modern)
                ):
                    return True
        return False

    def _older_version_branch(self, test: ast.expr, field: str, negate: bool, deadline: str) -> bool:
        if not VERSION_RE.fullmatch(deadline):
            return False
        if isinstance(test, ast.BoolOp):
            conjoin = isinstance(test.op, ast.And) != negate
            if conjoin == (field == "body"):
                return any(self._older_version_branch(v, field, negate, deadline) for v in test.values)
            return False
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
            return False
        left, right = test.left, test.comparators[0]
        op = test.ops[0]
        if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            return False
        older = isinstance(op, (ast.Lt, ast.LtE)) != negate
        if older != (field == "body"):
            return False
        strict_lt = isinstance(op, (ast.Lt, ast.GtE))
        kind = self._version_kind(left)
        if kind == "tuple" and isinstance(right, ast.Tuple):
            parts = [part.value for part in right.elts if isinstance(part, ast.Constant)]
            if not (len(parts) == len(right.elts) == 2 and all(type(part) is int for part in parts)):
                return False
            limit = parse_version(deadline)[:2]
            return tuple(parts) <= limit if strict_lt else tuple(parts) < limit
        if kind == "awesome":
            threshold = None
            if (
                isinstance(right, ast.Call)
                and self._stable_import(right.func) == "awesomeversion.AwesomeVersion"
                and len(right.args) == 1 and not right.keywords
                and isinstance(right.args[0], ast.Constant) and isinstance(right.args[0].value, str)
            ):
                threshold = right.args[0].value
            elif isinstance(right, ast.Constant) and isinstance(right.value, str):
                threshold = right.value
            if threshold and VERSION_RE.fullmatch(threshold) is not None:
                limit = parse_version(deadline)
                return parse_version(threshold) <= limit if strict_lt else parse_version(threshold) < limit
        return False

    def _modern_import_first(self, node: ast.ImportFrom, rule: Rule) -> bool:
        handler, field = self.parents[node]
        if not isinstance(handler, ast.ExceptHandler) or field != "body":
            return False
        block, _ = self.parents[handler]
        if (
            not isinstance(block, ast.Try)
            or not isinstance(handler.type, ast.Name) or handler.type.id != "ImportError"
            or "ImportError" in self.bindings or "*" in self.bindings
        ):
            return False
        modern = block.body[0]
        if not (isinstance(modern, ast.ImportFrom) and not modern.level):
            return False
        if (
            node.module == modern.module == "homeassistant.const"
            and {alias.name for alias in modern.names} <= {"UnitOfDensity", "UnitOfRatio"}
        ):
            enums = {alias.asname or alias.name: alias.name for alias in modern.names}
            assignments = {}
            for stmt in (*block.body[1:], *block.orelse):
                pair = _simple_assign(stmt)
                if not (
                    pair and isinstance(pair[1], ast.Attribute)
                    and isinstance(pair[1].value, ast.Name) and pair[1].value.id in enums
                ):
                    return False
                assignments[pair[0]] = f"{enums[pair[1].value.id]}.{pair[1].attr}"
            aliases: dict[str, list[str]] = {}
            for stmt in handler.body:
                if (pair := _simple_assign(stmt)) and isinstance(pair[1], ast.Name):
                    aliases.setdefault(pair[1].id, []).append(pair[0])
            candidates = [old for old in node.names if old.name in rule.match["names"]]
            return bool(candidates) and all(
                old.name in _CONCENTRATION_MEMBERS
                and (
                    assignments.get(bound := (old.asname or old.name)) == _CONCENTRATION_MEMBERS[old.name]
                    or (
                        bound in aliases
                        and all(assignments.get(target) == _CONCENTRATION_MEMBERS[old.name] for target in aliases[bound])
                    )
                )
                for old in candidates
            )
        if len(block.body) != 1:
            return False
        if node.module == modern.module == "homeassistant.helpers.typing":
            if {alias.name for alias in modern.names} != {"Undefined"}:
                return False
            candidates = [old for old in node.names if old.name in rule.match["names"]]
            return bool(candidates) and all(
                any(
                    new.name == "Undefined" and (new.asname or new.name) == (old.asname or old.name)
                    for new in modern.names
                )
                for old in candidates
            )
        if node.module == f"{_TRACKER_MODULE}.config_entry":
            allowed = {_TRACKER_MODULE, f"{_TRACKER_MODULE}.entity", f"{_TRACKER_MODULE}.const"}
            # Every imported name must be part of this migration. An unrelated
            # missing name in the same try can still select the old import.
            names = {"TrackerEntity", "TrackerEntityDescription", "BaseTrackerEntity",
                     "ScannerEntity", "SourceType"}
            if modern.module not in allowed or any(
                alias.name not in names or (
                    modern.module == f"{_TRACKER_MODULE}.const" and alias.name != "SourceType"
                ) for alias in modern.names
            ):
                return False
            return any(
                old.name in rule.match["names"] and new.name == old.name
                and (new.asname or new.name) == (old.asname or old.name)
                for old in node.names for new in modern.names
            )
        return False

    def _receiver(self, node: ast.AST, receiver: ast.expr, kind: str) -> bool:
        # Type inference is flow-insensitive. A reassignment can turn a real
        # registry into an unrelated object by the time this line runs.
        target = receiver.target if isinstance(receiver, ast.NamedExpr) else receiver
        if isinstance(target, ast.Name) and not self._unrebound_name(node, target.id):
            return False
        if self.types is None:
            if "*" not in self.bindings:
                self.type_imports = {
                    key: value for key, value in self.imports.items()
                    if (bindings := self.bindings.get(key.split(".")[0]))
                    and len(bindings) == 1 and isinstance(bindings[0], ast.alias)
                }
            self.types = {
                n: (registry, entry) for n, registry, entry in
                _walk_typed_scopes(_REGISTRY_TYPES, self.tree, self.type_imports)
            }
        registry, entries = self.types.get(node, (set(), set()))
        if kind == "registry":
            return _dotted(receiver) in registry or (
                isinstance(receiver, ast.Call) and _is_factory_call(
                    _REGISTRY_TYPES, receiver, self.type_imports
                )
            )
        return (
            isinstance(target, ast.Name) and target.id in entries
            or _yields_entry(_REGISTRY_TYPES, receiver, self.type_imports, registry)
        )

    def _previous_binding(self, test: ast.AST, expr: ast.expr) -> ast.expr:
        if not isinstance(expr, ast.Name) or len(self.bindings.get(expr.id, ())) != 1:
            return expr
        guard, _ = self.parents[test]
        while not isinstance(guard, (ast.If, ast.IfExp)) and guard in self.parents:
            guard, _ = self.parents[guard]
        if not isinstance(guard, ast.If):
            return expr
        parent, field = self.parents[guard]
        suite = getattr(parent, field)
        index = suite.index(guard)
        if index and isinstance(previous := suite[index - 1], ast.Assign) and (
            len(previous.targets) == 1 and isinstance(previous.targets[0], ast.Name)
            and previous.targets[0].id == expr.id
        ):
            return previous.value
        return expr

    def _hasattr_guard(self, test: ast.expr) -> tuple[ast.expr, str] | None:
        if not (isinstance(test, ast.Call) and isinstance(test.func, ast.Name)
                and not test.keywords and "*" not in self.bindings):
            return None
        args = test.args
        if test.func.id != "hasattr":
            # A wrapper with no executable code beyond returning hasattr.
            definitions = self.bindings.get(test.func.id, ())
            if len(definitions) != 1 or definitions[0] not in self.tree.body:
                return None
            definition = definitions[0]
            if not isinstance(definition, ast.FunctionDef) or definition.decorator_list or len(args) != 1:
                return None
            body = definition.body[1:] if ast.get_docstring(definition) else definition.body
            if not (
                len(definition.args.args) == len(_all_args(definition)) == 1
                and len(body) == 1 and isinstance(body[0], ast.Return)
                and isinstance(body[0].value, ast.Call)
            ):
                return None
            test = body[0].value
            if not (
                isinstance(test.func, ast.Name) and test.func.id == "hasattr"
                and len(test.args) == 2 and not test.keywords
                and isinstance(test.args[0], ast.Name)
                and test.args[0].id == definition.args.args[0].arg
            ):
                return None
            args = [args[0], test.args[1]]
        if "hasattr" in self.bindings or len(args) != 2 or not isinstance(args[1], ast.Constant):
            return None
        return args[0], args[1].value

    def _positive_feature(self, test: ast.expr) -> tuple[ast.expr, str] | None:
        if result := self._hasattr_guard(test):
            return result
        if isinstance(test, ast.NamedExpr):
            return self._lookup_getattr(test.value)
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
            return None
        right = test.comparators[0]
        if isinstance(test.ops[0], ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
            # A method is non-null on Core. The same inference is not valid for
            # data attributes whose values can legitimately be None.
            expr = test.left.value if isinstance(test.left, ast.NamedExpr) else self._previous_binding(test, test.left)
            return self._lookup_getattr(expr)
        if isinstance(test.ops[0], ast.In) and isinstance(test.left, ast.Constant):
            expr = self._previous_binding(test, right)
            if isinstance(expr, ast.Attribute) and expr.attr == "parameters" and (
                isinstance(call := expr.value, ast.Call)
                and self._stable_import(call.func) == "inspect.signature"
                and len(call.args) == 1 and not call.keywords
                and isinstance(method := call.args[0], ast.Attribute)
                and method.attr == "async_update_device"
            ):
                return method.value, test.left.value
        return None

    def _lookup_getattr(self, expr: ast.expr) -> tuple[ast.expr, str] | None:
        if (
            isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
            and expr.func.id == "getattr" and "getattr" not in self.bindings
            and "*" not in self.bindings and len(expr.args) == 3 and not expr.keywords
            and isinstance(expr.args[1], ast.Constant)
            and expr.args[1].value in {"async_get_device_by_identifier", "async_get_devices"}
            and isinstance(expr.args[2], ast.Constant) and expr.args[2].value is None
        ):
            return expr.args[0], expr.args[1].value
        return None

    def _unrebound_name(self, use: ast.AST, name: str) -> bool:
        if name in self.external_bindings:
            return False
        owners = set()
        current = use
        while current in self.parents:
            current = self.parents[current][0]
            if isinstance(current, (*_FALLBACK_SCOPES, ast.Module)):
                owners.add(current)
        bindings = 0
        for binding in self.bindings.get(name, ()):
            current = binding
            while current in self.parents:
                current = self.parents[current][0]
                if isinstance(current, (ast.ClassDef, ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    bindings += current in owners
                    break
        return bindings == 1

    def registry_fallback(self, rule: Rule, node: ast.AST) -> bool:
        if rule.id not in _REGISTRY_FEATURES or "*" in self.bindings:
            return False
        feature, kind = _REGISTRY_FEATURES[rule.id]
        for test, old, modern in _fallback_branches(node, self.parents, immediate=False):
            result = self._positive_feature(test)
            features = {feature}
            if feature == "new_config_entry_id":
                features.add("config_entry_id")
            elif feature == "async_get_device_by_identifier":
                features.add("async_get_devices")
            if not result or result[1] not in features:
                continue
            target, capability = result
            if capability == "new_config_entry_id" and not (
                isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.In)
            ):
                continue
            if not isinstance(target, ast.Name) or not self._unrebound_name(node, target.id) or any(
                target.id in _branch_bindings(branch) for branch in (old, modern)
            ):
                continue
            guard_kind = "entry" if capability == "config_entry_id" else "registry"
            if not self._receiver(node, target, guard_kind):
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                receiver = node.func.value
                if not (
                    isinstance(receiver, ast.Name) and self._unrebound_name(node, receiver.id)
                    and self._receiver(node, receiver, kind)
                ):
                    continue
                if guard_kind == kind and receiver.id != target.id:
                    continue
                if guard_kind != kind and not (
                    node.args and _dotted(node.args[0]) == f"{target.id}.id"
                    and any(
                        _dotted(call.func) == _dotted(node.func)
                        and any(k.arg in {"new_config_entry_id", "new_config_subentry_id"} for k in call.keywords)
                        for call in _modern_calls(modern)
                    )
                ):
                    continue
                return True
            if isinstance(node, ast.Attribute) and _dotted(node.value) == target.id:
                return True
        return False

    def uncertainty(self, rule: Rule, node: ast.AST, symbol: str) -> str:
        matcher = rule.match
        if rule.id in {"device-registry-devices-mapping", "device-entry-config-entries"}:
            current = node
            while current in self.parents:
                current, _ = self.parents[current]
                if isinstance(current, ast.ExceptHandler):
                    block, _ = self.parents[current]
                    if (
                        isinstance(block, ast.Try) and len(block.body) == 1
                        and isinstance(current.type, ast.Name) and current.type.id == "AttributeError"
                        and any(
                            self._stable_import(call.func) == f"{_REGISTRY_MODULE}.async_entries_for_config_entry"
                            for call in _modern_calls(block.body)
                        )
                    ):
                        return "Compatibility handler can also catch errors from inside the modern API"
                    break
                if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    break
        if isinstance(node, ast.Call):
            name = _called_name(node)
            resolved = _resolve_call_module(node, name, self.imports)
            if resolved and resolved.startswith("homeassistant.") and (
                not (dotted := _dotted(node.func)) or not self._unrebound_name(node, dotted.split(".")[0])
            ):
                return "Imported Home Assistant callable may be shadowed"
            if matcher.get("allow_unresolved_attribute") and resolved is None:
                if not isinstance(node.func, ast.Attribute) or not self._receiver(node, node.func.value, "registry"):
                    return "Home Assistant device registry receiver not established"
            if name == "DeviceInfo" and rule.id.startswith("device-info-"):
                if resolved not in {
                    f"{_REGISTRY_MODULE}.DeviceInfo", "homeassistant.helpers.entity.DeviceInfo",
                }:
                    return "Home Assistant DeviceInfo constructor not established"
            if name == "async_get_or_create" and rule.id.startswith("device-info-"):
                if not isinstance(node.func, ast.Attribute) or not self._receiver(node, node.func.value, "registry"):
                    return "Home Assistant device registry receiver not established"
            if rule.id == "async-initialize-triggers-home-assistant-start" and resolved != (
                "homeassistant.helpers.trigger.async_initialize_triggers"
            ):
                return "Home Assistant trigger helper not established"
        if matcher["type"] == "attr_access_typed" or (
            matcher["type"] == "attr_access" and rule.id == "device-entry-primary-config-entry"
        ):
            if not self._receiver(node, node.value, "entry"):
                return "Home Assistant DeviceEntry receiver not established"
        if matcher["type"] == "attr" and rule.id.startswith("device-tracker-"):
            current = node
            while current in self.parents:
                current, _ = self.parents[current]
                if isinstance(current, ast.ClassDef):
                    classes = {cls.name: cls for cls in self.tree.body if isinstance(cls, ast.ClassDef)}
                    candidates = [current]
                    for base in current.bases:
                        if isinstance(base, ast.Name) and base.id in classes:
                            candidates.append(classes[base.id])
                    if not any(
                        (resolved := self._stable_import(base))
                        and resolved.startswith(f"{_TRACKER_MODULE}.")
                        and resolved.rsplit(".", 1)[-1] in matcher["in_class_base"]
                        for cls in candidates for base in cls.bases
                    ):
                        return "Home Assistant tracker base class not established"
                    break
        if matcher["type"] == "classbase" and rule.origin in {"core-ast", "manual"}:
            if not any(
                (resolved := self._stable_import(base))
                and resolved.startswith("homeassistant.") and resolved.endswith(f".{symbol}")
                for base in node.bases
            ):
                return "Home Assistant base class not established"
        return ""


def match_source(
    path: str, source: str | bytes, rules: Iterable[Rule], stats: ScanStats | None = None,
    *, _entity_scan: _EntityMemberScan | None = None,
    _version_symbols: dict[str, str] | None = None,
) -> list[Finding]:
    """Parse ``source`` and return every finding for ``rules``.

    A :class:`SyntaxError` in third-party code is recorded and swallowed --
    never allowed to abort a crawl.  ``path`` is the repo-relative path used in
    the finding and in ``files`` matcher constraints.
    """
    if isinstance(source, bytes):
        try:
            source = source.decode("utf-8")
        except UnicodeDecodeError:
            try:
                source = source.decode("latin-1")
            except Exception:  # pragma: no cover - latin-1 never fails in practice
                if stats:
                    stats.syntax_errors.append(f"{path}: undecodable")
                return []

    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as err:
        if stats:
            stats.syntax_errors.append(f"{path}: {type(err).__name__}: {err}")
        return []

    if stats:
        stats.files_scanned += 1

    imports = build_import_map(tree)
    hits: dict[tuple[str, int], Finding] = {}
    evidence = None
    findings: list[Finding] = []

    rules = list(rules)
    entity_scan = _entity_scan if _entity_scan is not None else _EntityMemberScan(rules)
    if entity_scan.rules:
        entity_scan.collect(path, tree)
        if _entity_scan is None:
            findings.extend(entity_scan.findings())

    for rule in rules:
        matcher = rule.match
        if not matcher:
            continue
        handler = _DISPATCH.get(matcher.get("type", ""))
        if handler is None or not _file_allowed(matcher, path):
            continue
        needles = _needles(matcher)
        if needles and not any(needle in source for needle in needles):
            continue
        notice_line = (
            _icloud3_yaml_notice_line(tree)
            if rule.id == "legacy-device-tracker-platform"
            and PurePosixPath(path).parts[-3:]
            == ("custom_components", "icloud3", "device_tracker.py")
            else None
        )
        for node, symbol in handler(matcher, tree, imports):
            line = node.lineno
            if line == notice_line:
                continue
            if evidence is None:
                evidence = _MatchEvidence(
                    tree, imports, path=path, version_symbols=_version_symbols,
                )
            if (
                evidence.inactive(node, rule) or evidence.paired_fallback(rule, node)
                or evidence.registry_fallback(rule, node)
            ):
                continue
            key = rule.id, line
            uncertainty = evidence.uncertainty(rule, node, symbol)
            if key not in hits or (hits[key].uncertainty and not uncertainty):
                hits[key] = Finding(
                    rule_id=rule.id,
                    breaks_in=normalise_version(rule.breaks_in),
                    file=path,
                    line=line,
                    confidence=rule.confidence,
                    symbol=symbol,
                    uncertainty=uncertainty,
                )

    findings.extend(hits.values())
    findings.sort(key=lambda f: (f.file, f.line, f.rule_id))
    return findings


_PEP440_PRE_MAP = {
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "c": 3,
    "pre": 3,
    "preview": 3,
    "rc": 3,
}
_PEP440_RE = re.compile(
    r"""^\s*v?
    (?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?P<pre>[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|rc|c)[-_.]?(?P<pre_n>[0-9]+)?)?
    (?P<post>(?:-(?P<post_n1>[0-9]+))|(?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?))?
    (?P<dev>[-_.]?dev[-_.]?(?P<dev_n>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[._-][a-z0-9]+)*))?
    \s*$""",
    re.VERBOSE | re.IGNORECASE,
)
_PEP440_WILDCARD_RE = re.compile(
    r"^\s*v?(?:(?P<epoch>[0-9]+)!)?(?P<prefix>[0-9]+(?:\.[0-9]+)*)\.\*\s*$",
    re.IGNORECASE,
)
_REQ_HEAD_RE = re.compile(
    r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[[^\]]*\])?\s*(.*)$"
)
_SPEC_CLAUSE_RE = re.compile(r"^\s*(===|==|~=|<=|>=|<|>|!=)\s*(.+?)\s*$")
_HARD_CONFLICT_OPS = frozenset({"==", "===", "<", "<=", "~="})


@dataclass(frozen=True)
class _Pep440Version:
    epoch: int
    release_raw: tuple[int, ...]
    cmp_key: tuple[Any, ...]
    local_key: tuple[tuple[int, int | str], ...] | None


def normalize_package_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def parse_pep440_version(raw: str) -> _Pep440Version | None:
    """Parse a PEP 440 version string into a comparable key using stdlib only."""
    match = _PEP440_RE.match(raw)
    if not match:
        return None
    epoch = int(match.group("epoch") or 0)
    release_raw = tuple(int(part) for part in match.group("release").split("."))
    stripped = list(release_raw)
    while stripped and stripped[-1] == 0:
        stripped.pop()
    pre_l = match.group("pre_l")
    post_group = match.group("post")
    dev_group = match.group("dev")
    if pre_l is None and post_group is None and dev_group is not None:
        pre_tag = (0, 0, 0)
    elif pre_l is None:
        pre_tag = (2, 0, 0)
    else:
        pre_tag = (1, _PEP440_PRE_MAP[pre_l.lower()], int(match.group("pre_n") or 0))
    if post_group is None:
        post_tag = (0, 0)
    else:
        post_num = match.group("post_n1") or match.group("post_n2") or "0"
        post_tag = (1, int(post_num))
    dev_tag = (1, 0) if dev_group is None else (0, int(match.group("dev_n") or 0))
    local_raw = match.group("local")
    local_key = (
        tuple(
            (0, int(part)) if part.isdigit() else (1, part.lower())
            for part in re.split(r"[._-]", local_raw)
        )
        if local_raw
        else None
    )
    cmp_key = (epoch, tuple(stripped), pre_tag, post_tag, dev_tag)
    return _Pep440Version(epoch, release_raw, cmp_key, local_key)


def _match_wildcard_prefix(
    core: _Pep440Version, spec_epoch: int, prefix: tuple[int, ...]
) -> bool:
    if core.epoch != spec_epoch:
        return False
    padded = core.release_raw + (0,) * max(0, len(prefix) - len(core.release_raw))
    return padded[: len(prefix)] == prefix


def _parse_requirement(raw: str) -> tuple[str, list[tuple[str, str]]] | None:
    """Parse ``pkg[extras] op ver,...`` skipping markers, URLs, and unpinned names."""
    text = raw.strip()
    if not text or ";" in text or "@" in text or "://" in text or text.startswith("-"):
        return None
    head = _REQ_HEAD_RE.match(text)
    if not head:
        return None
    pkg = normalize_package_name(head.group(1))
    spec_part = head.group(2).strip()
    if "[" in spec_part or "]" in spec_part:
        return None
    if spec_part.startswith("(") and spec_part.endswith(")"):
        spec_part = spec_part[1:-1].strip()
    if not spec_part:
        return None

    clauses: list[tuple[str, str]] = []
    for raw_clause in spec_part.split(","):
        clause = raw_clause.strip()
        if not clause:
            return None
        match = _SPEC_CLAUSE_RE.match(clause)
        if not match:
            return None
        op, ver_str = match.group(1), match.group(2).strip()
        if op == "===":
            clauses.append((op, ver_str))
            continue
        if ver_str.endswith(".*"):
            if op not in ("==", "!=") or not _PEP440_WILDCARD_RE.match(ver_str):
                return None
            clauses.append((op, ver_str))
            continue
        parsed = parse_pep440_version(ver_str)
        if parsed is None or (op == "~=" and len(parsed.release_raw) < 2):
            return None
        clauses.append((op, ver_str))
    return pkg, clauses


def _clause_excludes_core(
    op: str, ver_str: str, core: _Pep440Version, core_raw: str
) -> bool:
    if op not in _HARD_CONFLICT_OPS:
        return False
    if op == "===":
        return core_raw.strip().lower() != ver_str.strip().lower()
    if op == "==" and ver_str.endswith(".*"):
        wm = _PEP440_WILDCARD_RE.match(ver_str)
        if not wm:
            return False
        spec_epoch = int(wm.group("epoch") or 0)
        prefix = tuple(int(part) for part in wm.group("prefix").split("."))
        return not _match_wildcard_prefix(core, spec_epoch, prefix)
    spec = parse_pep440_version(ver_str)
    if spec is None:
        return False
    if op == "==":
        if spec.local_key is not None:
            return (core.cmp_key, core.local_key or ()) != (spec.cmp_key, spec.local_key)
        return core.cmp_key != spec.cmp_key
    if op == "<":
        return not (core.cmp_key < spec.cmp_key)
    if op == "<=":
        return not (core.cmp_key <= spec.cmp_key)
    if op == "~=":
        prefix = spec.release_raw[:-1]
        return core.cmp_key < spec.cmp_key or not _match_wildcard_prefix(
            core, spec.epoch, prefix
        )
    return False


def _requirement_conflicts(clauses: list[tuple[str, str]], core_ver_raw: str) -> bool:
    """True when a hard specifier clause provably excludes ``core_ver_raw``."""
    core = parse_pep440_version(core_ver_raw)
    if core is None:
        return any(
            op == "===" and core_ver_raw.strip().lower() != ver.strip().lower()
            for op, ver in clauses
        )
    return any(_clause_excludes_core(op, ver, core, core_ver_raw) for op, ver in clauses)


def _manifest_requirement_line(text: str, requirement: str) -> int:
    for needle in (json.dumps(requirement), requirement, '"requirements"'):
        offset = text.find(needle)
        if offset != -1:
            return text.count("\n", 0, offset) + 1
    return 1


def match_manifest_source(
    path: str,
    source: str | bytes,
    rules: Iterable[Rule],
    stats: ScanStats | None = None,
) -> list[Finding]:
    """Check one component ``manifest.json`` against ``manifest_requirement`` rules.

    Does not increment ``stats.files_scanned`` so existing Python/JS coverage
    counts remain unchanged. Invalid JSON, non-dict payloads, unpinned packages,
    ``>=``/standalone ``!=``, and PEP 508 environment markers are ignored.
    """
    _ = stats  # kept for signature parity with match_source and match_js_source
    if isinstance(source, bytes):
        try:
            text = source.decode("utf-8")
        except UnicodeDecodeError:
            return []
    else:
        text = source

    manifest_rules = [
        rule
        for rule in rules
        if rule.match
        and rule.match.get("type") == "manifest_requirement"
        and _file_allowed(rule.match, path)
    ]
    if not manifest_rules:
        return []

    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    requirements = payload.get("requirements")
    if not isinstance(requirements, list):
        return []

    parsed_reqs: list[tuple[str, str, list[tuple[str, str]]]] = []
    for entry in requirements:
        if not isinstance(entry, str):
            continue
        parsed = _parse_requirement(entry)
        if parsed is not None:
            parsed_reqs.append((entry.strip(), parsed[0], parsed[1]))
    if not parsed_reqs:
        return []

    findings: list[Finding] = []
    seen: set[tuple[str, int, str]] = set()
    for rule in manifest_rules:
        raw_constraints = rule.match.get("constraints") if rule.match else None
        if not isinstance(raw_constraints, dict) or not raw_constraints:
            continue
        constraints = {
            normalize_package_name(pkg): ver.strip()
            for pkg, ver in raw_constraints.items()
            if isinstance(pkg, str) and isinstance(ver, str) and ver.strip()
        }
        if not constraints:
            continue
        breaks_in = normalise_version(rule.breaks_in)
        for req_text, pkg, clauses in parsed_reqs:
            core_ver = constraints.get(pkg)
            if not core_ver or not _requirement_conflicts(clauses, core_ver):
                continue
            line = _manifest_requirement_line(text, req_text)
            key = (rule.id, line, req_text)
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                Finding(
                    rule_id=rule.id,
                    breaks_in=breaks_in,
                    file=path,
                    line=line,
                    confidence=rule.confidence,
                    symbol=req_text,
                    uncertainty="",
                )
            )
    findings.sort(key=lambda f: (f.file, f.line, f.rule_id, f.symbol))
    return findings


def scan_sources(
    python: Iterable[tuple[str, str | bytes]],
    javascript: Iterable[tuple[str, str]],
    rules: Iterable[Rule],
    stats: ScanStats | None = None,
    manifest_sources: Iterable[tuple[str, str]] = (),
) -> list[Finding]:
    """Every finding for one repository's Python and JavaScript.

    JavaScript is deduplicated per rule across the whole repository, Python is
    not: a card shipping ``src`` and ``dist`` has one thing to fix, two Python
    call sites are two. Both the crawler (reading a tarball) and the local
    self-check (reading a directory) call this, so a repository gets the same
    verdict whichever side looked at it.
    """
    rules = list(rules)
    python_files = list(python)
    version_symbols: dict[str, dict[str, str]] = {}
    for path, source in python_files:
        text = source.decode("utf-8", "ignore") if isinstance(source, bytes) else source
        if "MAJOR_VERSION" not in text and "AwesomeVersion" not in text:
            continue
        try:
            tree = ast.parse(text, filename=path)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        parts = path.split("/", 2)
        scope = parts[1] if len(parts) == 3 and parts[0] == "custom_components" else ""
        imports = build_import_map(tree)
        bindings, _ = _source_context(ast.walk(tree))
        if found := _extract_version_symbols(path, tree, imports, bindings):
            version_symbols.setdefault(scope, {}).update(found)
    scans: dict[str, _EntityMemberScan] = {}
    findings: list[Finding] = []
    for path, source in python_files:
        # Cross-component dependencies may not be installed. Keep project
        # resolution scoped to the same component in every scanner.
        parts = path.split("/", 2)
        scope = parts[1] if len(parts) == 3 and parts[0] == "custom_components" else ""
        if scope not in scans:
            scans[scope] = _EntityMemberScan(rules)
        findings.extend(
            match_source(
                path, source, rules, stats,
                _entity_scan=scans[scope], _version_symbols=version_symbols.get(scope),
            )
        )
    for scan in scans.values():
        findings.extend(scan.findings())
    js_findings = [
        finding
        for path, text in javascript
        for finding in match_js_source(path, text, rules, stats)
    ]
    findings.extend(dedupe_js_findings(js_findings))
    for path, text in manifest_sources:
        findings.extend(match_manifest_source(path, text, rules, stats))
    return findings


def load_rules(payload: Iterable[dict[str, Any]]) -> list[Rule]:
    """Build :class:`Rule` objects from a ``rules.json`` ``rules`` array."""
    return [Rule.from_dict(item) for item in payload]


def matchable_rules(rules: Iterable[Rule], *, current_version: str) -> list[Rule]:
    """Rules that can actually be matched *and* whose removal is still pending."""
    return [
        rule
        for rule in rules
        if rule.matchable and is_pending(rule.breaks_in, current_version)
    ]
