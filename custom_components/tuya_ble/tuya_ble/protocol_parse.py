"""Tuya BLE protocol parse mixin: decrypting, parsing and dispatching packets."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from struct import pack, unpack
import time

from bleak.backends.scanner import AdvertisementData
from Crypto.Cipher import AES

from .advertisement import TuyaBLEIdentityRecord, decode_fd50_identity_record
from .const import (
    CHARACTERISTIC_WRITE_V4,
    SECURITY_FLAG_V2_SESSION,
    V4_VALUE_WIDTHS,
    TuyaBLECode,
    TuyaBLEDataPointType,
)
from .datapoints import TuyaBLEDataPoint
from .exceptions import (
    TuyaBLEDataCRCError,
    TuyaBLEDataFormatError,
    TuyaBLEDataLengthError,
    TuyaBLEDeviceError,
)
from .protocol_send import TuyaBLEProtocolSendMixin
from .security import DeviceInfoSecurity

_LOGGER = logging.getLogger(__name__)

# The v3 datapoint envelope encodes each datapoint as three single-byte fields
# (dp_id, dp_type, value length), which bounds both to this value.
MAX_BYTE = 255

# A protocol-4 DP report (0x8006/0x8007) starts with version (1), report
# sequence number (4, big-endian), type (1) and mode (1). The timed variant
# follows it with a timestamp, then both carry the datapoint list.
V4_REPORT_HEADER_LENGTH = 7
V4_REPORT_VERSION = 0
V4_REPORT_TYPE_POS = 5
# Bit 7 of the type byte: the device does not want the report acknowledged.
V4_REPORT_NO_RESPONSE = 0x80
V4_REPORT_ACK_SUCCESS = 0
# Each v4 datapoint is dp_id (1), dp_type (1) and a 2-byte big-endian length.
V4_DATAPOINT_HEADER_LENGTH = 4

type DataPointValue = bytes | bool | int | str


class TuyaBLEProtocolParseMixin(TuyaBLEProtocolSendMixin):
    """Mixin providing packet decryption, parsing and dispatch."""

    _advertisement_data: AdvertisementData | None
    # The Security V2 state of the latest DEVICE_INFO reply; None if too short.
    _device_info_security: DeviceInfoSecurity | None = None
    _security_v2_mismatch_logged = False

    @property
    def advertised_identity_record(self) -> TuyaBLEIdentityRecord | None:
        """Return the FD50 identity record of the last stored advertisement."""
        if self._advertisement_data is None:
            return None
        return decode_fd50_identity_record(self._advertisement_data)

    @property
    def device_info_security(self) -> DeviceInfoSecurity | None:
        """Return the Security V2 state of the latest DEVICE_INFO reply, if any."""
        return self._device_info_security

    def _log_security_v2_mismatch(self) -> None:
        """Log once when the advertised Security V2 state contradicts the key.

        Diagnostics only: the key choice itself is left unchanged.
        """
        if (
            self._security_v2_mismatch_logged
            or self._device_info is None
            or not _LOGGER.isEnabledFor(logging.DEBUG)
        ):
            return
        record = self.advertised_identity_record
        if record is None:
            return
        if record.security_v2_enabled and self._security_v2_key is None:
            reason = "enabled but the classic login is in use"
        elif (
            record.security_v2
            and not record.security_v2_enabled
            and self._security_v2_key is not None
        ):
            reason = "supported but not enabled; the Security V2 login is in use"
        else:
            return
        self._security_v2_mismatch_logged = True
        _LOGGER.debug("%s: Device advertises Security V2 %s", self.address, reason)

    def _get_key(self, security_flag: int) -> bytes:
        """Return the encryption key for the given security flag."""
        login_flag, session_flag = self._security_flags()
        if security_flag == 1:
            if self._auth_key is None:
                raise TuyaBLEDeviceError(0)
            return self._auth_key
        if security_flag == login_flag:
            if self._login_key is None:
                raise TuyaBLEDeviceError(0)
            return self._login_key
        if security_flag == session_flag:
            if self._session_key is None:
                raise TuyaBLEDeviceError(0)
            return self._session_key
        _LOGGER.debug(
            "%s: Received security flag %s, expected %s or %s",
            self.address,
            security_flag,
            login_flag,
            session_flag,
        )
        raise TuyaBLEDataFormatError()

    def _log_unexpected_flag(self, expected: int) -> None:
        """Log the security flag of a frame the current handshake rejects."""
        received = self._input_buffer[0] if self._input_buffer else None
        _LOGGER.debug(
            "%s: Received security flag %s, expected %s",
            self.address,
            received,
            expected,
        )

    def _parse_timestamp(self, data: bytes, start_pos: int) -> tuple[float, int]:
        """Decode a timestamp field (type 0: ms-string, type 1: 4-byte big-endian)."""
        timestamp: float
        pos = start_pos
        if pos >= len(data):
            raise TuyaBLEDataLengthError()
        time_type = data[pos]
        pos += 1
        end_pos = pos
        match time_type:
            case 0:
                end_pos += 13
                if end_pos > len(data):
                    raise TuyaBLEDataLengthError()
                timestamp = int(data[pos:end_pos].decode()) / 1000
            case 1:
                end_pos += 4
                if end_pos > len(data):
                    raise TuyaBLEDataLengthError()
                timestamp = int.from_bytes(data[pos:end_pos], "big") * 1.0
            case _:
                raise TuyaBLEDataFormatError()

        _LOGGER.debug(
            "%s: Received timestamp: %s",
            self.address,
            time.ctime(timestamp),
        )
        return (timestamp, end_pos)

    @staticmethod
    def _datapoint_type(raw_type: int) -> TuyaBLEDataPointType:
        """Return the datapoint type for a wire type byte, rejecting unknown ones."""
        if raw_type > TuyaBLEDataPointType.DT_BITMAP.value:
            raise TuyaBLEDataFormatError()
        return TuyaBLEDataPointType(raw_type)

    @staticmethod
    def _decode_datapoint_value(
        dp_type: TuyaBLEDataPointType, raw_value: bytes
    ) -> DataPointValue:
        """Decode a datapoint's raw bytes according to its type."""
        match dp_type:
            case TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP:
                return raw_value
            case TuyaBLEDataPointType.DT_BOOL:
                return int.from_bytes(raw_value, "big") != 0
            case TuyaBLEDataPointType.DT_VALUE | TuyaBLEDataPointType.DT_ENUM:
                return int.from_bytes(raw_value, "big", signed=True)
            case TuyaBLEDataPointType.DT_STRING:
                return raw_value.decode()
            case _:
                # Defensive: _datapoint_type rejects any value larger than
                # DT_BITMAP, so this only triggers if a new enum member is
                # added without a matching branch here.
                raise TuyaBLEDataFormatError()

    def _update_datapoint(
        self,
        timestamp: float,
        flags: int,
        dp_id: int,
        dp_type: TuyaBLEDataPointType,
        raw_value: bytes,
        value: DataPointValue,
    ) -> TuyaBLEDataPoint:
        """Log a received datapoint and store it."""
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "%s: Received DP id=%s type=%s flags=0x%02x raw=%s decoded=%s",
                self.address,
                dp_id,
                dp_type.name,
                flags,
                self._datapoints.loggable(dp_id, raw_value.hex()),
                self._datapoints.loggable(dp_id, value),
            )
        return self._datapoints.update_from_device(
            dp_id, timestamp, flags, dp_type, value, raw_value
        )

    def _parse_datapoints_v3(
        self, timestamp: float, flags: int, data: bytes, start_pos: int
    ) -> None:
        """Parse a v3 datapoint payload and fire callbacks.

        Every entry is decoded before any datapoint is stored, so a malformed
        report cannot leave partial updates (or un-dispatched report snapshots)
        behind. This matches the all-or-nothing behaviour of protocol 4.
        """
        entries: list[tuple[int, TuyaBLEDataPointType, bytes, DataPointValue]] = []
        pos = start_pos
        # A v3 header is three bytes (id, type, length); the value may be empty.
        while len(data) - pos >= 3:
            dp_id: int = data[pos]
            pos += 1
            dp_type = self._datapoint_type(data[pos])
            pos += 1
            data_len: int = data[pos]
            pos += 1
            next_pos = pos + data_len
            if next_pos > len(data):
                raise TuyaBLEDataLengthError()
            raw_value = data[pos:next_pos]
            value = self._decode_datapoint_value(dp_type, raw_value)
            entries.append((dp_id, dp_type, raw_value, value))
            pos = next_pos

        if pos != len(data):
            # Fewer than three bytes remain, or a trailing header declares a
            # value it cannot carry. Reject the whole batch, never a prefix.
            raise TuyaBLEDataLengthError()

        self._fire_callbacks([
            self._update_datapoint(timestamp, flags, dp_id, dp_type, raw, value)
            for dp_id, dp_type, raw, value in entries
        ])

    def _parse_datapoints_v4(
        self, timestamp: float, data: bytes, start_pos: int
    ) -> None:
        """Parse a protocol-4 datapoint list and fire callbacks.

        Each entry carries a 2-byte length. The list must hold at least one
        entry and end exactly on an entry boundary. Every entry is decoded
        before any datapoint is stored, so a malformed report changes nothing.
        """
        entries: list[tuple[int, TuyaBLEDataPointType, bytes, DataPointValue]] = []
        pos = start_pos
        while pos < len(data):
            if len(data) - pos < V4_DATAPOINT_HEADER_LENGTH:
                raise TuyaBLEDataLengthError()
            dp_id = data[pos]
            dp_type = self._datapoint_type(data[pos + 1])
            data_len = int.from_bytes(data[pos + 2 : pos + 4], "big")
            pos += V4_DATAPOINT_HEADER_LENGTH
            next_pos = pos + data_len
            if next_pos > len(data):
                raise TuyaBLEDataLengthError()
            raw_value = data[pos:next_pos]
            widths = V4_VALUE_WIDTHS.get(dp_type)
            if widths is not None and len(raw_value) not in widths:
                raise TuyaBLEDataLengthError()
            value = (
                int.from_bytes(raw_value, "big")
                if dp_type == TuyaBLEDataPointType.DT_ENUM
                else self._decode_datapoint_value(dp_type, raw_value)
            )
            entries.append((dp_id, dp_type, raw_value, value))
            pos = next_pos
        if not entries:
            raise TuyaBLEDataLengthError()

        self._fire_callbacks([
            self._update_datapoint(timestamp, 0, dp_id, dp_type, raw, value)
            for dp_id, dp_type, raw, value in entries
        ])

    def _handle_command_or_response(
        self, seq_num: int, response_to: int, code: TuyaBLECode, data: bytes
    ) -> None:
        """Dispatch an incoming command or response to its handler."""
        expected = self._input_expected_codes.get(response_to)
        dps_status_ack = (
            expected == TuyaBLECode.FUN_SENDER_DEVICE_STATUS
            and code == TuyaBLECode.FUN_SENDER_DPS
        )
        if expected is not None and expected != code and not dps_status_ack:
            raise TuyaBLEDataFormatError()
        header = self._v4_write_headers.get(response_to)
        if header is not None and data[:5] != header:
            raise TuyaBLEDataFormatError()
        result = self._dispatch_command(code, seq_num, data)
        self._resolve_expected_response(response_to, result)

    def _dispatch_command(self, code: TuyaBLECode, seq_num: int, data: bytes) -> int:
        """Dispatch an incoming command to its handler. Returns result code."""
        result = 0
        match code:
            case TuyaBLECode.FUN_SENDER_DEVICE_INFO:
                self._handle_device_info_response(data)
            case TuyaBLECode.FUN_SENDER_PAIR:
                result = self._handle_pair_response(data)
            case TuyaBLECode.FUN_SENDER_DEVICE_STATUS:
                result = self._handle_device_status_response(data)
            case TuyaBLECode.FUN_SENDER_DPS_V4:
                result = self._handle_v4_write_response(data)
            case TuyaBLECode.FUN_RECEIVE_TIME1_REQ:
                self._handle_time1_request(seq_num)
            case TuyaBLECode.FUN_RECEIVE_TIME2_REQ:
                self._handle_time2_request(seq_num)
            case TuyaBLECode.FUN_RECEIVE_DP:
                self._handle_receive_dp(seq_num, data)
            case TuyaBLECode.FUN_RECEIVE_SIGN_DP:
                self._handle_receive_sign_dp(seq_num, data)
            case TuyaBLECode.FUN_RECEIVE_TIME_DP:
                self._handle_receive_time_dp(seq_num, data)
            case TuyaBLECode.FUN_RECEIVE_SIGN_TIME_DP:
                self._handle_receive_sign_time_dp(seq_num, data)
            case TuyaBLECode.FUN_RECEIVE_DP_V4:
                self._handle_receive_dp_v4(seq_num, data)
            case TuyaBLECode.FUN_RECEIVE_TIME_DP_V4:
                self._handle_receive_time_dp_v4(seq_num, data)
        return result

    @staticmethod
    def _handle_v4_write_response(data: bytes) -> int:
        """Validate the SDK write response's five-byte header and result."""
        if len(data) != 6:
            raise TuyaBLEDataLengthError()
        if data[0] != 0:
            raise TuyaBLEDataFormatError()
        return data[5]

    def _handle_device_info_response(self, data: bytes) -> None:
        """Handle FUN_SENDER_DEVICE_INFO response: extract version and session key."""
        if len(data) < 46:
            raise TuyaBLEDataLengthError()

        self._device_version = f"{data[0]}.{data[1]}"
        self._protocol_version_str = f"{data[2]}.{data[3]}"
        self._hardware_version = f"{data[12]}.{data[13]}"

        self._protocol_version = data[2]
        self._flags = data[4]
        self._is_bound = data[5] != 0
        self._device_info_protocol = self._protocol_version
        self._device_info_bound = self._is_bound
        # The reported state limits the handshake but never selects the key.
        security = self._device_info_security = DeviceInfoSecurity.from_device_info(
            data
        )

        srand = data[6:12]
        if self._local_key is None:
            raise TuyaBLEDeviceError(0)
        # Security V2: MD5(local_key + sec_key + srand); classic: MD5(key[:6] + srand).
        self._session_key = hashlib.md5(
            (self._security_v2_key or self._local_key) + srand, usedforsecurity=False
        ).digest()
        self._auth_key = data[14:46]
        # Some bound FD50 combo bulbs end the link on PAIR. Require both
        # descriptor opt-in and the verified Security V2 device-info format.
        opted_in = self._device_info is not None and self._device_info.status_handshake
        self._implicit_session = (
            opted_in
            and self._write_char == CHARACTERISTIC_WRITE_V4
            and self._protocol_version_str == "4.8"
            and self._is_bound
            and self.security_v2
            and security is not None
            and security.security_v2
            and security.security_v2_enabled
        )
        if opted_in and not self._implicit_session:
            _LOGGER.debug(
                "%s: Skipping status handshake for protocol %s on %s"
                " (requires a bound FD50 device on 4.8 with Security V2 enabled)",
                self.address,
                self._protocol_version_str,
                self._write_char,
            )
        _LOGGER.debug(
            "%s: Device info: firmware %s, protocol %s, hardware %s,"
            " flags 0x%02x, bound %s, security %s, reported V2 supported %s,"
            " enabled %s",
            self.address,
            self._device_version,
            self._protocol_version_str,
            self._hardware_version,
            self._flags,
            self._is_bound,
            "v2" if self._security_v2_key is not None else "classic",
            security.security_v2 if security else "unknown",
            security.security_v2_enabled if security else "unknown",
        )

    def _handle_pair_response(self, data: bytes) -> int:
        """Handle FUN_SENDER_PAIR response: parse pairing status."""
        if len(data) != 1:
            raise TuyaBLEDataLengthError()
        result = data[0]
        if result == 2:
            _LOGGER.debug(
                "%s: Device is already paired",
                self.address,
            )
            result = 0
        self._is_paired = result == 0
        return result

    def _handle_device_status_response(self, data: bytes) -> int:
        """Handle FUN_SENDER_DEVICE_STATUS response: parse status code."""
        if len(data) != 1:
            raise TuyaBLEDataLengthError()
        return data[0]

    def _handle_time1_request(self, seq_num: int) -> None:
        """Handle FUN_RECEIVE_TIME1_REQ: respond with millisecond timestamp."""
        timestamp = int(time.time_ns() / 1000000)
        timezone = -int(time.timezone / 36)
        data = str(timestamp).encode() + pack(">h", timezone)
        self._track_send_response_task(
            asyncio.create_task(
                self._send_response(TuyaBLECode.FUN_RECEIVE_TIME1_REQ, data, seq_num)
            )
        )

    def _handle_time2_request(self, seq_num: int) -> None:
        """Handle FUN_RECEIVE_TIME2_REQ: respond with structured time fields."""
        time_str: time.struct_time = time.localtime()
        timezone = -int(time.timezone / 36)
        data = pack(
            ">BBBBBBBh",
            time_str.tm_year % 100,
            time_str.tm_mon,
            time_str.tm_mday,
            time_str.tm_hour,
            time_str.tm_min,
            time_str.tm_sec,
            time_str.tm_wday,
            timezone,
        )
        self._track_send_response_task(
            asyncio.create_task(
                self._send_response(TuyaBLECode.FUN_RECEIVE_TIME2_REQ, data, seq_num)
            )
        )

    def _handle_receive_dp(self, seq_num: int, data: bytes) -> None:
        """Handle FUN_RECEIVE_DP: parse datapoints and send ack."""
        self._parse_datapoints_v3(time.time(), 0, data, 0)
        self._track_send_response_task(
            asyncio.create_task(
                self._send_response(TuyaBLECode.FUN_RECEIVE_DP, bytes(0), seq_num)
            )
        )

    def _handle_receive_sign_dp(self, seq_num: int, data: bytes) -> None:
        """Handle FUN_RECEIVE_SIGN_DP: parse signed datapoints and send ack."""
        if len(data) < 3:
            raise TuyaBLEDataLengthError()
        dp_seq_num = int.from_bytes(data[:2], "big")
        flags = data[2]
        self._parse_datapoints_v3(time.time(), flags, data, 3)
        response = pack(">HBB", dp_seq_num, flags, 0)
        self._track_send_response_task(
            asyncio.create_task(
                self._send_response(TuyaBLECode.FUN_RECEIVE_SIGN_DP, response, seq_num)
            )
        )

    def _handle_receive_time_dp(self, seq_num: int, data: bytes) -> None:
        """Handle FUN_RECEIVE_TIME_DP: parse timestamped datapoints and send ack."""
        ts: float
        dp_pos: int
        ts, dp_pos = self._parse_timestamp(data, 0)
        self._parse_datapoints_v3(ts, 0, data, dp_pos)
        self._track_send_response_task(
            asyncio.create_task(
                self._send_response(TuyaBLECode.FUN_RECEIVE_TIME_DP, bytes(0), seq_num)
            )
        )

    def _handle_receive_sign_time_dp(self, seq_num: int, data: bytes) -> None:
        """Handle FUN_RECEIVE_SIGN_TIME_DP: parse signed timestamped datapoints."""
        if len(data) < 3:
            raise TuyaBLEDataLengthError()
        dp_seq_num = int.from_bytes(data[:2], "big")
        flags = data[2]
        # Keep the signed event time. Substituting the arrival time would make
        # a replayed unlock look like a press that is happening now.
        ts, dp_pos = self._parse_timestamp(data, 3)
        self._parse_datapoints_v3(ts, flags, data, dp_pos)
        response = pack(">HBB", dp_seq_num, flags, 0)
        self._track_send_response_task(
            asyncio.create_task(
                self._send_response(
                    TuyaBLECode.FUN_RECEIVE_SIGN_TIME_DP, response, seq_num
                )
            )
        )

    def _read_v4_report_header(self, code: TuyaBLECode, data: bytes) -> bytes:
        """Log a protocol-4 DP report and return its validated header."""
        if self._datapoints.sensitive_ids:
            # The report may carry a credential-bearing data point.
            _LOGGER.debug(
                "%s: Received %s payload: %d byte(s)",
                self.address,
                code.name,
                len(data),
            )
        else:
            _LOGGER.debug(
                "%s: Received %s payload: %s", self.address, code.name, data.hex()
            )
        if len(data) < V4_REPORT_HEADER_LENGTH:
            raise TuyaBLEDataLengthError()
        if data[0] != V4_REPORT_VERSION:
            raise TuyaBLEDataFormatError()
        return data[:V4_REPORT_HEADER_LENGTH]

    def _ack_v4_report(self, code: TuyaBLECode, header: bytes, seq_num: int) -> None:
        """Acknowledge a protocol-4 DP report unless the device opted out.

        The acknowledgement echoes the report header (version, sequence number,
        type and mode) followed by a status byte; firmware ignores any other
        length.
        """
        if header[V4_REPORT_TYPE_POS] & V4_REPORT_NO_RESPONSE:
            _LOGGER.debug(
                "%s: %s #%s needs no acknowledgement", self.address, code.name, seq_num
            )
            return
        response = header + bytes((V4_REPORT_ACK_SUCCESS,))
        self._track_send_response_task(
            asyncio.create_task(self._send_response(code, response, seq_num))
        )

    def _handle_receive_dp_v4(self, seq_num: int, data: bytes) -> None:
        """Handle FUN_RECEIVE_DP_V4: parse datapoints and send ack."""
        code = TuyaBLECode.FUN_RECEIVE_DP_V4
        header = self._read_v4_report_header(code, data)
        self._parse_datapoints_v4(time.time(), data, V4_REPORT_HEADER_LENGTH)
        self._ack_v4_report(code, header, seq_num)

    def _handle_receive_time_dp_v4(self, seq_num: int, data: bytes) -> None:
        """Handle FUN_RECEIVE_TIME_DP_V4: parse timestamped datapoints and ack."""
        code = TuyaBLECode.FUN_RECEIVE_TIME_DP_V4
        header = self._read_v4_report_header(code, data)
        ts, dp_pos = self._parse_timestamp(data, V4_REPORT_HEADER_LENGTH)
        self._parse_datapoints_v4(ts, data, dp_pos)
        self._ack_v4_report(code, header, seq_num)

    def _resolve_expected_response(self, response_to: int, result: int) -> None:
        """Resolve or reject a pending response future."""
        if response_to == 0:
            return
        future = self._input_expected_responses.pop(response_to, None)
        self._input_expected_codes.pop(response_to, None)
        # A waiter that timed out or was cancelled may still be awaiting its
        # cleanup; a late response to it must not break the parser.
        if future is None or future.done():
            return
        _LOGGER.debug(
            "%s: Received expected response to #%s, result: %s",
            self.address,
            response_to,
            result,
        )
        if result == 0:
            future.set_result(result)
        else:
            future.set_exception(TuyaBLEDeviceError(result))

    def _clean_input(self) -> None:
        """Reset the input buffer and expected packet counter."""
        self._input_buffer = None
        self._input_expected_packet_num = 0
        self._input_expected_length = 0
        self._input_reassembly_deadline = 0.0

    def _parse_input(self) -> None:
        """Decrypt and process the buffered input packet."""
        raw = self._decrypt_input()
        result = self._validate_and_parse_packet(raw)
        if result is None:
            return
        seq_num, response_to, code, data = result
        if response_to != 0:
            _LOGGER.debug(
                "%s: Received: #%s %s, response to #%s",
                self.address,
                seq_num,
                code.name,
                response_to,
            )
        else:
            _LOGGER.debug(
                "%s: Received: #%s %s",
                self.address,
                seq_num,
                code.name,
            )
        self._handle_command_or_response(seq_num, response_to, code, data)

    def _decrypt_input(self) -> bytes:
        """Decrypt the input buffer and return raw bytes."""
        if not self._input_buffer:
            raise TuyaBLEDataFormatError()
        security_flag = self._input_buffer[0]
        if (
            self._implicit_session
            and self._session_key is not None
            and security_flag != SECURITY_FLAG_V2_SESSION
        ):
            raise TuyaBLEDataFormatError()
        key = self._get_key(security_flag)
        iv = self._input_buffer[1:17]
        encrypted = self._input_buffer[17:]
        self._clean_input()
        cipher = AES.new(key, AES.MODE_CBC, iv)  # noqa: S5542
        raw: bytes = cipher.decrypt(encrypted)
        return raw

    def _validate_and_parse_packet(
        self, raw: bytes
    ) -> tuple[int, int, TuyaBLECode, bytes] | None:
        """Validate a decrypted packet: check length, CRC, and extract fields."""
        if len(raw) < 12:
            raise TuyaBLEDataLengthError()
        seq_num, response_to, _code, length = unpack(">IIHH", raw[:12])

        data_end_pos = length + 12
        if len(raw) < data_end_pos + 2:
            raise TuyaBLEDataLengthError()
        # The CRC is the only integrity check this protocol has: the security
        # flag and IV sit outside the payload and are not covered by it.
        calc_crc = self._calc_crc16(raw[:data_end_pos])
        (data_crc,) = unpack(
            ">H",
            raw[data_end_pos : data_end_pos + 2],  # fmt: skip
        )
        if calc_crc != data_crc:
            raise TuyaBLEDataCRCError()
        data = raw[12:data_end_pos]

        try:
            code = TuyaBLECode(_code)
        except ValueError:
            _LOGGER.debug(
                "%s: Received unknown message: #%s %x, response to #%s, data %s",
                self.address,
                seq_num,
                _code,
                response_to,
                data.hex(),
            )
            return None
        return seq_num, response_to, code, data
