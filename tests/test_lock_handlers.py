"""Shared smart-lock handlers, driven through fixture descriptors.

The fixture products below are test-only: they reproduce the lock semantics
ported from ha-tuya-ble/ha_tuya_ble#315, #324, #327, #339, #353 and #360 with
made-up product ids, so no shipping descriptor is involved. Each is loaded
through ``DeviceRegistry.load`` and built into entities by the platform
modules, then driven through the entity service methods.
"""

# pylint: disable=protected-access,too-many-lines
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime
import logging
from pathlib import Path
import time
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.lock.const import LockEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.tuya_ble import button, device_registry, lock
from custom_components.tuya_ble.device_descriptors.handlers.lock import (
    command as lock_command,
)
from custom_components.tuya_ble.device_registry import (
    DeviceRegistry,
    DeviceRegistryError,
    get_mapped_dp_ids,
)
from custom_components.tuya_ble.devices import (
    TuyaBLECoordinator,
    get_product_info_by_ids,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType
from custom_components.tuya_ble.tuya_ble.manager import TuyaBLEDeviceCredentials
from tests.conftest import (
    EntityDevice,
    FakeBleakClient,
    FakeBLEManager,
    add_dp,
    make_status_device,
)

# member id 1 | FFFF | check code | 01 | time | 0000 (synthetic)
MEMBER1_CHECK = base64.b64encode(
    b"\x00\x01\xff\xff12345678\x01\x01\x02\x03\x04\x00\x00"
).decode()
# The same check issued to app member 3 (ha-tuya-ble/ha_tuya_ble#360).
MEMBER3_CHECK = base64.b64encode(
    b"\x00\x03\xff\xff87654321\x01\x01\x02\x03\x04\x00\x00"
).decode()
NOW = datetime.fromtimestamp(0x6AD8EB64, tz=UTC)

FIXTURES = {
    # Lever lock: passage mode holds it open, DP 6 opens it momentarily.
    "jtmspro_testpass.yaml": """
category: jtmspro
product_id: testpass
entities:
  lock:
    - dp_id: 47
      translation_key: lock
      passage_dp_id: 33
      manual_lock_dp_id: 46
      open_dp_id: 6
      handlers:
        read: lock.state.passage_or_bolt
        write: lock.command.manual_lock_or_passage
        open: lock.command.momentary_open
  button:
    - dp_id: 6
      translation_key: bluetooth_unlock
      press_value: true
  switch:
    - dp_id: 33
      translation_key: free_passage_mode
""",
    # Handle lock: DP 33 is automatic locking, DP 71 the timestamped open.
    "jtmspro_testauto.yaml": """
category: jtmspro
product_id: testauto
sensitive_dp_ids: [71]
entities:
  lock:
    - dp_id: 33
      translation_key: lock
      open_dp_id: 71
      handlers:
        read: lock.state.automatic_lock
        write: lock.command.automatic_lock
        open: lock.command.timestamped_open
""",
    # Knob lock: manual_lock locks, an empty DP 71 write unlocks.
    "jtmspro_testraw.yaml": """
category: jtmspro
product_id: testraw
entities:
  lock:
    - dp_id: 47
      translation_key: lock
      manual_lock_dp_id: 46
      unlock_dp_id: 71
      handlers:
        write: lock.command.manual_lock_or_raw_unlock
  button:
    - dp_id: 71
      translation_key: bluetooth_unlock
      handlers:
        write: lock.command.press_raw_unlock
""",
    # Drawer lock CTL20H: DP47 reports state, DP46 locks, DP71 replays the
    # stored check code and key (ha-tuya-ble/ha_tuya_ble#361).
    "jtmspro_teststored.yaml": """
category: jtmspro
product_id: teststored
sensitive_dp_ids: [71]
entities:
  lock:
    - dp_id: 47
      translation_key: lock
      dp_type: 1
      manual_lock_dp_id: 46
      unlock_dp_id: 71
      open_dp_id: 71
      handlers:
        read: lock.state.reported_bolt
        write: lock.command.manual_lock_or_stored_check_unlock
        open: lock.command.stored_check_open
""",
    # Drawer lock: no truthful lock state, only a timestamped unlock button.
    "jtmspro_testbutton.yaml": """
category: jtmspro
product_id: testbutton
sensitive_dp_ids: [71]
entities:
  button:
    - dp_id: 71
      translation_key: bluetooth_unlock
      handlers:
        write: lock.command.press_timestamped_unlock
""",
    # Cabinet lock: DP 60/61 install and replay a one-time passwordless key.
    # There is no bolt report, so the lock state stays unknown (#220).
    "jtmspro_testkey.yaml": """
category: jtmspro
product_id: testkey
sensitive_dp_ids: [60, 61]
entities:
  lock:
    - dp_id: 61
      translation_key: lock
      dp_type: 0
      set_key_dp_id: 60
      unlock_key_dp_id: 61
      handlers:
        read: lock.state.unknown
        write: lock.command.passwordless_key_lock
        open: lock.command.passwordless_key_open
""",
}


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **files: str) -> Any:
    """Load *files* as the descriptor registry and rebuild the platform maps."""
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(device_registry, "_DEVICES_DIR", tmp_path)
    registry = DeviceRegistry.load()
    for module in (lock, button):
        monkeypatch.setattr(module, "get_registry", lambda: registry)
        monkeypatch.setattr(module, "mapping", module._build_mapping())
    monkeypatch.setattr(device_registry, "get_registry", lambda: registry)
    monkeypatch.setattr(
        "custom_components.tuya_ble.entity.get_registry", lambda: registry
    )
    return registry


@pytest.fixture(name="registry")
def fixture_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Load every fixture descriptor."""
    return _load(tmp_path, monkeypatch, **FIXTURES)


def _device(
    hass: HomeAssistant, product_id: str, ble_unlock_check: str | None = None
) -> tuple[EntityDevice, TuyaBLECoordinator]:
    """Return a device double for a fixture product, and its coordinator.

    Its manager hands out the credentials, as the offline manager does at
    runtime with the ones stored on the config entry.
    """
    credentials = TuyaBLEDeviceCredentials(
        uuid="u",
        local_key="k",
        device_id="dev",
        category="jtmspro",
        product_id=product_id,
        device_name="n",
        product_model="m",
        product_name="pm",
        ble_unlock_check=ble_unlock_check,
    )
    device = make_status_device(FakeBLEManager(credentials), device_cls=EntityDevice)
    device._device_info = credentials
    return device, TuyaBLECoordinator(hass, device)


def _lock(
    hass: HomeAssistant, product_id: str, ble_unlock_check: str | None = None
) -> tuple[lock.TuyaBLELock, EntityDevice]:
    """Build the fixture product's lock entity."""
    device, coordinator = _device(hass, product_id, ble_unlock_check)
    (mapping,) = lock.get_mapping_by_device(device)
    product = get_product_info_by_ids("jtmspro", product_id)
    entity = lock.TuyaBLELock(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity, device


def _button(
    hass: HomeAssistant, product_id: str, ble_unlock_check: str | None = None
) -> tuple[button.TuyaBLEButton, EntityDevice]:
    """Build the fixture product's button entity."""
    device, coordinator = _device(hass, product_id, ble_unlock_check)
    (mapping,) = button.get_mapping_by_device(device)
    product = get_product_info_by_ids("jtmspro", product_id)
    entity = button.TuyaBLEButton(hass, coordinator, device, product, mapping)
    entity.hass = hass
    return entity, device


def _value(device: EntityDevice, dp_id: int) -> Any:
    datapoint = device.datapoints[dp_id]
    assert datapoint is not None
    return datapoint.value


def _command(member: bytes, code: bytes) -> bytes:
    return b"\xff\xff" + member + code + bytes.fromhex("016ad8eb640001")


def _key_set(code: bytes, timestamp: int) -> bytes:
    return (
        b"\x01\x00\x07"
        + (timestamp - 300).to_bytes(4, "big")
        + (timestamp + 300).to_bytes(4, "big")
        + b"\x00\x01"
        + code
    )


def _answer_key_writes(
    device: EntityDevice,
    monkeypatch: pytest.MonkeyPatch,
    *,
    set_key_reply: bytes | None = b"\x00\x00\x07",
    command_reply: bytes | None = None,
) -> list[tuple[list[int], dict[int, Any]]]:
    """Record each key write with its values and reply to the configured DPs."""
    writes: list[tuple[list[int], dict[int, Any]]] = []

    async def send(datapoint_ids: list[int]) -> None:
        writes.append((
            list(datapoint_ids),
            {dp_id: _value(device, dp_id) for dp_id in datapoint_ids},
        ))
        if datapoint_ids == [60] and set_key_reply is not None:
            add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, set_key_reply)
        if datapoint_ids == [61] and command_reply is not None:
            add_dp(device, 61, TuyaBLEDataPointType.DT_RAW, command_reply)

    monkeypatch.setattr(device, "send_datapoints", send)
    return writes


async def _wait_for_report_waiter(device: EntityDevice) -> None:
    """Yield until the key sequence is waiting for a device report."""
    for _ in range(100):
        if device.datapoints._report_waiters:  # pylint: disable=protected-access
            return
        await asyncio.sleep(0)
    raise AssertionError("the key sequence never waited for a report")


def _key_command(action: int, code: bytes) -> bytes:
    return action.to_bytes(1, "big") + b"\x00\x07" + code + b"\x00\x00"


# --- passage mode, bolt state and momentary open (#324, #327) ---------------


@pytest.mark.usefixtures("registry")
async def test_passage_lock_state_follows_passage_and_bolt(
    hass: HomeAssistant,
) -> None:
    """Unknown until reported, then unlocked while either report is on."""
    entity, device = _lock(hass, "testpass")
    assert entity.is_locked is None
    add_dp(device, 33, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_locked is False
    add_dp(device, 33, TuyaBLEDataPointType.DT_BOOL, False)
    # The bolt has not reported, so a closed passage is not enough to lock.
    assert entity.is_locked is None
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_locked is False
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, False)
    assert entity.is_locked is True


@pytest.mark.usefixtures("registry")
async def test_passage_lock_bolt_report_alone(hass: HomeAssistant) -> None:
    """Without a passage report the bolt report alone decides, but not alone."""
    entity, device = _lock(hass, "testpass")
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, False)
    # The bolt closed but passage has never reported: state stays unknown.
    assert entity.is_locked is None
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_locked is False


@pytest.mark.usefixtures("registry")
async def test_lock_state_ignores_unconfirmed_writes(hass: HomeAssistant) -> None:
    """A command the lock has not reported back does not change the state."""
    passage, passage_device = _lock(hass, "testpass")
    await passage.async_unlock()
    assert _value(passage_device, 33) is True
    assert passage.is_locked is None
    add_dp(passage_device, 47, TuyaBLEDataPointType.DT_BOOL, False)
    # The unlock write was never confirmed, so passage is still unreported
    # and one negative report cannot call the lock closed.
    assert passage.is_locked is None
    add_dp(passage_device, 33, TuyaBLEDataPointType.DT_BOOL, False)
    assert passage.is_locked is True

    automatic, automatic_device = _lock(hass, "testauto")
    await automatic.async_lock()
    assert _value(automatic_device, 33) is True
    assert automatic.is_locked is None
    add_dp(automatic_device, 33, TuyaBLEDataPointType.DT_BOOL, True)
    await automatic.async_unlock()
    assert automatic.is_locked is True


@pytest.mark.usefixtures("registry")
async def test_passage_lock_commands(hass: HomeAssistant) -> None:
    """Lock writes manual_lock, unlock holds passage mode, open is momentary."""
    entity, device = _lock(hass, "testpass")
    assert entity.supported_features == LockEntityFeature.OPEN

    await entity.async_lock()
    assert device.sent == [[46]]
    assert _value(device, 46) is True

    await entity.async_unlock()
    assert device.sent[-1] == [33]
    assert _value(device, 33) is True

    for _ in range(2):
        await entity.async_open()
        assert device.sent[-1] == [6]
    assert _value(device, 6) is True
    assert device.datapoints[47] is None


@pytest.mark.usefixtures("registry")
async def test_momentary_button_never_toggles_off(hass: HomeAssistant) -> None:
    """Each press sends the trigger on, even when it is already on."""
    entity, device = _button(hass, "testpass")
    for _ in range(2):
        await entity.async_press()
        await hass.async_block_till_done()
    assert device.sent == [[6], [6]]
    assert _value(device, 6) is True


# --- automatic locking and timestamped DP 71 (#353, #360) -------------------


@pytest.mark.usefixtures("registry")
async def test_automatic_lock_state_and_commands(hass: HomeAssistant) -> None:
    """DP 33 on is locked; lock/unlock toggle automatic locking."""
    entity, device = _lock(hass, "testauto")
    assert entity.is_locked is None
    add_dp(device, 33, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_locked is True
    add_dp(device, 33, TuyaBLEDataPointType.DT_BOOL, False)
    assert entity.is_locked is False

    await entity.async_lock()
    assert _value(device, 33) is True
    await entity.async_unlock()
    assert _value(device, 33) is False
    assert device.sent == [[33], [33]]


@pytest.mark.usefixtures("registry")
@pytest.mark.parametrize(
    ("check", "expected"),
    [
        (MEMBER1_CHECK, _command(b"\x00\x01", b"12345678")),
        (MEMBER3_CHECK, _command(b"\x00\x03", b"87654321")),
    ],
)
async def test_timestamped_open(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, check: str, expected: bytes
) -> None:
    """Open writes the timestamped command for the check's own member id."""
    freezer.move_to(NOW)
    entity, device = _lock(hass, "testauto", check)
    assert entity.supported_features == LockEntityFeature.OPEN
    await entity.async_open()
    assert device.sent == [[71]]
    datapoint = device.datapoints[71]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_RAW
    assert datapoint.value == expected


@pytest.mark.usefixtures("registry")
@pytest.mark.parametrize(
    ("check", "key"),
    [
        (None, "ble_unlock_check_missing"),
        ("", "ble_unlock_check_missing"),
        ("not-base64!", "ble_unlock_check_invalid"),
        (
            base64.b64encode(
                b"\x00\x00" + base64.b64decode(MEMBER1_CHECK)[2:]
            ).decode(),
            "ble_unlock_check_invalid",
        ),
    ],
)
async def test_timestamped_open_rejects_bad_check(
    hass: HomeAssistant, check: str | None, key: str
) -> None:
    """A missing or malformed check fails the call before anything is written."""
    entity, device = _lock(hass, "testauto", check)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_open()
    assert err.value.translation_key == key
    assert device.datapoints[71] is None
    assert not device.sent
    if check:
        assert check not in str(err.value)


@pytest.mark.usefixtures("registry")
async def test_timestamped_button(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A lock with no lock entity unlocks from a button with the same command."""
    freezer.move_to(NOW)
    assert lock.get_mapping_by_device(_device(hass, "testbutton")[0]) == []
    entity, device = _button(hass, "testbutton", MEMBER3_CHECK)
    await entity.async_press()
    assert device.sent == [[71]]
    assert _value(device, 71) == _command(b"\x00\x03", b"87654321")


@pytest.mark.usefixtures("registry")
async def test_timestamped_open_without_credentials(hass: HomeAssistant) -> None:
    """A manager with no credentials counts as a missing check."""
    entity, device = _lock(hass, "testauto", MEMBER1_CHECK)
    device.device_manager = FakeBLEManager(None)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_open()
    assert err.value.translation_key == "ble_unlock_check_missing"
    assert not device.sent


@pytest.mark.usefixtures("registry")
async def test_timestamped_button_without_check(hass: HomeAssistant) -> None:
    """The button raises and writes nothing without a stored check."""
    entity, device = _button(hass, "testbutton")
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_press()
    assert err.value.translation_key == "ble_unlock_check_missing"
    assert device.datapoints[71] is None


# --- manual lock with a raw unlock trigger (#315, #339) ---------------------


@pytest.mark.usefixtures("registry")
async def test_raw_unlock_lock(hass: HomeAssistant) -> None:
    """Lock writes manual_lock on, unlock an empty raw DP 71; no open feature."""
    entity, device = _lock(hass, "testraw")
    assert entity.supported_features == 0
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, False)
    assert entity.is_locked is True

    await entity.async_lock()
    assert device.sent == [[46]]
    assert _value(device, 46) is True

    await entity.async_unlock()
    assert device.sent[-1] == [71]
    datapoint = device.datapoints[71]
    assert datapoint is not None
    assert datapoint.dp_type == TuyaBLEDataPointType.DT_RAW
    assert datapoint.value == b""
    assert _value(device, 46) is True

    await entity.async_open()
    assert len(device.sent) == 2


@pytest.mark.usefixtures("registry")
async def test_raw_unlock_button(hass: HomeAssistant) -> None:
    """The unlock button writes an empty raw DP 71 on every press."""
    entity, device = _button(hass, "testraw")
    await entity.async_press()
    await entity.async_press()
    assert device.sent == [[71], [71]]
    assert _value(device, 71) == b""


@pytest.mark.usefixtures("registry")
async def test_handler_press_failure_is_reported(hass: HomeAssistant) -> None:
    """A BLE failure inside a write handler fails the press, value rolled back."""
    entity, device = _button(hass, "testraw")
    with (
        patch.object(device, "send_datapoints", side_effect=BleakError("x")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await entity.async_press()
    assert err.value.translation_key == "button_press_failed"


# --- registry ---------------------------------------------------------------


def test_fixture_registry_maps_aux_dp_ids_and_sensitive_ids(registry: Any) -> None:
    """Handler data points count as mapped; sensitive ids reach product info."""
    assert {6, 33, 46, 47} <= get_mapped_dp_ids("jtmspro", "testpass")
    assert get_mapped_dp_ids("jtmspro", "testauto") >= {33, 71}
    assert get_product_info_by_ids("jtmspro", "testauto").sensitive_dp_ids == {71}
    assert get_product_info_by_ids("jtmspro", "testpass").sensitive_dp_ids == set()
    assert registry.get("jtmspro", "testbutton").sensitive_dp_ids == {71}


def test_unknown_product_has_no_sensitive_ids() -> None:
    """A product without a descriptor marks nothing sensitive."""
    assert get_product_info_by_ids("jtmspro", "missing").sensitive_dp_ids == set()


@pytest.mark.parametrize("value", ["33", 0, True, None])
def test_handler_without_its_dp_id_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    """A handler's declared ``*_dp_id`` field must hold a data point id."""
    passage = "" if value is None else f"      passage_dp_id: {value!r}\n"
    passage = passage.replace("'", '"')
    text = (
        "category: jtmspro\nproduct_id: testbad\nentities:\n  lock:\n"
        "    - dp_id: 47\n      translation_key: lock\n" + passage + "      handlers:\n"
        "        read: lock.state.passage_or_bolt\n"
    )
    with pytest.raises(DeviceRegistryError, match="passage_dp_id"):
        _load(tmp_path, monkeypatch, **{"jtmspro_testbad.yaml": text})


def test_button_rejects_press_value_with_write_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A button either writes a fixed value or runs a handler, not both."""
    text = (
        "category: jtmspro\nproduct_id: testbad\nentities:\n  button:\n"
        "    - dp_id: 71\n      press_value: true\n      handlers:\n"
        "        write: lock.command.press_raw_unlock\n"
    )
    with pytest.raises(DeviceRegistryError, match="press_value and a write"):
        _load(tmp_path, monkeypatch, **{"jtmspro_testbad.yaml": text})


def test_open_role_is_lock_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``open`` is rejected outside the lock platform."""
    text = (
        "category: jtmspro\nproduct_id: testbad\nentities:\n  button:\n"
        "    - dp_id: 6\n      handlers:\n"
        "        open: lock.command.momentary_open\n"
    )
    with pytest.raises(DeviceRegistryError, match="cannot use handler roles"):
        _load(tmp_path, monkeypatch, **{"jtmspro_testbad.yaml": text})


@pytest.mark.parametrize("value", ['"71"', "[0]", "[true]", '["71"]', "71"])
def test_invalid_sensitive_dp_ids_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """``sensitive_dp_ids`` must be a list of data point ids."""
    text = f"category: jtmspro\nproduct_id: testbad\nsensitive_dp_ids: {value}\n"
    with pytest.raises(DeviceRegistryError, match="sensitive_dp_ids"):
        _load(tmp_path, monkeypatch, **{"jtmspro_testbad.yaml": text})


@pytest.mark.usefixtures("registry")
async def test_stored_check_lock_state_and_commands(hass: HomeAssistant) -> None:
    """DP47 reports state; DP46 locks; DP71 replays the stored code and key.

    Unlike the timestamped variant, the command does not depend on the clock and
    stays the same across calls (ha-tuya-ble/ha_tuya_ble#361).
    """
    entity, device = _lock(hass, "teststored", MEMBER1_CHECK)
    assert entity.is_locked is None
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, False)
    assert entity.is_locked is True
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_locked is False

    assert entity.supported_features == LockEntityFeature.OPEN
    await entity.async_lock()
    assert _value(device, 46) is True
    await entity.async_unlock()
    expected = bytes.fromhex("ffff0001") + b"12345678" + bytes.fromhex("01010203040001")
    assert _value(device, 71) == expected
    assert device.sent == [[46], [71]]

    await entity.async_open()
    assert _value(device, 71) == expected
    assert device.sent == [[46], [71], [71]]


@pytest.mark.usefixtures("registry")
@pytest.mark.parametrize(
    ("check", "key"),
    [
        (None, "ble_unlock_check_missing"),
        ("not-base64!", "ble_unlock_check_invalid"),
    ],
)
async def test_stored_check_rejects_bad_check(
    hass: HomeAssistant, check: str | None, key: str
) -> None:
    """A missing or malformed check fails the call before anything is written."""
    entity, device = _lock(hass, "teststored", check)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == key
    assert device.datapoints[71] is None
    assert not device.sent


# --- passwordless key pair (#220, #263) --------------------------------------


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_commands_and_unknown_state(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DP 60 is confirmed before DP 61 is sent, one key at a time."""
    freezer.move_to(NOW)
    entity, device = _lock(hass, "testkey")
    writes = _answer_key_writes(device, monkeypatch)
    assert get_product_info_by_ids("jtmspro", "testkey").sensitive_dp_ids == {60, 61}
    assert entity.supported_features == LockEntityFeature.OPEN
    assert entity.is_locked is None

    with patch(
        "custom_components.tuya_ble.device_descriptors.handlers.lock.command.randbelow",
        return_value=12345678,
    ):
        await entity.async_lock()
    assert [ids for ids, _ in writes] == [[60], [61]]
    assert writes[0][1][60] == _key_set(b"12345678", 0x6AD8EB64)
    assert writes[1][1][61] == _key_command(0, b"12345678")
    add_dp(device, 61, TuyaBLEDataPointType.DT_RAW, b"reported-command")
    assert entity.is_locked is None

    writes.clear()
    with patch(
        "custom_components.tuya_ble.device_descriptors.handlers.lock.command.randbelow",
        return_value=87654321,
    ):
        await entity.async_unlock()
        await entity.async_open()
    assert [ids for ids, _ in writes] == [[60], [61], [60], [61]]
    assert writes[0][1][60] == _key_set(b"87654321", 0x6AD8EB64)
    assert writes[1][1][61] == _key_command(1, b"87654321")
    assert writes[2][1][60] == _key_set(b"87654321", 0x6AD8EB64)
    assert writes[3][1][61] == _key_command(1, b"87654321")
    assert entity.is_locked is None


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_write_failure_rolls_back(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected write leaves neither key data point with a stale value."""
    entity, device = _lock(hass, "testkey")
    monkeypatch.setattr(
        device, "send_datapoints", AsyncMock(side_effect=BleakError("x"))
    )
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_command_failed"
    assert _value(device, 60) == b""
    assert _value(device, 61) == b""


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_setup_rejected(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected DP 60 reply fails the call and never sends DP 61."""
    entity, device = _lock(hass, "testkey")
    writes = _answer_key_writes(device, monkeypatch, set_key_reply=b"\x01\x00\x07")
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_setup_rejected"
    assert [ids for ids, _ in writes] == [[60]]
    assert not device.datapoints._report_waiters


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_malformed_reply(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A truncated DP 60 reply fails instead of being read as success."""
    entity, device = _lock(hass, "testkey")
    writes = _answer_key_writes(device, monkeypatch, set_key_reply=b"\x00\x00")
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_reply_invalid"
    assert [ids for ids, _ in writes] == [[60]]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_setup_timeout(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing DP 60 reply times out instead of sending DP 61."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    entity, device = _lock(hass, "testkey")
    writes = _answer_key_writes(device, monkeypatch, set_key_reply=None)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_setup_timeout"
    assert [ids for ids, _ in writes] == [[60]]
    assert not device.datapoints._report_waiters


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_discards_late_reply_from_abandoned_sequence(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A late DP 60 success from a timed-out sequence never confirms the next one."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    monkeypatch.setattr(lock_command, "_DRAIN_QUIET_PERIOD", 0.2)
    monkeypatch.setattr(lock_command, "_DRAIN_BUDGET", 0.6)
    entity, device = _lock(hass, "testkey")

    writes = _answer_key_writes(device, monkeypatch, set_key_reply=None)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_setup_timeout"
    assert [ids for ids, _ in writes] == [[60]]

    # The abandoned sequence's success reply arrives while the next sequence
    # is draining, and is discarded instead of confirming its key.
    writes.clear()
    with caplog.at_level(logging.DEBUG):
        task = asyncio.create_task(entity.async_unlock())
        await _wait_for_report_waiter(device)
        add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, b"\x00\x00\x07")
        with pytest.raises(HomeAssistantError) as err:
            await task
    assert err.value.translation_key == "lock_key_setup_timeout"
    assert [ids for ids, _ in writes] == [[60]]
    assert "Discarding late key reply: result 0, member 7, 3 bytes" in caplog.text

    # A fresh reply to the new DP 60 write lets the sequence complete.
    writes = _answer_key_writes(device, monkeypatch)
    await entity.async_unlock()
    assert [ids for ids, _ in writes] == [[60], [61]]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_drain_respects_budget(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drain gives up at its total budget when no report arrives."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    # A quiet period longer than the budget must not extend the drain.
    monkeypatch.setattr(lock_command, "_DRAIN_QUIET_PERIOD", 1.0)
    monkeypatch.setattr(lock_command, "_DRAIN_BUDGET", 0.1)
    entity, device = _lock(hass, "testkey")

    _answer_key_writes(device, monkeypatch, set_key_reply=None)
    with pytest.raises(HomeAssistantError):
        await entity.async_unlock()

    writes = _answer_key_writes(device, monkeypatch)
    started = time.monotonic()
    await entity.async_unlock()
    assert time.monotonic() - started < 0.9
    assert [ids for ids, _ in writes] == [[60], [61]]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_drain_logs_metadata_only(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Discarded replies are logged without their payload or the key code."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    monkeypatch.setattr(lock_command, "_DRAIN_QUIET_PERIOD", 0.05)
    monkeypatch.setattr(lock_command, "_DRAIN_BUDGET", 0.2)
    monkeypatch.setattr(lock_command, "randbelow", lambda _limit: 12345678)
    entity, device = _lock(hass, "testkey")
    device.datapoints.sensitive_ids = {60, 61}

    with caplog.at_level(logging.DEBUG):
        _answer_key_writes(device, monkeypatch, set_key_reply=None)
        with pytest.raises(HomeAssistantError):
            await entity.async_unlock()

        # The late reply repeats the generated code after the result and member.
        add_dp(
            device,
            60,
            TuyaBLEDataPointType.DT_RAW,
            b"\x00\x00\x07" + b"12345678",
        )
        with pytest.raises(HomeAssistantError):
            await entity.async_unlock()

    assert "Discarding late key reply: result 0, member 7, 11 bytes" in caplog.text
    assert "12345678" not in caplog.text


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_ignores_unrelated_replies(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale or other-member DP 60 reply never confirms the key setup."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    entity, device = _lock(hass, "testkey")
    add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, b"\x00\x00\x07")
    writes = _answer_key_writes(device, monkeypatch, set_key_reply=b"\x00\x00\x09")
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_setup_timeout"
    assert [ids for ids, _ in writes] == [[60]]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_ignores_command_reply(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DP 61 invalid-key report does not confirm the DP 60 key setup."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    entity, device = _lock(hass, "testkey")
    sent: list[list[int]] = []

    async def send(datapoint_ids: list[int]) -> None:
        sent.append(datapoint_ids)
        if datapoint_ids == [60]:
            add_dp(device, 61, TuyaBLEDataPointType.DT_RAW, b"\x02\x00\x07")

    monkeypatch.setattr(device, "send_datapoints", send)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_setup_timeout"
    assert sent == [[60]]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_batched_reply(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DP 60 reply arriving in a batch with other reports still confirms it."""
    entity, device = _lock(hass, "testkey")
    sent: list[list[int]] = []

    async def send(datapoint_ids: list[int]) -> None:
        sent.append(datapoint_ids)
        if datapoint_ids == [60]:
            # One device packet can carry several data points, and a data
            # point can even appear twice in it.
            add_dp(device, 8, TuyaBLEDataPointType.DT_VALUE, 88)
            add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, b"\x00\x00\x07")
            add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, b"\x00\x00\x07")

    monkeypatch.setattr(device, "send_datapoints", send)
    await entity.async_unlock()
    assert sent == [[60], [61]]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_batched_mixed_member_reply(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier member-7 success is consumed before a later unrelated reply."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    entity, device = _lock(hass, "testkey")
    sent: list[list[int]] = []

    async def send(datapoint_ids: list[int]) -> None:
        sent.append(datapoint_ids)
        if datapoint_ids == [60]:
            # The expected member's success arrives first, another member's
            # reply second, both in one packet.
            add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, b"\x00\x00\x07")
            add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, b"\x00\x00\x09")

    monkeypatch.setattr(device, "send_datapoints", send)
    await entity.async_unlock()
    assert sent == [[60], [61]]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_disconnect_aborts(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disconnect while waiting for DP 60 fails the call and cleans up."""
    entity, device = _lock(hass, "testkey")
    writes = _answer_key_writes(device, monkeypatch, set_key_reply=None)
    task = asyncio.create_task(entity.async_unlock())
    await _wait_for_report_waiter(device)
    device._fire_disconnected_callbacks()  # pylint: disable=protected-access
    with pytest.raises(HomeAssistantError) as err:
        await task
    assert err.value.translation_key == "lock_key_disconnected"
    assert [ids for ids, _ in writes] == [[60]]
    assert not device.datapoints._report_waiters
    await entity.coordinator.async_shutdown()


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_disconnect_during_write_aborts(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A drop right after the DP 60 write is a disconnect, not a timeout.

    The write acknowledgement can arrive just before the link drops, so the
    write still returns successfully. The confirmation must observe that
    disconnect instead of waiting out its whole deadline.
    """
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.05)
    entity, device = _lock(hass, "testkey")
    sent: list[list[int]] = []

    async def send(datapoint_ids: list[int]) -> None:
        sent.append(datapoint_ids)
        if datapoint_ids == [60]:
            device._fire_disconnected_callbacks()  # pylint: disable=protected-access

    monkeypatch.setattr(device, "send_datapoints", send)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_disconnected"
    assert sent == [[60]]
    await entity.coordinator.async_shutdown()


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_keeps_on_demand_link_open(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The idle timer cannot close the link before the confirmation deadline."""
    monkeypatch.setattr(lock_command, "_KEY_REPLY_TIMEOUT", 0.4)
    entity, device = _lock(hass, "testkey")
    device._idle_disconnect_delay = 0.1
    client = FakeBleakClient()
    device._client = cast(Any, client)
    device._is_paired = True
    device._note_activity()
    _answer_key_writes(device, monkeypatch, set_key_reply=None)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_unlock()
    assert err.value.translation_key == "lock_key_setup_timeout"
    # Four idle delays later the link is still up: the wait kept it active.
    assert device._client is client
    assert client.is_connected
    await device.stop()


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_concurrent_calls_do_not_interleave(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent lock and Open calls run their DP 60/61 pairs one at a time."""
    entity, device = _lock(hass, "testkey")
    order: list[str] = []
    active = 0
    peak = 0

    async def send(datapoint_ids: list[int]) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            order.append(f"{datapoint_ids[0]}:start")
            # Without the per-device lock the concurrent call would run here.
            await asyncio.sleep(0)
            if datapoint_ids == [60]:
                add_dp(device, 60, TuyaBLEDataPointType.DT_RAW, b"\x00\x00\x07")
            order.append(f"{datapoint_ids[0]}:end")
        finally:
            active -= 1

    monkeypatch.setattr(device, "send_datapoints", send)
    await asyncio.gather(entity.async_unlock(), entity.async_open())
    assert peak == 1
    assert order == [
        "60:start",
        "60:end",
        "61:start",
        "61:end",
        "60:start",
        "60:end",
        "61:start",
        "61:end",
    ]


@pytest.mark.usefixtures("registry")
async def test_passwordless_key_cancellation_cleans_up(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling the wait removes it and releases the per-device lock."""
    entity, device = _lock(hass, "testkey")
    _answer_key_writes(device, monkeypatch, set_key_reply=None)
    task = asyncio.create_task(entity.async_unlock())
    await _wait_for_report_waiter(device)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not device.datapoints._report_waiters

    _answer_key_writes(device, monkeypatch)
    await entity.async_open()


@pytest.mark.parametrize("missing", ["set_key_dp_id", "unlock_key_dp_id"])
def test_passwordless_key_handler_requires_both_dp_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Neither key data point may be omitted from a descriptor."""
    key_ids = {"set_key_dp_id": 60, "unlock_key_dp_id": 61}
    key_ids.pop(missing)
    fields = "".join(f"      {key}: {value}\n" for key, value in key_ids.items())
    text = (
        "category: jtmspro\nproduct_id: testbad\nentities:\n  lock:\n"
        "    - dp_id: 61\n      translation_key: lock\n      dp_type: 0\n"
        + fields
        + "      handlers:\n"
        "        write: lock.command.passwordless_key_lock\n"
    )
    with pytest.raises(DeviceRegistryError, match=missing):
        _load(tmp_path, monkeypatch, **{"jtmspro_testbad.yaml": text})
