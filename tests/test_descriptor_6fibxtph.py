"""Regression coverage for the Primebras Athenas jtmspro descriptor (#329)."""

# pylint: disable=protected-access

from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import lock
from custom_components.tuya_ble.device_registry import (
    get_mapped_dp_ids,
    get_registry,
)
from tests.conftest import build_context, make_credentials


def test_primebras_descriptor() -> None:
    """Mirror the upstream-verified reporting mapping and protect DP71."""
    product = get_registry().get("jtmspro", "6fibxtph")
    assert product is not None
    assert product.manufacturer == "Primebras"
    assert product.sensitive_dp_ids == {71}
    assert get_mapped_dp_ids("jtmspro", "6fibxtph") == {
        8,
        21,
        24,
        28,
        31,
        33,
        36,
        40,
        46,
        47,
    }

    (lock_desc,) = product.get("lock")
    assert lock_desc.dp_id == 47
    assert lock_desc.door_dp_id == 40

    (doorbell,) = product.get("event")
    assert doorbell.dp_id == 24
    assert doorbell.device_class == "doorbell"
    assert doorbell.extra["event_values"] == {True: "ring"}

    (motor,) = product.get("binary_sensor")
    assert motor.dp_id == 47
    assert motor.translation_key == "lock_motor_state"

    battery, alarm, door_status = product.get("sensor")
    assert battery.dp_id == 8
    assert alarm.dp_id == 21
    assert door_status.dp_id == 40
    assert door_status.options == ["unknown", "open", "closed"]

    manual, automatic = product.get("switch")
    assert (manual.dp_id, automatic.dp_id) == (46, 33)

    (delay,) = product.get("number")
    assert delay.dp_id == 36
    assert (delay.min_value, delay.max_value, delay.step) == (0, 1800, 1)

    volume, language = product.get("select")
    assert volume.dp_id == 31
    assert volume.options == ["mute", "low", "normal", "high"]
    assert language.dp_id == 28
    assert language.options == ["chinese_simplified", "english"]


def test_ms_registration_is_untouched() -> None:
    """Firmware reporting ms still resolves to the original stub."""
    product = get_registry().get("ms", "6fibxtph")
    assert product is not None
    assert product.device_name == "Primebras Athenas Lock"


async def test_lock_mapping_resolves_for_the_device(
    hass: HomeAssistant,
) -> None:
    """A jtmspro/6fibxtph device gets the DP47 lock with DP40 door status."""
    device, _coordinator, _product = build_context(hass)
    device._device_info = make_credentials(category="jtmspro", product_id="6fibxtph")
    mappings = lock.get_mapping_by_device(device)
    assert len(mappings) == 1
    assert mappings[0].dp_id == 47
    assert mappings[0].door_dp_id == 40
    assert mappings[0].setter is None
