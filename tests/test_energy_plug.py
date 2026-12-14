"""Socket switches resolved from the device cloud specification."""

# pylint: disable=protected-access

from __future__ import annotations

from collections.abc import Coroutine
from dataclasses import replace
import json
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from bleak.exc import BleakError
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, State
import pytest

from custom_components.tuya_ble.config_flow import _probe_expected_dp_ids
from custom_components.tuya_ble.const import DPCode
from custom_components.tuya_ble.entity import get_device_product_info
from custom_components.tuya_ble.switch import (
    TuyaBLESwitch,
    find_device_function,
    get_energy_plug_mapping,
    get_mapping_by_device,
    is_energy_plug,
)
from custom_components.tuya_ble.tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from tests.conftest import build_context, make_credentials, make_device


def _function(
    code: str, dp_id: int, dtype: str = "Boolean", **values: object
) -> dict[str, object]:
    return {
        "code": code,
        "dp_id": dp_id,
        "type": dtype,
        "values": json.dumps(values) if values else "{}",
    }


def _plug_device(category: str = "cz") -> TuyaBLEDevice:
    """A socket whose cloud spec declares a switch plus metering DPs."""
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category=category, product_id="plug123456")
    )
    device.append_functions(
        [
            _function("switch_1", 1),
            _function("cur_voltage", 20, "Integer", unit="V", scale=1),
            _function("cur_current", 18, "Integer", unit="mA", scale=0),
            _function("cur_power", 19, "Integer", unit="W", scale=1),
            _function("add_ele", 17, "Integer", unit="kWh", scale=3),
            _function("countdown_1", 9),
        ],
        [],
    )
    return device


def _bare_switch_device() -> TuyaBLEDevice:
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="cz", product_id="plug123456")
    )
    device.append_functions([_function("switch", 1)], [])
    return device


def test_energy_plug_is_detected_from_the_specification() -> None:
    """A writable switch plus a metering DP identifies a socket."""
    assert is_energy_plug(_plug_device())


def test_bare_switch_is_not_a_plug() -> None:
    """A switch without metering is not treated as a socket."""
    assert not is_energy_plug(_bare_switch_device())


def test_plug_switch_uses_the_declared_dp() -> None:
    """The outlet entity is bound to the primary declared switch DP."""
    mappings = get_energy_plug_mapping(_plug_device())

    assert len(mappings) == 1
    mapping = mappings[0]
    assert mapping.dp_id == 1
    assert mapping.dp_type == TuyaBLEDataPointType.DT_BOOL
    assert mapping.description.key == "switch"
    assert mapping.description.device_class == SwitchDeviceClass.OUTLET
    assert mapping.restore is True


def test_generic_mapping_is_limited_to_socket_categories() -> None:
    """A metering heater is not turned into an outlet."""
    device = _plug_device(category="kt")

    assert is_energy_plug(device)
    assert not get_mapping_by_device(device)


def test_read_only_switch_is_not_a_plug() -> None:
    """A switch declared only in status_range cannot be written."""
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="cz", product_id="plug123456")
    )
    device.append_functions(
        [],
        [_function("switch_1", 1), _function("cur_power", 19, "Integer")],
    )

    assert not is_energy_plug(device)
    assert not get_energy_plug_mapping(device)


def test_metering_can_be_found_in_status_range() -> None:
    """Metering codes may live in status_range while the switch is writable."""
    device = make_device()
    device.initialize_with_credentials(
        make_credentials(category="pc", product_id="plug123456")
    )
    device.append_functions(
        [_function("switch_1", 1)],
        [_function("cur_power", 19, "Integer")],
    )

    function = find_device_function(device, (DPCode.CUR_POWER,))
    assert function is not None
    assert function.dp_id == 19
    assert is_energy_plug(device)


def test_probe_expected_dp_ids_fall_back_to_cloud_spec() -> None:
    """Unknown products probe against the DPs their cloud spec declares."""
    credentials = replace(
        make_credentials(category="cz", product_id="plug123456"),
        functions=[
            {"code": "switch_1", "dp_id": 1, "type": "Boolean"},
            "not-a-mapping",
            {"code": "bool_id", "dp_id": True, "type": "Boolean"},
            {"code": "zero_id", "dp_id": 0, "type": "Boolean"},
            {"code": "no_id", "type": "Boolean"},
        ],
        status_range=[{"code": "cur_power", "dp_id": 19, "type": "Integer"}],
    )

    assert _probe_expected_dp_ids(credentials) == frozenset({1, 19})


def test_probe_expected_dp_ids_prefer_descriptor_mapping() -> None:
    """Known products keep their descriptor DP ids over the cloud spec."""
    credentials = replace(
        make_credentials(category="cl", product_id="cq7xquhj"),
        functions=[{"code": "other", "dp_id": 99, "type": "Boolean"}],
    )

    assert _probe_expected_dp_ids(credentials) == frozenset({1, 2, 3, 13})


async def test_plug_switch_restores_its_last_state(hass: HomeAssistant) -> None:
    """The relay position is restored until the socket reports it."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="cz", product_id="plug123456")
    )
    device.append_functions(
        [_function("switch_1", 1), _function("cur_power", 19, "Integer")],
        [],
    )
    mapping = get_mapping_by_device(device)[0]
    entity = TuyaBLESwitch(
        hass, coordinator, device, get_device_product_info(device), mapping
    )
    with patch.object(
        entity,
        "async_get_last_state",
        new=AsyncMock(return_value=State("switch.plug", STATE_ON)),
    ):
        await entity.async_added_to_hass()

    datapoint = device.datapoints[1]
    assert datapoint is not None
    assert datapoint.value is True
    assert entity.is_on is True


async def test_plug_switch_write_notifies_after_acceptance(
    hass: HomeAssistant,
) -> None:
    """An accepted write reaches entities without waiting for a report."""
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="tdq", product_id="plug123456")
    )
    device.append_functions(
        [_function("switch", 5), _function("add_ele", 17, "Integer")],
        [],
    )
    mapping = get_mapping_by_device(device)[0]
    assert mapping.dp_id == 5
    entity = TuyaBLESwitch(
        hass, coordinator, device, get_device_product_info(device), mapping
    )
    entity.hass = hass
    await entity.async_added_to_hass()
    with patch.object(entity, "async_write_ha_state") as write_state:
        await entity.async_turn_on()
        await hass.async_block_till_done()

    assert entity.is_on is True
    write_state.assert_called()


async def test_failed_plug_write_rolls_back_without_notifying(
    hass: HomeAssistant,
) -> None:
    """A rejected first On leaves the switch off and stays silent."""
    device, entity = _plug_entity(hass)
    await entity.async_added_to_hass()
    created: list[Coroutine[Any, Any, None]] = []

    def capture(coro: Coroutine[Any, Any, None]) -> Mock:
        created.append(coro)
        return Mock()

    with (
        patch.object(
            device, "send_datapoints", new=AsyncMock(side_effect=BleakError("down"))
        ),
        patch.object(entity, "async_write_ha_state") as write_state,
        patch.object(hass, "create_task", side_effect=capture),
    ):
        await entity.async_turn_on()

        assert len(created) == 1
        with pytest.raises(BleakError):
            await created[0]

    datapoint = device.datapoints[1]
    assert datapoint is not None
    assert datapoint.value is False
    assert entity.is_on is False
    write_state.assert_not_called()


def _plug_entity(hass: HomeAssistant) -> tuple[TuyaBLEDevice, TuyaBLESwitch]:
    device, coordinator, _ = build_context(hass)
    device.initialize_with_credentials(
        make_credentials(category="cz", product_id="plug123456")
    )
    device.append_functions(
        [_function("switch_1", 1), _function("cur_power", 19, "Integer")],
        [],
    )
    mapping = get_mapping_by_device(device)[0]
    entity = TuyaBLESwitch(
        hass, coordinator, device, get_device_product_info(device), mapping
    )
    entity.hass = hass
    return device, entity


async def test_plug_switch_sync_writes_notify_after_acceptance(
    hass: HomeAssistant,
) -> None:
    """The synchronous service calls publish accepted writes the same way."""
    _device, entity = _plug_entity(hass)
    await entity.async_added_to_hass()

    with patch.object(entity, "async_write_ha_state") as write_state:
        entity.turn_on()
        await hass.async_block_till_done()
        assert entity.is_on is True
        write_state.assert_called()
        write_state.reset_mock()

        entity.turn_off()
        await hass.async_block_till_done()
        assert entity.is_on is False
        write_state.assert_called()


async def test_plug_switch_async_turn_off_notifies(hass: HomeAssistant) -> None:
    """Turning a restored socket off publishes the accepted state."""
    _device, entity = _plug_entity(hass)
    await entity.async_added_to_hass()
    with patch.object(entity, "async_write_ha_state") as write_state:
        await entity.async_turn_on()
        await hass.async_block_till_done()
        assert entity.is_on is True
        write_state.assert_called()
        write_state.reset_mock()

        await entity.async_turn_off()
        await hass.async_block_till_done()
        assert entity.is_on is False
        write_state.assert_called()


async def test_plug_restore_is_skipped_for_getter_mappings(
    hass: HomeAssistant,
) -> None:
    """A mapping with its own getter never takes the restored state."""
    device, entity = _plug_entity(hass)
    entity._mapping = replace(entity._mapping, getter=lambda _e, _p: None)
    with patch.object(
        entity,
        "async_get_last_state",
        new=AsyncMock(return_value=State("switch.plug", STATE_ON)),
    ):
        await entity._async_restore_state()

    assert device.datapoints[1] is None
