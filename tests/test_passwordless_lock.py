"""Cabinet key activation and confirmed command sequencing (issue 263)."""

# pylint: disable=protected-access
from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
import logging
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.lock import TuyaBLELock, get_mapping_by_device
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPointType,
    TuyaBLEDevice,
)
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode
from tests.conftest import EntityDevice, make_credentials, make_status_device
from tests.protocol_harness import ProtocolHarness, encrypt_payload, frame_packet0

RAW = TuyaBLEDataPointType.DT_RAW
SUCCESS = b"\x00\x00\x07"
REJECTED = b"\x01\x00\x07"
COMMAND_MODULE = "custom_components.tuya_ble.device_descriptors.handlers.lock.command"


@pytest.fixture(autouse=True)
def _fast_reply_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the bounded reply waits short so tests stay fast."""
    monkeypatch.setattr(f"{COMMAND_MODULE}._KEY_REPLY_QUIET_PERIOD", 0.01)
    monkeypatch.setattr(f"{COMMAND_MODULE}._KEY_REPLY_BUDGET", 0.05)


def _entity(hass: HomeAssistant, device: TuyaBLEDevice) -> TuyaBLELock:
    """Use the shipping cabinet descriptor and real coordinator/entity."""
    device.initialize_with_credentials(
        make_credentials(category="ms", product_id="gumrixyt")
    )
    product = get_device_product_info(device)
    device.datapoints.sensitive_ids = product.sensitive_dp_ids
    coordinator = TuyaBLECoordinator(hass, device)
    (mapping,) = get_mapping_by_device(device)
    entity = TuyaBLELock(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity


@pytest.fixture(name="cabinet")
async def cabinet_fixture(
    hass: HomeAssistant,
) -> AsyncIterator[tuple[TuyaBLELock, EntityDevice]]:
    """Build a cabinet whose transport records writes without Bluetooth I/O."""
    device = make_status_device(device_cls=EntityDevice)
    entity = _entity(hass, device)
    yield entity, device
    await entity.coordinator.async_shutdown()


def _report(
    device: TuyaBLEDevice,
    value: bytes | bool | int | str,
    dp_type: TuyaBLEDataPointType = RAW,
    dp_id: int = 60,
) -> None:
    """Deliver an actual device update and notify the registered consumers."""
    point = device.datapoints.update_from_device(dp_id, 1.0, 0, dp_type, value)
    device._fire_callbacks([point])


def _record(device: TuyaBLEDevice, ids: list[int]) -> dict[int, bytes]:
    """Capture actual outgoing wire values before a reply overwrites them."""
    result = {}
    for dp_id in ids:
        point = device.datapoints[dp_id]
        assert point is not None
        result[dp_id] = point.get_value()
    return result


async def _wait_for_sends(device: EntityDevice, count: int) -> None:
    """Wait for the transport to record *count* outgoing writes."""
    for _ in range(200):
        if len(device.sent) >= count:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"expected {count} sends, got {device.sent}")


@pytest.mark.parametrize("action", ["async_unlock", "async_open", "async_lock"])
async def test_key_activation_precedes_separate_command(
    cabinet: tuple[TuyaBLELock, EntityDevice], action: str
) -> None:
    """The wire flag activates the same key sent later in a separate command."""
    entity, device = cabinet
    writes: list[dict[int, bytes]] = []

    async def send(ids: list[int]) -> None:
        writes.append(_record(device, ids))
        if ids == [60]:
            _report(device, SUCCESS)

    with patch.object(device, "send_datapoints", side_effect=send):
        await getattr(entity, action)()
    assert [list(write) for write in writes] == [[60], [61]]
    setup, command = writes[0][60], writes[1][61]
    assert setup[:3] == b"\x01\x00\x07"
    assert len(setup) == 21
    assert int.from_bytes(setup[7:11]) - int.from_bytes(setup[3:7]) == 600
    assert setup[11:13] == b"\x00\x01"
    assert len(command) == 13
    assert command[:3] == (b"\x00" if action == "async_lock" else b"\x01") + b"\x00\x07"
    assert command[3:11] == setup[13:]
    assert setup[13:].isdigit()
    assert command[-2:] == b"\x00\x00"
    assert entity.is_locked is None


async def test_transport_ack_does_not_confirm_key(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """An acknowledgement alone must not send DP61; a fresh report releases it."""
    entity, device = cabinet
    task = asyncio.create_task(entity.async_unlock())
    try:
        await asyncio.sleep(0)
        assert device.sent == [[60]]
        assert not task.done()
        _report(device, SUCCESS)
        await task
        assert device.sent == [[60], [61]]
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.parametrize("reply", [REJECTED, b"\xff\x00\x07"])
async def test_rejected_key_never_sends_command(
    cabinet: tuple[TuyaBLELock, EntityDevice], reply: bytes
) -> None:
    """Failure and unknown statuses fail closed without replaying the key."""
    entity, device = cabinet
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        _report(device, reply)

    with (
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_unlock()
    assert writes == [[60]]


@pytest.mark.parametrize(
    ("replies", "accepted"),
    [
        ([SUCCESS, b"\x01\x00\x08"], True),
        ([b"\x00\x00\x08", SUCCESS], True),
        ([REJECTED, SUCCESS], False),
        ([SUCCESS, REJECTED], True),
    ],
)
async def test_batched_key_replies_use_each_immutable_snapshot(
    hass: HomeAssistant, replies: list[bytes], accepted: bool
) -> None:
    """The actual BLE parser must not hide an earlier matching reply."""
    harness = ProtocolHarness(protocol_version=3)
    entity = _entity(hass, harness.device)
    await harness.register_notify()
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            session_key = harness.device._session_key
            assert session_key is not None
            data = b"".join(
                bytes([60, RAW.value, len(reply)]) + reply for reply in replies
            )
            harness.notify(
                frame_packet0(
                    encrypt_payload(
                        session_key,
                        5,
                        1,
                        0,
                        TuyaBLECode.FUN_RECEIVE_DP,
                        data,
                    ),
                    protocol_version=3,
                )
            )

    with patch.object(harness.device, "send_datapoints", side_effect=send):
        if accepted:
            await entity.async_unlock()
            assert writes == [[60], [61]]
        else:
            with pytest.raises(HomeAssistantError):
                await entity.async_unlock()
            assert writes == [[60]]
    await harness.device.stop()
    await entity.coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("dp_type", "value"),
    [
        (RAW, b""),
        (RAW, b"\x00\x00"),
        (RAW, b"\x00\x00\x07extra"),
        (RAW, "\x00\x00\x07"),
        (RAW, b"000007"),
        (RAW, b"\\x00\\x00\\x07"),
        (RAW, b"%00%00%07"),
        (RAW, b"%2500%2500%2507"),
        (RAW, base64.b64encode(SUCCESS)),
        (RAW, base64.b64encode(base64.b64encode(SUCCESS))),
        (TuyaBLEDataPointType.DT_STRING, "\x00\x00\x07"),
        (TuyaBLEDataPointType.DT_BOOL, True),
        (TuyaBLEDataPointType.DT_VALUE, 7),
    ],
)
async def test_invalid_key_reply_is_not_decoded_or_exposed(
    cabinet: tuple[TuyaBLELock, EntityDevice],
    dp_type: TuyaBLEDataPointType,
    value: bytes | bool | int | str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed or encoded values cannot masquerade as raw success replies."""
    entity, device = cabinet
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        _report(device, value, dp_type)

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(HomeAssistantError) as error,
    ):
        await entity.async_unlock()
    assert writes == [[60]]
    assert str(error.value) == "Cabinet key setup failed; command was not sent."
    assert str(error.value).isprintable()
    assert "<redacted>" in caplog.text
    if isinstance(value, bytes) and value:
        assert repr(value) not in caplog.text
        assert value.hex() not in caplog.text


async def test_stale_wrong_member_and_unrelated_reports_do_not_confirm(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """Only a new matching reply completes setup; unrelated bytes stay intact."""
    entity, device = cabinet
    _report(device, SUCCESS)
    task = asyncio.create_task(entity.async_unlock())
    try:
        await asyncio.sleep(0)
        old_point = device.datapoints[60]
        assert old_point is not None
        device._fire_callbacks([old_point, old_point])
        _report(device, b"\x00\x00\x08")
        unrelated = b"%2500\\x00 Valid report"
        _report(device, unrelated, dp_id=8)
        await asyncio.sleep(0)
        assert device.sent == [[60]]
        assert not task.done()
        _report(device, SUCCESS)
        await task
        assert device.sent == [[60], [61]]
        point = device.datapoints[8]
        assert point is not None
        assert point.reported_value == unrelated
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "cancel", "transport"])
async def test_failed_setup_cleans_up_and_allows_a_fresh_retry(
    cabinet: tuple[TuyaBLELock, EntityDevice], failure: str
) -> None:
    """Every incomplete attempt releases listeners and its per-device lock."""
    entity, device = cabinet
    callbacks = list(device._callbacks)
    disconnect_callbacks = list(device._disconnected_callbacks)
    with patch(f"{COMMAND_MODULE}._KEY_SETUP_TIMEOUT", 0.01):
        if failure == "transport":
            with (
                patch.object(
                    device, "send_datapoints", side_effect=OSError("transport")
                ),
                pytest.raises(OSError),
            ):
                await entity.async_unlock()
        else:
            task = asyncio.create_task(entity.async_unlock())
            await asyncio.sleep(0)
            assert device.sent == [[60]]
            if failure == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                if failure == "disconnect":
                    device._fire_disconnected_callbacks()
                with pytest.raises(HomeAssistantError):
                    await task
    assert device._callbacks == callbacks
    assert device._disconnected_callbacks == disconnect_callbacks
    # An old acceptance arriving after the failure cannot approve the retry.
    _report(device, SUCCESS)
    device.sent.clear()
    retry = asyncio.create_task(entity.async_unlock())
    await _wait_for_sends(device, 1)  # the bounded drain of the stale reply ends
    assert device.sent == [[60]]
    assert not retry.done()
    _report(device, SUCCESS)
    await retry
    assert device.sent == [[60], [61]]
    assert device._callbacks == callbacks
    assert device._disconnected_callbacks == disconnect_callbacks


@pytest.mark.parametrize("failure", ["transport", "cancel"])
async def test_second_send_failure_does_not_poison_next_command(
    cabinet: tuple[TuyaBLELock, EntityDevice], failure: str
) -> None:
    """A failed DP61 write rolls back and frees the sequence for another call."""
    entity, device = cabinet
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            _report(device, SUCCESS)
        elif failure == "cancel":
            raise asyncio.CancelledError
        else:
            raise OSError("transport")

    with (
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(asyncio.CancelledError if failure == "cancel" else OSError),
    ):
        await entity.async_unlock()
    assert writes == [[60], [61]]
    point = device.datapoints[61]
    assert point is not None
    assert point.value == b""
    retry = asyncio.create_task(entity.async_unlock())
    await asyncio.sleep(0)
    _report(device, SUCCESS)
    await retry
    assert device.sent == [[60], [61]]


async def test_concurrent_commands_do_not_mix_keys(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """Two calls serialize whole pairs, with a fresh key generated per pair."""
    entity, device = cabinet
    writes: list[dict[int, bytes]] = []

    async def send(ids: list[int]) -> None:
        writes.append(_record(device, ids))

    with (
        patch.object(device, "send_datapoints", side_effect=send),
        patch(f"{COMMAND_MODULE}.randbelow", side_effect=[12345678, 87654321]),
    ):
        first = asyncio.create_task(entity.async_unlock())
        second = asyncio.create_task(entity.async_open())
        await asyncio.sleep(0)
        assert [list(write) for write in writes] == [[60]]
        _report(device, SUCCESS)
        await first
        await asyncio.sleep(0)
        assert [list(write) for write in writes] == [[60], [61], [60]]
        assert not second.done()
        _report(device, SUCCESS)
        await second
    assert [list(write) for write in writes] == [[60], [61], [60], [61]]
    assert writes[0][60][13:] == writes[1][61][3:11] == b"12345678"
    assert writes[2][60][13:] == writes[3][61][3:11] == b"87654321"


async def test_disconnect_after_key_reply_prevents_command(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A connection loss while the DP60 send finishes aborts the sequence."""
    entity, device = cabinet
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            _report(device, SUCCESS)
            device._fire_disconnected_callbacks()

    with (
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(HomeAssistantError) as error,
    ):
        await entity.async_unlock()
    assert error.value.translation_key == "lock_key_command_interrupted"
    assert writes == [[60]]


async def test_cancelling_a_queued_command_does_not_cancel_the_active_one(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A cancelled lock waiter makes no writes and leaves the active key intact."""
    entity, device = cabinet
    first = asyncio.create_task(entity.async_unlock())
    queued = asyncio.create_task(entity.async_open())
    await asyncio.sleep(0)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    assert device.sent == [[60]]
    _report(device, SUCCESS)
    await first
    assert device.sent == [[60], [61]]


async def test_different_devices_do_not_block_each_other(
    hass: HomeAssistant, cabinet: tuple[TuyaBLELock, EntityDevice]
) -> None:
    """A lock with no response cannot hold up another cabinet's command."""
    entity, device = cabinet
    other = make_status_device(address="AA:BB:CC:DD:EE:01", device_cls=EntityDevice)
    other_entity = _entity(hass, other)
    first = asyncio.create_task(entity.async_unlock())
    second = asyncio.create_task(other_entity.async_unlock())
    await asyncio.sleep(0)
    assert device.sent == other.sent == [[60]]
    _report(other, SUCCESS)
    await second
    assert not first.done()
    assert other.sent == [[60], [61]]
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await other_entity.coordinator.async_shutdown()


async def test_reply_while_key_write_is_queued_cannot_confirm_new_key(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A previous key's reply during another write is stale for the new setup."""
    entity, device = cabinet
    async with device.datapoints.apply_with_rollback([]):
        task = asyncio.create_task(entity.async_unlock())
        await asyncio.sleep(0)
        _report(device, SUCCESS)
        assert not device.sent
    try:
        await asyncio.sleep(0)
        assert device.sent == [[60]]
        assert not task.done()
        _report(device, SUCCESS)
        await task
        assert device.sent == [[60], [61]]
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_disconnect_while_second_write_is_queued_prevents_command(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """The disconnect observer must survive the shared write queue before DP61."""
    entity, device = cabinet
    device.datapoints.get_or_create(33, TuyaBLEDataPointType.DT_BOOL, False)
    writes: list[list[int]] = []
    occupied = asyncio.Event()
    release = asyncio.Event()

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [33]:
            occupied.set()
            await release.wait()

    with patch.object(device, "send_datapoints", side_effect=send):
        unlock = asyncio.create_task(entity.async_unlock())
        await asyncio.sleep(0)
        unrelated = asyncio.create_task(device.set_multiple_values({33: True}))
        await occupied.wait()
        _report(device, SUCCESS)
        await asyncio.sleep(0)
        device._fire_disconnected_callbacks()
        release.set()
        await unrelated
        with pytest.raises(HomeAssistantError):
            await unlock
    assert writes == [[60], [33]]


async def test_abandoned_setup_reply_is_drained_before_the_next_key(
    cabinet: tuple[TuyaBLELock, EntityDevice],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A late DP60 acceptance cannot confirm the next sequence."""
    entity, device = cabinet
    with (
        caplog.at_level(logging.DEBUG),
        patch(f"{COMMAND_MODULE}._KEY_SETUP_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_unlock()
    # The abandoned attempt's reply arrives only after it gave up.
    _report(device, SUCCESS)
    device.sent.clear()
    retry = asyncio.create_task(entity.async_unlock())
    await _wait_for_sends(device, 1)
    assert device.sent == [[60]]
    assert not retry.done()
    _report(device, SUCCESS)
    await retry
    assert device.sent == [[60], [61]]
    assert "Discarding queued key reply: result 0, member 7, 3 bytes" in caplog.text
    assert SUCCESS.hex() not in caplog.text
    assert repr(SUCCESS) not in caplog.text


async def test_rejected_setup_reply_is_drained_before_the_next_key(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A rejected setup can still be answered late; the retry drains it."""
    entity, device = cabinet
    attempts = 0

    async def send(ids: list[int]) -> None:
        nonlocal attempts
        if ids == [60]:
            attempts += 1
            if attempts == 1:
                _report(device, REJECTED)

    with (
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_unlock()
    device.sent.clear()
    retry = asyncio.create_task(entity.async_unlock())
    await asyncio.sleep(0)  # the retry is draining the abandoned revision
    _report(device, SUCCESS)  # the rejected setup's late acceptance
    await _wait_for_sends(device, 1)
    await asyncio.sleep(0.02)  # the late acceptance must not release DP61
    assert device.sent == [[60]]
    assert not retry.done()
    _report(device, SUCCESS)
    await retry
    assert device.sent == [[60], [61]]


@pytest.mark.parametrize(
    ("value", "dp_type"),
    [
        (b"\xde\xad\xbe\xef", RAW),
        (b"\x01\x00\x07", TuyaBLEDataPointType.DT_BITMAP),
        (True, TuyaBLEDataPointType.DT_BOOL),
    ],
)
async def test_malformed_abandoned_reply_is_drained_without_confirming(
    cabinet: tuple[TuyaBLELock, EntityDevice],
    caplog: pytest.LogCaptureFixture,
    value: bytes | bool,
    dp_type: TuyaBLEDataPointType,
) -> None:
    """A malformed queued DP60 reply is discarded and cannot confirm the next key."""
    entity, device = cabinet
    with (
        caplog.at_level(logging.DEBUG),
        patch(f"{COMMAND_MODULE}._KEY_SETUP_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_unlock()
    _report(device, value, dp_type)
    device.sent.clear()
    retry = asyncio.create_task(entity.async_unlock())
    await _wait_for_sends(device, 1)
    assert device.sent == [[60]]
    assert not retry.done()
    _report(device, SUCCESS)
    await retry
    assert device.sent == [[60], [61]]
    length = len(value) if isinstance(value, bytes) else 0
    assert f"Discarding queued key reply: malformed, {length} bytes" in caplog.text
    assert "Discarding queued key reply: result" not in caplog.text
    if isinstance(value, bytes) and value:
        assert value.hex() not in caplog.text
        assert repr(value) not in caplog.text


async def test_drain_failure_does_not_block_the_next_key(
    cabinet: tuple[TuyaBLELock, EntityDevice],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The drain is best effort: its own error must not stop the retry."""
    entity, device = cabinet
    with (
        patch(f"{COMMAND_MODULE}._KEY_SETUP_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_unlock()
    _report(device, SUCCESS)
    device.sent.clear()
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            f"{COMMAND_MODULE}._log_discarded_reply",
            side_effect=RuntimeError("drain"),
        ),
    ):
        retry = asyncio.create_task(entity.async_unlock())
        await _wait_for_sends(device, 1)
        assert device.sent == [[60]]
        _report(device, SUCCESS)
        await retry
    assert device.sent == [[60], [61]]
    assert "Draining queued key replies failed" in caplog.text


async def test_invalid_command_reply_rejects_the_unlock(
    cabinet: tuple[TuyaBLELock, EntityDevice],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-zero DP61 status fails the call instead of reporting success."""
    entity, device = cabinet
    invalid = b"\x02\x00\x07"
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            _report(device, SUCCESS)
        elif ids == [61]:
            _report(device, invalid, dp_id=61)

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(HomeAssistantError) as error,
    ):
        await entity.async_unlock()
    assert error.value.translation_key == "lock_key_rejected"
    assert writes == [[60], [61]]
    assert invalid.hex() not in caplog.text
    assert repr(invalid) not in caplog.text


async def test_stale_command_reply_does_not_reject_the_new_command(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """Only a DP61 reply newer than the command write is inspected."""
    entity, device = cabinet
    _report(device, b"\x02\x00\x07", dp_id=61)
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            _report(device, SUCCESS)
        elif ids == [61]:
            _report(device, SUCCESS, dp_id=61)

    with patch.object(device, "send_datapoints", side_effect=send):
        await entity.async_unlock()
    assert writes == [[60], [61]]


@pytest.mark.parametrize(
    ("follow_up", "rejected"),
    [(SUCCESS, False), (REJECTED, True)],
)
async def test_malformed_command_reply_does_not_reject_the_unlock(
    cabinet: tuple[TuyaBLELock, EntityDevice],
    follow_up: bytes,
    rejected: bool,
) -> None:
    """A malformed DP61 report is skipped; the next valid reply is read."""
    entity, device = cabinet
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            _report(device, SUCCESS)
        elif ids == [61]:
            _report(device, b"\x00\x00", dp_id=61)
            _report(device, follow_up, dp_id=61)

    with patch.object(device, "send_datapoints", side_effect=send):
        if rejected:
            with pytest.raises(HomeAssistantError) as error:
                await entity.async_unlock()
            assert error.value.translation_key == "lock_key_rejected"
        else:
            await entity.async_unlock()
    assert writes == [[60], [61]]


async def test_command_reply_while_write_is_queued_is_not_checked(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """The DP61 baseline is taken after the shared write lock, as for DP60."""
    entity, device = cabinet
    device.datapoints.get_or_create(33, TuyaBLEDataPointType.DT_BOOL, False)
    writes: list[list[int]] = []
    setup_sent = asyncio.Event()
    unrelated_occupied = asyncio.Event()
    release_setup = asyncio.Event()
    release_unrelated = asyncio.Event()

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            _report(device, SUCCESS)
            setup_sent.set()
            await release_setup.wait()
        elif ids == [33]:
            unrelated_occupied.set()
            await release_unrelated.wait()
        elif ids == [61]:
            _report(device, SUCCESS, dp_id=61)

    with patch.object(device, "send_datapoints", side_effect=send):
        unlock = asyncio.create_task(entity.async_unlock())
        await setup_sent.wait()
        unrelated = asyncio.create_task(device.set_multiple_values({33: True}))
        await asyncio.sleep(0)  # the unrelated write queues on the shared lock
        release_setup.set()
        await unrelated_occupied.wait()
        _report(device, b"\x02\x00\x07", dp_id=61)
        release_unrelated.set()
        await unrelated
        await unlock
    assert writes == [[60], [33], [61]]


async def test_command_is_sent_as_raw_after_a_bitmap_report(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A DP61 report's type cannot change the type of the outgoing command."""
    entity, device = cabinet
    sent_types: list[TuyaBLEDataPointType] = []
    cached_types: list[TuyaBLEDataPointType] = []

    async def send(ids: list[int]) -> None:
        if ids == [60]:
            _report(device, SUCCESS)
            _report(device, b"\x00\x00\x07", TuyaBLEDataPointType.DT_BITMAP, dp_id=61)
        elif ids == [61]:
            point = device.datapoints[61]
            assert point is not None
            sent_types.append(point.send_type)
            cached_types.append(point.dp_type)
            _report(device, SUCCESS, dp_id=61)

    with patch.object(device, "send_datapoints", side_effect=send):
        await entity.async_unlock()
    assert sent_types == [RAW]
    # The report type stays what the device sent; only the wire type changes.
    assert cached_types == [TuyaBLEDataPointType.DT_BITMAP]


async def test_failed_command_send_restores_a_bool_report(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A failed DP61 write restores the reported value, not a format error."""
    entity, device = cabinet

    async def send(ids: list[int]) -> None:
        if ids == [60]:
            _report(device, SUCCESS)
            _report(device, True, TuyaBLEDataPointType.DT_BOOL, dp_id=61)
        elif ids == [61]:
            raise OSError("transport")

    with (
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(OSError),
    ):
        await entity.async_unlock()
    point = device.datapoints[61]
    assert point is not None
    assert point.value is True
    assert point.dp_type is TuyaBLEDataPointType.DT_BOOL


async def test_setup_retry_is_sent_as_raw_after_a_bool_report(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A wrong-type DP60 report cannot block the retry, which still sends RAW."""
    entity, device = cabinet
    sent_types: list[TuyaBLEDataPointType] = []
    attempts = 0

    async def send(ids: list[int]) -> None:
        nonlocal attempts
        if ids != [60]:
            return
        attempts += 1
        point = device.datapoints[60]
        assert point is not None
        sent_types.append(point.send_type)
        if attempts == 1:
            _report(device, True, TuyaBLEDataPointType.DT_BOOL)
        else:
            _report(device, SUCCESS)

    with patch.object(device, "send_datapoints", side_effect=send):
        with pytest.raises(HomeAssistantError):
            await entity.async_unlock()
        point = device.datapoints[60]
        assert point is not None
        assert point.dp_type is TuyaBLEDataPointType.DT_BOOL
        await entity.async_unlock()
    assert sent_types == [RAW, RAW]


async def test_reconnect_without_disconnect_callback_prevents_command(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A replaced session aborts the pair even if no disconnect callback fired."""
    entity, device = cabinet
    writes: list[list[int]] = []

    async def send(ids: list[int]) -> None:
        writes.append(ids)
        if ids == [60]:
            _report(device, SUCCESS)
            device._connection_generation += 1

    with (
        patch.object(device, "send_datapoints", side_effect=send),
        pytest.raises(HomeAssistantError) as error,
    ):
        await entity.async_unlock()
    assert error.value.translation_key == "lock_key_command_interrupted"
    assert writes == [[60]]


async def test_cancelled_setup_reply_is_drained_before_the_next_key(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A DP60 acceptance for a cancelled attempt cannot confirm the retry."""
    entity, device = cabinet
    task = asyncio.create_task(entity.async_unlock())
    await asyncio.sleep(0)
    assert device.sent == [[60]]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    device.sent.clear()
    retry = asyncio.create_task(entity.async_unlock())
    await asyncio.sleep(0)  # the retry is draining the abandoned revision
    _report(device, SUCCESS)  # the cancelled attempt's late acceptance
    await _wait_for_sends(device, 1)
    await asyncio.sleep(0.02)  # the late acceptance must not release DP61
    assert device.sent == [[60]]
    assert not retry.done()
    _report(device, SUCCESS)
    await retry
    assert device.sent == [[60], [61]]


async def test_cancelled_drain_keeps_the_abandoned_reply_for_the_next_key(
    cabinet: tuple[TuyaBLELock, EntityDevice],
) -> None:
    """A cancelled drain does not forget the reply it has not consumed yet."""
    entity, device = cabinet
    with (
        patch(f"{COMMAND_MODULE}._KEY_SETUP_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_unlock()
    retry = asyncio.create_task(entity.async_unlock())
    await asyncio.sleep(0)  # the retry starts draining, then is cancelled
    retry.cancel()
    with pytest.raises(asyncio.CancelledError):
        await retry
    device.sent.clear()
    third = asyncio.create_task(entity.async_unlock())
    await asyncio.sleep(0)
    _report(device, SUCCESS)  # the abandoned attempt's acceptance
    await _wait_for_sends(device, 1)
    await asyncio.sleep(0.02)  # the abandoned acceptance must not release DP61
    assert device.sent == [[60]]
    assert not third.done()
    _report(device, SUCCESS)
    await third
    assert device.sent == [[60], [61]]
