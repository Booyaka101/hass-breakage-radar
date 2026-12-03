from types import SimpleNamespace

import pytest

from custom_components.breakage_radar.preview import DETAIL_ROWS
from custom_components.breakage_radar.sensor import UpgradePreviewSensor


@pytest.mark.parametrize("overflow", [0, 2])
def test_coverage_diagnostics_hint_only_appears_when_rows_are_omitted(overflow):
    rows = [
        {"kind": "cards", "name": f"card-{i}", "index_match": "none", "reason": "No source"}
        for i in range(DETAIL_ROWS + overflow)
    ]
    coordinator = SimpleNamespace(
        last_update_success=True, data={"upgrade_preview": {"unchecked_details": rows}},
    )
    sensor = UpgradePreviewSensor(coordinator, SimpleNamespace(entry_id="test"), "upgrade_preview")
    attrs = sensor.extra_state_attributes
    assert sum(key.startswith("unchecked_") for key in attrs) == DETAIL_ROWS
    assert attrs.get("additional_unchecked") == (overflow or None)
    assert ("Download diagnostics" in attrs.get("coverage_details", "")) == bool(overflow)
