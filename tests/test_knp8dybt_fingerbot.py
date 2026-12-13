"""Regression tests for the Luminea ZX-5816 Fingerbot descriptor (issue #309)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.components.number import NumberMode
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import button, number, select, sensor
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import (
    TuyaBLEProductInfo,
    get_device_product_info,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, connect, make_credentials, make_device

_CATEGORY = "szjqr"
_PRODUCT = "knp8dybt"


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Use the shipped descriptor with a real device and coordinator."""
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category=_CATEGORY, product_id=_PRODUCT)
    )
    return device, TuyaBLECoordinator(hass, device), get_device_product_info(device)


def _number(
    hass: HomeAssistant,
    device: TuyaBLEDevice,
    coordinator: TuyaBLECoordinator,
    product: TuyaBLEProductInfo,
    dp_id: int,
) -> number.TuyaBLENumber:
    mapping = next(m for m in number.get_mapping_by_device(device) if m.dp_id == dp_id)
    entity = number.TuyaBLENumber(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity


def test_descriptor_maps_only_the_reporter_verified_dps() -> None:
    """The tested descriptor's data points and single known mode are declared."""
    descriptor = get_registry().get(_CATEGORY, _PRODUCT)
    assert descriptor is not None
    assert descriptor.device_name == "Luminea ZX-5816"
    assert descriptor.model_name == "ZX-5816"
    assert get_mapped_dp_ids(_CATEGORY, _PRODUCT) == {1, 2, 3, 4, 5, 8}
    assert not descriptor.get("switch")
    assert not descriptor.get("text")
    assert [d.options for d in descriptor.get("select")] == [["click"]]
    info = TuyaBLEProductInfo.from_descriptor(descriptor)
    assert info.fingerbot_mode_dp_id == 2
    assert info.fingerbot_switch_dp_id is None
    assert info.fingerbot_program_dp_id is None
    assert info.fingerbot_manual_control_dp_id is None


async def test_platform_mappings_and_mode_gating(hass: HomeAssistant) -> None:
    """Push and hold time follow the click mode; the positions stay available."""
    device, coordinator, product = _context(hass)
    buttons = [
        button.TuyaBLEButton(hass, coordinator, device, product, mapping)
        for mapping in button.get_mapping_by_device(device)
    ]
    numbers = [
        number.TuyaBLENumber(hass, coordinator, device, product, mapping)
        for mapping in number.get_mapping_by_device(device)
    ]
    assert [b.entity_description.key for b in buttons] == ["push"]
    assert [n.entity_description.key for n in numbers] == [
        "hold_time",
        "up_position",
        "down_position",
    ]
    assert [n.mode for n in numbers] == [NumberMode.BOX] * 3
    with patch.object(device, "update", new_callable=AsyncMock):
        await connect(coordinator)
        add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 0)
        assert buttons[0].available is True
        assert [n.available for n in numbers] == [True, True, True]
        # An unknown mode value (the rest of the enum is unverified) hides the
        # push-mode entities but not the position settings.
        add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 1)
        assert buttons[0].available is False
        assert [n.available for n in numbers] == [False, True, True]
        await coordinator.async_shutdown()


async def test_mode_select_writes_enum_index(hass: HomeAssistant) -> None:
    """The verified click option is enum 0; an unknown option is not written."""
    device, coordinator, product = _context(hass)
    (mapping,) = select.get_mapping_by_device(device)
    entity = select.TuyaBLESelect(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.options == ["click"]
    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.select_option("click")
        await hass.async_block_till_done()
        entity.select_option("switch")
        await hass.async_block_till_done()
    send.assert_awaited_once_with([2])
    datapoint = device.datapoints[2]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_ENUM
    assert datapoint.value == 0
    assert entity.current_option == "click"


async def test_push_button_toggles_dp1(hass: HomeAssistant) -> None:
    """The push button writes DP1 as the reporter verified."""
    device, coordinator, product = _context(hass)
    (mapping,) = button.get_mapping_by_device(device)
    entity = button.TuyaBLEButton(hass, coordinator, device, product, mapping)
    entity.hass = hass
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        await entity.async_press()
    send.assert_awaited_once_with([1])
    datapoint = device.datapoints[1]
    assert datapoint is not None
    assert datapoint.value is False


async def test_hold_time_scales_tenths_of_a_second(hass: HomeAssistant) -> None:
    """DP3 is raw 3-100 in 0.1 s units, shown as 0.3-10 s."""
    device, coordinator, product = _context(hass)
    entity = _number(hass, device, coordinator, product, 3)
    assert (entity.native_min_value, entity.native_max_value) == (0.3, 10)
    assert entity.native_step == 0.1
    assert entity.native_unit_of_measurement == "s"
    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.set_native_value(10.0)
        await hass.async_block_till_done()
    send.assert_awaited_once_with([3])
    datapoint = device.datapoints[3]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_VALUE
    assert datapoint.value == 100
    assert entity.native_value == 10.0


async def test_positions_use_the_0_to_30_range(hass: HomeAssistant) -> None:
    """Up (DP4) and down (DP5) positions are 0-30 and written unscaled."""
    device, coordinator, product = _context(hass)
    for dp_id in (4, 5):
        entity = _number(hass, device, coordinator, product, dp_id)
        assert (entity.min_value, entity.max_value, entity.step) == (0, 30, 1)
        assert entity.native_unit_of_measurement == "%"
        add_dp(device, dp_id, TuyaBLEDataPointType.DT_VALUE, 23)
        assert entity.native_value == 23
        with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
            entity.set_native_value(30)
            await hass.async_block_till_done()
        send.assert_awaited_once_with([dp_id])
        datapoint = device.datapoints[dp_id]
        assert datapoint is not None
        assert datapoint.value == 30


async def test_battery_reads_dp8(hass: HomeAssistant) -> None:
    """Battery percentage is DP8 and is exposed as a diagnostic battery sensor."""
    device, coordinator, product = _context(hass)
    (mapping,) = sensor.get_mapping_by_device(device)
    assert mapping.dp_id == 8
    entity = sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)
    assert entity.device_class == SensorDeviceClass.BATTERY
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 8, TuyaBLEDataPointType.DT_VALUE, 98)
        coordinator.async_set_updated_data({})
    assert entity.native_value == 98
