"""Tuya BLE data point classes."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import logging
from struct import error as struct_error
from struct import pack
import time
from typing import TYPE_CHECKING

from .const import MAX_INPUT_LENGTH, TuyaBLEDataPointType
from .exceptions import (
    BLE_CONNECTION_EXCEPTIONS,
    TuyaBLEDataFormatError,
    TuyaBLEEnumValueError,
)

if TYPE_CHECKING:
    from .base import TuyaBLEDevice

_LOGGER = logging.getLogger(__name__)

TuyaBLEDataPointValue = bytes | bytearray | memoryview | bool | int | str

# Logged in place of the value of a data point that carries a credential.
REDACTED_VALUE = "<redacted>"

# A single packet can hold up to MAX_INPUT_LENGTH bytes of datapoints; the
# smallest v3 entry is a three-byte header with a zero-length value, so that
# many reports may arrive in one batch. Retain them all, with a little
# headroom, before trimming older history.
_REPORT_LOG_LIMIT = MAX_INPUT_LENGTH // 3 + 1


@dataclass(frozen=True)
class TuyaBLEReport:
    """Immutable snapshot of one device report, taken before the next arrives."""

    dp_id: int
    dp_type: TuyaBLEDataPointType
    report_revision: int
    reported_value: bytes | bool | int | str | None


@dataclass
class _ReportWaiter:
    """A pending wait for a report newer than a known revision."""

    after_revision: int
    future: asyncio.Future[TuyaBLEReport]


class TuyaBLEDataPoint:
    """Represents a single data point from a Tuya BLE device."""

    def __init__(
        self,
        owner: TuyaBLEDataPoints,
        dp_id: int,
        timestamp: float,
        flags: int,
        dp_type: TuyaBLEDataPointType,
        value: bytes | bool | int | str,
        raw_value: bytes | None = None,
        *,
        reported: bool = True,
    ) -> None:
        self._owner = owner
        self._id = dp_id
        self._value = value
        self._changed_by_device = False
        self._raw_value = raw_value
        self._revision = 0
        self._report_revision = 0
        self._reported_value: bytes | bool | int | str | None = None
        self._reports: deque[TuyaBLEReport] = deque(maxlen=_REPORT_LOG_LIMIT)
        self.update_from_device(timestamp, flags, dp_type, value, raw_value)
        if not reported:
            # Created locally, e.g. to send a write: no report has arrived yet.
            self._report_revision = 0
            self._reported_value = None
            self._reports.clear()

    def update_from_device(
        self,
        timestamp: float,
        flags: int,
        dp_type: TuyaBLEDataPointType,
        value: bytes | bool | int | str,
        raw_value: bytes | None = None,
    ) -> None:
        """Update the data point value from a device update.

        `raw_value` is the exact payload the device sent, kept verbatim so the
        original width and leading zero bytes survive decoding. It is only
        meaningful for values received from the device; a local write leaves
        the previous snapshot untouched and `get_value()` must not be used to
        reconstruct it, since it re-serializes with a different width.
        """
        self._timestamp = timestamp
        self._flags = flags
        self._type = dp_type
        self._changed_by_device = self._value != value
        if self._changed_by_device:
            _LOGGER.debug(
                "Data point %s changed by device: %s -> %s (%s)",
                self._id,
                self._owner.loggable(self._id, self._value),
                self._owner.loggable(self._id, value),
                dp_type,
            )
        self._value = value
        self._reported_value = value
        self._raw_value = raw_value
        self._revision += 1
        self._report_revision += 1
        # Snapshot the immutable facts of this report before any later report
        # in the same packet overwrites the shared datapoint object.
        self._reports.append(
            TuyaBLEReport(
                dp_id=self._id,
                dp_type=dp_type,
                report_revision=self._report_revision,
                reported_value=value,
            )
        )

    @staticmethod
    def _pack_enum(value: int) -> bytes:
        """Pack an enum value using the narrowest integer width that fits."""
        if value > 0xFFFF:
            return pack(">I", value)
        if value > 0xFF:
            return pack(">H", value)
        return pack(">B", value)

    def get_value(self) -> bytes:
        """Return the serialized value as bytes."""
        result = b""
        match self._type:
            case TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP:
                if not isinstance(self._value, bytes):
                    raise TuyaBLEDataFormatError()
                result = self._value
            case TuyaBLEDataPointType.DT_BOOL:
                result = pack(">B", 1 if self._value else 0)
            case TuyaBLEDataPointType.DT_VALUE:
                if not isinstance(self._value, int):
                    raise TuyaBLEDataFormatError()
                result = pack(">i", self._value)
            case TuyaBLEDataPointType.DT_ENUM:
                if not isinstance(self._value, int):
                    raise TuyaBLEDataFormatError()
                result = self._pack_enum(self._value)
            case TuyaBLEDataPointType.DT_STRING:
                if not isinstance(self._value, str):
                    raise TuyaBLEDataFormatError()
                result = self._value.encode()
            case _:
                _LOGGER.warning(
                    "Unhandled data point type %s for data point %s, "
                    "serializing to empty value",
                    self._type,
                    self._id,
                )
        return result

    @property
    def dp_id(self) -> int:
        """Return the data point identifier."""
        return self._id

    @property
    def timestamp(self) -> float:
        """Return the timestamp of the last update."""
        return self._timestamp

    @property
    def flags(self) -> int:
        """Return the data point flags."""
        return self._flags

    @property
    def dp_type(self) -> TuyaBLEDataPointType:
        """Return the data point type."""
        return self._type

    @property
    def value(self) -> bytes | bool | int | str:
        """Return the current value."""
        return self._value

    @property
    def raw_value(self) -> bytes | None:
        """Return the exact bytes last received from the device, if any.

        The same `TuyaBLEDataPoint` object is reused across updates, so this is
        always the most recently *received* payload and is not affected by
        local writes. It is `None` when the data point has not been updated
        from a device report.
        """
        return self._raw_value

    @property
    def changed_by_device(self) -> bool:
        """Return whether the value was changed by the device."""
        return self._changed_by_device

    @property
    def revision(self) -> int:
        """Return a counter that changes on every value update.

        Bumped by device reports and local writes alike, so a write pending
        against the device can tell whether anything — a report arriving
        mid-send, a concurrent write — has touched its data point since it
        applied its own value.
        """
        return self._revision

    @property
    def report_revision(self) -> int:
        """Return the device-update counter, including equal-valued reports.

        Local writes and rollback do not advance this counter, and a data
        point created locally by ``get_or_create`` starts at zero. Consumers can
        distinguish a fresh report from a locally assigned value without
        relying on value inequality or wall-clock timestamps.
        """
        return self._report_revision

    @property
    def reported_value(self) -> bytes | bool | int | str | None:
        """Return the value the device last reported, ignoring local writes.

        ``value`` holds an optimistic local write as soon as it is applied;
        this keeps what the device itself last sent, or None when the data
        point was created locally and the device has not reported it yet.
        """
        return self._reported_value

    @property
    def reports(self) -> tuple[TuyaBLEReport, ...]:
        """Return immutable snapshots of the most recent device reports.

        Each entry keeps its own revision, type and value, so multiple reports
        for one data point in a single packet are all visible to consumers.
        """
        return tuple(self._reports)

    def set_value_no_notify(self, value: TuyaBLEDataPointValue) -> None:
        """Set the value without sending an update to the device."""
        match self._type:
            case TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP:
                if not isinstance(value, bytes | bytearray | memoryview):
                    raise TuyaBLEDataFormatError()
                self._value = bytes(value)
            case TuyaBLEDataPointType.DT_BOOL:
                if not isinstance(value, int):
                    raise TuyaBLEDataFormatError()
                self._value = bool(value)
            case TuyaBLEDataPointType.DT_VALUE:
                int_value = int(value)
                try:
                    pack(">i", int_value)
                except struct_error:
                    # get_value() serialises DT_VALUE as a signed 32-bit int,
                    # so an out-of-range value would only blow up mid-send —
                    # after being applied optimistically and outside the
                    # exceptions the rollback handler catches.
                    raise TuyaBLEDataFormatError() from None
                self._value = int_value
            case TuyaBLEDataPointType.DT_ENUM:
                self._set_enum_value(value)
            case TuyaBLEDataPointType.DT_STRING:
                self._value = str(value)
        self._changed_by_device = False
        self._revision += 1
        _LOGGER.debug(
            "Data point %s set locally without notifying the device: %s",
            self._id,
            self._owner.loggable(self._id, self._value),
        )

    async def set_value(self, value: TuyaBLEDataPointValue) -> None:
        """Set the data point value and send the update to the device.

        The value is applied optimistically inside the owner's
        `apply_with_rollback`: if the send fails, the previous value is
        restored instead of the entity continuing to report a write the device
        never accepted. The owner serializes writes, so this cannot overlap
        another one and snapshot its unconfirmed value.
        """
        async with self._owner.apply_with_rollback([(self, value)]):
            await self._owner.update_from_user(self._id)

    async def toggle(self) -> None:
        """Invert the boolean value and send it, rolling back on failure.

        The current value is read only once the owner's write lock is held:
        `apply_with_rollback` consumes its updates inside that lock, so the
        generator below runs after any earlier write has been applied or
        rolled back. Overlapping toggles therefore each invert the latest
        value instead of all inverting the same stale one.
        """

        def updates() -> Iterator[tuple[TuyaBLEDataPoint, TuyaBLEDataPointValue]]:
            yield self, not bool(self._value)

        async with self._owner.apply_with_rollback(updates()):
            await self._owner.update_from_user(self._id)

    def _set_enum_value(self, value: TuyaBLEDataPointValue) -> None:
        """Set an enum value, accepting both integer indices and string values."""
        if isinstance(value, int):
            if value >= 0:
                self._value = value
                _LOGGER.debug("Data point %s enum set from int: %s", self._id, value)
            else:
                raise TuyaBLEEnumValueError()
        elif isinstance(value, str):
            try:
                int_val = int(value)
                if int_val >= 0:
                    self._value = int_val
                    _LOGGER.debug(
                        "Data point %s enum set from numeric string: %s",
                        self._id,
                        value,
                    )
                else:
                    raise TuyaBLEEnumValueError()
            except ValueError:
                self._value = value
                _LOGGER.debug(
                    "Data point %s enum set from name string: %s", self._id, value
                )
        else:
            raise TuyaBLEEnumValueError()


class TuyaBLEDataPoints:
    """Collection of data points for a Tuya BLE device."""

    def __init__(self, owner: TuyaBLEDevice) -> None:
        self._owner = owner
        self._datapoints: dict[int, TuyaBLEDataPoint] = {}
        # Serializes writes: a second write must not snapshot the first one's
        # unconfirmed optimistic value (issue #116).
        self._write_lock = asyncio.Lock()
        # One-shot waits for the next device report on a data point, keyed by
        # dp id. They observe reports, never local writes.
        self._report_waiters: dict[int, list[_ReportWaiter]] = {}
        self._sensitive_ids: frozenset[int] = frozenset()

    @property
    def sensitive_ids(self) -> frozenset[int]:
        """Data point ids whose values carry credentials and are never logged."""
        return self._sensitive_ids

    @sensitive_ids.setter
    def sensitive_ids(self, dp_ids: Iterable[int]) -> None:
        self._sensitive_ids = frozenset(dp_ids)

    def loggable(self, dp_id: int, value: object) -> object:
        """Return *value* for a log line, or a placeholder for a sensitive id."""
        return REDACTED_VALUE if dp_id in self._sensitive_ids else value

    def __len__(self) -> int:
        return len(self._datapoints)

    def __getitem__(self, key: int) -> TuyaBLEDataPoint | None:
        return self._datapoints.get(key)

    def values(self) -> Iterable[TuyaBLEDataPoint]:
        """Iterate over every data point known so far, in dp id order."""
        return [self._datapoints[dp_id] for dp_id in sorted(self._datapoints)]

    def has_id(self, dp_id: int, dp_type: TuyaBLEDataPointType | None = None) -> bool:
        """Check if a data point with the given ID exists."""
        return (dp_id in self._datapoints) and (
            (dp_type is None) or (self._datapoints[dp_id].dp_type == dp_type)
        )

    def get_or_create(
        self,
        dp_id: int,
        dp_type: TuyaBLEDataPointType,
        value: bytes | bool | int | str | None = None,
    ) -> TuyaBLEDataPoint:
        """Return an existing data point or create a new one."""
        datapoint = self._datapoints.get(dp_id)
        if datapoint:
            return datapoint
        _LOGGER.debug("Creating new data point %s (%s)", dp_id, dp_type)
        datapoint = TuyaBLEDataPoint(
            self,
            dp_id,
            time.time(),
            0,
            dp_type,
            b"" if value is None else value,
            reported=False,
        )
        self._datapoints[dp_id] = datapoint
        return datapoint

    def update_from_device(
        self,
        dp_id: int,
        timestamp: float,
        flags: int,
        dp_type: TuyaBLEDataPointType,
        value: bytes | bool | int | str,
        raw_value: bytes | None = None,
    ) -> TuyaBLEDataPoint:
        """Update or create a data point from a device update, returning it."""
        dp = self._datapoints.get(dp_id)
        if dp:
            dp.update_from_device(timestamp, flags, dp_type, value, raw_value)
        else:
            _LOGGER.debug("Data point %s created from device update", dp_id)
            dp = TuyaBLEDataPoint(
                self, dp_id, timestamp, flags, dp_type, value, raw_value
            )
            self._datapoints[dp_id] = dp
        self._resolve_report_waiters(dp)
        return dp

    def _resolve_report_waiters(self, datapoint: TuyaBLEDataPoint) -> None:
        """Resolve waits satisfied by the newest report of *datapoint*."""
        waiters = self._report_waiters.get(datapoint.dp_id)
        if not waiters:
            return
        report = datapoint.reports[-1]
        for waiter in waiters:
            # A waiter stays registered until its caller resumes, so a second
            # report in the same batch must not resolve it again.
            if waiter.future.done():
                continue
            waiter.future.set_result(report)

    async def async_wait_for_report(
        self,
        dp_id: int,
        *,
        after_revision: int = 0,
    ) -> TuyaBLEReport:
        """Wait for a device report on *dp_id* newer than *after_revision*.

        Local writes never advance the report revision, so a caller can
        snapshot it before sending a command and then wait for the device's
        reply without matching its own optimistic value. A report that already
        arrived (for example while the command was being sent) is returned
        immediately. The wait is deregistered when it is resolved, times out
        or is cancelled, so no waiter outlives its caller.
        """
        datapoint = self._datapoints.get(dp_id)
        if datapoint is not None:
            # Oldest first: a later unrelated reply must not raise the revision
            # past an earlier reply the caller has not consumed yet.
            for report in datapoint.reports:
                if report.report_revision > after_revision:
                    return report
        waiter = _ReportWaiter(
            after_revision, asyncio.get_running_loop().create_future()
        )
        self._report_waiters.setdefault(dp_id, []).append(waiter)
        try:
            return await waiter.future
        finally:
            waiters = self._report_waiters.get(dp_id)
            if waiters is not None:
                waiters.remove(waiter)
                if not waiters:
                    del self._report_waiters[dp_id]

    async def update_from_user(self, dp_id: int) -> None:
        """Handle a user-initiated data point update."""
        _LOGGER.debug("Data point %s sent immediately", dp_id)
        await self._owner.send_datapoints([dp_id])

    @asynccontextmanager
    async def apply_with_rollback(
        self,
        updates: Iterable[tuple[TuyaBLEDataPoint, TuyaBLEDataPointValue]]
        | Callable[[], Iterable[tuple[TuyaBLEDataPoint, TuyaBLEDataPointValue]]],
    ) -> AsyncIterator[None]:
        """Apply `updates` locally and undo them if the block fails.

        Local values are applied optimistically, before the device has accepted
        them, so a failed block would otherwise leave Home Assistant reporting
        what the device never had. Both write paths — the single-DP
        `TuyaBLEDataPoint.set_value` and the device's bulk
        `set_multiple_values` — run inside this block so they roll back
        identically.

        The whole apply → send → rollback sequence runs under a per-device
        lock, so writes never overlap: the snapshot a write restores is always
        taken while no other write is pending, and a failed write can never
        restore an earlier failed write's optimistic value. The revision check
        below still matters for the one thing that *can* change a value
        mid-send — a device report.

        Any failure the caller sees — a rejected or unacknowledged send, a
        value that cannot be coerced, or a write cancelled mid-send —
        restores every value this block applied and then propagates, so a
        batch is never left half-applied. Data points changed again while the
        block ran (a device report arriving mid-send) keep their newer value
        instead of being reset to the stale snapshot.

        Cancellation is treated as a failure on purpose: the send never
        completed, so the optimistic value is unconfirmed, and leaving it in
        place would let the next write snapshot it — the same stale value
        this lock exists to prevent.

        If *updates* is a callable, it is invoked inside the lock and must
        return the iterable of updates. This allows the caller to build the
        update list based on the confirmed device state (``reported_value``)
        without a lock gap.
        """
        async with self._write_lock:
            if callable(updates):
                updates = updates()
            applied: list[tuple[TuyaBLEDataPoint, bytes | bool | int | str, int]] = []
            try:
                for dp, value in updates:
                    previous = dp.value
                    dp.set_value_no_notify(value)
                    applied.append((dp, previous, dp.revision))
                yield
            except BLE_CONNECTION_EXCEPTIONS + (
                ValueError,
                TypeError,
                asyncio.CancelledError,
            ):
                reverted: list[int] = []
                kept: list[int] = []
                for dp, previous, revision in applied:
                    if dp.revision != revision:
                        kept.append(dp.dp_id)
                        continue
                    dp.set_value_no_notify(previous)
                    reverted.append(dp.dp_id)
                if reverted:
                    _LOGGER.warning(
                        "%s: Update of datapoints %s failed, local values reverted",
                        self._owner.address,
                        reverted,
                    )
                if kept:
                    _LOGGER.debug(
                        "%s: Datapoints %s changed while the update was pending, "
                        "keeping the newer values",
                        self._owner.address,
                        kept,
                    )
                raise
