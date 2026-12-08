"""Lock ``write`` / ``open`` handlers and lock button ``write`` handlers.

Lock ``write`` handlers are coroutines called as ``(lock, product, locked)``;
``open`` handlers and button ``write`` handlers as ``(entity, product)``. Each
awaits the data point write, so a rejected command fails the service call.
"""

from __future__ import annotations

import asyncio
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
_KEYED_COMMAND_LOCKS: WeakKeyDictionary[TuyaBLEDevice, asyncio.Lock] = (
    WeakKeyDictionary()
)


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


def _key_setup_result(report: TuyaBLEReport) -> bool | None:
    """Classify an exact wire reply without exposing or normalizing its bytes."""
    value = report.reported_value
    if report.dp_type != TuyaBLEDataPointType.DT_RAW or not isinstance(value, bytes):
        return False
    if len(value) != 3:
        return False
    if value[1:] != _KEY_MEMBER_ID.to_bytes(2, "big"):
        return None
    return value[0] == 0


class _KeySetupReply:
    """Consume fresh immutable replies, including repeated DPs in one packet."""

    def __init__(self, datapoint: TuyaBLEDataPoint) -> None:
        self.dp_id = datapoint.dp_id
        self.revision = datapoint.report_revision
        self.result: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.connection_lost = False
        self.active = False

    def begin(self, datapoint: TuyaBLEDataPoint) -> None:
        """Baseline only after the setup acquires the shared datapoint write lock."""
        self.ensure_connected()
        self.revision = datapoint.report_revision
        self.active = True

    def ensure_connected(self) -> None:
        """Reject a sequence interrupted by a disconnect, even after acceptance."""
        if self.connection_lost:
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
            accepted = _key_setup_result(report)
            if accepted is not None:
                self.result.set_result(accepted)

    def disconnected(self) -> None:
        """Fail a pending setup promptly if its connection is lost."""
        self.connection_lost = True
        if not self.result.done():
            self.result.set_result(False)


async def _send_keyed_pair(
    device: TuyaBLEDevice,
    datapoint: TuyaBLEDataPoint,
    payload: bytes,
    command: dict[int, bytes | bool | int | str],
) -> None:
    """Confirm setup and monitor disconnects through both queued writes."""
    reply = _KeySetupReply(datapoint)

    def setup_values() -> dict[int, bytes | bool | int | str]:
        reply.begin(datapoint)
        return {datapoint.dp_id: payload}

    def command_values() -> dict[int, bytes | bool | int | str]:
        reply.ensure_connected()
        return command

    remove_report = device.register_callback(reply.receive)
    remove_disconnect = device.register_disconnected_callback(reply.disconnected)
    try:
        await device.set_multiple_values(setup_values)
        try:
            accepted = await asyncio.wait_for(reply.result, _KEY_SETUP_TIMEOUT)
        except TimeoutError:
            raise HomeAssistantError(
                "Cabinet key setup was not confirmed; command was not sent."
            ) from None
        if not accepted:
            raise HomeAssistantError(_KEY_SETUP_FAILED)
        await device.set_multiple_values(command_values)
    finally:
        remove_report()
        remove_disconnect()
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
