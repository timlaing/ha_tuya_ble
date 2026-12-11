"""Unit tests for the Tuya BLE data coordinator."""
# pylint: disable=protected-access
# The tests deliberately set up device/coordinator internals as test setup
# state, which is sanctioned by the project's test conventions.

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from struct import pack
from typing import cast
from unittest.mock import patch

from bleak.exc import BleakError
from homeassistant.core import Event, HomeAssistant
import pytest

from custom_components.tuya_ble.const import (
    FINGERBOT_BUTTON_EVENT,
    SET_DISCONNECTED_DELAY,
)
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.devices import TuyaBLEProductInfo
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPoint,
    TuyaBLEDataPointType,
    TuyaBLEDevice,
)
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode
from tests.conftest import (
    StatusRecordingDevice,
    make_credentials,
    make_device,
    make_product_info,
    make_status_device,
)
from tests.protocol_harness import (
    ProtocolHarness,
    encrypt_payload,
    frame_packet0,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"


def session_key(harness: ProtocolHarness) -> bytes:
    """Return the device session key."""
    assert harness.device._session_key is not None
    return harness.device._session_key


class _PendingStatusDevice(StatusRecordingDevice):
    """Device double whose status request never completes."""

    async def update(self) -> None:
        """Stay in flight so a test can observe the pending task."""
        await asyncio.Event().wait()


class _FailingStatusDevice(StatusRecordingDevice):
    """Device double whose status request fails like a dropped BLE link."""

    async def update(self) -> None:
        """Fail the way the protocol layer does after a transient BLE drop."""
        self.status_requests.append(1)
        raise BleakError("communication failed")


def _make_failing_coord(
    hass: HomeAssistant,
) -> tuple[TuyaBLECoordinator, TuyaBLEDevice]:
    """Build a coordinator whose device fails every status request."""
    device = make_status_device(device_cls=_FailingStatusDevice)
    device._device_info = make_credentials()
    return TuyaBLECoordinator(hass, device), device


def _make_coord(
    hass: HomeAssistant, pending: bool = False
) -> tuple[TuyaBLECoordinator, TuyaBLEDevice]:
    """Build a coordinator and device wired together for tests."""
    device = make_status_device(
        device_cls=_PendingStatusDevice if pending else StatusRecordingDevice
    )
    device._device_info = make_credentials()
    return TuyaBLECoordinator(hass, device), device


def _fingerbot_product(manual_control: int) -> TuyaBLEProductInfo:
    """Return a product info carrying fingerbot specs with manual control."""
    return make_product_info(
        name="Fingerbot", mode=2, switch=1, manual_control=manual_control
    )


def test_initial_state_disconnected(hass: HomeAssistant) -> None:
    """Verify the coordinator starts disconnected."""
    coordinator, _ = _make_coord(hass)
    assert coordinator.connected is False


def test_connect_transition_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Log the disconnected -> connected transition, not every subsequent update."""
    coordinator, _ = _make_coord(hass)

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_connect()

    assert coordinator.connected is True
    assert f"{ADDRESS}: Connected" in caplog.text

    caplog.clear()
    coordinator._async_handle_connect()
    assert "Connected" not in caplog.text


def test_connect_cancels_pending_disconnect(
    hass: HomeAssistant,
) -> None:
    """Connecting again cancels the pending delayed disconnect."""
    coordinator, _ = _make_coord(hass)
    cancelled: list[bool] = []

    coordinator._unsub_disconnect = lambda: cancelled.append(True)
    coordinator._async_handle_connect()

    assert cancelled == [True]


async def test_connect_requests_device_status(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A fresh connection asks the device for the data points it still holds."""
    coordinator, device = _make_coord(hass)

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_connect()
    await hass.async_block_till_done()

    assert cast(StatusRecordingDevice, device).status_requests == [1]
    assert f"{ADDRESS}: Requesting device status" in caplog.text


async def test_connect_without_transition_skips_status_request(
    hass: HomeAssistant,
) -> None:
    """Only the disconnected -> connected edge triggers the status request."""
    coordinator, device = _make_coord(hass)

    coordinator._async_handle_connect()
    await hass.async_block_till_done()
    coordinator._async_handle_connect()
    await hass.async_block_till_done()

    assert cast(StatusRecordingDevice, device).status_requests == [1]


async def test_connect_cancels_unfinished_status_request(
    hass: HomeAssistant,
) -> None:
    """A status request left running is cancelled by the next connection."""
    coordinator, _device = _make_coord(hass, pending=True)
    coordinator._async_handle_connect()
    first = coordinator._status_task
    assert first is not None

    coordinator._disconnected = True
    coordinator._async_handle_connect()
    await asyncio.sleep(0)

    assert coordinator._status_task is not first
    assert first.cancelled()
    await coordinator.async_shutdown()


async def test_shutdown_cancels_status_request(hass: HomeAssistant) -> None:
    """Tearing the coordinator down cancels an outstanding status request."""
    coordinator, _device = _make_coord(hass, pending=True)
    coordinator._async_handle_connect()
    task = coordinator._status_task
    assert task is not None

    await coordinator.async_shutdown()

    assert coordinator._status_task is None
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_failed_status_request_is_consumed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing status request is retrieved, not reported as unretrieved."""
    coordinator, _device = _make_failing_coord(hass)

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_connect()
    await hass.async_block_till_done()

    assert coordinator._status_task is not None
    assert coordinator._status_task.done()
    assert coordinator._status_task.exception() is not None
    assert "Status request failed: BleakError" in caplog.text
    assert "was never retrieved" not in caplog.text


async def test_completed_status_request_is_not_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A status request that answers normally is silent."""
    coordinator, _device = _make_coord(hass)

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_connect()
    await hass.async_block_till_done()

    assert coordinator._status_task is not None
    assert coordinator._status_task.exception() is None
    assert "Status request failed" not in caplog.text


async def test_cancelled_status_request_is_not_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Cancelling an in-flight status request does not log a failure."""
    coordinator, _device = _make_coord(hass, pending=True)
    caplog.set_level(logging.DEBUG)

    coordinator._async_handle_connect()
    task = coordinator._status_task
    assert task is not None
    task.cancel()
    await asyncio.sleep(0)
    await coordinator.async_shutdown()

    assert "Status request failed" not in caplog.text


async def test_connect_writes_status_request_over_the_wire(
    hass: HomeAssistant,
) -> None:
    """End to end: a notification driven connect puts a status request on BLE."""
    harness = ProtocolHarness()
    await harness.register_notify()
    harness.device._device_info = make_credentials(category="wk", product_id="drlajpqc")
    coordinator = TuyaBLECoordinator(hass, harness.device)

    frame = frame_packet0(
        encrypt_payload(
            session_key(harness),
            5,
            1,
            0,
            TuyaBLECode.FUN_RECEIVE_DP,
            pack(">BBB", 102, TuyaBLEDataPointType.DT_VALUE.value, 2) + b"\x00\x15",
        )
    )
    response = frame_packet0(
        encrypt_payload(
            session_key(harness),
            5,
            1,
            1,
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS,
            b"\x00",
        )
    )

    harness.notify(frame)
    await asyncio.sleep(0)
    harness.notify(response)
    await hass.async_block_till_done()

    assert coordinator.connected is True
    assert harness.writes()


def test_update_batch_logs_data_point_ids(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The update log reports how many data points arrived and which ones."""
    coordinator, device = _make_coord(hass)
    datapoints = device.datapoints
    updates = [
        datapoints.get_or_create(1, TuyaBLEDataPointType.DT_BOOL),
        datapoints.get_or_create(2, TuyaBLEDataPointType.DT_BOOL),
    ]

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(updates)

    assert f"{ADDRESS}: Received update with 2 data point(s): [1, 2]" in caplog.text


def test_update_batch_logs_empty_batch(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty update batch is still traced."""
    coordinator, _ = _make_coord(hass)

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update([])

    assert f"{ADDRESS}: Received update with 0 data point(s): []" in caplog.text


async def test_fingerbot_event_is_logged_and_fired(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Fire and log the fingerbot button event for a changed switch data point."""
    coordinator, device = _make_coord(hass)
    device.datapoints.update_from_device(
        1, 1000.0, 0, TuyaBLEDataPointType.DT_BOOL, False
    )
    device.datapoints.update_from_device(
        1, 1001.0, 0, TuyaBLEDataPointType.DT_BOOL, True
    )
    update = device.datapoints[1]
    assert update is not None
    captured: list[Event] = []
    hass.bus.async_listen(FINGERBOT_BUTTON_EVENT, captured.append)

    caplog.set_level(logging.DEBUG)
    with patch(
        "custom_components.tuya_ble.coordinator.get_device_product_info",
        return_value=_fingerbot_product(manual_control=7),
    ):
        coordinator._async_handle_update([update])
    await hass.async_block_till_done()

    assert f"{ADDRESS}: Fingerbot button event for data point 1" in caplog.text
    assert len(captured) == 1


def test_idle_timeout_marks_disconnected(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The idle timeout callback flips the coordinator back to disconnected."""
    coordinator, _ = _make_coord(hass)
    coordinator._async_handle_connect()
    assert coordinator.connected is True

    caplog.set_level(logging.DEBUG)
    coordinator._set_disconnected(None)

    assert coordinator.connected is False
    assert f"{ADDRESS}: Idle timeout, marked as disconnected" in caplog.text


async def test_disconnect_schedules_delayed_transition(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A disconnect schedules, but does not immediately apply, the transition."""
    coordinator, _ = _make_coord(hass)
    coordinator._async_handle_connect()

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_disconnect()

    assert (
        f"{ADDRESS}: Disconnected, marking as disconnected in "
        f"{SET_DISCONNECTED_DELAY}s" in caplog.text
    )
    assert coordinator.connected is True
    assert coordinator._unsub_disconnect is not None
    await coordinator.async_shutdown()


async def test_second_disconnect_is_skipped(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A second disconnect while one is pending does not reschedule the timer."""
    coordinator, _ = _make_coord(hass)
    coordinator._async_handle_connect()
    coordinator._async_handle_disconnect()
    scheduled = coordinator._unsub_disconnect

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_disconnect()

    assert f"{ADDRESS}: Already scheduled to disconnect, skipping" in caplog.text
    assert coordinator._unsub_disconnect is scheduled
    await coordinator.async_shutdown()


async def test_scheduled_disconnect_fires_after_delay(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Firing the scheduled handler disconnects and clears the pending timer."""
    coordinator, _ = _make_coord(hass)
    coordinator._async_handle_connect()
    coordinator._async_handle_disconnect()
    assert coordinator._unsub_disconnect is not None
    cancel_timer = coordinator._unsub_disconnect

    caplog.set_level(logging.DEBUG)
    coordinator._set_disconnected(None)

    assert coordinator.connected is False
    assert coordinator._unsub_disconnect is None
    cancel_timer()
    await coordinator.async_shutdown()


async def test_shutdown_cancels_pending_disconnect(
    hass: HomeAssistant,
) -> None:
    """Shutting the coordinator down cancels a pending delayed disconnect."""
    coordinator, _ = _make_coord(hass)
    coordinator._async_handle_connect()
    coordinator._async_handle_disconnect()
    assert coordinator._unsub_disconnect is not None

    await coordinator.async_shutdown()

    assert coordinator._unsub_disconnect is None


async def test_shutdown_without_pending_disconnect(
    hass: HomeAssistant,
) -> None:
    """Shutting down with nothing pending is a no-op."""
    coordinator, _ = _make_coord(hass)

    await coordinator.async_shutdown()

    assert coordinator._unsub_disconnect is None


def _coord_with_product(
    hass: HomeAssistant, category: str, product_id: str
) -> tuple[TuyaBLECoordinator, TuyaBLEDevice]:
    """Build a coordinator for a device with the given product identity."""
    device = make_device()
    device._device_info = make_credentials(category=category, product_id=product_id)
    return TuyaBLECoordinator(hass, device), device


def _receive(
    device: TuyaBLEDevice,
    dp_id: int,
    dp_type: TuyaBLEDataPointType,
    value: bytes | bool | int | str,
    raw: bytes,
) -> list[TuyaBLEDataPoint]:
    """Feed a data point in as if the device had reported it, returning the batch."""
    device.datapoints.update_from_device(dp_id, 1.0, 0, dp_type, value, raw)
    dp = device.datapoints[dp_id]
    assert dp is not None
    return [dp]


def test_unmapped_dp_is_reported_with_raw_bytes(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unsupported data point is reported with context and the wire bytes."""
    coordinator, device = _coord_with_product(hass, "wk", "drlajpqc")

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(
        _receive(device, 200, TuyaBLEDataPointType.DT_VALUE, 100, b"\x00\x00\x00\x64")
    )

    assert (
        f"{ADDRESS}: Unmapped DP id=200 type=DT_VALUE raw=00000064 decoded=100 "
        "not used by any entity of wk/drlajpqc" in caplog.text
    )


def test_mapped_dp_is_not_reported_as_unmapped(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A data point the product's entities use is not reported."""
    coordinator, device = _coord_with_product(hass, "wk", "drlajpqc")

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(
        _receive(device, 102, TuyaBLEDataPointType.DT_VALUE, 21, b"\x00\x15")
    )

    assert "Unmapped DP" not in caplog.text


def test_auxiliary_and_disabled_entity_ids_count_as_mapped(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Ids used only by a composite entity or a disabled entity count as mapped."""
    coordinator, device = _coord_with_product(hass, "cl", "4pbr8eig")

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(
        _receive(device, 105, TuyaBLEDataPointType.DT_VALUE, 20, b"\x14")
    )
    coordinator._async_handle_update(
        _receive(device, 7, TuyaBLEDataPointType.DT_ENUM, 0, b"\x00")
    )

    assert "Unmapped DP" not in caplog.text


def test_repeated_unchanged_unmapped_dp_is_suppressed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Re-reporting the same data point must not flood the log."""
    coordinator, device = _coord_with_product(hass, "wk", "drlajpqc")
    updates = _receive(device, 200, TuyaBLEDataPointType.DT_VALUE, 100, b"\x64")

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(updates)
    coordinator._async_handle_update(updates)
    coordinator._async_handle_update(updates)

    assert caplog.text.count("Unmapped DP") == 1


def test_changed_unmapped_dp_is_reported_again(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A data point that changes value is reported once more."""
    coordinator, device = _coord_with_product(hass, "wk", "drlajpqc")

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(
        _receive(device, 200, TuyaBLEDataPointType.DT_VALUE, 100, b"\x64")
    )
    coordinator._async_handle_update(
        _receive(device, 200, TuyaBLEDataPointType.DT_VALUE, 101, b"\x65")
    )

    assert caplog.text.count("Unmapped DP") == 2
    assert "raw=65 decoded=101" in caplog.text


def test_unmapped_dp_type_change_is_reported_again(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A data point that changes type is reported once more."""
    coordinator, device = _coord_with_product(hass, "wk", "drlajpqc")

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(
        _receive(device, 200, TuyaBLEDataPointType.DT_VALUE, 1, b"\x01")
    )
    coordinator._async_handle_update(
        _receive(device, 200, TuyaBLEDataPointType.DT_STRING, "x", b"x")
    )

    assert caplog.text.count("Unmapped DP") == 2


def test_unmapped_dp_for_unknown_product(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A device missing from the registry is called out separately."""
    coordinator, device = _coord_with_product(hass, "zz", "unknownpid")

    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_update(
        _receive(device, 1, TuyaBLEDataPointType.DT_BOOL, True, b"\x01")
    )

    assert "unknown product zz/unknownpid" in caplog.text
    assert "Unmapped DP id=1 type=DT_BOOL raw=01 decoded=True" in caplog.text


def test_unmapped_report_is_skipped_when_debug_disabled(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """No per-data-point output, and no registry lookup, at INFO level."""
    coordinator, device = _coord_with_product(hass, "wk", "drlajpqc")

    caplog.set_level(logging.INFO)
    coordinator._async_handle_update(
        _receive(device, 200, TuyaBLEDataPointType.DT_VALUE, 100, b"\x64")
    )

    assert "Unmapped DP" not in caplog.text
    assert coordinator._dp_classification is None


def test_dp_classification_is_resolved_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The registry is consulted once per coordinator, not once per update."""
    coordinator, device = _coord_with_product(hass, "wk", "drlajpqc")

    caplog.set_level(logging.DEBUG)
    for value in (1, 2, 3):
        coordinator._async_handle_update(
            _receive(device, 200, TuyaBLEDataPointType.DT_VALUE, value, bytes([value]))
        )

    known_product, mapped = coordinator._resolve_dp_classification()
    assert known_product is True
    assert 102 in mapped
    assert coordinator._resolve_dp_classification()[1] is mapped


async def test_undeclared_dp_from_real_notification_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """End to end: an undeclared data point in a real frame reaches the log.

    Drives the whole chain a device takes — BLE notification, AES decrypt,
    parse, data point update, device callback, coordinator — so the unmapped
    report is proven against the actual wire path rather than a hand-built
    data point.
    """
    harness = ProtocolHarness()
    await harness.register_notify()
    harness.device._device_info = make_credentials(category="wk", product_id="drlajpqc")
    coordinator = TuyaBLECoordinator(hass, harness.device)

    payload = pack(">BBB", 102, TuyaBLEDataPointType.DT_VALUE.value, 2) + b"\x00\x15"
    payload += (
        pack(">BBB", 200, TuyaBLEDataPointType.DT_VALUE.value, 4) + b"\x00\x00\x00\x64"
    )
    frame = frame_packet0(
        encrypt_payload(
            session_key(harness),
            5,
            1,
            0,
            TuyaBLECode.FUN_RECEIVE_DP,
            payload,
        )
    )

    caplog.set_level(logging.DEBUG)
    harness.notify(frame)
    await asyncio.sleep(0)

    assert (
        f"{ADDRESS}: Received DP id=200 type=DT_VALUE flags=0x00 raw=00000064 "
        "decoded=100" in caplog.text
    )
    assert (
        f"{ADDRESS}: Unmapped DP id=200 type=DT_VALUE raw=00000064 decoded=100 "
        "not used by any entity of wk/drlajpqc" in caplog.text
    )
    assert "Unmapped DP id=102" not in caplog.text
    assert coordinator.connected is True


async def test_reconnect_resets_the_delayed_disconnect_timer(
    hass: HomeAssistant,
) -> None:
    """A drop after a reconnect schedules a fresh delayed disconnect."""
    coordinator, _ = _make_coord(hass)
    coordinator._async_handle_connect()
    coordinator._async_handle_disconnect()
    first = coordinator._unsub_disconnect
    coordinator._async_handle_connect()
    assert coordinator._unsub_disconnect is None

    coordinator._async_handle_disconnect()

    assert coordinator._unsub_disconnect is not None
    assert coordinator._unsub_disconnect is not first
    await coordinator.async_shutdown()


PRESENT = "custom_components.tuya_ble.coordinator.bluetooth.async_address_present"
TRACK_UNAVAILABLE = (
    "custom_components.tuya_ble.coordinator.bluetooth.async_track_unavailable"
)
TRACK_INTERVAL = "custom_components.tuya_ble.coordinator.async_track_time_interval"


def _make_on_demand_coord(
    hass: HomeAssistant, device_cls: type[StatusRecordingDevice] = StatusRecordingDevice
) -> tuple[TuyaBLECoordinator, StatusRecordingDevice]:
    """Build a coordinator for a device that connects on demand."""
    device = make_status_device(device_cls=device_cls)
    device._device_info = make_credentials()
    # Setup state: the policy normally comes from the device constructor.
    device._idle_disconnect_delay = 30.0
    return TuyaBLECoordinator(hass, device), device


def _start_on_demand(
    coordinator: TuyaBLECoordinator, present: bool = True, poll_interval: int = 0
) -> tuple[list[object], list[str]]:
    """Start on-demand tracking, recording the trackers it registers."""
    handlers: list[object] = []
    stopped: list[str] = []

    def _track(
        _hass: HomeAssistant, handler: object, *_args: object, **_kw: object
    ) -> Callable[[], None]:
        handlers.append(handler)
        return lambda: stopped.append("unavailable")

    with (
        patch(PRESENT, return_value=present),
        patch(TRACK_UNAVAILABLE, side_effect=_track),
    ):
        stop = coordinator.async_start_on_demand(poll_interval)
    handlers.append(stop)
    return handlers, stopped


async def test_kept_connection_has_no_poll(hass: HomeAssistant) -> None:
    """The default policy keeps the delayed-disconnect availability."""
    coordinator, device = _make_coord(hass)
    assert device.keep_connection is True
    assert coordinator.poll_interval == 0
    coordinator.async_handle_advertisement()
    coordinator._async_handle_connect()
    coordinator._async_handle_disconnect()
    assert coordinator.connected is True
    await coordinator.async_shutdown()


async def test_on_demand_needs_a_first_connection(hass: HomeAssistant) -> None:
    """An advertising device stays unavailable until it has been reached."""
    coordinator, _ = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    assert coordinator.connected is False
    coordinator._async_handle_connect()
    assert coordinator.connected is True
    await coordinator.async_shutdown()


async def test_on_demand_stays_available_between_commands(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An idle disconnect keeps entities available while advertisements arrive."""
    coordinator, _ = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    updates: list[bool] = []
    coordinator.async_add_listener(lambda: updates.append(coordinator.connected))
    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_connect()

    coordinator._async_handle_disconnect()

    assert coordinator.connected is True
    assert coordinator._unsub_disconnect is None
    assert updates == [True, True]
    assert "marking as disconnected" not in caplog.text
    await coordinator.async_shutdown()


async def test_on_demand_follows_advertisement_presence(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Entities go unavailable with the advertisements and return with them."""
    coordinator, _ = _make_on_demand_coord(hass)
    handlers, _ = _start_on_demand(coordinator)
    coordinator._async_handle_connect()
    coordinator._async_handle_disconnect()
    updates: list[bool] = []
    coordinator.async_add_listener(lambda: updates.append(coordinator.connected))
    caplog.set_level(logging.DEBUG)

    unavailable = cast("Callable[[object], None]", handlers[0])
    unavailable(object())
    assert coordinator.connected is False
    assert f"{ADDRESS}: No longer advertising" in caplog.text

    coordinator.async_handle_advertisement()
    coordinator.async_handle_advertisement()
    assert coordinator.connected is True
    assert f"{ADDRESS}: Advertising again" in caplog.text
    assert updates == [False, True]
    await coordinator.async_shutdown()


async def test_on_demand_link_keeps_entities_available_without_adverts(
    hass: HomeAssistant,
) -> None:
    """A connected device need not advertise to stay available."""
    coordinator, _ = _make_on_demand_coord(hass)
    _start_on_demand(coordinator, present=False)
    coordinator._async_handle_connect()
    assert coordinator.connected is True
    coordinator._async_handle_disconnect()
    assert coordinator.connected is False
    await coordinator.async_shutdown()


async def test_kept_connection_ignores_advertisements(hass: HomeAssistant) -> None:
    """Advertisements do not push updates for a kept-open link."""
    coordinator, _ = _make_coord(hass)
    updates: list[bool] = []
    coordinator.async_add_listener(lambda: updates.append(True))
    coordinator.async_handle_advertisement()
    assert not updates


async def test_on_demand_link_requests_status_once_per_connection(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Each new on-demand link refreshes the data points, updates do not."""
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    caplog.set_level(logging.DEBUG)
    coordinator._async_handle_connect()
    await hass.async_block_till_done()
    coordinator._async_handle_update([])
    await hass.async_block_till_done()
    assert device.status_requests == [1]
    assert f"{ADDRESS}: Connected on demand" in caplog.text

    coordinator._async_handle_disconnect()
    coordinator._async_handle_connect()
    await hass.async_block_till_done()
    assert device.status_requests == [1, 1]
    await coordinator.async_shutdown()


async def test_on_demand_connect_keeps_the_status_request_that_opened_it(
    hass: HomeAssistant,
) -> None:
    """A poll's status request is not cancelled by the link it opens."""
    coordinator, _ = _make_on_demand_coord(hass, _PendingStatusDevice)
    _start_on_demand(coordinator)
    coordinator._async_poll(cast(datetime, None))
    pending = coordinator._status_task
    assert pending is not None
    coordinator._async_handle_connect()
    await asyncio.sleep(0)
    assert coordinator._status_task is pending
    assert not pending.done()
    await coordinator.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await pending


async def test_poll_requests_status_from_an_idle_device(hass: HomeAssistant) -> None:
    """A poll connects an idle, advertising device to read its data points."""
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    coordinator._async_poll(cast(datetime, None))
    await hass.async_block_till_done()
    assert device.status_requests == [1]
    await coordinator.async_shutdown()


@pytest.mark.parametrize("state", ["linked", "pending", "absent"])
async def test_poll_is_skipped(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, state: str
) -> None:
    """A poll does nothing while linked, busy, or when the device is gone."""
    coordinator, device = _make_on_demand_coord(hass, _PendingStatusDevice)
    _start_on_demand(coordinator, present=state != "absent")
    if state == "linked":
        coordinator._linked = True
    elif state == "pending":
        coordinator._async_request_status()
    pending = coordinator._status_task
    caplog.set_level(logging.DEBUG)

    coordinator._async_poll(cast(datetime, None))

    assert coordinator._status_task is pending
    reason = "device not advertising" if state == "absent" else "device is busy"
    assert f"{ADDRESS}: Status poll skipped, {reason}" in caplog.text
    assert not device.status_requests
    await coordinator.async_shutdown()


async def test_start_on_demand_schedules_the_poll(hass: HomeAssistant) -> None:
    """A poll interval registers a timer; the returned callback stops everything."""
    coordinator, _ = _make_on_demand_coord(hass)
    stopped: list[str] = []
    with patch(
        TRACK_INTERVAL, return_value=lambda: stopped.append("poll")
    ) as track_interval:
        handlers, unavailable_stopped = _start_on_demand(coordinator, poll_interval=900)
    assert coordinator.poll_interval == 900
    assert track_interval.call_args.args[2] == timedelta(seconds=900)
    assert track_interval.call_args.kwargs["name"] == (
        f"tuya_ble {ADDRESS} status poll"
    )
    stop = cast("Callable[[], None]", handlers[-1])
    stop()
    assert unavailable_stopped == ["unavailable"]
    assert stopped == ["poll"]


async def test_start_on_demand_without_poll(hass: HomeAssistant) -> None:
    """A zero poll interval registers no timer."""
    coordinator, _ = _make_on_demand_coord(hass)
    with patch(TRACK_INTERVAL) as track_interval:
        _start_on_demand(coordinator, poll_interval=0)
    track_interval.assert_not_called()
    assert coordinator.poll_interval == 0


# --- status request that opened the link ---


async def _pending() -> None:
    """Stay in flight like a status request awaiting its connection."""
    await asyncio.Event().wait()


async def test_connect_opened_by_tracked_request_skips_second_status(
    hass: HomeAssistant,
) -> None:
    """The initial update that opened the link is not followed by a second one."""
    coordinator, device = _make_coord(hass)
    opening = asyncio.create_task(_pending())
    coordinator.async_track_status_request(opening)

    coordinator._async_handle_connect()
    await asyncio.sleep(0)
    assert not cast(StatusRecordingDevice, device).status_requests

    # A later reconnection requests status again: the request is adopted once.
    coordinator._disconnected = True
    coordinator._async_handle_connect()
    await hass.async_block_till_done()
    assert cast(StatusRecordingDevice, device).status_requests == [1]
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening


async def test_connect_after_tracked_request_finished_requests_status(
    hass: HomeAssistant,
) -> None:
    """A tracked request that already ended does not stand in for a new one."""
    coordinator, device = _make_coord(hass)

    async def _done() -> None:
        return None

    finished = asyncio.create_task(_done())
    await finished
    coordinator.async_track_status_request(finished)

    coordinator._async_handle_connect()
    await hass.async_block_till_done()
    assert cast(StatusRecordingDevice, device).status_requests == [1]


async def test_on_demand_connect_opened_by_tracked_request_skips_status(
    hass: HomeAssistant,
) -> None:
    """On demand, the initial update that opened the link is not repeated."""
    coordinator, device = _make_on_demand_coord(hass)
    opening = asyncio.create_task(_pending())
    coordinator.async_track_status_request(opening)

    coordinator._async_handle_connect()
    await asyncio.sleep(0)
    assert not device.status_requests
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
