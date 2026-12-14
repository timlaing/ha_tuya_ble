"""Lumi-Charge LC3 light mapping from the diagnostics schema (``dj/aasnzgg3``)."""
# pylint: disable=protected-access

from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import light
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import TuyaBLEProductInfo
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import build_context, make_credentials


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Build a device that the registry resolves to the LC3 lamp."""
    device, coordinator, product = build_context(hass)
    device._device_info = make_credentials(category="dj", product_id="aasnzgg3")
    return device, coordinator, product


def test_registry_resolves_the_product() -> None:
    """The product has its own descriptor instead of the dj category default."""
    descriptor = get_registry().get("dj", "aasnzgg3")
    assert descriptor is not None
    assert get_mapped_dp_ids("dj", "aasnzgg3") == {1, 3, 4}


async def test_light_uses_the_schema_dp_ids(hass: HomeAssistant) -> None:
    """Power, brightness and colour temperature are DPs 1, 3 and 4, no work mode."""
    device, _coordinator, _product = _context(hass)
    mappings = light.get_mapping_by_device(device)
    assert len(mappings) == 1
    mapping = mappings[0]
    assert mapping.switch_dp_id == 1
    assert mapping.color_mode_dp_id == 0
    assert mapping.brightness_dp_id == 3
    assert mapping.color_temp_dp_id == 4
    assert mapping.color_data_dp_id == 0
    assert (mapping.brightness_min, mapping.brightness_max) == (10, 1000)
    assert (mapping.color_temp_min, mapping.color_temp_max) == (0, 1000)


async def test_turn_on_and_off_write_dp1(hass: HomeAssistant) -> None:
    """Switching the light writes DP 1, never the category default DP 20."""
    device, coordinator, product = _context(hass)
    mapping = light.get_mapping_by_device(device)[0]
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    with patch.object(light.TuyaBLELight, "async_write_ha_state"):
        await entity.async_turn_on()
        await hass.async_block_till_done()
        datapoint = device.datapoints[1]
        assert datapoint is not None
        assert datapoint.dp_type is TuyaBLEDataPointType.DT_BOOL
        assert datapoint.value is True

        await entity.async_turn_off()
        await hass.async_block_till_done()
        datapoint = device.datapoints[1]
        assert datapoint is not None
        assert datapoint.value is False
    assert device.datapoints[20] is None
