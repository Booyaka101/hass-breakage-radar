"""A fallback, a reachable use and an unresolved match are different evidence."""

from datetime import date, datetime, timedelta
from textwrap import dedent

import pytest

from custom_components.breakage_radar.preview import build_preview
from custom_components.breakage_radar.report import build_report
from tools.rules_engine import match_js_source, match_source, scan_sources

_REGISTRY = "device-registry-async-get-device"
_UPDATE = "device-registry-config-entry-mutation-params"
_ENTRY = "device-entry-primary-config-entry"
_IMPORT = "core-import-config-entry-scannerentity"
_CONCENTRATION = "core-import-const-concentration-parts-per-million"

_LOOKUP = """\
from homeassistant.helpers import device_registry as dr

def lookup(registry: dr.DeviceRegistry, identifier, entry_id):
    modern_lookup = getattr(registry, "async_get_device_by_identifier", None)
    if modern_lookup is not None:
        return modern_lookup(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})
"""
_MUTATION = """\
import inspect
from homeassistant.helpers.device_registry import DeviceRegistry

def move(registry: DeviceRegistry, device_id, entry_id, subentry):
    params = inspect.signature(registry.async_update_device).parameters
    if "new_config_entry_id" in params:
        registry.async_update_device(device_id, new_config_entry_id=entry_id)
        return
    registry.async_update_device(device_id, add_config_entry_id=entry_id)
    registry.async_update_device(device_id, remove_config_subentry_id=subentry)
"""
_SINGLE_OWNER = """\
from homeassistant.helpers import device_registry as dr

def single_owner(device):
    return hasattr(device, "config_entry_id")

def owner(device: dr.DeviceEntry):
    if single_owner(device):
        return device.config_entry_id
    return device.primary_config_entry
"""
_TRACKER_IMPORT = """\
try:
    from homeassistant.components.device_tracker import ScannerEntity as Scanner
except ImportError:
    from homeassistant.components.device_tracker.config_entry import ScannerEntity as Scanner
"""
_UNIT_IMPORT = """\
try:
    from homeassistant.const import UnitOfRatio
    PPM = UnitOfRatio.PARTS_PER_MILLION
except ImportError:
    from homeassistant.const import CONCENTRATION_PARTS_PER_MILLION as PPM
"""
_VERSION_GATE = """\
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION

if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 7):
    from homeassistant.const import UnitOfRatio
    PPM = UnitOfRatio.PARTS_PER_MILLION
else:
    from homeassistant.const import CONCENTRATION_PARTS_PER_MILLION as PPM
"""


@pytest.mark.parametrize(("rule_id", "source", "change", "uncertain"), [
    (_REGISTRY, _LOOKUP, ("modern_lookup is not None", "modern_lookup is None"), False),
    (_REGISTRY, _LOOKUP, ("registry: dr.DeviceRegistry", "registry"), True),
    (_REGISTRY, _LOOKUP, ("modern_lookup is not None", "modern_lookup is not None and entry_id"), False),
    (_UPDATE, _MUTATION, ("new_config_entry_id\" in", "unrelated\" in"), False),
    (_UPDATE, _MUTATION, ("inspect.signature(registry.", "inspect.signature(other."), False),
    (_ENTRY, _SINGLE_OWNER, ("hasattr(device", "hasattr(other"), False),
    (_IMPORT, _TRACKER_IMPORT, ("import ScannerEntity as Scanner\nexcept", "import ScannerEntity as Scanner, Other\nexcept"), False),
    (_CONCENTRATION, _UNIT_IMPORT, ("except ImportError", "except Exception"), False),
    (_CONCENTRATION, _VERSION_GATE, ("(2026, 7)", "(2028, 7)"), False),
    (_CONCENTRATION, _VERSION_GATE, (">=", "<"), False),
])
def test_modern_fallback_and_reachable_or_unproved_counterpart(
    rule_id, source, change, uncertain, shipped_matchable_rules,
):
    def hits(text):
        return [
            hit for hit in match_source("custom_components/example/setup.py", text, shipped_matchable_rules)
            if hit.rule_id == rule_id
        ]
    assert not hits(source)
    result = hits(source.replace(*change))
    assert result and all(bool(hit.uncertainty) is uncertain for hit in result)


def test_runtime_guards_are_node_local(shipped_matchable_rules):
    source = dedent("""\
        from typing import TYPE_CHECKING as CHECK
        from homeassistant.helpers import sun

        if CHECK:
            from homeassistant.components.device_tracker.config_entry import ScannerEntity
        value = sun.get_astral_location(hass) if False else sun.get_astral_location(hass)
    """)
    findings = match_source("custom_components/example/setup.py", source, shipped_matchable_rules)
    assert [(f.rule_id, f.line) for f in findings] == [("core-call-get-astral-location", 6)]
    assert not findings[0].uncertainty


def test_modern_registry_walrus_requires_the_same_registry(shipped_matchable_rules):
    source = dedent("""\
        from homeassistant.helpers.device_registry import DeviceRegistry

        def get(registry: DeviceRegistry, other: DeviceRegistry, ids):
            if (modern := getattr(registry, "async_get_devices", None)) is not None:
                return modern(identifiers=ids)
            return registry.async_get_device(identifiers=ids)
    """)
    path = "custom_components/example/setup.py"
    assert not match_source(path, source, shipped_matchable_rules)
    hits = match_source(path, source.replace("getattr(registry", "getattr(other"), shipped_matchable_rules)
    assert [(f.rule_id, f.uncertainty) for f in hits] == [(_REGISTRY, "")]


@pytest.mark.parametrize(("annotation", "access", "rule_id"), [
    ("DeviceRegistry", "receiver.async_get_device(identifiers=ids)", _REGISTRY),
    ("DeviceEntry", "receiver.config_entries", "device-entry-config-entries"),
])
def test_rebound_receivers_stay_review_only(annotation, access, rule_id, shipped_matchable_rules):
    path = "custom_components/example/setup.py"

    def scan(rebind="", shadow=""):
        source = (
            f"from homeassistant.helpers.device_registry import {annotation}\n"
            f"{shadow}"
            f"def lookup(receiver: {annotation}, other, ids):\n"
            f"{rebind}    return {access}\n"
        )
        return [hit for hit in match_source(path, source, shipped_matchable_rules) if hit.rule_id == rule_id]

    [confirmed] = scan()
    [uncertain] = scan("    receiver = other\n")
    [shadowed] = scan(shadow=f"{annotation} = LocalClass\n")
    assert not confirmed.uncertainty
    assert uncertain.uncertainty
    assert shadowed.uncertainty


@pytest.mark.parametrize(("source", "uncertain"), [
    ('return connection.sendMessagePromise({ type: "config/device_registry/remove_config_entry" })', False),
    ('const msg = "config/device_registry/remove_config_entry"; other.callWS({type: "ping"});', True),
    ('const msg = `connection.callWS({type: "config/device_registry/remove_config_entry"})`;', True),
    ('return hass.callWS({type: "config/device_registry/remove_config_entry" + suffix});', True),
])
def test_ws_token_is_not_automatically_a_command(source, uncertain, shipped_matchable_rules):
    [finding] = match_js_source("card.js", source, shipped_matchable_rules)
    assert bool(finding.uncertainty) is uncertain


@pytest.mark.parametrize("current, day, expected", [
    ("2027.9", date(2027, 9, 1), "broken_now"),
    ("2027.7", date(2027, 7, 31), "imminent"),
    ("2026.12", date(2026, 12, 1), "upcoming"),
])
def test_each_repair_level_requires_local_confirmed_evidence(
    sample_index, current, day, expected,
):
    domain = sample_index["integrations"][0]["domain"]
    [finding] = sample_index["integrations"][0]["findings"]
    finding["breaks_in"] = sample_index["rules"][0]["breaks_in"] = "2027.8"
    installed = {domain: "1.0"}

    def report(local=None):
        return build_report(sample_index, installed, local, current_version=current,
                            today=day, preview_target="2027.8")

    def local(evidence):
        return {
            "rules_matchable": 1,
            "domains": {domain: {"status": "affected", "findings": [evidence]}},
        }

    def buckets(r):
        return list(r["broken_now"]) + list(r["imminent"]) + r["summarised_domains"]

    for advisory in (report(), report(local({**finding, "uncertainty": "Unresolved receiver"}))):
        assert buckets(advisory) == []
        assert advisory["details"][0]["when"] == "unconfirmed"
        assert advisory["target_findings"]["blocker_count"] == 0
        assert advisory["target_findings"]["unconfirmed_count"] == 1
        assert domain not in advisory["clean_domains"]
    confirmed = report(local(finding))
    assert buckets(confirmed) == [domain]
    assert confirmed["details"][0]["when"] == expected
    assert confirmed["target_findings"]["blocker_count"] == 1


def test_uncertainty_does_not_look_like_a_clean_preview():
    now = datetime.fromisoformat("2026-12-03T12:00:00+00:00")
    preview = build_preview(
        {"target_release": "2026.12", "blocker_count": 0, "unknown_deadlines": 0,
         "unconfirmed_count": 1},
        {}, index_generated=now.isoformat(), now=now, last_scan=now,
        pending=False, scan_failed=False,
    )
    assert preview["status"] == "incomplete"
    assert preview["next_step"] == "review_unconfirmed"


@pytest.mark.parametrize("condition", ["fresh", "aged", "failed", "changed_rules"])
def test_old_local_hits_are_not_new_repairs_and_do_not_mask_the_index(sample_index, condition):
    now = datetime.fromisoformat("2026-12-03T12:00:00+00:00")
    entry = sample_index["integrations"][0]
    domain = entry["domain"]
    sample_index["generated_utc"] = now.isoformat()
    completed = now - timedelta(days=2 if condition == "aged" else 0)
    local = {
        "domains": {domain: {"status": "affected", "findings": entry["findings"]}},
        "rules_matchable": 1,
        "completed_utc": completed.isoformat(),
        "index_generated_utc": sample_index["generated_utc"],
        **({"rules_fingerprint": "different"} if condition == "changed_rules" else {}),
    }
    report = build_report(
        sample_index, {domain: entry["version"]}, local, now=now, preview_target="2027.5",
        unavailable_scans={"integrations"} if condition == "failed" else (),
    )
    coverage = report["scan_coverage"]["integrations"]["components"][domain]
    if condition == "fresh":
        assert report["affected_domains"] == [domain]
        assert coverage["status"] == "affected"
        assert {item["source"] for item in report["details"]} == {"local"}
    else:
        assert not report["affected_domains"]
        assert coverage["status"] == "unknown"
        assert {item["source"] for item in report["details"]} == {"index", "local"}
        assert {item["when"] for item in report["details"]} == {"unconfirmed"}


@pytest.mark.parametrize("now", ["2026.12", "2027.5"])
def test_incomplete_scan_does_not_carry_a_repair_to_a_new_version(sample_index, now):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.const import DOMAIN, ISSUE_ID
    from custom_components.breakage_radar.repairs import async_sync_issue

    if not hasattr(ir, "created"):
        pytest.skip("requires the lightweight issue registry")
    ir.created.clear()
    entry = sample_index["integrations"][0]
    domain = entry["domain"]
    key = DOMAIN, ISSUE_ID if now == "2026.12" else f"broken_now_{domain}"
    local = {"domains": {domain: {"status": "affected", "findings": entry["findings"]}}}
    kwargs = {"current_version": now, "today": date(2026, 12, 1)}
    fresh = build_report(sample_index, {domain: "1.0"}, local, **kwargs)
    async_sync_issue(None, fresh)
    assert key in ir.created

    def incomplete(version):
        report = build_report(
            sample_index, {domain: version}, local, unavailable_scans={"integrations"}, **kwargs,
        )
        report["repair_verification"] = {"integrations": {"unchecked": [domain]}}
        async_sync_issue(None, report)

    incomplete("1.0")
    assert key in ir.created
    incomplete("2.0")
    assert key not in ir.created


def test_a_broken_component_does_not_get_a_second_imminent_alert(sample_index):
    entry = sample_index["integrations"][0]
    domain = entry["domain"]
    [old] = entry["findings"]
    future_rule = {**sample_index["rules"][0], "id": "future-rule", "breaks_in": "2027.6"}
    future = {**old, "rule_id": "future-rule", "breaks_in": "2027.6"}
    sample_index["rules"].append(future_rule)
    local = {"domains": {domain: {"status": "affected", "findings": [old, future]}}}
    report = build_report(
        sample_index, {domain: "1.0"}, local, current_version="2027.5", today=date(2027, 5, 31),
    )
    assert report["broken_now"] == {domain: "2027.5"}
    assert report["imminent"] == {}
    assert {item["rule_id"] for item in report["details"]} == {old["rule_id"], "future-rule"}


def test_only_a_current_local_scan_can_mark_a_card_clean(sample_index):
    sample_index["clean_cards"] = ["example"]
    now = datetime.fromisoformat("2026-12-03T12:00:00+00:00")
    local = {"cards": {"example": {"status": "clean"}}, "rules_matchable": 1}
    for completed in (None, now - timedelta(days=2), now):
        report = build_report(
            sample_index, {}, cards=["example"], now=now,
            local_card_scan=None if completed is None else {**local, "completed_utc": completed.isoformat()},
        )
        assert report["clean_cards"] == (["example"] if completed == now else [])
        assert report["cards_not_analysed"] == ([] if completed == now else ["example"])


def test_annotated_concentration_and_undefined_import_fallbacks(shipped_matchable_rules):
    hon_source = dedent("""\
        try:
            from homeassistant.const import UnitOfDensity, UnitOfRatio
            MICROGRAMS_PER_CUBIC_METER: str = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
            PARTS_PER_MILLION: str = UnitOfRatio.PARTS_PER_MILLION
        except ImportError:
            from homeassistant.const import (
                CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
                CONCENTRATION_PARTS_PER_MILLION,
            )
            MICROGRAMS_PER_CUBIC_METER = CONCENTRATION_MICROGRAMS_PER_CUBIC_METER
            PARTS_PER_MILLION = CONCENTRATION_PARTS_PER_MILLION
    """)
    assert not match_source("custom_components/hon/sensor.py", hon_source, shipped_matchable_rules)
    assert match_source(
        "custom_components/hon/sensor.py",
        hon_source.replace("except ImportError:", "except Exception:"),
        shipped_matchable_rules,
    )
    assert match_source(
        "custom_components/hon/sensor.py",
        hon_source.replace("UnitOfRatio.PARTS_PER_MILLION", "UnitOfRatio.PARTS_PER_BILLION"),
        shipped_matchable_rules,
    )

    undefined_source = dedent("""\
        try:
            from homeassistant.helpers.typing import Undefined as UNDEFINED
        except ImportError:
            from homeassistant.helpers.typing import UNDEFINED
    """)
    assert not match_source("custom_components/example/entity.py", undefined_source, shipped_matchable_rules)
    assert match_source(
        "custom_components/example/entity.py",
        undefined_source.replace("Undefined as UNDEFINED", "Undefined as OTHER"),
        shipped_matchable_rules,
    )
    assert match_source(
        "custom_components/example/entity.py",
        undefined_source.replace("Undefined as UNDEFINED", "Undefined as UNDEFINED, ConfigType"),
        shipped_matchable_rules,
    )

    bambu_source = dedent("""\
        try:
            from homeassistant.const import UnitOfDensity
        except ImportError:
            from homeassistant.const import (
                CONCENTRATION_MICROGRAMS_PER_CUBIC_METER as _MICROGRAMS_PER_CUBIC_METER,
            )
        else:
            _MICROGRAMS_PER_CUBIC_METER = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
    """)
    assert not match_source("custom_components/bambu_lab/definitions.py", bambu_source, shipped_matchable_rules)
    assert match_source(
        "custom_components/bambu_lab/definitions.py",
        bambu_source.replace("UnitOfDensity.MICROGRAMS_PER_CUBIC_METER", "UnitOfDensity.GRAMS_PER_CUBIC_METER"),
        shipped_matchable_rules,
    )
    assert match_source(
        "custom_components/bambu_lab/definitions.py",
        bambu_source + "    print('extra')\n",
        shipped_matchable_rules,
    )


@pytest.mark.parametrize(("guard", "const_source", "expected_hits"), [
    (
        "if mlc.HA_VERSION >= (2026, 9):\n    pass\nelse:\n    reg.async_get_device(identifiers=ids)\n",
        "from homeassistant import const as hac\nHA_VERSION: tuple[int, int] = (hac.MAJOR_VERSION, hac.MINOR_VERSION)\n",
        0,
    ),
    (
        "if ready and (mlc.HA_VERSION < (2026, 9)):\n    reg.async_get_device(identifiers=ids)\n",
        "from homeassistant import const as hac\nHA_VERSION = (hac.MAJOR_VERSION, hac.MINOR_VERSION)\n",
        0,
    ),
    (
        "if ready or (mlc.HA_VERSION < (2026, 9)):\n    reg.async_get_device(identifiers=ids)\n",
        "from homeassistant import const as hac\nHA_VERSION = (hac.MAJOR_VERSION, hac.MINOR_VERSION)\n",
        1,
    ),
    (
        "if mlc.HA_VERSION <= (2027, 7):\n    reg.async_get_device(identifiers=ids)\n",
        "from homeassistant import const as hac\nHA_VERSION = (hac.MAJOR_VERSION, hac.MINOR_VERSION)\n",
        0,
    ),
    (
        "if mlc.HA_VERSION <= (2027, 8):\n    reg.async_get_device(identifiers=ids)\n",
        "from homeassistant import const as hac\nHA_VERSION = (hac.MAJOR_VERSION, hac.MINOR_VERSION)\n",
        1,
    ),
    (
        "if mlc.HA_VERSION >= (2028, 1):\n    pass\nelse:\n    reg.async_get_device(identifiers=ids)\n",
        "from homeassistant import const as hac\nHA_VERSION = (hac.MAJOR_VERSION, hac.MINOR_VERSION)\n",
        1,
    ),
    (
        "if mlc.HA_VERSION >= (2026, 9):\n    pass\nelse:\n    reg.async_get_device(identifiers=ids)\n",
        "HA_VERSION = (2026, 12)\n",
        1,
    ),
    (
        "if mlc.HA_VERSION >= (2026, 9):\n    pass\nelse:\n    reg.async_get_device(identifiers=ids)\n",
        "from homeassistant import const as hac\nHA_VERSION = (hac.MAJOR_VERSION, hac.MINOR_VERSION)\nHA_VERSION = (1, 0)\n",
        1,
    ),
])
def test_cross_module_ha_version_constant_guards(guard, const_source, expected_hits, shipped_matchable_rules):
    files = [
        ("custom_components/example/const.py", const_source),
        (
            "custom_components/example/helpers/device.py",
            "from homeassistant.helpers.device_registry import DeviceRegistry\n"
            "from .. import const as mlc\n"
            "def lookup(reg: DeviceRegistry, ids, ready):\n"
            + "\n".join(f"    {line}" for line in guard.splitlines())
            + "\n",
        ),
    ]
    hits = [f for f in scan_sources(files, (), shipped_matchable_rules) if f.rule_id == _REGISTRY]
    assert len(hits) == expected_hits


def test_same_file_awesomeversion_constant_guard(shipped_matchable_rules):
    source = dedent("""\
        from awesomeversion import AwesomeVersion
        from homeassistant.const import __version__ as HA_VER
        from homeassistant.helpers.device_registry import DeviceRegistry

        CURRENT_HA = AwesomeVersion(HA_VER)

        def lookup(reg: DeviceRegistry, ids):
            if CURRENT_HA >= "2026.9":
                return None
            else:
                return reg.async_get_device(identifiers=ids)
    """)
    assert not match_source("custom_components/example/setup.py", source, shipped_matchable_rules)
    assert match_source(
        "custom_components/example/setup.py",
        source.replace('"2026.9"', '"2028.1"'),
        shipped_matchable_rules,
    )


def test_summary_repair_fix_flow_ignores_snoozes_and_rescans(monkeypatch):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from homeassistant.helpers import issue_registry as ir

    from custom_components.breakage_radar.const import (
        CONF_IGNORED_DOMAINS,
        CONF_SNOOZE_DAYS,
        CONF_SNOOZE_DOMAINS,
        CONF_SNOOZED_DOMAINS,
        DOMAIN,
        ISSUE_ID,
    )
    from custom_components.breakage_radar.repairs import (
        ManageWarningsRepairFlow,
        async_create_fix_flow,
    )

    updated_options = []
    rescanned = []

    class FakeEntries:
        def __init__(self, entry):
            self._entry = entry

        def async_entries(self, domain):
            return [self._entry] if domain == DOMAIN else []

        def async_update_entry(self, entry, *, options):
            entry.options = options
            updated_options.append(options)

    class FakeCoordinator:
        data = {"summarised_domains": ["alpha", "beta"], "summarised_cards": ["gamma"]}

        async def async_request_scan(self):
            rescanned.append(True)

    today = datetime.now(UTC).date()
    kept_until = (today + timedelta(days=40)).isoformat()
    entry = SimpleNamespace(
        entry_id="entry-1",
        options={
            CONF_IGNORED_DOMAINS: ["existing"],
            CONF_SNOOZED_DOMAINS: {"kept": kept_until, "expired": "2020-01-01"},
        },
    )
    coordinator = FakeCoordinator()
    tasks = []
    hass = SimpleNamespace(
        data={DOMAIN: {"entry-1": coordinator}},
        config_entries=FakeEntries(entry),
        async_create_task=lambda coro: tasks.append(coro),
    )

    fake_issue = SimpleNamespace(translation_placeholders={"count": "2", "noun": "integrations"})
    monkeypatch.setattr(
        ir,
        "async_get",
        lambda _: SimpleNamespace(async_get_issue=lambda d, i: fake_issue if (d, i) == (DOMAIN, ISSUE_ID) else None),
        raising=False,
    )

    async def run():
        flow = await async_create_fix_flow(hass, ISSUE_ID, {"integrations:alpha": "1.0", "cards:gamma": 2})
        assert isinstance(flow, ManageWarningsRepairFlow)
        flow.hass = hass
        flow.issue_id = ISSUE_ID

        form = await flow.async_step_init()
        assert form["type"] == "form"
        assert form["description_placeholders"] == {"count": "2", "noun": "integrations"}

        empty = await flow.async_step_init({"ignore_domains": [], CONF_SNOOZE_DOMAINS: [], "rescan": False})
        assert empty["type"] == "form"
        assert empty["errors"] == {"base": "no_action_selected"}

        done = await flow.async_step_init({
            "ignore_domains": ["alpha"],
            CONF_SNOOZE_DOMAINS: ["alpha", "gamma"],
            CONF_SNOOZE_DAYS: "60",
            "rescan": False,
        })
        assert done["type"] == "create_entry"
        assert updated_options[-1][CONF_IGNORED_DOMAINS] == ["alpha", "existing"]
        assert updated_options[-1][CONF_SNOOZED_DOMAINS] == {
            "kept": kept_until,
            "gamma": (today + timedelta(days=60)).isoformat(),
        }

        rescan_done = await flow.async_step_init({
            "ignore_domains": [],
            CONF_SNOOZE_DOMAINS: [],
            "rescan": True,
        })
        assert rescan_done["type"] == "create_entry"
        assert len(tasks) == 1
        await tasks.pop()
        assert rescanned == [True]

    asyncio.run(run())


def test_version_tuple_int_wrap_reversed_and_three_element(shipped_matchable_rules):
    source = dedent("""\
        from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
        from homeassistant.helpers import device_registry as dr

        def lookup(hass, entity_entry):
            dev_reg = dr.async_get(hass)
            if (int(MAJOR_VERSION), int(MINOR_VERSION)) >= (2026, 9):
                return dev_reg.async_get(entity_entry.device_id, include_child_devices=False)
            return dev_reg.devices.get(entity_entry.device_id)

        def reversed_check(hass, device_id):
            dev_reg = dr.async_get(hass)
            if (2026, 9) <= (MAJOR_VERSION, MINOR_VERSION):
                return dev_reg.async_get(device_id)
            return dev_reg.devices[device_id]

        def three_elem_safe(hass, device_id):
            dev_reg = dr.async_get(hass)
            if (MAJOR_VERSION, MINOR_VERSION) < (2027, 8, 0):
                return dev_reg.devices[device_id]
            return dev_reg.async_get(device_id)

        def three_elem_reachable_on_deadline(hass, device_id):
            dev_reg = dr.async_get(hass)
            if (MAJOR_VERSION, MINOR_VERSION) < (2027, 9, 0):
                return dev_reg.devices[device_id]
            return dev_reg.async_get(device_id)
    """)
    hits = match_source("custom_components/example/helpers.py", source, shipped_matchable_rules)
    assert [(f.rule_id, f.line) for f in hits] == [
        ("device-registry-devices-mapping", 25),
    ]


def test_try_except_typeerror_and_attributeerror_compat_shims(shipped_matchable_rules):
    typeerror_source = dedent("""\
        from homeassistant.helpers import device_registry as dr

        def migrate(hass, legacy_device, entry, legacy_entry):
            dev_reg = dr.async_get(hass)
            try:
                dev_reg.async_update_device(
                    legacy_device.id,
                    new_config_entry_id=entry.entry_id,
                )
            except TypeError:
                dev_reg.async_update_device(
                    legacy_device.id,
                    add_config_entry_id=entry.entry_id,
                    remove_config_entry_id=legacy_entry.entry_id,
                )
    """)
    assert not match_source("custom_components/example/migration.py", typeerror_source, shipped_matchable_rules)
    # Extra inner call in try arguments could raise TypeError independently -> keep flagged.
    with_inner_call = typeerror_source.replace("entry.entry_id,", "build_entry_id(entry),")
    assert match_source("custom_components/example/migration.py", with_inner_call, shipped_matchable_rules)

    attr_source = dedent("""\
        from homeassistant.helpers import device_registry as dr

        def prune(hass, entry_id):
            devices = dr.async_get(hass)
            for device in dr.async_entries_for_config_entry(devices, entry_id):
                try:
                    device.config_entry_id
                except AttributeError:
                    if len(device.config_entries) > 1:
                        devices.async_update_device(device.id, remove_config_entry_id=entry_id)
    """)
    assert not match_source("custom_components/example/entity.py", attr_source, shipped_matchable_rules)


def test_device_info_via_device_annotations_guard(shipped_matchable_rules):
    source = dedent("""\
        from homeassistant.helpers import device_registry as dr

        VIA_DEVICE_ID_SUPPORTED = "via_device_id" in dr.DeviceInfo.__annotations__

        def via_gateway(hass, entry, identifier):
            if not VIA_DEVICE_ID_SUPPORTED:
                return dr.DeviceInfo(via_device=identifier)
            for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
                if identifier in device.identifiers:
                    return dr.DeviceInfo(via_device_id=device.id)
            return dr.DeviceInfo()
    """)
    assert not match_source("custom_components/example/utils.py", source, shipped_matchable_rules)
    without_modern = source.replace("via_device_id=device.id", "")
    assert match_source("custom_components/example/utils.py", without_modern, shipped_matchable_rules)


def test_registry_fallback_extensions_and_shadow_store(shipped_matchable_rules):
    source = dedent("""\
        import inspect
        from typing import Any
        from homeassistant.helpers import device_registry as dr

        SINGLE_OWNER = "new_config_entry_id" in inspect.signature(dr.DeviceRegistry.async_update_device).parameters

        def compat_lookups(registry: dr.DeviceRegistry, identifiers, connections, conn, entry_id):
            lookup: Any = getattr(registry, "async_get_devices", None)
            if lookup is not None:
                return list(lookup(identifiers=identifiers, connections=connections))
            by_conn = getattr(registry, "async_get_device_by_connection", None)
            if by_conn:
                return by_conn(conn, entry_id)
            by_ident = getattr(registry, "async_get_device_by_identifier", None)
            if by_ident is None:
                return registry.async_get_device(identifiers=identifiers, connections=connections)
            return by_ident(identifiers, entry_id)

        def two_arg_hasattr(registry: dr.DeviceRegistry, conn):
            def _has(reg, name):
                return hasattr(type(reg), name)
            if _has(registry, "async_get_device_by_connection"):
                return registry.async_get_device_by_connection(conn)
            return registry.async_get_device(connections={conn})

        def mutation_guards(hass, device: dr.DeviceEntry, entry_id):
            registry = dr.async_get(hass)
            single = "new_config_entry_id" in inspect.signature(registry.async_update_device).parameters
            for item in [device]:
                if single:
                    registry.async_update_device(item.id, new_config_entry_id=entry_id)
                else:
                    registry.async_update_device(item.id, add_config_entry_id=entry_id)

        def remove_and_boolop(hass, target: dr.DeviceEntry, entry, entry_id):
            if hasattr(target, "config_entry_id"):
                dr.async_get(hass).async_remove_device(target.id)
            elif not hasattr(target, "config_entry_id") and entry.entry_id not in target.config_entries:
                target = dr.async_get(hass).async_update_device(target.id, add_config_entry_id=entry_id)

        def subentry_guards(device_entry: dr.DeviceEntry, config_entry):
            if hasattr(device_entry, "config_subentry_id"):
                return device_entry.config_subentry_id
            if SINGLE_OWNER:
                return device_entry.config_entries_subentries.get(config_entry.entry_id)
            return device_entry.config_entries_subentries.get(config_entry.entry_id)
    """)
    assert not match_source("custom_components/example/compat.py", source, shipped_matchable_rules)

    shadow_store = dedent("""\
        class Coordinator:
            def find(self):
                return self.config_entry.runtime_data.store.async_get_device(self.device_id)
    """)
    assert not match_source("custom_components/example/coordinator.py", shadow_store, shipped_matchable_rules)

    real_with_dr_in_scope = dedent("""\
        from homeassistant.helpers import device_registry as dr

        class Coordinator:
            def find(self, hass):
                _ = dr.async_get(hass)
                return self.store.async_get_device(self.device_id)
    """)
    assert match_source("custom_components/example/coordinator.py", real_with_dr_in_scope, shipped_matchable_rules)


def test_device_tracker_and_entity_member_fixes(shipped_matchable_rules):
    in_zones_source = dedent("""\
        from homeassistant.components.device_tracker import TrackerEntity

        _HAS_IN_ZONES = hasattr(TrackerEntity, "in_zones")

        class MemberTracker(TrackerEntity):
            if _HAS_IN_ZONES:
                @property
                def in_zones(self):
                    return ["zone.home"]
            else:
                @property
                def location_name(self):
                    return "home"
    """)
    assert not match_source("custom_components/example/device_tracker.py", in_zones_source, shipped_matchable_rules)

    unconditional_dual = dedent("""\
        from homeassistant.components.device_tracker import TrackerEntity

        class DualTracker(TrackerEntity):
            @property
            def in_zones(self):
                return ["zone.home"]

            def async_update(self):
                self._attr_location_name = "home"
    """)
    assert [f.rule_id for f in match_source("custom_components/example/device_tracker.py", unconditional_dual, shipped_matchable_rules)] == [
        "device-tracker-location-name"
    ]

    multi_import_tracker = dedent("""\
        try:
            from homeassistant.components.device_tracker import TrackerEntity
        except ImportError:
            from homeassistant.components.device_tracker.config_entry import TrackerEntity

        class MyTracker(TrackerEntity):
            @property
            def battery_level(self):
                return 90
    """)
    hits = match_source("custom_components/example/device_tracker.py", multi_import_tracker, shipped_matchable_rules)
    assert [(f.rule_id, f.uncertainty) for f in hits] == [("device-tracker-battery-level", "")]

    non_ha_and_nested = dedent("""\
        from .models import TrackerEntity
        from homeassistant.components.device_tracker import TrackerEntity as RealTracker

        class FakeTracker(TrackerEntity):
            @property
            def battery_level(self):
                return 50

        class RealSub(RealTracker):
            def async_update(self, helper):
                helper._attr_battery_level = 10
                class Inner:
                    _attr_battery_level = 20
                def inner():
                    self._attr_battery_level = 30
    """)
    assert not match_source("custom_components/example/device_tracker.py", non_ha_and_nested, shipped_matchable_rules)

    decorated_mixin = dedent("""\
        from dataclasses import dataclass
        from typing import final
        from homeassistant.components.climate import ClimateEntity

        @dataclass
        class BaseClimate(ClimateEntity):
            @property
            def current_temperature(self):
                return 20.0

        @final
        class ChildClimate(BaseClimate):
            pass
    """)
    climate_hits = match_source("custom_components/example/climate.py", decorated_mixin, shipped_matchable_rules)
    assert any(f.rule_id == "core-entity-member-climate-entity-climateentity-current-temperature" for f in climate_hits)


def test_concentration_import_fallbacks_type_checking_and_call_guards(shipped_matchable_rules):
    concentration_all = dedent("""\
        try:
            from homeassistant.const import UnitOfDensity, UnitOfRatio
            GRAMS = UnitOfDensity.GRAMS_PER_CUBIC_METER
            MILLIS = UnitOfDensity.MILLIGRAMS_PER_CUBIC_METER
            MICROS = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
            PPM = UnitOfRatio.PARTS_PER_MILLION
            PPB = UnitOfRatio.PARTS_PER_BILLION
        except (ImportError, AttributeError):
            from homeassistant.const import (
                CONCENTRATION_GRAMS_PER_CUBIC_METER as GRAMS,
                CONCENTRATION_MICROGRAMS_PER_CUBIC_METER as MICROS,
                CONCENTRATION_MILLIGRAMS_PER_CUBIC_METER as MILLIS,
                CONCENTRATION_PARTS_PER_BILLION as PPB,
                CONCENTRATION_PARTS_PER_MILLION as PPM,
            )
    """)
    assert not match_source("custom_components/example/sensor.py", concentration_all, shipped_matchable_rules)

    shim_and_container = dedent("""\
        try:
            from homeassistant.const import UnitOfDensity, UnitOfRatio
        except ImportError:
            from homeassistant.const import (
                CONCENTRATION_MICROGRAMS_PER_CUBIC_METER as _ug,
            )
            from homeassistant.const import (
                CONCENTRATION_PARTS_PER_BILLION as _ppb,
            )
            class UnitOfDensity:
                MICROGRAMS_PER_CUBIC_METER = _ug
            class UnitOfRatio:
                PARTS_PER_BILLION = _ppb

        try:
            from homeassistant.const import UnitOfRatio as UR
            _UNITS = (UR.PARTS_PER_MILLION, UR.PARTS_PER_BILLION)
        except ImportError:
            from homeassistant.const import (
                CONCENTRATION_PARTS_PER_BILLION,
                CONCENTRATION_PARTS_PER_MILLION,
            )
            _UNITS = (CONCENTRATION_PARTS_PER_MILLION, CONCENTRATION_PARTS_PER_BILLION)

        try:
            from homeassistant.helpers.typing import Undefined
            UNDEFINED = Undefined
        except ImportError:
            from homeassistant.helpers.typing import UNDEFINED

        from typing import TYPE_CHECKING
        if TYPE_CHECKING and True:
            from homeassistant.const import CONCENTRATION_GRAMS_PER_CUBIC_METER
    """)
    assert not match_source("custom_components/example/const.py", shim_and_container, shipped_matchable_rules)

    paired_calls = dedent("""\
        import inspect
        from homeassistant.helpers import chat_session, device, helper_integration, sun

        try:
            from homeassistant.helpers.helper_integration import async_remove_helper_devices
            HAS_NEW = True
        except ImportError:
            from homeassistant.helpers.helper_integration import async_remove_helper_config_entry_from_source_device
            HAS_NEW = False

        try:
            from homeassistant.helpers.device import async_entity_id_to_device
        except ImportError:
            async_entity_id_to_device = None

        def test_chat(hass, conv_id, ctx):
            s1 = chat_session.async_get_chat_session(hass, conv_id, context=ctx)
            kwargs = {"context": ctx}
            s2 = chat_session.async_get_chat_session(hass, conv_id, **kwargs)
            if "context" in inspect.signature(chat_session.async_get_chat_session).parameters:
                return chat_session.async_get_chat_session(hass, conv_id, context=ctx)
            return chat_session.async_get_chat_session(hass, conv_id)

        def test_astral(hass):
            getter = getattr(sun, "get_astral_observer", None)
            if getter is not None:
                try:
                    return getter(hass)
                except Exception:
                    return None
            return sun.get_astral_location(hass)

        def test_helpers(hass, entry_id, source_entity_id):
            if HAS_NEW:
                async_remove_helper_devices(hass, helper_config_entry_id=entry_id)
            else:
                async_remove_helper_config_entry_from_source_device(hass, entry_id)

            if async_entity_id_to_device is not None:
                return async_entity_id_to_device(hass, source_entity_id)
            return device.async_device_info_to_link_from_entity(hass, source_entity_id)

        def test_inline_and_walrus(hass, entry_id):
            if fn := getattr(helper_integration, "async_remove_helper_devices", None):
                fn(hass, helper_config_entry_id=entry_id)
                return
            helper_integration.async_remove_helper_config_entry_from_source_device(hass, entry_id)

        def test_inline_try(hass, entry_id):
            try:
                from homeassistant.helpers.helper_integration import async_remove_helper_devices
            except ImportError:
                from homeassistant.helpers.helper_integration import async_remove_helper_config_entry_from_source_device
                async_remove_helper_config_entry_from_source_device(hass, entry_id)
                return
            async_remove_helper_devices(hass, helper_config_entry_id=entry_id)
    """)
    assert not match_source("custom_components/example/calls.py", paired_calls, shipped_matchable_rules)

    wrapper_def = dedent("""\
        try:
            from homeassistant.helpers.helper_integration import async_remove_helper_devices
        except ImportError:
            from homeassistant.helpers.device import async_remove_stale_devices_links_keep_current_device
            def async_remove_helper_devices(hass, **kw):
                async_remove_stale_devices_links_keep_current_device(hass, **kw)
    """)
    assert not match_source("custom_components/example/wrapper.py", wrapper_def, shipped_matchable_rules)

    from tools.extract_rules import build_rules, extract_from_source

    chat_src = b'''
from homeassistant.helpers.frame import report_usage

def async_get_chat_session(hass, conversation_id=None, context=None):
    if context is None:
        report_usage("calls async_get_chat_session without a context", breaks_in_ha_version="2027.5")
'''
    extracted = {
        r["id"]: r
        for r in build_rules(
            list(extract_from_source("homeassistant/helpers/chat_session.py", chat_src)),
            "2026.10",
        )
    }
    assert extracted["core-call-async-get-chat-session-missing-context"]["match"] == {
        "type": "call_missing_kwarg",
        "names": ["async_get_chat_session"],
        "modules": ["homeassistant.helpers.chat_session"],
        "kwarg": "context",
    }


def test_solcast_solar_import_fallback_allows_logger_and_helpers_keeps_broken_guards_flagged(
    shipped_matchable_rules,
):
    solcast_like = dedent("""\
        import datetime as dt
        import logging
        from typing import Any

        _LOGGER = logging.getLogger(__name__)

        try:
            from astral.sun import azimuth as _astral_azimuth, elevation as _astral_elevation
            from homeassistant.helpers.sun import get_astral_observer

            _USE_ASTRAL_OBSERVER = True
        except ImportError:
            from homeassistant.helpers.sun import get_astral_location

            _USE_ASTRAL_OBSERVER = False
            _LOGGER.info("Using get_astral_location approach for solar geometry calculations")

            def _astral_elevation(loc: Any, ts: dt.datetime) -> float:
                return float(loc.elevation)

            def _astral_azimuth(loc: Any, ts: dt.datetime) -> float:
                return float(loc.azimuth)


        def solar_position(hass):
            return get_astral_observer(hass) if _USE_ASTRAL_OBSERVER else get_astral_location(hass)[0]
    """)
    assert not match_source(
        "custom_components/solcast_solar/dampen.py",
        solcast_like,
        shipped_matchable_rules,
    )

    missing_false_assign = dedent("""\
        try:
            from homeassistant.helpers.sun import get_astral_observer
            _USE_ASTRAL_OBSERVER = True
        except ImportError:
            from homeassistant.helpers.sun import get_astral_location
            def _helper():
                pass

        def solar_position(hass):
            return get_astral_observer(hass) if _USE_ASTRAL_OBSERVER else get_astral_location(hass)
    """)
    assert [
        f.rule_id
        for f in match_source(
            "custom_components/example/sun.py", missing_false_assign, shipped_matchable_rules
        )
    ] == ["core-call-get-astral-location"]

    rebound_flag = dedent("""\
        try:
            from homeassistant.helpers.sun import get_astral_observer
            _USE_ASTRAL_OBSERVER = True
        except ImportError:
            from homeassistant.helpers.sun import get_astral_location
            _USE_ASTRAL_OBSERVER = False

        _USE_ASTRAL_OBSERVER = True

        def solar_position(hass):
            return get_astral_observer(hass) if _USE_ASTRAL_OBSERVER else get_astral_location(hass)
    """)
    assert [
        f.rule_id
        for f in match_source(
            "custom_components/example/sun.py", rebound_flag, shipped_matchable_rules
        )
    ] == ["core-call-get-astral-location"]

    redefined_modern_in_except = dedent("""\
        try:
            from homeassistant.helpers.sun import get_astral_observer
            _USE_ASTRAL_OBSERVER = True
        except ImportError:
            from homeassistant.helpers.sun import get_astral_location
            _USE_ASTRAL_OBSERVER = False
            def get_astral_observer(hass):
                return None

        def solar_position(hass):
            return get_astral_observer(hass) if _USE_ASTRAL_OBSERVER else get_astral_location(hass)
    """)
    assert [
        f.rule_id
        for f in match_source(
            "custom_components/example/sun.py",
            redefined_modern_in_except,
            shipped_matchable_rules,
        )
    ] == ["core-call-get-astral-location"]

