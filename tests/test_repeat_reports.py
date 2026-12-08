"""Repeated identical sensor reports for opted-in descriptors."""

# pylint: disable=protected-access
from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import device_registry as dr
from custom_components.tuya_ble import sensor
from custom_components.tuya_ble.device_registry import get_registry
from custom_components.tuya_ble.devices import TuyaBLECoordinator, TuyaBLEProductInfo
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.sensor import TuyaBLESensor
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import add_dp, build_context, connect, make_credentials

_UNLOCK_IDS = frozenset({12, 13, 14, 15, 19})
_UNLOCK_KEYS = {
    12: "unlock_fingerprint",
    13: "unlock_password",
    14: "unlock_dynamic",
    15: "unlock_card",
    19: "unlock_ble",
}


def test_repeat_reports_is_a_sensor_boolean() -> None:
    """A non-boolean or a non-sensor flag is rejected at load time."""
    try:
        dr._parse_entity("sensor", {"dp_id": 12, "repeat_reports": "yes"})
    except dr.DeviceRegistryError as err:
        assert "repeat_reports must be a boolean" in str(err)
    else:
        raise AssertionError("expected DeviceRegistryError")
    try:
        dr._parse_entity("switch", {"dp_id": 33, "repeat_reports": True})
    except dr.DeviceRegistryError as err:
        assert "repeat_reports is only supported on sensors" in str(err)
    else:
        raise AssertionError("expected DeviceRegistryError")
    parsed = dr._parse_entity("sensor", {"dp_id": 12, "repeat_reports": True})
    assert parsed.repeat_reports is True
    assert "repeat_reports" not in parsed.extra
    declined = dr._parse_entity("sensor", {"dp_id": 12, "repeat_reports": False})
    assert declined.repeat_reports is False


def test_only_fb61_unlock_sensors_opt_in() -> None:
    """The flag stays off for every other product, including sibling locks."""
    product = get_registry().get("jtmspro", "cwbkvo2r")
    assert product is not None
    opted_in = [desc.dp_id for desc in product.get("sensor") if desc.repeat_reports]
    assert opted_in == [12, 13, 14, 15, 19]
    sibling = get_registry().get("jtmspro", "dappsdq4")
    assert sibling is not None
    assert all(not desc.repeat_reports for desc in sibling.get("sensor"))
    assert all(
        not desc.repeat_reports
        for other in get_registry().products.values()
        if (other.category, other.product_id) != ("jtmspro", "cwbkvo2r")
        for desc in other.get("sensor")
    )


def test_fb61_unique_ids_stay_on_the_translation_keys(hass: HomeAssistant) -> None:
    """Opting into repeat reports does not rename the existing entities."""
    device, coordinator, product = _fb61(hass)
    mappings = sensor.get_mapping_by_device(device)
    assert {mapping.dp_id for mapping in mappings} == _UNLOCK_IDS
    for mapping in mappings:
        entity = TuyaBLESensor(hass, coordinator, device, product, mapping)
        key = _UNLOCK_KEYS[mapping.dp_id]
        assert entity.entity_description.key == key
        assert entity.translation_key == key
        assert entity.unique_id == f"device123-{key}"
        assert mapping.repeat_reports is True
        assert mapping.repeat_report_dp_ids == _UNLOCK_IDS


async def test_same_user_unlock_forces_a_state_write(hass: HomeAssistant) -> None:
    """A second unlock by the same user is published even though the id is unchanged."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    assert entity.native_value == 7
    assert forced == [True]
    forced.clear()
    _push(device, [(13, 7)])
    assert entity.native_value == 7
    assert forced == [True]
    assert entity._attr_force_update is False


async def test_several_unlock_ids_in_one_packet_still_force(
    hass: HomeAssistant,
) -> None:
    """A packet of only unlock data points is still an unlock, not a status dump."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    _push(device, [(12, 3), (13, 7)])
    assert entity.native_value == 7
    assert forced == [True]


async def test_mixed_status_dump_does_not_force(hass: HomeAssistant) -> None:
    """A reconnect dump that also carries other data points is not a new unlock."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    _push(device, [(13, 7), (31, 2)])
    assert entity.native_value == 7
    assert forced == [False]


async def test_other_unlock_dp_does_not_force_this_sensor(
    hass: HomeAssistant,
) -> None:
    """A fingerprint report does not republish the password sensor."""
    _entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(12, 4)])
    assert forced == [False]


async def test_sibling_lock_does_not_force_repeated_user_ids(
    hass: HomeAssistant,
) -> None:
    """An unlock sensor without the flag keeps the normal unchanged-value silence."""
    entity, device, forced = await _listening(hass, "jtmspro", "dappsdq4", 12)
    _push(device, [(12, 4)])
    assert entity.native_value == 4
    assert forced == [False]
    forced.clear()
    _push(device, [(12, 4)])
    assert forced == [False]


def _fb61(
    hass: HomeAssistant,
) -> tuple[TuyaBLEDevice, TuyaBLECoordinator, TuyaBLEProductInfo]:
    """Return an FB61 device, its coordinator and its product info."""
    device, coordinator, _product = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="jtmspro", product_id="cwbkvo2r")
    )
    return device, coordinator, get_device_product_info(device)


async def _listening(
    hass: HomeAssistant, category: str, product_id: str, dp_id: int
) -> tuple[TuyaBLESensor, TuyaBLEDevice, list[bool]]:
    """Subscribe one real sensor and record force_update at each state write."""
    device, coordinator, _product = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category=category, product_id=product_id)
    )
    product = get_device_product_info(device)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == dp_id
    )
    entity = TuyaBLESensor(hass, coordinator, device, product, mapping)
    entity.hass = hass
    forced: list[bool] = []

    def _record_write() -> None:
        forced.append(entity._attr_force_update)

    writer = patch.object(entity, "async_write_ha_state", side_effect=_record_write)
    writer.start()
    entity.async_on_remove(writer.stop)
    await entity.async_added_to_hass()
    # The first packet also marks the link connected and writes state before
    # the report batch is visible. Connect first so later assertions see only
    # the data-point packet.
    await connect(coordinator)
    forced.clear()
    return entity, device, forced


def _push(device: TuyaBLEDevice, updates: list[tuple[int, int]]) -> None:
    """Deliver one packet of integer data points through the coordinator."""
    points = []
    for dp_id, value in updates:
        add_dp(device, dp_id, TuyaBLEDataPointType.DT_VALUE, value)
        datapoint = device.datapoints[dp_id]
        assert datapoint is not None
        points.append(datapoint)
    device._fire_callbacks(points)
