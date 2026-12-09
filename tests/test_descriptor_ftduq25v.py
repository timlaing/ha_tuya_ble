"""ESSentials Radiator Thermostat Round Bluetooth (``wkf`` / ``ftduq25v``).

The descriptor comes from the device owner's working custom YAML in issue
#267, checked against the reporter's cloud schema and live DP report. BLE I/O
is stubbed; reports arrive through the public ``update_from_device`` path.
"""

from __future__ import annotations

from struct import pack
from unittest.mock import AsyncMock, patch

from homeassistant.components.climate.const import HVACMode
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import climate, number, select, sensor, switch
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import (
    TuyaBLEProductInfo,
    get_device_product_info,
)
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPointType as DPType,
)
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDevice,
)
from tests.conftest import add_dp, build_context, make_credentials


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="wkf", product_id="ftduq25v")
    )
    return device, coordinator, get_device_product_info(device)


def _climate(
    hass: HomeAssistant,
    device: TuyaBLEDevice,
    coordinator: TuyaBLECoordinator,
    product: TuyaBLEProductInfo,
) -> climate.TuyaBLEClimate:
    (mapping,) = climate.get_mapping_by_device(device)
    entity = climate.TuyaBLEClimate(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity


def test_descriptor_metadata_and_mapped_dps() -> None:
    """The product resolves with its own name and only the evidenced DPs."""
    product = get_registry().get("wkf", "ftduq25v")
    assert product is not None
    assert product.device_name == "essentials Radiator Thermostat Round Bluetooth"
    assert product.model_name == "ESS-HK-TRV-6219"
    assert get_mapped_dp_ids("wkf", "ftduq25v") == {2, 8, 13, 16, 24, 32, 40, 101}
    # RAW/unknown owner-report data points must not gain a guessed entity.
    unmapped = {27, 31, 45, 46, *range(102, 116)}
    assert not unmapped & get_mapped_dp_ids("wkf", "ftduq25v")


async def test_mode_is_exposed_only_as_the_climate_mode(
    hass: HomeAssistant,
) -> None:
    """DP2 has a single owner: the climate mode, not a duplicate select."""
    device, _, _ = _context(hass)
    (mapping,) = climate.get_mapping_by_device(device)
    assert mapping.hvac_mode_dp_id == 2
    assert mapping.hvac_mode_dp_type == DPType.DT_ENUM
    assert mapping.hvac_modes == [HVACMode.AUTO, HVACMode.HEAT]
    assert mapping.hvac_mode_values == [0, 1]
    assert select.get_mapping_by_device(device) == []


@pytest.mark.parametrize(("mode", "value"), [(HVACMode.AUTO, 0), (HVACMode.HEAT, 1)])
@pytest.mark.parametrize("reported", [False, True])
async def test_mode_enum_writes(
    hass: HomeAssistant, reported: bool, mode: HVACMode, value: int
) -> None:
    """Modes write a one-byte ENUM both before and after the first report."""
    device, coordinator, product = _context(hass)
    entity = _climate(hass, device, coordinator, product)
    if reported:
        add_dp(device, 2, DPType.DT_ENUM, 3)
    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        await entity.async_set_hvac_mode(mode)
    send.assert_awaited_once_with([2])
    datapoint = device.datapoints[2]
    assert datapoint is not None
    assert datapoint.dp_type == DPType.DT_ENUM
    assert datapoint.get_value() == bytes([value])


@pytest.mark.parametrize(
    ("value", "mode"),
    [
        (0, HVACMode.AUTO),
        (1, HVACMode.HEAT),
        (2, None),
        (3, None),
        (99, None),
    ],
)
async def test_mode_reports(
    hass: HomeAssistant, value: int, mode: HVACMode | None
) -> None:
    """Manual, holiday and unknown mode values are not mislabelled."""
    device, coordinator, product = _context(hass)
    entity = _climate(hass, device, coordinator, product)
    await entity.async_added_to_hass()
    add_dp(device, 2, DPType.DT_ENUM, value)
    coordinator.async_set_updated_data({})
    assert entity.hvac_mode == mode


async def test_temperature_scaling_and_bounds(hass: HomeAssistant) -> None:
    """Both temperatures are tenths of a degree and targets are 5–30 °C."""
    device, coordinator, product = _context(hass)
    entity = _climate(hass, device, coordinator, product)
    assert (
        entity.min_temp,
        entity.max_temp,
        entity.target_temperature_step,
    ) == (5.0, 30.0, 0.5)
    await entity.async_added_to_hass()
    add_dp(device, 24, DPType.DT_VALUE, 255)
    add_dp(device, 16, DPType.DT_VALUE, 250)
    coordinator.async_set_updated_data({})
    assert entity.current_temperature == 25.5
    assert entity.target_temperature == 25.0
    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        await entity.async_set_temperature(temperature=20.5)
    send.assert_awaited_once_with([16])
    datapoint = device.datapoints[16]
    assert datapoint is not None
    assert datapoint.dp_type == DPType.DT_VALUE
    assert datapoint.get_value() == pack(">i", 205)


@pytest.mark.parametrize(
    ("dp_id", "limits", "value"),
    [
        (32, (5.0, 30.0, 0.5), 21.5),
        (101, (-10.0, 10.0, 0.5), -3.5),
    ],
)
async def test_number_scaling_and_limits(
    hass: HomeAssistant,
    dp_id: int,
    limits: tuple[float, float, float],
    value: float,
) -> None:
    """Holiday temperature and owner-observed calibration use tenths."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in number.get_mapping_by_device(device) if item.dp_id == dp_id
    )
    entity = number.TuyaBLENumber(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.native_min_value == limits[0]
    assert entity.native_max_value == limits[1]
    assert entity.native_step == limits[2]
    with patch.object(device, "send_datapoints", new_callable=AsyncMock):
        entity.set_native_value(value)
        await hass.async_block_till_done()
    datapoint = device.datapoints[dp_id]
    assert datapoint is not None
    assert datapoint.dp_type == DPType.DT_VALUE
    assert datapoint.get_value() == pack(">i", round(value * 10))
    assert entity.native_value == pytest.approx(value)


@pytest.mark.parametrize("dp_id", [8, 40])
async def test_config_switches(hass: HomeAssistant, dp_id: int) -> None:
    """Window detection and child lock are writable BOOL settings."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in switch.get_mapping_by_device(device) if item.dp_id == dp_id
    )
    entity = switch.TuyaBLESwitch(hass, coordinator, device, product, mapping)
    entity.hass = hass
    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.turn_on()
        await hass.async_block_till_done()
        assert entity.is_on is True
        datapoint = device.datapoints[dp_id]
        assert datapoint is not None
        assert datapoint.dp_type == DPType.DT_BOOL
        entity.turn_off()
        await hass.async_block_till_done()
        assert entity.is_on is False
    assert send.await_count == 2


async def test_battery_sensor(hass: HomeAssistant) -> None:
    """DP13 is a battery percentage diagnostic."""
    device, coordinator, product = _context(hass)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == 13
    )
    entity = sensor.TuyaBLESensor(hass, coordinator, device, product, mapping)
    entity.hass = hass
    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 13, DPType.DT_VALUE, 87)
        coordinator.async_set_updated_data({})
    assert entity.native_value == 87
