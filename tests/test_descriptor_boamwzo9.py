"""Smart Lock descriptor (``ms`` / ``boamwzo9``).

DP 33 is the lock state: true while locked, written false to unlock (the lock
then stays in free passage) and true to lock. BLE and cloud I/O are stubbed;
data points arrive through the public ``update_from_device`` path.
"""

# pylint: disable=protected-access
from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.tuya_ble import lock, sensor, switch
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.entity import get_product_info_by_ids
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPoint,
    TuyaBLEDataPointType,
    TuyaBLEDeviceCredentials,
)
from tests.conftest import EntityDevice, FakeBLEManager, add_dp, make_status_device

CATEGORY = "ms"
PRODUCT_ID = "boamwzo9"
UNLOCK_COUNTER_DPS = (12, 13, 14, 19, 55, 62)


def device_for() -> EntityDevice:
    """Use the real BLE data-point collection with writes recorded, not sent."""
    credentials = TuyaBLEDeviceCredentials(
        uuid="u",
        local_key="k",
        device_id="dev",
        category=CATEGORY,
        product_id=PRODUCT_ID,
        device_name="Lock",
        product_model="",
        product_name="Lock",
    )
    device = make_status_device(FakeBLEManager(credentials), device_cls=EntityDevice)
    device._device_info = credentials
    return device


def datapoint(device: EntityDevice, dp_id: int) -> TuyaBLEDataPoint:
    """Require a data point to exist before inspecting its public value."""
    result = device.datapoints[dp_id]
    assert result is not None
    return result


def lock_entity(hass: HomeAssistant, device: EntityDevice) -> lock.TuyaBLELock:
    """Build the lock entity from the descriptor mapping."""
    return lock.TuyaBLELock(
        hass,
        TuyaBLECoordinator(hass, device),
        device,
        get_product_info_by_ids(CATEGORY, PRODUCT_ID),
        lock.get_mapping_by_device(device)[0],
    )


def test_descriptor_metadata_and_mapped_dps() -> None:
    """The descriptor names the product and maps only the tested data points."""
    descriptor = get_registry().get(CATEGORY, PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "Smart Lock"
    assert descriptor.model_name == PRODUCT_ID
    assert not descriptor.sensitive_dp_ids
    assert get_mapped_dp_ids(CATEGORY, PRODUCT_ID) == {
        8,
        21,
        33,
        *UNLOCK_COUNTER_DPS,
    }


def test_platform_mappings() -> None:
    """DP 33 drives the lock and switch; the DP 47 category default is not used."""
    device = device_for()
    (lock_mapping,) = lock.get_mapping_by_device(device)
    assert lock_mapping.dp_id == 33
    assert lock_mapping.getter is not None
    assert lock_mapping.setter is not None
    assert lock_mapping.opener is None

    (switch_mapping,) = switch.get_mapping_by_device(device)
    assert switch_mapping.dp_id == 33

    sensors = {
        mapping.dp_id: mapping for mapping in sensor.get_mapping_by_device(device)
    }
    assert set(sensors) == {8, 21, *UNLOCK_COUNTER_DPS}
    assert sensors[8].description.native_unit_of_measurement == "%"
    assert sensors[21].description.options == [
        "wrong_finger",
        "wrong_password",
        "low_battery",
    ]
    for dp_id in (21, *UNLOCK_COUNTER_DPS):
        assert sensors[dp_id].description.entity_registry_enabled_default is False


def test_switch_adopts_the_door_lock_entity() -> None:
    """Installs that used the ``door_lock`` switch key keep their entity."""
    descriptor = get_registry().get(CATEGORY, PRODUCT_ID)
    assert descriptor is not None
    (switch_desc,) = descriptor.entities["switch"]
    assert switch_desc.translation_key == "automatic_lock"
    assert switch_desc.legacy_keys == ["door_lock"]


@pytest.mark.parametrize("lock_state", [True, False])
def test_lock_state_follows_reported_dp33(
    hass: HomeAssistant, lock_state: bool
) -> None:
    """The lock reports DP 33 as reported by the device, unknown before that."""
    device = device_for()
    entity = lock_entity(hass, device)
    assert entity.is_locked is None
    add_dp(device, 33, TuyaBLEDataPointType.DT_BOOL, lock_state)
    assert entity.is_locked is lock_state


async def test_lock_and_unlock_write_dp33(hass: HomeAssistant) -> None:
    """Unlock writes DP 33 false and lock writes it true, nothing else."""
    device = device_for()
    entity = lock_entity(hass, device)
    assert not entity.supported_features
    await entity.async_unlock()
    assert datapoint(device, 33).dp_type is TuyaBLEDataPointType.DT_BOOL
    assert datapoint(device, 33).value is False
    await entity.async_lock()
    assert datapoint(device, 33).value is True
    assert device.sent == [[33], [33]]
    assert device.datapoints[47] is None


async def test_alarm_sensor_labels(hass: HomeAssistant) -> None:
    """DP 21 enum codes map to the cloud schema's alarm labels."""
    device = device_for()
    coordinator = TuyaBLECoordinator(hass, device)
    mapping = next(m for m in sensor.get_mapping_by_device(device) if m.dp_id == 21)
    entity = sensor.TuyaBLESensor(
        hass,
        coordinator,
        device,
        get_product_info_by_ids(CATEGORY, PRODUCT_ID),
        mapping,
    )
    with patch.object(sensor.TuyaBLESensor, "async_write_ha_state"):
        await entity.async_added_to_hass()
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 2)
        coordinator.async_set_updated_data({})
        assert entity.native_value == "low_battery"
