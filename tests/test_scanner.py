"""The worked example: one true positive, zero false positives."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest
from conftest import scan_fixture_tree

from tools.release import floor_from_payload
from tools.rules_engine import (
    Rule,
    ScanStats,
    load_rules,
    match_source,
    matchable_rules,
)
from tools.scan import (
    candidate_refs,
    iter_component_python,
    iter_javascript,
    iter_manifest_domains,
)


@pytest.fixture(scope="module")
def rules(request):
    """The shipped rule set, restricted to what can actually be matched.

    Pending-ness is measured against the pending floor the way the crawler
    measures it, not against ``core_version``: dev already carries the next
    release two weeks before it ships, and a rule for the release in between
    is the most urgent one the tool has (#46).
    """
    path = request.config.rootpath / "data" / "rules.json"
    if not path.exists():
        pytest.skip("data/rules.json not built yet")
    payload = json.loads(path.read_text(encoding="utf-8"))
    floor, _source = floor_from_payload(payload)
    return matchable_rules(load_rules(payload["rules"]), current_version=floor)


def _scan_tree(root: Path, rules) -> list[dict]:
    findings: list[dict] = []
    stats = ScanStats()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        findings.extend(
            f.to_dict()
            for f in match_source(relative, path.read_bytes(), rules, stats)
        )
    return findings


def test_true_positive_produces_exactly_one_finding(fixtures_dir, rules):
    findings = _scan_tree(fixtures_dir / "true_positive", rules)
    assert findings == [
        {
            "rule_id": "legacy-device-tracker-platform",
            "breaks_in": "2027.5",
            "file": "custom_components/fixture_tracker/device_tracker.py",
            "line": 12,
            "confidence": "high",
        }
    ]


def _lookalike_trees(fixtures: Path) -> list[Path]:
    """Every ``false_positive/`` fixture tree, whichever matcher added it."""
    return sorted(fixtures.rglob("false_positive"))


def test_every_lookalike_tree_produces_zero_findings(
    fixtures_dir, shipped_matchable_rules
):
    """One assertion per matcher family: a rule that fires here is a rule that
    would fire on the ecosystem. Discovering the trees rather than listing them
    means a new fixture is covered the day it lands."""
    trees = _lookalike_trees(fixtures_dir)
    assert len(trees) >= 3, "the lookalike fixtures went missing"
    assert {
        tree.name: scan_fixture_tree(tree, shipped_matchable_rules) for tree in trees
    } == {tree.name: [] for tree in trees}


def test_setup_scanner_in_a_class_body_is_not_a_platform(rules):
    source = (
        "class Thing:\n"
        "    def setup_scanner(self, hass, config, see):\n"
        "        return True\n"
    )
    assert match_source("custom_components/x/device_tracker.py", source, rules) == []


def test_setup_scanner_in_the_wrong_file_is_not_a_platform(rules):
    source = "def setup_scanner(hass, config, see):\n    return True\n"
    assert match_source("custom_components/x/sensor.py", source, rules) == []
    hits = match_source("custom_components/x/device_tracker.py", source, rules)
    assert [f.rule_id for f in hits] == ["legacy-device-tracker-platform"]


@pytest.mark.parametrize(
    ("domain", "original", "replacement", "expected"),
    [
        ("icloud3", "", "", []),
        ("other", "", "", ["async_setup_scanner"]),
        (
            "icloud3",
            "    return True",
            "    await see()\n    return True",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "    Gb.async_add_entities_device_tracker = async_add_entities",
            "    pass",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "def async_setup_entry(hass, entry, async_add_entities):",
            "def async_setup_entry(hass):",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "def async_setup_entry(hass, entry, async_add_entities):",
            "def async_setup_entry(hass, entry, async_add_entities, *, legacy):",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "async def async_setup_entry",
            "@wrapper\nasync def async_setup_entry",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "    pass",
            "    pass\n\ndef async_setup_entry(hass, entry, async_add_entities):\n    pass",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "    Gb.async_add_entities_device_tracker",
            "    return False\n    Gb.async_add_entities_device_tracker",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "from homeassistant.components.device_tracker import TrackerEntity",
            "def load_base():\n    from homeassistant.components.device_tracker import TrackerEntity",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "iCloud3_DeviceTracker(TrackerEntity)",
            "iCloud3_DeviceTracker(other.TrackerEntity)",
            ["async_setup_scanner"],
        ),
        (
            "icloud3",
            "    pass",
            "    pass\n\ndef get_scanner(hass, config):\n    return LegacyScanner()",
            ["get_scanner"],
        ),
    ],
    ids=[
        "notice", "other-domain", "legacy-work", "missing-modern-setup", "wrong-entry-signature",
        "extra-required-argument", "decorated-entry", "redefined-entry", "unreachable-callback",
        "nested-import", "lookalike-base", "second-hook",
    ],
)
def test_icloud3_notice_exception_is_limited_to_the_audited_hook(
    rules, fixtures_dir, domain, original, replacement, expected
):
    path = fixtures_dir / "icloud3_yaml_notice/custom_components/icloud3/device_tracker.py"
    source = path.read_text(encoding="utf-8").replace(original, replacement)
    hits = match_source(f"custom_components/{domain}/device_tracker.py", source, rules)
    assert [hit.symbol for hit in hits if hit.rule_id == "legacy-device-tracker-platform"] == expected


def test_device_scanner_subclass_is_flagged(rules):
    source = (
        "from homeassistant.components.device_tracker import DeviceScanner\n"
        "\n"
        "\n"
        "class MyScanner(DeviceScanner):\n"
        "    def scan_devices(self):\n"
        "        return []\n"
    )
    hits = match_source("custom_components/x/device_tracker.py", source, rules)
    assert [f.rule_id for f in hits] == ["legacy-device-tracker-scanner-class"]
    assert hits[0].line == 4


def test_battery_level_only_fires_on_a_tracker_base_class(rules):
    tracker = (
        "from homeassistant.components.device_tracker import TrackerEntity\n"
        "\n"
        "\n"
        "class T(TrackerEntity):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return 1\n"
    )
    plain = (
        "class T:\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return 1\n"
    )
    assert [f.rule_id for f in match_source("custom_components/x/device_tracker.py", tracker, rules)] == [
        "device-tracker-battery-level"
    ]
    assert match_source("custom_components/x/device_tracker.py", plain, rules) == []


def test_import_resolution_separates_same_named_functions(rules):
    """The real false positive found on 0xAlon/dolphin during the first crawl."""
    healthy = (
        "from homeassistant.helpers.entity import async_generate_entity_id\n"
        "\n"
        "\n"
        "def go(hass):\n"
        "    return async_generate_entity_id('x.{}', 'y', hass=hass)\n"
    )
    deprecated = (
        "from homeassistant.helpers.entity_registry import async_generate_entity_id\n"
        "\n"
        "\n"
        "def go(hass):\n"
        "    return async_generate_entity_id('x.{}', 'y', hass=hass)\n"
    )
    assert match_source("custom_components/x/sensor.py", healthy, rules) == []
    assert [
        f.rule_id for f in match_source("custom_components/x/sensor.py", deprecated, rules)
    ] == ["core-call-async-generate-entity-id"]


def test_aliased_module_import_still_resolves(rules):
    source = (
        "from homeassistant.helpers import entity_registry as er\n"
        "\n"
        "\n"
        "def go(hass):\n"
        "    return er.async_generate_entity_id('x.{}', 'y', hass=hass)\n"
    )
    assert [
        f.rule_id for f in match_source("custom_components/x/sensor.py", source, rules)
    ] == ["core-call-async-generate-entity-id"]


def test_syntax_error_is_survivable(rules):
    stats = ScanStats()
    assert match_source("custom_components/x/broken.py", "def (:\n", rules, stats) == []
    assert len(stats.syntax_errors) == 1
    assert stats.files_scanned == 0


def test_undecodable_bytes_do_not_raise(rules):
    stats = ScanStats()
    assert match_source("custom_components/x/b.py", b"\xff\xfe\x00bad", rules, stats) == []


def test_candidate_refs_order():
    assert candidate_refs("1.2.3") == [
        "refs/tags/1.2.3",
        "refs/tags/v1.2.3",
        "refs/heads/main",
        "refs/heads/master",
    ]
    assert candidate_refs("") == ["refs/heads/main", "refs/heads/master"]
    assert candidate_refs("v2.0")[:2] == ["refs/tags/v2.0", "refs/tags/2.0"]


def _make_tarball(tmp_path: Path, files: dict[str, str]) -> bytes:
    archive_path = tmp_path / "repo.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        for name, content in files.items():
            member_path = tmp_path / "staging" / name
            member_path.parent.mkdir(parents=True, exist_ok=True)
            member_path.write_text(content, encoding="utf-8")
            archive.add(member_path, arcname=f"repo-1.0/{name}")
    return archive_path.read_bytes()


def test_tarball_reader_skips_vendored_and_non_component_python(tmp_path):
    body = _make_tarball(
        tmp_path,
        {
            "custom_components/demo/__init__.py": "X = 1\n",
            "custom_components/demo/vendor/lib.py": "Y = 2\n",
            "scripts/build.py": "Z = 3\n",
            "custom_components/demo/manifest.json": '{"domain": "demo"}',
        },
    )
    paths = [path for path, _ in iter_component_python(body)]
    assert paths == ["custom_components/demo/__init__.py"]
    assert iter_manifest_domains(body) == ["demo"]


def test_repo_without_custom_components_yields_nothing(tmp_path):
    body = _make_tarball(tmp_path, {"README.md": "hi", "setup.py": "pass\n"})
    assert list(iter_component_python(body)) == []
    assert iter_manifest_domains(body) == []


@pytest.mark.parametrize(
    "directory", ["tests", "test", "testing", "fixtures", "__tests__", "__fixtures__"]
)
def test_tarball_readers_exclude_test_trees_before_normalising(tmp_path, directory):
    files = {
        "src/custom_components/demo/__init__.py": "X = 1\n",
        "src/custom_components/demo/card.js": "const x = 1;\n",
        "src/custom_components/demo/manifest.json": '{"domain": "demo"}',
        f"{directory}/custom_components/fake/__init__.py": "X = 2\n",
        f"{directory}/custom_components/fake/card.js": "const x = 2;\n",
        f"{directory}/custom_components/fake/manifest.json": '{"domain": "fake"}',
        f"custom_components/demo/{directory}/fixture.py": "X = 3\n",
        f"custom_components/demo/{directory}/fixture.js": "const x = 3;\n",
    }
    body = _make_tarball(tmp_path, files)
    assert [path for path, _ in iter_component_python(body)] == [
        "custom_components/demo/__init__.py"
    ]
    assert iter_manifest_domains(body) == ["demo"]
    for whole_repo in (False, True):
        skipped = {"skipped_vendor": 0, "skipped_minified": 0}
        expected = (
            "src/custom_components/demo/card.js"
            if whole_repo else "custom_components/demo/card.js"
        )
        assert [
            path for path, _ in iter_javascript(body, skipped, whole_repo=whole_repo)
        ] == [expected]


def test_tarball_readers_require_a_custom_components_path_segment(tmp_path):
    body = _make_tarball(tmp_path, {
        "not_custom_components/fake/__init__.py": "X = 1\n",
        "not_custom_components/fake/card.js": "const x = 1;\n",
        "not_custom_components/fake/manifest.json": '{"domain": "fake"}',
    })
    assert list(iter_component_python(body)) == []
    assert iter_manifest_domains(body) == []
    assert list(iter_javascript(body, {}, whole_repo=False)) == []


def _service_hass_rule(symbol: str) -> Rule:
    """The matcher the extractor builds for a service helper whose leading
    ``hass`` argument is deprecated.

    Declared here rather than read from the shipped set: core deletes the
    argument in the release it breaks in, so 2026.10 dev dropped the markers
    from ``helpers/service.py`` and these rules left ``data/rules.json`` with
    them. The matcher outlives the deprecation it was extracted from.
    """
    return Rule(
        id=f"core-call-{symbol.replace('_', '-')}",
        kind="call",
        symbol=symbol,
        message=f"passes `hass` to `{symbol}`, where the argument is ignored.",
        breaks_in="2026.10",
        source="homeassistant/helpers/service.py:403",
        match={
            "type": "call_hass_argument",
            "names": [symbol],
            "modules": ["homeassistant.helpers.service"],
        },
    )


SERVICE_HASS_RULES = [
    _service_hass_rule("async_extract_entity_ids"),
    _service_hass_rule("verify_domain_control"),
]


def test_deprecated_hass_argument_only_fires_when_hass_is_passed():
    """The `hass` first argument is deprecated, not the function.

    AlexxIT/YandexStation does both on consecutive lines, which is how this
    false positive was found.
    """
    source = (
        "from homeassistant.helpers import service\n"
        "\n"
        "\n"
        "async def go(hass, call):\n"
        "    a = await service.async_extract_entity_ids(call)\n"
        "    b = await service.async_extract_entity_ids(hass, call)\n"
        "    c = await service.async_extract_entity_ids(hass=hass, service_call=call)\n"
        "    return a, b, c\n"
    )
    hits = match_source("custom_components/x/__init__.py", source, SERVICE_HASS_RULES)
    assert [(f.rule_id, f.line) for f in hits] == [
        ("core-call-async-extract-entity-ids", 6),
        ("core-call-async-extract-entity-ids", 7),
    ]


def test_verify_domain_control_decorator_without_hass_is_clean():
    source = (
        "from homeassistant.helpers.service import verify_domain_control\n"
        "\n"
        "\n"
        "@verify_domain_control('mydomain')\n"
        "async def handler(call):\n"
        "    return None\n"
    )
    assert (
        match_source("custom_components/x/services.py", source, SERVICE_HASS_RULES)
        == []
    )


def test_awaited_async_get_device_is_somebody_elses_method(rules):
    """DeviceRegistry.async_get_device is a plain def in core, so a call that
    is awaited cannot be it.

    Measured on ThomasLomas/ha-starlinghomehub, which awaits its own API
    client's method of the same name. That was the only false positive in 45
    hand-checked hits of this rule.
    """
    source = (
        "from homeassistant.helpers import device_registry as dr\n"
        "\n"
        "\n"
        "async def refresh(self, hass, device):\n"
        "    theirs = await self.client.async_get_device(device_id=device['id'])\n"
        "    registry = dr.async_get(hass)\n"
        "    ours = registry.async_get_device(identifiers={('x', 'y')})\n"
        "    return theirs, ours\n"
    )
    hits = [
        f for f in match_source("custom_components/x/coordinator.py", source, rules)
        if f.rule_id == "device-registry-async-get-device"
    ]
    assert [f.line for f in hits] == [7]


# --------------------------------------------------------------------------- #
# scoped attr matchers -- the short symbol only a base class makes safe
# --------------------------------------------------------------------------- #

VACUUM_RULE = Rule(
    id="core-attr-statevacuumentity-battery-level",
    kind="attr",
    symbol="StateVacuumEntity.battery_level",
    message="defines `battery_level` on a subclass of `StateVacuumEntity`.",
    breaks_in="2026.9",
    source="homeassistant/components/vacuum/__init__.py:269",
    confidence="medium",
    match={
        "type": "attr",
        "names": ["battery_level"],
        "in_class_base": ["StateVacuumEntity"],
    },
)


def _vacuum_hits(source: str) -> list[int]:
    return [
        f.line for f in match_source("custom_components/x/vacuum.py", source, [VACUUM_RULE])
    ]


def test_scoped_rule_fires_on_the_inheriting_class(fixtures_dir):
    path = (
        fixtures_dir
        / "scoped_attr"
        / "custom_components"
        / "fixture_vacuum"
        / "vacuum.py"
    )
    findings = match_source(
        "custom_components/fixture_vacuum/vacuum.py", path.read_bytes(), [VACUUM_RULE]
    )
    assert [(f.line, f.symbol) for f in findings] == [(29, "battery_level")]


def test_scoped_rule_ignores_module_level_and_unrelated_classes():
    source = (
        "battery_level = 50\n"
        "\n"
        "\n"
        "class Foo:\n"
        "    battery_level = 50\n"
        "\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return 50\n"
    )
    assert _vacuum_hits(source) == []


def test_a_base_imported_under_an_alias_still_resolves():
    source = (
        "from homeassistant.components.vacuum import StateVacuumEntity as Base\n"
        "\n"
        "\n"
        "class MyVacuum(Base):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return self._batt\n"
    )
    assert _vacuum_hits(source) == [6]


def test_a_dotted_base_still_resolves():
    source = (
        "from homeassistant.components import vacuum\n"
        "\n"
        "\n"
        "class MyVacuum(vacuum.StateVacuumEntity):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return self._batt\n"
    )
    assert _vacuum_hits(source) == [6]


def test_multiple_inheritance_matches_on_any_base():
    source = (
        "from homeassistant.components.vacuum import StateVacuumEntity\n"
        "from homeassistant.helpers.update_coordinator import CoordinatorEntity\n"
        "\n"
        "\n"
        "class MyVacuum(CoordinatorEntity, StateVacuumEntity):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return self._batt\n"
    )
    assert _vacuum_hits(source) == [7]


def test_a_subclass_of_a_subclass_resolves_within_the_file():
    source = (
        "from homeassistant.components.vacuum import StateVacuumEntity\n"
        "\n"
        "\n"
        "class BaseVacuum(StateVacuumEntity):\n"
        "    pass\n"
        "\n"
        "\n"
        "class MyVacuum(BaseVacuum):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return self._batt\n"
    )
    assert _vacuum_hits(source) == [10]


def test_a_chain_that_leaves_the_file_is_not_guessed_at():
    """Undercount rather than false-positive: ``.base`` could be anything."""
    source = (
        "from .base import BaseVacuum\n"
        "\n"
        "\n"
        "class MyVacuum(BaseVacuum):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return self._batt\n"
    )
    assert _vacuum_hits(source) == []


def test_an_attribute_assigned_in_init_is_reported():
    source = (
        "from homeassistant.components.vacuum import StateVacuumEntity\n"
        "\n"
        "\n"
        "class MyVacuum(StateVacuumEntity):\n"
        "    def __init__(self, batt):\n"
        "        self._attr_battery_level = batt\n"
    )
    assert _vacuum_hits(source) == [6]


def test_the_same_symbol_on_two_base_classes_stays_two_rules():
    tracker = Rule(
        id="device-tracker-battery-level",
        kind="attr",
        symbol="TrackerEntity.battery_level",
        message="defines `battery_level` on a subclass of `TrackerEntity`.",
        breaks_in="2027.7",
        source="https://developers.home-assistant.io/blog/",
        confidence="high",
        match={
            "type": "attr",
            "names": ["battery_level"],
            "in_class_base": ["TrackerEntity"],
        },
    )
    source = (
        "from homeassistant.components.vacuum import StateVacuumEntity\n"
        "from homeassistant.components.device_tracker import TrackerEntity\n"
        "\n"
        "\n"
        "class MyVacuum(StateVacuumEntity):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return 1\n"
        "\n"
        "\n"
        "class MyTracker(TrackerEntity):\n"
        "    @property\n"
        "    def battery_level(self):\n"
        "        return 2\n"
    )
    findings = match_source(
        "custom_components/x/vacuum.py", source, [VACUUM_RULE, tracker]
    )
    assert sorted((f.rule_id, f.line) for f in findings) == [
        ("core-attr-statevacuumentity-battery-level", 7),
        ("device-tracker-battery-level", 13),
    ]


def test_a_call_pinned_to_a_class_resolves_through_the_import():
    rule = Rule(
        id="core-call-temperatureconverter-convert-interval",
        kind="call",
        symbol="TemperatureConverter.convert_interval",
        message="deprecated",
        breaks_in="2026.12",
        source="homeassistant/util/unit_conversion.py:874",
        match={
            "type": "call",
            "names": ["convert_interval"],
            "modules": ["homeassistant.util.unit_conversion.TemperatureConverter"],
        },
    )
    source = (
        "from homeassistant.util.unit_conversion import TemperatureConverter\n"
        "\n"
        "\n"
        "class Mine:\n"
        "    def convert_interval(self, x):\n"
        "        return x\n"
        "\n"
        "\n"
        "def f(self, x):\n"
        "    a = TemperatureConverter.convert_interval(x, 'K', 'C')\n"
        "    b = self.convert_interval(x)\n"
        "    return a, b\n"
    )
    findings = match_source("custom_components/x/sensor.py", source, [rule])
    assert [f.line for f in findings] == [10]


def test_a_short_pinned_call_never_fires_on_a_local_helper():
    rule = Rule(
        id="core-call-is-closed",
        kind="call",
        symbol="is_closed",
        message="deprecated",
        breaks_in="2027.10",
        source="homeassistant/components/cover/__init__.py:95",
        match={
            "type": "call",
            "names": ["is_closed"],
            "modules": ["homeassistant.components.cover"],
        },
    )
    theirs = (
        "from homeassistant.components.cover import is_closed\n"
        "\n"
        "\n"
        "def check(hass, eid):\n"
        "    return is_closed(hass, eid)\n"
    )
    ours = (
        "from .helpers import is_closed\n"
        "\n"
        "\n"
        "def check(hass, eid):\n"
        "    return is_closed(hass, eid) or hass.states.is_closed(eid)\n"
    )
    assert [f.line for f in match_source("custom_components/x/a.py", theirs, [rule])] == [5]
    assert match_source("custom_components/x/b.py", ours, [rule]) == []


def test_a_matcher_is_not_run_on_a_file_that_cannot_contain_its_identifier(monkeypatch):
    """Every matcher fires on one of its own identifiers, and the parser only
    sees identifiers that are in the text, so the text is checked first and
    the walk is skipped. A handler that runs here is a handler that wasted
    the user's CPU."""
    import tools.rules_engine as engine

    ran: list[str] = []

    def spy(matcher, tree, imports):
        ran.append(matcher["type"])
        return iter(())

    monkeypatch.setattr(
        engine, "_DISPATCH", {k: spy for k in engine._DISPATCH}
    )
    rules = [
        Rule(id="a", kind="call", symbol="x", message="x", breaks_in="2027.9", source="t",
             match={"type": "call", "names": ["async_get_or_create"]}),
        Rule(id="b", kind="attr", symbol="x", message="x", breaks_in="2027.9", source="t",
             match={"type": "container_use", "container": "deleted_devices"}),
        Rule(id="c", kind="classbase", symbol="x", message="x", breaks_in="2027.9", source="t",
             match={"type": "classbase", "bases": ["DeviceScanner"]}),
    ]
    engine.match_source("x.py", "import os\nclass DeviceScanner:\n    pass\n", rules)
    assert ran == ["classbase"]


def test_classbase_modules_pin_matches_only_imported_module():
    rule = Rule(
        id="core-classbase-infraredentity",
        kind="classbase",
        symbol="InfraredEntity",
        message="uses InfraredEntity",
        breaks_in="2027.6",
        source="homeassistant/components/infrared/entity.py:225",
        match={
            "type": "classbase",
            "bases": ["InfraredEntity"],
            "modules": [
                "homeassistant.components.infrared.entity",
                "homeassistant.components.infrared",
            ],
        },
    )
    direct = (
        "from homeassistant.components.infrared.entity import InfraredEntity\n"
        "class MyIR(InfraredEntity):\n    pass\n"
    )
    aliased = (
        "from homeassistant.components.infrared import InfraredEntity as BaseIR\n"
        "class MyIR(BaseIR):\n    pass\n"
    )
    qualified = (
        "from homeassistant.components.infrared import entity\n"
        "class MyIR(entity.InfraredEntity):\n    pass\n"
    )
    local_class = (
        "class InfraredEntity:\n    pass\n"
        "class MyIR(InfraredEntity):\n    pass\n"
    )
    relative_import = (
        "from .infrared import InfraredEntity\n"
        "class MyIR(InfraredEntity):\n    pass\n"
    )
    other_pkg = (
        "from my_lib.ir import InfraredEntity\n"
        "class MyIR(InfraredEntity):\n    pass\n"
    )
    assert [f.line for f in match_source("custom_components/x/ir.py", direct, [rule])] == [2]
    assert [f.line for f in match_source("custom_components/x/ir.py", aliased, [rule])] == [2]
    assert [f.line for f in match_source("custom_components/x/ir.py", qualified, [rule])] == [2]
    assert match_source("custom_components/x/ir.py", local_class, [rule]) == []
    assert match_source("custom_components/x/ir.py", relative_import, [rule]) == []
    assert match_source("custom_components/x/ir.py", other_pkg, [rule]) == []


def test_scoped_methods_match_non_property_methods_only():
    rule = Rule(
        id="entity-async-legacy-method",
        kind="attr",
        symbol="SensorEntity.async_legacy_method",
        message="deprecated method",
        breaks_in="2027.9",
        source="t",
        match={
            "type": "attr",
            "methods": ["async_legacy_method", "sync_legacy"],
            "in_class_base": ["SensorEntity"],
        },
    )
    source = (
        "from homeassistant.components.sensor import SensorEntity\n\n"
        "class MySensor(SensorEntity):\n"
        "    async def async_legacy_method(self):\n"
        "        def sync_legacy():\n"
        "            return 1\n"
        "        return sync_legacy()\n\n"
        "class PropSensor(SensorEntity):\n"
        "    @property\n"
        "    def sync_legacy(self):\n"
        "        return 1\n\n"
        "class Unrelated:\n"
        "    def sync_legacy(self):\n"
        "        return 1\n"
    )
    hits = match_source("custom_components/x/sensor.py", source, [rule])
    assert [(f.line, f.symbol) for f in hits] == [(4, "async_legacy_method")]


def test_call_hass_argument_matches_partial_and_executor_job():
    source = (
        "from functools import partial\n"
        "from homeassistant.helpers.service import async_extract_entity_ids\n\n"
        "async def run(hass, call):\n"
        "    a = partial(async_extract_entity_ids, hass, call)\n"
        "    b = partial(async_extract_entity_ids, call)\n"
        "    c = await hass.async_add_executor_job(async_extract_entity_ids, hass, call)\n"
        "    d = await hass.async_add_executor_job(async_extract_entity_ids, call)\n"
        "    return a, b, c, d\n"
    )
    hits = match_source("custom_components/x/__init__.py", source, SERVICE_HASS_RULES)
    assert [(f.line, f.symbol) for f in hits] == [
        (5, "async_extract_entity_ids(hass, ...)"),
        (7, "async_extract_entity_ids(hass, ...)"),
    ]


def test_plugin_tarball_src_plus_bundle_sourcemap_and_minified_safe(tmp_path, monkeypatch):
    """Issue #111: tarballs with full src/ + committed bundle, .js.map, or minified_safe."""
    from tools import scan as scan_module
    from tools.scan import scan_repo

    js_rule = Rule(
        id="device-registry-config-entries-field",
        kind="js",
        symbol="config_entries",
        message="deprecated",
        breaks_in="2027.8",
        source="t",
        match={"type": "js", "token": "config_entries"},
    )
    mwc_rule = Rule(
        id="js-mwc-button",
        kind="js",
        symbol="mwc-button",
        message="mwc-button removed",
        breaks_in="2027.6",
        source="t",
        match={"type": "js", "pattern": "custom_element", "token": "mwc-button", "minified_safe": True},
    )

    # 1) lovelace-auto-entities shape: src/*.ts + webpack.config.js + root minified bundle
    for sub in ("auto", "cfg", "mapped", "hit"):
        (tmp_path / sub).mkdir()
    auto_entities_tar = _make_tarball(
        tmp_path / "auto",
        {
            "src/main.ts": "export const card = 1;\n",
            "src/editor.tsx": "export const Editor = () => <div />;\n",
            "webpack.config.js": "module.exports = {};\n",
            "auto-entities.js": "var e=1;" + ("a=2;" * 1500) + "\n",
        },
    )
    monkeypatch.setattr(scan_module, "http_get", lambda url, **kw: auto_entities_tar)
    rec, _ = scan_repo(
        {"full_name": "thomasloven/lovelace-auto-entities", "category": "plugin", "last_version": "v1.16.1"},
        [js_rule],
    )
    assert rec["files_scanned"] == 3
    assert rec["skipped_minified"] == 1
    assert rec.get("source_verified") is True
    assert rec["findings"] == []

    # 2) Config-only JS + minified dist bundle must NOT be source_verified.
    config_only_tar = _make_tarball(
        tmp_path / "cfg",
        {
            "rollup.config.js": "export default {};\n",
            "dist/card.js": "var e=1;" + ("a=2;" * 1500) + "\n",
        },
    )
    monkeypatch.setattr(scan_module, "http_get", lambda url, **kw: config_only_tar)
    rec_cfg, _ = scan_repo(
        {"full_name": "owner/config-only-card", "category": "plugin", "last_version": "1.0.0"},
        [js_rule],
    )
    assert rec_cfg["files_scanned"] == 1
    assert rec_cfg["skipped_minified"] == 1
    assert not rec_cfg.get("source_verified")

    # 3) Minified bundle with companion .js.map extracts and scans TS source.
    mapped_tar = _make_tarball(
        tmp_path / "mapped",
        {
            "dist/card.js": "var e=1;" + ("a=2;" * 1500) + "\n",
            "dist/card.js.map": json.dumps(
                {
                    "version": 3,
                    "sources": ["webpack:///./src/card.ts", "src/styles.css"],
                    "sourcesContent": [
                        'const devs = await hass.callWS({type: "config/device_registry/list"});\nconst e = devs.config_entries;\n',
                        "body{" + ("color:red;" * 600) + "}",
                    ],
                }
            ),
        },
    )
    monkeypatch.setattr(scan_module, "http_get", lambda url, **kw: mapped_tar)
    rec_map, _ = scan_repo(
        {"full_name": "owner/mapped-card", "category": "plugin", "last_version": "1.0.0"},
        [js_rule],
    )
    assert rec_map["skipped_minified"] == 0
    assert rec_map["files_scanned"] == 1
    assert [f["rule_id"] for f in rec_map["findings"]] == ["device-registry-config-entries-field"]

    # 4) Bundle-only minified repo still runs minified_safe rules without marking clean.
    bundle_hit_tar = _make_tarball(
        tmp_path / "hit",
        {"dist/card.min.js": 'const x=html`<mwc-button>Go</mwc-button>`;'},
    )
    monkeypatch.setattr(scan_module, "http_get", lambda url, **kw: bundle_hit_tar)
    rec_hit, _ = scan_repo(
        {"full_name": "owner/bundle-hit", "category": "plugin", "last_version": "1.0.0"},
        [js_rule, mwc_rule],
    )
    assert rec_hit["files_scanned"] == 0
    assert rec_hit["skipped_minified"] == 1
    assert [f["rule_id"] for f in rec_hit["findings"]] == ["js-mwc-button"]


def test_scanner_handles_unminified_js_and_js_gz_with_data_uri(tmp_path):
    """Issue #110 regression in test_scanner: .js + .js.gz with base64 data URI."""
    import gzip

    from custom_components.breakage_radar.scanner import scan_cards

    community = tmp_path / "www" / "community"
    card = community / "hass-shutter-card"
    card.mkdir(parents=True)
    js_text = f'const icon = "data:@file/png;base64,{"C" * 8200}";\nexport const x = 1;\n'
    (card / "hass-shutter-card.js").write_text(js_text, encoding="utf-8")
    (card / "hass-shutter-card.js.gz").write_bytes(gzip.compress(js_text.encode("utf-8")))

    rules = [{"id": "js-test", "breaks_in": "2027.8", "match": {"type": "js", "token": "config_entries"}}]
    result = scan_cards(str(community), rules, current_version="2026.9")["cards"]["hass-shutter-card"]
    assert result["status"] == "clean"
    assert result["files_scanned"] == 2
    assert result["skipped_minified"] == 0


def test_scanner_handles_readable_card_with_long_templates_and_flags_bundles(tmp_path):
    """Issue #126: readable .js + .js.gz cards with long HTML/CSS templates scan cleanly,
    while true minified bundles (banner, ESM+chunk, packed multi-line) remain skipped."""
    import gzip

    from custom_components.breakage_radar.scanner import scan_cards

    community = tmp_path / "www" / "community"
    readable_dir = community / "statistics-graph-chart-card"
    readable_dir.mkdir(parents=True)

    long_tpl = (
        "const tpl = html`<div class=\"card\">"
        + ("<span>row</span>" * 400)
        + "</div>`;"
    )
    long_css = "const style = css`/* comment */" + (".cell{padding:4px}" * 350) + "`;"
    short_body = "\n".join(
        f"  const metricValue_{i} = state.values[{i}] ?? 0;" for i in range(1000)
    )
    readable_src = "\n".join(
        [
            "import { LitElement, html, css } from 'lit';",
            long_css,
            short_body,
            long_tpl,
            "export const ready = true;",
        ]
    )
    (readable_dir / "statistics-graph-chart-card.js").write_text(
        readable_src, encoding="utf-8"
    )
    (readable_dir / "statistics-graph-chart-card.js.gz").write_bytes(
        gzip.compress(readable_src.encode("utf-8"))
    )

    rules = [
        {
            "id": "js-test",
            "breaks_in": "2027.8",
            "match": {"type": "js", "token": "config_entries"},
        }
    ]
    all_cards = scan_cards(str(community), rules, current_version="2026.9")["cards"]
    readable_res = all_cards["statistics-graph-chart-card"]
    assert readable_res["status"] == "clean"
    assert readable_res["files_scanned"] == 2
    assert readable_res["skipped_minified"] == 0

    banner = "\n".join(["/* License"] + [f" * line {i}" for i in range(30)] + [" */"])
    bundles = {
        "banner-bundle": banner + "\n" + ("var x=1;" * 900),
        "esm-bundle": 'import{LitElement as t}from"lit";\n' + ("var e=1;" * 900),
        "packed-bundle": "\n".join([("c=3;" * 200) for _ in range(25)] + ["d=4;" * 1400]),
    }
    for name, content in bundles.items():
        d = community / name
        d.mkdir(parents=True)
        (d / f"{name}.js").write_text(content, encoding="utf-8")

    bundle_results = scan_cards(str(community), rules, current_version="2026.9")["cards"]
    for name in bundles:
        res = bundle_results[name]
        assert res["status"] == "unknown"
        assert res["skipped_minified"] == 1


def test_scanner_avoids_false_file_hash_conflict_on_unminified_modules_and_handles_uppercase_ext(
    tmp_path,
):
    import gzip

    from custom_components.breakage_radar.scanner import scan_cards

    community = tmp_path / "www" / "community"
    src_card = community / "modular-card"
    (src_card / "src" / "a").mkdir(parents=True)
    (src_card / "src" / "b").mkdir(parents=True)
    (src_card / "src" / "a" / "index.js").write_text("export const a = 1;\n", encoding="utf-8")
    (src_card / "src" / "b" / "index.js").write_text("export const b = 2;\n", encoding="utf-8")

    upper_card = community / "upper-card"
    upper_card.mkdir(parents=True)
    (upper_card / "Card.JS").write_bytes(b"export const u = 1;\n")
    (upper_card / "Card.JS.GZ").write_bytes(gzip.compress(b"export const u = 1;\n"))

    rules = [{"id": "js-test", "breaks_in": "2027.8", "match": {"type": "js", "token": "config_entries"}}]
    cards = scan_cards(str(community), rules, current_version="2026.9")["cards"]

    mod_res = cards["modular-card"]
    assert mod_res["status"] == "clean"
    assert mod_res["files_scanned"] == 2
    assert not mod_res.get("file_hash_conflict")

    up_res = cards["upper-card"]
    assert up_res["status"] == "clean"
    assert up_res["files_scanned"] == 2
    assert not up_res.get("file_hash_conflict")
    assert "card.js" in up_res["file_hashes"]


def test_scan_card_tracks_minified_gz_only_and_case_insensitive_map(tmp_path):
    import gzip

    from custom_components.breakage_radar.scanner import scan_cards

    community = tmp_path / "www" / "community"
    card_dir = community / "gz-only-card"
    card_dir.mkdir(parents=True)

    minified = b"const x=1;" * 900
    (card_dir / "onlygz.js.gz").write_bytes(gzip.compress(minified))
    (card_dir / "both.js").write_bytes(minified)
    (card_dir / "both.js.gz").write_bytes(gzip.compress(minified))

    rules = [{"id": "js-test", "breaks_in": "2027.8", "match": {"type": "js", "token": "config_entries"}}]
    res = scan_cards(str(community), rules, current_version="2026.9")["cards"]["gz-only-card"]
    assert res["status"] == "unknown"
    assert res["minified_gz_only"] == ["onlygz.js"]
    assert sorted(res["minified_file_hashes"]) == ["both.js", "onlygz.js"]
