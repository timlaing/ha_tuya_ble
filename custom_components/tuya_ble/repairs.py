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

from .cloud_drift import parse_drift_data
from .const import CONF_CONNECTION_PROFILE, DOMAIN

_ENTRY_ID = "entry_id"
_LOGGER = logging.getLogger(__name__)


class CloudDriftRepairFlow(RepairsFlow):
    """Let the user choose a device; never change keys implicitly."""

    def __init__(
        self, entries: list[ConfigEntry], drift: dict[str, tuple[str, ...]]
    ) -> None:
        """Keep only config entries and field names, never credential values."""
        self._entries = entries
        self._drift = drift
        self._selected: ConfigEntry | None = None

    def _fields(self, entry: ConfigEntry) -> tuple[str, ...]:
        """Return the drift fields recorded for one device."""
        return self._drift.get(entry.entry_id, ())

    @staticmethod
    def _needs_readd(entry: ConfigEntry, fields: tuple[str, ...]) -> bool:
        """Reconfigure cannot verify a changed cloud ID or a classic device."""
        return "device_id" in fields or entry.data.get(CONF_CONNECTION_PROFILE) is None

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
        if user_input is not None:
            entry_id = user_input.get(_ENTRY_ID)
            entry = next(
                (item for item in self._entries if item.entry_id == entry_id), None
            )
            if entry is None:
                return self.async_abort(reason="entry_removed")
            if self._needs_readd(entry, self._fields(entry)):
                self._selected = entry
                return await self.async_step_remove(None)
            result = await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
            )
            if "flow_id" not in result:
                return self.async_abort(reason="reconfigure_unavailable")
            # RepairsFlowManager deletes issues on CREATE_ENTRY. An ABORT keeps
            # the warning visible until a later cloud check finds no drift.
            return self.async_abort(
                reason="reconfigure_started",
                next_flow=(FlowType.CONFIG_FLOW, result["flow_id"]),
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
            description_placeholders={"count": str(len(self._entries))},
        )

    async def async_step_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Explain that this device needs a fresh, verified entry."""
        entry = self._selected
        if entry is None:
            return self.async_abort(reason="entry_removed")
        if user_input is not None:
            return self.async_abort(reason="remove_and_readd")
        fields = self._fields(entry)
        reason = (
            "the cloud device ID changed"
            if "device_id" in fields
            else "Reconfigure only supports protocol v4 devices"
        )
        return self.async_show_form(
            step_id="remove",
            data_schema=probatio.Schema({}),
            description_placeholders={"reason": reason},
        )


# HA's repairs platform awaits this factory, so it must stay async even though
# building the flow needs no I/O (S7503 does not apply to this API contract).
async def async_create_fix_flow(  # NOSONAR
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Build the repair flow from the issue's entry IDs and field names only."""
    _LOGGER.debug("Tuya BLE repair fix requested for %s", issue_id)
    if not data:
        raise ValueError("Missing cloud drift repair data")
    drift = parse_drift_data(data)
    entries = [
        entry
        for entry_id in drift
        if (entry := hass.config_entries.async_get_entry(entry_id)) is not None
    ]
    return CloudDriftRepairFlow(
        entries, {entry.entry_id: drift[entry.entry_id] for entry in entries}
    )
