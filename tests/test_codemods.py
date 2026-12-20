"""Tests for LibCST and stdlib verified codemods, patch packs, and allowlist guardrails."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.breakage_radar.repairs import (
    async_sync_issue,
    extract_repair_patch_pack,
    format_repair_patch_pack,
    is_verified_patch_pack,
)
from tools.check_local import main as check_local_main
from tools.codemods import (
    BACKEND_LIBCST,
    BACKEND_STDLIB,
    HAS_LIBCST,
    AllowlistError,
    CodemodEdit,
    CodemodResult,
    build_allowlisted_pr_draft,
    build_repairs_patch_pack,
    is_valid_dotted_symbol,
    parse_repo_allowlist,
    require_allowlisted_repo,
    rewrite_source,
    run_container_verification,
    verify_and_rewrite_source,
    verify_codemod_result,
    write_repairs_patch_pack,
)
from tools.rules_engine import Rule, load_rules

BACKENDS = [
    BACKEND_STDLIB,
    pytest.param(
        BACKEND_LIBCST,
        marks=pytest.mark.skipif(not HAS_LIBCST, reason="libcst optional extra not installed"),
    ),
]


def _hass_arg_rule() -> Rule:
    return Rule.from_dict(
        {
            "id": "core-call-async-extract-entity-ids",
            "breaks_in": "2026.10",
            "symbol": "async_extract_entity_ids",
            "message": "Drop hass argument.",
            "confidence": "high",
            "match": {
                "type": "call_hass_argument",
                "names": ["async_extract_entity_ids", "verify_domain_control"],
                "modules": ["homeassistant.helpers.service"],
            },
        }
    )


def _device_info_rules() -> list[Rule]:
    return load_rules(
        [
            {
                "id": "device-info-via-device",
                "breaks_in": "2027.8",
                "symbol": "via_device",
                "replacement": "via_device_id",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["via_device"],
                },
            },
            {
                "id": "device-info-default-manufacturer",
                "breaks_in": "2027.9",
                "symbol": "default_manufacturer",
                "replacement": "manufacturer",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["default_manufacturer"],
                },
            },
            {
                "id": "device-info-default-model",
                "breaks_in": "2027.9",
                "symbol": "default_model",
                "replacement": "model",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["default_model"],
                },
            },
            {
                "id": "device-info-default-name",
                "breaks_in": "2027.9",
                "symbol": "default_name",
                "replacement": "name",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["default_name"],
                },
            },
            {
                "id": "device-info-created-at",
                "breaks_in": "2027.9",
                "symbol": "created_at",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["created_at"],
                },
            },
            {
                "id": "device-info-modified-at",
                "breaks_in": "2027.9",
                "symbol": "modified_at",
                "confidence": "high",
                "match": {
                    "type": "call_kwarg",
                    "names": ["DeviceInfo", "async_get_or_create"],
                    "kwargs": ["modified_at"],
                },
            },
        ]
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_call_hass_argument_drops_leading_and_kwarg_hass(backend):
    src = (
        "from homeassistant.helpers.service import async_extract_entity_ids, verify_domain_control\n"
        "\n"
        "def run(hass, call):\n"
        "    a = async_extract_entity_ids(hass, call)\n"
        "    b = async_extract_entity_ids(self.hass, call)\n"
        "    c = async_extract_entity_ids(call=call, hass=hass)\n"
        "    d = async_extract_entity_ids(call)\n"
        "    verify_domain_control(hass)\n"
    )
    res = rewrite_source(
        "custom_components/demo/sensor.py", src, [_hass_arg_rule()], backend=backend
    )
    assert res.changed
    assert res.backend == backend
    assert res.rewritten == (
        "from homeassistant.helpers.service import async_extract_entity_ids, verify_domain_control\n"
        "\n"
        "def run(hass, call):\n"
        "    a = async_extract_entity_ids(call)\n"
        "    b = async_extract_entity_ids(call)\n"
        "    c = async_extract_entity_ids(call=call)\n"
        "    d = async_extract_entity_ids(call)\n"
        "    verify_domain_control()\n"
    )
    assert "--- a/custom_components/demo/sensor.py" in res.unified_diff()


@pytest.mark.parametrize("backend", BACKENDS)
def test_import_from_module_swap_preserves_multiline_comments(backend):
    rule = Rule.from_dict(
        {
            "id": "core-import-config-entry-scannerentity",
            "breaks_in": "2027.5",
            "symbol": "ScannerEntity",
            "replacement": "homeassistant.components.device_tracker.ScannerEntity",
            "confidence": "high",
            "match": {
                "type": "import_from",
                "modules": ["homeassistant.components.device_tracker.config_entry"],
                "names": ["ScannerEntity"],
            },
        }
    )
    src = (
        "from homeassistant.components.device_tracker.config_entry import (\n"
        "    ScannerEntity,  # keep comment\n"
        ")\n"
    )
    res = rewrite_source(
        "custom_components/demo/device_tracker.py", src, [rule], backend=backend
    )
    assert res.backend == backend
    assert res.rewritten == (
        "from homeassistant.components.device_tracker import (\n"
        "    ScannerEntity,  # keep comment\n"
        ")\n"
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_import_from_splits_partial_import_and_aliases_renamed_symbol(backend):
    rules = load_rules(
        [
            {
                "id": "core-import-config-entry-scannerentity",
                "breaks_in": "2027.5",
                "symbol": "ScannerEntity",
                "replacement": "homeassistant.components.device_tracker.ScannerEntity",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.components.device_tracker.config_entry"],
                    "names": ["ScannerEntity"],
                },
            },
            {
                "id": "core-import-typing-undefined",
                "breaks_in": "2027.12",
                "symbol": "UNDEFINED",
                "replacement": "homeassistant.helpers.typing.Undefined",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.helpers.typing"],
                    "names": ["UNDEFINED"],
                },
            },
        ]
    )
    src = (
        "from homeassistant.components.device_tracker.config_entry import OtherThing, ScannerEntity\n"
        "from homeassistant.helpers.typing import UNDEFINED\n"
    )
    res = rewrite_source("custom_components/demo/__init__.py", src, rules, backend=backend)
    assert res.backend == backend
    assert res.rewritten == (
        "from homeassistant.components.device_tracker.config_entry import OtherThing\n"
        "from homeassistant.components.device_tracker import ScannerEntity\n"
        "from homeassistant.helpers.typing import Undefined as UNDEFINED\n"
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_import_from_skips_raw_string_replacements(backend):
    assert not is_valid_dotted_symbol("assumed")
    assert not is_valid_dotted_symbol("p/m³")
    assert is_valid_dotted_symbol("homeassistant.helpers.typing.Undefined")

    rules = load_rules(
        [
            {
                "id": "core-import-config-entries-conn-class-assumed",
                "breaks_in": "2027.5",
                "symbol": "CONN_CLASS_ASSUMED",
                "replacement": "assumed",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.config_entries"],
                    "names": ["CONN_CLASS_ASSUMED"],
                },
            },
            {
                "id": "core-import-const-attr-manufacturer",
                "breaks_in": "2027.12",
                "symbol": "ATTR_MANUFACTURER",
                "replacement": "manufacturer",
                "confidence": "high",
                "match": {
                    "type": "import_from",
                    "modules": ["homeassistant.const"],
                    "names": ["ATTR_MANUFACTURER"],
                },
            },
        ]
    )
    src = (
        "from homeassistant.config_entries import CONN_CLASS_ASSUMED\n"
        "from homeassistant.const import ATTR_MANUFACTURER\n"
    )
    res = rewrite_source("custom_components/demo/config_flow.py", src, rules, backend=backend)
    assert not res.changed


@pytest.mark.parametrize("backend", BACKENDS)
def test_device_info_kwarg_renames_and_drops(backend):
    src = (
        "from homeassistant.helpers.device_registry import DeviceInfo\n"
        "\n"
        "info = DeviceInfo(\n"
        "    identifiers={('demo', '1')},\n"
        "    via_device=('demo', 'hub'),\n"
        "    default_manufacturer='Acme',\n"
        "    default_model='X1',\n"
        "    default_name='Sensor',\n"
        "    created_at=123,\n"
        "    modified_at=456,\n"
        ")\n"
    )
    res = rewrite_source(
        "custom_components/demo/sensor.py", src, _device_info_rules(), backend=backend
    )
    assert res.changed
    assert res.backend == backend
    assert res.rewritten == (
        "from homeassistant.helpers.device_registry import DeviceInfo\n"
        "\n"
        "info = DeviceInfo(\n"
        "    identifiers={('demo', '1')},\n"
        "    via_device_id=('demo', 'hub'),\n"
        "    manufacturer='Acme',\n"
        "    model='X1',\n"
        "    name='Sensor',\n"
        ")\n"
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_device_info_does_not_create_duplicate_keyword(backend):
    src = "info = DeviceInfo(name='Real', default_name='Fallback')\n"
    res = rewrite_source(
        "custom_components/demo/sensor.py", src, _device_info_rules(), backend=backend
    )
    assert not res.changed


@pytest.mark.parametrize("backend", BACKENDS)
def test_shipped_rules_json_smoke_test(repo_root, backend):
    payload = json.loads((repo_root / "data" / "rules.json").read_text(encoding="utf-8"))
    rules = [r for r in load_rules(payload["rules"]) if r.matchable]
    src = (
        "from homeassistant.config_entries import CONN_CLASS_ASSUMED\n"
        "from homeassistant.components.device_tracker.config_entry import ScannerEntity\n"
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "from homeassistant.helpers.device_registry import DeviceInfo\n"
        "\n"
        "def f(hass, call):\n"
        "    ids = async_extract_entity_ids(hass, call)\n"
        "    return DeviceInfo(via_device=('a', 'b'), created_at=1)\n"
    )
    res = rewrite_source(
        "custom_components/demo/device_tracker.py", src, rules, backend=backend
    )
    assert "CONN_CLASS_ASSUMED" in res.rewritten
    assert "from homeassistant.components.device_tracker import ScannerEntity" in res.rewritten
    assert "async_extract_entity_ids(call)" in res.rewritten
    assert "DeviceInfo(via_device_id=('a', 'b'))" in res.rewritten


@pytest.mark.parametrize("backend", BACKENDS)
def test_verify_and_rewrite_clears_findings_and_records_hashes(backend):
    src = (
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "\n"
        "def run(hass, call):\n"
        "    return async_extract_entity_ids(hass, call)\n"
    )
    verified = verify_and_rewrite_source(
        "custom_components/demo/sensor.py", src, [_hass_arg_rule()], backend=backend
    )
    assert verified.verified is True
    assert verified.verification.syntax_ok is True
    assert verified.verification.rescan_ok is True
    assert verified.verification.cleared_rules == ("core-call-async-extract-entity-ids",)
    assert verified.verification.remaining_findings == 0
    assert verified.verification.introduced_findings == 0
    assert verified.sha256_before != verified.sha256_after


def test_verify_codemod_rejects_syntax_error_uncleared_and_regression():
    rule = _hass_arg_rule()
    orig = (
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "async_extract_entity_ids(hass, call)\n"
    )
    edit = (CodemodEdit(0, 1, "", rule.id, "synthetic"),)

    bad_syntax = CodemodResult("custom_components/demo/a.py", orig, "def broken(:\n", edit)
    v_syn = verify_codemod_result(bad_syntax, [rule])
    assert v_syn.verified is False
    assert v_syn.verification.syntax_ok is False

    uncleared = CodemodResult("custom_components/demo/a.py", orig, orig + "\n", edit)
    v_unc = verify_codemod_result(uncleared, [rule])
    assert v_unc.verified is False
    assert v_unc.verification.rescan_ok is False
    assert "did not clear" in v_unc.verification.failure_reason

    regression_rules = [rule, *_device_info_rules()]
    regressed = CodemodResult(
        "custom_components/demo/a.py",
        orig,
        (
            "from homeassistant.helpers.service import async_extract_entity_ids\n"
            "from homeassistant.helpers.device_registry import DeviceInfo\n"
            "async_extract_entity_ids(call)\n"
            "DeviceInfo(via_device=('a', 'b'))\n"
        ),
        edit,
    )
    v_reg = verify_codemod_result(regressed, regression_rules)
    assert v_reg.verified is False
    assert v_reg.verification.introduced_findings == 1


def test_ephemeral_container_verification_hook_stages_and_cleans_up():
    src = (
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "async_extract_entity_ids(hass, call)\n"
    )
    seen_dirs: list[Path] = []

    def _ok_hook(staged_root: Path, result: CodemodResult) -> tuple[bool, str]:
        seen_dirs.append(staged_root)
        staged = staged_root / result.path
        assert staged.is_file()
        assert "async_extract_entity_ids(call)" in staged.read_text(encoding="utf-8")
        return True, "ephemeral container ok"

    ok = verify_and_rewrite_source(
        "custom_components/demo/sensor.py",
        src,
        [_hass_arg_rule()],
        container_verifier=_ok_hook,
    )
    assert ok.verified is True
    assert ok.verification.container_verified is True
    assert seen_dirs and not seen_dirs[0].exists()

    failed = verify_and_rewrite_source(
        "custom_components/demo/sensor.py",
        src,
        [_hass_arg_rule()],
        container_verifier=lambda _d, _r: (False, "container import failed"),
    )
    assert failed.verified is False
    assert failed.verification.container_verified is False

    pack = build_repairs_patch_pack("demo", [ok, failed])
    assert pack["verified_files"] == 1
    assert len(pack["rejected"]) == 1
    assert pack["outbound_pr_enabled"] is False


def test_run_container_verification_builds_readonly_isolated_docker_argv(tmp_path):
    captured: list[list[str]] = []

    def _fake_runner(argv, **_kwargs):
        captured.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, detail = run_container_verification(
        tmp_path,
        "custom_components/demo/sensor.py",
        image="ghcr.io/home-assistant/home-assistant:stable",
        runner=_fake_runner,
    )
    assert ok is True
    assert "passed" in detail
    assert captured == [
        [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--read-only",
            "-v",
            f"{tmp_path}:/workspace:ro",
            "ghcr.io/home-assistant/home-assistant:stable",
            "python3",
            "-m",
            "py_compile",
            "/workspace/custom_components/demo/sensor.py",
        ]
    ]


def test_repairs_patch_pack_validation_formatting_and_sync(tmp_path):
    src = (
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "TOKEN = 'ghp_1234567890abcdef123456'\n"
        "async_extract_entity_ids(hass, call)\n"
    )
    verified = verify_and_rewrite_source(
        "custom_components/demo/sensor.py", src, [_hass_arg_rule()]
    )
    pack = build_repairs_patch_pack("demo", [verified], target_release="2026.10")
    out_file = write_repairs_patch_pack(pack, tmp_path / "demo_patch_pack.json")
    loaded = json.loads(out_file.read_text(encoding="utf-8"))

    assert is_verified_patch_pack(loaded) is True
    assert extract_repair_patch_pack({"patch_packs": {"demo": loaded}}, "demo") == loaded

    # Unverified packs must never be accepted by Repairs.
    tampered = json.loads(json.dumps(loaded))
    tampered["patches"][0]["verification"]["rescan_ok"] = False
    assert is_verified_patch_pack(tampered) is False
    assert extract_repair_patch_pack({"patch_packs": {"demo": tampered}}, "demo") is None

    rendered = format_repair_patch_pack(loaded)
    assert "Verified local patch pack (1 file)" in rendered
    assert "git apply" in rendered
    assert "ghp_1234567890abcdef123456" not in rendered
    assert "TOKEN=<redacted>" in rendered

    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.const import DOMAIN

    if hasattr(ir, "created"):
        ir.created.clear()
        hass = SimpleNamespace()
        report = {
            "broken_now": {"demo": "2026.10"},
            "imminent": {},
            "broken_now_cards": {},
            "imminent_cards": {},
            "summarised_domains": [],
            "summarised_cards": [],
            "links": {"demo": {"repository": "owner/demo", "repo_url": "https://github.com/owner/demo"}},
            "installed_versions": {"demo": "1.0.0"},
            "schedule": [],
            "patch_packs": {"demo": loaded},
        }
        async_sync_issue(hass, report)
        issue = ir.created.get((DOMAIN, "broken_now_demo"))
        assert issue is not None
        assert issue["data"]["has_patch_pack"] is True
        assert "Verified local patch pack" in issue["translation_placeholders"]["where"]


def test_allowlist_guardrail_blocks_unsolicited_prs_and_wildcards(tmp_path):
    src = (
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "async_extract_entity_ids(hass, call)\n"
    )
    verified = verify_and_rewrite_source(
        "custom_components/demo/sensor.py", src, [_hass_arg_rule()]
    )
    pack = build_repairs_patch_pack("demo", [verified])

    with pytest.raises(AllowlistError):
        require_allowlisted_repo("someone/hacs-integration", None)
    with pytest.raises(AllowlistError):
        require_allowlisted_repo("someone/hacs-integration", [])
    with pytest.raises(AllowlistError):
        require_allowlisted_repo("someone/hacs-integration", ["Booyaka101/my-integration"])
    with pytest.raises(AllowlistError):
        parse_repo_allowlist(["Booyaka101/*"])
    with pytest.raises(AllowlistError):
        parse_repo_allowlist(["*"])
    with pytest.raises(AllowlistError):
        build_allowlisted_pr_draft("someone/hacs-integration", pack, allowlist=None)

    allow_file = tmp_path / "allowlist.txt"
    allow_file.write_text("# explicit opt-in\nBooyaka101/my-integration\n", encoding="utf-8")
    draft = build_allowlisted_pr_draft(
        "Booyaka101/my-integration", pack, allowlist=[str(allow_file)]
    )
    assert draft["allowlisted"] is True
    assert draft["auto_submitted"] is False
    assert draft["repo"] == "Booyaka101/my-integration"
    assert draft["verified_files"] == 1


def test_check_local_cli_emits_patch_pack_and_enforces_allowlist(tmp_path):
    comp = tmp_path / "custom_components" / "demo"
    comp.mkdir(parents=True)
    (comp / "sensor.py").write_text(
        "from homeassistant.helpers.service import async_extract_entity_ids\n"
        "async_extract_entity_ids(hass, call)\n",
        encoding="utf-8",
    )
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "core-call-async-extract-entity-ids",
                        "breaks_in": "2026.10",
                        "symbol": "async_extract_entity_ids",
                        "message": "Drop hass argument.",
                        "confidence": "high",
                        "match": {
                            "type": "call_hass_argument",
                            "names": ["async_extract_entity_ids"],
                            "modules": ["homeassistant.helpers.service"],
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    pack_out = tmp_path / "repairs-pack.json"
    rc = check_local_main(
        [
            str(tmp_path),
            "--rules",
            str(rules_path),
            "--patch-pack-out",
            str(pack_out),
            "--fail-on",
            "never",
        ]
    )
    assert rc == 0
    pack = json.loads(pack_out.read_text(encoding="utf-8"))
    assert pack["verified_files"] == 1
    assert pack["outbound_pr_enabled"] is False

    # Outbound PR draft without allowlist MUST fail closed with exit 2.
    rc_blocked = check_local_main(
        [
            str(tmp_path),
            "--rules",
            str(rules_path),
            "--pr-repo",
            "thirdparty/unsolicited-hacs-repo",
        ]
    )
    assert rc_blocked == 2

    # Explicitly allowlisted repo succeeds and writes a dry-run PR draft.
    pr_out = tmp_path / "pr-draft.json"
    rc_allowed = check_local_main(
        [
            str(tmp_path),
            "--rules",
            str(rules_path),
            "--pr-repo",
            "Booyaka101/my-integration",
            "--allowlist",
            "Booyaka101/my-integration",
            "--pr-draft-out",
            str(pr_out),
            "--fail-on",
            "never",
        ]
    )
    assert rc_allowed == 0
    draft = json.loads(pr_out.read_text(encoding="utf-8"))
    assert draft["allowlisted"] is True
    assert draft["auto_submitted"] is False
    assert draft["verified_files"] == 1
