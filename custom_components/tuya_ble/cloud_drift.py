"""Detect stale Tuya cloud credentials for devices that are already configured."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .cloud import HASSTuyaBLEDeviceManager, capture_local_schema
from .const import (
    CONF_CLOUD_UUID,
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_LOCAL_SCHEMA,
    CONF_SEC_KEY,
    CONF_TOKEN_INFO,
    CONF_UUID,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

ISSUE_ID = "cloud_credentials_drifted"
TRANSLATION_KEY = "cloud_credentials_drifted"
FIELD_LABELS = {
    "device_id": "cloud device ID",
    "local_key": "local key",
    "sec_key": "security key",
    "schema": "data-point schema",
}
_SCHEMA_KEYS = ("local_strategy", "status_range")


def _entry_uuid(entry: ConfigEntry) -> str | None:
    """Return the cloud UUID stored for an entry, if it has one."""
    uuid = entry.data.get(CONF_CLOUD_UUID) or entry.data.get(CONF_UUID)
    return uuid if isinstance(uuid, str) and uuid else None


def drift_candidates(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return entries whose stored cloud identity can be compared after login."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if _entry_uuid(entry) is not None
        and isinstance(entry.data.get(CONF_DEVICE_ID), str)
        and entry.data[CONF_DEVICE_ID]
    ]


def _cloud_sec_key(device: Any) -> str | None:
    """Return the cloud Security V2 key from either SDK field name."""
    for name in ("sec_key", "secKey"):
        value = getattr(device, name, None)
        if isinstance(value, str) and value:
            return value
    return None


def _different_secrets(stored: Any, current: Any) -> bool:
    """Compare two present, non-empty secrets without treating absence as drift."""
    return bool(
        isinstance(stored, str)
        and stored
        and isinstance(current, str)
        and current
        and stored != current
    )


def _drift_fields(entry: ConfigEntry, device: Any) -> tuple[str, ...]:
    """List which stored identity, key or schema fields no longer match the cloud."""
    fields: list[str] = []
    device_id = getattr(device, "id", None)
    if (
        isinstance(device_id, str)
        and device_id
        and device_id != entry.data.get(CONF_DEVICE_ID)
    ):
        fields.append("device_id")
    if _different_secrets(
        entry.data.get(CONF_LOCAL_KEY), getattr(device, "local_key", None)
    ):
        fields.append("local_key")
    if _different_secrets(entry.data.get(CONF_SEC_KEY), _cloud_sec_key(device)):
        fields.append("sec_key")
    stored_schema = entry.data.get(CONF_LOCAL_SCHEMA)
    if isinstance(stored_schema, Mapping):
        current = capture_local_schema(device)
        if any(stored_schema.get(key) != current.get(key) for key in _SCHEMA_KEYS):
            fields.append("schema")
    return tuple(fields)


async def async_check_cloud_drift(
    hass: HomeAssistant, manager: HASSTuyaBLEDeviceManager
) -> None:
    """Raise one fixable repair when configured devices have stale cloud state."""
    entries = drift_candidates(hass)
    lookup = getattr(manager, "get_cloud_device_by_uuid", None)
    if not entries or not callable(lookup):
        return
    drifted: list[tuple[ConfigEntry, tuple[str, ...]]] = []
    devices: dict[str, Any] = {}
    try:
        for entry in entries:
            # drift_candidates guarantees a usable cloud UUID for every entry.
            uuid = cast(str, _entry_uuid(entry))
            if uuid not in devices:
                devices[uuid] = await lookup(uuid)
            device = devices[uuid]
            if device is None:
                continue
            if fields := _drift_fields(entry, device):
                drifted.append((entry, fields))
    except Exception:  # pylint: disable=broad-exception-caught
        # SDK exceptions can contain cloud credentials; never echo or log them.
        _LOGGER.debug("Tuya cloud drift check failed")
        return
    if not drifted:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_ID)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_ID,
        data={
            "entry_ids": ",".join(entry.entry_id for entry, _ in drifted),
            "fields": ",".join(
                sorted({field for _, fields in drifted for field in fields})
            ),
        },
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=TRANSLATION_KEY,
        translation_placeholders={"count": str(len(drifted))},
    )
    _LOGGER.debug("Tuya cloud drift detected for %d configured device(s)", len(drifted))


async def async_check_drift_after_login(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> None:
    """Refresh cloud credentials from a completed login and check stored devices."""
    if not drift_candidates(hass):
        return
    token_info = data.get(CONF_TOKEN_INFO)
    if not isinstance(token_info, Mapping) or not token_info:
        return
    cloud_data = dict(data)
    cloud_data[CONF_TOKEN_INFO] = dict(token_info)
    manager = HASSTuyaBLEDeviceManager(hass, cloud_data)
    try:
        await manager.initialize()
    except Exception:  # pylint: disable=broad-exception-caught
        # SDK exceptions can contain tokens; never echo or log them.
        _LOGGER.debug("Tuya cloud refresh after login failed")
        return
    await async_check_cloud_drift(hass, manager)
