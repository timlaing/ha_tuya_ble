"""BTH08 descriptor, probe presence, alarms and countdown behavior."""

# pylint: disable=protected-access

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock, patch

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.number import NumberDeviceClass
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant

from custom_components.tuya_ble.binary_sensor import (
    TuyaBLEBinarySensor,
)
from custom_components.tuya_ble.binary_sensor import (
    get_mapping_by_device as binary_sensor_mappings,
)
from custom_components.tuya_ble.button import (
    TuyaBLEButton,
)
from custom_components.tuya_ble.button import (
    get_mapping_by_device as button_mappings,
)
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import (
    get_mapped_dp_ids,
    get_registry,
)
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.number import TuyaBLENumber
from custom_components.tuya_ble.number import (
    get_mapping_by_device as number_mappings,
)
from custom_components.tuya_ble.select import (
    get_mapping_by_device as select_mappings,
)
from custom_components.tuya_ble.sensor import TuyaBLESensor
from custom_components.tuya_ble.sensor import (
    get_mapping_by_device as sensor_mappings,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, build_context, connect, make_credentials

CATEGORY = "swtz"
PRODUCT_ID = "o3nnpkat"


def _device(hass: HomeAssistant) -> tuple[TuyaBLEDevice, TuyaBLECoordinator]:
    """Build a BTH08 device/coordinator pair."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category=CATEGORY, product_id=PRODUCT_ID)
    )
    return device, coordinator


def test_bth08_descriptor_scope() -> None:
    """The mapped BTH08 datapoint set."""
    assert get_mapped_dp_ids(CATEGORY, PRODUCT_ID) == frozenset({
        1,
        2,
        3,
        4,
        5,
        10,
        11,
        12,
        13,
        14,
        17,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
        29,
        36,
        37,
        40,
        41,
        44,
    })
    descriptors = get_registry().products[(CATEGORY, PRODUCT_ID)]
    assert len(descriptors.get("sensor")) == 8
    assert len(descriptors.get("number")) == 12
    assert len(descriptors.get("binary_sensor")) == 12
    assert len(descriptors.get("select")) == 1
    assert len(descriptors.get("button")) == 1


async def test_bth08_probe_availability_follows_presence_bitmap(
    hass: HomeAssistant,
) -> None:
    """DP16 bits decide availability; temperatures bridge before DP16."""
    device, coordinator = _device(hass)
    await connect(coordinator)
    mappings = {m.dp_id: m for m in sensor_mappings(device)}
    probe1 = TuyaBLESensor(
        hass, coordinator, device, get_device_product_info(device), mappings[2]
    )
    probe1.hass = hass
    probe2 = TuyaBLESensor(
        hass, coordinator, device, get_device_product_info(device), mappings[3]
    )
    probe2.hass = hass

    # Before DP16 reports, a temperature report makes the probe available.
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 250)
    assert probe1.available is True
    assert probe2.available is False

    # A malformed presence payload makes every probe unavailable.
    add_dp(device, 16, TuyaBLEDataPointType.DT_VALUE, 1)
    assert probe1.available is False
    add_dp(device, 16, TuyaBLEDataPointType.DT_RAW, b"\x01\x02")
    assert probe1.available is False
    assert probe2.available is False

    # Bit 1 set only: probe 2 is present, probe 1 is not.
    add_dp(device, 16, TuyaBLEDataPointType.DT_RAW, b"\x02")
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 260)
    assert probe1.available is False
    assert probe2.available is True


async def test_bth08_numbers_unknown_until_reported(hass: HomeAssistant) -> None:
    """Targets and countdowns report unknown, then scaled/raw values."""
    device, coordinator = _device(hass)
    mappings = {m.dp_id: m for m in number_mappings(device)}
    target = TuyaBLENumber(
        hass, coordinator, device, get_device_product_info(device), mappings[10]
    )
    countdown = TuyaBLENumber(
        hass, coordinator, device, get_device_product_info(device), mappings[24]
    )

    assert target.native_value is None
    assert countdown.native_value is None
    assert mappings[10].description.native_min_value == -30
    assert mappings[24].description.device_class == NumberDeviceClass.DURATION

    add_dp(device, 10, TuyaBLEDataPointType.DT_VALUE, 750)
    add_dp(device, 24, TuyaBLEDataPointType.DT_VALUE, 90)
    assert target.native_value == 75.0
    assert countdown.native_value == 90


async def test_bth08_countdown_suppresses_unchanged_reports(
    hass: HomeAssistant,
) -> None:
    """Unchanged countdown reports do not republish HA state."""
    device, coordinator = _device(hass)
    await connect(coordinator)
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 250)
    add_dp(device, 24, TuyaBLEDataPointType.DT_VALUE, 90)
    mapping = {m.dp_id: m for m in number_mappings(device)}[24]
    entity = TuyaBLENumber(
        hass, coordinator, device, get_device_product_info(device), mapping
    )
    entity.hass = hass

    with patch.object(entity, "async_write_ha_state") as write_state:
        entity._handle_coordinator_update()
        entity._handle_coordinator_update()
        assert write_state.call_count == 1
        add_dp(device, 24, TuyaBLEDataPointType.DT_VALUE, 89)
        entity._handle_coordinator_update()
        assert write_state.call_count == 2


async def test_bth08_alarm_sensors_follow_bitmap_bits(hass: HomeAssistant) -> None:
    """Alarm sensors are unknown until reported, then follow their bit."""
    device, coordinator = _device(hass)
    mappings = {(m.dp_id, m.description.key): m for m in binary_sensor_mappings(device)}
    probe1 = TuyaBLEBinarySensor(
        hass,
        coordinator,
        device,
        get_device_product_info(device),
        mappings[(22, "probe_1_countdown_alarm")],
    )
    probe1.hass = hass
    probe2 = TuyaBLEBinarySensor(
        hass,
        coordinator,
        device,
        get_device_product_info(device),
        mappings[(22, "probe_2_countdown_alarm")],
    )
    probe2.hass = hass
    assert probe1.entity_description.device_class == BinarySensorDeviceClass.PROBLEM
    await probe1.async_added_to_hass()
    await probe2.async_added_to_hass()
    cast(Any, probe1).async_write_ha_state = Mock()
    cast(Any, probe2).async_write_ha_state = Mock()

    # Unknown until DP22 is reported in this session.
    probe1._handle_coordinator_update()
    assert probe1.is_on is None

    add_dp(device, 22, TuyaBLEDataPointType.DT_BITMAP, b"\x01")
    alarm_dp = device.datapoints[22]
    assert alarm_dp is not None
    coordinator._async_handle_update([alarm_dp])
    assert probe1.is_on is True
    assert probe2.is_on is False

    # An integer payload is read by bit; other payloads read as off.
    add_dp(device, 22, TuyaBLEDataPointType.DT_VALUE, 2)
    alarm_dp = device.datapoints[22]
    assert alarm_dp is not None
    coordinator._async_handle_update([alarm_dp])
    assert probe1.is_on is False
    assert probe2.is_on is True

    add_dp(device, 22, TuyaBLEDataPointType.DT_ENUM, "alarm")
    alarm_dp = device.datapoints[22]
    assert alarm_dp is not None
    coordinator._async_handle_update([alarm_dp])
    assert probe1.is_on is False
    assert probe2.is_on is False

    # A later report without DP22 keeps the last alarm state.
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 250)
    temp_dp = device.datapoints[2]
    assert temp_dp is not None
    coordinator._async_handle_update([temp_dp])
    assert probe1.is_on is False

    # After a disconnect the alarm is unknown again until re-reported; the
    # disconnect itself notifies listeners, no manual handler call is needed.
    coordinator._async_handle_disconnect()
    assert probe1.is_on is None
    if coordinator._unsub_disconnect is not None:
        coordinator._unsub_disconnect()
        coordinator._unsub_disconnect = None


async def test_bth08_silence_button_writes_false(hass: HomeAssistant) -> None:
    """The silence button writes DP44 false without toggling."""
    device, coordinator = _device(hass)
    mapping = button_mappings(device)[0]
    assert mapping.dp_id == 44
    assert mapping.press_value is False
    assert mapping.description.key == "silence_alarm"

    entity = TuyaBLEButton(
        hass, coordinator, device, get_device_product_info(device), mapping
    )
    await entity.async_press()

    assert cast(Any, device).sent == [[44]]
    datapoint = device.datapoints[44]
    assert datapoint is not None
    assert datapoint.value is False


async def test_bth08_temperature_unit_select(hass: HomeAssistant) -> None:
    """DP17 is the disabled-by-default temperature unit select."""
    device, _coordinator = _device(hass)
    mappings = select_mappings(device)
    assert [(m.dp_id, m.description.options) for m in mappings] == [(17, ["°C", "°F"])]
    assert mappings[0].description.entity_registry_enabled_default is False


async def test_bth08_probe_unit_retained_at_report(hass: HomeAssistant) -> None:
    """A DP17-only report does not relabel a cached probe reading.

    A reading taken while DP17 reports °C keeps °C until the probe itself
    reports again; that next report follows the unit then in effect. All
    six probe mappings opt into retaining the unit at report time.
    """
    device, coordinator = _device(hass)
    await connect(coordinator)
    mappings = {m.dp_id: m for m in sensor_mappings(device)}
    assert all(mappings[dp_id].retain_unit_at_report for dp_id in (2, 3, 4, 5, 28, 29))
    probe = TuyaBLESensor(
        hass, coordinator, device, get_device_product_info(device), mappings[2]
    )
    probe.hass = hass
    await probe.async_added_to_hass()
    cast(Any, probe).async_write_ha_state = Mock()

    # A probe report before DP17 has ever reported is not locked to the
    # declared fallback unit: the first DP17 report applies to it.
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 200)
    coordinator.async_set_updated_data({})
    assert probe.native_value == 20.0
    assert probe.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    add_dp(device, 17, TuyaBLEDataPointType.DT_ENUM, 1)
    coordinator.async_set_updated_data({})
    assert probe.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT

    # Before a locked report the live DP17 unit applies to the cached value.
    coordinator.async_set_updated_data({})
    assert probe.native_value == 20.0
    assert probe.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT

    # A probe report while DP17 reports °C is taken in °C.
    add_dp(device, 17, TuyaBLEDataPointType.DT_ENUM, 0)
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 250)
    coordinator.async_set_updated_data({})
    assert probe.native_value == 25.0
    assert probe.native_unit_of_measurement == UnitOfTemperature.CELSIUS

    # A DP17-only report to °F must not relabel the cached °C reading.
    add_dp(device, 17, TuyaBLEDataPointType.DT_ENUM, 1)
    coordinator.async_set_updated_data({})
    assert probe.native_value == 25.0
    assert probe.native_unit_of_measurement == UnitOfTemperature.CELSIUS

    # The next probe report follows the unit now in effect.
    add_dp(device, 2, TuyaBLEDataPointType.DT_VALUE, 770)
    coordinator.async_set_updated_data({})
    assert probe.native_value == 77.0
    assert probe.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT


async def test_bth08_number_ignores_locally_created_datapoint(
    hass: HomeAssistant,
) -> None:
    """A locally created target/countdown stays unknown until a device report.

    ``get_or_create`` mirrors the setters: it creates the datapoint with the
    written value and report_revision zero. That value must not surface
    until the device itself reports the datapoint.
    """
    device, coordinator = _device(hass)
    mappings = {m.dp_id: m for m in number_mappings(device)}
    target = TuyaBLENumber(
        hass, coordinator, device, get_device_product_info(device), mappings[10]
    )
    countdown = TuyaBLENumber(
        hass, coordinator, device, get_device_product_info(device), mappings[24]
    )
    for dp_id in (10, 24):
        created = device.datapoints.get_or_create(
            dp_id, TuyaBLEDataPointType.DT_VALUE, 750
        )
        assert created.report_revision == 0
    assert target.native_value is None
    assert countdown.native_value is None

    add_dp(device, 10, TuyaBLEDataPointType.DT_VALUE, 750)
    add_dp(device, 24, TuyaBLEDataPointType.DT_VALUE, 90)
    assert target.native_value == 75.0
    assert countdown.native_value == 90
