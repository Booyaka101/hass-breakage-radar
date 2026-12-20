"""Tests for Marketplace/HACS storage, opt-in remote card archive scanning, and token options."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from datetime import UTC, datetime
from types import SimpleNamespace

from homeassistant.helpers import entity_registry as er

from custom_components.breakage_radar.config_flow import BreakageRadarOptionsFlow
from custom_components.breakage_radar.const import (
    CONF_ALERT_WINDOW_DAYS,
    CONF_GITHUB_TOKEN,
    CONF_REMOTE_CARD_SOURCE,
    DOMAIN,
)
from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
from custom_components.breakage_radar.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.breakage_radar.discovery import (
    read_hacs_repositories,
    read_installed_repositories,
)
from custom_components.breakage_radar.remote_cards import (
    async_fetch_card_archive,
    async_fetch_release_asset_hashes,
    candidate_card_refs,
    valid_repo_slug,
)
from custom_components.breakage_radar.report import build_report
from custom_components.breakage_radar.rules_engine import short_sha256
from custom_components.breakage_radar.scanner import scan_remote_card_tarball


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for rel_path, content in files.items():
            info = tarfile.TarInfo(name=f"repo-1.0.0/{rel_path}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = headers or {}

        async def _iter_chunked(_size: int):
            if self._body:
                yield self._body

        self.content = SimpleNamespace(iter_chunked=_iter_chunked)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        result = self._handler(url, kwargs)
        if isinstance(result, BaseException):
            raise result
        return result


def test_read_installed_repositories_prefers_marketplace_and_supports_commit(tmp_path):
    storage = tmp_path / ".storage"
    storage.mkdir()
    marketplace_file = storage / "marketplace.repositories"
    hacs_file = storage / "hacs.repositories"

    marketplace_file.write_text(
        json.dumps(
            {
                "version": 1,
                "data": {
                    "1": {
                        "category": "plugin",
                        "full_name": "custom-author/shutter-card",
                        "installed": True,
                        "version_installed": "1.4.0",
                    },
                    "2": {
                        "category": "plugin",
                        "full_name": "custom-author/commit-card",
                        "installed": True,
                        "version_installed": None,
                        "installed_commit": "abcdef1",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    hacs_file.write_text(
        json.dumps(
            {
                "version": "6",
                "data": {
                    "1": {
                        "category": "plugin",
                        "full_name": "custom-author/shutter-card",
                        "installed": True,
                        "version_installed": "1.3.0",
                    },
                    "3": {
                        "category": "plugin",
                        "full_name": "legacy-author/legacy-card",
                        "installed": True,
                        "version_installed": "0.9.0",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    repos = read_installed_repositories(str(marketplace_file), str(hacs_file))
    assert repos == {
        "shutter-card": {
            "full_name": "custom-author/shutter-card",
            "version": "1.4.0",
        },
        "commit-card": {
            "full_name": "custom-author/commit-card",
            "version": "",
            "installed_commit": "abcdef1",
        },
        "legacy-card": {
            "full_name": "legacy-author/legacy-card",
            "version": "0.9.0",
        },
    }
    assert "legacy-card" in read_hacs_repositories(str(hacs_file))


def test_candidate_card_refs_and_valid_repo_slug():
    assert valid_repo_slug("Deejayfool/hass-shutter-card")
    assert not valid_repo_slug("../etc/passwd")
    assert not valid_repo_slug("owner/repo/extra")
    assert candidate_card_refs("1.4.0") == ["refs/tags/1.4.0", "refs/tags/v1.4.0"]
    assert candidate_card_refs("v1.4.0") == ["refs/tags/v1.4.0", "refs/tags/1.4.0"]
    assert candidate_card_refs("abcdef12") == ["abcdef12"]
    assert candidate_card_refs("", "abcdef1") == ["abcdef1"]
    assert candidate_card_refs("", "") == []
    assert candidate_card_refs("1.0?bad=1", "") == []


def test_async_fetch_card_archive_endpoints_and_rate_limits():
    tar_bytes = _make_tar_gz({"src/card.ts": b"export const ok = true;\n"})

    # Unauthenticated uses codeload and tries v-prefixed fallback on 404.
    session = _FakeSession(
        lambda url, _kw: (
            _FakeResponse(404)
            if url.endswith("/refs/tags/1.4.0")
            else _FakeResponse(200, tar_bytes)
        )
    )
    res = asyncio.run(
        async_fetch_card_archive(
            session, "Deejayfool/hass-shutter-card", ["refs/tags/1.4.0", "refs/tags/v1.4.0"]
        )
    )
    assert res["status"] == "ok"
    assert res["ref"] == "refs/tags/v1.4.0"
    assert session.calls[0][0].startswith("https://codeload.github.com/Deejayfool/hass-shutter-card/tar.gz/")

    # Authenticated uses api.github.com tarball endpoint with Bearer token.
    auth_session = _FakeSession(lambda _url, _kw: _FakeResponse(200, tar_bytes))
    auth_res = asyncio.run(
        async_fetch_card_archive(
            auth_session, "owner/private-card", ["refs/tags/1.0.0"], github_token="ghp_secret"
        )
    )
    assert auth_res["status"] == "ok"
    assert auth_session.calls[0][0] == "https://api.github.com/repos/owner/private-card/tarball/refs/tags/1.0.0"
    assert auth_session.calls[0][1]["headers"]["Authorization"] == "Bearer ghp_secret"

    # Rate limit triggers structured cooldown response.
    rl_session = _FakeSession(
        lambda _url, _kw: _FakeResponse(429, headers={"Retry-After": "120"})
    )
    rl_res = asyncio.run(
        async_fetch_card_archive(rl_session, "owner/card", ["refs/tags/1.0.0"])
    )
    assert rl_res["status"] == "rate_limited"
    assert rl_res["retry_after"] == 120


def test_scan_remote_card_tarball_distinguishes_source_verified_from_bundle_only(repo_root):
    manual = json.loads((repo_root / "data" / "manual_rules.json").read_text(encoding="utf-8"))
    js_rules = [
        {**rule, "matchable": True}
        for rule in manual["rules"]
        if (rule.get("match") or {}).get("type") == "js"
    ]

    clean_tar = _make_tar_gz(
        {
            "src/card.ts": b"export class Card { render() { return 'ok'; } }\n",
            "dist/card.js": ("const a=1;" * 700).encode("utf-8"),
        }
    )
    clean_res = scan_remote_card_tarball(
        "my-card",
        clean_tar,
        js_rules,
        current_version="2026.12",
        full_name="owner/my-card",
        ref="refs/tags/1.0.0",
    )
    assert clean_res["status"] == "clean"
    assert clean_res["files_scanned"] == 1
    assert clean_res["skipped_minified"] == 0
    assert clean_res["verification_source"] == "github_archive"
    assert clean_res["remote_repo"] == "owner/my-card"
    assert clean_res["remote_ref"] == "1.0.0"

    affected_tar = _make_tar_gz(
        {
            "src/card.ts": (
                b'const d = await hass.callWS({type: "config/device_registry/list"});\n'
                b"const e = d.config_entries;\n"
            ),
        }
    )
    aff_res = scan_remote_card_tarball(
        "my-card",
        affected_tar,
        js_rules,
        current_version="2026.12",
        full_name="owner/my-card",
        ref="refs/tags/1.0.0",
    )
    assert aff_res["status"] == "affected"
    assert [f["rule_id"] for f in aff_res["findings"]] == ["device-registry-config-entries-field"]

    bundle_only_tar = _make_tar_gz({"dist/card.js": ("const a=1;" * 700).encode("utf-8")})
    unknown_res = scan_remote_card_tarball(
        "my-card",
        bundle_only_tar,
        js_rules,
        current_version="2026.12",
        full_name="owner/my-card",
        ref="refs/tags/1.0.0",
    )
    assert unknown_res["status"] == "unknown"
    assert "only minified bundles" in unknown_res["reason"]


def test_options_flow_validates_github_token_and_diagnostics_redacts_it(monkeypatch):
    flow = BreakageRadarOptionsFlow()
    flow.config_entry = SimpleNamespace(entry_id="e1", options={})
    flow.hass = SimpleNamespace(data={DOMAIN: {}})

    session = _FakeSession(
        lambda _url, kw: (
            _FakeResponse(401)
            if kw["headers"]["Authorization"] == "Bearer bad_tok"
            else _FakeResponse(200)
        )
    )
    monkeypatch.setattr(
        "custom_components.breakage_radar.config_flow.async_get_clientsession",
        lambda _hass: session,
    )

    err_form = asyncio.run(
        flow.async_step_init(
            {
                CONF_ALERT_WINDOW_DAYS: "30",
                CONF_REMOTE_CARD_SOURCE: True,
                CONF_GITHUB_TOKEN: "bad_tok",
            }
        )
    )
    assert err_form["type"] == "form"
    assert err_form["errors"][CONF_GITHUB_TOKEN] == "invalid_auth"

    ok_entry = asyncio.run(
        flow.async_step_init(
            {
                CONF_ALERT_WINDOW_DAYS: "30",
                CONF_REMOTE_CARD_SOURCE: True,
                CONF_GITHUB_TOKEN: "good_tok_secret",
            }
        )
    )
    assert ok_entry["type"] == "create_entry"
    assert ok_entry["data"][CONF_REMOTE_CARD_SOURCE] is True
    assert ok_entry["data"][CONF_GITHUB_TOKEN] == "good_tok_secret"

    coord = SimpleNamespace(
        index_url="https://example.invalid/index.json",
        alert_window_days=30,
        report_window_days=0,
        remote_card_source=True,
        github_token="good_tok_secret",
        data={},
        scan_errors={},
        _scan_lock=None,
        log_correlator=None,
        last_update_success=True,
        last_error=None,
        comparison_enabled=False,
    )
    diag = asyncio.run(
        async_get_config_entry_diagnostics(
            SimpleNamespace(data={DOMAIN: {"e1": coord}}),
            SimpleNamespace(entry_id="e1"),
        )
    )
    assert diag["settings"]["remote_card_source"] is True
    assert diag["settings"]["github_token_configured"] is True
    assert "good_tok_secret" not in json.dumps(diag)


def test_coordinator_marketplace_and_remote_card_scan_with_cache(
    tmp_path, sample_index, repo_root, monkeypatch
):
    disk_storage: dict[str, dict] = {}

    class FakeStore:
        def __init__(self, hass, version, key, **kwargs):
            self.key = key

        async def async_load(self):
            return disk_storage.get(self.key)

        async def async_save(self, data):
            disk_storage[self.key] = json.loads(json.dumps(data))

    monkeypatch.setattr("custom_components.breakage_radar.coordinator.Store", FakeStore)

    (tmp_path / "custom_components").mkdir()
    card_dir = tmp_path / "www" / "community" / "my-custom-card"
    card_dir.mkdir(parents=True)
    (card_dir / "my-custom-card.js").write_text("const a=1;" * 700, encoding="utf-8")

    storage = tmp_path / ".storage"
    storage.mkdir()
    (storage / "marketplace.repositories").write_text(
        json.dumps(
            {
                "version": 1,
                "data": {
                    "42": {
                        "category": "plugin",
                        "full_name": "custom-dev/my-custom-card",
                        "installed": True,
                        "version_installed": "1.2.3",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    manual = json.loads((repo_root / "data" / "manual_rules.json").read_text(encoding="utf-8"))
    sample_index["rules"] = [
        {**r, "matchable": True}
        for r in manual["rules"]
        if (r.get("match") or {}).get("type") == "js"
    ]
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["card_hashes"] = {
        "custom-dev/my-custom-card": {
            "version": "1.2.3",
            "files": {"my-custom-card.js": short_sha256(b"const a=1;" * 700)},
        }
    }

    tar_bytes = _make_tar_gz({"src/card.ts": b"export const ok = true;\n"})
    fake_session = _FakeSession(lambda _url, _kw: _FakeResponse(200, tar_bytes))
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.async_get_clientsession",
        lambda _hass: fake_session,
    )

    fake_er = SimpleNamespace(
        entities={
            "update.my_custom_card": SimpleNamespace(
                domain="update",
                entity_id="update.my_custom_card",
                config_entry_id="ce-mp",
            )
        }
    )
    monkeypatch.setattr(er, "async_get", lambda _h: fake_er)

    tasks = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        config_entries=SimpleNamespace(
            async_entries=lambda d: [SimpleNamespace(entry_id="e1")] if d == DOMAIN else [],
            async_get_entry=lambda cid: SimpleNamespace(domain="marketplace") if cid == "ce-mp" else None,
        ),
        states=SimpleNamespace(
            get=lambda eid: (
                SimpleNamespace(
                    state="on",
                    attributes={
                        "installed_version": "1.2.3",
                        "latest_version": "1.3.0",
                        "release_url": "https://github.com/custom-dev/my-custom-card/releases/tag/1.3.0",
                    },
                )
                if eid == "update.my_custom_card"
                else None
            )
        ),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: (tasks.append(coro), coro)[1],
    )

    coord = BreakageRadarCoordinator(hass, remote_card_source=True)
    coord._fetch_index = lambda: asyncio.sleep(0, result=sample_index)

    async def run():
        await coord._async_update_data()
        await tasks.pop()
        # Second refresh should reuse persisted remote_card cache with zero new fetches.
        coord._scan_cache_loaded = False
        coord._scan_cache.clear()
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run())
    assert len(fake_session.calls) == 1
    assert coord.data["clean_cards"] == ["my-custom-card"]
    comp = coord.data["scan_coverage"]["cards"]["components"]["my-custom-card"]
    assert comp["verification_source"] == "github_archive"
    assert comp["remote_repo"] == "custom-dev/my-custom-card"
    assert comp["remote_ref"] == "1.2.3"
    assert coord.data["upgrade_preview"]["full_local_scan"] is True


def test_build_report_carries_remote_card_provenance_in_findings(sample_index):
    report = build_report(
        sample_index,
        {},
        {"rules_matchable": 1, "domains": {}},
        cards=["my-card"],
        local_card_scan={
            "rules_matchable": 1,
            "cards": {
                "my-card": {
                    "status": "affected",
                    "findings": [
                        {
                            "rule_id": sample_index["rules"][0]["id"],
                            "breaks_in": "2027.8",
                            "file": "src/card.ts",
                            "line": 2,
                            "confidence": "high",
                        }
                    ],
                    "verification_source": "github_archive",
                    "remote_repo": "owner/my-card",
                    "remote_ref": "1.2.3",
                }
            },
        },
        current_version="2026.12",
    )
    assert report["details"][0]["scanned_version"] == "1.2.3"
    assert report["details"][0]["repository"] == "owner/my-card"


def test_partial_card_with_minified_bundle_falls_back_to_remote_archive(
    monkeypatch, tmp_path, sample_index
):
    """Cards with helper JS + minified bundle (#114) verify cleanly via GitHub source."""
    config_dir = tmp_path / "config"
    card_dir = config_dir / "www" / "community" / "lovelace-card-tools"
    card_dir.mkdir(parents=True)
    # One unminified helper + one minified root bundle produces partial_local (1/2 scanned).
    (card_dir / "helper.js").write_text("export const ok = 1;\n", encoding="utf-8")
    (card_dir / "card-tools.js").write_bytes(b"x" * 6000 + b"\n")
    storage_dir = config_dir / ".storage"
    storage_dir.mkdir()
    (storage_dir / "hacs.repositories").write_text(
        json.dumps(
            {
                "version": "6",
                "data": {
                    "1": {
                        "category": "plugin",
                        "full_name": "thomasloven/lovelace-card-tools",
                        "installed": True,
                        "version_installed": "11",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["rules"].append(
        {
            "id": "js-device-entries",
            "kind": "breaking_change",
            "symbol": "config_entries",
            "breaks_in": "2027.8",
            "message": "uses removed field",
            "source": "https://example.com",
            "matchable": True,
            "match": {"type": "js", "token": "config_entries"},
        }
    )
    tarball = _make_tar_gz(
        {
            "card-tools.js": b"x" * 6000 + b"\n",
            "src/main.js": b"export const version = 11;\n",
        }
    )
    fake_session = _FakeSession(
        lambda url, kw: _FakeResponse(200, tarball)
        if "codeload.github.com/thomasloven/lovelace-card-tools/tar.gz/refs/tags/11" in url
        else _FakeResponse(404)
    )
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.async_get_clientsession",
        lambda _hass: fake_session,
    )
    tasks: list = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(config_dir.joinpath(*parts))),
        states=SimpleNamespace(get=lambda _eid: None),
        config_entries=SimpleNamespace(async_entries=lambda _d: []),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: (tasks.append(coro), coro)[1],
    )
    coord = BreakageRadarCoordinator(hass, remote_card_source=True)
    coord._fetch_index = lambda: asyncio.sleep(0, result=sample_index)

    async def run():
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run())
    assert len(fake_session.calls) == 1
    assert coord.data["clean_cards"] == ["lovelace-card-tools"]
    assert coord.data["upgrade_preview"]["full_local_scan"] is True


def test_remote_tarball_cap_covers_large_card_archives():
    from custom_components.breakage_radar.remote_cards import MAX_REMOTE_TARBALL_BYTES

    assert MAX_REMOTE_TARBALL_BYTES >= 64 * 1024 * 1024


def test_file_size_limit_default_and_largest_skipped_reporting(tmp_path):
    """#117: default 5 MB covers 2+ MB files, and smaller limits identify largest skip."""
    from custom_components.breakage_radar.preview import unchecked_details
    from custom_components.breakage_radar.scanner import scan_installed

    comp = tmp_path / "maintenance_supporter"
    comp.mkdir()
    (comp / "manifest.json").write_text('{"domain": "maintenance_supporter", "version": "1.0.0"}', encoding="utf-8")
    (comp / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (comp / "templates_i18n.py").write_text("#" * 2_200_000 + "\n", encoding="utf-8")

    # Default limit (5 MB) covers 2.2 MB file without gaps.
    default_scan = scan_installed(str(tmp_path), [], current_version="2026.12")
    assert default_scan["domains"]["maintenance_supporter"]["skipped_files"] == 0

    # Explicit 1 MB limit records largest skipped file and surfaces it in preview.
    small_scan = scan_installed(
        str(tmp_path), [], current_version="2026.12", max_bytes=1_000_000
    )
    entry = small_scan["domains"]["maintenance_supporter"]
    assert entry["file_size_skips"] == 1
    assert entry["largest_skipped_file"] == "templates_i18n.py"
    assert entry["largest_skipped_bytes"] > 2_000_000

    coverage = {
        "integrations": {
            "rules_matchable": 1,
            "completed_utc": "now",
            "index_generated_utc": "idx",
            "components": {
                "maintenance_supporter": {**entry, "index_match": "none"},
            },
        }
    }
    rows = unchecked_details(coverage, "idx", {}, set())
    assert len(rows) == 1
    assert "largest: templates_i18n.py, 2.2 MB" in rows[0]["reason"]


def test_card_hash_matching_verifies_exact_match_and_flags_mismatches(
    tmp_path, sample_index
):
    """#116 & #112: hash match promotes confidence, mismatch stays not_checked."""
    import gzip

    from custom_components.breakage_radar.preview import build_preview
    from custom_components.breakage_radar.scanner import scan_cards
    from custom_components.breakage_radar.sensor import UpgradePreviewSensor
    from tools.build_index import build_payload, validate_index
    from tools.rules_engine import Rule, short_sha256
    from tools.scan import scan_repo

    bundle_js = b"x" * 6000 + b"\n"
    src_js = b"export const ok = 1;\n"
    tarball = _make_tar_gz({"bundle-card.js": bundle_js, "src/main.js": src_js})
    record, findings = scan_repo(
        {"full_name": "owner/bundle-card", "category": "plugin", "last_version": "1.0.0"},
        [
            Rule(
                id="js-r",
                kind="breaking_change",
                symbol="x",
                message="m",
                breaks_in="2027.8",
                source="https://example.com",
                match={"type": "js", "token": "notfound"},
            )
        ],
        fetched=(tarball, "refs/tags/1.0.0"),
    )
    assert not findings
    assert record["file_hashes"]["bundle-card.js"] == short_sha256(bundle_js)

    payload = build_payload(
        rules_doc={
            "core_version": "2026.12",
            "rules": [
                {
                    "id": "js-r",
                    "kind": "breaking_change",
                    "symbol": "x",
                    "message": "m",
                    "breaks_in": "2027.8",
                    "source": "https://example.com",
                    "matchable": True,
                    "match": {"type": "js", "token": "notfound"},
                }
            ],
        },
        catalog_doc={
            "source": "test",
            "integrations": [
                {"full_name": "owner/bundle-card", "category": "plugin"},
                {"full_name": "other/unverified-card", "category": "plugin"},
            ],
        },
        findings_doc={
            "repos": {
                "owner/bundle-card": record,
                "other/unverified-card": {
                    "category": "plugin",
                    "status": "scanned",
                    "files_scanned": 0,
                    "skipped_minified": 1,
                    "findings": [],
                },
            }
        },
    )
    assert validate_index(payload) == []
    assert payload["card_hashes"]["owner/bundle-card"]["files"]["bundle-card.js"] == short_sha256(bundle_js)

    # Matching local minified file (including .gz copy) -> public_index_only + hash_match.
    community = tmp_path / "www" / "community"
    (community / "bundle-card").mkdir(parents=True)
    (community / "bundle-card" / "bundle-card.js").write_bytes(bundle_js)
    (community / "bundle-card" / "bundle-card.js.gz").write_bytes(gzip.compress(bundle_js))
    (community / "unverified-card").mkdir(parents=True)
    (community / "unverified-card" / "card.min.js").write_text("minified();\n", encoding="utf-8")

    local_scan = scan_cards(str(community), payload["rules"], current_version="2026.12")
    now = datetime.now(UTC)
    payload["generated_utc"] = now.isoformat()
    report_match = build_report(
        payload,
        {},
        {"rules_matchable": 1, "domains": {}, "completed_utc": now.isoformat(), "index_generated_utc": payload["generated_utc"]},
        cards=["bundle-card", "unverified-card"],
        local_card_scan={**local_scan, "completed_utc": now.isoformat(), "index_generated_utc": payload["generated_utc"]},
        card_repositories={"bundle-card": {"full_name": "owner/bundle-card", "version": "1.0.0"}},
        current_version="2026.12",
    )
    preview_match = build_preview(
        report_match["target_findings"],
        report_match["scan_coverage"],
        index_generated=payload["generated_utc"],
        now=now,
        pending=False,
        last_scan=now,
        scan_failed=False,
    )
    rows_by_name = {r["name"]: r for r in preview_match["unchecked_details"]}
    assert rows_by_name["bundle-card"]["state"] == "public_index_only"
    assert rows_by_name["bundle-card"]["index_match"] == "hash_match"
    assert rows_by_name["unverified-card"]["state"] == "not_checked"
    assert rows_by_name["unverified-card"]["index_match"] == "unverified"

    fake_coord = SimpleNamespace(
        data={"upgrade_preview": preview_match},
        is_scanning=False,
        last_update_success=True,
        entry=SimpleNamespace(entry_id="e1"),
        index_url="https://example.com/index.json",
    )
    attrs = UpgradePreviewSensor(
        fake_coord, SimpleNamespace(entry_id="e1"), "upgrade_preview"
    ).extra_state_attributes
    assert "Verified against public source scan by file hash." in attrs["unchecked_2"]
    assert "Public index also skipped minified bundles for this card." in attrs["unchecked_1"]

    # Edited local minified file -> downgraded to not_checked + hash_mismatch.
    (community / "bundle-card" / "bundle-card.js").write_bytes(b"y" * 6000 + b"\n")
    (community / "bundle-card" / "bundle-card.js.gz").unlink()
    local_mismatch = scan_cards(str(community), payload["rules"], current_version="2026.12")
    report_mismatch = build_report(
        payload,
        {},
        {"rules_matchable": 1, "domains": {}, "completed_utc": now.isoformat(), "index_generated_utc": payload["generated_utc"]},
        cards=["bundle-card"],
        local_card_scan={**local_mismatch, "completed_utc": now.isoformat(), "index_generated_utc": payload["generated_utc"]},
        card_repositories={"bundle-card": {"full_name": "owner/bundle-card", "version": "1.0.0"}},
        current_version="2026.12",
    )
    preview_mismatch = build_preview(
        report_mismatch["target_findings"],
        report_mismatch["scan_coverage"],
        index_generated=payload["generated_utc"],
        now=now,
        pending=False,
        last_scan=now,
        scan_failed=False,
    )
    assert preview_mismatch["unchecked_details"][0]["state"] == "not_checked"
    assert preview_mismatch["unchecked_details"][0]["index_match"] == "hash_mismatch"


def test_fetch_release_asset_hashes_extracts_sha256_digests(monkeypatch):
    import urllib.request

    from tools.scan import _fetch_release_asset_hashes

    payload = {
        "assets": [
            {"name": "calendar-card-pro.js", "digest": "sha256:0123456789abcdefdeadbeef"},
            {"name": "README.md", "digest": "sha256:ffffffffffffffffffffffff"},
        ]
    }

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=15: _Resp())
    hashes = _fetch_release_asset_hashes(
        "alexpfau/calendar-card-pro", "refs/tags/v7.0.0", token="tok"
    )
    assert hashes == {"calendar-card-pro.js": "0123456789abcdef"}


def test_scan_cards_default_file_limit_covers_over_100_files(tmp_path):
    """#123: cards like lovelace-plotly-graph-card ship >100 JS files locally."""
    from custom_components.breakage_radar.scanner import scan_cards

    community = tmp_path / "www" / "community"
    card = community / "lovelace-plotly-graph-card"
    card.mkdir(parents=True)
    for idx in range(150):
        (card / f"chunk_{idx:03d}.js").write_text(f"export const c{idx} = {idx};\n", encoding="utf-8")

    scan = scan_cards(
        str(community),
        [
            {
                "id": "js-r",
                "kind": "breaking_change",
                "symbol": "x",
                "message": "m",
                "breaks_in": "2027.8",
                "source": "https://example.com",
                "matchable": True,
                "match": {"type": "js", "token": "notfound"},
            }
        ],
        current_version="2026.12",
    )
    res = scan["cards"]["lovelace-plotly-graph-card"]
    assert res["status"] == "clean"
    assert res["files_scanned"] == 150
    assert res["file_count_skips"] == 0


def test_remote_clean_archive_supersedes_file_count_skips_but_not_blocking_skips(
    monkeypatch, tmp_path, sample_index
):
    """#123: clean GitHub source supersedes file_count_skips, while blocking skips stay unknown with reason."""
    # 1. Direct _apply_remote_card_result behavior for blocking vs file_count skips
    clean_remote = {
        "status": "clean",
        "reason": "",
        "findings": [],
        "files_scanned": 2,
        "unparsed_files": 0,
        "unreadable_directories": 0,
        "skipped_files": 0,
        "file_count_skips": 0,
        "file_size_skips": 0,
        "source_files": 2,
        "skipped_minified": 0,
        "skipped_compressed": 0,
        "cached": False,
        "verification_source": "github_archive",
        "remote_repo": "dbuezas/lovelace-plotly-graph-card",
        "remote_ref": "3.0.0",
        "bundle_hashes": {"plotly.js": "0123456789abcdef"},
    }

    cards_cap = {
        "lovelace-plotly-graph-card": {
            "status": "unknown",
            "reason": "scan truncated: 5 over the scan limits of 605 card file(s) skipped",
            "file_count_skips": 5,
            "file_size_skips": 0,
            "unparsed_files": 0,
            "skipped_compressed": 0,
            "skipped_minified": 1,
            "file_hashes": {"plotly.js": "0123456789abcdef"},
        }
    }
    assert BreakageRadarCoordinator._apply_remote_card_result(
        cards_cap, "lovelace-plotly-graph-card", dict(clean_remote)
    ) is True
    assert cards_cap["lovelace-plotly-graph-card"]["status"] == "clean"
    assert cards_cap["lovelace-plotly-graph-card"]["verification_source"] == "github_archive"

    for skip_field in ("file_size_skips", "unparsed_files", "skipped_compressed", "unreadable_directories"):
        cards_blocked = {
            "blocked-card": {
                "status": "unknown",
                "reason": "scan truncated",
                "file_count_skips": 0,
                "file_size_skips": 0,
                "unparsed_files": 0,
                "skipped_compressed": 0,
                "unreadable_directories": 0,
                skip_field: 1,
                "skipped_minified": 1,
                "file_hashes": {"plotly.js": "0123456789abcdef"},
            }
        }
        assert BreakageRadarCoordinator._apply_remote_card_result(
            cards_blocked, "blocked-card", dict(clean_remote)
        ) is False
        blocked_res = cards_blocked["blocked-card"]
        assert blocked_res["status"] == "unknown"
        assert blocked_res["remote_repo"] == "dbuezas/lovelace-plotly-graph-card"
        assert blocked_res["remote_ref"] == "3.0.0"
        assert blocked_res["verification_source"] == "github_archive"
        assert "GitHub source clean, but local scan truncated" in blocked_res["reason"]

    # 2. End-to-end coordinator candidate selection when card hits file_count_skips with 0 minified files
    config_dir = tmp_path / "config"
    card_dir = config_dir / "www" / "community" / "lovelace-plotly-graph-card"
    card_dir.mkdir(parents=True)
    for idx in range(5):
        (card_dir / f"part_{idx}.js").write_text(f"export const x{idx} = {idx};\n", encoding="utf-8")

    storage_dir = config_dir / ".storage"
    storage_dir.mkdir()
    (storage_dir / "hacs.repositories").write_text(
        json.dumps(
            {
                "version": "6",
                "data": {
                    "1": {
                        "category": "plugin",
                        "full_name": "dbuezas/lovelace-plotly-graph-card",
                        "installed": True,
                        "version_installed": "3.0.0",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["rules"].append(
        {
            "id": "js-device-entries",
            "kind": "breaking_change",
            "symbol": "config_entries",
            "breaks_in": "2027.8",
            "message": "uses removed field",
            "source": "https://example.com",
            "matchable": True,
            "match": {"type": "js", "token": "config_entries"},
        }
    )

    from custom_components.breakage_radar import scanner as scanner_mod

    orig_scan_cards = scanner_mod.scan_cards
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.scan_cards",
        lambda *args, **kwargs: orig_scan_cards(*args, **{**kwargs, "max_files": 2}),
    )

    tarball = _make_tar_gz({"src/plotly.ts": b"export const ok = true;\n"})
    fake_session = _FakeSession(lambda _url, _kw: _FakeResponse(200, tarball))
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.async_get_clientsession",
        lambda _hass: fake_session,
    )

    tasks: list = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(config_dir.joinpath(*parts))),
        states=SimpleNamespace(get=lambda _eid: None),
        config_entries=SimpleNamespace(async_entries=lambda _d: []),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: (tasks.append(coro), coro)[1],
    )
    coord = BreakageRadarCoordinator(hass, remote_card_source=True)
    coord._fetch_index = lambda: asyncio.sleep(0, result=sample_index)

    async def run():
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run())
    assert len(fake_session.calls) == 1
    assert coord.data["clean_cards"] == ["lovelace-plotly-graph-card"]
    assert coord.data["upgrade_preview"]["full_local_scan"] is True


def _setup_release_asset_card_env(
    tmp_path,
    sample_index,
    monkeypatch,
    *,
    local_bytes: bytes,
    gz_bytes: bytes | None = None,
    helper_text: str | None = None,
    card_hashes: dict | None = None,
    session_handler=None,
    disk_storage: dict | None = None,
):
    store_data = disk_storage if disk_storage is not None else {}

    class FakeStore:
        def __init__(self, hass, version, key, **kwargs):
            self.key = key

        async def async_load(self):
            return store_data.get(self.key)

        async def async_save(self, data):
            store_data[self.key] = json.loads(json.dumps(data))

    monkeypatch.setattr("custom_components.breakage_radar.coordinator.Store", FakeStore)

    (tmp_path / "custom_components").mkdir(parents=True, exist_ok=True)
    card_dir = tmp_path / "www" / "community" / "calendar-card-pro"
    card_dir.mkdir(parents=True, exist_ok=True)
    card_path = card_dir / "calendar-card-pro.js"
    card_path.write_bytes(local_bytes)
    if gz_bytes is not None:
        (card_dir / "calendar-card-pro.js.gz").write_bytes(gz_bytes)
    if helper_text is not None:
        (card_dir / "helper.js").write_text(helper_text, encoding="utf-8")

    storage = tmp_path / ".storage"
    storage.mkdir(exist_ok=True)
    (storage / "hacs.repositories").write_text(
        json.dumps(
            {
                "version": "6",
                "data": {
                    "1": {
                        "category": "plugin",
                        "full_name": "alexpfau/calendar-card-pro",
                        "installed": True,
                        "version_installed": "7.0.0",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["clean_cards"] = ["calendar-card-pro"]
    sample_index["integrations"] = [
        {
            "full_name": "alexpfau/calendar-card-pro",
            "category": "plugin",
            "findings": [],
        }
    ]
    sample_index["rules"].append(
        {
            "id": "js-device-entries",
            "kind": "breaking_change",
            "symbol": "config_entries",
            "breaks_in": "2027.8",
            "message": "uses removed field",
            "source": "https://example.com",
            "matchable": True,
            "match": {"type": "js", "token": "config_entries"},
        }
    )
    if card_hashes is not None:
        sample_index["card_hashes"] = card_hashes
    else:
        sample_index.pop("card_hashes", None)

    fake_session = _FakeSession(session_handler)
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.async_get_clientsession",
        lambda _hass: fake_session,
    )

    tasks: list = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        states=SimpleNamespace(get=lambda _eid: None),
        config_entries=SimpleNamespace(async_entries=lambda _d: []),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: (tasks.append(coro), coro)[1],
    )
    coord = BreakageRadarCoordinator(hass, remote_card_source=True)
    coord._fetch_index = lambda: asyncio.sleep(0, result=sample_index)
    return coord, tasks, fake_session, card_path, store_data


def test_async_fetch_release_asset_hashes_handles_refs_auth_errors_and_rate_limits():
    payload = json.dumps(
        {
            "assets": [
                {"name": "Calendar-Card-Pro.js", "digest": "sha256:0123456789abcdef1111"},
                {"name": "helper.mjs", "digest": "sha256:fedcba98765432102222"},
                {"name": "README.md", "digest": "sha256:aaaaaaaaaaaaaaaaaaaa"},
                {"name": "bad.js", "digest": "sha1:bbbbbbbbbbbbbbbb"},
            ]
        }
    ).encode("utf-8")

    auth_session = _FakeSession(lambda _url, _kw: _FakeResponse(200, payload))
    hashes = asyncio.run(
        async_fetch_release_asset_hashes(
            auth_session,
            "alexpfau/calendar-card-pro",
            "refs/tags/v7.0.0",
            github_token="tok_123",
        )
    )
    assert hashes == {
        "calendar-card-pro.js": "0123456789abcdef",
        "helper.mjs": "fedcba9876543210",
    }
    assert (
        auth_session.calls[0][0]
        == "https://api.github.com/repos/alexpfau/calendar-card-pro/releases/tags/v7.0.0"
    )
    assert auth_session.calls[0][1]["headers"]["Authorization"] == "Bearer tok_123"

    # Non-tag ref makes no HTTP request and returns {}.
    assert (
        asyncio.run(
            async_fetch_release_asset_hashes(
                auth_session, "alexpfau/calendar-card-pro", "abcdef12"
            )
        )
        == {}
    )
    assert len(auth_session.calls) == 1

    # 404 and transient network errors return {} cleanly.
    not_found_session = _FakeSession(lambda _url, _kw: _FakeResponse(404))
    assert (
        asyncio.run(
            async_fetch_release_asset_hashes(
                not_found_session, "alexpfau/calendar-card-pro", "refs/tags/v7.0.0"
            )
        )
        == {}
    )
    err_session = _FakeSession(lambda _url, _kw: TimeoutError("boom"))
    assert (
        asyncio.run(
            async_fetch_release_asset_hashes(
                err_session, "alexpfau/calendar-card-pro", "refs/tags/v7.0.0"
            )
        )
        == {}
    )

    # 429 and rate-limit 403 return None (rate-limited), while non-rate-limit 403 returns {}.
    rl_429 = _FakeSession(
        lambda _url, _kw: _FakeResponse(429, headers={"Retry-After": "120"})
    )
    assert (
        asyncio.run(
            async_fetch_release_asset_hashes(
                rl_429, "alexpfau/calendar-card-pro", "refs/tags/v7.0.0"
            )
        )
        is None
    )
    rl_403 = _FakeSession(
        lambda _url, _kw: _FakeResponse(403, headers={"X-RateLimit-Remaining": "0"})
    )
    assert (
        asyncio.run(
            async_fetch_release_asset_hashes(
                rl_403, "alexpfau/calendar-card-pro", "refs/tags/v7.0.0"
            )
        )
        is None
    )
    plain_403 = _FakeSession(lambda _url, _kw: _FakeResponse(403))
    assert (
        asyncio.run(
            async_fetch_release_asset_hashes(
                plain_403, "alexpfau/calendar-card-pro", "refs/tags/v7.0.0"
            )
        )
        == {}
    )


def test_modified_local_bundle_fails_closed_uncached_and_after_cached_scan(
    tmp_path, sample_index, monkeypatch
):
    """#116: modified local bundle never promotes from GitHub source, even after cache hit."""
    orig_bundle = b"const a=1;" * 700
    modified_bundle = b"const evil=1;" + b"const a=1;" * 700
    orig_hash = short_sha256(orig_bundle)
    tar_bytes = _make_tar_gz({"src/card.ts": b"export const ok = true;\n"})
    release_json = json.dumps(
        {"assets": [{"name": "calendar-card-pro.js", "digest": f"sha256:{orig_hash}0000"}]}
    ).encode("utf-8")

    def handler(url, _kw):
        if "/releases/tags/" in url:
            return _FakeResponse(200, release_json)
        return _FakeResponse(200, tar_bytes)

    # 1. Uncached run with modified local bundle -> fails closed.
    uncached_dir = tmp_path / "uncached"
    coord_u, tasks_u, _sess_u, _path_u, _store_u = _setup_release_asset_card_env(
        uncached_dir,
        json.loads(json.dumps(sample_index)),
        monkeypatch,
        local_bytes=modified_bundle,
        session_handler=handler,
    )

    async def run_uncached():
        await coord_u._async_update_data()
        await tasks_u.pop()

    asyncio.run(run_uncached())
    assert coord_u.data["clean_cards"] == []
    assert coord_u.data["upgrade_preview"]["full_local_scan"] is False
    comp_u = coord_u.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"]
    assert comp_u["index_match"] == "hash_mismatch"
    assert comp_u.get("verification_source") != "github_archive"
    row_u = coord_u.data["upgrade_preview"]["unchecked_details"][0]
    assert row_u["state"] == "not_checked"
    assert row_u["index_match"] == "hash_mismatch"

    # 2. Cached run: first scan with unmodified bundle promotes cleanly, then local edit fails closed.
    cached_dir = tmp_path / "cached"
    coord_c, tasks_c, sess_c, card_path, _store_c = _setup_release_asset_card_env(
        cached_dir,
        json.loads(json.dumps(sample_index)),
        monkeypatch,
        local_bytes=orig_bundle,
        session_handler=handler,
    )

    async def run_cached():
        await coord_c._async_update_data()
        await tasks_c.pop()
        assert coord_c.data["clean_cards"] == ["calendar-card-pro"]
        assert coord_c.data["upgrade_preview"]["full_local_scan"] is True
        assert (
            coord_c.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"][
                "verification_source"
            ]
            == "github_archive"
        )
        calls_after_first = len(sess_c.calls)
        assert calls_after_first == 2

        # User edits local minified bundle after remote result was cached.
        card_path.write_bytes(modified_bundle)
        coord_c._scan_cache_loaded = False
        coord_c._scan_cache.clear()
        coord_c._force_next_scan = False
        await coord_c._async_update_data()
        await tasks_c.pop()
        assert len(sess_c.calls) == calls_after_first

    asyncio.run(run_cached())
    assert coord_c.data["clean_cards"] == []
    assert coord_c.data["upgrade_preview"]["full_local_scan"] is False
    comp_c = coord_c.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"]
    assert comp_c["index_match"] == "hash_mismatch"
    assert comp_c.get("verification_source") != "github_archive"
    row_c = coord_c.data["upgrade_preview"]["unchecked_details"][0]
    assert row_c["state"] == "not_checked"
    assert row_c["index_match"] == "hash_mismatch"


def test_modified_js_gz_alone_triggers_file_hash_conflict_and_fails_closed(
    tmp_path, sample_index, monkeypatch
):
    """#116: editing .js.gz without updating .js fails closed via file_hash_conflict."""
    import gzip

    orig_bundle = b"const a=1;" * 700
    edited_gz = gzip.compress(b"const hacked=1;" + b"const a=1;" * 700)
    orig_hash = short_sha256(orig_bundle)
    tar_bytes = _make_tar_gz({"src/card.ts": b"export const ok = true;\n"})

    coord, tasks, _sess, _path, _store = _setup_release_asset_card_env(
        tmp_path,
        sample_index,
        monkeypatch,
        local_bytes=orig_bundle,
        gz_bytes=edited_gz,
        card_hashes={
            "alexpfau/calendar-card-pro": {
                "version": "7.0.0",
                "files": {"calendar-card-pro.js": orig_hash},
            }
        },
        session_handler=lambda _url, _kw: _FakeResponse(200, tar_bytes),
    )

    async def run():
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run())
    assert coord.data["clean_cards"] == []
    assert coord.data["upgrade_preview"]["full_local_scan"] is False
    comp = coord.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"]
    assert comp["index_match"] == "hash_mismatch"
    assert comp.get("verification_source") != "github_archive"
    assert coord.data["upgrade_preview"]["unchecked_details"][0]["state"] == "not_checked"


def test_release_asset_hash_promotes_when_index_lacks_repo_and_missing_hash_fails_closed(
    tmp_path, sample_index, monkeypatch
):
    """#116: release asset SHA-256 promotes when index lacks card_hashes; missing hash fails closed."""
    orig_bundle = b"const a=1;" * 700
    orig_hash = short_sha256(orig_bundle)
    tar_bytes = _make_tar_gz({"src/card.ts": b"export const ok = true;\n"})
    release_json = json.dumps(
        {"assets": [{"name": "calendar-card-pro.js", "digest": f"sha256:{orig_hash}abcd"}]}
    ).encode("utf-8")

    # 1. Index lacks card_hashes, release API provides matching digest -> clean.
    coord_ok, tasks_ok, _sess_ok, _path_ok, _store_ok = _setup_release_asset_card_env(
        tmp_path / "ok",
        json.loads(json.dumps(sample_index)),
        monkeypatch,
        local_bytes=orig_bundle,
        card_hashes=None,
        session_handler=lambda url, _kw: (
            _FakeResponse(200, release_json)
            if "/releases/tags/" in url
            else _FakeResponse(200, tar_bytes)
        ),
    )

    async def run_ok():
        await coord_ok._async_update_data()
        await tasks_ok.pop()

    asyncio.run(run_ok())
    assert coord_ok.data["clean_cards"] == ["calendar-card-pro"]
    assert coord_ok.data["upgrade_preview"]["full_local_scan"] is True
    assert (
        coord_ok.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"][
            "verification_source"
        ]
        == "github_archive"
    )

    # 2. Neither index, tarball, nor release API has a bundle hash -> fails closed.
    coord_nohash, tasks_nohash, _sess_nohash, _path_nohash, _store_nohash = (
        _setup_release_asset_card_env(
            tmp_path / "nohash",
            json.loads(json.dumps(sample_index)),
            monkeypatch,
            local_bytes=orig_bundle,
            card_hashes=None,
            session_handler=lambda url, _kw: (
                _FakeResponse(404)
                if "/releases/tags/" in url
                else _FakeResponse(200, tar_bytes)
            ),
        )
    )

    async def run_nohash():
        await coord_nohash._async_update_data()
        await tasks_nohash.pop()

    asyncio.run(run_nohash())
    assert coord_nohash.data["clean_cards"] == []
    assert coord_nohash.data["upgrade_preview"]["full_local_scan"] is False
    comp_nh = coord_nohash.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"]
    assert comp_nh["status"] == "unknown"
    assert comp_nh.get("verification_source") != "github_archive"
    assert "No upstream bundle hash available" in comp_nh["reason"]


def test_partial_card_with_edited_minified_bundle_sets_hash_mismatch_in_report(
    tmp_path, sample_index
):
    """#116: partial card (files_scanned > 0) with edited minified bundle sets hash_mismatch."""
    from custom_components.breakage_radar.rules_engine import short_sha256 as engine_sha256
    from custom_components.breakage_radar.scanner import scan_cards

    community = tmp_path / "www" / "community"
    card_dir = community / "lovelace-card-tools"
    card_dir.mkdir(parents=True)
    (card_dir / "helper.js").write_text("export const ok = 1;\n", encoding="utf-8")
    (card_dir / "card-tools.js").write_text("y" * 6000 + "\n", encoding="utf-8")

    now = datetime.now(UTC)
    sample_index["generated_utc"] = now.isoformat()
    sample_index["clean_cards"] = ["lovelace-card-tools"]
    sample_index["integrations"] = [
        {"full_name": "thomasloven/lovelace-card-tools", "category": "plugin", "findings": []}
    ]
    sample_index["rules"].append(
        {
            "id": "js-r",
            "kind": "breaking_change",
            "symbol": "x",
            "breaks_in": "2027.8",
            "message": "m",
            "source": "https://example.com",
            "matchable": True,
            "match": {"type": "js", "token": "notfound"},
        }
    )
    sample_index["card_hashes"] = {
        "thomasloven/lovelace-card-tools": {
            "version": "11",
            "files": {"card-tools.js": engine_sha256(b"x" * 6000 + b"\n")},
        }
    }

    local_scan = scan_cards(str(community), sample_index["rules"], current_version="2026.12")
    assert local_scan["cards"]["lovelace-card-tools"]["files_scanned"] == 1
    assert local_scan["cards"]["lovelace-card-tools"]["skipped_minified"] == 1

    report = build_report(
        sample_index,
        {},
        {
            "rules_matchable": 1,
            "domains": {},
            "completed_utc": now.isoformat(),
            "index_generated_utc": sample_index["generated_utc"],
        },
        cards=["lovelace-card-tools"],
        local_card_scan={
            **local_scan,
            "completed_utc": now.isoformat(),
            "index_generated_utc": sample_index["generated_utc"],
        },
        card_repositories={
            "lovelace-card-tools": {
                "full_name": "thomasloven/lovelace-card-tools",
                "version": "11",
            }
        },
        current_version="2026.12",
    )
    comp = report["scan_coverage"]["cards"]["components"]["lovelace-card-tools"]
    assert comp["index_match"] == "hash_mismatch"


def test_partial_card_with_release_asset_only_promotes_and_ignores_stale_index_version(
    tmp_path, sample_index, monkeypatch
):
    """#116: partial card promotes when release asset covers minified bundle; stale index version ignored."""
    orig_bundle = b"const a=1;" * 700
    orig_hash = short_sha256(orig_bundle)
    tar_bytes = _make_tar_gz({"src/card.ts": b"export const ok = true;\n"})
    release_json = json.dumps(
        {"assets": [{"name": "calendar-card-pro.js", "digest": f"sha256:{orig_hash}9999"}]}
    ).encode("utf-8")

    coord, tasks, sess, _path, _store = _setup_release_asset_card_env(
        tmp_path,
        sample_index,
        monkeypatch,
        local_bytes=orig_bundle,
        helper_text="export const helper = 1;\n",
        card_hashes={
            "alexpfau/calendar-card-pro": {
                "version": "6.0.0",
                "files": {"calendar-card-pro.js": "0000000000000000"},
            }
        },
        session_handler=lambda url, _kw: (
            _FakeResponse(200, release_json)
            if "/releases/tags/" in url
            else _FakeResponse(200, tar_bytes)
        ),
    )

    async def run():
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run())
    assert len(sess.calls) == 2
    assert coord.data["clean_cards"] == ["calendar-card-pro"]
    assert coord.data["upgrade_preview"]["full_local_scan"] is True


def test_file_hash_conflict_with_zero_minified_fails_closed():
    """#116: file_hash_conflict fails closed in _apply_remote_card_result even when skipped_minified == 0."""
    cards = {
        "my-card": {
            "status": "unknown",
            "reason": "scan truncated: 1 over the scan limits",
            "files_scanned": 1,
            "skipped_minified": 0,
            "file_count_skips": 1,
            "file_hash_conflict": True,
            "file_hashes": {"my-card.js": "1111111111111111"},
        }
    }
    remote_res = {
        "status": "clean",
        "reason": "",
        "findings": [],
        "verification_source": "github_archive",
        "remote_repo": "owner/my-card",
        "remote_ref": "1.0.0",
        "bundle_hashes": {"my-card.js": "1111111111111111"},
    }
    assert BreakageRadarCoordinator._apply_remote_card_result(cards, "my-card", remote_res) is False
    assert cards["my-card"]["status"] == "unknown"
    assert cards["my-card"]["remote_hash_mismatch"] is True
    assert cards["my-card"].get("verification_source") != "github_archive"


def test_release_asset_rate_limit_sets_cooldown_and_skips_caching(
    tmp_path, sample_index, monkeypatch
):
    """#116: 429 on release asset lookup sets rate-limit cooldown and avoids caching incomplete entry."""
    orig_bundle = b"const a=1;" * 700
    tar_bytes = _make_tar_gz({"src/card.ts": b"export const ok = true;\n"})
    coord, tasks, _sess, _path, store_data = _setup_release_asset_card_env(
        tmp_path,
        sample_index,
        monkeypatch,
        local_bytes=orig_bundle,
        session_handler=lambda url, _kw: (
            _FakeResponse(429, headers={"Retry-After": "120"})
            if "/releases/tags/" in url
            else _FakeResponse(200, tar_bytes)
        ),
    )

    async def run():
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run())
    assert coord._remote_rate_limited_until is not None
    assert coord.data["clean_cards"] == []
    comp = coord.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"]
    assert "GitHub rate limit reached checking release hashes" in comp["reason"]
    assert "remote_card:calendar-card-pro" not in coord._scan_cache
    persisted = next(iter(store_data.values()), {}).get("entries", {})
    assert "remote_card:calendar-card-pro" not in persisted


def test_async_fetch_release_asset_hashes_null_digest_fallback_and_safety(monkeypatch):
    """Pre-mid-2025 null-digest release assets hash via bounded GitHub release downloads."""
    import gzip

    from custom_components.breakage_radar.remote_cards import async_fetch_release_asset_hashes

    plain_js = b"console.log('mini-graph-card');" * 20
    gz_js = gzip.compress(b"console.log('uptime-card');" * 20)
    unwanted_js = b"console.log('ignored');"
    release_json = json.dumps(
        {
            "assets": [
                {
                    "name": "mini-graph-card-bundle.js",
                    "digest": None,
                    "size": len(plain_js),
                    "browser_download_url": "https://github.com/kalkih/mini-graph-card/releases/download/v0.13.0/mini-graph-card-bundle.js",
                },
                {
                    "name": "uptime-card.js.gz",
                    "digest": None,
                    "size": len(gz_js),
                    "browser_download_url": "https://github.com/kalkih/mini-graph-card/releases/download/v0.13.0/uptime-card.js.gz",
                },
                {
                    "name": "extra-unwanted.js",
                    "digest": None,
                    "size": len(unwanted_js),
                    "browser_download_url": "https://github.com/kalkih/mini-graph-card/releases/download/v0.13.0/extra-unwanted.js",
                },
                {
                    "name": "evil.js",
                    "digest": None,
                    "size": 100,
                    "browser_download_url": "https://evil.example.com/releases/download/v1/evil.js",
                },
            ]
        }
    ).encode("utf-8")

    def handler(url, kw):
        if "/releases/tags/" in url:
            return _FakeResponse(200, release_json)
        assert "Authorization" not in (kw.get("headers") or {})
        if url.endswith("/mini-graph-card-bundle.js"):
            return _FakeResponse(200, plain_js)
        if url.endswith("/uptime-card.js.gz"):
            return _FakeResponse(200, gz_js)
        raise AssertionError(f"Unexpected asset download: {url}")

    sess = _FakeSession(handler)
    hashes = asyncio.run(
        async_fetch_release_asset_hashes(
            sess,
            "kalkih/mini-graph-card",
            "refs/tags/v0.13.0",
            github_token="secret_tok",
            wanted_names=("mini-graph-card-bundle.js", "uptime-card.js", "evil.js"),
        )
    )
    assert hashes == {
        "mini-graph-card-bundle.js": short_sha256(plain_js),
        "uptime-card.js": short_sha256(gzip.decompress(gz_js)),
    }
    assert len(sess.calls) == 3


def test_null_digest_release_asset_verifies_unmodified_and_rejects_edited(
    tmp_path, sample_index, monkeypatch
):
    """#116/#126: pre-2025 null-digest release asset allows clean match and catches edits."""
    orig_bundle = b"const mg=1;" * 700
    edited_bundle = b"const mg=2;" * 700
    tar_bytes = _make_tar_gz({"src/main.ts": b"export const ok = true;\n"})
    release_json = json.dumps(
        {
            "assets": [
                {
                    "name": "calendar-card-pro.js",
                    "digest": None,
                    "size": len(orig_bundle),
                    "browser_download_url": "https://github.com/alexpfau/calendar-card-pro/releases/download/v7.0.0/calendar-card-pro.js",
                }
            ]
        }
    ).encode("utf-8")

    def handler(url, _kw):
        if "/releases/tags/" in url:
            return _FakeResponse(200, release_json)
        if "/releases/download/" in url:
            return _FakeResponse(200, orig_bundle)
        return _FakeResponse(200, tar_bytes)

    coord, tasks, sess, card_path, _store = _setup_release_asset_card_env(
        tmp_path,
        sample_index,
        monkeypatch,
        local_bytes=orig_bundle,
        session_handler=handler,
    )

    async def run():
        await coord._async_update_data()
        await tasks.pop()
        assert coord.data["clean_cards"] == ["calendar-card-pro"]
        assert coord.data["upgrade_preview"]["full_local_scan"] is True
        assert len(sess.calls) == 3

        card_path.write_bytes(edited_bundle)
        coord._scan_cache_loaded = False
        coord._scan_cache.clear()
        coord._force_next_scan = False
        await coord._async_update_data()
        await tasks.pop()
        assert len(sess.calls) == 3

    asyncio.run(run())
    assert coord.data["clean_cards"] == []
    assert coord.data["upgrade_preview"]["full_local_scan"] is False
    comp = coord.data["scan_coverage"]["cards"]["components"]["calendar-card-pro"]
    assert comp["index_match"] == "hash_mismatch"


def test_crawler_fetch_release_asset_hashes_null_digest_fallback(monkeypatch):
    """tools.scan._fetch_release_asset_hashes hashes null-digest GitHub release assets."""
    import urllib.request

    from tools.scan import _fetch_release_asset_hashes

    plain_js = b"console.log('legacy');" * 10
    release_json = json.dumps(
        {
            "assets": [
                {
                    "name": "mini-graph-card-bundle.js",
                    "digest": None,
                    "size": len(plain_js),
                    "browser_download_url": "https://github.com/kalkih/mini-graph-card/releases/download/v0.13.0/mini-graph-card-bundle.js",
                }
            ]
        }
    ).encode("utf-8")

    class _Resp:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=None):
            return self._data if n is None else self._data[:n]

    def fake_urlopen(req, timeout=15):
        if "/releases/tags/" in req.full_url:
            return _Resp(release_json)
        assert "Authorization" not in req.headers
        return _Resp(plain_js)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    hashes = _fetch_release_asset_hashes(
        "kalkih/mini-graph-card", "refs/tags/v0.13.0", token="tok"
    )
    assert hashes == {"mini-graph-card-bundle.js": short_sha256(plain_js)}


def _setup_multi_bundle_card_env(
    tmp_path,
    sample_index,
    monkeypatch,
    *,
    release_files: dict[str, bytes],
    extra_files: dict[str, bytes],
    tar_files: dict[str, bytes],
    gzip_all: bool = True,
):
    import gzip

    from homeassistant import const as ha_const

    from custom_components.breakage_radar.coordinator import BreakageRadarCoordinator
    from custom_components.breakage_radar.report import SUPPORTED_SCHEMA
    from custom_components.breakage_radar.rules_engine import ENGINE_VERSION

    community = tmp_path / "www" / "community"
    card_dir = community / "weather-radar-card"
    card_dir.mkdir(parents=True)
    for fname, raw in {**release_files, **extra_files}.items():
        (card_dir / fname).write_bytes(raw)
        if gzip_all:
            (card_dir / f"{fname}.gz").write_bytes(gzip.compress(raw))

    hacs_path = tmp_path / ".storage" / "hacs.repositories"
    hacs_path.parent.mkdir(parents=True, exist_ok=True)
    hacs_path.write_text(
        json.dumps(
            {
                "data": [
                    {
                        "full_name": "jpettitt/weather-radar-card",
                        "category": "plugin",
                        "installed": True,
                        "version_installed": "v4.0.0",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    now = datetime.now(UTC)
    idx = json.loads(json.dumps(sample_index))
    idx["schema"] = SUPPORTED_SCHEMA
    idx["engine_version"] = ENGINE_VERSION
    idx["generated_utc"] = now.isoformat()
    idx["clean_cards"] = ["weather-radar-card"]
    idx["integrations"] = [
        {"full_name": "jpettitt/weather-radar-card", "category": "plugin", "findings": []}
    ]
    idx["card_hashes"] = {
        "jpettitt/weather-radar-card": {
            "version": "4.0.0",
            "files": {fname: short_sha256(raw) for fname, raw in release_files.items()},
        }
    }
    if not any(r.get("id") == "js-remove-ce" for r in idx.get("rules", [])):
        idx["rules"].append(
            {
                "id": "js-remove-ce",
                "kind": "breaking_change",
                "symbol": "config/device_registry/remove_config_entry",
                "breaks_in": "2027.8",
                "message": "uses removed ws command",
                "source": "https://example.com",
                "matchable": True,
                "match": {
                    "type": "js",
                    "pattern": "ws_command",
                    "token": "config/device_registry/remove_config_entry",
                },
            }
        )

    tar_bytes = _make_tar_gz(tar_files)
    release_json = json.dumps(
        {
            "assets": [
                {"name": fname, "digest": f"sha256:{short_sha256(raw)}9999"}
                for fname, raw in release_files.items()
            ]
        }
    ).encode("utf-8")

    fake_session = _FakeSession(
        lambda url, _kw: (
            _FakeResponse(200, release_json)
            if "/releases/tags/" in url
            else _FakeResponse(200, tar_bytes)
        )
    )
    tasks: list = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        states=SimpleNamespace(get=lambda _eid: None),
        config_entries=SimpleNamespace(async_entries=lambda _d: []),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: (tasks.append(coro), coro)[1],
    )
    monkeypatch.setattr(ha_const, "__version__", "2026.12.0", raising=False)
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.async_get_clientsession",
        lambda _hass: fake_session,
    )
    coord = BreakageRadarCoordinator(hass, remote_card_source=True)
    coord._fetch_index = lambda: asyncio.sleep(0, result=idx)
    return coord, tasks, card_dir


def test_extra_vestigial_card_files_verify_matching_bundles_and_report_leftovers(
    tmp_path, sample_index, monkeypatch
):
    """#134: extra leftover JS bundles do not wipe out verified release bundles or claim hash_mismatch."""
    main_js = b"const mainCard=1;" * 500
    maplibre_js = b"const maplibreCard=1;" * 500
    leaflet_js = b"const oldLeaflet=1;" * 500
    toolbar_js = b"const oldToolbar=1;" * 500

    # 1. Clean GitHub source + 4 matching release bundles (.js + .js.gz) + 4 extra leftover bundles.
    coord, tasks, card_dir = _setup_multi_bundle_card_env(
        tmp_path / "clean",
        sample_index,
        monkeypatch,
        release_files={
            "weather-radar-card.js": main_js,
            "weather-radar-card-maplibre.js": maplibre_js,
        },
        extra_files={
            "leaflet.js": leaflet_js,
            "leaflet.toolbar.min.js": toolbar_js,
        },
        tar_files={"src/radar.ts": b"export const ok = true;\n"},
    )

    async def run_clean():
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run_clean())
    assert coord.data["clean_cards"] == []
    assert coord.data["upgrade_preview"]["full_local_scan"] is False
    comp = coord.data["scan_coverage"]["cards"]["components"]["weather-radar-card"]
    assert comp["status"] == "unknown"
    assert comp["files_scanned"] == 4
    assert comp["skipped_minified"] == 4
    assert comp["source_files"] == 8
    assert comp["verification_source"] == "github_archive"
    assert comp["extra_unverified_files"] == ["leaflet.js", "leaflet.toolbar.min.js"]
    assert comp["extra_unverified_count"] == 4
    assert comp["index_match"] == "name_only"

    rows = [
        r for r in coord.data["upgrade_preview"]["unchecked_details"]
        if r["name"] == "weather-radar-card"
    ]
    assert len(rows) == 1
    assert rows[0]["state"] == "partial_local"
    assert "4/8 files checked." in rows[0]["reason"]
    assert "4 extra minified bundles not in the GitHub release" in rows[0]["reason"]
    assert "leaflet.js, leaflet.toolbar.min.js" in rows[0]["reason"]
    assert "hash mismatch" not in rows[0]["reason"].lower()

    # 2. Affected GitHub source + extra leftover bundles: surfaces findings AND records leftovers.
    coord_aff, tasks_aff, _dir_aff = _setup_multi_bundle_card_env(
        tmp_path / "affected",
        sample_index,
        monkeypatch,
        release_files={
            "weather-radar-card.js": main_js,
            "weather-radar-card-maplibre.js": maplibre_js,
        },
        extra_files={"leaflet.js": leaflet_js},
        tar_files={"src/radar.ts": b"hass.callWS({type: 'config/device_registry/remove_config_entry'});\n"},
    )

    async def run_aff():
        await coord_aff._async_update_data()
        await tasks_aff.pop()

    asyncio.run(run_aff())
    assert "weather-radar-card" in coord_aff.data["affected_cards"]
    comp_aff = coord_aff.data["scan_coverage"]["cards"]["components"]["weather-radar-card"]
    assert comp_aff["status"] == "affected"
    assert comp_aff["files_scanned"] == 4
    assert comp_aff["skipped_minified"] == 2
    assert comp_aff["extra_unverified_files"] == ["leaflet.js"]

    # 3. Modified release bundle + extra files still fails closed with hash_mismatch.
    coord_bad, tasks_bad, card_bad_dir = _setup_multi_bundle_card_env(
        tmp_path / "mismatch",
        sample_index,
        monkeypatch,
        release_files={
            "weather-radar-card.js": main_js,
            "weather-radar-card-maplibre.js": maplibre_js,
        },
        extra_files={"leaflet.js": leaflet_js},
        tar_files={"src/radar.ts": b"export const ok = true;\n"},
        gzip_all=False,
    )
    (card_bad_dir / "weather-radar-card.js").write_bytes(b"const tampered=1;" * 500)

    async def run_bad():
        await coord_bad._async_update_data()
        await tasks_bad.pop()

    asyncio.run(run_bad())
    comp_bad = coord_bad.data["scan_coverage"]["cards"]["components"]["weather-radar-card"]
    assert comp_bad["index_match"] == "hash_mismatch"
    assert "does not match GitHub source" in comp_bad["reason"]


def test_extra_vestigial_gz_only_files_report_gz_suffix(tmp_path, sample_index, monkeypatch):
    """#134: .js.gz-only extra files report the .gz suffix while still matching release hashes."""
    main_js = b"const mainCard=1;" * 500
    maplibre_js = b"const maplibreCard=1;" * 500
    leaflet_js = b"const oldLeaflet=1;" * 500
    toolbar_js = b"const oldToolbar=1;" * 500

    coord, tasks, card_dir = _setup_multi_bundle_card_env(
        tmp_path / "gz_only",
        sample_index,
        monkeypatch,
        release_files={
            "weather-radar-card.js": main_js,
            "weather-radar-card-maplibre.js": maplibre_js,
        },
        extra_files={
            "leaflet.js": leaflet_js,
            "leaflet.toolbar.min.js": toolbar_js,
        },
        tar_files={"src/radar.ts": b"export const ok = true;\n"},
        gzip_all=True,
    )
    # Remove plain .js for one release bundle and one extra bundle so only .js.gz remains.
    (card_dir / "weather-radar-card-maplibre.js").unlink()
    (card_dir / "leaflet.js").unlink()

    async def run_gz():
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run_gz())
    comp = coord.data["scan_coverage"]["cards"]["components"]["weather-radar-card"]
    assert comp["status"] == "unknown"
    assert comp["files_scanned"] == 3
    assert comp["skipped_minified"] == 3
    assert comp["extra_unverified_files"] == ["leaflet.js.gz", "leaflet.toolbar.min.js"]
    assert comp["extra_unverified_count"] == 3

    rows = [
        r for r in coord.data["upgrade_preview"]["unchecked_details"]
        if r["name"] == "weather-radar-card"
    ]
    assert len(rows) == 1
    assert "leaflet.js.gz, leaflet.toolbar.min.js" in rows[0]["reason"]


def test_plotly_102_assets_not_truncated_and_wanted_names_filters_digests(tmp_path):
    """#129: cards with >64 assets (like lovelace-plotly-graph-card) are not truncated at 64."""
    from custom_components.breakage_radar.scanner import scan_cards
    from tools.scan import _fetch_release_asset_hashes

    assets = []
    community = tmp_path / "www" / "community"
    card_dir = community / "lovelace-plotly-graph-card"
    card_dir.mkdir(parents=True)
    for idx in range(102):
        fname = "plotly-graph-card.js" if idx == 71 else f"chunk-{idx:03d}.js"
        payload = f"const c{idx}=1;" * 700
        digest = short_sha256(payload.encode("utf-8"))
        assets.append({"name": fname, "digest": f"sha256:{digest}aaaa"})
        (card_dir / fname).write_text(payload, encoding="utf-8")

    scan = scan_cards(str(community), [], current_version="2026.12")
    card_res = scan["cards"]["lovelace-plotly-graph-card"]
    assert len(card_res["file_hashes"]) == 102
    assert len(card_res["minified_file_hashes"]) == 102
    assert len(card_res["minified_file_counts"]) == 102
    assert "plotly-graph-card.js" in card_res["minified_file_hashes"]

    release_json = json.dumps({"assets": assets}).encode("utf-8")
    sess = _FakeSession(lambda _url, _kw: _FakeResponse(200, release_json))
    all_hashes = asyncio.run(
        async_fetch_release_asset_hashes(
            sess, "dbuezas/lovelace-plotly-graph-card", "refs/tags/v4.0.2"
        )
    )
    assert len(all_hashes) == 102
    assert "plotly-graph-card.js" in all_hashes

    wanted_only = asyncio.run(
        async_fetch_release_asset_hashes(
            sess,
            "dbuezas/lovelace-plotly-graph-card",
            "refs/tags/v4.0.2",
            wanted_names={"plotly-graph-card.js"},
        )
    )
    assert list(wanted_only) == ["plotly-graph-card.js"]

    # tools.scan._fetch_release_asset_hashes also returns all 102 digest assets.
    import urllib.request

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return release_json

    orig_urlopen = urllib.request.urlopen
    try:
        urllib.request.urlopen = lambda req, timeout=15: _Resp()
        crawler_hashes = _fetch_release_asset_hashes(
            "dbuezas/lovelace-plotly-graph-card", "refs/tags/v4.0.2", token="tok"
        )
    finally:
        urllib.request.urlopen = orig_urlopen
    assert len(crawler_hashes) == 102
    assert "plotly-graph-card.js" in crawler_hashes


def test_kiosk_mode_stale_committed_dist_fetches_release_asset_and_transient_error_not_cached(
    tmp_path, sample_index, monkeypatch
):
    """#129: stale committed dist/ triggers release asset fetch; transient 500 is not cached as {}."""
    from homeassistant import const as ha_const

    stale_dist = b"const stale=1;" * 700
    release_bundle = b"const release=2;" * 700
    release_hash = short_sha256(release_bundle)
    tar_bytes = _make_tar_gz(
        {
            "src/kiosk-mode.ts": b"export const ok = true;\n",
            "dist/kiosk-mode.js": stale_dist,
        }
    )
    release_json = json.dumps(
        {"assets": [{"name": "kiosk-mode.js", "digest": f"sha256:{release_hash}beef"}]}
    ).encode("utf-8")

    fail_release_once = {"fail": True}

    def handler(url, _kw):
        if "/releases/tags/" in url:
            if fail_release_once["fail"]:
                fail_release_once["fail"] = False
                return _FakeResponse(503)
            return _FakeResponse(200, release_json)
        return _FakeResponse(200, tar_bytes)

    community = tmp_path / "www" / "community"
    card_dir = community / "kiosk-mode"
    card_dir.mkdir(parents=True)
    (card_dir / "kiosk-mode.js").write_bytes(release_bundle)

    storage = tmp_path / ".storage"
    storage.mkdir()
    (storage / "hacs.repositories").write_text(
        json.dumps(
            {
                "version": "6",
                "data": {
                    "1": {
                        "category": "plugin",
                        "full_name": "NemesisRE/kiosk-mode",
                        "installed": True,
                        "version_installed": "v16.1.0",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    sample_index["generated_utc"] = datetime.now(UTC).isoformat()
    sample_index["clean_cards"] = ["kiosk-mode"]
    sample_index["rules"].append(
        {
            "id": "js-r",
            "kind": "breaking_change",
            "symbol": "x",
            "breaks_in": "2027.8",
            "message": "m",
            "source": "https://example.com",
            "matchable": True,
            "match": {"type": "js", "token": "notfound"},
        }
    )

    fake_session = _FakeSession(handler)
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.async_get_clientsession",
        lambda _hass: fake_session,
    )
    monkeypatch.setattr(ha_const, "__version__", "2026.12.0", raising=False)
    monkeypatch.setattr(
        "custom_components.breakage_radar.coordinator.Store",
        lambda *_a, **_kw: SimpleNamespace(
            async_load=lambda: asyncio.sleep(0, result=None),
            async_save=lambda _d: asyncio.sleep(0, result=None),
        ),
    )

    tasks = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        states=SimpleNamespace(get=lambda _eid: None),
        config_entries=SimpleNamespace(async_entries=lambda _d: []),
        data={},
        is_stopping=False,
        async_add_executor_job=lambda func, *args: asyncio.sleep(0, result=func(*args)),
        async_create_background_task=lambda coro, name=None: tasks.append(
            asyncio.create_task(coro)
        )
        or tasks[-1],
    )
    coord = BreakageRadarCoordinator(hass, remote_card_source=True, preview_target="2027.8")
    coord._fetch_index = lambda: asyncio.sleep(0, result=sample_index)

    async def run():
        # First pass hits 503 on release endpoint -> does NOT poison _scan_cache.
        await coord._async_update_data()
        await tasks.pop()
        assert "remote_card:kiosk-mode" not in coord._scan_cache
        assert coord.data["clean_cards"] == []

        # Second pass retries release endpoint, gets real digest, and promotes to clean.
        coord._force_next_scan = False
        await coord._async_update_data()
        await tasks.pop()

    asyncio.run(run())
    assert "remote_card:kiosk-mode" in coord._scan_cache
    assert coord.data["clean_cards"] == ["kiosk-mode"]
    assert coord.data["upgrade_preview"]["full_local_scan"] is True


def test_uppercase_v_ref_commit_sha_isolation_and_report_edge_cases(tmp_path):
    """Covers uppercase V refs, commit-SHA isolation, repo_full_name isolation, and partial affected cards."""
    from custom_components.breakage_radar.preview import build_preview
    from custom_components.breakage_radar.scanner import scan_cards

    assert candidate_card_refs("V1.4.0") == [
        "refs/tags/V1.4.0",
        "refs/tags/1.4.0",
        "refs/tags/v1.4.0",
    ]

    community = tmp_path / "www" / "community"
    fork_dir = community / "my-card"
    fork_dir.mkdir(parents=True)
    (fork_dir / "my-card.js").write_bytes(b"const fork=1;" * 700)

    clean_fork_dir = community / "fork-clean"
    clean_fork_dir.mkdir(parents=True)
    (clean_fork_dir / "fork-clean.js").write_bytes(b"const cleanfork=1;" * 700)

    partial_dir = community / "partial-affected"
    partial_dir.mkdir(parents=True)
    (partial_dir / "helper.js").write_text(
        'const d = hass.callWS({type: "config/device_registry/list"});\nconst e = d.config_entries;\n',
        encoding="utf-8",
    )
    (partial_dir / "bundle.js").write_bytes(b"const bad=2;" * 700)

    commit_dir = community / "commit-card"
    commit_dir.mkdir(parents=True)
    (commit_dir / "commit-card.js").write_bytes(b"const comm=1;" * 700)

    ambig_dir = community / "ambig-card"
    ambig_dir.mkdir(parents=True)
    (ambig_dir / "ambig-card.js").write_bytes(b"const ambig=1;" * 700)

    manual_www = tmp_path / "www"
    (manual_www / "manual-card.js").write_bytes(b"const old=3;" * 700)

    now = datetime.now(UTC)
    index = {
        "schema": 1,
        "generated_utc": now.isoformat(),
        "core_version": "2026.12",
        "rules": [
            {
                "id": "js-device-entries",
                "kind": "breaking_change",
                "symbol": "config_entries",
                "breaks_in": "2027.8",
                "message": "uses removed field",
                "source": "https://example.com",
                "matchable": True,
                "match": {"type": "js", "token": "config_entries"},
            }
        ],
        "integrations": [
            {
                "full_name": "alice/my-card",
                "category": "plugin",
                "findings": [
                    {
                        "rule_id": "js-device-entries",
                        "breaks_in": "2027.8",
                        "file": "dist/my-card.js",
                        "line": 1,
                    }
                ],
            }
        ],
        "clean_cards": ["fork-clean", "partial-affected", "commit-card", "manual-card"],
        "ambiguous_card_names": ["ambig-card"],
        "unverified_minified_cards": ["ambig-card"],
        "card_hashes": {
            "alice/fork-clean": {"version": "1.0.0", "files": {"fork-clean.js": "0000000000000000"}},
            "owner/partial-affected": {"version": "1.0.0", "files": {"bundle.js": "1111111111111111"}},
            "owner/commit-card": {"version": "1.0.0", "files": {"commit-card.js": "3333333333333333"}},
            "owner/manual-card": {"version": "2.0.0", "files": {"manual-card.js": "2222222222222222"}},
        },
    }
    local_scan = scan_cards(
        str(community),
        index["rules"],
        current_version="2026.12",
        www_dir=str(manual_www),
    )
    local_scan["cards"]["ambig-card"]["remote_hash_mismatch"] = True
    report = build_report(
        index,
        {},
        {"rules_matchable": 1, "domains": {}, "completed_utc": now.isoformat(), "index_generated_utc": now.isoformat()},
        cards=["my-card", "fork-clean", "partial-affected", "commit-card", "ambig-card", "manual-card"],
        local_card_scan={**local_scan, "completed_utc": now.isoformat(), "index_generated_utc": now.isoformat()},
        card_repositories={
            "my-card": {"full_name": "bob/my-card", "version": "1.0.0"},
            "fork-clean": {"full_name": "bob/fork-clean", "version": "1.0.0"},
            "partial-affected": {"full_name": "owner/partial-affected", "version": "1.0.0"},
            "commit-card": {"full_name": "owner/commit-card", "version": "", "installed_commit": "abcdef1"},
            "ambig-card": {"full_name": "owner/ambig-card", "version": "1.0.0"},
        },
        current_version="2026.12",
    )
    comps = report["scan_coverage"]["cards"]["components"]
    # bob/my-card and bob/fork-clean must not fall back to alice/* index entries.
    assert comps["my-card"]["index_match"] == "none"
    assert comps["fork-clean"]["index_match"] == "none"
    assert not [d for d in report["details"] if d["domain"] == "my-card"]
    # commit-SHA-only card is not treated as version-compatible with tagged card_hashes.
    assert comps["commit-card"]["index_match"] == "name_only"
    # ambiguous card with HACS-resolved repo + remote_hash_mismatch reports hash_mismatch, not ambiguous.
    assert comps["ambig-card"]["index_match"] == "hash_mismatch"
    # partial affected card evaluates card_hash_statuses and preview surfaces hash mismatch in reason.
    assert comps["partial-affected"]["index_match"] == "hash_mismatch"
    # manual /www/ card without version is not falsely flagged as hash_mismatch.
    assert comps["manual-card"]["index_match"] == "name_only"

    preview = build_preview(
        report["target_findings"],
        report["scan_coverage"],
        index_generated=now.isoformat(),
        now=now,
        pending=False,
        last_scan=now,
        scan_failed=False,
    )
    partial_rows = [r for r in preview["unchecked_details"] if r["name"] == "partial-affected"]
    assert partial_rows and partial_rows[0]["state"] == "partial_local"
    assert "hash mismatch" in partial_rows[0]["reason"].lower()
