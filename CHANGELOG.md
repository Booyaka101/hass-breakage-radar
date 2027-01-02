# Changelog

All notable changes to Breakage Radar. Versions follow
[semver](https://semver.org/); the `custom_components/breakage_radar/manifest.json`
and `pyproject.toml` versions always agree (enforced by a test).

## 1.32.0b6 - 2027-01-02

- **Booyaka v3 design system for the public compatibility board (`tools/build_index.py`, `tests/test_build_index.py`)**: Replace the legacy dark slate/blue palette with Pure Paper (light) / Crisp Obsidian (dark) surfaces, Signal Terracotta accent, soft semantic tints, and `accent-color: var(--accent)`. Add a sticky 46px top instrument bar with inline 16x16 brand emblem, quick navigation tabs, scan snapshot drawer trigger, theme toggle (`booyaka:theme` localStorage + same-origin `postMessage` + `?embed=1`), and inline hairline metric ledger. Add a segmented severity filter, `Hide archived` toggle (`no_arch=1` hash sync), group expand/collapse button synced to `<details>` toggle state, keyboard shortcuts popover (`/` search, `?` shortcuts, `Esc` close), and slide-over detail drawer with focus restoration. Replace `&mdash;` in `rule_item()` with `-`, with zero CDN dependencies and zero em dashes. Leave `docs/index.html` untouched so `crawl.yml` regenerates it on `main` without conflicting with `sunday-release.yml`. (#159)

## 1.32.0b5 - 2027-01-01

- **Blueprint & config YAML parity across HA surfaces + HA 2027.1 hardening (`custom_components/breakage_radar/report.py`, `repairs.py`, `services.py`, `sensor.py`, `config_flow.py`, `discovery.py`, `coordinator.py`, `panel.py`, `diagnostics.py`, `const.py`, `strings.json`, `translations/en.json`, `tests/test_yaml_blueprint_rules.py`, `tests/test_services.py`, `tests/test_wave1_integration.py`, `tests/test_wave3_ha_ux.py`)**: Emit `summarised_blueprints` and `summarised_config_yaml` in `report.py` and include imminent Blueprint and YAML files in the `MAX_ALERT_CARDS` Repairs alert budget; create per-item `blueprint_broken_`, `blueprint_imminent_`, `config_broken_`, and `config_imminent_` Repairs issues with secret-scrubbed local-file remediation guidance (shared `_format_finding_bullets()` helper, no upstream GitHub issue drafts or patch-pack lookups); include `summarised_blueprints` and `summarised_config_yaml` in the summary issue and `ManageWarningsRepairFlow`; remove the dead `patch_pack` placeholder in `ComponentWarningRepairFlow`; fix the suppress+rescan race so updating options does not also schedule `async_request_scan()` on the old reloading coordinator; recognize `kind="blueprint"` and `kind="config"` in `breakage_radar.check_domain`; expose `affected_blueprints`, `affected_config_yaml`, `broken_now_blueprints`, and `broken_now_config_yaml` on `sensor.breakage_radar_affected`; include blueprints and config YAML in OptionsFlow ignore/snooze pickers; extend `discover_yaml_inventory()` to `blueprints/template/` and `scenes.yaml`; reuse `impact._iter_registry_values()` in `coordinator.py` and raise translated `scan_timeout` `HomeAssistantError`; stop echoing stored `CONF_GITHUB_TOKEN` in the options form (preserve on blank submit, explicit `clear_github_token` option); append `?v=<INTEGRATION_VERSION>` to sidebar panel `module_url` while keeping `StaticPathConfig.url_path` unversioned; and add `integration_version`, `home_assistant_version`, `preview_target`, `scan_comparison`, `sidebar_panel`, and `max_file_size_mb` to diagnostics (never secrets).
- **Docs alignment (`README.md`, `.github/readme-spec.json`)**: Sync the README release button alt text and `readme-spec.json` to `v1.31.0` matching `main` (avoiding merge conflicts for the Sunday release workflow), and update `developers.home-assistant.io/blog/` links to `contributors.home-assistant.io/blog/`.

## 1.32.0b4 - 2026-12-31

- **Match deprecated constants re-exported from platform packages (`tools/extract_rules.py`, `tests/test_deprecated_imports.py`)**: Pass `entity_exports` into `_import_rule()` so `import_from` matchers also include platform `__init__.py` packages that re-export `_DEPRECATED_*` markers via `check_if_deprecated_constant` (for example `homeassistant.components.alarm_control_panel` re-exporting `ATTR_CODE_ARM_REQUIRED`, which integrations like `alarmo` import from the package instead of `.const`). Guard `_DEPRECATED_*` re-export collection on `check_if_deprecated_constant` being present in the package `__init__.py`.

## 1.32.0b3 - 2026-12-31

- **YAML & Blueprint pre-release hardening (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/blog_rules.py`, `tools/check_local.py`, `custom_components/breakage_radar/report.py`, `services.py`, `coordinator.py`, `frontend/breakage-radar-panel.js`, `tools/build_index.py`, `tests/test_yaml_blueprint_rules.py`)**: Bump `ENGINE_VERSION` to `35` (synced byte-for-byte); replace separate YAML comment stripping and block-scalar checks with single-pass `_parse_yaml_line()` so commented block headers and quoted strings ending in `: |` do not hide later findings (affecting 6 files across 3 of the 15 curated blueprint repos); support same-indent `event_type:` sequences and scope `action_param` matching to direct `data:` child keys; add YAML matcher keys to `tools/blog_rules.py` `_what_it_matches()`; skip test paths in `tools/check_local.py` `read_yaml()`, pass `yaml_sources` during `--fix` re-scans, and fix the `no_matchers` label for YAML-only rulesets; honor Snooze/Ignore suppressions for blueprints and config YAML in `report.py`; fix `services._build_coverage_gaps()` bucket mapping and `build_domain_check_response()` kind filtering; preserve `blueprint:*` and `config:*` cache keys when `_scan_local_yaml()` fails transiently; hide `Copy Issue Draft` on local blueprint/config rows; and initialize `by_category` for catalogue categories while splitting `blueprint repo(s)` beside `custom repo(s)` on the public board. (#156)

## 1.32.0b2 - 2026-12-30

- **Public Blueprints catalogue, tarball crawler, & board filter (`data/blueprints.json`, `tools/common.py`, `tools/catalog.py`, `tools/scan.py`, `tools/build_index.py`, `tests/test_yaml_blueprint_rules.py`, `tests/test_excluded.py`)**: Add 15 active, verified public GitHub Home Assistant Blueprint repositories; load `data/blueprints.json` by default in `tools/catalog.py` (no workflow file edit required); add `iter_yaml()` to scan `.yaml`/`.yml` files directly from blueprint tarballs while skipping `secrets*.yaml`, dotfiles/hidden dirs, vendor dirs, and test paths; exclude `source: "blueprint"` from `hacs_catalog_total`; and add a `Blueprints only` filter, `<span class="cat">blueprint</span>` badge, and `affected blueprints` stat to the public board. (#155)

## 1.32.0b1 - 2026-12-30

- **Local YAML and Blueprint breakage scanning (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `data/manual_rules.json`, `custom_components/breakage_radar/discovery.py`, `scanner.py`, `coordinator.py`, `report.py`, `preview.py`, `panel.py`, `diagnostics.py`, `frontend/breakage-radar-panel.js`, `tools/check_local.py`, `tests/test_yaml_blueprint_rules.py`)**: Bump `ENGINE_VERSION` to `34` (synced byte-for-byte); add stdlib-only `yaml` matcher (`match_yaml_source`) supporting `action`, `event_type`, and `action_param` patterns while skipping comments, string literals, and multiline block scalars; add 9 verified `2027.2`-`2027.7` YAML/Blueprint rules traced to `home-assistant/core` `dev` (`netatmo` webhook actions, `device_tracker.see`, `remember_the_milk` task actions, `zwave_js.ping`, `izone` airflow actions, `synology_dsm` reboot/shutdown, `light.turn_on` numeric `white`, `smartthings.button`, `vallox` profile/fan actions); scan `blueprints/automation/`, `blueprints/script/`, `configuration.yaml`, `automations.yaml`, `scripts.yaml`, `templates.yaml`, and `packages/` locally without reading `secrets*.yaml` or following symlinks; gate `scan_coverage` so Upgrade Preview stays accurate before the daily crawl ships YAML rules; exclude local YAML/blueprint findings from GitHub issue drafts; add Blueprint and Config YAML badges and kind filter options to the sidebar panel; and extend `tools/check_local.py` to scan `.yaml`/`.yml` files via a shared `_read_text_candidates` helper. (#154)

## 1.31.0 - 2026-12-27

- **Home Assistant 2027.1 `provideHass()` reactivity, 2026.12 `mwc-*` removal, & Astro blog crawler fix (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/blog_rules.py`, `data/manual_rules.json`, `data/rules.json`, `tests/test_ha_2027_1_frontend_rules.py`, `tests/test_blog_rules_text.py`, `tests/test_wave3_frontend.py`)**: Bump `ENGINE_VERSION` to `33` (synced byte-for-byte); add declarative JS `method_call`, `exclude_any`, `exclude_repo_any`, and `skip_if_defined` matcher support; add `ha-2027-1-provide-hass-root-states` (`2027.1`, `minified_safe: true`) for root `<home-assistant>` / `<hc-main>` `.provideHass()` callers broken by frontend PR #57067 plus informational `ha-2027-1-lazy-hass-states-advisory` (`2027.1`, `matchable: false`); add `frontend-element-mwc-removed` (`2026.12`, `minified_safe: true`) catching unbundled removed Material Web Components while exempting repos bundling `@material/mwc-*` or defining elements locally; and update `tools/blog_rules.py` for Home Assistant's migration to Astro (`contributors.home-assistant.io/blog/` trailing-slash links and yearly `/blog/YYYY/` archives), restoring `from_blog` ingestion (`0` -> `26` rules, `645` -> `674` total). (#150)
- **Remaining Home Assistant 2026.12 deprecation rules & 2026.12.2 `orjson` audit (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/blog_rules.py`, `data/manual_rules.json`, `data/rules.json`, `tests/test_ha_2026_12_rules.py`)**: Bump `ENGINE_VERSION` to `32` (synced byte-for-byte); add declarative `call_arg_dict` matcher and optional `manifest_requirement` `packages` matching; add and promote `passive-bluetooth-plain-device-info` (`2027.12`), `repairs-flow-async-init-data-issue-id` (`2027.12`), `ha-2026-12-2-orjson-manifest` (`2026.12`), `ha-2026-12-2-orjson-import` (`2026.12`), and informational `config-entry-listener-with-reload` (`2026.12`, `matchable: false`), superseding both remaining prose rules (`642` -> `645` total, `522` -> `524` matchable future). (#148)
- **Fix nested-scope binding inside `if` blocks (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tests/test_ha_2026_12_rules.py`)**: Bump `ENGINE_VERSION` to `31` (synced byte-for-byte); handle `ast.If` unconditionally inside `_walk_typed_scopes()`'s `emit_stmts()` (guarding only `_narrow_from_test()` behind `use_narrowing`) and preserve `module_level` across compound statements so nested `def` / `async def` / `class` definitions inside `if` blocks always receive their own scope bindings for rules without `entry_types` (restoring 5 `device-registry-devices-mapping` findings dropped in `v1.31.0b2`). (#146)
- **Fix `DeprecatedConstant` replacement advice (`tools/extract_rules.py`, `data/rules.json`)**: Read `(version, replacement)` by Home Assistant's `DeprecatedConstant` / `DeprecatedAlias` / `DeprecatedConstantEnum` field slots (including keyword arguments) instead of picking the first string literal, and format non-module replacements as `"Use <replacement> instead."` (or omit advice when `replacement` is `None`), eliminating 33 broken `"Import it from <value> instead."` messages across `data/rules.json` (including all 11 `2027.12` `ATTR_*` rules). (#145)
- **Home Assistant 2026.10 to 2026.12 AST rules (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/blog_rules.py`, `data/manual_rules.json`, `data/rules.json`)**: Bump `ENGINE_VERSION` to `30` (synced byte-for-byte); add typed `DeviceInfo` / `ChildDeviceInfo` mapping-access detection (`device-info-mapping`, `2027.12`, with plain-dict literal exclusion and `isinstance(..., dict)` / `isinstance(..., DeviceInfo)` cross-version guard handling), promote `RepairsFlow` `self.issue_id = ...` assignment (`repairs-flow-set-issue-id`, `2027.12`), and promote `ToolResultContent.tool_result` (`conversation-tool-result-content-tool-result`, `2027.11`) using branch-scoped positive `isinstance(...)` narrowing and typed collection iteration. (#145)
- **LibCST verified codemod engine, local Repairs patch packs, & allowlist guardrail (`tools/codemods.py`, `tools/check_local.py`, `custom_components/breakage_radar/repairs.py`, `pyproject.toml`, `.github/workflows/validate.yml`)**: Add optional LibCST rewriting backend (`[codemods]` extra, automatic stdlib span-preserving fallback while keeping `manifest.json` `requirements: []` and core `dependencies = []` untouched), closed-loop patch verification (AST parse + re-scan clearing targeted findings with zero regressions + optional ephemeral read-only Docker container hook), schema-1 local Home Assistant Repairs patch pack emission and secret-scrubbed Repairs rendering (`--patch-pack-out`), and a strict fail-closed `--allowlist` guardrail for any dry-run outbound PR draft (`--pr-repo`, rejecting missing/unlisted/wildcard entries). (#144)
- **JS compatibility receiver helper (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`)**: Replace the backtracking receiver regex flagged by CodeQL (`py/redos` alerts #1 and #2) inside `_js_compat_fallback()` with a linear-time backward scanner (`_extract_js_receiver()`), verified byte-for-byte against the previous regex output.

## 1.30.1 - 2026-12-26

- **Maintainer GitHub Action workflow & status badge (`README.md`)**: Add a **For integration & card maintainers** section linking [`action.yml`](action.yml) with a copy-paste `.github/workflows/breakage-radar.yml` workflow pinned to `v1.30.1`, a GitHub Actions workflow status badge snippet (noting it reflects pass/fail under `fail-on`), a note on `docs/badges.json` for catalogued repos, and updated `@v1.30.1` action examples (replacing stale `@v1.10.0`).
- **Suppressed components discoverability & duplicate chip fix (`custom_components/breakage_radar/frontend/breakage-radar-panel.js`, `README.md`)**: Add a deduped `N suppressed · Show ignored` / `Show snoozed` / `Show ignored & snoozed` jump link in the filter bar whenever ignored or snoozed components exist (even when zero active findings remain) that scrolls to `#suppressed-components` and focuses its heading, stop rendering duplicate `(ignored)` chips for snoozed domains (since `report.ignored_domains` unions active snoozes), tighten inline `.options-hint` and `h2` focus ring styling, and note how to unignore/unsnooze in `README.md`.
- **Alert vs report window clarity (`custom_components/breakage_radar/strings.json`, `custom_components/breakage_radar/translations/en.json`, `custom_components/breakage_radar/frontend/breakage-radar-panel.js`, `README.md`)**: Explicitly document that `report_window_days` defaults to `0` (`All deadlines`, showing all future deadlines regardless of `alert_window_days`), keep the default unchanged at `0`, and show a subtle informational hint in the panel when `report_window_days === 0` and shown `upcoming` findings extend beyond `alert_window_days`.

## 1.30.0 - 2026-12-20

- **Sidebar panel Deadline column wrapping (`custom_components/breakage_radar/frontend/breakage-radar-panel.js`)**: Prevent Deadline badges and release labels (`Unconfirmed`, `upcoming`, etc.) from splitting mid-word under narrow auto-table sizing by adding `unconfirmed` to `WHEN_LABELS`, applying `badge-nowrap`, replacing `.badge` `overflow-wrap: anywhere` with `break-word`, adding `white-space: nowrap; overflow-wrap: normal;` to `.release-num`, and keeping desktop `.findings-table` Deadline cells single-line above `760px`. (#141, #142)
- **Import fallback guards, JS scanner, & upstream filters (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/upstream.py`)**: Bump `ENGINE_VERSION` to `29`; allow helper definitions and extra logger statements inside `except ImportError:` fallback guards (`solcast_solar` `dampen.py` false-positive regression), replace regex-based JS string literal detection with a single-pass stateful JS scanner (`_scan_js`) shared by comment stripping and string-span filtering so 26 true positives dropped in `v1.30.0b4` are restored without reintroducing string/comment false positives, allow upstream PRs carrying local replacement context in titles, and tighten `for later` dismissal matching. (#136, #140)
- **`.js.gz`-only extra bundle reporting (`custom_components/breakage_radar/scanner.py`, `coordinator.py`)**: Track `minified_plain_bases` and `minified_gz_only` so extra unverified bundles present only as `.js.gz` (for example `leaflet.js.gz`) display their `.gz` filename on disk instead of bare `.js`. (#134, #140)
- **Home Assistant panel, diagnostics, repairs, & translations UX (`custom_components/breakage_radar/frontend/breakage-radar-panel.js`, `panel.py`, `sensor.py`, `repairs.py`, `strings.json`, `translations/en.json`)**: Add `binary_sensor.breakage_radar_scan_in_progress` and `scan_errors` surfacing, retry and dismissible banner states, busy button locking, live filter status with search focus/cursor preservation and empty-filter reset, WCAG-compliant contrast tokens, keyboard-scrollable findings table, `details_truncated` banner, semantic `INDEX_MATCH_BADGES`, expanded `scrubDraftText` and copy feedback, longer sensor reasons with deduped `hash mismatch` evidence, sanitized repair issue drafts, and `snooze_days` field descriptions across all 6 repair flows. (#140)
- **Public compatibility board UX & accessibility (`tools/build_index.py`)**: Remove duplicate `Draft GitHub Issue` click listeners, add a 7500-char URL cap, clear `#stack-share-status` on stack reset, add WCAG AA light-mode color overrides, fix `.controls` desktop overflow, auto-open `#later` when category or confidence filters are active, sync `q`/`cat`/`conf` with the URL hash, add keyboard-accessible `.th-sort` column sorting with `aria-sort` and numeric version sorting, add live filter counts with an empty-state reset button, pair confidence colors with text labels, warn on unmatched stack tokens, and refine mobile card layout. (#140)
- **`breakage_radar.scan` `coverage_gaps` & integration fixes (`custom_components/breakage_radar/services.py`, `services.yaml`, `strings.json`, `translations/en.json`, `panel.py`, `discovery.py`, `preview.py`, `sensor.py`, `frontend/breakage-radar-panel.js`)**: Add additive `coverage_gaps` details to the `breakage_radar.scan` response so callers receive per-component gap names and file counts without extra entity reads, scope `check_domain` results cleanly by `kind` without misreporting installed domains as `not_installed`, filter non-JS `lovelace_resources` URLs, and fix the sidebar panel's scan button unique ID lookup. (#129, #138)
- **Card provenance, >64-asset releases, & release asset precedence (`custom_components/breakage_radar/coordinator.py`, `remote_cards.py`, `scanner.py`, `report.py`, `tools/scan.py`)**: Raise card hash caps from `64` to `600` (fixing `dbuezas/lovelace-plotly-graph-card` `v4.0.2` 102-asset releases), check hash equality before skipping GitHub release asset digest fetches so stale committed `dist/` directories never override authentic CI release assets (fixing `NemesisRE/kiosk-mode` `v16.1.0`), bump `provenance_v4` and `SCAN_VERSION` (`7`), avoid cross-repo basename fallback when `repo_full_name` is known, guard commit-SHA and manual `/www/` cards against false hash mismatches, raise fallback asset download limits, and handle mixed-case JS extensions cleanly. (#129, #138)
- **Python & JS rules engine accuracy & minification exemptions (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/extract_rules.py`)**: Bump `ENGINE_VERSION` to `28`; eliminate confirmed false positives across all 7,866 crawled repos including non-HA `.store.async_get_device`, `int(MAJOR_VERSION)` and reversed version guards, `DeviceInfo.__annotations__`, `try/except TypeError` and `AttributeError` compat shims, `hasattr(TrackerEntity, "in_zones")` guards, multi-binding `TrackerEntity` uncertainty, complete all 5 `CONCENTRATION_*` mappings, shim classes and `(ImportError, AttributeError)`/`_UNITS` tuple fallbacks, generalized `call` replacement guards, `calls ... without ...` `call_missing_kwarg` extraction (`core-call-async-get-chat-session`), JS string-literal and `config_entry_id`-first compat filtering, and exempt inline `<svg>`/i18n JSON/raw base64 data files plus >4 Vite/Rollup code-split chunks from false minified skips. (#138)
- **Upstream issue & fix-PR filtering (`tools/upstream.py`)**: Enforce identifier-boundary symbol matching in titles or bodies (eliminating comment-only hits and substring collisions), tighten deprecation wording and reject expired 2024-2025 warnings, exclude closed-unmerged PRs and bot/release PRs, and apply full eligibility and tie-break scoring when confirming cached links. (#138)
- **Supported device registry lookups (`custom_components/breakage_radar/impact.py`)**: Replace `device_registry.devices.values()` and `DeviceEntry.config_entries` with `dr.async_entries_for_config_entry` and `device_reg.async_get` when available, falling back safely to `Iterable` iteration and `DeviceEntry.config_entry_id` without triggering Home Assistant `2027.9` or `2027.10` deprecation warnings. (#135, #137)
- **Import fallback `else:` guards & upstream report ranking (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/upstream.py`)**: Bump `ENGINE_VERSION` to `27` so `_modern_import_first()` recognizes `UnitOfDensity`/`UnitOfRatio` assignments placed in the `else:` branch of `try ... except ImportError` blocks (fixing false positives in `greghesp/ha-bambulab` 3.0.0), and improve upstream issue tie-breaking so dismissed footnote mentions or reports naming a different symbol in their title do not outrank matching issue reports. (#136, #137)
- **Extra leftover card bundles (`custom_components/breakage_radar/scanner.py`, `coordinator.py`, `report.py`, `preview.py`, `README.md`)**: Match and count verified GitHub release card bundles separately from leftover unverified `.js`/`.js.gz` files (`4/8 files checked` instead of `0/8` or false `hash_mismatch`), name the extra leftover bundles clearly in coverage details while staying fail-closed, and document cleanup steps in `README.md`. (#134, #137)
- **Integration file cap, pre-mid-2025 asset hash fallback, & `CONFIG_SCHEMA` (`custom_components/breakage_radar/__init__.py`, `scanner.py`, `remote_cards.py`, `coordinator.py`, `tools/check_local.py`, `tools/scan.py`)**: Raise `scan_installed` / `MAX_FILES` from `600` to `2000` so large integrations such as `frenck/spook` 6.0.0 scan completely, add bounded GitHub release download-and-hash fallback when release assets carry `"digest": null` (restoring hash verification for older card releases such as `mini-graph-card` `v0.13.0` and `uptime-card` `v0.16.0`), report GitHub release API rate limits clearly without overwriting skip reasons, bump remote provenance caches (`provenance_v3`), and set `CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)`. (#116, #126, #132, #133)
- **`breakage_radar.scan` action (`custom_components/breakage_radar/coordinator.py`, `preview.py`, `sensor.py`, `services.py`, `services.yaml`, `strings.json`, `translations/en.json`)**: Add an optional-response `breakage_radar.scan` action that starts a scan (or joins one already in progress), waits for completion within an optional `timeout` (`5` to `600` seconds, default `120`), and returns the structured preview verdict, coverage summary/state/counts, target blocker list, and broken/imminent domain maps, with an optional `target` (`YYYY.M`) override evaluated without mutating integration options. (#129, #131)

## 1.29.4 - 2026-12-14

- **Card hash provenance, long template minification detection, & custom repo stats (`custom_components/breakage_radar/coordinator.py`, `remote_cards.py`, `report.py`, `rules_engine.py`, `scanner.py`, `tools/rules_engine.py`, `tools/catalog.py`, `tools/build_index.py`)**: Enforce fail-closed local bundle hash verification (across `index["card_hashes"]`, tarball `bundle_hashes`, and GitHub release asset `sha256` digests, plus `.js`/`.js.gz` conflict and partial-card mismatch reporting) when `remote_card_source` is enabled, update `looks_minified_js()` (`ENGINE_VERSION` `26`) so readable multi-line JS files with long HTML/CSS template literals (such as `Statistics-Graph-Chart-Card`) are not falsely skipped as minified, and tag `data/extra_repos.json` entries with `"source": "extra"` in `tools/catalog.py` so `tools/build_index.py` reports custom repositories separately from HACS catalogue counts. (#116, #118, #126, #128)

## 1.29.3 - 2026-12-13

- **Scan status wording, card file cap, & asset-only directories (`custom_components/breakage_radar/panel.py`, `frontend/breakage-radar-panel.js`, `scanner.py`, `coordinator.py`, `discovery.py`, `tools/check_local.py`)**: Expose `last_scan` and `last_complete_check` in the WebSocket panel payload and render `Last scan` alongside honest `Full coverage: Not reached (<state>)` / `Not yet` status instead of `"Last full scan: Never"`, raise default card scan limits (`scan_cards` `max_files` and `CARD_MAX_FILES`) from `100` to `600`, allow clean GitHub source archive scans to supersede local `file_count_skips` (recording remote provenance and reason notes when local truncation prevents promotion), and skip readable asset-only `www/community/` directories (such as image-only folders not referenced in `lovelace_resources`) while keeping unreadable paths fail-closed. (#123, #124)

## 1.29.2 - 2026-12-13

- **Narrow-screen sidebar menu button (`custom_components/breakage_radar/frontend/breakage-radar-panel.js`)**: Render `<ha-menu-button>` inside the panel header when `narrow` is `true` and keep its `.hass` and `.narrow` properties synchronized across updates so mobile portrait users can open the Home Assistant sidebar cleanly. (#121, #122)

## 1.29.1 - 2026-12-13

- **Responsive layout, accessibility, and touch ergonomics (`custom_components/breakage_radar/frontend/breakage-radar-panel.js`, `tools/build_index.py`, `docs/index.html`)**: Switch both `<breakage-radar-panel>` and `docs/index.html` to container-query stacked table cards on narrow screens (eliminating horizontal mobile page overflow), replace ragged stat flex wrapping on the public board with an even CSS grid, balance tablet filter grids (`repeat(3, minmax(0, 1fr))`), keep short status badges single-line (`badge-nowrap`), declare `color-scheme: light dark` with WCAG AA badge contrast and light/dark fallbacks, add mobile safe-area inset padding, add 44 px coarse-pointer touch targets and `:focus-visible` outlines, and improve landmarks, sequential headings, filter/action `aria-label`s, live status banners, and active filter clearing. (#120)

## 1.29.0 - 2026-12-13

- **Custom repository catalog update (`data/extra_repos.json`)**: Add `jdeath/Hubspace-Homeassistant` (integration domain `hubspace`) to `data/extra_repos.json` for daily public crawl coverage. (#118, #119)
- **Larger and configurable per-file scan limit (`custom_components/breakage_radar/const.py`, `config_flow.py`, `scanner.py`, `coordinator.py`, `preview.py`, `tools/check_local.py`)**: Raise the default per-file cap from 1 MB (integrations) and 2 MB (cards) to 5 MB, expose an optional `max_file_size_mb` selector (`2`, `5`, `10`, `20` MB) in Breakage Radar options with translated labels, and include the largest skipped file name and size on truncated gap descriptions. (#117, #119)
- **Remaining minified-card fallback & panel layout (`custom_components/breakage_radar/remote_cards.py`, `coordinator.py`, `frontend/breakage-radar-panel.js`)**: Raise `MAX_REMOTE_TARBALL_BYTES` from 25 MiB to 64 MiB for large card archives such as `calendar-card-pro`, enable GitHub source archive fallback for partial cards with skipped minified bundles (`lovelace-card-tools`, `lovelace-template-entity-row`) while preserving non-minified gap checks, and move the GitHub archive provenance chips into a collapsed `<details>` block below the coverage table. (#114, #119)
- **Card hash matching, content-hash cache reuse, & `public_index_only` clarity (`tools/rules_engine.py`, `custom_components/breakage_radar/rules_engine.py`, `tools/scan.py`, `tools/build_index.py`, `custom_components/breakage_radar/scanner.py`, `report.py`, `preview.py`, `sensor.py`, `frontend/breakage-radar-panel.js`)**: Bump `ENGINE_VERSION` to `25` and `SCAN_VERSION` to `6`, collect bundle and GitHub release asset SHA-256 digests under optional `card_hashes` (`schema: 1`), elevate matching bundles to `hash_match` and downgrade mismatched files to `not_checked` (`hash_mismatch`), distinguish `unverified` public cards from absent matches, and reuse local scan caches when timestamps change without modifying file contents. (#112, #116, #119)

## 1.28.0 - 2026-12-12

- **Home Assistant Marketplace support (`custom_components/breakage_radar/discovery.py`, `coordinator.py`)**: Add `read_installed_repositories()` reading `.storage/marketplace.repositories` first with fallback to `.storage/hacs.repositories` and `installed_commit` support alongside `version_installed`, and handle `"marketplace"` alongside `"hacs"` `update.*` entities in `_collect_update_entities()`. (#114, #115)
- **Public crawl custom repository requests (`data/extra_repos.json`, `tools/common.py`, `tools/catalog.py`, `.github/workflows/crawl.yml`, `.github/ISSUE_TEMPLATE/custom_repository.yml`)**: Add `--extra` repository merging in `tools/catalog.py` (respecting `data/excluded.json`) and a Custom repository request issue form so public custom cards and integrations can be included in `index.json`. (#114, #115)
- **Opt-in GitHub source archive scanning for minified cards (`custom_components/breakage_radar/remote_cards.py`, `config_flow.py`, `scanner.py`, `coordinator.py`, `report.py`, `diagnostics.py`, `frontend/breakage-radar-panel.js`, `rules_engine.py`, `tools/rules_engine.py`, `tools/scan.py`)**: Extract shared tarball JS/sourcemap scanning helpers into `rules_engine.py`, add opt-in `remote_card_source` (default off) and optional validated `github_token` (redacted from diagnostics) options to fetch and scan minified-only Marketplace/HACS card source tarballs at their installed version or commit with persistent `Store` caching and `429`/`403` rate-limit backoff, and surface verified GitHub source archive provenance in diagnostics and `<breakage-radar-panel>`. (#114, #115)

## 1.27.1 - 2026-12-12

- **Upgrade blockers binary sensor (`custom_components/breakage_radar/binary_sensor.py`, `README.md`)**: Report `unknown` (`available=True`, `is_on=None`) instead of `unavailable` when a scan succeeds with zero target blockers under limited coverage, keeping `unavailable` for active scans, download failures, and stale or failed checks, and document all four states in `README.md`. (#109, #113)
- **Minification detection & sourcemap sharing (`custom_components/breakage_radar/rules_engine.py`, `tools/rules_engine.py`, `custom_components/breakage_radar/scanner.py`, `tools/scan.py`)**: Bump `ENGINE_VERSION` to `24` (synced byte-for-byte), strip inline `data:...;base64,...` and quoted `data:image/svg+xml,...` payloads in `looks_minified_js()` so unminified cards with embedded assets such as `hass-shutter-card` scan cleanly, and share sourcemap path/payload extraction across local and crawler scans. (#110, #113)
- **Full panel coverage view & sensor clarity (`custom_components/breakage_radar/sensor.py`, `custom_components/breakage_radar/frontend/breakage-radar-panel.js`)**: Clarify `coverage_summary` so `public_index_only` explicitly reads `public index only (not checked locally)` while preserving the 4-attribute recorder cap on `UpgradePreviewSensor`, and render the complete `coverage_counts` breakdown and uncapped `unchecked_details` table in the Breakage Radar sidebar panel. (#112, #113)
- **Reduced minified card coverage gaps (`tools/scan.py`, `tools/build_index.py`, `custom_components/breakage_radar/discovery.py`, `report.py`, `coordinator.py`)**: Bump `SCAN_VERSION` to `5`, add `.map` / `sourceMappingURL` sourcemap extraction and `minified_safe` JS fallback parity to `tools/scan.py`, promote plugin repos whose unminified source tree covers committed build bundles (`source_verified`) to `clean_cards`, and read `.storage/hacs.repositories` locally to disambiguate colliding card names against `ambiguous_clean_cards`. (#111, #113)

## 1.27.0 - 2026-12-11

- Core dependency constraint pre-flight (`tools/rules_engine.py`, `tools/extract_rules.py`, `tools/check_local.py`, `tools/scan.py`, `custom_components/breakage_radar/scanner.py`): bump `ENGINE_VERSION` to `23` (synced byte-for-byte), add stdlib PEP 440 hard-pin conflict checking (`manifest_requirement`) and `extract_package_constraints()` for `homeassistant/package_constraints.txt`, and wire `manifest.json` scanning across CLI, crawler, and local HA scans. (#108)
- Frontend rule extractor and confirmed component removals (`tools/extract_frontend_rules.py`, `data/manual_rules.json`): add stdlib extractor for `home-assistant/frontend` `@deprecated` JSDoc and `console.warn` signals, plus `minified_safe` `custom_element` rules for `mwc-progress-bar`, `ha-textfield`/`ha-outlined-text-field`, `ha-md-list`/`ha-md-list-item`, and `ha-list`/`ha-list-item`/`ha-check-list-item`/`ha-radio-list-item`. (#108)
- Household blast radius, live log correlation, and opt-in sidebar panel (`custom_components/breakage_radar/`): add read-only registry `impact.py`, in-memory `system_log_event` correlation (`log_correlator.py`), admin-gated `breakage_radar/get_report` WebSocket API, and opt-in zero-build `<breakage-radar-panel>` UI (`CONF_SIDEBAR_PANEL`, default `false`). (#108)

## 1.26.0 - 2026-12-11

- Engine v22 and extractor accuracy fixes (`tools/rules_engine.py`, `tools/extract_rules.py`, `data/manual_rules.json`): wire `deprecated_substitute` into `derive_matcher()`, emit module-pinned `classbase` rules (rescuing `InfraredEntity`), reject wrapper-variable prose rules (`core-prose-what`), add `retained_date` and `retain_reason` to `retain_vanished()`, unwrap `ast.NamedExpr` walrus receivers, support scoped non-property methods and `functools.partial`/`async_add_executor_job` `hass` calls, add `minified_safe` and declarative `js` matchers, and add 19 PEP 594 Python 3.12-3.14 removed stdlib module rules. (#107)
- Developer CI, codemods, and log replay (`tools/check_local.py`, `tools/codemods.py`, `tools/log_replay.py`, `action.yml`, `.pre-commit-hooks.yaml`, `guides/for-integration-authors.md`): sync limits (`MAX_FILES = 600`, `TEST_DIRECTORIES` exclusion) with `scanner.py`/`scan.py`; add `--format sarif` / `--sarif-out`, `--diff-base`, inline `# breakage-radar: ignore[...]`, hash-keyed `--baseline` / `--write-baseline`, `[tool.breakage-radar]` config, deterministic `--diff` / `--fix` codemods, `tools/log_replay.py`, Action `outputs:`, and pre-commit hook support. (#107)
- Home Assistant integration upgrades (`custom_components/breakage_radar/`): treat invalid UTF-8 card files as unparsed instead of replacing bytes, fix combined suppress + rescan in `ManageWarningsRepairFlow`, expand card discovery to `.storage/lovelace_resources` and `www/` with `.js.gz`/`.js.map` and `minified_safe` scanning, correlate Core and HACS/Marketplace `update.*` entities, upgrade `preview_target` to a `SelectSelector`, make individual Repairs fixable with secret-scrubbed GitHub issue drafts, add `breakage_radar.check_domain`, add `binary_sensor.breakage_radar_upgrade_blockers`, and persist `_scan_cache` across restarts via `Store`. (#107)
- Public board and upstream intelligence (`tools/upstream.py`, `tools/build_index.py`, `tools/feed.py`, `.github/workflows/crawl.yml`): query `is:pr` alongside `is:issue` (`fix_pr`), keep `pushed_at` and `default_branch`, add bounded body fallback search, fix delisted-plugin `clean` overcounts, split `clean_cards` vs `unverified_minified_cards`, publish `docs/rules-history.json` and `docs/badges.json`, add `Replacement:` guidance to `feed.xml` plus `build_json_feed()`, and add `file#Lline` permalinks, upstream badges, opt-in Draft GitHub Issue buttons, Rule Explorer, and client-side "My Installed Stack" / "Safe to Upgrade" filters to `docs/index.html`. (#107)

## 1.25.0 - 2026-12-06

- Expose snooze and ignore management as Home Assistant actions (`breakage_radar.snooze`, `breakage_radar.unsnooze`, `breakage_radar.ignore`, `breakage_radar.unignore`) registered during domain setup (`async_setup`), with `SupportsResponse.OPTIONAL`, translated `ServiceValidationError` checks, and `services.yaml` selectors for automations and Home Assistant's MCP server. (#104, #105)

## 1.24.7 - 2026-12-04

- Make the Breakage Radar summary Repair actionable: clicking it in **Settings -> System -> Repairs** now opens a dialog to permanently ignore selected integrations/cards, snooze selected ones for 1 to 6 months, or trigger a fresh rescan to clear anything already fixed. (#102, #103)

## 1.24.6 - 2026-12-04

- Claim the config flow `unique_id` only on submit with `raise_on_progress=False`, preventing an abandoned setup dialog from trapping retries in `already_in_progress`. (#100, #101)

## 1.24.5 - 2026-12-03

- Fold `Last full local scan` into attributes on `Last checked` (`last_full_local_scan`, `coverage_state`, `reason`) and remove the standalone `last_complete_check` entity (including cleaning up existing entity registry entries on load) so HACS setups with minified cards no longer get a permanently-`unknown` diagnostic entity. (#93, #99)
- Add `Only report deadlines within` (`report_window_days`) and temporary per-integration/card snoozing (`snooze_domains` + `snooze_days`) in integration options. (#98, #99)

## 1.24.4 - 2026-12-03

- Show immediate in-page feedback when a scan starts: add a diagnostic `Scan in progress` binary sensor, disable `Scan now` while a scan is running, and switch `Upgrade preview`, `Next step`, `Target blockers`, and `Scan comparison` to their checking states right away. (#97)

## 1.24.3 - 2026-12-03

- Recognise annotated and aliased `UnitOfDensity`/`UnitOfRatio` concentration fallbacks, `Undefined` -> `UNDEFINED` `ImportError` fallbacks, and component-local Home Assistant version constants (such as `HA_VERSION = (MAJOR_VERSION, MINOR_VERSION)`) in older-version guards. (#91, #96)

## 1.24.2 - 2026-12-03

- Add a `reason` attribute on the `Last full local scan` diagnostic sensor explaining why it is blank or behind `Last checked` (for example, when coverage is limited by minified or compressed card bundles). (#93, #94)

## 1.24.1 - 2026-12-03

- Require a current, verified match in installed code before opening a Repair or showing a confirmed Upgrade Preview blocker. Public-index-only and ambiguous matches remain visible for review. (#91)
- Skip recognised older-version compatibility fallbacks while still reporting reachable deprecated uses.
- Keep previously verified Repairs marked for recheck after incomplete scans, without carrying them over to a known newer integration version or opening duplicate alerts.

## 1.24.0 - 2026-12-03

- Make it easier to find the full list of coverage gaps from Upgrade Preview. (#87)
- Add an Upgrade Flight Plan checklist for current target blockers and cards to test manually.
- Opt in to experimental scan comparison to compare a saved local scan with a later recheck without treating unavailable evidence as a fix.

## 1.23.2 - 2026-12-02

- Show what Upgrade Preview could check when some integrations or cards cannot
  be verified locally. Public index matches are labeled separately and do not
  clear installed-copy Repairs. (#85)
- Count compressed card bundles as unchecked, even when an uncompressed script
  is present alongside them.
- Keep cards unchecked when their public index entry reports zero files scanned,
  and list the biggest coverage gaps first.
- Check up to 600 Python files per integration and distinguish the file-count
  limit from the per-file byte limit.

## 1.23.1 - 2026-12-02

- Detect deprecated climate and water heater entity members, including the five
  Hubspace 8.4.0 warnings for Home Assistant 2027.11. The scanner follows
  classes and mixins within each integration without flagging unrelated
  members with the same names. (#82)
- Default the GitHub Action to Python 3.14 so it can parse the same newer
  syntax as the crawler. The Python override is still available.

## 1.23.0 - 2026-12-02

- Add a native Upgrade Preview and Scan now button to the Breakage Radar
  service page. Preview the next stable Home Assistant release or choose a
  target without changing the Repairs alert window. See what to do next on
  the same page when a check cannot finish.
- Separate the latest check from the last complete one, and show which
  components could not be checked alongside target blocker evidence.
- Keep existing Repairs open when a partial scan cannot verify the component,
  and show the installed version and next step in individual warnings.
- Add an optional sidebar dashboard using built-in Home Assistant cards. It
  puts the verdict, target, and next action first and links to blocker evidence,
  unchecked components, and scan history.

## 1.22.2 - 2026-12-02

- Recognize guarded compatibility fallbacks for the device registry and
  Astral observer APIs without suppressing unguarded deprecated calls
  ([#76](https://github.com/Booyaka101/hass-breakage-radar/issues/76)).

## 1.22.1 - 2026-12-02

- Stop flagging iCloud3's old YAML configuration notice as a Home Assistant
  2027.5 blocker. Legacy tracker setup that still does work remains flagged
  ([#75](https://github.com/Booyaka101/hass-breakage-radar/issues/75)).

## 1.22.0 - 2026-11-29

Integration and card authors can gate CI on a specific Home Assistant release
with `fail-on: target` and `target-version`. Later removals remain visible as
warnings. The same policy is available in the local checker and works with
`require-complete` to reject incomplete source scans. The terminal and GitHub
summary explain why each finding blocks or warns, and JSON records the selected
target and the original deadline label.

## 1.21.0 - 2026-11-27

Repairs now distinguishes an upstream issue closure from evidence that a fix
shipped. When Radar scans a newer tag and does not detect a finding from the
installed integration, Repairs can link to that tag without clearing the
installed-copy warning. Tag evidence appears as the crawler revisits repositories.

The README now explains how to install from Marketplace on Home Assistant
2026.11 and newer, and shows the updated Repairs dialogs.

## 1.20.0 - 2026-11-24

The local checker no longer counts files as scanned when the selected rules
have no matchers for their language. JSON reports these files under
`skipped.no_matchers`, and `--require-complete` rejects the resulting partial
scan without hiding findings from the language that was checked.

JavaScript and TypeScript files that are not valid UTF-8 are reported as skipped
instead of scanned. GitHub job summaries show coverage gaps, and the action's
new `require-complete` input makes partial scans fail when explicitly enabled.

## 1.19.0 - 2026-11-15

### Local scan cache notices individual file changes

The integration and card scan cache now keys on each file's path and metadata,
not only total size and the newest timestamp. Same-size edits to older files
and renamed files or integration directories could previously reuse stale
findings, including outdated file paths. Unchanged source still uses the cache.
Results with file read/parse failures or unreadable directories are retried rather
than cached, so restored access does not require a source edit to take effect.
An installed integration or card with no source files is unknown, never clean.

### JSON reports for the author-facing checker

`breakage-radar-check --format json` emits a schema-versioned report for scripts
and CI, including findings, blocking decisions, scan counts and an explicit
`complete` flag. Logs remain on stderr and exit policies are unchanged.

### Opt-in complete-scan gate and reliable coverage reporting

`--require-complete` exits 2 for partial source scans, regardless of `--fail-on`,
while preserving any findings in the report. Default finding policies are unchanged.
The checker counts unreadable directory visits instead of silently treating them
as complete, prunes vendor and hidden directories before walking, and labels
partial text results incomplete rather than "OK". Malformed rule payloads, duplicate
rule ids and invalid negative windows fail with an input diagnostic instead of a
traceback or misleading verdict. Clean GitHub checks now also write a job summary.

## 1.18.0 - 2026-11-07

### Offline target-release upgrade report

`python -m tools.upgrade_report <diagnostics.json> --target-version 2026.12`
groups saved findings by a target Home Assistant release, including already
overdue findings. Text and JSON outputs preserve source and version evidence,
identify coverage gaps, and optionally compare observations with `--previous`.
Missing findings are not claimed as fixes, and no known findings is not a
compatibility guarantee. This helper makes no network requests or changes to HA.

Coverage diagnostics now retain per-component local scan status and unreadable
directory counts, plus card parse and size-cap skips. Older exports with missing
coverage are treated as incomplete. The helper checks timezone-aware index dates
against a configurable seven-day freshness limit, counts repeated matches when
comparing exports, and treats previous-export gaps as incomplete comparisons.
Invalid previous exports and duplicate JSON keys are rejected. Terminal output
escapes control characters and works with ASCII-only console encodings.

Scan completion times, index-generation context, scan-time discovered versions,
and live coordinator health are included in diagnostics. The helper checks local
scan age separately (one day by default) and detects inconsistent metadata.
Historical baselines are not considered incomplete solely due to age. Duplicate
comparisons now match unchanged locations before allowing line moves.

A background scan no longer rolls back a newer fetched index when they overlap.
Retained findings keep their scan-time discovered version, and cards no longer
inherit versions from same-named integrations. Alert thresholds are unchanged.

Background scan completion also preserves a failed index-refresh state until a
fetch succeeds. Text comparisons list newly and no-longer-observed findings with
locations and explicitly label incomplete comparisons, rather than only counts.

## 1.17.3 - 2026-10-22

### Test fixtures no longer count as installed integrations (#67)

The crawler excludes test and fixture directories before normalising archive
paths, for Python, integration manifests and JavaScript (including cards).
Previously, Breakage Radar's deliberately broken test integrations were counted
as its own code, producing a false Home Assistant 2026.11 warning. Real nested
integration layouts remain supported. Archive-selection changes now invalidate
cached crawl results so unchanged releases are queued for another scan.

## 1.17.2 - 2026-10-19

### Upstream issue titles cannot inject Markdown into Repairs notices

Issue titles are escaped before being included in Repairs Markdown links, for
both open and closed reports. A crafted upstream title can no longer insert
an arbitrary link or formatting into the notice. Regression tests cover the
reported link-injection payload and all escaped Markdown control characters.

### A repository withdrawn at its owner's request is removed for good (#65)

`Kaluzaburza/hoymiles-hit-g3-ems` (scanned earlier as
`Kaluzaburza/Hoymiles_HIT_xxL_G3_ModBus`) was withdrawn from public
distribution and its owner asked for it to be dropped from the catalogue, the
published index and every cached copy. HACS's own removal was still in review,
and its data-v2 feed kept listing the repository — so simply deleting the
records would have had the next daily crawl re-queue it as never-scanned and
put it back on the board as unreachable.

There is now an owner-requested withdrawal list, `data/excluded.json`,
modelled on `data/manual_rules.json`: one hand-maintained record per
withdrawal, matched by every name the repository has carried, by its numeric
GitHub id and by its integration domain, so a rename cannot dodge it. The
catalogue drops the entry even while the HACS feed still lists it; the scan
purges findings and crawl state under both names and deletes cached tag
tarballs; and the index refuses to publish a withdrawn repository from a
stale findings file. The board's `repos_delisted` drops by one accordingly.
Documented under "Withdrawing a repository from the crawl" in the README,
including the two honest limits: git history still holds the published
indexes of the past, and a user's own installed copy is scanned on their own
box.

### The crawl stopped publishing because 2026.10 shipped

`tests/test_service_hass_argument.py` guarded the five hand-written
`call_hass_argument` matchers by asserting they ship as matchable rules.
That assertion only holds while their removal is still ahead: Home Assistant
2026.10 was released on 7 October 2026, the pending floor moved to 2026.11 on
the next crawl, and the five rules retired in the release they name — by
design, the same as every core rule. The fixture errored at setup instead,
and the crawl gates on the suite, so every run since 8 October has failed
before committing and the published index has stood at 30 September's
numbers.

The matchers are now exercised straight from `data/manual_rules.json`, which
covers them whichever side of the rollover the floor is on, and a new test
holds the lifecycle itself: all five ship while 2026.10 is ahead of the
floor, none after it has passed. `shipped_matchable_rules` in `conftest.py`
also measures pending-ness against the payload's floor the way `tools/scan.py`
does, rather than against `core_version` — dev's own number, which on a day
the floor degrades to a stale or dev-minus-one value would retire rules here
that the crawler still ships.

## 1.17.1 — 2026-10-03

### An ignored repair stays ignored across a restart

Dismissing the grouped "upcoming" Repairs issue with Ignore lasted only until
the next restart. Shutdown unloads config entries, and the unload handler
deleted every Breakage Radar issue on the way out. The Ignore lives on the
issue registry entry (`dismissed_version`, persisted even for non-persistent
issues), so deleting the entries threw the dismissal away and startup raised
the summary repair again as new.

Unload leaves the issues in place now. A non-persistent issue that is not
recreated after a restart leaves the Repairs panel on its own, so a user who
disables the integration still sees the panel clear eventually. The sweep
moved to `async_remove_entry()`, which runs when the config entry is removed
and deletes every Breakage Radar issue. That is unconditional rather than
last-entry-only because the config flow pins a single entry (`unique_id` is
the domain).

A finding that later turns imminent or broken keeps its own issue id, so its
actionable repair still appears while the grouped summary stays ignored.
Reported in #61 with the exact reproduction; regression tests cover the
unload and removal paths (#62).

## 1.17.0 — 2026-09-21

### The crawl stopped publishing because core deleted a deprecation

Home Assistant removed the `hass` argument from five `homeassistant/helpers/service.py`
helpers on `dev` for 2026.10. Removing the argument removes the `report_usage` call that
announced it, which is the only thing `tools/extract_rules.py` reads, so the five rules
stopped being derived: 44 matchable rules out of core became 39, and 64 in the merged set
became 59. Two tests in `tests/test_scanner.py` looked those rules up in the shipped set
to build their fixture, so they failed, and the crawl gates on the suite. The 2026-09-21
run stopped there, and so would every run after it, because the cause is upstream and does
not come back. A failure at that step blocks publishing the index and saving the crawl
progress with it.

The tests declare the matcher they exercise instead of reading it out of `data/rules.json`,
the way `VACUUM_RULE` in the same file already did. A test that pins itself to live data
fails for reasons that have nothing to do with the code it covers.

### A rule core deletes is kept until the release it names

The failure above is not specific to those five. Core deletes the deprecation shim in the
release it removes the API in, so the marker behind every `core-ast` rule disappears in
the release that rule breaks in. That is the moment the rule matters most: the API is gone
on `dev`, and the repositories still calling it break on the release everybody is about to
install. `core-call-async-generate-entity-id` was next, around 2027.2.

The extractor now carries a rule it no longer finds, on four conditions: it derived that
rule itself, the rule is matchable, its `breaks_in` has not shipped, and this run's own
gates did not refuse the symbol. Carried rules get `retained_since`, the core version they
went missing in, and are counted in `counts.retained`. The crawl turns a count above zero
into a run annotation naming the rule, because a carried rule is a deprecation that wants
hand-writing into `data/manual_rules.json` before its deadline.

Nothing accumulates. A carried rule retires by itself at the release it names, denylisting
or gating a symbol still removes it outright, and `tools/blog_rules.py` recounts after the
merge, so a hand-written rule that supersedes a carried one ends the annotation with no
flag for anyone to clear. `rules_hash` covers matchers and releases, both preserved, so
retention never re-crawls anything.

The unparsed-core-file guard moved above retention and counts the rules the run actually
derived. Retention must not stand in for it: a file a too-old interpreter cannot read
looks exactly like core having deleted what was in it, and the run would have quietly
succeeded on half a rule set for good. That case still exits 2.

Replayed against the rule set at 27f9c45 and the same core tarball the failing run used
(sha256 `32d104bdd24c`), all five service helper rules are carried and the matchable count
goes back to 44.

### The service helper rules are hand-written now

Retention would have kept those five alive until 2026.10 and then dropped them, and the
removal is real, so they are in `data/manual_rules.json` under their original ids. The
matcher is `call_hass_argument` pinned to `homeassistant.helpers.service`, which only
fires where the file's imports prove the call reaches that module and `hass` is actually
passed. Measured over the 4 687 cached catalogue tarballs before curating: 14 call sites
in 9 repositories and no false positive, which is what took the confidence from medium to
high. The published index carries 13 of them across 10 repositories, the difference being
repositories the crawl has not re-reached.

Keeping the original ids is deliberate. The feed's first-seen dates, the board's saved
links and anything a user has bookmarked all key off the rule id, and a new id would have
presented a three-week-old deadline as today's news. `tests/test_service_hass_argument.py`
checks the shipped set against the before and after examples in the announcement post
rather than assuming five rules exist.

## 1.16.0 — 2026-09-18

### Blog rule messages are the post, not the page furniture

Four rules in the published index opened with "| Home Assistant Developer Docs Skip to
main content Developers Home Assistant Overview Core Frontend...". `_text()` flattened
the whole rendered page, and `_sentences()` split on full stops only, so a navigation
sidebar that carries no full stop ran into the first real sentence of the post and the
pair was truncated at 400 characters. `_text()` now starts a new line at both ends of
every block element, drops the zero-width characters Docusaurus injects into heading
anchors, and collapses the source's soft wraps before it does either, because the other
order cuts a wrapped sentence in half. `_sentences()` treats those line breaks as
sentence ends.

Ten messages change. The configurator rule now reads "The Configurator integration has
been deprecated and will be removed in Home Assistant 2027.10.", and the legacy device
tracker one "The legacy (non-config-entry) device tracker platform API is deprecated and
will be removed in the Home Assistant 2027.5 release."

Measured over all 83 posts on the developer blog: the same 19 rules, same ids, same
releases, same symbols, no navigation left in any message and nothing truncated.
`rules_hash` covers matchers and releases, not messages, so nothing is re-crawled for
this.

### The board lists the removals it has no detector for

The coverage note counted 60 announced removals with no matcher and said they were
"listed for their deadline only", and nothing on the page listed them. They were in
`docs/index.json` and nowhere a person reading the board would find them. The board now
ends with a collapsed "Announced removals with no detector", grouped by release with
each rule's own source link beside it. The repository filter skips that list instead of
hiding it as a section whose table has no rows, and the search box narrows it to the
rules whose id, symbol or message matches, on the same kind of field the repository
tables have always carried.

Twenty-six "source" links on the board pointed at a path relative to the board itself,
`homeassistant/helpers/service.py:351` and the like, so they resolved to a 404 on the
GitHub Pages domain. A rule extracted from core source carries the blob URL as well,
which is what the feed has always linked; the board links it too now, and a rule with
nothing but a file and a line gets that in code rather than a link that goes nowhere.
The rebuilt board has none left.

### A repair issue now says which issue it is

Twenty-five of the 124 published rules carried the message "hass", and two more
"self.hass", which is the same thing said from inside a config flow. Core raises these as
`async_create_issue(hass, DOMAIN, issue_id, breaks_in_ha_version=...)`, and the
extractor reads the first argument as the rule's prose, which for every one of them is
the argument named `hass`. A repair issue is named by its translation key, so that is
what the rule takes now, falling back to the issue id and then to the platform a
`DeprecatedInfo` moves entities to: "`netio` raises the `deprecated_yaml` repair issue,
and the configuration it reports stops working in Home Assistant 2027.3." A key built at
runtime, as a variable or an f-string, names nothing, so those rules stay unnamed rather
than publish the expression's own text, and the symbol follows the same order. Every
platform move in core writes its platform as an identifier rather than a string, either
`Platform.SIREN` or `SIREN_DOMAIN`, and both say the domain in the name itself, so the
platform is read off the identifier for those two calls.

The integration is part of the rule id now as well. decora_wifi and touchline both raise
theirs from a function called `async_setup_platform`, and one rule for both named
whichever file sorted first while the other read as unaffected. Where one function raises
one deadline twice, from a call that writes the issue name down and from a neighbour that
builds it at runtime, only the named one is published. It has to be the same function and
not merely the same integration: several of them deprecate two unrelated things in one
release, and those keep a rule each.

Measured over the cached core tarball: 33 pending rules, each naming its own integration
and its own issue, and three left as "raises a repair issue" because nothing in the call
says which. `rules_hash` is built from the matchable rules, and none of these are
matchable, so nothing is re-crawled for any of it. `data/rules.json` in the repository is
still the last crawl's copy; the first crawl after this rebuilds it against a fresh core
snapshot, which is also where the new ids reach the board.

### A bullet between the two halves of a schedule no longer splits it

"Supported until 2027.4" above "Removed in 2027.5" is one deadline, and the check for
that read one sentence either side of the window. A schedule can carry a bullet that
names no release between them, "no new integrations may use them from now on", which put
the removal out of view and published the window as a deadline of its own, a release
early. It reads two either side now. Over all 83 posts on the developer blog the rules
come out the same at either width, so this is about the shape of a schedule rather than
about today's corpus.

### A crawl that cannot find a merge base says so

`push_crawl.sh` asks for the merge base before deciding who owns `data/rules.json` after
main moved mid-run. Under `set -e` a main with no common ancestor ended the script on
that question alone, before the rebase, leaving the crawl's commit unpushed and nothing
in the log to say why. The answer is optional now, and the rebase, which replays onto an
unrelated root happily, gets to decide.

### A rule can say what to search its own repositories for

`search_term` reduces a symbol to its last dotted part, which turns
`DeviceRegistry.devices` into `devices`. Asked across all 125 repositories the rule
affects, that term finds a report in 53 of them and `device_registry.devices` in 16,
and only 13 of those are the same issue. The other 40 are about something else: "Devices
do not return to available status after connection loss", "Link with list to compatible
devices", "Sorting and filtering devices and entity's". The dotted term is what
`device-registry-devices-mapping` now carries in a new optional `search` field on the
rule.

A fact recorded under the old term no longer matches the rule that asked for it, so the
next crawl looks those repositories up again rather than carrying the wrong link
forward. The companion integration builds the same term the same way, so the search link
in a Repairs notice agrees with the board.

A lookup that fails on a timeout keeps the term the fact was already found under rather
than the one the search never completed under, so one bad minute does not park a
re-aimed rule for a week. A 404 still records the new term, because that is an answer
about the repository.

PROGRESS said this term "has not produced a wrong link yet". That was wrong. The 14
above are in the index as shipped.

### A release named in an issue title only counts if it is still ahead

`DEPRECATION_WORDS` included a bare `20\d\d.\d+`, so "Not working on 2021.12" and
"Errors with 2022.11.x" scored as deprecation notices and were published as the
repository's own issue about a 2027 removal. A release in a title now scores only while
it is at or ahead of the oldest release that has not shipped, which is the same line the
rules themselves are pending from, so a title about the release currently in RC still
counts while one about a release people are running does not. Eight of the 98 reports in the published index
stop being linked: seven are bugs in releases from 2021.12 to 2026.7, and one is a real
report lost to the rule, dyson_local's "depracation warnings on 2026.8.0b0", which names
a release two behind and misspells the only word that would have carried it. Titles
naming a release still to come are unaffected, including eltako's "Home Assistant 2027.8
API changes" and luxtronik2's "adapt to the HA device registry changes before 2027.8".

### An extractor behind core no longer overwrites the rules it cannot see

Core's dev branch uses CPython syntax before the release that ships it, which is why the
crawl pins Python 3.14. Run the extractor on anything older and 26 core files fail to
parse, the run derives 32 matchable rules instead of 64, and it writes that over the full
set and exits 0. The warning it logs is the only sign. What follows is worse than a
smaller board: `prune_retired_findings` deletes every finding those 32 rules found, and
the halved `rules_hash` queues all 4 687 catalogue entries for a rescan that takes twelve
days at 400 a run.

A run that could not parse a core file now compares what it derived against what is
already written, and refuses to replace a fuller set with a smaller one. The board keeps
yesterday's rules, and the step goes red instead of quiet. A first run, or one that
parsed everything, is unaffected.

### A flag nothing read

`duplicate_of_matchable_release` was computed in `merge`, written into every published
rule that tripped it, and read nowhere: not by the board, not by the integration, not by
the action. The comment above it said it suppressed a duplicate prose rule, and it did
not suppress anything. Its test was whether a matchable rule's symbol appears anywhere
in the prose message, which is loose enough that rewording a blog post changes the
answer, so it was not a sound basis for hiding a rule either. Gone, along with the six
flags it had set in `data/rules.json`. `rules_hash` is unchanged, so nothing is re-crawled for it.

### The post, not the page it is served on

`_text` fixed the run-on sentence, but the whole rendered page still went into
`extract_removals`: the navigation, the recent-posts list the blog puts on every post,
and the footer. All of it renders before the post does, and the first sentence naming a
release wins, so a removal named in one of those four listed titles would have been
quoted as this post's own, on every post crawled while it was up there. Extraction is
scoped to the `<article>` now, falling back to the whole page if a redesign ever drops
it. Over all 83 posts that is 3 856 lines of chrome gone and the same 19 rules, ids and
messages byte for byte.

The post is the longest `<article>` on the page, not everything from the first one to
the last. All 83 posts carry exactly one today and the extracted text is identical
either way, but a redesign that wrapped each listed post in an article of its own would
otherwise have put the chrome straight back.

A `<br>` is not a block boundary either. Markdown renders a hard-wrapped line as one,
mid-sentence, and reading it as the start of a new line of prose quotes the post from
the break onwards. None of the 55 cached posts that contain one produced a different
rule either way, so this is a trap rather than a bug on today's blog.

Because of that, a rule is made for every release a sentence names in the same words,
rather than the first one it names. A post that lists two removals as hard-wrapped
lines of one paragraph is a single sentence once the wraps are soft again, and the
second removal would have been a rule nobody could see missing. A sentence that
announces a removal is not also read for where its support window ends, because
"supported until 2027.4 and removed in 2027.5" is one deadline said two ways and the
earlier half of it warns a release too soon. Two removals in one sentence are still two.
Measured over all 83 posts: the same rules, the same messages.

### One `--limit` for the whole run

`--limit` bounds the repositories a run scans, and upstream lookups kept their own
default of 400 regardless. A `--limit 5` smoke test scanned five repositories and then
spent a quarter of an hour on four hundred lookups. The flag now covers both, up to the
400 the lookups were always capped at: a full local rescan asks for 4 000 repositories,
which the scan fits in the job and 4 000 lookups at 2.1 seconds apart would not.

### Every affected repository gets its facts checked again

`annotate` was only shown the repositories the slice had just rescanned, and a slice
skips anything whose version and matchers are both unchanged. A repository that cuts no
release was therefore never asked about again, and its recorded issue stayed in the
index for good: the 14 wrong `devices` links and the 8 titles above would have outlived
their own fix.

Every affected repository is offered on every run now, including the ones delisted from
HACS that keep their findings, and including on a day with nothing to scan, which is
most days. A fact is asked about again when it is more than a week old, or when the rule
behind it has been re-aimed since. A re-aimed one goes first, because the link it holds
was found for a search this rule no longer makes, and then the oldest. A run asks about
400 repositories at most. That
is about two days' worth for the 826 affected repositories, and it is why facts carry
`checked_utc`.

A repository that answers 404 loses what was on file about it instead of carrying it
forward. It is deleted, private, or gone somewhere the crawl cannot follow, and its
findings stay in the index on purpose, but an "already reported" link nobody can open
was being republished every week and restamped as freshly checked by the failure that
found it missing.

A rule merged while a crawl is running is no longer rebased away. The crawl takes its
own side of every generated file it pushes, which is right for an index built from the
catalogue and wrong for `data/rules.json`: that one is generated from `manual_rules.json`
and the blog, and the run generated it before the merge landed. Main keeps that one file
now, so a rule ships the day its pull request lands rather than the day after.

A board change merged while a crawl is running survives the same rebase. `data/`
is the only thing in `docs/index.html` the crawl generates; the rest is markup from
`PAGE_TEMPLATE` in `tools/build_index.py`, and the run rendered the page from the
template it checked out ten minutes earlier. Taking its side of the file therefore
reverted the merged wording until the next day's run. Measured in a scratch clone: a
pull request that edits the standfirst, which sits one line above the counters the
crawl rewrites, disappeared from the pushed page. The page is rendered again after the
rebase now, so the merged template and this run's data land together, and a run that
publishes no board does not render one.

A removal schedule written as bullets is one deadline again. The support window and
the removal are the same date said twice, and the check for that was per sentence while
every list item is now its own sentence, so a post with "Supported until Core 2027.4"
above "Removed in Core 2027.5" made two rules and the earlier one warns a release too
soon. A window that ends the release before the removal beside it is that removal, said
early. One that ends at the removal's own release still stands, so does a post whose
only deadline is the window it gives, and so does a post covering two deprecations whose
dates happen to land a release apart. Over all 83 cached posts the rules come out byte
for byte the same, ids and messages both.

A crawl no longer publishes a board beside a rule set it does not match. Main gaining
rules mid-run is usually main retiring one, and taking that copy left the run's findings
naming rules it no longer has, which is what the build refuses to publish. The run keeps
the rules it scanned against in that case, and tomorrow's crawl derives the merged ones
anyway.

Progress a crawl could not push is pushed by the step that rescues it. That step stages
nothing, because the step before it had already committed and only the push failed, and
stopping there left a scan and up to 400 lookups to die with the runner.

A repository the scan pruned back to no findings loses its upstream fact even on a run
that spent its lookup budget first. The fact is the repository's issue about a finding,
and no lookup decides that, so it no longer waits behind one.

A repository that disappears keeps whichever of its facts says there is nowhere to
report the breakage. The rest of its issue tracker facts go when it 404s, because none
of them can be checked any more, but a repository being archived or taking no issues is
not undone by it going away, and a card holding either says so instead of offering a
search on a URL that 404s as well.

A repository keeps the report it already has. The scan holds a fact through its rule
being overtaken by one that breaks sooner, and the lookup then aimed the next search at
the sooner rule and overwrote the link with whatever that found, which is usually
nothing. The two agree now: a fact carrying a report is asked about under the term it
was found with while the repository still has that deprecation. Over the 826 affected
repositories the target is identical for all of them today, so this changes nothing in
the published index and stops a link going missing the day a sooner rule lands.

A push that cannot rebase says why. `set -e` takes a failing `git rebase --abort`,
and an abort fails when the rebase never started, so the one case the message was
written for, a tree too dirty to rebase, was the one that exited with git's code and
printed nothing. Rendering the board again is also allowed to fail without taking the
push with it, but not to leave half a page in the tree for the next attempt to trip on.

A fact whose `checked_utc` is null is asked about again instead of ending the run. The
queue already read that field defensively and the freshness test next to it did not.

A crawl that does not finish commits only its progress files. The git index survives a
step, so a publishing step that died after staging `docs/` left the half-built index
staged for the step that saves progress, which would have pushed the lot under a message
saying it had saved a scan. It clears the index before staging its three files now.

A search that fails no longer costs the answers the repository itself gave. `look_up`
asks GitHub about the repository first and searches second, and letting the search
error out of the whole lookup threw the first answer away: a repository unarchived last
week would have gone on telling everybody "archived, no fix is coming" for another week
on evidence the run had in hand.

The searches are spaced whether or not they answer. A failed one costs the same against
the secondary rate limit as a good one, and the caller logs it and moves straight on to
the next repository, so a bad afternoon at GitHub would have fired the whole budget back
to back.

A refresh whose search finds nothing asks for the report it already had by number. The
search answers with its own top ten, so an issue can fall out of the answer without
anything having happened to it, and an empty "already reported" column sends everybody
off to file a duplicate. Asking for it directly is also what notices the ones that are
really gone, deleted or transferred or moved behind a login, and it picks up a close, a
retitle or new reactions while it is there. The title is put through the same gate, so
an issue renamed into something unrelated stops being linked. An archived repository is
not searched at all, so there is nothing to have missed and its fact is replaced as
before.

The report on file is also asked about when the search comes back with anything that
is not it. The search ranks its own way and answers with ten hits, so a run where the real
report drops out and an unrelated "Deprecated YAML config" does not would otherwise
swap the link, and swap it back the run after. A hit that scores higher than the one on
file is taken as it stands, at no extra request, and a tie goes to the one on file so
the link does not flip between two issues that score the same. Relevance is scored on
the title as stored, which is the whole one, so the search and the fact are ranked the
same way and an issue that names the symbol late in a long title is still the report.
Repairs cuts the title to 140 characters when it shows it, which is where that number
belonged. A confirmation that errors keeps the report it was checking:
one 502 is not news about an issue.

A renamed repository is searched under the name it answers to now. GitHub's search
rejects a `repo:` qualifier naming a repository that has been renamed, with a 422 rather
than an empty answer, so one that moved could never pick up a report: measured on
`facebook/jest`, which answers as `jestjs/jest` and only matches under that name. The
repository lookup each run already makes resolves it, because that one does follow the
redirect.

An issue transferred to another repository stops being linked. GitHub answers for it
from wherever it went, so the link pointed at a repository the integration is not in,
and the number it comes back with is that repository's, which had the next run asking
for an unrelated issue of ours by the same one. The answer has to come from the
repository being asked about, whatever it is called now: a rename redirects the
repository lookup and the issue alike, so the name that lookup answered under is the
one the check reads.

A repository that has turned issues off is still asked about the report it is on file
for. Turning them off hides the existing ones, and the API answers 404 or 410 for them,
which is what drops the link. Assuming it from the flag turns "already reported, here
it is" into "there is nowhere to report it" on a repository where the report is still
sitting there.

Lookups are saved every 25, failures included, and the crawl workflow commits what was
saved when a run does not finish. A full budget of them takes about a quarter of an
hour, and a run that crashed, was cancelled or hit the 90-minute timeout in the middle
of that had spent the rate limit for nothing and left nothing behind but a discarded
workspace. Progress files only: the index is rebuilt after the scan, so publishing
stays the business of a run that got that far, and a run whose suite rejected the fresh
data saves nothing at all. A run with no lookup to make saves too:
a repository whose findings are all gone drops its upstream fact either way, and on most
days there is no lookup to save it alongside.

Both crawl commits go through one `tools/push_crawl.sh`, which retries onto a main that
moved while the run was going. The progress commit pushed once and gave up, which is the
one commit nothing else would have kept.

The crawl's rebase onto a moved `main` kept the wrong side of a conflict. Rebase swaps
the names, so `ours` there is `origin/main` and `theirs` is the commit being replayed,
which for a generated file is the only side worth keeping: the run would have discarded
its own refresh and published `main`'s older index instead.

`--only owner/repo` asks about that repository whatever its fact's age. A forced rescan
carries the fact forward with its old timestamp, so the freshness gate had the one
command whose whole point is that repository doing no lookups at all for a week.

A lookup that fails outright keeps what the repository last answered, rather than
blanking the fact for a week over one timeout. The report is the exception when the
rule behind it has been re-aimed since: it was found for a term this rule no longer
asks about, so it goes.

GitHub answers 403 both for "you have asked too often" and for "this repository is
blocked". Only the first ends a run now, told apart by the rate limit headers or, for a
secondary limit that sends neither, by the message. Read as the second, one blocked
repository would have ended the refresh on every run from then on, and it would have led
the queue every time, because a lookup that fails records nothing. A failed lookup now
records the attempt, and the repository comes round again with the rest. A fact with no
answer in it reads exactly as no fact at all, in a Repairs notice and on the board.

## 1.15.0 — 2026-09-17

### Deleted and child device entries read the same deprecated properties

The 2026-09-15 post that moved the removal to 2027.10 also says
`DeletedDeviceEntry.config_entries` and `config_entries_subentries` "are deprecated and
report on the same terms", and core 2026.9 adds `ChildDeviceEntry`, which inherits all
three properties from `BaseDeviceEntry`. 1.14.0 shipped `device-entry-config-entries`
proving only `DeviceEntry`, so neither class was matched. Both are in `entry_types` now.

`entry_types` on its own would not have been enough. It gates the annotation path and
nothing else, so `def f(child: ChildDeviceEntry)` would have been found and the way
people actually get hold of one would not. Read off released core 2026.9.0, the lookups
that hand back a child entry are three registry methods and two module functions, and
the rule names them too:

    async_get_child_device_by_identifier
    async_get_or_create_child
    async_update_child_device
    async_child_entries_for_config_entry
    async_entries_for_parent_device

A deleted device needed nothing new. `deleted_devices` was already in
`entry_containers`, and `registry.async_get` already returns the union.

`registry.child_devices` is deliberately absent. It is a `Collection`, so subscripting
it raises `TypeError`, and a matcher for it could not fire on code that runs.

`device-entry-primary-config-entry` is a plain `attr_access` with no receiver proof, so
it covered every receiver already and did not change.

### `async_entries_for_config_subentry` has never existed

`entry_functions` listed it. It is in no released core `device_registry`, checked
against 2026.8.0 and 2026.9.0, so it was offering to prove a receiver from a call
nobody can make. Removed. Nothing ever matched it, which is how it survived.

### What the re-crawl measured

`entry_types` lives inside `match` and `match` feeds `rules_hash`, so this queued all
4 009 catalogue repositories for a rescan. The control is 1.14.0's own crawl: same
catalogue, same day, same Python 3.14, differing only in the rules.

| Release | 1.14.0 | This release |
|---|---|---|
| 2026.10 | 13 | 13 |
| 2026.11 | 42 | 42 |
| 2027.5 | 16 | 16 |
| 2027.6 | 46 | 46 |
| 2027.7 | 29 | 29 |
| 2027.8 | 1 387 | 1 387 |
| 2027.9 | 258 | 258 |
| 2027.10 | 367 | 367 |

2 158 findings over 826 repositories, unchanged, and not one repository's finding set
moved by a line.

That is the result and the reason is worth writing down. Nine repositories in the
catalogue name the new classes or their lookups somewhere in their Python, and not one
does it in a shape a rule can use. Most of the mentions are comments and docstrings
about the migration ahead. The rest reach the new API at runtime so the integration
still loads on 2026.8: `hasattr(dr, "ChildDeviceEntry")`, `getattr(dr,
"ChildDeviceEntry", ())`, `getattr(registry, "async_get_or_create_child", None)`. One
calls `async_update_child_device` statically and throws the return value away, which is
not a read of anything. A name fetched at runtime is not a type any AST can prove, so
the rule is ready for the version bump that takes those shims out rather than finding
somebody today.

### Upstream facts

The rescan re-ran the "already reported upstream" lookup for 400 repositories, which is
the per-run cap. Eight more repositories link an existing issue, 90 becomes 98, and two
existing links picked up a state or reaction change. Twenty-one were carrying a `symbol`
recorded before 1.14.0 re-dated the rules, so the soonest-breaking finding had changed
under them and they had been searched for the wrong name.

### The detection sentence read wrong when it was cut

`check_local.py` prints the first 400 characters of a rule message, which landed at
"proven to be a DeviceEntry", exactly the claim this release widens. The sentence now
says "a device entry, including a deleted or child device", which survives the cut. No
code changed and `rules_hash` does not move for a message.

## 1.14.0 — 2026-09-17

### `DeviceEntry.config_entries` is removed in 2027.10, not 2027.8

Home Assistant's 2026-09-15 post,
[DeviceEntry config entries deprecation](https://developers.home-assistant.io/blog/2026/09/15/device-entry-config-entries-deprecation),
moved the date the 2026-07-21 post had given: "The properties remain available to
custom integrations until Home Assistant Core 2027.10, two releases later than the
2027.8 given in the earlier post." `device-entry-config-entries` and
`device-entry-primary-config-entry` were still shipping 2027.8, which is 366 findings
across 216 repositories carrying a deadline two releases too early.

The same post is why three neighbouring rules did *not* move.
`device-registry-config-entries-field`,
`device-registry-config-entries-subentries-field` and
`device-registry-primary-config-entry-field` match a Lovelace card reading fields off
a WebSocket response, and the post says of itself: "This change only concerns the
Python properties... so WebSocket clients are not affected and see no new warnings",
and "Those fields are deprecated on their own schedule." That schedule is the
2026-08-19 post, still saying "they are scheduled for removal in Home Assistant Core
2027.8." So the 12 card findings keep 2027.8. A WebSocket field does not warn, so a
card author has no log to check the date against, and moving it would have been the
one wrong date nobody could catch.

### Rules can carry the release they start warning in

2027.10 is not the first thing a maintainer notices. Core PR #181949 lands in 2026.10
and makes the properties "report at runtime: core and core integrations raise
`RuntimeError`, custom integrations log a warning." Both releases matter and they are a
year apart, so a rule can now carry `reports_in` next to `breaks_in`:

    "breaks_in": "2027.10",
    "reports_in": "2026.10",

It is a second date, never a second deadline. Ordering, bucketing, retirement and
"breaks soonest" all key off `breaks_in` exactly as before, and a repository hit by a
true 2027.8 rule and a re-dated 2027.10 one appears under both with 2027.8 driving the
sort. A rule whose two releases are the same carries no `reports_in` at all: the value
is dropped where the rules are loaded, so no renderer ever has to decide when two dates
are really one, and every rule that had one date still renders exactly as it did.

The board prints "Logs a warning from Home Assistant 2026.10 (October 2026, about 20
days away)" under the rule; `index.json` carries `reports_in` on the rule; the sensor
carries it per finding, in the diagnostics and in the trimmed `findings` attribute, since
the near date is the one an automation has any reason to fire on; `check_local.py` says
it in the text output and folds it into the release cell of the job summary as
`2027.10 (warns from 2026.10)`; the RSS feed says it without a countdown.

### `modbus.get_hub`

New rule from the 2026-09-02 post: "As of Home Assistant Core 2026.10,
`modbus.get_hub` is deprecated. It will be removed in Home Assistant Core 2027.10."
The replacement is `async_get_unit`, and the post is blunt that "This is not a
one-to-one swap." Your config flow has to collect the host, port and unit id the user
used to write in the YAML hub, so the rule says that rather than naming a function and
leaving.

Core's own `report_usage` marker had already produced `core-call-get-hub` at the right
date with no source, no replacement and medium confidence. The hand-written rule
supersedes it. One repository in the catalogue calls it,
`wills106/homeassistant-solax-modbus`, on the same file and line as before.

### An upstream issue is about a symbol, not about a scan

The crawler records, per repository, whether the deprecation it found is already
reported in that repository's own issues. Carrying that fact across a rescan used to
require the new findings to equal the old ones exactly. Re-dating a rule changes
`breaks_in` on every finding it produced and superseding one changes `rule_id`, so this
release would have thrown away 216 repositories' worth of lookups and spent them again
against a 30-per-minute search API.

The comparison now asks what the fact is actually about, which is the symbol: the fact
stays while the repository still uses that symbol, and goes when it does not. Fixing it
in that direction also caught the bug pointing the other way. 41 repositories were
carrying an "already reported" link about `async_import_statistics` or
`async_add_external_statistics` with no such finding left, 34 of them with no findings
at all, kept since 1.13.0 removed those findings because an empty list equals an empty
list. Two of them were live wrong links on the published board. All 41 are gone.

`annotate` also picked the finding to search for with `min` over the release *string*,
where "2027.10" sorts before "2027.9". With 2027.10 populated for the first time, every
one of those 216 repositories would have been searched for the wrong symbol. Five more
release comparisons across the tools were sorting labels as text and are now numeric;
`check_local.py` was listing a 2027.10 finding above a 2027.9 one, which is the thing a
maintainer has least time for reported last.

### One truncation, used in five places

Every rule message quotes the post it came from, so the re-dated ones are long enough
to be cut everywhere they render. The cuts were slicing mid-word: the board read "in
the log unt source" and "reading eith source". There is now one `clip` in the rules
engine that cuts on a word boundary, and the board, the job summary, the text output,
the sensor's `details` and the feed's rule labels all use it. The feed used a
single-character ellipsis and now uses three dots like everywhere else, which shows
up on one prose rule's label.

The RSS feed carries the warning release too, worded without a countdown. An item is
written once and sits in a subscriber's reader for months, so it says "Logs a warning
from Home Assistant 2026.10 (October 2026)" and leaves "about 20 days away" to the
board, which is rebuilt daily.

### Clean and unreachable Lovelace cards were missing from the coverage count

`index.json` reported `repos_clean` and `repos_unreachable` as the length of two lists
that are keyed by integration domain. A Lovelace card has no domain, so all 756 clean
cards and 8 unreachable ones fell out of both numbers. The board never showed either,
but the README repeated the unreachable one. Counted off the per-category tallies
instead: 2 412 clean becomes 3 168, and 19 unreachable becomes 27. No finding changes.

### What the re-crawl measured

All 4 009 catalogue repositories were rescanned on Python 3.14, the same interpreter the
daily crawl uses. The control is the daily crawl's own pass over the same catalogue from
the same day on the old rules, so the two differ only in the rules.

| Release | Daily crawl | This release |
|---|---|---|
| 2026.10 | 13 | 13 |
| 2026.11 | 42 | 42 |
| 2027.5 | 16 | 16 |
| 2027.6 | 46 | 46 |
| 2027.7 | 29 | 29 |
| 2027.8 | 1 752 | 1 387 |
| 2027.9 | 258 | 258 |
| 2027.10 | 1 | 367 |

2 157 findings over 825 repositories becomes 2 158 over 826. Exactly 366 findings move
from 2027.8 to 2027.10, over 216 repositories, and nothing else moves release at all.
Two repositories changed what was found in them: `wills106/homeassistant-solax-modbus`,
where `core-call-get-hub` became `modbus-get-hub` on the same file and line, and
`hudsonbrendon/HA-drivvo`, which was unreachable for the daily crawl and answered for
this one. Every other repository in the catalogue reproduced its previous findings
place for place.

By rule, across the whole catalogue:

| Rule | Findings | Repositories | Removed in |
|---|---|---|---|
| `device-entry-config-entries` | 329 | 203 | 2027.10 |
| `device-entry-primary-config-entry` | 37 | 18 | 2027.10 |
| `device-registry-config-entries-field` | 11 | 11 | 2027.8 |
| `device-registry-primary-config-entry-field` | 1 | 1 | 2027.8 |
| `device-registry-config-entries-subentries-field` | 0 | 0 | 2027.8 |
| `modbus-get-hub` | 1 | 1 | 2027.10 |


## 1.13.0 — 2026-09-11

### The statistics metadata rules were reading a key as a keyword

`unit_class` and `mean_type` are keys of the `metadata` mapping that
`async_import_statistics` and `async_add_external_statistics` take as their
second argument. Neither function accepts a keyword by those names, so
`async_import_statistics(hass, metadata, statistics, unit_class="energy")` is
not code anybody can write. The extractor read core's sentence, "doesn't
specify unit_class when calling async_import_statistics", as a keyword name
and built a `call_missing_kwarg` matcher out of it. A keyword that cannot be
passed is a keyword that is always missing, so the rule fired on every call
site in the catalogue, the ones that set both keys correctly included.

Two maintainers reported it: ReikanYsora/Helios-Forecast#38 on 12 August, and
barisdemirdelen/homeassistant-greenchoice#66 on 11 September with the code
that proves it. Helios-Forecast had already restructured its metadata so that
a static scanner would see the keys, with a comment saying so, and the board
flagged it anyway.

Measured against the 206 findings 1.11.0 shipped over 96 integrations, 26
stand. Of the rest, 103 are call sites where the key or the keyword is
provably set, and 74 are mappings the scanner cannot read in full, where "not
visible here" was being reported as "missing". The last 3 are in a file that
needs core's own Python 3.14 to parse, so the crawler judges them and this
machine did not.

The new matcher reads the mapping instead of the call. A dict literal, a
`StatisticMetaData(...)` constructor, or a local or module-level name that
resolves to one of those is readable, and a key written anywhere in it counts
as set, value or not, because presence is what core tests for. A mapping
spread from `**`, built by a helper, mutated through `update()`, subscripted
with a computed key or handed in as a parameter is not readable, and nothing
unreadable is ever a finding.

    {"type": "call_missing_arg_key", "names": ["async_import_statistics"],
     "modules": ["homeassistant.components.recorder.statistics"],
     "key": "unit_class", "arg": "metadata", "arg_index": 1,
     "constructors": ["StatisticMetaData"]}

The extractor no longer derives any of this from the prose. It reads the `if`
the marker sits under: `if "unit_class" not in metadata` is a mapping key, and
`if new_unit_of_measurement is not UNDEFINED and new_unit_class is UNDEFINED`
is a real keyword whose check is only armed when a new unit of measurement
comes with it, which `call_missing_kwarg` now carries as `requires`. Renaming
a statistic with `async_update_statistics_metadata` and no new unit was never
a problem and is no longer reported. A guard that fits neither shape produces
prose with no matcher and shows up in `discarded_markers` as
`unreadable_guard`.

Taking the target from the enclosing `def` rather than the sentence also fixes
a rule that was missing entirely. Core's `mean_type` marker inside
`async_add_external_statistics` says "when calling async_import_statistics",
its own copy-paste, so both markers folded into one rule and the external
half was invisible: 16 real findings in the same corpus that 1.11.0 never
reported. There are now five statistics rules where there were four, and their
ids changed with their meaning.

`ENGINE_VERSION` is 10, which queues every repository for a rescan.

## 1.12.0 — 2026-09-07

### The device registry's containers, where the attribute is fine and the use is not

Home Assistant's 24 August follow-up post deprecated three more things on the
device registry, and one of them does not fit any matcher the radar had.
`DeviceRegistry.devices` is still there and still supported. What breaks in
2027.9 is *using it as a mapping*: "Using it as a mapping -- subscription,
`.get()`, `.values()`, `.keys()`, or membership by device id (`device_id in
registry.devices`) -- is deprecated." Iterating the same attribute is the
blessed replacement. Core's own code says exactly this and says it precisely:
`devices` now returns a `_DeprecatedDeviceRegistryItemsView` whose
`__getitem__`, `__contains__` and `__getattr__` call `report_usage`, while
`__iter__` and `__len__` do not.

An `attr_access` rule on `devices` would have flagged every `for device in
reg.devices` in the catalogue, which is the code people are being told to
write. So the new matcher kind names the use, not the attribute.

    {"type": "container_use", "container": "devices",
     "uses": ["subscript", "method", "membership"],
     "methods": ["get", "values", "keys", "items", "get_entry", "get_device"],
     "module": "homeassistant.helpers.device_registry",
     "registry_factory": "async_get", "registry_types": ["DeviceRegistry"]}

`reg.devices[device_id]`, `reg.devices.get(x)` and `.values()` are findings.
`for d in reg.devices`, `len(reg.devices)`, `list(reg.devices)` and handing the
view to somebody else are not, because none of them reaches a reporting method.
Membership is the one judgement call: core reports it only when the operand is
a `str`, and `device_entry in reg.devices` is the supported value test, but
nothing in a single file proves which one you wrote. The rule fires on a string
literal or on a name or attribute ending `_id`, which is how this ecosystem
spells a device id, and stays quiet otherwise. That undercounts, deliberately.

`deleted_devices` is the simpler case. Core deprecated the whole attribute,
"there is no supported public use", so the rule takes `uses: ["any"]` and any
read of it on a proved registry is a finding.

Both rules only fire on a receiver the file proves is a `DeviceRegistry`, the
same proof `device-entry-config-entries` has used since 1.5.0. `devices` is a
field on half the coordinators in this ecosystem and a rule that trusted the
spelling would be useless.

`ENGINE_VERSION` is 9, which queues every repository for a rescan.

### One walker, two matchers

The receiver proof is about a hundred lines of scope inference: parameters
resolved through annotations, walrus bindings, a registry kept on `self`,
shadowing, closures inheriting their enclosing scope. Copying it for the new
matcher would have been the obvious move and the wrong one. It is now
`_walk_typed_scopes(matcher, tree, imports)`, a generator yielding
`(node, receivers, entries)`, and both matchers consume it. What they differ on
is which node shapes count, which is the only part worth writing twice.

That is a refactor of shipped matching code, so it was measured rather than
argued. `match_source` was recorded over every rule in `data/rules.json`
against core's own 10 090 Python files plus every fixture in the repository,
through the 1.11.0 engine and through this one. The two outputs are byte for
byte identical, 293 findings each, 34 of them on the rule the walker was
extracted from. The same corpus covers the early-out below.

`container_use` skips any file whose imports cannot reach
`homeassistant.helpers.device_registry` at all, because its receiver can only
be proved through the import map. Without it the three receiver-aware rules
walked every file three times and the engine got 23% slower on a 2 000-file
core scan, which the integration would have paid for on the user's own
hardware. `attr_access_typed` deliberately does not take the same shortcut:
its `entry_params` proves a parameter from the platform contract, with no
import involved.

### Five keywords, and the dict literal that is not matched

`default_manufacturer`, `default_model` and `default_name` are deprecated on
`DeviceInfo`, with the plain `manufacturer`, `model` and `name` as the
replacement. `created_at` and `modified_at` "never had any effect, the values
were ignored", so the fix is to delete the argument. All five ship as
`call_kwarg` rules on `DeviceInfo(...)` and `async_get_or_create(...)`, the
same shape `device-info-via-device` has had since it was written.

They match the call forms only. A plain `{"default_name": ...}` dict literal
handed to something else is not matched, because nothing in the file proves
that dict is device info, and each rule says so in its own message rather than
leaving an author to guess why their code scanned clean.

One thing is not deduplicated on purpose. `registry.devices[x].config_entries`
now fires both the new 2027.9 container rule and the existing 2027.8
`device-entry-config-entries`. Those are two removals, in two releases, needing
two different edits. Collapsing them would hide the earlier deadline.

### Core's prose rules yield to the hand-written ones

Core carries markers for both container deprecations, and the extractor turned
them into prose rules with no matcher: `core-prose-uses-device-registry-devices-as-a-mapping-...`
and `core-prose-accesses-device-registry-deleted-devices-...`. With a real
matcher shipping for the same deprecation, the board was about to show each of
them twice, once with advice and once without. A manual rule can now name the
ids it replaces in `supersedes`, and the merge drops them, logging it the way
the existing coverage drop already does.

### Two rules that could never have fired

`data/rules.json` shipped `core-call-async-get-or-create-a`, matchable, looking
for `async_get_or_create(a=...)`. And `core-call-async-update-device-one`,
matchable, looking for `async_update_device(one=...)`. Nobody writes those.
The extractor reads "calls X with Y" out of core's prose, and core writes
"calls `device_registry.async_get_or_create` with a `via_device` referencing
the device itself", so the regex lifted the article. Two of the fifty-eight
matchable rules 1.11.0 published were dead, and the count said otherwise.

A derived keyword now has to be plausible as a Python one. Never a stopword
(`a`, `an`, `the`, `one`, `both`, `either`, `any`, `its`, `this`, `some`,
`no`), and if it is under four characters or carries no underscore it has to
appear verbatim as a parameter name somewhere in the same core file. That is
what keeps `unit_class` and a genuinely short keyword like `hass`, and what
`the` can never satisfy. Rejected markers are published as prose, and counted:
`counts.markers_discarded` goes from 1 to 3, with the symbol, the reason and
the core line in `discarded_markers`, so the gap is a number rather than a
silence.

Regenerating `data/rules.json` from the same core tarball
(`a556b8e9c5c6...`, core dev 2026.10) changes exactly eleven rules: the seven
added, the two superseded prose rules dropped, and the two dead matchers turned
into prose. Every other rule is byte for byte what 1.11.0 published.

### The crawl waits on the network, so it now waits in parallel and only once

Rescanning the catalogue for this release measured where the time goes: about
nine minutes of CPU across two and a half hours of wall clock, one tarball at a
time, for 4 009 repositories. The scanner was never the bottleneck. Every
rules or engine change requeues the whole catalogue, and each of those was a
day of re-downloading bytes that had not changed.

Three things, each proved on its own.

`tools/scan.py` keeps every tag tarball it downloads under `.cache/tarballs/`
and reads it from there next time. A tag never moves, so a cached one is right
for as long as the catalogue points at it; branches are never cached. A full
rescan with a warm cache is a local job of minutes. CI passes
`--no-tarball-cache`, because a fresh runner would spend longer uploading the
cache than it saved.

Downloads run `--workers` at a time (default 8), ahead of the scan, with at
most twice that many tarballs in memory. The scan itself stays on the main
thread in catalogue order, so the log, the checkpoints and the clean stop on a
429 are exactly what they were. `scan_repo` judges a download made ahead the
same way it judges its own: the exception, if there was one, is handed over
rather than raised early.

The engine now checks a file's text before it walks it. Every Python matcher
fires on an identifier from its own list, and an identifier the parser saw is
a substring of the text it parsed, so a file with none of them cannot match
and the walk is skipped. On the 2 000-file core scan used to measure the
`container_use` early-out, the whole 1.12.0 rule set went from 31.1 seconds to
3.6, with the same 27 findings. The receiver-aware walkers were the cost, and
they now run only on files that name the thing they are looking for. The two
byte-for-byte corpus diffs above were rerun with this in place, over 10 098
files: 293 findings through the 1.11.0 engine and the 1.12.0 rule set adds 16
more on core's own source, and not one file differs.

### What the re-crawl measured

`ENGINE_VERSION` 9 requeues every catalogue repository, and all 4 009 were
rescanned for this release, on the same Python 3.14 the daily crawl uses. The
control is unusually good: the daily crawl published its own pass over the same
catalogue the same day, on the old rules, so the two differ only in the rules.

| Release | Daily crawl | This release |
|---|---|---|
| 2026.10 | 14 | 14 |
| 2026.11 | 206 | 206 |
| 2027.5 | 16 | 16 |
| 2027.6 | 55 | 55 |
| 2027.7 | 36 | 36 |
| 2027.8 | 1 882 | 1 887 |
| 2027.9 | 0 | 289 |
| 2027.10 | 1 | 1 |

Every release already on the board has exactly the count it had, and not one
finding on an unchanged tag was lost, checked pairwise across all 3 981
repositories scanned both times. The five extra on 2027.8 are two
`Chance-Konstruktion` repositories that were unreachable for the daily crawl
and answered for this one, on the same tags. Everything else new is 2027.9:
289 findings across 142 repositories. Affected repositories go from 871 to 922;
matchable rules from 58 to 63.

By rule, across the whole catalogue:

| Rule | Findings | Repositories |
|---|---|---|
| `device-registry-devices-mapping` | 259 | 132 |
| `device-info-default-name` | 10 | 7 |
| `device-registry-deleted-devices` | 9 | 4 |
| `device-info-default-manufacturer` | 7 | 5 |
| `device-info-default-model` | 4 | 4 |
| `device-info-created-at` | 0 | 0 |
| `device-info-modified-at` | 0 | 0 |

`created_at` and `modified_at` find nothing across 4 009 repositories. Nobody
passes them, which is what core's own note that they never had any effect would
predict. The rules stay, because a matcher that never fires costs nothing and
missing the one integration that does costs a breakage in 2027.9, but the board
will show them at zero and that is the honest number.

Six hits were checked by hand against the raw published source, not against the
crawler's record of it:

* `AlexxIT/XiaomiGateway3` v4.2.2, `hass/hass_utils.py:226`:
  `for device in registry.devices.values():` on `registry =
  device_registry.async_get(hass)`. Dropping `.values()` is the whole fix.
* `MacSiem/ha-baby-tracker` v5.0.15, `websocket_api.py:54`: the same idiom.
* `mxshmh/ha-metric` v1.0.0, `manager.py:208`:
  `device_registry.devices.get(reg_entry.device_id)`, which becomes
  `device_registry.async_get(...)`.
* `pyalarmdotcom/alarmdotcom` v3.0.15, `__init__.py:94` and `:98`: iterates
  `device_registry.deleted_devices.values()`, then
  `del device_registry.deleted_devices[...]`. Neither has a replacement; that is
  registry bookkeeping the integration should not be doing.
* `gcobb321/icloud3` v3.5.1, `utils/entity_io.py:388`:
  `if device_id not in device_reg.deleted_devices:`.
* `tomaae/homeassistant-mikrotik_router` v2.2, `entity.py:278` and `:288`:
  `DeviceInfo(default_name=..., default_manufacturer=..., via_device=...)`,
  which is two 2027.9 findings and a 2027.8 one on the same line.

The first pass of that rescan was wrong, and the pairwise check is what caught
it. It ran on Python 3.11 while the rules were extracted on 3.14, so 1 519 files
using newer syntax (`except A, B:` is 3.14, `type X = ...` is 3.12) failed to
parse and were skipped, and 216 findings on unchanged tags disappeared without a
word. The crawler now says so when its interpreter is older than the rule set's.


## 1.11.0 — 2026-09-03

### Short deprecated names are matchable when they are scoped to a base class

Home Assistant 2026.9 removed `battery_level` from the base vacuum entity on
2 September, and the radar had never warned a single integration author about
it. Not because the marker was missing from core, but because `battery_level`
is thirteen characters. `tools/extract_rules.py` refuses to build a matcher
from a bare symbol under eighteen, for the good reason that a rule on
`async_listen` or `battery_level` alone fires on every helper in the ecosystem
that happens to share the word. The gate was right and the consequence was
that a whole class of removal was invisible.

The engine already had the answer. An `attr` matcher takes `in_class_base`,
"the enclosing class must derive from one of these", and the hand-written
device tracker rules have used it since 1.0.0. What was missing was on the
extraction side: nothing derived that scope from core's own source. It does
now. When a marker sits on a property of a Home Assistant entity base class,
the rule records the class alongside the symbol and emits

    {"type": "attr", "names": ["battery_level"],
     "in_class_base": ["StateVacuumEntity"]}

A symbol pinned to the class it is deprecated on is no longer bare, so the
eighteen-character gate does not apply to it. Bare symbols still go through
the gate and the denylist exactly as before, and no existing rule changed:
regenerating `data/rules.json` against the same core tarball produces byte-
identical output for every rule that was already there.

Core does not always name the attribute at the marker. The vacuum warning
lives in a private `_report_deprecated_battery_properties(property)` and the
names reach it as string literals from a sibling call site in the same class,
which is why nothing textual ever found them. The extractor reads those call
sites, so one marker becomes one rule per attribute it names. Run against the
real core 2026.8 source, it produces `core-attr-statevacuumentity-battery-level`
and `core-attr-statevacuumentity-battery-icon`, the two rules that would have
warned vacuum authors in the month before the removal landed. Run over the
twelve vacuum integrations in the HACS catalogue, those rules find
`Jezza34000/homeassistant_weback_component` v1.0.11, whose
`WebackVacuumRobot(StateVacuumEntity)` still declares both properties, and
report nothing on the other eleven.

Scoping is deliberately narrow. It only applies to classes integrations are
meant to subclass, which Home Assistant names `<Domain>Entity`. `ConfigFlow`,
`DeviceRegistry` and `TemperatureConverter` all carry markers of their own and
nobody overrides them, so a scoped rule there would be a matcher that can never
match.

### A call pinned to its module does not need the length gate either

The eighteen-character gate predates module pinning. Since the dolphin false
positive in 1.0.0 every auto-derived `call` matcher carries the core module
that defines the function, and the engine refuses a bare call that was not
imported from that exact module, so a rule for `is_closed` pinned to
`homeassistant.components.cover` cannot fire on anybody's own `is_closed`.
The import graph already proves what the gate was guessing at. `import_from`
rules have skipped the gate on that argument since 1.6.0; call matchers now do
too, and only the denylist still applies to them. The gate is left with the
one case that has no proof, a deprecated class name, which is `InfraredEntity`
on today's dev.

That turns four announced removals from prose into matchers:
`cover.is_closed` (2027.10), `modbus.get_hub` (2027.10),
`labs.helpers.async_listen` (2027.3) and
`TemperatureConverter.convert_interval` (2026.12). On the re-crawl one of them
found something at once: `wills106/homeassistant-solax-modbus` 2026.08.2 does
`from homeassistant.components.modbus import get_hub` and calls it at
`modbus_transport.py:31`, which puts 2027.10 on the board for the first time. A deprecated method is
pinned to its class as well as its module, which is what lets
`TemperatureConverter.convert_interval(...)` resolve; the same pin now applies
to `FlowHandler.show_advanced_options`, which had never matched anything.

Merging then had to learn one thing. The extracted `core-call-async-get-device`
matches the same calls as the hand-written `device-registry-async-get-device`,
and both firing would report every line twice. A core rule whose matcher
covers the same calls as a manual one is dropped at merge time, and the crawl
log says which.

### `in_class_base` resolves an aliased base (engine 8)

`from homeassistant.components.vacuum import StateVacuumEntity as Base` made
the class invisible to a scoped rule: the base list said `Base` and the matcher
was looking for `StateVacuumEntity`. Base names are now resolved through the
file's import map first, which also covers `classbase` rules. A relative import
is deliberately not resolved, on the same reasoning that already keeps
`from .my_registry import async_get_device` out of the device registry rule.

That gap was real, and the re-crawl proves it. `al-one/hass-xiaomi-miot` v1.1.4
declares `class XiaoxunWatchTrackerEntity(MiotTrackerEntity)` and, four lines
of file above, `class MiotTrackerEntity(MiotEntity, BaseTrackerEntity)`. The
subclass sets `_attr_location_name` at `device_tracker.py:228`, which no
version before this one reported: `XiaoxunWatchTrackerEntity` names no base the
rule knows, and its own base is in the same file. Same tag, same rule, one more
finding.

A scoped rule now also follows one level of local subclassing, so

    class BaseVacuum(StateVacuumEntity): ...
    class MyVacuum(BaseVacuum):
        @property
        def battery_level(self): ...

is a finding. A chain that leaves the file is not followed: nothing in the file
proves what `from .base import BaseVacuum` derives from, and undercounting is
the side to be wrong on.

`ENGINE_VERSION` is 8, which queues every repository for a rescan.

### What the re-crawl measured

`ENGINE_VERSION` 8 and the wider rule set each requeue every catalogue
repository, and all 4 009 were rescanned locally for this release. The daily
crawl happened to run the previous rule set over the same 4 009 repositories
the same morning, which makes the comparison unusually clean: same catalogue,
same tags, same day, different rules.

| Release | Before | After |
|---|---|---|
| 2026.10 | 11 | 11 |
| 2026.11 | 96 | 96 |
| 2027.5 | 11 | 11 |
| 2027.6 | 51 | 51 |
| 2027.7 | 29 | 29 |
| 2027.8 | 742 | 742 |
| 2027.10 | 0 | 1 |

880 affected repositories both times; 2 272 findings from 2 270. The two new
findings are exactly the two described above, `hass-xiaomi-miot` at
`device_tracker.py:228` and `solax-modbus` at `modbus_transport.py:31`, and
nothing that was found before is lost. Matchable rules go from 54 to 58;
published rules from 118 to 117, because one core rule now yields to the
hand-written twin that already covered it.

### The board says how much the gate costs

Every marker the length gate or the denylist drops is now counted during
extraction and published as `counts.markers_discarded` in `rules.json`, with
the symbol, the reason and the core line in `discarded_markers`. The board and
the README carry the total, minus any symbol a hand-written rule already covers,
so "removals with no detector" is no longer the only visible gap.
`tools/check_local.py` states the same thing about the rule set it ran, so an
author reading "OK" knows how much was looked for.

### The integration searches for the name someone would paste

A repair's "see whether it is already reported" link searched the repository
for the rule's whole symbol, and `StateVacuumEntity.battery_level` or
`async_import_statistics(missing unit_class)` finds nothing anyone wrote in an
issue title. The crawler already reduced a symbol to its bare name for its own
lookup; that helper lives in the shared engine now and the integration uses it
too.

## 1.10.0 — 2026-08-28

### Rules for the release in RC no longer retire a week early (#46)

The crawler read the current core version off core's dev branch, and dev bumps
to N+1 as soon as the N branch is cut, about two weeks before N ships. So
while a release is in RC, dev is two ahead of what anybody runs, and every
rule breaking in the RC release read as already shipped and dropped out of the
scan and the board. That is the one week a user still has time to act, which
made it the worst possible moment for a warning tool to go quiet. This cycle
that silently removed all ten 2026.9 rules while 2026.9 had not shipped.

Pending-ness is now measured against the newest release that actually shipped,
read from PyPI (`info.version` of the `homeassistant` package) and cached on
disk for six hours. A rule breaking in the release currently in RC stays
listed until that release is really out, then drops as before. `rules.json`
and the index record `latest_release` and the `pending_floor` the filters
used, so a consumer can see which comparison produced the file.

When PyPI is unreachable, answers something that is not a released calendar
version, or the run is offline, the last release it did answer is reused if
one is remembered, and otherwise the floor becomes dev minus one, the simpler
heuristic from #46. Both directions can only over-show: a just-shipped release
stays on the board for the rest of the month rather than an unshipped one
vanishing. Every run that degrades this way says so in its output instead of
doing it silently.

Reusing the remembered release matters more than it first looks. The floor
feeds `rules_hash`, and in an ordinary cycle the dev-minus-one floor sits one
release below the real one, so a single failed request would change the active
rule set, queue all 3 940 repositories for a rescan, and reverse itself the
next day. The daily crawl caches `.cache/` but the entry is always older than
its six-hour TTL by the time the next run starts, so this was the common path,
not a rare one. A remembered release is only used when its floor is no lower
than dev minus one, so a long-dead cache can never make things worse.

The board's last tile used to read "2026.10 core version", which is the dev
branch the rules came from and names a release nobody can install. It now
reads the latest released version instead.

### The board names the release that is in RC (#46)

Knowing the latest release makes the RC window itself visible, and that is the
week this issue is about. PyPI's response already lists every version it has,
so `2026.9.0b1` published alongside a newest release of `2026.8.3` says 2026.9
is in its candidate period. No extra request: the same payload was being
fetched and the pre-release list thrown away.

The board carries a "2026.9 in release candidate" tile, the crawl logs it, and
`index.json` publishes `rc_release` so any consumer can say "this ships in
days" rather than just naming a release. An RC is only claimed from a live
lookup or a fresh cache, never from a degraded one, since a remembered
candidate may have shipped in the meantime.

`index.json` also gained `pending_floor` and `pending_floor_source`. The
degradation was previously visible only to whoever read the crawl log; now the
published artifact says which comparison produced it. Both are additive, and
the shipped 1.9.1 integration was run against the new payload to prove it.

The dev-branch read stays for what it is actually for (which tarball was
scanned, the rule extraction itself); only the shipped/pending comparison
moved. Regression tests pin all three states: dev one ahead (nothing
changes), dev two ahead with the RC rule kept in a real scan, and the offline
fallback, including the 2026.12 to 2027.1 year boundary.

## 1.9.1 — 2026-08-24

Marketplace metadata only. No code change, and the action behaves identically.

`action.yml` shipped a 142-character `description`, and **GitHub Marketplace
rejects 125 or more**. That limit is only reported on the release page, after
ticking "Publish this Action to the GitHub Marketplace", so it passed every
check in CI and blocked the listing at the one point nobody automates. The
release page validated the name, icon, colour and README fine and failed on
this alone.

Shortened to 115 characters, keeping both halves of the point (what it finds,
and which release). `tests/test_action.py` now pins the limit, the nine
allowed branding colours and the thirteen Feather icons GitHub excludes, so the
next person to touch this metadata finds out in `pytest` rather than on the
release page.

Marketplace validates `action.yml` as of the release's **tag**, so the fix
needed its own tag rather than a correction on `main`. `@v1.9.0` still works as
an action; it just cannot be listed.

## 1.9.0 — 2026-08-24

### Core's other way of announcing a removal is now read (#25)

The rule extractor read `report_usage(..., breaks_in_ha_version=)` and nothing
else. Core has a second mechanism with no `breaks_in_ha_version` anywhere in
it:

```python
_DEPRECATED_TrackerEntity = DeprecatedAlias(
    _TrackerEntity, "homeassistant.components.device_tracker.TrackerEntity", "2027.6"
)
__getattr__ = partial(check_if_deprecated_constant, module_globals=globals())
```

The warning fires on the *import*. The rule set had never seen any of it.

Found by running it. 60 affected integrations in a real Home Assistant
container, with a fabricated config entry each so the code actually loads, and
the resulting deprecation log diffed against the scanner. 9 of 11 observations
already matched a finding. Both misses were this.

* **12 new rules**, every one carrying a future release: 5 in 2027.6
  (`TrackerEntity`, `ScannerEntity`, `BaseTrackerEntity`,
  `TrackerEntityDescription`, `SourceType` from
  `device_tracker.config_entry`) and 7 in 2027.8 (the `CONCENTRATION_*`
  constants from `homeassistant.const`).
* **A tenth matcher type, `import_from`**, keyed on the deprecating module
  rather than the symbol. That distinction is the whole rule: `colota` and
  `comma_ai` import `TrackerEntity` from the *replacement* path, which is the
  fix, and Home Assistant logged nothing for them. Matching the name alone
  would have flagged correct code.
* **`high` confidence.** A named import from an exact module has no receiver
  to infer and nothing to collide with, so the 18-character gate that protects
  auto-derived call matchers does not apply.
* On the 61-integration audit sample this is **13 findings across 7
  integrations**, and it catches exactly the two Home Assistant warned about.

`ENGINE_VERSION` goes to 7. The new rules change `rules_hash` anyway, so the
crawl re-scans the catalogue either way; the bump keeps the engine's identity
honest about it.

### A local "clean" only speaks for the rules it could run

`report.py` let a local scan's `clean` verdict beat an index finding whenever
the scan had run any rules at all. That is right when the local engine looked
for the rule and did not find it: the installed code is newer than the tag the
crawler scanned. It is wrong when the engine could not look at all.

An installed integration carries a vendored `rules_engine.py`. `Rule.matchable`
is `self.match.get("type") in MATCHER_TYPES`, so the day the index ships a
matcher type an installed copy predates, that copy silently skips the rule,
finds nothing, reports `clean`, and the index's finding was thrown away. The
user is told an integration is fine while the index says it breaks in 2027.6.
This is the false-all-clear class #22 recorded as a trap, and it is why #22
concluded that narrowing a rule could not afford a new matcher type.

The local scan now reports `rule_ids`, the rules it actually ran, and any index
finding whose rule is not in that list survives, attributed to the index. A
domain can now carry a local finding and an index finding at once and is still
listed once.

This removes the constraint rather than working around it: a new matcher type
is safe to ship once installs are on this, in either direction.

Found by the #25 audit, which needs a new matcher type to cover the
`DeprecatedAlias` class of removal and walked straight into it.

### The scanner runs in an integration author's CI (#21)

Every finding this project produces lands on a *user*, and a user cannot fix an
integration they did not write. `action.yml` puts the same scan in the
maintainer's own pull requests, where it reaches the one person who can act on
it.

```yaml
- uses: Booyaka101/hass-breakage-radar@v1.9.0
```

* **It annotates, it does not fail, by default.** A removal scheduled for
  2027.8 turning an unrelated pull request red is how a check gets deleted
  from a workflow file, and then it is not there for the one landing next
  month either. `fail-on: imminent` gates on what is already released or
  within `window-days` (90 by default, the same horizon the board leads with);
  `fail-on: any` is the strict release gate. The CLI still defaults to `any`,
  because a release gate is what it was already being used as.
* **Annotations and a job summary, not one or the other.** GitHub displays 10
  annotations per level per step and 50 per job, so thirty findings would show
  as ten and read as though that was all of them. The summary table carries
  every one. A finding that will fail the job is an `error`, the rest are
  `warning`s, which also puts them on separate display budgets.
* **Rules are pinned to the tag you pin.** `rules: pinned` (the default) reads
  the rule set committed at that tag, so there is no network call in anyone
  else's CI. `rules: index` fetches the published index instead, for rules
  that stay current without a version bump. The daily crawl rewrites
  `data/rules.json`, so pin an exact tag rather than a moving major.
* **Card repositories work too, unasked.** `tools/check_local.py` now reads a
  checkout without `custom_components/` as a Lovelace card repository and
  scans its JavaScript wherever it lives, deduplicating `src` against `dist`
  the way the crawler does. It used to exit 2 on all 748 plugin repositories
  in the catalogue, which would have made the action useless to every one of
  them.
* **Nothing scannable is still not clean.** A card repository whose only file
  is a minified bundle exits 2, not 0. The action's own self-test in CI
  asserts that, along with the clean, annotated, gated and card cases, by
  running the action against this repository's fixtures.

`scan_sources()` in `rules_engine.py` is the one place that decides what a
repository's Python and JavaScript add up to. The crawler reading a tarball and
the self-check reading a directory now differ only in where the bytes come
from, so a repository gets the same verdict whichever side looked at it.
Verified as a no-op on the crawler over 16 fixture repositories covering both
category branches and both status branches: identical records and findings.

### Board and README

* **The board states its own coverage gap
  ([#24](https://github.com/Booyaka101/hass-breakage-radar/issues/24)).** A new
  `removals with no detector` tile next to `active rules`, and a footer line
  spelling out what it means: at the time of writing 41 of the 98 announced
  removals have a matcher behind them, the other 57 are carried for their
  deadline only, so a repository with no findings has not been checked against
  those 57. Sourced
  from the `coverage` object already in `index.json`, so the numbers move with
  the daily crawl.
* **README answers the two questions the launch thread kept asking
  ([#23](https://github.com/Booyaka101/hass-breakage-radar/issues/23)).** How
  this differs from Spook, which inspects a running instance for what is wrong
  now and never reads integration source, and from reading
  `home-assistant.log`, which is a real answer for code that actually ran and
  silent about every branch that did not.

## 1.8.0 — 2026-08-22

### The board answers when, not just what (#3)

The second half of [#3](https://github.com/Booyaka101/hass-breakage-radar/issues/3):
1.3.0 gave the Home Assistant integration a dated schedule, but the public
board still grouped everything under bare version headings with no calendar
date anywhere. Now:

* **Three sections instead of one flat list**: anything already past its
  release date, then **Breaking within 90 days**, then everything later
  collapsed behind a `Later (633 repositories)` disclosure. A release exactly
  90 days out counts as within the window, and past releases sort newest
  first. An empty section is not rendered.
* **Every release heading carries its date and the time remaining**:
  `Home Assistant 2026.10 - 7 October 2026 - in 46 days`. The date is the
  first Wednesday of the month, Home Assistant's published schedule, computed
  by the same `release_estimated_date` the integration has used since 1.2.1
  rather than a second copy. The function now lives in `schedule.py`, vendored
  into both halves the way `rules_engine.py` is and pinned byte-identical by
  a test.
* **A hero line under the tiles**: "99 integrations break within the next
  90 days". It counts each repository once, by its earliest deadline, as does
  the `Later` count; the per-release tables still list a repository under
  every release it has a finding in, so the tables sum to more than the
  headline on purpose.
* **`index.json` carries the dates as data**: `release_date` (ISO) and
  `days_until` on every affected entry, and a top-level `release_dates` map
  per release, all computed against `generated_utc` so anyone recomputing
  gets the same integers. The index stays schema 1: the fields are additive,
  like `upstream` in 1.4.0, because every installed copy of the integration
  rejects any other schema number outright.
* **Feed item titles carry the date too**: `Home Assistant 2026.10 -
  7 October 2026`. The date never moves for a given release, so titles stay
  stable in readers.
* A release label that does not map to a date is listed under its own
  heading with a note, never dropped. Same rule as everywhere else here:
  nothing silently disappears.

Nothing changed in the integration beyond the `schedule.py` refactor, which
is behaviour-neutral and covered by the existing tests.

## 1.7.0 — 2026-08-20

### Lovelace cards are now covered

On 2026-08-19 Home Assistant [deprecated parts of the device registry
WebSocket API](https://developers.home-assistant.io/blog/2026/08/19/device-registry-websocket-api-changes/):
the device fields `config_entries`, `config_entries_subentries` and
`primary_config_entry` are replaced by `config_entry_id` and
`config_subentry_id` and removed in Core 2027.8, and the command
`config/device_registry/remove_config_entry` is replaced by
`config/device_registry/remove` and removed in Core 2027.9. That breaks
WebSocket clients rather than Python integrations, and the population that
breaks is HACS Lovelace cards, which nothing here looked at.

Now covered end to end:

* **The crawl takes the HACS plugin category** alongside integrations, from
  `data-v2.hacs.xyz/plugin/data.json` with the same `hacs/default` fallback.
  The catalogue is schema 2: every entry carries `category`, and plugins carry
  `domain: null`. 728 plugin repositories on the first fetch.
* **A tenth matcher kind, `js`**, for `.js`/`.ts`/`.mjs` source. Not a parser:
  an anchored token match, run only after `//` and `/* */` comments are
  stripped, and only in files that demonstrably talk to the WebSocket API
  (`callWS`, `sendMessagePromise`, `subscribeDeviceRegistry`, or a
  `config/device_registry` string). A card that only mentions a field in a doc
  comment can never match, and neither can a URL path segment: the first live
  crawl flagged `config_entries` inside the REST path
  `"config/config_entries/flow"` on a real card, so `/` joined the anchor's
  exclusions and that case is pinned as a test. Installs older than 1.5.0 read
  the same index and silently skip the unknown matcher kind, as they did when
  `attr_access_typed` shipped.
* **Four rules carry the blog post's exact replacement mapping**:
  `config_entries` -> `config_entry_id` (2027.8), `config_entries_subentries`
  -> `config_subentry_id` (2027.8), `primary_config_entry` ->
  `config_entry_id` (2027.8), and the remove command ->
  `config/device_registry/remove` (2027.9). All four classify as `upcoming`,
  never `broken_now`: core derives the old fields from the new ones until the
  removal, so nothing is broken today.
* **Minified bundles are skipped and counted**, not guessed at: a `.min.js`
  name or any line over 5000 characters, plus `node_modules` and vendored
  paths, are recorded as `skipped_minified` and `skipped_vendor` per
  repository and in the index coverage, so the card coverage number stays
  honest. Many card repositories publish only a dist bundle. A TypeScript card
  that also ships its compiled bundle is deduplicated to one finding per rule,
  pointing at the source file.
* **The board gained a category facet**: integrations and cards get their own
  counts, a filter, and a skipped-bundles tile.
* **The integration scans `www/community/**`**, where HACS installs cards,
  with the same js rules, and raises the same `broken_now` / `imminent` /
  `upcoming` Repairs issues with the card name in the title. A card installed
  only as a minified bundle falls back to the index's verdict on its source
  repository, joined on the repository basename, and is reported as not
  analysed rather than clean when neither side has one.

`ENGINE_VERSION` is 6, so the daily crawl rescans the full catalogue.

### `DeviceRegistry.async_get_device` is rated high confidence

### `DeviceRegistry.async_get_device` is rated high confidence

That rule is the single biggest in the set, 609 findings across 340
repositories, 36% of everything the crawl reports. It shipped at medium, which
means the board's "High only" filter hid all of it.

Checked before changing it: 197 findings across 100 of those repositories were
verified against the source at the tag that was scanned. All 197 are genuine,
none is a false positive. That sits on top of the 1.3.1 pass, which
hand-checked 45 findings, fixed the one error class with `not_awaited` and
re-scanned 36 repositories at zero. With no failures in 197, the upper bound
on the false positive rate is about 1.5%.

Considered and rejected: rewriting the matcher to prove the receiver is a
`DeviceRegistry`, the way `attr_access_typed` does for `DeviceEntry`. The rule
is already accurate, so that would have cost recall for nothing. It would also
have needed a new matcher type, and an install running an older engine skips
an unknown type, which for a rule that currently matches means a local scan
reporting clean over an index finding. Widening a rule can afford a new
matcher type; narrowing one cannot.

The board now takes each finding's confidence from the rule rather than from
the crawl record. `rules_hash` deliberately ignores confidence, so a re-rating
never invalidates a cached scan and would otherwise have sat unpublished until
each repository happened to be scanned again. Verified as a no-op on the
current crawl: all 1 695 findings already agree with their rule.

## 1.6.1 — 2026-08-19

### The feed carries releases instead of bookmarks

`feed.xml` published one item per rule, titled `2027.8: <symbol>` with a
sentence of description and a link into home-assistant/core. A reader showed
that as sixty bookmarks. Each item is now a Home Assistant release, carrying
what that release removes and which HACS integrations still use it, and
linking to that release's section of the board.

The body carries the rule list in full plus the twenty most starred affected
integrations. Embedding every affected integration would be 475 KB against a
31 KB feed, four fifths of it 2027.8 alone, growing with every crawl. As
built it is 27 925 bytes over five items, against 31 867 over sixty.

An item is news when a rule joins its release. The integration count moves
daily as the crawl widens, and dating items on that would re-notify every
subscriber several times a day, so `pubDate` is the newest first-seen date
among the release's rules. Nothing in `state/feed.json` had to change, so no
existing subscription churns.

Opening the feed in a browser now renders a page rather than raw XML. Feed
readers ignore the stylesheet, so nothing about the XML changed for them.

Nothing to update on a Home Assistant box: this is the published feed, not the
integration.

## 1.6.0 — 2026-08-18

### An ignore list in the options

A second setting under **Configure** takes integrations to leave out of the
report. Anything on it produces no finding, no notification and no count. The
list starts empty and nothing is excluded on a user's behalf.

It came from a request to drop HACS from the results. HACS is genuinely
affected, it calls `device_registry.async_get_device` in
`repositories/base.py` and that goes away in Core 2027.8, so excluding it by
default would mean hiding a true positive. Everyone installs Breakage Radar
through HACS though, so that single finding reaches every user and none of them
can act on it. Letting each user decide keeps the default honest.

The picker offers the domains actually affected on that system rather than the
catalogue, so it is a handful of rows. It carries whatever is already ignored,
since an ignored domain is filtered out of the report and would otherwise
disappear from the list that ignores it, and it accepts values outside its own
options so a stored entry survives the integration being fixed upstream and
dropping off the affected list.

`sensor.breakage_radar_affected` gained an `ignored_domains` attribute, and
diagnostics reports the setting, so a missing integration reads as a choice
rather than a bug.

## 1.5.0 — 2026-08-17

### `DeviceEntry.config_entries` is now detected

The last device-registry rule without a static check has one.
`device-entry-config-entries` (removed in Core 2027.8) shipped
`matchable: false` because the attribute name is also the ubiquitous
`hass.config_entries`, so a plain `attr_access` matcher would have flagged
nearly every integration in existence. The verdict a user saw was "check by
hand". Now the board, the index and the local scan all report it like any
other rule, at high confidence instead of low.

A ninth matcher type, `attr_access_typed`, closes it. It fires only where the
receiver is proven to be a `DeviceEntry` by single-file inference: a lookup on
a proven registry (`reg = dr.async_get(hass)` then `reg.async_get_device(...)`,
the walrus form included), a `DeviceEntry` annotation on an assignment or a
parameter, the module helpers that return device lists, or the third parameter
of `async_remove_config_entry_device`, which is a `DeviceEntry` by contract.
It is an allowlist of proven receivers, not a denylist of `hass`:
`hass.config_entries` can never match.

Inference is per scope. A name proved in one function says nothing about a
same-named local in another, which matters because `device` is one of the
commonest variable names in this ecosystem: proving them file-wide would carry
a proof out of the function that earned it. Nested scopes still inherit what
encloses them, the way a closure really does read those names, and a parameter
shadows whatever the enclosing scope proved about that spelling. A registry
kept on an attribute is proved for its whole class, since that assignment
lives in `__init__` and the lookups do not.

Verified against real code before shipping, the way 1.3.1 was: 142 HACS
integrations already hitting the sibling device-registry rules were rescanned,
and every finding the new matcher produced was hand-checked against that
repository's source at the scanned tag. 57 of 57 are genuine
`DeviceEntry.config_entries` reads across 27 repositories; none is
`hass.config_entries`.

Then measured against home-assistant/core, which is the hardest corpus there
is for this rule: 9 865 files carrying 5 963 textual `.config_entries`
occurrences, the great majority of them `hass.config_entries`. The matcher
reports 51, every one a device entry, and finds 51 of the 54 device-entry
reads present. The three it misses are handed a device by another file, which
no single-file matcher can follow; it stays quiet rather than guessing.

Installs still on 1.4.1 read the same published index and silently skip the
unknown matcher type, so nothing changes for them until they update; a pinned
test keeps that true. `ENGINE_VERSION` is now 5, which makes the daily crawl
rescan the full catalogue.

## 1.4.1 — 2026-08-13

Publishing only. The Home Assistant integration is unchanged from 1.4.0, so
updating gains you nothing unless you want the feed.

* **RSS feed at
  [`/feed.xml`](https://booyaka101.github.io/hass-breakage-radar/feed.xml)**
  ([#8](https://github.com/Booyaka101/hass-breakage-radar/issues/8), asked for
  on the announcement thread). One item per announced removal, with the release
  that does it, how many HACS integrations still use it, and a link to the
  announcement. Following the project no longer means polling `index.json` and
  diffing it yourself. The board advertises it, so readers find it on their own.

  A rule knows which release removes it, not the day it was announced, so
  `state/feed.json` records when each one was first published and the item keeps
  that date instead of looking new on every rebuild.

  Titles are capped at 72 characters and cut on a word boundary, because rules
  with `kind: prose` carry a sentence where others carry a symbol. Escaping uses
  the XML escaper rather than `html.escape`, which was turning every apostrophe
  into `&#x27;`.

## 1.4.0 — 2026-08-12

### Notifications know whether the problem is already reported

The crawler now asks each affected repository what it already says about the
deprecation, and publishes the answer in the index, so nobody has to search and
nobody files a duplicate. A notification says one of:

* **already reported and open** — links the issue and asks you to add a
  reaction there instead of opening another one
* **reported and closed** — links it and says a fix may already have shipped,
  which usually means updating is enough
* **archived repository** — says no fix is coming and to plan a replacement,
  rather than sending you to a dead tracker
* **issues disabled** — says there is nowhere to report it
* **nothing found** — links a search for the symbol, as before

Only issues that look like they are about the deprecation count. Searching a
symbol also matches tracebacks pasted into unrelated bug reports: one real
repository returned "Bug: Everything is unavailable" for a symbol search, and
linking someone to that as "the report" would be worse than saying nothing. A
title has to name the symbol or use removal language to qualify.

The lookup runs in the crawler, not on your system. It needs a GitHub token and
the search API allows 30 requests a minute, so doing it per user would need a
token from each of them. It rides along with the daily slice, so coverage grows
at the same rate as the scan itself.

New optional `upstream` field on index integrations. The index is still
schema 1 and older versions of the integration ignore it.

## 1.3.1 — 2026-08-12

* **An awaited call is no longer reported as `DeviceRegistry.async_get_device`.**
  That rule accounts for 328 of the affected integrations, so it was checked
  against real source: 44 of 45 hand-verified findings were genuine. The one
  that was not awaited its own API client's method of the same name. Core
  defines the registry method as a plain `def` taking `identifiers` or
  `connections`, so an awaited call cannot be it. Matchers gained an opt-in
  `not_awaited` constraint and that rule now sets it.

  Re-scanned against live source under Python 3.14: all 36 sampled repositories
  the rule hits are unchanged, and the false positive drops to zero. Roughly 2%
  of that rule's repositories, about seven maintainers, stop being told about a
  problem they do not have.

  Your local scan picks this up as soon as you update. The published index
  corrects itself over the following days as the daily crawl works back through
  the catalogue, which `ENGINE_VERSION` 4 forces.

## 1.3.0 — 2026-08-12

### You can now see what breaks when (#3)

The summary notification used to list affected integrations in one flat line
and their release deadlines in another, so with 13 affected you could not tell
which one broke in which release. It now shows a dated schedule:

```
2026.10 - October 2026, about 2 months away: argoclima, miele, thermia and 1 more
2026.11 - November 2026, about 3 months away: bosch, octopus_energy, spook
2027.8  - August 2027, about a year away: yandex_station
```

* Dates are written the way a person would say them, not as day counts.
* The same schedule is on the sensor as a `schedule` attribute, and every
  `details` entry gained a readable `due` field, so it is easy to build a
  dashboard card from it.
* Releases sort numerically, so `2027.10` comes after `2027.9`.

### The alert window is configurable

**Settings > Devices & Services > Breakage Radar > Configure.** Choose how far
ahead a deadline gets its own notification: 30, 60 or 90 days, 6 months or a
year. The default stays 30 days, and changing it applies immediately without a
restart.

At most five notifications are raised at once, however wide the window. A
90 day window on a system with 13 affected integrations would otherwise have
raised 13 separate notifications; the rest stay in the summary, which lists
every date anyway.

### Notifications link to where you need to go

Each per-integration notification now links straight to that integration's
releases page and its issue tracker, plus the Home Assistant change that
causes the break. The summary links the public board. Previously every
notification pointed at the same project homepage.

### The sensor no longer breaks the recorder

With nine affected integrations the sensor produced 19 KB of state attributes,
past the recorder's 16 KB limit, so Home Assistant logged a warning and stored
**none** of them. The sensor now carries a compact summary (7 KB in the same
situation, and a test pins it under the limit for 300 findings):

* `details` is now `findings`, trimmed to the fields worth templating on.
* The full report, with every message, link and version, moved to
  **Download diagnostics** on the integration page.
* `by_release` is gone. `schedule` carries the same information with dates.
* `not_in_index` is now `not_analysed`, and `clean_domains` became
  `clean_count`.

### Wording

All three notifications and the options screen were rewritten to say what
happened and what to do about it. The entity is now called "Affected
integrations" rather than "Affected", titles say "1 integration" or
"9 integrations" instead of "integration(s)", and the setup screen explains
what the integration is for rather than only how it fetches data.

## 1.2.2 — 2026-08-12

* **Setup no longer waits for the local scan** (#1). The scan ran inside the
  coordinator's first update, and config entry setup waits on that update, so
  on a system with many custom integrations adding Breakage Radar could hang
  long enough for setup to be cancelled mid-scan. The scan now runs as a
  background task: the sensor comes up with index-based results right away and
  local results replace them when the scan finishes. Refreshes behave the same
  way, so a slow scan can never block anything again.

## 1.2.1 — 2026-08-12

* **The `imminent` date estimate now uses Home Assistant's actual published
  schedule.** 1.2.0 claimed Home Assistant "publishes release numbers, not
  dates" and estimated each release as the 1st of its month. Both were wrong:
  the [release FAQ](https://www.home-assistant.io/faq/release/) states a new
  version is released **on the first Wednesday of every month**, and that rule
  matches all eight 2026 releases to the day (the 1st-of-month estimate was 23
  days of accumulated error over the same eight). The estimator now computes
  the first Wednesday, a test pins it against every real 2026 release date,
  and the wrong claim is corrected in the README and issue text. `broken_now`
  was never affected — it never used the date estimate.

## 1.2.0 — 2026-08-11

### Three levels instead of one wall of warnings

Findings are now sorted by how soon they bite, and urgency decides the
presentation:

| Level | When | How it appears |
|---|---|---|
| `broken_now` | your running Home Assistant has already reached the deadline | one **ERROR** Repairs issue per integration |
| `imminent` | the release is estimated within 30 days | one **WARNING** Repairs issue per integration |
| `upcoming` | further out | a single summary issue, grouped by release |

* The alert window is 30 days by default (`ALERT_WINDOW_DAYS`). Home Assistant
  ships monthly, landing between the 1st and the 7th, so a release label maps to
  a month; the estimate uses the 1st, which can be up to six days early and is
  never late — the right bias for a deadline warning.
* **`broken_now` is decided by version comparison alone, never by the date
  estimate**, so "already broken" stays exact even if a release slips.
* The summary issue now covers only what it still lists — anything promoted to
  its own alert leaves the group, and the summary disappears entirely when
  everything is urgent.
* New on the sensor: `imminent`, `imminent_count`, `summarised_domains`,
  `alert_window_days`, and `when` / `days_until` on every `details` entry.

### Breakage Radar no longer exempts itself

The local scan used to skip its own component. A tool that exempts itself from
its own check is a check that has quietly stopped being tested — and the
standalone `tools/check_local.py` never skipped it, so the two disagreed.
Breakage Radar is now scanned, counted and reported on like any other installed
integration, and a test runs the shipped rules over the shipped component so CI
fails if it ever uses a doomed API itself.

### Maintainability

* **`report.py` (509 lines, four responsibilities) is split** into
  `discovery.py` (what is installed), `scanner.py` (run the matchers over it)
  and `report.py` (decide what it all adds up to). Behaviour is unchanged; the
  existing suite was the safety net and every import site was updated rather
  than left behind an alias.

### Also in this release

* **`tools/check_local.py`** — a self-check for integration authors. Runs the
  published index's matchers over any checkout on disk, including forks and
  private integrations the HACS-catalogue crawl can never reach. Exits `0`
  clean, `1` with findings, `2` when it could not check (missing
  `custom_components/`, unreachable index, or no rules left), so it works as a
  release gate in an author's own CI. Also available as `breakage-radar-check`.
* **`guides/for-integration-authors.md`** — what a listing claims and what it does
  not, how to self-check before releasing, how a listing clears itself after a
  fix (cut a tag; the crawler follows releases, not the default branch), and how
  to report a false positive.
* README: dropped the internal distribution plan, refreshed the headline
  coverage figures from the live index, and linked the changelog and
  Discussions.

## 1.1.1 — 2026-08-11

Correctness fixes for defects found auditing 1.1.0 the day it shipped. Three of
the four meant a user could be told everything is fine when it is not.

* **A passed deadline no longer makes a finding disappear.** 1.1.0 reused the
  crawler's future-releases-only rule filter on the consumer side, so upgrading
  Home Assistant *onto* the release that removes an API flipped the affected
  integration to `clean` — a false all-clear at the exact moment the warning
  came true. The local scan now applies every matchable rule regardless of
  tense, and each finding is classified `upcoming` or `broken_now` (new `when`
  key on details, new `broken_now` / `broken_now_count` sensor attributes)
  against the running Home Assistant version.
* **Broken-now integrations get individually actionable Repairs issues.** One
  ERROR-severity issue per integration whose removal release has arrived —
  unlike the year-ahead aggregate these are actionable today, which is the bar
  Repairs sets. The aggregate escalates to ERROR alongside them and each issue
  clears when the integration recovers or is uninstalled.
* **A forked or renamed integration keeps its local verdict.** The scan keyed
  results by directory name while the merge looked up the manifest domain, so
  the exact case 1.1.0 was built for — a fork — had its local findings silently
  dropped into `not_in_index`. Results are now keyed by the manifest-declared
  domain; finding paths still show the real on-disk directory.
* **A degraded index can no longer launder every domain clean.** A scan armed
  with zero matchable rules proves nothing: such domains now stay `unknown`
  with a reason, and a local `clean` reached with no rules in play never
  overrides an index finding.
* **Symlinked integration directories are scanned.** The dev-checkout pattern
  (`custom_components/x` → elsewhere) was counted as installed but silently
  skipped by the scan. The top-level directory now follows the link; symlinked
  *subdirectories* are still never descended into.
* Release ordering inside a report now compares versions numerically, so
  `2027.10` sorts after `2027.5` in `by_release` and `earliest_release`.

## 1.1.0 — 2026-08-11

### The integration now scans your own code

Until now the Home Assistant integration only looked installed domains up in the
published index, so a forked, renamed or non-HACS integration — or any of the
~588 catalogued integrations the daily crawl has not reached yet — got no
verdict beyond `not_in_index`. The matcher engine that powers the crawler is now
vendored into the integration and runs over the exact bytes installed in your
`custom_components/` directory.

* **Local source scan.** `scan_installed` walks every installed integration's
  `*.py` files (skipping `__pycache__`, vendored directories and symlinks) and
  runs the same eight AST matchers the crawler uses, selected from the rules the
  index already publishes as machine-readable `match` objects. Nothing changed
  on the index side; `"requirements": []` still holds — the engine is stdlib-only.
* **Local findings replace index findings** for the same domain. They describe
  the installed bytes, which also removes the `scanned_version` /
  `installed_version` skew: for a `source: local` detail they are the same
  version by construction.
* **A domain absent from the index that parses clean is now `clean`, not
  unknown.** A domain whose files cannot be parsed stays unknown, with the
  reason in the new `not_in_index_reasons` attribute.
* **A truncated scan never reads as clean.** The sensor exposes
  `files_scanned`, `unparsed_files` and `skipped_files`; anything over the
  per-domain caps (400 files, 1 MB per file) is counted, and syntax errors,
  undecodable bytes, permission errors and unreadable directories are counted
  and swallowed, never raised.
* **Every `details` entry now carries `source: "local"` or `source: "index"`.**
* **The scan is cached** on (file count, newest mtime, total size, rules
  fingerprint, engine version), so the 12-hourly refresh re-parses nothing that
  has not changed, and it runs in an executor — the event loop is never blocked.
* Validated before shipping: five live-index repositories
  (`WulfgarW/homeassistant-pycupra`, `XiaoMi/ha_xiaomi_home`,
  `404GamerNotFound/vserver-ssh-stats`,
  `PaulAnnekov/home-assistant-padavan-tracker`, `AlexxIT/YandexStation`)
  downloaded at the exact refs the crawler scanned reproduce the index's 14
  findings rule-for-rule and line-for-line through the local scan path.

## 1.0.1 — 2026-08-08

* Keep exactly one `manifest.json` in the repository: `hacs/default` inclusion
  walks the whole clone and exits if it finds more than one, so the scanner
  fixtures now build their manifests in `tmp_path` at test time.

## 1.0.0 — 2026-08-08

* First release: the daily crawler (rule extraction from Home Assistant core,
  HACS catalogue crawl, published index + board) and the Home Assistant
  integration (index-based matching, one sensor, a Repairs issue).
