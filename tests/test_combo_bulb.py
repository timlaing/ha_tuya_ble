"""Encrypted FD50 sessions for the SMS-ZNXGY-025 combo bulb."""

# cspell:ignore dxkj ZNXGY
# pylint: disable=protected-access

import asyncio
from dataclasses import replace
from unittest.mock import patch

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
    async_detect_v4_profile,
)
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode, TuyaBLEDataPointType
from custom_components.tuya_ble.tuya_ble.exceptions import TuyaBLEDataFormatError
from tests.conftest import make_device
from tests.protocol_harness import v4_advertisement
from tests.test_protocol_v4 import device_info_response, klv, report, run_session
from tests.test_security_v2 import (
    PROBE_CONNECT,
    RUNTIME_CONNECT,
    SecurityV2Firmware,
    _probe_establish,
    v2_credentials,
)

CREDS = replace(v2_credentials(), category="dj", product_id="xk5dxkj9rp1vu3xk")
ADV = v4_advertisement(uuid=CREDS.uuid.encode(), service=b"\x49\x0c\x00\x08abcdefgh")
POWER = report(klv(20, TuyaBLEDataPointType.DT_BOOL, b"\x01"))


class ComboBulb(SecurityV2Firmware):
    """Model the observed bound bulb. An explicit PAIR terminates the link."""

    reject_status = False

    def _answer(self, seq_num: int, code: int, data: bytes, flag: int) -> None:
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO.value:
            info = bytearray(device_info_response(self._srand)).ljust(121, b"\x00")
            info[2:6] = bytes((4, 8, 0x25, int(self.bound)))
            info[53:55] = b"\x04\x06"
            self._bonded = self.bound
            self._reply(code, seq_num, bytes(info), flag)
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
    with pytest.raises(DeviceRegistryError, match="status_handshake"):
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
    assert (power := device.datapoints[20]) is not None and power.value is True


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


async def test_other_product_keeps_pairing() -> None:
    """An identical 4.8 reply from an unrelated product still needs PAIR."""

    class OtherLight(ComboBulb):
        """Accept PAIR even though the device-info bytes match the combo bulb."""

        def _answer(self, seq_num: int, code: int, data: bytes, flag: int) -> None:
            if code == TuyaBLECode.FUN_SENDER_PAIR.value:
                SecurityV2Firmware._answer(self, seq_num, code, data, flag)
            else:
                super()._answer(seq_num, code, data, flag)

    credentials = replace(CREDS, product_id="another_bulb")
    firmware = OtherLight(credentials, POWER)
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(credentials))
    await run_session(device, firmware)
    assert [f[0] for f in firmware.received[:3]] == [0, 1, 3]


async def test_combo_fresh_status_on_existing_link() -> None:
    """While connected, later refreshes still reach the bulb."""
    device = make_device()
    device.set_ble_device_and_advertisement_data(device._ble_device, ADV)
    device.initialize_with_credentials(with_descriptor_handshake(CREDS))
    firmware = ComboBulb(CREDS, POWER)
    with patch(RUNTIME_CONNECT, return_value=firmware):
        await device.update()
        device._input_buffer = bytearray([14])
        with pytest.raises(TuyaBLEDataFormatError):
            device._decrypt_input()
        device._clean_input()
        await device.update()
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
        assert (dp := device.datapoints[20]) is not None and dp.reported_value is False
    finally:
        await device.stop()
        await coordinator.async_shutdown()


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
