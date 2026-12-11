"""Repeated identical sensor reports for opted-in descriptors."""

# pylint: disable=protected-access
from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
from struct import pack
import time
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import HomeAssistant, State
import pytest
from pytest_homeassistant.common import mock_restore_cache_with_extra_data

from custom_components.tuya_ble import device_registry as dr
from custom_components.tuya_ble import sensor
from custom_components.tuya_ble.device_registry import get_registry
from custom_components.tuya_ble.devices import TuyaBLECoordinator, TuyaBLEProductInfo
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.sensor import TuyaBLESensor
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import build_context, connect, make_credentials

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
        assert mapping.restore is True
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


async def test_unchanged_companion_is_not_a_second_unlock(
    hass: HomeAssistant,
) -> None:
    """A new fingerprint id does not republish the password id carried with it."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    _push(device, [(12, 3), (13, 7)])
    assert entity.native_value == 7
    assert forced == [False]


async def test_changed_id_in_a_shared_packet_is_the_unlock(
    hass: HomeAssistant,
) -> None:
    """The unlock id that changed is the one a shared packet publishes."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 12)
    _push(device, [(13, 7)])
    assert forced == [False]
    forced.clear()
    _push(device, [(12, 3), (13, 7)])
    assert entity.native_value == 3
    assert forced == [True]


async def test_shared_packet_of_unchanged_ids_is_not_an_unlock(
    hass: HomeAssistant,
) -> None:
    """Several opted-in ids with no new value are not a press."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    _push(device, [(12, 3)])
    forced.clear()
    _push(device, [(12, 3), (13, 7)])
    assert entity.native_value == 7
    assert forced == [False]
    forced.clear()
    _push(device, [(12, 3), (13, 9)])
    assert entity.native_value == 9
    assert forced == [True]


async def test_mixed_status_dump_does_not_force(hass: HomeAssistant) -> None:
    """A reconnect dump that also carries other data points is not a new unlock."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    _push(device, [(13, 9), (31, 2)])
    assert entity.native_value == 7
    assert forced == [False]


async def test_restart_replay_is_not_published(hass: HomeAssistant) -> None:
    """The user id restored after a restart is not republished by a status dump."""
    entity, device, forced = await _listening(
        hass, "jtmspro", "cwbkvo2r", 13, restored=1.0
    )
    _push(device, [(13, 1), (31, 2)])
    assert entity.native_value == 1.0
    assert forced == [False]
    forced.clear()
    _push(device, [(13, 9), (33, 1), (36, 5)])
    assert entity.native_value == 1.0
    assert forced == [False]


async def test_first_real_unlock_after_restart_is_published(
    hass: HomeAssistant,
) -> None:
    """An unlock-only packet after a restart replaces the restored user id."""
    entity, device, forced = await _listening(
        hass, "jtmspro", "cwbkvo2r", 13, restored=1.0
    )
    _push(device, [(13, 4)])
    assert entity.native_value == 4
    assert forced == [True]


async def test_same_user_unlock_after_restart_is_published(
    hass: HomeAssistant,
) -> None:
    """The same user unlocking after a restart is still an event."""
    entity, device, forced = await _listening(
        hass, "jtmspro", "cwbkvo2r", 13, restored=1.0
    )
    _push(device, [(13, 1)])
    assert entity.native_value == 1.0
    assert forced == [True]


async def test_stale_unix_time_is_not_a_live_unlock(hass: HomeAssistant) -> None:
    """An unlock-only packet timestamped minutes ago is a replay, not a press."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    _push(device, [(13, 8)], timestamp=time.time() - 600)
    assert entity.native_value == 7
    assert forced == [False]


async def test_dump_before_the_sensor_is_added_still_restores(
    hass: HomeAssistant,
) -> None:
    """A status dump that lands before the sensor is added does not block restore."""
    device, coordinator, product = _fb61(hass)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == 13
    )
    entity = TuyaBLESensor(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.entity_id = "sensor.jtmspro_cwbkvo2r_13"
    mock_restore_cache_with_extra_data(
        hass,
        [(State(entity.entity_id, "5"), {"native_value": 5.0})],
    )
    _push(device, [(13, 9), (31, 2)])
    assert entity._async_restore_allowed() is True
    await entity.async_added_to_hass()
    assert entity.native_value == 5.0
    assert entity._async_restore_allowed() is False
    await connect(coordinator)
    _push(device, [(13, 4)])
    assert entity.native_value == 4


async def test_stored_point_blocks_restore_without_repeat_reports(
    hass: HomeAssistant,
) -> None:
    """A sensor without the flag still yields once the data point exists."""
    device, coordinator, _product = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="ggq", product_id="jntxv3q4")
    )
    product = get_device_product_info(device)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == 112
    )
    assert mapping.repeat_reports is False
    assert mapping.restore is True
    entity = TuyaBLESensor(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.entity_id = "sensor.ggq_operation"
    mock_restore_cache_with_extra_data(
        hass,
        [(State(entity.entity_id, "idle"), {"native_value": "idle"})],
    )
    assert entity._async_restore_allowed() is True
    _push(device, [(112, 0)])
    assert entity._async_restore_allowed() is False
    await entity.async_added_to_hass()
    assert entity.native_value is None
    _push(device, [(112, 1)])
    assert entity.native_value == 1
    assert entity.native_value != "idle"


async def test_signed_event_time_rejects_a_replayed_unlock(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A signed unlock-only packet keeps its event time and is not republished."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    signed = int(time.time()) - 600
    with caplog.at_level(logging.WARNING):
        device._handle_receive_sign_time_dp(1, _sign_time_payload([(13, 42)], signed))
        await asyncio.sleep(0)
    stored = device.datapoints[13]
    assert stored is not None
    assert stored.timestamp == float(signed)
    assert entity.native_value == 7
    assert forced == [False]
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Ignoring unlock report for data point 13" in message for message in messages
    )
    assert any("device clock is" in message for message in messages)
    assert all("42" not in message for message in messages)


async def test_stale_shared_packet_is_logged_by_the_lowest_id(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One stale packet is one warning, written by the lowest data point id."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    signed = int(time.time()) - 600
    with caplog.at_level(logging.WARNING):
        device._handle_receive_sign_time_dp(
            1, _sign_time_payload([(12, 3), (13, 42)], signed)
        )
        await asyncio.sleep(0)
    assert entity.native_value == 7
    assert forced == [False]
    assert "Ignoring unlock report" not in caplog.text


async def test_fresh_signed_event_time_is_a_live_unlock(hass: HomeAssistant) -> None:
    """A recent signed event time is the press, not the moment the packet arrived."""
    entity, device, forced = await _listening(
        hass, "jtmspro", "cwbkvo2r", 13, restored=1.0
    )
    signed = int(time.time()) - 30
    device._handle_receive_sign_time_dp(1, _sign_time_payload([(13, 3)], signed))
    await asyncio.sleep(0)
    stored = device.datapoints[13]
    assert stored is not None
    assert stored.timestamp == float(signed)
    assert entity.native_value == 3
    assert forced == [True]


async def test_fresh_unix_time_is_a_live_unlock(hass: HomeAssistant) -> None:
    """A current unix event time is published, including over a restored id."""
    entity, device, forced = await _listening(
        hass, "jtmspro", "cwbkvo2r", 13, restored=1.0
    )
    _push(device, [(13, 3)], timestamp=time.time())
    assert entity.native_value == 3
    assert forced == [True]


async def test_live_batch_without_a_stored_datapoint_is_ignored(
    hass: HomeAssistant,
) -> None:
    """A batch that names an unlock id with no stored point publishes nothing."""
    entity, _device, _forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    entity.coordinator.last_updates = (SimpleNamespace(dp_id=13),)  # type: ignore[assignment]
    entity._apply_repeat_report()
    assert entity.native_value is None
    assert entity._attr_force_update is False


async def test_repeat_sensor_follows_coordinator_and_when(
    hass: HomeAssistant,
) -> None:
    """Availability stays with the coordinator and any when handler."""
    entity, _device, _forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    assert entity.available is True
    entity.coordinator._disconnected = True
    assert entity.available is False
    entity.coordinator._disconnected = False
    assert entity.available is True
    entity._mapping = replace(
        entity._mapping, is_available=lambda _sensor, _product: False
    )
    assert entity.available is False
    entity._mapping = replace(
        entity._mapping, is_available=lambda _sensor, _product: True
    )
    assert entity.available is True
    other, _other_device, _other_forced = await _listening(
        hass, "jtmspro", "dappsdq4", 12
    )
    other.coordinator._disconnected = True
    assert other.available is False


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
    hass: HomeAssistant,
    category: str,
    product_id: str,
    dp_id: int,
    restored: float | None = None,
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
    entity.entity_id = f"sensor.{category}_{product_id}_{dp_id}"
    if restored is not None:
        mock_restore_cache_with_extra_data(
            hass,
            [(State(entity.entity_id, str(restored)), {"native_value": restored})],
        )
    forced: list[bool] = []

    def _record_write() -> None:
        forced.append(entity._attr_force_update)

    writer = patch.object(entity, "async_write_ha_state", side_effect=_record_write)
    writer.start()
    entity.async_on_remove(writer.stop)
    await entity.async_added_to_hass()
    if restored is not None:
        assert entity.native_value == restored
    # The first packet also marks the link connected and writes state before
    # the report batch is visible. Connect first so later assertions see only
    # the data-point packet.
    await connect(coordinator)
    forced.clear()
    return entity, device, forced


def _push(
    device: TuyaBLEDevice,
    updates: list[tuple[int, int]],
    timestamp: float = 1000.0,
) -> None:
    """Deliver one packet of integer data points through the coordinator."""
    points = []
    for dp_id, value in updates:
        device.datapoints.update_from_device(
            dp_id,
            timestamp,
            0,
            TuyaBLEDataPointType.DT_VALUE,
            value,
            None,
        )
        datapoint = device.datapoints[dp_id]
        assert datapoint is not None
        points.append(datapoint)
    device._fire_callbacks(points)


def _sign_time_payload(points: list[tuple[int, int]], timestamp: int) -> bytes:
    """Build a signed timestamped report body for the given value data points."""
    body = pack(">HB", 1, 0) + pack(">BI", 1, timestamp)
    for dp_id, value in points:
        body += pack(">BBBi", dp_id, TuyaBLEDataPointType.DT_VALUE.value, 4, value)
    return body


async def test_unrepresentable_value_does_not_republish_the_previous_id(
    hass: HomeAssistant,
) -> None:
    """A value the sensor cannot store is not published as the previous user."""
    entity, device, _forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    device.datapoints.update_from_device(
        13,
        time.time(),
        0,
        TuyaBLEDataPointType.DT_VALUE,
        "abc",
        None,
    )
    companion = device.datapoints.update_from_device(
        12,
        time.time(),
        0,
        TuyaBLEDataPointType.DT_VALUE,
        1,
        None,
    )
    point = device.datapoints[13]
    assert point is not None
    entity.coordinator.last_updates = (companion, point)
    entity._apply_repeat_report()
    assert entity.native_value == 7
    assert entity._attr_force_update is False
    device.datapoints.update_from_device(
        13,
        time.time(),
        0,
        TuyaBLEDataPointType.DT_STRING,
        "xyz",
        None,
    )
    point = device.datapoints[13]
    assert point is not None
    entity.coordinator.last_updates = (companion, point)
    entity._apply_repeat_report()
    assert entity.native_value == "xyz"
    assert entity._attr_force_update is True
