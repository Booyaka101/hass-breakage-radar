#!/usr/bin/env python3
"""Extract breakage rules straight out of the Home Assistant core source tree.

Downloads ``https://codeload.github.com/home-assistant/core/tar.gz/refs/heads/dev``,
AST-walks every ``homeassistant/**/*.py`` *inside the tarball* (nothing is
extracted to disk) and collects every call that passes a **string literal** to
``breaks_in_ha_version``.

The ground truth for the signature is ``homeassistant/helpers/frame.py``::

    def report_usage(
        what: str,
        *,
        breaks_in_ha_version: str | None = None,
        core_behavior: ReportBehavior = ReportBehavior.ERROR,
        core_integration_behavior: ReportBehavior = ReportBehavior.LOG,
        custom_integration_behavior: ReportBehavior = ReportBehavior.LOG,
        ...
    ) -> None:

``custom_integration_behavior`` defaults to ``LOG`` -- a custom integration that
trips one of these gets a line in ``home-assistant.log`` and nothing else. That
is precisely why this project exists.

Writes ``data/rules.json``.

Usage::

    python tools/extract_rules.py [--ref dev] [--offline] [--output data/rules.json]
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import re
import sys
import tarfile
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

if __package__ in (None, ""):  # allow `python tools/extract_rules.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.common import (  # noqa: E402
    CACHE_DIR,
    DATA_DIR,
    LOGGER,
    download_to,
    read_json,
    setup_logging,
    utc_now_iso,
    write_json,
)
from tools.release import resolve_latest_release  # noqa: E402
from tools.rules_engine import (  # noqa: E402
    VERSION_RE,
    Rule,
    base_names,
    build_import_map,
    decorated_as_property,
    is_future,
    is_pending,
    normalise_version,
    normalize_package_name,
    parse_pep440_version,
    parse_version,
    resolve_imported_name,
)

CORE_TARBALL = "https://codeload.github.com/home-assistant/core/tar.gz/refs/heads/{ref}"

#: Callables whose ``breaks_in_ha_version`` describes a *developer API* change.
API_DEPRECATION_CALLS = frozenset(
    {
        "report_usage",
        "report",  # the pre-2025 name, still present in older branches
        "deprecated_function",
        "deprecated_class",
        "deprecated_substitute",
        "deprecated_hass_argument",
    }
)

#: Callables whose ``breaks_in_ha_version`` describes a *user configuration*
#: repair issue. They are recorded for the board but are never matchable in
#: third-party source, because the trigger is runtime config, not code.
ISSUE_CALLS = frozenset(
    {
        "async_create_issue",
        "create_issue",
        "DeprecatedInfo",
        "EntityDomainReplacementStrategy",
    }
)

#: Core's *other* removal mechanism. A module declares
#: ``_DEPRECATED_<Name> = DeprecatedAlias(replacement, "new.path", "2027.6")``
#: and hands its ``__getattr__`` to ``check_if_deprecated_constant``, so the
#: warning fires on the import rather than on a call. No ``breaks_in_ha_version``
#: keyword is involved anywhere, which is why the ``report_usage`` pass above
#: has never seen any of it. Found by the #25 log audit.
DEPRECATED_CONSTANT_CALLS = frozenset(
    {"DeprecatedAlias", "DeprecatedConstant", "DeprecatedConstantEnum"}
)

_DEPRECATED_PREFIX = "_DEPRECATED_"
_DEPRECATION_HELPER = "homeassistant.helpers.deprecation"
_ENTITY_MEMBER_CALLS = {
    f"{_DEPRECATION_HELPER}.DeprecatedEntityProperty",
    f"{_DEPRECATION_HELPER}.DeprecatedEntityAttr",
}

#: Minimum length for a *bare* auto-derived symbol to be trusted as a matcher.
#: Short names like ``async_listen`` collide with everybody's own helpers.
#: See LESSONS 2026-07-27: a rule written from a spec is a hypothesis.
#: Bare means neither pinned to the core module that defines it (the import
#: graph then proves every match) nor scoped to the entity base class it is
#: deprecated on (see :func:`marker_scope`). Since call matchers gained their
#: module pin, that leaves a deprecated class name.
MIN_AUTO_SYMBOL_LEN = 18

#: Names that clear the length gate but are still too common to match on.
AUTO_SYMBOL_DENYLIST = frozenset(
    {
        "async_added_to_hass",
        "async_will_remove_from_hass",
        "async_update_ha_state",
        "async_write_ha_state",
    }
)

#: English the prose regexes lift where a keyword name should be. Core writes
#: "calls `async_get_or_create` with a `via_device` referencing the device
#: itself", and the regex reads the article as the keyword.
KWARG_STOPWORDS = frozenset(
    {"a", "an", "the", "one", "both", "either", "any", "its", "this", "some", "no"}
)

#: Below this, a candidate keyword has to be proved by core's own signatures.
MIN_AUTO_KWARG_LEN = 4

# `calls foo`, ``calls `foo` ``, `calls module.foo,`
_RE_CALLS = re.compile(r"\bcalls\s+`?([A-Za-z_][\w.]*)`?")
# `doesn't specify unit_class when calling async_import_statistics`
_RE_MISSING_KWARG = re.compile(
    r"doesn't specify\s+`?(\w+)`?\s+when calling\s+`?([A-Za-z_][\w.]*)`?"
)
# `calls async_handle_source_entity_changes with add_helper_config_entry_to_device`
_RE_CALL_WITH = re.compile(
    r"\bcalls\s+`?([A-Za-z_][\w.]*)`?\s+with\s+`?(\w+)`?"
)
# `calls async_get_chat_session without a context`
_RE_CALL_WITHOUT = re.compile(
    r"\bcalls\s+`?([A-Za-z_][\w.]*)`?\s+without\s+(?:an?\s+)?`?(\w+)`?"
)


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "rule"


def _tail(dotted: str) -> str:
    return dotted.rsplit(".", 1)[-1]


def _trusted(
    symbol: str,
    discarded: list[tuple[str, str]] | None = None,
    *,
    pinned: bool = False,
) -> bool:
    """Whether a symbol is distinctive enough to match on.

    A ``pinned`` symbol is matched only where the import graph proves the call
    reaches the core module that defines it (``_module_allowed`` in the
    engine), so the length gate adds nothing there and only the denylist
    applies. ``discarded`` collects ``(symbol, reason)`` for every rejection,
    so the gap the gate leaves is a published number rather than a silent one.
    A name the prose regexes lifted out of a sentence -- ``calls the
    deprecated helper`` yields ``the`` -- is not the gate doing its job and is
    not counted as it.
    """
    if "_" not in symbol and symbol.islower():
        return False
    if symbol in AUTO_SYMBOL_DENYLIST:
        reason = "denylisted"
    elif not pinned and len(symbol) < MIN_AUTO_SYMBOL_LEN:
        reason = "too_short"
    else:
        return True
    if discarded is not None:
        discarded.append((symbol, reason))
    return False


def _plausible_kwarg(
    kwarg: str,
    params: Collection[str],
    discarded: list[tuple[str, str]] | None = None,
) -> bool:
    """Whether a keyword lifted out of a sentence is really a keyword.

    ``_RE_CALL_WITH`` reads "calls X with Y" and takes Y on trust, so an
    English word in that slot became a matcher that could never fire: 1.11.0
    shipped ``async_get_or_create(a=...)`` and ``async_update_device(one=...)``,
    both matchable, both dead. A real keyword is either long enough and
    underscored to be recognisable as one, or named verbatim in the signature
    of something in the same core file -- which is what settles ``hass`` and
    ``entity`` without letting ``the`` through.
    """
    if kwarg in KWARG_STOPWORDS:
        reason = "not_a_keyword"
    elif (len(kwarg) < MIN_AUTO_KWARG_LEN or "_" not in kwarg) and kwarg not in params:
        reason = "implausible_keyword"
    else:
        return True
    if discarded is not None:
        discarded.append((kwarg, reason))
    return False


_DECORATOR_CALLS = frozenset(
    {
        "deprecated_function",
        "deprecated_class",
        "deprecated_substitute",
        "deprecated_hass_argument",
    }
)


def _message_for(
    callee: str, symbol: str, release: str, replacement: str = ""
) -> str:
    """A readable message for helpers that carry no prose of their own."""
    if callee == "deprecated_hass_argument":
        return (
            f"passes `hass` to `{symbol}`, where the leading `hass` argument is "
            f"ignored and is removed in Home Assistant {release}. Drop the "
            f"argument from the call."
        )
    if callee == "deprecated_class":
        base = (
            f"uses `{symbol}`, which is deprecated and removed in Home Assistant "
            f"{release}."
        )
        return f"{base} Use `{replacement}` instead." if replacement else base
    base = f"uses `{symbol}`, deprecated and removed in Home Assistant {release}."
    return f"{base} Use `{replacement}` instead." if replacement else base


def _logs_it_as(lead: str, what: str) -> str:
    """Our own sentence, then core's, which is what the log line will say."""
    return f"{lead} Home Assistant logs it as: {what}" if what else lead


def _missing_option_message(matcher: dict[str, Any], release: str, what: str) -> str:
    """The message for a missing key or keyword, said in the right terms.

    Core's prose calls both of these a keyword and misnames one of the
    functions, so the sentence is generated from the guard instead. See
    :func:`marker_guard`.
    """
    target = matcher["names"][0]
    if matcher["type"] == "call_missing_arg_key":
        lead = (
            f"doesn't set `{matcher['key']}` in the `{matcher['arg']}` passed to "
            f"`{target}`, which is required from Home Assistant {release}."
        )
    else:
        needed = "` and `".join(matcher.get("requires", ()))
        lead = (
            f"calls `{target}`{f' with `{needed}`' if needed else ''} but no "
            f"`{matcher['kwarg']}`, which is required from Home Assistant "
            f"{release}."
        )
    return _logs_it_as(lead, what)


def _scoped_message(symbol: str, release: str, what: str) -> str:
    """The message for a scoped rule, naming the base class as well.

    ``battery_level`` on its own identifies nothing: half the ecosystem has
    one. It is a deprecation only together with the class it is deprecated on,
    so the finding has to say both.
    """
    base, _, name = symbol.partition(".")
    lead = (
        f"defines `{name}` on a subclass of `{base}`, which is deprecated and "
        f"removed in Home Assistant {release}."
    )
    return _logs_it_as(lead, what)


def _annotation_name(annotation: ast.expr | None) -> str:
    """The bare name of a simple annotation: ``StatisticMetaData``."""
    if isinstance(annotation, ast.Name):
        return annotation.id
    if isinstance(annotation, ast.Attribute):
        return annotation.attr
    return ""


def _undefined_test(condition: ast.expr, op: type[ast.cmpop]) -> str:
    """The name in ``x is UNDEFINED`` / ``x is not UNDEFINED``, for that ``op``."""
    if not (isinstance(condition, ast.Compare) and len(condition.ops) == 1):
        return ""
    if not isinstance(condition.ops[0], op):
        return ""
    left, right = condition.left, condition.comparators[0]
    if isinstance(left, ast.Name) and _annotation_name(right) == "UNDEFINED":
        return left.id
    return ""


def marker_guard(
    guards: list[ast.expr],
    func: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> dict[str, Any] | None:
    """What the ``if`` around a "doesn't specify X" marker actually tests.

    The prose says "keyword" even where core means a key of a mapping
    argument. ``async_import_statistics`` takes its options inside
    ``metadata``, so ``unit_class=`` is not a keyword it accepts at all, and a
    keyword matcher for it fired on every caller. The guard tells the two
    apart:

    ``"unit_class" not in metadata``   a key of that parameter
    ``new_unit_class is UNDEFINED``    a real keyword, and an ``x is not
                                       UNDEFINED`` term next to it is a
                                       precondition for the check being armed

    The enclosing function is the one third-party code calls, and it is more
    reliable than the prose: core's ``mean_type`` marker inside
    ``async_add_external_statistics`` names ``async_import_statistics``.
    """
    if func is None:
        return None
    positional = [*func.args.posonlyargs, *func.args.args]
    params = {arg.arg: arg for arg in [*positional, *func.args.kwonlyargs]}

    for condition in guards:
        if not (isinstance(condition, ast.Compare) and len(condition.ops) == 1):
            continue
        key, right = condition.left, condition.comparators[0]
        if not (
            isinstance(condition.ops[0], ast.NotIn)
            and isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and isinstance(right, ast.Name)
            and right.id in params
        ):
            continue
        guard = {
            "kind": "arg_key",
            "key": key.value,
            "arg": right.id,
            "target": func.name,
            "constructor": _annotation_name(params[right.id].annotation),
        }
        index = next(
            (i for i, arg in enumerate(positional) if arg.arg == right.id), None
        )
        if index is not None:
            guard["arg_index"] = index
        return guard

    missing = [
        name
        for condition in guards
        if (name := _undefined_test(condition, ast.Is)) in params
    ]
    if not missing:
        return None
    return {
        "kind": "kwarg",
        "kwarg": missing[0],
        "requires": sorted(
            {
                name
                for condition in guards
                if (name := _undefined_test(condition, ast.IsNot)) in params
            }
        ),
        "target": func.name,
    }


def _call_matcher(symbol: str, module: str) -> dict[str, Any]:
    matcher: dict[str, Any] = {"type": "call", "names": [symbol]}
    if module:
        matcher["modules"] = [module]
    return matcher


def _literal(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _what_text(node: ast.Call) -> str:
    """Best-effort text of the first positional argument, f-strings included.

    Rejects bare ``ast.Name`` variables (e.g. ``report_usage(what, ...)`` inside
    internal core wrapper helpers) so they never turn into bogus prose rules.
    """
    if not node.args:
        return ""
    first = node.args[0]
    if isinstance(first, ast.Name):
        return ""
    literal = _literal(first)
    if literal is not None:
        return literal
    if isinstance(first, ast.JoinedStr):
        # Render `{expr}` placeholders as a readable marker.
        parts: list[str] = []
        for value in first.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{...}")
        return "".join(parts)
    try:
        return ast.unparse(first)
    except Exception:  # pragma: no cover - unparse is total in 3.12
        return ""


def _decorator_replacement(callee: str, node: ast.Call) -> str:
    """Replacement symbol or path passed as arg 0 to a deprecation decorator."""
    if callee not in ("deprecated_function", "deprecated_class", "deprecated_substitute"):
        return ""
    if node.args:
        return _literal(node.args[0]) or ""
    for keyword in node.keywords:
        if keyword.arg in ("replacement", "substitute_name"):
            return _literal(keyword.value) or ""
    return ""


def _written_name(expr: ast.expr | None) -> str:
    """The name an argument writes down, empty when it is built at runtime.

    A variable unparses to its own name and an f-string to a prefix plus the
    marker for what it interpolates, and neither is a name the frontend or
    core's strings file would show.
    """
    literal = _literal(expr) if expr is not None else None
    return literal if isinstance(literal, str) else ""


def _platform_name(expr: ast.expr | None) -> str:
    """The platform an argument names, written down or as core spells it.

    Every one of these calls in core names the platform in an identifier
    rather than a string, as ``Platform.SIREN`` or as ``SIREN_DOMAIN``, and
    both say the domain in the name itself.
    """
    written = _written_name(expr)
    if written:
        return written
    if (
        isinstance(expr, ast.Attribute)
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "Platform"
    ):
        return expr.attr.lower()
    if isinstance(expr, ast.Name) and expr.id.endswith("_DOMAIN"):
        return expr.id[: -len("_DOMAIN")].lower()
    return ""


def _issue_key(callee: str, node: ast.Call) -> str:
    """The label a repair issue is known by, or what it moves entities to.

    ``async_create_issue`` takes ``hass`` first, so the first argument says
    nothing about the issue; the translation key is what the frontend shows
    and what core's strings file calls it.
    """
    by_name = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
    if callee == "DeprecatedInfo":
        return _platform_name(by_name.get("new_platform"))
    if callee == "EntityDomainReplacementStrategy":
        return _platform_name(node.args[0] if node.args else None)
    # async_create_issue(hass, domain, issue_id, ...) last.
    written = [by_name.get("translation_key"), by_name.get("issue_id")]
    written.append(node.args[2] if len(node.args) >= 3 else None)
    return next((name for name in map(_written_name, written) if name), "")


def _component_of(path: str) -> str:
    """The integration a core file belongs to, empty for helpers and core."""
    _, marker, rest = path.partition("homeassistant/components/")
    return rest.split("/", 1)[0] if marker else ""


def _enclosing_name(chain: list[str]) -> str:
    return ".".join(chain)


def _is_entity_class(name: str, bases: Iterable[str]) -> bool:
    """Whether a core class is one integrations are meant to subclass.

    Home Assistant names every entity base class ``<Domain>Entity``, and
    measuring the 26 classes on dev that carry a marker, the name agrees with
    real inheritance on 23. It is the better test on the other three:
    ``BluesoundPlayer`` and ``HueLight`` do derive from an entity class, but
    they are core's own integrations, so a rule scoped to either could never
    match anything. The distinction matters because an ``attr`` matcher fires
    on a *subclass* defining the name, which is the breakage for
    ``StateVacuumEntity`` and noise for ``ConfigFlow``, ``DeviceRegistry`` or
    ``TemperatureConverter``. A private class is core-internal by declaration.
    """
    if name.startswith("_"):
        return False
    return name.endswith("Entity") or any(base.endswith("Entity") for base in bases)


def _reported_symbols(node: ast.ClassDef, method: str) -> list[str]:
    """Attribute names a private reporter method is called with in its class.

    Core's vacuum battery deprecation names nothing at the marker itself: the
    warning lives in ``_report_deprecated_battery_properties(property)`` and
    the attributes reach it as string literals from ``__init_subclass__``.
    """
    found: list[str] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Call) or not child.args:
            continue
        func = child.func
        if not isinstance(func, ast.Attribute) or func.attr != method:
            continue
        literal = _literal(child.args[0])
        if literal and literal not in found:
            found.append(literal)
    return found


def marker_scope(
    chain: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef],
) -> dict[str, Any] | None:
    """The entity base class a marker sits in, and the attributes it names.

    ``chain`` is the marker's enclosing definitions, outermost first. Returns
    ``None`` unless the marker sits on a property, or on a private reporter
    called with attribute names, inside a Home Assistant entity base class --
    the only shape where "a subclass defines this name" is the breakage.
    """
    index = max(
        (i for i, node in enumerate(chain) if isinstance(node, ast.ClassDef)),
        default=-1,
    )
    if index < 0:
        return None
    node = chain[index]
    if not _is_entity_class(node.name, base_names(node)):
        return None
    method = chain[index + 1] if index + 1 < len(chain) else None
    if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    if decorated_as_property(method):
        symbols = [method.name]
    elif method.name.startswith("_"):
        symbols = _reported_symbols(node, method.name)
    else:
        symbols = []
    symbols = [s for s in symbols if s.isidentifier() and not s.startswith("_")]
    if not symbols:
        return None
    return {"base": node.name, "symbols": symbols}


def module_of(path: str) -> str:
    """``homeassistant/helpers/entity_registry.py`` -> the importable module."""
    stem = path[:-3] if path.endswith(".py") else path
    if stem.endswith("/__init__"):
        stem = stem[: -len("/__init__")]
    return stem.replace("/", ".")


def _build_missing_kwarg_matcher(
    target: str,
    kwarg: str,
    requires: Collection[str],
    module: str,
    params: Collection[str],
    discarded: list[tuple[str, str]] | None,
) -> dict[str, Any] | None:
    if not _trusted(target, discarded, pinned=bool(module)):
        return None
    if not _plausible_kwarg(kwarg, params, discarded):
        return None
    matcher = _call_matcher(target, module)
    matcher["type"] = "call_missing_kwarg"
    matcher["kwarg"] = kwarg
    if requires:
        matcher["requires"] = list(requires)
    return matcher


def derive_matcher(
    callee: str,
    what: str,
    enclosing: str,
    path: str = "",
    scope: dict[str, Any] | None = None,
    discarded: list[tuple[str, str]] | None = None,
    params: Collection[str] = (),
    guard: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Turn a human-readable deprecation message into a machine matcher.

    Returns ``None`` when nothing specific enough can be derived -- the rule is
    then published for information but never claims a repo is affected.

    Auto-derived ``call`` matchers are pinned to the module the deprecated
    function actually lives in. Without that, a rule for
    ``entity_registry.async_generate_entity_id`` fires on every call to the
    entirely healthy ``entity.async_generate_entity_id``, which is a real false
    positive measured on 0xAlon/dolphin during the first crawl slice.

    ``scope`` is one ``{"base", "symbol"}`` pair from :func:`marker_scope`. It
    pins the symbol to the entity base class it is deprecated on, which is what
    makes a 13-character name like ``battery_level`` safe to match: the class a
    finding names is core's, not one the author happens to share a word with.
    Scoped symbols skip :data:`MIN_AUTO_SYMBOL_LEN` for that reason; bare ones
    never do.

    ``params`` is every parameter name declared in the core file the marker
    came from. It is what :func:`_plausible_kwarg` checks a short keyword
    against.

    ``guard`` is :func:`marker_guard` on the ``if`` the marker sits under. A
    "doesn't specify X" marker is derived from that rather than from its own
    prose, which does not distinguish a keyword from a mapping key.
    """
    if scope:
        return {
            "type": "attr",
            "names": [scope["symbol"]],
            "in_class_base": [scope["base"]],
        }

    module = module_of(path) if path else ""
    if callee in (
        "deprecated_hass_argument",
        "deprecated_function",
        "deprecated_substitute",
    ):
        # The *decorated* function is the deprecated one; the argument is the
        # replacement. `enclosing` is e.g. "FlowHandler.show_advanced_options",
        # and a method is pinned to its class so that
        # ``TemperatureConverter.convert_interval(...)`` resolves to it.
        owner, _, symbol = enclosing.rpartition(".")
        if module and owner:
            module = f"{module}.{owner}"
        if symbol and _trusted(symbol, discarded, pinned=bool(module)):
            matcher = _call_matcher(symbol, module)
            if callee == "deprecated_hass_argument":
                # Only the leading `hass` argument is deprecated, not the function.
                matcher["type"] = "call_hass_argument"
            return matcher
        return None

    if callee == "deprecated_class":
        symbol = _tail(enclosing)
        if symbol and _trusted(symbol, discarded, pinned=bool(module)):
            # A deprecated class shows up in third-party code either as a base
            # class or as a constructor call.
            matcher = {"type": "classbase", "bases": [symbol]}
            if module:
                matcher["modules"] = [module]
            return matcher
        return None

    if callee not in ("report_usage", "report"):
        return None

    match = _RE_MISSING_KWARG.search(what)
    if match:
        if guard is None:
            # Without the guard there is no telling a keyword from a mapping
            # key, and guessing keyword was the whole false positive.
            if discarded is not None:
                discarded.append((_tail(match.group(2)), "unreadable_guard"))
            return None
        target = guard["target"]
        if guard["kind"] == "arg_key":
            if not _trusted(target, discarded, pinned=bool(module)):
                return None
            matcher = _call_matcher(target, module)
            matcher["type"] = "call_missing_arg_key"
            matcher["key"] = guard["key"]
            matcher["arg"] = guard["arg"]
            if "arg_index" in guard:
                matcher["arg_index"] = guard["arg_index"]
            if guard["constructor"]:
                matcher["constructors"] = [guard["constructor"]]
            return matcher
        return _build_missing_kwarg_matcher(
            target, guard["kwarg"], guard["requires"], module, params, discarded
        )

    match = _RE_CALL_WITHOUT.search(what)
    if match:
        target, kwarg = _tail(match.group(1)), match.group(2)
        requires: Collection[str] = ()
        if guard is not None and guard["kind"] == "kwarg":
            target = guard["target"]
            kwarg = guard["kwarg"]
            requires = guard["requires"]
        return _build_missing_kwarg_matcher(
            target, kwarg, requires, module, params, discarded
        )

    match = _RE_CALL_WITH.search(what)
    if match:
        target, kwarg = _tail(match.group(1)), match.group(2)
        if _trusted(target, discarded, pinned=bool(module)) and _plausible_kwarg(
            kwarg, params, discarded
        ):
            matcher = _call_matcher(target, module)
            matcher["type"] = "call_kwarg"
            matcher["kwargs"] = [kwarg]
            return matcher
        return None

    match = _RE_CALLS.search(what)
    if match:
        target = _tail(match.group(1))
        if _trusted(target, discarded, pinned=bool(module)):
            return _call_matcher(target, module)
        return None

    return None


def _kind_for(callee: str, matcher: dict[str, Any] | None) -> str:
    if callee in ISSUE_CALLS:
        return "issue"
    if matcher is None:
        return "prose"
    return {
        "classbase": "classbase",
        "call": "call",
        "call_kwarg": "call",
        "call_missing_kwarg": "call",
        "call_missing_arg_key": "call",
        "call_hass_argument": "call",
        "attr": "attr",
        "attr_access": "attr",
        "import": "import",
        "import_from": "import",
        "moduledef": "moduledef",
    }.get(matcher["type"], "call")


def _symbol_for(callee: str, what: str, enclosing: str, matcher) -> str:
    if matcher and matcher.get("in_class_base"):
        return f"{matcher['in_class_base'][0]}.{matcher['names'][0]}"
    if callee in _DECORATOR_CALLS:
        return enclosing or what
    if matcher:
        names = matcher.get("names") or matcher.get("bases") or []
        if names:
            base = names[0]
            kwargs = matcher.get("kwargs") or (
                [matcher["kwarg"]] if matcher.get("kwarg") else []
            )
            if matcher["type"] == "call_kwarg" and kwargs:
                return f"{base}({kwargs[0]}=...)"
            if matcher["type"] == "call_missing_kwarg" and kwargs:
                return f"{base}(missing {kwargs[0]})"
            if matcher["type"] == "call_missing_arg_key":
                return f"{base}({matcher['arg']} without {matcher['key']})"
            if matcher["type"] == "call_hass_argument":
                return f"{base}(hass, ...)"
            return base
    return (what[:80] + "...") if len(what) > 80 else what


_CONSTRAINT_PIN_RE = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*==\s*([^\s,;<>=!~]+)$"
)


def extract_package_constraints(
    path: str, source: bytes, *, core_version: str = ""
) -> list[dict[str, Any]]:
    """Parse ``homeassistant/package_constraints.txt`` into one raw rule record."""
    parts = PurePosixPath(path.replace("\\", "/")).parts
    if parts[-2:] != ("homeassistant", "package_constraints.txt"):
        return []
    text = source.decode("utf-8", "replace")
    joined_lines: list[str] = []
    pending = ""
    for raw_line in text.splitlines():
        stripped = raw_line.rstrip()
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        joined_lines.append(pending + raw_line)
        pending = ""
    if pending:
        joined_lines.append(pending)

    constraints: dict[str, str] = {}
    for raw_line in joined_lines:
        line = re.split(r"(?:^|\s)#", raw_line, maxsplit=1)[0].strip()
        if not line or line.startswith("-") or ";" in line or "@" in line or "://" in line:
            continue
        match = _CONSTRAINT_PIN_RE.match(line)
        if not match:
            continue
        pkg, ver = match.group(1), match.group(2).strip()
        if parse_pep440_version(ver) is None:
            continue
        constraints[normalize_package_name(pkg)] = ver

    if not constraints:
        return []
    return [
        {
            "callee": "package_constraints",
            "version": core_version,
            "constraints": dict(sorted(constraints.items())),
            "symbol": "package_constraints.txt",
            "what": "",
            "enclosing": "",
            "path": "homeassistant/package_constraints.txt",
            "line": 1,
        }
    ]


def iter_core_python(tarball: Path) -> Iterator[tuple[str, bytes]]:
    """Yield ``(path_relative_to_repo_root, source_bytes)`` for core .py files."""
    with tarfile.open(tarball, "r:gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            _, _, relative = member.name.partition("/")
            if not relative.startswith("homeassistant/") or not relative.endswith(".py"):
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            yield relative, handle.read()


def core_version(tarball: Path) -> str:
    """Read MAJOR/MINOR_VERSION out of ``homeassistant/const.py``."""
    with tarfile.open(tarball, "r:gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            _, _, relative = member.name.partition("/")
            if relative != "homeassistant/const.py":
                continue
            handle = archive.extractfile(member)
            if handle is None:
                break
            text = handle.read().decode("utf-8", "replace")
            major = re.search(r"^MAJOR_VERSION:?[^=]*=\s*(\d+)", text, re.M)
            minor = re.search(r"^MINOR_VERSION:?[^=]*=\s*(\d+)", text, re.M)
            if major and minor:
                return f"{major.group(1)}.{minor.group(1)}"
            break
    raise RuntimeError("could not determine core version from homeassistant/const.py")


def _parameter_names(tree: ast.Module) -> set[str]:
    """Every parameter name declared anywhere in one core file."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            names.update(
                arg.arg
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]
            )
            names.update(arg.arg for arg in (args.vararg, args.kwarg) if arg)
    return names


def _parent_map(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _parse_if_interesting(
    path: str, source: bytes, marker: bytes, unparsed: list[str] | None
) -> ast.Module | None:
    """Parse a core file that contains ``marker``, or record why not.

    Home Assistant's ``dev`` branch tracks the newest CPython syntax, so an
    older interpreter cannot parse every core file (2026.9 dev uses PEP 758
    unparenthesized ``except A, B:``, which needs Python 3.14). Rather than
    pretend, every unparseable file is recorded and reported in ``rules.json``.
    Both extraction passes look at the same files, so a file that fails for
    both is recorded once.
    """
    if marker not in source:
        return None
    try:
        return ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as err:
        LOGGER.warning("skipping %s: %s", path, err)
        entry = f"{path}: {err}"
        if unparsed is not None and entry not in unparsed:
            unparsed.append(entry)
        return None


def extract_from_source(
    path: str, source: bytes, unparsed: list[str] | None = None
) -> Iterator[dict[str, Any]]:
    """Yield raw call-site records from one core file."""
    tree = _parse_if_interesting(path, source, b"breaks_in_ha_version", unparsed)
    if tree is None:
        return

    parents = _parent_map(tree)
    params = _parameter_names(tree)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        callee = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if callee not in API_DEPRECATION_CALLS and callee not in ISSUE_CALLS:
            continue
        version: str | None = None
        for keyword in node.keywords:
            if keyword.arg == "breaks_in_ha_version":
                version = _literal(keyword.value)
        if not version:
            continue

        chain: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
        guards: list[ast.expr] = []
        child: ast.AST = node
        current: ast.AST | None = parents.get(node)
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                chain.append(current)
            elif isinstance(current, ast.If) and child in current.body:
                # Only the taken branch: an ``else`` says the opposite.
                guards.extend(
                    current.test.values
                    if isinstance(current.test, ast.BoolOp)
                    and isinstance(current.test.op, ast.And)
                    else [current.test]
                )
            child, current = current, parents.get(current)
        chain.reverse()
        enclosing_func = next(
            (
                frame
                for frame in reversed(chain)
                if isinstance(frame, (ast.FunctionDef, ast.AsyncFunctionDef))
            ),
            None,
        )

        what = _what_text(node) if callee in ("report_usage", "report") else ""
        scope = marker_scope(chain)
        if callee in ("report_usage", "report") and not what and scope is None:
            continue
        record = {
            "callee": callee,
            "version": version,
            "what": what,
            "replacement": _decorator_replacement(callee, node),
            "issue_key": _issue_key(callee, node) if callee in ISSUE_CALLS else "",
            "enclosing": _enclosing_name([n.name for n in chain]),
            "path": path,
            "line": node.lineno,
            "params": params,
            "guard": marker_guard(guards, enclosing_func),
        }
        if scope is None:
            yield record
            continue
        # One marker can deprecate several attributes at once, and each is its
        # own rule so a finding names the attribute the author actually wrote.
        for symbol in scope["symbols"]:
            yield {**record, "scope": {"base": scope["base"], "symbol": symbol}}


def _deprecated_constant_fields(
    callee: str, call: ast.Call
) -> tuple[str | None, str]:
    """Return ``(version, replacement)`` matching HA's deprecation NamedTuples.

    ``DeprecatedConstant(value, replacement, breaks_in_ha_version)`` and
    ``DeprecatedAlias(value, replacement, breaks_in_ha_version)`` take the
    constant's value in slot 0, which is often itself a string (such as
    ``"model"`` or ``"p/m³"``) and must never be misread as the replacement.
    ``DeprecatedConstantEnum(enum, breaks_in_ha_version)`` carries no
    replacement string.
    """
    kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
    args = call.args

    version_node = kw.get("breaks_in_ha_version")
    if version_node is None:
        if callee == "DeprecatedConstantEnum":
            version_node = args[1] if len(args) >= 2 else None
        elif len(args) >= 3:
            version_node = args[2]
        elif len(args) == 2:
            version_node = args[1]
    version = _literal(version_node)
    if not version or not VERSION_RE.match(version):
        return None, ""

    if callee == "DeprecatedConstantEnum":
        return version, ""

    replacement_node = kw.get("replacement")
    if replacement_node is None and "replacement" not in kw and len(args) >= 2:
        replacement_node = args[1]
    replacement = _literal(replacement_node) or ""
    if replacement == version:
        replacement = ""
    return version, replacement


def extract_deprecated_constants(
    path: str, source: bytes, unparsed: list[str] | None = None
) -> Iterator[dict[str, Any]]:
    """Yield one record per ``_DEPRECATED_X = DeprecatedAlias(...)`` declaration."""
    tree = _parse_if_interesting(
        path, source, _DEPRECATED_PREFIX.encode(), unparsed
    )
    if tree is None:
        return

    module = module_of(path)
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        target = next(
            (
                t.id
                for t in node.targets
                if isinstance(t, ast.Name) and t.id.startswith(_DEPRECATED_PREFIX)
            ),
            None,
        )
        if target is None:
            continue
        func = node.value.func
        callee = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if callee not in DEPRECATED_CONSTANT_CALLS:
            continue
        version, replacement = _deprecated_constant_fields(callee, node.value)
        if not version:
            LOGGER.debug("%s:%d: %s carries no release label", path, node.lineno, target)
            continue
        yield {
            "callee": callee,
            "version": version,
            "symbol": target[len(_DEPRECATED_PREFIX) :],
            "module": module,
            "replacement": replacement,
            "what": "",
            "enclosing": "",
            "path": path,
            "line": node.lineno,
        }


def extract_deprecated_entity_members(
    path: str, source: bytes, unparsed: list[str] | None = None
) -> Iterator[dict[str, Any]]:
    """Read the descriptors registered by an entity base's subclass hook."""
    tree = _parse_if_interesting(path, source, b"migrate_deprecated_entity_members", unparsed)
    if tree is None:
        return
    imports = build_import_map(tree, top_level=True)
    module = module_of(path)
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        hook = next(
            (
                stmt for stmt in reversed(cls.body)
                if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init_subclass__"
            ),
            None,
        )
        if hook is None or not _registers_entity_members(cls.name, hook, imports):
            continue
        for stmt in cls.body:
            if isinstance(stmt, ast.AnnAssign):
                target = stmt.target
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target = stmt.targets[0]
            else:
                continue
            if not isinstance(target, ast.Name) or not isinstance(stmt.value, ast.Call):
                continue
            call = stmt.value
            func = call.func.value if isinstance(call.func, ast.Subscript) else call.func
            callee = resolve_imported_name(func, imports)
            if callee not in _ENTITY_MEMBER_CALLS:
                continue
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            replacement = _literal(call.args[0] if call.args else kwargs.get("replacement"))
            version = _literal(
                call.args[1] if len(call.args) > 1 else kwargs.get("breaks_in_ha_version")
            )
            if not replacement or not replacement.isidentifier() or not version:
                continue
            yield {
                "callee": callee,
                "version": version,
                "symbol": target.id,
                "module": module,
                "base": cls.name,
                "replacement": replacement,
                "path": path,
                "line": stmt.lineno,
            }


def _registers_entity_members(
    base: str, hook: ast.FunctionDef, imports: dict[str, str]
) -> bool:
    params = hook.args.posonlyargs + hook.args.args
    if not params:
        return False
    for stmt in hook.body:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            break
        if not isinstance(stmt, ast.Expr) or not isinstance(call := stmt.value, ast.Call):
            continue
        if resolve_imported_name(call.func, imports) != f"{_DEPRECATION_HELPER}.migrate_deprecated_entity_members":
            continue
        kwargs = {kw.arg: kw.value for kw in call.keywords}
        child = call.args[0] if call.args else kwargs.get("cls")
        owner = call.args[1] if len(call.args) > 1 else kwargs.get("base")
        if isinstance(child, ast.Name) and child.id == params[0].arg:
            if isinstance(owner, ast.Name) and owner.id == base:
                return True
    return False


def _entity_package_exports(
    path: str, source: bytes, unparsed: list[str] | None = None
) -> Iterator[tuple[str, str]]:
    """Find exact direct re-exports from modules within a core platform."""
    if not path.startswith("homeassistant/components/") or path.count("/") != 3:
        return
    if not path.endswith("/__init__.py"):
        return
    tree = _parse_if_interesting(path, source, b"from ", unparsed)
    if tree is None:
        return
    module = module_of(path)
    has_deprecated_getattr = b"check_if_deprecated_constant" in source
    for name, target in build_import_map(tree, top_level=True).items():
        if name.startswith(_DEPRECATED_PREFIX) and not has_deprecated_getattr:
            continue
        if target.startswith(".") and not target.startswith(".."):
            target = f"{module}{target}"
        if target.startswith(f"{module}.") and target.count(".") > module.count(".") + 1:
            yield target, f"{module}.{name}"


def _entity_member_rule(
    record: dict[str, Any], release: str, exports: dict[str, list[str]],
) -> dict[str, Any]:
    module, base = record["module"], record["base"]
    name, replacement = record["symbol"], record["replacement"]
    canonical = f"{module}.{base}"
    bases = [canonical, *sorted(set(exports.get(canonical, ())))]
    native_names = [replacement]
    if record["callee"].endswith(".DeprecatedEntityProperty"):
        native_names.append(f"_attr_{replacement}")
    scope = module.removeprefix("homeassistant.").removeprefix("components.")
    rule_id = f"core-entity-member-{_slug(scope)}-{_slug(base)}-{_slug(name)}"
    if len(rule_id) > 90:
        rule_id = f"{rule_id[:77]}-{hashlib.sha256(rule_id.encode()).hexdigest()[:12]}"
    return {
        "id": rule_id,
        "symbol": f"{base}.{name}",
        "message": (
            f"Defines `{name}` on a subclass of `{base}`. This stops working in "
            f"Home Assistant {release}; use `{replacement}` instead."
        ),
        "match": {
            "type": "entity_member",
            "names": [name],
            "bases": bases,
            "native_names": native_names,
        },
        "confidence": "high",
        "replacement": replacement,
    }


def _package_constraints_rule(
    record: dict[str, Any], release: str
) -> dict[str, Any]:
    """Rule payload for ``homeassistant/package_constraints.txt``."""
    constraints = dict(sorted(record["constraints"].items()))
    return {
        "id": "core-package-constraints",
        "kind": "manifest",
        "symbol": "package_constraints.txt",
        "message": (
            f"Declares a Python package requirement in `manifest.json` that "
            f"conflicts with Home Assistant {release} `package_constraints.txt`."
        ),
        "confidence": "high",
        "match": {
            "type": "manifest_requirement",
            "constraints": constraints,
        },
        "replacement": "",
        "occurrences": len(constraints),
    }


def _import_rule(
    record: dict[str, Any],
    release: str,
    exports: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """The rule for one deprecated import, as ``build_rules`` wants it."""
    symbol = record["symbol"]
    module = record["module"]
    replacement = record["replacement"]
    tail = module.rsplit(".", 1)[-1]
    modules = {module}
    if exports:
        marker = f"{_DEPRECATED_PREFIX}{symbol}"
        for canonical, expected in (
            (f"{module}.{marker}", marker),
            (f"{module}.{symbol}", symbol),
        ):
            for exported in exports.get(canonical, ()):
                exp_mod, _, exp_name = exported.rpartition(".")
                if exp_mod and exp_name == expected:
                    modules.add(exp_mod)
    if not replacement:
        advice = ""
    elif (
        "." in replacement
        and replacement.split(".", 1)[0].islower()
        and replacement.rsplit(".", 1)[0] != module
    ):
        advice = f" Import it from {replacement.rsplit('.', 1)[0]} instead."
    else:
        advice = f" Use {replacement} instead."
    return {
        "id": f"core-import-{_slug(tail)}-{_slug(symbol)}"[:90],
        "symbol": symbol,
        "message": (
            f"{symbol} imported from {module} is deprecated and is removed in "
            f"Home Assistant {release}.{advice}"
        ),
        # A named import from an exact module: there is no receiver to infer
        # and nothing to confuse it with, so the length gate that protects
        # call matchers does not apply here.
        "confidence": "high",
        "match": {
            "type": "import_from",
            "modules": [module, *sorted(modules - {module})],
            "names": [symbol],
        },
        "replacement": replacement,
    }


def _issue_message(callee: str, record: dict[str, Any], release: str) -> str:
    """What the deadline on a repair issue is about.

    The call takes ``hass`` first, so without this the rule's whole message is
    the word "hass".
    """
    key = record.get("issue_key") or ""
    component = _component_of(record["path"])
    raiser = f"`{component}`" if component else "Home Assistant"
    if callee == "DeprecatedInfo":
        moved = f" to `{key}`" if key else ""
        return (
            f"{raiser} moves these entities{moved}, and the ones on the old "
            f"platform stop working in Home Assistant {release}."
        )
    if callee == "EntityDomainReplacementStrategy":
        replaced = f" `{key}`" if key else ""
        return (
            f"{raiser} replaces its{replaced} entities, and the old ones stop "
            f"working in Home Assistant {release}."
        )
    named = f"the `{key}` repair issue" if key else "a repair issue"
    return (
        f"{raiser} raises {named}, and the configuration it reports stops "
        f"working in Home Assistant {release}."
    )


def _rule_message(
    declared: dict[str, Any] | None,
    matcher: dict[str, Any] | None,
    callee: str,
    symbol: str,
    record: dict[str, Any],
    release: str,
) -> str:
    if declared:
        return declared["message"]
    if callee in ISSUE_CALLS:
        return _issue_message(callee, record, release)
    what = record["what"]
    if matcher and matcher.get("in_class_base"):
        return _scoped_message(symbol, release, what)
    if matcher and matcher["type"] in ("call_missing_arg_key", "call_missing_kwarg"):
        return _missing_option_message(matcher, release, what)
    return what or _message_for(
        callee, symbol, release, record.get("replacement") or ""
    )


def build_rules(
    records: list[dict[str, Any]],
    pending_floor: str,
    discarded: list[dict[str, Any]] | None = None,
    *,
    entity_exports: dict[str, list[str]] | None = None,
    core_version: str = "",
) -> list[dict[str, Any]]:
    """Collapse raw call sites into deduplicated, published rules.

    ``discarded`` collects every marker left unmatchable by the length gate,
    the denylist or the keyword-plausibility gate, so the size of that gap can
    be published next to the rules.
    """
    by_id: dict[str, dict[str, Any]] = {}
    # Where every repair issue that writes its name down was raised, and the
    # rules built from the calls beside those that do not.
    named_issues: set[tuple[str, str, str]] = set()
    named_issue_ids: set[str] = set()
    unnamed_issues: dict[tuple[str, str, str], list[str]] = {}

    for record in sorted(records, key=lambda r: (r["path"], r["line"])):
        callee = record["callee"]
        version = record.get("version") or (
            core_version if callee == "package_constraints" else ""
        )
        if not VERSION_RE.match(version):
            LOGGER.debug("skipping non-release version %r", version)
            continue

        release = normalise_version(version)
        imported = (
            _import_rule(record, release, entity_exports)
            if callee in DEPRECATED_CONSTANT_CALLS
            else None
        )
        member = (
            _entity_member_rule(record, release, entity_exports or {})
            if callee in _ENTITY_MEMBER_CALLS else None
        )
        pkg_constraints = (
            _package_constraints_rule(record, release)
            if callee == "package_constraints"
            else None
        )
        declared = imported or member or pkg_constraints

        if declared:
            matcher = declared["match"]
            symbol = declared["symbol"]
            kind = declared.get("kind") or ("import" if imported else "attr")
            rule_id = declared["id"]
        else:
            rejected: list[tuple[str, str]] = []
            matcher = (
                derive_matcher(
                    callee,
                    record["what"],
                    record["enclosing"],
                    record["path"],
                    record.get("scope"),
                    rejected,
                    record.get("params", ()),
                    record.get("guard"),
                )
                if callee in API_DEPRECATION_CALLS
                else None
            )
            if matcher is not None and matcher.get("type") == "classbase" and matcher.get("modules") and entity_exports:
                for base in matcher.get("bases", ()):
                    for mod in list(matcher["modules"]):
                        for exported in sorted(set(entity_exports.get(f"{mod}.{base}", ()))):
                            if exported.endswith(f".{base}"):
                                exp_mod = exported[: -len(base) - 1]
                                if exp_mod not in matcher["modules"]:
                                    matcher["modules"].append(exp_mod)
            if matcher is None and discarded is not None:
                discarded.extend(
                    {
                        "symbol": name,
                        "reason": reason,
                        "breaks_in": release,
                        "source": f"{record['path']}:{record['line']}",
                    }
                    for name, reason in rejected
                )
            symbol = _symbol_for(callee, record["what"], record["enclosing"], matcher)
            kind = _kind_for(callee, matcher)
            if callee in ISSUE_CALLS:
                # The first argument of these calls is `hass`, which is what
                # the generic symbol would otherwise be for every one of them.
                symbol = record["issue_key"] or record["enclosing"] or symbol
                # The integration belongs in the id as well: several of them
                # raise an issue from a same-named function, and one rule for
                # all of those would say the name of whichever came first.
                where = _component_of(record["path"]) or record["path"]
                # The same function, not just the same integration: two of
                # them can deprecate unrelated things in one release.
                issue_scope = (record["path"], record["enclosing"], release)
                rule_id = f"core-issue-{_slug(where)}-{_slug(symbol)}-{release}"
            else:
                issue_scope = None
                rule_id = f"core-{kind}-{_slug(symbol)}"
            rule_id = rule_id[:90]
            # After the truncation, because that is the id by_id is keyed on.
            if issue_scope and record["issue_key"]:
                named_issues.add(issue_scope)
                named_issue_ids.add(rule_id)
            elif issue_scope:
                unnamed_issues.setdefault(issue_scope, []).append(rule_id)

        existing = by_id.get(rule_id)
        if existing:
            if pkg_constraints and existing.get("match", {}).get("type") == "manifest_requirement":
                existing["match"]["constraints"].update(pkg_constraints["match"]["constraints"])
                existing["occurrences"] = len(existing["match"]["constraints"])
            else:
                existing["occurrences"] += 1
            # Keep the earliest (lowest) removal release -- that is the deadline.
            if is_future(existing["breaks_in"], release):
                existing["breaks_in"] = release
            continue

        rule = Rule(
            id=rule_id,
            kind=kind,
            symbol=symbol,
            message=_rule_message(declared, matcher, callee, symbol, record, release),
            breaks_in=release,
            source=f"homeassistant/{record['path'].split('homeassistant/', 1)[-1]}:{record['line']}"
            if record["path"].startswith("homeassistant/")
            else f"{record['path']}:{record['line']}",
            origin="core-ast",
            confidence=declared["confidence"] if declared else "medium",
            match=matcher,
            replacement=(declared["replacement"] if declared else record.get("replacement")) or None,
        )
        payload = rule.to_dict()
        payload["expired"] = not is_pending(release, pending_floor)
        payload["occurrences"] = declared.get("occurrences", 1) if declared else 1
        payload["source_url"] = (
            f"https://github.com/home-assistant/core/blob/dev/{record['path']}"
            f"#L{record['line']}"
        )
        by_id[rule_id] = payload

    # One function can raise one deadline twice, from a call that writes the
    # issue name down and from a neighbour that builds it at runtime. The
    # nameless rule is only worth a line of its own when it is the only one.
    for scope, rule_ids in unnamed_issues.items():
        if scope in named_issues:
            for rule_id in rule_ids:
                if rule_id not in named_issue_ids:
                    by_id.pop(rule_id, None)

    return sorted(
        by_id.values(), key=lambda r: (parse_version(r["breaks_in"]), r["id"])
    )


def retain_vanished(
    rules: list[dict[str, Any]],
    previous: dict[str, Any] | None,
    *,
    floor: str,
    core_version: str,
    discarded: list[dict[str, Any]],
    retained_date: str | None = None,
) -> list[dict[str, Any]]:
    """Rules this run no longer finds, kept because their removal is still ahead.

    Core deletes a deprecation shim in the release it removes the API in, so
    the marker this tool reads disappears exactly when the rule matters most:
    the API is already gone on dev, and every repository still calling it
    breaks on the release everybody is about to install. Dropping the rule
    there is the one moment the board must not go quiet, and the rule retires
    on its own once ``breaks_in`` falls behind the floor.

    Only this tool's own rules are carried: a hand-written or blog rule that
    left its source file was taken out on purpose. A marker this run refused
    is not carried either, so tightening a gate can still remove a rule.
    """
    if not previous:
        return []
    # Symbols as well as ids: a gate that changes how a rule is named would
    # otherwise publish the retired entry beside the one that replaced it.
    found = {rule["id"] for rule in rules} | {rule["symbol"] for rule in rules}
    refused = {entry["symbol"] for entry in discarded}
    gate_rejected_sources = {
        r.get("source") for r in rules if not r.get("matchable") and r.get("source")
    } | {d.get("source") for d in discarded if d.get("source")}
    stamp_date = retained_date or utc_now_iso()[:10]
    kept: list[dict[str, Any]] = []
    for rule in previous.get("rules", []):
        if rule.get("origin") != "core-ast":
            continue
        if rule["id"] in found or rule["symbol"] in found:
            continue
        if not rule.get("matchable") or not is_pending(rule["breaks_in"], floor):
            continue
        if rule.get("symbol") in refused:
            continue
        carried = dict(rule)
        reason = (
            "gate_rejected"
            if rule.get("source") and rule["source"] in gate_rejected_sources
            else "core_deleted"
        )
        carried.setdefault("retained_since", core_version)
        carried.setdefault("retained_date", stamp_date)
        carried.setdefault("retain_reason", reason)
        carried["expired"] = False
        kept.append(carried)
    return kept


def extract_from_tarball(
    tarball: Path, *, core_ver: str | None = None
) -> tuple[list[dict[str, Any]], dict[str, list[str]], list[str], dict[str, int]]:
    """Extract all deprecation records and package constraints from a core tarball."""
    resolved_core = core_ver or core_version(tarball)
    records: list[dict[str, Any]] = []
    unparsed: list[str] = []
    counts = {"files": 0, "imports": 0, "members": 0, "constraints": 0}
    entity_exports: dict[str, list[str]] = {}

    with tarfile.open(tarball, "r:gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            _, _, relative = member.name.partition("/")
            if relative == "homeassistant/package_constraints.txt":
                handle = archive.extractfile(member)
                if handle is not None:
                    found_constraints = extract_package_constraints(
                        relative, handle.read(), core_version=resolved_core
                    )
                    if found_constraints:
                        counts["constraints"] += len(found_constraints[0]["constraints"])
                        records.extend(found_constraints)
                continue
            if not relative.startswith("homeassistant/") or not relative.endswith(".py"):
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            source = handle.read()
            counts["files"] += 1
            records.extend(extract_from_source(relative, source, unparsed))
            found = list(extract_deprecated_constants(relative, source, unparsed))
            counts["imports"] += len(found)
            records.extend(found)
            found = list(extract_deprecated_entity_members(relative, source, unparsed))
            counts["members"] += len(found)
            records.extend(found)
            for canonical, exported in _entity_package_exports(relative, source, unparsed):
                entity_exports.setdefault(canonical, []).append(exported)

    return records, entity_exports, unparsed, counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ref", default="dev", help="core git ref (default: dev)")
    parser.add_argument(
        "--tarball",
        type=Path,
        default=None,
        help="use this local core tarball instead of downloading",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="fail instead of downloading if the cached tarball is missing",
    )
    parser.add_argument("--output", type=Path, default=DATA_DIR / "rules.json")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    if args.tarball:
        tarball = args.tarball
        if not tarball.exists():
            LOGGER.error("tarball %s does not exist", tarball)
            return 2
    else:
        tarball = CACHE_DIR / f"core-{args.ref}.tar.gz"
        if not tarball.exists():
            if args.offline:
                LOGGER.error("offline mode and no cached tarball at %s", tarball)
                return 2
            url = CORE_TARBALL.format(ref=args.ref)
            LOGGER.info("downloading %s", url)
            try:
                download_to(url, tarball, timeout=300)
            except Exception as err:
                LOGGER.error("could not download core source: %s", err)
                return 1
        else:
            LOGGER.info("using cached %s", tarball)

    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    try:
        current = core_version(tarball)
    except Exception as err:
        LOGGER.error("%s", err)
        return 1
    LOGGER.info("core version in tarball: %s (sha256 %s)", current, digest[:12])

    # dev runs ahead of what anybody has installed -- by two releases during
    # an RC window -- so pending-ness is measured against the newest release
    # that actually shipped, not against dev (#46).
    latest = resolve_latest_release(current, offline=args.offline)
    LOGGER.info(
        "latest released core: %s (%s); rules are pending from %s",
        latest.latest or "unknown",
        latest.source,
        latest.floor,
    )
    if latest.rc:
        LOGGER.info(
            "Home Assistant %s is in its release candidate period -- its "
            "removals land within days",
            latest.rc,
        )

    records, entity_exports, unparsed, counts = extract_from_tarball(
        tarball, core_ver=current
    )
    files = counts["files"]
    imports = counts["imports"]
    members = counts["members"]
    LOGGER.info(
        "scanned %d core files, %d deprecation call sites, %d deprecated import(s), "
        "%d deprecated entity member(s), %d package constraint(s)",
        files,
        len(records) - imports - members - (1 if counts["constraints"] else 0),
        imports,
        members,
        counts["constraints"],
    )
    if unparsed:
        LOGGER.warning(
            "%d core file(s) could not be parsed by Python %d.%d - rules defined in "
            "them are missing. Run this tool on the newest CPython.",
            len(unparsed),
            sys.version_info.major,
            sys.version_info.minor,
        )

    discarded: list[dict[str, Any]] = []
    rules = build_rules(
        records,
        latest.floor,
        discarded,
        entity_exports=entity_exports,
        core_version=current,
    )
    discarded.sort(
        key=lambda d: (parse_version(d["breaks_in"]), d["symbol"], d["source"])
    )
    pending_discarded = [d for d in discarded if is_pending(d["breaks_in"], latest.floor)]

    previous = read_json(args.output, default={}) or {}

    # Core parses on a new enough interpreter, so a file that does not is this
    # tool being behind it rather than core being broken. Writing the smaller
    # rule set over a fuller one drops every finding those rules found and moves
    # rules_hash, which sends the scanner back over the whole catalogue. Counted
    # before retention, so a file this interpreter cannot read is never mistaken
    # for core having deleted what was in it.
    if unparsed:
        derived = sum(1 for r in rules if r["matchable"] and not r["expired"])
        already = previous.get("counts", {}).get("matchable_future", 0)
        if derived < already:
            LOGGER.error(
                "%d core file(s) would not parse and this run derives %d matchable "
                "rule(s) against the %d already written; keeping those. Run this on "
                "a CPython at least as new as core's dev branch.",
                len(unparsed),
                derived,
                already,
            )
            return 2

    retained = retain_vanished(
        rules,
        previous,
        floor=latest.floor,
        core_version=current,
        discarded=discarded,
    )
    for rule in retained:
        LOGGER.warning(
            "core no longer declares %s, keeping %s which still breaks in %s",
            rule["symbol"],
            rule["id"],
            rule["breaks_in"],
        )
    if retained:
        rules = sorted(
            rules + retained, key=lambda r: (parse_version(r["breaks_in"]), r["id"])
        )

    future = [r for r in rules if not r["expired"]]
    matchable = [r for r in future if r["matchable"]]

    payload = {
        "schema": 1,
        "generated_utc": utc_now_iso(),
        "core_ref": args.ref,
        "core_version": current,
        "latest_release": latest.latest,
        "rc_release": latest.rc,
        "pending_floor": latest.floor,
        "pending_floor_source": latest.source,
        "core_tarball_sha256": digest,
        "core_source": CORE_TARBALL.format(ref=args.ref),
        "extractor_python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "counts": {
            "total": len(rules),
            "future": len(future),
            "matchable_future": len(matchable),
            "core_files_scanned": files,
            "core_files_unparsed": len(unparsed),
            # The gates' cost, stated instead of assumed: markers core does
            # announce that we refuse to match, because the bare name is too
            # common or because the keyword the prose regex lifted is not a
            # keyword. Scoping one to its entity base class takes it off here.
            "markers_discarded": len(discarded),
            "markers_discarded_pending": len(pending_discarded),
            # Rules core stopped declaring while their removal is still
            # pending. A number that is not zero is a hand-written rule
            # waiting to be written, not a failure.
            "retained": len(retained),
        },
        "unparsed_core_files": unparsed,
        "discarded_markers": discarded,
        "rules": rules,
    }

    write_json(args.output, payload)

    LOGGER.info(
        "wrote %s: %d rules (%d future, %d matchable); %d marker(s) discarded "
        "by the symbol gate, %d of them still pending",
        args.output,
        len(rules),
        len(future),
        len(matchable),
        len(discarded),
        len(pending_discarded),
    )
    for entry in pending_discarded:
        LOGGER.info(
            "  discarded %-10s %-40s %s (%s)",
            entry["breaks_in"],
            entry["symbol"],
            entry["source"],
            entry["reason"],
        )
    for rule in matchable:
        LOGGER.info("  %-10s %-58s %s", rule["breaks_in"], rule["symbol"], rule["id"])

    if not any(VERSION_RE.match(r["breaks_in"]) for r in rules):
        LOGGER.error("no rule carries a parseable breaks_in version")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
