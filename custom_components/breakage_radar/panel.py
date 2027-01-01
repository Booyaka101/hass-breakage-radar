"""Opt-in sidebar panel registration and admin-gated WebSocket API."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, INTEGRATION_VERSION, NAME, PANEL_STATIC_URL, PANEL_URL_PATH
from .repairs import build_issue_draft

WS_GET_REPORT = "breakage_radar/get_report"
PANEL_WEBCOMPONENT_NAME = "breakage-radar-panel"
FRONTEND_JS_PATH = Path(__file__).parent / "frontend" / "breakage-radar-panel.js"
_PANEL_STATE_KEY = f"_{DOMAIN}_panel_state"


def _panel_state(hass: HomeAssistant, *, create: bool = True) -> dict[str, bool] | None:
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return {} if create else None
    if not create and _PANEL_STATE_KEY not in data:
        return None
    return data.setdefault(_PANEL_STATE_KEY, {})


def _resolve_coordinator(hass: HomeAssistant) -> tuple[str | None, Any]:
    domain_data = (getattr(hass, "data", None) or {}).get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None, None
    for entry_id, candidate in domain_data.items():
        if hasattr(candidate, "data") or hasattr(candidate, "index_url"):
            return str(entry_id), candidate
    return None, None


def _resolve_scan_button_entity_id(hass: HomeAssistant, entry_id: str | None) -> str:
    default_id = f"button.{DOMAIN}_scan_now"
    if not entry_id:
        return default_id
    registry = er.async_get(hass)
    getter = getattr(registry, "async_get_entity_id", None)
    if callable(getter):
        entity_id = getter("button", DOMAIN, f"{DOMAIN}_{entry_id}_scan_now")
        if isinstance(entity_id, str) and entity_id:
            return entity_id
    return default_id


def _build_issue_drafts(report: dict[str, Any]) -> dict[str, str]:
    """Build secret-scrubbed Markdown issue drafts keyed by ``kind:domain``."""
    details_by_component: dict[tuple[str, str], str] = {}
    for detail in report.get("details") or ():
        if not isinstance(detail, dict):
            continue
        name = detail.get("domain")
        if not isinstance(name, str) or not name:
            continue
        detail_kind = detail.get("kind")
        if detail_kind in ("blueprint", "config"):
            # Local YAML and blueprint findings do not map to an upstream HACS repo.
            continue
        kind = "card" if detail_kind == "card" else "integration"
        key = (kind, name)
        if key not in details_by_component:
            details_by_component[key] = str(detail.get("breaks_in") or "")

    targets: dict[tuple[str, str], str] = dict(details_by_component)
    for kind, list_key, broken_key, imminent_key in (
        ("integration", "affected_domains", "broken_now", "imminent"),
        ("card", "affected_cards", "broken_now_cards", "imminent_cards"),
    ):
        broken = report.get(broken_key) or {}
        imminent = report.get(imminent_key) or {}
        for name in report.get(list_key) or ():
            key = (kind, name)
            if key not in targets:
                release = broken.get(name) or (imminent.get(name) or {}).get("release") or ""
                targets[key] = str(release)

    drafts: dict[str, str] = {}
    for (kind, name), release in sorted(targets.items()):
        links_key = "card_links" if kind == "card" else "links"
        link = (report.get(links_key) or {}).get(name)
        drafts[f"{kind}:{name}"] = build_issue_draft(
            report,
            name,
            kind,
            release or "upcoming",
            link if isinstance(link, dict) else None,
        )
    return drafts


def build_ws_report_payload(
    hass: HomeAssistant, entry_id: str | None, coordinator: Any
) -> dict[str, Any]:
    """Assemble the admin-only WebSocket payload without sensor attribute truncation."""
    report = getattr(coordinator, "data", None) or {}
    preview = report.get("upgrade_preview") or {}
    last_scan = preview.get("last_scan")
    if last_scan is None:
        coord_last_scan = getattr(coordinator, "_last_scan", None)
        if hasattr(coord_last_scan, "isoformat"):
            last_scan = coord_last_scan.isoformat()
    last_complete_check = preview.get("last_complete_check")
    if last_complete_check is None:
        coord_last_complete = getattr(coordinator, "_last_complete_check", None)
        if hasattr(coord_last_complete, "isoformat"):
            last_complete_check = coord_last_complete.isoformat()
    effective_ignored = report.get("repair_ignored_domains") or ()
    correlator = getattr(coordinator, "log_correlator", None)
    runtime_activity = (
        correlator.snapshot(exclude_domains=effective_ignored)
        if correlator is not None
        else (report.get("runtime_activity") or {})
    )
    return {
        "configured": True,
        "has_report": bool(report),
        "report": report,
        "upgrade_preview": preview,
        "last_scan": last_scan,
        "last_complete_check": last_complete_check,
        "full_local_scan": bool(preview.get("full_local_scan", False)),
        "impact": report.get("impact") or {},
        "runtime_activity": runtime_activity,
        "available_updates": report.get("available_updates") or {},
        "core_update_version": report.get("core_update_version") or "",
        "issue_drafts": _build_issue_drafts(report) if report else {},
        "scan_button_entity_id": _resolve_scan_button_entity_id(hass, entry_id),
        "is_scanning": bool(getattr(coordinator, "is_scanning", False)),
        "last_update_success": bool(getattr(coordinator, "last_update_success", True)),
        "last_error": getattr(coordinator, "last_error", None),
        "scan_errors": {
            k: v
            for k, v in (getattr(coordinator, "scan_errors", None) or {}).items()
            if v
        },
        "index_url": getattr(coordinator, "index_url", ""),
    }


@websocket_api.websocket_command({vol.Required("type"): WS_GET_REPORT})
@websocket_api.require_admin
@callback
def ws_get_report(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return the full Breakage Radar report, preview, impact, and runtime activity."""
    entry_id, coordinator = _resolve_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"],
            "not_configured",
            "Breakage Radar is not configured.",
        )
        return
    connection.send_result(msg["id"], build_ws_report_payload(hass, entry_id, coordinator))


@callback
def async_register_websocket_api(hass: HomeAssistant) -> None:
    """Register the admin-gated WebSocket command once per Home Assistant instance."""
    state = _panel_state(hass, create=True)
    if state is None or state.get("ws_registered"):
        return
    register = getattr(websocket_api, "async_register_command", None)
    if callable(register):
        register(hass, ws_get_report)
        state["ws_registered"] = True


async def async_register_static_path(hass: HomeAssistant) -> None:
    """Register the static JS panel asset once per Home Assistant instance."""
    state = _panel_state(hass, create=True)
    if state is None or state.get("static_registered"):
        return
    http_comp = getattr(hass, "http", None)
    register_static = getattr(http_comp, "async_register_static_paths", None)
    if not callable(register_static):
        return
    result = register_static(
        [StaticPathConfig(PANEL_STATIC_URL, str(FRONTEND_JS_PATH), False)]
    )
    if inspect.isawaitable(result):
        await result
    state["static_registered"] = True


async def async_sync_sidebar_panel(hass: HomeAssistant, *, enabled: bool) -> None:
    """Register or remove the opt-in sidebar panel cleanly."""
    if enabled:
        state = _panel_state(hass, create=True)
        await async_register_static_path(hass)
        if state is None or state.get("panel_registered"):
            return
        register_panel = getattr(panel_custom, "async_register_panel", None)
        if not callable(register_panel):
            return
        result = register_panel(
            hass,
            webcomponent_name=PANEL_WEBCOMPONENT_NAME,
            frontend_url_path=PANEL_URL_PATH,
            sidebar_title=NAME,
            sidebar_icon="mdi:radar",
            module_url=f"{PANEL_STATIC_URL}?v={INTEGRATION_VERSION}",
            require_admin=True,
        )
        if inspect.isawaitable(result):
            await result
        state["panel_registered"] = True
        return

    state = _panel_state(hass, create=False)
    if not state or not state.get("panel_registered"):
        return
    remove_panel = getattr(frontend, "async_remove_panel", None)
    if callable(remove_panel):
        try:
            result = remove_panel(hass, PANEL_URL_PATH)
            if inspect.isawaitable(result):
                await result
        except (KeyError, ValueError):
            pass
    state["panel_registered"] = False
