"""Tests for the read-only Refresh status button and status request."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_ble import button
from custom_components.tuya_ble.const import DOMAIN
from custom_components.tuya_ble.devices import TuyaBLEData
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode
from tests.conftest import build_context, make_device


def _refresh_entity(hass: HomeAssistant) -> Any:
    """Build a Refresh status button on a fake device/coordinator context."""
    device, coordinator, product = build_context(hass)
    return button.TuyaBLERefreshStatusButton(hass, coordinator, device, product), device


async def test_refresh_status_button_requests_status(hass: HomeAssistant) -> None:
    """Pressing the button sends only the status request, never a write."""
    entity, device = _refresh_entity(hass)
    assert entity.entity_description.key == "refresh_status"
    assert entity.entity_description.entity_category is EntityCategory.DIAGNOSTIC
    assert entity.unique_id.endswith("-refresh_status")
    device.update = AsyncMock(return_value=True)

    await entity.async_press()

    device.update.assert_awaited_once_with()
    assert not device.sent


@pytest.mark.parametrize(
    "error",
    [BleakError("out of range"), TimeoutError()],
    ids=["ble", "timeout"],
)
async def test_refresh_status_button_reports_connection_error(
    hass: HomeAssistant, error: Exception
) -> None:
    """A device that cannot be reached raises a readable error."""
    entity, device = _refresh_entity(hass)
    device.update = AsyncMock(side_effect=error)

    with pytest.raises(HomeAssistantError) as raised:
        await entity.async_press()
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "refresh_status_failed"
    assert raised.value.__cause__ is error


async def test_refresh_status_button_reports_missing_answer(
    hass: HomeAssistant,
) -> None:
    """An unanswered status request is reported instead of ignored."""
    entity, device = _refresh_entity(hass)
    device.update = AsyncMock(return_value=False)

    with pytest.raises(HomeAssistantError) as raised:
        await entity.async_press()
    assert raised.value.translation_key == "refresh_status_unacknowledged"


async def test_refresh_status_button_is_added_for_every_device(
    hass: HomeAssistant,
) -> None:
    """The button is set up even for devices without any button mapping."""
    device, coordinator, product = build_context(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = TuyaBLEData(
        title="Test",
        device=device,
        manager=device.device_manager,
        product=product,
        coordinator=coordinator,
    )
    added: list[ButtonEntity] = []

    def _add(entities: Iterable[ButtonEntity]) -> None:
        added.extend(entities)

    await button.async_setup_entry(hass, entry, cast(AddEntitiesCallback, _add))
    assert len(added) == 1
    assert isinstance(added[0], button.TuyaBLERefreshStatusButton)


async def test_update_returns_true_when_acknowledged() -> None:
    """update() reports that the device acknowledged the status request."""
    device = make_device()
    with (
        patch.object(device, "_ensure_connected", new=AsyncMock()),
        patch.object(
            device, "_send_packet_while_connected", new=AsyncMock(return_value=True)
        ) as send,
    ):
        assert await device.update() is True
    send.assert_awaited_once_with(TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"", 0, True)


async def test_update_returns_false_when_skipped() -> None:
    """A status handshake that already answered skips the request."""
    device = make_device()
    device._expected_disconnect = True  # pylint: disable=protected-access
    with patch.object(
        device, "_send_packet_while_connected", new=AsyncMock(return_value=True)
    ) as send:
        assert await device.update() is False
    send.assert_not_awaited()
