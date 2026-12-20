"""Read-only household blast radius queries across Home Assistant registries."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er


def _iter_registry_values(registry: Any, attr: str) -> Iterable[Any]:
    if registry is None:
        return ()
    items = getattr(registry, attr, None)
    if items is None:
        return ()
    if hasattr(items, "values"):
        return list(items.values())
    if isinstance(items, Iterable):
        return list(items)
    return ()


def _safe_registry(getter: Any, hass: Any) -> Any:
    if not callable(getter):
        return None
    try:
        return getter(hass)
    except (AttributeError, TypeError, KeyError, RuntimeError):
        return None


def _device_entry_config_entry_ids(device_entry: Any) -> Iterable[Any]:
    """Return config entry IDs without touching deprecated ``config_entries`` on modern HA."""
    if hasattr(device_entry, "config_entry_id"):
        ce_id = getattr(device_entry, "config_entry_id", None)
        return (ce_id,) if ce_id else ()
    return getattr(device_entry, "config_entries", None) or ()


def _merge_entity_device_ids(
    device_ids: dict[str, set[Any]],
    entity_device_ids: dict[str, set[Any]],
    reg_async_get: Any,
) -> None:
    """Add entity-linked device IDs, filtering missing entries when ``async_get`` exists."""
    for domain, known_dev_ids in entity_device_ids.items():
        if callable(reg_async_get):
            for dev_id in known_dev_ids:
                try:
                    if reg_async_get(dev_id) is not None:
                        device_ids[domain].add(dev_id)
                except (AttributeError, TypeError, KeyError, RuntimeError):
                    device_ids[domain].add(dev_id)
        else:
            device_ids[domain].update(known_dev_ids)


def _collect_domain_devices(
    device_reg: Any,
    entry_to_domain: dict[str, str],
    entity_device_ids: dict[str, set[Any]],
    domain_list: list[str],
) -> dict[str, set[Any]]:
    """Resolve device IDs per domain without using deprecated DeviceRegistry APIs."""
    device_ids: dict[str, set[Any]] = {domain: set() for domain in domain_list}
    if device_reg is None:
        _merge_entity_device_ids(device_ids, entity_device_ids, None)
        return device_ids

    entries_for_ce = getattr(dr, "async_entries_for_config_entry", None)
    reg_async_get = getattr(device_reg, "async_get", None)
    if callable(entries_for_ce):
        try:
            for ce_id, domain in entry_to_domain.items():
                for device_entry in entries_for_ce(device_reg, ce_id) or ():
                    dev_key = getattr(device_entry, "id", None)
                    if dev_key is None:
                        dev_key = id(device_entry)
                    device_ids[domain].add(dev_key)
        except (AttributeError, TypeError, KeyError, RuntimeError):
            device_ids = {domain: set() for domain in domain_list}
        else:
            _merge_entity_device_ids(device_ids, entity_device_ids, reg_async_get)
            return device_ids

    if not entry_to_domain and callable(reg_async_get):
        _merge_entity_device_ids(device_ids, entity_device_ids, reg_async_get)
        return device_ids

    raw_devices = getattr(device_reg, "devices", None)
    if isinstance(raw_devices, dict):
        device_entries: Iterable[Any] = list(raw_devices.values())
    elif isinstance(raw_devices, Iterable):
        device_entries = list(raw_devices)
    else:
        device_entries = ()

    for device_entry in device_entries:
        dev_key = getattr(device_entry, "id", None)
        if dev_key is None:
            dev_key = id(device_entry)
        dev_ces = _device_entry_config_entry_ids(device_entry)
        matched_domains = {
            entry_to_domain[ce_id]
            for ce_id in dev_ces
            if ce_id in entry_to_domain
        }
        for domain, known_dev_ids in entity_device_ids.items():
            if dev_key in known_dev_ids:
                matched_domains.add(domain)
        for domain in matched_domains:
            device_ids[domain].add(dev_key)
    return device_ids


def collect_household_impact(
    hass: Any, domains: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Collect read-only entity, device, config-entry, and disabled counts per domain.

    Gracefully tolerates minimal Home Assistant stubs in unit tests where
    registries or ``hass.config_entries`` are absent or return ``None``.
    """
    domain_list = sorted({str(d) for d in domains if isinstance(d, str) and d})
    if not domain_list:
        return {}

    result: dict[str, dict[str, Any]] = {
        domain: {
            "entity_count": 0,
            "device_count": 0,
            "config_entries": 0,
            "disabled": False,
        }
        for domain in domain_list
    }
    if hass is None:
        return result

    entry_to_domain: dict[str, str] = {}
    config_entries = getattr(hass, "config_entries", None)
    async_entries = getattr(config_entries, "async_entries", None)
    if callable(async_entries):
        for domain in domain_list:
            try:
                entries = list(async_entries(domain) or ())
            except (AttributeError, TypeError, KeyError, RuntimeError):
                entries = []
            result[domain]["config_entries"] = len(entries)
            result[domain]["disabled"] = bool(entries) and all(
                getattr(entry, "disabled_by", None) is not None for entry in entries
            )
            for entry in entries:
                entry_id = getattr(entry, "entry_id", None)
                if isinstance(entry_id, str) and entry_id:
                    entry_to_domain[entry_id] = domain

    entity_reg = _safe_registry(getattr(er, "async_get", None), hass)
    entity_device_ids: dict[str, set[Any]] = {domain: set() for domain in domain_list}
    for entity_entry in _iter_registry_values(entity_reg, "entities"):
        platform = getattr(entity_entry, "platform", None)
        ce_id = getattr(entity_entry, "config_entry_id", None)
        matched_domain = (
            platform if platform in result else entry_to_domain.get(ce_id)
        )
        if matched_domain is None:
            continue
        result[matched_domain]["entity_count"] += 1
        device_id = getattr(entity_entry, "device_id", None)
        if device_id is not None:
            entity_device_ids[matched_domain].add(device_id)

    device_reg = _safe_registry(getattr(dr, "async_get", None), hass)
    device_ids = _collect_domain_devices(
        device_reg, entry_to_domain, entity_device_ids, domain_list
    )

    for domain in domain_list:
        result[domain]["device_count"] = len(device_ids[domain])

    return result
