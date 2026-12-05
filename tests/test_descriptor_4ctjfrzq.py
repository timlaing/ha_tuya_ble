"""Switch Robot datapoints verified on a SB02 unit."""

from custom_components.tuya_ble.device_registry import get_entity_descriptors


def test_switch_robot_descriptor() -> None:
    """The Switch Robot exposes its switch, battery and charging state."""
    switches = get_entity_descriptors("kg", "4ctjfrzq", "switch")
    assert [switch.dp_id for switch in switches] == [1]

    sensors = get_entity_descriptors("kg", "4ctjfrzq", "sensor")
    assert [sensor.dp_id for sensor in sensors] == [105, 118]
    assert [sensor.device_class for sensor in sensors] == ["battery", "enum"]
    assert sensors[1].options == ["not_charging", "charging", "charged"]
