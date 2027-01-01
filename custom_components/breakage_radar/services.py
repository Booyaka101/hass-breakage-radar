"""Home Assistant actions for managing Breakage Radar suppressions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError

from .const import (
    CONF_IGNORED_DOMAINS,
    CONF_SNOOZED_DOMAINS,
    DOMAIN,
    SNOOZE_DAYS_DEFAULT,
)
from .preview import format_coverage_summary, valid_target

SERVICE_SCAN = "scan"
SERVICE_SNOOZE = "snooze"
SERVICE_UNSNOOZE = "unsnooze"
SERVICE_IGNORE = "ignore"
SERVICE_UNIGNORE = "unignore"
SERVICE_CHECK_DOMAIN = "check_domain"

ATTR_DOMAINS = "domains"
ATTR_DOMAIN = "domain"
ATTR_DAYS = "days"
ATTR_TARGET = "target"
ATTR_TIMEOUT = "timeout"
DEFAULT_SCAN_TIMEOUT = 120


def _normalize_domains(value: Any) -> list[str]:
    """Accept a single domain string or a sequence of domain strings."""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, Iterable):
        items = list(value)
    else:
        raise vol.Invalid("domains must be a string or list of strings")
    cleaned = [item.strip() for item in items if isinstance(item, str) and item.strip()]
    return list(dict.fromkeys(cleaned))


_DOMAINS_SCHEMA = vol.Schema({vol.Required(ATTR_DOMAINS): _normalize_domains})
_SNOOZE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DOMAINS): _normalize_domains,
        vol.Optional(ATTR_DAYS, default=SNOOZE_DAYS_DEFAULT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=365)
        ),
    }
)
_CHECK_DOMAIN_SCHEMA = vol.Schema({vol.Required(ATTR_DOMAIN): str})
_SCAN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_TARGET): str,
        vol.Optional(ATTR_TIMEOUT, default=DEFAULT_SCAN_TIMEOUT): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=600)
        ),
    }
)


def _timestamp_iso(value: Any) -> str | None:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value) if isinstance(value, str) and value else None


def _build_coverage_gaps(
    preview: Mapping[str, Any],
    report: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build per-component coverage gap rows from ``preview['unchecked_details']``."""
    scan_coverage = report.get("scan_coverage") or {}
    gaps: list[dict[str, Any]] = []
    for raw_row in preview.get("unchecked_details") or ():
        if not isinstance(raw_row, Mapping):
            continue
        raw_kind = str(raw_row.get("kind") or "")
        if raw_kind in ("card", "cards"):
            kind, bucket = "card", "cards"
        elif raw_kind in ("blueprint", "blueprints"):
            kind, bucket = "blueprint", "blueprints"
        elif raw_kind in ("config", "config_yaml"):
            kind, bucket = "config", "config_yaml"
        elif raw_kind in ("integration", "integrations"):
            kind, bucket = "integration", "integrations"
        else:
            kind, bucket = raw_kind, "integrations"
        name = str(raw_row.get("name") or "")
        comp = ((scan_coverage.get(bucket) or {}).get("components") or {}).get(name)
        gap: dict[str, Any] = {
            "kind": kind,
            "name": name,
            "state": str(raw_row.get("state") or "not_checked"),
            "reason": str(raw_row.get("reason") or ""),
            "index_match": str(raw_row.get("index_match") or "none"),
        }
        if "has_local_source" in raw_row:
            gap["has_local_source"] = bool(raw_row["has_local_source"])
        if isinstance(comp, Mapping):
            for metric in (
                "files_scanned",
                "source_files",
                "skipped_minified",
                "skipped_files",
                "unparsed_files",
            ):
                val = comp.get(metric)
                if isinstance(val, int) and not isinstance(val, bool):
                    gap[metric] = val
        gaps.append(gap)
    return gaps


def build_scan_response(report: Mapping[str, Any], coordinator: Any) -> dict[str, Any]:
    """Build the structured ``scan`` service response from a completed report."""
    preview = report.get("upgrade_preview") or {}
    last_update_success = bool(getattr(coordinator, "last_update_success", True))
    status = preview.get("status", "scanning") if last_update_success else "index_unavailable"
    last_scan = preview.get("last_scan") or _timestamp_iso(getattr(coordinator, "_last_scan", None))
    last_complete_check = preview.get("last_complete_check") or _timestamp_iso(
        getattr(coordinator, "_last_complete_check", None)
    )
    return {
        "status": status,
        "target_release": str(preview.get("target_release") or ""),
        "target_blocker_count": int(preview.get("blocker_count") or 0),
        "target_blockers": list(preview.get("blockers") or ()),
        "next_step": preview.get("next_step"),
        "coverage_state": str(preview.get("coverage_state") or ""),
        "coverage_summary": format_coverage_summary(preview),
        "coverage_counts": dict(preview.get("coverage_counts") or {}),
        "coverage_gaps": _build_coverage_gaps(preview, report),
        "full_local_scan": bool(preview.get("full_local_scan", False)),
        "affected_count": int(report.get("affected_count") or 0),
        "broken_now": dict(report.get("broken_now") or {}),
        "broken_now_cards": dict(report.get("broken_now_cards") or {}),
        "imminent": dict(report.get("imminent") or {}),
        "imminent_cards": dict(report.get("imminent_cards") or {}),
        "last_scan": last_scan,
        "last_complete_check": last_complete_check,
        "last_update_success": last_update_success,
        "last_error": getattr(coordinator, "last_error", None),
    }


def build_domain_check_response(report: Mapping[str, Any], domain: str) -> dict[str, Any]:
    """Build the structured ``check_domain`` service response from a report."""
    installed_versions = report.get("installed_versions") or {}
    scan_coverage = report.get("scan_coverage") or {}
    int_components = (scan_coverage.get("integrations") or {}).get("components") or {}
    card_components = (scan_coverage.get("cards") or {}).get("components") or {}
    blueprint_components = (scan_coverage.get("blueprints") or {}).get("components") or {}
    config_components = (scan_coverage.get("config_yaml") or {}).get("components") or {}
    all_findings = [
        dict(detail)
        for detail in (report.get("details") or ())
        if isinstance(detail, Mapping) and detail.get("domain") == domain
    ]

    is_integration = (
        domain in installed_versions
        or domain in int_components
        or domain in (report.get("affected_domains") or ())
        or domain in (report.get("clean_domains") or ())
        or domain in (report.get("not_in_index") or ())
        or any(d.get("kind", "integration") == "integration" for d in all_findings)
    )
    is_card = (
        domain in card_components
        or domain in (report.get("affected_cards") or ())
        or domain in (report.get("clean_cards") or ())
        or domain in (report.get("cards_not_analysed") or ())
        or any(d.get("kind") == "card" for d in all_findings)
    )
    is_blueprint = (
        domain in blueprint_components
        or domain in (report.get("affected_blueprints") or ())
        or domain in (report.get("broken_now_blueprints") or ())
        or domain in (report.get("imminent_blueprints") or ())
        or any(d.get("kind") == "blueprint" for d in all_findings)
    )
    is_config = (
        domain in config_components
        or domain in (report.get("affected_config_yaml") or ())
        or domain in (report.get("broken_now_config_yaml") or ())
        or domain in (report.get("imminent_config_yaml") or ())
        or any(d.get("kind") == "config" for d in all_findings)
    )
    if is_blueprint and not is_integration and not is_card:
        kind = "blueprint"
    elif is_config and not is_integration and not is_card:
        kind = "config"
    elif is_card and not is_integration:
        kind = "card"
    elif is_integration:
        kind = "integration"
    else:
        kind = "unknown"
    findings = (
        [
            d
            for d in all_findings
            if d.get("kind", "integration") == kind
        ]
        if kind != "unknown"
        else all_findings
    )
    coverage_bucket = {
        "card": "cards",
        "blueprint": "blueprints",
        "config": "config_yaml",
    }.get(kind, "integrations")
    component_cov = dict(
        ((scan_coverage.get(coverage_bucket) or {}).get("components") or {}).get(domain) or {}
    )
    if kind == "card":
        reason = component_cov.get("reason") or (report.get("cards_not_analysed_reasons") or {}).get(domain)
    elif kind == "integration":
        reason = component_cov.get("reason") or (report.get("not_in_index_reasons") or {}).get(domain)
    elif kind in ("blueprint", "config"):
        reason = component_cov.get("reason")
    else:
        reason = (
            component_cov.get("reason")
            or (report.get("not_in_index_reasons") or {}).get(domain)
            or (report.get("cards_not_analysed_reasons") or {}).get(domain)
        )
    if reason:
        component_cov.setdefault("reason", reason)

    snoozed_until = (report.get("snoozed_domains") or {}).get(domain)
    status_buckets_by_kind = {
        "card": ("broken_now_cards", "imminent_cards", "affected_cards", "clean_cards", "cards_not_analysed"),
        "integration": ("broken_now", "imminent", "affected_domains", "clean_domains", "not_in_index"),
        "blueprint": ("broken_now_blueprints", "imminent_blueprints", "affected_blueprints"),
        "config": ("broken_now_config_yaml", "imminent_config_yaml", "affected_config_yaml"),
    }
    if domain in (report.get("ignored_domains") or ()):
        status = "ignored"
    elif snoozed_until:
        status = "snoozed"
    elif kind in status_buckets_by_kind:
        matched = next(
            (
                label
                for label, key in zip(
                    ("broken_now", "imminent", "affected", "clean", "unknown"),
                    status_buckets_by_kind[kind],
                    strict=False,
                )
                if domain in (report.get(key) or ())
            ),
            None,
        )
        if matched is not None:
            status = matched
        elif kind in ("blueprint", "config") and component_cov.get("status") == "clean":
            status = "clean"
        else:
            status = "unconfirmed" if findings else "unknown"
    elif findings:
        status = "unconfirmed"
    else:
        status = "not_installed"

    if kind in ("blueprint", "config"):
        avail_update = ""
    else:
        links_key = "card_links" if kind == "card" else "links"
        avail_update = (
            ((report.get(links_key) or {}).get(domain) or {}).get("available_update_version")
            or (report.get("available_updates") or {}).get(domain)
            or next((f.get("available_update_version") for f in findings if f.get("available_update_version")), "")
        )
    response: dict[str, Any] = {
        "domain": domain,
        "kind": kind,
        "status": status,
        "installed_version": str(installed_versions.get(domain, "")) if kind == "integration" else "",
        "available_update_version": str(avail_update or ""),
        "findings": findings,
        "coverage": component_cov,
    }
    if snoozed_until:
        response["snoozed_until"] = snoozed_until
    return response


def apply_suppression_options(
    options: Mapping[str, Any],
    *,
    ignore: Iterable[str] = (),
    unignore: Iterable[str] = (),
    snooze: Iterable[str] = (),
    unsnooze: Iterable[str] = (),
    snooze_days: int = SNOOZE_DAYS_DEFAULT,
    today: date | None = None,
) -> dict[str, Any]:
    """Return updated entry options after applying ignore/snooze mutations.

    Permanent ignore always supersedes snooze so a domain never appears in both.
    Expired snoozes are pruned on every update.
    """
    current_day = today or datetime.now(UTC).date()
    today_iso = current_day.isoformat()
    updated = dict(options)

    ignore_set = set(ignore)
    unignore_set = set(unignore)
    unsnooze_set = set(unsnooze)

    existing_ignored = set(updated.get(CONF_IGNORED_DOMAINS) or ())
    new_ignored_set = (existing_ignored | ignore_set) - unignore_set
    updated[CONF_IGNORED_DOMAINS] = sorted(new_ignored_set)

    existing_snoozed = {
        domain: expiry
        for domain, expiry in (updated.get(CONF_SNOOZED_DOMAINS) or {}).items()
        if isinstance(domain, str)
        and isinstance(expiry, str)
        and expiry > today_iso
        and domain not in new_ignored_set
        and domain not in unsnooze_set
    }
    if snooze:
        until = (current_day + timedelta(days=int(snooze_days))).isoformat()
        for domain in snooze:
            if domain not in new_ignored_set:
                existing_snoozed[domain] = until
    if existing_snoozed:
        updated[CONF_SNOOZED_DOMAINS] = existing_snoozed
    else:
        updated.pop(CONF_SNOOZED_DOMAINS, None)
    return updated


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register Breakage Radar actions once at integration setup time."""
    if hass.services.has_service(DOMAIN, SERVICE_SNOOZE):
        return

    def _resolve_entry() -> Any:
        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_configured",
            )
        return entries[0]

    def _resolve_entry_and_domains(call: ServiceCall) -> tuple[Any, list[str]]:
        entry = _resolve_entry()
        domains = _normalize_domains(call.data.get(ATTR_DOMAINS))
        if not domains:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="empty_domains",
            )
        return entry, domains

    async def _handle(
        call: ServiceCall,
        *,
        action: str,
    ) -> dict[str, Any] | None:
        entry, domains = _resolve_entry_and_domains(call)
        kwargs: dict[str, Any] = {action: domains}
        if action == SERVICE_SNOOZE:
            kwargs["snooze_days"] = int(call.data.get(ATTR_DAYS, SNOOZE_DAYS_DEFAULT))
        updated = apply_suppression_options(entry.options, **kwargs)
        if updated != dict(entry.options):
            hass.config_entries.async_update_entry(entry, options=updated)
        if call.return_response:
            return {
                CONF_IGNORED_DOMAINS: updated.get(CONF_IGNORED_DOMAINS, []),
                CONF_SNOOZED_DOMAINS: updated.get(CONF_SNOOZED_DOMAINS, {}),
            }
        return None

    async def handle_snooze(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_SNOOZE)

    async def handle_unsnooze(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_UNSNOOZE)

    async def handle_ignore(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_IGNORE)

    async def handle_unignore(call: ServiceCall) -> dict[str, Any] | None:
        return await _handle(call, action=SERVICE_UNIGNORE)

    async def handle_check_domain(call: ServiceCall) -> dict[str, Any]:
        entry = _resolve_entry()
        raw_domain = call.data.get(ATTR_DOMAIN)
        domain = raw_domain.strip() if isinstance(raw_domain, str) else ""
        if not domain:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="empty_domains",
            )
        coordinator = (getattr(hass, "data", None) or {}).get(DOMAIN, {}).get(entry.entry_id)
        report = getattr(coordinator, "data", None)
        if not isinstance(report, Mapping):
            return {
                "domain": domain,
                "kind": "unknown",
                "status": "scanning" if getattr(coordinator, "is_scanning", False) else "unavailable",
                "installed_version": "",
                "available_update_version": "",
                "findings": [],
                "coverage": {},
            }
        return build_domain_check_response(report, domain)

    async def handle_scan(call: ServiceCall) -> dict[str, Any] | None:
        entry = _resolve_entry()
        raw_target = call.data.get(ATTR_TARGET)
        target = raw_target.strip() if isinstance(raw_target, str) else ""
        if raw_target is not None and (not isinstance(raw_target, str) or (target and not valid_target(target))):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_target",
                translation_placeholders={"target": str(raw_target)},
            )
        coordinator = (getattr(hass, "data", None) or {}).get(DOMAIN, {}).get(entry.entry_id)
        if coordinator is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_configured",
            )
        timeout = float(call.data.get(ATTR_TIMEOUT, DEFAULT_SCAN_TIMEOUT))
        report = await coordinator.async_scan_and_wait(timeout=timeout)
        if not call.return_response:
            return None
        if target and hasattr(coordinator, "build_report_for_target"):
            report = coordinator.build_report_for_target(target)
        return build_scan_response(report, coordinator)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SNOOZE,
        handle_snooze,
        schema=_SNOOZE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UNSNOOZE,
        handle_unsnooze,
        schema=_DOMAINS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_IGNORE,
        handle_ignore,
        schema=_DOMAINS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UNIGNORE,
        handle_unignore,
        schema=_DOMAINS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CHECK_DOMAIN,
        handle_check_domain,
        schema=_CHECK_DOMAIN_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SCAN,
        handle_scan,
        schema=_SCAN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
