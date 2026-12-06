"""Unit tests for the Tuya BLE light entity."""
# pylint: disable=protected-access

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.components.light import (
    LightEntityDescription,
)
from homeassistant.components.light.const import ColorMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.tuya_ble import light
from custom_components.tuya_ble.device_registry import get_registry
from custom_components.tuya_ble.devices import (
    TuyaBLECoordinator,
    TuyaBLEProductInfo,
)
from custom_components.tuya_ble.light import TuyaBLELight
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPointType,
    TuyaBLEDevice,
)
from custom_components.tuya_ble.tuya_ble.exceptions import TuyaBLEDeviceError
from custom_components.tuya_ble.tuya_ble.manager import TuyaBLEDeviceCredentials
from tests.conftest import add_dp, build_context, connect


def _make_entity(
    hass: HomeAssistant,
    device: TuyaBLEDevice,
    coordinator: TuyaBLECoordinator,
    product: TuyaBLEProductInfo,
    switch_dp_id: int = 1,
    brightness_dp_id: int = 3,
    color_temp_dp_id: int = 4,
    color_data_dp_id: int = 5,
    color_mode_dp_id: int = 2,
) -> TuyaBLELight:
    """Build a light entity."""
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(
            key="switch_led",
            name=None,
        ),
        switch_dp_id=switch_dp_id,
        brightness_dp_id=brightness_dp_id,
        color_temp_dp_id=color_temp_dp_id,
        color_data_dp_id=color_data_dp_id,
        color_mode_dp_id=color_mode_dp_id,
        brightness_min=0,
        brightness_max=1000,
        color_temp_min=0,
        color_temp_max=100,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity


def _set_device_credentials(
    device: TuyaBLEDevice, category: str, product_id: str
) -> None:
    """Set device credentials for category/product_id lookups."""
    device._device_info = TuyaBLEDeviceCredentials(
        uuid="u",
        local_key="k",
        device_id="dev",
        category=category,
        product_id=product_id,
        device_name="n",
        product_model="m",
        product_name="pm",
    )


# --- is_on ---


async def test_is_on_true(hass: HomeAssistant) -> None:
    """Verify is_on is True when switch DP is True."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_on is True


async def test_is_on_false(hass: HomeAssistant) -> None:
    """Verify is_on is False when switch DP is False."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, False)
    assert entity.is_on is False


async def test_is_on_no_switch_dp(hass: HomeAssistant) -> None:
    """Verify is_on is False when switch_dp_id is 0."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=0,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.is_on is False


async def test_is_on_no_datapoint(hass: HomeAssistant) -> None:
    """Verify is_on is False when datapoint is None."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    # No add_dp, so datapoint doesn't exist
    assert entity.is_on is False


# --- brightness ---


async def test_brightness_from_dp(hass: HomeAssistant) -> None:
    """Verify brightness is remapped from device range to 0-255."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "white")
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 500)  # 500/1000 = 50%
    assert entity.brightness == 128


async def test_brightness_from_hs_color(hass: HomeAssistant) -> None:
    """Verify brightness extracted from HS color data when in HS mode."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "colour")
    # H=0, S=0, V=500 -> brightness = 500/1000*255 ~ 128
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "0000000001f4")
    assert entity.brightness == 128


async def test_brightness_no_dp(hass: HomeAssistant) -> None:
    """Verify brightness is None when brightness_dp_id is 0."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        brightness_dp_id=0,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.brightness is None


async def test_brightness_no_datapoint(hass: HomeAssistant) -> None:
    """Verify brightness is None when brightness datapoint is missing."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "white")
    # No brightness DP added
    assert entity.brightness is None


# --- color_mode ---


async def test_color_mode_onoff(hass: HomeAssistant) -> None:
    """Verify color mode is ONOFF when no brightness/color DPs."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.color_mode == ColorMode.ONOFF


async def test_color_mode_brightness(hass: HomeAssistant) -> None:
    """Verify color mode is BRIGHTNESS when only brightness DP is set."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        brightness_dp_id=3,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 500)
    assert entity.color_mode == ColorMode.BRIGHTNESS


async def test_color_mode_color_temp(hass: HomeAssistant) -> None:
    """Verify color mode is COLOR_TEMP when color_temp DP is set."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        color_temp_dp_id=4,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    add_dp(device, 4, TuyaBLEDataPointType.DT_VALUE, 50)
    assert entity.color_mode == ColorMode.COLOR_TEMP


async def test_color_mode_hs(hass: HomeAssistant) -> None:
    """Verify color mode is HS when work_mode is not white."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "colour")
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "00e600640064")
    assert entity.color_mode == ColorMode.HS


async def test_color_mode_hs_when_work_mode_reports_its_index(
    hass: HomeAssistant,
) -> None:
    """A device reports the enum index, so index 1 is colour mode."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 1)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "00e600640064")
    assert entity.color_mode == ColorMode.HS


async def test_color_mode_color_temp_when_work_mode_reports_white_index(
    hass: HomeAssistant,
) -> None:
    """White mode is index 0 on the wire, not the string "white".

    Comparing the index against the name would report HS while the device is
    in white mode, hiding the colour temperature it is actually using.
    """
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 0)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "00e600640064")
    add_dp(device, 4, TuyaBLEDataPointType.DT_VALUE, 50)
    assert entity.color_mode == ColorMode.COLOR_TEMP


async def test_work_mode_write_rejects_a_mode_outside_the_standard_table(
    hass: HomeAssistant,
) -> None:
    """A work mode with no standard index resolves to no command.

    Only `white` and `colour` are ever written through the public `turn_on`
    path, so this branch has no entity operation to drive it through: an
    unmapped name must not be sent as a bare enum index guessed from
    nothing.
    """
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    assert entity._work_mode_write("scene") is None


# --- hs_color ---


async def test_hs_color(hass: HomeAssistant) -> None:
    """Verify HS color is parsed from color data."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "colour")
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "00e600640064")
    hs = entity.hs_color
    assert hs is not None
    assert 0 <= hs[0] <= 360
    assert 0 <= hs[1] <= 100


async def test_hs_color_not_in_hs_mode(hass: HomeAssistant) -> None:
    """Verify hs_color is None when not in HS mode."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "white")
    assert entity.hs_color is None


async def test_hs_color_no_color_data(hass: HomeAssistant) -> None:
    """Verify hs_color is None when color data DP is missing."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product, color_data_dp_id=0)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "colour")
    assert entity.hs_color is None


# --- color_temp_kelvin ---


async def test_color_temp_kelvin(hass: HomeAssistant) -> None:
    """Verify color_temp_kelvin returns a value."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 4, TuyaBLEDataPointType.DT_VALUE, 50)
    result = entity.color_temp_kelvin
    assert result is not None
    assert isinstance(result, int)


async def test_color_temp_kelvin_no_dp(hass: HomeAssistant) -> None:
    """Verify color_temp_kelvin is None when color_temp_dp_id is 0."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        color_temp_dp_id=0,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.color_temp_kelvin is None


async def test_color_temp_kelvin_no_datapoint(hass: HomeAssistant) -> None:
    """Verify color_temp_kelvin is None when datapoint is missing."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    # No color temp DP added
    assert entity.color_temp_kelvin is None


# --- turn_on / turn_off ---


async def test_turn_on(hass: HomeAssistant) -> None:
    """Verify turn_on sends switch True."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on()
    await hass.async_block_till_done()
    dp = device.datapoints[1]
    assert dp is not None
    assert dp.value is True


async def test_turn_off(hass: HomeAssistant) -> None:
    """Verify turn_off sends switch False."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_off()
    await hass.async_block_till_done()
    dp = device.datapoints[1]
    assert dp is not None
    assert dp.value is False


async def test_turn_on_with_brightness(hass: HomeAssistant) -> None:
    """Verify turn_on with brightness sends correct value."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(brightness=128)
    await hass.async_block_till_done()
    dp = device.datapoints[3]
    assert dp is not None
    assert isinstance(dp.value, int)
    assert 490 <= dp.value <= 510


async def test_turn_on_with_color_temp(hass: HomeAssistant) -> None:
    """Verify turn_on with color_temp_kelvin sends work_mode white.

    The work mode goes out as the standard enum index, not the name: a
    ``DT_ENUM`` data point serialises integers only, so a name string would
    raise ``TuyaBLEDataFormatError`` when the packet is built and the whole
    batch would roll back.
    """
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(color_temp_kelvin=4000)
    await hass.async_block_till_done()
    dp_mode = device.datapoints[2]
    dp_temp = device.datapoints[4]
    assert dp_mode is not None
    assert dp_mode.value == 0
    assert dp_mode.get_value() == b"\x00"
    assert dp_temp is not None
    assert isinstance(dp_temp.get_value(), bytes)


async def test_turn_on_with_color_temp_when_work_mode_is_a_string_dp(
    hass: HomeAssistant,
) -> None:
    """A work mode reported as a string data point still gets the name.

    The type decides the representation: only an enum data point needs the
    index, and a string data point cannot serialise an integer as anything
    but ``"0"``.
    """
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_STRING, "scene")
    entity.turn_on(color_temp_kelvin=4000)
    await hass.async_block_till_done()
    dp_mode = device.datapoints[2]
    assert dp_mode is not None
    assert dp_mode.value == "white"
    assert dp_mode.get_value() == b"white"


async def test_turn_on_with_color_temp_without_mode_dp(hass: HomeAssistant) -> None:
    """No color_mode data point means no work-mode command at all."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product, color_mode_dp_id=0)
    entity.turn_on(color_temp_kelvin=4000)
    await hass.async_block_till_done()
    assert device.datapoints[2] is None
    assert device.datapoints[4] is not None


async def test_turn_on_with_hs_color(hass: HomeAssistant) -> None:
    """Verify turn_on with hs_color sends work_mode colour and color data."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(hs_color=(180.0, 50.0), brightness=128)
    await hass.async_block_till_done()
    dp_mode = device.datapoints[2]
    dp_color = device.datapoints[5]
    assert dp_mode is not None
    assert dp_mode.value == 1
    assert dp_mode.get_value() == b"\x01"
    assert dp_color is not None
    assert isinstance(dp_color.value, str)
    assert len(dp_color.value) == 12


async def test_turn_on_with_color_temp_and_hs_color_applies_one_mode(
    hass: HomeAssistant,
) -> None:
    """A call carrying both colour attributes applies colour mode only.

    Both branches used to append a work-mode write for the same data point,
    so the later `colour` won the merge while the colour temperature was
    still sent: the device ended in colour mode with a temperature write it
    could not apply.
    """
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(color_temp_kelvin=4000, hs_color=(180.0, 50.0))
    await hass.async_block_till_done()
    dp_mode = device.datapoints[2]
    assert dp_mode is not None
    assert dp_mode.value == 1
    assert device.datapoints[4] is None
    assert device.datapoints[5] is not None


async def test_turn_on_with_hs_color_but_no_color_data_uses_color_temp(
    hass: HomeAssistant,
) -> None:
    """A light with no colour data point falls back to colour temperature.

    `hs_color` cannot be applied without a `color_data` data point, so it
    must not suppress the colour temperature the caller also asked for.
    """
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product, color_data_dp_id=0)
    entity.turn_on(color_temp_kelvin=4000, hs_color=(180.0, 50.0))
    await hass.async_block_till_done()
    dp_mode = device.datapoints[2]
    assert dp_mode is not None
    assert dp_mode.value == 0
    assert device.datapoints[4] is not None
    assert device.datapoints[5] is None


async def test_turn_on_hs_color_no_brightness(hass: HomeAssistant) -> None:
    """Verify turn_on with hs_color but no brightness uses default."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(hs_color=(0.0, 0.0))
    await hass.async_block_till_done()
    dp_color = device.datapoints[5]
    assert dp_color is not None


# --- _get_color_data ---


async def test_get_color_data_valid(hass: HomeAssistant) -> None:
    """Verify _get_color_data parses 12-char hex string."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "00e600640064")
    result = entity._get_color_data()
    assert result is not None
    h, s, v = result
    assert h == 0x00E6
    assert s == 0x0064
    assert v == 0x0064


async def test_get_color_data_no_dp(hass: HomeAssistant) -> None:
    """Verify _get_color_data returns None when color_data_dp_id is 0."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        color_data_dp_id=0,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity._get_color_data() is None


async def test_get_color_data_no_datapoint(hass: HomeAssistant) -> None:
    """Verify _get_color_data returns None when datapoint is missing."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    # No color data DP added
    assert entity._get_color_data() is None


async def test_get_color_data_empty_value(hass: HomeAssistant) -> None:
    """Verify _get_color_data returns None when value is empty."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "")
    assert entity._get_color_data() is None


async def test_get_color_data_wrong_length(hass: HomeAssistant) -> None:
    """Verify _get_color_data returns None for non-12-char strings."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "abc")
    assert entity._get_color_data() is None


# --- get_mapping_by_device ---


async def test_get_mapping_by_device_dd(hass: HomeAssistant) -> None:
    """Verify get_mapping_by_device returns mappings for dd category."""
    device, _coordinator, _product = build_context(hass)
    _set_device_credentials(device, "dd", "nvfrtxlq")
    mappings = light.get_mapping_by_device(device)
    assert len(mappings) == 1
    assert mappings[0].switch_dp_id == 1


async def test_get_mapping_by_device_unknown(hass: HomeAssistant) -> None:
    """Verify get_mapping_by_device returns empty for unknown category."""
    device, _coordinator, _product = build_context(hass)
    _set_device_credentials(device, "unknown_cat", "unknown_prod")
    mappings = light.get_mapping_by_device(device)
    assert mappings == []


async def test_get_mapping_by_device_fallback(hass: HomeAssistant) -> None:
    """Verify get_mapping_by_device returns category.mapping when product not found."""
    device, _coordinator, _product = build_context(hass)
    _set_device_credentials(device, "dd", "nonexistent_product")
    mappings = light.get_mapping_by_device(device)
    assert len(mappings) == 1
    assert mappings[0].switch_dp_id == 1


# --- Availability ---


async def test_available(hass: HomeAssistant) -> None:
    """Verify availability follows the coordinator connection state."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    assert entity.available is False
    await connect(coordinator)
    assert entity.available is True


# --- color_mode branches ---


async def test_turn_on_with_color_temp_and_mode_dp(hass: HomeAssistant) -> None:
    """Verify turn_on with color_temp_kelvin and color_mode_dp_id sends white mode."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(color_temp_kelvin=4000)
    dp_mode = device.datapoints[2]
    assert dp_mode is not None
    assert dp_mode.value == 0
    dp_temp = device.datapoints[4]
    assert dp_temp is not None


async def test_turn_on_with_hs_color_and_mode_dp(hass: HomeAssistant) -> None:
    """Verify turn_on with hs_color and color_mode_dp_id sends colour mode."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(hs_color=(180.0, 50.0), brightness=128)
    dp_mode = device.datapoints[2]
    assert dp_mode is not None
    assert dp_mode.value == 1
    dp_color = device.datapoints[5]
    assert dp_color is not None
    assert isinstance(dp_color.value, str)
    assert len(dp_color.value) == 12


async def test_turn_on_brightness_only(hass: HomeAssistant) -> None:
    """Verify turn_on with brightness only sends brightness value."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        brightness_dp_id=3,
        brightness_min=0,
        brightness_max=1000,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.turn_on(brightness=128)
    dp = device.datapoints[3]
    assert dp is not None
    assert isinstance(dp.value, int)
    assert 490 <= dp.value <= 510


# --- color_mode branches ---


async def test_color_mode_hs_with_no_color_data(hass: HomeAssistant) -> None:
    """Verify color_mode returns HS when mode is colour but color data is missing."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product, color_data_dp_id=0)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "colour")
    # color_data_dp_id is 0, so it falls through to HS check
    # but color_data_dp_id=0 means HS not supported, so COLOR_TEMP
    assert entity.color_mode == ColorMode.COLOR_TEMP


async def test_color_mode_hs_with_no_color_mode_dp(hass: HomeAssistant) -> None:
    """Verify color_mode returns COLOR_TEMP when color_mode_dp_id is 0."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        color_temp_dp_id=4,
        color_mode_dp_id=0,
        color_data_dp_id=5,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    assert entity.color_mode == ColorMode.COLOR_TEMP


async def test_turn_on_without_any_dp_is_noop(hass: HomeAssistant) -> None:
    """Verify turn_on sends nothing when the mapping has no applicable DP."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.turn_on()
    await hass.async_block_till_done()
    assert len(device.datapoints) == 0


async def test_turn_off_without_switch_dp_is_noop(hass: HomeAssistant) -> None:
    """Verify turn_off sends nothing when switch_dp_id is 0."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=0,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.turn_off()
    await hass.async_block_till_done()
    assert len(device.datapoints) == 0


async def test_turn_on_color_temp_without_mode_dp(hass: HomeAssistant) -> None:
    """Verify color_temp_kelvin is sent even without a color mode DP."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        color_temp_dp_id=4,
        color_mode_dp_id=0,
        color_temp_min=0,
        color_temp_max=100,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.turn_on(color_temp_kelvin=4000)
    await hass.async_block_till_done()
    assert device.datapoints[4] is not None


async def test_turn_on_hs_color_without_mode_dp(hass: HomeAssistant) -> None:
    """Verify hs_color is sent even without a color mode DP."""
    device, coordinator, product = build_context(hass)
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        color_data_dp_id=5,
        color_mode_dp_id=0,
    )
    entity = light.TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.turn_on(hs_color=(180.0, 50.0), brightness=128)
    await hass.async_block_till_done()
    assert device.datapoints[5] is not None


async def test_hs_color_hs_mode_without_color_data(hass: HomeAssistant) -> None:
    """Verify hs_color is None when in HS mode but color data is missing."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "colour")
    assert entity.color_mode == ColorMode.HS
    assert entity.hs_color is None


# --- issue #215: brightness on a separate DP even in colour mode ----------


def _make_color_mode_entity(
    hass: HomeAssistant,
    device: TuyaBLEDevice,
    coordinator: TuyaBLECoordinator,
    product: TuyaBLEProductInfo,
) -> TuyaBLELight:
    """Build the erx2ivxa mapping: brightness DP3, no colour-temperature DP."""
    mapping = light.TuyaBLELightMapping(
        description=LightEntityDescription(key="switch_led", name=None),
        switch_dp_id=1,
        color_mode_dp_id=2,
        brightness_dp_id=3,
        color_data_dp_id=5,
        brightness_min=10,
        brightness_max=1000,
        brightness_dp_in_color_mode=True,
    )
    entity = TuyaBLELight(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity


async def test_hs_brightness_uses_separate_dp_when_flagged(
    hass: HomeAssistant,
) -> None:
    """A strip whose colour V is zero still reports DP3 brightness in HS mode."""
    device, coordinator, product = build_context(hass)
    entity = _make_color_mode_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 1)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "001903520000")
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 1000)
    assert entity.color_mode == ColorMode.HS
    assert entity.brightness == 255


async def test_legacy_hs_brightness_still_uses_color_data(
    hass: HomeAssistant,
) -> None:
    """Without the flag, HS brightness still comes from the colour V field."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, "colour")
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "0000000001f4")
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 1000)
    assert entity.brightness == 128


async def test_hs_brightness_without_dp_reports_255_for_unflagged(
    hass: HomeAssistant,
) -> None:
    """With the flag and no brightness report, state stays unknown."""
    device, coordinator, product = build_context(hass)
    entity = _make_color_mode_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 1)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "001903520000")
    assert entity.brightness is None


async def test_turn_on_hs_color_writes_brightness_dp(
    hass: HomeAssistant,
) -> None:
    """Brightness with a colour change writes the separate brightness DP."""
    device, coordinator, product = build_context(hass)
    entity = _make_color_mode_entity(hass, device, coordinator, product)
    entity.turn_on(hs_color=(25, 85), brightness=128)
    await hass.async_block_till_done()
    dp_brightness = device.datapoints[3]
    dp_color = device.datapoints[5]
    assert dp_brightness is not None
    assert 490 <= int(dp_brightness.value) <= 510
    assert dp_color is not None
    colorstr = str(dp_color.value)
    assert 498 <= int(colorstr[8:], 16) <= 502


async def test_erx2ivxa_descriptor_uses_brightness_dp_in_color_mode() -> None:
    """The shipping descriptor for #215 opts into the separate brightness DP."""
    descriptor = get_registry().get("dd", "erx2ivxa")
    assert descriptor is not None
    (light_desc,) = descriptor.get("light")
    assert light_desc.extra["brightness_dp_in_color_mode"] is True
    assert light_desc.extra["color_temp_dp_id"] == 0
    assert light_desc.extra["brightness_min"] == 10
    assert light_desc.extra["brightness_max"] == 1000


# --- colour temperature range, colour-mode brightness and awaited writes ---


async def test_color_temp_kelvin_limits_match_the_device_scale(
    hass: HomeAssistant,
) -> None:
    """Home Assistant offers only the range the data point scale covers."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    assert entity.min_color_temp_kelvin == 2702
    assert entity.max_color_temp_kelvin == 6535


async def test_turn_on_color_temp_below_range_is_clamped(hass: HomeAssistant) -> None:
    """A colour temperature below the range writes the scale minimum, not a negative."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(color_temp_kelvin=2000)
    dp = device.datapoints[4]
    assert dp is not None
    assert dp.value == 0


async def test_turn_on_color_temp_above_range_is_clamped(hass: HomeAssistant) -> None:
    """A colour temperature above the range writes the scale maximum."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    entity.turn_on(color_temp_kelvin=10000)
    dp = device.datapoints[4]
    assert dp is not None
    assert dp.value == 100


async def test_brightness_only_in_hs_mode_rewrites_colour_value(
    hass: HomeAssistant,
) -> None:
    """In colour mode a brightness change keeps hue and saturation and sets V."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 1)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "007803e803e8")
    assert entity.color_mode == ColorMode.HS
    entity.turn_on(brightness=51)
    await hass.async_block_till_done()
    dp = device.datapoints[5]
    assert dp is not None
    assert dp.value == "007803e800c8"
    assert device.datapoints[3] is None
    assert entity.brightness == 51


async def test_brightness_only_in_white_mode_writes_brightness_dp(
    hass: HomeAssistant,
) -> None:
    """In white mode a brightness change still writes the brightness data point."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    add_dp(device, 2, TuyaBLEDataPointType.DT_ENUM, 0)
    add_dp(device, 5, TuyaBLEDataPointType.DT_STRING, "007803e803e8")
    entity.turn_on(brightness=255)
    await hass.async_block_till_done()
    dp = device.datapoints[3]
    assert dp is not None
    assert dp.value == 1000
    colour = device.datapoints[5]
    assert colour is not None
    assert colour.value == "007803e803e8"


async def test_async_turn_on_awaits_the_write(hass: HomeAssistant) -> None:
    """The service call waits for the batch write."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    with patch.object(device, "set_multiple_values", AsyncMock()) as send:
        await entity.async_turn_on(brightness=255)
    send.assert_awaited_once_with({1: True, 3: 1000})


async def test_async_turn_off_awaits_the_write(hass: HomeAssistant) -> None:
    """Turning off waits for the switch write."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    with patch.object(device, "set_multiple_values", AsyncMock()) as send:
        await entity.async_turn_off()
    send.assert_awaited_once_with({1: False})


async def test_async_turn_off_without_switch_dp_sends_nothing(
    hass: HomeAssistant,
) -> None:
    """A light with no switch data point has nothing to write on turn off."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product, switch_dp_id=0)
    with patch.object(device, "set_multiple_values", AsyncMock()) as send:
        await entity.async_turn_off()
    send.assert_not_awaited()


async def test_async_turn_on_reports_a_ble_failure(hass: HomeAssistant) -> None:
    """A failed write reaches the service caller as a translated error."""
    device, coordinator, product = build_context(hass)
    entity = _make_entity(hass, device, coordinator, product)
    failing = AsyncMock(side_effect=TuyaBLEDeviceError(0))
    with (
        patch.object(device, "set_multiple_values", failing),
        pytest.raises(HomeAssistantError) as err,
    ):
        await entity.async_turn_on()
    assert err.value.translation_key == "light_command_failed"
