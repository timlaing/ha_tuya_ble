"""EKAZA T5332 descriptor mapping (``jtmspro/jumqicobb9avmnph``)."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from custom_components.tuya_ble import sensor
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from tests.conftest import build_context, make_credentials


def test_registry_resolves_ekaza_t5332() -> None:
    """The descriptor maps battery and fingerprint-unlock DPs."""
    descriptor = get_registry().get("jtmspro", "jumqicobb9avmnph")
    assert descriptor is not None
    assert descriptor.device_name == "Fechadura Digital Biométrica Lyra WiFi"
    assert descriptor.model_name == "EKMG-T5332"
    assert descriptor.manufacturer == "EKAZA"
    assert get_mapped_dp_ids("jtmspro", "jumqicobb9avmnph") == {1, 12}

    sensors = sorted(descriptor.get("sensor"), key=lambda item: item.dp_id)
    assert [item.dp_id for item in sensors] == [1, 12]
    assert sensors[0].translation_key == "unlock_fingerprint"
    assert sensors[0].icon == "mdi:fingerprint"
    assert sensors[0].suggested_display_precision == 0
    assert sensors[0].entity_category == "diagnostic"
    assert sensors[1].translation_key == "battery"
    assert sensors[1].device_class == "battery"
    assert sensors[1].unit == "%"
    assert sensors[1].state_class == "measurement"


async def test_sensor_mapping_resolves_for_the_device(
    hass: HomeAssistant,
) -> None:
    """A jtmspro/jumqicobb9avmnph device gets the sensor mappings."""
    device, _coordinator, _product = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="jtmspro", product_id="jumqicobb9avmnph")
    )
    mappings = sorted(
        sensor.get_mapping_by_device(device),
        key=lambda mapping: mapping.dp_id,
    )
    assert [mapping.dp_id for mapping in mappings] == [1, 12]
    assert mappings[0].description.key == "unlock_fingerprint"
    assert mappings[0].description.suggested_display_precision == 0
    assert mappings[1].description.key == "battery"
    assert mappings[1].description.native_unit_of_measurement == "%"
