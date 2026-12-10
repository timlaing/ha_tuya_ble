"""Tuya BLE integration for Home Assistant — local Bluetooth control of Tuya devices."""

from __future__ import annotations

import logging

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.match import BluetoothCallbackMatcher
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_ADDRESS,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_BLE_UNLOCK_CHECK,
    CONF_CATEGORY,
    CONF_CONNECTION_PROFILE,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_FUNCTIONS,
    CONF_IDLE_DISCONNECT_DELAY,
    CONF_KEEP_CONNECTION,
    CONF_LOCAL_KEY,
    CONF_PRODUCT_ID,
    CONF_PRODUCT_MODEL,
    CONF_PRODUCT_NAME,
    CONF_PROTOCOL_VERSION,
    CONF_SEC_KEY,
    CONF_SECURITY_MODE,
    CONF_STATUS_POLL_INTERVAL,
    CONF_STATUS_RANGE,
    CONF_UUID,
    DEFAULT_IDLE_DISCONNECT_DELAY,
    DEFAULT_KEEP_CONNECTION,
    DEFAULT_STATUS_POLL_INTERVAL,
    DOMAIN,
)
from .device_registry import async_setup_registry
from .devices import TuyaBLECoordinator, TuyaBLEData, get_device_product_info
from .entity import evict_legacy_suffix_cache
from .tuya_ble import (
    BLE_CONNECTION_EXCEPTIONS,
    AbstractTuyaBLEDeviceManager,
    ConnectionProfile,
    SecurityMode,
    TuyaBLEDevice,
    TuyaBLEDeviceCredentials,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.LAWN_MOWER,
    Platform.EVENT,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.VALVE,
    Platform.VACUUM,
]


class OfflineTuyaBLEDeviceManager(AbstractTuyaBLEDeviceManager):
    """Offline manager that returns stored credentials without cloud calls."""

    def __init__(self, credentials: TuyaBLEDeviceCredentials) -> None:
        """Initialize with pre-built credentials."""
        self._credentials = credentials

    async def get_device_credentials(
        self,
        address: str,
    ) -> TuyaBLEDeviceCredentials | None:
        """Return the stored credentials."""
        return self._credentials


def _build_credentials_from_entry(entry: ConfigEntry) -> TuyaBLEDeviceCredentials:
    """Build TuyaBLEDeviceCredentials from stored config entry data."""
    data = entry.data
    return TuyaBLEDeviceCredentials(
        uuid=data[CONF_UUID],
        local_key=data[CONF_LOCAL_KEY],
        device_id=data[CONF_DEVICE_ID],
        category=data[CONF_CATEGORY],
        product_id=data[CONF_PRODUCT_ID],
        device_name=data.get(CONF_DEVICE_NAME),
        product_model=data.get(CONF_PRODUCT_MODEL),
        product_name=data.get(CONF_PRODUCT_NAME),
        functions=data.get(CONF_FUNCTIONS),
        status_range=data.get(CONF_STATUS_RANGE),
        connection_profile=(
            ConnectionProfile(data[CONF_CONNECTION_PROFILE])
            if data.get(CONF_CONNECTION_PROFILE) is not None
            else None
        ),
        sec_key=data.get(CONF_SEC_KEY),
        security_mode=(
            SecurityMode(data[CONF_SECURITY_MODE])
            if data.get(CONF_SECURITY_MODE) is not None
            else None
        ),
        protocol_version=(
            int(data[CONF_PROTOCOL_VERSION])
            if data.get(CONF_PROTOCOL_VERSION) is not None
            else None
        ),
        ble_unlock_check=data.get(CONF_BLE_UNLOCK_CHECK),
    )


def _connection_policy(entry: ConfigEntry) -> tuple[float | None, int]:
    """Return the idle disconnect delay (None keeps the link) and poll interval."""
    options = entry.options
    if options.get(CONF_KEEP_CONNECTION, DEFAULT_KEEP_CONNECTION):
        return None, 0
    return (
        float(options.get(CONF_IDLE_DISCONNECT_DELAY, DEFAULT_IDLE_DISCONNECT_DELAY)),
        int(options.get(CONF_STATUS_POLL_INTERVAL, DEFAULT_STATUS_POLL_INTERVAL)),
    )


@callback
def _remove_legacy_sensor_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove sensor-domain entries superseded by correctly typed entities."""
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    replacement_unique_ids = {
        entity.unique_id
        for entity in entries
        if entity.platform == DOMAIN and entity.domain != Platform.SENSOR
    }
    for entity in entries:
        if (
            entity.platform == DOMAIN
            and entity.domain == Platform.SENSOR
            and entity.unique_id in replacement_unique_ids
        ):
            registry.async_remove(entity.entity_id)


@callback
def _remove_retired_fingerbot_touch_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Remove only controls from the former Fingerbot Plus mapping for Touch."""
    if entry.data[CONF_CATEGORY] != "kg" or entry.data[CONF_PRODUCT_ID] != "bs3ubslo":
        return

    # Exact domain/key pairs from the retired descriptor; retain the DP 1 switch
    # and its registry customizations, along with all unrelated entities.
    retired_controls = {
        (Platform.BUTTON, "push"),
        (Platform.NUMBER, "down_position"),
        (Platform.NUMBER, "hold_time"),
        (Platform.NUMBER, "up_position"),
        (Platform.NUMBER, "program_repeats_count"),
        (Platform.NUMBER, "program_idle_position"),
        (Platform.SELECT, "fingerbot_mode"),
        (Platform.SWITCH, "reverse_positions"),
        (Platform.SWITCH, "manual_control"),
        (Platform.SWITCH, "program"),
        (Platform.SWITCH, "program_repeat_forever"),
        (Platform.TEXT, "program"),
    }
    retired_ids = {
        (domain, f"{entry.data[CONF_DEVICE_ID]}-{key}")
        for domain, key in retired_controls
    }
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.platform == DOMAIN
            and (entity.domain, entity.unique_id) in retired_ids
        ):
            registry.async_remove(entity.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tuya BLE from a config entry."""
    address: str = entry.data[CONF_ADDRESS].upper()
    credentials = _build_credentials_from_entry(entry)

    # Never wait on a BLE scan here. Everything needed to build the entity tree
    # (category, product id, device id) comes from the stored credentials, so an
    # out-of-range device must not hold up the whole Home Assistant startup. The
    # advertisement callback registered below swaps in the real BLEDevice and
    # advertisement data as soon as the device shows up, and the initial update
    # runs as a background task so nothing blocks on the connection handshake.
    ble_device = bluetooth.async_ble_device_from_address(hass, address, True)
    if ble_device is None:
        ble_device = BLEDevice(address, credentials.device_name, {})

    manager = OfflineTuyaBLEDeviceManager(credentials)
    idle_disconnect_delay, poll_interval = _connection_policy(entry)
    device = TuyaBLEDevice(
        manager, ble_device, idle_disconnect_delay=idle_disconnect_delay
    )
    device.initialize_with_credentials(credentials)

    @callback
    def _async_latest_advertisement() -> tuple[BLEDevice, AdvertisementData] | None:
        """Return the newest connectable advertisement Home Assistant has stored."""
        if info := bluetooth.async_last_service_info(hass, address, connectable=True):
            return info.device, info.advertisement
        return None

    device.set_advertisement_provider(_async_latest_advertisement)

    # Load the YAML descriptor registry in the executor before the first
    # synchronous lookup below, and before forwarding to the platforms, whose
    # modules build their mappings from the registry at import time.
    await async_setup_registry(hass)

    # An unknown product is not an error: it still loads, it just gets no
    # entities, since there is no descriptor to build them from. It is still
    # logged as a warning, because the config entry now succeeds silently and a
    # device with no entities is otherwise invisible to the user. This fires once
    # per config entry, and never for a device that has a descriptor.
    product_info = get_device_product_info(device)
    # Before the first connection, so credential-bearing data points are never
    # logged.
    device.datapoints.sensitive_ids = product_info.sensitive_dp_ids
    if not product_info.entities:
        _LOGGER.warning(
            "%s: no descriptor for category %s / product %s; loading with no entities",
            address,
            device.category,
            device.product_id,
        )

    coordinator = TuyaBLECoordinator(hass, device)
    if idle_disconnect_delay is not None:
        entry.async_on_unload(coordinator.async_start_on_demand(poll_interval))

    async def _async_initial_update() -> None:
        """Request the initial device status without blocking setup."""
        try:
            await device.update()
        except BLE_CONNECTION_EXCEPTIONS:
            # The device may be out of range; the reconnect handling in tuya_ble
            # takes over from here, so a failed handshake is expected, not fatal.
            _LOGGER.debug(
                "%s: Initial update failed; awaiting reconnect", address, exc_info=True
            )
        else:
            _LOGGER.debug("%s: Initial device update finished", address)

    entry.async_create_background_task(
        hass,
        _async_initial_update(),
        name=f"{DOMAIN} {address} initial update",
    )

    @callback
    def _async_update_ble(
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Push updated BLE advertisement data into the device."""
        device.set_ble_device_and_advertisement_data(
            service_info.device, service_info.advertisement
        )
        coordinator.async_handle_advertisement()

    entry.async_on_unload(
        bluetooth.async_register_callback(
            hass,
            _async_update_ble,
            BluetoothCallbackMatcher({"address": address}),
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
    )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = TuyaBLEData(
        entry.title,
        device,
        product_info,
        manager,
        coordinator,
    )

    # Remove known legacy-domain duplicates before platforms can load them.
    # Keep the second pass for an entry's first setup with the corrected domains,
    # when replacement registry entries do not exist until forwarding completes.
    _remove_retired_fingerbot_touch_entities(hass, entry)
    _remove_legacy_sensor_entities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _remove_legacy_sensor_entities(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    async def _async_stop(event: Event) -> None:
        """Close the connection."""
        await device.stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when its title or connection policy changes."""
    data: TuyaBLEData = hass.data[DOMAIN][entry.entry_id]
    running = (data.device.idle_disconnect_delay, data.coordinator.poll_interval)
    if entry.title != data.title or _connection_policy(entry) != running:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        data: TuyaBLEData = hass.data[DOMAIN].pop(entry.entry_id)
        evict_legacy_suffix_cache(hass, data.device.device_id)
        await data.device.stop()

    return unload_ok
