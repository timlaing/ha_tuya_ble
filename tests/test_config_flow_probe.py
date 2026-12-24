"""Automatic fallback is gated by authenticated status, not names or UUID guesses."""

# pylint: disable=protected-access,too-many-lines

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
import gc
import logging
import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow, FlowResultType
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_ble.cloud import (
    CLOUD_ERROR_NO_DEVICES,
    CLOUD_ERROR_PERMISSION_DENIED,
    CLOUD_ERROR_SYNC_FAILED,
    HASSTuyaBLEDeviceManager,
)
from custom_components.tuya_ble.config_flow import (
    PROBE_MAX_CANDIDATES,
    TuyaBLEConfigFlow,
    _forced_classic_login,
    _forced_security_mode,
)
from custom_components.tuya_ble.config_flow_state import probe_state as _probe_state
from custom_components.tuya_ble.const import (
    CONF_ADVERTISED_UUID,
    CONF_CLOUD_UUID,
    CONF_DEVICE_ID,
    CONF_UUID,
    DOMAIN,
)
from custom_components.tuya_ble.tuya_ble import SecurityMode, TuyaBLEDeviceCredentials
from custom_components.tuya_ble.tuya_ble.probe import ProbeOutcome
from tests.conftest import FakeBLEAddress, make_credentials
from tests.test_config_flow import (
    FakeDiscovery,
    FakeManager,
    _verified_classic,
    build_flow,
)


class CandidateManager(FakeManager):
    """Cloud cache with candidate credentials and no exact UUID match."""

    def __init__(self, candidates: list[TuyaBLEDeviceCredentials]) -> None:
        super().__init__()
        self.candidates = candidates

    async def get_probe_candidates(
        self,
        advertised_uuid: str,
        product_id: str | None,
        *,
        allow_advertised_uuid: bool = False,
    ) -> tuple[int, Iterator[TuyaBLEDeviceCredentials]]:
        return len(self.candidates), iter(self.candidates)


def make_cloud_record(**overrides: Any) -> Any:
    """Build a minimal tuya_sharing cloud record for candidate selection."""
    values: dict[str, Any] = {
        "id": "cloud-device",
        "uuid": "1234567890abcdef",
        "local_key": "abcdef",
        "category": "wk",
        "product_id": "prod",
        "name": "Cloud device",
        "product_name": "Product",
        "function": {},
        "status_range": {},
        "local_strategy": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def real_cloud_manager(
    hass: HomeAssistant, devices: list[Any]
) -> HASSTuyaBLEDeviceManager:
    """Wire a real cloud manager to an in-memory SDK device map."""
    manager = HASSTuyaBLEDeviceManager(hass, {})
    manager._manager = cast(
        Any, SimpleNamespace(device_map={device.id: device for device in devices})
    )
    return manager


@dataclass
class RemovalSetupGate:
    """Pause one setup await while allowing its result to outlive flow removal."""

    stage: str
    discovery: FakeDiscovery
    candidate: TuyaBLEDeviceCredentials
    original_set_unique_id: Callable[..., Awaitable[Any]]
    matched: bool
    lookup_fails: bool
    started: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)
    lookup_calls: int = 0

    async def pause_at(self, current_stage: str) -> None:
        """Hold the selected setup await until the flow has been removed."""
        if current_stage == self.stage:
            self.started.set()
            await self.resume.wait()

    async def set_unique_id(self, address: str, *, raise_on_progress: bool) -> None:
        """Preserve normal identity setup before pausing its completion."""
        await self.original_set_unique_id(address, raise_on_progress=raise_on_progress)
        await self.pause_at("unique_id")

    async def scan(self, _address: str) -> FakeDiscovery:
        """Return discovery data even if the pending scan outlives removal."""
        await self.pause_at("scan")
        return self.discovery

    async def lookup_credentials(
        self,
        _uuid: str,
        *,
        force_update: bool = False,
        product_id: str | None = None,  # pylint: disable=unused-argument
    ) -> TuyaBLEDeviceCredentials | None:
        """Let cached and forced lookups finish after their flow is removed."""
        self.lookup_calls += 1
        assert force_update is (self.lookup_calls == 2)
        current_stage = "cached_lookup" if self.lookup_calls == 1 else "forced_lookup"
        await self.pause_at(current_stage)
        if current_stage == self.stage:
            if self.lookup_fails:
                raise OSError("private-lookup-failure")
            if self.matched:
                return self.candidate
        return None


def _flow(
    hass: HomeAssistant, candidates: list[TuyaBLEDeviceCredentials]
) -> tuple[TuyaBLEConfigFlow, FakeDiscovery]:
    flow = build_flow(hass)
    flow._manager = cast(Any, CandidateManager(candidates))
    discovery = FakeDiscovery()
    discovery.device = FakeBLEAddress()
    flow._discovered_devices[discovery.address] = discovery  # type: ignore[assignment]
    return flow, discovery


async def _setup(
    flow: TuyaBLEConfigFlow,
    discovery: FakeDiscovery,
    mapped_dp_ids: frozenset[int] | None = frozenset({1, 2, 3}),
) -> tuple[Any, Any]:
    """Drive setup to a result; ``mapped_dp_ids=None`` uses the real registry."""
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(flow, "_async_scan_device", return_value=discovery)
        )
        stack.enter_context(
            patch(
                "custom_components.tuya_ble.config_flow.async_setup_registry",
                new_callable=AsyncMock,
            )
        )
        if mapped_dp_ids is not None:
            stack.enter_context(
                patch(
                    "custom_components.tuya_ble.config_flow.get_mapped_dp_ids",
                    return_value=mapped_dp_ids,
                )
            )
        stack.enter_context(
            patch.object(
                flow, "_async_refresh_discovered_devices", new_callable=AsyncMock
            )
        )
        result = await flow.async_step_device({"address": discovery.address})
        if result["type"] == FlowResultType.CREATE_ENTRY:
            return result, None
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None
        await flow._probe_task
        done = await flow.async_step_probe()
        assert done["type"] == FlowResultType.SHOW_PROGRESS_DONE
        result = await flow.async_step_probe_finish()
        if result["type"] == FlowResultType.FORM:
            assert result["errors"] is not None
            return None, result["errors"]["base"]
        return result, None


@pytest.mark.parametrize(
    ("results", "selected", "error", "expected_uuids"),
    [
        ([ProbeOutcome.MATCHED], "1234567890abcdef", None, ["1234567890abcdef"]),
        (
            [ProbeOutcome.REJECTED, ProbeOutcome.MATCHED],
            "cloud-uuid",
            None,
            ["1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.REJECTED, ProbeOutcome.REJECTED],
            None,
            "device_not_registered",
            ["1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.INCONCLUSIVE, ProbeOutcome.INCONCLUSIVE],
            None,
            "bluetooth_probe_failed",
            ["1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.INCONCLUSIVE, ProbeOutcome.MATCHED],
            "cloud-uuid",
            None,
            ["1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.INCONCLUSIVE, ProbeOutcome.REJECTED],
            None,
            "bluetooth_probe_failed",
            ["1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.REJECTED, ProbeOutcome.INCONCLUSIVE],
            None,
            "bluetooth_probe_failed",
            ["1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.RETRYABLE, ProbeOutcome.MATCHED],
            "1234567890abcdef",
            None,
            ["1234567890abcdef", "1234567890abcdef"],
        ),
        (
            [ProbeOutcome.RETRYABLE, ProbeOutcome.RETRYABLE, ProbeOutcome.MATCHED],
            "cloud-uuid",
            None,
            ["1234567890abcdef", "1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.REJECTED, ProbeOutcome.RETRYABLE, ProbeOutcome.MATCHED],
            "cloud-uuid",
            None,
            ["1234567890abcdef", "cloud-uuid", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.RETRYABLE, ProbeOutcome.INCONCLUSIVE, ProbeOutcome.MATCHED],
            "cloud-uuid",
            None,
            ["1234567890abcdef", "1234567890abcdef", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.RETRYABLE] * 4,
            None,
            "bluetooth_probe_failed",
            ["1234567890abcdef", "1234567890abcdef", "cloud-uuid", "cloud-uuid"],
        ),
        (
            [ProbeOutcome.RETRYABLE, ProbeOutcome.REJECTED, ProbeOutcome.REJECTED],
            None,
            "device_not_registered",
            ["1234567890abcdef", "1234567890abcdef", "cloud-uuid"],
        ),
    ],
)
async def test_probe_order_and_outcomes(
    hass: HomeAssistant,
    results: list[ProbeOutcome],
    selected: str | None,
    error: str | None,
    expected_uuids: list[str],
) -> None:
    """Retry transport failures once and advance after all other failed outcomes."""
    candidate = make_credentials(
        uuid="cloud-uuid", product_id="prod", local_key="abcdef"
    )
    flow, discovery = _flow(hass, [candidate])
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        side_effect=results,
    ) as probe:
        outcome, failure = await _setup(flow, discovery)
    assert failure == error
    assert probe.await_count == len(results)
    uuids = [call.args[3] for call in probe.await_args_list]
    assert uuids == expected_uuids
    if selected:
        assert outcome["type"] == FlowResultType.CREATE_ENTRY
        assert outcome["data"][CONF_UUID] == selected
        assert outcome["data"][CONF_CLOUD_UUID] == candidate.uuid
        assert outcome["data"][CONF_ADVERTISED_UUID] == "1234567890abcdef"
    else:
        assert outcome is None


async def test_unbound_skips_probe(hass: HomeAssistant) -> None:
    """Unbound devices are not paired merely to identify a candidate."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    assert discovery.manufacturer_data is not None
    discovery.manufacturer_data[2000] = (
        bytes([0, 2]) + discovery.manufacturer_data[2000][2:]
    )
    discovery.advertisement.manufacturer_data = discovery.manufacturer_data
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
    ) as probe:
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_not_registered"
    probe.assert_not_awaited()


async def test_unmapped_candidate_skips_ble_authentication(hass: HomeAssistant) -> None:
    """Without a known status DP, an authentication response is insufficient."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
    ) as probe:
        result, error = await _setup(flow, discovery, frozenset())
    assert result is None
    assert error == "device_not_registered"
    probe.assert_not_awaited()


@pytest.mark.parametrize("refresh_failed", [False, True])
async def test_candidate_cap_and_exact_match(
    hass: HomeAssistant, refresh_failed: bool
) -> None:
    """Only the capped candidates are probed; an exact match probes none."""
    flow, discovery = _flow(
        hass,
        [
            make_credentials(uuid=f"other-{i}", device_id=f"device-{i}")
            for i in range(PROBE_MAX_CANDIDATES + 1)
        ],
    )
    manager = flow._manager
    assert manager is not None
    with (
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.REJECTED,
        ) as probe,
        patch.object(
            manager,
            "get_device_credentials_by_uuid",
            new_callable=AsyncMock,
            return_value=None,
            side_effect=OSError("cloud unavailable") if refresh_failed else None,
        ),
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == (
        "cloud_refresh_failed" if refresh_failed else "device_not_registered"
    )
    assert probe.await_count == 2 * PROBE_MAX_CANDIDATES
    assert list(
        dict.fromkeys(call.args[2].device_id for call in probe.await_args_list)
    ) == [f"device-{i}" for i in range(PROBE_MAX_CANDIDATES)]

    flow._manager = cast(Any, FakeManager(make_credentials()))
    with (
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.REJECTED,
        ) as probe,
        patch(
            "custom_components.tuya_ble.config_flow.async_detect_classic_credentials",
            side_effect=_verified_classic,
        ) as detect,
    ):
        result, error = await _setup(flow, discovery)
    assert error is None
    assert result["type"] == FlowResultType.CREATE_ENTRY
    probe.assert_not_awaited()
    detect.assert_awaited_once()


async def test_exact_uuid_unclaimed_device_is_verified_by_classic_handshake(
    hass: HomeAssistant,
) -> None:
    """An exact cloud match still proves a classic handshake before saving."""
    credentials = make_credentials(
        uuid="1234567890abcdef", device_id="free-device", product_id="prod"
    )
    flow, discovery = _flow(hass, [])
    manager = cast(CandidateManager, flow._manager)
    manager.credentials = credentials
    with (
        patch.object(flow, "_async_probe_fallback", new_callable=AsyncMock) as fallback,
        patch(
            "custom_components.tuya_ble.config_flow.async_detect_classic_credentials",
            side_effect=_verified_classic,
        ) as detect,
    ):
        result, error = await _setup(flow, discovery)
    assert error is None
    assert result is not None
    assert result["type"] == FlowResultType.CREATE_ENTRY
    entry_data = cast(dict[str, Any], result["data"])
    assert entry_data[CONF_DEVICE_ID] == credentials.device_id
    fallback.assert_not_awaited()
    detect.assert_awaited_once()


async def test_exact_uuid_claimed_device_requires_authenticated_probe(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A configured cloud ID is explicitly probed and cannot create a duplicate."""
    credentials = make_credentials(
        uuid="1234567890abcdef",
        device_id="claimed-device",
        product_id="prod",
        local_key="claimed-secret-key",
    )
    existing = MockConfigEntry(
        domain=DOMAIN, data={CONF_DEVICE_ID: credentials.device_id}
    )
    existing.add_to_hass(hass)
    flow, discovery = _flow(hass, [])
    manager = real_cloud_manager(
        hass,
        [
            make_cloud_record(
                id=credentials.device_id,
                uuid=credentials.uuid,
                product_id=credentials.product_id,
                local_key=credentials.local_key,
            )
        ],
    )
    flow._manager = cast(Any, manager)
    count, candidates = await manager.get_probe_candidates(
        credentials.uuid, credentials.product_id, allow_advertised_uuid=True
    )
    assert count == 0
    assert not list(candidates)
    with (
        patch.object(
            manager, "get_probe_candidates", wraps=manager.get_probe_candidates
        ) as selection,
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.MATCHED,
        ) as probe,
        caplog.at_level(logging.DEBUG),
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_verification_expired"
    selection.assert_awaited_once_with(
        credentials.uuid, credentials.product_id, allow_advertised_uuid=True
    )
    probe.assert_awaited_once()
    assert probe.await_args is not None
    probed = probe.await_args.args[2]
    assert probed.device_id == credentials.device_id
    assert probed.uuid == credentials.uuid
    assert probe.await_args.args[3] == credentials.uuid
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    assert entries[0].entry_id == existing.entry_id
    assert discovery.address in caplog.text
    assert "cloud device ID already configured" in caplog.text
    assert credentials.device_id not in caplog.text
    assert credentials.local_key not in caplog.text


async def test_claimed_exact_probe_error_survives_empty_fallback(
    hass: HomeAssistant,
) -> None:
    """A failed claimed probe is not masked by an empty fallback candidate list."""
    credentials = make_credentials(
        uuid="1234567890abcdef",
        device_id="claimed-device",
        product_id="prod",
        local_key="claimed-secret-key",
    )
    MockConfigEntry(
        domain=DOMAIN, data={CONF_DEVICE_ID: credentials.device_id}
    ).add_to_hass(hass)
    flow, discovery = _flow(hass, [])
    flow._manager = cast(
        Any,
        real_cloud_manager(
            hass,
            [
                make_cloud_record(
                    id=credentials.device_id,
                    uuid=credentials.uuid,
                    product_id=credentials.product_id,
                    local_key=credentials.local_key,
                )
            ],
        ),
    )
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        return_value=ProbeOutcome.INCONCLUSIVE,
    ) as probe:
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "bluetooth_probe_failed"
    probe.assert_awaited_once()
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_claimed_exact_rejection_still_probes_fallback_candidate(
    hass: HomeAssistant,
) -> None:
    """A rejected claimed record does not hide an unrelated authenticated match."""
    claimed = make_credentials(
        uuid="1234567890abcdef",
        device_id="claimed-device",
        product_id="prod",
        local_key="claimed-secret-key",
    )
    MockConfigEntry(
        domain=DOMAIN, data={CONF_DEVICE_ID: claimed.device_id}
    ).add_to_hass(hass)
    fallback = make_credentials(
        uuid="other-uuid",
        device_id="fallback-device",
        product_id="prod",
        local_key="fallback-secret-key",
    )
    flow, discovery = _flow(hass, [])
    flow._manager = cast(
        Any,
        real_cloud_manager(
            hass,
            [
                make_cloud_record(
                    id=claimed.device_id,
                    uuid=claimed.uuid,
                    product_id=claimed.product_id,
                    local_key=claimed.local_key,
                ),
                make_cloud_record(
                    id=fallback.device_id,
                    uuid=fallback.uuid,
                    product_id=fallback.product_id,
                    local_key=fallback.local_key,
                ),
            ],
        ),
    )
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        side_effect=[ProbeOutcome.REJECTED, ProbeOutcome.MATCHED],
    ) as probe:
        result, error = await _setup(flow, discovery)
    assert error is None
    assert result is not None
    assert result["type"] == FlowResultType.CREATE_ENTRY
    entry_data = cast(dict[str, Any], result["data"])
    assert entry_data[CONF_DEVICE_ID] == fallback.device_id
    assert probe.await_count == 2
    probed_ids = [call.args[2].device_id for call in probe.await_args_list]
    assert probed_ids == [claimed.device_id, fallback.device_id]


@pytest.mark.parametrize("candidates", [3, PROBE_MAX_CANDIDATES + 2])
async def test_candidate_cap_reports_probe_progress(
    hass: HomeAssistant, candidates: int
) -> None:
    """Each probe reports its attempt number, capped at the cap."""
    total = min(candidates, PROBE_MAX_CANDIDATES)
    flow, discovery = _flow(
        hass,
        [
            make_credentials(uuid=f"cloud-{index}", device_id=f"device-{index}")
            for index in range(candidates)
        ],
    )
    placeholders: list[dict[str, str]] = []

    def record_refresh() -> None:
        assert flow._probe_progress_placeholders is not None
        placeholders.append(dict(flow._probe_progress_placeholders))

    with (
        patch.object(flow, "async_update_progress") as update_progress,
        patch.object(flow, "async_notify_flow_changed", side_effect=record_refresh),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.REJECTED,
        ) as probe,
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_not_registered"
    assert list(
        dict.fromkeys(call.args[2].device_id for call in probe.await_args_list)
    ) == [f"device-{index}" for index in range(total)]
    update_progress.assert_not_called()
    assert placeholders == [{"done": str(index + 1)} for index in range(total)]
    assert flow._probe_progress_action == "testing_credentials"


async def test_claimed_probe_shares_budget_with_fallbacks(
    hass: HomeAssistant,
) -> None:
    """A counted claimed attempt leaves only the remaining slots for fallbacks."""
    advertised_uuid = "1234567890abcdef"
    claimed = make_credentials(
        uuid=advertised_uuid,
        device_id="claimed-device",
        product_id="prod",
        local_key="claimed-secret-key",
    )
    MockConfigEntry(
        domain=DOMAIN, data={CONF_DEVICE_ID: claimed.device_id}
    ).add_to_hass(hass)
    records = [
        make_cloud_record(
            id=claimed.device_id,
            uuid=advertised_uuid,
            product_id="prod",
            local_key=claimed.local_key,
        )
    ]
    records.extend(
        make_cloud_record(
            id=f"device-{index}", uuid=f"other-{index}", product_id="prod"
        )
        for index in range(PROBE_MAX_CANDIDATES)
    )
    flow, discovery = _flow(hass, [])
    flow._manager = cast(Any, real_cloud_manager(hass, records))
    placeholders: list[dict[str, str]] = []

    def record_refresh() -> None:
        assert flow._probe_progress_placeholders is not None
        placeholders.append(dict(flow._probe_progress_placeholders))

    with (
        patch.object(flow, "async_notify_flow_changed", side_effect=record_refresh),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.REJECTED,
        ) as probe,
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_not_registered"
    probed_ids = list(
        dict.fromkeys(call.args[2].device_id for call in probe.await_args_list)
    )
    assert len(probed_ids) == PROBE_MAX_CANDIDATES
    assert probed_ids == [claimed.device_id] + [
        f"device-{index}" for index in range(PROBE_MAX_CANDIDATES - 1)
    ]
    assert placeholders == [
        {"done": str(index + 1)} for index in range(PROBE_MAX_CANDIDATES)
    ]


async def test_claimed_probe_can_exhaust_shared_budget(hass: HomeAssistant) -> None:
    """No fallback probe starts once the claimed attempt used the last slot."""
    advertised_uuid = "1234567890abcdef"
    claimed = make_credentials(
        uuid=advertised_uuid,
        device_id="claimed-device",
        product_id="prod",
        local_key="claimed-secret-key",
    )
    MockConfigEntry(
        domain=DOMAIN, data={CONF_DEVICE_ID: claimed.device_id}
    ).add_to_hass(hass)
    records = [
        make_cloud_record(
            id=claimed.device_id,
            uuid=advertised_uuid,
            product_id="prod",
            local_key=claimed.local_key,
        ),
        make_cloud_record(id="fallback-device", uuid="other", product_id="prod"),
    ]
    flow, discovery = _flow(hass, [])
    flow._manager = cast(Any, real_cloud_manager(hass, records))
    with (
        patch("custom_components.tuya_ble.config_flow.PROBE_MAX_CANDIDATES", 1),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.REJECTED,
        ) as probe,
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_not_registered"
    assert list(
        dict.fromkeys(call.args[2].device_id for call in probe.await_args_list)
    ) == [claimed.device_id]
    assert flow._probe_progress_placeholders == {"done": "1"}


async def test_claimed_record_held_elsewhere_takes_no_probe_slot(
    hass: HomeAssistant,
) -> None:
    """A claimed record that another flow holds is not probed."""
    claimed = make_credentials(
        uuid="1234567890abcdef", device_id="claimed-device", product_id="prod"
    )
    MockConfigEntry(
        domain=DOMAIN, data={CONF_DEVICE_ID: claimed.device_id}
    ).add_to_hass(hass)
    flow, discovery = _flow(
        hass, [make_credentials(uuid="other-1", device_id="device-1")]
    )
    manager = cast(CandidateManager, flow._manager)
    manager.credentials = claimed
    claims = _probe_state(hass)[1]
    claims[claimed.device_id] = (object(), discovery.address, time.monotonic() + 60)
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        return_value=ProbeOutcome.REJECTED,
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_not_registered"
    assert flow._probe_progress_placeholders == {"done": "1"}


async def test_held_and_unmapped_fallbacks_are_not_probed(
    hass: HomeAssistant,
) -> None:
    """Fallbacks held by another flow or without mapped DPs do no BLE I/O."""
    mapped = {"category": "wk", "product_id": "nhj2j7su"}
    flow, discovery = _flow(
        hass,
        [
            make_credentials(uuid="other-1", device_id="device-1", **mapped),
            make_credentials(uuid="other-2", device_id="device-2", **mapped),
            make_credentials(
                uuid="other-3", device_id="device-3", category="wk", product_id="nope"
            ),
        ],
    )
    claims = _probe_state(hass)[1]
    claims["device-2"] = (object(), discovery.address, time.monotonic() + 60)
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        return_value=ProbeOutcome.REJECTED,
    ) as probe:
        result, error = await _setup(flow, discovery, None)
    assert result is None
    assert error == "device_not_registered"
    assert list(
        dict.fromkeys(call.args[2].device_id for call in probe.await_args_list)
    ) == ["device-1"]
    assert flow._probe_progress_placeholders == {"done": "1"}


async def test_hint_and_fallback_records_share_progress_total(
    hass: HomeAssistant,
) -> None:
    """The progress total counts fallbacks omitted from the hinted count."""
    advertised_uuid = "1234567890abcdef"
    records = [
        make_cloud_record(id="hint-device", uuid=advertised_uuid, product_id="prod"),
        make_cloud_record(id="fallback-1", uuid="other-1", product_id="prod"),
        make_cloud_record(id="fallback-2", uuid="other-2", product_id="prod"),
    ]
    flow, discovery = _flow(hass, [])
    manager = real_cloud_manager(hass, records)
    flow._manager = cast(Any, manager)
    placeholders: list[dict[str, str]] = []

    def record_refresh() -> None:
        assert flow._probe_progress_placeholders is not None
        placeholders.append(dict(flow._probe_progress_placeholders))

    with (
        patch.object(flow, "async_notify_flow_changed", side_effect=record_refresh),
        patch.object(
            manager,
            "get_device_credentials_by_uuid",
            new_callable=AsyncMock,
            return_value=None,
        ) as lookup,
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.REJECTED,
        ) as probe,
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_not_registered"
    assert lookup.await_count > 0
    assert list(
        dict.fromkeys(call.args[2].device_id for call in probe.await_args_list)
    ) == ["hint-device", "fallback-1", "fallback-2"]
    assert placeholders == [{"done": "1"}, {"done": "2"}, {"done": "3"}]


async def test_probe_number_is_published_before_the_probe(hass: HomeAssistant) -> None:
    """The active credential number is visible while the BLE probe runs."""
    flow, discovery = _flow(
        hass, [make_credentials(uuid="other-1", device_id="device-1")]
    )
    seen: list[dict[str, str]] = []

    async def record_probe(*_args: Any, **_kwargs: Any) -> ProbeOutcome:
        assert flow._probe_progress_placeholders is not None
        seen.append(dict(flow._probe_progress_placeholders))
        return ProbeOutcome.REJECTED

    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        side_effect=record_probe,
    ):
        await _setup(flow, discovery)
    assert seen
    assert all(placeholders == {"done": "1"} for placeholders in seen)


async def test_probe_step_reuses_latest_progress_action(hass: HomeAssistant) -> None:
    """A frontend refresh while probing shows the current probe text."""
    flow = build_flow(hass)
    task = hass.async_create_task(asyncio.sleep(0.01))
    flow._probe_task = cast(Any, task)
    flow._probe_progress_action = "testing_credentials"
    flow._probe_progress_placeholders = {"done": "2"}
    try:
        progress = await flow.async_step_probe()
    finally:
        await task
    assert progress["type"] == FlowResultType.SHOW_PROGRESS
    assert progress["progress_action"] == "testing_credentials"
    assert progress["description_placeholders"] == {"done": "2"}


async def test_first_candidate_rejected_then_second_matches(
    hass: HomeAssistant,
) -> None:
    """Advance candidates after both pair UUIDs conclusively reject."""
    candidates = [
        make_credentials(uuid="cloud-a", device_id="device-a", product_id="prod"),
        make_credentials(uuid="cloud-b", device_id="device-b", product_id="prod"),
    ]
    flow, discovery = _flow(hass, candidates)
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        side_effect=[
            ProbeOutcome.REJECTED,
            ProbeOutcome.REJECTED,
            ProbeOutcome.MATCHED,
        ],
    ) as probe:
        result, error = await _setup(flow, discovery)
    assert error is None
    assert result["data"]["device_id"] == "device-b"
    assert [call.args[3] for call in probe.await_args_list] == [
        "1234567890abcdef",
        "cloud-a",
        "1234567890abcdef",
    ]


async def test_indistinguishable_matches_leave_identity_unresolved(
    hass: HomeAssistant,
) -> None:
    """Two matching records are not resolved by silently storing the first."""
    candidates = [
        make_credentials(
            uuid="1234567890abcdef", device_id=device_id, product_id="prod"
        )
        for device_id in ("device-a", "device-b")
    ]
    flow, discovery = _flow(hass, candidates)
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        return_value=ProbeOutcome.MATCHED,
    ) as probe:
        result, error = await _setup(flow, discovery)

    assert result is None
    assert error == "ambiguous_cloud_identity"
    assert probe.await_count == 2
    assert not _probe_state(hass)[1]


async def test_sole_match_is_stored_after_other_candidates_fail(
    hass: HomeAssistant,
) -> None:
    """A single match still wins, even with candidates probed after it."""
    candidates = [
        make_credentials(
            uuid="1234567890abcdef", device_id=device_id, product_id="prod"
        )
        for device_id in ("device-a", "device-b", "device-c")
    ]
    flow, discovery = _flow(hass, candidates)
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        side_effect=[
            ProbeOutcome.REJECTED,
            ProbeOutcome.MATCHED,
            ProbeOutcome.REJECTED,
        ],
    ) as probe:
        result, error = await _setup(flow, discovery)

    assert error is None
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE_ID] == "device-b"
    assert result["data"][CONF_UUID] == "1234567890abcdef"
    assert probe.await_count == 3
    assert set(_probe_state(hass)[1]) == {"device-b"}


async def test_probe_reservation_and_expiration(hass: HomeAssistant) -> None:
    """Overlapping flows cannot claim one cloud ID; expired claims can retry."""
    candidate = make_credentials(
        uuid="cloud-uuid", product_id="prod", local_key="abcdef"
    )
    first, discovery = _flow(hass, [candidate])
    with patch(
        "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
        new_callable=AsyncMock,
        return_value=ProbeOutcome.MATCHED,
    ) as probe:
        result, error = await _setup(first, discovery)
        assert error is None
        assert result["type"] == FlowResultType.CREATE_ENTRY
        second, _ = _flow(hass, [candidate])
        result, error = await _setup(second, discovery)
        assert result is None
        assert error == "device_not_registered"
        assert probe.await_count == 1
        _probe_state(hass)[1][candidate.device_id] = (
            first._probe_claim_owner,
            discovery.address,
            time.monotonic() - 1,
        )
        result, error = await _setup(second, discovery)
        assert error is None
        assert result["type"] == FlowResultType.CREATE_ENTRY
    assert probe.await_count == 2


async def test_probe_claim_released_on_entry_failure(hass: HomeAssistant) -> None:
    """Failed config-entry creation must not reserve a candidate indefinitely."""
    candidate = make_credentials(uuid="cloud-uuid", product_id="prod")
    flow, discovery = _flow(hass, [candidate])
    with (
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.MATCHED,
        ),
        patch.object(flow, "async_create_entry", side_effect=RuntimeError("synthetic")),
        pytest.raises(RuntimeError, match="synthetic"),
    ):
        await _setup(flow, discovery)
    assert candidate.device_id not in _probe_state(hass)[1]


async def test_progress_resumes_without_repeating_scan_or_probe(
    hass: HomeAssistant,
) -> None:
    """Re-entering an in-progress flow keeps one probe task and the same BLE scan."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    started = asyncio.Event()
    release = asyncio.Event()

    async def pending_probe(*args: Any) -> tuple[None, None, str]:
        started.set()
        await release.wait()
        return None, None, "device_not_registered"

    with (
        patch.object(flow, "_async_probe_fallback", side_effect=pending_probe) as probe,
        patch.object(flow, "_async_scan_device", return_value=discovery) as scan,
        patch.object(flow, "_async_refresh_discovered_devices", new_callable=AsyncMock),
    ):
        first, _ = await flow._async_setup_address(discovery.address)
        assert first is not None
        assert first["type"] == FlowResultType.SHOW_PROGRESS
        assert first["progress_action"] == "verify_device"
        await started.wait()
        task = flow._probe_task
        second, _ = await flow._async_setup_address(discovery.address)
        assert second is not None
        assert second["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is task
        scan.assert_awaited_once()
        probe.assert_awaited_once()
        release.set()
        assert task is not None
        await task
        assert (await flow.async_step_probe())[
            "type"
        ] == FlowResultType.SHOW_PROGRESS_DONE
        form = await flow.async_step_probe_finish()
        assert form["errors"] is not None
        assert form["errors"]["base"] == "device_not_registered"


async def test_cancelled_progress_returns_safe_retry_form(hass: HomeAssistant) -> None:
    """Closing a progress dialog cannot create an entry or restart the probe."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    started = asyncio.Event()

    async def pending_probe(*args: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    with (
        patch.object(flow, "_async_probe_fallback", side_effect=pending_probe),
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch.object(flow, "_async_refresh_discovered_devices", new_callable=AsyncMock),
    ):
        progress = await flow.async_step_device({"address": discovery.address})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        await started.wait()
        task = flow._probe_task
        assert task is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await flow.async_step_probe()
        result = await flow.async_step_probe_finish()
        assert result["errors"] is not None
        assert result["errors"]["base"] == "bluetooth_probe_failed"


async def test_discovery_probe_failure_returns_to_discovered_device(
    hass: HomeAssistant,
) -> None:
    """Bluetooth-initiated setup never switches to the manual device picker."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    flow.discovery_info = cast(Any, discovery)
    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch.object(
            flow,
            "_async_probe_fallback",
            new_callable=AsyncMock,
            return_value=(None, None, "device_not_registered"),
        ),
    ):
        progress = await flow.async_step_discovered_device({})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None
        await flow._probe_task
        assert (await flow.async_step_probe())[
            "type"
        ] == FlowResultType.SHOW_PROGRESS_DONE
        form = await flow.async_step_probe_finish()
    assert form["step_id"] == "discovered_device"
    assert form["errors"] is not None
    assert form["errors"]["base"] == "device_not_registered"


async def test_progress_exception_has_no_secret_in_error(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cloud failures present a generic retry error without logging exception text."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch.object(flow, "_async_refresh_discovered_devices", new_callable=AsyncMock),
        patch.object(
            flow,
            "_async_probe_fallback",
            new_callable=AsyncMock,
            side_effect=RuntimeError("secret-from-cloud"),
        ),
        caplog.at_level(logging.DEBUG),
    ):
        progress = await flow.async_step_device({"address": discovery.address})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None
        with pytest.raises(RuntimeError):
            await flow._probe_task
        await flow.async_step_probe()
        form = await flow.async_step_probe_finish()
    assert form["errors"] is not None
    assert form["errors"]["base"] == "probe_setup_failed"
    assert "secret-from-cloud" not in caplog.text


async def test_forced_cloud_refresh_failure_uses_cached_verified_candidate(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed refresh does not discard a candidate proven by authenticated BLE."""
    candidate = make_credentials(uuid="cloud-uuid", product_id="prod")
    flow, discovery = _flow(hass, [candidate])
    manager = flow._manager
    assert manager is not None
    with (
        patch.object(
            manager,
            "get_device_credentials_by_uuid",
            new_callable=AsyncMock,
            side_effect=[None, OSError("private-cloud-error")],
        ) as lookup,
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.MATCHED,
        ),
        caplog.at_level(logging.DEBUG),
    ):
        result, error = await _setup(flow, discovery)
    assert error is None
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert lookup.await_count == 2
    assert "private-cloud-error" not in caplog.text


async def test_refresh_failure_without_verifiable_candidate_is_retryable(
    hass: HomeAssistant,
) -> None:
    """A failed refresh cannot prove the account has no cloud record."""
    flow, discovery = _flow(hass, [])
    manager = flow._manager
    assert manager is not None
    with patch.object(
        manager,
        "get_device_credentials_by_uuid",
        new_callable=AsyncMock,
        side_effect=[None, OSError("cloud unavailable")],
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "cloud_refresh_failed"


async def test_registry_failure_is_not_reported_as_bluetooth_failure(
    hass: HomeAssistant,
) -> None:
    """A registry initialization error cannot be fixed by moving closer to BLE."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch.object(flow, "_async_refresh_discovered_devices", new_callable=AsyncMock),
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            new_callable=AsyncMock,
            side_effect=OSError("unreadable descriptors"),
        ),
    ):
        progress = await flow.async_step_device({"address": discovery.address})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None
        with pytest.raises(OSError):
            await flow._probe_task
        await flow.async_step_probe()
        form = await flow.async_step_probe_finish()
    assert form["errors"] is not None
    assert form["errors"]["base"] == "probe_setup_failed"


@pytest.mark.parametrize("stale_reason", ["expired", "reclaimed", "configured"])
async def test_stale_claim_does_not_create_an_entry(
    hass: HomeAssistant, stale_reason: str
) -> None:
    """Expiry, reassignment, or another entry invalidate a progress result."""
    candidate = make_credentials(uuid="cloud-uuid", product_id="prod")
    flow, discovery = _flow(hass, [candidate])
    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch.object(flow, "_async_refresh_discovered_devices", new_callable=AsyncMock),
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.tuya_ble.config_flow.get_mapped_dp_ids",
            return_value=frozenset({1}),
        ),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.MATCHED,
        ),
        patch.object(flow, "async_create_entry") as create_entry,
    ):
        progress = await flow.async_step_device({"address": discovery.address})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None
        await flow._probe_task
        claims = _probe_state(hass)[1]
        owner, address, _ = claims[candidate.device_id]
        if stale_reason == "configured":
            MockConfigEntry(
                domain=DOMAIN, data={CONF_DEVICE_ID: candidate.device_id}
            ).add_to_hass(hass)
        else:
            claims[candidate.device_id] = (
                object() if stale_reason == "reclaimed" else owner,
                address,
                time.monotonic() + 120
                if stale_reason == "reclaimed"
                else time.monotonic() - 1,
            )
        await flow.async_step_probe()
        form = await flow.async_step_probe_finish()
        create_entry.assert_not_called()
    assert form["errors"] is not None
    assert form["errors"]["base"] == "device_verification_expired"
    assert (candidate.device_id in claims) is (stale_reason == "reclaimed")


async def test_removing_verified_flow_releases_only_owned_claims(
    hass: HomeAssistant,
) -> None:
    """Cancelling after verification immediately frees this flow's reservations."""
    candidate = make_credentials(uuid="cloud-uuid", product_id="prod")
    flow, discovery = _flow(hass, [candidate])
    flow.discovery_info = cast(Any, discovery)
    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.tuya_ble.config_flow.get_mapped_dp_ids",
            return_value=frozenset({1}),
        ),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.MATCHED,
        ),
    ):
        progress = await flow.async_step_discovered_device({})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None
        await flow._probe_task
    claims = _probe_state(hass)[1]
    other_claim = (object(), "another-address", time.monotonic() + 120)
    claims["other-device"] = other_claim
    assert candidate.device_id in claims
    flow.async_remove()
    assert claims == {"other-device": other_claim}
    # Removal is also safe without any task or owned claim.
    empty_flow, _ = _flow(hass, [])
    empty_flow.async_remove()
    assert claims == {"other-device": other_claim}


async def test_removing_flow_cancels_pending_probe(hass: HomeAssistant) -> None:
    """An unfinished probe cannot reserve a device after its flow is removed."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    flow.discovery_info = cast(Any, discovery)
    started = asyncio.Event()

    async def wait_for_registry(_hass: HomeAssistant) -> None:
        """Hold registry initialization until setup is cancelled."""
        started.set()
        await asyncio.Event().wait()

    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            side_effect=wait_for_registry,
        ),
    ):
        await flow.async_step_discovered_device({})
        await started.wait()
        task = flow._probe_task
        assert task is not None
        flow.async_remove()
        with pytest.raises(asyncio.CancelledError):
            await task
        await hass.async_block_till_done()
    assert _probe_state(hass)[1] == {}


async def test_failed_probe_is_observed_without_finish_step(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Discarding a failed flow cannot expose its unobserved exception text."""
    flow, discovery = _flow(hass, [make_credentials(uuid="cloud-uuid")])
    flow.discovery_info = cast(Any, discovery)
    loop = asyncio.get_running_loop()
    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            new_callable=AsyncMock,
            side_effect=OSError("private-probe-failure"),
        ),
        patch.object(loop, "call_exception_handler") as exception_handler,
        caplog.at_level(logging.DEBUG),
    ):
        progress = await flow.async_step_discovered_device({})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        # Do not await the failed task or request its result: the callback must
        # observe its exception even when the finish step is never entered.
        await hass.async_block_till_done()
        assert flow._probe_task is not None
        assert flow._probe_task.done()
        flow.async_remove()
        del progress, flow
        gc.collect()
        exception_handler.assert_not_called()
    assert "private-probe-failure" not in caplog.text


async def test_overlapping_device_selections_keep_probed_unique_id(
    hass: HomeAssistant,
) -> None:
    """An overlapping submission cannot replace the active probe's address."""
    candidate = make_credentials(uuid="cloud-uuid", product_id="prod")
    flow, discovery = _flow(hass, [candidate])
    scan_started = asyncio.Event()
    finish_scan = asyncio.Event()
    second_started = asyncio.Event()

    async def scan(address: str) -> FakeDiscovery:
        """Hold the first scan so another selection arrives before probing."""
        assert address == discovery.address
        scan_started.set()
        await finish_scan.wait()
        return discovery

    async def select_second() -> Any:
        """Submit a different address while the first scan is awaiting data."""
        second_started.set()
        return await flow.async_step_device({"address": "11:22:33:44:55:66"})

    with (
        patch.object(flow, "_async_scan_device", side_effect=scan) as scan_mock,
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.tuya_ble.config_flow.get_mapped_dp_ids",
            return_value=frozenset({1}),
        ),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.MATCHED,
        ),
    ):
        first = asyncio.create_task(
            flow.async_step_device({"address": discovery.address})
        )
        await scan_started.wait()
        second = asyncio.create_task(select_second())
        await second_started.wait()
        assert flow.unique_id == discovery.address
        finish_scan.set()
        results = await asyncio.gather(first, second)
        assert all(
            result["type"]
            in (FlowResultType.SHOW_PROGRESS, FlowResultType.SHOW_PROGRESS_DONE)
            for result in results
        )
        scan_mock.assert_awaited_once_with(discovery.address)
        assert flow.unique_id == discovery.address
        assert flow._probe_task is not None
        await flow._probe_task
        result = await flow.async_step_probe_finish()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["address"] == discovery.address
    assert flow.unique_id == discovery.address


async def test_verified_flow_finishes_while_other_probe_holds_lock(
    hass: HomeAssistant,
) -> None:
    """An unrelated probe cannot delay successful claim validation past its TTL."""
    candidate = make_credentials(uuid="cloud-uuid", product_id="prod")
    flow, discovery = _flow(hass, [candidate])
    flow.discovery_info = cast(Any, discovery)
    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.tuya_ble.config_flow.get_mapped_dp_ids",
            return_value=frozenset({1}),
        ),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            return_value=ProbeOutcome.MATCHED,
        ),
    ):
        progress = await flow.async_step_discovered_device({})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None
        await flow._probe_task
        lock = _probe_state(hass)[0]
        async with lock:
            result = await asyncio.wait_for(flow.async_step_probe_finish(), 0.1)
            assert lock.locked()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE_ID] == candidate.device_id


@pytest.mark.parametrize(
    ("stage", "matched", "lookup_fails"),
    [
        ("before_setup", False, False),
        ("unique_id", False, False),
        ("scan", False, False),
        ("cached_lookup", False, False),
        ("cached_lookup", True, False),
        ("cached_lookup", False, True),
        ("forced_lookup", False, False),
        ("forced_lookup", True, False),
        ("forced_lookup", False, True),
    ],
)
async def test_removed_flow_cannot_resume_setup(
    hass: HomeAssistant, stage: str, matched: bool, lookup_fails: bool
) -> None:
    """Removal during setup cannot start verification or persist an exact match."""
    candidate = make_credentials(uuid="cloud-uuid", product_id="prod")
    flow, discovery = _flow(hass, [candidate])
    manager = flow._manager
    assert manager is not None
    gate = RemovalSetupGate(
        stage, discovery, candidate, flow.async_set_unique_id, matched, lookup_fails
    )

    with (
        patch.object(flow, "async_set_unique_id", side_effect=gate.set_unique_id),
        patch.object(flow, "_async_scan_device", side_effect=gate.scan) as scan_mock,
        patch.object(
            manager,
            "get_device_credentials_by_uuid",
            side_effect=gate.lookup_credentials,
        ) as lookup,
        patch.object(flow, "async_create_entry") as create_entry,
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
        ) as probe,
    ):
        operation: Awaitable[Any]
        if stage == "before_setup":
            flow.async_remove()
            operation = flow.async_step_device({"address": discovery.address})
        else:
            operation = asyncio.create_task(
                flow.async_step_device({"address": discovery.address})
            )
            await gate.started.wait()
            flow.async_remove()
            gate.resume.set()
        with pytest.raises(AbortFlow) as aborted:
            await operation
        assert aborted.value.reason == "unknown"
        assert flow._probe_task is None
        assert _probe_state(hass)[1] == {}
        create_entry.assert_not_called()
        probe.assert_not_awaited()
        assert scan_mock.await_count == (
            0 if stage in ("before_setup", "unique_id") else 1
        )
        assert lookup.await_count == {"cached_lookup": 1, "forced_lookup": 2}.get(
            stage, 0
        )


@pytest.mark.parametrize(
    ("cloud_error", "expected"),
    [
        (CLOUD_ERROR_PERMISSION_DENIED, "cloud_permission_denied"),
        (CLOUD_ERROR_NO_DEVICES, "cloud_no_devices"),
        (CLOUD_ERROR_SYNC_FAILED, "cloud_sync_failed"),
    ],
)
async def test_cloud_failure_reason_is_reported(
    hass: HomeAssistant, cloud_error: str, expected: str
) -> None:
    """A failed cloud request names the actual reason, not a generic miss."""
    flow, discovery = _flow(hass, [])
    manager = flow._manager
    assert manager is not None
    cast(Any, manager).last_cloud_error = cloud_error
    with patch.object(
        manager,
        "get_device_credentials_by_uuid",
        new_callable=AsyncMock,
        return_value=None,
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == expected


async def test_unknown_cloud_failure_reason_falls_back(
    hass: HomeAssistant,
) -> None:
    """An unrecognised cloud reason keeps the generic not-registered error."""
    flow, discovery = _flow(hass, [])
    manager = flow._manager
    assert manager is not None
    cast(Any, manager).last_cloud_error = "unrecognised_reason"
    with patch.object(
        manager,
        "get_device_credentials_by_uuid",
        new_callable=AsyncMock,
        return_value=None,
    ):
        result, error = await _setup(flow, discovery)
    assert result is None
    assert error == "device_not_registered"


def test_forced_classic_login_follows_descriptor() -> None:
    """Only products marked as legacy in their descriptor force classic."""
    assert _forced_classic_login("jtmspro", "y2yaegze") is True
    assert _forced_classic_login("jtmspro", "2hmqh0ty") is True
    assert _forced_classic_login("jtmspro", "dappsdq4") is False
    assert _forced_classic_login(None, "y2yaegze") is False
    assert _forced_classic_login("jtmspro", "unknown") is False


def test_forced_security_mode_follows_descriptor() -> None:
    """The SecKey classic product (#257) forces v2; unmarked products do not."""
    assert _forced_security_mode("jtmspro", "ahz7wpy9") is SecurityMode.V2
    assert _forced_security_mode("jtmspro", "y2yaegze") is SecurityMode.CLASSIC
    assert _forced_security_mode("jtmspro", "2hmqh0ty") is SecurityMode.CLASSIC
    assert _forced_security_mode("jtmspro", "dappsdq4") is None
    assert _forced_security_mode(None, "ahz7wpy9") is None
    assert _forced_security_mode("jtmspro", "unknown") is None
