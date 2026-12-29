"""hygger RGB PRO HG028 light mapping (``dj/pcowrdrm``)."""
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
    """Build a device that the registry resolves to the hygger light."""
    device, coordinator, product = build_context(hass)
    device._device_info = make_credentials(category="dj", product_id="pcowrdrm")
    return device, coordinator, product


def _entity(hass: HomeAssistant) -> tuple[TuyaBLEDevice, light.TuyaBLELight]:
    """Build the light entity for the hygger lamp."""
    device, coordinator, product = _context(hass)
    mapping = light.get_mapping_by_device(device)[0]
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return device, entity


def test_registry_resolves_the_product() -> None:
    """The product has its own descriptor instead of the dj category default."""
    descriptor = get_registry().get("dj", "pcowrdrm")
    assert descriptor is not None
    assert descriptor.manufacturer == "hygger"
    assert get_mapped_dp_ids("dj", "pcowrdrm") == {1, 2, 3, 5}


async def test_light_uses_the_low_dp_layout(hass: HomeAssistant) -> None:
    """Brightness is on DP3 (10-1000) even in colour mode; no colour-temp DP."""
    device, _coordinator, _product = _context(hass)
    mappings = light.get_mapping_by_device(device)
    assert len(mappings) == 1
    mapping = mappings[0]
    assert mapping.switch_dp_id == 1
    assert mapping.color_mode_dp_id == 2
    assert mapping.brightness_dp_id == 3
    assert mapping.color_data_dp_id == 5
    assert mapping.color_temp_dp_id == 0
    assert (mapping.brightness_min, mapping.brightness_max) == (10, 1000)
    assert mapping.brightness_dp_in_color_mode is True


async def test_white_work_mode_reports_declared_hs_mode(hass: HomeAssistant) -> None:
    """White work mode stays in HS with saturation 0 and DP3 brightness."""
    device, entity = _entity(hass)
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 0)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 1000)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "000000000000")
    assert entity.is_on is True
    assert entity.supported_color_modes == {ColorMode.HS}
    assert entity.color_mode == ColorMode.HS
    assert entity.hs_color == (0.0, 0.0)
    assert entity.brightness == 255


async def test_colour_and_brightness_writes_use_dp3_and_dp5(
    hass: HomeAssistant,
) -> None:
    """Colour writes go to DP5 and brightness to DP3, with work mode DP2."""
    device, entity = _entity(hass)
    entity.turn_on(hs_color=(120.0, 100.0), brightness=128)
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
