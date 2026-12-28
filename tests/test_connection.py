"""Tests for BLE connection lifecycle and protocol error paths."""

# pylint: disable=protected-access,too-many-lines
from __future__ import annotations

import asyncio
from contextlib import suppress
import gc
import logging
from struct import pack
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakDBusError, BleakError
from bleak_retry_connector import BleakClientWithServiceCache, BleakNotFoundError
import pytest

from custom_components.tuya_ble.tuya_ble import TuyaBLEDevice
from custom_components.tuya_ble.tuya_ble.const import (
    CHARACTERISTIC_NOTIFY,
    ConnectionProfile,
    SecurityMode,
    TuyaBLECode,
)
from custom_components.tuya_ble.tuya_ble.exceptions import (
    TuyaBLEConnectionLostError,
    TuyaBLEDataCRCError,
    TuyaBLEDataFormatError,
    TuyaBLEDataLengthError,
    TuyaBLEDeviceError,
    TuyaBLEError,
    TuyaBLEResponseTimeoutError,
)
from custom_components.tuya_ble.tuya_ble.protocol_send import TuyaBLEProtocolSendMixin
from tests.conftest import (
    FakeBleakClient,
    FakeBLEManager,
    make_credentials,
    make_device,
)
from tests.protocol_harness import (
    ProtocolHarness,
    decode_frame,
    device_info_data,
    encrypt_payload,
    frame_packet0,
    make_raw,
    pack_varint,
    unpack_varint,
)
from tests.protocol_harness import (
    fragment as fragment_frame,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore::RuntimeWarning",
)


def _close_task(coro: object) -> asyncio.Task[None]:
    """Close a coroutine and return a real task, without running the coroutine.

    ``asyncio.create_task`` is patched out in these tests so nothing is actually
    scheduled, but the production code still attaches a done-callback to the
    return value, so a genuine task object has to come back. Uses the loop's
    own ``create_task``, which this patch does not intercept.
    """
    if hasattr(coro, "close"):
        coro.close()
    return asyncio.get_event_loop().create_task(asyncio.sleep(0))


# ---------------------------------------------------------------------------
# tuya_ble.py coverage helpers
# ---------------------------------------------------------------------------


async def test_initialize_no_manager() -> None:
    """Initialize with a manager that returns no credentials."""
    dev = make_device(manager=FakeBLEManager(None))
    await dev.initialize()
    assert dev._device_info is None
    assert dev._local_key is None


async def test_initialize_fetches_credentials() -> None:
    """Initialize fetches credentials from the manager."""
    creds = make_credentials()
    dev = make_device(manager=FakeBLEManager(creds))
    await dev.initialize()
    assert dev._device_info is creds
    assert dev._local_key == creds.local_key[:6].encode()


async def test_disconnect_with_live_client() -> None:
    """Disconnect should stop notify and disconnect the client."""
    dev = make_device()
    client = FakeBleakClient(is_connected=True)
    dev._client = client  # type: ignore[assignment]
    dev._is_paired = True
    await dev._execute_disconnect()
    assert dev._client is None
    assert CHARACTERISTIC_NOTIFY in client.stopped


async def test_disconnect_with_none_client() -> None:
    """Disconnect with no client should not raise."""
    dev = make_device()
    dev._client = None
    await dev._execute_disconnect()
    assert dev._client is None


async def test_expected_disconnect_returns_early() -> None:
    """Return early if expected_disconnect is True."""
    dev = make_device()
    dev._expected_disconnect = True
    await dev._ensure_connected()


async def test_already_ready_returns_early() -> None:
    """Return early if already connected and paired."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    dev._is_paired = True
    await dev._ensure_connected()


async def test_returns_none_when_client_not_connected() -> None:
    """Return None when establish_connection returns a disconnected client."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    client = FakeBleakClient(is_connected=False)

    async def fake_establish(*args: object, **kwargs: object) -> FakeBleakClient:
        return client

    with patch(
        "custom_components.tuya_ble.tuya_ble.base.establish_connection",
        side_effect=fake_establish,
    ):
        result = await dev._try_establish_connection()
        assert result is None


async def test_bleak_not_found_returns_none() -> None:
    """Return None on BleakNotFoundError."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def fail(*args: object, **kwargs: object) -> None:
        raise BleakNotFoundError()

    with patch(
        "custom_components.tuya_ble.tuya_ble.base.establish_connection",
        side_effect=fail,
    ):
        result = await dev._try_establish_connection()
        assert result is None


async def test_bleak_error_returns_none() -> None:
    """Return None on BleakError (BLEAK_EXCEPTIONS)."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def fail(*args: object, **kwargs: object) -> None:
        raise BleakError("test")

    with patch(
        "custom_components.tuya_ble.tuya_ble.base.establish_connection",
        side_effect=fail,
    ):
        result = await dev._try_establish_connection()
        assert result is None


async def test_os_error_returns_none() -> None:
    """Return None on OSError (BLEAK_EXCEPTIONS)."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def fail(*args: object, **kwargs: object) -> None:
        raise OSError("test")

    with patch(
        "custom_components.tuya_ble.tuya_ble.base.establish_connection",
        side_effect=fail,
    ):
        result = await dev._try_establish_connection()
        assert result is None


async def test_connection_exception_returns_none() -> None:
    """Return None on BLE_CONNECTION_EXCEPTIONS (TuyaBLEError)."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def fail(*args: object, **kwargs: object) -> None:
        raise TuyaBLEError("test")

    with patch(
        "custom_components.tuya_ble.tuya_ble.base.establish_connection",
        side_effect=fail,
    ):
        result = await dev._try_establish_connection()
        assert result is None


async def test_returns_false_when_no_client() -> None:
    """Return False when _client is None."""
    dev = make_device()
    dev._client = None
    assert await dev._try_start_notifications() is False


async def test_returns_false_when_disconnected() -> None:
    """Return False when client is disconnected."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=False)  # type: ignore[assignment]
    assert await dev._try_start_notifications() is False


async def test_returns_false_on_start_notify_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Return False and clear client when start_notify raises."""
    dev = make_device()
    client = FakeBleakClient(is_connected=True)
    dev._client = client  # type: ignore[assignment]

    async def fail(*args: object, **kwargs: object) -> None:
        raise BleakError("test")

    client.start_notify = fail  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG):
        assert await dev._try_start_notifications() is False
    assert dev._client is None
    assert "starting notifications failed" in caplog.text
    assert "retrying" in caplog.text


async def test_send_device_info_no_client_returns_false() -> None:
    """Return False when _client is None."""
    dev = make_device()
    dev._client = None
    assert await dev._try_send_device_info() is False


async def test_send_device_info_disconnected_returns_false() -> None:
    """Return False when client is disconnected."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=False)  # type: ignore[assignment]
    assert await dev._try_send_device_info() is False


async def test_returns_false_when_send_fails() -> None:
    """Return False and clear client when _send_packet_while_connected fails."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    with patch.object(dev, "_send_packet_while_connected", return_value=False):
        result = await dev._try_send_device_info()
        assert result is False
        assert dev._client is None


async def test_returns_false_on_bleak_error() -> None:
    """Return False and clear client on BLE_CONNECTION_EXCEPTIONS."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    with patch.object(
        dev,
        "_send_packet_while_connected",
        side_effect=BleakError("test"),
    ):
        result = await dev._try_send_device_info()
        assert result is False
        assert dev._client is None


async def test_send_pairing_no_client_returns_false() -> None:
    """Return False when _client is None."""
    dev = make_device()
    dev._client = None
    dev._device_info = make_credentials()
    dev._local_key = b"abcdef"
    assert await dev._try_send_pairing() is False


async def test_send_pairing_disconnected_returns_false() -> None:
    """Return False when client is disconnected."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=False)  # type: ignore[assignment]
    dev._device_info = make_credentials()
    dev._local_key = b"abcdef"
    assert await dev._try_send_pairing() is False


async def test_send_pairing_send_fails_returns_false() -> None:
    """Return False and clear client when send fails."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    dev._device_info = make_credentials()
    dev._local_key = b"abcdef"
    with patch.object(dev, "_send_packet_while_connected", return_value=False):
        result = await dev._try_send_pairing()
        assert result is False
        assert dev._client is None


async def test_send_pairing_bleak_error_returns_false() -> None:
    """Return False and clear client on BLE_CONNECTION_EXCEPTIONS."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    dev._device_info = make_credentials()
    dev._local_key = b"abcdef"
    with patch.object(
        dev,
        "_send_packet_while_connected",
        side_effect=BleakError("test"),
    ):
        result = await dev._try_send_pairing()
        assert result is False
        assert dev._client is None


def test_no_client() -> None:
    """Log error when client is None."""
    dev = make_device()
    dev._client = None
    dev._log_connection_status()


def test_not_connected() -> None:
    """Log error when client is not connected."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=False)  # type: ignore[assignment]
    dev._log_connection_status()


def test_connected_not_paired() -> None:
    """Log error when connected but not paired."""
    dev = make_device()
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    dev._is_paired = False
    dev._log_connection_status()


async def test_returns_on_expected_disconnect() -> None:
    """Return early if expected_disconnect is True."""
    dev = make_device()
    dev._expected_disconnect = True
    await dev._reconnect()


async def test_reconnect_after_expected_disconnect_set() -> None:
    """Return if expected_disconnect becomes True during reconnect."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._expected_disconnect = True
    await dev._reconnect()


async def test_reconnect_success() -> None:
    """_reconnect completes successfully when _ensure_connected works."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    dev._is_paired = True
    await dev._reconnect()


async def test_reconnect_with_bleak_error() -> None:
    """Back off and retry on BLEAK_EXCEPTIONS."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    with (
        patch.object(
            dev,
            "_ensure_connected",
            side_effect=BleakError("test"),
        ),
        patch("asyncio.create_task", side_effect=_close_task) as mock_task,
        patch("asyncio.sleep"),
    ):
        await dev._reconnect()
        mock_task.assert_called()


async def test_raises_after_all_retries_fail() -> None:
    """Raise BleakNotFoundError after a bounded connection batch."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    with (
        patch.object(dev, "_try_connect_and_configure", return_value=False),
        pytest.raises(BleakNotFoundError),
    ):
        await dev._connect_with_retries()

    await dev.stop()


# --- tuya_ble.py additional coverage ---


async def test_returns_false_when_manager_returns_none() -> None:
    """Returns False when get_device_credentials returns None."""
    dev = make_device(manager=FakeBLEManager(None))
    result = await dev._update_device_info()
    assert result is False
    assert dev._device_info is None


def test_disconnected_returns_early_when_expected_disconnect() -> None:
    """Expected disconnect returns without scheduling reconnect."""
    dev = make_device()
    dev._expected_disconnect = True
    dev._is_paired = True
    client = FakeBleakClient(is_connected=True)
    dev._client = client  # type: ignore[assignment]
    dev._disconnected(client)  # type: ignore[arg-type]
    assert dev._is_paired is False


def test_unexpected_disconnect_schedules_reconnect() -> None:
    """Unexpected disconnect with was_paired schedules reconnect."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._is_paired = True
    client = FakeBleakClient(is_connected=True)
    dev._client = client  # type: ignore[assignment]
    with patch("asyncio.create_task", side_effect=_close_task) as mock_task:
        dev._disconnected(client)  # type: ignore[arg-type]
        mock_task.assert_called_once()
    assert dev._client is None
    assert dev._is_paired is False


async def test_lock_debug_log() -> None:
    """Debug log fires when connect_lock is already held."""
    dev = make_device()
    dev._expected_disconnect = False
    async with dev._connect_lock:
        with patch.object(dev, "_is_ready", return_value=True):
            await dev._ensure_connected()


async def test_expected_disconnect_after_ensure() -> None:
    """Return early when expected_disconnect becomes True during ensure."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._client = FakeBleakClient(is_connected=True)  # type: ignore[assignment]
    dev._is_paired = False

    async def set_disconnect() -> None:
        dev._expected_disconnect = True

    with patch.object(dev, "_ensure_connected", side_effect=set_disconnect):
        await dev._reconnect()
    assert dev._expected_disconnect is True


async def test_bleak_error_retries() -> None:
    """BLEAK_EXCEPTIONS triggers backoff and retry."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    call_count = 0

    async def fail_then_succeed() -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            dev._expected_disconnect = True

    with (
        patch.object(dev, "_ensure_connected", side_effect=fail_then_succeed),
        patch("asyncio.sleep"),
        patch("asyncio.create_task", side_effect=_close_task),
    ):
        await dev._reconnect()


async def test_no_retry_when_disconnect_during_backoff() -> None:
    """Do not reschedule reconnect when disconnect is set during backoff."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def set_disconnect_during_backoff(_: float) -> None:
        dev._expected_disconnect = True

    with (
        patch.object(
            dev,
            "_ensure_connected",
            side_effect=BleakError("test"),
        ),
        patch("asyncio.sleep", side_effect=set_disconnect_during_backoff),
        patch("asyncio.create_task", side_effect=_close_task) as mock_task,
    ):
        await dev._reconnect()
    mock_task.assert_not_called()


# ---------------------------------------------------------------------------
# protocol_mixin.py coverage helpers
# ---------------------------------------------------------------------------


async def test_timeout_returns_false() -> None:
    """Return False when response times out."""
    h = ProtocolHarness()
    with (
        patch("asyncio.wait_for", side_effect=TimeoutError),
        patch("asyncio.create_task", side_effect=_close_task),
    ):
        result = await h.device._send_packet_while_connected(
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"", 0, True
        )
        assert result is False


async def test_send_packet_raises_on_response_timeout() -> None:
    """A missing response surfaces and releases the session without a replay."""
    h = ProtocolHarness()
    disconnected: list[bool] = []
    h.device.register_disconnected_callback(lambda: disconnected.append(True))

    with (
        patch("asyncio.wait_for", side_effect=TimeoutError),
        patch.object(h.device, "_schedule_reconnect") as reconnect,
        pytest.raises(TuyaBLEResponseTimeoutError),
    ):
        await h.device._send_packet(TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"")

    sent = list(h.writes())
    assert sent
    await asyncio.sleep(0)
    assert h.writes() == sent
    assert h.device._client is None
    assert not h.client.is_connected
    assert not h.device._input_expected_responses
    assert disconnected == [True]
    reconnect.assert_called_once_with()


async def test_no_wait_for_response() -> None:
    """Return True without waiting when wait_for_response is False."""
    h = ProtocolHarness()
    h.device._client = h.client  # type: ignore[assignment]
    result = await h.device._send_packet_while_connected(
        TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"", 0, False
    )
    assert result is True


async def test_bleak_not_found_raises() -> None:
    """BleakNotFoundError propagates from _send_packets_locked."""
    h = ProtocolHarness()
    with (
        patch.object(
            h.device,
            "_send_packets_locked",
            side_effect=BleakNotFoundError(),
        ),
        pytest.raises(BleakNotFoundError),
    ):
        await h.device._int_send_packet_while_connected([b"\x00"])


async def test_bleak_error_raises() -> None:
    """BleakError propagates from _send_packets_locked."""
    h = ProtocolHarness()
    with (
        patch.object(
            h.device,
            "_send_packets_locked",
            side_effect=BleakError("test"),
        ),
        pytest.raises(BleakError),
    ):
        await h.device._int_send_packet_while_connected([b"\x00"])


@pytest.mark.parametrize("paired", [True, False])
@pytest.mark.parametrize(
    "error",
    [BleakDBusError("org.bluez.Error.Failed", ["test"]), BleakError("test")],
    ids=["dbus", "bleak"],
)
async def test_failed_write_is_never_replayed(paired: bool, error: BleakError) -> None:
    """A failed write is never re-sent; only an unpaired link schedules a reconnect."""
    h = ProtocolHarness()
    h.device._is_paired = paired

    with (
        patch.object(h.device, "_int_send_packets_locked", side_effect=error) as send,
        patch.object(h.device, "_schedule_reconnect") as reconnect,
        patch("asyncio.sleep"),
        pytest.raises(BleakError),
    ):
        await h.device._send_packets_locked([b"\x00"])

    send.assert_awaited_once_with([b"\x00"])
    assert reconnect.call_count == (0 if paired else 1)
    assert not hasattr(h.device, "_resend_packets")
    assert not hasattr(h.device, "_schedule_resend")


async def test_client_none_raises_bleak_error() -> None:
    """Raise BleakError when _client is None during packet send."""
    h = ProtocolHarness()
    h.device._client = None
    with pytest.raises(BleakError):
        await h.device._int_send_packets_locked([b"\x00"])


async def test_write_exception_clears_client() -> None:
    """Clear client and raise BleakError when write raises."""
    h = ProtocolHarness()
    client = FakeBleakClient(is_connected=True)
    h.device._client = client  # type: ignore[assignment]
    h.device._expected_disconnect = True  # prevent _reconnect task

    async def fail_write(char: str, data: bytes, resp: bool) -> None:
        raise OSError("write failed")

    client.write_gatt_char = fail_write  # type: ignore[assignment]
    with (
        patch.object(h.device, "_disconnected") as mock_disc,
        pytest.raises(BleakError),
    ):
        await h.device._int_send_packets_locked([b"\x00"])
    mock_disc.assert_called_once_with(client)


async def test_stale_response_resets() -> None:
    """Unexpected lower packet number resets input buffer."""
    h = ProtocolHarness()
    await h.register_notify()
    # Send packet 0
    resp = frame_packet0(
        encrypt_payload(
            session_key(h), 5, 1, 0, TuyaBLECode.FUN_RECEIVE_DP, b"\x01\x01\x01\x01"
        )
    )
    h.notify(resp)
    await asyncio.sleep(0)
    # Send packet 0 again (stale) — should reset
    h.notify(resp)
    await asyncio.sleep(0)
    assert h.device._input_buffer is None


def session_key(h: ProtocolHarness) -> bytes:
    """Return the device session key."""
    assert h.device._session_key is not None
    return h.device._session_key


async def test_send_packet_returns_early_when_expected_disconnect() -> None:
    """Return early when expected_disconnect is True."""
    h = ProtocolHarness()
    h.device._expected_disconnect = True
    await h.device._send_packet(TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"")


async def test_send_packet_expected_disconnect_after_ensure() -> None:
    """_send_packet returns when expected_disconnect becomes True during ensure."""
    h = ProtocolHarness()
    h.device._client = h.client  # type: ignore[assignment]
    h.device._is_paired = True

    async def set_disconnect() -> None:
        h.device._expected_disconnect = True

    with patch.object(h.device, "_ensure_connected", side_effect=set_disconnect):
        await h.device._send_packet(TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"")


async def test_send_response_when_connected() -> None:
    """Send response when client is connected."""
    h = ProtocolHarness()
    await h.device._send_response(TuyaBLECode.FUN_RECEIVE_DP, b"\x00", 1)
    assert len(h.writes()) >= 1


async def test_send_response_when_not_connected() -> None:
    """Send response when client is not connected — no-op."""
    h = ProtocolHarness()
    h.device._client = None
    await h.device._send_response(TuyaBLECode.FUN_RECEIVE_DP, b"\x00", 1)


def test_auth_key() -> None:
    """Return auth key for security_flag 1."""
    h = ProtocolHarness()
    h.device._auth_key = b"\x01" * 32
    assert h.device._get_key(1) == b"\x01" * 32


def test_login_key() -> None:
    """Return login key for security_flag 4."""
    h = ProtocolHarness()
    assert h.device._get_key(4) == h.device._login_key


def test_session_key() -> None:
    """Return session key for security_flag 5."""
    h = ProtocolHarness()
    assert h.device._get_key(5) == h.device._session_key


def test_invalid_security_flag() -> None:
    """Raise TuyaBLEDataFormatError for unknown security flag."""
    h = ProtocolHarness()
    with pytest.raises(TuyaBLEDataFormatError):
        h.device._get_key(9)


def test_response_to_zero_returns_early() -> None:
    """Return early when response_to is 0."""
    h = ProtocolHarness()
    h.device._resolve_expected_response(0, 0)


def test_no_future_found() -> None:
    """Return early when no matching future exists."""
    h = ProtocolHarness()
    h.device._resolve_expected_response(99, 0)


def test_nonzero_result_sets_exception() -> None:
    """Set TuyaBLEDeviceError on the future for non-zero result."""
    h = ProtocolHarness()
    future: asyncio.Future[int] = asyncio.get_event_loop().create_future()
    h.device._input_expected_responses[1] = future
    h.device._resolve_expected_response(1, 1)
    assert future.done()
    with pytest.raises(TuyaBLEDeviceError):
        future.result()


async def test_resolve_expected_response_clears_command_code() -> None:
    """A resolved response does not leave its command code registered."""
    h = ProtocolHarness()
    future: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    h.device._input_expected_responses[1] = future
    h.device._input_expected_codes[1] = TuyaBLECode.FUN_SENDER_DEVICE_INFO

    h.device._resolve_expected_response(1, 0)

    assert future.result() == 0
    assert not h.device._input_expected_codes


def test_valid_packet_with_extra_crc_data() -> None:
    """Valid CRC on extra-length data should not raise."""
    h = ProtocolHarness()
    raw = make_raw(
        1,
        0,
        TuyaBLECode.FUN_SENDER_DEVICE_STATUS.value,
        b"\x00",
        extra_after_crc=b"\x00" * 4,
    )
    result = h.device._validate_and_parse_packet(raw)
    assert result is not None
    seq_num, _response_to, code, _data = result
    assert seq_num == 1
    assert code == TuyaBLECode.FUN_SENDER_DEVICE_STATUS


def test_invalid_crc_raises() -> None:
    """Invalid CRC raises TuyaBLEDataCRCError."""
    h = ProtocolHarness()
    raw = make_raw(
        1,
        0,
        TuyaBLECode.FUN_SENDER_DEVICE_STATUS.value,
        b"\x00",
        crc_override=0,
    )
    with pytest.raises(TuyaBLEDataCRCError):
        h.device._validate_and_parse_packet(raw)


def test_short_data_raises() -> None:
    """Data shorter than claimed length raises TuyaBLEDataLengthError."""
    h = ProtocolHarness()
    with pytest.raises(TuyaBLEDataLengthError):
        h.device._parse_timestamp(b"", 0)


def test_time_type_one_short_data_raises() -> None:
    """Time type 1 with insufficient data raises TuyaBLEDataLengthError."""
    h = ProtocolHarness()
    with pytest.raises(TuyaBLEDataLengthError):
        h.device._parse_timestamp(b"\x01\x00\x00", 0)


def test_unknown_code_returns_none() -> None:
    """Unknown code returns None."""
    h = ProtocolHarness()
    raw = make_raw(1, 0, 0x9999, b"\x00")
    assert h.device._validate_and_parse_packet(raw) is None


async def test_client_becomes_none_during_send() -> None:
    """Raise BleakError when _client is None at start of packet loop."""
    h = ProtocolHarness()
    h.device._client = None
    with pytest.raises(BleakError):
        await h.device._int_send_packets_locked([b"\x00", b"\x01"])


# --- protocol_mixin.py additional coverage ---


def test_string_datapoint() -> None:
    """DT_STRING datapoint is parsed correctly."""
    h = ProtocolHarness()
    dp_id = 1
    dp_type = 3
    raw_value = b"hello"
    dp_data = (
        pack_varint(dp_id)
        + pack(">B", dp_type)
        + pack_varint(len(raw_value))
        + raw_value
    )
    raw = make_raw(1, 0, TuyaBLECode.FUN_RECEIVE_DP.value, dp_data)
    result = h.device._validate_and_parse_packet(raw)
    assert result is not None
    _seq, _resp, code, _data = result
    assert code == TuyaBLECode.FUN_RECEIVE_DP


async def test_stale_packet_number_resets() -> None:
    """Stale packet number (< expected) resets buffer."""
    h = ProtocolHarness()
    await h.register_notify()
    h.device._input_expected_packet_num = 2
    h.device._input_buffer = bytearray()
    h.device._input_expected_length = 100
    p1 = pack_varint(1) + b"\x00" * 20
    h.notify(p1)
    assert h.device._input_buffer is None


async def test_missing_packet_resets() -> None:
    """Missing intermediate packet resets buffer."""
    h = ProtocolHarness()
    await h.register_notify()
    resp = frame_packet0(
        encrypt_payload(
            session_key(h), 5, 1, 0, TuyaBLECode.FUN_RECEIVE_DP, b"\x01\x01\x01\x01"
        )
    )
    h.notify(resp)
    await asyncio.sleep(0)
    p2 = pack_varint(2) + b"\x00" * 20
    h.notify(p2)
    await asyncio.sleep(0)
    assert h.device._input_buffer is None


async def test_missing_first_packet_logs_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fragment 0 lost at message start (#344) is info, not an error."""
    h = ProtocolHarness()
    await h.register_notify()
    with caplog.at_level(logging.INFO):
        h.notify(pack_varint(2) + b"\x00" * 20)
    assert h.device._input_buffer is None
    records = [
        record
        for record in caplog.records
        if "Missing packet (number 0)" in record.getMessage()
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO


async def test_locked_log_message(caplog: pytest.LogCaptureFixture) -> None:
    """Debug log fires when operation_lock is already held."""
    h = ProtocolHarness()
    h.device._client = h.client  # type: ignore[assignment]

    mock_lock = AsyncMock()
    mock_lock.locked.return_value = True
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    h.device._operation_lock = mock_lock

    with caplog.at_level(logging.DEBUG), patch.object(h.device, "_send_packets_locked"):
        await h.device._int_send_packet_while_connected([b"\x00"])

    records = [
        record
        for record in caplog.records
        if "Operation already in progress" in record.getMessage()
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG


# ---------------------------------------------------------------------------
# Regression tests for the P0/P1 reconnect-lifecycle fixes (issue #66)
# ---------------------------------------------------------------------------


async def test_one_failed_write_spawns_one_reconnect() -> None:
    """A failed GATT write must not schedule two reconnect tasks."""
    h = ProtocolHarness()
    client = FakeBleakClient(is_connected=True)
    h.device._client = client  # type: ignore[assignment]
    h.device._is_paired = True
    scheduled: list[asyncio.Task[None]] = []
    created: list[object] = []

    real_create_task = asyncio.create_task

    def record(coro: object) -> asyncio.Task[None]:
        created.append(coro)
        # Close any coroutines that won't run so we don't leave unawaited ones
        if hasattr(coro, "close"):
            coro.close()
        task = real_create_task(asyncio.sleep(0))
        scheduled.append(task)
        return task

    async def fail_write(char: str, data: bytes, resp: bool) -> None:
        raise OSError("write failed")

    client.write_gatt_char = fail_write  # type: ignore[assignment]

    with (
        patch("asyncio.create_task", side_effect=record),
        pytest.raises(BleakError),
    ):
        await h.device._send_packets_locked([b"\x00"])

    await asyncio.gather(*scheduled, return_exceptions=True)
    reconnects = [
        coro for coro in created if getattr(coro, "__name__", "") == "_reconnect"
    ]
    assert len(reconnects) == 1


async def test_repeated_failures_do_not_multiply_reconnect_tasks() -> None:
    """Successive failures must never leave more than one reconnect in flight."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._is_paired = False

    for _ in range(5):
        assert dev._reconnect_task is None or not dev._reconnect_task.done()
        dev._schedule_reconnect()

    assert dev._reconnect_task is not None
    assert not dev._reconnect_task.done()

    dev._expected_disconnect = True
    await dev.stop()
    assert dev._reconnect_task.cancelled()


async def test_schedule_reconnect_skipped_when_stopping() -> None:
    """No reconnect may be scheduled once an intentional stop is under way."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._expected_disconnect = True
    dev._schedule_reconnect()
    assert dev._reconnect_task is None


async def test_stop_does_not_wait_for_connect_loop() -> None:
    """stop() must not block behind an in-flight connect attempt."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    attempts = 0

    async def slow_attempt() -> bool:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.05)
        return False

    async def run() -> None:
        await dev.stop()

    with patch.object(dev, "_try_connect_and_configure", side_effect=slow_attempt):
        task = asyncio.ensure_future(dev._connect_with_retries())
        await asyncio.sleep(0.01)
        stopper = asyncio.ensure_future(run())
        await asyncio.sleep(0.15)

    assert dev._expected_disconnect is True
    assert stopper.done()
    assert attempts <= 2
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    stopper.cancel()
    with suppress(asyncio.CancelledError):
        await stopper


async def test_connect_with_retries_aborts_on_expected_disconnect() -> None:
    """The connection batch must bail out as soon as a stop is requested."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    attempts = 0

    async def attempt() -> bool:
        nonlocal attempts
        attempts += 1
        dev._expected_disconnect = True
        return False

    with patch.object(dev, "_try_connect_and_configure", side_effect=attempt):
        await dev._connect_with_retries()

    assert attempts == 1


async def test_reconnect_retries_after_tuya_error() -> None:
    """A TuyaBLEError during reconnect must be retried, not terminate the loop."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    with (
        patch.object(dev, "_ensure_connected", side_effect=TuyaBLEDeviceError(0)),
        patch("asyncio.sleep"),
        patch("asyncio.create_task", side_effect=_close_task) as mock_task,
    ):
        await dev._reconnect()
    mock_task.assert_called()


async def test_reconnect_retries_after_attribute_error_is_not_swallowed() -> None:
    """AttributeError must escape _reconnect instead of being silently retried."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise AttributeError("typo")

    with (
        patch.object(dev, "_ensure_connected", side_effect=boom),
        pytest.raises(AttributeError),
    ):
        await dev._reconnect()


async def test_background_task_exception_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A tracked task that fails must log, not vanish into "never retrieved"."""

    async def boom() -> None:
        raise TuyaBLEDeviceError(0)

    dev = make_device(manager=FakeBLEManager(make_credentials()))
    with caplog.at_level(logging.WARNING):
        task = dev._spawn_background_task(boom(), "test task")
        with pytest.raises(TuyaBLEDeviceError):
            await task
        await asyncio.sleep(0)

    assert "Unretrieved exception from test task" in caplog.text


async def test_connect_with_retries_aborts_after_last_attempt() -> None:
    """A stop requested during the final attempt must not raise."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    attempts = 0

    async def attempt() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 3:
            dev._expected_disconnect = True
        return False

    with patch.object(dev, "_try_connect_and_configure", side_effect=attempt):
        await dev._connect_with_retries()

    assert attempts == 3


async def test_cancel_pending_responses_skips_settled_future() -> None:
    """An already-settled future must not be failed twice."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    settled: asyncio.Future[int] = asyncio.Future()
    settled.set_result(1)
    pending: asyncio.Future[int] = asyncio.Future()
    dev._input_expected_responses[1] = settled
    dev._input_expected_responses[2] = pending

    dev._cancel_pending_responses()

    assert not dev._input_expected_responses
    assert settled.result() == 1
    assert pending.done()


async def test_cancel_pending_responses_logs_command_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cancellation log names the command whose response was dropped."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    tracked: asyncio.Future[int] = asyncio.Future()
    untracked: asyncio.Future[int] = asyncio.Future()
    dev._input_expected_responses[1] = tracked
    dev._input_expected_codes[1] = TuyaBLECode.FUN_SENDER_DEVICE_INFO
    dev._input_expected_responses[2] = untracked

    with caplog.at_level(logging.DEBUG):
        dev._cancel_pending_responses()

    assert (
        "Cancelled pending response for packet #1 (FUN_SENDER_DEVICE_INFO)"
        in caplog.text
    )
    assert "Cancelled pending response for packet #2 (unknown)" in caplog.text
    assert not dev._input_expected_responses
    assert not dev._input_expected_codes
    assert tracked.done()
    assert untracked.done()


async def test_cancel_pending_responses_reports_connection_lost() -> None:
    """A cancelled wait must not be presented as a code the device sent."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    pending: asyncio.Future[int] = asyncio.Future()
    dev._input_expected_responses[1] = pending

    dev._cancel_pending_responses()

    with pytest.raises(TuyaBLEConnectionLostError, match="connection lost") as info:
        pending.result()
    assert isinstance(info.value, TuyaBLEDeviceError)
    assert "error code" not in str(info.value)


def test_disconnect_fails_pending_response_with_connection_lost() -> None:
    """The disconnect callback rejects the response its link can no longer carry."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    client = FakeBleakClient(is_connected=True)
    dev._client = client  # type: ignore[assignment]
    pending: asyncio.Future[int] = asyncio.Future()
    dev._input_expected_responses[1] = pending

    dev._disconnected(client)  # type: ignore[arg-type]

    with pytest.raises(TuyaBLEConnectionLostError):
        pending.result()


async def test_disconnect_during_device_info_logs_connection_lost(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drop while DEVICE_INFO is awaited logs a disconnect, not a device error."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev.initialize_with_credentials(make_credentials())
    client = FakeBleakClient(is_connected=True)
    dev._client = client  # type: ignore[assignment]

    with caplog.at_level(logging.DEBUG):
        task = asyncio.create_task(dev._try_send_device_info())
        for _ in range(20):
            await asyncio.sleep(0)
            if client.writes:
                break
        assert client.writes
        dev._disconnected(client)  # type: ignore[arg-type]
        assert await task is False

    assert "Connection lost while sending device info request" in caplog.text
    assert "error code" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_ensure_connected_logs_status_after_connecting() -> None:
    """A successful connect must report the resulting connection status."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    client = FakeBleakClient(is_connected=True)

    async def connect_once() -> bool:
        dev._client = client  # type: ignore[assignment]
        dev._is_paired = True
        return True

    with patch.object(dev, "_try_connect_and_configure", side_effect=connect_once):
        await dev._ensure_connected()

    assert dev._is_ready()


async def test_ensure_connected_returns_when_connected_while_waiting() -> None:
    """Becoming ready while waiting for the connect lock must short-circuit."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    client = FakeBleakClient(is_connected=True)

    with patch.object(dev, "_try_connect_and_configure") as attempt:
        async with dev._connect_lock:
            task = asyncio.create_task(dev._ensure_connected())
            await asyncio.sleep(0.01)
            dev._client = client  # type: ignore[assignment]
            dev._is_paired = True
        await task

    assert dev._is_ready()
    attempt.assert_not_called()


@pytest.fixture(name="fingerbot_touch", params=["bs3ubslo", "gnpbj0bq"])
def fixture_fingerbot_touch(request: pytest.FixtureRequest) -> TuyaBLEDevice:
    """Run the reconnect regressions against Touch and Simart Fingerbots."""
    credentials = make_credentials(category="kg", product_id=request.param)
    dev = make_device(manager=FakeBLEManager(credentials))
    dev.initialize_with_credentials(credentials)
    return dev


async def test_status_recovers_when_old_client_repeats_notification_fragments(
    fingerbot_touch: TuyaBLEDevice,
) -> None:
    """A failed handshake must not corrupt the next client's fragmented response."""
    dev = fingerbot_touch
    failed_client = FakeBleakClient()
    active_client = FakeBleakClient()
    login_key = dev._login_key
    assert login_key is not None
    response = frame_packet0(
        encrypt_payload(
            login_key, 4, 1, 0, TuyaBLECode.FUN_SENDER_DEVICE_INFO, device_info_data()
        )
    )
    fragments = [response[:20]]
    for packet_num, offset in enumerate(range(20, len(response), 19), start=1):
        fragments.append(pack_varint(packet_num) + response[offset : offset + 19])

    async def send_packet(code: TuyaBLECode, *_args: object) -> bool:
        if code is TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            if cast(object, dev._client) is failed_client:
                return False
            assert not failed_client.is_connected
            assert failed_client.notify_handler is not None
            assert active_client.notify_handler is not None
            dev._disconnected(failed_client)  # type: ignore[arg-type]
            for fragment in fragments:
                active_client.notify_handler(CHARACTERISTIC_NOTIFY, bytearray(fragment))
                failed_client.notify_handler(CHARACTERISTIC_NOTIFY, bytearray(fragment))
            assert dev._auth_key == b"B" * 32
        elif code is TuyaBLECode.FUN_SENDER_PAIR:
            dev._is_paired = True
        return True

    with (
        patch(
            "custom_components.tuya_ble.tuya_ble.base.establish_connection",
            side_effect=[failed_client, active_client],
        ) as establish,
        patch.object(dev, "_send_packet_while_connected", side_effect=send_packet),
    ):
        await dev.update()

    assert establish.await_count == 2
    assert dev._is_ready()
    assert not active_client.stopped
    await dev.stop()


async def test_fingerbot_touch_accepts_a_fragmented_reply_with_duplicates(
    fingerbot_touch: TuyaBLEDevice, caplog: pytest.LogCaptureFixture
) -> None:
    """Repeated fragments on one BLE client must not break the handshake reply."""
    dev = fingerbot_touch
    client = FakeBleakClient()
    dev._client = client  # type: ignore[assignment]
    assert await dev._try_start_notifications()
    notify = client.notify_handler
    assert notify is not None
    login_key = dev._login_key
    assert login_key is not None
    response = frame_packet0(
        encrypt_payload(
            login_key,
            4,
            1,
            dev._current_seq_num,
            TuyaBLECode.FUN_SENDER_DEVICE_INFO,
            device_info_data(),
        )
    )
    fragments = [response[:20]]
    for packet_num, offset in enumerate(range(20, len(response), 19), start=1):
        fragments.append(pack_varint(packet_num) + response[offset : offset + 19])

    async def deliver_response(_packets: list[bytes]) -> None:
        for fragment in fragments:
            notify(CHARACTERISTIC_NOTIFY, bytearray(fragment))
            notify(CHARACTERISTIC_NOTIFY, bytearray(fragment))

    with (
        patch.object(
            dev, "_int_send_packet_while_connected", side_effect=deliver_response
        ),
        patch(
            "custom_components.tuya_ble.tuya_ble.protocol_send.RESPONSE_WAIT_TIMEOUT",
            0.05,
        ),
    ):
        assert await dev._try_send_device_info()

    assert dev._auth_key == b"B" * 32
    assert "Unexpected packet" not in caplog.text
    assert "Missing packet" not in caplog.text
    await dev.stop()


@pytest.mark.parametrize(
    ("category", "product_id"),
    [("kg", "6jcvqwh0"), ("wk", "bs3ubslo"), ("wk", "gnpbj0bq")],
)
async def test_other_devices_close_failed_handshakes_without_deduplicating(
    category: str, product_id: str
) -> None:
    """Forward repeated live packets, but close failed links and ignore late packets."""
    credentials = make_credentials(category=category, product_id=product_id)
    dev = make_device(manager=FakeBLEManager(credentials))
    dev.initialize_with_credentials(credentials)
    client = FakeBleakClient()

    async def fail_info() -> bool:
        """Deliver repeated packets while the link is current, then reject setup."""
        assert client.notify_handler is not None
        for _ in range(2):
            client.notify_handler(CHARACTERISTIC_NOTIFY, bytearray(b"packet"))
        return False

    with (
        patch.object(dev, "_try_establish_connection", return_value=client),
        patch.object(dev, "_try_send_device_info", side_effect=fail_info),
        patch.object(dev, "_safe_notification_handler") as handler,
    ):
        assert not await dev._try_connect_and_configure()
        assert handler.call_count == 2
        assert client.notify_handler is not None
        client.notify_handler(CHARACTERISTIC_NOTIFY, bytearray(b"late packet"))
        assert handler.call_count == 2
    assert not client.is_connected
    assert dev._client is None
    await dev.stop()
    assert not client.stopped


async def test_fingerbots_reconnect_repeatedly_with_duplicate_fragments(
    fingerbot_touch: TuyaBLEDevice, caplog: pytest.LogCaptureFixture
) -> None:
    """Public update/reconnect completes encrypted handshakes despite duplicates."""
    dev = fingerbot_touch
    clients = [FakeBleakClient() for _ in range(4)]
    commands: list[TuyaBLECode] = []
    login_key = dev._login_key
    assert login_key is not None

    async def reply(packets: list[bytes]) -> None:
        keys = {4: login_key, 5: dev._session_key or bytes(16)}
        seq_num, _, code, _, security_flag = decode_frame(keys, packets)
        command = TuyaBLECode(code)
        commands.append(command)
        payload = (
            device_info_data()
            if command is TuyaBLECode.FUN_SENDER_DEVICE_INFO
            else b"\x00"
        )
        response = encrypt_payload(
            keys[security_flag], security_flag, 1, seq_num, command, payload
        )
        current = clients[establish.await_count - 1]
        notify = current.notify_handler
        assert notify is not None
        for part in fragment_frame(response, 3):
            # Old BlueZ callbacks may still fire alongside duplicates on the live link.
            for old_client in clients[: establish.await_count - 1]:
                assert old_client.notify_handler is not None
                old_client.notify_handler(CHARACTERISTIC_NOTIFY, bytearray(part))
            for _ in range(2):
                notify(CHARACTERISTIC_NOTIFY, bytearray(part))

    with (
        patch(
            "custom_components.tuya_ble.tuya_ble.base.establish_connection",
            side_effect=clients,
        ) as establish,
        patch.object(dev, "_int_send_packet_while_connected", side_effect=reply),
        patch(
            "custom_components.tuya_ble.tuya_ble.protocol_send.RESPONSE_WAIT_TIMEOUT",
            0.05,
        ),
    ):
        try:
            for index, client in enumerate(clients):
                await dev.update()
                assert dev._is_ready()
                assert cast(object, dev._client) is client
                assert not dev._input_expected_responses
                if index < len(clients) - 1:
                    await client.disconnect()
                    # Invoke the actual callback passed to the BLE backend.
                    establish.call_args.args[3](client)
                    reconnect = dev._reconnect_task
                    assert reconnect is not None
                    await asyncio.wait_for(reconnect, 1)
        finally:
            await dev.stop()

    assert establish.await_count == len(clients)
    assert commands == [
        code
        for _ in clients
        for code in (
            TuyaBLECode.FUN_SENDER_DEVICE_INFO,
            TuyaBLECode.FUN_SENDER_PAIR,
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS,
        )
    ]
    assert "Unexpected packet" not in caplog.text
    assert "Missing packet" not in caplog.text
    assert "Timed out" not in caplog.text


async def test_fingerbot_touch_write_failure_keeps_new_client(
    fingerbot_touch: TuyaBLEDevice,
) -> None:
    """A failing write from an old link must leave the new link intact."""
    dev = fingerbot_touch
    old_client = FakeBleakClient()
    new_client = FakeBleakClient()
    dev._client = old_client  # type: ignore[assignment]
    dev._is_paired = True
    writing = asyncio.Event()
    release_write = asyncio.Event()
    errors: list[dict[str, object]] = []
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))

    async def fail_write(*_args: object) -> None:
        writing.set()
        await release_write.wait()
        raise BleakError("link lost during write")

    try:
        with (
            patch.object(old_client, "write_gatt_char", side_effect=fail_write),
            patch.object(dev, "_schedule_reconnect") as reconnect,
        ):
            write = asyncio.create_task(
                dev._send_packet_while_connected(
                    TuyaBLECode.FUN_SENDER_DEVICE_INFO, b"", 0, True
                )
            )
            await writing.wait()
            await old_client.disconnect()
            dev._disconnected(old_client)  # type: ignore[arg-type]
            dev._client = new_client  # type: ignore[assignment]
            dev._is_paired = True
            release_write.set()
            with pytest.raises(BleakError):
                await write
            del write
            gc.collect()
            assert not errors
            assert cast(object, dev._client) is new_client
            assert dev._is_ready()
            assert not new_client.writes
            reconnect.assert_called_once_with()
    finally:
        loop.set_exception_handler(previous_handler)


async def test_fingerbot_touch_closes_client_on_cancellation(
    fingerbot_touch: TuyaBLEDevice,
) -> None:
    """Cancelling the failed connection attempt must not interrupt client cleanup."""
    dev = fingerbot_touch
    client = FakeBleakClient()
    disconnecting = asyncio.Event()
    release_disconnect = asyncio.Event()
    original_disconnect = client.disconnect

    async def disconnect() -> None:
        disconnecting.set()
        await release_disconnect.wait()
        await original_disconnect()

    with (
        patch.object(dev, "_try_establish_connection", return_value=client),
        patch.object(dev, "_try_send_device_info", return_value=False),
        patch.object(client, "disconnect", side_effect=disconnect),
    ):
        attempt = asyncio.create_task(dev._try_connect_and_configure())
        await disconnecting.wait()
        attempt.cancel()
        await asyncio.sleep(0)
        release_disconnect.set()
        with pytest.raises(asyncio.CancelledError):
            await attempt
    assert dev._client is None
    assert not client.is_connected


async def test_fingerbot_touch_closes_current_client_on_write_failure(
    fingerbot_touch: TuyaBLEDevice,
) -> None:
    """A failed write releases the current link and schedules one reconnect."""
    dev = fingerbot_touch
    client = FakeBleakClient()
    dev._client = client  # type: ignore[assignment]
    dev._is_paired = True
    disconnected: list[bool] = []
    dev.register_disconnected_callback(lambda: disconnected.append(True))

    with (
        patch.object(client, "write_gatt_char", side_effect=BleakError("write failed")),
        patch.object(dev, "_schedule_reconnect") as reconnect,
        pytest.raises(BleakError),
    ):
        await dev._send_packet_while_connected(
            TuyaBLECode.FUN_SENDER_DEVICE_INFO, b"", 0, True
        )

    assert not client.is_connected
    assert dev._client is None
    assert not dev._is_ready()
    assert disconnected == [True]
    reconnect.assert_called_once_with()


async def test_fingerbot_touch_logs_error_closing_failed_client(
    fingerbot_touch: TuyaBLEDevice, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed teardown stays owned without retaining it as the current client."""
    dev = fingerbot_touch
    client = FakeBleakClient()
    with (
        patch.object(dev, "_try_establish_connection", return_value=client),
        patch.object(dev, "_try_send_device_info", return_value=False),
        patch.object(
            client, "disconnect", side_effect=BleakError("cleanup failed")
        ) as disconnect,
        caplog.at_level(logging.DEBUG),
    ):
        assert not await dev._try_connect_and_configure()

    disconnect.assert_awaited_once_with()
    assert dev._client is None
    assert not dev._is_ready()
    assert cast(BleakClientWithServiceCache, client) in dev._pending_client_cleanup
    assert "Closing the unused connection failed" in caplog.text


@pytest.mark.parametrize(
    ("category", "product_id"),
    [
        ("kg", "bs3ubslo"),
        ("kg", "gnpbj0bq"),
        ("kg", "6jcvqwh0"),
        ("wk", "bs3ubslo"),
        ("wk", "gnpbj0bq"),
    ],
)
async def test_waiting_write_rejects_client_replacement(
    category: str, product_id: str
) -> None:
    """Every device rejects queued writes when their client changes."""
    credentials = make_credentials(category=category, product_id=product_id)
    dev = make_device(manager=FakeBLEManager(credentials))
    dev.initialize_with_credentials(credentials)
    previous_client = FakeBleakClient()
    replacement_client = FakeBleakClient()
    dev._client = previous_client  # type: ignore[assignment]
    packet = b"test packet"
    sending = asyncio.Event()

    async def send() -> None:
        sending.set()
        await dev._int_send_packet_while_connected([packet])

    async with dev._operation_lock:
        write = asyncio.create_task(send())
        await sending.wait()
        assert not write.done()
        dev._client = replacement_client  # type: ignore[assignment]

    with pytest.raises(BleakError, match="Connection changed"):
        await write
    assert not replacement_client.writes
    assert not previous_client.writes
    assert cast(object, dev._client) is replacement_client
    assert replacement_client.is_connected


def test_protocol_send_default_is_not_fingerbot_touch() -> None:
    """The send mixin keeps standard reconnect handling by default."""
    protocol = object.__new__(TuyaBLEProtocolSendMixin)
    assert protocol._is_fingerbot_touch is False


async def test_close_fingerbot_touch_client_ignores_dead_link(
    fingerbot_touch: TuyaBLEDevice,
) -> None:
    """Cleanup of an already-disconnected client must not call disconnect."""
    dev = fingerbot_touch
    client: Any = FakeBleakClient(is_connected=False)
    with patch.object(client, "disconnect") as disconnect:
        await dev._close_fingerbot_touch_client(client)
    disconnect.assert_not_awaited()


@pytest.mark.parametrize("configure_result", [False, True])
async def test_fingerbot_touch_configure_keeps_replaced_client(
    fingerbot_touch: TuyaBLEDevice, configure_result: bool
) -> None:
    """A link swapped during the handshake must keep its own state."""
    dev = fingerbot_touch
    old_client = FakeBleakClient()
    new_client = FakeBleakClient()

    async def configure() -> bool:
        dev._client = new_client  # type: ignore[assignment]
        return configure_result

    with (
        patch.object(dev, "_try_establish_connection", return_value=old_client),
        patch.object(dev, "_configure_client", side_effect=configure),
    ):
        assert not await dev._try_connect_and_configure()

    assert cast(object, dev._client) is new_client
    assert not old_client.is_connected
    assert new_client.is_connected


async def test_fingerbot_touch_releases_response_slot_when_write_never_runs(
    fingerbot_touch: TuyaBLEDevice,
) -> None:
    """A write that fails before sending must drop its awaited response slot."""
    dev = fingerbot_touch
    with (
        patch.object(
            dev,
            "_int_send_packet_while_connected",
            side_effect=BleakError("link lost"),
        ),
        pytest.raises(BleakError),
    ):
        await dev._send_packet_while_connected(
            TuyaBLECode.FUN_SENDER_DEVICE_INFO, b"", 0, True
        )
    assert not dev._input_expected_responses


async def test_fingerbot_touch_propagates_dbus_write_error(
    fingerbot_touch: TuyaBLEDevice,
) -> None:
    """DBus write failures must propagate immediately on Fingerbot Touch."""
    dev = fingerbot_touch
    with (
        patch.object(
            dev,
            "_int_send_packets_locked",
            side_effect=BleakDBusError("org.bluez.Error.Failed", ["test"]),
        ),
        patch.object(dev, "_schedule_reconnect") as reconnect,
        pytest.raises(BleakDBusError),
    ):
        await dev._send_packets_locked([b"packet"])
    reconnect.assert_not_called()


@pytest.mark.parametrize(
    ("profile", "marker", "payload"),
    [
        (None, 0x30, b""),
        (ConnectionProfile.V2_APP, 0x20, b"\x00\xf3"),
        (ConnectionProfile.V2_20, 0x20, b""),
    ],
)
async def test_classic_device_info_uses_the_verified_frame(
    profile: ConnectionProfile | None, marker: int, payload: bytes
) -> None:
    """A saved classic profile selects its device-info frame, not v4 defaults."""
    credentials = make_credentials()
    credentials.connection_profile = profile
    credentials.security_mode = SecurityMode.CLASSIC
    dev = make_device(manager=FakeBLEManager(credentials))
    dev.initialize_with_credentials(credentials)
    dev._protocol_version = 3  # classic A201 advertisement

    packets = dev._build_packets(
        1,
        TuyaBLECode.FUN_SENDER_DEVICE_INFO,
        dev._build_device_info_request(),
    )
    packet_num, pos = unpack_varint(packets[0], 0)
    assert packet_num == 0
    _, pos = unpack_varint(packets[0], pos)
    assert packets[0][pos] == marker
    login_key = dev._login_key
    assert login_key is not None
    _, _, code, data, flag = decode_frame({4: login_key}, packets)
    assert code == TuyaBLECode.FUN_SENDER_DEVICE_INFO.value
    assert data == payload
    assert flag == 4
