"""Lock ``write`` / ``open`` handlers and lock button ``write`` handlers.

Lock ``write`` handlers are coroutines called as ``(lock, product, locked)``;
``open`` handlers and button ``write`` handlers as ``(entity, product)``. Each
awaits the data point write, so a rejected command fails the service call.
"""

from __future__ import annotations

import asyncio
import logging
from secrets import randbelow
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakKeyDictionary

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ....const import DOMAIN
from ....tuya_ble import (
    BLE_CONNECTION_EXCEPTIONS,
    TuyaBLEDataPointType,
    build_stored_check_unlock_command,
    build_timestamped_unlock_command,
)
from .. import requires_dp_ids

if TYPE_CHECKING:
    from ....button import TuyaBLEButton
    from ....entity import TuyaBLEEntity, TuyaBLEProductInfo
    from ....lock import TuyaBLELock
    from ....tuya_ble import TuyaBLEDataPoints, TuyaBLEDevice, TuyaBLEReport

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
# unlock/lock command. The wire layout follows the Tuya BLE lock data point
# reference: DP 60 is an activation flag, the member id, the validity window,
# the number of uses and the ASCII key; DP 61 is the action, the member id,
# the key and the unlocking method. The latch only releases when DP 60 is sent
# alone and its reply confirms the key for the expected member, and DP 61 is
# sent after that. The generated code and both payloads are secrets: they are
# never logged, and descriptors using these handlers mark both DPs as
# sensitive.

_KEY_MEMBER_ID = 7
_KEY_ACTIVATION_VALID = 1
_KEY_SOURCE_UNKNOWN = 0
_KEY_USES = 1
_KEY_VALIDITY_WINDOW = 300
_KEY_CODE_LIMIT = 100_000_000
# How long to wait for the DP 60 reply after its write was acknowledged.
_KEY_REPLY_TIMEOUT = 10.0

# Serializes whole key sequences per device: a concurrent lock/Open call must
# not install its key between another call's DP 60 and DP 61.
_KEY_LOCKS: WeakKeyDictionary[TuyaBLEDevice, asyncio.Lock] = WeakKeyDictionary()
# The DP 60 reply carries no code or write sequence, so a reply to an abandoned
# sequence can confirm a later one. Remember the report revision a failed
# confirmation gave up at, so the next sequence can drain anything newer first.
_ABANDONED_REVISIONS: WeakKeyDictionary[TuyaBLEDevice, int] = WeakKeyDictionary()
# Bound the best-effort drain: stop after this long without a report, and never
# spend more than the total budget.
_DRAIN_QUIET_PERIOD = 1.0
_DRAIN_BUDGET = 3.0


def _key_lock(device: TuyaBLEDevice) -> asyncio.Lock:
    """Return the lock that serializes one-time key sequences for *device*."""
    lock = _KEY_LOCKS.get(device)
    if lock is None:
        lock = asyncio.Lock()
        _KEY_LOCKS[device] = lock
    return lock


def _key_error(translation_key: str) -> HomeAssistantError:
    """Build a translated error for a failed one-time key command."""
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=translation_key
    )


def _key_code() -> str:
    """Return a fresh 8-digit ASCII code for a one-time key."""
    return f"{randbelow(_KEY_CODE_LIMIT):08d}"


def _key_set_message(code: str, timestamp: int) -> bytes:
    """Build the DP 60 installation message for *code* at *timestamp*.

    The first byte is the activation flag, not part of a wider member id: a
    zero there marks the key invalid and the lock ignores the following
    command.
    """
    return (
        _KEY_ACTIVATION_VALID.to_bytes(1, "big")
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


def _key_reply(report: TuyaBLEReport) -> tuple[int, int] | None:
    """Return ``(result, member id)`` from a DP 60 reply, or None if malformed."""
    value = report.reported_value
    if not isinstance(value, bytes) or len(value) < 3:
        return None
    return value[0], int.from_bytes(value[1:3], "big")


async def _wait_for_report_or_disconnect(
    datapoints: TuyaBLEDataPoints,
    dp_id: int,
    after_revision: int,
    deadline: float,
    disconnected: asyncio.Event,
) -> TuyaBLEReport | None:
    """Return the next fresh report, or None once *deadline* passes or on disconnect."""
    waits: list[asyncio.Task[Any]] = [
        asyncio.ensure_future(
            datapoints.async_wait_for_report(dp_id, after_revision=after_revision)
        ),
        asyncio.ensure_future(disconnected.wait()),
    ]
    report_task = waits[0]
    done: set[asyncio.Future[Any]] = set()
    try:
        async with asyncio.timeout_at(deadline):
            done, _ = await asyncio.wait(
                waits,
                return_when=asyncio.FIRST_COMPLETED,
            )
    except TimeoutError:
        pass
    finally:
        for task in waits:
            task.cancel()
        await asyncio.gather(*waits, return_exceptions=True)
    if report_task in done:
        return cast("TuyaBLEReport", report_task.result())
    return None


def _log_discarded_reply(report: TuyaBLEReport) -> None:
    """Log a discarded DP 60 reply's metadata, never its payload."""
    value = report.reported_value
    length = len(value) if isinstance(value, bytes) else 0
    reply = _key_reply(report)
    if reply is None:
        _LOGGER.debug("Discarding late key reply: malformed, %s bytes", length)
        return
    result, member = reply
    _LOGGER.debug(
        "Discarding late key reply: result %s, member %s, %s bytes",
        result,
        member,
        length,
    )


async def _drain_abandoned_replies(device: TuyaBLEDevice, dp_id: int) -> None:
    """Discard DP 60 replies left queued by an abandoned key sequence.

    A late reply is indistinguishable from a fresh one by its content, so it
    is consumed here, before the next sequence snapshots the report revision.
    Waits at most one quiet period per report within an overall budget. Best
    effort: a failure is logged and never stops the new sequence.
    """
    abandoned = _ABANDONED_REVISIONS.get(device)
    if abandoned is None:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DRAIN_BUDGET
    after_revision = abandoned
    try:
        while (remaining := deadline - loop.time()) > 0:
            try:
                async with asyncio.timeout(min(_DRAIN_QUIET_PERIOD, remaining)):
                    report = await device.datapoints.async_wait_for_report(
                        dp_id, after_revision=after_revision
                    )
            except TimeoutError:
                break
            after_revision = report.report_revision
            _log_discarded_reply(report)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.debug("Draining abandoned key replies failed", exc_info=True)
    finally:
        _ABANDONED_REVISIONS.pop(device, None)


async def _wait_for_key_report(
    device: TuyaBLEDevice,
    dp_id: int,
    after_revision: int,
    disconnected: asyncio.Event,
    deadline: float,
) -> TuyaBLEReport:
    """Wait for the next fresh DP 60 report, refreshing the idle timer.

    The on-demand idle timer only sees GATT traffic, so it is refreshed in
    slices shorter than its delay while the report is awaited. Raises the
    translated timeout or disconnect error once the wait cannot continue.
    """
    loop = asyncio.get_running_loop()
    idle_delay = device.idle_disconnect_delay
    while True:
        device._note_activity()  # pylint: disable=protected-access
        wait_until = deadline
        if idle_delay is not None:
            wait_until = min(deadline, loop.time() + idle_delay / 2)
        report = await _wait_for_report_or_disconnect(
            device.datapoints, dp_id, after_revision, wait_until, disconnected
        )
        if report is not None:
            return report
        if disconnected.is_set():
            _ABANDONED_REVISIONS[device] = after_revision
            raise _key_error("lock_key_disconnected")
        if loop.time() >= deadline:
            _ABANDONED_REVISIONS[device] = after_revision
            raise _key_error("lock_key_setup_timeout")


async def _confirm_key_set(
    device: TuyaBLEDevice,
    dp_id: int,
    after_revision: int,
    disconnected: asyncio.Event,
) -> None:
    """Require a fresh successful DP 60 reply for the expected member.

    A reply is fresh only when its report revision is newer than the one
    recorded before the write. A reply for another member is ignored, and the
    wait ends early when the device disconnects instead of running out the
    timeout on a dead link.
    """
    deadline = asyncio.get_running_loop().time() + _KEY_REPLY_TIMEOUT
    while True:
        report = await _wait_for_key_report(
            device, dp_id, after_revision, disconnected, deadline
        )
        after_revision = report.report_revision
        reply = _key_reply(report)
        if reply is None:
            raise _key_error("lock_key_reply_invalid")
        result, member = reply
        if member != _KEY_MEMBER_ID:
            continue
        if result != 0:
            raise _key_error("lock_key_setup_rejected")
        return


def _ensure_key_datapoints(device: TuyaBLEDevice, dp_ids: tuple[int, ...]) -> None:
    """Create the key data points the device has not reported yet."""
    for dp_id in dp_ids:
        if device.datapoints[dp_id] is None:
            device.datapoints.get_or_create(dp_id, TuyaBLEDataPointType.DT_RAW, b"")


async def _install_key(
    lock: TuyaBLELock,
    dp_id: int,
    disconnected: asyncio.Event,
    code: str,
    timestamp: int,
) -> None:
    """Drain abandoned replies, write DP 60 and require its confirmation."""
    device = lock.device
    await _drain_abandoned_replies(device, dp_id)
    set_key = device.datapoints[dp_id]
    after_revision = set_key.report_revision if set_key is not None else 0
    await _write(
        lock, dp_id, TuyaBLEDataPointType.DT_RAW, _key_set_message(code, timestamp)
    )
    await _confirm_key_set(device, dp_id, after_revision, disconnected)


async def _install_key_and_replay(
    lock: TuyaBLELock,
    set_key_dp_id: int,
    unlock_key_dp_id: int,
    locked: bool,
    code: str,
    timestamp: int,
) -> None:
    """Install and confirm a one-time key, then replay it as a command.

    The disconnect event covers the whole sequence and is registered before
    the DP 60 write, so a drop after its acknowledgement is reported as a
    disconnect, not a timeout. It is removed in ``finally`` on success,
    failure and cancellation alike.
    """
    device = lock.device
    disconnected = asyncio.Event()
    unregister = device.register_disconnected_callback(disconnected.set)
    try:
        await _install_key(lock, set_key_dp_id, disconnected, code, timestamp)
        await _write(
            lock,
            unlock_key_dp_id,
            TuyaBLEDataPointType.DT_RAW,
            _key_command(locked, code),
        )
    except BLE_CONNECTION_EXCEPTIONS as err:
        raise _key_error("lock_key_command_failed") from err
    finally:
        unregister()


@requires_dp_ids("set_key_dp_id", "unlock_key_dp_id")
async def _write_keyed_code(lock: TuyaBLELock, locked: bool) -> None:
    """Install a one-time key, confirm it, then send its command.

    DP 60 is sent alone and its reply must confirm the expected member before
    DP 61 is sent alone: a bundled or unconfirmed command never releases the
    latch. One call's two steps, and concurrent calls for the same device, run
    under a per-device lock.
    """
    device = lock.device
    set_key_dp_id = lock.descriptor_dp_id("set_key_dp_id")
    unlock_key_dp_id = lock.descriptor_dp_id("unlock_key_dp_id")
    _ensure_key_datapoints(device, (set_key_dp_id, unlock_key_dp_id))
    code = _key_code()
    timestamp = int(dt_util.utcnow().timestamp())
    async with _key_lock(device):
        await _install_key_and_replay(
            lock, set_key_dp_id, unlock_key_dp_id, locked, code, timestamp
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
