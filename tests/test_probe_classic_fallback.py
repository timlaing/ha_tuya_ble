"""Request and reply evidence gating the bounded classic login fallback."""

# pylint: disable=protected-access
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, patch

from custom_components.tuya_ble.tuya_ble import (
    ConnectionProfile,
    ProbeOutcome,
    ProbeStage,
    SecurityMode,
)
from custom_components.tuya_ble.tuya_ble import probe as probe_module
from tests.conftest import make_device
from tests.protocol_harness import v4_advertisement
from tests.test_protocol_v4 import device_info_response
from tests.test_security_key_selection import (
    ENABLED,
    EXPECTED,
    SilentDeviceInfoFirmware,
    _detect,
    _sent_flags,
)
from tests.test_security_v2 import SHADE_DATA, v2_credentials


async def test_classic_fallback_requires_a_completed_v2_write() -> None:
    """Reaching DEVICE_INFO is not evidence when the write fails."""
    credentials = v2_credentials()
    clients: list[Any] = []
    stages: list[ProbeStage] = []
    with patch.object(
        probe_module._ProbeDevice,
        "_int_send_packet_while_connected",
        new=AsyncMock(side_effect=OSError("write failed")),
    ):
        result = await _detect(
            ENABLED,
            credentials,
            lambda: SilentDeviceInfoFirmware(credentials, SHADE_DATA),
            clients,
            stages,
        )
    assert result is None
    assert len(clients) == len(ConnectionProfile)
    assert _sent_flags(clients) == []
    assert ProbeStage.DEVICE_INFO in stages
    assert set(stages) <= {ProbeStage.DEVICE_INFO, ProbeStage.NOTIFY}


async def test_v2_reply_during_cleanup_rules_out_classic_fallback() -> None:
    """A DEVICE_INFO reply parsed after the wait still proves the V2 key."""
    credentials = v2_credentials()
    clients: list[Any] = []
    stages: list[ProbeStage] = []

    async def late_reply(
        device: probe_module._ProbeDevice,
        _received: asyncio.Future[None],
        _enable_status: Callable[[], None],
    ) -> ProbeOutcome:
        """Parse a V2 reply after the stage was set, as during cleanup."""
        await device._try_establish_connection()
        device.stage = ProbeStage.DEVICE_INFO
        device.device_info_sent = True
        device._handle_device_info_response(device_info_response(b"rand42"))
        return ProbeOutcome.RETRYABLE

    with patch.object(probe_module._ProbeDevice, "authenticated_read", new=late_reply):
        result = await _detect(
            ENABLED,
            credentials,
            lambda: SilentDeviceInfoFirmware(credentials, SHADE_DATA),
            clients,
            stages,
        )
    assert result is None
    assert len(clients) == len(ConnectionProfile)
    assert _sent_flags(clients) == []
    assert stages == [ProbeStage.DEVICE_INFO] * len(ConnectionProfile)


async def test_recorded_pair_refusal_stops_the_fallback_profiles() -> None:
    """A recorded PAIR_REJECTED stops the loop even if cleanup hides REJECTED."""
    credentials = v2_credentials()
    stages: list[ProbeStage] = []

    async def refuse(*args: Any, **_kwargs: Any) -> ProbeOutcome:
        """Simulate cleanup replacing a refusal outcome while keeping its stage."""
        attempt_stages: list[ProbeStage] = args[5]
        attempt_stages.append(ProbeStage.PAIR_REJECTED)
        stages.extend(attempt_stages)
        return ProbeOutcome.RETRYABLE

    with patch(
        "custom_components.tuya_ble.tuya_ble.probe.async_probe_authenticated_status",
        new=AsyncMock(side_effect=refuse),
    ) as probe:
        verified, answered, sent = await probe_module._async_detect_with_login(
            make_device()._ble_device,
            v4_advertisement(uuid=credentials.uuid.encode(), service=ENABLED),
            credentials,
            EXPECTED,
            SecurityMode.CLASSIC,
            None,
            profiles=probe_module.CLASSIC_FALLBACK_PROFILES,
        )
    assert (verified, answered, sent) == (None, True, True)
    probe.assert_awaited_once()
    assert stages == [ProbeStage.PAIR_REJECTED]
