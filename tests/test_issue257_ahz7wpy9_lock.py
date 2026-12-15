"""Issue 257: drawer lock descriptor (``jtmspro`` / ``ahz7wpy9``).

BLE and cloud I/O are stubbed; data points arrive through the public
``update_from_device`` path. DP71 is the cloud ``ble_unlock_check`` and must
never leak into logs or diagnostics.
"""

# pylint: disable=protected-access
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import logging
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
from custom_components.tuya_ble.config_flow_state import build_entry_data
from custom_components.tuya_ble.const import (
    CONF_CATEGORY,
    CONF_PRODUCT_ID,
    CONF_SEC_KEY,
    DOMAIN,
)
from custom_components.tuya_ble.coordinator import TuyaBLECoordinator
from custom_components.tuya_ble.device_registry import get_mapped_dp_ids, get_registry
from custom_components.tuya_ble.diagnostics import async_get_config_entry_diagnostics
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.tuya_ble import (
    SecurityMode,
    TuyaBLEAdvertisementInfo,
    TuyaBLEDataPointType,
    TuyaBLEDevice,
)
from custom_components.tuya_ble.tuya_ble.const import TuyaBLECode
from tests.conftest import add_dp, make_credentials, make_device

PRODUCT_ID = "ahz7wpy9"
MAPPED_DPS = {8, 19, 40, 47, 62}
USER_ID_DPS = (19, 62)


def _device() -> TuyaBLEDevice:
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="jtmspro", product_id=PRODUCT_ID)
    )
    return device


def test_descriptor_metadata_and_mapped_dps() -> None:
    """The descriptor names the product and maps only the issue's data points."""
    descriptor = get_registry().get("jtmspro", PRODUCT_ID)
    assert descriptor is not None
    assert descriptor.device_name == "Drawer Lock"
    assert descriptor.model_name == "ahz7wpy9"
    assert descriptor.sensitive_dp_ids == {71}
    # The firmware uses the SecKey login on the classic transport (#257).
    assert descriptor.security_mode is SecurityMode.V2
    assert get_mapped_dp_ids("jtmspro", PRODUCT_ID) == MAPPED_DPS
    assert 71 not in MAPPED_DPS


def test_platform_mappings() -> None:
    """Only evidence-backed entities are mapped; enum orders are not guessed."""
    device = _device()
    assert lock.get_mapping_by_device(device) == []
    assert button.get_mapping_by_device(device) == []
    assert number.get_mapping_by_device(device) == []
    assert select.get_mapping_by_device(device) == []
    assert switch.get_mapping_by_device(device) == []

    (binary_mapping,) = binary_sensor.get_mapping_by_device(device)
    assert binary_mapping.dp_id == 47
    assert binary_mapping.dp_type is TuyaBLEDataPointType.DT_BOOL

    sensors = {
        mapping.dp_id: mapping for mapping in sensor.get_mapping_by_device(device)
    }
    assert set(sensors) == {8, 19, 40, 62}
    assert sensors[8].description.native_unit_of_measurement == "%"
    assert sensors[40].description.options == ["unknown", "open", "closed"]
    for dp_id in USER_ID_DPS:
        assert sensors[dp_id].description.entity_registry_enabled_default is False
        assert sensors[dp_id].description.suggested_display_precision == 0


async def test_reported_reads_are_unscaled_and_invalid_enums_unknown(
    hass: HomeAssistant,
) -> None:
    """Cloud schema values are shown as reported; unknown enum codes are not."""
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
        for dp_id in (8, 19, 40, 62)
    ]
    binary_mapping = next(
        mapping
        for mapping in binary_sensor.get_mapping_by_device(device)
        if mapping.dp_id == 47
    )
    binary_entity = binary_sensor.TuyaBLEBinarySensor(
        hass, coordinator, device, product, binary_mapping
    )
    with ExitStack() as stack:
        for entity in [*sensor_entities, binary_entity]:
            stack.enter_context(patch.object(entity, "async_write_ha_state"))
            await entity.async_added_to_hass()
        assert all(entity.native_value is None for entity in sensor_entities)
        assert binary_entity.is_on is None
        add_dp(device, 8, TuyaBLEDataPointType.DT_VALUE, 42)
        add_dp(device, 19, TuyaBLEDataPointType.DT_VALUE, 7)
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 1)
        add_dp(device, 62, TuyaBLEDataPointType.DT_VALUE, 9)
        add_dp(device, 47, TuyaBLEDataPointType.DT_BOOL, True)
        coordinator.async_set_updated_data({})
        assert [entity.native_value for entity in sensor_entities] == [
            42,
            7,
            "open",
            9,
        ]
        assert binary_entity.is_on is True
        add_dp(device, 40, TuyaBLEDataPointType.DT_ENUM, 3)
        coordinator.async_set_updated_data({})
        assert sensor_entities[2].native_value is None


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


def test_seckey_login_flags_on_classic_transport() -> None:
    """A verified SecKey login sends flags 14/15 under the protocol-3 marker.

    The packet layout is [packet number][total length][version][flag]: the
    version byte stays the advertised protocol 3 (#257), only the security
    flag and keys switch to the SecKey channel.
    """
    credentials = replace(
        make_credentials(
            category="jtmspro",
            product_id=PRODUCT_ID,
            local_key="0123456789abcdef",
        ),
        sec_key="fedcba9876543210",
        security_mode=SecurityMode.V2,
        protocol_version=3,
    )
    device = make_device()
    device.initialize_with_credentials(credentials)
    assert device.security_v2

    info_packets = device._build_packets(1, TuyaBLECode.FUN_SENDER_DEVICE_INFO, b"")
    assert info_packets[0][2] == 0x30
    assert info_packets[0][3] == 14

    device._session_key = bytes(16)  # pylint: disable=protected-access
    pair_packets = device._build_packets(2, TuyaBLECode.FUN_SENDER_PAIR, bytes(44))
    assert pair_packets[0][3] == 15


@pytest.mark.parametrize("mode", [SecurityMode.V2, None])
def test_entry_data_stores_sec_key_for_forced_v2_product(
    mode: SecurityMode | None,
) -> None:
    """Classic advertisements cannot suppress the SecKey for this product (#257)."""
    credentials = replace(
        make_credentials(
            category="jtmspro",
            product_id=PRODUCT_ID,
            local_key="0123456789abcdef",
        ),
        sec_key="fedcba9876543210",
        security_mode=mode,
    )
    advertisement = TuyaBLEAdvertisementInfo(
        product_id=PRODUCT_ID,
        uuid=credentials.uuid,
        is_bound=True,
        protocol_version=3,
    )
    discovery = SimpleNamespace(address="AA:BB:CC:DD:EE:FF")
    data = build_entry_data(
        discovery,  # type: ignore[arg-type]
        advertisement,
        credentials,
        credentials.uuid,
    )
    assert data[CONF_SEC_KEY] == "fedcba9876543210"

    classic_credentials = replace(
        credentials, category="jtmspro", product_id="dappsdq4", security_mode=None
    )
    classic_data = build_entry_data(
        discovery,  # type: ignore[arg-type]
        advertisement,
        classic_credentials,
        classic_credentials.uuid,
    )
    assert CONF_SEC_KEY not in classic_data
