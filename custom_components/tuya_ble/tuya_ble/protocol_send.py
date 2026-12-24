"""Tuya BLE protocol send mixin: packet building, encryption and sending."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from functools import partial
import logging
import secrets
from struct import pack
from typing import Any

from bleak.exc import BleakDBusError, BleakError
from bleak_retry_connector import (
    BLEAK_BACKOFF_TIME,
    BleakNotFoundError,
)
from Crypto.Cipher import AES

from .const import (
    PAIRING_REQUEST_LENGTH,
    RESPONSE_WAIT_TIMEOUT,
    SECURITY_FLAG_LOGIN,
    SECURITY_FLAG_SESSION,
    SECURITY_FLAG_V2_LOGIN,
    SECURITY_FLAG_V2_SESSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    V4_VALUE_WIDTHS,
    ConnectionProfile,
    TuyaBLECode,
    TuyaBLEDataPointType,
)
from .datapoints import (
    TuyaBLEDataPoint,
    TuyaBLEDataPoints,
    TuyaBLEDataPointUpdate,
)
from .exceptions import (
    BLE_CONNECTION_EXCEPTIONS,
    BLEAK_EXCEPTIONS,
    TuyaBLEDataFormatError,
    TuyaBLEDeviceError,
    TuyaBLEOutgoingDataLengthError,
    TuyaBLEResponseTimeoutError,
)
from .manager import TuyaBLEDeviceCredentials

_LOGGER = logging.getLogger(__name__)

# The v3 datapoint envelope encodes each datapoint as three single-byte fields
# (dp_id, dp_type, value length), which bounds both to this value.
MAX_BYTE = 255


class TuyaBLEProtocolSendMixin:
    """Mixin providing packet building, encryption and sending."""

    # Instance attributes expected by protocol methods (set by TuyaBLEDevice.__init__).
    _protocol_version: int
    _connection_profile: ConnectionProfile | None
    _packet_size: int
    _device_info: TuyaBLEDeviceCredentials | None
    _local_key: bytes | None
    _security_v2_key: bytes | None
    _login_key: bytes | None
    _session_key: bytes | None
    _auth_key: bytes | None
    _expected_disconnect: bool
    _is_paired: bool
    _implicit_session: bool = False
    _is_bound: bool
    _device_info_protocol: int | None
    _device_info_bound: bool | None
    _flags: int
    _device_version: str
    _protocol_version_str: str
    _hardware_version: str
    _input_buffer: bytearray | None
    _input_expected_packet_num: int
    _input_expected_length: int
    _input_reassembly_deadline: float
    _input_expected_responses: dict[int, asyncio.Future[int]]
    _input_expected_codes: dict[int, TuyaBLECode]
    _v4_write_headers: dict[int, bytes]
    _seq_num_lock: asyncio.Lock
    _current_seq_num: int
    _operation_lock: asyncio.Lock
    _client: Any
    _write_char: str
    _datapoints: TuyaBLEDataPoints
    _callbacks: list[Callable[[list[TuyaBLEDataPoint]], None]]
    _reconnect_task: asyncio.Task[None] | None
    _send_response_tasks: set[asyncio.Task[None]]
    _connect_lock: asyncio.Lock

    def _initialize_response_state(self) -> None:
        """Create connection response correlation state without storing secrets."""
        self._input_expected_responses = {}
        self._input_expected_codes = {}
        self._v4_write_headers = {}

    @property
    def address(self) -> str:
        """Return the BLE address."""
        return ""

    @property
    def rssi(self) -> int | None:
        """Return the RSSI if connected."""
        return None

    async def _ensure_connected(self) -> None:
        """Ensure BLE connection is established."""

    async def _reconnect(self) -> None:
        """Attempt reconnection."""

    def _disconnected(self, client: Any) -> None:
        """Handle disconnection."""

    @property
    def _is_fingerbot_touch(self) -> bool:
        """Return whether Fingerbot Touch reconnect handling is enabled."""
        return False

    def _is_ready(self) -> bool:
        """Return whether the link is connected and paired."""
        return False

    @property
    def status_requested_on_connect(self) -> bool:
        """Return whether the handshake itself requests a complete DP report."""
        return self._implicit_session

    async def _discard_client(self, client: Any) -> None:
        """Close `client` behind the connection cleanup barrier."""

    async def _recover_session(self, client: Any) -> None:
        """Release the session of `client` after a failed or unanswered command.

        The default hook does nothing; devices that must release or reset the
        failed connection override it.
        """

    def _fire_callbacks(self, datapoints: list[TuyaBLEDataPoint]) -> None:
        """Notify registered callbacks of data point updates, isolating each."""
        for callback in self._callbacks:
            try:
                callback(datapoints)
            except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                _LOGGER.warning(
                    "%s: Callback failed while dispatching datapoints",
                    self.address,
                    exc_info=True,
                )

    def _build_pairing_request(self) -> bytes:
        """Serialize pairing identity without reusing session state across links.

        Security V2 sends the same frame: firmware matches only the UUID.
        """
        result = bytearray()
        if self._device_info is None or self._local_key is None:
            raise TuyaBLEDeviceError(0)
        result += self._device_info.uuid.encode()
        result += self._local_key
        result += self._device_info.device_id.encode()
        if len(result) > PAIRING_REQUEST_LENGTH:
            _LOGGER.error(
                "%s: Pairing request of %d bytes exceeds the %d byte frame",
                self.address,
                len(result),
                PAIRING_REQUEST_LENGTH,
            )
            raise TuyaBLEDeviceError(0)
        return bytes(result).ljust(PAIRING_REQUEST_LENGTH, b"\x00")

    async def send_datapoints(self, datapoint_ids: list[int]) -> None:
        """Send new values of datapoints to the device."""
        if self._protocol_version == 3:
            await self._send_datapoints_v3(datapoint_ids)
        elif self._protocol_version == 4:
            await self._send_datapoints_v4(datapoint_ids)
        else:
            raise TuyaBLEDeviceError(0)

    async def set_multiple_values(
        self,
        dp_updates: dict[int, bytes | bool | int | str]
        | Callable[[], dict[int, bytes | bool | int | str]],
        dp_types: Mapping[int, TuyaBLEDataPointType] | None = None,
    ) -> None:
        """Set multiple datapoint values in a single atomic BLE payload.

        The BLE payload is atomic, the state transition is not: the device may
        reject it. The values are therefore applied inside the per-device
        rollback logic, which snapshots them first and restores them if anything
        in the update fails, so an entity never keeps reporting a value the
        device did not accept. The whole apply → send → rollback sequence runs
        under the per-device write lock, so writes never overlap.

        *dp_types* overrides the wire type of individual datapoints for this
        write only (e.g. a RAW command after a bool report). The cached report
        type is not changed, and a failed send still rolls the value back.

        If *dp_updates* is a callable, it is invoked inside the rollback lock
        and must return the update dict. This allows the caller to build the
        update dict based on the confirmed device state (``reported_value``)
        without a lock gap between the check and the send.
        """
        if self._protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
            raise TuyaBLEDeviceError(0)

        resolved: dict[int, bytes | bool | int | str] = {}

        def _build_updates() -> list[TuyaBLEDataPointUpdate]:
            nonlocal resolved
            resolved = dp_updates() if callable(dp_updates) else dp_updates
            return self._build_updates_list(resolved, dp_types)

        async with self._datapoints.apply_with_rollback(_build_updates):
            # Select the datapoint ids for sending (only those that exist)
            dp_ids = [
                dp_id for dp_id in resolved if self._datapoints[dp_id] is not None
            ]
            if not dp_ids:
                return
            _LOGGER.debug(
                "%s: set_multiple_values calling send_datapoints with %s",
                self.address,
                dp_ids,
            )
            await self.send_datapoints(dp_ids)

    def _build_updates_list(
        self,
        dp_updates: dict[int, bytes | bool | int | str],
        dp_types: Mapping[int, TuyaBLEDataPointType] | None = None,
    ) -> list[TuyaBLEDataPointUpdate]:
        """Build the list of (datapoint, value[, type]) tuples for the rollback."""
        updates: list[TuyaBLEDataPointUpdate] = []
        for dp_id, value in dp_updates.items():
            dp = self._datapoints[dp_id]
            if dp is None:
                _LOGGER.warning(
                    "%s: Skipping unknown datapoint id %s in bulk update",
                    self.address,
                    dp_id,
                )
                continue
            dp_type = dp_types.get(dp_id) if dp_types else None
            if dp_type is None:
                updates.append((dp, value))
            else:
                updates.append((dp, value, dp_type))
        return updates

    async def _send_datapoints_v3(self, datapoint_ids: list[int]) -> None:
        """Serialize and send datapoint updates using the v3 protocol envelope.

        The envelope's per-datapoint fields are single bytes, so the id and the
        serialized value are capped at ``MAX_BYTE`` and validated here, raising a
        ``TuyaBLEError`` subclass rather than a bare ``struct.error``. The total
        payload needs no bound: ``_send_packet`` already fragments it.
        """
        data = bytearray()
        for dp_id in datapoint_ids:
            dp = self._datapoints[dp_id]
            if dp is None:
                raise TuyaBLEDeviceError(0)
            value = dp.get_value()
            _LOGGER.debug(
                "%s: Sending datapoint update, id: %s, type: %s: value: %s",
                self.address,
                dp.dp_id,
                dp.send_type.name,
                self._datapoints.loggable(dp.dp_id, dp.value),
            )
            if not 0 <= dp.dp_id <= MAX_BYTE or len(value) > MAX_BYTE:
                raise TuyaBLEOutgoingDataLengthError(dp_id)
            data += pack(">BBB", dp.dp_id, int(dp.send_type.value), len(value))
            data += value

        await self._send_packet(TuyaBLECode.FUN_SENDER_DPS, bytes(data))

    @staticmethod
    def _calc_crc16(data: bytes) -> int:
        """Calculate CRC-16/MODBUS over the given bytes."""
        crc = 0xFFFF
        for byte in data:
            crc ^= byte & 255
            for _ in range(8):
                tmp = crc & 1
                crc >>= 1
                if tmp != 0:
                    crc ^= 0xA001
        return crc

    @staticmethod
    def _pack_int(value: int) -> bytearray:
        """Encode an integer as a variable-length big-endian field."""
        curr_byte: int
        result = bytearray()
        while True:
            curr_byte = value & 0x7F
            value >>= 7
            if value != 0:
                curr_byte |= 0x80
            result += pack(">B", curr_byte)
            if value == 0:
                break
        return result

    @staticmethod
    def _unpack_int(data: bytes, start_pos: int) -> tuple[int, int]:
        """Decode a variable-length big-endian integer starting at start_pos.

        A value of up to 35 bits is encoded in five bytes: each byte carries
        seven bits and a continuation flag, and the fifth byte's flag is clear
        for a well-formed value. This mirrors ``_pack_int``, which emits the
        same encoding, so anything it produces is decodable here.
        """
        result: int = 0
        offset: int = 0
        while offset < 5:
            pos: int = start_pos + offset
            if pos >= len(data):
                raise TuyaBLEDataFormatError()
            curr_byte: int = data[pos]
            result |= (curr_byte & 0x7F) << (offset * 7)
            offset += 1
            if (curr_byte & 0x80) == 0:
                return (result, start_pos + offset)
        raise TuyaBLEDataFormatError()

    def _build_packets(
        self,
        seq_num: int,
        code: TuyaBLECode,
        data: bytes,
        response_to: int = 0,
    ) -> list[bytes]:
        """Build encrypted BLE packets for the given command."""
        encrypted = self._encrypt_payload(seq_num, code, data, response_to)
        version = self._protocol_version
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO and self._connection_profile:
            version = self._connection_profile.info_version
        return self._fragment_into_packets(encrypted, version)

    @property
    def security_v2(self) -> bool:
        """Return whether frames use the Security V2 (sec_key) channel."""
        return self._security_v2_key is not None

    def _security_flags(self) -> tuple[int, int]:
        """Return the (login, session) security flags for this connection."""
        if self._security_v2_key is not None:
            return SECURITY_FLAG_V2_LOGIN, SECURITY_FLAG_V2_SESSION
        return SECURITY_FLAG_LOGIN, SECURITY_FLAG_SESSION

    def _select_encryption_key(self, code: TuyaBLECode) -> tuple[bytes, bytes]:
        """Select the encryption key and security flag for the given code."""
        login_flag, session_flag = self._security_flags()
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            if self._login_key is None:
                raise TuyaBLEDeviceError(0)
            return self._login_key, bytes((login_flag,))
        if self._session_key is None:
            raise TuyaBLEDeviceError(0)
        return self._session_key, bytes((session_flag,))

    def _encrypt_payload(
        self,
        seq_num: int,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
    ) -> bytes:
        """Build, CRC-check, pad, and encrypt the packet payload."""
        key, security_flag = self._select_encryption_key(code)
        iv = secrets.token_bytes(16)

        raw = bytearray()
        raw += pack(">IIHH", seq_num, response_to, code.value, len(data))
        raw += data
        crc = self._calc_crc16(bytes(raw))
        raw += pack(">H", crc)
        while len(raw) % 16 != 0:
            raw += b"\x00"

        cipher = AES.new(key, AES.MODE_CBC, iv)  # noqa: S5542
        encrypted: bytes = security_flag + iv + cipher.encrypt(raw)
        return encrypted

    def _fragment_into_packets(self, encrypted: bytes, version: int) -> list[bytes]:
        """Fragment encrypted payload into GATT MTU-sized packets."""
        packets: list[bytes] = []
        pos = 0
        packet_num = 0
        length = len(encrypted)
        while pos < length:
            packet = bytearray()
            packet += self._pack_int(packet_num)
            if packet_num == 0:
                packet += self._pack_int(length)
                packet += pack(">B", version << 4)
            data_part = encrypted[
                pos : pos
                + self._packet_size
                - len(
                    packet
                )  # fmt: skip
            ]
            packet += data_part
            packets.append(bytes(packet))
            pos += len(data_part)
            packet_num += 1
        return packets

    async def _get_seq_num(self) -> int:
        """Return the next monotonically increasing sequence number."""
        async with self._seq_num_lock:
            result = self._current_seq_num
            self._current_seq_num += 1
        return result

    async def _send_packet(
        self,
        code: TuyaBLECode,
        data: bytes,
        wait_for_response: bool = True,
    ) -> bool:
        """Send packet to device and optionally wait for its response.

        Return whether the request was acknowledged. A response that never
        arrives is a failure, not a silent success: raising lets callers such
        as the datapoint rollback treat the write as unconfirmed instead of
        leaving local state ahead of the device.
        """
        if self._expected_disconnect:
            return False
        # Restart the idle timer before and after: an on-demand link must not
        # close under a command, and stays open for the idle delay after it.
        self._note_activity()
        try:
            was_ready = self._is_ready()
            await self._ensure_connected()
            if self._expected_disconnect:  # noqa: S2583
                return False
            if self._implicit_session and (
                code == TuyaBLECode.FUN_SENDER_PAIR
                or (code == TuyaBLECode.FUN_SENDER_DEVICE_STATUS and not was_ready)
            ):
                _LOGGER.debug(
                    "%s: Skipping %s after successful status handshake",
                    self.address,
                    code.name,
                )
                return True
            client = self._client
            sent = await self._send_packet_while_connected(
                code, data, 0, wait_for_response
            )
            if not sent:
                # The session may be out of step with the device: release it
                # instead of retrying a command whose outcome is unknown.
                await self._recover_session(client)
                raise TuyaBLEResponseTimeoutError(code.name)
            if self._implicit_session and code == TuyaBLECode.FUN_SENDER_DPS_V4:
                await self._refresh_after_write(client)
            return True
        finally:
            self._note_activity()

    async def _refresh_after_write(self, client: Any) -> None:
        """Read the accepted value on the same link without replaying the write."""
        if (
            self._client is not client
            or self._expected_disconnect
            or not self._is_ready()
        ):
            return
        try:
            # These bulbs ACK the write without pushing the new light state.
            await self._send_packet_while_connected(
                TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"", 0, False
            )
        except BLE_CONNECTION_EXCEPTIONS:
            _LOGGER.debug("%s: Post-write refresh failed", self.address)

    async def _send_response(
        self,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
    ) -> None:
        """Send response to received packet."""
        if self._client and self._client.is_connected:
            await self._send_packet_while_connected(code, data, response_to, False)

    def _log_unretrieved_exception(
        self, task: asyncio.Task[None], description: str
    ) -> None:
        """Retrieve and log an exception from a finished background task.

        Without this an escaping exception is only reported by asyncio at GC
        time as "Task exception was never retrieved", with no device context.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _LOGGER.warning(
                "%s: Unretrieved exception from %s: %s",
                self.address,
                description,
                exc,
                exc_info=exc,
            )

    def _spawn_background_task(
        self, coro: Coroutine[Any, Any, None], description: str
    ) -> asyncio.Task[None]:
        """Create a background task that logs its exception when it finishes."""
        task = asyncio.create_task(coro)
        task.add_done_callback(
            partial(self._log_unretrieved_exception, description=description)
        )
        return task

    def _schedule_reconnect(self) -> None:
        """Ensure exactly one reconnect task is pending.

        A failed GATT write reaches both `_disconnected()` and the
        `_send_packets_locked()` error handler, and each failed `_reconnect`
        reschedules itself, so without this guard the population doubles on
        every event. Skipped once an intentional disconnect is expected.
        """
        if self._expected_disconnect:
            return
        pending = self._reconnect_task
        if (
            pending is not None
            and pending is not asyncio.current_task()
            and not pending.done()
        ):
            return
        self._reconnect_task = self._spawn_background_task(
            self._reconnect(), "reconnect task"
        )

    # On-demand connections: a device built with an idle delay connects when a
    # command is sent and closes the link once nothing was sent for that long.
    # Each command restarts the delay, so a burst of commands shares one link.
    # A closed or dropped link is not reopened until the next command. Without
    # a delay the link is held open and reconnected whenever it drops.

    def _initialize_on_demand_state(self, idle_disconnect_delay: float | None) -> None:
        """Hold the link open when the delay is None, otherwise connect on demand."""
        self._idle_disconnect_delay = idle_disconnect_delay
        self._idle_task: asyncio.Task[None] | None = None

    @property
    def keep_connection(self) -> bool:
        """Return whether the link is held open rather than opened on demand."""
        return self._idle_disconnect_delay is None

    @property
    def idle_disconnect_delay(self) -> float | None:
        """Return the on-demand idle delay in seconds, or None when kept open."""
        return self._idle_disconnect_delay

    def _note_activity(self) -> None:
        """Restart the on-demand idle timer, so a burst of commands shares a link."""
        delay = self._idle_disconnect_delay
        if delay is None or self._expected_disconnect:
            return
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = self._spawn_background_task(
            self._idle_disconnect(delay), "idle disconnect task"
        )

    def _is_busy(self) -> bool:
        """Return whether a connect, write or awaited response is in progress."""
        return (
            self._connect_lock.locked()
            or self._operation_lock.locked()
            or bool(self._input_expected_responses)
        )

    async def _idle_disconnect(self, delay: float) -> None:
        """Close an idle on-demand link without scheduling a reconnect.

        The link goes through the cleanup barrier, so a command arriving while
        it closes waits for the teardown before it connects again. A new
        session that started meanwhile keeps its sequence numbers.
        """
        await asyncio.sleep(delay)
        while self._is_busy():
            await asyncio.sleep(delay)
        client = self._client
        if client is None or self._expected_disconnect or not self._is_ready():
            return
        _LOGGER.debug("%s: Idle for %ss, disconnecting", self.address, delay)
        self._disconnected(client)
        await self._discard_client(client)
        async with self._seq_num_lock:
            if self._client is None and not self._connect_lock.locked():
                self._current_seq_num = 1

    def _track_send_response_task(self, task: asyncio.Task[None]) -> None:
        """Track a send-response task so outstanding tasks can be cancelled."""
        self._send_response_tasks.add(task)
        task.add_done_callback(
            partial(
                self._log_unretrieved_exception,
                description="send-response task",
            )
        )
        task.add_done_callback(self._send_response_tasks.discard)

    async def _send_packet_while_connected(
        self,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
        wait_for_response: bool,
    ) -> bool:
        """Send packet to device and optional read response."""
        result = True
        future: asyncio.Future[int] | None = None
        seq_num = await self._get_seq_num()
        if wait_for_response:
            future = asyncio.Future()
            self._input_expected_responses[seq_num] = future
            self._input_expected_codes[seq_num] = code
            if code == TuyaBLECode.FUN_SENDER_DPS_V4:
                self._v4_write_headers[seq_num] = data[:5]

        if response_to > 0:
            _LOGGER.debug(
                "%s: Sending packet: #%s %s in response to #%s",
                self.address,
                seq_num,
                code.name,
                response_to,
            )
        else:
            _LOGGER.debug(
                "%s: Sending packet: #%s %s",
                self.address,
                seq_num,
                code.name,
            )
        packets: list[bytes]
        try:
            packets = self._build_packets(seq_num, code, data, response_to)
            await self._int_send_packet_while_connected(packets)
            if future is not None:
                try:
                    await asyncio.wait_for(future, RESPONSE_WAIT_TIMEOUT)
                except TimeoutError:
                    _LOGGER.error(
                        "%s: timeout receiving response to #%s for %s, RSSI: %s",
                        self.address,
                        seq_num,
                        code.name,
                        self.rssi,
                    )
                    result = False
        finally:
            if future is not None:
                self._release_expected_response(seq_num, future)

        return result

    def _release_expected_response(
        self, seq_num: int, future: asyncio.Future[int]
    ) -> None:
        """Release an awaited response slot without losing a rejection.

        A disconnect can reject the response while the write itself is still
        in progress; retrieve that rejection even when the write raises, so
        the future never finishes unretrieved.
        """
        if self._input_expected_responses.get(seq_num) is future:
            self._input_expected_responses.pop(seq_num)
        self._input_expected_codes.pop(seq_num, None)
        self._v4_write_headers.pop(seq_num, None)
        if not future.done():
            future.cancel()
        elif not future.cancelled():
            future.exception()

    async def _send_datapoints_v4(self, datapoint_ids: list[int]) -> None:
        """Encode SDK v4 writes and require a device acknowledgement."""
        data = bytearray(pack(">BI", 0, await self._get_seq_num()))
        for dp_id in datapoint_ids:
            dp = self._datapoints[dp_id]
            if dp is None:
                raise TuyaBLEDeviceError(0)
            value = dp.get_value()
            if not 0 <= dp.dp_id <= MAX_BYTE:
                raise TuyaBLEOutgoingDataLengthError(dp_id, protocol=4, kind="id")
            if len(data) + 4 + len(value) > 65535:
                raise TuyaBLEOutgoingDataLengthError(dp_id, protocol=4, kind="payload")
            widths = V4_VALUE_WIDTHS.get(dp.send_type)
            if widths is not None and len(value) not in widths:
                raise TuyaBLEDataFormatError()
            data += pack(">BBH", dp.dp_id, dp.send_type.value, len(value))
            data += value
        await self._send_packet(TuyaBLECode.FUN_SENDER_DPS_V4, bytes(data))

    async def _int_send_packet_while_connected(
        self,
        packets: list[bytes],
    ) -> None:
        """Send packets over GATT, retrying on transient BLE errors."""
        client = self._client
        if self._operation_lock.locked():
            _LOGGER.warning(
                "%s: Operation already in progress, waiting for it to complete",
                self.address,
            )
        async with self._operation_lock:
            # The packets are encrypted for the session they were built in:
            # never write them to a link that replaced it while they waited.
            if self._client is not client:
                raise BleakError("Connection changed before writing the packet")
            try:
                await self._send_packets_locked(packets)
            except BleakNotFoundError:
                _LOGGER.exception(
                    "%s: device not found, no longer in range, or poor RSSI: %s",
                    self.address,
                    self.rssi,
                    exc_info=True,
                )
                raise
            except BLEAK_EXCEPTIONS:
                _LOGGER.exception(
                    "%s: communication failed",
                    self.address,
                    exc_info=True,
                )
                raise

    async def _send_packets_locked(self, packets: list[bytes]) -> None:
        """Send command to device and read response.

        A failed write is never re-sent. A paired session is released by
        `_recover_session`, whose disconnect handling schedules the reconnect.
        """
        was_paired = self._is_paired
        try:
            await self._int_send_packets_locked(packets)
        except BleakDBusError as ex:
            if self._is_fingerbot_touch:
                raise
            # Disconnect so we can reset state and try again
            await asyncio.sleep(BLEAK_BACKOFF_TIME)
            _LOGGER.debug(
                "%s: RSSI: %s; Backing off %ss; Disconnecting due to error: %s",
                self.address,
                self.rssi,
                BLEAK_BACKOFF_TIME,
                ex,
            )
            if not was_paired:
                self._schedule_reconnect()
            raise BleakError from ex
        except BleakError as ex:
            if self._is_fingerbot_touch:
                raise
            # Disconnect so we can reset state and try again
            _LOGGER.debug(
                "%s: RSSI: %s; Disconnecting due to error: %s",
                self.address,
                self.rssi,
                ex,
            )
            if not was_paired:
                self._schedule_reconnect()
            raise

    async def _int_send_packets_locked(self, packets: list[bytes]) -> None:
        """Write each packet to the GATT characteristic; raise on failure."""
        # Every fragment goes to the link the first one used, never to a
        # replacement: the remaining fragments belong to the old session.
        client = self._client
        for packet in packets:
            if client and client is self._client:
                try:
                    await client.write_gatt_char(
                        self._write_char,
                        packet,
                        False,
                    )
                except Exception:
                    _LOGGER.exception(
                        "%s: Error during sending packet",
                        self.address,
                        exc_info=True,
                    )
                    await self._recover_session(client)
                    raise BleakError() from None
            else:
                _LOGGER.error(
                    "%s: Client disconnected during sending packet",
                    self.address,
                    exc_info=True,
                )
                raise BleakError()
