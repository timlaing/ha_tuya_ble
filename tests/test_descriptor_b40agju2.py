"""Smart Meat Thermometer (b40agju2) descriptor against captured datapoints."""

# cspell:ignore agju

from __future__ import annotations

from unittest.mock import patch

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
import pytest

from custom_components.tuya_ble import binary_sensor, button, number, select, sensor
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, build_context, connect, make_credentials

CATEGORY = "swtz"
PRODUCT_ID = "b40agju2"

VALUE = TuyaBLEDataPointType.DT_VALUE
# Live datapoints from the diagnostics capture: one probe, display set to °F.
CAPTURE = (
    (1, VALUE, 67),
    (2, VALUE, 776),
    (10, VALUE, 1005),
    (11, VALUE, 750),
    (12, VALUE, 750),
    (13, VALUE, 750),
    (16, TuyaBLEDataPointType.DT_RAW, b"\x01"),
    (17, TuyaBLEDataPointType.DT_ENUM, 1),
    (22, TuyaBLEDataPointType.DT_BITMAP, b"\x00"),
    (23, TuyaBLEDataPointType.DT_BITMAP, b"\x00"),
    (24, VALUE, 5357),
    (25, VALUE, 65369),
    (26, VALUE, 27146),
    (27, VALUE, 51024),
    (36, VALUE, 750),
    (37, VALUE, 750),
    (40, VALUE, 59174),
    (41, VALUE, 12786),
)


def _device(hass: HomeAssistant) -> tuple[TuyaBLEDevice, TuyaBLECoordinator]:
    """Build a device/coordinator pair for this product."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category=CATEGORY, product_id=PRODUCT_ID)
    )
    return device, coordinator


def _numbers(
    hass: HomeAssistant, device: TuyaBLEDevice, coordinator: TuyaBLECoordinator
) -> dict[int, number.TuyaBLENumber]:
    """Build every number entity, keyed by datapoint id."""
    product = get_device_product_info(device)
    return {
        mapping.dp_id: number.TuyaBLENumber(hass, coordinator, device, product, mapping)
        for mapping in number.get_mapping_by_device(device)
    }


def test_descriptor_matches_bth08_without_silence_button(hass: HomeAssistant) -> None:
    """The product shares the BTH08 datapoints except the DP44 command."""
    descriptor = get_registry().get(CATEGORY, PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "Smart Meat Thermometer"
    assert get_mapped_dp_ids(CATEGORY, PRODUCT_ID) == (
        get_mapped_dp_ids(CATEGORY, "o3nnpkat") - {44}
    )
    device, _ = _device(hass)
    assert len(sensor.get_mapping_by_device(device)) == 8
    assert len(number.get_mapping_by_device(device)) == 12
    assert len(binary_sensor.get_mapping_by_device(device)) == 12
    assert [m.dp_id for m in select.get_mapping_by_device(device)] == [17]
    assert not button.get_mapping_by_device(device)


async def test_captured_datapoints(hass: HomeAssistant) -> None:
    """The capture shows one probe at 77.6 °C and no valid countdown."""
    device, coordinator = _device(hass)
    await connect(coordinator)
    product = get_device_product_info(device)
    sensors = {
        mapping.dp_id: sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)
        for mapping in sensor.get_mapping_by_device(device)
    }
    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        for entity in sensors.values():
            entity.hass = hass
            await entity.async_added_to_hass()
        for dp_id, dp_type, value in CAPTURE:
            add_dp(device, dp_id, dp_type, value)
        coordinator.async_set_updated_data({})

    assert sensors[1].native_value == 67
    assert sensors[2].native_value == pytest.approx(77.6)
    assert sensors[2].native_unit_of_measurement == UnitOfTemperature.CELSIUS
    # Home Assistant converts the reading for a °F installation.
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert sensors[2].unit_of_measurement == UnitOfTemperature.FAHRENHEIT
    assert float(str(sensors[2].state)) == pytest.approx(171.7, abs=0.06)
    probes = {
        dp_id: entity.available
        for dp_id, entity in sensors.items()
        if entity.entity_description.device_class == SensorDeviceClass.TEMPERATURE
    }
    assert probes == {2: True, 3: False, 4: False, 5: False, 28: False, 29: False}

    numbers = _numbers(hass, device, coordinator)
    assert numbers[10].native_value == pytest.approx(100.5)
    for dp_id in (11, 12, 13, 36, 37):
        assert numbers[dp_id].native_value == pytest.approx(75.0)
    for dp_id in (24, 25, 26, 27, 40, 41):
        assert numbers[dp_id].native_value is None


@pytest.mark.parametrize(
    ("raw", "expected"), [(0, 0), (90, 90), (1440, 1440), (1441, None), (-1, None)]
)
async def test_countdown_range(
    hass: HomeAssistant, raw: int, expected: int | None
) -> None:
    """Only countdowns inside the schema range are shown."""
    device, coordinator = _device(hass)
    countdown = _numbers(hass, device, coordinator)[24]
    assert countdown.native_value is None
    add_dp(device, 24, VALUE, raw)
    assert countdown.native_value == expected


async def test_countdown_unknown_until_valid_device_report(
    hass: HomeAssistant,
) -> None:
    """A locally created or wrongly typed countdown is not a reading."""
    device, coordinator = _device(hass)
    countdown = _numbers(hass, device, coordinator)[24]
    device.datapoints.get_or_create(24, VALUE, 30)
    assert countdown.native_value is None
    add_dp(device, 24, TuyaBLEDataPointType.DT_RAW, b"\x1e")
    assert countdown.native_value is None
    add_dp(device, 24, VALUE, True)
    assert countdown.native_value is None
    add_dp(device, 24, VALUE, "30")
    assert countdown.native_value is None
