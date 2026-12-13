"""The config flow and the options flow.

Nothing imported config_flow.py before, so a broken import there would only
have shown up when a user tried to add the integration. That is how issue #1
reached someone's system, so these tests exist mostly to make sure the module
loads and both flows actually run.
"""

from __future__ import annotations

import asyncio
import json

from custom_components.breakage_radar.config_flow import (
    BreakageRadarConfigFlow,
    BreakageRadarOptionsFlow,
)
from custom_components.breakage_radar.const import (
    ALERT_WINDOW_CHOICES,
    ALERT_WINDOW_DAYS,
    CONF_ALERT_WINDOW_DAYS,
    CONF_PREVIEW_TARGET,
    CONF_SCAN_COMPARISON,
    NAME,
)


def test_config_flow_shows_a_confirmation_then_creates_one_entry():
    flow = BreakageRadarConfigFlow()

    form = asyncio.run(flow.async_step_user())
    assert form["type"] == "form"
    assert form["step_id"] == "user"
    assert "index_url" in form["description_placeholders"]
    assert not hasattr(flow, "_unique_id")

    created = asyncio.run(flow.async_step_user({}))
    assert created["type"] == "create_entry"
    assert created["title"] == NAME
    assert flow._unique_id == "breakage_radar"
    assert flow._raise_on_progress is False


def test_options_flow_offers_the_documented_choices():
    flow = BreakageRadarOptionsFlow()
    form = asyncio.run(flow.async_step_init())

    assert form["type"] == "form"
    marker = next(iter(form["data_schema"].schema))
    assert marker.schema == CONF_ALERT_WINDOW_DAYS
    assert marker.default == str(ALERT_WINDOW_DAYS)

    selector = form["data_schema"].schema[marker]
    assert selector.config.options == [str(d) for d in ALERT_WINDOW_CHOICES]
    assert ALERT_WINDOW_DAYS in ALERT_WINDOW_CHOICES, "default must be selectable"
    assert selector.config.translation_key == CONF_ALERT_WINDOW_DAYS


def test_options_flow_stores_the_window_as_an_int():
    flow = BreakageRadarOptionsFlow()
    result = asyncio.run(flow.async_step_init({CONF_ALERT_WINDOW_DAYS: "180"}))

    assert result["type"] == "create_entry"
    # A selector hands back a string; the coordinator does date maths with it.
    assert result["data"][CONF_ALERT_WINDOW_DAYS] == 180
    assert isinstance(result["data"][CONF_ALERT_WINDOW_DAYS], int)


def test_preview_target_is_optional_and_validated():
    flow = BreakageRadarOptionsFlow()
    for entered, expected in [(" 2027.5 ", "2027.5"), ("", None)]:
        result = asyncio.run(flow.async_step_init({
            CONF_ALERT_WINDOW_DAYS: "30", CONF_PREVIEW_TARGET: entered,
        }))
        assert result["type"] == "create_entry"
        assert result["data"].get(CONF_PREVIEW_TARGET) == expected

    invalid = asyncio.run(flow.async_step_init({
        CONF_ALERT_WINDOW_DAYS: "30", CONF_PREVIEW_TARGET: "2027.13",
    }))
    assert invalid["type"] == "form"
    assert invalid["errors"] == {CONF_PREVIEW_TARGET: "invalid_preview_target"}


def test_saved_preview_target_is_only_a_suggestion(monkeypatch):
    flow = BreakageRadarOptionsFlow()
    monkeypatch.setattr(flow.config_entry, "options", {
        CONF_ALERT_WINDOW_DAYS: 30, CONF_PREVIEW_TARGET: "2027.5",
    })
    form = asyncio.run(flow.async_step_init())
    field = next(key for key in form["data_schema"].schema if key == CONF_PREVIEW_TARGET)
    assert field.description == {"suggested_value": "2027.5"}

    # Home Assistant can omit an optional field after the user clears it.
    schema = form["data_schema"]
    values = {CONF_ALERT_WINDOW_DAYS: "30"}
    if callable(schema):
        values = schema(values)
    assert CONF_PREVIEW_TARGET not in values
    saved = asyncio.run(flow.async_step_init(values))
    assert CONF_PREVIEW_TARGET not in saved["data"]
    assert saved["data"][CONF_ALERT_WINDOW_DAYS] == 30


def test_comparison_requires_opt_in_and_can_be_turned_off(monkeypatch):
    flow = BreakageRadarOptionsFlow()
    for enabled in (False, True):
        monkeypatch.setattr(flow.config_entry, "options", {CONF_SCAN_COMPARISON: enabled} if enabled else {})
        form = asyncio.run(flow.async_step_init())
        field = next(key for key in form["data_schema"].schema if key == CONF_SCAN_COMPARISON)
        default = field.default
        assert (default() if callable(default) else default) is enabled

    for value in ({}, {CONF_SCAN_COMPARISON: True}, {CONF_SCAN_COMPARISON: False}):
        result = asyncio.run(flow.async_step_init({CONF_ALERT_WINDOW_DAYS: "30", **value}))
        assert result["data"].get(CONF_SCAN_COMPARISON) is (True if value.get(CONF_SCAN_COMPARISON) else None)


def test_every_offered_choice_has_a_translated_label(repo_root):
    from custom_components.breakage_radar.const import (
        CONF_MAX_FILE_SIZE_MB,
        CONF_REPORT_WINDOW_DAYS,
        CONF_SNOOZE_DAYS,
        MAX_FILE_SIZE_MB_CHOICES,
        REPORT_WINDOW_CHOICES,
        SNOOZE_DAYS_CHOICES,
    )

    strings = json.loads(
        (repo_root / "custom_components" / "breakage_radar" / "strings.json").read_text(
            encoding="utf-8"
        )
    )
    en = json.loads(
        (repo_root / "custom_components" / "breakage_radar" / "translations" / "en.json").read_text(
            encoding="utf-8"
        )
    )
    assert strings == en
    for key, choices in (
        (CONF_ALERT_WINDOW_DAYS, ALERT_WINDOW_CHOICES),
        (CONF_REPORT_WINDOW_DAYS, REPORT_WINDOW_CHOICES),
        (CONF_SNOOZE_DAYS, SNOOZE_DAYS_CHOICES),
        (CONF_MAX_FILE_SIZE_MB, MAX_FILE_SIZE_MB_CHOICES),
    ):
        labels = strings["selector"][key]["options"]
        assert set(labels) == {str(days) for days in choices}
        assert all(label.strip() for label in labels.values())


def test_options_flow_stores_non_default_max_file_size_mb():
    from custom_components.breakage_radar.const import (
        CONF_MAX_FILE_SIZE_MB,
        DEFAULT_MAX_FILE_SIZE_MB,
    )

    flow = BreakageRadarOptionsFlow()
    default_res = asyncio.run(
        flow.async_step_init({CONF_ALERT_WINDOW_DAYS: "30", CONF_MAX_FILE_SIZE_MB: str(DEFAULT_MAX_FILE_SIZE_MB)})
    )
    assert CONF_MAX_FILE_SIZE_MB not in default_res["data"]

    custom_res = asyncio.run(
        flow.async_step_init({CONF_ALERT_WINDOW_DAYS: "30", CONF_MAX_FILE_SIZE_MB: "10"})
    )
    assert custom_res["data"][CONF_MAX_FILE_SIZE_MB] == 10


def test_options_flow_handles_report_window_and_snoozes(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from custom_components.breakage_radar.const import (
        CONF_REPORT_WINDOW_DAYS,
        CONF_SNOOZE_DAYS,
        CONF_SNOOZE_DOMAINS,
        CONF_SNOOZED_DOMAINS,
    )

    flow = BreakageRadarOptionsFlow()
    today = datetime.now(UTC).date()
    existing_until = (today + timedelta(days=45)).isoformat()
    expired_until = (today - timedelta(days=1)).isoformat()
    monkeypatch.setattr(flow.config_entry, "options", {
        CONF_SNOOZED_DOMAINS: {"kept": existing_until, "expired": expired_until},
    })
    result = asyncio.run(flow.async_step_init({
        CONF_ALERT_WINDOW_DAYS: "30",
        CONF_REPORT_WINDOW_DAYS: "180",
        CONF_SNOOZE_DOMAINS: ["kept", "new_one"],
        CONF_SNOOZE_DAYS: "60",
    }))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_REPORT_WINDOW_DAYS] == 180
    assert result["data"][CONF_SNOOZED_DOMAINS] == {
        "kept": existing_until,
        "new_one": (today + timedelta(days=60)).isoformat(),
    }


def test_strings_reference_the_real_entity_id(repo_root):
    """The cards tell people where to look, so the id has to be right."""
    from custom_components.breakage_radar.const import DOMAIN

    base = repo_root / "custom_components" / "breakage_radar"
    strings = (base / "strings.json").read_text(encoding="utf-8")
    sensor_src = (base / "sensor.py").read_text(encoding="utf-8")

    assert 'f"sensor.{DOMAIN}_affected"' in sensor_src
    real = f"sensor.{DOMAIN}_affected"
    assert f"`{real}`" in strings
    # No reference to an entity id that does not exist.
    for line in strings.splitlines():
        for token in line.split("`"):
            if token.startswith("sensor."):
                assert token == real, f"unknown entity id in strings.json: {token}"


def test_every_placeholder_in_strings_is_supplied(repo_root):
    """A missing placeholder renders as a literal {name} in the card."""
    import json
    import re

    from custom_components.breakage_radar.repairs import (
        BROKEN_ISSUE_PREFIX,
        IMMINENT_ISSUE_PREFIX,
    )

    base = repo_root / "custom_components" / "breakage_radar"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    repairs_src = (base / "repairs.py").read_text(encoding="utf-8")

    for key, issue in strings["issues"].items():
        text = issue["title"] + issue.get("description", "")
        for step in (issue.get("fix_flow") or {}).get("step", {}).values():
            text += step.get("title", "") + step.get("description", "")
        used = set(re.findall(r"\{(\w+)\}", text))
        for name in used:
            assert f'"{name}"' in repairs_src, (
                f"issue {key} uses {{{name}}} but repairs.py never supplies it"
            )
    assert BROKEN_ISSUE_PREFIX and IMMINENT_ISSUE_PREFIX
