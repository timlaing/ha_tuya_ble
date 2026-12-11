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
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode
from tests.conftest import build_context, connect, make_credentials
from tests.protocol_harness import ProtocolHarness, encrypt_payload, frame_packet0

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
        assert mapping.repeat_report_priority == (12, 13, 14, 15, 19)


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


async def test_one_unlock_method_publishes_per_packet(
    hass: HomeAssistant,
) -> None:
    """A packet of only unlock ids still fires one method, not the stale companion."""
    entities, device, forced = await _listening_many(
        hass, "jtmspro", "cwbkvo2r", (12, 13)
    )
    _push(device, [(12, 3), (13, 7)])
    # Both ids are new, so the descriptor order picks the primary.
    assert entities[12].native_value == 3
    assert entities[13].native_value is None
    assert forced[12] == [True]
    assert forced[13] == [False]
    for writes in forced.values():
        writes.clear()
    _push(device, [(12, 3), (13, 8)])
    # Only the password id changed: the cached fingerprint id stays silent.
    assert entities[12].native_value == 3
    assert entities[13].native_value == 8
    assert forced[12] == [False]
    assert forced[13] == [True]
    for writes in forced.values():
        writes.clear()
    _push(device, [(12, 3), (13, 8)])
    # Nothing changed: a same-user repeat still fires exactly one method.
    assert forced[12] == [True]
    assert forced[13] == [False]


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


async def test_restored_value_survives_a_status_dump_before_setup(
    hass: HomeAssistant,
) -> None:
    """A status report that landed before setup does not block restore."""
    entity, device, forced = await _listening(
        hass,
        "jtmspro",
        "cwbkvo2r",
        13,
        restored=1.0,
        pre_report=[(13, 9), (31, 2)],
    )
    assert entity.native_value == 1.0
    forced.clear()
    _push(device, [(13, 9), (31, 2)])
    assert entity.native_value == 1.0
    assert forced == [False]
    forced.clear()
    _push(device, [(13, 4)])
    assert entity.native_value == 4
    assert forced == [True]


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


async def test_stale_unix_time_is_not_a_live_unlock(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unlock-only packet timestamped minutes ago is a replay, not a press."""
    entity, device, forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    _push(device, [(13, 7)])
    forced.clear()
    with caplog.at_level(logging.DEBUG):
        _push(device, [(13, 8)], timestamp=time.time() - 600)
    assert entity.native_value == 7
    assert forced == [False]
    # A dropped real unlock must be visible in the log, not silent.
    assert "seconds old" in caplog.text


async def test_fresh_unix_time_is_a_live_unlock(hass: HomeAssistant) -> None:
    """A current unix event time is published, including over a restored id."""
    entity, device, forced = await _listening(
        hass, "jtmspro", "cwbkvo2r", 13, restored=1.0
    )
    _push(device, [(13, 3)], timestamp=time.time())
    assert entity.native_value == 3
    assert forced == [True]


async def test_stale_signed_unlock_report_is_not_published(
    hass: HomeAssistant,
) -> None:
    """A signed timestamped replay is judged by its event time, not arrival."""
    harness = ProtocolHarness()
    await harness.register_notify()
    harness.device._device_info = make_credentials(
        category="jtmspro", product_id="cwbkvo2r"
    )
    coordinator = TuyaBLECoordinator(hass, harness.device)
    product = get_device_product_info(harness.device)
    mapping = next(
        item
        for item in sensor.get_mapping_by_device(harness.device)
        if item.dp_id == 13
    )
    entity = TuyaBLESensor(hass, coordinator, harness.device, product, mapping)
    entity.hass = hass
    entity.entity_id = "sensor.fb61_signed"
    forced: list[bool] = []

    def _record_write() -> None:
        forced.append(entity._attr_force_update)

    writer = patch.object(entity, "async_write_ha_state", side_effect=_record_write)
    writer.start()
    entity.async_on_remove(writer.stop)
    await entity.async_added_to_hass()
    await connect(coordinator)
    forced.clear()
    event_time = int(time.time()) - 600
    # A signed timestamped report: seq/flags, timestamp type 1 (seconds), DP 13.
    datapoint = pack(">BBBi", 13, TuyaBLEDataPointType.DT_VALUE.value, 4, 7)
    data = pack(">HB", 0, 1) + pack(">B", 1) + pack(">I", event_time) + datapoint
    session_key = harness.device._session_key
    assert session_key is not None
    message = frame_packet0(
        encrypt_payload(
            session_key, 5, 1, 0, TuyaBLECode.FUN_RECEIVE_SIGN_TIME_DP, data
        )
    )
    harness.notify(message)
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(harness.device._send_response_tasks))
    stored = harness.device.datapoints[13]
    assert stored is not None
    assert stored.timestamp == event_time
    assert entity.native_value is None
    assert forced == [False]
    await coordinator.async_shutdown()


async def test_live_batch_without_a_stored_datapoint_is_ignored(
    hass: HomeAssistant,
) -> None:
    """A batch that names an unlock id with no stored point publishes nothing."""
    entity, _device, _forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    entity.coordinator.last_updates = (
        SimpleNamespace(dp_id=13, changed_by_device=False, report_revision=2),
    )  # type: ignore[assignment]
    entity._apply_repeat_report()
    assert entity.native_value is None
    assert entity._attr_force_update is False


async def test_fb61_sensor_stays_available_during_a_link_drop(
    hass: HomeAssistant,
) -> None:
    """A dropped link keeps the last user id until the coordinator gives up."""
    entity, _device, _forced = await _listening(hass, "jtmspro", "cwbkvo2r", 13)
    entity.coordinator._async_handle_disconnect()
    assert entity.available is True
    unsub = entity.coordinator._unsub_disconnect
    assert unsub is not None
    unsub()
    entity.coordinator._set_disconnected(None)
    assert entity.available is False


async def test_fb61_restored_value_is_available_before_the_first_connection(
    hass: HomeAssistant,
) -> None:
    """A restored user id stays visible while the device may still be asleep."""
    device, coordinator, product = _fb61(hass)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == 13
    )
    entity = TuyaBLESensor(hass, coordinator, device, product, mapping)
    entity.hass = hass
    entity.entity_id = "sensor.fb61_restored"
    mock_restore_cache_with_extra_data(
        hass, [(State(entity.entity_id, "1.0"), {"native_value": 1.0})]
    )
    await entity.async_added_to_hass()
    assert entity.native_value == 1.0
    assert entity.available is True
    await connect(coordinator)
    entity.coordinator._async_handle_disconnect()
    unsub = entity.coordinator._unsub_disconnect
    assert unsub is not None
    unsub()
    entity.coordinator._set_disconnected(None)
    assert entity.available is False


async def test_fb61_repeat_sensor_honours_the_when_handler(
    hass: HomeAssistant,
) -> None:
    """An availability predicate still applies to an opted-in unlock sensor."""
    device, coordinator, product = _fb61(hass)
    mapping = next(
        item for item in sensor.get_mapping_by_device(device) if item.dp_id == 13
    )
    mapping = replace(mapping, is_available=lambda _entity, _product: False)
    entity = TuyaBLESensor(hass, coordinator, device, product, mapping)
    entity.hass = hass
    await entity.async_added_to_hass()
    await connect(coordinator)
    assert entity.available is False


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
    pre_report: list[tuple[int, int]] | None = None,
) -> tuple[TuyaBLESensor, TuyaBLEDevice, list[bool]]:
    """Subscribe one real sensor and record force_update at each state write."""
    entities, device, forced = await _listening_many(
        hass,
        category,
        product_id,
        (dp_id,),
        restored=restored,
        pre_report=pre_report,
    )
    return entities[dp_id], device, forced[dp_id]


async def _listening_many(
    hass: HomeAssistant,
    category: str,
    product_id: str,
    dp_ids: tuple[int, ...],
    restored: float | None = None,
    pre_report: list[tuple[int, int]] | None = None,
) -> tuple[dict[int, TuyaBLESensor], TuyaBLEDevice, dict[int, list[bool]]]:
    """Subscribe several real sensors sharing one device and coordinator."""
    device, coordinator, _product = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category=category, product_id=product_id)
    )
    product = get_device_product_info(device)
    if pre_report is not None:
        # A status request can land before the platform adds its entities.
        _push(device, pre_report)
    entities: dict[int, TuyaBLESensor] = {}
    forced: dict[int, list[bool]] = {}
    for dp_id in dp_ids:
        entities[dp_id], forced[dp_id] = await _add_listening_sensor(
            hass, coordinator, device, product, category, product_id, dp_id, restored
        )
    # The first packet also marks the link connected and writes state before
    # the report batch is visible. Connect first so later assertions see only
    # the data-point packet.
    await connect(coordinator)
    for writes in forced.values():
        writes.clear()
    return entities, device, forced


async def _add_listening_sensor(
    hass: HomeAssistant,
    coordinator: TuyaBLECoordinator,
    device: TuyaBLEDevice,
    product: TuyaBLEProductInfo,
    category: str,
    product_id: str,
    dp_id: int,
    restored: float | None,
) -> tuple[TuyaBLESensor, list[bool]]:
    """Subscribe one sensor and record force_update at each state write."""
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
    writes: list[bool] = []

    def _record_write() -> None:
        writes.append(entity._attr_force_update)

    writer = patch.object(entity, "async_write_ha_state", side_effect=_record_write)
    writer.start()
    entity.async_on_remove(writer.stop)
    await entity.async_added_to_hass()
    if restored is not None:
        assert entity.native_value == restored
    return entity, writes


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
