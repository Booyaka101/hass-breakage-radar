"""Home Assistant warns on deprecated members supplied by an entity subclass."""

from textwrap import dedent

import pytest

from tools.extract_rules import build_rules, extract_deprecated_entity_members
from tools.rules_engine import load_rules, match_source, matchable_rules

CORE_PATH = "homeassistant/components/climate/entity.py"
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
    rules = build_rules(records, "2026.11")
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
