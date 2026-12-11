"""Sensor platform for Tuya BLE devices (temperature, humidity, battery, RSSI)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import time
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData

from .const import (
    DOMAIN,
)
from .device_descriptors.handlers import rssi as rssi_handler
from .device_registry import (
    EntityDescriptor,
    get_registry,
)
from .devices import (
    TuyaBLECoordinator,
    TuyaBLEData,
    TuyaBLEProductInfo,
    TuyaBLERestoreEntity,
)
from .tuya_ble import TuyaBLEDataPoint, TuyaBLEDataPointType, TuyaBLEDevice
from .util import resolve_unit

_LOGGER = logging.getLogger(__name__)

SIGNAL_STRENGTH_DP_ID = -1
# Arrival-time stamps and small counters are not event times. A unix time
# older than this is a replay of an earlier unlock, not a press happening now.
_EVENT_TIME_FLOOR = 1_577_836_800  # 2020-01-01 UTC
_REPEAT_REPORT_MAX_AGE = 120.0


ICON_BATTERY = "mdi:battery"
ICON_BATTERY_CHECK = "mdi:battery-check"
ICON_COUNTER = "mdi:counter"
ICON_FINGERPRINT = "mdi:fingerprint"


TuyaBLESensorIsAvailable = Callable[["TuyaBLESensor", TuyaBLEProductInfo], bool] | None


@dataclass
class SensorRestoreData(ExtraStoredData):
    """Extra restore data holding the last native value of a sensor.

    Only the value is stored: the unit comes from the entity description, so a
    stored unit from an older configuration cannot leak into a changed one.
    """

    native_value: Any

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the stored value.

        Sensor values here are numbers, strings or ``None``. Anything else is
        stored as text rather than breaking the state dump.
        """
        if self.native_value is None or isinstance(
            self.native_value, bool | int | float | str
        ):
            return {"native_value": self.native_value}
        return {"native_value": str(self.native_value)}


@dataclass
class TuyaBLESensorMapping:
    """Map a Tuya datapoint to a Home Assistant sensor entity."""

    dp_id: int
    description: SensorEntityDescription
    force_add: bool = True
    restore: bool = False
    dp_type: TuyaBLEDataPointType | None = None
    getter: Callable[[TuyaBLESensor], None] | None = None
    coefficient: float = 1.0
    icons: list[str] | None = None
    unit_dp_id: int | None = None
    is_available: TuyaBLESensorIsAvailable = None
    # Descriptor-only fields (such as active_dp_id) for the read handler.
    handler_options: dict[str, Any] = field(default_factory=dict)
    # Publish this data point only from a packet that contains no other
    # data points, including when the value is unchanged.
    repeat_reports: bool = False
    repeat_report_dp_ids: frozenset[int] = field(default_factory=frozenset)
    repeat_report_priority: tuple[int, ...] = ()


@dataclass
class TuyaBLECategorySensorMapping:
    """Hold product-specific and category-level sensor mappings."""

    products: dict[str, list[TuyaBLESensorMapping]] | None = None
    mapping: list[TuyaBLESensorMapping] | None = None


def _sensor_description(desc: EntityDescriptor) -> SensorEntityDescription:
    """Build a SensorEntityDescription from a registry descriptor."""
    return SensorEntityDescription(
        key=desc.translation_key or str(desc.dp_id),
        name=desc.name,
        icon=desc.icon,
        device_class=(
            SensorDeviceClass(desc.device_class)
            if desc.device_class is not None
            else None
        ),
        native_unit_of_measurement=(
            resolve_unit(desc.unit) if desc.unit is not None else None
        ),
        state_class=(
            SensorStateClass(desc.state_class) if desc.state_class is not None else None
        ),
        entity_category=(
            EntityCategory(desc.entity_category)
            if desc.entity_category is not None
            else None
        ),
        options=desc.options,
        suggested_display_precision=desc.suggested_display_precision,
        entity_registry_enabled_default=desc.enabled_by_default is not False,
    )


def _build_sensor_mapping(
    desc: EntityDescriptor,
    repeat_report_dp_ids: frozenset[int] | None = None,
    repeat_report_priority: tuple[int, ...] | None = None,
) -> TuyaBLESensorMapping:
    """Construct a sensor mapping from a registry descriptor.

    ``repeat_report_dp_ids`` is every opted-in data point of the product, and
    ``repeat_report_priority`` those ids in descriptor order. A lone descriptor
    stands in for that set with its own id.
    """
    if repeat_report_dp_ids is None:
        repeat_report_dp_ids = (
            frozenset({desc.dp_id}) if desc.repeat_reports else frozenset()
        )
    if repeat_report_priority is None:
        repeat_report_priority = tuple(sorted(repeat_report_dp_ids))
    return TuyaBLESensorMapping(
        dp_id=desc.dp_id,
        description=_sensor_description(desc),
        force_add=desc.force_add,
        restore=desc.restore,
        dp_type=(
            TuyaBLEDataPointType(desc.dp_type) if desc.dp_type is not None else None
        ),
        getter=desc.resolved_handler("read"),
        coefficient=desc.coefficient,
        icons=desc.extra.get("icons"),
        unit_dp_id=desc.extra.get("unit_dp_id"),
        is_available=desc.resolved_handler("when"),
        handler_options=dict(desc.extra),
        repeat_reports=desc.repeat_reports,
        repeat_report_dp_ids=repeat_report_dp_ids,
        repeat_report_priority=repeat_report_priority,
    )


def _build_mapping() -> dict[str, TuyaBLECategorySensorMapping]:
    """Build the sensor mappings dict from the device registry."""
    result: dict[str, TuyaBLECategorySensorMapping] = {}
    for device_entities in get_registry().products.values():
        descriptors = device_entities.get("sensor")
        if not descriptors:
            continue
        category_mapping = result.setdefault(
            device_entities.category,
            TuyaBLECategorySensorMapping(products={}),
        )
        assert category_mapping.products is not None
        repeat_report_dp_ids = frozenset(
            desc.dp_id for desc in descriptors if desc.repeat_reports
        )
        repeat_report_priority = tuple(
            desc.dp_id for desc in descriptors if desc.repeat_reports
        )
        category_mapping.products[device_entities.product_id] = [
            _build_sensor_mapping(desc, repeat_report_dp_ids, repeat_report_priority)
            for desc in descriptors
        ]
    return result


mapping: dict[str, TuyaBLECategorySensorMapping] = _build_mapping()


rssi_mapping = TuyaBLESensorMapping(
    dp_id=SIGNAL_STRENGTH_DP_ID,
    description=SensorEntityDescription(
        key="signal_strength",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    getter=rssi_handler.rssi,
)


def get_mapping_by_device(device: TuyaBLEDevice) -> list[TuyaBLESensorMapping]:
    """Return sensor mappings for a given device by category and product."""
    category = mapping.get(device.category)
    if category is not None and category.products is not None:
        product_mapping = category.products.get(device.product_id)
        if product_mapping is not None:
            return product_mapping
        if category.mapping is not None:
            return category.mapping
    return []


class TuyaBLESensor(TuyaBLERestoreEntity, SensorEntity):
    """Representation of a Tuya BLE sensor."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TuyaBLECoordinator,
        device: TuyaBLEDevice,
        product: TuyaBLEProductInfo,
        sensor_mapping: TuyaBLESensorMapping,
    ) -> None:
        super().__init__(hass, coordinator, device, product, sensor_mapping.description)
        self._mapping = sensor_mapping
        self._attr_restore = sensor_mapping.restore
        # Per-entity scratch state owned by the read handler.
        self.handler_state: dict[str, Any] = {}

    @property
    def dp_id(self) -> int:
        """Return the data point id this entity reports."""
        return self._mapping.dp_id

    @property
    def coefficient(self) -> float:
        """Return the divisor that scales the raw data point value."""
        return self._mapping.coefficient

    @property
    def handler_options(self) -> dict[str, Any]:
        """Return the descriptor options for the read handler."""
        return self._mapping.handler_options

    @property
    def _restore_dp_id(self) -> int:
        """Return the data point id whose presence supersedes a restored value."""
        return self._mapping.dp_id

    def _async_restore_allowed(self) -> bool:
        """Return whether the stored value still fills a gap.

        A repeat-report sensor only accepts a value from a qualifying live
        packet, so a status dump that arrived before the entity was added must
        not stop the last known user id from being restored. Rejected mixed or
        unrelated packets leave that restored value in place until a live
        unlock replaces it.
        """
        if self._mapping.repeat_reports:
            return self._attr_native_value is None
        return super()._async_restore_allowed()

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit the device last reported it is measuring in.

        Devices that expose a °C/°F select send their temperature in whichever
        unit the user chose there, so the declared unit only holds while the
        device is set to °C. Reporting the selected unit is enough: the value
        itself needs no conversion. Only device reports of the unit datapoint
        count: a unit change that is still being sent is applied to the
        datapoint optimistically, and must not relabel the current reading.
        Until the device reports a unit, the declared unit is used.
        """
        if self._mapping.unit_dp_id is None:
            return super().native_unit_of_measurement
        datapoint = self.device.datapoints[self._mapping.unit_dp_id]
        reported = datapoint.reported_value if datapoint is not None else None
        if not isinstance(reported, int):
            return super().native_unit_of_measurement
        if reported == 0:
            return UnitOfTemperature.CELSIUS
        return UnitOfTemperature.FAHRENHEIT

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """Return the native value to store for the next run."""
        return SensorRestoreData(self.native_value)

    async def _async_restore_state(self) -> None:
        """Apply the value stored by the previous run of Home Assistant."""
        if (last_data := await self.async_get_last_extra_data()) is None:
            return
        native_value = last_data.as_dict().get("native_value")
        if native_value is None:
            return
        options = self.entity_description.options
        if options is not None and native_value not in options:
            _LOGGER.debug(
                "%s: Discarded stored value %s for %s, it is no longer offered",
                self.device.address,
                native_value,
                self.entity_description.key,
            )
            return
        self._attr_native_value = native_value
        _LOGGER.debug(
            "%s: Restored value for %s",
            self.device.address,
            self.entity_description.key,
        )

    @property
    def available(self) -> bool:
        """True when coordinator is connected and the availability predicate passes.

        A repeat-report sensor keeps its last user id while the link is down,
        so a dropped link does not look like an unlock (``unavailable`` is a
        state change too). It does not outlive the coordinator's presence for
        good: once the device has been reached in this run, a device that is
        gone makes the sensor unavailable like any other. Before the first
        connection, a value restored from the previous run stays visible while
        the device may still be asleep.
        """
        if self._mapping.repeat_reports:
            if not super().available:
                return (
                    self._attr_native_value is not None
                    and not self._coordinator.device_reached
                )
            if self._mapping.is_available is not None:
                return self._mapping.is_available(self, self._product)
            return True
        result = super().available
        if result and self._mapping.is_available is not None:
            result = self._mapping.is_available(self, self._product)
        return result

    @callback
    def _handle_coordinator_update(self) -> None:
        """Invoke the mapping getter or read the datapoint."""
        self._attr_force_update = False
        if self._mapping.repeat_reports:
            self._apply_repeat_report()
        elif self._mapping.getter is not None:
            self._mapping.getter(self)
        else:
            datapoint = self.device.datapoints[self._mapping.dp_id]
            if datapoint:
                self._update_from_datapoint(datapoint)
        self.async_write_ha_state()
        self._attr_force_update = False

    def _apply_repeat_report(self) -> None:
        """Publish a live unlock, and ignore a status dump or an old replay.

        The status command's own reply is only a result byte. The values come
        back as the same datapoint reports as a live push, so a dump is the
        packet that also carries other data points. A report whose timestamp is
        a unix time older than ``_REPEAT_REPORT_MAX_AGE`` is a replay of an
        earlier event. Arrival-time stamps are current and are not treated as
        stale.
        """
        if not self._repeat_report_should_force():
            return
        datapoint = self.device.datapoints[self._mapping.dp_id]
        if datapoint is None:
            return
        if self._report_is_stale(datapoint):
            _LOGGER.debug(
                "%s: Ignored %s report from %s, it is %.0f seconds old",
                self.device.address,
                self.entity_description.key,
                time.ctime(datapoint.timestamp),
                time.time() - datapoint.timestamp,
            )
            return
        self._update_from_datapoint(datapoint)
        self._attr_force_update = True

    def _repeat_report_should_force(self) -> bool:
        """Return whether this batch makes this sensor the unlock that happened.

        The data point has to be in the batch, and every data point in the
        batch has to be opted in. An empty batch is not a repeat, and neither
        is a status dump that also carries volume, lock settings or anything
        else.

        A live unlock can carry several unlock methods, with the lock repeating
        cached user ids next to the method that was actually used, so only one
        sensor may publish: prefer a data point the device changed (a first
        report counts as changed), then the first unlock method in descriptor
        order. When the same user unlocks again nothing changes, and the
        descriptor order still picks one method instead of firing them all.
        """
        updates = self._coordinator.last_updates
        dp_ids = {update.dp_id for update in updates}
        if self._mapping.dp_id not in dp_ids or not dp_ids.issubset(
            self._mapping.repeat_report_dp_ids
        ):
            return False
        changed = {
            update.dp_id
            for update in updates
            if update.changed_by_device or update.report_revision == 1
        }
        candidates = changed or dp_ids
        primary = next(
            (
                dp_id
                for dp_id in self._mapping.repeat_report_priority
                if dp_id in candidates
            ),
            min(candidates),
        )
        return self._mapping.dp_id == primary

    @staticmethod
    def _report_is_stale(datapoint: TuyaBLEDataPoint) -> bool:
        """Return whether a unix event time is too old to be a live unlock."""
        timestamp = datapoint.timestamp
        if timestamp < _EVENT_TIME_FLOOR:
            return False
        return time.time() - timestamp > _REPEAT_REPORT_MAX_AGE

    @callback
    def _update_from_datapoint(self, datapoint: TuyaBLEDataPoint) -> None:
        """Update attributes from a datapoint based on its type."""
        if datapoint.dp_type == TuyaBLEDataPointType.DT_ENUM:
            self._update_enum_value(datapoint)
        elif datapoint.dp_type == TuyaBLEDataPointType.DT_VALUE:
            if isinstance(datapoint.value, int):
                self._attr_native_value = datapoint.value / self._mapping.coefficient
        else:
            if isinstance(datapoint.value, (int, float, str)):
                self._attr_native_value = datapoint.value

    @callback
    def _update_enum_value(self, datapoint: TuyaBLEDataPoint) -> None:
        """Update attributes from an enum datapoint."""
        options = self.entity_description.options
        if options is None:
            self._attr_native_value = str(datapoint.value)
        elif isinstance(datapoint.value, int) and 0 <= datapoint.value < len(options):
            self._attr_native_value = options[datapoint.value]
        else:
            # A code outside the declared options would make the entity state
            # invalid, so report the value as unknown instead.
            self._attr_native_value = None
            _LOGGER.debug(
                "%s: Enum code %s for %s is outside the declared options",
                self.device.address,
                datapoint.value,
                self.entity_description.key,
            )
        if (
            self._mapping.icons is not None
            and isinstance(datapoint.value, int)
            and 0 <= datapoint.value < len(self._mapping.icons)
        ):
            self._attr_icon = self._mapping.icons[datapoint.value]

    def set_native_value(self, value: str | float | int | None) -> None:
        """Set the native value of the sensor."""
        self._attr_native_value = value

    def set_extra_state_attributes(self, attributes: dict[str, Any]) -> None:
        """Set the extra state attributes a read handler decoded."""
        self._attr_extra_state_attributes = attributes


async def async_setup_entry(  # noqa: S7503
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Tuya BLE sensors."""
    data: TuyaBLEData = hass.data[DOMAIN][entry.entry_id]
    mappings = get_mapping_by_device(data.device)
    entities: list[TuyaBLESensor] = [
        TuyaBLESensor(
            hass,
            data.coordinator,
            data.device,
            data.product,
            rssi_mapping,
        )
    ]
    for sensor_mapping in mappings:
        if sensor_mapping.force_add or data.device.datapoints.has_id(
            sensor_mapping.dp_id, sensor_mapping.dp_type
        ):
            entities.append(
                TuyaBLESensor(
                    hass,
                    data.coordinator,
                    data.device,
                    data.product,
                    sensor_mapping,
                )
            )
    async_add_entities(entities)
