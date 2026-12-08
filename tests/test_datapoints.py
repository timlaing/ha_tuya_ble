"""Unit tests for the Tuya BLE data point classes."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError
import pytest

from custom_components.tuya_ble.tuya_ble.const import TuyaBLEDataPointType
from custom_components.tuya_ble.tuya_ble.datapoints import (
    TuyaBLEDataPoint,
    TuyaBLEDataPoints,
)
from custom_components.tuya_ble.tuya_ble.exceptions import (
    TuyaBLEDataFormatError,
    TuyaBLEEnumValueError,
)
from tests.conftest import FakeDatapointsOwner


def make_dp(
    owner: TuyaBLEDataPoints,
    dp_id: int = 1,
    dp_type: TuyaBLEDataPointType = TuyaBLEDataPointType.DT_RAW,
    value: bytes | bool | int | str | None = None,
) -> TuyaBLEDataPoint:
    """Build a TuyaBLEDataPoint wired to the given owner."""
    return TuyaBLEDataPoint(
        owner,
        dp_id,
        timestamp=1.0,
        flags=0,
        dp_type=dp_type,
        value=value if value is not None else b"",
    )


def test_properties(datapoints: TuyaBLEDataPoints) -> None:
    """Assert the data point exposes its stored properties."""
    dp = make_dp(datapoints, dp_id=7, dp_type=TuyaBLEDataPointType.DT_BOOL, value=True)
    assert dp.dp_id == 7
    assert dp.timestamp == 1.0
    assert dp.flags == 0
    assert dp.dp_type == TuyaBLEDataPointType.DT_BOOL
    assert dp.value is True
    assert dp.changed_by_device is False


def test_report_revision_counts_repeated_reports_not_local_writes(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """Report freshness is independent of equality, timestamps and local intent."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value=1)
    initial = dp.report_revision
    dp.set_value_no_notify(0)
    assert dp.report_revision == initial
    dp.update_from_device(1.0, 0, TuyaBLEDataPointType.DT_ENUM, 1)
    assert dp.report_revision == initial + 1
    dp.update_from_device(1.0, 0, TuyaBLEDataPointType.DT_ENUM, 1)
    assert dp.report_revision == initial + 2
    assert not dp.changed_by_device
    dp.set_value_no_notify(0)
    assert dp.report_revision == initial + 2


def test_locally_created_datapoint_has_no_report(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """A data point created for a write is not mistaken for a device report."""
    dp = datapoints.get_or_create(9, TuyaBLEDataPointType.DT_ENUM, 1)
    assert dp.report_revision == 0
    assert dp.reported_value is None
    datapoints.update_from_device(9, 1.0, 0, TuyaBLEDataPointType.DT_ENUM, 1)
    assert dp.report_revision == 1
    assert dp.reported_value == 1


def test_reported_value_ignores_local_writes(datapoints: TuyaBLEDataPoints) -> None:
    """A local write changes ``value`` but not the last reported value."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value=0)
    assert dp.reported_value == 0
    dp.set_value_no_notify(1)
    assert dp.value == 1
    assert dp.reported_value == 0
    dp.update_from_device(2.0, 0, TuyaBLEDataPointType.DT_ENUM, 1)
    assert dp.reported_value == 1


@pytest.mark.parametrize("failure", [BleakError(), asyncio.CancelledError()])
async def test_report_revision_is_unchanged_by_failed_local_write(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
    failure: BaseException,
) -> None:
    """Rollback and cancellation change local revisions, not report revisions."""
    dp = datapoints.get_or_create(1, TuyaBLEDataPointType.DT_ENUM, 1)
    before = dp.report_revision
    with (
        patch.object(
            datapoints_owner, "send_datapoints", new=AsyncMock(side_effect=failure)
        ),
        pytest.raises(type(failure)),
    ):
        await dp.set_value(0)
    assert dp.value == 1
    assert dp.report_revision == before


def test_update_from_device_changed(datapoints: TuyaBLEDataPoints) -> None:
    """Assert a device update changes the value and flags."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_BOOL, value=False)
    dp.update_from_device(5.0, 1, TuyaBLEDataPointType.DT_BOOL, True)
    assert dp.timestamp == 5.0
    assert dp.flags == 1
    assert dp.value is True
    assert dp.changed_by_device is True


def test_update_from_device_unchanged(datapoints: TuyaBLEDataPoints) -> None:
    """Assert an equal device update does not mark the value as changed."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_BOOL, value=True)
    dp.update_from_device(5.0, 1, TuyaBLEDataPointType.DT_BOOL, True)
    assert dp.changed_by_device is False


def test_constructor_uses_update_from_device(datapoints: TuyaBLEDataPoints) -> None:
    """Assert the constructor applies the update_from_device logic."""
    dp = TuyaBLEDataPoint(datapoints, 1, 2.0, 3, TuyaBLEDataPointType.DT_VALUE, 42)
    assert dp.timestamp == 2.0
    assert dp.flags == 3
    assert dp.value == 42


@pytest.mark.parametrize(
    ("dp_type", "value", "expected"),
    [
        (TuyaBLEDataPointType.DT_RAW, b"\x01\x02", b"\x01\x02"),
        (TuyaBLEDataPointType.DT_BITMAP, b"\xff\x00", b"\xff\x00"),
        (TuyaBLEDataPointType.DT_BOOL, True, b"\x01"),
        (TuyaBLEDataPointType.DT_BOOL, False, b"\x00"),
        (TuyaBLEDataPointType.DT_VALUE, 0, b"\x00\x00\x00\x00"),
        (TuyaBLEDataPointType.DT_VALUE, -1, b"\xff\xff\xff\xff"),
        (TuyaBLEDataPointType.DT_VALUE, 258, b"\x00\x00\x01\x02"),
        (TuyaBLEDataPointType.DT_ENUM, 1, b"\x01"),
        (TuyaBLEDataPointType.DT_ENUM, 0x0100, b"\x01\x00"),
        (TuyaBLEDataPointType.DT_ENUM, 0x010000, b"\x00\x01\x00\x00"),
        (TuyaBLEDataPointType.DT_STRING, "hi", b"hi"),
    ],
)
def test_get_value(
    datapoints: TuyaBLEDataPoints,
    dp_type: TuyaBLEDataPointType,
    value: bytes | bool | int | str,
    expected: bytes,
) -> None:
    """Assert get_value serializes each data point type to bytes."""
    dp = make_dp(datapoints, dp_type=dp_type, value=value)
    assert dp.get_value() == expected


@pytest.mark.parametrize(
    ("dp_type", "value", "expected"),
    [
        (TuyaBLEDataPointType.DT_RAW, b"\x01", b"\x01"),
        (TuyaBLEDataPointType.DT_RAW, bytearray(b"\x02"), b"\x02"),
        (TuyaBLEDataPointType.DT_BITMAP, b"\x01", b"\x01"),
        (TuyaBLEDataPointType.DT_BOOL, 1, True),
        (TuyaBLEDataPointType.DT_BOOL, 0, False),
        (TuyaBLEDataPointType.DT_VALUE, "42", 42),
        (TuyaBLEDataPointType.DT_ENUM, "3", 3),
        (TuyaBLEDataPointType.DT_STRING, 42, "42"),
    ],
)
async def test_set_value(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
    dp_type: TuyaBLEDataPointType,
    value: bytes | str | int | bool,
    expected: bytes | str | int | bool,
) -> None:
    """Assert set_value coerces the value and sends the data point id."""
    dp = make_dp(datapoints, dp_type=dp_type, value=b"\x00")
    await dp.set_value(value)
    assert dp.value == expected
    assert dp.changed_by_device is False
    assert datapoints_owner.sent == [[dp.dp_id]]


async def test_set_value_enum_negative_raises(datapoints: TuyaBLEDataPoints) -> None:
    """Assert a negative enum value raises TuyaBLEEnumValueError."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value=1)
    with pytest.raises(TuyaBLEEnumValueError):
        await dp.set_value(-1)


async def test_set_value_reverts_local_value_when_send_fails(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed send must roll the local value back, not leave it optimistic."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_BOOL, value=False)
    send = AsyncMock(side_effect=BleakError())

    with (
        patch.object(datapoints_owner, "send_datapoints", new=send),
        caplog.at_level(logging.WARNING),
        pytest.raises(BleakError),
    ):
        await dp.set_value(True)

    assert dp.value is False
    assert dp.changed_by_device is False
    send.assert_awaited_once_with([1])
    assert "Update of datapoints [1] failed, local values reverted" in caplog.text


async def test_set_value_keeps_device_report_arriving_during_failed_send(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A report landing mid-send wins over the rollback's stale snapshot."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_VALUE, value=0)

    async def report_then_fail(_dp_ids: list[int]) -> None:
        dp.update_from_device(2.0, 0, TuyaBLEDataPointType.DT_VALUE, 7)
        raise BleakError()

    with (
        patch.object(datapoints_owner, "send_datapoints", new=report_then_fail),
        caplog.at_level(logging.DEBUG),
        pytest.raises(BleakError),
    ):
        await dp.set_value(42)

    assert dp.value == 7
    assert "Datapoints [1] changed while the update was pending" in caplog.text
    assert "local values reverted" not in caplog.text


async def test_set_value_keeps_concurrent_write_during_failed_send(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
) -> None:
    """A raw local mutation landing mid-send wins over the stale snapshot.

    Writes are serialized (issue #116), so a second `set_value` can no longer
    land here; `set_value_no_notify` stands in for any other mid-send change
    and keeps the revision-skip branch honest.
    """
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_VALUE, value=0)

    async def other_write_then_fail(_dp_ids: list[int]) -> None:
        dp.set_value_no_notify(9)
        raise BleakError()

    with (
        patch.object(datapoints_owner, "send_datapoints", new=other_write_then_fail),
        pytest.raises(BleakError),
    ):
        await dp.set_value(42)

    assert dp.value == 9


async def test_overlapping_failed_writes_restore_pre_write_value(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
) -> None:
    """Two overlapping failed writes must leave the value from before both.

    Before issue #116 the second write snapshotted the first write's
    optimistic value: both sends failed, the first rollback was skipped
    because the revision had moved, and the second restored the first
    write's value — one the device never had. Writes are serialized now, so
    the second write waits and both roll back to the original value.
    """
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_VALUE, value=0)
    in_send = asyncio.Event()
    fail = asyncio.Event()
    sent_values: list[bytes | bool | int | str] = []

    async def blocking_send(dp_ids: list[int]) -> None:
        datapoints_owner.sent.append(dp_ids)
        sent_values.append(dp.value)
        in_send.set()
        await fail.wait()
        raise BleakError()

    with patch.object(datapoints_owner, "send_datapoints", new=blocking_send):
        first = asyncio.create_task(dp.set_value(10))
        await in_send.wait()
        second = asyncio.create_task(dp.set_value(20))
        # The second write must queue behind the first, not snapshot it.
        for _ in range(3):
            await asyncio.sleep(0)
        assert dp.value == 10
        assert datapoints_owner.sent == [[1]]

        fail.set()
        with pytest.raises(BleakError):
            await first
        with pytest.raises(BleakError):
            await second

    assert dp.value == 0
    assert datapoints_owner.sent == [[1], [1]]
    # Both writes really applied their own value before sending: a queued
    # write that was silently dropped would only ever record [10].
    assert sent_values == [10, 20]


async def test_cancelled_write_rolls_back_optimistic_value(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
) -> None:
    """A write cancelled mid-send must not keep its optimistic value.

    The send never completed, so the value is unconfirmed; keeping it would
    hand the next write a stale snapshot — the very value the write lock
    exists to prevent (issue #116).
    """
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_VALUE, value=0)
    in_send = asyncio.Event()
    block = asyncio.Event()

    async def blocking_send(_dp_ids: list[int]) -> None:
        in_send.set()
        await block.wait()

    with patch.object(datapoints_owner, "send_datapoints", new=blocking_send):
        task = asyncio.create_task(dp.set_value(10))
        await in_send.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert dp.value == 0


async def test_set_value_rejects_out_of_range_dt_value(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
) -> None:
    """A DT_VALUE outside the signed 32-bit range must fail before it is applied.

    `get_value()` serialises DT_VALUE with `pack(">i", ...)`, so an
    out-of-range value would raise `struct.error` mid-send — an exception the
    rollback handler does not catch — and leave the optimistic value behind.
    """
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_VALUE, value=7)

    await dp.set_value(2**31 - 1)
    assert dp.value == 2**31 - 1

    with pytest.raises(TuyaBLEDataFormatError):
        await dp.set_value(2**31)

    assert dp.value == 2**31 - 1
    assert datapoints_owner.sent == [[1]]


def test_enum_positive_zero_set(datapoints: TuyaBLEDataPoints) -> None:
    """Assert the data point keeps its enum type after an update."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value=1)
    assert dp.dp_type == TuyaBLEDataPointType.DT_ENUM


def test_len_and_getitem(datapoints: TuyaBLEDataPoints) -> None:
    """Assert the collection supports len and missing-key lookups."""
    datapoints.get_or_create(1, TuyaBLEDataPointType.DT_BOOL)
    assert len(datapoints) == 1
    assert datapoints[1] is not None
    assert datapoints[99] is None


def test_get_or_create_existing(datapoints: TuyaBLEDataPoints) -> None:
    """Assert get_or_create returns the already-created data point."""
    first = datapoints.get_or_create(1, TuyaBLEDataPointType.DT_BOOL)
    second = datapoints.get_or_create(1, TuyaBLEDataPointType.DT_BOOL)
    assert first is second


def test_get_or_create_default_empty(datapoints: TuyaBLEDataPoints) -> None:
    """Assert a new data point defaults to an empty bytes value."""
    dp = datapoints.get_or_create(2, TuyaBLEDataPointType.DT_RAW)
    assert dp.value == b""


def test_get_or_create_with_value(datapoints: TuyaBLEDataPoints) -> None:
    """Assert a new data point with a given value stores that value."""
    dp = datapoints.get_or_create(3, TuyaBLEDataPointType.DT_BOOL, True)
    assert dp.value is True


def test_has_id(datapoints: TuyaBLEDataPoints) -> None:
    """Assert has_id matches on id alone or id plus type."""
    datapoints.get_or_create(1, TuyaBLEDataPointType.DT_BOOL)
    assert datapoints.has_id(1) is True
    assert datapoints.has_id(2) is False
    assert datapoints.has_id(1, TuyaBLEDataPointType.DT_BOOL) is True
    assert datapoints.has_id(1, TuyaBLEDataPointType.DT_VALUE) is False


def test_update_from_device_new(datapoints: TuyaBLEDataPoints) -> None:
    """Assert a device update for an unknown id creates a data point."""
    datapoints.update_from_device(5, 9.0, 2, TuyaBLEDataPointType.DT_VALUE, 33)
    dp = datapoints[5]
    assert dp is not None
    assert dp.value == 33
    assert dp.timestamp == 9.0
    assert dp.flags == 2


def test_update_from_device_existing(datapoints: TuyaBLEDataPoints) -> None:
    """Assert a device update for a known id replaces its value."""
    datapoints.update_from_device(5, 9.0, 2, TuyaBLEDataPointType.DT_VALUE, 33)
    datapoints.update_from_device(5, 10.0, 3, TuyaBLEDataPointType.DT_VALUE, 44)
    assert datapoints[5].value == 44  # type: ignore[union-attr]
    assert len(datapoints) == 1


def test_raw_value_defaults_to_none(datapoints: TuyaBLEDataPoints) -> None:
    """A data point created locally has no received-bytes snapshot."""
    assert make_dp(datapoints, dp_id=4).raw_value is None


def test_raw_value_keeps_original_width(datapoints: TuyaBLEDataPoints) -> None:
    """The snapshot must keep the wire bytes, not the re-serialized value."""
    datapoints.update_from_device(
        5,
        9.0,
        0,
        TuyaBLEDataPointType.DT_VALUE,
        100,
        b"\x00\x00\x00\x64",
    )
    dp = datapoints[5]
    assert dp is not None
    assert dp.value == 100
    assert dp.raw_value == b"\x00\x00\x00\x64"


def test_raw_value_reflects_latest_report(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """Each device report replaces the snapshot."""
    datapoints.update_from_device(
        5, 9.0, 0, TuyaBLEDataPointType.DT_ENUM, 1, b"\x00\x01"
    )
    assert datapoints[5].raw_value == b"\x00\x01"  # type: ignore[union-attr]
    datapoints.update_from_device(5, 10.0, 0, TuyaBLEDataPointType.DT_ENUM, 2, b"\x02")
    assert datapoints[5].raw_value == b"\x02"  # type: ignore[union-attr]


def test_raw_value_survives_local_write(
    datapoints: TuyaBLEDataPoints, datapoints_owner: FakeDatapointsOwner
) -> None:
    """A local write must not overwrite the last received snapshot."""
    datapoints.update_from_device(
        5, 9.0, 0, TuyaBLEDataPointType.DT_VALUE, 100, b"\x00\x00\x00\x64"
    )
    dp = datapoints[5]
    assert dp is not None
    dp.set_value_no_notify(200)
    assert dp.value == 200
    assert dp.raw_value == b"\x00\x00\x00\x64"


def test_raw_value_widens_narrow_value_on_serialization(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """Demonstrate why get_value() cannot stand in for the raw snapshot."""
    datapoints.update_from_device(
        5, 9.0, 0, TuyaBLEDataPointType.DT_VALUE, 256, b"\x01\x00"
    )
    dp = datapoints[5]
    assert dp is not None
    assert dp.raw_value == b"\x01\x00"
    assert dp.get_value() == b"\x00\x00\x01\x00"


async def test_update_from_user_immediate(
    datapoints: TuyaBLEDataPoints, datapoints_owner: FakeDatapointsOwner
) -> None:
    """Assert writes outside an update are sent immediately."""
    dp = datapoints.get_or_create(1, TuyaBLEDataPointType.DT_BOOL)
    await dp.set_value(True)
    assert datapoints_owner.sent == [[1]]


def test_get_value_returns_encoded_string() -> None:
    """DT_STRING get_value returns value.encode()."""
    dps = TuyaBLEDataPoints(FakeDatapointsOwner())  # type: ignore[arg-type]
    dp = dps.get_or_create(1, TuyaBLEDataPointType.DT_STRING, "hello")
    assert dp.get_value() == b"hello"


async def test_set_value_converts_to_string() -> None:
    """DT_STRING set_value converts value via str()."""
    dps = TuyaBLEDataPoints(FakeDatapointsOwner())  # type: ignore[arg-type]
    dp = dps.get_or_create(1, TuyaBLEDataPointType.DT_STRING, "old")
    await dp.set_value(123)
    assert dp.value == "123"


def test_get_value_dt_raw_wrong_type(datapoints: TuyaBLEDataPoints) -> None:
    """DT_RAW get_value raises TuyaBLEDataFormatError when value is not bytes."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_RAW, value="not_bytes")
    with pytest.raises(TuyaBLEDataFormatError):
        dp.get_value()


def test_get_value_dt_bitmap_wrong_type(datapoints: TuyaBLEDataPoints) -> None:
    """DT_BITMAP get_value raises TuyaBLEDataFormatError for non-bytes."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_BITMAP, value="not_bytes")
    with pytest.raises(TuyaBLEDataFormatError):
        dp.get_value()


def test_get_value_dt_value_wrong_type(datapoints: TuyaBLEDataPoints) -> None:
    """DT_VALUE get_value raises TuyaBLEDataFormatError when value is not int."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_VALUE, value="not_int")
    with pytest.raises(TuyaBLEDataFormatError):
        dp.get_value()


def test_get_value_dt_enum_wrong_type(datapoints: TuyaBLEDataPoints) -> None:
    """DT_ENUM get_value raises TuyaBLEDataFormatError when value is not int."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value="not_int")
    with pytest.raises(TuyaBLEDataFormatError):
        dp.get_value()


def test_get_value_dt_string_wrong_type(datapoints: TuyaBLEDataPoints) -> None:
    """DT_STRING get_value raises TuyaBLEDataFormatError when value is not str."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_STRING, value=123)
    with pytest.raises(TuyaBLEDataFormatError):
        dp.get_value()


def test_set_value_dt_enum_wrong_type_raises(datapoints: TuyaBLEDataPoints) -> None:
    """DT_ENUM set_value raises TuyaBLEEnumValueError for non-int/str."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value=1)
    with pytest.raises(TuyaBLEEnumValueError):
        dp._set_enum_value(b"\x01")  # pylint: disable=protected-access


def test_set_value_no_notify_dt_enum(datapoints: TuyaBLEDataPoints) -> None:
    """A DT_ENUM datapoint narrows through the enum setter, not int()."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value=1)

    dp.set_value_no_notify("Auto")

    assert dp.value == "Auto"
    assert dp.changed_by_device is False


def test_set_value_no_notify_dt_enum_negative_string_raises(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """A negative numeric enum name is rejected like a negative int."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_ENUM, value=1)

    with pytest.raises(TuyaBLEEnumValueError):
        dp.set_value_no_notify("-2")


# --------------------------------------------------------------------------
# Debug logging
# --------------------------------------------------------------------------


def test_update_from_device_logs_only_changes(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """A value that did not change is not traced as a device update."""
    dp = make_dp(datapoints, dp_id=5, dp_type=TuyaBLEDataPointType.DT_BOOL, value=True)

    with caplog.at_level(logging.DEBUG):
        dp.update_from_device(2.0, 0, TuyaBLEDataPointType.DT_BOOL, True)
    assert "Data point 5 changed by device" not in caplog.text

    with caplog.at_level(logging.DEBUG):
        dp.update_from_device(3.0, 0, TuyaBLEDataPointType.DT_BOOL, False)
    assert "Data point 5 changed by device: True -> False" in caplog.text


def test_datapoint_creation_does_not_log_a_change(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Creating a data point pre-sets the value, so no change is reported."""
    dps = TuyaBLEDataPoints(FakeDatapointsOwner())  # type: ignore[arg-type]
    with caplog.at_level(logging.DEBUG):
        make_dp(dps, dp_id=9, dp_type=TuyaBLEDataPointType.DT_BOOL, value=True)
    assert "changed by device" not in caplog.text


def test_get_value_unhandled_type_is_warned(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """An unknown data point type warns and serializes to an empty value."""
    dp = make_dp(datapoints, dp_id=3, dp_type=TuyaBLEDataPointType.DT_RAW, value=b"")

    with caplog.at_level(logging.DEBUG):
        dp._type = "not-a-real-type"  # type: ignore[assignment] # pylint: disable=protected-access
        assert dp.get_value() == b""

    assert "Unhandled data point type not-a-real-type for data point 3" in caplog.text
    assert caplog.records[0].levelno == logging.WARNING


def test_set_value_no_notify_is_logged(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """A local set that does not notify the device is traced."""
    dp = make_dp(datapoints, dp_id=4, dp_type=TuyaBLEDataPointType.DT_BOOL, value=False)

    with caplog.at_level(logging.DEBUG):
        dp.set_value_no_notify(True)

    assert "Data point 4 set locally without notifying the device: True" in caplog.text
    assert dp.changed_by_device is False


def test_set_enum_value_logs_int_branch(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """An integer enum assignment records that the int branch resolved."""
    dp = make_dp(datapoints, dp_id=1, dp_type=TuyaBLEDataPointType.DT_ENUM, value=0)
    with caplog.at_level(logging.DEBUG):
        dp._set_enum_value(3)  # pylint: disable=protected-access
    assert "Data point 1 enum set from int: 3" in caplog.text
    assert dp.value == 3


def test_set_enum_value_logs_numeric_string_branch(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """A numeric string enum assignment resolves to an int and is traced."""
    dp = make_dp(datapoints, dp_id=1, dp_type=TuyaBLEDataPointType.DT_ENUM, value=0)
    with caplog.at_level(logging.DEBUG):
        dp._set_enum_value("4")  # pylint: disable=protected-access
    assert "Data point 1 enum set from numeric string: 4" in caplog.text
    assert dp.value == 4


def test_set_enum_value_logs_name_string_branch(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """A non-numeric string enum assignment is kept verbatim and is traced."""
    dp = make_dp(datapoints, dp_id=1, dp_type=TuyaBLEDataPointType.DT_ENUM, value=0)
    with caplog.at_level(logging.DEBUG):
        dp._set_enum_value("auto")  # pylint: disable=protected-access
    assert "Data point 1 enum set from name string: auto" in caplog.text
    assert dp.value == "auto"


def test_get_or_create_logs_creation(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """Creating a new data point is traced; returning an existing one is not."""
    with caplog.at_level(logging.DEBUG):
        datapoints.get_or_create(6, TuyaBLEDataPointType.DT_BOOL)
    assert "Creating new data point 6 (TuyaBLEDataPointType.DT_BOOL)" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        datapoints.get_or_create(6, TuyaBLEDataPointType.DT_BOOL)
    assert "Creating new data point 6" not in caplog.text


async def test_update_from_user_logs_immediate_send(
    datapoints: TuyaBLEDataPoints,
    datapoints_owner: FakeDatapointsOwner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A write outside a batch is traced as sent immediately."""
    dp = datapoints.get_or_create(2, TuyaBLEDataPointType.DT_BOOL)
    with caplog.at_level(logging.DEBUG):
        await dp.set_value(True)
    assert "Data point 2 sent immediately" in caplog.text
    assert datapoints_owner.sent == [[2]]


def test_collection_update_logs_creation(
    datapoints: TuyaBLEDataPoints, caplog: pytest.LogCaptureFixture
) -> None:
    """The first device update for an id is traced as a creation, not a change."""
    with caplog.at_level(logging.DEBUG):
        datapoints.update_from_device(8, 1000.0, 0, TuyaBLEDataPointType.DT_BOOL, True)
    assert "Data point 8 created from device update" in caplog.text
    assert "changed by device" not in caplog.text


def test_values_returns_datapoints_in_dp_id_order(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """values() is the public iteration order, sorted by dp id."""
    datapoints.update_from_device(20, 0.0, 0, TuyaBLEDataPointType.DT_BOOL, True)
    datapoints.update_from_device(3, 0.0, 0, TuyaBLEDataPointType.DT_VALUE, 5)
    datapoints.update_from_device(11, 0.0, 0, TuyaBLEDataPointType.DT_VALUE, 7)

    result = datapoints.values()

    assert [dp.dp_id for dp in result] == [3, 11, 20]
    assert [dp.value for dp in result] == [5, 7, True]


def test_values_is_empty_without_datapoints(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """An untouched collection iterates empty."""
    assert datapoints.values() == []


def test_set_value_no_notify_coerces_value_types(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """set_value_no_notify coerces int/string forms for the expected types."""
    dp_bool = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_BOOL, value=False)
    dp_bool.set_value_no_notify(1)
    assert dp_bool.value is True

    dp_value = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_VALUE, value=0)
    dp_value.set_value_no_notify("42")
    assert dp_value.value == 42

    dp_str = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_STRING, value="")
    dp_str.set_value_no_notify(123)
    assert dp_str.value == "123"


def test_set_value_no_notify_raw_accepts_bytes_like(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """DT_RAW/DT_BITMAP accept any bytes-like object and normalise to bytes."""
    dp_raw = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_RAW, value=b"")
    dp_raw.set_value_no_notify(bytearray(b"\x01\x02"))
    assert dp_raw.value == b"\x01\x02"

    dp_bitmap = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_BITMAP, value=b"")
    dp_bitmap.set_value_no_notify(memoryview(b"\x03"))
    assert dp_bitmap.value == b"\x03"


@pytest.mark.parametrize(
    "dp_type", [TuyaBLEDataPointType.DT_RAW, TuyaBLEDataPointType.DT_BITMAP]
)
def test_set_value_no_notify_raw_rejects_str(
    datapoints: TuyaBLEDataPoints, dp_type: TuyaBLEDataPointType
) -> None:
    """A string is not silently encoded for a raw data point."""
    dp = make_dp(datapoints, dp_type=dp_type, value=b"")
    with pytest.raises(TuyaBLEDataFormatError):
        dp.set_value_no_notify("abc")


def test_set_value_no_notify_bool_rejects_str(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """DT_BOOL rejects strings instead of truthy-coercing them."""
    dp = make_dp(datapoints, dp_type=TuyaBLEDataPointType.DT_BOOL, value=False)
    with pytest.raises(TuyaBLEDataFormatError):
        dp.set_value_no_notify("0")


@pytest.mark.parametrize(
    ("dp_type", "falsy"),
    [
        (TuyaBLEDataPointType.DT_BOOL, False),
        (TuyaBLEDataPointType.DT_VALUE, 0),
        (TuyaBLEDataPointType.DT_STRING, ""),
        (TuyaBLEDataPointType.DT_RAW, b""),
    ],
)
def test_get_or_create_keeps_falsy_defaults(
    datapoints: TuyaBLEDataPoints,
    dp_type: TuyaBLEDataPointType,
    falsy: bytes | bool | int | str,
) -> None:
    """A falsy default other than None must be stored, not replaced by b''."""
    assert datapoints.get_or_create(7, dp_type, falsy).value == falsy


def test_get_or_create_none_default_is_empty_bytes(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """Only None falls back to the empty bytes default."""
    assert datapoints.get_or_create(8, TuyaBLEDataPointType.DT_RAW).value == b""


def test_update_from_device_returns_datapoint(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """The updated data point is returned so the caller need not look it up."""
    created = datapoints.update_from_device(
        5, 9.0, 2, TuyaBLEDataPointType.DT_VALUE, 33
    )
    assert created is datapoints[5]

    updated = datapoints.update_from_device(
        5, 10.0, 3, TuyaBLEDataPointType.DT_VALUE, 44
    )
    assert updated is created
    assert updated.value == 44


# --------------------------------------------------------------------------
# Waiting for device reports
# --------------------------------------------------------------------------


async def test_wait_for_report_returns_an_existing_newer_report(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """A reply that arrived before the wait started is not missed."""
    datapoints.update_from_device(
        5, 0.0, 0, TuyaBLEDataPointType.DT_RAW, b"reply", b"reply"
    )
    report = await datapoints.async_wait_for_report(5)
    assert report.reported_value == b"reply"


async def test_wait_for_report_skips_older_reports(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """Only reports newer than the snapshot satisfy the wait."""
    datapoints.update_from_device(
        5, 0.0, 0, TuyaBLEDataPointType.DT_RAW, b"old", b"old"
    )
    datapoint = datapoints[5]
    assert datapoint is not None
    task = asyncio.create_task(
        datapoints.async_wait_for_report(5, after_revision=datapoint.report_revision)
    )
    await asyncio.sleep(0)
    assert not task.done()
    datapoints.update_from_device(
        5, 1.0, 0, TuyaBLEDataPointType.DT_RAW, b"new", b"new"
    )
    assert (await task).reported_value == b"new"


async def test_wait_for_report_resolves_every_concurrent_waiter(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """One report satisfies all waits registered for that data point."""
    first = asyncio.create_task(datapoints.async_wait_for_report(5))
    second = asyncio.create_task(datapoints.async_wait_for_report(5))
    await asyncio.sleep(0)
    datapoints.update_from_device(
        5, 0.0, 0, TuyaBLEDataPointType.DT_RAW, b"reply", b"reply"
    )
    # The waiters stay registered until their callers resume.
    datapoints.update_from_device(
        5, 1.0, 0, TuyaBLEDataPointType.DT_RAW, b"later", b"later"
    )
    assert (await first).reported_value == b"reply"
    assert (await second).reported_value == b"reply"
    assert not datapoints._report_waiters  # pylint: disable=protected-access


async def test_wait_for_report_cancellation_cleans_up(
    datapoints: TuyaBLEDataPoints,
) -> None:
    """Cancelling the caller removes its waiter."""
    task = asyncio.create_task(datapoints.async_wait_for_report(5))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not datapoints._report_waiters  # pylint: disable=protected-access
