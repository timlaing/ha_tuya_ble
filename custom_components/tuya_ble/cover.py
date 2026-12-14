"""Cover platform for Tuya BLE blinds, curtains, and motors."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    ATTR_TILT_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityDescription,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .device_registry import EntityDescriptor, get_registry
from .devices import (
    TuyaBLECoordinator,
    TuyaBLEData,
    TuyaBLEEntity,
    TuyaBLEProductInfo,
)
from .tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice


@dataclass
class TuyaBLECoverMapping:
    """Mapping of Tuya BLE data points to a Home Assistant cover entity."""

    description: CoverEntityDescription
    state_dp_id: int = 0
    position_set_dp_id: int = 0
    position_dp_id: int = 0
    tilt_dp_id: int = 0
    state_dp_type: TuyaBLEDataPointType = TuyaBLEDataPointType.DT_VALUE
    inverted: bool = False


@dataclass
class TuyaBLECategoryCoverMapping:
    """Container for product-specific and default cover mappings."""

    products: dict[str, list[TuyaBLECoverMapping]] | None = None
    mapping: list[TuyaBLECoverMapping] | None = None


def _cover_description(desc: EntityDescriptor) -> CoverEntityDescription:
    """Build a CoverEntityDescription from a registry descriptor."""
    return CoverEntityDescription(
        key=desc.translation_key or "cover",
        name=desc.name,
        icon=desc.icon,
        device_class=(
            CoverDeviceClass(desc.device_class)
            if desc.device_class is not None
            else None
        ),
    )


def _build_cover_mapping(desc: EntityDescriptor) -> TuyaBLECoverMapping:
    """Construct a cover mapping from a registry descriptor."""
    extra = desc.extra
    kwargs: dict[str, Any] = {
        "description": _cover_description(desc),
        "state_dp_type": (
            TuyaBLEDataPointType(desc.dp_type)
            if desc.dp_type is not None
            else TuyaBLEDataPointType.DT_VALUE
        ),
    }
    for field_name in (
        "state_dp_id",
        "position_set_dp_id",
        "position_dp_id",
        "tilt_dp_id",
        "inverted",
    ):
        if field_name in extra:
            kwargs[field_name] = extra[field_name]
    return TuyaBLECoverMapping(**kwargs)


def _build_mapping() -> dict[str, TuyaBLECategoryCoverMapping]:
    """Build the cover mappings dict from the device registry."""
    registry = get_registry()
    result: dict[str, TuyaBLECategoryCoverMapping] = {}
    for device_entities in registry.products.values():
        descriptors = device_entities.get("cover")
        if not descriptors:
            continue
        category_mapping = result.setdefault(
            device_entities.category,
            TuyaBLECategoryCoverMapping(products={}),
        )
        assert category_mapping.products is not None
        category_mapping.products[device_entities.product_id] = [
            _build_cover_mapping(desc) for desc in descriptors
        ]
    for category, defaults in registry.category_defaults.items():
        default_descriptors = defaults.get("cover")
        if not default_descriptors:
            continue
        category_mapping = result.setdefault(
            category, TuyaBLECategoryCoverMapping(products={})
        )
        category_mapping.mapping = [
            _build_cover_mapping(desc) for desc in default_descriptors
        ]
    return result


mapping: dict[str, TuyaBLECategoryCoverMapping] = _build_mapping()


def get_mapping_by_device(device: TuyaBLEDevice) -> list[TuyaBLECoverMapping]:
    """Get the cover mappings for a device."""
    category = mapping.get(device.category)
    if category is not None and category.products is not None:
        product_mapping = category.products.get(device.product_id)
        if product_mapping is not None:
            return product_mapping
        if category.mapping is not None:
            return category.mapping
        return []
    return []


class TuyaBLECover(TuyaBLEEntity, CoverEntity):
    """Representation of a Tuya BLE Cover."""

    _attr_is_closed = False
    _attr_current_cover_position = 0
    _attr_current_cover_tilt_position = 0
    _attr_device_class = CoverDeviceClass.SHADE

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TuyaBLECoordinator,
        device: TuyaBLEDevice,
        product: TuyaBLEProductInfo,
        cover_mapping: TuyaBLECoverMapping,
    ) -> None:
        super().__init__(hass, coordinator, device, product, cover_mapping.description)
        self._mapping = cover_mapping
        self._control_command_lock = asyncio.Lock()
        self._control_command_pending = False
        self._control_report_revision = 0
        self._last_position: int | None = None
        self._last_position_revision = -1
        self._last_position_delta: int | None = None
        self._commanded_movement = False
        self._attr_is_opening = False
        self._attr_is_closing = False

    @property
    def supported_features(self) -> CoverEntityFeature:
        """Return the features backed by this device's mapped datapoints."""
        result = CoverEntityFeature(0)
        if self._mapping.state_dp_id != 0:
            result |= (
                CoverEntityFeature.CLOSE
                | CoverEntityFeature.OPEN
                | CoverEntityFeature.STOP
            )
        if self._mapping.position_set_dp_id != 0:
            result |= CoverEntityFeature.SET_POSITION
        if self._mapping.tilt_dp_id != 0:
            result |= CoverEntityFeature.SET_TILT_POSITION
        return result

    @callback
    def _handle_coordinator_update(self) -> None:
        """Read state, position, and tilt datapoints then write HA state."""
        self._update_state_from_datapoints()
        self.async_write_ha_state()

    @staticmethod
    def _state_from_value(value: int) -> tuple[bool, bool]:
        """Map a state datapoint value to (is_opening, is_closing)."""
        if value == 0:
            return (True, False)
        if value == 2:
            return (False, True)
        return (False, False)

    def _convert_state(self, state: int) -> int:
        """Swap command/report polarity together, leaving stop/unknown unchanged."""
        if self._mapping.inverted and state in (0, 2):
            return 2 - state
        return state

    def _convert_position(self, position: int) -> int:
        """Convert positions in either direction using the same convention."""
        return position if self._mapping.inverted else 100 - position

    def _update_state_from_datapoints(self) -> None:
        """Read current datapoint values and update entity attributes."""
        position_delta: int | None = None
        if self._mapping.position_dp_id != 0:
            position_delta = self._update_position_from_datapoint()

        if self._mapping.state_dp_id != 0:
            datapoint = self.device.datapoints[self._mapping.state_dp_id]
            if datapoint is not None and (
                not self._control_command_pending
                or datapoint.report_revision != self._control_report_revision
            ):
                self._update_movement_state(position_delta, int(datapoint.value))

        if self._last_position is not None:
            # The stale end-stop position must not resurrect is_closed while
            # a commanded departure is opening away from it; once movement
            # settles (e.g. a stop report at position 0) it applies again.
            self._attr_is_closed = (
                self._last_position == 0 and not self._attr_is_opening
            )

        if self._mapping.tilt_dp_id != 0:
            datapoint = self.device.datapoints[self._mapping.tilt_dp_id]
            if datapoint is not None:
                self._attr_current_cover_tilt_position = int(
                    (int(datapoint.value) - 1) / 9 * 100
                )

    def _update_position_from_datapoint(self) -> int | None:
        """Update position and return its change since the previous report."""
        datapoint = self.device.datapoints[self._mapping.position_dp_id]
        if datapoint is None:
            return None
        position = self._convert_position(int(datapoint.value))
        self._attr_current_cover_position = position
        self._attr_is_closed = position == 0
        if datapoint.report_revision == self._last_position_revision:
            # The same report processed again (e.g. when a command completes):
            # keep the direction derived from the original position change.
            return self._last_position_delta
        previous = self._last_position
        self._last_position = position
        self._last_position_revision = datapoint.report_revision
        self._last_position_delta = (
            position - previous
            if previous is not None and position != previous
            else None
        )
        if self._last_position_delta is not None:
            # New position evidence supersedes a commanded movement, and
            # arriving at an end stop settles it. An unchanged end-stop
            # position says nothing about a cover that is leaving it.
            self._commanded_movement = False
            if position in (0, 100):
                self._attr_is_opening = False
                self._attr_is_closing = False
        return self._last_position_delta

    def _update_movement_state(self, position_delta: int | None, state: int) -> None:
        """Set opening/closing from the strongest evidence available.

        A stop report always settles the movement. A position change
        cannot be flipped by one contradictory control report, and
        arriving at an end stop settles the movement. Otherwise the
        control state is used, including at an end stop the cover is
        leaving under a commanded movement, and a cover work state that
        really means opening/closing fills in only when the control
        enum has no direction.
        """
        converted_state = self._convert_state(state)
        if converted_state == 1:
            # A stop retires the direction of the last position change.
            self._last_position_delta = None
            self._commanded_movement = False
            self._attr_is_opening = False
            self._attr_is_closing = False
            return
        if position_delta:
            self._commanded_movement = False
            if self._last_position in (0, 100):
                self._attr_is_opening = False
                self._attr_is_closing = False
            else:
                self._attr_is_opening = position_delta > 0
                self._attr_is_closing = position_delta < 0
            return
        if converted_state in (0, 2):
            if self._last_position in (0, 100) and not self._commanded_movement:
                # Settled at an end stop with no commanded departure: a
                # lingering control enum is not movement evidence.
                self._attr_is_opening = False
                self._attr_is_closing = False
                return
            self._attr_is_opening, self._attr_is_closing = self._state_from_value(
                converted_state
            )
            return
        if self._last_position in (0, 100):
            self._attr_is_opening = False
            self._attr_is_closing = False
            return
        self._attr_is_opening, self._attr_is_closing = self._state_from_value(
            converted_state
        )
        if not self._attr_is_opening and not self._attr_is_closing:
            work_state = self._work_state_direction()
            if work_state is not None:
                self._attr_is_opening, self._attr_is_closing = work_state

    def _work_state_direction(self) -> tuple[bool, bool] | None:
        """Return the direction reported by a cover work-state DP, if any."""
        dp_id = self._cover_work_state_dp_id()
        if dp_id == 0:
            return None
        datapoint = self.device.datapoints[dp_id]
        if datapoint is None:
            return None
        work_state = int(datapoint.value)
        if self._mapping.inverted and work_state in (0, 1):
            work_state = 1 - work_state
        if work_state == 0:
            return (True, False)
        if work_state == 1:
            return (False, True)
        return None

    def _cover_work_state_dp_id(self) -> int:
        """Return the DP that reports opening/closing for this product, if any.

        ``cover_work_state`` is also used for standby/learning enums, so only a
        descriptor whose options are exactly opening/closing qualifies.
        """
        if self._product.entities is None:
            return 0
        for descriptor in self._product.entities.get("sensor"):
            if (
                descriptor.translation_key == "cover_work_state"
                and descriptor.options == ["opening", "closing"]
            ):
                return descriptor.dp_id
        return 0

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover."""
        await self._update_cover_state(0)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover."""
        await self._update_cover_state(2)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover."""
        await self._update_cover_state(1)

    def open_cover(self, **kwargs: Any) -> None:
        """Open the cover."""

    def close_cover(self, **kwargs: Any) -> None:
        """Close the cover."""

    def stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover."""

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Set cover position."""
        position = self._convert_position(kwargs[ATTR_POSITION])
        if self._mapping.position_set_dp_id != 0:
            datapoint = self.device.datapoints.get_or_create(
                self._mapping.position_set_dp_id,
                TuyaBLEDataPointType.DT_VALUE,
                position,
            )
            await datapoint.set_value(position)

    async def async_open_cover_tilt(self, **kwargs: Any) -> None:
        """Open the cover tilt."""
        if self._mapping.tilt_dp_id != 0:
            datapoint = self.device.datapoints.get_or_create(
                self._mapping.tilt_dp_id,
                TuyaBLEDataPointType.DT_VALUE,
                10,
            )
            await datapoint.set_value(10)

    async def async_close_cover_tilt(self, **kwargs: Any) -> None:
        """Close the cover tilt."""
        if self._mapping.tilt_dp_id != 0:
            datapoint = self.device.datapoints.get_or_create(
                self._mapping.tilt_dp_id,
                TuyaBLEDataPointType.DT_VALUE,
                1,
            )
            await datapoint.set_value(1)

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Set cover tilt position."""
        tilt_position = kwargs[ATTR_TILT_POSITION]
        new_tilt_position = round(tilt_position / 100 * 9 + 1)
        if self._mapping.tilt_dp_id != 0:
            datapoint = self.device.datapoints.get_or_create(
                self._mapping.tilt_dp_id,
                TuyaBLEDataPointType.DT_VALUE,
                new_tilt_position,
            )
            await datapoint.set_value(new_tilt_position)

    async def _update_cover_state(self, state: int) -> None:
        """Send a state command (open/close/stop) to the device."""
        if self._mapping.state_dp_id != 0:
            async with self._control_command_lock:
                datapoint = self.device.datapoints.get_or_create(
                    self._mapping.state_dp_id,
                    self._mapping.state_dp_type,
                    1,  # No prior report: start stopped, not optimistically moving.
                )
                position_revision = self._last_position_revision
                self._control_report_revision = datapoint.report_revision
                self._control_command_pending = True
                try:
                    await datapoint.set_value(self._convert_state(state))
                finally:
                    self._control_command_pending = False
                if self._last_position_revision == position_revision:
                    # No newer position evidence arrived during the command, so
                    # it supersedes the old direction. A failed command keeps
                    # it, because the rollback restores the old context.
                    self._last_position_delta = None
                if datapoint.report_revision != self._control_report_revision:
                    self._handle_coordinator_update()
                else:
                    self._update_ha_state_for_cover_state(state)

    def _update_ha_state_for_cover_state(self, state: int) -> None:
        """Force-update HA state after sending a command."""
        self._apply_cover_state(state)
        self.async_write_ha_state()

    def _apply_cover_state(self, state: int) -> None:
        """Apply cover state to entity attributes without writing HA state."""
        self._attr_is_closed = False
        self._attr_is_closing = False
        self._attr_is_opening = False

        if state != 0 and self._attr_current_cover_position == 0:
            self._attr_is_closed = True

        if state == 0 and self._attr_current_cover_position != 100:
            self._attr_is_opening = True
        elif state == 2 and self._attr_current_cover_position != 0:
            self._attr_is_closing = True
        self._commanded_movement = self._attr_is_opening or self._attr_is_closing


async def async_setup_entry(  # noqa: S7503
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Tuya BLE covers."""
    data: TuyaBLEData = hass.data[DOMAIN][entry.entry_id]
    mappings = get_mapping_by_device(data.device)
    entities: list[TuyaBLECover] = []
    for cover_mapping in mappings:
        entities.append(
            TuyaBLECover(
                hass,
                data.coordinator,
                data.device,
                data.product,
                cover_mapping,
            )
        )
    async_add_entities(entities)
