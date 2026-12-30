"""A-OK AM20 plantation shutter motor descriptor mapping (``cl/csgbipwn``)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntityFeature,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import binary_sensor, cover, select
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.devices import TuyaBLECoordinator, TuyaBLEProductInfo
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, build_context, make_credentials

PRODUCT_ID = "csgbipwn"


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Build a device that the registry resolves to the AM20."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="cl", product_id=PRODUCT_ID)
    )
    return device, coordinator, get_device_product_info(device)


def test_registry_resolves_am20() -> None:
    """The AM20 has its own descriptor covering DPs 1, 2, 3, 5 and 12."""
    descriptor = get_registry().get("cl", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "A-OK AM20 Plantation Shutter Motor"
    assert descriptor.model_name == "AM20"
    assert descriptor.manufacturer == "A-OK"
    assert get_mapped_dp_ids("cl", PRODUCT_ID) == {1, 2, 3, 5, 12}

    cover_desc = descriptor.get("cover")[0]
    assert cover_desc.translation_key == "ble_blind_controller"
    assert cover_desc.legacy_keys == ["ble_cover"]
    assert cover_desc.name == "Shutter"
    assert cover_desc.dp_type == 4
    assert cover_desc.extra["state_dp_id"] == 1
    assert cover_desc.extra["position_set_dp_id"] == 2
    assert cover_desc.extra["position_dp_id"] == 3

    direction = descriptor.get("select")[0]
    assert direction.dp_id == 5
    assert direction.dp_type == 4
    assert direction.options == ["forward", "back"]
    assert direction.entity_category == "config"

    fault = descriptor.get("binary_sensor")[0]
    assert fault.dp_id == 12
    assert fault.translation_key == "fault_code"
    assert fault.name is None
    assert fault.dp_type == 5
    assert fault.device_class == "problem"
    assert fault.entity_category == "diagnostic"


@pytest.mark.parametrize("position", [0, 42, 100])
async def test_cover_position_and_commands(hass: HomeAssistant, position: int) -> None:
    """Reports invert raw percentages and commands use ENUM control."""
    device, coordinator, product = _context(hass)
    mapping = cover.get_mapping_by_device(device)[0]
    assert mapping.state_dp_id == 1
    assert mapping.state_dp_type is TuyaBLEDataPointType.DT_ENUM
    assert mapping.position_set_dp_id == 2
    assert mapping.position_dp_id == 3
    assert not mapping.inverted
    assert mapping.description.device_class is CoverDeviceClass.SHADE

    entity = cover.TuyaBLECover(hass, coordinator, device, product, mapping)
    entity.hass = hass
    await entity.async_added_to_hass()
    raw = 100 - position
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, raw)
    add_dp(device, 1, TuyaBLEDataPointType.DT_ENUM, 0)
    with patch.object(entity, "async_write_ha_state"):
        coordinator.async_update_listeners()
    assert entity.current_cover_position == position
    assert entity.is_closed is (position == 0)
    assert entity.supported_features == (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    with (
        patch.object(entity, "async_write_ha_state"),
        patch.object(device, "send_datapoints", new_callable=AsyncMock) as send,
    ):
        await entity.async_set_cover_position(**{ATTR_POSITION: position})
        target = device.datapoints[2]
        assert target is not None
        assert target.value == raw
        assert target.dp_type is TuyaBLEDataPointType.DT_VALUE

        await entity.async_open_cover()
        control = device.datapoints[1]
        assert control is not None
        assert control.dp_type is TuyaBLEDataPointType.DT_ENUM
        assert control.value == 0

        await entity.async_close_cover()
        assert control.value == 2

        await entity.async_stop_cover()
        assert control.value == 1
    assert send.await_count == 4


async def test_direction_select(hass: HomeAssistant) -> None:
    """DP 5 selects the motor direction with ENUM indices."""
    device, coordinator, product = _context(hass)
    mapping = select.get_mapping_by_device(device)[0]
    assert mapping.dp_id == 5
    assert mapping.description.options == ["forward", "back"]
    assert mapping.description.entity_category is EntityCategory.CONFIG
    entity = select.TuyaBLESelect(hass, coordinator, device, product, mapping)
    entity.hass = hass

    add_dp(device, 5, TuyaBLEDataPointType.DT_ENUM, 0)
    assert entity.current_option == "forward"
    add_dp(device, 5, TuyaBLEDataPointType.DT_ENUM, 1)
    assert entity.current_option == "back"

    entity.select_option("forward")
    await hass.async_block_till_done()
    datapoint = device.datapoints[5]
    assert datapoint is not None
    assert datapoint.dp_type is TuyaBLEDataPointType.DT_ENUM
    assert datapoint.value == 0


@pytest.mark.parametrize(
    ("payload", "expected"),
    [(b"\x00", False), (b"\x01", True)],
)
async def test_fault_binary_sensor(
    hass: HomeAssistant, payload: bytes, expected: bool
) -> None:
    """DP 12 reports motor faults as a bitmap."""
    device, coordinator, product = _context(hass)
    mapping = binary_sensor.get_mapping_by_device(device)[0]
    assert mapping.dp_id == 12
    assert mapping.dp_type is TuyaBLEDataPointType.DT_BITMAP
    assert mapping.description.device_class is BinarySensorDeviceClass.PROBLEM
    entity = binary_sensor.TuyaBLEBinarySensor(
        hass, coordinator, device, product, mapping
    )
    entity.hass = hass
    await entity.async_added_to_hass()
    add_dp(device, 12, TuyaBLEDataPointType.DT_BITMAP, payload, raw=payload)
    with patch.object(entity, "async_write_ha_state"):
        coordinator.async_update_listeners()
    assert entity.is_on is expected
