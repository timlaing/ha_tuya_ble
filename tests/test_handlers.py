"""Unit tests for the YAML device-descriptor handlers package."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import sensor as sensor_platform
from custom_components.tuya_ble.device_descriptors import handlers
from custom_components.tuya_ble.device_descriptors.handlers import (
    battery,
    measurement,
    pool_skimmer,
    raw,
    rssi,
    temperature,
    water_valve,
)
from custom_components.tuya_ble.device_descriptors.handlers.fingerbot import (
    mode as fingerbot_mode,
)
from custom_components.tuya_ble.device_descriptors.handlers.fingerbot import (
    polarity as fingerbot_polarity,
)
from custom_components.tuya_ble.device_descriptors.handlers.fingerbot import (
    program as fingerbot_program,
)
from custom_components.tuya_ble.devices import TuyaBLEProductInfo
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType
from tests.conftest import add_dp, build_context, make_product_info

pytestmark = pytest.mark.filterwarnings("ignore::RuntimeWarning")


def make_fake_owner(datapoints: dict[int, Any], signal: int = -55) -> Any:
    """Build a fake entity/device owner with the given datapoints."""
    called: list[object] = []

    def _create_task(coro: Any) -> None:
        called.append(coro)
        coro.close()

    hass = SimpleNamespace(task_calls=called, create_task=_create_task)
    owner = SimpleNamespace(
        hass=hass,
        rssi=signal,
        dp_id=104,
        set_native_value_calls=[],
        task_calls=called,
    )

    class _Datapoints(dict[int, Any]):
        def __getitem__(self, key: int) -> Any:
            return dict.get(self, key)

    owner.datapoints = _Datapoints(datapoints)
    owner.device = owner

    def _set_native_value(value: object) -> None:
        owner.set_native_value_calls.append(value)

    owner.set_native_value = _set_native_value
    return owner


def make_datapoint(value: Any, raw_value: bytes | None = None) -> Any:
    """Build a fake datapoint with a recorded setter."""
    call = {"value": value, "set_calls": []}

    async def _set_value(new_value: object) -> None:
        call["set_calls"].append(new_value)
        call["value"] = new_value

    dp = SimpleNamespace(value=value, set_value=_set_value, raw_value=raw_value)
    dp.value = value
    return dp


def make_fingerbot_product() -> TuyaBLEProductInfo:
    """Build product info for a Fingerbot with a program."""
    return make_product_info(name="Fingerbot", mode=2, switch=1, program=7)


def _mode_dp(product: TuyaBLEProductInfo) -> int:
    """Return the fingerbot mode dp_id, asserting it is present."""
    dp_id = product.fingerbot_mode_dp_id
    assert dp_id is not None
    return dp_id


def _program_dp(product: TuyaBLEProductInfo) -> int:
    """Return the fingerbot program dp_id, asserting it is present."""
    dp_id = product.fingerbot_program_dp_id
    assert dp_id is not None
    return dp_id


def test_resolve_handler_dotted_path() -> None:
    """resolve_handler returns a callable for a dotted path."""
    fn = handlers.resolve_handler("fingerbot.program.get_position")
    assert callable(fn)
    assert fn is fingerbot_program.get_position


def test_resolve_handler_bad_path_raises() -> None:
    """resolve_handler rejects paths without a module component."""
    with pytest.raises(ValueError):
        handlers.resolve_handler("no_module_here")


def test_resolve_handler_non_callable_raises() -> None:
    """resolve_handler rejects resolved attributes that are not callable."""
    with pytest.raises(TypeError):
        handlers.resolve_handler("battery.__name__")


def test_resolve_handler_module_attribute_exists() -> None:
    """resolve_handler surfaces unknown attribute errors as AttributeError."""
    with pytest.raises(AttributeError):
        handlers.resolve_handler("battery.does_not_exist")


def test_battery_enum_sets_percentage() -> None:
    """battery_enum converts the enum datapoint to a percentage."""
    owner = make_fake_owner({104: make_datapoint(4)})
    battery.battery_enum(owner)
    assert owner.set_native_value_calls == [80.0]


def test_battery_enum_ignores_non_int() -> None:
    """battery_enum ignores a non-integer datapoint value."""
    owner = make_fake_owner({104: make_datapoint("high")})
    battery.battery_enum(owner)
    assert owner.set_native_value_calls == []


def test_battery_enum_ignores_bool() -> None:
    """battery_enum ignores a boolean datapoint value."""
    owner = make_fake_owner({104: make_datapoint(True)})
    battery.battery_enum(owner)
    assert owner.set_native_value_calls == []


def test_battery_enum_clamps_range() -> None:
    """battery_enum clamps the enum value to the 1..5 range."""
    owner = make_fake_owner({104: make_datapoint(9)})
    battery.battery_enum(owner)
    assert owner.set_native_value_calls == [100.0]


def test_battery_enum_missing_datapoint() -> None:
    """battery_enum handles a missing datapoint gracefully."""
    owner = make_fake_owner({})
    battery.battery_enum(owner)
    assert owner.set_native_value_calls == []


def test_rssi_sensor_sets_signal() -> None:
    """rssi sets the native value from the device rssi."""
    owner = make_fake_owner({}, signal=-70)
    rssi.rssi(owner)
    assert owner.set_native_value_calls == [-70]


def test_water_valve_in_switch_mode_true() -> None:
    """is_water_valve_in_switch_mode is True when product is a water valve."""
    entity: Any = SimpleNamespace()
    product = make_product_info(name="Valve", water_valve=1)
    assert water_valve.is_water_valve_in_switch_mode(entity, product)


def test_water_valve_in_switch_mode_false() -> None:
    """is_water_valve_in_switch_mode is False for non-water-valve products."""
    entity: Any = SimpleNamespace()
    product = TuyaBLEProductInfo(name="Switch")
    assert not water_valve.is_water_valve_in_switch_mode(entity, product)


def test_water_valve_set_on() -> None:
    """set_16wgjvck_water_valve sends the expected datapoints when enabled."""
    switch: Any = SimpleNamespace(sent=[])

    def _send(dp_values: list[tuple[int, object, object]]) -> None:
        switch.sent.append(dp_values)

    def _send_one(dp_id: int, dp_type: object, value: object) -> None:
        switch.sent.append([(dp_id, dp_type, value)])

    switch.send_multiple_dp_values = _send
    switch.send_dp_value = _send_one
    switch.device = SimpleNamespace(
        datapoints={
            15: make_datapoint(45),
            11: make_datapoint(20),
            2: make_datapoint(80),
        }
    )
    product = TuyaBLEProductInfo(name="Valve")
    water_valve.set_16wgjvck_water_valve(switch, product, True)
    assert switch.sent[0][0][0] == 1
    assert switch.sent[0][0][2] is True
    assert switch.sent[0][1][2] == 80
    assert switch.sent[0][2][2] == 45


def test_water_valve_set_off() -> None:
    """set_16wgjvck_water_valve sends only dp 1 off when disabled."""
    switch: Any = SimpleNamespace(sent=[])

    def _send_one(dp_id: int, dp_type: object, value: object) -> None:
        switch.sent.append([(dp_id, dp_type, value)])

    switch.send_dp_value = _send_one
    switch.device = SimpleNamespace(datapoints={})
    product = TuyaBLEProductInfo(name="Valve")
    water_valve.set_16wgjvck_water_valve(switch, product, False)
    assert len(switch.sent) == 1
    assert switch.sent[0][0][0] == 1
    assert switch.sent[0][0][2] is False


def _skimmer_switch(run_state: Any) -> Any:
    """Build a pool-skimmer switch fake reporting ``run_state`` (or none)."""
    switch: Any = SimpleNamespace(sent=[])

    def _send_one(dp_id: int, dp_type: object, value: object) -> None:
        switch.sent.append((dp_id, dp_type, value))

    class _Datapoints(dict[int, Any]):
        def __getitem__(self, key: int) -> Any:
            return dict.get(self, key)

    switch.send_dp_value = _send_one
    reported = {} if run_state is None else {5: make_datapoint(run_state)}
    switch.device = SimpleNamespace(datapoints=_Datapoints(reported))
    return switch


@pytest.mark.parametrize(("run_state", "expected"), [(2, True), (1, False)])
def test_pool_skimmer_cleaning_running(run_state: int, expected: bool) -> None:
    """DP 5 = 2 means cleaning, any other value means paused."""
    switch = _skimmer_switch(run_state)
    product = TuyaBLEProductInfo(name="Pool Skimmer V1T")
    assert pool_skimmer.cleaning_running(switch, product) is expected


@pytest.mark.parametrize("reported", [None, "no-value"])
def test_pool_skimmer_cleaning_running_unknown(reported: Any) -> None:
    """A missing run-state report (or value) gives an unknown state."""
    switch = _skimmer_switch(None)
    if reported == "no-value":
        switch.device.datapoints[5] = make_datapoint(None)
    product = TuyaBLEProductInfo(name="Pool Skimmer V1T")
    assert pool_skimmer.cleaning_running(switch, product) is None


def test_pool_skimmer_turn_on_writes_auto_mode() -> None:
    """Turning on a paused skimmer writes work mode auto (DP 3 = 0)."""
    switch = _skimmer_switch(1)
    product = TuyaBLEProductInfo(name="Pool Skimmer V1T")
    pool_skimmer.set_cleaning(switch, product, True)
    assert switch.sent == [(3, TuyaBLEDataPointType.DT_ENUM, 0)]


def test_pool_skimmer_turn_on_without_report_writes_auto_mode() -> None:
    """Turning on with no reported state still writes work mode auto."""
    switch = _skimmer_switch(None)
    product = TuyaBLEProductInfo(name="Pool Skimmer V1T")
    pool_skimmer.set_cleaning(switch, product, True)
    assert switch.sent == [(3, TuyaBLEDataPointType.DT_ENUM, 0)]


def test_pool_skimmer_turn_off_sends_stop_toggle() -> None:
    """Turning off a running skimmer sends the stop toggle (DP 4 = 4)."""
    switch = _skimmer_switch(2)
    product = TuyaBLEProductInfo(name="Pool Skimmer V1T")
    pool_skimmer.set_cleaning(switch, product, False)
    assert switch.sent == [(4, TuyaBLEDataPointType.DT_ENUM, 4)]


@pytest.mark.parametrize(
    ("run_state", "requested"), [(2, True), (1, False), (None, False)]
)
def test_pool_skimmer_command_is_idempotent(run_state: Any, requested: bool) -> None:
    """No command is sent when the reported state already matches.

    The stop command toggles pause/run, so sending it while paused would
    start the skimmer instead of stopping it.
    """
    switch = _skimmer_switch(run_state)
    product = TuyaBLEProductInfo(name="Pool Skimmer V1T")
    pool_skimmer.set_cleaning(switch, product, requested)
    assert switch.sent == []


def _valve_switch_with(datapoints: dict[int, Any]) -> Any:
    """Build a water-valve switch fake wired to the given datapoints."""
    switch: Any = SimpleNamespace(sent=[])

    def _send(dp_values: list[tuple[int, object, object]]) -> None:
        switch.sent.append(dp_values)

    class _Datapoints(dict[int, Any]):
        def __getitem__(self, key: int) -> Any:
            return dict.get(self, key)

    switch.send_multiple_dp_values = _send
    switch.device = SimpleNamespace(datapoints=_Datapoints(datapoints))
    return switch


def _valve_switch_with_missing(dp_ids: list[int]) -> Any:
    """Build a water-valve switch whose listed datapoints are all None."""
    datapoints: dict[int, Any] = {i: None for i in dp_ids}
    return _valve_switch_with(datapoints)


def test_water_valve_set_on_uses_defaults_when_missing() -> None:
    """Water valve falls back to defaults when datapoints are absent."""
    product = TuyaBLEProductInfo(name="Valve")
    switch = _valve_switch_with({15: None, 11: None, 2: None})
    water_valve.set_16wgjvck_water_valve(switch, product, True)
    assert switch.sent[0][1][2] == 100
    assert switch.sent[0][2][2] == 60


def test_water_valve_set_on_uses_dp11_when_dp15_unset() -> None:
    """Water valve reads dp 11 when dp 15 is unset."""
    product = TuyaBLEProductInfo(name="Valve")
    switch = _valve_switch_with({
        15: None,
        11: make_datapoint(35),
        2: make_datapoint(90),
    })
    water_valve.set_16wgjvck_water_valve(switch, product, True)
    assert switch.sent[0][1][2] == 90
    assert switch.sent[0][2][2] == 35


def test_water_valve_set_on_zeroes_raised() -> None:
    """Water valve clamps negative dp 11 / dp 2 values to defaults."""
    product = TuyaBLEProductInfo(name="Valve")
    switch = _valve_switch_with({15: make_datapoint(-5), 2: make_datapoint(-5)})
    water_valve.set_16wgjvck_water_valve(switch, product, True)
    assert switch.sent[0][1][2] == 100
    assert switch.sent[0][2][2] == 60


def test_water_valve_set_on_unset_dp11_value() -> None:
    """Water valve uses the default when dp 11 exists with a falsy value."""
    product = TuyaBLEProductInfo(name="Valve")
    switch = _valve_switch_with({
        15: None,
        11: make_datapoint(0),
        2: make_datapoint(50),
    })
    water_valve.set_16wgjvck_water_valve(switch, product, True)
    assert switch.sent[0][2][2] == 60


# ---- raw payload handlers ----


def test_raw_hex_reports_payload_as_hex() -> None:
    """raw_hex renders the raw payload as a lowercase hex string."""
    owner = make_fake_owner({})
    owner.dp_id = 101
    owner.datapoints[101] = make_datapoint(b"", b"\x01\x02\xab")
    raw.raw_hex(owner)
    assert owner.set_native_value_calls == ["0102ab"]


def test_raw_hex_empty_payload() -> None:
    """raw_hex reports no value for an empty payload."""
    owner = make_fake_owner({})
    owner.dp_id = 101
    owner.datapoints[101] = make_datapoint(b"", b"")
    raw.raw_hex(owner)
    assert owner.set_native_value_calls == [None]


def test_raw_hex_without_raw_value() -> None:
    """raw_hex reports no value when the device sent no raw payload."""
    owner = make_fake_owner({})
    owner.dp_id = 101
    owner.datapoints[101] = make_datapoint(5)
    raw.raw_hex(owner)
    assert owner.set_native_value_calls == [None]


def test_raw_hex_missing_datapoint() -> None:
    """raw_hex leaves the sensor alone when the data point is absent."""
    owner = make_fake_owner({})
    owner.dp_id = 101
    raw.raw_hex(owner)
    assert owner.set_native_value_calls == []


# ---- fingerbot mode handlers ----


def test_in_program_mode_true() -> None:
    """in_program_mode is True when the mode datapoint equals 2."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_mode_dp(product): make_datapoint(2)})
    assert fingerbot_mode.in_program_mode(owner, product)


def test_in_program_mode_false_no_datapoint() -> None:
    """in_program_mode defaults True when the datapoint is absent."""
    product = make_fingerbot_product()
    owner = make_fake_owner({})
    assert fingerbot_mode.in_program_mode(owner, product)


def test_not_in_program_mode_true() -> None:
    """not_in_program_mode is True when the mode is not 2."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_mode_dp(product): make_datapoint(1)})
    assert fingerbot_mode.not_in_program_mode(owner, product)


def test_in_switch_mode_true() -> None:
    """in_switch_mode is True when the mode datapoint equals 1."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_mode_dp(product): make_datapoint(1)})
    assert fingerbot_mode.in_switch_mode(owner, product)


def test_in_push_mode_true() -> None:
    """in_push_mode is True when the mode datapoint equals 0."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_mode_dp(product): make_datapoint(0)})
    assert fingerbot_mode.in_push_mode(owner, product)


def test_mode_handlers_default_true_without_fingerbot() -> None:
    """Mode handlers default True for non-fingerbot products."""
    product = TuyaBLEProductInfo(name="Plain")
    owner = make_fake_owner({})
    assert fingerbot_mode.in_program_mode(owner, product)
    assert fingerbot_mode.in_switch_mode(owner, product)
    assert fingerbot_mode.in_push_mode(owner, product)
    assert fingerbot_mode.not_in_program_mode(owner, product)


def test_mode_handlers_default_true_missing_mode_datapoint() -> None:
    """Mode handlers default True when the mode datapoint is missing."""
    product = make_fingerbot_product()
    owner = make_fake_owner({})
    assert fingerbot_mode.in_program_mode(owner, product)
    assert fingerbot_mode.in_switch_mode(owner, product)
    assert fingerbot_mode.in_push_mode(owner, product)
    assert fingerbot_mode.not_in_program_mode(owner, product)


def test_repeat_count_available_finite() -> None:
    """repeat_count_available is True for a finite repeat count."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _mode_dp(product): make_datapoint(2),
        _program_dp(product): make_datapoint(b"\x00\x0a" + b"\x00\x00\x00"),
    })
    assert fingerbot_mode.repeat_count_available(owner, product)


def test_repeat_count_available_forever() -> None:
    """repeat_count_available is False for the 0xFFFF repeat marker."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _mode_dp(product): make_datapoint(2),
        _program_dp(product): make_datapoint(b"\xff\xff" + b"\x00\x00\x00"),
    })
    assert not fingerbot_mode.repeat_count_available(owner, product)


def test_repeat_count_available_defaults() -> None:
    """repeat_count_available defaults True without mode/program datapoints."""
    product = make_fingerbot_product()
    owner = make_fake_owner({})
    assert fingerbot_mode.repeat_count_available(owner, product)


def test_repeat_count_available_non_fingerbot() -> None:
    """repeat_count_available defaults True for non-fingerbot products."""
    product = TuyaBLEProductInfo(name="Plain")
    owner = make_fake_owner({})
    assert fingerbot_mode.repeat_count_available(owner, product)


def test_repeat_count_available_not_in_program_mode() -> None:
    """repeat_count_available is False when the mode is not program mode."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_mode_dp(product): make_datapoint(1)})
    assert not fingerbot_mode.repeat_count_available(owner, product)


# ---- fingerbot program handlers ----


def test_get_repeat_count() -> None:
    """get_repeat_count returns the repeat count as a float."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _program_dp(product): make_datapoint(b"\x00\x05\x00\x00\x00")
    })
    assert fingerbot_program.get_repeat_count(owner, product) == 5.0


def test_get_repeat_count_missing() -> None:
    """get_repeat_count returns None without the program datapoint."""
    product = make_fingerbot_product()
    owner = make_fake_owner({})
    assert fingerbot_program.get_repeat_count(owner, product) is None


def test_set_repeat_count() -> None:
    """set_repeat_count rebuilds the first two bytes and schedules a write."""
    product = make_fingerbot_product()
    data = bytearray(b"\x00\x05\x00\x00\x00")
    owner = make_fake_owner({_program_dp(product): make_datapoint(bytes(data))})
    fingerbot_program.set_repeat_count(owner, product, 7.0)
    assert len(owner.hass.task_calls) == 1


def test_get_repeat_forever_true() -> None:
    """get_repeat_forever returns True for the 0xFFFF marker."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _program_dp(product): make_datapoint(b"\xff\xff\x00\x00\x00")
    })
    assert fingerbot_program.get_repeat_forever(owner, product) is True


def test_get_repeat_forever_false() -> None:
    """get_repeat_forever returns False for a finite repeat count."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _program_dp(product): make_datapoint(b"\x00\x05\x00\x00\x00")
    })
    assert fingerbot_program.get_repeat_forever(owner, product) is False


def test_get_repeat_forever_missing() -> None:
    """get_repeat_forever returns None for a non-fingerbot product."""
    product = TuyaBLEProductInfo(name="Plain")
    owner = make_fake_owner({})
    assert fingerbot_program.get_repeat_forever(owner, product) is None


def test_set_repeat_forever_true() -> None:
    """set_repeat_forever writes the 0xFFFF marker when enabled."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _program_dp(product): make_datapoint(b"\x00\x05\x00\x00\x00")
    })
    fingerbot_program.set_repeat_forever(owner, product, True)
    assert len(owner.hass.task_calls) == 1


def test_set_repeat_forever_false() -> None:
    """set_repeat_forever writes 1 when disabling the forever repeat."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _program_dp(product): make_datapoint(b"\xff\xff\x00\x00\x00")
    })
    fingerbot_program.set_repeat_forever(owner, product, False)
    assert len(owner.hass.task_calls) == 1


def test_get_position() -> None:
    """get_position returns the third program byte as a float."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_program_dp(product): make_datapoint(b"\x00\x00\x0a\x00")})
    assert fingerbot_program.get_position(owner, product) == 10.0


def test_get_position_missing() -> None:
    """get_position returns None for non-fingerbot products."""
    product = TuyaBLEProductInfo(name="Plain")
    owner = make_fake_owner({})
    assert fingerbot_program.get_position(owner, product) is None


def test_set_position() -> None:
    """set_position rebuilds the third byte and schedules a write."""
    product = make_fingerbot_product()
    owner = make_fake_owner({
        _program_dp(product): make_datapoint(b"\x00\x00\x00\x00\x00")
    })
    fingerbot_program.set_position(owner, product, 42.0)
    assert len(owner.hass.task_calls) == 1


def test_get_program_multiple_steps() -> None:
    """get_program formats multiple steps with semicolon separators."""
    product = make_fingerbot_product()
    program = b"\x00\x00\x00\x02" + b"\x05\x00\x0a" + b"\x06\x00\x64"
    owner = make_fake_owner({_program_dp(product): make_datapoint(program)})
    assert fingerbot_program.get_program(owner, product) == "5/10;6/100"


def test_get_program_missing() -> None:
    """get_program returns None for non-fingerbot products."""
    product = TuyaBLEProductInfo(name="Plain")
    owner = make_fake_owner({})
    assert fingerbot_program.get_program(owner, product) is None


def test_set_program() -> None:
    """set_program rebuilds the program string and schedules a write."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_program_dp(product): make_datapoint(b"\x00\x00\x00\x00")})
    fingerbot_program.set_program(owner, product, "5/10;6")
    assert len(owner.hass.task_calls) == 1


def test_set_program_non_fingerbot_noop() -> None:
    """set_program does nothing for non-fingerbot products."""
    product = TuyaBLEProductInfo(name="Plain")
    owner = make_fake_owner({})
    fingerbot_program.set_program(owner, product, "5")
    assert owner.hass.task_calls == []


def test_program_handlers_non_fingerbot_noop() -> None:
    """Program get/set handlers no-op for non-fingerbot products."""
    product = TuyaBLEProductInfo(name="Plain")
    owner = make_fake_owner({})
    assert fingerbot_program.get_repeat_count(owner, product) is None
    assert fingerbot_program.get_repeat_forever(owner, product) is None
    assert fingerbot_program.get_position(owner, product) is None
    assert fingerbot_program.get_program(owner, product) is None
    fingerbot_program.set_repeat_count(owner, product, 3.0)
    fingerbot_program.set_repeat_forever(owner, product, True)
    fingerbot_program.set_position(owner, product, 5.0)
    assert owner.hass.task_calls == []


def test_program_handlers_non_bytes_datapoint() -> None:
    """Program get/set handlers ignore non-bytes datapoint values."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_program_dp(product): make_datapoint("nope")})
    assert fingerbot_program.get_repeat_count(owner, product) is None
    assert fingerbot_program.get_repeat_forever(owner, product) is None
    assert fingerbot_program.get_position(owner, product) is None
    assert fingerbot_program.get_program(owner, product) is None
    fingerbot_program.set_repeat_count(owner, product, 3.0)
    fingerbot_program.set_repeat_forever(owner, product, True)
    fingerbot_program.set_position(owner, product, 5.0)
    assert owner.hass.task_calls == []


def test_get_program_step_with_zero_delay() -> None:
    """get_program omits the delay when a step has delay zero."""
    product = make_fingerbot_product()
    program = b"\x00\x00\x00\x02" + b"\x05\x00\x00" + b"\x06\x00\x64"
    owner = make_fake_owner({_program_dp(product): make_datapoint(program)})
    assert fingerbot_program.get_program(owner, product) == "5;6/100"


def test_program_handlers_short_payload() -> None:
    """A payload too short for the header yields no program and no writes."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_program_dp(product): make_datapoint(b"\x00\x00")})
    assert fingerbot_program.get_program(owner, product) is None
    assert fingerbot_program.get_repeat_count(owner, product) is None
    assert fingerbot_program.get_position(owner, product) is None
    assert owner.hass.task_calls == []


def test_get_program_truncated_step_is_skipped() -> None:
    """A step count larger than the payload must not raise, only skip the step."""
    product = make_fingerbot_product()
    # Four header bytes declare two steps but only one step's worth follows.
    program = b"\x00\x00\x00\x02" + b"\x05\x00\x0a"
    owner = make_fake_owner({_program_dp(product): make_datapoint(program)})
    assert fingerbot_program.get_program(owner, product) == "5/10"


def test_get_program_single_byte_payload() -> None:
    """A one-byte payload is below even the fields length, so nothing is read."""
    product = make_fingerbot_product()
    owner = make_fake_owner({_program_dp(product): make_datapoint(b"\x05")})
    assert fingerbot_program.get_program(owner, product) is None


@pytest.mark.parametrize(
    ("reported", "expected"), [(False, True), (True, False), (0, True)]
)
def test_inverted_switch_reads_opposite_of_report(
    reported: Any, expected: bool
) -> None:
    """The reported switch boolean is inverted."""
    owner = make_fake_owner({1: make_datapoint(reported)})
    product = make_product_info(mode=2, switch=1)
    assert fingerbot_polarity.get_inverted_switch(owner, product) is expected


def test_inverted_switch_without_report_or_switch_is_unknown() -> None:
    """A missing report or a product without a switch yields None, not on."""
    owner = make_fake_owner({})
    assert (
        fingerbot_polarity.get_inverted_switch(owner, make_product_info(switch=1))
        is None
    )
    owner = make_fake_owner({1: make_datapoint(False)})
    assert fingerbot_polarity.get_inverted_switch(owner, make_product_info()) is None


@pytest.mark.parametrize(("value", "written"), [(True, False), (False, True)])
def test_inverted_switch_writes_opposite_value(value: bool, written: bool) -> None:
    """The setter sends the inverted boolean to the product's switch DP."""
    calls: list[tuple[Any, ...]] = []
    owner: Any = SimpleNamespace(send_dp_value=lambda *args: calls.append(args))
    fingerbot_polarity.set_inverted_switch(owner, make_product_info(switch=1), value)
    assert calls == [(1, TuyaBLEDataPointType.DT_BOOL, written)]


class _Clock:
    """A settable stand-in for ``time.monotonic``."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _measurement_sensor(
    hass: HomeAssistant, **options: Any
) -> tuple[Any, sensor_platform.TuyaBLESensor]:
    """Build a real sensor on DP 3 read by ``measurement.active_throttled``."""
    device, coordinator, product = build_context(hass)
    mapping = sensor_platform.TuyaBLESensorMapping(
        dp_id=3,
        description=SensorEntityDescription(key="exchanger"),
        getter=measurement.active_throttled,
        handler_options=options,
    )
    entity = sensor_platform.TuyaBLESensor(hass, coordinator, device, product, mapping)
    return device, entity


async def test_measurement_without_options_shows_every_reading(
    hass: HomeAssistant,
) -> None:
    """No gate and no throttle: every scaled reading is shown."""
    device, entity = _measurement_sensor(hass)
    entity.handler_state.clear()
    measurement.active_throttled(entity)
    assert entity.native_value is None
    for raw_value in (100, 101, 102):
        add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, raw_value)
        measurement.active_throttled(entity)
        assert entity.native_value == float(raw_value)


async def test_measurement_applies_coefficient(hass: HomeAssistant) -> None:
    """The sensor coefficient scales the raw value."""
    device, coordinator, product = build_context(hass)
    mapping = sensor_platform.TuyaBLESensorMapping(
        dp_id=3,
        description=SensorEntityDescription(key="exchanger"),
        getter=measurement.active_throttled,
        coefficient=10.0,
    )
    entity = sensor_platform.TuyaBLESensor(hass, coordinator, device, product, mapping)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 215)
    measurement.active_throttled(entity)
    assert entity.native_value == 21.5


@pytest.mark.parametrize("value", [True, "hot", b"\x01"])
async def test_measurement_ignores_non_numeric_values(
    hass: HomeAssistant, value: Any
) -> None:
    """Booleans, strings and raw payloads leave the value unchanged."""
    device, entity = _measurement_sensor(hass)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, value)
    measurement.active_throttled(entity)
    assert entity.native_value is None


async def test_measurement_blank_while_off_and_stale_after_on(
    hass: HomeAssistant,
) -> None:
    """Off blanks the value; a pre-off reading is not shown again after on."""
    device, entity = _measurement_sensor(hass, active_dp_id=1)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 160)
    measurement.active_throttled(entity)
    assert entity.native_value == 160.0  # switch not reported yet: shown
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, False)
    measurement.active_throttled(entity)
    assert entity.native_value is None
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
    measurement.active_throttled(entity)
    assert entity.native_value is None  # DP 3 has not been reported since off
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 160)  # equal value, fresh
    measurement.active_throttled(entity)
    assert entity.native_value == 160.0


async def test_measurement_off_before_first_reading(hass: HomeAssistant) -> None:
    """Off with no reading yet blanks the value and accepts the first report."""
    device, entity = _measurement_sensor(hass, active_dp_id=1)
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, False)
    measurement.active_throttled(entity)
    assert entity.native_value is None
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 12)
    measurement.active_throttled(entity)
    assert entity.native_value == 12.0


async def test_measurement_throttles_small_frequent_changes(
    hass: HomeAssistant,
) -> None:
    """Small changes wait for the interval; large ones show immediately."""
    device, entity = _measurement_sensor(
        hass, active_dp_id=1, report_min_change=5, report_max_interval=30
    )
    clock = _Clock()
    add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
    with patch.object(measurement, "monotonic", clock):
        for elapsed, raw_value, expected in (
            (0, 100, 100.0),  # first reading
            (1, 104, 100.0),  # < 5 degrees, < 30 s
            (2, 95, 95.0),  # 5 degree drop
            (20, 97, 95.0),  # < 5 degrees, 18 s since shown
            (32, 97, 97.0),  # 30 s since the last shown reading
            (33, 102, 102.0),  # exactly 5 degrees
        ):
            clock.now = 1000.0 + elapsed
            add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, raw_value)
            measurement.active_throttled(entity)
            assert entity.native_value == expected


async def test_measurement_throttle_restarts_after_off(hass: HomeAssistant) -> None:
    """The first fresh reading after switching back on is never throttled."""
    device, entity = _measurement_sensor(
        hass, active_dp_id=1, report_min_change=5, report_max_interval=30
    )
    clock = _Clock()
    with patch.object(measurement, "monotonic", clock):
        add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
        add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 200)
        measurement.active_throttled(entity)
        add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, False)
        measurement.active_throttled(entity)
        clock.now += 1
        add_dp(device, 1, TuyaBLEDataPointType.DT_BOOL, True)
        add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 199)
        measurement.active_throttled(entity)
    assert entity.native_value == 199.0


@pytest.mark.parametrize("previous", ["stale", True])
async def test_measurement_replaces_non_numeric_previous_value(
    hass: HomeAssistant, previous: Any
) -> None:
    """A restored non-numeric value never blocks the next reading."""
    device, entity = _measurement_sensor(hass, report_min_change=5)
    entity.set_native_value(previous)
    entity.handler_state["last_shown"] = 0.0
    add_dp(device, 3, TuyaBLEDataPointType.DT_VALUE, 1)
    measurement.active_throttled(entity)
    assert entity.native_value == 1.0


def _probe_owner(value: Any, coefficient: float = 10.0) -> Any:
    """Build a fake sensor on DP 104 with one probe datapoint value."""
    owner = make_fake_owner({104: make_datapoint(value)})
    owner.coefficient = coefficient
    return owner


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (240, 24.0),
        (0, 0.0),
        (-55, -5.5),
        (10000, 1000.0),  # upper plausible bound
        (-1000, -100.0),  # lower plausible bound
        (655350, 0.0),  # unplugged probe
        (-655350, 0.0),  # unplugged probe, other sign
        (10001, 0.0),  # above the plausible range
        (-1001, 0.0),  # below the plausible range
    ],
)
def test_probe_temperature_maps_sentinel_and_impossible_values(
    raw_value: int, expected: float
) -> None:
    """The sentinel and impossible readings show 0; normal signed readings stay."""
    owner = _probe_owner(raw_value)
    temperature.probe_temperature(owner)
    assert owner.set_native_value_calls == [expected]


def test_probe_temperature_uses_the_mapping_coefficient() -> None:
    """A product that reports whole degrees still gets a correct reading."""
    owner = _probe_owner(250, coefficient=1.0)
    temperature.probe_temperature(owner)
    assert owner.set_native_value_calls == [250.0]


@pytest.mark.parametrize("value", ["hot", True, b"\x01"])
def test_probe_temperature_ignores_non_numeric_values(value: Any) -> None:
    """Strings, booleans and raw payloads leave the sensor alone."""
    owner = _probe_owner(value)
    temperature.probe_temperature(owner)
    assert owner.set_native_value_calls == []


@pytest.mark.parametrize("datapoints", [{}, {104: make_datapoint(None)}])
def test_probe_temperature_without_a_usable_datapoint(
    datapoints: dict[int, Any],
) -> None:
    """A missing datapoint or a datapoint without a value leaves the sensor alone."""
    owner = make_fake_owner(datapoints)
    owner.coefficient = 10.0
    temperature.probe_temperature(owner)
    assert owner.set_native_value_calls == []
