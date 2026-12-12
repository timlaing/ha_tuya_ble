"""Regression coverage for the Tuya 291Y lock descriptor."""

# cspell:ignore jc9nsr jtmspro

from custom_components.tuya_ble.device_registry import (
    get_mapped_dp_ids,
    get_registry,
)


def test_291y_descriptor() -> None:
    """Expose only the hardware-tested mappings and protect unlock data."""
    product = get_registry().get("jtmspro", "jc9nsr2y")
    assert product is not None
    assert product.model_name == "291Y"
    assert product.sensitive_dp_ids == {71}
    assert get_mapped_dp_ids("jtmspro", "jc9nsr2y") == {8, 28, 31, 33, 36, 46, 47, 71}
    assert not product.get("lock")
    assert not product.get("event")

    (battery,) = product.get("sensor")
    assert battery.dp_id == 8
    assert battery.device_class == "battery"
    assert battery.unit == "%"

    (state,) = product.get("binary_sensor")
    assert state.dp_id == 47
    assert state.translation_key == "lock_motor_state"
    assert state.device_class == "lock"
    assert state.force_add

    (automatic_lock,) = product.get("switch")
    assert automatic_lock.dp_id == 33

    (delay,) = product.get("number")
    assert delay.dp_id == 36
    assert delay.min_value == 5
    assert delay.max_value == 1800
    assert delay.step == 1

    lock_button, unlock_button = product.get("button")
    assert lock_button.dp_id == 46
    assert lock_button.extra["press_value"] is True
    assert unlock_button.dp_id == 71
    assert unlock_button.force_add
    assert unlock_button.dp_type is None
    assert unlock_button.handlers["write"] == "lock.command.press_timestamped_unlock"
    assert callable(unlock_button.resolved_handler("write"))

    language, volume = product.get("select")
    assert language.dp_id == 28
    assert language.dp_type == 4
    assert language.options == ["Chinese (Simplified)", "English", "Spanish"]
    assert language.extra["enum_values"] == [0, 1, 2]
    assert volume.dp_id == 31
    assert volume.dp_type == 4
    assert volume.options == ["Mute", "Low", "Normal", "High"]
    assert volume.extra["enum_values"] == [0, 1, 2, 3]
