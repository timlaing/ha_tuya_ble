"""Regression tests for the Tisou 4-probe thermometer descriptor (issue #243)."""

# cspell:ignore Tisou KXDBLBQ uitkrhyc
# pylint: disable=protected-access

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.number import NumberDeviceClass, NumberMode
from homeassistant.components.number.const import (
    ATTR_VALUE,
    SERVICE_SET_VALUE,
)
from homeassistant.components.number.const import (
    DOMAIN as NUMBER_DOMAIN,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    ATTR_ENTITY_ID,
    PERCENTAGE,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import setup_test_component_platform

from custom_components.tuya_ble import number, select, sensor
from custom_components.tuya_ble.const import DOMAIN
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType
from tests.conftest import (
    EntityDevice,
    add_dp,
    connect,
    make_credentials,
    make_status_device,
)

_PRODUCT_ID = "uitkrhyc"
_ALL_DPS = frozenset({1, 2, 3, 4, 5, 10, 11, 12, 13, 14, 17, 24, 25, 26, 27})
_PROBES = {2: "probe_1_temperature", 3: "probe_2_temperature"}
_PLATFORMS = {"number": number, "select": select, "sensor": sensor}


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
    entry = SimpleNamespace(entry_id="entry243")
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
    """The registry loads a swtz product without adding category defaults."""
    descriptor = get_registry().get("swtz", _PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.category == "swtz"
    assert descriptor.product_id == _PRODUCT_ID
    assert descriptor.device_name == "Tisou KXDBLBQ-02 Wireless Meat Thermometer"
    assert descriptor.model_name == _PRODUCT_ID
    assert descriptor.manufacturer == "Tisou"
    assert get_mapped_dp_ids("swtz", _PRODUCT_ID) == _ALL_DPS
    assert "swtz" not in get_registry().category_defaults
    product = get_device_product_info(_device())
    assert product.name == "Tisou KXDBLBQ-02 Wireless Meat Thermometer"


def test_other_swtz_thermometers_are_unchanged(hass: HomeAssistant) -> None:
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
        assert not number.get_mapping_by_device(device)
        assert not select.get_mapping_by_device(device)
        probes = sensor.get_mapping_by_device(device)[1:]
        assert all(mapping.coefficient == pytest.approx(10.0) for mapping in probes)


def test_sensor_mappings_match_the_issue_schema() -> None:
    """Whole-degree probes, battery and the three battery states are mapped."""
    mappings = sensor.get_mapping_by_device(_device())
    assert [mapping.dp_id for mapping in mappings] == [1, 2, 3, 4, 5, 14]
    battery = mappings[0]
    assert battery.description.key == "battery"
    assert battery.description.device_class is SensorDeviceClass.BATTERY
    assert battery.description.entity_category is EntityCategory.DIAGNOSTIC
    assert battery.description.native_unit_of_measurement == PERCENTAGE
    assert battery.description.state_class is SensorStateClass.MEASUREMENT
    for dp_id, mapping in zip((2, 3, 4, 5), mappings[1:5], strict=True):
        assert mapping.description.key == _PROBES.get(
            dp_id, f"probe_{dp_id - 1}_temperature"
        )
        assert mapping.coefficient == pytest.approx(1.0)
        assert mapping.description.device_class is SensorDeviceClass.TEMPERATURE
        assert mapping.description.state_class is SensorStateClass.MEASUREMENT
        assert (
            mapping.description.native_unit_of_measurement == UnitOfTemperature.CELSIUS
        )
        assert mapping.handler_options.get("unit_dp_id") == 17
    battery_state = mappings[5]
    assert battery_state.description.key == "battery_state"
    assert battery_state.description.device_class is SensorDeviceClass.ENUM
    assert battery_state.description.entity_category is EntityCategory.DIAGNOSTIC
    assert battery_state.description.options == ["idle", "charging", "low_battery"]


async def test_sensor_reads_are_whole_degrees(hass: HomeAssistant) -> None:
    """Reported integer degrees are not divided by ten on this model."""
    device, coordinator, entities = await _entities(hass, "sensor")
    for dp_id, raw in zip((2, 3, 4, 5), (22, 0, 175, 500), strict=True):
        add_dp(device, dp_id, TuyaBLEDataPointType.DT_VALUE, raw)
    add_dp(device, 1, TuyaBLEDataPointType.DT_VALUE, 75)
    add_dp(device, 14, TuyaBLEDataPointType.DT_ENUM, 1)
    coordinator.async_set_updated_data({})
    assert [_by_dp(entities, dp_id).native_value for dp_id in (2, 3, 4, 5)] == [
        22,
        0,
        175,
        500,
    ]
    assert _by_dp(entities, 1).native_value == 75
    assert _by_dp(entities, 14).native_value == "charging"


@pytest.mark.parametrize(
    ("unit_code", "unit"),
    [(0, UnitOfTemperature.CELSIUS), (1, UnitOfTemperature.FAHRENHEIT)],
)
async def test_probes_follow_reported_unit(
    hass: HomeAssistant, unit_code: int, unit: str
) -> None:
    """A reported DP17 code relabels all four probe readings."""
    device, coordinator, entities = await _entities(hass, "sensor")
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 72)
    add_dp(device, 17, TuyaBLEDataPointType.DT_ENUM, unit_code)
    coordinator.async_set_updated_data({})
    assert _by_dp(entities, 2).native_value == 72
    assert _by_dp(entities, 2).native_unit_of_measurement == unit


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0, "idle"), (1, "charging"), (2, "low_battery"), (3, None)],
)
async def test_battery_state_enum_codes(
    hass: HomeAssistant, raw: int, expected: str | None
) -> None:
    """Only the three cloud enum indices produce a valid battery state."""
    device, coordinator, entities = await _entities(hass, "sensor")
    add_dp(device, 14, TuyaBLEDataPointType.DT_ENUM, raw)
    coordinator.async_set_updated_data({})
    assert _by_dp(entities, 14).native_value == expected


def test_number_mappings_use_reported_ranges() -> None:
    """Four targets and four countdowns carry the issue's units and limits."""
    mapping_by_dp = {
        mapping.dp_id: mapping for mapping in number.get_mapping_by_device(_device())
    }
    assert set(mapping_by_dp) == {10, 11, 12, 13, 24, 25, 26, 27}
    for dp_id in (10, 11, 12, 13):
        mapping = mapping_by_dp[dp_id]
        index = dp_id - 9
        assert mapping.description.name == f"Probe {index} target temperature"
        assert mapping.description.device_class is NumberDeviceClass.TEMPERATURE
        assert (
            mapping.description.native_unit_of_measurement == UnitOfTemperature.CELSIUS
        )
        assert mapping.mode is NumberMode.BOX
    for dp_id in (24, 25, 26, 27):
        mapping = mapping_by_dp[dp_id]
        index = dp_id - 23
        assert mapping.description.name == f"Countdown {index}"
        assert mapping.description.native_unit_of_measurement == UnitOfTime.MINUTES
        assert mapping.description.device_class is None
        assert mapping.mode is NumberMode.BOX
    for mapping in mapping_by_dp.values():
        assert (
            mapping.description.native_min_value,
            mapping.description.native_max_value,
        ) == (
            0,
            500 if mapping.dp_id < 20 else 1440,
        )
        assert mapping.description.native_step == 1
        assert mapping.coefficient == pytest.approx(1.0)


async def test_number_writes_send_raw_value_datapoints(hass: HomeAssistant) -> None:
    """Targets and countdowns write whole VALUE datapoints with no scaling."""
    device, _coordinator, entities = await _entities(hass, "number")
    for dp_id, value in ((10, 65), (12, 500), (24, 90), (27, 1440)):
        _by_dp(entities, dp_id).set_native_value(value)
        await hass.async_block_till_done()
        datapoint = device.datapoints[dp_id]
        assert datapoint is not None
        assert datapoint.dp_type is TuyaBLEDataPointType.DT_VALUE
        assert datapoint.value == value
        assert [dp_id] in device.sent


async def test_out_of_range_number_values_are_rejected(hass: HomeAssistant) -> None:
    """The HA number service enforces the schema range before writing."""
    device = _device()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    entities = [
        number.TuyaBLENumber(hass, coordinator, device, product, mapping)
        for mapping in number.get_mapping_by_device(device)
    ]
    for entity in entities:
        entity.hass = hass
    setup_test_component_platform(hass, NUMBER_DOMAIN, entities)
    with (
        patch.object(device, "update", new_callable=AsyncMock),
        patch.object(device, "send_datapoints", new_callable=AsyncMock),
    ):
        assert await async_setup_component(
            hass, NUMBER_DOMAIN, {NUMBER_DOMAIN: {"platform": "test"}}
        )
        await hass.async_block_till_done()
        await connect(coordinator)
        for index, value in ((0, 501), (4, 1441)):
            with pytest.raises(ServiceValidationError):
                await hass.services.async_call(
                    NUMBER_DOMAIN,
                    SERVICE_SET_VALUE,
                    {ATTR_ENTITY_ID: entities[index].entity_id, ATTR_VALUE: value},
                    blocking=True,
                )
    assert not device.sent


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
