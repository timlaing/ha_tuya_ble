"""Authenticated read probe never operates the motor or persists credentials."""

# pylint: disable=protected-access,too-many-lines

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak_retry_connector import (
    BleakAbortedError,
    BleakClientWithServiceCache,
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
)
import pytest

from custom_components.tuya_ble.tuya_ble import (
    MANUFACTURER_DATA_ID,
    SERVICE_UUID,
    ConnectionProfile,
    SecurityMode,
)
import custom_components.tuya_ble.tuya_ble.base as base_module
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode
from custom_components.tuya_ble.tuya_ble.exceptions import (
    TuyaBLEDataFormatError,
    TuyaBLEDeviceError,
)
import custom_components.tuya_ble.tuya_ble.probe as probe_module
from custom_components.tuya_ble.tuya_ble.probe import (
    CLASSIC_CONNECTION_PROFILES,
    ProbeOutcome,
    ProbeStage,
    _ProbeDevice,
    async_detect_classic_credentials,
    async_probe_authenticated_status,
)
from tests.conftest import (
    FakeAdvertisementData,
    FakeBLEAddress,
    FakeBleakClient,
    make_credentials,
    make_device,
)
from tests.test_device import _encrypt_uuid


@pytest.fixture(autouse=True)
def isolated_probe_cleanups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep failed mock connections from blocking probes in another test."""
    monkeypatch.setattr(probe_module, "_pending_probe_cleanup", {})


def _input(bound: bool = True) -> tuple[BLEDevice, AdvertisementData]:
    """Build a correctly encrypted legacy identity without a radio."""
    address = cast(BLEDevice, FakeBLEAddress())
    adv = cast(
        AdvertisementData,
        FakeAdvertisementData(
            service_data={SERVICE_UUID: b"\x00pid01"},
            manufacturer_data={
                MANUFACTURER_DATA_ID: bytes((0x80 if bound else 0, 3))
                + bytes(4)
                + _encrypt_uuid(b"pid01")
            },
        ),
    )
    return address, adv


@pytest.mark.parametrize("bound", [False, True])
async def test_probe_without_expected_dp_or_binding(bound: bool) -> None:
    """Reject unsafe/incomplete requests before connecting."""
    ble, adv = _input(bound)
    with patch.object(
        _ProbeDevice, "_try_establish_connection", new_callable=AsyncMock
    ) as connect:
        result = await async_probe_authenticated_status(
            ble,
            adv,
            make_credentials(),
            "1234567890abcdef",
            frozenset() if bound else frozenset({1}),
        )
    assert result == ProbeOutcome.INCONCLUSIVE
    connect.assert_not_awaited()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("none", ProbeOutcome.MATCHED),
        ("connect", ProbeOutcome.INCONCLUSIVE),
        ("notifications", ProbeOutcome.INCONCLUSIVE),
        ("info", ProbeOutcome.RETRYABLE),
        ("missing_session", ProbeOutcome.INCONCLUSIVE),
        ("unbound_info", ProbeOutcome.INCONCLUSIVE),
        ("protocol_2_info", ProbeOutcome.INCONCLUSIVE),
        ("unsupported_info", ProbeOutcome.INCONCLUSIVE),
        ("pair", ProbeOutcome.REJECTED),
        ("pair_uncorrelated", ProbeOutcome.INCONCLUSIVE),
        ("pair_timeout", ProbeOutcome.RETRYABLE),
        ("status", ProbeOutcome.INCONCLUSIVE),
        ("status_timeout", ProbeOutcome.RETRYABLE),
        ("unexpected_dp", ProbeOutcome.RETRYABLE),
    ],
)
async def test_probe_stages(
    monkeypatch: pytest.MonkeyPatch, failure: str, expected: ProbeOutcome
) -> None:
    """Only genuine authenticated status DPs prove a candidate matches."""
    ble, adv = _input()
    client = FakeBleakClient()
    codes: list[TuyaBLECode] = []
    pairing: list[bytes] = []

    async def connect(device: _ProbeDevice) -> Any:
        return None if failure == "connect" else client

    async def send(
        device: _ProbeDevice,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
        wait: bool,
    ) -> bool:
        codes.append(code)
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            if failure == "info":
                return False
            if failure == "missing_session":
                return True
            reply = bytearray(46)
            reply[5] = 0 if failure == "unbound_info" else 1
            reply[2] = {
                "protocol_2_info": 2,
                "unsupported_info": 5,
            }.get(failure, 3)
            device._handle_device_info_response(bytes(reply))
        elif code == TuyaBLECode.FUN_SENDER_PAIR:
            pairing.append(data)
            if failure == "pair_timeout":
                return False
            device._handle_pair_response(
                b"\x01" if failure in ("pair", "pair_uncorrelated") else b"\x02"
            )
            if failure == "pair":
                device.pair_rejected = True
        elif code == TuyaBLECode.FUN_SENDER_DEVICE_STATUS:
            if failure == "status_timeout":
                return False
            device._handle_device_status_response(
                b"\x01" if failure == "status" else b"\x00"
            )
            device._parse_datapoints_v3(
                0.0,
                0,
                b"\x63\x01\x01\x01"
                if failure == "unexpected_dp"
                else b"\x01\x01\x01\x01",
                0,
            )
        return True

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    monkeypatch.setattr(_ProbeDevice, "_send_packet_while_connected", send)
    if failure == "notifications":
        client.start_notify = AsyncMock(side_effect=OSError("transport"))  # type: ignore[method-assign]
    monkeypatch.setattr("custom_components.tuya_ble.tuya_ble.probe.PROBE_TIMEOUT", 0.01)
    credentials = make_credentials(uuid="cloud-identity-uuid")
    result = await async_probe_authenticated_status(
        ble, adv, credentials, "1234567890abcdef", frozenset({1})
    )
    assert result == expected
    assert client.is_connected is False if failure != "connect" else True
    if failure in ("unbound_info", "protocol_2_info", "unsupported_info"):
        assert codes == [TuyaBLECode.FUN_SENDER_DEVICE_INFO]
    assert all(
        code
        in {
            TuyaBLECode.FUN_SENDER_DEVICE_INFO,
            TuyaBLECode.FUN_SENDER_PAIR,
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS,
        }
        for code in codes
    )
    if pairing:
        assert pairing[0].startswith(
            b"1234567890abcdefabcdef" + credentials.device_id.encode()
        )
    assert credentials.uuid == "cloud-identity-uuid"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("timeout", ProbeOutcome.RETRYABLE),
        ("connection_error", ProbeOutcome.RETRYABLE),
        ("disconnect_callback", ProbeOutcome.RETRYABLE),
        ("disconnect_state", ProbeOutcome.RETRYABLE),
        ("disconnect_exception", ProbeOutcome.RETRYABLE),
        ("other_error", ProbeOutcome.INCONCLUSIVE),
    ],
)
async def test_transport_failure_classification(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    expected: ProbeOutcome,
) -> None:
    """Only timeouts and lost connections request a retry of the same identity."""
    caplog.set_level(logging.DEBUG)
    ble, adv = _input()
    client = FakeBleakClient()

    async def authenticated_read(
        device: _ProbeDevice, received: asyncio.Future[None], enable_status: Any
    ) -> ProbeOutcome:
        """Simulate transport failures without exposing their secret-bearing text."""
        if failure == "timeout":
            raise TimeoutError("private-transport-failure")
        if failure == "connection_error":
            raise ConnectionError("private-transport-failure")
        if failure == "other_error":
            raise OSError("private-transport-failure")
        device._client = cast(Any, client)
        if failure == "disconnect_callback":
            device._disconnected(client)
        else:
            await client.disconnect()
        if failure == "disconnect_exception":
            raise OSError("private-transport-failure")
        return ProbeOutcome.INCONCLUSIVE

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", authenticated_read)
    outcome = await async_probe_authenticated_status(
        ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
    )
    assert outcome == expected
    assert "private-transport-failure" not in caplog.text


async def test_normal_cleanup_disconnect_does_not_request_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed authenticated match survives its intentional cleanup callback."""
    ble, adv = _input()

    async def authenticated_read(
        device: _ProbeDevice, received: asyncio.Future[None], enable_status: Any
    ) -> ProbeOutcome:
        """Return a completed authenticated result before cleanup disconnects."""
        return ProbeOutcome.MATCHED

    async def close_probe(device: _ProbeDevice) -> None:
        """Notify the device of the disconnect performed by normal cleanup."""
        device._disconnected(object())

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", authenticated_read)
    monkeypatch.setattr(_ProbeDevice, "close_probe", close_probe)
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == ProbeOutcome.MATCHED
    )


@pytest.mark.parametrize(
    "error_type",
    [
        BleakConnectionError,
        BleakAbortedError,
        BleakOutOfConnectionSlotsError,
        BleakNotFoundError,
    ],
)
async def test_connector_errors_before_client_return_are_retryable(
    error_type: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    """Connector-specific failures still retry when no disconnect callback fires."""
    ble, adv = _input()
    error = error_type("private-connector-failure")
    if error_type is BleakNotFoundError:
        error.__cause__ = TimeoutError("private-connector-timeout")
    with (
        patch(
            "custom_components.tuya_ble.tuya_ble.probe.establish_connection",
            new_callable=AsyncMock,
            side_effect=error,
        ) as establish,
        caplog.at_level(logging.DEBUG),
    ):
        outcome = await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
    assert outcome == ProbeOutcome.RETRYABLE
    establish.assert_awaited_once()
    assert establish.await_args is not None
    assert establish.await_args.kwargs["max_attempts"] == 1
    assert "private-connector-failure" not in caplog.text
    assert "private-connector-timeout" not in caplog.text


async def test_timeout_remains_retryable_when_cleanup_also_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An additional cleanup exception must not hide an earlier transport timeout."""
    ble, adv = _input()

    async def authenticated_read(
        device: _ProbeDevice, received: asyncio.Future[None], enable_status: Any
    ) -> ProbeOutcome:
        """Report a timeout independently of the subsequent cleanup failure."""
        raise TimeoutError()

    async def close_probe(device: _ProbeDevice) -> None:
        """Fail cleanup after the read has already timed out."""
        raise OSError()

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", authenticated_read)
    monkeypatch.setattr(_ProbeDevice, "close_probe", close_probe)
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == ProbeOutcome.RETRYABLE
    )


@pytest.mark.parametrize("cleanup_fails", [False, True])
@pytest.mark.parametrize("external_close", [False, True])
async def test_failed_cleanup_recovers_before_next_connection(
    monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool, external_close: bool
) -> None:
    """A finished cleanup error is not proof that its connected client is closed."""
    ble, adv = _input()
    clients = [FakeBleakClient(), FakeBleakClient()]
    reads = 0

    async def authenticated_read(
        device: _ProbeDevice, received: asyncio.Future[None], enable_status: Any
    ) -> ProbeOutcome:
        """Record actual connection attempts rather than blocked probe invocations."""
        nonlocal reads
        if reads:
            assert not clients[0].is_connected
        device._client = cast(Any, clients[reads])
        reads += 1
        return ProbeOutcome.MATCHED

    async def close_probe(device: _ProbeDevice) -> None:
        """Fail to release the first link, but successfully close a later link."""
        if device._client is cast(Any, clients[0]):
            if cleanup_fails:
                raise OSError("private-cleanup-failure")
            return
        assert device._client is cast(Any, clients[1])
        await clients[1].disconnect()

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", authenticated_read)
    monkeypatch.setattr(_ProbeDevice, "close_probe", close_probe)
    first = await async_probe_authenticated_status(
        ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
    )
    assert first == (
        ProbeOutcome.INCONCLUSIVE if cleanup_fails else ProbeOutcome.RETRYABLE
    )
    assert reads == 1
    assert clients[0].is_connected
    if external_close:
        await clients[0].disconnect()
    with patch.object(
        clients[0], "disconnect", wraps=clients[0].disconnect
    ) as disconnect:
        resumed = await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        if external_close:
            disconnect.assert_not_awaited()
        else:
            disconnect.assert_awaited_once()
    assert resumed == ProbeOutcome.MATCHED
    assert reads == 2
    assert not clients[0].is_connected
    assert not probe_module._pending_probe_cleanup


@pytest.mark.parametrize("recovery", ["error", "timeout", "still_connected"])
async def test_retained_client_recovery_is_bounded_and_requires_link_closure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recovery: str,
) -> None:
    """Failed or ineffective recovery never permits another overlapping connection."""
    ble, adv = _input()
    client = FakeBleakClient()
    reads = 0

    async def authenticated_read(
        device: _ProbeDevice, received: asyncio.Future[None], enable_status: Any
    ) -> ProbeOutcome:
        """Record the first connection, which must remain the only connection."""
        nonlocal reads
        device._client = cast(Any, client)
        reads += 1
        return ProbeOutcome.MATCHED

    async def close_probe(device: _ProbeDevice) -> None:
        """Leave the physical link open after the initial cleanup fails."""
        raise OSError("private-cleanup-failure")

    async def disconnect() -> None:
        """Model a failing, stalled, or ineffectual backend disconnect."""
        if recovery == "error":
            raise OSError("private-cleanup-failure")
        if recovery == "timeout":
            await asyncio.Event().wait()

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", authenticated_read)
    monkeypatch.setattr(_ProbeDevice, "close_probe", close_probe)
    monkeypatch.setattr(probe_module, "PROBE_CLEANUP_TIMEOUT", 0.01)
    with (
        patch.object(client, "disconnect", side_effect=disconnect) as reconnect_cleanup,
        caplog.at_level(logging.DEBUG),
    ):
        first = await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        blocked = await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        await asyncio.gather(
            *(pending[0] for pending in probe_module._pending_probe_cleanup.values()),
            return_exceptions=True,
        )
        reconnect_cleanup.assert_awaited_once()
    assert first == ProbeOutcome.INCONCLUSIVE
    assert blocked == ProbeOutcome.RETRYABLE
    assert reads == 1
    assert client.is_connected
    assert "private-cleanup-failure" not in caplog.text


async def test_invalid_pairing_frame_stops_before_connect() -> None:
    """Malformed cloud credentials are not a pairing rejection or retry signal."""
    ble, adv = _input()
    with patch.object(
        _ProbeDevice, "_try_establish_connection", new_callable=AsyncMock
    ) as connect:
        outcome = await async_probe_authenticated_status(
            ble,
            adv,
            make_credentials(local_key="short"),
            "1234567890abcdef",
            frozenset({1}),
        )
    assert outcome == ProbeOutcome.INCONCLUSIVE
    connect.assert_not_awaited()


@pytest.mark.parametrize(
    ("response", "expected"),
    [(b"\x01", ProbeOutcome.REJECTED), (b"\x02", ProbeOutcome.MATCHED)],
)
async def test_real_pair_response_future(
    monkeypatch: pytest.MonkeyPatch, response: bytes, expected: ProbeOutcome
) -> None:
    """The real sender distinguishes explicit refusals from authenticated matches."""
    ble, adv = _input()
    client = FakeBleakClient()

    async def connect(device: _ProbeDevice) -> Any:
        return client

    async def write(device: _ProbeDevice, packets: list[bytes]) -> None:
        seq_num = device._current_seq_num - 1
        if seq_num == 1:
            reply = bytearray(46)
            reply[2] = 3
            reply[5] = 1
            device._handle_command_or_response(
                1, seq_num, TuyaBLECode.FUN_SENDER_DEVICE_INFO, bytes(reply)
            )
        elif seq_num == 2:
            device._handle_command_or_response(
                2, seq_num, TuyaBLECode.FUN_SENDER_PAIR, response
            )
        else:
            device._handle_command_or_response(
                3, seq_num, TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"\x00"
            )
            device._parse_datapoints_v3(0.0, 0, b"\x01\x01\x01\x01", 0)

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    monkeypatch.setattr(_ProbeDevice, "_int_send_packet_while_connected", write)
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == expected
    )


async def _write_handshake(
    device: _ProbeDevice,
    packets: list[bytes],
    status_reply: TuyaBLECode,
    datapoint: bool,
) -> None:
    """Drive one handshake, answering STATUS with ``status_reply`` (#310)."""
    seq_num = device._current_seq_num - 1
    if seq_num == 1:
        reply = bytearray(46)
        reply[2] = 3
        reply[5] = 1
        device._handle_command_or_response(
            1, seq_num, TuyaBLECode.FUN_SENDER_DEVICE_INFO, bytes(reply)
        )
    elif seq_num == 2:
        device._handle_command_or_response(
            2, seq_num, TuyaBLECode.FUN_SENDER_PAIR, b"\x02"
        )
    else:
        # The fridge acknowledges the status request with a DPS packet and then
        # sends the datapoint report as a separate message.
        device._handle_command_or_response(3, seq_num, status_reply, b"")
        if datapoint:
            device._parse_datapoints_v3(0.0, 0, b"\x01\x01\x01\x01", 0)


@pytest.mark.parametrize(
    ("status_reply", "datapoint", "expected"),
    [
        (TuyaBLECode.FUN_SENDER_DPS, True, ProbeOutcome.MATCHED),
        (TuyaBLECode.FUN_SENDER_DPS, False, ProbeOutcome.RETRYABLE),
    ],
)
async def test_dps_coded_status_ack(
    monkeypatch: pytest.MonkeyPatch,
    status_reply: TuyaBLECode,
    datapoint: bool,
    expected: ProbeOutcome,
) -> None:
    """A correlated DPS ack is accepted, but only a datapoint proves the match."""
    ble, adv = _input()
    client = FakeBleakClient()

    async def connect(device: _ProbeDevice) -> Any:
        return client

    async def write(device: _ProbeDevice, packets: list[bytes]) -> None:
        await _write_handshake(device, packets, status_reply, datapoint)

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    monkeypatch.setattr(_ProbeDevice, "_int_send_packet_while_connected", write)
    if not datapoint:
        # Bound the wait for a report this device never sends.
        monkeypatch.setattr(probe_module, "PROBE_TIMEOUT", 0.2)
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == expected
    )


async def test_uncorrelated_dps_is_not_a_status_ack() -> None:
    """Only a DPS packet answering the status request counts as its ack."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    device._handle_command_or_response(9, 0, TuyaBLECode.FUN_SENDER_DPS, b"")
    assert not device.status_accepted
    pending = asyncio.get_running_loop().create_future()
    device._input_expected_responses[5] = pending
    device._input_expected_codes[5] = TuyaBLECode.FUN_SENDER_PAIR
    with pytest.raises(TuyaBLEDataFormatError):
        device._handle_command_or_response(6, 5, TuyaBLECode.FUN_SENDER_DPS, b"")
    assert not device.status_accepted


async def test_dps_status_ack_is_classic_only() -> None:
    """Protocol 4 never treats a DPS packet as the status acknowledgement."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    device._protocol_version = 4
    pending = asyncio.get_running_loop().create_future()
    device._input_expected_responses[3] = pending
    device._input_expected_codes[3] = TuyaBLECode.FUN_SENDER_DEVICE_STATUS
    device._handle_command_or_response(4, 3, TuyaBLECode.FUN_SENDER_DPS, b"")
    assert not device.status_accepted


async def test_unsolicited_pair_rejection_is_not_conclusive() -> None:
    """An unrelated rejection is not evidence of a conclusive pairing refusal."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    device._handle_command_or_response(3, 0, TuyaBLECode.FUN_SENDER_PAIR, b"\x01")
    assert not device.pair_rejected
    pending = asyncio.get_running_loop().create_future()
    device._input_expected_responses[5] = pending
    device._handle_command_or_response(4, 5, TuyaBLECode.FUN_SENDER_PAIR, b"\x01")
    assert not device.pair_rejected
    with pytest.raises(TuyaBLEDeviceError):
        await pending


def test_probe_rejects_other_encryption_flags() -> None:
    """DP evidence must be decrypted with the authenticated session key."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    device.prepare(make_credentials(), "1234567890abcdef")
    device._input_buffer = bytearray(b"\x01")
    with pytest.raises(TuyaBLEDataFormatError):
        device._decrypt_input()
    device._session_key = bytes(16)
    device._input_buffer = bytearray(b"\x04")
    with pytest.raises(TuyaBLEDataFormatError):
        device._decrypt_input()


async def test_probe_cancellation_disconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling the probe cannot leave a BLE client connected."""
    ble, adv = _input()
    client = FakeBleakClient()
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def connect(device: _ProbeDevice) -> Any:
        started.set()
        await blocker.wait()
        return client

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    task = asyncio.create_task(
        async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # No BLE connection was established before cancellation.
    assert client.is_connected


async def test_probe_disconnects_when_unsubscribe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GATT cleanup failure must not retain an authenticated BLE session."""
    ble, adv = _input()
    client = FakeBleakClient()
    client.stop_notify = AsyncMock(side_effect=OSError("unsubscribe failed"))  # type: ignore[method-assign]

    async def connect(device: _ProbeDevice) -> Any:
        return client

    async def send(
        device: _ProbeDevice,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
        wait: bool,
    ) -> bool:
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            reply = bytearray(46)
            reply[5] = 1
            reply[2] = 3
            device._handle_device_info_response(bytes(reply))
        elif code == TuyaBLECode.FUN_SENDER_PAIR:
            device._handle_pair_response(b"\x02")
        else:
            device._handle_device_status_response(b"\x00")
            device._parse_datapoints_v3(0.0, 0, b"\x01\x01\x01\x01", 0)
        return True

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    monkeypatch.setattr(_ProbeDevice, "_send_packet_while_connected", send)
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == ProbeOutcome.INCONCLUSIVE
    )


async def test_probe_wire_layer_refuses_other_commands() -> None:
    """A future caller cannot use the probe connection for motor writes."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    device.prepare(make_credentials(), "1234567890abcdef")
    client = FakeBleakClient()
    device._client = cast(Any, client)
    with pytest.raises(TuyaBLEDeviceError):
        await device._send_packet_while_connected(
            TuyaBLECode.FUN_SENDER_DPS, b"motor", 0, False
        )
    assert not client.writes
    await device.close_probe()


async def test_probe_transport_write_does_not_log_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Even a transport exception containing key-like text stays out of logs."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    device.prepare(make_credentials(local_key="secret-secret"), "1234567890abcdef")
    client = FakeBleakClient()
    client.write_gatt_char = AsyncMock(side_effect=OSError("secret-secret"))  # type: ignore[method-assign]
    device._client = cast(Any, client)
    with pytest.raises(OSError):
        await device._int_send_packet_while_connected([b"encrypted"])
    assert "secret-secret" not in caplog.text
    await device.close_probe()


async def test_probe_establishes_only_one_connection() -> None:
    """The isolated connect path has no retries or exception logging."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    client = FakeBleakClient()
    with patch(
        "custom_components.tuya_ble.tuya_ble.probe.establish_connection",
        new_callable=AsyncMock,
        return_value=client,
    ) as establish:
        assert await device._try_establish_connection() is cast(Any, client)
        establish.assert_awaited_once()
    with patch(
        "custom_components.tuya_ble.tuya_ble.probe.establish_connection",
        new_callable=AsyncMock,
        return_value=None,
    ):
        assert await device._try_establish_connection() is None


async def test_probe_direct_write_stays_bounded() -> None:
    """The protected wire writer sends only the caller's encrypted packets."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    with pytest.raises(TuyaBLEDeviceError):
        await device._int_send_packet_while_connected([b"packet"])
    client = FakeBleakClient()
    device._client = cast(Any, client)
    await device._int_send_packet_while_connected([b"one", b"two"])
    assert client.writes == [b"one", b"two"]
    device._disconnected(client)
    assert not device.paired_for_probe
    assert device._client is None
    await client.disconnect()


async def test_failed_disconnect_cannot_confirm_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful read is inconclusive if the BLE connection cannot close."""
    ble, adv = _input()
    client = FakeBleakClient()

    async def connect(device: _ProbeDevice) -> Any:
        return client

    async def send(
        device: _ProbeDevice,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
        wait: bool,
    ) -> bool:
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            reply = bytearray(46)
            reply[2] = 3
            reply[5] = 1
            device._handle_device_info_response(bytes(reply))
        elif code == TuyaBLECode.FUN_SENDER_PAIR:
            device._handle_pair_response(b"\x02")
        else:
            device._handle_device_status_response(b"\x00")
            device._parse_datapoints_v3(0.0, 0, b"\x01\x01\x01\x01", 0)
        return True

    async def cannot_close(device: _ProbeDevice) -> None:
        raise OSError("cannot close")

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    monkeypatch.setattr(_ProbeDevice, "_send_packet_while_connected", send)
    monkeypatch.setattr(_ProbeDevice, "close_probe", cannot_close)
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == ProbeOutcome.INCONCLUSIVE
    )


async def test_disconnect_after_cancelled_stop_notify_has_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling notification cleanup cannot leave final disconnect pending forever."""
    ble, adv = _input()
    client = FakeBleakClient()
    disconnect_started = asyncio.Event()
    disconnect_cancelled = asyncio.Event()

    async def stall_notify(*_args: Any) -> None:
        """Wait until the outer cleanup deadline cancels notification shutdown."""
        await asyncio.Event().wait()

    async def stall_disconnect() -> None:
        """Model a D-Bus reply that never arrives but respects cancellation."""
        disconnect_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            disconnect_cancelled.set()

    async def read(
        device: _ProbeDevice, _received: Any, _enable_status: Any
    ) -> ProbeOutcome:
        """Assign a connected client before cleanup begins."""
        device._client = cast(Any, client)
        return ProbeOutcome.MATCHED

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", read)
    monkeypatch.setattr(probe_module, "PROBE_CLEANUP_TIMEOUT", 0.01)
    with (
        patch.object(client, "stop_notify", side_effect=stall_notify),
        patch.object(client, "disconnect", side_effect=stall_disconnect),
    ):
        result = await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        await disconnect_started.wait()
        await disconnect_cancelled.wait()
        await asyncio.gather(
            *(pending[0] for pending in probe_module._pending_probe_cleanup.values()),
            return_exceptions=True,
        )
    assert result == ProbeOutcome.RETRYABLE
    assert all(
        pending[0].done() for pending in probe_module._pending_probe_cleanup.values()
    )
    assert client.is_connected
    resumed = await async_probe_authenticated_status(
        ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
    )
    assert resumed == ProbeOutcome.MATCHED
    assert not client.is_connected
    assert not probe_module._pending_probe_cleanup


async def test_stalled_cleanup_has_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unresponsive disconnect does not hold the shared probe lock forever."""
    ble, adv = _input()
    cancelled = asyncio.Event()

    async def authenticated_read(
        device: _ProbeDevice, received: asyncio.Future[None], enable_status: Any
    ) -> ProbeOutcome:
        return ProbeOutcome.MATCHED

    async def hanging_cleanup(device: _ProbeDevice) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", authenticated_read)
    monkeypatch.setattr(_ProbeDevice, "close_probe", hanging_cleanup)
    monkeypatch.setattr(
        "custom_components.tuya_ble.tuya_ble.probe.PROBE_CLEANUP_TIMEOUT", 0.01
    )
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == ProbeOutcome.RETRYABLE
    )
    await cancelled.wait()


async def test_cancelling_cleanup_cancels_disconnect_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing a flow mid-disconnect cannot retain its cleanup task."""
    ble, adv = _input()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def authenticated_read(
        device: _ProbeDevice, received: asyncio.Future[None], enable_status: Any
    ) -> ProbeOutcome:
        return ProbeOutcome.INCONCLUSIVE

    async def hanging_cleanup(device: _ProbeDevice) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(_ProbeDevice, "authenticated_read", authenticated_read)
    monkeypatch.setattr(_ProbeDevice, "close_probe", hanging_cleanup)
    task = asyncio.create_task(
        async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await cancelled.wait()


async def test_unsolicited_dp_is_not_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    """A datapoint emitted before a status request cannot authenticate mapping."""
    ble, adv = _input()
    client = FakeBleakClient()

    async def connect(device: _ProbeDevice) -> Any:
        return client

    async def send(
        device: _ProbeDevice,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
        wait: bool,
    ) -> bool:
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            reply = bytearray(46)
            reply[2] = 3
            reply[5] = 1
            device._handle_device_info_response(bytes(reply))
        elif code == TuyaBLECode.FUN_SENDER_PAIR:
            device._handle_pair_response(b"\x02")
            device._parse_datapoints_v3(0.0, 0, b"\x01\x01\x01\x01", 0)
        else:
            device._handle_device_status_response(b"\x00")
        return True

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    monkeypatch.setattr(_ProbeDevice, "_send_packet_while_connected", send)
    monkeypatch.setattr("custom_components.tuya_ble.tuya_ble.probe.PROBE_TIMEOUT", 0.01)
    assert (
        await async_probe_authenticated_status(
            ble, adv, make_credentials(), "1234567890abcdef", frozenset({1})
        )
        == ProbeOutcome.RETRYABLE
    )


def _issue_155_input(bound: bool = True) -> tuple[BLEDevice, AdvertisementData]:
    """Build the reporter's undecodable bound classic capture (#155)."""
    manufacturer = bytearray.fromhex("8003000001000787bd4688072ba81c56f054895a98be")
    if not bound:
        manufacturer[0] &= 0x7F
    adv = cast(
        AdvertisementData,
        FakeAdvertisementData(
            service_data={SERVICE_UUID: bytes.fromhex("006273337562736c6f")},
            manufacturer_data={MANUFACTURER_DATA_ID: bytes(manufacturer)},
        ),
    )
    return cast(BLEDevice, FakeBLEAddress()), adv


async def test_probe_accepts_undecoded_bound_classic_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authenticated read, not the advertisement, proves the candidate."""
    ble, adv = _issue_155_input()
    client = FakeBleakClient()
    pairing: list[bytes] = []

    async def connect(_device: _ProbeDevice) -> Any:
        return client

    async def send(
        device: _ProbeDevice, code: TuyaBLECode, data: bytes, *_args: Any
    ) -> bool:
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            reply = bytearray(46)
            reply[2], reply[5] = 3, 1
            device._handle_device_info_response(bytes(reply))
        elif code == TuyaBLECode.FUN_SENDER_PAIR:
            pairing.append(data)
            device._handle_pair_response(b"\x02")
        elif code == TuyaBLECode.FUN_SENDER_DEVICE_STATUS:
            device._handle_device_status_response(b"\x00")
            device._parse_datapoints_v3(0.0, 0, b"\x01\x01\x01\x01", 0)
        return True

    monkeypatch.setattr(_ProbeDevice, "_try_establish_connection", connect)
    monkeypatch.setattr(_ProbeDevice, "_send_packet_while_connected", send)
    result = await async_probe_authenticated_status(
        ble, adv, make_credentials(uuid="cloud-uuid"), "cloud-uuid", frozenset({1})
    )
    assert result == ProbeOutcome.MATCHED
    assert pairing[0].startswith(b"cloud-uuid")


async def test_probe_rejects_undecoded_unbound_classic_record() -> None:
    """An unbound undecodable record is never probed."""
    ble, adv = _issue_155_input(bound=False)
    with patch.object(
        _ProbeDevice, "_try_establish_connection", new_callable=AsyncMock
    ) as connect:
        result = await async_probe_authenticated_status(
            ble, adv, make_credentials(), "cloud-uuid", frozenset({1})
        )
    assert result == ProbeOutcome.INCONCLUSIVE
    connect.assert_not_awaited()


async def test_runtime_connection_waits_for_the_probe_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A waiting setup probe (#343) makes runtime attempts wait, not fail."""
    device = make_device()
    client = FakeBleakClient()
    establish = AsyncMock(return_value=cast(Any, client))
    monkeypatch.setattr(base_module, "establish_connection", establish)
    gate = base_module.probe_connect_gate
    idle = asyncio.Event()
    monkeypatch.setattr(gate, "idle", idle)
    monkeypatch.setattr(gate, "waiters", 1)
    attempt = asyncio.create_task(device._try_establish_connection())
    await asyncio.sleep(0.02)
    establish.assert_not_awaited()
    monkeypatch.setattr(gate, "waiters", 0)
    idle.set()
    result = await attempt
    assert result is not None
    assert result.is_connected
    establish.assert_awaited_once()
    await_args = establish.await_args
    assert await_args is not None
    assert await_args.kwargs["max_attempts"] == 1
    assert await_args.args[0] is base_module._OneShotConnectClient


async def test_runtime_connection_queued_ahead_of_probe_waits_its_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queued before the probe arrived, a runtime attempt yields then connects."""
    lock = asyncio.Lock()
    monkeypatch.setattr(base_module, "global_connect_lock", lock)
    client = FakeBleakClient()
    establish = AsyncMock(return_value=cast(Any, client))
    monkeypatch.setattr(base_module, "establish_connection", establish)
    device = make_device()
    async with lock:
        attempt = asyncio.create_task(device._try_establish_connection())
        await asyncio.sleep(0.02)
        gate = base_module.probe_connect_gate
        idle = asyncio.Event()
        monkeypatch.setattr(gate, "idle", idle)
        monkeypatch.setattr(gate, "waiters", 1)
    await asyncio.sleep(0.02)
    establish.assert_not_awaited()
    monkeypatch.setattr(gate, "waiters", 0)
    idle.set()
    result = await attempt
    assert result is not None
    assert result.is_connected
    establish.assert_awaited_once()


async def test_runtime_client_refuses_a_second_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one-shot runtime client (#343) stops connector transient retries."""
    client = object.__new__(base_module._OneShotConnectClient)
    client._connect_attempted = False
    real_connect = AsyncMock()
    monkeypatch.setattr(BleakClientWithServiceCache, "connect", real_connect)
    await client.connect()
    real_connect.assert_awaited_once()
    with pytest.raises(BleakConnectionError):
        await client.connect()
    real_connect.assert_awaited_once()


async def test_probe_registers_as_connect_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe counts as a connect waiter only while it waits/connects."""
    ble, adv = _input()
    device = _ProbeDevice(ble, adv)
    lock = asyncio.Lock()
    client = FakeBleakClient()
    establish = AsyncMock(
        return_value=cast(Any, client),
    )
    monkeypatch.setattr(probe_module, "global_connect_lock", lock)
    monkeypatch.setattr(probe_module, "establish_connection", establish)
    async with lock:
        attempt = asyncio.create_task(device._try_establish_connection())
        await asyncio.sleep(0.02)
        assert base_module.probe_connect_gate.waiters == 1
    result = await attempt
    assert result is not None
    assert result.is_connected
    assert base_module.probe_connect_gate.waiters == 0


@pytest.mark.parametrize(
    ("outcomes", "expected_profiles", "verified"),
    [
        (
            [ProbeOutcome.INCONCLUSIVE, ProbeOutcome.MATCHED],
            [None, ConnectionProfile.V2_APP],
            True,
        ),
        (
            [ProbeOutcome.INCONCLUSIVE] * 3,
            list(CLASSIC_CONNECTION_PROFILES),
            False,
        ),
        ([ProbeOutcome.REJECTED], [None], False),
    ],
)
async def test_classic_detection_tries_bounded_profiles(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[ProbeOutcome],
    expected_profiles: list[ConnectionProfile | None],
    verified: bool,
) -> None:
    """The app frame follows the default, attempts are bounded, refusal stops."""
    ble, adv = _input()
    credentials = make_credentials(local_key="super-secret-local-key")
    seen: list[ConnectionProfile | None] = []

    async def fake_probe(
        _ble: BLEDevice,
        _adv: AdvertisementData,
        candidate: Any,
        _uuid: str,
        _expected: frozenset[int],
        _stages: list[Any] | None = None,
        **_kwargs: Any,
    ) -> ProbeOutcome:
        seen.append(candidate.connection_profile)
        return outcomes[len(seen) - 1]

    monkeypatch.setattr(probe_module, "async_probe_authenticated_status", fake_probe)
    result = await async_detect_classic_credentials(
        ble, adv, credentials, frozenset({1})
    )
    assert seen == expected_profiles
    assert (result is not None) is verified
    if result is not None:
        assert result.connection_profile is ConnectionProfile.V2_APP
        assert result.security_mode is SecurityMode.CLASSIC
        # Runtime must rebuild the classic handshake without an advertisement.
        assert result.protocol_version == 3
    # The caller's record is never mutated with a guessed profile.
    assert credentials.connection_profile is None
    assert credentials.security_mode is None
    assert credentials.protocol_version is None


async def test_classic_detection_stops_after_recorded_pair_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded PAIR refusal ends detection even when cleanup changes the outcome."""
    ble, adv = _input()
    seen: list[ConnectionProfile | None] = []

    async def fake_probe(
        _ble: BLEDevice,
        _adv: AdvertisementData,
        candidate: Any,
        _uuid: str,
        _expected: frozenset[int],
        stages: list[Any] | None = None,
        **_kwargs: Any,
    ) -> ProbeOutcome:
        seen.append(candidate.connection_profile)
        assert stages is not None
        stages.append(ProbeStage.PAIR_REJECTED)
        # Cleanup failures replace a conclusive refusal with a retryable one.
        return ProbeOutcome.RETRYABLE

    monkeypatch.setattr(probe_module, "async_probe_authenticated_status", fake_probe)
    result = await async_detect_classic_credentials(
        ble, adv, make_credentials(), frozenset({1})
    )
    assert result is None
    assert seen == [None]


@pytest.mark.parametrize("sec_key", [None, "short"])
async def test_classic_detection_forced_v2_needs_sec_key_without_io(
    monkeypatch: pytest.MonkeyPatch, sec_key: str | None
) -> None:
    """A descriptor-forced SecKey login (#257) is not attempted without the key."""
    ble, adv = _input()
    credentials = make_credentials()
    credentials.sec_key = sec_key
    calls: list[Any] = []

    async def fake_probe(*_args: Any, **_kwargs: Any) -> ProbeOutcome:
        calls.append(_args)
        return ProbeOutcome.MATCHED

    monkeypatch.setattr(probe_module, "async_probe_authenticated_status", fake_probe)
    stages: list[ProbeStage] = []
    result = await async_detect_classic_credentials(
        ble,
        adv,
        credentials,
        frozenset({1}),
        stages,
        forced_security_mode=SecurityMode.V2,
    )
    assert result is None
    assert stages == [ProbeStage.MISSING_SEC_KEY]
    assert not calls


async def test_classic_detection_forced_v2_keeps_sec_key_and_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SecKey login (#257) reaches the probe with its key and mode intact."""
    ble, adv = _input()
    credentials = make_credentials()
    credentials.sec_key = "1234567890abcdef"
    seen: list[tuple[SecurityMode | None, str | None]] = []

    async def fake_probe(
        _ble: BLEDevice,
        _adv: AdvertisementData,
        candidate: Any,
        _uuid: str,
        _expected: frozenset[int],
        _stages: list[Any] | None = None,
        **_kwargs: Any,
    ) -> ProbeOutcome:
        seen.append((candidate.security_mode, candidate.sec_key))
        return ProbeOutcome.MATCHED

    monkeypatch.setattr(probe_module, "async_probe_authenticated_status", fake_probe)
    result = await async_detect_classic_credentials(
        ble,
        adv,
        credentials,
        frozenset({1}),
        forced_security_mode=SecurityMode.V2,
    )
    assert seen == [(SecurityMode.V2, "1234567890abcdef")]
    assert result is not None
    assert result.security_mode is SecurityMode.V2
    assert result.sec_key == "1234567890abcdef"
    assert result.protocol_version == 3
    # The caller's record is never mutated.
    assert credentials.security_mode is None


@pytest.mark.parametrize("sec_key", [None, "short"])
async def test_probe_forced_v2_without_usable_sec_key_never_connects(
    monkeypatch: pytest.MonkeyPatch, sec_key: str | None
) -> None:
    """A forced SecKey login (#257) without a usable key must not fall back."""
    ble, adv = _input()
    credentials = make_credentials()
    credentials.sec_key = sec_key
    calls: list[Any] = []

    async def fake_async_probe(*_args: Any) -> tuple[ProbeOutcome, ProbeStage]:
        calls.append(_args)
        return ProbeOutcome.MATCHED, ProbeStage.DATAPOINTS

    monkeypatch.setattr(probe_module, "_async_probe", fake_async_probe)
    stages: list[ProbeStage] = []
    result = await async_probe_authenticated_status(
        ble,
        adv,
        credentials,
        credentials.uuid,
        frozenset({1}),
        stages,
        forced_security_mode=SecurityMode.V2,
    )
    assert result is ProbeOutcome.INCONCLUSIVE
    assert stages == [ProbeStage.MISSING_SEC_KEY]
    assert not calls


async def test_probe_forced_v2_applies_mode_to_a_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forced SecKey login (#257) with a valid key is applied to a copy."""
    ble, adv = _input()
    credentials = make_credentials()
    credentials.sec_key = "1234567890abcdef"
    seen: list[Any] = []

    async def fake_async_probe(
        _ble: BLEDevice,
        _adv: AdvertisementData,
        candidate: Any,
        _uuid: str,
        _expected: frozenset[int],
        **_kwargs: Any,
    ) -> tuple[ProbeOutcome, ProbeStage]:
        seen.append(candidate)
        return ProbeOutcome.INCONCLUSIVE, ProbeStage.DEVICE_INFO

    monkeypatch.setattr(probe_module, "_async_probe", fake_async_probe)
    stages: list[ProbeStage] = []
    result = await async_probe_authenticated_status(
        ble,
        adv,
        credentials,
        credentials.uuid,
        frozenset({1}),
        stages,
        forced_security_mode=SecurityMode.V2,
    )
    assert result is ProbeOutcome.INCONCLUSIVE
    assert seen[0].security_mode is SecurityMode.V2
    assert seen[0] is not credentials
    assert credentials.security_mode is None
    assert stages == [ProbeStage.DEVICE_INFO]


def test_probe_credentials_strip_sec_key_unless_forced_v2() -> None:
    """Classic advertisements strip the sec_key; a forced SecKey login keeps it."""
    _ble, adv = _input()
    credentials = make_credentials()
    credentials.sec_key = "1234567890abcdef"
    expected = frozenset({1})

    stripped = probe_module._probe_credentials(adv, credentials, expected)
    assert stripped is not None
    assert stripped.sec_key is None

    credentials.security_mode = SecurityMode.V2
    forced = probe_module._probe_credentials(adv, credentials, expected)
    assert forced is not None
    assert forced.sec_key == "1234567890abcdef"
    assert forced.security_mode is SecurityMode.V2


async def test_classic_detection_never_logs_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Attempt logging names only the profile, never keys or frame payloads."""
    ble, adv = _input()
    credentials = make_credentials(
        local_key="super-secret-local-key",
        device_id="private-device-id",
    )
    credentials.sec_key = "private-sec-key"
    credentials.ble_unlock_check = "private-unlock-check"

    async def fake_probe(*_args: Any, **_kwargs: Any) -> ProbeOutcome:
        return ProbeOutcome.INCONCLUSIVE

    monkeypatch.setattr(probe_module, "async_probe_authenticated_status", fake_probe)
    with caplog.at_level(logging.DEBUG):
        await async_detect_classic_credentials(ble, adv, credentials, frozenset({1}))
    assert "Verifying classic connection profile" in caplog.text
    for secret in (
        credentials.local_key,
        credentials.device_id,
        credentials.sec_key,
        credentials.ble_unlock_check,
    ):
        assert secret not in caplog.text
