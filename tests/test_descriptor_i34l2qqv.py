"""Bluetooth Smart TRV descriptor for ``wkf`` / ``i34l2qqv`` (issue #269).

The data points come from the reporter's Tuya diagnostic schema. BLE I/O is
stubbed; datapoints arrive through the public ``update_from_device`` path.
Local reads and writes are still unverified on the thermostat.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.components.climate.const import HVACAction, HVACMode
from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import climate, number, sensor, switch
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

CATEGORY = "wkf"
PRODUCT_ID = "i34l2qqv"


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Build a device and coordinator backed by this product's descriptor."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category=CATEGORY, product_id=PRODUCT_ID)
    )
    return device, coordinator, get_device_product_info(device)


def _climate(
    hass: HomeAssistant,
    device: TuyaBLEDevice,
    coordinator: TuyaBLECoordinator,
    product: TuyaBLEProductInfo,
) -> climate.TuyaBLEClimate:
    """Build the descriptor's single climate entity."""
    (mapping,) = climate.get_mapping_by_device(device)
    entity = climate.TuyaBLEClimate(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_the_trv() -> None:
    """The product resolves with its metadata and only the schema DPs."""
    product = get_registry().get(CATEGORY, PRODUCT_ID)
    assert product is not None
    assert product.device_name == "Bluetooth Smart TRV"
    assert product.model_name == "i34l2qqv"
    assert get_mapped_dp_ids(CATEGORY, PRODUCT_ID) == {
        2,
        3,
        4,
        5,
        6,
        7,
        9,
        10,
        14,
        15,
    }


def test_climate_descriptor_keeps_the_schema_scaling() -> None:
    """Target and current temperatures use scale 1 and the reported limits."""
    (descriptor,) = get_entity_descriptors(CATEGORY, PRODUCT_ID, "climate")
    assert descriptor.extra["current_temperature_dp_id"] == 5
    assert descriptor.extra["current_temperature_coefficient"] == 10.0
    assert descriptor.extra["target_temperature_dp_id"] == 4
    assert descriptor.extra["target_temperature_coefficient"] == 10.0
    assert descriptor.extra["target_temperature_min"] == 5.0
    assert descriptor.extra["target_temperature_max"] == 35.0
    assert descriptor.extra["target_temperature_step"] == 0.5
    assert descriptor.extra["hvac_modes"] == ["auto"]
    assert descriptor.extra["hvac_mode_values"] == [0]


def test_switch_descriptors_expose_child_lock_and_window_check() -> None:
    """DP 7 and DP 14 are the two writable switches."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "switch")
    assert [descriptor.dp_id for descriptor in descriptors] == [7, 14]
    assert [descriptor.translation_key for descriptor in descriptors] == [
        "child_lock",
        "window_check",
    ]


def test_number_descriptors_use_the_schema_ranges() -> None:
    """The upper/lower limits keep their ranges and scale-1 divisor."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "number")
    assert [
        (descriptor.dp_id, descriptor.min_value, descriptor.max_value)
        for descriptor in descriptors
    ] == [(9, 20, 35), (10, 5, 15)]
    assert all(descriptor.coefficient == 10 for descriptor in descriptors)


def test_sensor_descriptors_cover_battery_and_states() -> None:
    """Battery, work state and window state are read-only sensors."""
    descriptors = {
        descriptor.dp_id: descriptor
        for descriptor in get_entity_descriptors(CATEGORY, PRODUCT_ID, "sensor")
    }
    assert set(descriptors) == {3, 6, 15}
    assert descriptors[6].device_class == "battery"
    assert descriptors[3].options == ["closed", "opened"]
    assert descriptors[15].options == ["closed", "opened"]


# --- Entity reads and writes -------------------------------------------------


async def test_climate_reads_reported_temperatures(hass: HomeAssistant) -> None:
    """Reported DPs are divided by ten for current and target temperature."""
    device, coordinator, product = _context(hass)
    entity = _climate(hass, device, coordinator, product)

    with patch.object(climate.TuyaBLEClimate, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 5, TuyaBLEDataPointType.DT_VALUE, 215)
        add_dp(device, 4, TuyaBLEDataPointType.DT_VALUE, 200)
        add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 0)
        coordinator.async_set_updated_data({})

    assert entity.current_temperature == 21.5
    assert entity.target_temperature == 20.0
    assert entity.hvac_mode is HVACMode.AUTO


async def test_climate_action_follows_the_work_state(hass: HomeAssistant) -> None:
    """DP 3 opened means heating and closed means idle."""
    device, coordinator, product = _context(hass)
    entity = _climate(hass, device, coordinator, product)

    with patch.object(climate.TuyaBLEClimate, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 0)
        add_dp(device, 3, TuyaBLEDataPointType.DT_ENUM, 1)
        coordinator.async_set_updated_data({})
    heating_action = entity.hvac_action
    assert heating_action is HVACAction.HEATING

    with patch.object(climate.TuyaBLEClimate, "async_write_ha_state"):
        add_dp(device, 3, TuyaBLEDataPointType.DT_ENUM, 0)
        coordinator.async_set_updated_data({})
    idle_action = entity.hvac_action
    assert idle_action is HVACAction.IDLE


async def test_climate_set_temperature_writes_the_scaled_value(
    hass: HomeAssistant,
) -> None:
    """A 22.5 °C target is written to DP 4 as the raw value 225."""
    device, coordinator, product = _context(hass)
    entity = _climate(hass, device, coordinator, product)

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        await entity.async_set_temperature(temperature=22.5)
        await hass.async_block_till_done()
    send.assert_awaited_once_with([4])

    datapoint = device.datapoints[4]
    assert datapoint is not None
    assert datapoint.value == 225


async def test_switch_write_toggles_child_lock(hass: HomeAssistant) -> None:
    """Turning child lock on writes DP 7."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in switch.get_mapping_by_device(device) if item.dp_id == 7
    )
    entity = switch.TuyaBLESwitch(hass, coordinator, device, product, mapping)
    entity.hass = hass

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.turn_on()
        await hass.async_block_till_done()
    send.assert_awaited_once_with([7])

    datapoint = device.datapoints[7]
    assert datapoint is not None
    assert datapoint.value is True


async def test_number_write_scales_the_limit(hass: HomeAssistant) -> None:
    """A 25 °C upper limit is written to DP 9 as the raw value 250."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in number.get_mapping_by_device(device) if item.dp_id == 9
    )
    entity = number.TuyaBLENumber(hass, coordinator, device, product, mapping)
    entity.hass = hass

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        await entity.async_set_native_value(25)
        await hass.async_block_till_done()
    send.assert_awaited_once_with([9])

    datapoint = device.datapoints[9]
    assert datapoint is not None
    assert datapoint.value == 250


async def test_battery_sensor_follows_reports(hass: HomeAssistant) -> None:
    """The battery sensor shows the reported percentage."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == 6
    )
    entity = sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)

    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 6, TuyaBLEDataPointType.DT_VALUE, 87)
        coordinator.async_set_updated_data({})

    assert entity.native_value == 87
