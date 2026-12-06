"""Issue 221: schema-only EC-LOCK descriptor, with no guessed unlock command."""

# pylint: disable=protected-access
from __future__ import annotations

from contextlib import ExitStack
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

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
from custom_components.tuya_ble.tuya_ble import (
    TuyaBLEDataPoint,
    TuyaBLEDataPointType,
    TuyaBLEDevice,
)
from tests.conftest import add_dp, make_credentials, make_device

PRODUCT_ID = "vsf3sqif"
MAPPED_DPS = {8, 21, 31, 33, 36, 40, 44, 46, 47, 62, 63}


def _descriptor_path() -> Path:
    return (
        Path(__file__).parents[1]
        / "custom_components/tuya_ble/device_descriptors"
        / f"jtmspro_{PRODUCT_ID}.yaml"
    )


def _device() -> TuyaBLEDevice:
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="jtmspro", product_id=PRODUCT_ID)
    )
    return device


def _record_writes(device: TuyaBLEDevice, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    send = AsyncMock()
    monkeypatch.setattr(device, "send_datapoints", send)
    return send


def _datapoint(device: TuyaBLEDevice, dp_id: int) -> TuyaBLEDataPoint:
    result = device.datapoints[dp_id]
    assert result is not None
    return result


def _sensor_entity(
    hass: HomeAssistant,
    coordinator: TuyaBLECoordinator,
    device: TuyaBLEDevice,
    dp_id: int,
) -> sensor.TuyaBLESensor:
    mapping = next(m for m in sensor.get_mapping_by_device(device) if m.dp_id == dp_id)
    return sensor.TuyaBLESensor(
        hass,
        coordinator,
        device,
        get_device_product_info(device),
        mapping,
    )


def test_registry_validation_and_evidence(tmp_path: Path) -> None:
    """The shipping YAML validates and records only the verified schema DPs."""
    filename = _descriptor_path().name
    (tmp_path / filename).write_text(
        _descriptor_path().read_text(encoding="utf-8"), encoding="utf-8"
    )
    with patch("custom_components.tuya_ble.device_registry._DEVICES_DIR", tmp_path):
        registry = DeviceRegistry.load()
    product = registry.get("jtmspro", PRODUCT_ID)
    assert product is not None
    assert product.device_name == "EC-LOCK"
    assert product.manufacturer == "Biwibon"
    assert product.sensitive_dp_ids == {71}
    assert product.get("lock") == []
    assert get_mapped_dp_ids("jtmspro", PRODUCT_ID) == MAPPED_DPS
    assert 71 not in get_mapped_dp_ids("jtmspro", PRODUCT_ID)
    for platform, descriptors in product.entities.items():
        for descriptor in descriptors:
            assert descriptor.coefficient == 1
            if platform == "sensor":
                assert descriptor.dp_type is None
            else:
                assert descriptor.dp_type in (0, 1, 2, 4)
            for role in descriptor.handlers:
                assert callable(descriptor.resolved_handler(role))


def test_platform_mapping_has_no_lock_or_unlock_command() -> None:
    """Platforms map the schema DPs but never expose DP71 or a lock entity."""
    device = _device()
    assert lock.get_mapping_by_device(device) == []
    assert not any(
        descriptor.dp_id == 71
        for mapping in (
            binary_sensor.get_mapping_by_device(device),
            button.get_mapping_by_device(device),
            number.get_mapping_by_device(device),
            select.get_mapping_by_device(device),
            sensor.get_mapping_by_device(device),
            switch.get_mapping_by_device(device),
        )
        for descriptor in mapping
    )
    (manual_lock,) = button.get_mapping_by_device(device)
    assert manual_lock.dp_id == 46
    assert manual_lock.dp_type is TuyaBLEDataPointType.DT_BOOL
    assert manual_lock.press_value is True
    assert [
        mapping.dp_id for mapping in binary_sensor.get_mapping_by_device(device)
    ] == [47]
    assert {m.dp_id for m in switch.get_mapping_by_device(device)} == {33, 44}
    (auto_lock,) = (m for m in switch.get_mapping_by_device(device) if m.dp_id == 33)
    assert auto_lock.dp_type is TuyaBLEDataPointType.DT_BOOL
    (delay,) = number.get_mapping_by_device(device)
    assert delay.dp_id == 36
    assert delay.dp_type is TuyaBLEDataPointType.DT_VALUE
    assert delay.description.native_min_value == 1
    assert delay.description.native_max_value == 1800
    assert delay.description.native_step == 1
    assert delay.description.native_unit_of_measurement is None
    (volume,) = select.get_mapping_by_device(device)
    assert volume.dp_id == 31
    assert volume.description.options == ["mute", "low", "normal", "high"]
    assert volume.dp_type is TuyaBLEDataPointType.DT_ENUM
    sensors = {m.dp_id: m for m in sensor.get_mapping_by_device(device)}
    assert set(sensors) == {8, 21, 40, 62, 63}
    assert sensors[8].description.native_unit_of_measurement == "%"
    assert sensors[8].coefficient == 1
    assert sensors[21].description.options == [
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
    assert sensors[40].description.options == ["unknown", "open", "closed"]
    assert sensors[62].description.suggested_display_precision == 0
    assert sensors[63].description.suggested_display_precision == 0


async def test_reported_reads_are_unscaled_and_invalid_enums_unknown(
    hass: HomeAssistant,
) -> None:
    """Cloud schema ranges are honoured without inventing scaling or state."""
    device = _device()
    coordinator = TuyaBLECoordinator(hass, device)
    entities = [
        _sensor_entity(hass, coordinator, device, dp_id)
        for dp_id in (8, 21, 40, 62, 63)
    ]
    binary_mapping = next(
        m for m in binary_sensor.get_mapping_by_device(device) if m.dp_id == 47
    )
    binary_entity = binary_sensor.TuyaBLEBinarySensor(
        hass, coordinator, device, get_device_product_info(device), binary_mapping
    )
    with ExitStack() as stack:
        for entity in [*entities, binary_entity]:
            stack.enter_context(patch.object(entity, "async_write_ha_state"))
            await entity.async_added_to_hass()
        assert all(entity.native_value is None for entity in entities)
        assert binary_entity.is_on is None
        add_dp(device, 8, TuyaBLEDataPointType.DT_VALUE, 42)
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 8)
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 1)
        add_dp(device, 62, TuyaBLEDataPointType.DT_VALUE, 7)
        add_dp(device, 63, TuyaBLEDataPointType.DT_VALUE, 9)
        add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
        coordinator.async_set_updated_data({})
        assert [entity.native_value for entity in entities] == [
            42,
            "pry",
            "open",
            7,
            9,
        ]
        assert binary_entity.is_on is True
        add_dp(device, 21, TuyaBLEDataPointType.DT_ENUM, 99)
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 3)
        coordinator.async_set_updated_data({})
        assert entities[1].native_value is None
        assert entities[2].native_value is None


async def test_lock_button_and_setting_switches_write_only_schema_functions(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DP46 is a lock-only button; switches write their own function DPs."""
    device = _device()
    send = _record_writes(device, monkeypatch)
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    (mapping,) = button.get_mapping_by_device(device)
    entity = button.TuyaBLEButton(hass, coordinator, device, product, mapping)
    await entity.async_press()
    assert send.call_args.args == ([46],)
    manual = _datapoint(device, 46)
    assert manual.dp_type is TuyaBLEDataPointType.DT_BOOL
    assert manual.value is True
    assert device.datapoints[71] is None
    for switch_mapping in switch.get_mapping_by_device(device):
        switch_entity = switch.TuyaBLESwitch(
            hass, coordinator, device, product, switch_mapping
        )
        switch_entity.hass = hass
        assert switch_entity.is_on is False
        switch_entity.turn_on()
        await hass.async_block_till_done()
        assert send.call_args.args == ([switch_mapping.dp_id],)
        add_dp(device, switch_mapping.dp_id, TuyaBLEDataPointType.DT_BOOL, True)
        assert switch_entity.is_on is True
        switch_entity.turn_off()
        await hass.async_block_till_done()
        assert send.call_args.args == ([switch_mapping.dp_id],)


async def test_select_number_writes_and_invalid_option(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writable settings use schema ranges and ignore unknown selections."""
    device = _device()
    send = _record_writes(device, monkeypatch)
    coordinator = TuyaBLECoordinator(hass, device)
    product = get_device_product_info(device)
    (volume_mapping,) = select.get_mapping_by_device(device)
    volume = select.TuyaBLESelect(hass, coordinator, device, product, volume_mapping)
    volume.hass = hass
    assert volume.current_option is None
    add_dp(device, 31, TuyaBLEDataPointType.DT_ENUM, 2)
    assert volume.current_option == "normal"
    volume.select_option("high")
    await hass.async_block_till_done()
    assert send.call_args.args == ([31],)
    assert _datapoint(device, 31).value == 3
    send.reset_mock()
    volume.select_option("invalid")
    await hass.async_block_till_done()
    send.assert_not_called()
    (delay_mapping,) = number.get_mapping_by_device(device)
    delay = number.TuyaBLENumber(hass, coordinator, device, product, delay_mapping)
    delay.hass = hass
    assert delay.native_value == 1
    add_dp(device, 36, TuyaBLEDataPointType.DT_VALUE, 12)
    assert delay.native_value == 12
    delay.set_native_value(60)
    await hass.async_block_till_done()
    assert send.call_args.args == ([36],)
    delay_datapoint = _datapoint(device, 36)
    assert delay_datapoint.value == 60
    assert delay_datapoint.dp_type is TuyaBLEDataPointType.DT_VALUE


async def test_dp71_report_is_redacted_and_never_exposed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The sensitive check is withheld from logs, diagnostics and entities."""
    device = _device()
    product = get_device_product_info(device)
    assert product.sensitive_dp_ids == {71}
    device.datapoints.sensitive_ids = product.sensitive_dp_ids
    command = b"synthetic-secret-check-payload"
    with caplog.at_level(logging.DEBUG):
        device.datapoints.update_from_device(
            71, 1.0, 0, TuyaBLEDataPointType.DT_RAW, b"", b""
        )
        device.datapoints.update_from_device(
            71, 2.0, 0, TuyaBLEDataPointType.DT_RAW, command, command
        )
    assert command.decode() not in caplog.text
    assert command.hex() not in caplog.text
    assert "<redacted>" in caplog.text
    assert not lock.get_mapping_by_device(device)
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
    payload: dict[str, Any] = await async_get_config_entry_diagnostics(hass, entry)
    assert payload["live"]["71"]["value"] == "**REDACTED**"
    assert payload["live"]["71"]["raw"] == "**REDACTED**"
    assert command.decode() not in repr(payload)
    assert command.hex() not in repr(payload)
