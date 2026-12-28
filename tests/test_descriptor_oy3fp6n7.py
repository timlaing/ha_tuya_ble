"""Smart Ceiling Light 2 light mapping from the diagnostics schema (``dd/oy3fp6n7``)."""
# pylint: disable=protected-access

from __future__ import annotations

from homeassistant.components.light.const import ColorMode
from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import light
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import TuyaBLEProductInfo
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, build_context, make_credentials


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Build a device that the registry resolves to the Smart Ceiling Light 2."""
    device, coordinator, product = build_context(hass)
    device._device_info = make_credentials(category="dd", product_id="oy3fp6n7")
    return device, coordinator, product


def _entity(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, light.TuyaBLELight]:
    """Build the light entity for the ceiling lamp."""
    device, coordinator, product = _context(hass)
    mapping = light.get_mapping_by_device(device)[0]
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return device, entity


def test_registry_resolves_the_product() -> None:
    """The product has its own descriptor instead of the dd category default."""
    descriptor = get_registry().get("dd", "oy3fp6n7")
    assert descriptor is not None
    assert get_mapped_dp_ids("dd", "oy3fp6n7") == {1, 2, 3, 4, 5}


async def test_light_uses_the_schema_dp_ids_and_ranges(hass: HomeAssistant) -> None:
    """Brightness and colour temperature use the 10-1000 and 0-1000 ranges."""
    device, _coordinator, _product = _context(hass)
    mappings = light.get_mapping_by_device(device)
    assert len(mappings) == 1
    mapping = mappings[0]
    assert mapping.switch_dp_id == 1
    assert mapping.color_mode_dp_id == 2
    assert mapping.brightness_dp_id == 3
    assert mapping.color_temp_dp_id == 4
    assert mapping.color_data_dp_id == 5
    assert (mapping.brightness_min, mapping.brightness_max) == (10, 1000)
    assert (mapping.color_temp_min, mapping.color_temp_max) == (0, 1000)
    assert mapping.brightness_dp_in_color_mode is True


async def test_live_datapoints_report_brightness_and_cct(hass: HomeAssistant) -> None:
    """The diagnostics state maps to full brightness and a warm colour temperature."""
    device, entity = _entity(hass)
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 0)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 1000)
    add_dp(device, 4, TuyaBLEDataPointType.DT_VALUE, 100)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "00db01f6003b")
    assert entity.is_on is True
    assert entity.color_mode == ColorMode.COLOR_TEMP
    assert entity.brightness == 255
    assert entity.color_temp_kelvin is not None
    assert 2800 <= entity.color_temp_kelvin <= 2950


async def test_turn_on_writes_white_mode_cct_and_brightness(
    hass: HomeAssistant,
) -> None:
    """CCT writes span the full 0-1000 range and stay valid with brightness."""
    device, entity = _entity(hass)
    entity.turn_on(color_temp_kelvin=2700, brightness=25)
    await hass.async_block_till_done()
    dp_mode = device.datapoints[2]
    dp_temp = device.datapoints[4]
    dp_brightness = device.datapoints[3]
    assert dp_mode is not None
    assert dp_mode.value == 0
    assert dp_temp is not None
    assert isinstance(dp_temp.value, int)
    assert 0 <= dp_temp.value <= 20
    assert dp_brightness is not None
    assert isinstance(dp_brightness.value, int)
    assert 100 <= dp_brightness.value <= 115

    entity.turn_on(color_temp_kelvin=6500)
    await hass.async_block_till_done()
    dp_temp = device.datapoints[4]
    assert dp_temp is not None
    assert isinstance(dp_temp.value, int)
    assert 980 <= dp_temp.value <= 1000


async def test_colour_mode_uses_dp3_for_brightness(hass: HomeAssistant) -> None:
    """In colour mode, brightness stays on DP3 rather than the colour V field."""
    device, entity = _entity(hass)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 1)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 1000)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "00db01f6003b")
    assert entity.color_mode == ColorMode.HS
    assert entity.brightness == 255
    entity.turn_on(hs_color=(25, 85), brightness=128)
    await hass.async_block_till_done()
    dp_mode = device.datapoints[2]
    dp_brightness = device.datapoints[3]
    dp_color = device.datapoints[5]
    assert dp_mode is not None
    assert dp_mode.value == 1
    assert dp_brightness is not None
    assert 490 <= int(dp_brightness.value) <= 510
    assert dp_color is not None
    colorstr = str(dp_color.value)
    assert 498 <= int(colorstr[8:], 16) <= 502
