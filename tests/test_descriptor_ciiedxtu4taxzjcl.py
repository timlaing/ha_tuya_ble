"""Smart Outlet (cz / ciiedxtu4taxzjcl) descriptor tests."""

from __future__ import annotations

from homeassistant.components.switch import SwitchDeviceClass

from custom_components.tuya_ble.device_registry import get_entity_descriptors
from custom_components.tuya_ble.switch import get_mapping_by_device
from tests.conftest import make_credentials, make_device
from tests.test_energy_plug import _plug_device


def test_smart_outlet_descriptor() -> None:
    """Smart Outlet exposes switch, countdown timer, and power-on state."""
    switches = get_entity_descriptors("cz", "ciiedxtu4taxzjcl", "switch")
    assert [switch.dp_id for switch in switches] == [1]
    assert switches[0].device_class == "outlet"
    assert switches[0].restore is True

    numbers = get_entity_descriptors("cz", "ciiedxtu4taxzjcl", "number")
    assert [number.dp_id for number in numbers] == [9]
    assert numbers[0].min_value == 0
    assert numbers[0].max_value == 86400
    assert numbers[0].unit == "s"

    selects = get_entity_descriptors("cz", "ciiedxtu4taxzjcl", "select")
    assert [select.dp_id for select in selects] == [38]
    assert selects[0].options == ["power_off", "power_on", "last"]


def test_smart_outlet_switch_mapping_resolves() -> None:
    """Registered cz product resolves its descriptor switch mapping."""
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="cz", product_id="ciiedxtu4taxzjcl")
    )
    mappings = get_mapping_by_device(device)
    assert [m.dp_id for m in mappings] == [1]
    assert mappings[0].description.device_class == SwitchDeviceClass.OUTLET
    assert mappings[0].restore is True


def test_unregistered_cz_metering_plug_uses_energy_fallback() -> None:
    """Unregistered cz metering plugs still resolve the generic outlet switch."""
    mappings = get_mapping_by_device(_plug_device())
    assert [m.dp_id for m in mappings] == [1]
    assert mappings[0].description.device_class == SwitchDeviceClass.OUTLET
