"""Smart toilet (mt) category mappings."""

from custom_components.tuya_ble.device_registry import get_entity_descriptors


def test_smart_toilet_descriptor() -> None:
    """The mt category exposes power, cleaning and temperature entities."""
    switches = get_entity_descriptors("mt", "axcgw2ox", "switch")
    assert [switch.dp_id for switch in switches] == [1, 6, 8, 10, 11]
    assert switches[-1].entity_category == "config"

    selects = get_entity_descriptors("mt", "axcgw2ox", "select")
    assert [(select.dp_id, select.options) for select in selects] == [
        (111, ["normal", "33", "37", "40"]),
        (113, ["normal", "33", "37", "40"]),
    ]
    assert all(select.dp_type == 4 for select in selects)

    sensors = get_entity_descriptors("mt", "axcgw2ox", "sensor")
    assert [sensor.dp_id for sensor in sensors] == [25, 17]
    assert [sensor.device_class for sensor in sensors] == [
        "temperature",
        "temperature",
    ]
