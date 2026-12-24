"""Unit tests for requested refreshes of the Tuya BLE data coordinator."""
# pylint: disable=protected-access
# The tests deliberately set up device/coordinator internals as test setup
# state, which is sanctioned by the project's test conventions.

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityDescription
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry, MockEntityPlatform

from custom_components.tuya_ble.const import DOMAIN
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.entity import TuyaBLEEntity
from tests.conftest import (
    StatusRecordingDevice,
    make_credentials,
    make_product_info,
    make_status_device,
)
from tests.test_coordinator import (
    ADDRESS,
    _FailingStatusDevice,
    _make_coord,
    _make_on_demand_coord,
    _PendingStatusDevice,
    _start_on_demand,
)

# Requested refreshes: `homeassistant.update_entity` reaches the coordinator
# through `CoordinatorEntity.async_update`, which calls `async_request_refresh`.

REFRESH_TIMEOUT = "custom_components.tuya_ble.coordinator.STATUS_REFRESH_TIMEOUT"


class _SelfCancellingStatusDevice(StatusRecordingDevice):
    """Device double whose status task cancels itself without a replacement."""

    async def update(self) -> bool:
        """Cancel this request so the refresh sees an unrelated cancellation."""
        self.status_requests.append(1)
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return False


class _ReplacingStatusDevice(StatusRecordingDevice):
    """Device whose first status request opens the link and is replaced."""

    def __init__(self, manager: Any, ble_device: Any, advertisement_data: Any) -> None:
        """Track whether the connect-triggered replacement has started."""
        super().__init__(manager, ble_device, advertisement_data)
        self.coordinator: TuyaBLECoordinator | None = None
        self.first_request = True
        self.replacement_started = asyncio.Event()
        self.original_task: asyncio.Task[None] | None = None
        self.replacement_task: asyncio.Task[None] | None = None

    async def update(self) -> bool:
        """Open the link on the first request, then stay in flight."""
        self.status_requests.append(1)
        # Yield so `async_create_task` stores this task before the callback
        # below cancels it and starts a replacement.
        await asyncio.sleep(0)
        if self.first_request:
            self.first_request = False
            assert self.coordinator is not None
            self.original_task = asyncio.current_task()
            self.coordinator._async_handle_connect()
            await asyncio.Event().wait()
        self.replacement_task = asyncio.current_task()
        self.replacement_started.set()
        await asyncio.Event().wait()
        return False


def _make_entity(
    hass: HomeAssistant, coordinator: TuyaBLECoordinator, key: str = "test"
) -> TuyaBLEEntity:
    """Build a coordinator entity, as the platforms do."""
    return TuyaBLEEntity(
        hass,
        coordinator,
        coordinator.device,
        make_product_info(),
        EntityDescription(key=key),
    )


async def test_refresh_requests_status_from_an_on_demand_device(
    hass: HomeAssistant,
) -> None:
    """A requested refresh connects an idle, advertising device for its status."""
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)

    await coordinator.async_refresh()

    assert device.status_requests == [1]
    assert coordinator.last_update_success is True
    await coordinator.async_shutdown()


async def test_refresh_requests_status_from_a_kept_connection(
    hass: HomeAssistant,
) -> None:
    """A device with a held-open link also answers a requested refresh."""
    coordinator, device = _make_coord(hass)
    assert device.keep_connection is True

    await coordinator.async_refresh()

    assert cast(StatusRecordingDevice, device).status_requests == [1]
    assert coordinator.last_update_success is True
    await coordinator.async_shutdown()


async def test_refresh_is_skipped_while_the_device_is_absent(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """No connection is attempted for a device that is not advertising."""
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator, present=False)
    caplog.set_level(logging.DEBUG)

    await coordinator.async_refresh()

    assert not device.status_requests
    assert coordinator.last_update_success is True
    assert f"{ADDRESS}: Refresh skipped, device not advertising" in caplog.text
    await coordinator.async_shutdown()


async def test_refresh_proceeds_while_linked_without_an_advertisement(
    hass: HomeAssistant,
) -> None:
    """An open link is reachable even if advertisements have stopped."""
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator, present=False)
    coordinator._linked = True

    await coordinator.async_refresh()

    assert device.status_requests == [1]
    await coordinator.async_shutdown()


async def test_refresh_joins_a_status_request_in_flight(hass: HomeAssistant) -> None:
    """A refresh does not cancel or duplicate a request that is still pending."""
    coordinator, device = _make_on_demand_coord(hass, _PendingStatusDevice)
    _start_on_demand(coordinator)
    coordinator._async_request_status()
    pending = coordinator._status_task
    assert pending is not None

    with patch(REFRESH_TIMEOUT, 0.01):
        await coordinator.async_refresh()

    assert coordinator._status_task is pending
    assert not pending.done()
    assert device.status_requests == []
    await coordinator.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await pending


async def test_refresh_timeout_leaves_the_request_running(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A device that is slow to answer ends the wait, not the request."""
    coordinator, _ = _make_on_demand_coord(hass, _PendingStatusDevice)
    _start_on_demand(coordinator)
    caplog.set_level(logging.WARNING)

    with patch(REFRESH_TIMEOUT, 0.01):
        await coordinator.async_refresh()

    pending = coordinator._status_task
    assert pending is not None
    assert not pending.done()
    assert coordinator.last_update_success is True
    assert f"{ADDRESS}: Refresh timed out after 0.01 seconds" in caplog.text
    await coordinator.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await pending


async def test_refresh_with_no_budget_times_out(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A zero timeout ends the refresh without waiting for the request."""
    coordinator, _ = _make_on_demand_coord(hass, _PendingStatusDevice)
    _start_on_demand(coordinator)
    caplog.set_level(logging.WARNING)

    with patch(REFRESH_TIMEOUT, 0):
        await coordinator.async_refresh()

    assert f"{ADDRESS}: Refresh timed out after 0 seconds" in caplog.text
    assert coordinator._status_task is not None
    pending = coordinator._status_task
    assert pending is not None
    await coordinator.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await pending


async def test_unrelated_cancellation_is_reported(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A cancelled status task with no replacement ends the refresh."""
    coordinator, device = _make_on_demand_coord(hass, _SelfCancellingStatusDevice)
    _start_on_demand(coordinator)
    caplog.set_level(logging.WARNING)

    with patch(REFRESH_TIMEOUT, 0.1):
        await coordinator.async_refresh()

    assert device.status_requests == [1]
    assert f"{ADDRESS}: Refresh cancelled" in caplog.text
    assert coordinator.last_update_success is True
    await coordinator.async_shutdown()


async def test_status_was_replaced_predicate(hass: HomeAssistant) -> None:
    """Only a different live status task counts as a replacement."""
    coordinator, _ = _make_coord(hass)
    task = asyncio.create_task(asyncio.sleep(0))
    other = asyncio.create_task(asyncio.sleep(0))
    try:
        coordinator._status_task = task
        assert coordinator._status_was_replaced(task) is False
        coordinator._status_task = None
        assert coordinator._status_was_replaced(task) is False
        coordinator._status_task = other
        assert coordinator._status_was_replaced(task) is True
    finally:
        task.cancel()
        other.cancel()
        await asyncio.gather(task, other, return_exceptions=True)
        await coordinator.async_shutdown()


async def test_refresh_follows_a_replacement_started_by_connect(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The refresh waits for a replacement task created when the link opens."""
    device = make_status_device(device_cls=_ReplacingStatusDevice)
    device._device_info = make_credentials()
    coordinator = TuyaBLECoordinator(hass, device)
    device.coordinator = coordinator
    caplog.set_level(logging.WARNING)

    with patch(REFRESH_TIMEOUT, 0.05):
        await coordinator.async_refresh()

    assert device.replacement_started.is_set()
    assert device.status_requests == [1, 1]
    assert device.original_task is not None
    assert device.original_task.cancelled()
    assert f"{ADDRESS}: Refresh timed out after 0.05 seconds" in caplog.text
    replacement = coordinator._status_task
    assert replacement is not None
    assert replacement is device.replacement_task
    await coordinator.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await replacement
    assert replacement.cancelled()


async def test_failed_refresh_keeps_data_and_availability(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A dropped BLE link during a refresh does not blank the entities."""
    coordinator, device = _make_on_demand_coord(hass, _FailingStatusDevice)
    _start_on_demand(coordinator)
    coordinator._async_handle_connect()
    await hass.async_block_till_done()
    coordinator.async_set_updated_data({"kept": 1})
    entity = _make_entity(hass, coordinator)
    device.status_requests.clear()
    coordinator._async_handle_disconnect()
    caplog.set_level(logging.WARNING)

    await coordinator.async_refresh()

    assert device.status_requests == [1]
    assert coordinator.last_update_success is True
    assert coordinator.data == {"kept": 1}
    assert entity.available is True
    assert f"{ADDRESS}: Refresh failed:" in caplog.text
    await coordinator.async_shutdown()


async def test_update_entity_does_not_make_the_entity_unavailable(
    hass: HomeAssistant,
) -> None:
    """`homeassistant.update_entity` asks for a status and keeps availability.

    The coordinator used to have no update method, so the request raised
    NotImplementedError and marked the whole device unavailable.
    """
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    coordinator._reached = True
    entity = _make_entity(hass, coordinator)
    assert entity.available is True

    await entity.async_update()

    assert device.status_requests == [1]
    assert coordinator.last_update_success is True
    assert entity.available is True
    await coordinator.async_shutdown()


async def test_update_entity_service_refreshes_the_device(hass: HomeAssistant) -> None:
    """The actual homeassistant.update_entity service reaches the coordinator."""
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    coordinator._reached = True
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "sensor", {})
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    platform.config_entry = entry
    entity = _make_entity(hass, coordinator)
    await platform.async_add_entities([entity])
    await hass.async_block_till_done()
    assert entity.entity_id is not None

    await hass.services.async_call(
        "homeassistant",
        "update_entity",
        {"entity_id": entity.entity_id},
        blocking=True,
    )

    assert device.status_requests == [1]
    assert coordinator.last_update_success is True
    await coordinator.async_shutdown()
    await platform.async_reset()


async def test_update_entity_on_several_entities_requests_status_once(
    hass: HomeAssistant,
) -> None:
    """Entities of one device share a single connection for a refresh."""
    coordinator, device = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    entities = [_make_entity(hass, coordinator, f"entity_{i}") for i in range(4)]

    await asyncio.gather(*(entity.async_update() for entity in entities))

    assert device.status_requests == [1]
    await coordinator.async_shutdown()


async def test_refresh_after_a_report_returns_the_pushed_data(
    hass: HomeAssistant,
) -> None:
    """A refresh keeps the data a device report has already stored."""
    coordinator, _ = _make_on_demand_coord(hass)
    _start_on_demand(coordinator)
    coordinator._async_handle_update([])
    await hass.async_block_till_done()
    coordinator.async_set_updated_data({"report": 1})

    await coordinator.async_refresh()

    assert coordinator.data == {"report": 1}
    await coordinator.async_shutdown()
