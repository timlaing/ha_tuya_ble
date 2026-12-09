"""Petoneer Smart Dot (TY011) laser toy descriptor for ``dcq`` / ``rpin4n8q``.

The data points come from the module-swap teardown of the same model
(https://templates.blakadder.com/petoneer_TY011.html): DP 105 is the laser
switch and DP 104 the play pattern select. BLE I/O is stubbed; datapoints
arrive through the public ``update_from_device`` path.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import select, switch
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import (
    get_entity_descriptors,
    get_mapped_dp_ids,
    get_registry,
)
from custom_components.tuya_ble.entity import (
    TuyaBLEProductInfo,
    get_device_product_info,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, build_context, make_credentials

CATEGORY = "dcq"
PRODUCT_ID = "rpin4n8q"
PLAY_PATTERNS = ["off", "small", "medium", "large"]


def _context(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Build a device and coordinator backed by this product's descriptor."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category=CATEGORY, product_id=PRODUCT_ID)
    )
    return device, coordinator, get_device_product_info(device)


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_the_smart_dot() -> None:
    """The product resolves with its metadata and only the evidenced DPs."""
    product = get_registry().get(CATEGORY, PRODUCT_ID)
    assert product is not None
    assert product.device_name == "Smart Dot"
    assert product.model_name == "TY011"
    assert product.manufacturer == "Petoneer"
    assert get_mapped_dp_ids(CATEGORY, PRODUCT_ID) == {104, 105}


def test_select_descriptor_exposes_the_play_patterns() -> None:
    """DP 104 is a DT_VALUE select with exactly the four play patterns."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "select")
    assert [descriptor.dp_id for descriptor in descriptors] == [104]
    descriptor = descriptors[0]
    assert descriptor.translation_key == "play_pattern"
    assert descriptor.options == PLAY_PATTERNS
    assert descriptor.dp_type == TuyaBLEDataPointType.DT_VALUE.value


def test_switch_descriptor_exposes_the_laser() -> None:
    """DP 105 is the laser switch."""
    descriptors = get_entity_descriptors(CATEGORY, PRODUCT_ID, "switch")
    assert [descriptor.dp_id for descriptor in descriptors] == [105]
    assert descriptors[0].translation_key == "laser"


def test_platform_mappings_come_from_the_descriptor(hass: HomeAssistant) -> None:
    """The select and switch platforms map DP 104 and DP 105 as declared."""
    device, _, _ = _context(hass)
    select_mappings = select.get_mapping_by_device(device)
    assert [mapping.dp_id for mapping in select_mappings] == [104]
    assert select_mappings[0].description.options == PLAY_PATTERNS
    assert select_mappings[0].dp_type is TuyaBLEDataPointType.DT_VALUE
    switch_mappings = switch.get_mapping_by_device(device)
    assert [mapping.dp_id for mapping in switch_mappings] == [105]


# --- Entity reads and writes -------------------------------------------------


@pytest.mark.parametrize(
    ("option", "value"),
    [(option, index) for index, option in enumerate(PLAY_PATTERNS)],
)
async def test_select_write_sends_the_option_index(
    hass: HomeAssistant, option: str, value: int
) -> None:
    """Choosing a pattern creates DP 104 as a DT_VALUE with the option index."""
    device, coordinator, product = _context(hass)
    entity = select.TuyaBLESelect(
        hass,
        coordinator,
        device,
        product,
        select.get_mapping_by_device(device)[0],
    )
    entity.hass = hass
    assert entity.options == PLAY_PATTERNS

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.select_option(option)
        await hass.async_block_till_done()
    send.assert_awaited_once_with([104])

    datapoint = device.datapoints[104]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_VALUE
    assert datapoint.value == value


async def test_select_write_updates_a_reported_dp104(hass: HomeAssistant) -> None:
    """A reported pattern is shown, and the next choice updates its datapoint."""
    device, coordinator, product = _context(hass)
    entity = select.TuyaBLESelect(
        hass,
        coordinator,
        device,
        product,
        select.get_mapping_by_device(device)[0],
    )
    entity.hass = hass
    add_dp(device, 104, TuyaBLEDataPointType.DT_VALUE, 1)
    assert entity.current_option == "small"

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.select_option("large")
        await hass.async_block_till_done()
    send.assert_awaited_once_with([104])

    datapoint = device.datapoints[104]
    assert datapoint is not None
    assert datapoint.value == 3


async def test_switch_toggles_dp105(hass: HomeAssistant) -> None:
    """Turning the laser on and off creates and then updates DP 105."""
    device, coordinator, product = _context(hass)
    entity = switch.TuyaBLESwitch(
        hass,
        coordinator,
        device,
        product,
        switch.get_mapping_by_device(device)[0],
    )
    entity.hass = hass

    with patch.object(device, "send_datapoints", new_callable=AsyncMock) as send:
        entity.turn_on()
        await hass.async_block_till_done()
        send.assert_awaited_once_with([105])
        send.reset_mock()
        entity.turn_off()
        await hass.async_block_till_done()
        send.assert_awaited_once_with([105])

    datapoint = device.datapoints[105]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_BOOL
    assert datapoint.value is False
    assert entity.is_on is False


async def test_entities_follow_device_reports(hass: HomeAssistant) -> None:
    """Reported DP 104 and DP 105 values drive the select and switch states."""
    device, coordinator, product = _context(hass)
    select_entity = select.TuyaBLESelect(
        hass,
        coordinator,
        device,
        product,
        select.get_mapping_by_device(device)[0],
    )
    switch_entity = switch.TuyaBLESwitch(
        hass,
        coordinator,
        device,
        product,
        switch.get_mapping_by_device(device)[0],
    )
    add_dp(device, 104, TuyaBLEDataPointType.DT_VALUE, 3)
    add_dp(device, 105, TuyaBLEDataPointType.DT_BOOL, True)
    assert select_entity.current_option == "large"
    assert switch_entity.is_on is True
