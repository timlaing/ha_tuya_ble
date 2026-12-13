"""Encrypted FD50 sessions for the SMS-ZNXGY-025 combo bulb."""

# cspell:ignore dxkj ZNXGY
# pylint: disable=protected-access

import asyncio
from dataclasses import replace
import logging
from unittest.mock import AsyncMock, patch

from bleak_retry_connector import BleakNotFoundError
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import (
    DeviceRegistry,
    DeviceRegistryError,
    get_mapped_dp_ids,
    with_descriptor_handshake,
)
from custom_components.tuya_ble.tuya_ble import (
    ConnectionProfile,
    TuyaBLEDevice,
    async_detect_v4_profile,
)
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode, TuyaBLEDataPointType
from custom_components.tuya_ble.tuya_ble.exceptions import TuyaBLEDataFormatError
from tests.conftest import FakeGATTServices, make_device
from tests.protocol_harness import v4_advertisement
from tests.test_protocol_v4 import (
    CLASSIC_CHARACTERISTICS,
    V4_CHARACTERISTICS,
    FakeV4Firmware,
    device_info_response,
    klv,
    report,
    run_session,
)
from tests.test_security_v2 import (
    CLASSIC_SERVICE,
    PROBE_CONNECT,
    RUNTIME_CONNECT,
    SecurityV2Firmware,
    _probe_establish,
    v2_credentials,
)

CREDS = replace(v2_credentials(), category="dj", product_id="xk5dxkj9rp1vu3xk")
ADV = v4_advertisement(uuid=CREDS.uuid.encode(), service=b"\x49\x0c\x00\x08abcdefgh")
POWER = report(klv(20, TuyaBLEDataPointType.DT_BOOL, b"\x01"))


def _bulb_info(
    srand: bytes, bound: bool, minor: int = 8, flags: int | None = 6
) -> bytes:
    """Build the bulb reply, optionally varying just the version or V2 bits."""
    info = bytearray(device_info_response(srand)).ljust(121, b"\x00")
    info[2:6] = bytes((4, minor, 0x25, int(bound)))
    info[53] = 4
    if flags is None:
        return bytes(info[:54])
    info[54] = flags
    return bytes(info)


class ComboBulb(SecurityV2Firmware):
    """Model the observed bound bulb. An explicit PAIR terminates the link."""

    reject_status = False

    def _answer(self, seq_num: int, code: int, data: bytes, flag: int) -> None:
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO.value:
            self._bonded = self.bound
            self._reply(code, seq_num, _bulb_info(self._srand, self.bound), flag)
        elif code == TuyaBLECode.FUN_SENDER_PAIR.value:
            raise AssertionError("PAIR disconnects this bulb")
        elif self.reject_status and code == TuyaBLECode.FUN_SENDER_DEVICE_STATUS.value:
            self._reply(code, seq_num, b"\x01", 15)
        elif code == TuyaBLECode.FUN_SENDER_DPS_V4.value:
            # A successful write returns only its header and result. A second
            # report with the new state must be explicitly requested.
            self._report = report(data[5:])
            self._reply(code, seq_num, data[:5] + b"\x00", 15)
        else:
            super()._answer(seq_num, code, data, flag)


def test_combo_light_descriptor() -> None:
    """Only descriptor opt-in enables the alternate handshake."""
    assert not CREDS.status_handshake
    assert with_descriptor_handshake(CREDS).status_handshake
    assert {20, 21, 22, 23, 24} <= get_mapped_dp_ids(CREDS.category, CREDS.product_id)
    other = replace(CREDS, product_id="bpqbwf8y")
    assert not with_descriptor_handshake(other).status_handshake
    with pytest.raises(DeviceRegistryError, match="'bad'.*'status_handshake'"):
        DeviceRegistry()._load_product({
            "category": "dj",
            "product_id": "bad",
            "status_handshake": "false",
        })


async def test_combo_bulb_implicit_session() -> None:
    """Update authenticates with exactly one session-key status and ACKs the DP."""
    firmware = ComboBulb(CREDS, POWER)
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(CREDS))
    await run_session(device, firmware)
    assert not firmware.violations
    assert [(f[0], f[3]) for f in firmware.received] == [
        (0, 14),
        (3, 15),
        (0x8006, 15),
    ]
    power = device.datapoints[20]
    assert power is not None
    assert power.value is True


async def test_combo_bulb_probe() -> None:
    """Reconfiguration must verify a real status report without sending PAIR."""
    establish = _probe_establish([], lambda: ComboBulb(CREDS, POWER))
    with patch(PROBE_CONNECT, side_effect=establish):
        result = await async_detect_v4_profile(
            make_device()._ble_device,
            ADV,
            with_descriptor_handshake(CREDS),
            frozenset({20}),
        )
    assert result == ConnectionProfile.V4_20


async def _assert_pair_exchange(
    device: TuyaBLEDevice,
    firmware: FakeV4Firmware,
    minor: int = 8,
    flags: int | None = 6,
) -> None:
    """Accept either exchange so a missing PAIR fails on frame order immediately."""
    firmware._bonded = True
    info = _bulb_info(firmware._srand, True, minor, flags)
    with patch("tests.test_protocol_v4.device_info_response", return_value=info):
        await run_session(device, firmware)
    assert [f[0] for f in firmware.received[:3]] == [0, 1, 3]


async def test_other_product_keeps_pairing(caplog: pytest.LogCaptureFixture) -> None:
    """An identical 4.8 reply from an unrelated product still needs PAIR."""
    credentials = replace(CREDS, product_id="another_bulb")
    firmware = SecurityV2Firmware(credentials, POWER)
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(credentials))
    with caplog.at_level(logging.DEBUG):
        await _assert_pair_exchange(device, firmware)
    assert "Skipping status handshake" not in caplog.text


@pytest.mark.parametrize(
    ("characteristics", "minor", "flags", "v2_login"),
    [
        pytest.param(CLASSIC_CHARACTERISTICS, 8, 6, True, id="classic-characteristics"),
        pytest.param(V4_CHARACTERISTICS, 2, 6, True, id="protocol-4.2"),
        pytest.param(V4_CHARACTERISTICS, 9, 6, True, id="protocol-4.9"),
        pytest.param(V4_CHARACTERISTICS, 8, 6, False, id="classic-login"),
        pytest.param(V4_CHARACTERISTICS, 8, None, True, id="short-reply"),
        pytest.param(V4_CHARACTERISTICS, 8, 4, True, id="v2-unsupported"),
        pytest.param(V4_CHARACTERISTICS, 8, 2, True, id="v2-disabled"),
    ],
)
async def test_opted_in_bulb_still_requires_matching_session(
    caplog: pytest.LogCaptureFixture,
    characteristics: tuple[str, str],
    minor: int,
    flags: int | None,
    v2_login: bool,
) -> None:
    """Changing any one prerequisite must restore the explicit PAIR exchange."""
    credentials = CREDS if v2_login else replace(CREDS, sec_key=None)
    firmware = (
        SecurityV2Firmware(credentials, POWER)
        if v2_login
        else FakeV4Firmware(credentials, POWER)
    )
    firmware.services = FakeGATTServices(characteristics)
    adv = (
        ADV
        if v2_login
        else v4_advertisement(uuid=CREDS.uuid.encode(), service=CLASSIC_SERVICE)
    )
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, adv)
    device.initialize_with_credentials(with_descriptor_handshake(credentials))
    with caplog.at_level(logging.DEBUG):
        await _assert_pair_exchange(device, firmware, minor, flags)
    assert f"Skipping status handshake for protocol 4.{minor}" in caplog.text


async def test_combo_fresh_status_on_existing_link(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """While connected, later refreshes still reach the bulb."""
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(CREDS))
    firmware = ComboBulb(CREDS, POWER)
    with caplog.at_level(logging.DEBUG), patch(RUNTIME_CONNECT, return_value=firmware):
        await device.update()
        assert "Skipping FUN_SENDER_DEVICE_STATUS" in caplog.text
        caplog.clear()
        await device.pair()
        assert "Skipping FUN_SENDER_PAIR" in caplog.text
        device._input_buffer = bytearray([14])
        with pytest.raises(TuyaBLEDataFormatError):
            device._decrypt_input()
        device._clean_input()
        await device.update()
        assert "Skipping FUN_SENDER_DEVICE_STATUS" not in caplog.text
        await device.stop()
    assert [f[0] for f in firmware.received if f[0] < 0x8000] == [0, 3, 3]


@pytest.mark.parametrize("idle", [None, 5])
async def test_coordinator_refreshes_after_write(
    hass: HomeAssistant, idle: int | None
) -> None:
    """One connect-time status, then one readback after an accepted write."""

    class DelayedReport(ComboBulb):
        """Send each datapoint report after the corresponding status response."""

        def _answer(self, seq_num: int, code: int, data: bytes, flag: int) -> None:
            if code == TuyaBLECode.FUN_SENDER_DEVICE_STATUS.value:
                self._reply(code, seq_num, b"\x00", 15)
                asyncio.get_running_loop().call_later(
                    0.01, self._reply, 0x8006, 0, self._report, 15
                )
            else:
                super()._answer(seq_num, code, data, flag)

    device = make_device()
    device._idle_disconnect_delay = idle
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(CREDS))
    coordinator = TuyaBLECoordinator(hass, device)
    firmware = DelayedReport(CREDS, POWER)
    try:
        with patch(RUNTIME_CONNECT, return_value=firmware):
            await device.update()
            await asyncio.wait_for(firmware.acknowledged.wait(), 0.5)
            firmware.acknowledged.clear()
            await device.set_multiple_values({20: False})
            assert [f[0] for f in firmware.received if f[0] < 0x8000] == [0, 3, 0x27, 3]
            await asyncio.wait_for(firmware.acknowledged.wait(), 0.5)
            await hass.async_block_till_done()
        dp = device.datapoints[20]
        assert dp is not None
        assert dp.reported_value is False
    finally:
        await device.stop()
        await coordinator.async_shutdown()


@pytest.mark.parametrize("link", ["replaced", "disconnecting", "not-ready", "error"])
async def test_accepted_write_survives_missing_refresh(
    caplog: pytest.LogCaptureFixture, link: str
) -> None:
    """A lost readback must neither replay nor roll back an acknowledged write."""
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(CREDS))
    firmware = ComboBulb(CREDS, POWER)
    send = device._send_packet_while_connected

    async def change_link_after_ack(
        code: TuyaBLECode, data: bytes, response_to: int, wait_for_response: bool
    ) -> bool:
        if code == TuyaBLECode.FUN_SENDER_DEVICE_STATUS:
            raise BleakNotFoundError("Link lost during status refresh")
        assert code == TuyaBLECode.FUN_SENDER_DPS_V4
        sent = await send(code, data, response_to, wait_for_response)
        if link == "replaced":
            device._client = AsyncMock(is_connected=True)
        elif link == "disconnecting":
            device._expected_disconnect = True
        elif link == "not-ready":
            device._is_paired = False
        return sent

    try:
        with patch(RUNTIME_CONNECT, return_value=firmware):
            await device.update()
            await asyncio.wait_for(firmware.acknowledged.wait(), 0.5)
            with (
                caplog.at_level(logging.DEBUG),
                patch.object(
                    device,
                    "_send_packet_while_connected",
                    side_effect=change_link_after_ack,
                ) as calls,
            ):
                await device.set_multiple_values({20: False})
        if link == "error":
            assert calls.await_count == 2
            assert "Post-write refresh failed" in caplog.text
        else:
            calls.assert_awaited_once()
        assert [f[0] for f in firmware.received if f[0] < 0x8000] == [0, 3, 0x27]
        power = device.datapoints[20]
        assert power is not None
        assert power.value is False
        assert power.reported_value is True
    finally:
        await device.stop()


@pytest.mark.parametrize("bound", [True, False])
async def test_no_ready_session_without_accepted_status(bound: bool) -> None:
    """Never use an unbound bulb or mark a rejected status as authenticated."""
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(CREDS))
    firmware = ComboBulb(CREDS, POWER, bound=bound)
    firmware.reject_status = True
    with (
        patch("custom_components.tuya_ble.tuya_ble.base._CONNECT_ATTEMPTS", 1),
        patch(RUNTIME_CONNECT, return_value=firmware),
        patch.object(device, "_schedule_reconnect"),
        pytest.raises(BleakNotFoundError),
    ):
        await device.update()
    await device.stop()
    assert device.connection_generation == 0
    assert [f[0] for f in firmware.received] == ([0, 3] if bound else [0])


@pytest.mark.parametrize("idle_disconnect", [True, False])
async def test_combo_bulb_reconnect_repeats_status_handshake(
    idle_disconnect: bool,
) -> None:
    """A second session repeats DEVICE_INFO + STATUS after either disconnect kind.

    The flag-14 DEVICE_INFO reply must be accepted again even though the
    first session left the device in implicit-session mode; both disconnect
    paths clear the session key before the next handshake.
    """
    device = make_device()
    device._idle_disconnect_delay = 5
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(CREDS))
    first = ComboBulb(CREDS, POWER)
    second = ComboBulb(CREDS, POWER)
    try:
        with patch(RUNTIME_CONNECT, return_value=first):
            await device.update()
            await asyncio.wait_for(first.acknowledged.wait(), 0.5)
        if idle_disconnect:
            await device._idle_disconnect(0)
        else:
            client = device._client
            assert client is not None
            device._disconnected(client)
        assert device._client is None
        with patch(RUNTIME_CONNECT, return_value=second):
            await device.update()
            await asyncio.wait_for(second.acknowledged.wait(), 0.5)
    finally:
        await device.stop()
    assert [f[0] for f in first.received if f[0] < 0x8000] == [0, 3]
    assert [f[0] for f in second.received if f[0] < 0x8000] == [0, 3]
    assert not second.violations
    power = device.datapoints[20]
    assert power is not None
    assert power.value is True
