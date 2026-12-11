"""Lock ``write`` / ``open`` handlers and lock button ``write`` handlers.

Lock ``write`` handlers are coroutines called as ``(lock, product, locked)``;
``open`` handlers and button ``write`` handlers as ``(entity, product)``. Each
awaits the data point write, so a rejected command fails the service call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from secrets import randbelow
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ....const import DOMAIN
from ....tuya_ble import (
    TuyaBLEDataPointType,
    build_stored_check_unlock_command,
    build_timestamped_unlock_command,
)
from .. import requires_dp_ids

if TYPE_CHECKING:
    from ....button import TuyaBLEButton
    from ....entity import TuyaBLEEntity, TuyaBLEProductInfo
    from ....lock import TuyaBLELock
    from ....tuya_ble import TuyaBLEDataPoint, TuyaBLEDevice, TuyaBLEReport

_LOGGER = logging.getLogger(__name__)


async def _write(
    entity: TuyaBLEEntity,
    dp_id: int,
    dp_type: TuyaBLEDataPointType,
    value: bytes | bool,
) -> None:
    """Write *value* to *dp_id* and wait for the device to take it."""
    datapoint = entity.device.datapoints.get_or_create(dp_id, dp_type, value)
    await datapoint.set_value(value)


async def _timestamped_unlock_command(entity: TuyaBLEEntity) -> bytes:
    """Build the DP 71 command from the stored cloud ``ble_unlock_check``.

    The check comes from the device's credentials, which at runtime are the
    ones stored on the config entry. Raises before anything is written when it
    is missing or malformed. Neither the check nor the command is ever logged.
    """
    device = entity.device
    credentials = await device.device_manager.get_device_credentials(device.address)
    check = credentials.ble_unlock_check if credentials is not None else None
    if not check:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="ble_unlock_check_missing"
        )
    try:
        return build_timestamped_unlock_command(
            check, int(dt_util.utcnow().timestamp())
        )
    except ValueError:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="ble_unlock_check_invalid"
        ) from None


async def _stored_check_command(entity: TuyaBLEEntity) -> bytes:
    """Build the DP 71 command that replays the stored cloud check and key.

    Used by locks that ignore a timestamped command (ha-tuya-ble/ha_tuya_ble#361).
    Raises before anything is written when the check is missing or malformed;
    neither the check nor the command is ever logged.
    """
    device = entity.device
    credentials = await device.device_manager.get_device_credentials(device.address)
    check = credentials.ble_unlock_check if credentials is not None else None
    if not check:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="ble_unlock_check_missing"
        )
    try:
        return build_stored_check_unlock_command(check)
    except ValueError:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="ble_unlock_check_invalid"
        ) from None


# --- passwordless key pair -------------------------------------------------
# The standard Tuya BLE lock model uses DP 60 (remote_no_pd_setkey) to install
# a short-lived 8-digit key and DP 61 (remote_no_dp_key) to replay it in an
# unlock/lock command. The wire layout and the one-time member-7 code are the
# documented tuya-local implementation, with the activation flag corrected
# against Tuya's Bluetooth lock specification (issue #263). The generated
# code and both payloads are secrets: they are never logged, and descriptors
# using these handlers mark both DPs as
# sensitive.

_KEY_MEMBER_ID = 7
_KEY_SOURCE_UNKNOWN = 0
_KEY_USES = 1
_KEY_VALIDITY_WINDOW = 300
_KEY_CODE_LIMIT = 100_000_000
_KEY_SETUP_TIMEOUT = 10
_KEY_SETUP_FAILED = "Cabinet key setup failed; command was not sent."
# Bound every best-effort reply wait: stop after this long without a report,
# and never spend more than the total budget.
_KEY_REPLY_QUIET_PERIOD = 1.0
_KEY_REPLY_BUDGET = 3.0
_KEYED_COMMAND_LOCKS: WeakKeyDictionary[TuyaBLEDevice, asyncio.Lock] = (
    WeakKeyDictionary()
)
# A DP 60 reply carries no code or sequence, so one left over from an abandoned
# setup can confirm the next one. Remember the report revision a failed
# confirmation gave up at, so the next sequence can drain anything newer first.
_ABANDONED_SETUP_REVISIONS: WeakKeyDictionary[TuyaBLEDevice, int] = WeakKeyDictionary()


def _key_code() -> str:
    """Return a fresh 8-digit ASCII code for a one-time key."""
    return f"{randbelow(_KEY_CODE_LIMIT):08d}"


def _key_set_message(code: str, timestamp: int) -> bytes:
    """Build the DP 60 installation message for *code* at *timestamp*."""
    return (
        b"\x01"  # Activate the key; zero invalidates it.
        + _KEY_MEMBER_ID.to_bytes(2, "big")
        + (timestamp - _KEY_VALIDITY_WINDOW).to_bytes(4, "big")
        + (timestamp + _KEY_VALIDITY_WINDOW).to_bytes(4, "big")
        + _KEY_USES.to_bytes(2, "big")
        + code.encode("ascii")
    )


def _key_command(locked: bool, code: str) -> bytes:
    """Build the DP 61 lock/unlock command for *code*."""
    action = 0 if locked else 1
    return (
        action.to_bytes(1, "big")
        + _KEY_MEMBER_ID.to_bytes(2, "big")
        + code.encode("ascii")
        + _KEY_SOURCE_UNKNOWN.to_bytes(2, "big")
    )


def _key_reply_payload(report: TuyaBLEReport) -> bytes | None:
    """Return the exact three-byte RAW reply payload, or None if malformed."""
    value = report.reported_value
    if report.dp_type != TuyaBLEDataPointType.DT_RAW or not isinstance(value, bytes):
        return None
    if len(value) != 3:
        return None
    return value


def _key_reply_accepted(report: TuyaBLEReport) -> bool | None:
    """Classify an exact wire reply without exposing or normalizing its bytes.

    A malformed reply is a failure (``False``) so the setup stays fail-closed;
    a well-formed reply for another member is unrelated (``None``).
    """
    value = _key_reply_payload(report)
    if value is None:
        return False
    if value[1:] != _KEY_MEMBER_ID.to_bytes(2, "big"):
        return None
    return value[0] == 0


def _status_reply(report: TuyaBLEReport) -> bool | None:
    """Return a DP 61 status reply's outcome, or None if it is not one.

    A malformed report or one for another member carries no status for this
    command, so the caller keeps waiting instead of treating it as a rejection.
    """
    if _key_reply_payload(report) is None:
        return None
    return _key_reply_accepted(report)


class _KeySetupReply:
    """Consume fresh immutable replies, including repeated DPs in one packet."""

    def __init__(self, device: TuyaBLEDevice, datapoint: TuyaBLEDataPoint) -> None:
        self._device = device
        self.dp_id = datapoint.dp_id
        self.revision = datapoint.report_revision
        self.result: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.connection_lost = False
        self.session: int | None = None
        self.active = False

    def begin(self, datapoint: TuyaBLEDataPoint) -> None:
        """Baseline only after the setup acquires the shared datapoint write lock."""
        self.ensure_connected()
        self.session = self._device.connection_generation
        self.revision = datapoint.report_revision
        self.active = True

    def ensure_connected(self, *, key_set: bool = False) -> None:
        """Reject a sequence interrupted by a disconnect or a new BLE session.

        Before DP 60 is accepted the setup itself failed. After it was
        confirmed, the key is installed and only the command was not sent, so
        that case gets its own message instead of blaming the setup.

        The session check covers a reconnect that happens before the
        disconnect callback: the callback of a replaced client returns early
        and never sets ``connection_lost``, but the session counter still
        changes.
        """
        session_changed = (
            self.session is not None
            and self._device.connection_generation != self.session
        )
        if not self.connection_lost and not session_changed:
            return
        if key_set:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="lock_key_command_interrupted",
            )
        raise HomeAssistantError(_KEY_SETUP_FAILED)

    def receive(self, points: list[TuyaBLEDataPoint]) -> None:
        """Ignore unrelated points and consume each report snapshot only once."""
        if not self.active:
            return
        for point in points:
            if point.dp_id == self.dp_id:
                self._receive_reports(point)

    def _receive_reports(self, point: TuyaBLEDataPoint) -> None:
        for report in point.reports:
            if self.result.done():
                return
            if report.report_revision <= self.revision:
                continue
            self.revision = report.report_revision
            accepted = _key_reply_accepted(report)
            if accepted is not None:
                self.result.set_result(accepted)

    def disconnected(self) -> None:
        """Fail a pending setup promptly if its connection is lost."""
        self.connection_lost = True
        if not self.result.done():
            self.result.set_result(False)


def _log_discarded_reply(report: TuyaBLEReport) -> None:
    """Log a discarded DP 60 reply's metadata, never its payload."""
    value = report.reported_value
    payload = _key_reply_payload(report)
    if payload is None:
        length = len(value) if isinstance(value, bytes) else 0
        _LOGGER.debug("Discarding queued key reply: malformed, %s bytes", length)
        return
    _LOGGER.debug(
        "Discarding queued key reply: result %s, member %s, %s bytes",
        payload[0],
        int.from_bytes(payload[1:3], "big"),
        len(payload),
    )


def _register_dp_arrival(
    device: TuyaBLEDevice, dp_id: int
) -> tuple[asyncio.Event, Callable[[], None]]:
    """Track reports for *dp_id*: return the event they set and an unregister."""
    arrived = asyncio.Event()

    def receive(points: list[TuyaBLEDataPoint]) -> None:
        if any(point.dp_id == dp_id for point in points):
            arrived.set()

    return arrived, device.register_callback(receive)


async def _drain_abandoned_replies(
    device: TuyaBLEDevice, datapoint: TuyaBLEDataPoint
) -> None:
    """Discard DP 60 replies queued by an abandoned key setup.

    A late reply is indistinguishable from a fresh one by its content, so it
    is consumed here, before the next sequence snapshots the baseline. Waits at
    most one quiet period per report within an overall budget. Best effort: a
    failure is logged and never stops the new sequence. The marker survives a
    cancelled or failed drain, advanced to the last scanned report, so a third
    attempt still drains the reply this one did not.
    """
    abandoned = _ABANDONED_SETUP_REVISIONS.get(device)
    if abandoned is None:
        return
    revision = abandoned
    arrived, remove = _register_dp_arrival(device, datapoint.dp_id)
    completed = False
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _KEY_REPLY_BUDGET
        while (remaining := deadline - loop.time()) > 0:
            # Clear before scanning: a report appends to the log before its
            # callback sets the event, so nothing can hide between the two.
            arrived.clear()
            pending = [
                report
                for report in datapoint.reports
                if report.report_revision > revision
            ]
            if pending:
                for report in pending:
                    revision = report.report_revision
                    _log_discarded_reply(report)
                continue
            try:
                async with asyncio.timeout(min(_KEY_REPLY_QUIET_PERIOD, remaining)):
                    await arrived.wait()
            except TimeoutError:
                break
        completed = True
    except Exception:  # pylint: disable=broad-except
        _LOGGER.debug("Draining queued key replies failed", exc_info=True)
    finally:
        remove()
        if completed:
            _ABANDONED_SETUP_REVISIONS.pop(device, None)
        else:
            _ABANDONED_SETUP_REVISIONS[device] = revision


async def _confirm_key_command(
    device: TuyaBLEDevice,
    datapoint: TuyaBLEDataPoint,
    after_revision: int,
) -> None:
    """Reject a fresh DP 61 reply whose status is non-zero.

    The reply carries no code or sequence, so only a report newer than the
    revision taken before the write is considered. A missing reply is not a
    failure: not every lock answers, and the command may still be accepted.
    """
    arrived, remove = _register_dp_arrival(device, datapoint.dp_id)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _KEY_REPLY_BUDGET
        revision = after_revision
        while (remaining := deadline - loop.time()) > 0:
            arrived.clear()
            report = next(
                (
                    report
                    for report in datapoint.reports
                    if report.report_revision > revision
                ),
                None,
            )
            if report is not None:
                revision = report.report_revision
                accepted = _status_reply(report)
                if accepted is None:
                    continue
                if not accepted:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="lock_key_rejected",
                    )
                return
            try:
                async with asyncio.timeout(min(_KEY_REPLY_QUIET_PERIOD, remaining)):
                    await arrived.wait()
            except TimeoutError:
                return
    finally:
        remove()


async def _send_keyed_pair(
    device: TuyaBLEDevice,
    datapoint: TuyaBLEDataPoint,
    payload: bytes,
    command: dict[int, bytes | bool | int | str],
) -> None:
    """Confirm setup, check the command reply and monitor disconnects."""
    await _drain_abandoned_replies(device, datapoint)
    reply = _KeySetupReply(device, datapoint)
    command_point = device.datapoints.get_or_create(
        next(iter(command)), TuyaBLEDataPointType.DT_RAW, b""
    )

    def setup_values() -> dict[int, bytes | bool | int | str]:
        reply.begin(datapoint)
        return {datapoint.dp_id: payload}

    command_revision = 0

    def command_values() -> dict[int, bytes | bool | int | str]:
        nonlocal command_revision
        reply.ensure_connected(key_set=True)
        command_revision = command_point.report_revision
        return command

    remove_report = device.register_callback(reply.receive)
    remove_disconnect = device.register_disconnected_callback(reply.disconnected)
    setup_confirmed = False
    try:
        # The key DPs are always written as RAW, whatever type their last
        # (possibly malformed) report cached. The override leaves that cache
        # intact so a failed write rolls the value back under its own type.
        await device.set_multiple_values(
            setup_values, dp_types={datapoint.dp_id: TuyaBLEDataPointType.DT_RAW}
        )
        try:
            accepted = await asyncio.wait_for(reply.result, _KEY_SETUP_TIMEOUT)
        except TimeoutError:
            raise HomeAssistantError(
                "Cabinet key setup was not confirmed; command was not sent."
            ) from None
        setup_confirmed = True
        if not accepted:
            # Any unaccepted setup may still be answered later; the next
            # sequence drains that reply before taking its own baseline.
            _ABANDONED_SETUP_REVISIONS[device] = reply.revision
            raise HomeAssistantError(_KEY_SETUP_FAILED)
        await device.set_multiple_values(
            command_values, dp_types={command_point.dp_id: TuyaBLEDataPointType.DT_RAW}
        )
        await _confirm_key_command(device, command_point, command_revision)
    finally:
        remove_report()
        remove_disconnect()
        # A sent setup without a definitive reply may still be answered later:
        # keep its revision so the next sequence drains that reply first.
        if reply.active and not setup_confirmed:
            _ABANDONED_SETUP_REVISIONS[device] = reply.revision
        reply.result.cancel()


@requires_dp_ids("set_key_dp_id", "unlock_key_dp_id")
async def _write_keyed_code(lock: TuyaBLELock, locked: bool) -> None:
    """Serialize the entire key/command sequence for each device."""
    sequence_lock = _KEYED_COMMAND_LOCKS.setdefault(lock.device, asyncio.Lock())
    async with sequence_lock:
        await _write_keyed_code_serialized(lock, locked)


async def _write_keyed_code_serialized(lock: TuyaBLELock, locked: bool) -> None:
    """Install a fresh key, confirm it, then send a separate lock command."""
    device = lock.device
    set_key_dp_id = lock.descriptor_dp_id("set_key_dp_id")
    unlock_key_dp_id = lock.descriptor_dp_id("unlock_key_dp_id")
    device.datapoints.get_or_create(unlock_key_dp_id, TuyaBLEDataPointType.DT_RAW, b"")
    code = _key_code()
    timestamp = int(dt_util.utcnow().timestamp())
    key_point = device.datapoints.get_or_create(
        set_key_dp_id, TuyaBLEDataPointType.DT_RAW, b""
    )
    await _send_keyed_pair(
        device,
        key_point,
        _key_set_message(code, timestamp),
        {unlock_key_dp_id: _key_command(locked, code)},
    )


# --- lock write handlers ----------------------------------------------------


async def automatic_lock(
    lock: TuyaBLELock, _product: TuyaBLEProductInfo, locked: bool
) -> None:
    """Lock by enabling automatic locking, unlock by disabling it (free passage).

    The entity's DP is the automatic-lock switch (ha-tuya-ble/ha_tuya_ble#353).
    """
    await _write(lock, lock.dp_id, TuyaBLEDataPointType.DT_BOOL, locked)


@requires_dp_ids("set_key_dp_id", "unlock_key_dp_id")
async def passwordless_key_lock(
    lock: TuyaBLELock, _product: TuyaBLEProductInfo, locked: bool
) -> None:
    """Lock or unlock with the DP 60/61 one-time passwordless key pair."""
    await _write_keyed_code(lock, locked)


@requires_dp_ids("set_key_dp_id", "unlock_key_dp_id")
async def passwordless_key_open(
    lock: TuyaBLELock, _product: TuyaBLEProductInfo
) -> None:
    """Momentarily release the lock with the DP 60/61 passwordless key pair."""
    await _write_keyed_code(lock, False)


@requires_dp_ids("manual_lock_dp_id", "passage_dp_id")
async def manual_lock_or_passage(
    lock: TuyaBLELock, _product: TuyaBLEProductInfo, locked: bool
) -> None:
    """Lock with ``manual_lock`` on, unlock by turning passage mode on.

    For a lever lock that relocks by itself after a momentary open: writing
    ``manual_lock`` off does nothing, and locking also ends passage mode
    (ha-tuya-ble/ha_tuya_ble#324).
    """
    if locked:
        await _write(
            lock,
            lock.descriptor_dp_id("manual_lock_dp_id"),
            TuyaBLEDataPointType.DT_BOOL,
            True,
        )
        return
    await _write(
        lock,
        lock.descriptor_dp_id("passage_dp_id"),
        TuyaBLEDataPointType.DT_BOOL,
        True,
    )


@requires_dp_ids("manual_lock_dp_id", "unlock_dp_id")
async def manual_lock_or_raw_unlock(
    lock: TuyaBLELock, _product: TuyaBLEProductInfo, locked: bool
) -> None:
    """Lock with ``manual_lock`` on, unlock with an empty raw unlock trigger.

    Writing ``manual_lock`` off does not move the bolt on these locks
    (ha-tuya-ble/ha_tuya_ble#315, #339).
    """
    if locked:
        await _write(
            lock,
            lock.descriptor_dp_id("manual_lock_dp_id"),
            TuyaBLEDataPointType.DT_BOOL,
            True,
        )
        return
    await _write(
        lock,
        lock.descriptor_dp_id("unlock_dp_id"),
        TuyaBLEDataPointType.DT_RAW,
        b"",
    )


@requires_dp_ids("manual_lock_dp_id", "unlock_dp_id")
async def manual_lock_or_stored_check_unlock(
    lock: TuyaBLELock, _product: TuyaBLEProductInfo, locked: bool
) -> None:
    """Lock with ``manual_lock`` on, unlock with the stored-check DP 71 command.

    For locks that ignore a timestamped command and instead replay the check
    code and key the cloud issued (ha-tuya-ble/ha_tuya_ble#361). Writing
    ``manual_lock`` off does not move the bolt on these locks.
    """
    if locked:
        await _write(
            lock,
            lock.descriptor_dp_id("manual_lock_dp_id"),
            TuyaBLEDataPointType.DT_BOOL,
            True,
        )
        return
    command = await _stored_check_command(lock)
    await _write(
        lock,
        lock.descriptor_dp_id("unlock_dp_id"),
        TuyaBLEDataPointType.DT_RAW,
        command,
    )


# --- lock open handlers -----------------------------------------------------


@requires_dp_ids("open_dp_id")
async def momentary_open(lock: TuyaBLELock, _product: TuyaBLEProductInfo) -> None:
    """Release the lock briefly with a boolean trigger; it relocks by itself."""
    await _write(
        lock,
        lock.descriptor_dp_id("open_dp_id"),
        TuyaBLEDataPointType.DT_BOOL,
        True,
    )


@requires_dp_ids("open_dp_id")
async def timestamped_open(lock: TuyaBLELock, _product: TuyaBLEProductInfo) -> None:
    """Release the lock briefly with the timestamped ``ble_unlock_check`` command."""
    command = await _timestamped_unlock_command(lock)
    await _write(
        lock,
        lock.descriptor_dp_id("open_dp_id"),
        TuyaBLEDataPointType.DT_RAW,
        command,
    )


@requires_dp_ids("open_dp_id")
async def stored_check_open(lock: TuyaBLELock, _product: TuyaBLEProductInfo) -> None:
    """Release the lock briefly with the stored-check ``ble_unlock_check`` command."""
    command = await _stored_check_command(lock)
    await _write(
        lock,
        lock.descriptor_dp_id("open_dp_id"),
        TuyaBLEDataPointType.DT_RAW,
        command,
    )


# --- button write handlers --------------------------------------------------
# A plain boolean trigger needs no handler: use the button's ``press_value``.


async def press_raw_unlock(button: TuyaBLEButton, _product: TuyaBLEProductInfo) -> None:
    """Send an empty raw unlock trigger (ha-tuya-ble/ha_tuya_ble#315)."""
    await _write(button, button.dp_id, TuyaBLEDataPointType.DT_RAW, b"")


async def press_timestamped_unlock(
    button: TuyaBLEButton, _product: TuyaBLEProductInfo
) -> None:
    """Send the timestamped ``ble_unlock_check`` command.

    For a lock with no truthful lock state, which gets a button instead of a
    lock entity (ha-tuya-ble/ha_tuya_ble#360).
    """
    command = await _timestamped_unlock_command(button)
    await _write(button, button.dp_id, TuyaBLEDataPointType.DT_RAW, command)
