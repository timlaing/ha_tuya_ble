"""Unit tests for the cloud credential manager and helpers."""

# pylint: disable=too-many-lines,protected-access

from __future__ import annotations

from collections.abc import Callable
import logging
import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryNotReady
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_ble import cloud as cloud_module
from custom_components.tuya_ble.cloud import (
    _REDACTED_UNLOCK_CHECK,
    TUYA_SHARING_LOGGER,
    HASSTuyaBLEDeviceManager,
    TokenRefreshListener,
    _account_customer_device,
    _account_page,
    _account_status,
    _build_credentials,
    _extract_functions,
    _extract_status_range,
    _redact_unlock_check,
    _UnlockCheckRedactionFilter,
    capture_cloud_fields,
    capture_cloud_info,
    capture_local_schema,
    filter_cloud_info,
    install_unlock_check_redaction,
)
from custom_components.tuya_ble.const import CONF_DEVICE_ID, DOMAIN
from custom_components.tuya_ble.tuya_ble import ProbeOutcome
from tests.test_config_flow_probe import _flow
from tests.test_lock_handlers import MEMBER1_CHECK


class FakeHass:
    """Minimal HomeAssistant stand-in that records executor jobs."""

    def __init__(self) -> None:
        self.executed: list[Any] = []
        self.data: dict[str, Any] = {}

    async def async_add_executor_job(self, func: Callable[..., Any], *args: Any) -> Any:
        """Record the function and run it synchronously."""
        self.executed.append(func)
        return func(*args)


def make_device(**overrides: Any) -> Any:
    """Build a fake CustomerDevice as a SimpleNamespace."""
    base = {
        "id": "deviceid",
        "uuid": "uuid",
        "local_key": "lc",
        "category": "wk",
        "product_id": "pid",
        "name": "Dev",
        "product_name": "Product",
        "function": {
            "c": SimpleNamespace(code="c", desc="d", name="n", type="t", values="v")
        },
        "status_range": {"s": SimpleNamespace(code="s", type="t", values="v")},
        "local_strategy": {
            1: {
                "status_code": "c",
                "config_item": {"valueType": "Boolean", "valueDesc": "{}"},
            },
            2: {
                "status_code": "s",
                "config_item": {
                    "valueType": "Integer",
                    "valueDesc": '{"min":0,"max":100}',
                },
            },
        },
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_extract_functions() -> None:
    """Assert that function specs are extracted as dictionaries."""
    dev = make_device()
    result = _extract_functions(dev)
    assert result == [{"code": "c", "dp_id": 1, "type": "Boolean", "values": "{}"}]


def test_extract_functions_empty() -> None:
    """Assert that an empty function map yields an empty list."""
    dev = make_device(function={})
    assert not _extract_functions(dev)


def test_extract_status_range() -> None:
    """Assert that status range specs are extracted as dictionaries."""
    dev = make_device()
    result = _extract_status_range(dev)
    assert result == [
        {
            "code": "s",
            "dp_id": 2,
            "type": "Integer",
            "values": '{"min":0,"max":100}',
        }
    ]


def test_extract_status_range_empty() -> None:
    """Assert that an empty status range map yields an empty list."""
    dev = make_device(status_range={})
    assert not _extract_status_range(dev)


def test_extract_captured_irrigation_local_strategy() -> None:
    """Map the captured timer's cloud status codes to its BLE DP IDs."""
    device = make_device(
        function={"normal_timer": SimpleNamespace()},
        status_range={
            "battery_percentage": SimpleNamespace(),
            "normal_timer": SimpleNamespace(),
        },
        local_strategy={
            11: {
                "status_code": "battery_percentage",
                "config_item": {
                    "valueType": "Integer",
                    "valueDesc": '{"unit":"%","min":0,"max":100}',
                },
            },
            101: {
                "status_code": "normal_timer",
                "config_item": {
                    "valueType": "String",
                    "valueDesc": '{"maxlen":255}',
                },
            },
        },
    )
    assert _extract_functions(device) == [
        {
            "code": "normal_timer",
            "dp_id": 101,
            "type": "String",
            "values": '{"maxlen":255}',
        }
    ]
    assert _extract_status_range(device) == [
        {
            "code": "battery_percentage",
            "dp_id": 11,
            "type": "Integer",
            "values": '{"unit":"%","min":0,"max":100}',
        },
        {
            "code": "normal_timer",
            "dp_id": 101,
            "type": "String",
            "values": '{"maxlen":255}',
        },
    ]


def test_build_credentials() -> None:
    """Assert that cloud device data is mapped onto credentials."""
    dev = make_device()
    creds = _build_credentials(dev)
    assert creds.uuid == "uuid"
    assert creds.local_key == "lc"
    assert creds.device_id == "deviceid"
    assert creds.category == "wk"
    assert creds.product_id == "pid"
    assert creds.device_name == "Dev"
    assert creds.product_model is None
    assert creds.product_name == "Product"
    assert creds.functions == [
        {"code": "c", "dp_id": 1, "type": "Boolean", "values": "{}"}
    ]
    assert creds.status_range == [
        {
            "code": "s",
            "dp_id": 2,
            "type": "Integer",
            "values": '{"min":0,"max":100}',
        }
    ]
    assert creds.cloud_info is not None
    assert creds.cloud_info["captured_at"].endswith("+00:00")
    assert creds.cloud_info["category"] == "wk"


def test_update_token() -> None:
    """Assert that updated tokens are written back to the data dict."""
    data: dict[str, Any] = {}
    listener = TokenRefreshListener(hass=None, data=data)  # type: ignore[arg-type]
    listener.update_token({"access_token": "abc"})
    assert data["access_token"] == "abc"


def _manager(response: Any = None, devices: Any = None) -> Any:
    """Build a manager wired to a fake cloud API."""
    hass = FakeHass()
    mgr = HASSTuyaBLEDeviceManager(hass, {})  # type: ignore[arg-type]
    fake = SimpleNamespace(
        device_map={d.id: d for d in devices} if devices else {},
        update_device_cache=lambda: None,
        customer_api=SimpleNamespace(get=lambda url: response),
    )
    mgr._manager = fake  # pylint: disable=protected-access
    mgr._hass = hass  # type: ignore[assignment]  # pylint: disable=protected-access
    return mgr


def _real_manager(hass: HomeAssistant, devices: list[Any]) -> HASSTuyaBLEDeviceManager:
    """Attach a fake SDK cache to a real cloud manager using the real HA instance."""
    manager = HASSTuyaBLEDeviceManager(hass, {})
    manager._manager = cast(  # pylint: disable=protected-access
        Any,
        SimpleNamespace(
            device_map={device.id: device for device in devices},
            update_device_cache=Mock(),
        ),
    )
    return manager


async def test_no_match_returns_none() -> None:
    """Assert that a non-matching advertised UUID yields no credentials."""
    device = make_device()
    mgr = _manager(devices=[device])
    with patch("custom_components.tuya_ble.cloud._LOGGER.warning") as warning:
        result = await mgr.get_device_credentials_by_uuid("other")
    assert result is None
    warning.assert_called_once_with(
        "No Tuya credentials found for UUID %s",
        "other",
    )


async def test_match_returns_credentials() -> None:
    """Assert that a matching decoded UUID yields cloud credentials."""
    device = make_device()
    mgr = _manager(devices=[device])
    result = await mgr.get_device_credentials_by_uuid("uuid")
    assert result is not None
    assert result.product_id == "pid"
    assert mgr.data == {}


async def test_force_update_calls_update_cache() -> None:
    """Assert that force_update refreshes the device cache."""
    device = make_device()
    mgr = _manager(devices=[device])
    result = await mgr.get_device_credentials_by_uuid(
        "uuid",
        force_update=True,
    )
    assert result is not None


def test_none_hass_raises() -> None:
    """Assert that a None hass is rejected at construction time."""
    with pytest.raises(ValueError):
        HASSTuyaBLEDeviceManager(hass=None, data={})  # type: ignore[arg-type]


async def test_initialize_builds_manager() -> None:
    """Assert that initialize() constructs a Manager and refreshes the cache."""
    hass = FakeHass()
    data: dict[str, Any] = {
        "token_info": {"t": 1},
        "user_code": "uc",
        "terminal_id": "tid",
        "endpoint": "ep",
    }
    mgr = HASSTuyaBLEDeviceManager(hass, data)  # type: ignore[arg-type]
    fake_manager = MagicMock()
    fake_manager.update_device_cache = MagicMock()
    fake_manager.device_map = {}
    with patch(
        "custom_components.tuya_ble.cloud.Manager", return_value=fake_manager
    ) as m:
        await mgr.initialize()
    m.assert_called_once()
    assert mgr._manager is fake_manager  # pylint: disable=protected-access
    fake_manager.update_device_cache.assert_called_once()


async def test_get_device_credentials_by_uuid_lazy_init() -> None:
    """Assert that UUID credential lookup initializes when needed."""
    hass = FakeHass()
    mgr = HASSTuyaBLEDeviceManager(hass, {})  # type: ignore[arg-type]
    fake_manager = MagicMock()
    fake_manager.update_device_cache = MagicMock()
    fake_manager.device_map = {"other": SimpleNamespace(uuid="other-uuid")}
    with (
        patch("custom_components.tuya_ble.cloud.Manager", return_value=fake_manager),
        patch("custom_components.tuya_ble.cloud._LOGGER.warning") as warning,
    ):
        result = await mgr.get_device_credentials_by_uuid("missing")
    assert result is None
    assert mgr._manager is fake_manager  # pylint: disable=protected-access
    fake_manager.update_device_cache.assert_called_once()
    warning.assert_called_once_with(
        "No Tuya credentials found for UUID %s",
        "missing",
    )


async def test_get_device_credentials_by_uuid_no_manager_raises() -> None:
    """Assert that a failed initialization raises ConfigEntryNotReady."""
    hass = FakeHass()
    mgr = HASSTuyaBLEDeviceManager(hass, {})  # type: ignore[arg-type]

    async def noop_initialize() -> None:
        """Leave _manager as None."""

    with (
        patch.object(mgr, "initialize", new=noop_initialize),
        pytest.raises(ConfigEntryNotReady),
    ):
        await mgr.get_device_credentials_by_uuid("uuid")


def test_build_credentials_captures_local_schema() -> None:
    """Credentials carry the full unfiltered schema for diagnostics."""
    creds = _build_credentials(make_device())

    assert creds.local_schema is not None
    assert creds.local_schema["captured_at"].endswith("+00:00")
    # Sorted by dp id and flattened with the dp id promoted to a key.
    assert [item["dp_id"] for item in creds.local_schema["local_strategy"]] == [1, 2]
    assert creds.local_schema["local_strategy"][0]["config_item"] == {
        "valueType": "Boolean",
        "valueDesc": "{}",
    }
    assert creds.local_schema["status_range"] == [
        {"code": "s", "type": "t", "values": "v", "report_type": None}
    ]


def test_capture_local_schema_keeps_fields_the_runtime_lists_drop() -> None:
    """statusFormat, enumMappingMap and valueConvert survive the capture."""
    device = make_device(
        local_strategy={
            1: {
                "value_convert": {"scale": 10},
                "status_code": "c",
                "config_item": {
                    "statusFormat": "value",
                    "valueType": "Integer",
                    "valueDesc": '{"scale":10}',
                    "enumMappingMap": {"0": "off"},
                    "pid": "product",
                },
            }
        },
        status_range={
            "c": SimpleNamespace(
                code="c", type="Integer", values="{}", report_type="sum"
            )
        },
    )

    schema = capture_local_schema(device)

    entry = schema["local_strategy"][0]
    assert entry["dp_id"] == 1
    assert entry["value_convert"] == {"scale": 10}
    assert entry["config_item"]["statusFormat"] == "value"
    assert entry["config_item"]["enumMappingMap"] == {"0": "off"}
    assert entry["config_item"]["pid"] == "product"
    assert schema["status_range"][0]["report_type"] == "sum"


def test_capture_local_schema_without_strategy_or_status_range() -> None:
    """A device reporting no schema captures an empty, well-formed blob."""
    device = make_device(local_strategy={}, status_range={})

    schema = capture_local_schema(device)

    assert schema["local_strategy"] == []
    assert schema["status_range"] == []


def test_capture_local_schema_tolerates_missing_attributes() -> None:
    """A device object missing the strategy attributes still yields a blob."""
    schema = capture_local_schema(SimpleNamespace())

    assert schema["local_strategy"] == []
    assert schema["status_range"] == []


def test_capture_cloud_info_keeps_allowlisted_version_fields() -> None:
    """Allowlisted product/version fields, and only those, are snapshotted."""
    device = make_device(
        online=True,
        pv="1.0.5",
        mcu_sw_version="1.2.3",
        sw_version="4.5.6",
        product_model="abcd",
        sub=False,
        support_local=True,
    )

    info = capture_cloud_info(device)

    assert info["captured_at"].endswith("+00:00")
    assert info["category"] == "wk"
    assert info["product_id"] == "pid"
    assert info["product_name"] == "Product"
    assert info["online"] is True
    assert info["pv"] == "1.0.5"
    assert info["mcu_sw_version"] == "1.2.3"
    assert info["sw_version"] == "4.5.6"
    assert info["product_model"] == "abcd"
    assert info["sub"] is False
    assert info["support_local"] is True


def test_capture_cloud_info_drops_identifying_fields() -> None:
    """Network, location and owner identifiers from the raw payload are dropped."""
    device = make_device(
        ip="10.0.0.5",
        time_zone="Europe/London",
        asset_id="asset",
        lat=51.5,
        lon=-0.1,
        uid="user-id",
        owner_id="owner-id",
        active_time=123,
    )

    info = capture_cloud_info(device)

    for key in (
        "ip",
        "time_zone",
        "asset_id",
        "lat",
        "lon",
        "uid",
        "owner_id",
        "active_time",
    ):
        assert key not in info


def test_capture_cloud_info_drops_secrets_and_blobs() -> None:
    """The local key and the schema blobs captured elsewhere are excluded."""
    device = make_device()

    info = capture_cloud_info(device)

    assert "local_key" not in info
    assert "function" not in info
    assert "status_range" not in info
    assert "local_strategy" not in info


def test_capture_cloud_info_drops_credential_shaped_keys() -> None:
    """Any credential-looking key is dropped, not just the known local key."""
    device = make_device(auth_token="tok", device_secret="sec", product_key="pk")

    info = capture_cloud_info(device)

    assert "auth_token" not in info
    assert "device_secret" not in info
    assert "product_key" not in info


def test_capture_cloud_info_drops_unlisted_and_complex_fields() -> None:
    """Unknown fields and non-scalar values never reach the snapshot."""
    device = make_device(tags=["a", "b"], nested={"k": "v"}, objects=[object()])

    info = capture_cloud_info(device)

    assert "tags" not in info
    assert "nested" not in info
    assert "objects" not in info


def test_capture_cloud_info_drops_allowlisted_non_scalar() -> None:
    """An allowlisted key carrying a non-scalar value is still dropped."""
    device = make_device(online={"unexpected": "dict"})

    info = capture_cloud_info(device)

    assert "online" not in info


def test_filter_cloud_info_strips_stored_snapshots() -> None:
    """Stored snapshots are reduced to the allowlisted export fields."""
    stored = {
        "captured_at": "2026-09-30T00:00:00+00:00",
        "online": True,
        "pv": "1.0.5",
        "ip": "10.0.0.5",
        "asset_id": "asset",
        "uid": "user-id",
    }

    filtered = filter_cloud_info(stored)

    assert filtered == {
        "captured_at": "2026-09-30T00:00:00+00:00",
        "online": True,
        "pv": "1.0.5",
    }


def test_filter_cloud_info_tolerates_empty() -> None:
    """An empty stored snapshot stays empty."""
    assert filter_cloud_info({}) == {}


def test_filter_cloud_info_drops_non_scalar_values() -> None:
    """Allowlisted keys holding non-scalars are dropped from stored snapshots.

    The pre-allowlist capture could store scalar-only lists, so a stored
    snapshot must be reduced to scalars on export too.
    """
    stored = {
        "captured_at": "2026-09-30T00:00:00+00:00",
        "online": True,
        "pv": ["1.0.5", "1.0.6"],
        "category": {"nested": "dict"},
    }

    filtered = filter_cloud_info(stored)

    assert filtered == {
        "captured_at": "2026-09-30T00:00:00+00:00",
        "online": True,
    }


async def test_get_cloud_device_by_uuid_returns_raw_device() -> None:
    """The raw cloud device is returned without building credentials."""
    device = make_device()
    mgr = _manager(devices=[device, make_device(id="other-id", uuid="other")])

    assert await mgr.get_cloud_device_by_uuid("uuid") is device
    assert await mgr.get_cloud_device_by_uuid("nope") is None


async def test_get_cloud_device_by_uuid_force_update_refreshes_cache() -> None:
    """force_update asks the SDK to refresh its device cache first."""
    mgr = _manager()
    refreshes: list[int] = []
    mgr._manager.update_device_cache = (  # pylint: disable=protected-access
        lambda: refreshes.append(1)
    )

    assert await mgr.get_cloud_device_by_uuid("uuid", force_update=True) is None

    assert refreshes == [1]
    # Without force_update the cached device map is left alone.
    assert await mgr.get_cloud_device_by_uuid("uuid") is None
    assert refreshes == [1]


async def test_get_cloud_device_by_uuid_initializes_manager() -> None:
    """A manager that was never initialized builds itself on first use."""
    device = make_device()
    mgr = HASSTuyaBLEDeviceManager(cast(HomeAssistant, FakeHass()), {})
    mgr._manager = None  # pylint: disable=protected-access

    async def fake_initialize() -> None:
        mgr._manager = SimpleNamespace(device_map={"a": device})  # pylint: disable=protected-access

    with patch.object(mgr, "initialize", new=fake_initialize):
        assert await mgr.get_cloud_device_by_uuid("uuid") is device


async def test_ambiguous_uuid_is_not_resolved_to_one_record(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Distinct cloud records sharing a UUID cannot win by iteration order."""
    shared_key = "0123456789abcdef"
    devices = [
        make_device(id="first-id", uuid="uuid", local_key=shared_key),
        make_device(id="second-id", uuid="uuid", local_key=shared_key),
    ]
    manager = _real_manager(hass, devices)

    with patch("custom_components.tuya_ble.cloud._LOGGER.warning") as warning:
        assert await manager.get_cloud_device_by_uuid("uuid") is None
    warning.assert_called_once_with("Multiple Tuya cloud devices match UUID %s", "uuid")

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert await manager.get_device_credentials_by_uuid("uuid") is None

    assert "Multiple Tuya cloud devices match UUID uuid" in caplog.text
    assert "first-id" not in caplog.text
    assert "second-id" not in caplog.text
    assert shared_key not in caplog.text


async def test_probe_candidates_ambiguous_uuid_are_first_and_bound_count(
    hass: HomeAssistant,
) -> None:
    """Same-UUID records lead, cap the count, and keep all later fallbacks."""
    devices = [
        make_device(
            id=f"z-other-{index}",
            uuid=f"other-{index}",
            product_id="target",
            local_key="123456",
        )
        for index in range(5)
    ]
    devices.extend([
        make_device(id="m-product", uuid="p", product_id="target", local_key="123456"),
        make_device(id="b-same", uuid="uuid", product_id="other", local_key="123456"),
        make_device(id="a-same", uuid="uuid", product_id="target", local_key="123456"),
    ])
    manager = _real_manager(hass, devices)

    count, candidates = await manager.get_probe_candidates(
        "uuid", "target", allow_advertised_uuid=True
    )

    assert count == 2
    assert [credentials.device_id for credentials in candidates] == [
        "a-same",
        "b-same",
        "m-product",
        *(f"z-other-{index}" for index in range(5)),
    ]


async def test_probe_candidates_same_uuid_keeps_configured_exclusion(
    hass: HomeAssistant,
) -> None:
    """An already configured cloud ID stays excluded even with the flag set."""
    MockConfigEntry(domain=DOMAIN, data={CONF_DEVICE_ID: "claimed"}).add_to_hass(hass)
    devices = [
        make_device(id="claimed", uuid="uuid", local_key="123456"),
        make_device(id="free", uuid="uuid", local_key="123456"),
    ]
    manager = _real_manager(hass, devices)

    count, candidates = await manager.get_probe_candidates(
        "uuid", "pid", allow_advertised_uuid=True
    )

    assert count == 1
    assert [credentials.device_id for credentials in candidates] == ["free"]


async def test_probe_candidates_same_uuid_keeps_field_validation(
    hass: HomeAssistant,
) -> None:
    """No UUID match relaxes the credential-complete requirement."""
    devices = [
        make_device(id="valid", uuid="uuid", local_key="123456"),
        make_device(id="short-key", uuid="uuid", local_key="short"),
        make_device(id="no-uuid", uuid=None, local_key="123456"),
        make_device(id="no-category", uuid="uuid", category="", local_key="123456"),
        make_device(id="no-product", uuid="uuid", product_id=None, local_key="123456"),
    ]
    manager = _real_manager(hass, devices)

    count, candidates = await manager.get_probe_candidates(
        "uuid", "pid", allow_advertised_uuid=True
    )

    assert count == 1
    assert [credentials.device_id for credentials in candidates] == ["valid"]


async def test_probe_candidates_same_uuid_duplicates_are_kept(
    hass: HomeAssistant,
) -> None:
    """Records sharing a UUID and local key are both offered to the probe."""
    devices = [
        make_device(id="first", uuid="uuid", local_key="shared-key"),
        make_device(id="second", uuid="uuid", local_key="shared-key"),
    ]
    manager = _real_manager(hass, devices)

    count, candidates = await manager.get_probe_candidates(
        "uuid", "pid", allow_advertised_uuid=True
    )

    assert count == 2
    assert [credentials.device_id for credentials in candidates] == [
        "first",
        "second",
    ]


@pytest.mark.parametrize(
    ("allow", "advertised_uuid", "expected"),
    [
        # The longer bound applies only to a matching UUID with the flag set.
        (True, "ble-uuid", ["a" * 22, "b" * 20]),
        # Without the flag, the exact-UUID record is not a probe candidate.
        (False, "ble-uuid", ["b" * 20]),
        # With the flag, a non-matching record keeps the 20-character bound.
        (True, "other-uuid", ["b" * 20]),
        (True, "unmatched", ["b" * 20]),
    ],
)
async def test_probe_candidates_device_id_bound(
    hass: HomeAssistant,
    allow: bool,
    advertised_uuid: str,
    expected: list[str],
) -> None:
    """A 22-character cloud ID is allowed only for an opted-in UUID match."""
    devices = [
        make_device(id="a" * 22, uuid="ble-uuid", product_id="pid", local_key="123456"),
        make_device(
            id="b" * 20, uuid="other-uuid", product_id="pid", local_key="123456"
        ),
    ]
    manager = _real_manager(hass, devices)

    count, candidates = await manager.get_probe_candidates(
        advertised_uuid, "pid", allow_advertised_uuid=allow
    )

    assert count == 1
    assert [credentials.device_id for credentials in candidates] == expected


async def test_ambiguous_uuid_reaches_probe_and_stores_verified_candidate(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Setup probes the candidates and persists only the verified one."""
    shared_key = "0123456789abcdef"
    devices = [
        make_device(
            id=device_id,
            uuid="1234567890abcdef" if index < 2 else "other-uuid",
            product_id="pid",
            local_key=shared_key,
        )
        for index, device_id in enumerate(("a" * 22, "verified-id", "unrelated-id"))
    ]
    manager = _real_manager(hass, devices)
    flow, discovery = _flow(hass, [])
    flow._manager = manager  # pylint: disable=protected-access
    probed: list[str] = []

    async def probe(
        _device: Any,
        _advertisement: Any,
        credentials: Any,
        uuid: str,
        _expected: frozenset[int],
    ) -> ProbeOutcome:
        """Accept only the record that passes the authenticated read."""
        probed.append(credentials.device_id)
        assert uuid == "1234567890abcdef"
        return (
            ProbeOutcome.MATCHED
            if credentials.device_id == "verified-id"
            else ProbeOutcome.REJECTED
        )

    with (
        patch.object(flow, "_async_scan_device", return_value=discovery),
        patch(
            "custom_components.tuya_ble.config_flow.async_setup_registry",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.tuya_ble.config_flow.get_mapped_dp_ids",
            return_value=frozenset({1}),
        ),
        patch(
            "custom_components.tuya_ble.config_flow.async_probe_authenticated_status",
            new_callable=AsyncMock,
            side_effect=probe,
        ),
        caplog.at_level(logging.WARNING),
    ):
        progress = await flow.async_step_device({"address": discovery.address})
        assert progress["type"] == FlowResultType.SHOW_PROGRESS
        assert flow._probe_task is not None  # pylint: disable=protected-access
        await flow._probe_task  # pylint: disable=protected-access
        result = await flow.async_step_probe_finish()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE_ID] == "verified-id"
    assert probed == ["a" * 22, "verified-id", "unrelated-id", "unrelated-id"]
    assert "Multiple Tuya cloud devices match UUID 1234567890abcdef" in caplog.text
    assert shared_key not in caplog.text


class _Opaque:
    """A non-JSON value of a type the SDK might attach to a device."""


def test_capture_cloud_fields_names_every_field_but_withholds_values() -> None:
    """Every raw field is listed; only allowlisted scalars keep their value."""
    device = make_device(
        sec_key="fedcba9876543210",
        online=True,
        pv="2.1",
        product_model=["not", "scalar"],
        lat=12.5,
        sub=None,
        is_shared=False,
        opaque=_Opaque(),
        local_key="0123456789abcdef",
    )
    fields = capture_cloud_fields(device)

    assert list(fields) == sorted(vars(device))
    assert fields["online"] is True
    assert fields["pv"] == "2.1"
    assert fields["sub"] is None
    assert fields["product_model"] == "<redacted list, 2 items>"
    assert fields["sec_key"] == "<redacted str, 16 chars>"
    assert fields["local_key"] == "<redacted str, 16 chars>"
    assert fields["lat"] == "<redacted number>"
    assert fields["is_shared"] == "<redacted bool>"
    assert fields["opaque"] == "<redacted _Opaque>"
    assert fields["function"] == "<redacted dict, 1 items>"
    assert "fedcba9876543210" not in repr(fields)
    assert "0123456789abcdef" not in repr(fields)


def test_capture_cloud_fields_describes_unlisted_none() -> None:
    """A field the cloud sends as null is named without exposing a value."""
    assert capture_cloud_fields(make_device(owner_id=None))["owner_id"] == (
        "<redacted none>"
    )


def test_capture_cloud_info_includes_field_map() -> None:
    """The stored snapshot carries the redacted field map."""
    info = capture_cloud_info(make_device(sec_key="fedcba9876543210"))
    assert info["fields"]["sec_key"] == "<redacted str, 16 chars>"
    assert filter_cloud_info(info)["fields"] == info["fields"]


def test_filter_cloud_info_rechecks_stored_field_map() -> None:
    """Stored field maps cannot smuggle values past the allowlist on export."""
    snapshot = {
        "fields": {
            "pv": "2.1",
            "local_key": "0123456789abcdef",
            "sec_key": "<redacted str, 16 chars>",
            "status": "<redacted dict, 9 items>",
            "uid": "<redacted str, 16 chars> plus a value",
            "online": {"nested": True},
        }
    }
    assert filter_cloud_info(snapshot)["fields"] == {
        "pv": "2.1",
        "local_key": "<redacted>",
        "sec_key": "<redacted str, 16 chars>",
        "status": "<redacted dict, 9 items>",
        "uid": "<redacted>",
        "online": "<redacted>",
    }


def test_filter_cloud_info_drops_malformed_field_map() -> None:
    """A field map that is not a mapping is not exported."""
    assert "fields" not in filter_cloud_info({"fields": ["sec_key"]})


# --- tuya_sharing log redaction (ble_unlock_check) -------------------------


def _check_record(message: str, *args: Any) -> logging.LogRecord:
    """Build a LogRecord the way the SDK's own logger would."""
    return logging.LogRecord(
        "tuya_sharing", logging.DEBUG, "customerapi.py", 1, message, args, None
    )


def test_redact_unlock_check_replaces_field_and_keeps_rest() -> None:
    """The check under its key is masked while the rest of the record stays."""
    check = MEMBER1_CHECK
    message = (
        "response ret = {'code': 0, 'success': True, "
        f"'result': {{'ble_unlock_check': '{check}', 'id': 'device123'}}}}"
    )
    redacted = _redact_unlock_check(message)
    assert _REDACTED_UNLOCK_CHECK in redacted
    assert check not in redacted
    assert "'code': 0" in redacted
    assert "'id': 'device123'" in redacted


def test_redact_unlock_check_masks_code_value_items_regardless_of_validity() -> None:
    """Status items carrying the check are masked even when the check is damaged."""
    damaged = "DAMAGEDTRAILER1234567890ABCD=="
    code_first = f"response ret = {{'code': 'ble_unlock_check', 'value': '{damaged}'}}"
    value_first = f"response ret = {{'value': '{damaged}', 'code': 'ble_unlock_check'}}"
    for message in (code_first, value_first):
        redacted = _redact_unlock_check(message)
        assert damaged not in redacted
        assert _REDACTED_UNLOCK_CHECK in redacted
        # The code marker itself survives so the item stays recognisable.
        assert "ble_unlock_check" in redacted


def test_redact_unlock_check_masks_only_valid_bare_tokens() -> None:
    """A bare token is masked only when it decodes as a real unlock check."""
    assert _redact_unlock_check(f"payload {MEMBER1_CHECK} end") == (
        f"payload {_REDACTED_UNLOCK_CHECK} end"
    )
    # Too short to be a check, and a plausible-but-invalid base64 blob.
    assert _redact_unlock_check("token abcdefghij") == "token abcdefghij"
    invalid = "A" * 24
    assert _redact_unlock_check(invalid) == invalid


def test_unlock_check_filter_redacts_record_in_place() -> None:
    """The record keeps its level and logger but carries the masked message."""
    record = _check_record(
        "response ret = %s", f"{{'ble_unlock_check': '{MEMBER1_CHECK}'}}"
    )
    filter_ = _UnlockCheckRedactionFilter()
    assert filter_.filter(record) is True
    assert record.levelno == logging.DEBUG
    assert record.name == "tuya_sharing"
    assert MEMBER1_CHECK not in record.getMessage()
    assert _REDACTED_UNLOCK_CHECK in record.getMessage()
    # Args are folded into the message so no handler can re-expand them.
    assert record.args == ()


def test_unlock_check_filter_keeps_clean_records_untouched() -> None:
    """A record without a check is returned untouched, args included."""
    record = _check_record("found %d devices", 3)
    assert _UnlockCheckRedactionFilter().filter(record) is True
    assert record.msg == "found %d devices"
    assert record.args == (3,)
    assert record.getMessage() == "found 3 devices"


def test_unlock_check_filter_never_drops_records_that_cannot_format() -> None:
    """A record no handler could format is still passed through."""
    record = _check_record("%(missing)s")
    record.args = ({"other": 1},)
    assert _UnlockCheckRedactionFilter().filter(record) is True
    assert record.msg == "%(missing)s"


def test_install_unlock_check_redaction_is_idempotent() -> None:
    """Installing twice leaves exactly one filter on the shared SDK logger."""
    sdk_logger = logging.getLogger(TUYA_SHARING_LOGGER)
    original = list(sdk_logger.filters)
    try:
        sdk_logger.filters.clear()
        install_unlock_check_redaction()
        install_unlock_check_redaction()
        assert (
            sum(
                isinstance(item, _UnlockCheckRedactionFilter)
                for item in sdk_logger.filters
            )
            == 1
        )
    finally:
        sdk_logger.filters[:] = original


def test_tuya_sharing_debug_output_is_redacted_for_every_handler() -> None:
    """The SDK's own handler sees the masked message, not the raw check."""
    sdk_logger = logging.getLogger(TUYA_SHARING_LOGGER)
    captured: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            """Record the formatted output of this handler."""
            captured.append(self.format(record))

    handler = _Capture()
    handler.setFormatter(logging.Formatter("%(message)s"))
    sdk_logger.addHandler(handler)
    sdk_logger.setLevel(logging.DEBUG)
    original_filters = list(sdk_logger.filters)
    try:
        sdk_logger.debug("response ret = %s", {"ble_unlock_check": MEMBER1_CHECK})
    finally:
        sdk_logger.removeHandler(handler)
        sdk_logger.filters[:] = original_filters
    assert len(captured) == 1
    assert MEMBER1_CHECK not in captured[0]
    assert _REDACTED_UNLOCK_CHECK in captured[0]


def test_tuya_sharing_debug_output_masks_account_keys() -> None:
    """The SDK's decrypted response log cannot expose account-wide BLE keys."""
    sdk_logger = logging.getLogger(TUYA_SHARING_LOGGER)
    captured: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            """Record the formatted output of this handler."""
            captured.append(self.format(record))

    handler = _Capture()
    handler.setFormatter(logging.Formatter("%(message)s"))
    sdk_logger.addHandler(handler)
    sdk_logger.setLevel(logging.DEBUG)
    try:
        sdk_logger.debug(
            "response ret = %s",
            {
                "result": {
                    "devices": [
                        {
                            "localKey": _ACCOUNT_KEY,
                            "secKey": _ACCOUNT_SECRET,
                        }
                    ]
                }
            },
        )
    finally:
        sdk_logger.removeHandler(handler)
    assert len(captured) == 1
    assert _ACCOUNT_KEY not in captured[0]
    assert _ACCOUNT_SECRET not in captured[0]
    assert captured[0].count("<redacted>") == 2


_ACCOUNT_UUID = "1234567890abcdef"
_ACCOUNT_PRODUCT = "hquo4gah"
_ACCOUNT_CATEGORY = "swtz"
_ACCOUNT_KEY = "0123456789abcdef"
_ACCOUNT_SECRET = "account-wide-secret-value"
_NO_REPOSITORY = object()


def _account_record(
    device_id: str = "new-device-id", **overrides: Any
) -> dict[str, Any]:
    """Build a raw account-wide device record with realistic field names."""
    record: dict[str, Any] = {
        "id": device_id,
        "uuid": _ACCOUNT_UUID,
        "localKey": _ACCOUNT_KEY,
        "category": _ACCOUNT_CATEGORY,
        "productId": _ACCOUNT_PRODUCT,
        "name": "Grill",
        "productName": "GRILLMEISTER",
        "status": [
            {"code": "battery_percentage", "value": 90},
            {"code": "ble_unlock_check", "value": MEMBER1_CHECK},
            {"code": 7, "value": "ignored"},
            "malformed",
        ],
    }
    record.update(overrides)
    return record


def _account_response(records: list[Any], **extra: Any) -> dict[str, Any]:
    """Wrap records in the account-wide response shape used by the tests."""
    return {"success": True, "result": {"devices": records, **extra}}


def _account_repository() -> Any:
    """Build the SDK device repository methods the enrichment path uses."""

    def specifications(device: Any) -> None:
        device.function = {
            "c": SimpleNamespace(code="c", type="Boolean"),
            "s": SimpleNamespace(code="s", type="Integer"),
        }

    def strategy(device: Any) -> None:
        device.local_strategy = {
            1: {
                "status_code": "c",
                "config_item": {"valueType": "Boolean", "valueDesc": "{}"},
            },
            2: {
                "status_code": "s",
                "config_item": {"valueType": "Integer", "valueDesc": "{}"},
            },
        }

    def report_types(device: Any) -> None:
        device.status_range = {
            "s": SimpleNamespace(
                code="s", type="Integer", values="v", report_type="minux"
            )
        }

    return SimpleNamespace(
        update_device_specification=specifications,
        update_device_strategy_info=strategy,
        update_device_report_type=report_types,
    )


def _account_manager(
    pages: list[Any],
    *,
    devices: list[Any] | None = None,
    repository: Any = _NO_REPOSITORY,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """Build a cloud manager with a fake authenticated account API."""
    hass = FakeHass()
    manager = HASSTuyaBLEDeviceManager(cast(Any, hass), {})
    calls: list[tuple[str, dict[str, Any]]] = []
    # Model the documented cursor contract: each page but the last supplies
    # the row key the next request must carry.
    for index, page in enumerate(pages):
        if (
            index + 1 < len(pages)
            and isinstance(page, dict)
            and isinstance(page.get("result"), dict)
        ):
            page["result"].setdefault("lastRowKey", str(index + 2))

    def get(path: str, params: dict[str, Any] | None = None) -> Any:
        calls.append((path, dict(params or {})))
        cursor = (params or {}).get("last_row_key")
        number = int(cursor) if cursor else 1
        return pages[min(number, len(pages)) - 1] if pages else None

    manager._manager = SimpleNamespace(  # pylint: disable=protected-access
        device_map={device.id: device for device in devices or []},
        update_device_cache=lambda: None,
        customer_api=SimpleNamespace(get=get),
        device_repository=(
            _account_repository() if repository is _NO_REPOSITORY else repository
        ),
    )
    return manager, calls


def test_account_status_variants() -> None:
    """Only typed status entries become credential status values."""
    assert _account_status({"a": 1}) == {"a": 1}
    assert _account_status([
        {"code": "a", "value": 1},
        {"code": 7, "value": 2},
        "malformed",
    ]) == {"a": 1}
    assert _account_status(5) == {}


@pytest.mark.parametrize(
    ("response", "page_size", "expected"),
    [
        (
            {
                "success": True,
                "result": [{"id": "one"}],
                "hasMore": True,
                "lastRowKey": "2",
            },
            1,
            ([{"id": "one"}], True, "2"),
        ),
        (
            {"success": True, "result": [{"id": "one"}], "hasMore": "false"},
            1,
            ([{"id": "one"}], False, None),
        ),
        (
            {"success": True, "result": [{"id": "one"}], "total": 3, "lastRowKey": "2"},
            1,
            ([{"id": "one"}], True, "2"),
        ),
        (
            {"success": True, "result": [{"id": "one"}], "total": 1},
            1,
            ([{"id": "one"}], False, None),
        ),
        (
            {
                "success": True,
                "result": {"devices": [{"id": "one"}], "total": 2, "lastRowKey": "2"},
            },
            1,
            ([{"id": "one"}], True, "2"),
        ),
        (
            {
                "success": True,
                "result": {"devices": [{"id": "one"}], "total": 3, "lastRowKey": "2"},
            },
            1,
            ([{"id": "one"}], True, "2"),
        ),
        (
            {"success": True, "result": {"devices": [{"id": "one"}], "total": 1}},
            1,
            ([{"id": "one"}], False, None),
        ),
        (
            {"success": True, "result": [{"id": "one"}]},
            2,
            ([{"id": "one"}], False, None),
        ),
        ({"success": True, "result": []}, 1, ([], False, None)),
    ],
)
def test_account_page_reads_explicit_pagination(
    response: Any, page_size: int, expected: Any
) -> None:
    """Explicit flags and totals take precedence over page-size heuristics."""
    assert _account_page(response, 1, page_size) == expected


@pytest.mark.parametrize(
    "response",
    [
        None,
        {"success": False, "result": [_account_record()]},
        {"success": True, "result": "not-a-list"},
        {"success": True, "result": {"other": []}},
        {"success": True, "result": {"devices": "not-a-list"}},
        {"success": True, "result": [{"id": "one"}], "hasMore": True},
        {
            "success": True,
            "result": {"devices": [], "hasMore": True, "lastRowKey": "2"},
        },
        {
            "success": True,
            "result": {
                "devices": [{"id": "one"}],
                "total": 2,
                "hasMore": False,
                "lastRowKey": "2",
            },
        },
    ],
)
def test_account_page_refuses_unrecognised_or_incomplete_shapes(
    response: Any,
) -> None:
    """An unverifiable or incomplete response can never yield a candidate."""
    assert _account_page(response, 1, 100) is None


async def test_account_wide_lookup_follows_total_across_partial_pages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A small first page with a larger total is not treated as complete."""
    manager, calls = _account_manager([
        _account_response([_account_record("first-id")], total=2),
        _account_response([_account_record("second-id")], total=2),
    ])
    with (
        patch("custom_components.tuya_ble.cloud._LOGGER.warning") as warning,
        caplog.at_level(logging.DEBUG),
    ):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert calls == [
        (cloud_module._ACCOUNT_DEVICES_PATH, {"size": 100}),
        (cloud_module._ACCOUNT_DEVICES_PATH, {"size": 100, "last_row_key": "2"}),
    ]
    assert any(
        call.args == ("Multiple Tuya cloud devices match UUID %s", _ACCOUNT_UUID)
        for call in warning.call_args_list
    )


def test_account_customer_device_requires_complete_fields() -> None:
    """Missing IDs or implausible keys refuse rather than fabricate metadata."""
    assert _account_customer_device({"id": "only-id"}) is None
    assert _account_customer_device(_account_record(localKey="short")) is None
    alternate = _account_record(local_key=_ACCOUNT_KEY)
    alternate.pop("id")
    alternate["deviceId"] = "alternate-id"
    device = _account_customer_device(alternate)
    assert device is not None
    assert device.id == "alternate-id"
    assert device.local_key == _ACCOUNT_KEY
    assert device.status == {
        "battery_percentage": 90,
        "ble_unlock_check": MEMBER1_CHECK,
    }


async def test_account_wide_lookup_uses_second_page_and_enriches(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A re-paired device outside the SDK map is found on a later page."""
    other = _account_record("other-id", uuid="other-uuid", productId="other-product")
    match = _account_record(
        deviceId="new-device-id",
        local_key=_ACCOUNT_KEY,
        product_id=_ACCOUNT_PRODUCT,
        product_name="GRILLMEISTER",
        secKey=_ACCOUNT_SECRET,
    )
    manager, calls = _account_manager([
        _account_response([other], hasMore=True),
        _account_response([match], hasMore=False),
    ])

    with caplog.at_level(logging.DEBUG):
        credentials = await manager.get_device_credentials_by_uuid(
            _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
        )

    assert credentials is not None
    assert credentials.device_id == "new-device-id"
    assert credentials.local_key == _ACCOUNT_KEY
    assert credentials.category == _ACCOUNT_CATEGORY
    assert credentials.product_id == _ACCOUNT_PRODUCT
    assert credentials.functions == [
        {"code": "c", "dp_id": 1, "type": "Boolean", "values": "{}"},
        {"code": "s", "dp_id": 2, "type": "Integer", "values": "{}"},
    ]
    assert credentials.status_range == [
        {"code": "s", "dp_id": 2, "type": "Integer", "values": "{}"}
    ]
    assert credentials.local_schema is not None
    assert credentials.local_schema["status_range"] == [
        {"code": "s", "type": "Integer", "values": "v", "report_type": "minux"}
    ]
    assert credentials.sec_key == _ACCOUNT_SECRET
    assert credentials.ble_unlock_check == MEMBER1_CHECK
    assert calls == [
        (cloud_module._ACCOUNT_DEVICES_PATH, {"size": 100}),
        (cloud_module._ACCOUNT_DEVICES_PATH, {"size": 100, "last_row_key": "2"}),
    ]
    for secret in (_ACCOUNT_KEY, _ACCOUNT_SECRET, MEMBER1_CHECK):
        assert secret not in caplog.text
    assert cloud_module._ACCOUNT_DEVICES_PATH not in caplog.text


async def test_account_wide_lookup_refuses_ambiguity(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two distinct IDs with the same UUID are refused across pages."""
    manager, calls = _account_manager([
        _account_response([_account_record("first-id")], hasMore=True),
        _account_response([_account_record("second-id")], hasMore=False),
    ])

    with (
        patch("custom_components.tuya_ble.cloud._LOGGER.warning") as warning,
        caplog.at_level(logging.DEBUG),
    ):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )

    assert any(
        call.args == ("Multiple Tuya cloud devices match UUID %s", _ACCOUNT_UUID)
        for call in warning.call_args_list
    )
    assert len(calls) == 2
    assert _ACCOUNT_KEY not in caplog.text
    assert "first-id" not in caplog.text
    assert "second-id" not in caplog.text


@pytest.mark.parametrize(
    ("product_id", "category"),
    [
        ("other-product", _ACCOUNT_CATEGORY),
        (_ACCOUNT_PRODUCT, "other-category"),
    ],
)
async def test_account_wide_lookup_requires_product_agreement(
    product_id: str, category: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A UUID match with a disagreeing product or category is refused."""
    manager, calls = _account_manager([
        _account_response([_account_record(productId=product_id, category=category)])
    ])

    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )

    assert len(calls) == 1
    assert "Retrieved credentials" not in caplog.text


async def test_account_wide_lookup_by_uuid_without_product(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A bound device that hides its product ID is still found by exact UUID."""
    manager, calls = _account_manager([_account_response([_account_record()])])

    with caplog.at_level(logging.DEBUG):
        credentials = await manager.get_device_credentials_by_uuid(_ACCOUNT_UUID)

    assert credentials is not None
    assert credentials.device_id == "new-device-id"
    assert credentials.local_key == _ACCOUNT_KEY
    assert calls == [(cloud_module._ACCOUNT_DEVICES_PATH, {"size": 100})]
    assert (
        "No product ID advertised, matching account-wide device list by UUID"
        in caplog.text
    )
    assert (
        f"Account-wide device {_ACCOUNT_PRODUCT}/{_ACCOUNT_CATEGORY} matched UUID"
        in caplog.text
    )
    assert _ACCOUNT_KEY not in caplog.text


@pytest.mark.parametrize(
    ("product_id", "category"),
    [
        ("unknown-product", _ACCOUNT_CATEGORY),
        (_ACCOUNT_PRODUCT, "unknown-category"),
        (None, _ACCOUNT_CATEGORY),
        (_ACCOUNT_PRODUCT, None),
    ],
)
async def test_account_wide_lookup_by_uuid_requires_descriptor(
    product_id: str | None,
    category: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without a product hint only records naming a known descriptor qualify."""
    manager, calls = _account_manager([
        _account_response([_account_record(productId=product_id, category=category)])
    ])

    with caplog.at_level(logging.DEBUG):
        assert await manager.get_device_credentials_by_uuid(_ACCOUNT_UUID) is None

    assert len(calls) == 1
    assert "No product ID advertised" in caplog.text
    assert "Retrieved credentials" not in caplog.text
    # A completed scan with no qualifying record is a clean miss.
    assert manager.account_lookup_failed is False


async def test_account_wide_lookup_by_uuid_sets_up_registry_first() -> None:
    """UUID-only matching warms the registry cache off the event loop."""
    manager, calls = _account_manager([_account_response([_account_record()])])
    setup = AsyncMock()
    with patch.object(cloud_module, "async_setup_registry", setup):
        credentials = await manager.get_device_credentials_by_uuid(_ACCOUNT_UUID)

    assert credentials is not None
    setup.assert_awaited_once_with(manager._hass)  # pylint: disable=protected-access
    assert len(calls) == 1


async def test_account_wide_lookup_by_uuid_reports_registry_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed cold registry read is a failed lookup, not a clean miss."""
    manager, calls = _account_manager([_account_response([_account_record()])])
    setup = AsyncMock(side_effect=OSError(_ACCOUNT_SECRET))
    with (
        patch.object(cloud_module, "async_setup_registry", setup),
        caplog.at_level(logging.DEBUG),
    ):
        assert await manager.get_device_credentials_by_uuid(_ACCOUNT_UUID) is None

    setup.assert_awaited_once_with(manager._hass)  # pylint: disable=protected-access
    assert manager.account_lookup_failed is True
    assert not calls
    assert "Account-wide device lookup failed" in caplog.text
    assert _ACCOUNT_SECRET not in caplog.text


async def test_account_wide_lookup_with_product_ignores_other_descriptor(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An advertised product ID still governs matching, not the record's own."""
    manager, calls = _account_manager([
        _account_response([_account_record(productId="iv13iqhf")])
    ])

    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )

    assert len(calls) == 1
    assert "No product ID advertised" not in caplog.text


async def test_account_wide_lookup_by_uuid_reports_api_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed UUID-only account lookup is still reported to the config flow."""
    manager, _ = _account_manager([])

    def failing_get(path: str, params: dict[str, Any] | None = None) -> Any:
        raise ValueError(_ACCOUNT_SECRET)

    manager._manager.customer_api.get = failing_get  # pylint: disable=protected-access
    with caplog.at_level(logging.DEBUG):
        assert await manager.get_device_credentials_by_uuid(_ACCOUNT_UUID) is None

    assert manager.account_lookup_failed is True
    assert _ACCOUNT_SECRET not in caplog.text


async def test_account_wide_lookup_refuses_unverifiable_records(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed records and SDK failures fail closed without leaking text."""
    manager, _ = _account_manager([
        _account_response([_account_record(localKey="short")])
    ])
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert "Malformed account-wide device record" in caplog.text

    def failing_get(path: str, params: dict[str, Any] | None = None) -> Any:
        raise ValueError(_ACCOUNT_SECRET)

    manager, _ = _account_manager([])
    manager._manager.customer_api.get = failing_get  # pylint: disable=protected-access
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert manager.account_lookup_failed is True
    assert _ACCOUNT_SECRET not in caplog.text


async def test_account_wide_lookup_discards_earlier_match_on_incomplete_page(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A match from an earlier page is not returned after a broken later page."""
    manager, calls = _account_manager([
        _account_response([_account_record()], hasMore=True),
        {"success": False},
    ])
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert len(calls) == 2
    assert manager.account_lookup_failed is True
    assert "invalid or incomplete" in caplog.text


async def test_account_wide_lookup_enforces_page_and_record_caps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lookup never scans more than the bounded page set or record count."""
    manager, calls = _account_manager(
        [_account_response([_account_record("paged-id")], hasMore=True)] * 8
    )
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                "no-match", product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert len(calls) == cloud_module._ACCOUNT_MAX_PAGES
    assert manager.account_lookup_failed is True
    assert "page cap" in caplog.text
    caplog.clear()

    pages = [
        _account_response([_account_record("filler")], hasMore=True)
        for _ in range(cloud_module._ACCOUNT_MAX_PAGES - 1)
    ]
    pages.append(_account_response([], hasMore=False))
    manager, calls = _account_manager(pages)
    assert (
        await manager.get_device_credentials_by_uuid(
            "no-match", product_id=_ACCOUNT_PRODUCT
        )
        is None
    )
    assert len(calls) == cloud_module._ACCOUNT_MAX_PAGES
    assert manager.account_lookup_failed is False
    assert "page cap" not in caplog.text

    manager, calls = _account_manager([
        _account_response([_account_record(f"id-{index}") for index in range(3)])
    ])
    with (
        patch.object(cloud_module, "_ACCOUNT_MAX_RECORDS", 2),
        caplog.at_level(logging.DEBUG),
    ):
        assert (
            await manager.get_device_credentials_by_uuid(
                "no-match", product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert len(calls) == 1
    assert manager.account_lookup_failed is True
    assert "record cap" in caplog.text


async def test_account_wide_lookup_stops_at_deadline(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The monotonic deadline stops pagination before the timeout fires."""
    manager, calls = _account_manager(
        [_account_response([_account_record()], hasMore=True)] * 3
    )
    manager._hass = hass  # pylint: disable=protected-access
    clock = SimpleNamespace(monotonic=Mock(side_effect=[0.0, 20.0]))
    with (
        patch.object(cloud_module, "time", clock),
        caplog.at_level(logging.DEBUG),
    ):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert not calls
    assert manager.account_lookup_failed is True
    assert "deadline reached" in caplog.text


async def test_account_wide_lookup_times_out(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A slow account API cannot hold the config flow indefinitely."""
    manager, calls = _account_manager([_account_response([_account_record()])])
    manager._hass = hass  # pylint: disable=protected-access

    def slow_get(path: str, params: dict[str, Any] | None = None) -> Any:
        time.sleep(0.05)
        return _account_response([_account_record()])

    manager._manager.customer_api.get = slow_get  # pylint: disable=protected-access
    with (
        patch.object(cloud_module, "_ACCOUNT_LOOKUP_TIMEOUT", 0.01),
        caplog.at_level(logging.DEBUG),
    ):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert len(calls) == 0
    assert manager.account_lookup_failed is True
    assert "timed out" in caplog.text


@pytest.mark.parametrize(
    ("repository", "lookup_failed"),
    [
        (SimpleNamespace(update_device_specification=lambda device: None), True),
        (None, False),
    ],
)
async def test_account_wide_lookup_refuses_incomplete_enrichment(
    repository: Any, lookup_failed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Credentials are refused unless all enrichments succeed.

    A matched device whose enrichment fails is a failed lookup; a missing
    repository leaves the miss untouched, as an unavailable lookup does.
    """
    manager, _ = _account_manager(
        [_account_response([_account_record()])], repository=repository
    )
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert manager.account_lookup_failed is lookup_failed
    assert _ACCOUNT_KEY not in caplog.text


async def test_account_wide_lookup_refuses_empty_enriched_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Successful repository calls with empty maps still refuse credentials."""
    repository = SimpleNamespace(
        update_device_specification=lambda device: None,
        update_device_strategy_info=lambda device: None,
        update_device_report_type=lambda device: None,
    )
    manager, _ = _account_manager(
        [_account_response([_account_record()])], repository=repository
    )
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert "enrichment was incomplete" in caplog.text
    assert manager.account_lookup_failed is True


async def test_account_wide_lookup_hides_enrichment_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An SDK exception never reaches the logs verbatim."""

    def failing_enrichment(device: Any) -> None:
        raise RuntimeError(_ACCOUNT_SECRET)

    repository = _account_repository()
    repository.update_device_specification = failing_enrichment
    manager, _ = _account_manager(
        [_account_response([_account_record()])], repository=repository
    )
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert "enrichment failed" in caplog.text
    assert manager.account_lookup_failed is True
    assert _ACCOUNT_SECRET not in caplog.text


async def test_account_lookup_is_unavailable_or_unguided(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No API, no repository or no known product leaves the miss untouched."""
    manager, calls = _account_manager([], repository=None)
    manager._manager.customer_api = None  # pylint: disable=protected-access
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id=_ACCOUNT_PRODUCT
            )
            is None
        )
    assert not calls
    assert "unavailable" in caplog.text

    manager, calls = _account_manager([_account_response([_account_record()])])
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.get_device_credentials_by_uuid(
                _ACCOUNT_UUID, product_id="unknown-product"
            )
            is None
        )
    assert not calls
    assert "No descriptor category" in caplog.text

    manager, calls = _account_manager([
        _account_response([
            _account_record(productId="unknown-product", category="unknown-category")
        ])
    ])
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert await manager.get_device_credentials_by_uuid(_ACCOUNT_UUID) is None
    assert len(calls) == 1
    assert "No product ID advertised" in caplog.text
    assert "Retrieved credentials" not in caplog.text


async def test_home_scoped_matches_bypass_account_lookup() -> None:
    """The SDK cache still owns exact and ambiguous matches."""
    device = make_device()
    manager, calls = _account_manager([], devices=[device])
    assert await manager.get_cloud_device_by_uuid("uuid") is device
    assert (
        await manager.get_cloud_device_by_uuid("uuid", product_id=_ACCOUNT_PRODUCT)
        is device
    )
    assert not calls

    manager, calls = _account_manager(
        [],
        devices=[
            make_device(id="first-id", uuid="uuid"),
            make_device(id="second-id", uuid="uuid"),
        ],
    )
    with patch("custom_components.tuya_ble.cloud._LOGGER.warning") as warning:
        assert (
            await manager.get_cloud_device_by_uuid("uuid", product_id=_ACCOUNT_PRODUCT)
            is None
        )
    warning.assert_called_once_with("Multiple Tuya cloud devices match UUID %s", "uuid")
    assert not calls
