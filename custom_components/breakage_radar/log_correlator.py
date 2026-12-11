"""Lightweight in-memory correlation for runtime ``system_log_event`` warnings."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from homeassistant.core import callback

from .rules_engine import parse_version

EVENT_SYSTEM_LOG = "system_log_event"
MAX_TRACKED_DOMAINS = 500
MAX_RELEASES_PER_DOMAIN = 20

_RELEASE_RE = re.compile(r"\b(20[0-9]{2}\.(?:[1-9]|1[0-2]))(?:\.[0-9]+)?\b")
_CUSTOM_COMPONENT_DOT_RE = re.compile(r"\bcustom_components\.([a-zA-Z0-9_]+)\b")
_CUSTOM_COMPONENT_PATH_RE = re.compile(r"\bcustom_components[/\\]([a-zA-Z0-9_]+)\b")
_FRAME_INTEGRATION_RE = re.compile(
    r"custom integration ['\"]([a-zA-Z0-9_]+)['\"]", re.IGNORECASE
)
_DEPRECATION_SIGNAL_RE = re.compile(
    r"\b(?:deprecate[ds]?|deprecation|will stop working|will be removed|"
    r"breaks in|breaks_in_ha_version|report_usage)\b",
    re.IGNORECASE,
)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Iterable) and not isinstance(value, (bytes, Mapping)):
        return " ".join(str(part) for part in value if part is not None)
    return str(value)


def _event_timestamp(event: Any, data: Mapping[str, Any]) -> str:
    time_fired = getattr(event, "time_fired", None)
    if isinstance(time_fired, datetime):
        dt = time_fired if time_fired.tzinfo else time_fired.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()

    raw_ts = data.get("timestamp")
    if isinstance(raw_ts, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw_ts), tz=UTC).isoformat()
        except (OSError, OverflowError, ValueError):
            pass
    elif isinstance(raw_ts, str) and raw_ts.strip():
        return raw_ts.strip()

    return datetime.now(UTC).isoformat()


def _extract_releases(data: Mapping[str, Any], text: str) -> list[str]:
    found: set[str] = set()
    if explicit := data.get("breaks_in_ha_version"):
        for match in _RELEASE_RE.findall(str(explicit)):
            found.add(match)
    for match in _RELEASE_RE.findall(text):
        found.add(match)
    return sorted(found, key=parse_version)


class RuntimeLogCorrelator:
    """Tracks per-domain deprecation activity from ``system_log_event`` without storing log text."""

    def __init__(self, known_domains: Iterable[str] = ()) -> None:
        self._activity: dict[str, dict[str, Any]] = {}
        self._known_domains: set[str] = set()
        self._known_pattern: re.Pattern[str] | None = None
        self.set_known_domains(known_domains)

    def set_known_domains(self, domains: Iterable[str]) -> None:
        """Update known custom integration domains used as a fallback matcher."""
        cleaned = {str(d) for d in domains if isinstance(d, str) and d}
        if cleaned == self._known_domains:
            return
        self._known_domains = cleaned
        if cleaned:
            alternation = "|".join(re.escape(d) for d in sorted(cleaned, key=len, reverse=True))
            self._known_pattern = re.compile(rf"\b({alternation})\b")
        else:
            self._known_pattern = None

    def _match_domains(
        self,
        data: Mapping[str, Any],
        logger_name: str,
        source_text: str,
        message_text: str,
        exc_text: str,
    ) -> set[str]:
        matched: set[str] = set()
        combined = " ".join(part for part in (logger_name, source_text, message_text, exc_text) if part)

        for match in _CUSTOM_COMPONENT_DOT_RE.findall(combined):
            matched.add(match)
        for match in _CUSTOM_COMPONENT_PATH_RE.findall(combined):
            matched.add(match)
        for match in _FRAME_INTEGRATION_RE.findall(message_text):
            matched.add(match)

        explicit_domain = data.get("domain")
        if isinstance(explicit_domain, str) and explicit_domain.strip():
            matched.add(explicit_domain.strip())

        if not matched and self._known_pattern is not None:
            for match in self._known_pattern.findall(combined):
                matched.add(match)

        return matched

    def handle_event(self, event: Any) -> bool:
        """Inspect one ``system_log_event`` and record counts/timestamps/releases only."""
        data = event.get("data", event) if isinstance(event, Mapping) else getattr(event, "data", None)
        if not isinstance(data, Mapping):
            return False

        logger_name = str(data.get("name") or "")
        message_text = _as_text(data.get("message"))
        source_text = _as_text(data.get("source"))
        exc_text = _as_text(data.get("exception"))
        combined = " ".join(part for part in (logger_name, message_text, exc_text) if part)

        is_deprecation = (
            "homeassistant.helpers.frame" in logger_name.lower()
            or bool(data.get("breaks_in_ha_version"))
            or bool(_DEPRECATION_SIGNAL_RE.search(combined))
        )
        if not is_deprecation:
            return False

        domains = self._match_domains(data, logger_name, source_text, message_text, exc_text)
        if not domains:
            return False

        last_seen = _event_timestamp(event, data)
        releases = _extract_releases(data, f"{message_text} {exc_text}")

        for domain in sorted(domains):
            entry = self._activity.get(domain)
            if entry is None:
                if len(self._activity) >= MAX_TRACKED_DOMAINS:
                    continue
                self._activity[domain] = {
                    "count": 1,
                    "last_seen": last_seen,
                    "releases": releases[:MAX_RELEASES_PER_DOMAIN],
                }
            else:
                entry["count"] += 1
                if last_seen > entry["last_seen"]:
                    entry["last_seen"] = last_seen
                merged = sorted(set(entry["releases"]) | set(releases), key=parse_version)
                entry["releases"] = merged[:MAX_RELEASES_PER_DOMAIN]

        return True

    def snapshot(self, *, exclude_domains: Collection[str] = ()) -> dict[str, dict[str, Any]]:
        """Return a JSON-safe copy of tracked domain activity."""
        excluded = set(exclude_domains)
        return {
            domain: {
                "count": int(entry["count"]),
                "last_seen": str(entry["last_seen"]),
                "releases": list(entry["releases"]),
            }
            for domain, entry in sorted(self._activity.items())
            if domain not in excluded
        }

    def async_subscribe(self, hass: Any) -> Callable[[], None] | None:
        """Subscribe to ``system_log_event`` on ``hass.bus`` if available."""
        bus = getattr(hass, "bus", None)
        async_listen = getattr(bus, "async_listen", None)
        if not callable(async_listen):
            return None

        @callback
        def _on_system_log_event(event: Any) -> None:
            self.handle_event(event)

        return async_listen(EVENT_SYSTEM_LOG, _on_system_log_event)
