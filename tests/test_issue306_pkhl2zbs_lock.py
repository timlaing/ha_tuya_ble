"""Issue 306: KLLOQUE fingerprint knob lock descriptor (jtmspro/pkhl2zbs).

Cloud/BLE I/O is stubbed; reports arrive through ``update_from_device``. The
RAW record/key/check DPs stay redacted; DP71 is exposed only as the stored-check
unlock command.
"""

# pylint: disable=protected-access
from __future__ import annotations

import base64
from contextlib import ExitStack
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_ble import (
    binary_sensor,
    button,
    lock,
    number,
    select,
    sensor,
    switch,
)
from custom_components.tuya_ble.const import CONF_CATEGORY, CONF_PRODUCT_ID, DOMAIN
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import DeviceRegistry, get_mapped_dp_ids
from custom_components.tuya_ble.diagnostics import async_get_config_entry_diagnostics
from custom_components.tuya_ble.entity import (
    get_device_product_info,
    get_product_info_by_ids,
)
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPointType,
    TuyaBLEDeviceCredentials,
)
from tests.conftest import (
    EntityDevice,
    FakeBLEManager,
    add_dp,
    make_status_device,
)

PRODUCT_ID = "pkhl2zbs"
SENSOR_DPS = (8, 12, 16, 19, 21, 40, 62)
BINARY_SENSOR_DPS = (11, 22, 46, 47)
MAPPED_DPS = frozenset({*SENSOR_DPS, *BINARY_SENSOR_DPS, 31, 32, 71})
SECRET_DPS = (20, 69, 70, 71, 73)
USER_ID_DPS = (12, 16, 19, 62)
ALARM_OPTIONS = ["wrong_finger", "wrong_password", "low_battery", "power_off"]
# Synthetic check/command only, never a device credential.
CHECK = base64.b64encode(
    b"\x00\x03\xff\xff87654321\x01\x01\x02\x03\x04\x00\x00"
).decode()
COMMAND = b"\xff\xff\x00\x0387654321\x01\x01\x02\x03\x04\x00\x01"


def _device(check: str | None = None) -> EntityDevice:
    """Build a device double whose writes are recorded instead of sent to BLE."""
    credentials = TuyaBLEDeviceCredentials(
        uuid="1234567890abcdef",
        local_key="abcdef",
        device_id="device123",
        category="jtmspro",
        product_id=PRODUCT_ID,
        device_name="KNOB LOCK",
        product_model=PRODUCT_ID,
        product_name="KNOB LOCK",
        ble_unlock_check=check,
    )
    device = make_status_device(FakeBLEManager(credentials), device_cls=EntityDevice)
    device.initialize_with_credentials(credentials)
    return device


def _lock_entity(hass: HomeAssistant, device: EntityDevice) -> lock.TuyaBLELock:
    """Build the single lock entity from the shipping descriptor."""
    (mapping,) = lock.get_mapping_by_device(device)
    return lock.TuyaBLELock(
        hass,
        TuyaBLECoordinator(hass, device),
        device,
        get_product_info_by_ids("jtmspro", PRODUCT_ID),
        mapping,
    )


def _datapoint(device: EntityDevice, dp_id: int) -> Any:
    """Return a known data point, failing the test if it does not exist."""
    result = device.datapoints[dp_id]
    assert result is not None
    return result


def test_shipping_descriptor_and_mapped_dps(tmp_path: Path) -> None:
    """The real file validates in isolation and matches the reported identity."""
    filename = f"jtmspro_{PRODUCT_ID}.yaml"
    source = (
        Path(__file__).parents[1]
        / "custom_components/tuya_ble/device_descriptors"
        / filename
    )
    (tmp_path / filename).write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )
    with patch("custom_components.tuya_ble.device_registry._DEVICES_DIR", tmp_path):
        registry = DeviceRegistry.load()
    descriptor = registry.get("jtmspro", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "KNOB LOCK"
    assert descriptor.model_name == PRODUCT_ID
    assert descriptor.manufacturer == "KLLOQUE"
    assert descriptor.sensitive_dp_ids == set(SECRET_DPS)
    assert not descriptor.category_defaults
    assert len(descriptor.get("lock")) == 1
    for entities in descriptor.entities.values():
        for entity in entities:
            assert entity.coefficient == 1
            for role in entity.handlers:
                assert callable(entity.resolved_handler(role))
    assert get_mapped_dp_ids("jtmspro", PRODUCT_ID) == MAPPED_DPS
    assert MAPPED_DPS & set(SECRET_DPS) == {71}


def test_platform_mappings_only_cover_evidenced_dps() -> None:
    """Only the stored-check lock path, status DPs and config settings are mapped."""
    device = _device()
    (lock_mapping,) = lock.get_mapping_by_device(device)
    assert lock_mapping.dp_id == 47
    assert lock_mapping.dp_type is TuyaBLEDataPointType.DT_BOOL
    assert lock_mapping.extra == {"manual_lock_dp_id": 46, "unlock_dp_id": 71}
    assert lock_mapping.getter is not None
    assert lock_mapping.setter is not None
    assert lock_mapping.opener is None
    assert button.get_mapping_by_device(device) == []
    assert number.get_mapping_by_device(device) == []

    binary_mappings = {
        item.dp_id: item for item in binary_sensor.get_mapping_by_device(device)
    }
    assert set(binary_mappings) == set(BINARY_SENSOR_DPS)
    for mapping in binary_mappings.values():
        assert mapping.dp_type is TuyaBLEDataPointType.DT_BOOL
    assert (
        binary_mappings[22].description.device_class is BinarySensorDeviceClass.TAMPER
    )

    switch_mappings = {
        item.dp_id: item for item in switch.get_mapping_by_device(device)
    }
    assert set(switch_mappings) == {32}

    select_mappings = {
        item.dp_id: item for item in select.get_mapping_by_device(device)
    }
    assert set(select_mappings) == {31}
    assert select_mappings[31].description.options == ["mute", "normal"]
    assert select_mappings[31].dp_type is TuyaBLEDataPointType.DT_ENUM

    sensors = {item.dp_id: item for item in sensor.get_mapping_by_device(device)}
    assert set(sensors) == set(SENSOR_DPS)
    assert sensors[21].description.options == ALARM_OPTIONS
    assert sensors[40].description.options == ["unknown", "open", "closed"]
    for dp_id in USER_ID_DPS:
        assert sensors[dp_id].description.entity_registry_enabled_default is False
        assert sensors[dp_id].description.suggested_display_precision == 0


async def test_reported_reads_and_bad_enums_unknown(hass: HomeAssistant) -> None:
    """Status DPs decode with their wire types; unknown enum codes stay unknown."""
    device = _device()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    sensor_entities = [
        sensor.TuyaBLESensor(
            hass,
            coordinator,
            device,
            product,
            next(
                mapping
                for mapping in sensor.get_mapping_by_device(device)
                if mapping.dp_id == dp_id
            ),
        )
        for dp_id in SENSOR_DPS
    ]
    binary_entities = [
        binary_sensor.TuyaBLEBinarySensor(
            hass,
            coordinator,
            device,
            product,
            next(
                mapping
                for mapping in binary_sensor.get_mapping_by_device(device)
                if mapping.dp_id == dp_id
            ),
        )
        for dp_id in BINARY_SENSOR_DPS
    ]
    with ExitStack() as stack:
        for entity in [*sensor_entities, *binary_entities]:
            stack.enter_context(patch.object(entity, "async_write_ha_state"))
            await entity.async_added_to_hass()
        assert all(entity.native_value is None for entity in sensor_entities)
        assert all(entity.is_on is None for entity in binary_entities)

        add_dp(device, 8, TuyaBLEDataPointType.DT_VALUE, 87)
        for dp_id in USER_ID_DPS:
            add_dp(device, dp_id, TuyaBLEDataPointType.DT_VALUE, 7)
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 2)
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 2)
        for dp_id in BINARY_SENSOR_DPS:
            add_dp(device, dp_id, TuyaBLEDataPointType.DT_BOOL, dp_id == 47)
        coordinator.async_set_updated_data({})

        values = {entity.dp_id: entity.native_value for entity in sensor_entities}
        assert values[8] == 87.0
        assert all(values[dp_id] == 7.0 for dp_id in USER_ID_DPS)
        assert values[21] == "low_battery"
        assert values[40] == "closed"
        assert [entity.is_on for entity in binary_entities] == [
            False,
            False,
            False,
            True,
        ]

        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 4)
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 3)
        coordinator.async_set_updated_data({})
        values = {entity.dp_id: entity.native_value for entity in sensor_entities}
        assert values[21] is None
        assert values[40] is None
        assert not device.sent


@pytest.mark.parametrize(
    ("check", "error_key"),
    [
        (None, "ble_unlock_check_missing"),
        ("", "ble_unlock_check_missing"),
        ("not-base64!", "ble_unlock_check_invalid"),
    ],
)
async def test_unlock_rejects_missing_or_invalid_check(
    hass: HomeAssistant, check: str | None, error_key: str
) -> None:
    """A bad cloud check never creates or writes DP71."""
    device = _device(check)
    entity = _lock_entity(hass, device)
    with pytest.raises(HomeAssistantError) as error:
        await entity.async_unlock()
    assert error.value.translation_key == error_key
    assert not device.sent
    assert device.datapoints[71] is None


async def test_lock_state_and_stored_check_commands(hass: HomeAssistant) -> None:
    """DP46 locks, the stored-check DP71 command unlocks, DP47 reports the bolt."""
    device = _device(CHECK)
    entity = _lock_entity(hass, device)
    assert entity.supported_features == 0
    assert entity.is_locked is None

    await entity.async_lock()
    assert device.sent == [[46]]
    assert _datapoint(device, 46).value is True
    assert entity.is_locked is None

    await entity.async_unlock()
    assert device.sent == [[46], [71]]
    assert _datapoint(device, 71).dp_type is TuyaBLEDataPointType.DT_RAW
    assert _datapoint(device, 71).value == COMMAND
    assert entity.is_locked is None

    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
    assert entity.is_locked is False
    add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, False)
    assert entity.is_locked is True
    _datapoint(device, 47).set_value_no_notify(True)
    assert _datapoint(device, 47).value is True
    assert entity.is_locked is True

    await entity.async_open()
    assert device.sent == [[46], [71]]


async def test_settings_write_only_their_own_dps(hass: HomeAssistant) -> None:
    """Beep volume and reverse lock write their own data points."""
    device = _device()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)

    switch_mapping = next(
        item for item in switch.get_mapping_by_device(device) if item.dp_id == 32
    )
    switch_entity = switch.TuyaBLESwitch(
        hass, coordinator, device, product, switch_mapping
    )
    switch_entity.hass = hass
    switch_entity.turn_on()
    await hass.async_block_till_done()
    assert _datapoint(device, 32).value is True
    switch_entity.turn_off()
    await hass.async_block_till_done()
    assert _datapoint(device, 32).value is False

    select_mapping = next(
        item for item in select.get_mapping_by_device(device) if item.dp_id == 31
    )
    select_entity = select.TuyaBLESelect(
        hass, coordinator, device, product, select_mapping
    )
    select_entity.hass = hass
    select_entity.select_option("normal")
    await hass.async_block_till_done()
    assert _datapoint(device, 31).value == select_entity.options.index("normal")
    assert select_entity.current_option == "normal"

    assert sorted(seen for sent in device.sent for seen in sent) == [31, 32, 32]


async def test_secret_dps_are_redacted_and_not_written(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Record/key/check reports stay hidden, in logs and in diagnostics."""
    device = _device()
    product = get_device_product_info(device)
    assert product.sensitive_dp_ids == set(SECRET_DPS)
    device.datapoints.sensitive_ids = product.sensitive_dp_ids
    assert len(lock.get_mapping_by_device(device)) == 1
    assert not button.get_mapping_by_device(device)

    payloads = {dp_id: bytes([dp_id]) * 4 for dp_id in SECRET_DPS}
    with caplog.at_level(logging.DEBUG):
        for dp_id, payload in payloads.items():
            add_dp(device, dp_id, TuyaBLEDataPointType.DT_RAW, b"", b"")
            add_dp(device, dp_id, TuyaBLEDataPointType.DT_RAW, payload, payload)
    for payload in payloads.values():
        assert payload.hex() not in caplog.text
    assert "<redacted>" in caplog.text

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_CATEGORY: "jtmspro",
            CONF_PRODUCT_ID: PRODUCT_ID,
            "uuid": "synthetic-device",
        },
    )
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {entry.entry_id: SimpleNamespace(device=device)}
    diagnostics_payload: dict[str, Any] = await async_get_config_entry_diagnostics(
        hass, entry
    )
    for dp_id in SECRET_DPS:
        assert diagnostics_payload["live"][str(dp_id)]["value"] == "**REDACTED**"
        assert diagnostics_payload["live"][str(dp_id)]["raw"] == "**REDACTED**"
        assert payloads[dp_id].hex() not in repr(diagnostics_payload)
    assert not device.sent
