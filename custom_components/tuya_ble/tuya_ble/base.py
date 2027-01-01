"""Tuya BLE device protocol implementation."""

# pylint: disable=too-many-lines

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak_retry_connector import (
    BLEAK_BACKOFF_TIME,
    BleakClientWithServiceCache,
    BleakConnectionError,
    BleakNotFoundError,
    establish_connection,
)

from .advertisement import decode_fd50_identity_record, decode_tuya_ble_advertisement
from .connection_cleanup import _ConnectionCleanup, async_wait_for_probe_cleanup
from .connection_profile import TuyaBLEConnectionProfile
from .const import (
    CHARACTERISTIC_NOTIFY,
    CHARACTERISTIC_WRITE,
    GATT_MTU,
    INPUT_REASSEMBLY_TIMEOUT,
    MANUFACTURER_DATA_ID,
    PROTOCOL_VERSION_V4,
    SERVICE_UUID_V4,
    ConnectionProfile,
    DPType,
    TuyaBLECode,
    TuyaBLEDataPointType,
)
from .datapoints import TuyaBLEDataPoint, TuyaBLEDataPoints
from .exceptions import TuyaBLEConnectionLostError, TuyaBLEDeviceError
from .manager import AbstractTuyaBLEDeviceManager, TuyaBLEDeviceCredentials
from .protocol_mixin import (
    BLE_CONNECTION_EXCEPTIONS,
    BLEAK_EXCEPTIONS,
    TuyaBLEProtocol,
)
from .security import derive_login_keys

_LOGGER = logging.getLogger(__name__)
_CONNECT_ATTEMPTS = 3
_RECONNECT_INITIAL_DELAY = 5.0
_RECONNECT_MAX_DELAY = 60.0
_FINGERBOT_TOUCH_DISCONNECT_TIMEOUT = 5.0
# ESPHome's default acknowledgement timeout is 20s, followed by up to 5s
# settling the proxy slot. Leave headroom without making teardown unbounded.
_DISCARDED_CLIENT_CLEANUP_TIMEOUT = 30.0

global_connect_lock = asyncio.Lock()


class _ProbeConnectGate:
    """Counts setup probes waiting for the global connect lock (#343).

    Runtime reconnects defer while a probe waits, so a bounded retry cycle
    on an unreachable device cannot starve setup verification.
    """

    def __init__(self) -> None:
        self.waiters = 0
        self.idle = asyncio.Event()
        self.idle.set()

    def probe_waiting(self) -> None:
        """Record a setup probe waiting for the connect lock."""
        self.waiters += 1
        self.idle.clear()

    def probe_done(self) -> None:
        """Record a setup probe that no longer needs the connect lock."""
        self.waiters -= 1
        if not self.waiters:
            self.idle.set()


probe_connect_gate = _ProbeConnectGate()


class _OneShotConnectClient(BleakClientWithServiceCache):
    """Refuse a second connect() so one lock hold is one attempt (#343).

    bleak_retry_connector retries transient errors on its own budget even
    with ``max_attempts=1``; raising on any repeat call makes the connector
    stop after the first real attempt instead of retrying under the lock.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._connect_attempted = False

    async def connect(self, **kwargs: Any) -> None:
        """Connect once; a repeat call ends the connector's retry loop."""
        if self._connect_attempted:
            raise BleakConnectionError("Single connection attempt already consumed")
        self._connect_attempted = True
        await super().connect(**kwargs)


@dataclass
class TuyaBLEDeviceFunction:
    """Models a code, DP and values for a device data point."""

    code: str
    dp_id: int
    type: DPType
    values: str | dict[str, Any] | list[Any] | None = field(default=None)

    def __setattr__(
        self, name: str, value: str | dict[str, Any] | list[Any] | None
    ) -> None:
        if name == "values" and isinstance(value, str):
            # Only containers are unwrapped: a scalar JSON document stays a str,
            # so an int or bool from the cloud can't reach DPType(...) lookups
            # that expect str | dict | list | None.
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(parsed, (dict, list)):
                    value = parsed
        super().__setattr__(name, value)


class TuyaBLEDevice(TuyaBLEProtocol, TuyaBLEConnectionProfile):
    """Represents a Tuya BLE device and manages its BLE connection."""

    def __init__(
        self,
        device_manager: AbstractTuyaBLEDeviceManager,
        ble_device: BLEDevice,
        advertisement_data: AdvertisementData | None = None,
        idle_disconnect_delay: float | None = None,
    ) -> None:
        """Initialize device state, connection locks, and credential buffers."""
        self.device_manager = device_manager
        self._device_info: TuyaBLEDeviceCredentials | None = None
        self._ble_device = ble_device
        self._advertisement_data = advertisement_data
        self._operation_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._client: BleakClientWithServiceCache | None = None
        self._notify_char = CHARACTERISTIC_NOTIFY
        self._write_char = CHARACTERISTIC_WRITE
        self._expected_disconnect = False
        self._connected_callbacks: list[Callable[[], None]] = []
        self._callbacks: list[Callable[[list[TuyaBLEDataPoint]], None]] = []
        self._disconnected_callbacks: list[Callable[[], None]] = []
        self._current_seq_num = 1
        self._seq_num_lock = asyncio.Lock()

        self._is_bound = False
        self._flags = 0
        self._protocol_version = 2
        self._connection_profile: ConnectionProfile | None = None
        self._packet_size = GATT_MTU

        self._device_version: str = ""
        self._protocol_version_str: str = ""
        self._hardware_version: str = ""

        self._auth_key: bytes | None = None
        self._local_key: bytes | None = None
        self._security_v2_key: bytes | None = None
        self._login_key: bytes | None = None
        self._session_key: bytes | None = None

        self._is_paired = False

        self._input_buffer: bytearray | None = None
        self._input_expected_packet_num = 0
        self._input_expected_length = 0
        self._input_reassembly_deadline = 0.0
        self._initialize_response_state()
        self._uuid: str = ""

        self._datapoints = TuyaBLEDataPoints(self)
        self._function: dict[str, TuyaBLEDeviceFunction] = {}
        self._status_range: dict[str, TuyaBLEDeviceFunction] = {}

        self._reconnect_task: asyncio.Task[None] | None = None
        self._initialize_on_demand_state(idle_disconnect_delay)
        self._initialize_reconnect_state()
        self._send_response_tasks: set[asyncio.Task[None]] = set()

        self._awaiting_fd50_identity = False
        self._connection_cleanup = _ConnectionCleanup(ble_device.address)
        self._discarded_clients = self._connection_cleanup.discarded
        self._pending_client_cleanup = self._connection_cleanup.pending
        self._client_cleanup_tasks = self._connection_cleanup.tasks
        self._identity_connect_task: asyncio.Task[None] | None = None
        self._advertisement_provider: (
            Callable[[], tuple[BLEDevice, AdvertisementData] | None] | None
        ) = None

    def _initialize_reconnect_state(self) -> None:
        """Initialise outage logging and background reconnect backoff state."""
        self._reconnect_delay = _RECONNECT_INITIAL_DELAY
        self._connection_failure_reported = False
        self._connection_generation = 0

    def set_advertisement_provider(
        self, provider: Callable[[], tuple[BLEDevice, AdvertisementData] | None]
    ) -> None:
        """Supply advertisements stored by Home Assistant but omitted from callbacks."""
        self._advertisement_provider = provider

    def set_ble_device_and_advertisement_data(
        self, ble_device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        """Update the underlying BLE device and advertisement data after a new scan.

        While a connection waits for an FD50 identity, each new advertisement
        is decoded, and a usable identity starts it. Keep the wait armed until
        the handshake succeeds so later advertisements can retry a failed attempt.
        """
        self._ble_device = ble_device
        self._advertisement_data = advertisement_data
        self._log_security_v2_mismatch()
        if self._awaiting_fd50_identity and self._decode_advertisement_data():
            _LOGGER.debug("%s: FD50 identity received, connecting", self.address)
            self._start_identity_connect()

    async def initialize(self) -> None:
        """Initialize the device by loading credentials and decoding advertisements."""
        _LOGGER.debug("%s: Initializing", self.address)
        if await self._update_device_info():
            self._decode_advertisement_data()

    def initialize_with_credentials(
        self, credentials: TuyaBLEDeviceCredentials
    ) -> None:
        """Initialize the device with pre-built credentials (no cloud needed)."""
        _LOGGER.debug("%s: Initializing with stored credentials", self.address)
        self._device_info = credentials
        self._connection_profile = credentials.connection_profile
        if credentials.protocol_version is not None:
            # Rebuild the verified handshake without waiting for an advertisement.
            self._protocol_version = credentials.protocol_version
        elif self._connection_profile is not None:
            self._protocol_version = PROTOCOL_VERSION_V4
        self._local_key, self._security_v2_key, self._login_key = derive_login_keys(
            credentials.local_key, credentials.login_sec_key
        )
        self.append_functions(
            credentials.functions if credentials.functions else [],
            credentials.status_range if credentials.status_range else [],
        )
        self._decode_advertisement_data()
        self._log_security_v2_mismatch()

    async def pair(self) -> None:
        """Send pairing request."""
        await self._send_packet(
            TuyaBLECode.FUN_SENDER_PAIR, self._build_pairing_request()
        )

    async def update(self) -> bool:
        """Request the current device status and report acknowledgement.

        The datapoints themselves arrive separately and reach the registered
        callbacks.
        """
        _LOGGER.debug("%s: Updating", self.address)
        return await self._send_packet(
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS,
            b"",
            wait_for_response=self._connection_profile is None,
        )

    async def _update_device_info(self) -> bool:
        if self._device_info is None:
            if self.device_manager:
                self._device_info = await self.device_manager.get_device_credentials(
                    self._ble_device.address
                )
            if self._device_info:
                self.initialize_with_credentials(self._device_info)

        return self._device_info is not None

    def _decode_advertisement_data(self) -> bool:
        """Decode the advertisement data from the BLE device."""
        if not self._advertisement_data:
            return False

        if (
            SERVICE_UUID_V4 not in self._advertisement_data.service_data
            and (
                manufacturer_data := self._advertisement_data.manufacturer_data.get(
                    MANUFACTURER_DATA_ID
                )
            )
            and len(manufacturer_data) > 6
            and manufacturer_data[1] in (2, 3)
        ):
            self._is_bound = (manufacturer_data[0] & 0x80) != 0
            self._protocol_version = manufacturer_data[1]

        if advert := decode_tuya_ble_advertisement(self._advertisement_data):
            self._uuid = advert.uuid
            self._is_bound = advert.is_bound
            self._protocol_version = advert.protocol_version
            return True
        # The encrypted identity is only in the scan response, which a passive
        # scanner never receives. A device with stored credentials already has
        # its identity, so the FD50 record in the advertisement is enough to
        # choose the handshake.
        if self._device_info is not None and (
            record := decode_fd50_identity_record(self._advertisement_data)
        ):
            self._is_bound = record.is_bound
            self._protocol_version = record.protocol_version
            return True
        return False

    @property
    def address(self) -> str:
        """Return the Bluetooth MAC address of the device."""
        return self._ble_device.address

    @property
    def name(self) -> str:
        """Get the name of the device."""
        if self._device_info:
            return self._device_info.device_name or self._ble_device.address
        return self._ble_device.name or self._ble_device.address

    @property
    def cloud_name(self) -> str:
        """Get the cloud-configured device name, if any."""
        if self._device_info:
            return self._device_info.device_name or ""
        return ""

    @property
    def advertised_name(self) -> str:
        """Get the Bluetooth-advertised device name, if any."""
        return self._ble_device.name or ""

    @property
    def rssi(self) -> int | None:
        """Return the latest RSSI signal strength from advertisement data, or None."""
        if self._advertisement_data:
            return self._advertisement_data.rssi
        return None

    @property
    def uuid(self) -> str:
        """Return the device UUID."""
        if self._device_info is not None:
            return self._device_info.uuid
        return ""

    @property
    def local_key(self) -> str:
        """Return the device local key."""
        if self._device_info is not None:
            return self._device_info.local_key
        return ""

    @property
    def category(self) -> str:
        """Return the device category."""
        if self._device_info is not None:
            return self._device_info.category
        return ""

    @property
    def device_id(self) -> str:
        """Return the device ID."""
        if self._device_info is not None:
            return self._device_info.device_id
        return ""

    @property
    def product_id(self) -> str:
        """Return the product ID."""
        if self._device_info is not None:
            return self._device_info.product_id
        return ""

    @property
    def product_model(self) -> str:
        """Return the product model."""
        if self._device_info is not None:
            return self._device_info.product_model or ""
        return ""

    @property
    def product_name(self) -> str:
        """Return the product name."""
        if self._device_info is not None:
            return self._device_info.product_name or ""
        return ""

    @property
    def device_version(self) -> str:
        """Return the device firmware version."""
        return self._device_version

    @property
    def hardware_version(self) -> str:
        """Return the hardware version."""
        return self._hardware_version

    @property
    def protocol_version(self) -> str:
        """Return the protocol version string."""
        return self._protocol_version_str

    @property
    def function(self) -> dict[str, TuyaBLEDeviceFunction]:
        """Return the device function definitions."""
        return self._function

    @property
    def status_range(self) -> dict[str, TuyaBLEDeviceFunction]:
        """Return the device status range definitions."""
        return self._status_range

    def append_functions(
        self,
        function: list[dict[str, Any]] | None,
        status_range: list[dict[str, Any]] | None,
    ) -> None:
        """Parse and store function/status_range credential lists."""
        self._append_function_list(function, self._function, "function")
        self._append_function_list(status_range, self._status_range, "status")

    def _append_function_list(
        self,
        entries: list[dict[str, Any]] | None,
        target: dict[str, TuyaBLEDeviceFunction],
        kind: str,
    ) -> None:
        """Populate a function/status_range dict, skipping entries with no DP ID."""
        if not entries:
            return
        for f in entries:
            dpcode = f.get("code")
            if dpcode and "dp_id" in f:
                target[dpcode] = TuyaBLEDeviceFunction(**f)
            elif dpcode:
                _LOGGER.warning(
                    "%s: Ignoring %s metadata without a DP ID for %s",
                    self.address,
                    kind,
                    dpcode,
                )

    @property
    def datapoints(self) -> TuyaBLEDataPoints:
        """Get datapoints exposed by device."""
        return self._datapoints

    def get_or_create_datapoint(
        self,
        dp_id: int,
        dp_type: TuyaBLEDataPointType,
        value: bytes | bool | int | str | None = None,
    ) -> TuyaBLEDataPoint:
        """Return an existing datapoint by ID, or create and register a new one."""
        return self._datapoints.get_or_create(dp_id, dp_type, value)

    def _fire_connected_callbacks(self) -> None:
        """Invoke all registered connected callbacks, isolating each."""
        for callback in self._connected_callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                _LOGGER.warning(
                    "%s: Connected callback failed", self.address, exc_info=True
                )

    def register_connected_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a callback to be called when the device connects."""

        def unregister_callback() -> None:
            with suppress(ValueError):
                self._connected_callbacks.remove(callback)

        self._connected_callbacks.append(callback)
        return unregister_callback

    def register_callback(
        self,
        callback: Callable[[list[TuyaBLEDataPoint]], None],
    ) -> Callable[[], None]:
        """Register a callback to be called when the state changes."""

        def unregister_callback() -> None:
            with suppress(ValueError):
                self._callbacks.remove(callback)

        self._callbacks.append(callback)
        return unregister_callback

    def _fire_disconnected_callbacks(self) -> None:
        """Invoke all registered disconnected callbacks, isolating each."""
        for callback in self._disconnected_callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                _LOGGER.warning(
                    "%s: Disconnected callback failed", self.address, exc_info=True
                )

    def register_disconnected_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a callback to be called when device disconnected."""

        def unregister_callback() -> None:
            with suppress(ValueError):
                self._disconnected_callbacks.remove(callback)

        self._disconnected_callbacks.append(callback)
        return unregister_callback

    async def stop(self) -> None:
        """Stop the TuyaBLE and cancel any in-flight background tasks."""
        _LOGGER.debug("%s: Stop", self.address)
        # Set first: in-flight connects check it, so stop() never waits on one.
        self._expected_disconnect = True
        self._connection_cleanup.orphan()
        for task in self._background_tasks():
            if not task.done():
                task.cancel()
        await self._execute_disconnect()
        await self._cleanup_discarded_clients()
        for task in self._background_tasks():
            with suppress(asyncio.CancelledError, Exception):
                await task

    def _background_tasks(self) -> tuple[asyncio.Task[None], ...]:
        """Snapshot the currently tracked background tasks."""
        return tuple(
            task
            for task in (
                self._reconnect_task,
                self._identity_connect_task,
                self._idle_task,
                *self._send_response_tasks,
            )
            if task is not None
        )

    def _disconnected(self, client: BleakClientWithServiceCache) -> None:
        """Handle BLE disconnection: fire callbacks and reconnect."""
        if client in self._discarded_clients:
            # Closed on purpose, see _discard_client. The callback can arrive
            # after a later connection has replaced it, so it must not touch
            # the current client or the paired state.
            self._discarded_clients.discard(client)
            # Only successful cleanup releases its ownership barrier. Proxy
            # callbacks can clear local state before disconnect is acknowledged.
            _LOGGER.debug(
                "%s: Closed a connection that is no longer used",
                self.address,
            )
            return
        # A backend can deliver the callback of a replaced or closed link after
        # a new session started; it must not tear the new session down.
        if self._client is not client:
            return
        was_paired = self._is_paired
        self._is_paired = False
        self._client = None
        self._clean_input()
        self._cancel_pending_responses()
        self._fire_disconnected_callbacks()
        if self._expected_disconnect:
            _LOGGER.debug(
                "%s: Disconnected from device; RSSI: %s",
                self.address,
                self.rssi,
            )
            return
        self._session_key = None
        self._auth_key = None
        if not self.keep_connection:
            _LOGGER.debug("%s: Disconnected; reconnecting on demand", self.address)
            return
        _LOGGER.log(
            logging.WARNING if was_paired else logging.DEBUG,
            "%s: Device unexpectedly disconnected; RSSI: %s",
            self.address,
            self.rssi,
        )
        if was_paired:
            _LOGGER.debug(
                "%s: Scheduling reconnect; RSSI: %s",
                self.address,
                self.rssi,
            )
            self._schedule_reconnect()

    def _link_dropped(self, client: BleakClientWithServiceCache) -> None:
        """Handle a disconnect reported by the backend and close its client.

        On BlueZ, bleak keeps the D-Bus connection of a dropped client open
        until disconnect() is called (bleak issue 2065). BlueZ then still has
        its notification subscription and delivers each later packet once more.
        """
        dropped = self._client is client and not self._expected_disconnect
        self._disconnected(client)
        if dropped:
            self._connection_cleanup.schedule_discard(
                client, _DISCARDED_CLIENT_CLEANUP_TIMEOUT, link_dropped=True
            )

    async def _execute_disconnect(self) -> None:
        """Execute disconnection."""
        self._expected_disconnect = True
        self._cancel_pending_responses()
        if self._connect_lock.locked():
            # Never wait behind an attempt stop() may not cancel. Close a client it
            # already owns behind the gate replacements check; once the attempt
            # sees _expected_disconnect it joins this teardown.
            _LOGGER.debug("%s: Closing the in-flight connection", self.address)
            if self._client is not None:
                self._connection_cleanup.schedule_discard(
                    self._client, _DISCARDED_CLIENT_CLEANUP_TIMEOUT
                )
        else:
            await self._disconnect_current_client()
        async with self._seq_num_lock:
            self._current_seq_num = 1

    async def _disconnect_current_client(self) -> None:
        """Close the adopted client while no connection attempt can replace it."""
        async with self._connect_lock:
            client = self._client
            if client is not None and self._is_fingerbot_touch:
                try:
                    await self._close_fingerbot_touch_client(client)
                finally:
                    self._disconnected(client)
            elif client is not None:
                # Notify listeners now: the backend callback for this client
                # arrives after it is no longer current and is ignored.
                self._disconnected(client)
                if client.is_connected:
                    await client.stop_notify(self._notify_char)
                    await client.disconnect()
                    self._pending_client_cleanup.discard(client)

    @property
    def _is_fingerbot_touch(self) -> bool:
        """Enable Touch reconnect handling for the verified Touch and Simart models."""
        return self.category == "kg" and self.product_id in ("bs3ubslo", "gnpbj0bq")

    async def _close_fingerbot_touch_client(
        self, client: BleakClientWithServiceCache
    ) -> None:
        """Release the client and its notifications even if the caller is cancelled."""
        if not client.is_connected:
            return

        async def disconnect() -> None:
            try:
                # Bleak stops notifications when the connection is closed.
                async with asyncio.timeout(_FINGERBOT_TOUCH_DISCONNECT_TIMEOUT):
                    await client.disconnect()
            except (TimeoutError, *BLE_CONNECTION_EXCEPTIONS):
                _LOGGER.debug(
                    "%s: BLE client cleanup failed", self.address, exc_info=True
                )

        task = asyncio.create_task(disconnect())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise

    async def _recover_session(self, client: BleakClientWithServiceCache) -> None:
        """Release a session whose write failed or whose response never came.

        Only the client that failed is released, so a replacement link is left
        alone. Its packets are never re-sent: they were encrypted for that
        session and the device may already have executed them. The link is
        discarded through the cleanup barrier, so a reconnect cannot start
        until it is closed.
        """
        if self._client is not client:
            return
        self._disconnected(client)
        await self._discard_client(client)

    def _cancel_pending_responses(self) -> None:
        """Fail every awaited response so no sender waits for its full timeout.

        A dropped link, not the device, ends these waits: raising
        TuyaBLEConnectionLostError keeps the failure catchable as the
        TuyaBLEDeviceError that callers already handle, without a message that
        claims the device returned an error code.
        """
        pending = [
            (seq_num, future, self._input_expected_codes.get(seq_num))
            for seq_num, future in self._input_expected_responses.items()
        ]
        self._input_expected_responses.clear()
        self._input_expected_codes.clear()
        for seq_num, future, code in pending:
            if not future.done():
                future.set_exception(TuyaBLEConnectionLostError())
            _LOGGER.debug(
                "%s: Cancelled pending response for packet #%s (%s)",
                self.address,
                seq_num,
                code.name if code is not None else "unknown",
            )

    async def _ensure_connected(self) -> None:
        """Ensure connection to device is established."""
        if self._expected_disconnect:
            return
        if self._connect_lock.locked():
            _LOGGER.debug(
                "%s: Connection already in progress,"
                " waiting for it to complete; RSSI: %s",
                self.address,
                self.rssi,
            )
        if self._is_ready():
            return
        async with self._connect_lock:
            if self._is_ready():
                return
            # Only the handshake owner may initialise its protocol from adverts.
            # A waiter must not overwrite the version negotiated by DEVICE_INFO.
            if self._await_fd50_identity():
                raise TuyaBLEDeviceError(0)
            await self._connect_with_retries()
        self._log_connection_status()

    @property
    def connection_generation(self) -> int:
        """Return how many BLE sessions have been established for this device.

        A replaced connection bumps it, so a command can tell whether the
        session that accepted its setup is still the one sending the
        follow-up write, even when no disconnect callback was delivered.
        """
        return self._connection_generation

    def _is_ready(self) -> bool:
        """Return True if the device is connected and paired."""
        return bool(self._client and self._client.is_connected and self._is_paired)

    async def _try_connect_and_configure(self) -> bool:
        """Try one connection + handshake cycle. Returns True on success."""
        if not await async_wait_for_probe_cleanup(self.address):
            return False
        if not await self._cleanup_discarded_clients():
            return False
        client = await self._try_establish_connection()
        if client is None:
            return False
        self._connection_cleanup.capture_source(client)
        if self._await_fd50_identity():
            # The FD50 advertisement arrived while connecting, still without its
            # identity. Retrying would only repeat the wrong-protocol handshake.
            await self._discard_client(client)
            raise TuyaBLEDeviceError(0)
        self._client = client
        fingerbot_touch = self._is_fingerbot_touch
        if fingerbot_touch:
            self._clean_input()
        configured = False
        try:
            configured = (
                not self._expected_disconnect
                and await self._configure_client()
                and not self._expected_disconnect
                and self._client is client
                and client.is_connected
            )
            if configured:
                self._connection_generation += 1
                self._connection_cleanup.release_source(client)
                self._reconnect_delay = _RECONNECT_INITIAL_DELAY
                self._connection_failure_reported = False
            return configured
        finally:
            if not configured:
                if self._client is None or self._client is client:
                    self._client = None
                    self._is_paired = False
                    self._session_key = None
                    self._auth_key = None
                    self._clean_input()
                    self._cancel_pending_responses()
                await self._discard_client(client)

    async def _configure_client(self) -> bool:
        """Subscribe to notifications and complete the BLE handshake."""
        if not (
            await self._try_start_notifications()
            and await self._try_send_device_info()
            and self._may_pair()
        ):
            return False
        if not self._implicit_session:
            return await self._try_send_pairing()
        # Require a correlated, successful session-key STATUS before any write.
        self._is_paired = await self._try_send_handshake_request(
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS, bytes, "session status"
        )
        return self._is_paired

    async def _connect_with_retries(self) -> None:
        """Bound handshake cycles; each cycle makes one connection attempt."""
        for _ in range(_CONNECT_ATTEMPTS):
            if self._expected_disconnect:
                return
            if await self._try_connect_and_configure():
                return
            if self._pending_client_cleanup:
                break
        if self._expected_disconnect:
            return
        if self._pending_client_cleanup:
            _LOGGER.debug(
                "%s: Deferring connection until cleanup completes", self.address
            )
            if self._reconnect_task is not asyncio.current_task():
                self._schedule_reconnect()
            raise TuyaBLEDeviceError(0)
        if not self._connection_failure_reported:
            self._connection_failure_reported = True
            _LOGGER.warning(
                "%s: Unable to connect after %s connection cycles; RSSI: %s. "
                "Check device power, Bluetooth range and proxy availability; "
                "enable debug logging for retry details",
                self.address,
                _CONNECT_ATTEMPTS,
                self.rssi,
            )
        current_task = asyncio.current_task()
        identity_task = self._identity_connect_task
        if current_task is not self._reconnect_task and (
            identity_task is None or identity_task.done()
        ):
            self._schedule_reconnect()
        raise BleakNotFoundError()

    def _probe_connect_deferred(self) -> bool:
        """Return whether a setup probe is waiting for the connect lock (#343).

        Runtime attempts defer to the probe: the lock queue is FIFO, so a
        probe that queued first already goes first, and an attempt that
        acquires the lock while a probe waits yields it back instead of
        connecting ahead of setup verification.
        """
        if not probe_connect_gate.waiters:
            return False
        _LOGGER.debug(
            "%s: Deferring connection while a setup probe waits for the connect lock",
            self.address,
        )
        return True

    async def _wait_for_probe_connect_turn(self) -> None:
        """Wait without the lock while a setup probe is queued (#343).

        Waiting here (instead of failing the attempt) keeps a deferral from
        consuming a connection cycle or failing the caller's command.
        """
        if not probe_connect_gate.waiters:
            return
        _LOGGER.debug(
            "%s: Waiting for a setup probe to use the connect lock",
            self.address,
        )
        await probe_connect_gate.idle.wait()

    async def _try_establish_connection(
        self,
    ) -> BleakClientWithServiceCache | None:
        """Try to establish a BLE connection. Returns client or None."""
        while True:
            await self._wait_for_probe_connect_turn()
            try:
                async with global_connect_lock:
                    if self._probe_connect_deferred():
                        continue
                    if self._expected_disconnect or self._connection_cleanup.blocked():
                        return None
                    _LOGGER.debug("%s: Connecting; RSSI: %s", self.address, self.rssi)
                    # One attempt per lock hold: reconnect cycles retry with
                    # backoff outside the lock, and a waiting setup probe must
                    # not sit behind internal connector retries (#343). The
                    # one-shot client also caps the connector's separate
                    # transient-error budget at a single real connect().
                    client = await establish_connection(
                        _OneShotConnectClient,
                        self._ble_device,
                        self.address,
                        self._link_dropped,
                        use_services_cache=True,
                        ble_device_callback=lambda: self._ble_device,
                        max_attempts=1,
                    )
            except BleakNotFoundError:
                _LOGGER.debug(
                    "%s: device not found, not in range, or poor RSSI: %s",
                    self.address,
                    self.rssi,
                    exc_info=True,
                )
                return None
            except BLEAK_EXCEPTIONS:
                _LOGGER.debug("%s: communication failed", self.address, exc_info=True)
                return None
            except BLE_CONNECTION_EXCEPTIONS:
                _LOGGER.debug("%s: unexpected error", self.address, exc_info=True)
                return None
            break

        if client and client.is_connected:
            _LOGGER.debug("%s: Connected; RSSI: %s", self.address, self.rssi)
            return client
        return None

    def _await_fd50_identity(self) -> bool:
        """Wait when a stored FD50 advertisement cannot choose a safe handshake.

        Reject beacons, unsupported versions and malformed FD50 identities.
        """
        if self._advertisement_provider is not None and (
            latest := self._advertisement_provider()
        ):
            self._ble_device, self._advertisement_data = latest
        if not self._advertisement_data:
            return False
        # Runtime setup starts without an advertisement. Decode classic records
        # too, so its first handshake uses the same version as the setup probe.
        identity_decoded = self._decode_advertisement_data()
        if (
            SERVICE_UUID_V4 not in self._advertisement_data.service_data
            or identity_decoded
        ):
            return False
        if not self._awaiting_fd50_identity:
            _LOGGER.debug(
                "%s: Waiting for a supported FD50 identity before connecting",
                self.address,
            )
        self._awaiting_fd50_identity = True
        return True

    async def _discard_client(self, client: BleakClientWithServiceCache) -> None:
        """Close a connection that will not be used, without treating it as a drop."""
        await self._connection_cleanup.async_discard(
            client, _DISCARDED_CLIENT_CLEANUP_TIMEOUT
        )

    async def _cleanup_discarded_clients(self) -> bool:
        """Resolve unused ownership before any replacement can connect."""
        return await self._connection_cleanup.async_cleanup(
            self._client, _DISCARDED_CLIENT_CLEANUP_TIMEOUT
        )

    def _start_identity_connect(self) -> None:
        """Connect in the background once the awaited FD50 identity is known."""
        if self._expected_disconnect:
            return
        pending = self._identity_connect_task
        if pending is not None and not pending.done():
            return
        self._identity_connect_task = self._spawn_background_task(
            self._connect_after_identity(), "FD50 identity connect task"
        )

    async def _connect_after_identity(self) -> None:
        """Retry the identity connection without resetting a concurrent session's SN.

        Firmware drops the link if sequence numbers do not increase.
        """
        delay = _RECONNECT_INITIAL_DELAY
        while not self._expected_disconnect:
            try:
                await self._ensure_connected()
                return
            except BLE_CONNECTION_EXCEPTIONS:
                _LOGGER.debug(
                    "%s: Connecting after the FD50 identity arrived failed",
                    self.address,
                    exc_info=True,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RECONNECT_MAX_DELAY)

    async def _try_start_notifications(self) -> bool:
        """Start GATT notifications. Returns True on success."""
        client = self._client
        if client is None or not client.is_connected:
            return False

        last_notification: bytes | None = None
        last_notification_at = 0.0
        fingerbot_touch = self._is_fingerbot_touch

        def handle_notification(sender: Any, data: bytearray) -> None:
            nonlocal last_notification, last_notification_at
            # A backend can still deliver notifications queued by a previous client.
            if self._client is not client or self._expected_disconnect:
                return
            if not fingerbot_touch:
                self._safe_notification_handler(sender, data)
                return
            now = time.monotonic()
            notification = bytes(data)
            # A packet 0 outside reassembly may be a complete message that needs an ACK.
            if (
                data
                and (data[0] != 0 or self._input_expected_packet_num > 0)
                and notification == last_notification
                and now - last_notification_at <= INPUT_REASSEMBLY_TIMEOUT
            ):
                return
            last_notification = notification
            last_notification_at = now
            self._safe_notification_handler(sender, data)

        try:
            self._select_characteristics(client)
            await self._start_notify(client, handle_notification)
            await self._configure_packet_size(client)
            return True
        except BLE_CONNECTION_EXCEPTIONS as err:
            self._client = None
            _LOGGER.debug(
                "%s: starting notifications failed, retrying: %s",
                self.address,
                err,
                exc_info=True,
            )
            return False

    def _log_connection_status(self) -> None:
        """Log final connection status after setup."""
        if not self._client:
            _LOGGER.error("%s: No client device", self.address)
            return
        if not self._client.is_connected:
            _LOGGER.error("%s: Not connected", self.address)
            return
        if self._is_paired:
            self._awaiting_fd50_identity = False
            _LOGGER.debug("%s: Successfully connected", self.address)
            self._note_activity()
            self._fire_connected_callbacks()
        else:
            _LOGGER.error("%s: Connected but not paired", self.address)

    async def _reconnect(self) -> None:
        """Attempt reconnection with exponential backoff, retrying on BLE errors."""
        _LOGGER.debug("%s: Reconnect, ensuring connection", self.address)
        try:
            if self._expected_disconnect or self._is_ready():
                return
            if self._pending_client_cleanup:
                await asyncio.sleep(BLEAK_BACKOFF_TIME)
                if self._expected_disconnect or self._is_ready():
                    return
            async with self._seq_num_lock:
                if not self._connect_lock.locked() and not self._is_ready():
                    self._current_seq_num = 1
            await self._ensure_connected()
            if self._expected_disconnect:
                return
            _LOGGER.debug("%s: Reconnect, connection ensured", self.address)
        except BLE_CONNECTION_EXCEPTIONS:
            # Includes TuyaBLEError, e.g. no session key or no device info: the
            # device stays unreachable until those are resolved, so keep retrying
            # rather than leaving it permanently disconnected.
            _LOGGER.debug(
                "%s: Reconnect failed, retrying",
                self.address,
                exc_info=True,
            )
            generation = self._connection_generation
            await asyncio.sleep(self._reconnect_delay)
            if generation == self._connection_generation:
                self._reconnect_delay = min(
                    self._reconnect_delay * 2, _RECONNECT_MAX_DELAY
                )
            if self._expected_disconnect:
                return
            _LOGGER.debug("%s: Reconnecting again", self.address)
            self._schedule_reconnect()
