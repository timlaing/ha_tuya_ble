"""Bluetooth car fridge descriptor for ``xbx`` / ``boagb65r`` (issue #242).

The data points come from the Tuya IoT Platform specifications endpoint
(``function`` + ``status``) that the reporter posted in the issue. BLE I/O is
stubbed; datapoints arrive through the public ``update_from_device`` path.
Local reads and writes are still unverified on the device.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import binary_sensor, number, select, sensor, switch
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import (
    get_entity_descriptors,
    get_mapped_dp_ids,
    get_registry,
)
from custom_components.tuya_ble.entity import (
    TuyaBLEProductInfo,
    get_device_product_info,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, build_context, make_credentials

CATEGORY = "xbx"
PRODUCT_ID = "boagb65r"
MAPPED_DP_IDS = {
    101,
    102,
    103,
    104,
    106,
    108,
    110,
    111,
    112,
    113,
    114,
    115,
    116,
    122,
    123,
    124,
    125,
    127,
    140,
}


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Build a device and coordinator backed by this product's descriptor."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category=CATEGORY, product_id=PRODUCT_ID)
    )
    return device, coordinator, get_device_product_info(device)


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_the_fridge() -> None:
    """The product resolves with its metadata and only the mapped DPs."""
    product = get_registry().get(CATEGORY, PRODUCT_ID)
    assert product is not None
    assert product.device_name == "Bluetooth Car Fridge"
    assert product.model_name == "boagb65r"
    assert get_mapped_dp_ids(CATEGORY, PRODUCT_ID) == MAPPED_DP_IDS


def test_switch_descriptors_expose_power_zone_and_lock_switches() -> None:
    """DP 101/102/110/111 are the power, lock and per-zone cooling switches."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "switch")
    assert [descriptor.dp_id for descriptor in descriptors] == [101, 102, 110, 111]
    assert [descriptor.name for descriptor in descriptors] == [
        "Power",
        "Lock",
        "Zone A cooling",
        "Zone B cooling",
    ]


def test_select_descriptors_keep_the_cloud_enum_order() -> None:
    """Mode, battery protection and heating box use the schema's enum order."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "select")
    assert [(descriptor.dp_id, descriptor.options) for descriptor in descriptors] == [
        (103, ["MAX", "ECO"]),
        (104, ["L", "M", "H"]),
        (108, ["H_BOX_L", "H_BOX_R"]),
    ]
    assert all(
        descriptor.dp_type == TuyaBLEDataPointType.DT_ENUM.value
        for descriptor in descriptors
    )


def test_number_descriptors_use_the_schema_ranges() -> None:
    """Target temperatures keep the cloud minimum, maximum and step."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "number")
    assert [
        (descriptor.dp_id, descriptor.min_value, descriptor.max_value, descriptor.step)
        for descriptor in descriptors
    ] == [(114, -20, 20, 1), (115, -20, 20, 1), (116, 40, 55, 1)]


def test_sensor_descriptors_include_the_voltage_scaling() -> None:
    """Temperatures and battery are direct; voltages carry the scale-1 divisor."""
    descriptors = {
        descriptor.dp_id: descriptor
        for descriptor in get_entity_descriptors(CATEGORY, PRODUCT_ID, "sensor")
    }
    assert set(descriptors) == {106, 112, 113, 122, 123, 125}
    assert descriptors[122].coefficient == 10
    assert descriptors[125].coefficient == 10
    assert descriptors[112].device_class == "temperature"
    assert descriptors[123].device_class == "battery"
    assert descriptors[106].handlers == {"read": "raw.raw_hex"}


def test_binary_sensor_descriptors_cover_charging_and_compressor() -> None:
    """Both battery-charge flags and the compressor report as binary sensors."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "binary_sensor")
    assert [
        (descriptor.dp_id, descriptor.device_class) for descriptor in descriptors
    ] == [
        (124, "battery_charging"),
        (127, "battery_charging"),
        (140, "running"),
    ]


# --- Entity reads and writes -------------------------------------------------


async def test_switch_write_toggles_power(hass: HomeAssistant) -> None:
    """Turning the fridge on writes DP 101 as a boolean."""
    device, coordinator, product = _context(hass)
    entity = switch.TuyaBLESwitch(
        hass,
        coordinator,
        device,
        product,
        switch.get_mapping_by_device(device)[0],
    )
    entity.hass = hass

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.turn_on()
        await hass.async_block_till_done()
    send.assert_awaited_once_with([101])

    datapoint = device.datapoints[101]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_BOOL
    assert datapoint.value is True


async def test_number_write_sends_the_target_temperature(hass: HomeAssistant) -> None:
    """Setting zone A's target writes the whole-degree value to DP 114."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in number.get_mapping_by_device(device) if item.dp_id == 114
    )
    entity = number.TuyaBLENumber(hass, coordinator, device, product, mapping)
    entity.hass = hass

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        await entity.async_set_native_value(5)
        await hass.async_block_till_done()
    send.assert_awaited_once_with([114])

    datapoint = device.datapoints[114]
    assert datapoint is not None
    assert datapoint.value == 5


async def test_select_write_sends_the_enum_index(hass: HomeAssistant) -> None:
    """Choosing ECO writes the enum index 1 to DP 103."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in select.get_mapping_by_device(device) if item.dp_id == 103
    )
    entity = select.TuyaBLESelect(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.options == ["MAX", "ECO"]

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.select_option("ECO")
        await hass.async_block_till_done()
    send.assert_awaited_once_with([103])

    datapoint = device.datapoints[103]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_ENUM
    assert datapoint.value == 1


@pytest.mark.parametrize(
    ("dp_id", "raw", "expected"),
    [
        (112, 5, 5.0),
        (113, -18, -18.0),
        (122, 123, 12.3),
        (125, 250, 25.0),
    ],
)
async def test_sensors_follow_reported_values(
    hass: HomeAssistant, dp_id: int, raw: int, expected: float
) -> None:
    """Temperature sensors read directly; voltage sensors divide by ten."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == dp_id
    )
    entity = sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)

    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, dp_id, TuyaBLEDataPointType.DT_VALUE, raw)
        coordinator.async_set_updated_data({})

    assert entity.native_value == pytest.approx(expected)


async def test_error_sensor_reports_the_bitmap_as_hex(hass: HomeAssistant) -> None:
    """The error bitmap is surfaced as its raw hex bytes for diagnostics."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == 106
    )
    entity = sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)

    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 106, TuyaBLEDataPointType.DT_BITMAP, b"\x05", raw=b"\x05")
        coordinator.async_set_updated_data({})

    assert entity.native_value == "05"


async def test_binary_sensors_follow_reported_flags(hass: HomeAssistant) -> None:
    """The charge and compressor flags drive their binary sensors."""
    device, coordinator, product = _context(hass)
    mappings = binary_sensor.get_mapping_by_device(device)
    entities = [
        binary_sensor.TuyaBLEBinarySensor(hass, coordinator, device, product, mapping)
        for mapping in mappings
    ]
    with patch.object(binary_sensor.TuyaBLEBinarySensor, "async_write_ha_state"):
        for entity in entities:
            await entity.async_added_to_hass()
        add_dp(device, 124, TuyaBLEDataPointType.DT_BOOL, True)
        add_dp(device, 140, TuyaBLEDataPointType.DT_BOOL, True)
        coordinator.async_set_updated_data({})

    by_dp = {entity.dp_id: entity for entity in entities}
    assert by_dp[124].is_on is True
    assert not by_dp[127].is_on
    assert by_dp[140].is_on is True
