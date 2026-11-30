"""Repair flow for configured devices whose Tuya cloud credentials drifted."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.repairs import (
    FlowType,
    RepairsFlow,
    RepairsFlowResult,
)
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector
import probatio

from .cloud_drift import FIELD_LABELS
from .const import DOMAIN

_ENTRY_ID = "entry_id"
_LOGGER = logging.getLogger(__name__)


class CloudDriftRepairFlow(RepairsFlow):
    """Let the user choose to refresh one device; never change keys implicitly."""

    def __init__(self, entries: list[ConfigEntry], fields: list[str]) -> None:
        """Keep only config entries and field names, never credential values."""
        self._entries = entries
        self._fields = [field for field in fields if field in FIELD_LABELS]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Open the confirmation step, ignoring the manager's issue_id payload."""
        return await self.async_step_confirm(None)

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Offer an explicit refresh of one device with stale cloud state."""
        if not self._entries:
            return self.async_abort(reason="entry_removed")
        if "device_id" in self._fields:
            return await self.async_step_remove(user_input)
        if user_input is not None:
            entry_id = user_input.get(_ENTRY_ID)
            entry = next(
                (item for item in self._entries if item.entry_id == entry_id), None
            )
            if entry is None:
                return self.async_abort(reason="entry_removed")
            result = await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
            )
            if "flow_id" not in result:
                return self.async_abort(reason="reconfigure_unavailable")
            return self.async_create_entry(
                data={}, next_flow=(FlowType.CONFIG_FLOW, result["flow_id"])
            )
        return self.async_show_form(
            step_id="confirm",
            data_schema=probatio.Schema({
                probatio.Required(_ENTRY_ID): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=entry.entry_id,
                                label=str(
                                    entry.data.get(CONF_ADDRESS) or entry.entry_id
                                ),
                            )
                            for entry in self._entries
                        ]
                    )
                )
            }),
            description_placeholders={
                "count": str(len(self._entries)),
                "fields": ", ".join(FIELD_LABELS[field] for field in self._fields),
            },
        )

    async def async_step_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Explain that a changed cloud device ID needs a fresh, verified entry."""
        if user_input is not None:
            return self.async_create_entry(data={})
        return self.async_show_form(step_id="remove", data_schema=probatio.Schema({}))


# HA's repairs platform awaits this factory, so it must stay async even though
# building the flow needs no I/O (S7503 does not apply to this API contract).
async def async_create_fix_flow(  # NOSONAR
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Build the repair flow from the issue's entry IDs and field names only."""
    _LOGGER.debug("Tuya BLE repair fix requested for %s", issue_id)
    if not data:
        raise ValueError("Missing cloud drift repair data")
    entries = [
        entry
        for entry_id in str(data.get("entry_ids", "")).split(",")
        if (entry := hass.config_entries.async_get_entry(entry_id)) is not None
    ]
    return CloudDriftRepairFlow(entries, str(data.get("fields", "")).split(","))
