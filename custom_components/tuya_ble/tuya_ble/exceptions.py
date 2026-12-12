"""Exceptions raised by the Tuya BLE protocol library."""

from __future__ import annotations

from typing import Literal

from bleak_retry_connector import BLEAK_RETRY_EXCEPTIONS


class TuyaBLEError(Exception):
    """Base class for Tuya BLE errors."""


class TuyaBLEEnumValueError(TuyaBLEError):
    """Raised when value assigned to DP_ENUM datapoint has unexpected type."""

    def __init__(self) -> None:
        super().__init__("Value of DP_ENUM datapoint must be unsigned integer")


class TuyaBLEDataFormatError(TuyaBLEError):
    """Raised when data in Tuya BLE structures formatted in wrong way."""

    def __init__(self) -> None:
        super().__init__("Incoming packet is formatted in wrong way")


class TuyaBLEDataCRCError(TuyaBLEError):
    """Raised when data packet has invalid CRC."""

    def __init__(self) -> None:
        super().__init__("Incoming packet has invalid CRC")


class TuyaBLEDataLengthError(TuyaBLEError):
    """Raised when data packet has invalid length."""

    def __init__(self) -> None:
        super().__init__("Incoming packet has invalid length")


class TuyaBLEOutgoingDataLengthError(TuyaBLEError):
    """Raised when an outgoing datapoint does not fit its protocol envelope.

    The v3 envelope encodes each datapoint as ``(dp_id, dp_type, length)`` in
    three single-byte fields, so both the id and the serialized value are capped
    at 255. Validating up front keeps ``struct.error`` out of the entity layer.
    Protocol 4 uses the same ID limit and a two-byte value length.
    """

    def __init__(
        self,
        dp_id: int,
        protocol: int = 3,
        *,
        kind: Literal["id", "payload"] | None = None,
    ) -> None:
        if kind == "id":
            message = (
                f"Outgoing datapoint ID {dp_id} is outside the supported range "
                f"0-255 for the v{protocol} protocol envelope"
            )
        elif kind == "payload":
            message = (
                "Outgoing aggregate payload length exceeds the maximum of "
                f"65535 bytes for the v{protocol} protocol envelope "
                f"while encoding datapoint {dp_id}"
            )
        else:
            limit = 65535 if protocol == 4 else 255
            message = (
                f"Outgoing datapoint {dp_id} exceeds the maximum id or value length "
                f"of {limit} bytes for the v{protocol} protocol envelope"
            )
        super().__init__(message)


class TuyaBLEDeviceError(TuyaBLEError):
    """Raised when Tuya BLE device returned error in response to command."""

    _MESSAGE = "BLE device returned error code {code}"

    def __init__(self, code: int) -> None:
        super().__init__(self._MESSAGE.format(code=code))


class TuyaBLEConnectionLostError(TuyaBLEDeviceError):
    """Raised when the BLE link drops before an awaited response arrives.

    Deliberately a subclass of TuyaBLEDeviceError: callers already handle a
    failed command exchange through that type (for example the authenticated
    probe classifies a dropped PAIR as retryable), and a lost link must keep
    reaching those recovery paths. Only the message differs, so a log never
    reads like a code the device reported.
    """

    _MESSAGE = "BLE connection lost before the device responded"

    def __init__(self) -> None:
        # _MESSAGE renders no code; the argument only satisfies the inherited
        # constructor contract that keeps this a TuyaBLEDeviceError.
        super().__init__(0)


class TuyaBLEResponseTimeoutError(TuyaBLEError):
    """Raised when a sent packet gets no response before the timeout.

    The transport already logs the sequence number, command and RSSI for the
    timeout; this carries the failure out of `_send_packet` so callers react
    instead of treating an unconfirmed packet as delivered — the datapoint
    rollback path relies on it to restore local values after a write the
    device never acknowledged.
    """

    def __init__(self, command: str) -> None:
        super().__init__(
            f"Timed out waiting for a response from the device to {command}"
        )


# BLEAK_RETRY_EXCEPTIONS includes AttributeError, which would otherwise make a
# programming error (typo'd attribute, missing Protocol member, None access)
# look like a transient BLE failure and be retried silently. Excluding it keeps
# real bugs visible instead of presenting them as a flaky device.
BLEAK_EXCEPTIONS = (
    *(err for err in BLEAK_RETRY_EXCEPTIONS if err is not AttributeError),
    OSError,
)

BLE_CONNECTION_EXCEPTIONS = (TuyaBLEError, *BLEAK_EXCEPTIONS)
