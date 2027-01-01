"""Fetches the published breakage index and matches it against this system."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import aiohttp
from homeassistant import const as ha_const
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .comparison import compare, fresh_scan, snapshot, valid_baseline
from .const import (
    ALERT_WINDOW_DAYS,
    DEFAULT_MAX_FILE_SIZE_MB,
    DOMAIN,
    FETCH_TIMEOUT,
    INDEX_URL,
    REPORT_WINDOW_DAYS,
    UPDATE_INTERVAL,
)
from .discovery import discover_cards, discover_installed, read_installed_repositories
from .impact import _iter_registry_values, collect_household_impact
from .log_correlator import RuntimeLogCorrelator
from .preview import build_preview, next_stable, unchecked_components
from .remote_cards import (
    async_fetch_card_archive,
    async_fetch_release_asset_hashes,
    candidate_card_refs,
)
from .report import build_report, validate_index
from .scanner import (
    rules_fingerprint,
    scan_cards,
    scan_installed,
    scan_remote_card_tarball,
    scan_yaml_files,
)

_LOGGER = logging.getLogger(__name__)


def baseline_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.scan_baseline", private=True, atomic_writes=True)


def scan_cache_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Persistent store for local scan results keyed by file metadata and rules."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.scan_cache", private=True, atomic_writes=True)


def _to_tuple(value: Any) -> Any:
    """Restore nested tuple signatures after JSON deserialization."""
    if isinstance(value, list):
        return tuple(_to_tuple(item) for item in value)
    return value


def _to_json_value(value: Any) -> Any:
    """Convert nested tuples into JSON-serializable lists."""
    if isinstance(value, tuple):
        return [_to_json_value(item) for item in value]
    if isinstance(value, list):
        return [_to_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _to_json_value(v) for k, v in value.items()}
    return value


def _norm_card_version(value: Any) -> str:
    return str(value or "").strip().lstrip("vV")


def _norm_hash_dict(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(k).lower(): str(v).lower()
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and v
    }


def _index_card_hashes_for_repo(
    index: Mapping[str, Any] | None,
    full_name: str,
    local_version: str,
    installed_commit: str = "",
) -> dict[str, str]:
    if not isinstance(index, Mapping) or not full_name:
        return {}
    raw = index.get("card_hashes")
    if not isinstance(raw, Mapping):
        return {}
    target = full_name.lower()
    entry = None
    for repo_key, info in raw.items():
        if (
            isinstance(repo_key, str)
            and repo_key.lower() == target
            and isinstance(info, Mapping)
        ):
            entry = info
            break
    if entry is None:
        return {}
    entry_ver = _norm_card_version(entry.get("version"))
    local_ver = _norm_card_version(local_version)
    commit_norm = _norm_card_version(installed_commit)
    if not local_ver and commit_norm and entry_ver and entry_ver != commit_norm:
        return {}
    if entry_ver and local_ver and entry_ver != local_ver:
        return {}
    return _norm_hash_dict(entry.get("files"))


def _required_local_hashes(local_res: Mapping[str, Any]) -> dict[str, str]:
    minified = _norm_hash_dict(local_res.get("minified_file_hashes"))
    return minified or _norm_hash_dict(local_res.get("file_hashes"))


def _merged_upstream_card_hashes(
    index: Mapping[str, Any] | None,
    result: Mapping[str, Any],
    full_name: str,
    local_version: str,
    installed_commit: str = "",
) -> dict[str, str]:
    return {
        **_index_card_hashes_for_repo(
            index, full_name, local_version, installed_commit=installed_commit
        ),
        **_norm_hash_dict(result.get("bundle_hashes")),
        **_norm_hash_dict(result.get("release_asset_hashes")),
    }


def _serialize_scan_cache(cache: Mapping[str, Any]) -> dict[str, Any]:
    """Encode ``_scan_cache`` into a JSON-safe payload."""
    entries: dict[str, Any] = {}
    for key, value in sorted(cache.items()):
        if not isinstance(key, str) or not isinstance(value, tuple) or len(value) != 2:
            continue
        signature, result = value
        if not isinstance(result, dict):
            continue
        entries[key] = {
            "signature": _to_json_value(signature),
            "result": _to_json_value(result),
        }
    return {"version": 1, "entries": entries}


def _deserialize_scan_cache(payload: Any) -> dict[str, tuple[tuple[Any, ...], dict[str, Any]]]:
    """Decode persisted scan cache entries, ignoring corrupt items."""
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return {}
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, dict):
        return {}
    restored: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}
    for key, entry in raw_entries.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        signature = entry.get("signature")
        result = entry.get("result")
        if not isinstance(signature, list) or not isinstance(result, dict):
            continue
        if result.get("status") not in {"clean", "affected", "unknown"}:
            continue
        restored[key] = (_to_tuple(signature), dict(result))
    return restored


class BreakageRadarCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Keeps the local breakage report up to date.

    On a fetch failure the last good report is kept in ``self.data`` and
    ``last_update_success`` goes false, which makes the sensor unavailable
    instead of raising or reporting stale data as fresh.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        index_url: str = INDEX_URL,
        alert_window_days: int = ALERT_WINDOW_DAYS,
        report_window_days: int = REPORT_WINDOW_DAYS,
        ignored_domains: Iterable[str] = (),
        snoozed_domains: Mapping[str, str] | None = None,
        preview_target: str = "",
        comparison_enabled: bool = False,
        log_correlator: RuntimeLogCorrelator | None = None,
        remote_card_source: bool = False,
        github_token: str = "",
        max_file_size_mb: int = DEFAULT_MAX_FILE_SIZE_MB,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.index_url = index_url
        self.alert_window_days = alert_window_days
        self.report_window_days = report_window_days
        self.ignored_domains = tuple(ignored_domains)
        self.snoozed_domains = dict(snoozed_domains or {})
        self.preview_target = preview_target
        self.comparison_enabled = comparison_enabled
        self.remote_card_source = remote_card_source
        self.github_token = github_token
        self.max_file_size_mb = max(1, min(int(max_file_size_mb or DEFAULT_MAX_FILE_SIZE_MB), 50))
        self.log_correlator = (
            log_correlator if log_correlator is not None else RuntimeLogCorrelator()
        )
        self.last_error: str | None = None
        self.scan_errors: dict[str, str | None] = {
            "integrations": None,
            "cards": None,
            "yaml": None,
        }
        self._index: dict[str, Any] | None = None
        #: ``domain -> (signature, result)``; lets the 12-hourly refresh skip
        #: re-parsing any integration whose files and rules have not changed.
        self._scan_cache: dict[str, Any] = {}
        #: Last completed local scan. Updates never wait for a scan; see
        #: async_run_local_scan (and issue #1) for why.
        self._local_scan: dict[str, Any] | None = None
        self._card_scan: dict[str, Any] | None = None
        self._yaml_scan: dict[str, Any] | None = None
        self._installed: dict[str, str] = {}
        self._cards: list[str] = []
        self._card_repositories: dict[str, dict[str, str]] = {}
        self._scan_lock = asyncio.Lock()
        self._scan_generation = 0
        self._force_next_scan = False
        self._force_scan_generation = -1
        self._completed_generation = -1
        self._refresh_requests = 0
        self._local_scan_running = False
        self._last_scan: datetime | None = None
        self._last_complete_check: datetime | None = None
        self._scan_failed = False
        self._incomplete_discovery: set[str] = set()
        self._discovery_disagreements: dict[str, set[str]] = {}
        self._baseline_store: Store | None = None
        self._baseline_storage_error = False
        self._baseline: dict[str, Any] | None = None
        self._comparison_snapshot: dict[str, Any] | None = None
        self._comparison_used_cache = False
        self._baseline_lock = asyncio.Lock()
        self._scan_cache_store: Store | None = None
        self._scan_cache_loaded = False
        self._scan_cache_persisted: dict[str, Any] | None = None
        self._core_update_version = ""
        self._available_updates: dict[str, str] = {}
        self._update_card_repositories: dict[str, dict[str, str]] = {}
        self._remote_rate_limited_until: datetime | None = None
        self._scan_done_event = asyncio.Event()
        self._scan_done_event.set()

    def _ensure_scan_event(self) -> asyncio.Event:
        event = getattr(self, "_scan_done_event", None)
        if event is None:
            event = asyncio.Event()
            if not self.is_scanning:
                event.set()
            self._scan_done_event = event
        return event

    def _resolve_entry_id(self) -> str:
        config_entry = getattr(self, "config_entry", None)
        if config_entry is not None and getattr(config_entry, "entry_id", None):
            return str(config_entry.entry_id)
        config_entries = getattr(self.hass, "config_entries", None)
        if config_entries is not None and hasattr(config_entries, "async_entries"):
            entries = config_entries.async_entries(DOMAIN)
            if entries and getattr(entries[0], "entry_id", None):
                return str(entries[0].entry_id)
        return DOMAIN

    async def async_load_scan_cache(self, entry_id: str | None = None) -> None:
        """Load the persisted local scan cache so restarts skip cold re-scans."""
        if self._scan_cache_loaded:
            return
        self._scan_cache_loaded = True
        resolved_id = entry_id or self._resolve_entry_id()
        try:
            store = scan_cache_store(self.hass, resolved_id)
        except TypeError:
            # Test stubs may set Store = object.
            return
        if not callable(getattr(store, "async_load", None)):
            return
        self._scan_cache_store = store
        try:
            payload = await store.async_load()
        except (HomeAssistantError, OSError, ValueError, TypeError, KeyError, NotImplementedError):
            _LOGGER.warning("Could not load persisted scan cache", exc_info=True)
            return
        loaded = _deserialize_scan_cache(payload)
        if loaded:
            # Keep any entries computed in-memory prior to load on miss.
            self._scan_cache = {**loaded, **self._scan_cache}
            self._scan_cache_persisted = _serialize_scan_cache(self._scan_cache)

    async def async_save_scan_cache(self) -> None:
        """Persist the local scan cache if it changed and HA is not stopping."""
        store = self._scan_cache_store
        if store is None or getattr(self.hass, "is_stopping", False):
            return
        if not callable(getattr(store, "async_save", None)):
            return
        serialized = _serialize_scan_cache(self._scan_cache)
        if serialized == self._scan_cache_persisted:
            return
        try:
            await store.async_save(serialized)
            self._scan_cache_persisted = serialized
        except (HomeAssistantError, OSError, ValueError, TypeError, NotImplementedError):
            _LOGGER.warning("Could not save persisted scan cache", exc_info=True)

    def _collect_update_entities(self) -> tuple[str, dict[str, str]]:
        """Correlate ``update.home_assistant_core_update`` and integration ``update.*`` entities."""
        states = getattr(self.hass, "states", None)
        if states is None or not hasattr(states, "get"):
            return "", {}

        core_update = ""
        core_state = states.get("update.home_assistant_core_update")
        if core_state is not None and getattr(core_state, "state", None) == "on":
            attrs = getattr(core_state, "attributes", None) or {}
            latest = attrs.get("latest_version")
            installed_core = attrs.get("installed_version")
            if isinstance(latest, str) and latest and latest != installed_core:
                core_update = latest

        available_updates: dict[str, str] = {}
        update_card_repos: dict[str, dict[str, str]] = {}
        registry = er.async_get(self.hass)
        config_entries = getattr(self.hass, "config_entries", None)
        if (
            registry is None
            or not hasattr(registry, "entities")
            or config_entries is None
            or not hasattr(config_entries, "async_get_entry")
        ):
            self._update_card_repositories = update_card_repos
            return core_update, available_updates

        repo_to_target: dict[str, str] = {}
        plugin_repos: set[str] = set()
        for entry in (self._index or {}).get("integrations", []):
            if not isinstance(entry, dict):
                continue
            full_name = str(entry.get("full_name") or "").lower()
            if not full_name:
                continue
            if (entry.get("category") or "integration") == "plugin":
                repo_to_target[full_name] = full_name.rsplit("/", 1)[-1]
                plugin_repos.add(full_name)
            elif domain := entry.get("domain"):
                repo_to_target[full_name] = str(domain)

        installed_card_names = {c.lower() for c in self._cards}
        installed_domains = {d.lower() for d in self._installed}

        for entity_entry in _iter_registry_values(registry, "entities"):
            if getattr(entity_entry, "domain", None) != "update":
                continue
            entity_id = getattr(entity_entry, "entity_id", "")
            if not entity_id or entity_id == "update.home_assistant_core_update":
                continue
            state = states.get(entity_id)
            if state is None:
                continue
            attrs = getattr(state, "attributes", None) or {}
            latest = attrs.get("latest_version")
            installed_ver = attrs.get("installed_version")
            config_entry_id = getattr(entity_entry, "config_entry_id", None)
            if not config_entry_id:
                continue
            config_entry = config_entries.async_get_entry(config_entry_id)
            if config_entry is None or not getattr(config_entry, "domain", None):
                continue
            target_domain = str(config_entry.domain)
            has_update = (
                getattr(state, "state", None) == "on"
                and isinstance(latest, str)
                and bool(latest)
                and latest != installed_ver
            )
            if target_domain not in ("hacs", "marketplace"):
                if has_update:
                    available_updates.setdefault(target_domain, latest)
                continue
            release_url = str(attrs.get("release_url") or "")
            if release_url.startswith("https://github.com/"):
                parts = release_url.removeprefix("https://github.com/").split("/")
                if len(parts) >= 2:
                    repo = f"{parts[0]}/{parts[1]}"
                    repo_lower = repo.lower()
                    basename = parts[1].lower()
                    if has_update and (mapped := repo_to_target.get(repo_lower)):
                        available_updates.setdefault(mapped, latest)
                    if (
                        repo_lower in plugin_repos
                        or (basename in installed_card_names and basename not in installed_domains)
                    ):
                        ver_str = str(installed_ver or "").strip()
                        update_card_repos.setdefault(
                            basename,
                            {
                                "full_name": repo,
                                "version": ver_str,
                                "installed_commit": "",
                            },
                        )

        self._update_card_repositories = update_card_repos
        return core_update, available_updates

    def _merged_card_repositories(self) -> dict[str, dict[str, str]]:
        """Combine storage-derived and update-entity card repository metadata."""
        merged = {k: dict(v) for k, v in self._update_card_repositories.items()}
        for key, value in self._card_repositories.items():
            existing = merged.get(key)
            combined = dict(value)
            if (
                existing
                and not combined.get("version")
                and existing.get("full_name", "").lower() == combined.get("full_name", "").lower()
            ):
                combined["version"] = existing.get("version", "")
            merged[key] = combined
        return merged

    async def async_load_baseline(self, entry_id: str) -> None:
        store = baseline_store(self.hass, entry_id)
        try:
            value = await store.async_load()
        except (HomeAssistantError, OSError, KeyError, TypeError, NotImplementedError):
            # Baseline storage must not prevent Preview and Repairs from loading.
            _LOGGER.warning("Could not load the saved scan baseline", exc_info=True)
            self._baseline_storage_error = True
            return
        self._baseline_storage_error = False
        self._baseline_store = store
        self._baseline = value if valid_baseline(value) else None

    @property
    def _current_snapshot(self) -> dict[str, Any] | None:
        return self._comparison_snapshot if self.last_update_success else None

    @property
    def can_save_baseline(self) -> bool:
        return (
            not self.is_scanning
            and self._baseline_store is not None
            and not self.hass.is_stopping
            and fresh_scan(self._current_snapshot, datetime.now(UTC))
        )

    async def async_save_baseline(self) -> None:
        async with self._baseline_lock:
            store, candidate = self._baseline_store, self._current_snapshot
            if (
                self.is_scanning
                or store is None
                or candidate is None
                or self.hass.is_stopping
                or not fresh_scan(candidate, datetime.now(UTC))
            ):
                raise HomeAssistantError("Run Scan now and wait for a current scan before saving a baseline.")
            try:
                await store.async_save(candidate)
                # Store can log and swallow write errors. Confirm the persisted value
                # before replacing the in-memory baseline or updating the button.
                persisted = await store.async_load()
            except (HomeAssistantError, OSError) as err:
                raise HomeAssistantError("Could not save the scan baseline. Check Home Assistant logs.") from err
            if persisted != candidate:
                raise HomeAssistantError("Could not save the scan baseline. Check Home Assistant logs.")
            self._baseline = candidate
            self.async_update_listeners()

    @property
    def scan_comparison(self) -> dict[str, Any]:
        if self._baseline_storage_error:
            return {
                "status": "storage_unavailable",
                "reason": "Radar could not read the saved baseline. Check Home Assistant logs.",
            }
        preview = (self.data or {}).get("upgrade_preview", {})
        coverage = preview.get("coverage_state")
        if not self.last_update_success:
            reason = "The index download failed."
        elif preview.get("index_stale"):
            reason = "The public index is out of date."
        elif coverage == "failed":
            reason = "The local check failed. Check Home Assistant logs."
        elif preview.get("next_step") == "inventory_changed":
            reason = "The local check could not confirm the installed inventory."
        elif self._comparison_used_cache:
            reason = "The scheduled check reused cached results. Run Scan now to recheck files."
        else:
            reason = ""
        return compare(
            self._baseline, self._current_snapshot, datetime.now(UTC),
            pending=self.is_scanning or (self.last_update_success and coverage == "checking"),
            unavailable_reason=reason,
        )

    async def _fetch_index(self) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                self.index_url,
                timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT),
                headers={"Accept": "application/json"},
            ) as response:
                if response.status == 429:
                    raise UpdateFailed(
                        "Breakage Radar index is rate limited (HTTP 429); "
                        "keeping the previous report"
                    )
                if response.status != 200:
                    raise UpdateFailed(
                        f"Breakage Radar index returned HTTP {response.status} "
                        f"for {self.index_url}"
                    )
                body = await response.text()
        except TimeoutError as err:
            raise UpdateFailed(
                f"Timed out after {FETCH_TIMEOUT}s fetching {self.index_url}"
            ) from err
        except aiohttp.ClientError as err:
            raise UpdateFailed(
                f"Could not reach {self.index_url}: {err}"
            ) from err

        try:
            payload = json.loads(body)
        except ValueError as err:
            raise UpdateFailed(f"Index at {self.index_url} is not valid JSON: {err}") from err

        problem = validate_index(payload)
        if problem:
            raise UpdateFailed(f"Index at {self.index_url} is unusable: {problem}")
        return payload

    @property
    def is_scanning(self) -> bool:
        """True from the moment a scan starts until the background check finishes."""
        return bool(
            self._refresh_requests
            or self._local_scan_running
            or (
                self._scan_generation > 0
                and self._completed_generation != self._scan_generation
                and self.last_error is None
            )
        )

    async def async_request_scan(self) -> None:
        """Refresh, bypassing the scan cache only for comparison users."""
        if self.comparison_enabled:
            self._force_next_scan = True
        self._ensure_scan_event().clear()
        self._refresh_requests += 1
        self.async_update_listeners()
        try:
            await self.async_request_refresh()
        finally:
            self._refresh_requests -= 1
            if not self.is_scanning:
                self._ensure_scan_event().set()
                self.async_update_listeners()

    async def async_scan_and_wait(self, *, timeout: float = 120.0) -> dict[str, Any]:
        """Start or join a scan and await completion of its background pass."""
        event = self._ensure_scan_event()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout)
        try:
            if not self.is_scanning:
                event.clear()
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.wait_for(self.async_request_scan(), timeout=remaining)
            while self.is_scanning:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                event.clear()
                if not self.is_scanning:
                    break
                await asyncio.wait_for(event.wait(), timeout=remaining)
        except TimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="scan_timeout",
            ) from err
        return self.data or {}

    def build_report_for_target(self, target: str) -> dict[str, Any]:
        """Re-evaluate the latest report for a specific target without mutating state."""
        if self._index is None:
            return dict(self.data or {})
        return self._compose(
            self._index,
            self._installed,
            self._local_scan,
            preview_target_override=target,
            mutate_state=False,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            index = await self._fetch_index()
        except UpdateFailed as err:
            self.last_error = str(err)
            if self._index is None:
                # Nothing cached yet -- there is genuinely no report to give.
                raise
            _LOGGER.warning(
                "%s; reusing the index fetched earlier and marking the sensor "
                "unavailable",
                err,
            )
            raise

        # Discovery is one scandir plus a manifest.json per component, cheap
        # enough to do inline. The scan is not, so it goes to the background
        # and this update returns with whatever the last scan produced.
        installed = await self.hass.async_add_executor_job(
            discover_installed, self.hass.config.path("custom_components")
        )
        cards = await self.hass.async_add_executor_job(
            discover_cards,
            self.hass.config.path("www/community"),
            self.hass.config.path("www"),
            self.hass.config.path(".storage/lovelace_resources"),
        )
        card_repositories = await self.hass.async_add_executor_job(
            read_installed_repositories,
            self.hass.config.path(".storage/marketplace.repositories"),
            self.hass.config.path(".storage/hacs.repositories"),
        )
        self.last_error = None
        self._index = index
        self._installed = installed
        self._cards = cards
        self._card_repositories = card_repositories
        self.log_correlator.set_known_domains(installed.keys())
        self._core_update_version, self._available_updates = self._collect_update_entities()
        self._scan_generation += 1
        if self._force_next_scan or self._force_scan_generation > self._completed_generation:
            self._force_next_scan = False
            self._force_scan_generation = self._scan_generation
        self._schedule_local_scan()
        return self._compose(index, self._installed, self._local_scan)

    def _compose(
        self,
        index: dict[str, Any],
        installed: dict[str, str],
        local_scan: dict[str, Any] | None,
        *,
        preview_target_override: str = "",
        mutate_state: bool = True,
    ) -> dict[str, Any]:
        current_version = getattr(ha_const, "__version__", "") or index.get(
            "core_version", ""
        )
        now = datetime.now(UTC)
        report = build_report(
            index,
            installed,
            local_scan,
            current_version=current_version,
            today=now.date(),
            now=now,
            alert_window_days=self.alert_window_days,
            report_window_days=self.report_window_days,
            ignored_domains=self.ignored_domains,
            snoozed_domains=self.snoozed_domains,
            cards=self._cards,
            local_card_scan=self._card_scan,
            local_yaml_scan=self._yaml_scan,
            preview_target=preview_target_override or self.preview_target or next_stable(current_version),
            unavailable_scans={kind for kind, error in self.scan_errors.items() if error},
            available_updates=self._available_updates,
            core_update_version=self._core_update_version,
            card_repositories=self._merged_card_repositories(),
        )
        preview = report["upgrade_preview"] = build_preview(
            report.pop("target_findings"),
            report["scan_coverage"],
            index_generated=report["index_generated_utc"],
            now=now,
            pending=self._completed_generation != self._scan_generation,
            last_scan=self._last_scan,
            scan_failed=bool(self._incomplete_discovery),
            discovery_issues=self._discovery_disagreements,
            incomplete_discovery=self._incomplete_discovery,
        )
        if self._core_update_version:
            preview["core_update_version"] = self._core_update_version
        if mutate_state and preview["full_local_scan"]:
            self._last_complete_check = self._last_scan
        preview["last_complete_check"] = (
            self._last_complete_check.isoformat() if self._last_complete_check else None
        )
        report["repair_verification"] = {
            kind: {
                "unchecked": sorted(
                    (
                        set(part["components"])
                        if report["upgrade_preview"]["index_stale"]
                        else unchecked_components(part, report["index_generated_utc"])
                    )
                    | self._discovery_disagreements.get(kind, set())
                ),
                "discovery_incomplete": kind in self._incomplete_discovery,
            }
            for kind, part in report["scan_coverage"].items()
        }
        effective_ignored = tuple(sorted(set(self.ignored_domains) | report["snoozed_domains"].keys()))
        report["repair_ignored_domains"] = effective_ignored
        report["impact"] = collect_household_impact(
            self.hass, report.get("installed_versions", ())
        )
        report["runtime_activity"] = self.log_correlator.snapshot(
            exclude_domains=effective_ignored
        )
        if self.comparison_enabled and mutate_state:
            self._comparison_used_cache = bool(
                (local_scan or {}).get("cached_domains") or (self._card_scan or {}).get("cached_cards")
            )
            self._comparison_snapshot = None if self._comparison_used_cache else snapshot(
                report, rules_fingerprint(index.get("rules", []), ""), effective_ignored,
            )
        _LOGGER.debug(
            "Breakage Radar: %d of %d custom integrations affected "
            "(%d broken now, %d imminent, %d summarised; "
            "%d file(s) scanned locally, %d cached)",
            report["affected_count"],
            report["installed_count"],
            report["broken_now_count"],
            report["imminent_count"],
            len(report["summarised_domains"]),
            report["files_scanned"],
            (local_scan or {}).get("cached_domains", 0),
        )
        return report

    def _schedule_local_scan(self) -> None:
        self._ensure_scan_event().clear()
        create = getattr(self.hass, "async_create_background_task", None)
        if create is not None:
            create(self.async_run_local_scan(), name=f"{DOMAIN}_local_scan")
        else:  # pragma: no cover - cores older than 2022.10
            self.hass.async_create_task(self.async_run_local_scan())

    async def async_run_local_scan(self) -> None:
        """Scan the installed source in the background, then publish.

        Parsing every installed integration can take minutes on a slow box,
        and config entry setup waits on the first update, so the scan must
        never run inside one (issue #1: setup cancelled mid-scan). Instead the
        sensor starts with index-only results and this replaces them when the
        scan lands. The per-domain mtime cache makes repeat runs cheap, so it
        is fine to do this on every refresh.
        """
        async with self._scan_lock:
            index = self._index
            generation = self._scan_generation
            if index is None or self._completed_generation == generation:
                if not self.is_scanning:
                    self._ensure_scan_event().set()
                return
            self._local_scan_running = True
            published = False
            try:
                if not self._scan_cache_loaded:
                    await self.async_load_scan_cache()
                if generation == self._force_scan_generation:
                    self._scan_cache.clear()
                current_version = getattr(ha_const, "__version__", "") or index.get(
                    "core_version", ""
                )
                discovered_versions = dict(self._installed)
                discovered_cards = set(self._cards)
                scan = await self.hass.async_add_executor_job(
                    self._scan_local,
                    self.hass.config.path("custom_components"),
                    index,
                    current_version,
                )
                scan_completed = datetime.now(UTC).isoformat()
                card_scan = await self.hass.async_add_executor_job(
                    self._scan_local_cards,
                    self.hass.config.path("www/community"),
                    index,
                    current_version,
                    self.hass.config.path("www"),
                    self.hass.config.path(".storage/lovelace_resources"),
                )
                if card_scan is not None and self.remote_card_source:
                    await self._async_scan_remote_cards(card_scan, index, current_version)
                if card_scan is not None:
                    self._card_scan = {
                        **card_scan,
                        "completed_utc": datetime.now(UTC).isoformat(),
                        "index_generated_utc": index.get("generated_utc"),
                    }
                yaml_scan = await self.hass.async_add_executor_job(
                    self._scan_local_yaml,
                    self.hass.config.path("."),
                    index,
                    current_version,
                )
                if yaml_scan is not None:
                    self._yaml_scan = {
                        **yaml_scan,
                        "completed_utc": datetime.now(UTC).isoformat(),
                        "index_generated_utc": index.get("generated_utc"),
                    }
                scanned_versions = (scan or {}).get("manifest_versions", discovered_versions)
                if scan is not None:
                    self._local_scan = {
                        **scan,
                        "completed_utc": scan_completed,
                        "index_generated_utc": index.get("generated_utc"),
                        "discovered_versions": scanned_versions,
                    }
                self._incomplete_discovery = {
                    kind
                    for kind, result in (("integrations", scan), ("cards", card_scan))
                    if result is None or result.get("discovery_incomplete")
                }
                today_iso = datetime.now(UTC).date().isoformat()
                ignored = set(self.ignored_domains) | {
                    domain for domain, until in self.snoozed_domains.items()
                    if isinstance(until, str) and until > today_iso
                }
                self._discovery_disagreements = {
                    "integrations": (
                        (scan or {}).get("domains", {}).keys() ^ discovered_versions.keys()
                    ) | {
                        name for name in scanned_versions.keys() & discovered_versions.keys()
                        if scanned_versions[name] != discovered_versions[name]
                    },
                    "cards": (card_scan or {}).get("cards", {}).keys() ^ discovered_cards,
                }
                for names in self._discovery_disagreements.values():
                    names.difference_update(ignored)
                self._scan_failed = bool(
                    self._incomplete_discovery or any(self._discovery_disagreements.values())
                )
                if self._index is index and self._scan_generation == generation:
                    self._completed_generation = generation
                    if not self._scan_failed and self.last_error is None:
                        self._last_scan = datetime.now(UTC)
                if not self._incomplete_discovery and scan is not None and card_scan is not None:
                    live_keys = (
                        set(scan.get("domains", ()))
                        | {f"card:{name}" for name in card_scan.get("cards", ())}
                        | {f"remote_card:{name}" for name in card_scan.get("cards", ())}
                        | {f"blueprint:{name}" for name in (yaml_scan or {}).get("blueprints", ())}
                        | {f"config:{name}" for name in (yaml_scan or {}).get("config_yaml", ())}
                    )
                    stale_keys = self._scan_cache.keys() - live_keys
                    if yaml_scan is None:
                        stale_keys = {
                            k for k in stale_keys if not k.startswith(("blueprint:", "config:"))
                        }
                    for stale_key in list(stale_keys):
                        self._scan_cache.pop(stale_key, None)
                await self.async_save_scan_cache()
                # Publishing scan results marks the coordinator healthy in HA.
                # Retain the scan, but only a successful fetch may clear this failure.
                if self.last_error is not None:
                    return
                self._core_update_version, self._available_updates = self._collect_update_entities()
                report = self._compose(self._index or index, self._installed, self._local_scan)
                self._local_scan_running = False
                published = True
                self.async_set_updated_data(report)
            finally:
                self._local_scan_running = False
                if not self.is_scanning:
                    self._ensure_scan_event().set()
                if not published:
                    self.async_update_listeners()

    def _scan_local(
        self, components_dir: str, index: dict[str, Any], current_version: str
    ) -> dict[str, Any] | None:
        """Run the local source scan. Blocking -- called from the executor.

        The scan itself swallows per-file problems; anything unexpected beyond
        that degrades to index-only matching rather than losing the report.
        """
        try:
            result = scan_installed(
                components_dir,
                index.get("rules", []),
                current_version=current_version,
                max_bytes=self.max_file_size_mb * 1_000_000,
                cache=self._scan_cache,
            )
            self.scan_errors["integrations"] = None
            return result
        except Exception:  # noqa: BLE001 - a scan bug must never kill the sensor
            self.scan_errors["integrations"] = "The latest integration scan failed; results may be retained from an earlier scan."
            _LOGGER.exception(
                "Local source scan failed; falling back to index-only matching"
            )
            return None

    def _scan_local_cards(
        self,
        community_dir: str,
        index: dict[str, Any],
        current_version: str,
        www_dir: str | None = None,
        lovelace_resources_path: str | None = None,
    ) -> dict[str, Any] | None:
        """Scan installed Lovelace cards. Blocking, called from the executor."""
        try:
            kwargs: dict[str, Any] = {
                "current_version": current_version,
                "max_bytes": self.max_file_size_mb * 1_000_000,
                "cache": self._scan_cache,
            }
            if www_dir is not None or lovelace_resources_path is not None:
                kwargs["www_dir"] = www_dir
                kwargs["lovelace_resources_path"] = lovelace_resources_path
            result = scan_cards(
                community_dir,
                index.get("rules", []),
                **kwargs,
            )
            self.scan_errors["cards"] = None
            return result
        except Exception:  # noqa: BLE001 - a scan bug must never kill the sensor
            self.scan_errors["cards"] = "The latest card scan failed; results may be retained from an earlier scan."
            _LOGGER.exception(
                "Card scan failed; falling back to index-only matching"
            )
            return None

    def _scan_local_yaml(
        self,
        config_dir: str,
        index: dict[str, Any],
        current_version: str,
    ) -> dict[str, Any] | None:
        """Scan installed Blueprints and local HA YAML files. Blocking."""
        try:
            result = scan_yaml_files(
                config_dir,
                index.get("rules", []),
                current_version=current_version,
                max_bytes=self.max_file_size_mb * 1_000_000,
                cache=self._scan_cache,
            )
            self.scan_errors["yaml"] = None
            return result
        except Exception:  # noqa: BLE001 - a scan bug must never kill the sensor
            self.scan_errors["yaml"] = "The latest YAML and blueprint scan failed."
            _LOGGER.exception("Local YAML and blueprint scan failed")
            return None

    async def _async_scan_remote_cards(
        self, card_scan: dict[str, Any], index: dict[str, Any], current_version: str
    ) -> None:
        """Optionally fetch & scan GitHub source archives for minified-only cards."""
        cards = card_scan.get("cards")
        if not isinstance(cards, dict):
            return
        rules_payload = index.get("rules", [])
        fingerprint = rules_fingerprint(rules_payload, current_version)
        repo_map = self._merged_card_repositories()
        session = async_get_clientsession(self.hass)
        semaphore = asyncio.Semaphore(3)
        now = datetime.now(UTC)

        candidates: list[tuple[str, str, list[str], tuple[Any, ...], str, str]] = []
        for name, local_res in cards.items():
            if not isinstance(local_res, dict):
                continue
            # Also cover partial/truncated cards (e.g. local helper + minified bundle
            # or file-count cap) so source-verified GitHub archives close the gap.
            if (local_res.get("skipped_minified") or 0) <= 0 and (
                local_res.get("file_count_skips") or 0
            ) <= 0:
                continue
            if local_res.get("status") not in ("unknown", "affected"):
                continue
            repo_info = repo_map.get(name.lower()) or repo_map.get(name)
            if not repo_info:
                continue
            full_name = str(repo_info.get("full_name") or "").strip()
            version = str(repo_info.get("version") or "").strip()
            commit = str(repo_info.get("installed_commit") or "").strip()
            refs = candidate_card_refs(version, commit)
            if not full_name or not refs:
                continue
            sig = (full_name.lower(), (version, commit), fingerprint, "provenance_v4")
            cache_key = f"remote_card:{name}"
            cached = self._scan_cache.get(cache_key)
            if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == sig:
                res = dict(cached[1])
                required = _required_local_hashes(local_res)
                known_upstream = {
                    **_index_card_hashes_for_repo(
                        index, full_name, version, installed_commit=commit
                    ),
                    **_norm_hash_dict(res.get("bundle_hashes")),
                }
                covered_without_release = bool(required) and all(
                    known_upstream.get(fname) == digest
                    for fname, digest in required.items()
                )
                needs_release_hashes = (
                    (local_res.get("skipped_minified") or 0) > 0
                    and "release_asset_hashes" not in res
                    and not covered_without_release
                )
                if not needs_release_hashes:
                    res["cached"] = True
                    if self._apply_remote_card_result(
                        cards,
                        name,
                        res,
                        index=index,
                        local_version=version,
                        installed_commit=commit,
                    ):
                        card_scan["cached_cards"] = (card_scan.get("cached_cards") or 0) + 1
                    continue
            candidates.append((name, full_name, refs, sig, version, commit))

        if not candidates:
            self._recompute_card_totals(card_scan)
            return

        if self._remote_rate_limited_until is not None and now < self._remote_rate_limited_until:
            for name, full_name, refs, _sig, _ver, _commit in candidates:
                self._note_remote_skip(
                    cards[name], full_name, refs[0], "GitHub rate limit cooldown active"
                )
            return

        rate_limited = False

        async def _fetch_one(
            name: str,
            full_name: str,
            refs: list[str],
            sig: tuple[Any, ...],
            local_version: str,
            installed_commit: str,
        ) -> None:
            nonlocal rate_limited
            if rate_limited:
                return
            async with semaphore:
                if rate_limited:
                    return
                fetched = await async_fetch_card_archive(
                    session,
                    full_name,
                    refs,
                    github_token=self.github_token,
                )
            status = fetched["status"]
            if status == "rate_limited":
                rate_limited = True
                self._remote_rate_limited_until = datetime.now(UTC) + timedelta(
                    seconds=int(fetched.get("retry_after") or 900)
                )
                self._note_remote_skip(cards[name], full_name, fetched["ref"], fetched["reason"])
                return
            if status != "ok":
                self._note_remote_skip(cards[name], full_name, fetched["ref"], fetched["reason"])
                return

            result = await self.hass.async_add_executor_job(
                partial(
                    scan_remote_card_tarball,
                    name,
                    fetched["body"],
                    rules_payload,
                    current_version=current_version,
                    full_name=full_name,
                    ref=fetched["ref"],
                )
            )
            local_res = cards[name]
            should_cache = True
            if (local_res.get("skipped_minified") or 0) > 0:
                required = _required_local_hashes(local_res)
                known_upstream = {
                    **_index_card_hashes_for_repo(
                        index, full_name, local_version, installed_commit=installed_commit
                    ),
                    **_norm_hash_dict(result.get("bundle_hashes")),
                }
                covered = bool(required) and all(
                    known_upstream.get(fname) == digest
                    for fname, digest in required.items()
                )
                if not covered:
                    if rate_limited:
                        should_cache = False
                    else:
                        asset_status: dict[str, Any] = {}
                        async with semaphore:
                            if rate_limited:
                                asset_hashes = None
                            else:
                                asset_hashes = await async_fetch_release_asset_hashes(
                                    session,
                                    full_name,
                                    fetched["ref"],
                                    github_token=self.github_token,
                                    wanted_names=required.keys(),
                                    status_out=asset_status,
                                )
                        if asset_hashes is None:
                            rate_limited = True
                            should_cache = False
                            self._remote_rate_limited_until = datetime.now(UTC) + timedelta(
                                seconds=900
                            )
                            self._note_remote_skip(
                                local_res,
                                full_name,
                                fetched["ref"],
                                "GitHub rate limit reached checking release hashes; retry later or add a GitHub token",
                            )
                            return
                        if asset_status.get("transient_error"):
                            should_cache = False
                            if asset_hashes:
                                result["release_asset_hashes"] = asset_hashes
                        else:
                            result["release_asset_hashes"] = asset_hashes
            if should_cache:
                self._scan_cache[f"remote_card:{name}"] = (sig, dict(result))
            self._apply_remote_card_result(
                cards,
                name,
                result,
                index=index,
                local_version=local_version,
                installed_commit=installed_commit,
            )

        await asyncio.gather(*(_fetch_one(*item) for item in candidates))
        self._recompute_card_totals(card_scan)

    @classmethod
    def _apply_remote_card_result(
        cls,
        cards: dict[str, Any],
        name: str,
        result: dict[str, Any],
        *,
        index: Mapping[str, Any] | None = None,
        local_version: str = "",
        installed_commit: str = "",
    ) -> bool:
        """Promote a verified remote card result when safe, else record skip context."""
        local_res = cards[name]
        if local_res.get("file_hash_conflict"):
            local_res["remote_hash_mismatch"] = True
            if local_res.get("status") == "clean":
                local_res["status"] = "unknown"
            cls._note_remote_skip(
                local_res,
                result.get("remote_repo"),
                result.get("remote_ref"),
                "Installed card bundles disagree on hash; remote source scan not applied",
                verification_source=None,
            )
            return False

        full_name = str(result.get("remote_repo") or "")
        local_hashes = _norm_hash_dict(local_res.get("file_hashes"))
        required_hashes = _required_local_hashes(local_res)
        upstream_hashes = _merged_upstream_card_hashes(
            index,
            result,
            full_name,
            local_version,
            installed_commit=installed_commit,
        )
        overlap_mismatch = any(
            upstream_hashes[fname] != digest
            for fname, digest in {**local_hashes, **required_hashes}.items()
            if fname in upstream_hashes
        )
        if overlap_mismatch:
            local_res["remote_hash_mismatch"] = True
            cls._note_remote_skip(
                local_res,
                result.get("remote_repo"),
                result.get("remote_ref"),
                "Installed card file hash does not match GitHub source; remote source scan not applied",
                verification_source=None,
            )
            return False

        if (local_res.get("skipped_minified") or 0) > 0:
            matched_names = sorted(fname for fname in required_hashes if fname in upstream_hashes)
            extra_names = sorted(fname for fname in required_hashes if fname not in upstream_hashes)
            if extra_names or not matched_names:
                if matched_names and extra_names:
                    counts_raw = local_res.get("minified_file_counts")
                    min_counts = (
                        {
                            str(k).lower(): max(1, int(v))
                            for k, v in counts_raw.items()
                            if isinstance(k, str)
                        }
                        if isinstance(counts_raw, Mapping)
                        else {}
                    )
                    total_min = int(local_res.get("skipped_minified") or 0)
                    matched_files = min(
                        total_min,
                        sum(min_counts.get(fname, 1) for fname in matched_names),
                    )
                    remaining_minified = max(0, total_min - matched_files)
                    extra_files = remaining_minified or len(extra_names)
                    gz_only = {
                        str(x).lower()
                        for x in (local_res.get("minified_gz_only") or ())
                        if isinstance(x, str)
                    }
                    extra_display = [
                        f"{fname}.gz" if fname in gz_only else fname
                        for fname in extra_names
                    ]
                    listed = ", ".join(extra_display[:3]) + (
                        f" (+{len(extra_display) - 3} more)" if len(extra_display) > 3 else ""
                    )
                    plural = "" if extra_files == 1 else "s"
                    if result.get("status") in ("clean", "affected"):
                        if not local_res.get("extra_unverified_files"):
                            local_res["files_scanned"] = (
                                int(local_res.get("files_scanned") or 0) + matched_files
                            )
                            local_res["skipped_minified"] = remaining_minified
                        local_res["extra_unverified_files"] = extra_display[:10]
                        local_res["extra_unverified_count"] = extra_files
                        if result.get("status") == "affected":
                            merged = list(local_res.get("findings") or [])
                            seen_findings = {
                                (f.get("rule_id"), f.get("file"), f.get("line"))
                                for f in merged
                                if isinstance(f, Mapping)
                            }
                            for finding in result.get("findings") or []:
                                if not isinstance(finding, Mapping):
                                    continue
                                key = (
                                    finding.get("rule_id"),
                                    finding.get("file"),
                                    finding.get("line"),
                                )
                                if key not in seen_findings:
                                    seen_findings.add(key)
                                    merged.append(dict(finding))
                            local_res["findings"] = merged
                            local_res["status"] = "affected"
                        cls._note_remote_skip(
                            local_res,
                            result.get("remote_repo"),
                            result.get("remote_ref"),
                            (
                                f"{extra_files} extra minified bundle{plural} not in the GitHub "
                                f"release ({listed}); remove leftover files or reinstall the card"
                            ),
                            verification_source=result.get("verification_source"),
                        )
                    else:
                        cls._note_remote_skip(
                            local_res,
                            result.get("remote_repo"),
                            result.get("remote_ref"),
                            result.get("reason")
                            or (
                                f"{extra_files} extra minified bundle{plural} not in the GitHub "
                                f"release ({listed}); remove leftover files or reinstall the card"
                            ),
                            verification_source=None,
                        )
                    return False
                cls._note_remote_skip(
                    local_res,
                    result.get("remote_repo"),
                    result.get("remote_ref"),
                    "No upstream bundle hash available to verify local files against GitHub source",
                    verification_source=None,
                )
                return False
        has_blocking_skips = bool(
            local_res.get("file_size_skips")
            or local_res.get("unparsed_files")
            or local_res.get("skipped_compressed")
            or local_res.get("unreadable_directories")
        )
        can_replace = (
            (
                result.get("status") == "clean"
                and local_res.get("status") == "unknown"
                and not has_blocking_skips
            )
            or result.get("status") == "affected"
        )
        if can_replace:
            cards[name] = result
            return True
        note = result.get("reason") or ""
        if result.get("status") == "clean" and not note:
            note = (
                "GitHub source clean, but local findings remain"
                if local_res.get("status") == "affected" and not has_blocking_skips
                else "GitHub source clean, but local scan truncated"
            )
        cls._note_remote_skip(
            local_res,
            result.get("remote_repo"),
            result.get("remote_ref"),
            note,
            verification_source=(
                result.get("verification_source")
                if result.get("status") in ("clean", "affected")
                else None
            ),
        )
        return False

    @staticmethod
    def _note_remote_skip(
        local_res: dict[str, Any],
        repo: str | None,
        ref: str | None,
        reason: str,
        *,
        verification_source: str | None = None,
    ) -> None:
        if repo:
            local_res["remote_repo"] = repo
        if ref:
            local_res["remote_ref"] = ref.removeprefix("refs/tags/")
        if verification_source:
            local_res["verification_source"] = verification_source
        if reason:
            existing = local_res.get("reason", "")
            note = f"({reason})"
            if note not in existing:
                local_res["reason"] = f"{existing} {note}".strip()

    @staticmethod
    def _recompute_card_totals(card_scan: dict[str, Any]) -> None:
        cards = card_scan.get("cards") or {}
        for key in (
            "files_scanned",
            "unparsed_files",
            "skipped_files",
            "skipped_minified",
            "skipped_compressed",
        ):
            card_scan[key] = sum(int(res.get(key) or 0) for res in cards.values())
