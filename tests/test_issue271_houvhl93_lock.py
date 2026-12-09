"""Issue 271: 8052F handle lock descriptor (``jtmspro`` / ``houvhl93``).

BLE and cloud I/O are stubbed; data points arrive through the public
``update_from_device`` path. DP71 is the cloud ``ble_unlock_check`` unlock
command and must never leak into logs or diagnostics.
"""

# pylint: disable=protected-access
from __future__ import annotations

import base64
from datetime import UTC, datetime
import logging
from types import SimpleNamespace
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.lock.const import LockEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_ble import lock, number, select, sensor, switch
from custom_components.tuya_ble.const import (
    CONF_CATEGORY,
    CONF_PRODUCT_ID,
    CONF_UUID,
    DOMAIN,
)
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.diagnostics import async_get_config_entry_diagnostics
from custom_components.tuya_ble.entity import get_product_info_by_ids
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPoint,
    TuyaBLEDataPointType,
    TuyaBLEDeviceCredentials,
)
from tests.conftest import EntityDevice, FakeBLEManager, add_dp, make_status_device

PRODUCT_ID = "houvhl93"
# Entirely synthetic member/check/timestamp, never a device credential.
CHECK = base64.b64encode(
    b"\x00\x03\xff\xff87654321\x01\x01\x02\x03\x04\x00\x00"
).decode()
NOW = datetime.fromtimestamp(0x6AD8EB64, tz=UTC)
COMMAND = bytes.fromhex("ffff0003") + b"87654321" + bytes.fromhex("016ad8eb640001")
USER_ID_DPS = (12, 13, 14, 15, 19, 55, 62)


def device_for(check: str | None = None) -> EntityDevice:
    """Use the real BLE data-point collection with writes recorded, not sent."""
    credentials = TuyaBLEDeviceCredentials(
        uuid="u",
        local_key="k",
        device_id="dev",
        category="jtmspro",
        product_id=PRODUCT_ID,
        device_name="Lock",
        product_model="",
        product_name="Lock",
        ble_unlock_check=check,
    )
    device = make_status_device(FakeBLEManager(credentials), device_cls=EntityDevice)
    device._device_info = credentials
    return device


def datapoint(device: EntityDevice, dp_id: int) -> TuyaBLEDataPoint:
    """Require a data point to exist before inspecting its public value/type."""
    result = device.datapoints[dp_id]
    assert result is not None
    return result


def test_descriptor_metadata_and_mapped_dps() -> None:
    """The descriptor names the product and maps only the issue's data points."""
    descriptor = get_registry().get("jtmspro", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "8052F Handle Lock"
    assert descriptor.model_name == "8052F"
    assert descriptor.sensitive_dp_ids == {71}
    assert get_mapped_dp_ids("jtmspro", PRODUCT_ID) == {
        8,
        12,
        13,
        14,
        15,
        19,
        21,
        33,
        36,
        55,
        62,
        71,
    }


def test_platform_mappings() -> None:
    """Only evidence-backed entities are mapped; enum orders are not guessed."""
    device = device_for()
    (lock_mapping,) = lock.get_mapping_by_device(device)
    assert lock_mapping.dp_id == 33
    assert lock_mapping.dp_type is TuyaBLEDataPointType.DT_BOOL
    assert lock_mapping.extra == {"open_dp_id": 71}
    assert lock_mapping.getter is not None
    assert lock_mapping.setter is not None
    assert lock_mapping.opener is not None

    (switch_mapping,) = switch.get_mapping_by_device(device)
    assert switch_mapping.dp_id == 33
    (number_mapping,) = number.get_mapping_by_device(device)
    assert number_mapping.dp_id == 36
    assert number_mapping.dp_type is TuyaBLEDataPointType.DT_VALUE

    # The issue lists DP31/34 as enums but gives no option order.
    assert select.get_mapping_by_device(device) == []

    sensors = {
        mapping.dp_id: mapping for mapping in sensor.get_mapping_by_device(device)
    }
    assert set(sensors) == {8, 21, *USER_ID_DPS}
    assert sensors[8].description.native_unit_of_measurement == "%"
    # No option order in the issue schema: the alarm reports its raw code.
    assert sensors[21].description.options is None
    for dp_id in (21, *USER_ID_DPS):
        assert sensors[dp_id].description.entity_registry_enabled_default is False


@pytest.mark.parametrize("lock_state", [True, False])
def test_lock_state_follows_the_reported_automatic_lock(
    hass: HomeAssistant, lock_state: bool
) -> None:
    """The lock reports the device's automatic-lock state, never a local write."""
    device = device_for()
    entity = lock.TuyaBLELock(
        hass,
        TuyaBLECoordinator(hass, device),
        device,
        get_product_info_by_ids("jtmspro", PRODUCT_ID),
        lock.get_mapping_by_device(device)[0],
    )
    assert entity.is_locked is None
    add_dp(device, 33, TuyaBLEDataPointType.DT_BOOL, lock_state)
    assert entity.is_locked is lock_state


async def test_automatic_lock_commands(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Unlock/lock write DP33 while Open sends the timestamped DP71 command."""
    freezer.move_to(NOW)
    device = device_for(CHECK)
    entity = lock.TuyaBLELock(
        hass,
        TuyaBLECoordinator(hass, device),
        device,
        get_product_info_by_ids("jtmspro", PRODUCT_ID),
        lock.get_mapping_by_device(device)[0],
    )
    assert entity.supported_features == LockEntityFeature.OPEN
    await entity.async_unlock()
    assert datapoint(device, 33).value is False
    await entity.async_lock()
    assert datapoint(device, 33).value is True
    await entity.async_open()
    assert datapoint(device, 71).dp_type is TuyaBLEDataPointType.DT_RAW
    assert datapoint(device, 71).value == COMMAND
    assert device.sent == [[33], [33], [71]]


@pytest.mark.parametrize("check", (None, "not-base64!"))
async def test_bad_unlock_check_never_writes(
    hass: HomeAssistant, check: str | None
) -> None:
    """A missing or invalid check fails before creating DP71."""
    device = device_for(check)
    entity = lock.TuyaBLELock(
        hass,
        TuyaBLECoordinator(hass, device),
        device,
        get_product_info_by_ids("jtmspro", PRODUCT_ID),
        lock.get_mapping_by_device(device)[0],
    )
    with pytest.raises(HomeAssistantError) as error:
        await entity.async_open()
    assert error.value.translation_key == (
        "ble_unlock_check_invalid" if check else "ble_unlock_check_missing"
    )
    assert not device.sent
    assert device.datapoints[71] is None


async def test_settings_entities(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The switch and number write their own boolean/value data points."""
    device = device_for()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_product_info_by_ids("jtmspro", PRODUCT_ID)
    (switch_mapping,) = switch.get_mapping_by_device(device)
    switch_entity = switch.TuyaBLESwitch(
        hass, coordinator, device, product, switch_mapping
    )
    switch_entity.hass = hass
    switch_entity.turn_on()
    await hass.async_block_till_done()
    assert datapoint(device, 33).value is True
    switch_entity.turn_off()
    await hass.async_block_till_done()
    assert datapoint(device, 33).value is False

    (number_mapping,) = number.get_mapping_by_device(device)
    number_entity = number.TuyaBLENumber(
        hass, coordinator, device, product, number_mapping
    )
    number_entity.hass = hass
    number_entity.set_native_value(10)
    await hass.async_block_till_done()
    assert datapoint(device, 36).dp_type is TuyaBLEDataPointType.DT_VALUE
    assert datapoint(device, 36).value == 10
    assert device.sent == [[33], [33], [36]]


async def test_sensitive_dp71_redacted_in_logs_and_diagnostics(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """DP71 reports are private even though the descriptor maps the unlock."""
    device = device_for()
    product = get_product_info_by_ids("jtmspro", PRODUCT_ID)
    device.datapoints.sensitive_ids = product.sensitive_dp_ids
    with caplog.at_level(logging.DEBUG):
        add_dp(device, 71, TuyaBLEDataPointType.DT_RAW, b"", b"")
        add_dp(device, 71, TuyaBLEDataPointType.DT_RAW, COMMAND, COMMAND)
    assert COMMAND.hex() not in caplog.text
    assert "87654321" not in caplog.text
    assert "<redacted>" in caplog.text

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_CATEGORY: "jtmspro",
            CONF_PRODUCT_ID: PRODUCT_ID,
            CONF_UUID: "synthetic-device",
        },
    )
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {entry.entry_id: SimpleNamespace(device=device)}
    payload = await async_get_config_entry_diagnostics(hass, entry)
    assert payload["live"]["71"]["value"] == "**REDACTED**"
    assert payload["live"]["71"]["raw"] == "**REDACTED**"
    assert COMMAND.hex() not in repr(payload)
    assert CHECK not in repr(payload)


async def test_alarm_sensor_reports_the_raw_enum_code(hass: HomeAssistant) -> None:
    """Without a verified option order the alarm never claims a wrong label."""
    device = device_for()
    coordinator = TuyaBLECoordinator(hass, device)
    mapping = next(m for m in sensor.get_mapping_by_device(device) if m.dp_id == 21)
    entity = sensor.TuyaBLESensor(
        hass,
        coordinator,
        device,
        get_product_info_by_ids("jtmspro", PRODUCT_ID),
        mapping,
    )
    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 1)
        coordinator.async_set_updated_data({})
        assert entity.native_value == "1"
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 255)
        coordinator.async_set_updated_data({})
        assert entity.native_value == "255"
