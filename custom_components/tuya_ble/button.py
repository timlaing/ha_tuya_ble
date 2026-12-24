"""Button platform for Tuya BLE devices (fingerbot push triggers)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import (
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .device_registry import DeviceRegistryError, EntityDescriptor, get_registry
from .devices import TuyaBLECoordinator, TuyaBLEData, TuyaBLEEntity, TuyaBLEProductInfo
from .tuya_ble import BLE_CONNECTION_EXCEPTIONS, TuyaBLEDataPointType, TuyaBLEDevice

# Upper bound for one status request, connecting included. Connecting retries
# internally, so without a cap a press could hang for minutes when the device
# is out of range.
STATUS_REQUEST_TIMEOUT = 60

REFRESH_STATUS_DESCRIPTION = ButtonEntityDescription(
    key="refresh_status",
    icon="mdi:refresh",
    entity_category=EntityCategory.DIAGNOSTIC,
)

TuyaBLEButtonIsAvailable = Callable[["TuyaBLEButton", TuyaBLEProductInfo], bool] | None
TuyaBLEButtonSetter = (
    Callable[["TuyaBLEButton", TuyaBLEProductInfo], Coroutine[Any, Any, None]] | None
)


@dataclass
class TuyaBLEButtonMapping:
    """Mapping of a Tuya BLE data point to a Home Assistant button entity."""

    dp_id: int
    description: ButtonEntityDescription
    force_add: bool = True
    dp_type: TuyaBLEDataPointType | None = None
    is_available: TuyaBLEButtonIsAvailable = None
    press_value: bool | None = None
    setter: TuyaBLEButtonSetter = None


@dataclass
class TuyaBLECategoryButtonMapping:
    """Container for product-specific and default button mappings."""

    products: dict[str, list[TuyaBLEButtonMapping]] | None = None
    mapping: list[TuyaBLEButtonMapping] | None = None


def _button_description(desc: EntityDescriptor) -> ButtonEntityDescription:
    """Build a ButtonEntityDescription from a descriptor."""
    return ButtonEntityDescription(
        key=desc.translation_key or str(desc.dp_id),
        name=desc.name,
        icon=desc.icon,
        entity_category=desc.resolved_entity_category(),
    )


def _press_value(desc: EntityDescriptor) -> bool | None:
    """Return the fixed boolean a press writes, or None to toggle the value."""
    press_value = desc.extra.get("press_value")
    if press_value is not None and not isinstance(press_value, bool):
        raise DeviceRegistryError(
            f"Button entity dp_id {desc.dp_id} press_value must be a boolean, "
            f"got {type(press_value).__name__}"
        )
    return press_value


def _build_button_mapping(desc: EntityDescriptor) -> TuyaBLEButtonMapping:
    """Construct a button mapping from a registry descriptor."""
    press_value = _press_value(desc)
    setter = desc.resolved_handler("write")
    if press_value is not None and setter is not None:
        raise DeviceRegistryError(
            f"Button entity dp_id {desc.dp_id} cannot set both press_value and a "
            "write handler"
        )
    return TuyaBLEButtonMapping(
        dp_id=desc.dp_id,
        description=_button_description(desc),
        force_add=desc.force_add,
        dp_type=(
            TuyaBLEDataPointType(desc.dp_type) if desc.dp_type is not None else None
        ),
        is_available=desc.resolved_handler("when"),
        press_value=press_value,
        setter=setter,
    )


def _build_mapping() -> dict[str, TuyaBLECategoryButtonMapping]:
    """Build the button mappings dict from the device registry."""
    result: dict[str, TuyaBLECategoryButtonMapping] = {}
    for device_entities in get_registry().products.values():
        descriptors = device_entities.get("button")
        if not descriptors:
            continue
        category_mapping = result.setdefault(
            device_entities.category,
            TuyaBLECategoryButtonMapping(products={}),
        )
        assert category_mapping.products is not None
        category_mapping.products[device_entities.product_id] = [
            _build_button_mapping(desc) for desc in descriptors
        ]
    return result


mapping: dict[str, TuyaBLECategoryButtonMapping] = _build_mapping()


def get_mapping_by_device(device: TuyaBLEDevice) -> list[TuyaBLEButtonMapping]:
    """Get the button mappings for a device."""
    category = mapping.get(device.category)
    if category is not None and category.products is not None:
        product_mapping = category.products.get(device.product_id)
        if product_mapping is not None:
            return product_mapping
        if category.mapping is not None:
            return category.mapping
        return []
    return []


class TuyaBLEButton(TuyaBLEEntity, ButtonEntity):  # pylint: disable=abstract-method
    """Representation of a Tuya BLE Button."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TuyaBLECoordinator,
        device: TuyaBLEDevice,
        product: TuyaBLEProductInfo,
        button_mapping: TuyaBLEButtonMapping,
    ) -> None:
        super().__init__(hass, coordinator, device, product, button_mapping.description)
        self._mapping = button_mapping

    @property
    def dp_id(self) -> int:
        """The data point this button is mapped to."""
        return self._mapping.dp_id

    async def async_press(self) -> None:
        """Run the descriptor write handler, or write/toggle the mapped boolean.

        The write is awaited so a failed or unacknowledged command is reported
        to the caller instead of being lost in a background task. The toggle
        is computed under the device write lock, so rapid presses each invert
        the latest value. A write handler raises its own translated error for a
        command it cannot build.
        """
        try:
            if self._mapping.setter is not None:
                await self._mapping.setter(self, self._product)
            else:
                await self._write_press()
        except BLE_CONNECTION_EXCEPTIONS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="button_press_failed",
            ) from err

    async def _write_press(self) -> None:
        """Write the fixed press value, or toggle the mapped boolean datapoint."""
        datapoint = self.device.datapoints.get_or_create(
            self._mapping.dp_id,
            TuyaBLEDataPointType.DT_BOOL,
            False,
        )
        if self._mapping.press_value is None:
            await datapoint.toggle()
        else:
            await datapoint.set_value(self._mapping.press_value)

    @property
    def available(self) -> bool:
        """True when coordinator is connected and the availability predicate passes."""
        result = super().available
        if result and self._mapping.is_available is not None:
            result = self._mapping.is_available(self, self._product)
        return result


class TuyaBLERefreshStatusButton(TuyaBLEEntity, ButtonEntity):  # pylint: disable=abstract-method
    """Ask the device to report all of its datapoints.

    Devices only push a datapoint when it changes, and some report slowly
    changing values such as the battery level only every few hours. With the
    on-demand connection policy the link is rarely up when that happens, so
    those values never reach Home Assistant. This button sends the status
    request the integration otherwise only sends once after setup; the device
    answers with every datapoint. It writes nothing to the device. In
    on-demand mode the link is dropped again after the usual idle delay.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TuyaBLECoordinator,
        device: TuyaBLEDevice,
        product: TuyaBLEProductInfo,
    ) -> None:
        super().__init__(hass, coordinator, device, product, REFRESH_STATUS_DESCRIPTION)

    async def async_press(self) -> None:
        """Request a full status report from the device."""
        try:
            acknowledged = await asyncio.wait_for(
                self.device.update(), STATUS_REQUEST_TIMEOUT
            )
        except (TimeoutError, *BLE_CONNECTION_EXCEPTIONS) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="refresh_status_failed",
                translation_placeholders={"error": type(err).__name__},
            ) from err
        if not acknowledged:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="refresh_status_unacknowledged",
            )


async def async_setup_entry(  # noqa: S7503
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Tuya BLE button entities for the config entry."""
    data: TuyaBLEData = hass.data[DOMAIN][entry.entry_id]
    mappings = get_mapping_by_device(data.device)
    entities: list[ButtonEntity] = [
        TuyaBLERefreshStatusButton(
            hass,
            data.coordinator,
            data.device,
            data.product,
        )
    ]
    for button_mapping in mappings:
        if button_mapping.force_add or data.device.datapoints.has_id(
            button_mapping.dp_id, button_mapping.dp_type
        ):
            entities.append(
                TuyaBLEButton(
                    hass,
                    data.coordinator,
                    data.device,
                    data.product,
                    button_mapping,
                )
            )
    async_add_entities(entities)
