"""K10plus fingerprint lock descriptor mapping (``jtmspro/3jblysur``)."""

# pylint: disable=protected-access

from __future__ import annotations

from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import sensor
from custom_components.tuya_ble.config_flow import _forced_classic_login
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.tuya_ble import SecurityMode
from tests.conftest import build_context, make_credentials


def test_registry_resolves_k10plus() -> None:
    """The K10plus has a battery sensor and forces the classic login."""
    descriptor = get_registry().get("jtmspro", "3jblysur")
    assert descriptor is not None
    assert descriptor.device_name == "K10plus-lock"
    assert descriptor.model_name == "K10-0-6"
    assert descriptor.security_mode is SecurityMode.CLASSIC
    assert get_mapped_dp_ids("jtmspro", "3jblysur") == {8}

    (battery,) = descriptor.get("sensor")
    assert battery.dp_id == 8
    assert battery.translation_key == "battery"
    assert battery.device_class == "battery"
    assert battery.unit == "%"
    assert battery.state_class == "measurement"
    assert _forced_classic_login("jtmspro", "3jblysur") is True


async def test_battery_mapping_resolves_for_the_device(
    hass: HomeAssistant,
) -> None:
    """A jtmspro/3jblysur device gets the DP8 battery sensor."""
    device, _coordinator, _product = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="jtmspro", product_id="3jblysur")
    )
    mappings = sensor.get_mapping_by_device(device)
    assert len(mappings) == 1
    assert mappings[0].dp_id == 8
    assert mappings[0].description.key == "battery"
    assert mappings[0].description.native_unit_of_measurement == "%"
