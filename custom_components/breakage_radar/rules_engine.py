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
``yaml``               a deprecated action/service, event type, or action
                       parameter in Home Assistant YAML configs or Blueprints.
                       Handled by :func:`match_yaml_source`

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
from bisect import bisect_right
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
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
        "call_arg_dict",
        "call_hass_argument",
        "import",
        "import_from",
        "js",
        "manifest_requirement",
        "yaml",
    }
)

#: Bumped whenever matching semantics change. It is folded into the crawl's
#: rules hash, so an engine change forces a rescan instead of leaving stale
#: findings that the current engine would no longer produce.
ENGINE_VERSION = 35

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


def _resolved_base_names(
    node: ast.ClassDef, imports: dict[str, str], local_classes: set[str]
) -> set[str]:
    """Direct base names on ``node``, suppressing cleanly-resolved non-HA imports."""
    names: set[str] = set()
    for base in node.bases:
        target = base.value if isinstance(base, ast.Subscript) else base
        resolved = resolve_imported_name(target, imports)
        if resolved is not None:
            if resolved.startswith("homeassistant."):
                names.add(resolved.rsplit(".", 1)[-1])
            continue
        if isinstance(target, ast.Name):
            if target.id not in local_classes:
                names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _inherited_bases(tree: ast.Module, imports: dict[str, str]) -> dict[str, set[str]]:
    """Base names per class, following a base defined in the same file once.

    ``class Middle(StateVacuumEntity)`` then ``class MyVacuum(Middle)`` puts
    ``StateVacuumEntity`` on ``MyVacuum`` too. One level only: a chain that
    leaves the file cannot be resolved from the file, and undercounting is the
    side to be wrong on. Cleanly resolved non-HA imports and local non-HA
    classes are excluded.
    """
    classes = list(_iter_classes(tree))
    local_classes = {node.name for node in classes}
    direct = {
        node.name: _resolved_base_names(node, imports, local_classes)
        for node in classes
    }
    local_refs = {
        node.name: {
            base.id
            for base in node.bases
            if isinstance(base, ast.Name) and base.id in local_classes and base.id not in imports
        }
        for node in classes
    }
    return {
        name: bases | set().union(*(direct.get(b, set()) for b in local_refs.get(name, ()) if b != name))
        for name, bases in direct.items()
    }


def _match_attr(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.stmt, str]]:
    names = set(matcher.get("names", ()))
    methods = set(matcher.get("methods", ()))
    assign_attrs = set(matcher.get("assign_attrs", ()))
    attr_names = {f"_attr_{name}" for name in names}
    required_bases = set(matcher.get("in_class_base", ()))
    inherited = _inherited_bases(tree, imports) if required_bases else {}

    def scan_method_body(body: list[ast.stmt]) -> Iterator[tuple[ast.stmt, str]]:
        pending: list[ast.AST] = list(reversed(body))
        while pending:
            item = pending.pop()
            if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(item, ast.Assign):
                for target in item.targets:
                    name = _assign_target_name(target, allow_bare=False)
                    if name and (name in attr_names or name in assign_attrs):
                        yield item, name
            elif isinstance(item, ast.AnnAssign):
                name = _assign_target_name(item.target, allow_bare=False)
                if name and (
                    name in attr_names
                    or (name in assign_attrs and item.value is not None)
                ):
                    yield item, name
            pending.extend(reversed(list(ast.iter_child_nodes(item))))

    for node in _iter_classes(tree):
        if required_bases and not (inherited.get(node.name, set()) & required_bases):
            continue
        body_defs = {
            id(stmt)
            for stmt in node.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        pending: list[ast.AST] = list(reversed(node.body))
        while pending:
            child = pending.pop()
            if isinstance(child, ast.ClassDef):
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name in names and decorated_as_property(child):
                    yield child, child.name
                elif (
                    id(child) in body_defs
                    and child.name in methods
                    and not decorated_as_property(child)
                ):
                    yield child, child.name
                yield from scan_method_body(child.body)
                continue
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    name = _assign_target_name(target, allow_bare=True)
                    if name and name in attr_names:
                        yield child, name
            elif isinstance(child, ast.AnnAssign):
                name = _assign_target_name(child.target, allow_bare=True)
                if name and name in attr_names:
                    yield child, name
            pending.extend(reversed(list(ast.iter_child_nodes(child))))


def _assign_target_name(target: ast.expr, *, allow_bare: bool = True) -> str | None:
    if allow_bare and isinstance(target, ast.Name):
        return target.id
    if (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id in {"self", "cls"}
    ):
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


_IDENTITY_DECORATORS = frozenset(
    {"typing.final", "typing_extensions.final", "dataclasses.dataclass"}
)


def _is_identity_decorator(
    dec: ast.expr, resolve: Callable[[ast.expr], _EntityRef | None]
) -> bool:
    if isinstance(dec, ast.Call):
        return resolve(dec.func) == "dataclasses.dataclass"
    return resolve(dec) in _IDENTITY_DECORATORS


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
                identity_decorated = all(
                    _is_identity_decorator(dec, resolve) for dec in node.decorator_list
                )
                custom_subscription = not identity_decorated or any(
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
                if not identity_decorated:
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


_COLLECTION_CONTAINERS = frozenset(
    {
        "list",
        "List",
        "tuple",
        "Tuple",
        "set",
        "Set",
        "frozenset",
        "FrozenSet",
        "Sequence",
        "MutableSequence",
        "Iterable",
        "Collection",
    }
)


def _matcher_modules(matcher: dict[str, Any]) -> tuple[str, ...]:
    modules = matcher.get("modules")
    if modules:
        return tuple(modules)
    module = matcher.get("module", "")
    return (module,) if module else ()


def _matcher_qualified(matcher: dict[str, Any], key: str) -> set[str]:
    names = matcher.get(key) or ()
    return {f"{mod}.{name}" for mod in _matcher_modules(matcher) for name in names}


def _collection_annotation_resolves(
    annotation: ast.expr | None, imports: dict[str, str], wanted: set[str]
) -> bool:
    """True for ``list[T]``, ``Sequence[T]``, ``tuple[T, ...]``, or Optional thereof."""
    if annotation is None or not wanted:
        return False
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value.strip(), mode="eval").body
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return False
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _collection_annotation_resolves(
            annotation.left, imports, wanted
        ) or _collection_annotation_resolves(annotation.right, imports, wanted)
    if not isinstance(annotation, ast.Subscript):
        return False
    base = _dotted(annotation.value)
    tail = base.rsplit(".", 1)[-1] if base else ""
    if tail == "Optional":
        return _collection_annotation_resolves(annotation.slice, imports, wanted)
    if tail not in _COLLECTION_CONTAINERS:
        return False
    elem = annotation.slice
    if isinstance(elem, ast.Tuple) and elem.elts:
        elem = elem.elts[0]
    return _annotation_resolves(elem, imports, wanted)


def _all_args(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.arg]:
    return [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]


def _bound_names(node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> list[str]:
    """Plain-``Name`` targets; attribute targets go through
    :func:`_class_typed_attributes`, which scopes them to the class."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _is_qualified_call(
    node: ast.Call, imports: dict[str, str], targets: set[str]
) -> bool:
    if not targets:
        return False
    name = _called_name(node)
    return name is not None and _resolve_call_module(node, name, imports) in targets


def _is_factory_call(
    matcher: dict[str, Any], node: ast.Call, imports: dict[str, str]
) -> bool:
    factory_name = matcher.get("registry_factory", "")
    targets = (
        {f"{mod}.{factory_name}" for mod in _matcher_modules(matcher)}
        if factory_name
        else set()
    )
    return _is_qualified_call(node, imports, targets)


def _is_entry_constructor_call(
    matcher: dict[str, Any], node: ast.Call, imports: dict[str, str]
) -> bool:
    return _is_qualified_call(
        node, imports, _matcher_qualified(matcher, "entry_constructors")
    )


def _class_typed_attributes(
    matcher: dict[str, Any], node: ast.ClassDef, imports: dict[str, str]
) -> tuple[set[str], set[str]]:
    """Attributes a class proves as registry receivers or typed entries.

    Collected across the whole class because assignments usually sit in
    ``__init__`` while reads sit in other methods. Plain dict literals are
    excluded from entry attributes so a legacy TypedDict-annotated dict is not
    mistaken for a dataclass instance.
    """
    entry_types = _matcher_qualified(matcher, "entry_types")
    factory_attrs: set[str] = set()
    entry_attrs: set[str] = set()
    plain_dict_attrs: set[str] = set()

    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if _annotation_resolves(stmt.annotation, imports, entry_types):
                if isinstance(stmt.value, ast.Dict):
                    plain_dict_attrs.add(f"self.{stmt.target.id}")
                else:
                    entry_attrs.add(f"self.{stmt.target.id}")
        elif (
            isinstance(stmt, ast.FunctionDef)
            and decorated_as_property(stmt)
            and _annotation_resolves(stmt.returns, imports, entry_types)
        ):
            entry_attrs.add(f"self.{stmt.name}")

    for child in ast.walk(node):
        if not isinstance(child, (ast.Assign, ast.AnnAssign)):
            continue
        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
        value = child.value
        is_factory = isinstance(value, ast.Call) and _is_factory_call(
            matcher, value, imports
        )
        is_entry_ctor = isinstance(value, ast.Call) and _is_entry_constructor_call(
            matcher, value, imports
        )
        is_entry_ann = isinstance(child, ast.AnnAssign) and _annotation_resolves(
            child.annotation, imports, entry_types
        )
        for target in targets:
            dotted = _dotted(target) if isinstance(target, ast.Attribute) else None
            if not dotted:
                continue
            if is_factory:
                factory_attrs.add(dotted)
            elif is_entry_ctor:
                entry_attrs.add(dotted)
            elif is_entry_ann:
                if isinstance(value, ast.Dict):
                    plain_dict_attrs.add(dotted)
                else:
                    entry_attrs.add(dotted)
            elif isinstance(value, ast.Dict):
                plain_dict_attrs.add(dotted)

    return factory_attrs, entry_attrs - plain_dict_attrs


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
    chained directly -- an entry constructor from ``entry_constructors``, or a
    module-level function from ``entry_functions`` pinned to the matcher module.
    """
    if _is_entry_constructor_call(matcher, node, imports):
        return True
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
        resolved = _resolve_call_module(node, name, imports)
        return resolved in {f"{mod}.{name}" for mod in _matcher_modules(matcher)}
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


_ENTRY_ITER_WRAPPERS = frozenset(
    {"list", "tuple", "set", "frozenset", "sorted", "reversed"}
)


def _unwrap_entry_iter(node: ast.expr, imports: dict[str, str]) -> ast.expr:
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _ENTRY_ITER_WRAPPERS
        and node.func.id not in imports
        and len(node.args) == 1
        and (
            not node.keywords
            or (
                node.func.id == "sorted"
                and all(kw.arg in {"key", "reverse"} for kw in node.keywords)
            )
        )
    ):
        node = node.args[0]
    return node


def _yields_entry(
    matcher: dict[str, Any],
    node: ast.expr,
    imports: dict[str, str],
    receivers: set[str],
) -> bool:
    """True when evaluating ``node`` gives an entry, or entries to iterate."""
    node = _unwrap_entry_iter(node, imports)
    if isinstance(node, ast.Call):
        return _entry_call(matcher, node, imports, receivers)
    if isinstance(node, ast.Subscript):
        return _is_entry_container(matcher, node.value, imports, receivers)
    return False


def _unpacked_pairs(
    target: ast.expr, value: ast.expr | None
) -> Iterator[tuple[str, ast.expr]]:
    """Yield ``(name, expr)`` pairs across plain or equal-length tuple/list unpacks."""
    if value is None:
        return
    if isinstance(target, ast.Name):
        yield target.id, value
    elif (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (ast.Tuple, ast.List))
        and len(target.elts) == len(value.elts)
        and not any(isinstance(e, ast.Starred) for e in (*target.elts, *value.elts))
    ):
        for t_elt, v_elt in zip(target.elts, value.elts, strict=False):
            yield from _unpacked_pairs(t_elt, v_elt)


def _scope_bindings(
    matcher: dict[str, Any],
    func: ast.AST | None,
    nodes: list[ast.AST],
    imports: dict[str, str],
    receivers: set[str],
    entries: set[str],
    entry_collections: set[str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Names this scope proves, on top of the ones it inherits.

    Registry-typed names are settled first, because an entry lookup only
    counts when it happens on a receiver that is already proved.
    """
    registry_types = _matcher_qualified(matcher, "registry_types")
    entry_types = _matcher_qualified(matcher, "entry_types")
    receivers = set(receivers)
    entries = set(entries)
    collections = set(entry_collections or ())

    if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = _all_args(func)
        # A parameter shadows whatever the enclosing scope proved about the name.
        shadowed = {arg.arg for arg in args}
        receivers -= shadowed
        entries -= shadowed
        collections -= shadowed
        for arg in args:
            if _annotation_resolves(arg.annotation, imports, registry_types):
                receivers.add(arg.arg)
            elif _annotation_resolves(arg.annotation, imports, entry_types):
                entries.add(arg.arg)
            elif _collection_annotation_resolves(arg.annotation, imports, entry_types):
                collections.add(arg.arg)

    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for name, value in _unpacked_pairs(target, node.value):
                    if isinstance(value, ast.Call) and _is_factory_call(
                        matcher, value, imports
                    ):
                        receivers.add(name)
            if isinstance(node, ast.AnnAssign):
                if _annotation_resolves(node.annotation, imports, registry_types):
                    receivers.update(_bound_names(node))
                elif _annotation_resolves(node.annotation, imports, entry_types):
                    if not isinstance(node.value, ast.Dict):
                        entries.update(_bound_names(node))
                elif _collection_annotation_resolves(
                    node.annotation, imports, entry_types
                ):
                    collections.update(_bound_names(node))

    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            # An awaited value is wrapped in ``ast.Await`` and never binds:
            # every entry method here is a plain ``def`` in core, so an await
            # is somebody else's method of the same name.
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for name, value in _unpacked_pairs(target, node.value):
                    if _yields_entry(matcher, value, imports, receivers):
                        entries.add(name)
        elif isinstance(node, (ast.For, ast.comprehension)):
            # `for x in async_entries_for_area(...)` or `for x in parts` (where
            # `parts: list[ToolResultContent]`) proves the loop variable.
            if isinstance(node.target, ast.Name) and (
                _yields_entry(matcher, node.iter, imports, receivers)
                or (
                    isinstance(node.iter, ast.Name)
                    and node.iter.id in collections
                )
            ):
                entries.add(node.target.id)
    return receivers, entries, collections


def _isinstance_type_matches(
    type_expr: ast.expr, imports: dict[str, str], wanted: set[str]
) -> bool:
    if isinstance(type_expr, ast.Tuple):
        return bool(type_expr.elts) and all(
            _isinstance_type_matches(elt, imports, wanted) for elt in type_expr.elts
        )
    return _annotation_resolves(type_expr, imports, wanted)


def _is_plain_dict_type(type_expr: ast.expr, imports: dict[str, str]) -> bool:
    if isinstance(type_expr, ast.Tuple):
        return any(_is_plain_dict_type(elt, imports) for elt in type_expr.elts)
    if isinstance(type_expr, ast.Name):
        if type_expr.id == "dict" and type_expr.id not in imports:
            return True
        resolved = imports.get(type_expr.id, "")
        return resolved in {"collections.abc.Mapping", "typing.Mapping"}
    dotted = _dotted(type_expr)
    return bool(dotted and dotted.endswith(".Mapping"))


def _isinstance_check(
    expr: ast.expr,
    imports: dict[str, str],
    entry_types: set[str],
    exclude_dict: bool,
) -> tuple[str | None, str | None]:
    """Return ``(proved_target, excluded_target)`` for a single ``isinstance`` call."""
    if not (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "isinstance"
        and expr.func.id not in imports
        and len(expr.args) == 2
        and not expr.keywords
    ):
        return None, None
    subject = _dotted(expr.args[0])
    if not subject:
        return None, None
    type_arg = expr.args[1]
    if entry_types and _isinstance_type_matches(type_arg, imports, entry_types):
        return subject, None
    if exclude_dict and _is_plain_dict_type(type_arg, imports):
        return None, subject
    return None, None


def _narrow_from_test(
    test: ast.expr,
    imports: dict[str, str],
    entry_types: set[str],
    exclude_dict: bool,
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return ``(true_add, true_drop, false_add, false_drop)`` for a condition."""
    true_add: set[str] = set()
    true_drop: set[str] = set()
    false_add: set[str] = set()
    false_drop: set[str] = set()

    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        proved, excluded = _isinstance_check(
            test.operand, imports, entry_types, exclude_dict
        )
        if proved:
            false_add.add(proved)
            true_drop.add(proved)
        if excluded:
            false_drop.add(excluded)
        return true_add, true_drop, false_add, false_drop

    if not (isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And)):
        proved, excluded = _isinstance_check(test, imports, entry_types, exclude_dict)
        if proved:
            true_add.add(proved)
            false_drop.add(proved)
        if excluded:
            true_drop.add(excluded)
        return true_add, true_drop, false_add, false_drop

    for part in test.values:
        proved, excluded = _isinstance_check(part, imports, entry_types, exclude_dict)
        if proved:
            true_add.add(proved)
        if excluded:
            true_drop.add(excluded)
    return true_add, true_drop, false_add, false_drop


def _body_always_exits(stmts: list[ast.stmt]) -> bool:
    return bool(stmts) and isinstance(
        stmts[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break)
    )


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
    and the entry-typed ones. Base inference is per scope and flow-insensitive,
    layered with branch-scoped ``isinstance(...)`` narrowing (positive
    narrowing in ``if``/``assert``/comprehensions, plus optional plain-dict
    exclusion for cross-version ``isinstance(x, dict)`` guards).
    """
    entry_types = _matcher_qualified(matcher, "entry_types")
    exclude_dict = bool(matcher.get("exclude_dict_narrowing"))
    use_narrowing = bool(entry_types) or exclude_dict

    def emit_expr(
        node: ast.AST,
        receivers: set[str],
        entries: set[str],
        collections: set[str],
    ) -> Iterator[tuple[ast.AST, set[str], set[str]]]:
        if use_narrowing and isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            yield node, receivers, entries
            cur = entries
            for part in node.values:
                yield from emit_expr(part, receivers, cur, collections)
                add, drop, _, _ = _narrow_from_test(
                    part, imports, entry_types, exclude_dict
                )
                if add or drop:
                    cur = (cur | add) - drop
            return
        if use_narrowing and isinstance(
            node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            yield node, receivers, entries
            cur = set(entries)
            for gen in node.generators:
                yield gen, receivers, cur
                yield from emit_expr(gen.iter, receivers, cur, collections)
                yield from emit_expr(gen.target, receivers, cur, collections)
                if isinstance(gen.target, ast.Name) and (
                    _yields_entry(matcher, gen.iter, imports, receivers)
                    or (
                        isinstance(gen.iter, ast.Name)
                        and gen.iter.id in collections
                    )
                ):
                    cur = cur | {gen.target.id}
                for cond in gen.ifs:
                    yield from emit_expr(cond, receivers, cur, collections)
                    add, drop, _, _ = _narrow_from_test(
                        cond, imports, entry_types, exclude_dict
                    )
                    if add or drop:
                        cur = (cur | add) - drop
            if isinstance(node, ast.DictComp):
                yield from emit_expr(node.key, receivers, cur, collections)
                yield from emit_expr(node.value, receivers, cur, collections)
            else:
                yield from emit_expr(node.elt, receivers, cur, collections)
            return
        yield node, receivers, entries
        for child in ast.iter_child_nodes(node):
            yield from emit_expr(child, receivers, entries, collections)

    def emit_stmts(
        stmts: list[ast.stmt],
        receivers: set[str],
        entries: set[str],
        collections: set[str],
        module_level: bool,
    ) -> Iterator[tuple[ast.AST, set[str], set[str]]]:
        cur = entries
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inherited_r = receivers
                inherited_e = cur
                if isinstance(stmt, ast.ClassDef):
                    f_attrs, e_attrs = _class_typed_attributes(matcher, stmt, imports)
                    inherited_r = receivers | f_attrs
                    inherited_e = cur | e_attrs
                yield from visit(
                    stmt,
                    stmt.body,
                    inherited_r,
                    inherited_e,
                    collections,
                    _contract_parameter(matcher, stmt, module_level),
                    False,
                )
                continue
            if isinstance(stmt, ast.If):
                yield stmt, receivers, cur
                yield from emit_expr(stmt.test, receivers, cur, collections)
                if use_narrowing:
                    t_add, t_drop, f_add, f_drop = _narrow_from_test(
                        stmt.test, imports, entry_types, exclude_dict
                    )
                    body_entries = (cur | t_add) - t_drop
                    else_entries = (cur | f_add) - f_drop
                else:
                    f_add = f_drop = set()
                    body_entries = else_entries = cur
                yield from emit_stmts(
                    stmt.body, receivers, body_entries, collections, module_level
                )
                if stmt.orelse:
                    yield from emit_stmts(
                        stmt.orelse, receivers, else_entries, collections, module_level
                    )
                if (f_add or f_drop) and _body_always_exits(stmt.body):
                    cur = else_entries
                continue
            if use_narrowing and isinstance(stmt, ast.Assert):
                yield stmt, receivers, cur
                yield from emit_expr(stmt.test, receivers, cur, collections)
                if stmt.msg is not None:
                    yield from emit_expr(stmt.msg, receivers, cur, collections)
                t_add, t_drop, _, _ = _narrow_from_test(
                    stmt.test, imports, entry_types, exclude_dict
                )
                if t_add or t_drop:
                    cur = (cur | t_add) - t_drop
                continue
            if isinstance(
                stmt,
                (
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.With,
                    ast.AsyncWith,
                    ast.Try,
                    ast.TryStar,
                    ast.Match,
                ),
            ):
                yield stmt, receivers, cur
                for field_name, field_val in ast.iter_fields(stmt):
                    if isinstance(field_val, list) and field_val and isinstance(field_val[0], ast.stmt):
                        yield from emit_stmts(field_val, receivers, cur, collections, module_level)
                    elif field_name == "handlers" and isinstance(field_val, list):
                        for handler in field_val:
                            yield handler, receivers, cur
                            if handler.type is not None:
                                yield from emit_expr(handler.type, receivers, cur, collections)
                            yield from emit_stmts(handler.body, receivers, cur, collections, module_level)
                    elif field_name == "cases" and isinstance(field_val, list):
                        for case in field_val:
                            yield case, receivers, cur
                            yield from emit_expr(case.pattern, receivers, cur, collections)
                            if case.guard is not None:
                                yield from emit_expr(case.guard, receivers, cur, collections)
                            yield from emit_stmts(case.body, receivers, cur, collections, module_level)
                    elif isinstance(field_val, ast.AST):
                        yield from emit_expr(field_val, receivers, cur, collections)
                    elif isinstance(field_val, list):
                        for item in field_val:
                            if isinstance(item, ast.AST):
                                yield from emit_expr(item, receivers, cur, collections)
                continue
            yield from emit_expr(stmt, receivers, cur, collections)

    def visit(
        func: ast.AST | None,
        body: list[ast.stmt],
        receivers: set[str],
        entries: set[str],
        collections: set[str],
        contracted: str | None,
        module_level: bool,
    ) -> Iterator[tuple[ast.AST, set[str], set[str]]]:
        own, _nested = _scope_nodes(body)
        receivers, entries, collections = _scope_bindings(
            matcher, func, own, imports, receivers, entries, collections
        )
        if contracted:  # after shadowing: it is this function's own parameter
            entries.add(contracted)
        yield from emit_stmts(body, receivers, entries, collections, module_level)

    yield from visit(None, tree.body, set(), set(), set(), None, True)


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
        dotted = _dotted(target)
        if dotted and dotted in entries:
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
    """Whether anything the file imports could resolve to the matcher's module(s).

    A ``container_use`` receiver is proved only through the import map -- the
    factory call, entry constructor, or type annotation -- so a file that binds
    nothing on that path cannot prove one, and walking it is wasted work on the
    user's own Home Assistant.
    """
    modules = _matcher_modules(matcher)
    if not modules:
        return True
    return any(
        target == module
        or target.startswith(f"{module}.")
        or module.startswith(f"{target}.")
        for module in modules
        for target in imports.values()
    )


def _match_container_use(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.AST, str]]:
    """Deprecated *use* of a container attribute or typed mapping object.

    Handles both proved registry containers (``DeviceRegistry.devices`` and
    ``deleted_devices``) and proved mapping-to-dataclass types (``target:
    "entry"``, such as ``DeviceInfo`` / ``ChildDeviceInfo``).
    """
    container = matcher.get("container")
    target_mode = matcher.get("target", "container")
    if target_mode == "entry":
        label = matcher.get("label") or "entry"
    else:
        if not container:
            return
        label = container
    if not _module_in_reach(matcher, imports):
        return
    containers = (container,) if container else ()
    uses = set(matcher.get("uses", ()))
    methods = set(matcher.get("methods") or ())
    key_like_membership = matcher.get("key_like_membership", True)

    def deprecated_use(
        node: ast.AST, receivers: set[str], entries: set[str]
    ) -> str | None:
        """The symbol for the deprecated use at ``node``, or None."""

        def matches_target(value: ast.AST) -> bool:
            if not isinstance(value, ast.expr):
                return False
            if target_mode == "entry":
                subj = value.target if isinstance(value, ast.NamedExpr) else value
                dotted = _dotted(subj)
                return bool(dotted and dotted in entries) or _yields_entry(
                    matcher, value, imports, receivers
                )
            return _is_registry_container(
                matcher, value, imports, receivers, containers
            )

        if "any" in uses:
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, ast.Load)
                and matches_target(node)
            ):
                return label
            return None
        if isinstance(node, ast.Subscript) and matches_target(node.value):
            if "subscript" in uses and isinstance(node.ctx, ast.Load):
                return f"{label}[...]"
            if "subscript_write" in uses and isinstance(node.ctx, ast.Store):
                return f"{label}[...] ="
        if (
            "method" in uses
            and isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and node.attr in methods
            and matches_target(node.value)
        ):
            return f"{label}.{node.attr}"
        if "membership" in uses and isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for index, op in enumerate(node.ops):
                if (
                    isinstance(op, (ast.In, ast.NotIn))
                    and matches_target(operands[index + 1])
                    and (not key_like_membership or _reads_like_a_key(operands[index]))
                ):
                    return f"{label} in"
        if "unpack" in uses:
            if isinstance(node, ast.Dict):
                for key, val in zip(node.keys, node.values, strict=False):
                    if key is None and matches_target(val):
                        return f"**{label}"
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg is None and matches_target(kw.value):
                        return f"**{label}"
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "dict"
                    and node.func.id not in imports
                    and len(node.args) == 1
                    and matches_target(node.args[0])
                ):
                    return f"dict({label})"
        return None

    for node, receivers, entries in _walk_typed_scopes(matcher, tree, imports):
        symbol = deprecated_use(node, receivers, entries)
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


def _dict_has_str_key(node: ast.expr, key: str) -> bool:
    return isinstance(node, ast.Dict) and any(
        isinstance(k, ast.Constant) and k.value == key for k in node.keys
    )


def _dict_has_dict_value(node: ast.expr) -> bool:
    if isinstance(node, ast.Dict):
        return any(isinstance(v, ast.Dict) for v in node.values)
    if isinstance(node, ast.DictComp):
        return isinstance(node.value, ast.Dict)
    return False


def _is_matching_annotation(
    annotation: ast.expr | None,
    types: set[str],
    modules: tuple[str, ...],
    imports: dict[str, str],
) -> bool:
    if annotation is None:
        return False
    ann_name = _expr_name(annotation)
    if ann_name not in types:
        return False
    return not modules or any(imports.get(ann_name, "").startswith(mod) for mod in modules)


def _receiver_matches_repairs(
    node: ast.Call,
    matcher: dict[str, Any],
    imports: dict[str, str],
    parents: dict[ast.AST, ast.AST],
) -> bool:
    factories = set(matcher.get("receiver_factories", ()))
    types = set(matcher.get("receiver_types", ()))
    modules = tuple(matcher.get("modules", ()))
    if not factories and not types:
        return True
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    recv = func.value
    if isinstance(recv, ast.Call):
        called = _called_name(recv)
        return called in factories and _module_allowed(matcher, recv, called, imports)
    if not isinstance(recv, ast.Name):
        return False
    scope = _enclosing_scope(node, parents)
    while scope is not None:
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in _all_args(scope):
                if arg.arg == recv.id and _is_matching_annotation(
                    arg.annotation, types, modules, imports
                ):
                    return True
        for stmt in ast.walk(scope):
            if isinstance(stmt, ast.Assign):
                if (
                    any(isinstance(t, ast.Name) and t.id == recv.id for t in stmt.targets)
                    and isinstance(stmt.value, ast.Call)
                ):
                    called = _called_name(stmt.value)
                    if called in factories and _module_allowed(
                        matcher, stmt.value, called, imports
                    ):
                        return True
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == recv.id
            ):
                if _is_matching_annotation(stmt.annotation, types, modules, imports):
                    return True
                if isinstance(stmt.value, ast.Call):
                    called = _called_name(stmt.value)
                    if called in factories and _module_allowed(
                        matcher, stmt.value, called, imports
                    ):
                        return True
        scope = _enclosing_scope(scope, parents)
    return False


def _match_call_arg_dict(
    matcher: dict[str, Any], tree: ast.Module, imports: dict[str, str]
) -> Iterator[tuple[ast.Call, str]]:
    """Match calls whose mapping argument carries a deprecated key or plain dict value."""
    names = set(matcher.get("names", ()))
    has_key = matcher.get("has_key")
    value_is_dict = bool(matcher.get("value_is_dict"))
    has_receiver_constraint = bool(
        matcher.get("receiver_factories") or matcher.get("receiver_types")
    )
    parents: dict[ast.AST, ast.AST] | None = None

    for node in ast.walk(tree):
        called = _called_name(node) if isinstance(node, ast.Call) else None
        if not called or called not in names:
            continue
        if has_receiver_constraint:
            if parents is None:
                parents = _parents(tree)
            if not _receiver_matches_repairs(node, matcher, imports, parents):
                continue
        elif not _module_allowed(matcher, node, called, imports):
            continue
        argument = _mapping_argument(node, matcher)
        if argument is None:
            continue
        if has_key and _dict_has_str_key(argument, has_key):
            yield node, f"{called}({matcher.get('arg', 'arg')}[{has_key!r}])"
        elif value_is_dict and _dict_has_dict_value(argument):
            yield node, f"{called}({matcher.get('arg', 'arg')}={{...}})"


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
_JS_DEVICE_FIELD_CONTEXT_RE = re.compile(
    r"[\"'`]config/device_registry|subscribeDeviceRegistry|DeviceRegistry|\.\s*devices\b"
    r"|\{[^}]*\bdevices\b[^}]*\}\s*=\s*(?:this\s*\.\s*)?_?hass\b"
)
_JS_HASS_RECEIVER_RE = re.compile(
    r"(?<![\w$])(?:this\s*\.\s*)?_?hass(?:\s*[?!]\s*)?\.\s*$"
)
_JS_REGEX_PREFIX_KEYWORDS = frozenset(
    {
        "await",
        "case",
        "default",
        "delete",
        "do",
        "else",
        "export",
        "in",
        "instanceof",
        "new",
        "of",
        "return",
        "throw",
        "typeof",
        "void",
        "yield",
    }
)
_JS_COND_KEYWORDS = frozenset({"if", "while", "for", "with"})
_JS_WS_SEND_RE = re.compile(r"\.\s*(?:callWS|sendMessagePromise|sendMessage)\s*\(")

_JS_TOKEN_RES: dict[str, re.Pattern[str]] = {}
_JS_CUSTOM_ELEMENT_RES: dict[str, tuple[re.Pattern[str], re.Pattern[str]]] = {}
_JS_CUSTOM_ELEMENT_DEF_RES: dict[str, re.Pattern[str]] = {}
_JS_IMPORT_RES: dict[str, tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]] = {}
_JS_METHOD_CALL_RES: dict[str, re.Pattern[str]] = {}
_JS_EXCLUDE_RES: dict[str, re.Pattern[str]] = {}
_JS_IDENT_RE = re.compile(r"^[A-Za-z_$][\w$]*$")


def _js_custom_element_defined_re(token: str) -> re.Pattern[str]:
    pattern = _JS_CUSTOM_ELEMENT_DEF_RES.get(token)
    if pattern is None:
        escaped = re.escape(token)
        pattern = re.compile(
            r"""(?:\bcustomElements\s*\.\s*define|@?customElement|\bdefine)"""
            rf"""\s*\(\s*(?P<quote>["'`]){escaped}(?P=quote)"""
        )
        _JS_CUSTOM_ELEMENT_DEF_RES[token] = pattern
    return pattern


def _js_method_call_re(token: str) -> re.Pattern[str]:
    pattern = _JS_METHOD_CALL_RES.get(token)
    if pattern is None:
        pattern = re.compile(
            r"""(?:\?\.\s*|\.\s*)(?P<token>""" + re.escape(token) + r""")\s*\("""
        )
        _JS_METHOD_CALL_RES[token] = pattern
    return pattern


def _js_text_has_any(text: str, needles: Collection[str]) -> bool:
    for needle in needles:
        if not needle:
            continue
        if _JS_IDENT_RE.fullmatch(needle):
            regex = _JS_EXCLUDE_RES.get(needle)
            if regex is None:
                regex = re.compile(rf"(?<![\w$]){re.escape(needle)}(?![\w$])")
                _JS_EXCLUDE_RES[needle] = regex
            if regex.search(text):
                return True
        elif needle in text:
            return True
    return False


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
    pattern: str,
    text: str,
    token: str,
    matcher: dict[str, Any],
    has_ws: bool,
    spans: list[tuple[int, int]] | None = None,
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
        skip_defined = bool(matcher.get("skip_if_defined"))
        if skip_defined and _js_custom_element_defined_re(token).search(text):
            return None
        for regex in _js_custom_element_res(token):
            hit = regex.search(text)
            if hit:
                return hit.start("token"), ""
        return None
    if pattern == "method_call":
        if len(token) < 6:
            return None
        string_spans = _js_string_spans(text) if spans is None else spans
        for hit in _js_method_call_re(token).finditer(text):
            if _enclosing_span(hit.start("token"), string_spans) is not None:
                continue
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
_RAW_BASE64_LITERAL_RE = re.compile(r"""(["'`])[A-Za-z0-9+/=]{1024,}\1""")
_SVG_TAG_RE = re.compile(r"<svg\b[\s\S]*?</svg>", re.IGNORECASE)
_DATA_DECL_PREFIX_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*(?::[^=]+)?=\s*)?"
)
_SOURCEMAP_URL_RE = re.compile(r"(?://|/\*)[#@]\s*sourceMappingURL=([^\s*]+)")
MAX_SOURCEMAP_BYTES = 4 * 1024 * 1024
TEST_DIRECTORIES = frozenset(
    {"test", "tests", "testing", "fixtures", "__tests__", "__fixtures__"}
)
_NON_RUNTIME_DIRECTORIES = frozenset({"coverage", "docs", "bin"})
VENDOR_MARKERS = tuple(f"/{name}/" for name in sorted(VENDOR_DIRECTORIES))
_SOURCE_DIRECTORIES = frozenset({"src", "source", "lib", "app", "components", "elements"})
_BUILD_DIRECTORIES = frozenset({"dist", "build", "out", "release", "www"})


def _strip_inline_svg_literals(text: str) -> str:
    if "<svg" not in text.lower():
        return text
    spans = _js_string_spans(text)
    if not spans:
        return text
    parts: list[str] = []
    last = 0
    for start, end in spans:
        raw = text[start:end]
        if "<svg" in raw.lower():
            parts.append(text[last:start])
            parts.append(
                _SVG_TAG_RE.sub(lambda m: "\n" * m.group(0).count("\n"), raw)
            )
            last = end
    if not last:
        return text
    parts.append(text[last:])
    return "".join(parts)


def _is_data_only_js_line(line: str) -> bool:
    rhs = _DATA_DECL_PREFIX_RE.sub("", line.strip()).rstrip(";").strip()
    if not rhs:
        return False
    spans = _js_string_spans(rhs)
    if spans == [(0, len(rhs))]:
        return True
    if not ((rhs.startswith("{") and rhs.endswith("}")) or (rhs.startswith("[") and rhs.endswith("]"))):
        return False
    if not spans:
        skeleton = rhs
    else:
        parts: list[str] = []
        last = 0
        for start, end in spans:
            parts.append(rhs[last:start])
            parts.append('""')
            last = end
        parts.append(rhs[last:])
        skeleton = "".join(parts)
    if any(ch in skeleton for ch in ";=()=>"):
        return False
    return all(
        tok in {"true", "false", "null", "undefined"}
        for tok in re.findall(r"[A-Za-z_$][\w$]*", skeleton)
    )


def looks_minified_js(path: str, text: str) -> bool:
    """A ``.min.js`` name or minified bundler output. Skipped and counted by
    the callers, because matching a 200 KB single-line bundle proves nothing
    about which source line is responsible."""
    if _basename(path).lower().endswith(".min.js"):
        return True
    if max((len(line) for line in text.splitlines()), default=0) <= JS_MAX_LINE_LENGTH:
        return False
    cleaned = _RAW_BASE64_LITERAL_RE.sub(
        r"\1\1",
        _DATA_SVG_URI_RE.sub(r"\1\1", _DATA_BASE64_URI_RE.sub("", text)),
    )
    cleaned = _strip_inline_svg_literals(cleaned)
    if max((len(line) for line in cleaned.splitlines()), default=0) <= JS_MAX_LINE_LENGTH:
        return False
    stripped = strip_js_comments(cleaned)
    code_lines = [
        line for line in stripped.splitlines()
        if line.strip() and not (len(line) > JS_MAX_LINE_LENGTH and _is_data_only_js_line(line))
    ]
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
    lower_rel = rel.lower()
    if lower_rel.endswith(".d.ts") or not lower_rel.endswith(JS_SUFFIXES):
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
    if len(unverified_minified_paths) > 256 or not all(
        _is_build_bundle_path(path) for path in unverified_minified_paths
    ):
        return False
    source_paths = [p for p in unminified_paths if not _is_js_config_file(p)]
    if not source_paths:
        return False
    return any(
        p.lower().endswith((".ts", ".tsx", ".jsx"))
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
            dir_parts = relative.split("/")[:-1]
            if is_test_path(relative) or any(
                part.startswith(".") or part.lower() in _NON_RUNTIME_DIRECTORIES
                for part in dir_parts
            ):
                continue
            if whole_repo:
                path = relative
            else:
                path = component_path(relative)
                if path is None:
                    continue
            lower_path = path.lower()
            if lower_path.endswith(".map"):
                if any(marker in "/" + path for marker in VENDOR_MARKERS):
                    continue
                handle = archive.extractfile(member)
                if handle is not None:
                    map_blobs[path] = handle.read(max_member_bytes + 1)[:max_member_bytes]
                continue
            if not lower_path.endswith(JS_SUFFIXES) or lower_path.endswith(".d.ts"):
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
                and lower_path.endswith((".js", ".mjs", ".cjs"))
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
                name: digest for name, (_, digest) in sorted(bundle_hashes.items())[:600]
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
    non_js = [f for f in findings if not f.file.lower().endswith(JS_SUFFIXES)]
    js_only = [f for f in findings if f.file.lower().endswith(JS_SUFFIXES)]
    return non_js + dedupe_js_findings(js_only + extra_js)


def _scan_js_quoted(text: str, start: int) -> tuple[int, bool]:
    """Scan a single- or double-quoted JS string literal, capped at unescaped newline."""
    quote = text[start]
    index = start + 1
    length = len(text)
    while index < length:
        ch = text[index]
        if ch == "\\":
            index += 2
            continue
        if ch == quote:
            return index + 1, True
        if ch == "\n":
            return index, False
        index += 1
    return length, False


def _scan_js_regex(text: str, start: int) -> int | None:
    """Scan a single-line JS regex literal ``/.../flags`` or return ``None``."""
    index = start + 1
    length = len(text)
    in_class = False
    while index < length:
        ch = text[index]
        if ch == "\\":
            if index + 1 >= length or text[index + 1] in "\r\n":
                return None
            index += 2
            continue
        if ch in "\r\n":
            return None
        if ch == "[":
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        elif ch == "/" and not in_class:
            index += 1
            while index < length and text[index].isalpha():
                index += 1
            return index
        index += 1
    return None


def _scan_js(
    source: str, *, strip_comments: bool = False, collect_spans: bool = False
) -> tuple[str, list[tuple[int, int]]]:
    """Single-pass JS lexical scanner for comment stripping and string-span collection."""
    out: list[str] = []
    spans: list[tuple[int, int]] = []
    length = len(source)
    index = 0
    mode = "code"
    chunk_start = 0
    tpl_stack: list[int] = []
    paren_stack: list[bool] = []
    can_regex = True
    last_ident = ""
    prev_dot = False

    while index < length:
        if mode == "template":
            ch = source[index]
            if ch == "\\":
                index += 2 if index + 1 < length else 1
                continue
            if ch == "$" and index + 1 < length and source[index + 1] == "{":
                if collect_spans:
                    spans.append((chunk_start, index))
                if strip_comments:
                    out.append(source[chunk_start : index + 2])
                tpl_stack.append(1)
                index += 2
                mode = "code"
                can_regex = True
                last_ident = ""
                prev_dot = False
                continue
            if ch == "`":
                end = index + 1
                if collect_spans:
                    spans.append((chunk_start, end))
                if strip_comments:
                    out.append(source[chunk_start:end])
                index = end
                mode = "code"
                can_regex = False
                last_ident = ""
                prev_dot = False
                continue
            index += 1
            continue

        ch = source[index]
        if ch in " \t\r\n":
            if strip_comments:
                out.append(ch)
            index += 1
            continue

        nxt = source[index + 1] if index + 1 < length else ""
        if ch == "/" and nxt == "/":
            nl = source.find("\n", index + 2)
            end = length if nl == -1 else nl
            if strip_comments:
                out.append(" " * (end - index))
            index = end
            continue
        if ch == "/" and nxt == "*":
            close = source.find("*/", index + 2)
            end = length if close == -1 else close + 2
            if strip_comments:
                chunk = source[index:end]
                if "\n" in chunk:
                    out.append("\n".join(" " * len(part) for part in chunk.split("\n")))
                else:
                    out.append(" " * len(chunk))
            index = end
            continue
        if ch == "/" and can_regex:
            regex_end = _scan_js_regex(source, index)
            if regex_end is not None:
                if strip_comments:
                    out.append(source[index:regex_end])
                index = regex_end
                can_regex = False
                last_ident = ""
                prev_dot = False
                continue

        if ch in "'\"":
            end, closed = _scan_js_quoted(source, index)
            if collect_spans and closed:
                spans.append((index, end))
            if strip_comments:
                out.append(source[index:end])
            index = end
            can_regex = False
            last_ident = ""
            prev_dot = False
            continue

        if ch == "`":
            chunk_start = index
            index += 1
            mode = "template"
            continue

        if ch == "{":
            if tpl_stack:
                tpl_stack[-1] += 1
            if strip_comments:
                out.append(ch)
            index += 1
            can_regex = True
            last_ident = ""
            prev_dot = False
            continue

        if ch == "}":
            if strip_comments:
                out.append(ch)
            index += 1
            if tpl_stack:
                tpl_stack[-1] -= 1
                if tpl_stack[-1] == 0:
                    tpl_stack.pop()
                    chunk_start = index
                    mode = "template"
                    continue
            can_regex = True
            last_ident = ""
            prev_dot = False
            continue

        if ch.isalpha() or ch in "_$":
            end = index + 1
            while end < length and (source[end].isalnum() or source[end] in "_$"):
                end += 1
            word = source[index:end]
            if strip_comments:
                out.append(word)
            can_regex = (not prev_dot) and (word in _JS_REGEX_PREFIX_KEYWORDS)
            last_ident = "" if prev_dot else word
            prev_dot = False
            index = end
            continue

        if ch.isdigit():
            end = index + 1
            while end < length and (source[end].isalnum() or source[end] in "._"):
                end += 1
            if strip_comments:
                out.append(source[index:end])
            can_regex = False
            last_ident = ""
            prev_dot = False
            index = end
            continue

        if ch == "(":
            paren_stack.append(last_ident in _JS_COND_KEYWORDS)
            if strip_comments:
                out.append(ch)
            index += 1
            can_regex = True
            last_ident = ""
            prev_dot = False
            continue

        if ch == ")":
            can_regex = paren_stack.pop() if paren_stack else False
            if strip_comments:
                out.append(ch)
            index += 1
            last_ident = ""
            prev_dot = False
            continue

        if ch == "[":
            if strip_comments:
                out.append(ch)
            index += 1
            can_regex = True
            last_ident = ""
            prev_dot = False
            continue

        if ch == "]":
            if strip_comments:
                out.append(ch)
            index += 1
            can_regex = False
            last_ident = ""
            prev_dot = False
            continue

        if ch == ".":
            if strip_comments:
                out.append(ch)
            index += 1
            can_regex = False
            last_ident = ""
            prev_dot = True
            continue

        if ch in "+-" and nxt == ch:
            if strip_comments:
                out.append(source[index : index + 2])
            index += 2
            can_regex = False
            last_ident = ""
            prev_dot = False
            continue

        if ch == "=" and nxt == ">":
            if strip_comments:
                out.append("=>")
            index += 2
            can_regex = True
            last_ident = ""
            prev_dot = False
            continue

        if strip_comments:
            out.append(ch)
        index += 1
        can_regex = ch not in "<>"
        last_ident = ""
        prev_dot = False

    if mode == "template" and strip_comments:
        out.append(source[chunk_start:length])

    return ("".join(out) if strip_comments else ""), spans


def strip_js_comments(source: str) -> str:
    """Blank ``//`` and ``/* */`` comments, preserving line numbers.

    Honours strings, regex literals, and nested ``${...}`` template literals
    so ``"https://..."`` or nested template expressions do not lose state.
    """
    stripped, _ = _scan_js(source, strip_comments=True)
    return stripped


def _js_string_spans(text: str) -> list[tuple[int, int]]:
    """Return sorted ``(start, end)`` spans of JS string and literal template chunks."""
    _, spans = _scan_js(text, collect_spans=True)
    return spans


def _enclosing_span(offset: int, spans: list[tuple[int, int]]) -> tuple[int, int] | None:
    """Return the ``(start, end)`` span enclosing ``offset``, or ``None``."""
    idx = bisect_right(spans, (offset + 1, 0))
    if idx > 0:
        start, end = spans[idx - 1]
        if start <= offset < end:
            return start, end
    return None


def _is_non_bracket_string_literal(
    text: str, offset: int, spans: list[tuple[int, int]]
) -> bool:
    span = _enclosing_span(offset, spans)
    if span is None:
        return False
    start, end = span
    before = text[:start].rstrip()
    after = text[end:].lstrip()
    return not (before.endswith("[") and after.startswith("]"))


_JS_BRACKET_RECV_RE = re.compile(r"""([A-Za-z_$][\w$]*)\s*\[\s*["']$""")


def _extract_js_receiver(prefix: str) -> str | None:
    """Extract the trailing JS receiver chain before a member read in O(n) time."""
    bracket_match = _JS_BRACKET_RECV_RE.search(prefix)
    if bracket_match:
        return bracket_match.group(1)

    i = len(prefix)
    while i > 0 and prefix[i - 1].isspace():
        i -= 1
    if i == 0 or prefix[i - 1] != ".":
        return None
    i -= 1
    if i > 0 and prefix[i - 1] == "?":
        i -= 1

    segments: list[str] = []
    while True:
        while i > 0 and prefix[i - 1].isspace():
            i -= 1
        if i == 0:
            break

        bracket = ""
        if prefix[i - 1] == "]":
            close = i - 1
            open_idx = close - 1
            while open_idx >= 0 and prefix[open_idx] not in ("\n", "]"):
                if prefix[open_idx] == "[":
                    break
                open_idx -= 1
            if open_idx < 0 or prefix[open_idx] != "[":
                break
            inner = prefix[open_idx + 1 : close]
            if not inner or len(inner.strip()) > 30:
                break
            bracket = "[" + re.sub(r"\s+", "", inner) + "]"
            i = open_idx
            while i > 0 and prefix[i - 1].isspace():
                i -= 1

        ident_end = i
        while i > 0 and (prefix[i - 1].isalnum() or prefix[i - 1] in ("_", "$")):
            i -= 1
        ident_start = i
        start = ident_start
        while start < ident_end:
            ch = prefix[start]
            if ch.isascii() and (ch.isalpha() or ch in ("_", "$")):
                break
            start += 1
        if start == ident_end:
            break

        segments.append(prefix[start:ident_end] + bracket)
        if start > ident_start:
            break

        sep_end = i
        while sep_end > 0 and prefix[sep_end - 1].isspace():
            sep_end -= 1
        if sep_end > 0 and prefix[sep_end - 1] == ".":
            sep_end -= 1
            if sep_end > 0 and prefix[sep_end - 1] == "?":
                segments.append("?.")
                i = sep_end - 1
            else:
                segments.append(".")
                i = sep_end
            continue
        break

    if not segments:
        return None
    if segments[-1] in (".", "?."):
        segments.pop()
    return "".join(reversed(segments))


def _js_compat_fallback(text: str, offset: int, token: str) -> bool:
    """True when a legacy field read is guarded by a ``config_entry_id``-first fallback."""
    new_field = (
        "config_subentry_id"
        if token == "config_entries_subentries"
        else "config_entry_id"
    )
    prefix = text[max(0, offset - 80) : offset]
    recv = _extract_js_receiver(prefix)
    if not recv:
        return False
    recv_pat = re.escape(recv) + r"\s*(?:\?\.\s*|\.\s*)"
    field_pat = recv_pat + new_field + r"\b"

    stmt_tail = re.split(r"[;{}]", text[max(0, offset - 300) : offset])[-1]
    if re.search(
        rf"(?<![\w$]){field_pat}(?:\s*(?:\?\?|\|\|)\s*[^&!=\n]{{0,80}})*\s*(?:\?\?|\|\|)\s*(?:{recv_pat})?$",
        stmt_tail,
    ):
        return True
    if re.search(
        rf"(?:typeof\s+)?{field_pat}[^?;{{}}]{{0,120}}\?[^:{{}}]{{0,200}}:\s*(?:{recv_pat})?$",
        stmt_tail,
    ):
        return True

    window = text[max(0, offset - 400) : offset]
    cond_pat = (
        rf"(?:{field_pat}(?:\s*(?:!==|!=)\s*(?:undefined|null)|\.length\s*>\s*0)?|"
        rf"typeof\s+{field_pat}\s*===\s*[\"']string[\"'](?:\s*&&\s*{field_pat}(?:\.length\s*>\s*0)?)?)"
    )
    if re.search(
        rf"\bif\s*\(\s*{cond_pat}\s*\)\s*(?:\{{[^}}]{{0,250}}\breturn\b[^}}]*\}}|[^{{;\n]{{0,200}}\breturn\b[^;\n]*;)\s*(?:else\s*\{{?)?[^;{{}}]{{0,80}}$",
        window,
    ):
        return True
    if re.search(
        rf"\bif\s*\(\s*{cond_pat}\s*\)\s*\{{[^}}]{{0,250}}\}}\s*else\s*\{{[^{{}}]{{0,250}}$",
        window,
    ):
        return True
    return False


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
    ``method_call``, and ``js_import``, with ``minified_safe`` enabling scanning
    on minified bundles. Non-``js`` rules are ignored, the mirror of :func:`match_source`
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
    has_device_field_context: bool | None = None
    spans: list[tuple[int, int]] | None = None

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
            matched = False
            for token in tokens:
                if len(token) < JS_MIN_TOKEN_LENGTH:
                    continue
                is_field = "/" not in token
                if is_field:
                    if has_device_field_context is None:
                        has_device_field_context = bool(
                            _JS_DEVICE_FIELD_CONTEXT_RE.search(text)
                        )
                    if not has_device_field_context:
                        continue
                    if spans is None:
                        spans = _js_string_spans(text)
                for hit in _js_token_re(token).finditer(text):
                    if is_field:
                        if _is_non_bracket_string_literal(text, hit.start(), spans or []):
                            continue
                        prefix = text[max(0, hit.start() - 40) : hit.start()]
                        if _JS_HASS_RECEIVER_RE.search(prefix):
                            continue
                        if _js_compat_fallback(text, hit.start(), token):
                            continue
                    if spans is None:
                        spans = _js_string_spans(text)
                    evidence = _js_registry_use(text, token, spans)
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
                    matched = True
                    break
                if matched:
                    break
            continue

        exclude_tokens = tuple(matcher.get("exclude_any") or ()) + tuple(
            matcher.get("exclude_repo_any") or ()
        )
        if exclude_tokens and _js_text_has_any(text, exclude_tokens):
            continue
        if pattern == "method_call" and spans is None:
            spans = _js_string_spans(text)
        for token in tokens:
            result = _js_declarative_hit(
                pattern, text, token, matcher, has_ws_context, spans
            )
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


def _js_registry_use(
    text: str, token: str, spans: list[tuple[int, int]] | None = None
) -> re.Match[str] | None:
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
    if spans is None:
        spans = _js_string_spans(text)
    return next(
        (
            hit
            for hit in re.finditer(pattern, text)
            if _enclosing_span(hit.start(), spans) is None
        ),
        None,
    )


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
    if matcher.get("target") == "entry" and matcher.get("entry_types"):
        return list(matcher["entry_types"])
    if matcher.get("names") or matcher.get("methods") or matcher.get("assign_attrs"):
        return [
            *(matcher.get("names") or ()),
            *(matcher.get("methods") or ()),
            *(matcher.get("assign_attrs") or ()),
        ]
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
    "call_arg_dict": _match_call_arg_dict,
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
    pending: list[Any] = [branch]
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
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            pending.extend((node.body, node.orelse))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            pending.append(node.body)
        elif isinstance(node, ast.Try):
            pending.extend((node.body, node.orelse))
        elif isinstance(node, ast.Call):
            yield node
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Return, ast.Await)):
            if node.value is not None:
                pending.append(node.value)


def _branch_bindings(
    branch: ast.AST | list[ast.stmt], *, exclude: ast.AST | None = None
) -> Iterator[str | None]:
    # A walrus in a comprehension can bind in the containing scope. Walking
    # the whole branch also conservatively catches nested global/nonlocal writes.
    roots = branch if isinstance(branch, list) else [branch]
    for root in roots:
        for node in ast.walk(root):
            if node is not exclude:
                yield _binding_name(node)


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


_PAIRED_CALL_REPLACEMENTS: dict[str, tuple[str, str]] = {
    "core-call-get-astral-location": (
        "homeassistant.helpers.sun",
        "get_astral_observer",
    ),
    "core-call-async-remove-helper-config-entry-from-source-device": (
        "homeassistant.helpers.helper_integration",
        "async_remove_helper_devices",
    ),
    "core-call-async-remove-stale-devices-links-keep-current-device": (
        "homeassistant.helpers.helper_integration",
        "async_remove_helper_devices",
    ),
    "core-call-async-device-info-to-link-from-entity": (
        "homeassistant.helpers.device",
        "async_entity_id_to_device",
    ),
}
_PAIRED_GETATTR_NAMES = frozenset(
    {sym for _, sym in _PAIRED_CALL_REPLACEMENTS.values()}
)


def _always_returns(stmts: list[ast.stmt]) -> bool:
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    if isinstance(last, ast.Try) and not last.orelse and last.handlers:
        return _always_returns(last.body) and all(
            _always_returns(h.body) for h in last.handlers
        )
    return False


def _unwrap_negation(test: ast.expr) -> tuple[ast.expr, bool]:
    negate = False
    while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        test, negate = test.operand, not negate
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    ):
        positive = ast.Compare(
            left=test.left, ops=[ast.IsNot()], comparators=test.comparators
        )
        return positive, not negate
    return test, negate


def _polarity_terms(test: ast.expr, *, positive: bool) -> Iterator[ast.expr]:
    """Yield guaranteed-polarity guard terms from ``test``."""
    inner, negated = _unwrap_negation(test)
    if positive and not negated:
        if isinstance(inner, ast.BoolOp) and isinstance(inner.op, ast.Or):
            for value in inner.values:
                yield from _polarity_terms(value, positive=True)
        else:
            yield inner
    elif not positive:
        if negated:
            if isinstance(inner, ast.BoolOp) and isinstance(inner.op, ast.Or):
                yield from inner.values
            else:
                yield inner
        elif isinstance(inner, ast.BoolOp) and isinstance(inner.op, ast.And):
            for value in inner.values:
                yield from _polarity_terms(value, positive=False)


def _import_fallback_guards(
    tree: ast.Module,
    bindings: dict[str, list[ast.AST]],
    parents: dict[ast.AST, tuple[ast.AST, str]],
    modern_module: str,
    modern_symbol: str,
    *,
    allow_astral_extras: bool = False,
) -> tuple[dict[str, str], set[str]]:
    """Return ``({flag_name: modern_name}, {none_guard_modern_names})`` for paired import fallbacks."""
    flags: dict[str, str] = {}
    none_guards: set[str] = set()
    if "*" in bindings or "ImportError" in bindings or "ModuleNotFoundError" in bindings:
        return flags, none_guards
    for block in tree.body:
        if (
            not isinstance(block, ast.Try)
            or block.orelse
            or block.finalbody
            or len(block.handlers) != 1
        ):
            continue
        handler = block.handlers[0]
        if not (
            (isinstance(handler.type, ast.Name) and handler.type.id in {"ImportError", "ModuleNotFoundError"})
            or (
                isinstance(handler.type, ast.Tuple)
                and bool(handler.type.elts)
                and all(
                    isinstance(elt, ast.Name) and elt.id in {"ImportError", "ModuleNotFoundError"}
                    for elt in handler.type.elts
                )
            )
        ):
            continue
        if (
            len(block.body) == 1
            and len(handler.body) == 1
            and (modern := _imported_name(block.body[0], modern_module, modern_symbol))
            and isinstance(block.body[0], ast.ImportFrom)
            and len(block.body[0].names) == 1
            and (pair := _simple_assign(handler.body[0]))
            and isinstance(pair[1], ast.Constant)
            and pair[1].value is None
        ):
            mod_name = modern.asname or modern.name
            target = (
                handler.body[0].targets[0]
                if isinstance(handler.body[0], ast.Assign)
                else handler.body[0].target
            )
            if pair[0] == mod_name and set(bindings.get(mod_name, ())) == {modern, target}:
                none_guards.add(mod_name)
            continue

        if len(block.body) < 2:
            continue
        modern = None
        for statement in block.body[:-1]:
            new_import = _imported_name(statement, modern_module, modern_symbol)
            if (
                isinstance(statement, ast.ImportFrom)
                and new_import
                and len(statement.names) == 1
                and modern is None
            ):
                modern = new_import
            elif not (
                allow_astral_extras
                and isinstance(statement, ast.ImportFrom)
                and statement.level == 0
                and statement.module == "astral.sun"
                and {item.name for item in statement.names} <= {"azimuth", "elevation"}
            ):
                break
        else:
            tail = block.body[-1]
            flag_pair = _simple_assign(tail)
            if (
                modern
                and flag_pair
                and isinstance(flag_pair[1], ast.Constant)
                and flag_pair[1].value is True
            ):
                flag_name = flag_pair[0]
                flag_target = tail.targets[0] if isinstance(tail, ast.Assign) else tail.target
                fallback_stmt = next(
                    (
                        stmt
                        for stmt in handler.body
                        if (p := _simple_assign(stmt)) and p[0] == flag_name
                    ),
                    None,
                )
                fallback_pair = _simple_assign(fallback_stmt) if fallback_stmt else None
                if (
                    fallback_stmt is not None
                    and fallback_pair is not None
                    and isinstance(fallback_pair[1], ast.Constant)
                    and fallback_pair[1].value is False
                ):
                    fb_target = (
                        fallback_stmt.targets[0]
                        if isinstance(fallback_stmt, ast.Assign)
                        else fallback_stmt.target
                    )
                    new_name = modern.asname or modern.name
                    if (
                        set(bindings.get(flag_name, ())) == {flag_target, fb_target}
                        and _identical_alias_target(new_name, bindings, parents)
                        == f"{modern_module}.{modern_symbol}"
                    ):
                        flags[flag_name] = new_name
    return flags, none_guards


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
                        and _always_returns(guard.body)
                        and (not immediate or len(guard.body) == 1)
                    ):
                        old_slice: ast.AST | list[ast.stmt] = (
                            current if immediate else parent.body[parent.body.index(guard) + 1 : index + 1]
                        )
                        for term in _polarity_terms(guard.test, positive=True):
                            yield term, old_slice, guard.body
            return
        if isinstance(parent, ast.BoolOp) and isinstance(parent.op, ast.And):
            for idx, val in enumerate(parent.values):
                if val is current and idx > 0:
                    for prev in parent.values[:idx]:
                        for term in _polarity_terms(prev, positive=False):
                            yield term, parent.values[idx:], []
                    break
        if isinstance(parent, (ast.If, ast.IfExp)):
            if field == "body":
                modern: ast.AST | list[ast.stmt] = parent.orelse
                if (
                    not modern
                    and isinstance(parent, ast.If)
                    and parent in parents
                    and _always_returns(parent.body)
                ):
                    outer, outer_field = parents[parent]
                    if isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)) and outer_field == "body":
                        modern = outer.body[outer.body.index(parent) + 1 :]
                for term in _polarity_terms(parent.test, positive=False):
                    yield term, parent.body, modern
            elif field == "orelse":
                for term in _polarity_terms(parent.test, positive=True):
                    yield term, parent.orelse, parent.body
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
    "entry_methods": [
        "async_get",
        "async_get_child_device_by_identifier",
        "async_get_device",
        "async_get_device_by_connection",
        "async_get_device_by_identifier",
        "async_get_or_create",
        "async_get_or_create_child",
        "async_update_child_device",
        "async_update_device",
    ],
    "entry_functions": [
        "async_child_entries_for_config_entry",
        "async_entries_for_area",
        "async_entries_for_config_entry",
        "async_entries_for_label",
        "async_entries_for_parent_device",
    ],
    "entry_containers": ["devices", "deleted_devices"],
    "entry_params": {"async_remove_config_entry_device": 3},
}
_TRACKER_MODULE = "homeassistant.components.device_tracker"
_CONCENTRATION_MEMBERS = {
    "CONCENTRATION_GRAMS_PER_CUBIC_METER": "UnitOfDensity.GRAMS_PER_CUBIC_METER",
    "CONCENTRATION_MILLIGRAMS_PER_CUBIC_METER": "UnitOfDensity.MILLIGRAMS_PER_CUBIC_METER",
    "CONCENTRATION_MICROGRAMS_PER_CUBIC_METER": "UnitOfDensity.MICROGRAMS_PER_CUBIC_METER",
    "CONCENTRATION_PARTS_PER_MILLION": "UnitOfRatio.PARTS_PER_MILLION",
    "CONCENTRATION_PARTS_PER_BILLION": "UnitOfRatio.PARTS_PER_BILLION",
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


def _unwrap_builtin_call(node: ast.expr, builtin_name: str, allow: bool) -> ast.expr:
    if (
        allow
        and isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == builtin_name
        and len(node.args) == 1
        and not node.keywords
    ):
        return node.args[0]
    return node


def _inline_version_kind(
    node: ast.expr,
    resolve: Callable[[ast.expr], str | None],
    *,
    allow_int: bool = True,
) -> str | None:
    if isinstance(node, ast.Tuple) and len(node.elts) == 2 and [
        resolve(_unwrap_builtin_call(part, "int", allow_int)) for part in node.elts
    ] == ["homeassistant.const.MAJOR_VERSION", "homeassistant.const.MINOR_VERSION"]:
        return "tuple"
    if (
        isinstance(node, ast.Call) and resolve(node.func) == "awesomeversion.AwesomeVersion"
        and len(node.args) == 1 and not node.keywords
        and resolve(node.args[0]) == "homeassistant.const.__version__"
    ):
        return "awesome"
    return None


def _alias_target(alias: ast.alias, parent: ast.AST | None) -> str | None:
    if isinstance(parent, ast.Import):
        return alias.name if alias.asname else alias.name.split(".")[0]
    if isinstance(parent, ast.ImportFrom):
        module = ("." * parent.level) + (parent.module or "")
        return f"{module}.{alias.name}" if module else alias.name
    return None


def _identical_alias_target(
    name: str,
    bindings: dict[str, list[ast.AST]],
    parents: dict[ast.AST, tuple[ast.AST, str]] | None = None,
) -> str | None:
    bound = bindings.get(name, [])
    if not bound or not all(isinstance(item, ast.alias) for item in bound):
        return None
    if len(bound) == 1:
        if parents is None:
            return bound[0].asname or bound[0].name
        return _alias_target(bound[0], parents.get(bound[0], (None, ""))[0])
    if parents is None:
        return None
    targets = {
        _alias_target(item, parents.get(item, (None, ""))[0])
        for item in bound
        if isinstance(item, ast.alias)
    }
    if len(targets) == 1:
        return next(iter(targets))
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
    allow_int = "int" not in bindings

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
            if kind := _inline_version_kind(pair[1], stable, allow_int=allow_int):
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
        self.paired_flags: dict[str, tuple[dict[str, str], set[str]]] = {}

    def _stable_import(self, node: ast.expr) -> str | None:
        if "*" in self.bindings or not (name := _dotted(node)):
            return None
        if _identical_alias_target(name.split(".")[0], self.bindings, self.parents) is not None:
            return resolve_imported_name(node, self.imports)
        return None

    def _resolve_symbol(self, node: ast.expr) -> str | None:
        if "*" in self.bindings or not (name := _dotted(node)):
            return None
        if isinstance(node, ast.Name) and len(self.bindings.get(node.id, ())) == 1:
            if self.module and f"{self.module}.{node.id}" in self.version_symbols:
                return f"{self.module}.{node.id}"
        head, dot, tail = name.partition(".")
        if _identical_alias_target(head, self.bindings, self.parents) is None:
            return None
        binding = self.bindings[head][0]
        if isinstance(binding, ast.alias):
            stmt, _ = self.parents.get(binding, (None, ""))
            if isinstance(stmt, ast.ImportFrom) and stmt.level:
                if stmt.level > len(self.package):
                    return None
                prefix = ".".join(self.package[: len(self.package) - stmt.level + 1])
                base = f"{prefix}.{stmt.module}" if stmt.module else prefix
                full = f"{base}.{binding.name}"
                return f"{full}.{tail}" if dot else full
            return resolve_imported_name(node, self.imports)
        return None

    def _version_kind(self, node: ast.expr) -> str | None:
        allow_int = "int" not in self.bindings and "*" not in self.bindings
        if kind := _inline_version_kind(node, self._stable_import, allow_int=allow_int):
            return kind
        symbol = self._resolve_symbol(node)
        return self.version_symbols.get(symbol) if symbol else None

    def _static_bool(self, expr: ast.expr) -> bool | None:
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
            inner = self._static_bool(expr.operand)
            return (not inner) if inner is not None else None
        if isinstance(expr, ast.Constant) and isinstance(expr.value, bool):
            return expr.value
        if self._stable_import(expr) == "typing.TYPE_CHECKING":
            return False
        if isinstance(expr, ast.BoolOp):
            vals = [self._static_bool(val) for val in expr.values]
            if isinstance(expr.op, ast.And):
                if False in vals:
                    return False
                if all(val is True for val in vals):
                    return True
            elif isinstance(expr.op, ast.Or):
                if True in vals:
                    return True
                if all(val is False for val in vals):
                    return False
        return None

    def _inactive_guard(self, test: ast.expr, field: str, rule: Rule | None) -> bool:
        value = self._static_bool(test)
        if value is not None and value != (field == "body"):
            return True
        stripped = test
        negate = False
        while isinstance(stripped, ast.UnaryOp) and isinstance(stripped.op, ast.Not):
            stripped, negate = stripped.operand, not negate
        # Only prune older-version branches. A future branch that
        # still uses a deprecated API is not a compatibility fallback.
        return bool(rule and self._older_version_branch(stripped, field, negate, rule.breaks_in))

    def inactive(self, node: ast.AST, rule: Rule | None = None) -> bool:
        if (
            rule
            and rule.id == "core-call-async-get-chat-session"
            and isinstance(node, ast.Call)
            and any(kw.arg in {"context", None} for kw in node.keywords)
        ):
            return True
        current = node
        while current in self.parents:
            parent, field = self.parents[current]
            if isinstance(parent, (ast.If, ast.IfExp)) and field in {"body", "orelse"}:
                if self._inactive_guard(parent.test, field, rule):
                    return True
            elif isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and field == "body":
                index = parent.body.index(current)
                for guard in parent.body[:index]:
                    if (
                        isinstance(guard, ast.If)
                        and not guard.orelse
                        and _always_returns(guard.body)
                        and self._inactive_guard(guard.test, "orelse", rule)
                    ):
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

    def _is_tracker_import(
        self, base: ast.expr, allowed_names: Collection[str]
    ) -> bool:
        if resolved := self._stable_import(base):
            return (
                resolved.startswith(f"{_TRACKER_MODULE}.")
                and resolved.rsplit(".", 1)[-1] in allowed_names
            )
        if "*" in self.bindings or not isinstance(base, ast.Name):
            return False
        bindings = self.bindings.get(base.id, [])
        if not bindings or not all(isinstance(item, ast.alias) for item in bindings):
            return False
        allowed_modules = {
            _TRACKER_MODULE,
            f"{_TRACKER_MODULE}.entity",
            f"{_TRACKER_MODULE}.config_entry",
        }
        return all(
            isinstance(item, ast.alias)
            and isinstance(stmt := self.parents.get(item, (None, ""))[0], ast.ImportFrom)
            and not stmt.level
            and stmt.module in allowed_modules
            and item.name in allowed_names
            for item in bindings
        )

    def _via_device_annotations_fallback(
        self,
        call: ast.Call,
        test: ast.expr,
        modern_branch: ast.AST | list[ast.stmt],
    ) -> bool:
        device_info_targets = {
            f"{_REGISTRY_MODULE}.DeviceInfo",
            "homeassistant.helpers.entity.DeviceInfo",
        }
        if self._stable_import(call.func) not in device_info_targets:
            return False
        expr = self._previous_binding(test, test)
        if not (
            isinstance(expr, ast.Compare)
            and len(expr.ops) == 1
            and isinstance(expr.ops[0], ast.In)
            and isinstance(expr.left, ast.Constant)
            and expr.left.value == "via_device_id"
        ):
            return False
        right = expr.comparators[0]
        cls_expr: ast.expr | None = None
        if isinstance(right, ast.Attribute) and right.attr == "__annotations__":
            cls_expr = right.value
        elif (
            isinstance(right, ast.Call)
            and isinstance(right.func, ast.Name)
            and right.func.id == "getattr"
            and "getattr" not in self.bindings
            and len(right.args) in (2, 3)
            and not right.keywords
            and isinstance(right.args[1], ast.Constant)
            and right.args[1].value == "__annotations__"
        ):
            cls_expr = right.args[0]
        if cls_expr is None or self._stable_import(cls_expr) not in device_info_targets:
            return False
        return any(
            self._stable_import(node.func) in device_info_targets
            and _has_keyword(node, "via_device_id")
            and not any(kw.arg in {None, "via_device"} for kw in node.keywords)
            for node in _modern_calls(modern_branch)
        )

    def _tracker_in_zones_fallback(self, node: ast.AST) -> bool:
        if "hasattr" in self.bindings:
            return False
        for test, _old, modern in _fallback_branches(node, self.parents, immediate=False):
            expr = self._previous_binding(test, test)
            guard = self._hasattr_guard(expr)
            if not guard or guard[1] != "in_zones":
                continue
            if not self._is_tracker_import(guard[0], {"TrackerEntity", "BaseTrackerEntity"}):
                continue
            roots = modern if isinstance(modern, list) else [modern]
            for root in roots:
                for sub in ast.walk(root):
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if sub.name == "in_zones" and decorated_as_property(sub):
                            return True
                    elif isinstance(sub, ast.Assign):
                        if any(
                            _assign_target_name(t, allow_bare=True) == "_attr_in_zones"
                            for t in sub.targets
                        ):
                            return True
                    elif isinstance(sub, ast.AnnAssign):
                        if _assign_target_name(sub.target, allow_bare=True) == "_attr_in_zones":
                            return True
        return False

    def _inline_import_call_fallback(
        self,
        call: ast.Call,
        modern_module: str,
        modern_symbol: str,
    ) -> bool:
        if (
            "ImportError" in self.bindings
            or "ModuleNotFoundError" in self.bindings
        ):
            return False
        current: ast.AST = call
        handler: ast.ExceptHandler | None = None
        wrapper_def: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        while current in self.parents:
            parent, field = self.parents[current]
            if isinstance(parent, ast.ExceptHandler) and field == "body":
                handler = parent
                break
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if wrapper_def is None:
                    wrapper_def = parent
                else:
                    return False
            elif isinstance(parent, (ast.ClassDef, ast.Lambda)):
                return False
            current = parent
        if handler is None or not self._is_import_error_handler(handler):
            return False
        block, _ = self.parents.get(handler, (None, ""))
        if (
            not isinstance(block, ast.Try)
            or block.orelse
            or block.finalbody
            or len(block.body) != 1
            or not isinstance(block.body[0], ast.ImportFrom)
            or len(block.body[0].names) != 1
        ):
            return False
        modern = _imported_name(block.body[0], modern_module, modern_symbol)
        if modern is None:
            return False
        modern_name = modern.asname or modern.name
        if wrapper_def is not None:
            return (
                wrapper_def in handler.body
                and wrapper_def.name == modern_name
            )
        if not _always_returns(handler.body):
            return False
        outer, outer_field = self.parents.get(block, (None, ""))
        if outer is None or not outer_field:
            return False
        suite = getattr(outer, outer_field, None)
        if not isinstance(suite, list) or block not in suite:
            return False
        after = suite[suite.index(block) + 1 :]
        return any(
            isinstance(c.func, ast.Name) and c.func.id == modern_name
            for c in _modern_calls(after)
        )

    def _paired_call_fallback(self, rule: Rule, call: ast.Call) -> bool:
        modern_module, modern_symbol = _PAIRED_CALL_REPLACEMENTS[rule.id]
        if self._inline_import_call_fallback(call, modern_module, modern_symbol):
            return True
        if rule.id not in self.paired_flags:
            self.paired_flags[rule.id] = _import_fallback_guards(
                self.tree,
                self.bindings,
                self.parents,
                modern_module,
                modern_symbol,
                allow_astral_extras=(rule.id == "core-call-get-astral-location"),
            )
        flags, none_guards = self.paired_flags[rule.id]
        for test, _old, modern in _fallback_branches(call, self.parents, immediate=False):
            if isinstance(test, ast.Name):
                if test.id in flags:
                    modern_name = flags[test.id]
                    if any(
                        isinstance(node.func, ast.Name) and node.func.id == modern_name
                        for node in _modern_calls(modern)
                    ):
                        return True
                if test.id in none_guards:
                    if any(
                        isinstance(node.func, ast.Name) and node.func.id == test.id
                        for node in _modern_calls(modern)
                    ):
                        return True
            if (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.IsNot)
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value is None
                and isinstance(test.left, ast.Name)
                and test.left.id in none_guards
                and any(
                    isinstance(node.func, ast.Name) and node.func.id == test.left.id
                    for node in _modern_calls(modern)
                )
            ):
                return True
            feat = self._positive_feature(test, getattr_names={modern_symbol})
            if not feat or feat[1] != modern_symbol:
                continue
            if self._stable_import(feat[0]) != modern_module:
                continue
            if isinstance(test, ast.NamedExpr) and isinstance(test.target, ast.Name):
                var_name = test.target.id
                if self._unrebound_name(call, var_name) and any(
                    isinstance(node.func, ast.Name) and node.func.id == var_name
                    for node in _modern_calls(modern)
                ):
                    return True
            elif (
                isinstance(test, ast.Compare)
                and isinstance(test.ops[0], ast.IsNot)
                and isinstance(test.left, ast.Name)
                and self._unrebound_name(call, test.left.id)
            ):
                var_name = test.left.id
                if any(
                    isinstance(node.func, ast.Name) and node.func.id == var_name
                    for node in _modern_calls(modern)
                ):
                    return True
            elif (
                isinstance(test, ast.Compare)
                and isinstance(test.ops[0], ast.IsNot)
                and isinstance(test.left, ast.NamedExpr)
                and isinstance(test.left.target, ast.Name)
                and self._unrebound_name(call, test.left.target.id)
            ):
                var_name = test.left.target.id
                if any(
                    isinstance(node.func, ast.Name) and node.func.id == var_name
                    for node in _modern_calls(modern)
                ):
                    return True
            elif isinstance(test, ast.Name) and self._unrebound_name(call, test.id):
                if any(
                    isinstance(node.func, ast.Name) and node.func.id == test.id
                    for node in _modern_calls(modern)
                ):
                    return True
            elif any(
                self._stable_import(node.func) == f"{modern_module}.{modern_symbol}"
                for node in _modern_calls(modern)
            ):
                return True
        return False

    def _chat_session_signature_fallback(self, call: ast.Call) -> bool:
        for test, _old, modern in _fallback_branches(call, self.parents, immediate=False):
            feat = self._positive_feature(test)
            if not feat or feat[1] != "context":
                continue
            if (
                self._stable_import(feat[0])
                == "homeassistant.helpers.chat_session.async_get_chat_session"
                and any(
                    _called_name(node) == "async_get_chat_session"
                    and any(kw.arg in {"context", None} for kw in node.keywords)
                    for node in _modern_calls(modern)
                )
            ):
                return True
        return False

    def paired_fallback(self, rule: Rule, call: ast.AST) -> bool:
        if "*" in self.bindings:
            return False
        if rule.id == "device-tracker-location-name":
            return self._tracker_in_zones_fallback(call)
        if not isinstance(call, ast.Call):
            return False
        if rule.id.startswith("core-call-async-get-chat-session"):
            return self._chat_session_signature_fallback(call)
        if rule.id in _PAIRED_CALL_REPLACEMENTS:
            return self._paired_call_fallback(rule, call)
        if rule.id != "device-info-via-device":
            return False

        for test, fallback, modern in _fallback_branches(call, self.parents):
            if (
                "hasattr" not in self.bindings
                and _via_device_fallback(call, test, fallback, modern)
            ):
                receiver = call.func.value
                if self._unrebound_name(call, receiver.id) and self._receiver(call, receiver, "registry"):
                    return True
            if self._via_device_annotations_fallback(call, test, modern):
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
        kind = self._version_kind(left)
        threshold_expr = right
        if kind is None:
            kind = self._version_kind(right)
            if kind is None:
                return False
            flipped = {ast.Lt: ast.Gt, ast.LtE: ast.GtE, ast.Gt: ast.Lt, ast.GtE: ast.LtE}
            op = flipped[type(op)]()
            threshold_expr = left
        older = isinstance(op, (ast.Lt, ast.LtE)) != negate
        if older != (field == "body"):
            return False
        strict_lt = isinstance(op, (ast.Lt, ast.GtE))
        if kind == "tuple" and isinstance(threshold_expr, ast.Tuple):
            parts = [part.value for part in threshold_expr.elts if isinstance(part, ast.Constant)]
            if not (
                len(parts) == len(threshold_expr.elts) in (2, 3)
                and all(type(part) is int for part in parts)
            ):
                return False
            limit = parse_version(deadline)[:2]
            if len(parts) == 3:
                return tuple(parts[:2]) < limit
            return tuple(parts) <= limit if strict_lt else tuple(parts) < limit
        if kind == "awesome":
            threshold = None
            if (
                isinstance(threshold_expr, ast.Call)
                and self._stable_import(threshold_expr.func) == "awesomeversion.AwesomeVersion"
                and len(threshold_expr.args) == 1 and not threshold_expr.keywords
                and isinstance(threshold_expr.args[0], ast.Constant)
                and isinstance(threshold_expr.args[0].value, str)
            ):
                threshold = threshold_expr.args[0].value
            elif isinstance(threshold_expr, ast.Constant) and isinstance(threshold_expr.value, str):
                threshold = threshold_expr.value
            if threshold and VERSION_RE.fullmatch(threshold) is not None:
                limit = parse_version(deadline)
                return parse_version(threshold) <= limit if strict_lt else parse_version(threshold) < limit
        return False

    def _modern_import_first(self, node: ast.ImportFrom, rule: Rule) -> bool:
        handler, field = self.parents[node]
        if not isinstance(handler, ast.ExceptHandler) or field != "body":
            return False
        block, _ = self.parents[handler]
        if not isinstance(block, ast.Try) or "*" in self.bindings:
            return False
        caught: list[str] = []
        if isinstance(handler.type, ast.Name):
            caught = [handler.type.id]
        elif isinstance(handler.type, ast.Tuple) and handler.type.elts:
            if not all(isinstance(elt, ast.Name) for elt in handler.type.elts):
                return False
            caught = [elt.id for elt in handler.type.elts if isinstance(elt, ast.Name)]
        if not caught or any(name in self.bindings for name in caught):
            return False
        if not (set(caught) & {"ImportError", "ModuleNotFoundError"}):
            return False
        if not (set(caught) <= {"ImportError", "ModuleNotFoundError", "AttributeError"}):
            return False
        has_attr_error = "AttributeError" in caught

        modern = block.body[0]
        if not (isinstance(modern, ast.ImportFrom) and not modern.level):
            return False
        if (
            node.module == modern.module == "homeassistant.const"
            and {alias.name for alias in modern.names} <= {"UnitOfDensity", "UnitOfRatio"}
        ):
            enums = {alias.asname or alias.name: alias.name for alias in modern.names}
            assignments: dict[str, str] = {}
            seq_assignments: dict[str, list[str]] = {}
            for stmt in (*block.body[1:], *block.orelse):
                pair = _simple_assign(stmt)
                if not pair:
                    return False
                if (
                    isinstance(pair[1], ast.Attribute)
                    and isinstance(pair[1].value, ast.Name)
                    and pair[1].value.id in enums
                ):
                    assignments[pair[0]] = f"{enums[pair[1].value.id]}.{pair[1].attr}"
                elif isinstance(pair[1], (ast.Tuple, ast.List)) and pair[1].elts and all(
                    isinstance(elt, ast.Attribute)
                    and isinstance(elt.value, ast.Name)
                    and elt.value.id in enums
                    for elt in pair[1].elts
                ):
                    seq_assignments[pair[0]] = [
                        f"{enums[elt.value.id]}.{elt.attr}"
                        for elt in pair[1].elts
                        if isinstance(elt, ast.Attribute) and isinstance(elt.value, ast.Name)
                    ]
                else:
                    return False

            aliases: dict[str, list[str]] = {}
            seq_aliases: dict[str, list[str]] = {}
            seq_load_ids: set[int] = set()
            shim_map: dict[str, list[str]] = {}
            shim_load_ids: set[int] = set()
            only_modern_import = len(block.body) == 1 and not block.orelse

            for stmt in handler.body:
                if (pair := _simple_assign(stmt)) is not None:
                    if isinstance(pair[1], ast.Name):
                        aliases.setdefault(pair[1].id, []).append(pair[0])
                    elif (
                        isinstance(pair[1], (ast.Tuple, ast.List))
                        and pair[0] in seq_assignments
                        and len(pair[1].elts) == len(seq_assignments[pair[0]])
                        and all(isinstance(elt, ast.Name) for elt in pair[1].elts)
                    ):
                        for elt, modern_member in zip(pair[1].elts, seq_assignments[pair[0]], strict=False):
                            if isinstance(elt, ast.Name):
                                seq_aliases.setdefault(elt.id, []).append(modern_member)
                                seq_load_ids.add(id(elt))
                elif (
                    only_modern_import
                    and isinstance(stmt, ast.ClassDef)
                    and not stmt.bases
                    and not stmt.keywords
                    and not stmt.decorator_list
                    and stmt.name in enums
                ):
                    cls_body = (
                        stmt.body[1:]
                        if stmt.body and ast.get_docstring(stmt) is not None
                        else stmt.body
                    )
                    for member_stmt in cls_body:
                        if isinstance(member_stmt, ast.Pass):
                            continue
                        member_pair = _simple_assign(member_stmt)
                        if member_pair and isinstance(member_pair[1], ast.Name):
                            shim_map.setdefault(member_pair[1].id, []).append(
                                f"{enums[stmt.name]}.{member_pair[0]}"
                            )
                            shim_load_ids.add(id(member_pair[1]))

            def only_loaded_at(name: str, allowed_ids: set[int]) -> bool:
                return all(
                    id(n) in allowed_ids
                    for n in ast.walk(self.tree)
                    if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)
                )

            candidates = [old for old in node.names if old.name in rule.match["names"]]
            return bool(candidates) and all(
                old.name in _CONCENTRATION_MEMBERS
                and (
                    assignments.get(bound := (old.asname or old.name)) == _CONCENTRATION_MEMBERS[old.name]
                    or (
                        bound in aliases
                        and all(assignments.get(target) == _CONCENTRATION_MEMBERS[old.name] for target in aliases[bound])
                    )
                    or (
                        bound in seq_aliases
                        and self.bindings.get(bound) == [old]
                        and all(target == _CONCENTRATION_MEMBERS[old.name] for target in seq_aliases[bound])
                        and only_loaded_at(bound, seq_load_ids)
                    )
                    or (
                        only_modern_import
                        and bound in shim_map
                        and self.bindings.get(bound) == [old]
                        and all(target == _CONCENTRATION_MEMBERS[old.name] for target in shim_map[bound])
                        and only_loaded_at(bound, shim_load_ids)
                    )
                )
                for old in candidates
            )

        if has_attr_error:
            return False

        if node.module == modern.module == "homeassistant.helpers.typing":
            if {alias.name for alias in modern.names} != {"Undefined"}:
                return False
            new_bound = modern.names[0].asname or modern.names[0].name
            candidates = [old for old in node.names if old.name in rule.match["names"]]
            if len(block.body) == 1 and not block.orelse:
                return bool(candidates) and all(
                    new_bound == (old.asname or old.name) for old in candidates
                )
            assigned: set[str] = set()
            for stmt in (*block.body[1:], *block.orelse):
                pair = _simple_assign(stmt)
                if not (pair and isinstance(pair[1], ast.Name) and pair[1].id == new_bound):
                    return False
                assigned.add(pair[0])
            aliases_u: dict[str, list[str]] = {}
            for stmt in handler.body:
                if (pair := _simple_assign(stmt)) and isinstance(pair[1], ast.Name):
                    aliases_u.setdefault(pair[1].id, []).append(pair[0])
            return bool(candidates) and all(
                (bound := (old.asname or old.name)) in assigned
                or (bound in aliases_u and all(t in assigned for t in aliases_u[bound]))
                for old in candidates
            )

        if len(block.body) != 1:
            return False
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

    def _ensure_types(self) -> None:
        if self.types is None:
            if "*" not in self.bindings:
                self.type_imports = {
                    key: value for key, value in self.imports.items()
                    if _identical_alias_target(key.split(".")[0], self.bindings, self.parents) is not None
                }
            self.types = {
                n: (registry, entry) for n, registry, entry in
                _walk_typed_scopes(_REGISTRY_TYPES, self.tree, self.type_imports)
            }

    def _receiver(
        self,
        node: ast.AST,
        receiver: ast.expr,
        kind: str,
        *,
        exclude: ast.AST | None = None,
    ) -> bool:
        # Type inference is flow-insensitive. A reassignment can turn a real
        # registry into an unrelated object by the time this line runs.
        target = receiver.target if isinstance(receiver, ast.NamedExpr) else receiver
        if isinstance(target, ast.Name) and not self._unrebound_name(node, target.id, exclude=exclude):
            return False
        self._ensure_types()
        registry, entries = (self.types or {}).get(node, (set(), set()))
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
        if not isinstance(expr, ast.Name) or not self._unrebound_name(test, expr.id):
            return expr
        current: ast.AST = test
        while current in self.parents:
            parent, field = self.parents[current]
            suite = getattr(parent, field, None)
            if isinstance(suite, list) and current in suite:
                index = suite.index(current)
                for prev in reversed(suite[:index]):
                    if (pair := _simple_assign(prev)) and pair[0] == expr.id:
                        return pair[1]
            current = parent
        return expr

    def _hasattr_guard(self, test: ast.expr) -> tuple[ast.expr, str] | None:
        if not (isinstance(test, ast.Call) and isinstance(test.func, ast.Name)
                and not test.keywords and "*" not in self.bindings):
            return None
        args = test.args
        allow_type = "type" not in self.bindings
        if test.func.id != "hasattr":
            # A wrapper with no executable code beyond returning hasattr.
            definitions = self.bindings.get(test.func.id, ())
            if len(definitions) != 1:
                return None
            definition = definitions[0]
            def_parent = self.parents.get(definition, (None, ""))[0]
            if not (
                isinstance(definition, ast.FunctionDef)
                and not definition.decorator_list
                and isinstance(def_parent, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef))
            ):
                return None
            body = definition.body[1:] if ast.get_docstring(definition) else definition.body
            if not (
                len(body) == 1 and isinstance(body[0], ast.Return)
                and isinstance(body[0].value, ast.Call)
            ):
                return None
            inner = body[0].value
            if not (
                isinstance(inner.func, ast.Name) and inner.func.id == "hasattr"
                and len(inner.args) == 2 and not inner.keywords
            ):
                return None
            param_count = len(definition.args.args)
            if param_count != len(_all_args(definition)) or len(args) != param_count:
                return None
            obj_arg = _unwrap_builtin_call(inner.args[0], "type", allow_type)
            if not (isinstance(obj_arg, ast.Name) and obj_arg.id == definition.args.args[0].arg):
                return None
            if param_count == 1:
                args = [args[0], inner.args[1]]
            elif (
                param_count == 2
                and isinstance(inner.args[1], ast.Name)
                and inner.args[1].id == definition.args.args[1].arg
            ):
                args = [args[0], args[1]]
            else:
                return None
        if (
            "hasattr" in self.bindings
            or len(args) != 2
            or not (isinstance(args[1], ast.Constant) and isinstance(args[1].value, str))
        ):
            return None
        return _unwrap_builtin_call(args[0], "type", allow_type), args[1].value

    def _signature_or_fields_feature(
        self, test: ast.AST, attr_name_const: ast.Constant, target_expr: ast.expr
    ) -> tuple[ast.expr, str] | None:
        if not isinstance(attr_name_const.value, str):
            return None
        expr = self._previous_binding(test, target_expr)
        if isinstance(expr, ast.Attribute) and expr.attr == "parameters" and (
            isinstance(call := expr.value, ast.Call)
            and self._stable_import(call.func) == "inspect.signature"
            and len(call.args) == 1 and not call.keywords
        ):
            target = call.args[0]
            if isinstance(target, ast.Attribute) and target.attr == "async_update_device":
                return target.value, attr_name_const.value
            if (
                self._stable_import(target)
                == "homeassistant.helpers.chat_session.async_get_chat_session"
            ):
                return target, attr_name_const.value
        if (
            isinstance(expr, ast.Call)
            and self._stable_import(expr.func) in {"attr.fields_dict", "attrs.fields_dict"}
            and len(expr.args) == 1 and not expr.keywords
        ):
            return expr.args[0], attr_name_const.value
        return None

    def _positive_feature(
        self,
        test: ast.expr,
        *,
        getattr_names: Collection[str] | None = None,
    ) -> tuple[ast.expr, str] | None:
        if result := self._hasattr_guard(test):
            return result
        if isinstance(test, ast.NamedExpr):
            return self._lookup_getattr(test.value, getattr_names)
        if isinstance(test, ast.Name):
            bound = self._previous_binding(test, test)
            if bound is not test:
                if res := self._lookup_getattr(bound, getattr_names):
                    return res
                if (
                    isinstance(bound, ast.Compare)
                    and len(bound.ops) == 1
                    and isinstance(bound.ops[0], ast.In)
                    and isinstance(bound.left, ast.Constant)
                ):
                    return self._signature_or_fields_feature(test, bound.left, bound.comparators[0])
            return None
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
            return None
        right = test.comparators[0]
        if isinstance(test.ops[0], ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
            # A method is non-null on Core. The same inference is not valid for
            # data attributes whose values can legitimately be None.
            expr = test.left.value if isinstance(test.left, ast.NamedExpr) else self._previous_binding(test, test.left)
            return self._lookup_getattr(expr, getattr_names)
        if isinstance(test.ops[0], ast.In) and isinstance(test.left, ast.Constant):
            return self._signature_or_fields_feature(test, test.left, right)
        return None

    def _lookup_getattr(
        self,
        expr: ast.expr,
        allowed: Collection[str] | None = None,
    ) -> tuple[ast.expr, str] | None:
        valid = allowed if allowed is not None else {
            "async_get_device_by_identifier",
            "async_get_devices",
            "async_get_device_by_connection",
        }
        if (
            isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
            and expr.func.id == "getattr" and "getattr" not in self.bindings
            and "*" not in self.bindings and len(expr.args) == 3 and not expr.keywords
            and isinstance(expr.args[1], ast.Constant)
            and expr.args[1].value in valid
            and isinstance(expr.args[2], ast.Constant) and expr.args[2].value is None
        ):
            return expr.args[0], expr.args[1].value
        return None

    def _unrebound_name(
        self, use: ast.AST, name: str, *, exclude: ast.AST | None = None
    ) -> bool:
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
            if binding is exclude:
                continue
            current = binding
            while current in self.parents:
                current = self.parents[current][0]
                if isinstance(current, (ast.ClassDef, ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    bindings += current in owners
                    break
        return bindings == 1

    def _own_assign_target(self, node: ast.AST) -> ast.Name | None:
        parent, field = self.parents.get(node, (None, ""))
        if field == "value":
            if isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
                return parent.targets[0]
            if isinstance(parent, ast.AnnAssign) and isinstance(parent.target, ast.Name):
                return parent.target
        return None

    def _entry_update_target(self, name: str, node: ast.AST) -> ast.AST | None:
        """If ``name`` is also bound only by ``name = reg.async_update_device(name.id, ...)``,
        return that target node so the post-call rebinding does not invalidate pre-call guards."""
        if own := self._own_assign_target(node):
            if own.id == name:
                return own
        bindings = self.bindings.get(name, ())
        if len(bindings) != 2:
            return None
        for binding in bindings:
            if not isinstance(binding, ast.Name):
                continue
            stmt, field = self.parents.get(binding, (None, ""))
            if (
                isinstance(stmt, ast.Assign)
                and field == "targets"
                and isinstance(stmt.value, ast.Call)
                and _called_name(stmt.value) == "async_update_device"
                and stmt.value.args
                and _dotted(stmt.value.args[0]) == f"{name}.id"
            ):
                return binding
        return None

    def _shadow_store_async_get_device(self, node: ast.AST) -> bool:
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "async_get_device"
        ):
            return False
        recv = node.func.value
        if not (
            (isinstance(recv, ast.Attribute) and recv.attr in {"store", "_store"})
            or (isinstance(recv, ast.Name) and recv.id in {"store", "_store"})
        ):
            return False
        self._ensure_types()
        if self._receiver(node, recv, "registry"):
            return False
        registry_in_scope = (self.types or {}).get(node, (set(), set()))[0]
        if registry_in_scope:
            return False
        if len(node.args) != 1 or node.keywords:
            return False
        arg = node.args[0]
        if isinstance(arg, (ast.Set, ast.Tuple, ast.SetComp, ast.Starred)):
            return False
        if (
            isinstance(arg, ast.Call)
            and isinstance(arg.func, ast.Name)
            and arg.func.id in {"set", "frozenset", "tuple"}
        ):
            return False
        if isinstance(arg, ast.Name) and arg.id in {"identifiers", "connections"}:
            return False
        return True

    def _try_compat_fallback(self, rule: Rule, node: ast.AST) -> bool:
        if rule.id not in {
            "device-registry-config-entry-mutation-params",
            "device-entry-config-entries",
            "device-entry-primary-config-entry",
        }:
            return False
        current: ast.AST = node
        handler: ast.ExceptHandler | None = None
        while current in self.parents:
            parent, field = self.parents[current]
            if isinstance(parent, _FALLBACK_SCOPES):
                return False
            if isinstance(parent, ast.ExceptHandler) and field == "body":
                handler = parent
                break
            current = parent
        if handler is None or handler.type is None:
            return False
        block, _ = self.parents.get(handler, (None, ""))
        if not isinstance(block, ast.Try) or len(block.body) != 1:
            return False

        caught: list[str] = []
        if isinstance(handler.type, ast.Name):
            caught = [handler.type.id]
        elif isinstance(handler.type, ast.Tuple) and all(
            isinstance(elt, ast.Name) for elt in handler.type.elts
        ):
            caught = [elt.id for elt in handler.type.elts if isinstance(elt, ast.Name)]
        if not caught or any(name in self.bindings for name in caught):
            return False

        stmt = block.body[0]
        if (
            rule.id == "device-registry-config-entry-mutation-params"
            and set(caught) == {"TypeError"}
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
        ):
            modern_call = (
                stmt.value
                if isinstance(stmt, (ast.Expr, ast.Return))
                else (p[1] if (p := _simple_assign(stmt)) else None)
            )
            if not (
                isinstance(modern_call, ast.Call)
                and isinstance(modern_call.func, ast.Attribute)
                and modern_call.func.attr == "async_update_device"
                and any(kw.arg in {"new_config_entry_id", "new_config_subentry_id"} for kw in modern_call.keywords)
                and not any(
                    kw.arg in {None, "add_config_entry_id", "add_config_subentry_id", "remove_config_entry_id", "remove_config_subentry_id"}
                    for kw in modern_call.keywords
                )
                and not any(
                    isinstance(sub, ast.Call)
                    for arg in (*modern_call.args, *(kw.value for kw in modern_call.keywords))
                    for sub in ast.walk(arg)
                )
            ):
                return False
            same_name = (
                isinstance(node.func.value, ast.Name)
                and isinstance(modern_call.func.value, ast.Name)
                and node.func.value.id == modern_call.func.value.id
                and self._unrebound_name(node, node.func.value.id)
            )
            return same_name or (
                self._receiver(node, node.func.value, "registry")
                and self._receiver(modern_call, modern_call.func.value, "registry")
            )

        if set(caught) == {"AttributeError"}:
            attr_expr = (
                stmt.value
                if isinstance(stmt, ast.Expr)
                else (p[1] if (p := _simple_assign(stmt)) else None)
            )
            if not (
                isinstance(attr_expr, ast.Attribute)
                and attr_expr.attr in {"config_entry_id", "config_subentry_id"}
                and isinstance(attr_expr.ctx, ast.Load)
                and isinstance(attr_expr.value, ast.Name)
                and self._unrebound_name(node, attr_expr.value.id)
            ):
                return False
            obj_name = attr_expr.value.id
            if isinstance(node, ast.Attribute) and _dotted(node.value) == obj_name:
                return self._receiver(block, attr_expr.value, "entry")
            if (
                rule.id == "device-registry-config-entry-mutation-params"
                and isinstance(node, ast.Call)
                and node.args
                and _dotted(node.args[0]) == f"{obj_name}.id"
            ):
                return self._receiver(block, attr_expr.value, "entry")
        return False

    def registry_fallback(self, rule: Rule, node: ast.AST) -> bool:
        if "*" in self.bindings:
            return False
        if rule.id == "device-registry-async-get-device" and self._shadow_store_async_get_device(node):
            return True
        if self._try_compat_fallback(rule, node):
            return True
        if rule.id not in _REGISTRY_FEATURES:
            return False
        feature, kind = _REGISTRY_FEATURES[rule.id]
        if rule.id == "device-entry-primary-config-entry":
            if isinstance(node, ast.Attribute) and node.attr == "config_entries_subentries":
                features = {
                    "config_entry_id",
                    "config_subentry_id",
                    "new_config_entry_id",
                    "new_config_subentry_id",
                }
            else:
                features = {"config_entry_id", "new_config_entry_id"}
        elif feature == "new_config_entry_id":
            features = {"new_config_entry_id", "new_config_subentry_id", "config_entry_id", "config_subentry_id"}
        elif feature == "async_get_device_by_identifier":
            features = {
                "async_get_device_by_identifier",
                "async_get_devices",
                "async_get_device_by_connection",
            }
        else:
            features = {feature}

        for test, old, modern in _fallback_branches(node, self.parents, immediate=False):
            result = self._positive_feature(test)
            if not result or result[1] not in features:
                continue
            target, capability = result
            if capability in {"new_config_entry_id", "new_config_subentry_id"} and not (
                isinstance(self._previous_binding(test, test), ast.Compare)
                and isinstance(self._previous_binding(test, test).ops[0], ast.In)
            ):
                continue
            guard_kind = "entry" if capability in {"config_entry_id", "config_subentry_id"} else "registry"
            class_target = self._stable_import(target)
            is_registry_class = guard_kind == "registry" and class_target == f"{_REGISTRY_MODULE}.DeviceRegistry"
            is_entry_class = guard_kind == "entry" and class_target == f"{_REGISTRY_MODULE}.DeviceEntry"
            if not (is_registry_class or is_entry_class):
                exclude = (
                    self._entry_update_target(target.id, node)
                    if isinstance(target, ast.Name)
                    else None
                )
                if not isinstance(target, ast.Name) or not self._unrebound_name(node, target.id, exclude=exclude) or any(
                    target.id in _branch_bindings(branch, exclude=exclude) for branch in (old, modern)
                ):
                    continue
                if not self._receiver(node, target, guard_kind, exclude=exclude):
                    continue

            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                receiver = node.func.value
                chained_factory = isinstance(receiver, ast.Call) and self._receiver(node, receiver, kind)
                named_receiver = (
                    isinstance(receiver, ast.Name)
                    and self._unrebound_name(node, receiver.id)
                    and self._receiver(node, receiver, kind)
                )
                if not (chained_factory or named_receiver):
                    continue
                if guard_kind == kind and not is_registry_class:
                    if isinstance(receiver, ast.Name) and isinstance(target, ast.Name) and receiver.id != target.id:
                        continue
                elif guard_kind != kind:
                    if not (
                        isinstance(target, ast.Name)
                        and node.args
                        and _dotted(node.args[0]) == f"{target.id}.id"
                        and any(
                            (
                                _dotted(call.func) == _dotted(node.func)
                                and any(k.arg in {"new_config_entry_id", "new_config_subentry_id"} for k in call.keywords)
                            )
                            or (
                                _called_name(call) == "async_remove_device"
                                and isinstance(call.func, ast.Attribute)
                                and self._receiver(call, call.func.value, "registry")
                            )
                            for call in _modern_calls(modern)
                        )
                    ):
                        continue
                elif is_registry_class:
                    if not any(
                        _called_name(call) == _called_name(node)
                        and any(k.arg in {"new_config_entry_id", "new_config_subentry_id"} for k in call.keywords)
                        for call in _modern_calls(modern)
                    ):
                        continue
                return True
            if isinstance(node, ast.Attribute):
                if is_registry_class or is_entry_class:
                    has_modern_migration = any(
                        isinstance(sub, ast.Attribute) and sub.attr in {"config_entry_id", "config_subentry_id"}
                        or (
                            isinstance(sub, ast.Call)
                            and (
                                any(k.arg in {"new_config_entry_id", "new_config_subentry_id"} for k in sub.keywords)
                                or _called_name(sub) == "async_remove_device"
                            )
                        )
                        or (isinstance(sub, ast.Constant) and sub.value in {"config_entry_id", "config_subentry_id"})
                        for root in (modern if isinstance(modern, list) else [modern])
                        for sub in ast.walk(root)
                    )
                    if has_modern_migration and self._receiver(node, node.value, "entry"):
                        return True
                elif isinstance(target, ast.Name) and _dotted(node.value) == target.id:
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
        if (
            matcher["type"] == "attr_access_typed"
            and matcher.get("module") == _REGISTRY_MODULE
        ) or (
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
                        self._is_tracker_import(base, matcher["in_class_base"])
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
    named_reqs: list[tuple[str, str]] = []
    for entry in requirements:
        if not isinstance(entry, str):
            continue
        cleaned = entry.strip()
        head = _REQ_HEAD_RE.match(cleaned.split(";", 1)[0].strip())
        if head:
            named_reqs.append((cleaned, normalize_package_name(head.group(1))))
        parsed = _parse_requirement(entry)
        if parsed is not None:
            parsed_reqs.append((cleaned, parsed[0], parsed[1]))
    if not parsed_reqs and not named_reqs:
        return []

    findings: list[Finding] = []
    seen: set[tuple[str, int, str]] = set()
    for rule in manifest_rules:
        breaks_in = normalise_version(rule.breaks_in)
        raw_packages = rule.match.get("packages") if rule.match else None
        if isinstance(raw_packages, list) and raw_packages:
            banned = {
                normalize_package_name(pkg)
                for pkg in raw_packages
                if isinstance(pkg, str) and pkg.strip()
            }
            for req_text, pkg in named_reqs:
                if pkg not in banned:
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


# --------------------------------------------------------------------------- #
# YAML / Blueprint matching
# --------------------------------------------------------------------------- #

_YAML_BLOCK_SCALAR_RE = re.compile(r"[|>][+-]?\d*")
_YAML_ACTION_KEY_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<dash>-\s+)?(?P<key>action|service)\s*:\s*"
    r"(?P<q>['\"]?)(?P<val>[A-Za-z0-9_]+\.[A-Za-z0-9_]+)(?P=q)\s*$"
)
_YAML_EVENT_KEY_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:-\s+)?event_type\s*:\s*(?P<rest>.*)$"
)
_YAML_LIST_ITEM_RE = re.compile(
    r"^(?P<indent>[ \t]*)-\s+(?P<q>['\"]?)(?P<val>[A-Za-z0-9_.-]+)(?P=q)\s*$"
)
_YAML_DATA_KEY_RE = re.compile(r"^(?P<indent>[ \t]*)(?:data|data_template)\s*:\s*$")
_YAML_PARAM_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<key>[A-Za-z0-9_]+)\s*:\s*(?P<val>.*)$"
)
_YAML_TRUTHY_ONLY = frozenset({"true", "yes", "on", "null", "~", ""})
_YAML_ACTION_KEYS = frozenset(
    {
        "data",
        "data_template",
        "target",
        "metadata",
        "response_variable",
        "continue_on_error",
        "enabled",
        "alias",
    }
)


def _parse_yaml_line(line: str) -> tuple[str, bool]:
    """Strip an unquoted trailing ``#`` comment and report an unquoted block scalar header."""
    quote: str | None = None
    escaped = False
    colon_idx = -1
    code = line
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch in ("'", '"'):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            continue
        if quote is None:
            if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                code = line[:idx]
                break
            if ch == ":":
                colon_idx = idx
    code = code.rstrip()
    is_block = colon_idx >= 0 and colon_idx < len(code) and bool(
        _YAML_BLOCK_SCALAR_RE.fullmatch(code[colon_idx + 1 :].strip())
    )
    return code, is_block


def _yaml_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _unquote_yaml_scalar(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        return cleaned[1:-1].strip()
    return cleaned


def _yaml_token_matches(value: str, matcher: dict[str, Any]) -> bool:
    low = value.lower()
    tokens = matcher.get("tokens") or (
        [matcher["token"]] if matcher.get("token") else ()
    )
    if any(low == str(tok).lower() for tok in tokens):
        return True
    for raw_pat in matcher.get("token_patterns") or ():
        if re.fullmatch(str(raw_pat), low):
            return True
    return False


def match_yaml_source(
    path: str,
    source: str | bytes,
    rules: Iterable[Rule],
    stats: ScanStats | None = None,
) -> list[Finding]:
    """Run every ``yaml`` rule over one Home Assistant YAML or Blueprint file.

    Line-based with comment and block-scalar skipping so HA-specific tags
    (``!secret``, ``!include``, ``!input``) never fail to parse and multiline
    ``description: |`` blocks never trigger false positives.
    """
    yaml_rules = [
        rule
        for rule in rules
        if rule.match
        and rule.match.get("type") == "yaml"
        and _file_allowed(rule.match, path)
    ]
    if isinstance(source, bytes):
        try:
            text = source.decode("utf-8")
        except UnicodeDecodeError:
            if stats:
                stats.syntax_errors.append(f"{path}: undecodable")
            return []
    else:
        text = source

    if stats:
        stats.files_scanned += 1
    if not yaml_rules:
        return []

    action_rules = [r for r in yaml_rules if (r.match or {}).get("pattern") == "action"]
    event_rules = [r for r in yaml_rules if (r.match or {}).get("pattern") == "event_type"]
    param_rules = [r for r in yaml_rules if (r.match or {}).get("pattern") == "action_param"]

    findings: list[Finding] = []
    block_indent: int | None = None
    event_list_indent: int | None = None
    # Active action block for action_param matching:
    # (base_indent, is_list_item, action_name, data_indent, data_child_indent)
    active_action: tuple[int, bool, str, int | None, int | None] | None = None

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        # Expand tabs conservatively so indentation comparisons stay monotonic.
        expanded = raw_line.replace("\t", "  ")
        stripped = expanded.strip()
        if not stripped:
            continue
        indent = _yaml_indent(expanded)

        if block_indent is not None:
            if indent > block_indent:
                continue
            block_indent = None

        code, is_block_scalar = _parse_yaml_line(expanded)
        code_stripped = code.strip()
        if not code_stripped:
            continue

        if event_list_indent is not None:
            if indent > event_list_indent or (
                indent == event_list_indent and code_stripped.startswith("- ")
            ):
                if item_match := _YAML_LIST_ITEM_RE.match(code):
                    val = item_match.group("val")
                    for rule in event_rules:
                        if _yaml_token_matches(val, rule.match or {}):
                            findings.append(
                                Finding(
                                    rule_id=rule.id,
                                    breaks_in=rule.breaks_in,
                                    file=path,
                                    line=line_no,
                                    confidence=rule.confidence,
                                    symbol=val,
                                )
                            )
                continue
            event_list_indent = None

        # Close active action block once we step back out to the same or outer level.
        if active_action is not None:
            base_indent, is_list_item, act_name, data_indent, data_child_indent = active_action
            if code_stripped.startswith("- "):
                if indent <= base_indent:
                    active_action = None
            elif indent < base_indent:
                active_action = None
            elif not is_list_item and indent == base_indent:
                key_head = code_stripped.split(":", 1)[0].strip().lower()
                if key_head not in _YAML_ACTION_KEYS:
                    active_action = None
            elif data_indent is not None and indent <= data_indent:
                active_action = (base_indent, is_list_item, act_name, None, None)

        if action_match := _YAML_ACTION_KEY_RE.match(code):
            val = action_match.group("val")
            is_list = bool(action_match.group("dash"))
            base_indent = indent + (len(action_match.group("dash") or "") if is_list else 0)
            active_action = (indent if is_list else base_indent, is_list, val.lower(), None, None)
            for rule in action_rules:
                if _yaml_token_matches(val, rule.match or {}):
                    findings.append(
                        Finding(
                            rule_id=rule.id,
                            breaks_in=rule.breaks_in,
                            file=path,
                            line=line_no,
                            confidence=rule.confidence,
                            symbol=val,
                        )
                    )
        elif event_rules and (event_match := _YAML_EVENT_KEY_RE.match(code)):
            rest = event_match.group("rest").strip()
            if not rest:
                event_list_indent = indent
            else:
                val = _unquote_yaml_scalar(rest)
                for rule in event_rules:
                    if _yaml_token_matches(val, rule.match or {}):
                        findings.append(
                            Finding(
                                rule_id=rule.id,
                                breaks_in=rule.breaks_in,
                                file=path,
                                line=line_no,
                                confidence=rule.confidence,
                                symbol=val,
                            )
                        )
        elif param_rules and active_action is not None:
            base_indent, is_list_item, act_name, data_indent, data_child_indent = active_action
            if _YAML_DATA_KEY_RE.match(code) and indent >= base_indent:
                active_action = (base_indent, is_list_item, act_name, indent, None)
            elif data_indent is not None and indent > data_indent:
                if param_match := _YAML_PARAM_RE.match(code):
                    if data_child_indent is None:
                        data_child_indent = indent
                        active_action = (base_indent, is_list_item, act_name, data_indent, data_child_indent)
                    if indent == data_child_indent:
                        key = param_match.group("key").lower()
                        raw_val = _unquote_yaml_scalar(param_match.group("val")).lower()
                        for rule in param_rules:
                            matcher = rule.match or {}
                            target_action = str(matcher.get("action") or "").lower()
                            target_param = str(matcher.get("param") or "").lower()
                            allowed_values = {
                                str(v).lower()
                                for v in (matcher.get("allow_values") or _YAML_TRUTHY_ONLY)
                            }
                            if (
                                act_name == target_action
                                and key == target_param
                                and raw_val not in allowed_values
                            ):
                                findings.append(
                                    Finding(
                                        rule_id=rule.id,
                                        breaks_in=rule.breaks_in,
                                        file=path,
                                        line=line_no,
                                        confidence=rule.confidence,
                                        symbol=f"{act_name}({key})",
                                    )
                                )

        # Enter block scalar skipping only after matching key checks on this line.
        if is_block_scalar:
            block_indent = indent

    return findings


def scan_sources(
    python: Iterable[tuple[str, str | bytes]],
    javascript: Iterable[tuple[str, str]],
    rules: Iterable[Rule],
    stats: ScanStats | None = None,
    manifest_sources: Iterable[tuple[str, str]] = (),
    yaml_sources: Iterable[tuple[str, str | bytes]] = (),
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
    js_files = list(javascript)
    js_rules = rules
    if js_files and any(
        r.match
        and r.match.get("type") == "js"
        and (r.match.get("exclude_repo_any") or r.match.get("skip_if_defined"))
        for r in rules
    ):
        stripped_js = [strip_js_comments(text) for _, text in js_files]
        filtered_js_rules: list[Rule] = []
        for rule in rules:
            matcher = rule.match
            if not matcher or matcher.get("type") != "js":
                filtered_js_rules.append(rule)
                continue
            repo_ex = matcher.get("exclude_repo_any") or ()
            if repo_ex and any(_js_text_has_any(chunk, repo_ex) for chunk in stripped_js):
                continue
            if matcher.get("skip_if_defined"):
                tokens = matcher.get("tokens") or (
                    [matcher["token"]] if matcher.get("token") else []
                )
                remaining = [
                    tok
                    for tok in tokens
                    if not any(
                        _js_custom_element_defined_re(tok).search(chunk)
                        for chunk in stripped_js
                    )
                ]
                if not remaining:
                    continue
                if len(remaining) != len(tokens):
                    rule = replace(rule, match={**matcher, "tokens": remaining})
            filtered_js_rules.append(rule)
        js_rules = filtered_js_rules
    js_findings = [
        finding
        for path, text in js_files
        for finding in match_js_source(path, text, js_rules, stats)
    ]
    findings.extend(dedupe_js_findings(js_findings))
    for path, text in manifest_sources:
        findings.extend(match_manifest_source(path, text, rules, stats))
    for path, yaml_text in yaml_sources:
        findings.extend(match_yaml_source(path, yaml_text, rules, stats))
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
