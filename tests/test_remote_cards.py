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
    candidate_card_refs,
    valid_repo_slug,
)
from custom_components.breakage_radar.report import build_report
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
    (card_dir / "card-tools.js").write_text("x" * 6000 + "\n", encoding="utf-8")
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
            "card-tools.js": b"a" * 6000 + b"\n",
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
