"""Fixable repair that opens an explicit refresh for drifted Tuya BLE devices."""

from __future__ import annotations

import json
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from homeassistant.components import repairs
from homeassistant.components.repairs import FlowType, issue_handler
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_ble.cloud_drift import ISSUE_ID
from custom_components.tuya_ble.const import CONF_CONNECTION_PROFILE, DOMAIN
from custom_components.tuya_ble.repairs import (
    CloudDriftRepairFlow,
    async_create_fix_flow,
)

SECRETS = {"local_key": "private-local-key", "sec_key": "private-sec-key"}


def make_entry(
    hass: HomeAssistant,
    entry_id: str = "entry-1",
    device_id: str = "device-1",
    profile: str | None = "v4_20",
) -> MockConfigEntry:
    """Add a configured device that the repair may offer to refresh."""
    data: dict[str, Any] = {
        CONF_ADDRESS: "AA:BB:CC:DD:EE:FF",
        "device_id": device_id,
        **SECRETS,
    }
    if profile is not None:
        data[CONF_CONNECTION_PROFILE] = profile
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom blind",
        unique_id=device_id,
        data=data,
        entry_id=entry_id,
    )
    entry.add_to_hass(hass)
    return entry


def make_flow(
    hass: HomeAssistant,
    entries: list[MockConfigEntry],
    drift: dict[str, tuple[str, ...]],
) -> CloudDriftRepairFlow:
    """Build a repair flow with the flow manager's runtime context."""
    flow = CloudDriftRepairFlow(entries, drift)
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"issue_id": ISSUE_ID}
    return flow


async def test_confirm_keeps_issue_while_opening_reconfigure(
    hass: HomeAssistant,
) -> None:
    """Choosing a device hands off to Reconfigure without clearing the warning."""
    entry = make_entry(hass)
    flow = make_flow(hass, [entry], {entry.entry_id: ("local_key",)})
    form = await flow.async_step_init()
    assert form["type"] == FlowResultType.FORM
    assert form["step_id"] == "confirm"
    schema = form["data_schema"]
    assert schema is not None
    selector = schema.schema["entry_id"]
    assert selector.config["options"] == [
        {"value": entry.entry_id, "label": "AA:BB:CC:DD:EE:FF"}
    ]
    with (
        patch.object(
            hass.config_entries.flow,
            "async_init",
            new=AsyncMock(return_value={"flow_id": "reconfigure-1"}),
        ) as start,
        patch.object(
            hass.config_entries.flow,
            "async_get",
            return_value={"context": {"entry_id": entry.entry_id}},
        ),
    ):
        result = await flow.async_step_confirm({"entry_id": entry.entry_id})
    start.assert_awaited_once_with(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_started"
    assert result["next_flow"] == (FlowType.CONFIG_FLOW, "reconfigure-1")


async def test_fields_apply_only_to_selected_entry(hass: HomeAssistant) -> None:
    """Device-ID drift on one device does not block another's Reconfigure."""
    changed = make_entry(hass, entry_id="entry-1")
    keys = make_entry(hass, entry_id="entry-2", device_id="device-2")
    flow = make_flow(
        hass,
        [changed, keys],
        {changed.entry_id: ("device_id",), keys.entry_id: ("local_key",)},
    )
    form = await flow.async_step_init()
    assert form["step_id"] == "confirm"

    with (
        patch.object(
            hass.config_entries.flow,
            "async_init",
            new=AsyncMock(return_value={"flow_id": "reconfigure-2"}),
        ) as start,
        patch.object(
            hass.config_entries.flow,
            "async_get",
            return_value={"context": {"entry_id": keys.entry_id}},
        ),
    ):
        result = await flow.async_step_confirm({"entry_id": keys.entry_id})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_started"
    start.assert_awaited_once()

    selected = await flow.async_step_confirm({"entry_id": changed.entry_id})
    assert selected["type"] == FlowResultType.FORM
    assert selected["step_id"] == "remove"
    assert selected["description_placeholders"] == {
        "reason": "the cloud device ID changed"
    }
    start.assert_awaited_once()


async def test_classic_entry_does_not_offer_reconfigure(hass: HomeAssistant) -> None:
    """Reconfigure only supports v4, so classic key drift needs re-adding."""
    entry = make_entry(hass, profile=None)
    flow = make_flow(hass, [entry], {entry.entry_id: ("local_key",)})
    with patch.object(hass.config_entries.flow, "async_init", new=AsyncMock()) as start:
        form = await flow.async_step_confirm({"entry_id": entry.entry_id})
    assert form["type"] == FlowResultType.FORM
    assert form["step_id"] == "remove"
    assert form["description_placeholders"] == {
        "reason": "Reconfigure only supports protocol v4 devices"
    }
    start.assert_not_awaited()


async def test_unknown_entry_aborts_without_starting_flow(hass: HomeAssistant) -> None:
    """A removed entry cannot be refreshed and leaves the repair in place."""
    entry = make_entry(hass)
    flow = make_flow(hass, [entry], {entry.entry_id: ("local_key",)})
    with patch.object(hass.config_entries.flow, "async_init", new=AsyncMock()) as start:
        result = await flow.async_step_confirm({"entry_id": "removed"})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "entry_removed"
    start.assert_not_awaited()


async def test_no_entries_aborts_repair(hass: HomeAssistant) -> None:
    """A repair whose entries were removed is not actionable."""
    flow = make_flow(hass, [], {})
    result = await flow.async_step_init()
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "entry_removed"


async def test_reconfigure_flow_unavailable_aborts(hass: HomeAssistant) -> None:
    """A failed flow start is reported instead of claiming a fix."""
    entry = make_entry(hass)
    flow = make_flow(hass, [entry], {entry.entry_id: ("schema",)})
    with patch.object(
        hass.config_entries.flow,
        "async_init",
        new=AsyncMock(return_value={}),
    ):
        result = await flow.async_step_confirm({"entry_id": entry.entry_id})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_unavailable"


async def test_changed_device_id_explains_readd(hass: HomeAssistant) -> None:
    """A changed cloud ID cannot be refreshed in place; no keys are touched."""
    entry = make_entry(hass)
    flow = make_flow(hass, [entry], {entry.entry_id: ("device_id", "local_key")})
    form = await flow.async_step_confirm({"entry_id": entry.entry_id})
    assert form["step_id"] == "remove"
    with patch.object(hass.config_entries.flow, "async_init", new=AsyncMock()) as start:
        result = await flow.async_step_remove({})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "remove_and_readd"
    start.assert_not_awaited()


async def test_remove_step_without_selection_aborts(hass: HomeAssistant) -> None:
    """The guidance step cannot be reached without a selected device."""
    flow = make_flow(hass, [], {})
    result = await flow.async_step_remove({})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "entry_removed"


async def test_create_fix_flow_uses_only_issue_data(hass: HomeAssistant) -> None:
    """The fix flow never receives credential values from issue data."""
    entry = make_entry(hass)
    flow = cast(
        Any,
        await async_create_fix_flow(
            hass,
            ISSUE_ID,
            {
                "drift": json.dumps({
                    entry.entry_id: ["local_key", "unknown-field"],
                    "missing-entry": ["sec_key"],
                })
            },
        ),
    )
    assert flow._entries == [entry]  # pylint: disable=protected-access
    assert flow._drift == {entry.entry_id: ("local_key",)}  # pylint: disable=protected-access
    assert "private-local-key" not in str(flow.__dict__)
    assert "private-sec-key" not in str(flow.__dict__)


async def test_create_fix_flow_accepts_legacy_data(hass: HomeAssistant) -> None:
    """Older issue data with one shared field list remains actionable."""
    entry = make_entry(hass)
    flow = cast(
        Any,
        await async_create_fix_flow(
            hass,
            ISSUE_ID,
            {
                "entry_ids": f"{entry.entry_id},missing-entry",
                "fields": "local_key,unknown-field",
            },
        ),
    )
    assert flow._drift == {entry.entry_id: ("local_key",)}  # pylint: disable=protected-access


async def test_create_fix_flow_requires_data(hass: HomeAssistant) -> None:
    """Malformed registry data is rejected instead of opening a blind repair."""
    with pytest.raises(ValueError, match="Missing cloud drift repair data"):
        await async_create_fix_flow(hass, ISSUE_ID, None)


async def test_repairs_manager_keeps_issue_after_handoff(
    hass: HomeAssistant,
) -> None:
    """HA 2026.11 deletes issues only on CREATE_ENTRY, so handoff must ABORT."""
    entry = make_entry(hass)
    hass.data[repairs.DOMAIN] = {}
    issue_handler.async_setup(hass)
    hass.config.top_level_components.add(DOMAIN)
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_ID,
        data={"drift": json.dumps({entry.entry_id: ["local_key"]})},
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="cloud_credentials_drifted",
    )
    manager = repairs.repairs_flow_manager(hass)
    assert manager is not None
    result = await manager.async_init(DOMAIN, context={"issue_id": ISSUE_ID})
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "confirm"
    with (
        patch.object(
            hass.config_entries.flow,
            "async_init",
            new=AsyncMock(return_value={"flow_id": "reconfigure-1"}),
        ),
        patch.object(
            hass.config_entries.flow,
            "async_get",
            return_value={"context": {"entry_id": entry.entry_id}},
        ),
    ):
        fixed = await manager.async_configure(
            result["flow_id"], {"entry_id": entry.entry_id}
        )
    assert fixed["type"] == FlowResultType.ABORT
    assert fixed["next_flow"] == (FlowType.CONFIG_FLOW, "reconfigure-1")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.data is not None
    assert json.loads(cast(str, issue.data["drift"])) == {entry.entry_id: ["local_key"]}
