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
    # Keep the unit in effect at this reading's report instead of following
    # later unit-only reports until this datapoint reports again.
    retain_unit_at_report: bool = False
    is_available: TuyaBLESensorIsAvailable = None
    # Descriptor-only fields (such as active_dp_id) for the read handler.
    handler_options: dict[str, Any] = field(default_factory=dict)
    # Publish from a packet of only opted-in data points. One id is published
    # again even when it is unchanged. Several ids publish only a changed value.
    repeat_reports: bool = False
    repeat_report_dp_ids: frozenset[int] = field(default_factory=frozenset)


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
) -> TuyaBLESensorMapping:
    """Construct a sensor mapping from a registry descriptor.

    ``repeat_report_dp_ids`` is every opted-in data point of the product. A
    lone descriptor stands in for that set with its own id.
    """
    if repeat_report_dp_ids is None:
        repeat_report_dp_ids = (
            frozenset({desc.dp_id}) if desc.repeat_reports else frozenset()
        )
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
        retain_unit_at_report=bool(desc.extra.get("retain_unit_at_report", False)),
        is_available=desc.resolved_handler("when"),
        handler_options=dict(desc.extra),
        repeat_reports=desc.repeat_reports,
        repeat_report_dp_ids=repeat_report_dp_ids,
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
        category_mapping.products[device_entities.product_id] = [
            _build_sensor_mapping(desc, repeat_report_dp_ids) for desc in descriptors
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
        # Unit captured with the reading at its own datapoint's last report,
        # so a later unit-only report cannot relabel the cached value.
        self._report_unit: str | None = None
        self._report_unit_revision: int | None = None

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
        """Return whether the last published value may be restored.

        A repeat sensor restores until a live report has been accepted. The
        status request started before platforms load can store a user id
        first, and that stored point is not an accepted unlock.
        """
        if self._mapping.repeat_reports:
            return self.native_value is None
        return super()._async_restore_allowed()

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit in effect when the current reading was reported.

        Devices that expose a °C/°F select send their temperature in whichever
        unit the user chose there, so the declared unit only holds while the
        device is set to °C. Reporting the selected unit is enough: the value
        itself needs no conversion. Only device reports of the unit datapoint
        count: a unit change that is still being sent is applied to the
        datapoint optimistically, and must not relabel the current reading.
        Until the device reports a unit, the declared unit is used.

        Mappings that opt into retaining the unit keep the captured unit
        until this sensor's own datapoint reports again, so a unit-only
        report cannot relabel the cached value under the new unit.
        """
        unit_dp_id = self._mapping.unit_dp_id
        if unit_dp_id is None:
            return super().native_unit_of_measurement
        if (
            self._mapping.retain_unit_at_report
            and self._report_unit_revision is not None
        ):
            return self._report_unit
        return self._live_reported_unit(unit_dp_id)

    def _live_reported_unit(self, unit_dp_id: int) -> str | None:
        """Return the unit the device last reported, or the declared unit."""
        datapoint = self.device.datapoints[unit_dp_id]
        reported = datapoint.reported_value if datapoint is not None else None
        if not isinstance(reported, int):
            return super().native_unit_of_measurement
        if reported == 0:
            return UnitOfTemperature.CELSIUS
        return UnitOfTemperature.FAHRENHEIT

    def _capture_report_unit(self, datapoint: TuyaBLEDataPoint) -> None:
        """Retain the current unit alongside a fresh reading of this sensor."""
        if not self._mapping.retain_unit_at_report:
            return
        unit_dp_id = self._mapping.unit_dp_id
        unit_datapoint = (
            self.device.datapoints[unit_dp_id] if unit_dp_id is not None else None
        )
        if unit_datapoint is None or unit_datapoint.reported_value is None:
            # No unit has been reported yet, so the declared fallback unit
            # is not retained: the first unit report still applies.
            return
        revision = datapoint.report_revision
        if revision == self._report_unit_revision:
            return
        assert unit_dp_id is not None  # A reported unit datapoint implies one.
        self._report_unit = self._live_reported_unit(unit_dp_id)
        self._report_unit_revision = revision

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
        """True when the coordinator is up and the availability predicate passes."""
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
        """Publish one live unlock, and ignore a status dump or an old replay.

        The status command's own reply is only a result byte. The values come
        back as the same datapoint reports as a live push, so a dump is the
        packet that also carries other data points. One opted-in id is the
        press, including the same user again. Several opted-in ids publish
        only an id whose value changed, so a stale companion does not fire.
        A unix event time older than ``_REPEAT_REPORT_MAX_AGE`` is a replay.
        """
        if not self._unlock_only_batch():
            return
        datapoint = self.device.datapoints[self._mapping.dp_id]
        if datapoint is None:
            return
        if self._report_is_stale(datapoint):
            self._log_stale_unlock(datapoint)
            return
        if not self._is_primary_unlock(datapoint):
            return
        incoming = self._incoming_native_value(datapoint)
        self._update_from_datapoint(datapoint)
        # A value this sensor cannot represent must not republish the previous id.
        if self.native_value != incoming:
            return
        self._attr_force_update = True

    def _unlock_only_batch(self) -> bool:
        """Return whether this batch is only opted-in data points, including ours.

        An empty batch is not a repeat, and neither is a status dump that also
        carries volume, lock settings or anything else.
        """
        dp_ids = {update.dp_id for update in self._coordinator.last_updates}
        return self._mapping.dp_id in dp_ids and dp_ids.issubset(
            self._mapping.repeat_report_dp_ids
        )

    def _is_primary_unlock(self, datapoint: TuyaBLEDataPoint) -> bool:
        """Return whether this sensor is the unlock the packet is reporting.

        A single opted-in id is the event even when the user is unchanged.
        When the packet carries several, only an id that differs from the
        accepted value is the press.
        """
        dp_ids = {update.dp_id for update in self._coordinator.last_updates}
        if len(dp_ids) == 1:
            return True
        return not self._value_already_accepted(datapoint)

    def _value_already_accepted(self, datapoint: TuyaBLEDataPoint) -> bool:
        """Return whether the sensor already shows the user id in this report."""
        current = self.native_value
        if current is None:
            return False
        return current == self._incoming_native_value(datapoint)

    def _incoming_native_value(self, datapoint: TuyaBLEDataPoint) -> object:
        """Return the native value this report would publish."""
        if datapoint.dp_type == TuyaBLEDataPointType.DT_VALUE and isinstance(
            datapoint.value, int
        ):
            return datapoint.value / self._mapping.coefficient
        return datapoint.value

    def _log_stale_unlock(self, datapoint: TuyaBLEDataPoint) -> None:
        """Log when an unlock-only packet is older than the clock limit.

        Every opted-in sensor sees the same packet. The lowest data point id
        writes the line, so one replay is one warning.
        """
        dp_ids = {update.dp_id for update in self._coordinator.last_updates}
        if self._mapping.dp_id != min(dp_ids):
            return
        _LOGGER.warning(
            "%s: Ignoring unlock report for data point %s, "
            "device clock is %.0f seconds behind",
            self.device.address,
            self._mapping.dp_id,
            time.time() - datapoint.timestamp,
        )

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
        self._capture_report_unit(datapoint)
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
