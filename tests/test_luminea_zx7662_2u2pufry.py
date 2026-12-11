# cspell:ignore pufry
"""The Luminea ZX-7662 (TH05) temperature/humidity sensor, product 2u2pufry.

The descriptor is built from the cloud schema in the device diagnostics:
DP 1 is tenths of a degree, DPs 2 and 4 are whole percentages, and DP 9 is
the c/f unit enum. BLE I/O is stubbed; reports arrive through the public
``update_from_device`` path.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import number, select, sensor
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import (
    TuyaBLEProductInfo,
    get_device_product_info,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, make_credentials, make_device

PRODUCT_ID = "2u2pufry"
DEVICE_ID = "device123"


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Build a real device and coordinator using the shipped descriptor."""
    device = _device()
    return device, TuyaBLECoordinator(hass, device), get_device_product_info(device)


def _sensors(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, list[sensor.TuyaBLESensor]]:
    """Build every descriptor sensor for this product."""
    device, coordinator, product = _context(hass)
    entities = [
        sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)
        for mapping in sensor.get_mapping_by_device(device)
    ]
    return device, coordinator, entities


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


# --- Registry ---------------------------------------------------------------


def test_descriptor_metadata_and_mapped_dps() -> None:
    """Only the four schema-backed data points are mapped."""
    descriptor = get_registry().get("wsdcg", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "TH05 Temperature Humidity Sensor"
    assert descriptor.model_name == "ZX-7662"
    assert get_mapped_dp_ids("wsdcg", PRODUCT_ID) == frozenset({1, 2, 4, 9})
    assert set(descriptor.entities) == {"sensor", "select"}


def _device() -> TuyaBLEDevice:
    """Build a device with this product's credentials."""
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="wsdcg", product_id=PRODUCT_ID)
    )
    return device


def test_sensor_descriptor_fields() -> None:
    """Sensors use translated keys and the battery is diagnostic."""
    device = _device()
    mappings = sensor.get_mapping_by_device(device)
    assert [(m.dp_id, m.description.key) for m in mappings] == [
        (1, "temperature"),
        (2, "humidity"),
        (4, "battery"),
    ]
    temperature, humidity, battery = mappings
    assert temperature.description.device_class == SensorDeviceClass.TEMPERATURE
    assert (
        temperature.description.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    )
    assert temperature.description.state_class == SensorStateClass.MEASUREMENT
    assert temperature.coefficient == 10.0
    descriptor = get_registry().get("wsdcg", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.get("sensor")[0].extra["unit_dp_id"] == 9
    assert humidity.description.device_class == SensorDeviceClass.HUMIDITY
    assert humidity.description.native_unit_of_measurement == "%"
    assert humidity.coefficient == 1.0
    assert battery.description.device_class == SensorDeviceClass.BATTERY
    assert battery.description.entity_category == EntityCategory.DIAGNOSTIC
    assert battery.coefficient == 1.0


def test_no_calibration_numbers() -> None:
    """Live DPs 23/24 have no cloud schema, so no numbers are exposed."""
    assert number.get_mapping_by_device(_device()) == []


# --- Sensor reads and scaling ----------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(-99, -9.9), (600, 60.0), (211, 21.1), (0, 0.0)],
)
async def test_temperature_is_scaled_from_tenths(
    hass: HomeAssistant, raw: int, expected: float
) -> None:
    """DP 1 scale 1 covers -9.9 to 60.0 °C."""
    device, coordinator, entities = _sensors(hass)
    temperature = entities[0]
    await _push(
        coordinator,
        entities,
        device,
        [
            (1, TuyaBLEDataPointType.DT_VALUE, raw),
            (2, TuyaBLEDataPointType.DT_VALUE, 58),
            (4, TuyaBLEDataPointType.DT_VALUE, 100),
        ],
    )
    assert temperature.native_value == expected
    assert temperature.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert entities[1].native_value == 58
    assert entities[2].native_value == 100
    assert entities[2].entity_category == EntityCategory.DIAGNOSTIC
    assert temperature.unique_id == f"{DEVICE_ID}-temperature"
    assert entities[1].unique_id == f"{DEVICE_ID}-humidity"
    assert entities[2].unique_id == f"{DEVICE_ID}-battery"


@pytest.mark.parametrize(
    ("unit_value", "unit"),
    [(0, UnitOfTemperature.CELSIUS), (1, UnitOfTemperature.FAHRENHEIT)],
)
async def test_temperature_follows_reported_unit(
    hass: HomeAssistant, unit_value: int, unit: str
) -> None:
    """A reported DP 9 relabels the DP 1 reading without rescaling it."""
    device, coordinator, entities = _sensors(hass)
    temperature = entities[0]
    await _push(
        coordinator,
        entities,
        device,
        [
            (1, TuyaBLEDataPointType.DT_VALUE, 235),
            (9, TuyaBLEDataPointType.DT_ENUM, unit_value),
        ],
    )
    assert temperature.native_value == 23.5
    assert temperature.native_unit_of_measurement == unit


# --- Temperature unit select ------------------------------------------------


@pytest.mark.parametrize(("option", "value"), [("°C", 0), ("°F", 1)])
async def test_unit_select_writes_the_enum_index(
    hass: HomeAssistant, option: str, value: int
) -> None:
    """DP 9 is writable and stores the selected enum index."""
    device, coordinator, product = _context(hass)
    mappings = select.get_mapping_by_device(device)
    assert [m.dp_id for m in mappings] == [9]
    entity = select.TuyaBLESelect(hass, coordinator, device, product, mappings[0])
    entity.hass = hass
    assert entity.options == ["°C", "°F"]
    assert entity.entity_category == EntityCategory.CONFIG
    assert entity.entity_registry_enabled_default is False
    assert entity.unique_id == f"{DEVICE_ID}-temperature_unit"
    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.select_option(option)
        await hass.async_block_till_done()
        datapoint = device.datapoints[9]
        assert datapoint is not None
        assert datapoint.dp_type == TuyaBLEDataPointType.DT_ENUM
        assert datapoint.value == value
        send.assert_awaited_once_with([9])

        send.reset_mock()
        entity.select_option("K")
        await hass.async_block_till_done()
        send.assert_not_awaited()
    assert entity.current_option == option


async def test_unit_select_reads_reported_enum(hass: HomeAssistant) -> None:
    """An out-of-range enum index is shown raw rather than as a wrong unit."""
    device, coordinator, product = _context(hass)
    entity = select.TuyaBLESelect(
        hass, coordinator, device, product, select.get_mapping_by_device(device)[0]
    )
    assert entity.current_option is None
    add_dp(device, 9, TuyaBLEDataPointType.DT_ENUM, 1)
    assert entity.current_option == "°F"
    add_dp(device, 9, TuyaBLEDataPointType.DT_ENUM, 2)
    assert entity.current_option == "2"
