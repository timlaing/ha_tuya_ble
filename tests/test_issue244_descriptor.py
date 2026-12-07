"""Issue 244: the K5-TY-BLE-PRO descriptor uses only the reported DPs."""

# cspell:ignore sfhavn Gaurqiah
# pylint: disable=protected-access

from __future__ import annotations

import base64
from datetime import UTC, datetime
import logging
from pathlib import Path
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.lock.const import LockEntityFeature
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import (
    binary_sensor,
    button,
    lock,
    number,
    select,
    sensor,
    switch,
)
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import DeviceRegistry, get_mapped_dp_ids
from custom_components.tuya_ble.entity import get_product_info_by_ids
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPoint,
    TuyaBLEDataPointType,
    TuyaBLEDeviceCredentials,
)
from tests.conftest import EntityDevice, FakeBLEManager, add_dp, make_status_device

PRODUCT_ID = "sfhavn0m"
# Entirely synthetic member/check/timestamp, never a device credential.
CHECK = base64.b64encode(
    b"\x00\x03\xff\xff87654321\x01\x01\x02\x03\x04\x00\x00"
).decode()
NOW = datetime.fromtimestamp(0x6AD8EB64, tz=UTC)
COMMAND = bytes.fromhex("ffff0003") + b"87654321" + bytes.fromhex("016ad8eb640001")
MAPPED_DPS = {8, 21, 31, 33, 34, 36, 40, 44, 46, 47, 71, 87, 88, 90}


def device_for(check: str | None = None) -> EntityDevice:
    """Use real data points with writes recorded, never sent over BLE."""
    credentials = TuyaBLEDeviceCredentials(
        uuid="u",
        local_key="k",
        device_id="dev",
        category="jtmspro",
        product_id=PRODUCT_ID,
        device_name="K5-TY-BLE-PRO",
        product_model="K5-TY-BLE-PRO",
        product_name="K5-TY-BLE-PRO",
        ble_unlock_check=check,
    )
    device = make_status_device(FakeBLEManager(credentials), device_cls=EntityDevice)
    device._device_info = credentials
    return device


def datapoint(device: EntityDevice, dp_id: int) -> TuyaBLEDataPoint:
    """Return an existing data point so assertions need no Optional checks."""
    result = device.datapoints[dp_id]
    assert result is not None
    return result


def test_shipping_descriptor(tmp_path: Path) -> None:
    """Validate the real YAML in isolation and expose only reported DPs."""
    filename = f"jtmspro_{PRODUCT_ID}.yaml"
    source = (
        Path(__file__).parents[1]
        / "custom_components/tuya_ble/device_descriptors"
        / filename
    )
    (tmp_path / filename).write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )
    with patch("custom_components.tuya_ble.device_registry._DEVICES_DIR", tmp_path):
        registry = DeviceRegistry.load()
    descriptor = registry.get("jtmspro", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "K5-TY-BLE-PRO"
    assert descriptor.model_name == "K5-TY-BLE-PRO"
    assert descriptor.manufacturer == "Gaurqiah"
    assert descriptor.sensitive_dp_ids == {71}
    assert not descriptor.category_defaults
    assert get_mapped_dp_ids("jtmspro", PRODUCT_ID) == MAPPED_DPS
    for entities in descriptor.entities.values():
        for entity in entities:
            assert entity.coefficient == 1
            for role in entity.handlers:
                assert callable(entity.resolved_handler(role))


async def test_lock_commands_and_reports(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """DP46 locks, DP71 unlocks, only DP47 reports state and DP40 reports door."""
    freezer.move_to(NOW)
    device = device_for(CHECK)
    (mapping,) = lock.get_mapping_by_device(device)
    entity = lock.TuyaBLELock(
        hass,
        TuyaBLECoordinator(hass, device),
        device,
        get_product_info_by_ids("jtmspro", PRODUCT_ID),
        mapping,
    )
    assert entity.supported_features == LockEntityFeature.OPEN
    assert entity.is_locked is None
    assert entity.is_open is None
    add_dp(device, 46, TuyaBLEDataPointType.DT_BOOL, False)
    await entity.async_lock()
    assert device.sent == [[46]]
    assert datapoint(device, 46).value is True
    assert entity.is_locked is None
    await entity.async_unlock()
    assert device.sent == [[46], [71]]
    assert datapoint(device, 71).dp_type is TuyaBLEDataPointType.DT_RAW
    assert datapoint(device, 71).value == b""
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_locked is False
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, False)
    assert entity.is_locked is True
    add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 1)
    assert entity.is_open is True
    add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 2)
    assert entity.is_open is False
    await entity.async_open()
    assert device.sent == [[46], [71], [71]]
    assert datapoint(device, 71).value == COMMAND
    assert not button.get_mapping_by_device(device)


async def test_motor_diagnostic(hass: HomeAssistant) -> None:
    """DP47 diagnostic reads the reported bolt without writing it."""
    device = device_for()
    coordinator = TuyaBLECoordinator(hass, device)
    (mapping,) = binary_sensor.get_mapping_by_device(device)
    entity = binary_sensor.TuyaBLEBinarySensor(
        hass,
        coordinator,
        device,
        get_product_info_by_ids("jtmspro", PRODUCT_ID),
        mapping,
    )
    entity.hass = hass
    await entity.async_added_to_hass()
    assert entity.unique_id == "dev-lock_motor_state"
    assert entity.is_on is None
    for value in (True, False):
        add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, value)
        coordinator.async_set_updated_data({})
        await hass.async_block_till_done()
        assert entity.is_on is value
    assert not device.sent
    await entity.async_will_remove_from_hass()


async def test_settings_switches_and_delay(hass: HomeAssistant) -> None:
    """Switches and the reported 1-1800 s delay write their own data points."""
    device = device_for()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_product_info_by_ids("jtmspro", PRODUCT_ID)
    switch_mappings = switch.get_mapping_by_device(device)
    assert {item.dp_id for item in switch_mappings} == {33, 44, 90}
    for mapping in switch_mappings:
        switch_entity = switch.TuyaBLESwitch(
            hass, coordinator, device, product, mapping
        )
        switch_entity.hass = hass
        switch_entity.turn_on()
        await hass.async_block_till_done()
        assert datapoint(device, mapping.dp_id).value is True
        switch_entity.turn_off()
        await hass.async_block_till_done()
        assert datapoint(device, mapping.dp_id).value is False

    (delay,) = number.get_mapping_by_device(device)
    delay_entity = number.TuyaBLENumber(hass, coordinator, device, product, delay)
    delay_entity.hass = hass
    assert delay_entity.native_min_value == 1
    assert delay_entity.native_max_value == 1800
    assert delay_entity.native_step == 1
    assert delay_entity.native_unit_of_measurement == "s"
    for value in (1, 1800):
        delay_entity.set_native_value(value)
        await hass.async_block_till_done()
        assert datapoint(device, 36).value == value


async def test_selects(hass: HomeAssistant) -> None:
    """Each select exposes exactly the reported enum options and writes indices."""
    device = device_for()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_product_info_by_ids("jtmspro", PRODUCT_ID)
    expected_options = {
        31: ["mute", "low", "normal", "high"],
        34: ["single_unlock", "finger_password", "finger_card", "password_card"],
        87: ["always", "5min", "10min", "20min", "40min", "60min", "90min", "120min"],
        88: [
            "inactive",
            "90db",
            "80db",
            "70db",
            "60db",
            "50db",
            "40db",
            "30db",
            "20db",
        ],
    }
    select_mappings = select.get_mapping_by_device(device)
    assert {item.dp_id for item in select_mappings} == set(expected_options)
    for select_mapping in select_mappings:
        select_entity = select.TuyaBLESelect(
            hass, coordinator, device, product, select_mapping
        )
        select_entity.hass = hass
        assert select_entity.options == expected_options[select_mapping.dp_id]
        for index, option in enumerate(select_entity.options):
            select_entity.select_option(option)
            await hass.async_block_till_done()
            assert datapoint(device, select_mapping.dp_id).value == index
            assert select_entity.current_option == option


async def test_reported_sensors(hass: HomeAssistant) -> None:
    """Battery and the exact 14-value alarm enum decode reported wire types."""
    device = device_for()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_product_info_by_ids("jtmspro", PRODUCT_ID)
    mappings = sensor.get_mapping_by_device(device)
    assert {item.dp_id for item in mappings} == {8, 21}
    for mapping in mappings:
        entity = sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)
        entity.hass = hass
        await entity.async_added_to_hass()
        if mapping.dp_id == 8:
            add_dp(device, 8, TuyaBLEDataPointType.DT_VALUE, 42)
            coordinator.async_set_updated_data({})
            await hass.async_block_till_done()
            assert entity.native_value == 42
            assert entity.native_unit_of_measurement == "%"
        else:
            assert mapping.description.options == [
                "wrong_finger",
                "wrong_password",
                "wrong_card",
                "wrong_face",
                "tongue_bad",
                "too_hot",
                "unclosed_time",
                "tongue_not_out",
                "pry",
                "key_in",
                "low_battery",
                "power_off",
                "shock",
                "defense",
            ]
            add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 1)
            coordinator.async_set_updated_data({})
            await hass.async_block_till_done()
            assert entity.native_value == "wrong_password"
            add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 255)
            coordinator.async_set_updated_data({})
            await hass.async_block_till_done()
            assert entity.native_value is None
        await entity.async_will_remove_from_hass()


async def test_sensitive_dp71_redaction(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The descriptor's sensitive DP is hidden from protocol logs."""
    device = device_for(CHECK)
    product = get_product_info_by_ids("jtmspro", PRODUCT_ID)
    device.datapoints.sensitive_ids = product.sensitive_dp_ids
    with caplog.at_level(logging.DEBUG):
        add_dp(device, 71, TuyaBLEDataPointType.DT_RAW, COMMAND, COMMAND)
        await datapoint(device, 71).set_value(COMMAND)
        add_dp(device, 71, TuyaBLEDataPointType.DT_RAW, COMMAND, b"secret-report")
    assert "secret-report" not in caplog.text
    assert COMMAND.hex() not in caplog.text
    assert "<redacted>" in caplog.text
