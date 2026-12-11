"""Descriptor for the Tuya clone temperature/humidity sensor (``wsdcg``/``ccqhvfjx``).

DP IDs and scale come from the reporter's BLE debug logs in issue #282. BLE
I/O is stubbed; datapoints arrive through the public ``update_from_device``
path.
"""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import climate, sensor, switch
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import (
    TuyaBLEProductInfo,
    get_device_product_info,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, make_credentials, make_device

PRODUCT_ID = "ccqhvfjx"
DEVICE_NAME = "Temperature Humidity Sensor"


def _context(
    hass: HomeAssistant,
) -> tuple[
    TuyaBLEDevice,
    TuyaBLECoordinator,
    TuyaBLEProductInfo,
    list[sensor.TuyaBLESensor],
]:
    """Build a real device and every descriptor sensor for the product."""
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="wsdcg", product_id=PRODUCT_ID)
    )
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    entities = [
        sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)
        for mapping in sensor.get_mapping_by_device(device)
    ]
    return device, coordinator, product, entities


async def _push(
    coordinator: TuyaBLECoordinator,
    entities: list[sensor.TuyaBLESensor],
    device: TuyaBLEDevice,
    updates: list[tuple[int, TuyaBLEDataPointType, int]],
) -> None:
    """Deliver datapoint updates and let each sensor re-read them."""
    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        for entity in entities:
            await entity.async_added_to_hass()
        for dp_id, dp_type, value in updates:
            add_dp(device, dp_id, dp_type, value)
        coordinator.async_set_updated_data({})


def test_registry_metadata_and_mapped_dps() -> None:
    """Only the three evidenced data points are mapped."""
    descriptor = get_registry().get("wsdcg", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == DEVICE_NAME
    assert descriptor.model_name == PRODUCT_ID
    assert get_mapped_dp_ids("wsdcg", PRODUCT_ID) == {1, 2, 4}


def test_only_sensor_platform_has_mappings(hass: HomeAssistant) -> None:
    """The product never inherits another wsdcg layout."""
    device, _, _, _ = _context(hass)
    assert climate.get_mapping_by_device(device) == []
    assert switch.get_mapping_by_device(device) == []


@pytest.mark.parametrize(
    ("raw", "expected"), [(176, 17.6), (235, 23.5), (-55, -5.5), (0, 0.0)]
)
async def test_sensor_readings_are_scaled(
    hass: HomeAssistant, raw: int, expected: float
) -> None:
    """DP 1 is tenths of a degree; DP 2 and DP 4 are whole percentages."""
    device, coordinator, _, entities = _context(hass)
    temperature, humidity, battery = entities
    assert temperature.device_class == SensorDeviceClass.TEMPERATURE
    assert temperature.state_class == SensorStateClass.MEASUREMENT
    assert humidity.device_class == SensorDeviceClass.HUMIDITY
    assert battery.device_class == SensorDeviceClass.BATTERY
    assert battery.entity_category == EntityCategory.DIAGNOSTIC
    await _push(
        coordinator,
        entities,
        device,
        [
            (1, TuyaBLEDataPointType.DT_VALUE, raw),
            (2, TuyaBLEDataPointType.DT_VALUE, 48),
            (4, TuyaBLEDataPointType.DT_VALUE, 87),
        ],
    )
    assert temperature.native_value == expected
    assert temperature.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert humidity.native_value == 48
    assert battery.native_value == 87
