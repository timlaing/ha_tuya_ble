"""Issue 296: Pulido P13 descriptor for units reporting ``jtmspro``.

Cloud/BLE I/O is stubbed; reports arrive through ``update_from_device``. The
cleaned cloud schema gives the wire types and function/status access, but no
unlock payload was captured: RAW key/check DPs must stay redacted and unmapped.
"""

# pylint: disable=protected-access
from __future__ import annotations

from contextlib import ExitStack
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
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
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType
from tests.conftest import (
    EntityDevice,
    FakeBLEManager,
    add_dp,
    make_credentials,
    make_status_device,
)

PRODUCT_ID = "kdq0tdbz"
MAPPED_DPS = frozenset({9, 12, 13, 15, 18, 19, 21, 31, 32, 33, 40, 47, 55, 62, 63, 89})
SECRET_DPS = (61, 71, 73)
USER_ID_DPS = (12, 13, 15, 19, 55, 62, 63)
ALARM_OPTIONS = [
    "wrong_finger",
    "wrong_password",
    "wrong_card",
    "wrong_face",
    "tongue_bad",
    "too_hot",
    "unclosed_time",
    "tongue_not_out",
    "pry",
    "key_in",
    "low_battery",
    "power_off",
    "shock",
    "defense",
]


def _device() -> EntityDevice:
    """Build a device double whose writes are recorded instead of sent to BLE."""
    credentials = make_credentials(category="jtmspro", product_id=PRODUCT_ID)
    device = make_status_device(FakeBLEManager(credentials), device_cls=EntityDevice)
    device.initialize_with_credentials(credentials)
    return device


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
    assert descriptor.device_name == "Smart Lock"
    assert descriptor.model_name == PRODUCT_ID
    assert descriptor.manufacturer == "Pulido"
    assert descriptor.sensitive_dp_ids == set(SECRET_DPS)
    assert not descriptor.category_defaults
    assert descriptor.get("lock") == []
    for entities in descriptor.entities.values():
        for entity in entities:
            assert entity.coefficient == 1
            assert not entity.handlers
    assert get_mapped_dp_ids("jtmspro", PRODUCT_ID) == MAPPED_DPS
    assert not get_mapped_dp_ids("ms", PRODUCT_ID) & set(SECRET_DPS)


def test_platform_mappings_only_cover_evidenced_dps() -> None:
    """No lock, unlock command, raw key DP or guessed numeric setting is mapped."""
    device = _device()
    assert lock.get_mapping_by_device(device) == []
    assert button.get_mapping_by_device(device) == []
    assert number.get_mapping_by_device(device) == []

    binary_mappings = {
        item.dp_id: item for item in binary_sensor.get_mapping_by_device(device)
    }
    assert set(binary_mappings) == {18, 47}
    for mapping in binary_mappings.values():
        assert mapping.dp_type is TuyaBLEDataPointType.DT_BOOL

    switch_mappings = {
        item.dp_id: item for item in switch.get_mapping_by_device(device)
    }
    assert set(switch_mappings) == {32, 33}

    select_mappings = {
        item.dp_id: item for item in select.get_mapping_by_device(device)
    }
    assert set(select_mappings) == {31, 89}
    assert select_mappings[31].description.options == [
        "mute",
        "low",
        "normal",
        "high",
    ]
    assert select_mappings[89].description.options == [
        "inactive",
        "4s",
        "6s",
        "8s",
        "10s",
        "12s",
    ]
    for select_mapping in select_mappings.values():
        assert select_mapping.dp_type is TuyaBLEDataPointType.DT_ENUM

    sensors = {item.dp_id: item for item in sensor.get_mapping_by_device(device)}
    assert set(sensors) == {9, 12, 13, 15, 19, 21, 40, 55, 62, 63}
    assert sensors[9].description.options == ["high", "medium", "low", "poweroff"]
    assert sensors[21].description.options == ALARM_OPTIONS
    assert sensors[40].description.options == ["open", "closed"]
    for dp_id in USER_ID_DPS:
        assert sensors[dp_id].description.entity_registry_enabled_default is False
        assert sensors[dp_id].description.suggested_display_precision == 0
    assert not MAPPED_DPS & set(SECRET_DPS)


async def test_reported_reads_are_unscaled_and_bad_enums_unknown(
    hass: HomeAssistant,
) -> None:
    """Every status DP decodes with its reported wire type and no scaling."""
    device = _device()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    sensor_ids = (9, 12, 13, 15, 19, 21, 40, 55, 62, 63)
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
        for dp_id in sensor_ids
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
        for dp_id in (18, 47)
    ]
    with ExitStack() as stack:
        for entity in [*sensor_entities, *binary_entities]:
            stack.enter_context(patch.object(entity, "async_write_ha_state"))
            await entity.async_added_to_hass()
        assert all(entity.native_value is None for entity in sensor_entities)
        assert all(entity.is_on is None for entity in binary_entities)

        add_dp(device, 9, TuyaBLEDataPointType.DT_ENUM, 2)
        for dp_id in USER_ID_DPS:
            add_dp(device, dp_id, TuyaBLEDataPointType.DT_VALUE, 999)
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 13)
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 1)
        add_dp(device, 18, TuyaBLEDataPointType.DT_BOOL, False)
        add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
        coordinator.async_set_updated_data({})

        values = {entity.dp_id: entity.native_value for entity in sensor_entities}
        assert values[9] == "low"
        assert all(values[dp_id] == 999.0 for dp_id in USER_ID_DPS)
        assert values[21] == "defense"
        assert values[40] == "closed"
        assert [entity.is_on for entity in binary_entities] == [False, True]

        add_dp(device, 9, TuyaBLEDataPointType.DT_ENUM, 4)
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 14)
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 2)
        coordinator.async_set_updated_data({})
        values = {entity.dp_id: entity.native_value for entity in sensor_entities}
        assert values[9] is None
        assert values[21] is None
        assert values[40] is None
        assert all(values[dp_id] == 999.0 for dp_id in USER_ID_DPS)
        assert not device.sent


async def test_verified_settings_write_only_their_own_dps(
    hass: HomeAssistant,
) -> None:
    """Function-only booleans and enums write their own data points."""
    device = _device()
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    for dp_id in (32, 33):
        switch_mapping = next(
            item for item in switch.get_mapping_by_device(device) if item.dp_id == dp_id
        )
        switch_entity = switch.TuyaBLESwitch(
            hass, coordinator, device, product, switch_mapping
        )
        switch_entity.hass = hass
        switch_entity.turn_on()
        await hass.async_block_till_done()
        assert _datapoint(device, dp_id).value is True
        switch_entity.turn_off()
        await hass.async_block_till_done()
        assert _datapoint(device, dp_id).value is False

    choices = {31: "low", 89: "6s"}
    for dp_id, option in choices.items():
        select_mapping = next(
            item for item in select.get_mapping_by_device(device) if item.dp_id == dp_id
        )
        select_entity = select.TuyaBLESelect(
            hass, coordinator, device, product, select_mapping
        )
        select_entity.hass = hass
        select_entity.select_option(option)
        await hass.async_block_till_done()
        assert _datapoint(device, dp_id).value == select_entity.options.index(option)
        assert select_entity.current_option == option

    assert sorted(seen for sent in device.sent for seen in sent) == [
        31,
        32,
        32,
        33,
        33,
        89,
    ]


async def test_secret_dps_are_redacted_and_status_only_dp47_is_not_written(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Key/check reports stay hidden; the motor DP has no writable entity."""
    device = _device()
    product = get_device_product_info(device)
    assert product.sensitive_dp_ids == set(SECRET_DPS)
    device.datapoints.sensitive_ids = product.sensitive_dp_ids
    assert not lock.get_mapping_by_device(device)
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


@pytest.mark.parametrize("filename", ["strings.json", "translations/en.json"])
def test_battery_state_labels_cover_reported_enum(filename: str) -> None:
    """The reported medium/poweroff states have English labels in both files."""
    path = Path(__file__).parents[1] / "custom_components/tuya_ble" / filename
    data = json.loads(path.read_text(encoding="utf-8"))
    states = data["entity"]["sensor"]["battery_state"]["state"]
    assert states["medium"] == "Medium"
    assert states["poweroff"] == "Power off"
