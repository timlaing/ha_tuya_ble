"""Bounded, isolated authenticated BLE status read for cloud identity matching."""
# pylint: disable=too-many-lines

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import copy
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
import logging
from typing import Any, cast

from bleak.backends.client import BaseBleakClient
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak_retry_connector import (
    BleakAbortedError,
    BleakClientWithServiceCache,
    BleakConnectionError,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)

from .advertisement import (
    TuyaBLEAdvertisementInfo,
    TuyaBLEClassicRecord,
    decode_classic_record,
    decode_fd50_identity_record,
    decode_tuya_ble_advertisement,
)
from .base import TuyaBLEDevice, global_connect_lock, probe_connect_gate
from .connection_cleanup import set_probe_cleanup_waiter
from .const import (
    SUPPORTED_PROTOCOL_VERSIONS,
    ConnectionProfile,
    SecurityMode,
    TuyaBLECode,
)
from .datapoints import TuyaBLEDataPoint
from .exceptions import TuyaBLEDataFormatError, TuyaBLEDeviceError
from .manager import TuyaBLEDeviceCredentials
from .security import is_valid_sec_key, security_modes

_LOGGER = logging.getLogger(__name__)
PROBE_TIMEOUT = 12
PROBE_CLEANUP_TIMEOUT = 5
# Bounded classic handshake variants, most likely first: the protocol's own
# marker, then the Tuya app's marker-0x20 frame with and without its two-byte
# receive capacity. Each variant uses one connection, so a silent device is
# never asked to try every profile and its wrong-key counter stays bounded.
CLASSIC_CONNECTION_PROFILES: tuple[ConnectionProfile | None, ...] = (
    None,
    ConnectionProfile.V2_APP,
    ConnectionProfile.V2_20,
)
# Bounded classic fallback for firmware whose FD50 advertisement announces
# Security V2 as switched on but only answers the classic login. Tried only
# when at least one V2 DEVICE_INFO request was written and no V2 profile
# answered it; an encrypted DEVICE_INFO reply on V2 proves that key was
# accepted and rules out this fallback. The two shapes are the app-style
# 00f3 frame used by classic FD50 locks and the default v4 frame.
CLASSIC_FALLBACK_PROFILES: tuple[ConnectionProfile, ...] = (
    ConnectionProfile.V2_APP,
    ConnectionProfile.V4_20,
)
_ProbeCleanup = tuple[asyncio.Task[None], BleakClientWithServiceCache | None]
_pending_probe_cleanup: dict[str, _ProbeCleanup] = {}


@dataclass
class _ProbeEvidence:
    """Factual send and receive evidence collected during one probe."""

    device_info_sent: bool = False
    device_info_answered: bool = False


def _consume_cleanup_result(address: str, task: asyncio.Task[None]) -> None:
    """Observe a late cleanup failure without logging transport exceptions."""
    if not task.cancelled():
        task.exception()
    pending = _pending_probe_cleanup.get(address)
    if (
        pending is not None
        and pending[0] is task
        and _cleanup_finished(pending)
        and not (
            isinstance(pending[1], _ProbeClient)
            and pending[1].needs_transport_confirmation
        )
    ):
        _pending_probe_cleanup.pop(address, None)


def _cleanup_finished(pending: _ProbeCleanup) -> bool:
    """Require completed cleanup and a closed link before another probe connects."""
    task, client = pending
    return task.done() and (client is None or not client.is_connected)


async def _async_confirm_cleanup(pending: _ProbeCleanup) -> bool:
    """Use current transport state when retained native backend flags may be stale."""
    task, client = pending
    if not task.done():
        return False
    if isinstance(client, _ProbeClient):
        await client.refresh_transport_state()
    return _cleanup_finished(pending)


async def _async_disconnect_retained_client(
    client: BleakClientWithServiceCache,
) -> None:
    """Give a failed backend disconnect one bounded recovery attempt."""
    async with asyncio.timeout(PROBE_CLEANUP_TIMEOUT):
        if isinstance(client, _ProbeClient) and client.needs_transport_confirmation:
            await client.disconnect_retained_links()
        elif client.is_connected:
            await client.disconnect()


async def _async_wait_for_previous_cleanup(address: str) -> bool:
    """Bound the wait for old cleanup without overlapping a new BLE connection."""
    pending = _pending_probe_cleanup.get(address)
    if pending is None:
        return True
    if await _async_confirm_cleanup(pending):
        if _pending_probe_cleanup.get(address) is pending:
            _pending_probe_cleanup.pop(address, None)
        return True
    task, client = pending
    if task.done() and client is not None:
        _LOGGER.debug("Retrying previous BLE probe disconnect")
        recovery = asyncio.create_task(_async_disconnect_retained_client(client))
        pending = (recovery, client)
        _pending_probe_cleanup[address] = pending
        recovery.add_done_callback(partial(_consume_cleanup_result, address))
    # Waiting for task completion does not confuse a cancelled cleanup task
    # with cancellation of this new probe, and does not cancel old cleanup.
    await asyncio.wait((pending[0],), timeout=PROBE_CLEANUP_TIMEOUT)
    if not await _async_confirm_cleanup(pending):
        return False
    if _pending_probe_cleanup.get(address) is pending:
        _pending_probe_cleanup.pop(address, None)
    return True


class ProbeStage(StrEnum):
    """How far a failed probe got, in handshake order."""

    INELIGIBLE = "ineligible"
    CREDENTIALS = "credentials"
    CONNECT = "connect"
    NOTIFY = "notify"
    DEVICE_INFO = "device_info"
    MISSING_SEC_KEY = "missing_sec_key"
    UNBOUND = "unbound"
    UNSUPPORTED = "unsupported"
    PAIR = "pair"
    PAIR_REJECTED = "pair_rejected"
    STATUS = "status"
    DATAPOINTS = "datapoints"


class ProbeOutcome(StrEnum):
    """Result of an authenticated status read (not a cloud-device guess)."""

    MATCHED = "matched"
    REJECTED = "rejected"
    INCONCLUSIVE = "inconclusive"
    RETRYABLE = "retryable"


class _ProbeClient(BleakClientWithServiceCache):
    """Capture ownership before connect starts and allow one connect call per probe."""

    def __init__(
        self,
        *args: Any,
        capture_client: Callable[[BleakClientWithServiceCache], None],
        **kwargs: Any,
    ) -> None:
        """Register the client before any backend can partially establish its link."""
        self._probe_backends: list[BaseBleakClient] = []
        self._probe_transport_state: dict[int, bool] = {}
        self._probe_native_released: set[int] = set()
        self._probe_proxy_released: set[int] = set()
        self._probe_proxy_sessions: dict[int, tuple[Any, Any]] = {}
        super().__init__(*args, **kwargs)
        self._probe_connect_started = False
        capture_client(self)

    def __setattr__(self, name: str, value: Any) -> None:
        """Retain concrete backends even when a wrapper drops its backend reference."""
        # Home Assistant selects its backend during connect() and clears this
        # reference on failure. Capture it before that failure can hide a link.
        if name == "_backend" and value is not None:
            self._probe_backends.append(value)
            if self._is_proxy_backend(value):
                self._capture_proxy_session(value)
        super().__setattr__(name, value)

    def _capture_proxy_session(self, backend: BaseBleakClient) -> None:
        """Bind ownership to the API session before the proxy's connect request."""
        api_client = getattr(backend, "_client", None)
        session = getattr(api_client, "_connection", None)
        wait_for_slot = getattr(backend, "_wait_for_free_connection_slot", None)
        if api_client is None or session is None or not callable(wait_for_slot):
            return
        self._probe_proxy_sessions[id(backend)] = (api_client, session)
        first_wait = True

        async def guarded_wait_for_slot(slot_timeout: float) -> None:
            """Reject replacement after the first slot wait, before BLE connect I/O."""
            nonlocal first_wait
            connect_gate = first_wait
            first_wait = False
            await wait_for_slot(slot_timeout)
            if connect_gate and (
                getattr(backend, "_client", None) is not api_client
                or getattr(api_client, "_connection", None) is not session
            ):
                raise ConnectionError("Proxy API session changed before connect")

        # This is a per-backend guard, not a shared API-client monkeypatch.
        # pylint: disable-next=protected-access
        cast(Any, backend)._wait_for_free_connection_slot = guarded_wait_for_slot

    @property
    def is_connected(self) -> bool:
        """Report retained physical links rather than a wrapper's dropped reference."""
        return any(
            self._probe_transport_state.get(id(backend), backend.is_connected)
            or (
                self._probe_connect_started
                and self._is_bluez_backend(backend)
                and id(backend) not in self._probe_native_released
            )
            or (
                self._probe_connect_started
                and self._is_proxy_backend(backend)
                and id(backend) not in self._probe_proxy_released
            )
            for backend in self._probe_backends
        )

    @property
    def needs_transport_confirmation(self) -> bool:
        """Identify transports whose local flags do not confirm physical closure."""
        return any(
            self._is_bluez_backend(backend) or self._is_proxy_backend(backend)
            for backend in self._probe_backends
        )

    @staticmethod
    def _is_bluez_backend(backend: BaseBleakClient) -> bool:
        """Detect the supported native backend without importing Linux-only modules."""
        return any(
            base.__module__ == "bleak.backends.bluezdbus.client"
            for base in type(backend).__mro__
        )

    @staticmethod
    def _is_proxy_backend(backend: BaseBleakClient) -> bool:
        """Identify ESPHome clients that clear local state on cancelled disconnect."""
        return any(
            base.__module__ == "bleak_esphome.backend.client"
            for base in type(backend).__mro__
        )

    async def refresh_transport_state(self) -> None:
        """Confirm native state and terminated proxy sessions independently."""
        for backend in self._probe_backends:
            if self._is_bluez_backend(backend):
                self._probe_transport_state[
                    id(backend)
                ] = await self._async_bluez_connected(backend)
            elif self._is_proxy_backend(backend) and self._proxy_session_ended(backend):
                # ESPHome releases a subscriber's BLE links when its API session
                # ends. A replaced session cannot acknowledge the old disconnect.
                self._probe_proxy_released.add(id(backend))
                self._probe_transport_state[id(backend)] = False

    def _proxy_session_ended(self, backend: BaseBleakClient) -> bool:
        """Require a captured CLOSED session that is no longer the client's owner."""
        captured = self._probe_proxy_sessions.get(id(backend))
        if captured is None:
            return False
        api_client, session = captured
        state = getattr(session, "connection_state", None)
        return (
            not backend.is_connected
            and getattr(state, "name", None) == "CLOSED"
            and getattr(api_client, "_connection", session) is not session
        )

    async def disconnect_retained_links(self) -> None:
        """Recover native links through a live manager instead of a dead session bus."""
        await self.refresh_transport_state()
        for backend in self._probe_backends:
            if self._is_bluez_backend(backend):
                await self._async_release_bluez_backend(backend)
            elif self._is_proxy_backend(backend):
                if id(
                    backend
                ) not in self._probe_proxy_released or self._probe_transport_state.get(
                    id(backend), backend.is_connected
                ):
                    # ESPHome disconnect always awaits the proxy's address-specific
                    # disconnected response, even after its local flag was cleared.
                    await backend.disconnect()
                    self._probe_proxy_released.add(id(backend))
            elif backend.is_connected:
                await backend.disconnect()
        await self.refresh_transport_state()

    async def _async_release_bluez_backend(self, backend: BaseBleakClient) -> None:
        """Cancel native requests, confirm transport closure, and finish teardown."""
        if (
            id(backend) in self._probe_native_released
            and not self._probe_transport_state[id(backend)]
        ):
            return
        await self._async_disconnect_bluez_backend(backend)
        self._probe_transport_state[id(backend)] = await self._async_bluez_connected(
            backend
        )
        if not self._probe_transport_state[id(backend)]:
            await self._async_teardown_bluez_backend(backend)
            self._probe_native_released.add(id(backend))

    @staticmethod
    async def _async_disconnect_bluez_backend(backend: BaseBleakClient) -> None:
        """Require acknowledged cancellation even when Connect is still pending."""
        path = getattr(backend, "_device_path", None)
        if not isinstance(path, str):
            await backend.disconnect()
            return
        # The connector's disconnect_devices suppresses D-Bus failures, so it
        # cannot prove pending Connect cancellation. Check the exact-path reply.
        # pylint: disable=import-outside-toplevel
        from bleak.backends.bluezdbus import defs
        from bleak.backends.bluezdbus.manager import get_global_bluez_manager
        from bleak.backends.bluezdbus.utils import assert_reply
        from bleak.exc import BleakDBusError
        from dbus_fast import ErrorType, Message
        # pylint: enable=import-outside-toplevel

        manager = await get_global_bluez_manager()
        bus = manager._bus  # pylint: disable=protected-access
        if bus is None:
            raise ConnectionError("BlueZ recovery bus unavailable")
        reply = await bus.call(
            Message(
                destination=defs.BLUEZ_SERVICE,
                interface=defs.DEVICE_INTERFACE,
                path=path,
                member="Disconnect",
            )
        )
        try:
            assert_reply(reply)
        except BleakDBusError as err:
            if err.dbus_error != ErrorType.UNKNOWN_OBJECT.value:
                raise

    @staticmethod
    async def _async_teardown_bluez_backend(backend: BaseBleakClient) -> None:
        """Release session resources after current transport state confirms closure."""
        monitor = getattr(backend, "_disconnect_monitor_event", None)
        if monitor is not None:
            monitor.set()
            cast(Any, backend)._disconnect_monitor_event = None  # pylint: disable=protected-access
        if not backend.is_connected:
            await backend.disconnect()
            return
        # A removed watcher can leave is_connected stale, making disconnect()
        # reuse a dead bus. Complete the native resource teardown in that case.
        cleanup = cast(Any, backend)._cleanup_all  # pylint: disable=protected-access
        cleanup()
        bus = getattr(backend, "_bus", None)
        if bus is not None:
            bus.disconnect()
            await bus.wait_for_disconnect()
            cast(Any, backend)._bus = None  # pylint: disable=protected-access

    @staticmethod
    async def _async_bluez_connected(backend: BaseBleakClient) -> bool:
        """Treat an unavailable current BlueZ state as an unconfirmed active link."""
        path = getattr(backend, "_device_path", None)
        if not isinstance(path, str):
            return backend.is_connected
        try:
            # pylint: disable-next=import-outside-toplevel
            from bleak.backends.bluezdbus.manager import get_global_bluez_manager

            async with asyncio.timeout(PROBE_CLEANUP_TIMEOUT):
                manager = await get_global_bluez_manager()
                return bool(manager.is_connected(path))
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.debug("Current BlueZ connection state is unavailable")
            return True

    async def disconnect(self) -> None:
        """Release the normal client and any backend abandoned during failed setup."""
        active_backend = getattr(self, "_backend", None)
        await super().disconnect()
        if active_backend is not None and self._is_proxy_backend(active_backend):
            self._probe_proxy_released.add(id(active_backend))
        for backend in self._probe_backends:
            if backend.is_connected or (
                self._is_proxy_backend(backend)
                and id(backend) not in self._probe_proxy_released
            ):
                await backend.disconnect()
                if self._is_proxy_backend(backend):
                    self._probe_proxy_released.add(id(backend))

    async def connect(self, **kwargs: Any) -> None:
        """Leave retries to the probe loop so each one follows confirmed cleanup."""
        if self._probe_connect_started:
            raise ConnectionError("Probe connection attempt already consumed")
        self._probe_connect_started = True
        await super().connect(**kwargs)


class _ProbeDevice(TuyaBLEDevice):
    """Never reconnect or send unsolicited protocol replies during a probe."""

    def __init__(self, ble_device: BLEDevice, advertisement: AdvertisementData) -> None:
        """Create an isolated device with no accepted authentication or status."""
        super().__init__(None, ble_device, advertisement)  # type: ignore[arg-type]
        self.status_accepted = False
        self.status_refused = False
        self._status_result: asyncio.Future[None] | None = None
        self.pair_rejected = False
        self._awaiting_pair = False
        self._connection_lost = False
        self._owned_client: BleakClientWithServiceCache | None = None
        # The last handshake stage reached, logged with the probe outcome.
        self.stage = ProbeStage.CONNECT
        # Completed writes and encrypted replies, tracked independently of
        # the stage and of cleanup replacing the probe outcome.
        self.device_info_sent = False
        self.device_info_answered = False
        self._sending_device_info = False

    def _capture_client(self, client: BleakClientWithServiceCache) -> None:
        """Keep a constructor-created client even if connect never returns it."""
        if self._owned_client is not None:
            raise ConnectionError("Probe already owns a connection client")
        self._owned_client = client

    @property
    def cleanup_client(self) -> BleakClientWithServiceCache | None:
        """Return the owned connection, including links with incomplete discovery."""
        return self._owned_client or self._client

    def _handle_command_or_response(
        self, seq_num: int, response_to: int, code: TuyaBLECode, data: bytes
    ) -> None:
        """Track a PAIR rejection and a DPS-coded acknowledgement of STATUS."""
        if (
            self._awaiting_pair
            and code == TuyaBLECode.FUN_SENDER_PAIR
            and response_to in self._input_expected_responses
        ):
            self.pair_rejected = len(data) == 1 and data[0] not in (0, 2)
        elif (
            self._protocol_version != 4
            and code == TuyaBLECode.FUN_SENDER_DPS
            and self._input_expected_codes.get(response_to)
            == TuyaBLECode.FUN_SENDER_DEVICE_STATUS
        ):
            # Some classic firmware acknowledges the status request with a DPS
            # packet instead of FUN_SENDER_DEVICE_STATUS (#310). Only a packet
            # correlated to that outstanding request is accepted; the expected
            # datapoint afterwards still proves the credentials.
            self.status_accepted = True
            _LOGGER.debug(
                "%s: Device acknowledged the status request with %s",
                self.address,
                code.name,
            )
        super()._handle_command_or_response(seq_num, response_to, code, data)

    def _decrypt_input(self) -> bytes:
        """Require login-key device info, then session-key auth and status."""
        login_flag, session_flag = self._security_flags()
        required_flag = session_flag if self._session_key is not None else login_flag
        if not self._input_buffer or self._input_buffer[0] != required_flag:
            self._log_unexpected_flag(required_flag)
            raise TuyaBLEDataFormatError()
        return super()._decrypt_input()

    def _handle_device_status_response(self, data: bytes) -> int:
        """Record whether the authenticated status request was accepted."""
        result = super()._handle_device_status_response(data)
        self.status_accepted = result == 0
        if result != 0:
            self.status_refused = True
        if (
            result != 0
            and self._protocol_version == 4
            and self._status_result is not None
            and not self._status_result.done()
        ):
            self._status_result.set_exception(TuyaBLEDeviceError(result))
        return result

    async def _send_response(
        self, code: TuyaBLECode, data: bytes, response_to: int
    ) -> None:
        """The probe does not emit time/DP acknowledgements or other packets."""

    def _schedule_reconnect(self) -> None:
        """Do not reconnect outside the bounded probe."""

    def _disconnected(self, client: object) -> None:
        """Do not spawn background tasks after an unexpected disconnect."""
        self._connection_lost = True
        self._is_paired = False
        self._client = None
        self._cancel_pending_responses()

    @property
    def connection_lost(self) -> bool:
        """Detect a dropped connection even before its callback is delivered."""
        return self._connection_lost or (
            self._client is not None and not self._client.is_connected
        )

    async def close_probe(self) -> None:
        """Disconnect even when stopping notifications fails."""
        client = self.cleanup_client
        try:
            await self.stop()
        finally:
            # Cancellation during stop_notify must not start an unbounded
            # disconnect. Native recovery also checks links hidden by stale flags,
            # including on the final attempt when there will be no later probe.
            if client is not None:
                await _async_disconnect_retained_client(client)

    def prepare(self, credentials: TuyaBLEDeviceCredentials, uuid: str) -> None:
        """Load an ephemeral pairing identity and validate the frame before I/O."""
        self.initialize_with_credentials(replace(credentials, uuid=uuid))
        self._build_pairing_request()

    @property
    def paired_for_probe(self) -> bool:
        """Only accept reports after the device confirms its session."""
        return self.status_accepted if self._implicit_session else self._is_paired

    async def _probe_pair(self) -> ProbeOutcome | None:
        """Continue to STATUS unless an explicit PAIR was required and failed."""
        if self._implicit_session:
            return None
        self.stage = ProbeStage.PAIR
        self._awaiting_pair = True
        try:
            if not await self._send_packet_while_connected(
                TuyaBLECode.FUN_SENDER_PAIR, self._build_pairing_request(), 0, True
            ):
                return ProbeOutcome.RETRYABLE
            if self._is_paired:
                return None
        except TuyaBLEDeviceError:
            pass  # Only an explicit refusal is conclusive.
        finally:
            self._awaiting_pair = False
        if self.pair_rejected:
            self.stage = ProbeStage.PAIR_REJECTED
            return ProbeOutcome.REJECTED
        return ProbeOutcome.INCONCLUSIVE

    async def _try_establish_connection(self) -> BleakClientWithServiceCache | None:
        """Connect without the regular retry logger exposing exception details.

        While waiting for the global connect lock, count as a probe waiter
        so runtime reconnects defer to this probe instead of queueing ahead
        of it (#343).
        """
        probe_connect_gate.probe_waiting()
        try:
            async with global_connect_lock:
                client = await establish_connection(
                    _ProbeClient,
                    self._ble_device,
                    self.address,
                    self._disconnected,
                    use_services_cache=True,
                    ble_device_callback=lambda: self._ble_device,
                    max_attempts=1,
                    capture_client=self._capture_client,
                )
        finally:
            probe_connect_gate.probe_done()
        return client if client and client.is_connected else None

    def _handle_device_info_response(self, data: bytes) -> None:
        """Record a valid encrypted DEVICE_INFO reply as answer evidence."""
        super()._handle_device_info_response(data)
        self.device_info_answered = True

    async def _send_packet_while_connected(
        self, code: TuyaBLECode, data: bytes, response_to: int, wait_for_response: bool
    ) -> bool:
        """Refuse every command except device-info, pair and status."""
        if code not in {
            TuyaBLECode.FUN_SENDER_DEVICE_INFO,
            TuyaBLECode.FUN_SENDER_PAIR,
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS,
        }:
            raise TuyaBLEDeviceError(0)
        self._sending_device_info = code == TuyaBLECode.FUN_SENDER_DEVICE_INFO
        try:
            return await super()._send_packet_while_connected(
                code, data, response_to, wait_for_response
            )
        finally:
            self._sending_device_info = False

    async def _int_send_packet_while_connected(self, packets: list[bytes]) -> None:
        """Write without normal resend/error logging of transport exceptions."""
        client = self._client
        if client is None or not client.is_connected:
            raise TuyaBLEDeviceError(0)
        for packet in packets:
            await client.write_gatt_char(self._write_char, packet, False)
        if self._sending_device_info:
            self.device_info_sent = True

    # Explicit early returns keep every unsafe stage from advancing to PAIR.
    # pylint: disable=too-many-return-statements
    async def authenticated_read(
        self, received: asyncio.Future[None], enable_status: Callable[[], None]
    ) -> ProbeOutcome:
        """Read device info, pair when required and confirm the reported state."""
        self._status_result = received
        client = await self._try_establish_connection()
        if client is None:
            return ProbeOutcome.INCONCLUSIVE
        self._client = client
        self.stage = ProbeStage.NOTIFY
        self._select_characteristics(client)
        await self._start_notify(client, self._safe_notification_handler)
        await self._configure_packet_size(client)
        self.stage = ProbeStage.DEVICE_INFO
        request = self._build_device_info_request()
        if not await self._send_packet_while_connected(
            TuyaBLECode.FUN_SENDER_DEVICE_INFO, request, 0, True
        ):
            return ProbeOutcome.RETRYABLE
        if self._session_key is None:
            return ProbeOutcome.INCONCLUSIVE
        if not self._device_info_bound:
            self.stage = ProbeStage.UNBOUND
            return ProbeOutcome.INCONCLUSIVE
        if self._protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
            self.stage = ProbeStage.UNSUPPORTED
            return ProbeOutcome.INCONCLUSIVE
        if (outcome := await self._probe_pair()) is not None:
            return outcome
        enable_status()
        self.stage = ProbeStage.STATUS
        wait = self._implicit_session or self._protocol_version != 4
        if not await self._send_packet_while_connected(
            TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"", 0, wait
        ):
            return ProbeOutcome.RETRYABLE
        if wait and not self.status_accepted:
            return ProbeOutcome.INCONCLUSIVE
        self.stage = ProbeStage.DATAPOINTS
        await received
        if self.status_refused:
            return ProbeOutcome.INCONCLUSIVE
        return ProbeOutcome.MATCHED

    # pylint: enable=too-many-return-statements


async def _async_close_probe(
    device: _ProbeDevice, outcome: ProbeOutcome
) -> ProbeOutcome:
    """Bound cleanup while retaining an unclosed client as a connection barrier."""
    # stop() clears _client before awaiting the backend's disconnect, so keep
    # the actual client until both cleanup and link closure are confirmed.
    previous_client = device.cleanup_client
    cleanup_task = asyncio.create_task(device.close_probe())
    pending = (cleanup_task, previous_client)
    _pending_probe_cleanup[device.address] = pending
    cleanup_task.add_done_callback(partial(_consume_cleanup_result, device.address))
    try:
        await asyncio.wait_for(asyncio.shield(cleanup_task), PROBE_CLEANUP_TIMEOUT)
    except asyncio.CancelledError:
        cleanup_task.cancel()
        raise
    except TimeoutError:
        cleanup_task.cancel()
        _LOGGER.debug("BLE probe disconnect timed out")
        return ProbeOutcome.RETRYABLE
    except Exception:  # pylint: disable=broad-exception-caught
        cleanup_task.cancel()
        _LOGGER.debug("BLE probe disconnect failed")
        if outcome == ProbeOutcome.RETRYABLE:
            return outcome
        return ProbeOutcome.INCONCLUSIVE
    if await _async_confirm_cleanup(pending):
        if _pending_probe_cleanup.get(device.address) is pending:
            _pending_probe_cleanup.pop(device.address, None)
        return outcome
    return ProbeOutcome.RETRYABLE


async def async_probe_authenticated_status(
    ble_device: BLEDevice,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    pairing_uuid: str,
    expected_dp_ids: frozenset[int],
    stages: list[ProbeStage] | None = None,
    *,
    forced_security_mode: SecurityMode | None = None,
    evidence: _ProbeEvidence | None = None,
) -> ProbeOutcome:
    """Match only after encrypted device-info, session confirmation and expected DPs.

    Timeouts and silent disconnects are retryable with a fresh connection
    and ephemeral credentials. Append the failed stage to ``stages`` when given,
    and record completed writes and encrypted replies on ``evidence`` when given.
    ``forced_security_mode`` is the descriptor's login channel for classic
    products whose firmware uses the SecKey login on the classic transport.
    """
    if forced_security_mode is SecurityMode.V2:
        if credentials.sec_key is None or not is_valid_sec_key(credentials.sec_key):
            # Without a usable sec_key the forced login cannot be built:
            # probing would fall back to the classic login this firmware
            # rejects, spending a wrong-key attempt on a doomed connection.
            if stages is not None:
                stages.append(ProbeStage.MISSING_SEC_KEY)
            return ProbeOutcome.INCONCLUSIVE
        if credentials.security_mode is not SecurityMode.V2:
            # Carry the forced login on a copy; the caller's record is intact.
            forced = copy.copy(credentials)
            forced.security_mode = SecurityMode.V2
            credentials = forced
    outcome, stage = await _async_probe(
        ble_device,
        advertisement,
        credentials,
        pairing_uuid,
        expected_dp_ids,
        evidence=evidence,
    )
    if stages is not None and outcome != ProbeOutcome.MATCHED:
        stages.append(_explain_stage(stage, advertisement, credentials))
    return outcome


def _explain_stage(
    stage: ProbeStage,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
) -> ProbeStage:
    """Blame a missing sec_key when a Security V2 device never answered.

    The classic login is still attempted, because the Security V2 flag is not
    proven for every firmware, but its silent failure is then explained. A
    classic product whose descriptor forces the SecKey login needs the key
    even though its advertisement cannot announce Security V2.
    """
    if stage not in (ProbeStage.CREDENTIALS, ProbeStage.DEVICE_INFO):
        return stage
    if credentials.security_mode is SecurityMode.V2 and credentials.sec_key is None:
        return ProbeStage.MISSING_SEC_KEY
    if (
        credentials.sec_key is None
        and (info := decode_tuya_ble_advertisement(advertisement)) is not None
        and info.security_v2
    ):
        return ProbeStage.MISSING_SEC_KEY
    return stage


async def _async_probe(
    ble_device: BLEDevice,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    pairing_uuid: str,
    expected_dp_ids: frozenset[int],
    evidence: _ProbeEvidence | None = None,
) -> tuple[ProbeOutcome, ProbeStage]:
    """Run one probe and return its outcome with the stage it reached."""
    probe_credentials = _probe_credentials(advertisement, credentials, expected_dp_ids)
    if probe_credentials is None:
        return ProbeOutcome.INCONCLUSIVE, ProbeStage.INELIGIBLE

    device = _ProbeDevice(ble_device, advertisement)
    try:
        # This is a detached copy. Never mutate the SDK's cached cloud record.
        device.prepare(probe_credentials, pairing_uuid)
    except TuyaBLEDeviceError, ValueError:
        return ProbeOutcome.INCONCLUSIVE, ProbeStage.CREDENTIALS

    if not await _async_wait_for_previous_cleanup(ble_device.address):
        _LOGGER.debug("Previous BLE probe cleanup has not confirmed disconnection")
        return ProbeOutcome.RETRYABLE, ProbeStage.CONNECT

    received = asyncio.get_running_loop().create_future()
    status_requested = False

    def on_datapoints(updates: list[TuyaBLEDataPoint]) -> None:
        """Accept expected datapoints only after authenticated status is requested."""
        if (
            status_requested
            and device.paired_for_probe
            and not received.done()
            and any(dp.dp_id in expected_dp_ids for dp in updates)
        ):
            received.set_result(None)

    def enable_status() -> None:
        """Allow subsequent authenticated datapoints to confirm the candidate."""
        nonlocal status_requested
        status_requested = True

    unregister = device.register_callback(on_datapoints)
    outcome = ProbeOutcome.INCONCLUSIVE
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            outcome = await device.authenticated_read(received, enable_status)
    except (
        TimeoutError,
        ConnectionError,
        BleakAbortedError,
        BleakConnectionError,
        BleakOutOfConnectionSlotsError,
    ):
        outcome = ProbeOutcome.RETRYABLE
        _LOGGER.debug("Authenticated BLE probe timed out or disconnected")
    except Exception as err:  # pylint: disable=broad-exception-caught
        # BLE and SDK exception text may contain secrets. Never log it.
        if isinstance(err.__cause__, TimeoutError):
            outcome = ProbeOutcome.RETRYABLE
        _LOGGER.debug("Authenticated BLE probe failed: %s", type(err).__name__)
    finally:
        if outcome == ProbeOutcome.INCONCLUSIVE and device.connection_lost:
            outcome = ProbeOutcome.RETRYABLE
        unregister()
        _release_probe_future(received)
        outcome = await _async_close_probe(device, outcome)
    if evidence is not None:
        evidence.device_info_sent = device.device_info_sent
        evidence.device_info_answered = device.device_info_answered
    if outcome == ProbeOutcome.MATCHED and device.status_refused:
        outcome = ProbeOutcome.INCONCLUSIVE
    _log_probe_outcome(device, advertisement, outcome)
    return outcome, device.stage


def _probe_credentials(
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    expected_dp_ids: frozenset[int],
) -> TuyaBLEDeviceCredentials | None:
    """Return the credentials a probe may use, or None when it must not run.

    The decoder validates advertisement layouts. A classic v2 marker can
    bootstrap a v3 device; supported device versions are enforced after
    DEVICE_INFO. FD50 firmware does not reliably advertise its bound state, so
    protocol 4 relies on the bound flag of the encrypted DEVICE_INFO reply,
    which is checked before any pair request is sent. A bound classic record
    whose identity does not decrypt (#155) is still probed: the authenticated
    read is the proof, not the advertisement. A classic product whose
    descriptor forces the SecKey login keeps its sec_key: the classic
    advertisement cannot announce Security V2, but the firmware still expects
    the flags-14/15 login (#257).
    """
    info = decode_tuya_ble_advertisement(advertisement) or decode_classic_record(
        advertisement
    )
    if info is None or not expected_dp_ids:
        return None
    if info.protocol_version != 4 and not info.is_bound:
        return None
    if credentials.security_mode is SecurityMode.V2:
        return credentials
    if not info.security_v2 and credentials.sec_key is not None:
        # Only an advertised Security V2 channel may use the cloud sec_key.
        # A shallow copy keeps the caller's record intact.
        classic = copy.copy(credentials)
        classic.sec_key = None
        return classic
    return credentials


def _log_probe_outcome(
    device: _ProbeDevice, advertisement: AdvertisementData, outcome: ProbeOutcome
) -> None:
    """Log the outcome with the stage reached, never exception text or keys."""
    record = decode_fd50_identity_record(advertisement)
    _LOGGER.debug(
        "%s: Authenticated probe %s at stage %s (security %s, protocol %s),"
        " advertised V2 supported %s, enabled %s",
        device.address,
        outcome,
        device.stage,
        "v2" if device.security_v2 else "classic",
        device.protocol_version or "unknown",
        record is not None and record.security_v2,
        record is not None and record.security_v2_enabled,
    )


def _release_probe_future(received: asyncio.Future[None]) -> None:
    """Consume a late refusal, or cancel an unused status waiter."""
    if received.done() and not received.cancelled():
        received.exception()
    else:
        received.cancel()


async def async_detect_classic_credentials(
    ble_device: BLEDevice,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    expected_dp_ids: frozenset[int],
    stages: list[ProbeStage] | None = None,
    *,
    forced_security_mode: SecurityMode | None = None,
) -> TuyaBLEDeviceCredentials | None:
    """Verify a classic device with a bounded set of handshake variants.

    The advertisement's protocol marker selects the default device-info frame,
    but some classic firmware only answers the Tuya app's marker-0x20 frame.
    Each variant gets one fresh connection. A classic A201 record cannot
    announce the Security V2 channel, so the classic login is used unless the
    product descriptor forces the SecKey login, in which case only that login
    is tried on the classic transport (#257); without a valid ``sec_key`` no
    connection is attempted and the missing key is reported instead. A variant
    is saved only after the same authenticated status read as any other probe.
    Returns a detached copy carrying the verified profile and login, or None.
    """
    info = decode_tuya_ble_advertisement(advertisement) or decode_classic_record(
        advertisement
    )
    modes = _classic_probe_modes(
        info, credentials, expected_dp_ids, forced_security_mode, stages
    )
    if info is None or modes is None:
        return None
    for mode in modes:
        verified, rejected = await _async_detect_classic_profiles(
            ble_device, advertisement, credentials, info, expected_dp_ids, mode, stages
        )
        if verified is not None:
            return verified
        if rejected:
            # The device decrypted the request and refused this identity;
            # another frame variant cannot make the same keys match.
            return None
    return None


def _classic_probe_modes(
    info: TuyaBLEAdvertisementInfo | TuyaBLEClassicRecord | None,
    credentials: TuyaBLEDeviceCredentials,
    expected_dp_ids: frozenset[int],
    forced_security_mode: SecurityMode | None,
    stages: list[ProbeStage] | None,
) -> tuple[SecurityMode, ...] | None:
    """Return the login channels to try, recording why there are none.

    A forced SecKey login without a valid ``sec_key`` stops before any
    connection: the classic login cannot succeed on such firmware (#257),
    and a doomed attempt only spends the device's wrong-key counter.
    """
    if info is None or info.protocol_version == 4 or not expected_dp_ids:
        if stages is not None:
            stages.append(ProbeStage.INELIGIBLE)
        return None
    if forced_security_mode is SecurityMode.V2 and (
        credentials.sec_key is None or not is_valid_sec_key(credentials.sec_key)
    ):
        if stages is not None:
            stages.append(ProbeStage.MISSING_SEC_KEY)
        return None
    if forced_security_mode is not None:
        return (forced_security_mode,)
    return (SecurityMode.CLASSIC,)


async def _async_detect_classic_profiles(
    ble_device: BLEDevice,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    info: TuyaBLEAdvertisementInfo | TuyaBLEClassicRecord,
    expected_dp_ids: frozenset[int],
    mode: SecurityMode,
    stages: list[ProbeStage] | None,
) -> tuple[TuyaBLEDeviceCredentials | None, bool]:
    """Try each classic frame shape once with one login channel.

    Returns the verified credentials, or None with whether the device
    explicitly refused the identity (which ends detection).
    """
    for profile in CLASSIC_CONNECTION_PROFILES:
        _LOGGER.debug(
            "%s: Verifying classic connection profile %s with the %s login",
            ble_device.address,
            profile or "default",
            mode.value,
        )
        # A detached copy: never mutate the caller's or the SDK's record.
        candidate = copy.copy(credentials)
        candidate.connection_profile = profile
        candidate.security_mode = mode
        attempt_stages: list[ProbeStage] = []
        # The candidate already carries the login mode, so the probe
        # keeps a SecKey login's sec_key without an extra argument.
        outcome = await async_probe_authenticated_status(
            ble_device,
            advertisement,
            candidate,
            credentials.uuid,
            expected_dp_ids,
            attempt_stages,
        )
        if stages is not None:
            stages.extend(attempt_stages)
        if outcome == ProbeOutcome.MATCHED:
            candidate.protocol_version = info.protocol_version
            return candidate, False
        if outcome == ProbeOutcome.REJECTED or (
            # Cleanup may replace the outcome, so the recorded stage decides.
            ProbeStage.PAIR_REJECTED in attempt_stages
        ):
            return None, True
    return None, False


async def async_detect_v4_credentials(
    ble_device: BLEDevice,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    expected_dp_ids: frozenset[int],
    stages: list[ProbeStage] | None = None,
    *,
    legacy_login: bool = False,
) -> TuyaBLEDeviceCredentials | None:
    """Verify a handshake profile and login channel, releasing each link.

    Returns a detached copy of the credentials carrying the verified profile
    and security mode. Each login channel the advertisement allows is tried
    with every profile, most likely first. The next channel is tried only
    when the device never answered a device-info request on the previous
    one: an answer proves the device accepted that key. A cloud match alone
    is not verification. Never provision an unbound device, write datapoints
    or accept a profile without authenticated status data. When
    ``legacy_login`` is set, only the classic channel is tried. When a
    V2-only advertisement wrote a V2 DEVICE_INFO request on at least one
    profile without any profile answering, two classic frames are tried as a
    bounded fallback before giving up.
    """
    info = decode_tuya_ble_advertisement(advertisement)
    # The bound state comes from the encrypted DEVICE_INFO reply, not the
    # advertisement: FD50 firmware may advertise as unbound while bound.
    if info is None or info.protocol_version != 4 or not expected_dp_ids:
        if stages is not None:
            stages.append(ProbeStage.INELIGIBLE)
        return None
    modes = security_modes(
        info.security_v2,
        info.security_v2_enabled,
        credentials.sec_key,
        legacy_login=legacy_login,
    )
    sent_v2_request = False
    for mode in modes:
        verified, answered, device_info_sent = await _async_detect_with_login(
            ble_device, advertisement, credentials, expected_dp_ids, mode, stages
        )
        sent_v2_request = sent_v2_request or device_info_sent
        if verified is not None or answered:
            return verified
    if (
        modes == [SecurityMode.V2]
        and sent_v2_request
        and credentials.sec_key is not None
        and is_valid_sec_key(credentials.sec_key)
    ):
        # A malformed sec_key is reported at the credentials stage, not worked
        # around with a different login.
        _LOGGER.debug(
            "%s: V2 login went unanswered; trying bounded classic fallback",
            ble_device.address,
        )
        verified, _, _ = await _async_detect_with_login(
            ble_device,
            advertisement,
            credentials,
            expected_dp_ids,
            SecurityMode.CLASSIC,
            stages,
            profiles=CLASSIC_FALLBACK_PROFILES,
        )
        return verified
    return None


async def _async_detect_with_login(
    ble_device: BLEDevice,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    expected_dp_ids: frozenset[int],
    mode: SecurityMode,
    stages: list[ProbeStage] | None,
    *,
    profiles: Iterable[ConnectionProfile] = ConnectionProfile,
) -> tuple[TuyaBLEDeviceCredentials | None, bool, bool]:
    """Try every profile with one login; report answer and request evidence.

    Returns the verified credentials (if any), whether the device answered a
    device-info request, and whether a device-info request was written at all.
    Evidence comes from completed writes and encrypted replies rather than the
    handshake stage: a link can reach the device-info stage before its write
    fails, and a reply can arrive during cleanup after the stage was recorded.
    An explicit pair refusal also ends detection: the device decrypted the
    device-info request, so another login cannot help (cleanup may replace the
    outcome, so the recorded stage decides).
    """
    answered = False
    device_info_sent = False
    for profile in profiles:
        _LOGGER.debug(
            "%s: Verifying connection profile %s with the %s login",
            ble_device.address,
            profile,
            mode,
        )
        # A detached copy: never mutate the caller's or the SDK's cached record.
        candidate = copy.copy(credentials)
        candidate.connection_profile = profile
        candidate.security_mode = mode
        attempt_stages: list[ProbeStage] = []
        evidence = _ProbeEvidence()
        outcome = await async_probe_authenticated_status(
            ble_device,
            advertisement,
            candidate,
            credentials.uuid,
            expected_dp_ids,
            attempt_stages,
            evidence=evidence,
        )
        if stages is not None:
            stages.extend(attempt_stages)
        if outcome == ProbeOutcome.MATCHED:
            return candidate, True, True
        if outcome == ProbeOutcome.REJECTED or (
            ProbeStage.PAIR_REJECTED in attempt_stages
        ):
            return None, True, True
        answered = (
            answered
            or evidence.device_info_answered
            or any(map(_device_answered, attempt_stages))
        )
        device_info_sent = device_info_sent or evidence.device_info_sent
    return None, answered, device_info_sent


# Stages reached only after an encrypted device-info reply, which proves the
# device accepted the login key.
_ANSWERED_STAGES = frozenset({
    ProbeStage.UNBOUND,
    ProbeStage.UNSUPPORTED,
    ProbeStage.PAIR,
    ProbeStage.PAIR_REJECTED,
    ProbeStage.STATUS,
    ProbeStage.DATAPOINTS,
})


def _device_answered(stage: ProbeStage) -> bool:
    """Return whether a device-info reply proved the login key was accepted."""
    return stage in _ANSWERED_STAGES


async def async_detect_v4_profile(
    ble_device: BLEDevice,
    advertisement: AdvertisementData,
    credentials: TuyaBLEDeviceCredentials,
    expected_dp_ids: frozenset[int],
    stages: list[ProbeStage] | None = None,
) -> ConnectionProfile | None:
    """Return only the verified profile of ``async_detect_v4_credentials``."""
    verified = await async_detect_v4_credentials(
        ble_device, advertisement, credentials, expected_dp_ids, stages
    )
    return None if verified is None else verified.connection_profile


async def _runtime_probe_cleanup(address: str) -> bool:
    """Share the current probe barrier with runtime without importing devices."""
    return await _async_wait_for_previous_cleanup(address)


set_probe_cleanup_waiter(_runtime_probe_cleanup)
