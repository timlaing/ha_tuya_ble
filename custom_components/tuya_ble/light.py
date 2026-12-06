"""Light platform for Tuya BLE RGB and color-temperature lights."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.light import (
    LightEntity,
    LightEntityDescription,
)
from homeassistant.components.light.const import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ColorMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import color as color_util

from .const import DOMAIN
from .device_registry import EntityDescriptor, get_registry
from .devices import (
    TuyaBLECoordinator,
    TuyaBLEData,
    TuyaBLEEntity,
    TuyaBLEProductInfo,
)
from .tuya_ble import BLE_CONNECTION_EXCEPTIONS, TuyaBLEDataPointType, TuyaBLEDevice
from .util import remap_value


@dataclass
class TuyaBLELightMapping:
    """Mapping of Tuya BLE data points to a Home Assistant light entity."""

    description: LightEntityDescription
    switch_dp_id: int = 0
    brightness_dp_id: int = 0
    color_temp_dp_id: int = 0
    color_data_dp_id: int = 0
    color_mode_dp_id: int = 0
    brightness_min: int = 0
    brightness_max: int = 255
    color_temp_min: int = 0
    color_temp_max: int = 100
    brightness_dp_in_color_mode: bool = False
    descriptor: EntityDescriptor | None = None


@dataclass
class TuyaBLECategoryLightMapping:
    """Container for product-specific and default light mappings."""

    products: dict[str, list[TuyaBLELightMapping]] | None = None
    mapping: list[TuyaBLELightMapping] | None = None


# The colour temperature range the data point scale maps onto. Home Assistant
# only reads the Kelvin limits, so they are derived from these and declared on
# the entity; without them it offers its 2000 K default minimum, which lies
# outside the device scale.
_MIN_MIREDS = 153
_MAX_MIREDS = 370

# Tuya's standard `work_mode` table, the same template the descriptors take
# their data point ids from: white, colour, scene, music.
_WORK_MODE_INDEX: dict[str, int] = {"white": 0, "colour": 1}


def _is_white_work_mode(value: object) -> bool:
    """Return whether a work-mode data point reports white mode.

    A device reports the enum index — `white` is 0 in the standard
    `work_mode` table — while a device whose work mode is a string data
    point reports the name, so both spellings count.
    """
    if isinstance(value, str):
        return value.lower() in {"white", "0"}
    return value == 0


def _light_description(desc: EntityDescriptor) -> LightEntityDescription:
    """Build a LightEntityDescription from a registry descriptor."""
    return LightEntityDescription(
        key=desc.translation_key or "light",
        name=desc.name,
        icon=desc.icon,
    )


def _build_light_mapping(desc: EntityDescriptor) -> TuyaBLELightMapping:
    """Construct a light mapping from a registry descriptor."""
    extra = desc.extra
    kwargs: dict[str, Any] = {"description": _light_description(desc)}
    for field_name in (
        "switch_dp_id",
        "brightness_dp_id",
        "color_temp_dp_id",
        "color_data_dp_id",
        "color_mode_dp_id",
        "brightness_min",
        "brightness_max",
        "color_temp_min",
        "color_temp_max",
        "brightness_dp_in_color_mode",
    ):
        if field_name in extra:
            kwargs[field_name] = extra[field_name]
    return TuyaBLELightMapping(**kwargs, descriptor=desc)


def _build_mapping() -> dict[str, TuyaBLECategoryLightMapping]:
    """Build the light mappings dict from the device registry."""
    registry = get_registry()
    result: dict[str, TuyaBLECategoryLightMapping] = {}
    for device_entities in registry.products.values():
        descriptors = device_entities.get("light")
        if not descriptors and "light" not in device_entities.entities:
            continue
        category_mapping = result.setdefault(
            device_entities.category,
            TuyaBLECategoryLightMapping(products={}),
        )
        assert category_mapping.products is not None
        category_mapping.products[device_entities.product_id] = [
            _build_light_mapping(desc) for desc in descriptors
        ]
    for category, defaults in registry.category_defaults.items():
        default_descriptors = defaults.get("light")
        if not default_descriptors:
            continue
        category_mapping = result.setdefault(
            category, TuyaBLECategoryLightMapping(products={})
        )
        category_mapping.mapping = [
            _build_light_mapping(desc) for desc in default_descriptors
        ]
    return result


mapping: dict[str, TuyaBLECategoryLightMapping] = _build_mapping()


def get_mapping_by_device(device: TuyaBLEDevice) -> list[TuyaBLELightMapping]:
    """Get the light mappings for a device."""
    category = mapping.get(device.category)
    if category is not None and category.products is not None:
        product_mapping = category.products.get(device.product_id)
        if product_mapping is not None:
            return product_mapping
        if category.mapping is not None:
            return category.mapping
        return []
    return []


class TuyaBLELight(TuyaBLEEntity, LightEntity):
    """Representation of a Tuya BLE Light."""

    entity_description: LightEntityDescription

    _attr_min_mireds = _MIN_MIREDS
    _attr_max_mireds = _MAX_MIREDS
    _attr_min_color_temp_kelvin = color_util.color_temperature_mired_to_kelvin(
        _MAX_MIREDS
    )
    _attr_max_color_temp_kelvin = color_util.color_temperature_mired_to_kelvin(
        _MIN_MIREDS
    )

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TuyaBLECoordinator,
        device: TuyaBLEDevice,
        product: TuyaBLEProductInfo,
        light_mapping: TuyaBLELightMapping,
    ) -> None:
        super().__init__(hass, coordinator, device, product, light_mapping.description)
        self._mapping = light_mapping
        descriptor = light_mapping.descriptor
        self._read_handler = descriptor.resolved_handler("read") if descriptor else None
        self._write_handler = (
            descriptor.resolved_handler("write") if descriptor else None
        )
        self._attr_supported_color_modes: set[ColorMode] = set()

        if self._mapping.color_data_dp_id != 0:
            self._attr_supported_color_modes.add(ColorMode.HS)
        if self._mapping.color_temp_dp_id != 0:
            self._attr_supported_color_modes.add(ColorMode.COLOR_TEMP)
        if self._mapping.brightness_dp_id != 0 and not self._attr_supported_color_modes:
            self._attr_supported_color_modes.add(ColorMode.BRIGHTNESS)
        if not self._attr_supported_color_modes:
            self._attr_supported_color_modes = {ColorMode.ONOFF}

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write HA state — all properties read datapoints on demand."""
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        """Return true if light is on."""
        if self._read_handler is not None:
            return bool(self._read_handler(self.device, self._mapping))
        if self._mapping.switch_dp_id != 0:
            datapoint = self.device.datapoints[self._mapping.switch_dp_id]
            if datapoint is not None:
                return bool(datapoint.value)
        return False

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the light (0-255)."""
        if (
            self.color_mode == ColorMode.HS
            and not self._mapping.brightness_dp_in_color_mode
        ):
            color_data = self._get_color_data()
            if color_data is not None:
                _h, _s, v = color_data
                return round(remap_value(v, 0, 1000, 0, 255))

        if self._mapping.brightness_dp_id == 0:
            return None
        datapoint = self.device.datapoints[self._mapping.brightness_dp_id]
        if datapoint is None:
            return None
        return round(
            remap_value(
                int(datapoint.value),
                self._mapping.brightness_min,
                self._mapping.brightness_max,
                0,
                255,
            )
        )

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin."""
        if self._mapping.color_temp_dp_id == 0:
            return None
        datapoint = self.device.datapoints[self._mapping.color_temp_dp_id]
        if datapoint is None:
            return None
        mireds = remap_value(
            int(datapoint.value),
            self._mapping.color_temp_min,
            self._mapping.color_temp_max,
            self._attr_min_mireds,
            self._attr_max_mireds,
            reverse=True,
        )
        return color_util.color_temperature_mired_to_kelvin(round(mireds))

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the HS color."""
        if self.color_mode != ColorMode.HS:
            return None
        color_data = self._get_color_data()
        if color_data is None:
            return None
        h, s, _v = color_data
        return (
            remap_value(h, 0, 360, 0, 360),
            remap_value(s, 0, 1000, 0, 100),
        )

    @property
    def color_mode(self) -> ColorMode:
        """Return the current color mode."""
        if self._mapping.color_mode_dp_id != 0 and self._mapping.color_data_dp_id != 0:
            datapoint = self.device.datapoints[self._mapping.color_mode_dp_id]
            if datapoint is not None and not _is_white_work_mode(datapoint.value):
                return ColorMode.HS
        if self._mapping.color_temp_dp_id != 0:
            return ColorMode.COLOR_TEMP
        if self._mapping.brightness_dp_id != 0:
            return ColorMode.BRIGHTNESS
        return ColorMode.ONOFF

    def _work_mode_write(
        self, mode: str
    ) -> tuple[TuyaBLEDataPointType, str | int] | None:
        """Resolve the wire type and value for a work-mode write.

        A `DT_ENUM` data point serialises integers only — a name string raises
        `TuyaBLEDataFormatError` when the packet is built, which rolls back the
        whole `turn_on` batch — so the write carries the standard `work_mode`
        index. A device that reports work mode as a string data point gets the
        name instead, which is the only form that data point can serialise.
        """
        dp_id = self._mapping.color_mode_dp_id
        if dp_id == 0:
            return None
        datapoint = self.device.datapoints[dp_id]
        if (
            datapoint is not None
            and datapoint.dp_type is TuyaBLEDataPointType.DT_STRING
        ):
            return TuyaBLEDataPointType.DT_STRING, mode
        index = _WORK_MODE_INDEX.get(mode)
        if index is None:
            return None
        return TuyaBLEDataPointType.DT_ENUM, index

    def _colour_commands(self, kwargs: dict[str, Any]) -> list[dict[str, Any]]:
        """Build the work-mode, colour and brightness writes for a colour call."""
        commands: list[dict[str, Any]] = []
        work_mode = self._work_mode_write("colour")
        if work_mode is not None:
            mode_dp_type, mode_value = work_mode
            commands.append({
                "dp_id": self._mapping.color_mode_dp_id,
                "dp_type": mode_dp_type,
                "value": mode_value,
            })
        hs_color = kwargs[ATTR_HS_COLOR]
        brightness = kwargs.get(ATTR_BRIGHTNESS, self.brightness or 0)
        h = round(remap_value(hs_color[0], 0, 360, 0, 360))
        s = round(remap_value(hs_color[1], 0, 100, 0, 1000))
        v = round(remap_value(brightness, 0, 255, 0, 1000))
        commands.append({
            "dp_id": self._mapping.color_data_dp_id,
            "dp_type": TuyaBLEDataPointType.DT_STRING,
            "value": f"{h:04x}{s:04x}{v:04x}",
        })
        if (
            self._mapping.brightness_dp_in_color_mode
            and ATTR_BRIGHTNESS in kwargs
            and self._mapping.brightness_dp_id != 0
        ):
            # This strip keeps brightness on a separate data point even
            # in colour mode; the colour V field is not its brightness.
            commands.append({
                "dp_id": self._mapping.brightness_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_VALUE,
                "value": round(
                    remap_value(
                        kwargs[ATTR_BRIGHTNESS],
                        0,
                        255,
                        self._mapping.brightness_min,
                        self._mapping.brightness_max,
                    )
                ),
            })
        return commands

    def _colour_to_keep(self, kwargs: dict[str, Any]) -> tuple[float, float] | None:
        """Return the current colour when a call only changes its brightness."""
        if (
            ATTR_BRIGHTNESS not in kwargs
            or ATTR_COLOR_TEMP_KELVIN in kwargs
            or self._mapping.brightness_dp_in_color_mode
            or self.color_mode != ColorMode.HS
        ):
            return None
        return self.hs_color

    def _turn_on_commands(
        self, kwargs: dict[str, Any]
    ) -> list[tuple[int, TuyaBLEDataPointType, bytes | bool | int | str]]:
        """Build the data point writes for a turn-on call."""
        commands: list[dict[str, Any]] = []

        if self._mapping.switch_dp_id != 0:
            commands.append({
                "dp_id": self._mapping.switch_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_BOOL,
                "value": True,
            })

        # A call can carry both colour attributes, but the device has a single
        # work mode, so only one of them can take effect: an explicit colour
        # wins and the colour temperature is left out rather than written to a
        # device that would apply it while in colour mode.
        colour_requested = (
            ATTR_HS_COLOR in kwargs and self._mapping.color_data_dp_id != 0
        )
        if not colour_requested and (hs_color := self._colour_to_keep(kwargs)):
            # In colour mode the brightness is the V field of the colour data;
            # the white brightness data point does not dim the colour, so keep
            # the current hue and saturation and write the new brightness there.
            kwargs = {**kwargs, ATTR_HS_COLOR: hs_color}
            colour_requested = True

        if (
            not colour_requested
            and ATTR_COLOR_TEMP_KELVIN in kwargs
            and self._mapping.color_temp_dp_id != 0
        ):
            work_mode = self._work_mode_write("white")
            if work_mode is not None:
                mode_dp_type, mode_value = work_mode
                commands.append({
                    "dp_id": self._mapping.color_mode_dp_id,
                    "dp_type": mode_dp_type,
                    "value": mode_value,
                })
            mireds = min(
                max(
                    color_util.color_temperature_kelvin_to_mired(
                        kwargs[ATTR_COLOR_TEMP_KELVIN]
                    ),
                    self._attr_min_mireds,
                ),
                self._attr_max_mireds,
            )
            value = round(
                remap_value(
                    mireds,
                    self._attr_min_mireds,
                    self._attr_max_mireds,
                    self._mapping.color_temp_min,
                    self._mapping.color_temp_max,
                    reverse=True,
                )
            )
            commands.append({
                "dp_id": self._mapping.color_temp_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_VALUE,
                "value": value,
            })

        if colour_requested:
            commands.extend(self._colour_commands(kwargs))
        elif ATTR_BRIGHTNESS in kwargs and self._mapping.brightness_dp_id != 0:
            value = round(
                remap_value(
                    kwargs[ATTR_BRIGHTNESS],
                    0,
                    255,
                    self._mapping.brightness_min,
                    self._mapping.brightness_max,
                )
            )
            commands.append({
                "dp_id": self._mapping.brightness_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_VALUE,
                "value": value,
            })

        return [
            (command["dp_id"], command["dp_type"], command["value"])
            for command in commands
        ]

    def _turn_off_commands(
        self,
    ) -> list[tuple[int, TuyaBLEDataPointType, bytes | bool | int | str]]:
        """Build the data point writes for a turn-off call."""
        if self._mapping.switch_dp_id == 0:
            return []
        return [(self._mapping.switch_dp_id, TuyaBLEDataPointType.DT_BOOL, False)]

    def turn_on(self, **kwargs: Any) -> None:
        """Turn on the light without waiting for the device."""
        if self._write_handler is not None:
            self.hass.create_task(self.async_turn_on(**kwargs))
            return
        if commands := self._turn_on_commands(kwargs):
            self.send_multiple_dp_values(commands)

    def turn_off(self, **kwargs: Any) -> None:
        """Turn off the light without waiting for the device."""
        if self._write_handler is not None:
            self.hass.create_task(self.async_turn_off(**kwargs))
            return
        if commands := self._turn_off_commands():
            self.send_multiple_dp_values(commands)

    async def _async_write(
        self,
        commands: list[tuple[int, TuyaBLEDataPointType, bytes | bool | int | str]],
    ) -> None:
        """Await a batch write so a BLE failure reaches the service caller."""
        if not commands:
            return
        try:
            await self.async_send_multiple_dp_values(commands)
        except BLE_CONNECTION_EXCEPTIONS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="light_command_failed",
            ) from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the light and wait for the device to take the command."""
        if self._write_handler is None:
            await self._async_write(self._turn_on_commands(kwargs))
            return
        await self._write_handler(self.device, self._mapping, True, kwargs)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light and wait for the device to take the command."""
        if self._write_handler is None:
            await self._async_write(self._turn_off_commands())
            return
        await self._write_handler(self.device, self._mapping, False, kwargs)

    def _get_color_data(self) -> tuple[int, int, int] | None:
        """Parse the color data DP value into (h, s, v)."""
        if self._mapping.color_data_dp_id == 0:
            return None
        datapoint = self.device.datapoints[self._mapping.color_data_dp_id]
        if datapoint is None or not datapoint.value:
            return None
        status_data = str(datapoint.value)
        if len(status_data) == 12:
            h = int(status_data[:4], 16)
            s = int(status_data[4:8], 16)
            v = int(status_data[8:], 16)
            return (h, s, v)
        return None


async def async_setup_entry(  # noqa: S7503
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Tuya BLE lights."""
    data: TuyaBLEData = hass.data[DOMAIN][entry.entry_id]
    mappings = get_mapping_by_device(data.device)
    entities: list[TuyaBLELight] = []
    for light_mapping in mappings:
        entities.append(
            TuyaBLELight(
                hass,
                data.coordinator,
                data.device,
                data.product,
                light_mapping,
            )
        )
    async_add_entities(entities)
