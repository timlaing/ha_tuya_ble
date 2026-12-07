"""Regression tests for the GRILLMEISTER GTGT 2.4 A1 thermometer (issue #240)."""

# cspell:ignore GRILLMEISTER GTGT hquo4gah
# pylint: disable=protected-access

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from homeassistant.components.number import NumberDeviceClass, NumberMode
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import number, select, sensor, switch
from custom_components.tuya_ble.const import DOMAIN
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType
from tests.conftest import (
    EntityDevice,
    add_dp,
    make_credentials,
    make_status_device,
)

_PRODUCT_ID = "hquo4gah"
_ALL_DPS = frozenset({1, 2, 3, 10, 11, 17, 44})
_PROBES = {2: "probe_1_temperature", 3: "probe_2_temperature"}
_PLATFORMS = {"number": number, "select": select, "sensor": sensor, "switch": switch}


def _device() -> EntityDevice:
    device = make_status_device(device_cls=EntityDevice)
    device.initialize_with_credentials(
        make_credentials(category="swtz", product_id=_PRODUCT_ID)
    )
    return device


async def _entities(
    hass: HomeAssistant, platform: str
) -> tuple[EntityDevice, TuyaBLECoordinator, list[Any]]:
    """Set up a platform through its public entry point with BLE I/O stubbed."""
    device = _device()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    entry = SimpleNamespace(entry_id="entry240")
    hass.data[DOMAIN] = {
        entry.entry_id: SimpleNamespace(
            device=device, coordinator=coordinator, product=product
        )
    }
    add_entities = MagicMock()
    await _PLATFORMS[platform].async_setup_entry(hass, entry, add_entities)
    entities: list[Any] = add_entities.call_args.args[0]
    for entity in entities:
        entity.hass = hass
        entity.async_write_ha_state = MagicMock()
        await entity.async_added_to_hass()
    return device, coordinator, entities


def _by_dp(entities: list[Any], dp_id: int) -> Any:
    matches = [entity for entity in entities if entity._mapping.dp_id == dp_id]
    assert len(matches) == 1
    return matches[0]


def test_descriptor_uses_the_reported_product_and_dp_set() -> None:
    """The registry loads the product with only the DPs from the issue schema."""
    descriptor = get_registry().get("swtz", _PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.category == "swtz"
    assert descriptor.product_id == _PRODUCT_ID
    assert descriptor.device_name == "GRILLMEISTER BT Grill Thermometer"
    assert descriptor.model_name == "GTGT 2.4 A1"
    assert descriptor.manufacturer == "GRILLMEISTER"
    assert get_mapped_dp_ids("swtz", _PRODUCT_ID) == _ALL_DPS
    assert "swtz" not in get_registry().category_defaults
    product = get_device_product_info(_device())
    assert product.name == "GRILLMEISTER BT Grill Thermometer"


def test_other_swtz_thermometers_are_unchanged() -> None:
    """Adding this product does not alter the existing swtz descriptors."""
    for product_id, probe_dps in (
        ("iv13iqhf", {2, 3}),
        ("o3nnpkat", {2, 3, 4, 5, 28, 29}),
    ):
        device = make_status_device(device_cls=EntityDevice)
        device.initialize_with_credentials(
            make_credentials(category="swtz", product_id=product_id)
        )
        assert get_mapped_dp_ids("swtz", product_id) == {1, *probe_dps}
        probes = sensor.get_mapping_by_device(device)[1:]
        assert all(mapping.coefficient == pytest.approx(10.0) for mapping in probes)


def test_sensor_mappings_match_the_issue_schema() -> None:
    """Battery and both probes are whole-degree readings that follow DP17."""
    mappings = sensor.get_mapping_by_device(_device())
    assert [mapping.dp_id for mapping in mappings] == [1, 2, 3]
    battery, *probes = mappings
    assert battery.description.key == "battery"
    assert battery.description.device_class is SensorDeviceClass.BATTERY
    assert battery.description.entity_category is EntityCategory.DIAGNOSTIC
    assert battery.description.native_unit_of_measurement == PERCENTAGE
    assert battery.description.state_class is SensorStateClass.MEASUREMENT
    for dp_id, mapping in zip(_PROBES, probes, strict=True):
        assert mapping.dp_id == dp_id
        assert mapping.description.key == _PROBES[dp_id]
        assert mapping.coefficient == pytest.approx(1.0)
        assert mapping.description.device_class is SensorDeviceClass.TEMPERATURE
        assert mapping.description.state_class is SensorStateClass.MEASUREMENT
        assert (
            mapping.description.native_unit_of_measurement == UnitOfTemperature.CELSIUS
        )
        assert mapping.handler_options.get("unit_dp_id") == 17


async def test_sensor_reads_are_whole_degrees_and_follow_the_unit(
    hass: HomeAssistant,
) -> None:
    """Reported integer degrees are not divided, and DP17 relabels them."""
    device, coordinator, entities = await _entities(hass, "sensor")
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 72)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, -30)
    add_dp(device, 1, TuyaBLEDataPointType.DT_VALUE, 80)
    coordinator.async_set_updated_data({})
    assert _by_dp(entities, 2).native_value == 72
    assert _by_dp(entities, 3).native_value == -30
    assert _by_dp(entities, 1).native_value == 80
    assert _by_dp(entities, 2).native_unit_of_measurement == UnitOfTemperature.CELSIUS
    add_dp(device, 17, TuyaBLEDataPointType.DT_ENUM, 1)
    coordinator.async_set_updated_data({})
    assert (
        _by_dp(entities, 2).native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
    )


def test_number_mappings_use_reported_ranges() -> None:
    """Both probe targets carry the issue's unit and limits."""
    mapping_by_dp = {
        mapping.dp_id: mapping for mapping in number.get_mapping_by_device(_device())
    }
    assert set(mapping_by_dp) == {10, 11}
    for dp_id, mapping in mapping_by_dp.items():
        index = dp_id - 9
        assert mapping.description.name == f"Probe {index} target temperature"
        assert mapping.description.device_class is NumberDeviceClass.TEMPERATURE
        assert (
            mapping.description.native_unit_of_measurement == UnitOfTemperature.CELSIUS
        )
        assert mapping.description.native_min_value == -30
        assert mapping.description.native_max_value == 300
        assert mapping.description.native_step == 1
        assert mapping.mode is NumberMode.BOX
        assert mapping.coefficient == pytest.approx(1.0)


async def test_number_writes_send_raw_value_datapoints(hass: HomeAssistant) -> None:
    """Targets write whole VALUE datapoints, including negative values."""
    device, _coordinator, entities = await _entities(hass, "number")
    for dp_id, value in ((10, -10), (11, 300)):
        _by_dp(entities, dp_id).set_native_value(value)
        await hass.async_block_till_done()
        datapoint = device.datapoints[dp_id]
        assert datapoint is not None
        assert datapoint.dp_type is TuyaBLEDataPointType.DT_VALUE
        assert datapoint.value == value
        assert [dp_id] in device.sent


async def test_temperature_unit_select_writes_enum_index(hass: HomeAssistant) -> None:
    """DP17 reports c/f and writes the cloud enum index, ignoring unknowns."""
    device, _coordinator, entities = await _entities(hass, "select")
    (entity,) = entities
    assert entity._mapping.dp_id == 17
    assert entity.entity_description.key == "temperature_unit"
    assert entity.options == ["c", "f"]
    assert entity.entity_category is EntityCategory.CONFIG
    add_dp(device, 17, TuyaBLEDataPointType.DT_ENUM, 1)
    assert entity.current_option == "f"
    entity.select_option("c")
    await hass.async_block_till_done()
    datapoint = device.datapoints[17]
    assert datapoint is not None
    assert datapoint.dp_type is TuyaBLEDataPointType.DT_ENUM
    assert datapoint.value == 0
    assert [17] in device.sent
    entity.select_option("k")
    await hass.async_block_till_done()
    assert datapoint.value == 0


async def test_alarm_switch_writes_boolean_datapoint(hass: HomeAssistant) -> None:
    """DP44 is a boolean function-only alarm control."""
    device, _coordinator, entities = await _entities(hass, "switch")
    (entity,) = entities
    assert entity._mapping.dp_id == 44
    assert entity.entity_description.name == "Alarm"
    await entity.async_turn_on()
    await hass.async_block_till_done()
    datapoint = device.datapoints[44]
    assert datapoint is not None
    assert datapoint.dp_type is TuyaBLEDataPointType.DT_BOOL
    assert datapoint.value is True
    assert [44] in device.sent
    await entity.async_turn_off()
    await hass.async_block_till_done()
    assert datapoint.value is False
    assert device.sent == [[44], [44]]
