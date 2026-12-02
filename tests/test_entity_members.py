"""Home Assistant warns on deprecated members supplied by an entity subclass."""

from collections import defaultdict
from textwrap import dedent

import pytest

from tools.extract_rules import (
    _entity_package_exports,
    build_rules,
    extract_deprecated_entity_members,
)
from tools.rules_engine import load_rules, match_source, matchable_rules, scan_sources

CORE_PATH = "homeassistant/components/climate/entity.py"
PACKAGE_PATH = "homeassistant/components/climate/__init__.py"
CORE = b"""
from homeassistant.helpers import deprecation as dep
from homeassistant.helpers.deprecation import DeprecatedEntityProperty as OldProperty

class ClimateEntity(Entity):
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        dep.migrate_deprecated_entity_members(cls, ClimateEntity)

    current_temperature: Final = OldProperty[float | None](
        "native_current_temperature", "2027.11", core_integration_behavior=ReportBehavior.ERROR
    )
    _attr_current_temperature = dep.DeprecatedEntityAttr(
        replacement="_attr_native_current_temperature", breaks_in_ha_version="2027.11"
    )
    dynamic = OldProperty(replacement_name, "2027.11")
    unrelated = DeprecatedEntityProperty("native_unrelated", "2027.11")

class OtherEntity(Entity):
    current_temperature = OldProperty("native_current_temperature", "2027.11")
"""


@pytest.fixture
def member_rules():
    records = list(extract_deprecated_entity_members(CORE_PATH, CORE))
    exports = defaultdict(list)
    for target, exported in _entity_package_exports(PACKAGE_PATH, b"from .entity import ClimateEntity"):
        exports[target].append(exported)
    rules = build_rules(records, "2026.11", entity_exports=exports)
    return matchable_rules(load_rules(rules), current_version="2026.11")


def test_entity_member_rules_preserve_the_descriptor_contract(member_rules):
    rules = {rule.symbol: rule for rule in member_rules}
    assert set(rules) == {
        "ClimateEntity.current_temperature",
        "ClimateEntity._attr_current_temperature",
    }
    prop = rules["ClimateEntity.current_temperature"]
    attr = rules["ClimateEntity._attr_current_temperature"]
    assert prop.source == f"{CORE_PATH}:10"
    assert prop.breaks_in == attr.breaks_in == "2027.11"
    assert prop.replacement == "native_current_temperature"
    assert attr.replacement == "_attr_native_current_temperature"
    assert prop.match["native_names"] == ["native_current_temperature", "_attr_native_current_temperature"]
    assert attr.match["native_names"] == ["_attr_native_current_temperature"]


def test_entity_base_exports_must_be_observed_not_invented():
    exports = list(_entity_package_exports(PACKAGE_PATH, b"""
from .entity import ClimateEntity, ClimateEntity as PublicClimate
from .entity import ClimateEntity as Conditional
from .other import ClimateEntity
if feature:
    from .other import ClimateEntity as Conditional
def unrelated():
    from .other import PublicClimate
"""))
    assert ("homeassistant.components.climate.entity.ClimateEntity",
            "homeassistant.components.climate.PublicClimate") in exports
    assert ("homeassistant.components.climate.entity.ClimateEntity",
            "homeassistant.components.climate.ClimateEntity") not in exports
    assert not any(public.endswith(".Conditional") for _, public in exports)
    records = list(extract_deprecated_entity_members(CORE_PATH, CORE))
    for rule in build_rules(records, "2026.11"):
        assert rule["match"]["bases"] == ["homeassistant.components.climate.entity.ClimateEntity"]


def test_entity_member_extraction_needs_the_real_subclass_hook():
    source = b"""
from homeassistant.helpers.deprecation import DeprecatedEntityProperty, migrate_deprecated_entity_members

class NotNamedEntity(PlatformBase):
    def __init_subclass__(child):
        migrate_deprecated_entity_members(base=NotNamedEntity, cls=child)
    deprecated = DeprecatedEntityProperty("native", "2027.11")

class Wrapper(Entity):
    def __init_subclass__(cls):
        def not_called():
            migrate_deprecated_entity_members(cls, Wrapper)
    deprecated = DeprecatedEntityProperty("native", "2027.11")

class WrongChild(Entity):
    def __init_subclass__(cls):
        migrate_deprecated_entity_members(some_other_class, WrongChild)
    deprecated = DeprecatedEntityProperty("native", "2027.11")

class ReturnsEarly(Entity):
    def __init_subclass__(cls):
        return
        migrate_deprecated_entity_members(cls, ReturnsEarly)
    deprecated = DeprecatedEntityProperty("native", "2027.11")
"""
    records = list(extract_deprecated_entity_members(CORE_PATH, source))
    assert [(r["base"], r["symbol"]) for r in records] == [("NotNamedEntity", "deprecated")]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            """
            from homeassistant.components.climate import ClimateEntity
            class Thermostat(HubspaceBaseEntity, ClimateEntity):
                @property
                def current_temperature(self):
                    return self.resource.temperature
            """,
            [(4, "current_temperature")],
        ),
        (
            """
            from homeassistant.components.climate.entity import ClimateEntity as Parent
            class First(Parent): pass
            class Second(First): pass
            class Thermostat(Second):
                _attr_current_temperature: float = 19.0
            """,
            [(5, "_attr_current_temperature")],
        ),
        (
            """
            import homeassistant.components.climate as climate
            class Thermostat(climate.ClimateEntity):
                current_temperature = 19
                _attr_native_current_temperature = 20
            class Other(climate.ClimateEntity):
                _attr_current_temperature = 19
                native_current_temperature = 20
            """,
            [(6, "_attr_current_temperature")],
        ),
        (
            """
            from example.climate import ClimateEntity
            class Other(ClimateEntity):
                current_temperature = 19
            from .entity import ClimateEntity as Local
            class Another(Local):
                _attr_current_temperature = 19
            from homeassistant.components.sensor import SensorEntity
            class Sensor(SensorEntity):
                current_temperature = 19
            """,
            [],
        ),
        (
            """
            from homeassistant.components.climate import ClimateEntity
            class ClimateEntity: pass
            class Thermostat(ClimateEntity):
                current_temperature = 19
            class Unrelated:
                class Nested(ClimateEntity):
                    _attr_current_temperature = 19
            """,
            [],
        ),
        (
            """
            from homeassistant.components.climate import ClimateEntity
            class Thermostat(ClimateEntity):
                _attr_current_temperature: float
                native_current_temperature = 20
                def __init__(self):
                    self._attr_current_temperature = 19
                    other.current_temperature = self.current_temperature
                class Nested:
                    current_temperature = 19
            """,
            [],
        ),
        (
            """
            from homeassistant.components.climate import ClimateEntity
            class Thermostat(ClimateEntity):
                current_temperature = 19
                native_current_temperature: float
            """,
            [(3, "current_temperature")],
        ),
    ],
)
def test_entity_member_match_is_scoped_to_class_bindings(member_rules, source, expected):
    findings = match_source("climate.py", dedent(source).strip(), member_rules)
    assert [(finding.line, finding.symbol) for finding in findings] == expected


def test_shipped_rules_distinguish_climate_and_water_heater(shipped_rules):
    rules = load_rules(shipped_rules["rules"])
    members = [rule for rule in rules if (rule.match or {}).get("type") == "entity_member"]
    for domain, base in [("climate", "ClimateEntity"), ("water_heater", "WaterHeaterEntity")]:
        source = (
            f"from homeassistant.components.{domain} import {base}\n"
            f"class Heater({base}):\n"
            "    current_temperature = 20\n"
        )
        hits = match_source(f"{domain}.py", source, members)
        assert len(hits) == 1
        assert hits[0].breaks_in == "2027.11"
        assert f"-{domain.replace('_', '-')}-" in hits[0].rule_id


def project(*files):
    return [(f"custom_components/{path}", dedent(code).strip()) for path, code in files]


def test_project_scan_follows_reexports_and_reports_the_mixin_definition(member_rules):
    files = project(
        ("example/climate.py", """
            from . import Base
            from .helpers.mixin import Legacy
            class First(Legacy, Base): pass
            class Second(First): pass
            class Third(Legacy, Base): pass
        """),
        ("example/helpers/mixin.py", """
            class Legacy:
                _attr_current_temperature, number = (19, 10)
        """),
        ("example/__init__.py", "from .helpers.base import Parent as Base"),
        ("example/helpers/base.py", """
            from homeassistant.components.climate.entity import ClimateEntity as HA
            Parent = HA
        """),
        ("other/__init__.py", "class Base: pass"),
        ("other/climate.py", """
            from . import Base
            class Local(Base):
                _attr_current_temperature = 20
        """),
    )
    for sources in (files, reversed(files)):
        hits = scan_sources(sources, (), member_rules)
        assert [(h.file, h.line, h.symbol) for h in hits] == [
            ("custom_components/example/helpers/mixin.py", 2, "_attr_current_temperature"),
        ]


def test_project_scan_respects_mro_and_unresolved_ancestors(member_rules):
    bases = ("example/base.py", """
        from homeassistant.components.climate import ClimateEntity
        class Native:
            _attr_native_current_temperature = 20
        class Old:
            _attr_current_temperature = 19
        class Left(Native): pass
        class Right(Old, Native): pass
    """)
    child_imports = """
        from .base import ClimateEntity, Left, Right
        from external import Opaque
    """
    for inheritance, legacy_wins in (
        ("Left, Right, ClimateEntity", True),  # C3 puts Old ahead of shared Native.
        ("Left, ClimateEntity, Right", False),  # Core descriptor precedes Old.
        ("Opaque, Right, ClimateEntity", False),  # Opaque might provide native.
    ):
        sources = project(
            bases,
            ("example/climate.py", dedent(child_imports) + f"class Child({inheritance}): pass\n"),
        )
        hits = scan_sources(sources, (), member_rules)
        assert bool(hits) == legacy_wins, (inheritance, hits)


def test_project_scan_does_not_treat_conditional_or_cyclic_bindings_as_proof(member_rules):
    files = project(
        ("example/a.py", "from .b import Base"),
        ("example/b.py", "from .a import Base"),
        ("example/climate.py", """
            from homeassistant.components.climate import ClimateEntity
            from .a import Base
            class Cyclic(Base):
                _attr_current_temperature = 19
            class ModernWhenSupported(ClimateEntity):
                current_temperature = 19
                if use_native:
                    native_current_temperature = 20
            if override_base:
                from .private import ClimateEntity
            class Unknown(ClimateEntity):
                current_temperature = 19
        """),
    )
    assert scan_sources(files, (), member_rules) == []


def test_opaque_base_can_move_an_inherited_provider_but_not_a_direct_base(member_rules):
    files = project(
        ("example/mixins.py", """
            class Legacy:
                current_temperature = 19
            class Wrapper(Legacy): pass
        """),
        ("example/climate.py", """
            from .mixins import Wrapper
            from external import Opaque
            from homeassistant.components.climate import ClimateEntity
            class Ambiguous(Wrapper, Opaque, ClimateEntity): pass
        """),
    )
    assert scan_sources(files, (), member_rules) == []
    files[-1] = (files[-1][0], files[-1][1].replace("Wrapper", "Legacy"))
    hits = scan_sources(files, (), member_rules)
    assert [(h.file, h.symbol) for h in hits] == [
        ("custom_components/example/mixins.py", "current_temperature")
    ]


def test_project_scan_does_not_guess_between_module_and_package(member_rules):
    files = project(
        ("example/bases.py", "from homeassistant.components.climate import ClimateEntity as Base"),
        ("example/bases/__init__.py", "class Base: pass"),
        ("example/climate.py", "from .bases import Base\nclass Local(Base): current_temperature = 19"),
    )
    assert scan_sources(files, (), member_rules) == []
    assert scan_sources(reversed(files), (), member_rules) == []


def test_project_scan_uses_only_proven_runtime_branches(member_rules):
    files = project(
        ("example/base.py", """
            from typing import TYPE_CHECKING as CHECK
            if CHECK:
                from fake import Base
            else:
                from homeassistant.components.climate import ClimateEntity as Base
            if False:
                Base = None
        """),
        ("example/climate.py", """
            import typing as t
            from .base import Base
            if not t.TYPE_CHECKING:
                class Legacy(Base):
                    if t.TYPE_CHECKING:
                        native_current_temperature = 20
                    else:
                        current_temperature = 19
                class Modern(Base):
                    if True:
                        native_current_temperature = 20
                    current_temperature = 19
        """),
    )
    assert [(h.line, h.symbol) for h in scan_sources(files, (), member_rules)] == [
        (8, "current_temperature")
    ]


def test_project_scan_does_not_fold_a_rebound_type_checking_guard(member_rules):
    files = project(
        ("example/climate.py", """
            from typing import TYPE_CHECKING
            from homeassistant.components.climate import ClimateEntity
            TYPE_CHECKING = settings.enable_compatibility
            class Local(ClimateEntity):
                current_temperature = 19
                if TYPE_CHECKING:
                    native_current_temperature = 20
        """),
    )
    assert scan_sources(files, (), member_rules) == []


def test_project_scan_handles_local_generic_bases_and_parameterized_aliases(member_rules):
    files = project(
        ("example/base.py", """
            from homeassistant.components.climate import ClimateEntity
            from typing import Generic as G, TypeVar
            T = TypeVar("T")
            class Modern[T](ClimateEntity): pass
            class Compat(ClimateEntity, G[T]): pass
            Alias = Compat[int]
        """),
        ("example/climate.py", """
            from .base import Modern, Alias
            class First(Modern[int]):
                current_temperature = 19
            class Second(Alias):
                _attr_current_temperature = 19
            class Updated(Modern[str]):
                current_temperature = 19
                native_current_temperature = 20
        """),
    )
    assert [(h.line, h.symbol) for h in scan_sources(files, (), member_rules)] == [
        (3, "current_temperature"), (5, "_attr_current_temperature")
    ]


def test_project_scan_does_not_guess_custom_subscription_behaviour(member_rules):
    files = project(
        ("example/climate.py", """
            from homeassistant.components.climate import ClimateEntity
            from outside import Opaque
            class Other: pass
            class ChangesOrigin[T](ClimateEntity):
                def __class_getitem__(cls, params):
                    return Other
            class Custom(ChangesOrigin[int]):
                current_temperature = 19
            class Unknown[T](Opaque, ClimateEntity): pass
            class Unproven(Unknown[str]):
                current_temperature = 19
        """),
    )
    assert scan_sources(files, (), member_rules) == []


def test_class_decorator_does_not_prove_the_exports_ancestry(member_rules):
    files = project(
        ("example/base.py", """
            from homeassistant.components.climate import ClimateEntity
            @replace_class
            class Wrapper(ClimateEntity):
                current_temperature = 19
        """),
        ("example/climate.py", """
            from .base import Wrapper
            class Other(Wrapper):
                _attr_current_temperature = 21
        """),
    )
    hits = scan_sources(files, (), member_rules)
    assert [(h.file, h.symbol) for h in hits] == [
        ("custom_components/example/base.py", "current_temperature")
    ]

def test_crawler_does_not_pull_in_mixin_from_a_separate_component(member_rules):
    files = project(
        ("auxiliary/base.py", "class Legacy:\n    current_temperature = 19"),
        ("example/climate.py", """
            from custom_components.auxiliary.base import Legacy
            from homeassistant.components.climate import ClimateEntity
            class Unknown(Legacy, ClimateEntity): pass
        """),
    )
    assert scan_sources(files, (), member_rules) == []


def test_installed_scan_reports_an_inherited_definition(member_rules, tmp_path):
    from custom_components.breakage_radar.scanner import scan_installed

    files = project(
        ("example/base.py", """
            from homeassistant.components.climate import ClimateEntity
            class Wrapper(ClimateEntity): pass
        """),
        ("example/climate.py", """
            from .base import Wrapper
            class Thermostat(Wrapper):
                _attr_current_temperature = 19
        """),
    )
    for name, source in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    installed = scan_installed(
        str(tmp_path / "custom_components"),
        [r.to_dict() for r in member_rules],
        current_version="2026.11",
    )
    expected = scan_sources(files, (), member_rules)
    assert expected and installed["domains"]["example"]["findings"] == [
        hit.to_dict() for hit in expected
    ]
