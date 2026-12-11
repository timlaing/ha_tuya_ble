"""Login-time detection of stale Tuya cloud state on configured devices."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_ble.cloud_drift import (
    ISSUE_ID,
    async_check_cloud_drift,
    async_check_drift_after_login,
    drift_candidates,
)
from custom_components.tuya_ble.const import (
    CONF_CLOUD_UUID,
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_LOCAL_SCHEMA,
    CONF_SEC_KEY,
    CONF_TOKEN_INFO,
    CONF_UUID,
    DOMAIN,
)
from custom_components.tuya_ble.mobile_cloud import MobileResult
from tests.conftest import make_credentials
from tests.test_config_flow import (
    FakeManager as FlowFakeManager,
)
from tests.test_config_flow import (
    _finish_qr_scan,
    build_flow,
    build_options_flow,
)

CLOUD_STRATEGY = {1: {"status_code": "switch", "config_item": {"valueType": "Boolean"}}}
CLOUD_STATUS_RANGE = {
    "switch": SimpleNamespace(type="Boolean", values=None, report_type=None)
}
_DEFAULT_SCHEMA = object()
RECONFIGURE_CHECK = (
    "custom_components.tuya_ble.config_flow_reconfigure.async_check_drift_after_login"
)


def drift_data(drift: dict[str, list[str]]) -> dict[str, str | int | float | None]:
    """Build issue data in the per-entry format used by the repair."""
    return {"drift": json.dumps(drift, separators=(",", ":"))}


def stored_drift(issue: Any) -> dict[str, list[str]]:
    """Decode the drift field map from an issue entry."""
    assert issue.data is not None
    return cast(dict[str, list[str]], json.loads(issue.data["drift"]))


def seed_issue(hass: HomeAssistant, data: dict[str, str | int | float | None]) -> None:
    """Store an existing drift repair as login-time setup state."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_ID,
        data=data,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="cloud_credentials_drifted",
    )


SCHEMA = {
    "local_strategy": [{"dp_id": 1, **CLOUD_STRATEGY[1]}],
    "status_range": [
        {"code": "switch", "type": "Boolean", "values": None, "report_type": None}
    ],
}


def make_entry(
    hass: HomeAssistant,
    *,
    entry_id: str = "entry-1",
    uuid: str | None = "cloud-uuid",
    legacy_uuid: str | None = None,
    device_id: str | None = "device-1",
    local_key: str | None = "stored-local-secret",
    sec_key: str | None = "stored-sec-secret",
    schema: Any = _DEFAULT_SCHEMA,
    options: dict[str, Any] | None = None,
) -> MockConfigEntry:
    """Add a configured Tuya BLE entry with a known cloud identity."""
    data: dict[str, Any] = {}
    if uuid is not None:
        data[CONF_CLOUD_UUID] = uuid
    if legacy_uuid is not None:
        data[CONF_UUID] = legacy_uuid
    if device_id is not None:
        data[CONF_DEVICE_ID] = device_id
    if local_key is not None:
        data[CONF_LOCAL_KEY] = local_key
    if sec_key is not None:
        data[CONF_SEC_KEY] = sec_key
    if schema is _DEFAULT_SCHEMA:
        schema = SCHEMA
    if schema is not None:
        data[CONF_LOCAL_SCHEMA] = schema
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom blind",
        unique_id="AA:BB:CC:DD:EE:FF",
        data=data,
        options=options or {},
        entry_id=entry_id,
    )
    entry.add_to_hass(hass)
    return entry


def make_cloud_device(
    *,
    device_id: str = "device-1",
    local_key: str = "stored-local-secret",
    sec_key: str | None = "stored-sec-secret",
    local_strategy: Any = None,
    status_range: Any = None,
) -> Any:
    """Build a minimal cloud record with captured schema fields."""
    return SimpleNamespace(
        id=device_id,
        uuid="cloud-uuid",
        local_key=local_key,
        sec_key=sec_key,
        local_strategy=CLOUD_STRATEGY if local_strategy is None else local_strategy,
        status_range=CLOUD_STATUS_RANGE if status_range is None else status_range,
    )


class FakeManager:
    """Cloud lookup fake with no network or encoded credentials."""

    def __init__(self, devices: dict[str, Any] | None = None) -> None:
        self.devices = devices or {}
        self.lookups: list[str] = []
        self.initialized = False

    async def initialize(self) -> None:
        """Record that the login refreshed the cloud device list."""
        self.initialized = True

    async def get_cloud_device_by_uuid(self, uuid: str) -> Any:
        """Return the matching fake cloud record."""
        self.lookups.append(uuid)
        return self.devices.get(uuid)


def test_drift_candidates_require_cloud_identity(hass: HomeAssistant) -> None:
    """Only entries that can be matched back to the cloud are compared."""
    expected = make_entry(hass)
    make_entry(hass, entry_id="no-uuid", uuid=None)
    make_entry(hass, entry_id="no-device-id", device_id=None)
    assert drift_candidates(hass) == [expected]


async def test_no_candidates_skips_cloud_lookup(hass: HomeAssistant) -> None:
    """A fresh install performs no lookup and prunes drift for removed entries."""
    manager = MagicMock()
    manager.get_cloud_device_by_uuid = AsyncMock()
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_ID,
        data=drift_data({"removed-entry": ["local_key"]}),
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="cloud_credentials_drifted",
    )
    await async_check_cloud_drift(hass, cast(Any, manager))
    manager.get_cloud_device_by_uuid.assert_not_called()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_manager_without_lookup_is_ignored(hass: HomeAssistant) -> None:
    """Incomplete manager fakes and older wrappers cannot cause a login failure."""
    make_entry(hass)
    await async_check_cloud_drift(hass, cast(Any, object()))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_matching_cloud_state_clears_issue(hass: HomeAssistant) -> None:
    """A later clean login removes a repair left by an earlier drift."""
    entry = make_entry(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_ID,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="cloud_credentials_drifted",
    )
    manager = FakeManager({entry.data[CONF_CLOUD_UUID]: make_cloud_device()})
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_drift_creates_fixable_repair_without_secrets(
    hass: HomeAssistant,
) -> None:
    """Changed identity, keys and schema create one repair with safe data."""
    entry = make_entry(hass)
    device = make_cloud_device(
        device_id="different-device",
        local_key="new-local-secret",
        sec_key="new-sec-secret",
        local_strategy=[],
    )
    manager = FakeManager({entry.data[CONF_CLOUD_UUID]: device})
    await async_check_cloud_drift(hass, cast(Any, manager))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.is_fixable is True
    assert issue.translation_key == "cloud_credentials_drifted"
    assert issue.translation_placeholders == {"count": "1"}
    assert issue.data == drift_data({
        entry.entry_id: ["device_id", "local_key", "sec_key", "schema"]
    })
    assert stored_drift(issue) == {
        entry.entry_id: ["device_id", "local_key", "sec_key", "schema"]
    }
    assert manager.lookups == ["cloud-uuid"]
    for secret in ("stored-local-secret", "stored-sec-secret", "new-local-secret"):
        assert secret not in str(issue.data)


async def test_missing_cloud_device_is_not_drift(hass: HomeAssistant) -> None:
    """A device absent from the refreshed list does not raise a repair."""
    make_entry(hass)
    await async_check_cloud_drift(hass, cast(Any, FakeManager({})))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_unmatched_entry_keeps_prior_drift(hass: HomeAssistant) -> None:
    """A different account cannot clear drift it cannot see."""
    entry = make_entry(hass)
    make_entry(hass, entry_id="entry-2", uuid="other-uuid")
    seed_issue(
        hass,
        drift_data({
            entry.entry_id: ["local_key"],
            "entry-2": ["device_id"],
        }),
    )
    manager = FakeManager({entry.data[CONF_CLOUD_UUID]: make_cloud_device()})
    await async_check_cloud_drift(hass, cast(Any, manager))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert stored_drift(issue) == {"entry-2": ["device_id"]}
    assert issue.translation_placeholders == {"count": "1"}


async def test_all_unmatched_preserve_prior_drift(hass: HomeAssistant) -> None:
    """An account with none of the drifted devices leaves the repair intact."""
    make_entry(hass)
    seed_issue(hass, drift_data({"entry-1": ["device_id"]}))
    await async_check_cloud_drift(hass, cast(Any, FakeManager({})))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert stored_drift(issue) == {"entry-1": ["device_id"]}


async def test_legacy_issue_data_is_carried_forward(hass: HomeAssistant) -> None:
    """Issues written with one shared field list still survive an unmatched login."""
    make_entry(hass)
    seed_issue(
        hass,
        {
            "entry_ids": "entry-1",
            "fields": "local_key,schema,not-a-field",
        },
    )
    await async_check_cloud_drift(hass, cast(Any, FakeManager({})))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert stored_drift(issue) == {"entry-1": ["local_key", "schema"]}


async def test_malformed_drift_data_is_dropped(hass: HomeAssistant) -> None:
    """Corrupt issue data cannot keep a stale warning alive."""
    entry = make_entry(hass)
    seed_issue(hass, {"drift": "{not-json"})
    manager = FakeManager({entry.data[CONF_CLOUD_UUID]: make_cloud_device()})
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None

    seed_issue(hass, {"drift": json.dumps({"entry-1": "local_key"})})
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_unknown_fields_are_discarded(hass: HomeAssistant) -> None:
    """A field name outside the known set cannot keep a warning alive."""
    first = make_entry(hass, entry_id="entry-1")
    second = make_entry(
        hass, entry_id="entry-2", uuid="other-uuid", device_id="device-2"
    )
    seed_issue(
        hass,
        {
            "drift": json.dumps({
                first.entry_id: ["not-a-field"],
                second.entry_id: ["local_key"],
            })
        },
    )
    manager = FakeManager({
        first.data[CONF_CLOUD_UUID]: make_cloud_device(),
        second.data[CONF_CLOUD_UUID]: make_cloud_device(device_id="device-2"),
    })
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_removed_entry_drift_is_pruned(hass: HomeAssistant) -> None:
    """Drift for an entry that no longer exists is not carried forward."""
    entry = make_entry(hass)
    seed_issue(
        hass,
        drift_data({
            "gone-entry": ["local_key"],
            entry.entry_id: ["local_key"],
        }),
    )
    manager = FakeManager({entry.data[CONF_CLOUD_UUID]: make_cloud_device()})
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_unreadable_stored_schema_is_not_drift(hass: HomeAssistant) -> None:
    """Malformed stored schema metadata is left alone rather than compared."""
    make_entry(hass, schema="not-a-schema")
    manager = FakeManager({"cloud-uuid": make_cloud_device()})
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_cloud_lookup_failure_is_suppressed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """SDK failures never reach a login flow or the log with their content."""
    make_entry(hass)
    lookup = AsyncMock(side_effect=RuntimeError("token=private-credential"))
    manager = MagicMock()
    manager.get_cloud_device_by_uuid = lookup
    with caplog.at_level(logging.DEBUG):
        await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None
    assert "private-credential" not in caplog.text


async def test_secret_absence_is_not_drift(hass: HomeAssistant) -> None:
    """An entry without a stored security key is not compared against cloud."""
    make_entry(hass, sec_key=None)
    manager = FakeManager({"cloud-uuid": make_cloud_device(sec_key="cloud-key")})
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_missing_cloud_sec_key_is_not_drift(hass: HomeAssistant) -> None:
    """A cloud record with no Security V2 key leaves the stored key untouched."""
    make_entry(hass)
    device = make_cloud_device(sec_key=None)
    device.secKey = None
    manager = FakeManager({"cloud-uuid": device})
    await async_check_cloud_drift(hass, cast(Any, manager))
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_alternate_cloud_sec_key_field(hass: HomeAssistant) -> None:
    """Some cloud records name the Security V2 key with camel case."""
    make_entry(hass)
    device = make_cloud_device()
    del device.sec_key
    device.secKey = "rotated-sec-key"
    manager = FakeManager({"cloud-uuid": device})
    await async_check_cloud_drift(hass, cast(Any, manager))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.data is not None
    assert stored_drift(issue) == {"entry-1": ["sec_key"]}


async def test_legacy_uuid_entry_is_checked(hass: HomeAssistant) -> None:
    """Entries predating the cloud UUID field are still compared."""
    make_entry(hass, uuid=None, legacy_uuid="cloud-uuid")
    manager = FakeManager({"cloud-uuid": make_cloud_device(device_id="new-id")})
    await async_check_cloud_drift(hass, cast(Any, manager))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.data is not None
    assert stored_drift(issue) == {"entry-1": ["device_id"]}


async def test_shared_uuid_is_looked_up_once(hass: HomeAssistant) -> None:
    """Several entries on one cloud identity share a single cloud lookup."""
    first = make_entry(hass, entry_id="entry-1")
    second = make_entry(hass, entry_id="entry-2")
    manager = FakeManager({
        first.data[CONF_CLOUD_UUID]: make_cloud_device(device_id="new-id")
    })
    await async_check_cloud_drift(hass, cast(Any, manager))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.data is not None
    assert stored_drift(issue) == {
        "entry-1": ["device_id"],
        "entry-2": ["device_id"],
    }
    assert issue.translation_placeholders == {"count": "2"}
    assert manager.lookups == ["cloud-uuid"]
    assert second.entry_id in stored_drift(issue)


async def test_removed_last_entry_clears_stored_drift(hass: HomeAssistant) -> None:
    """An issue for removed entries is pruned before the login check exits."""
    seed_issue(hass, drift_data({"entry-1": ["local_key"]}))
    await async_check_drift_after_login(hass, {CONF_TOKEN_INFO: {"t": "token-value"}})
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_login_check_requires_tokens(hass: HomeAssistant) -> None:
    """No manager is created without drift candidates or login tokens."""
    with patch(
        "custom_components.tuya_ble.cloud_drift.HASSTuyaBLEDeviceManager"
    ) as cls:
        await async_check_drift_after_login(hass, {CONF_TOKEN_INFO: {"t": "t"}})
        cls.assert_not_called()
        make_entry(hass)
        await async_check_drift_after_login(hass, {CONF_TOKEN_INFO: {}})
        await async_check_drift_after_login(hass, {CONF_TOKEN_INFO: "bad"})
        cls.assert_not_called()


async def test_login_check_refreshes_cloud_list(hass: HomeAssistant) -> None:
    """A completed QR login refreshes the list before comparing stored devices."""
    entry = make_entry(hass)
    manager = FakeManager({
        entry.data[CONF_CLOUD_UUID]: make_cloud_device(local_key="rotated")
    })
    login_data = {CONF_TOKEN_INFO: {"t": "token-value"}}
    with patch(
        "custom_components.tuya_ble.cloud_drift.HASSTuyaBLEDeviceManager",
        return_value=manager,
    ):
        await async_check_drift_after_login(hass, login_data)
    assert manager.initialized is True
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.data is not None
    assert stored_drift(issue) == {"entry-1": ["local_key"]}
    assert "rotated" not in str(issue.data)
    assert login_data == {CONF_TOKEN_INFO: {"t": "token-value"}}


async def test_login_refresh_failure_is_suppressed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed SDK refresh cannot break a login or expose its tokens."""
    make_entry(hass)
    manager = MagicMock()
    manager.initialize = AsyncMock(side_effect=RuntimeError("access_token=private"))
    with (
        patch(
            "custom_components.tuya_ble.cloud_drift.HASSTuyaBLEDeviceManager",
            return_value=manager,
        ),
        caplog.at_level(logging.DEBUG),
    ):
        await async_check_drift_after_login(
            hass, {CONF_TOKEN_INFO: {"t": "token-value"}}
        )
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None
    assert "private" not in caplog.text
    manager.initialize.assert_awaited_once()


async def test_qr_login_checks_configured_devices(hass: HomeAssistant) -> None:
    """A newly initialized QR manager is handed to the drift check."""
    flow = build_flow(hass)
    flow.context = {}
    manager = FlowFakeManager(credentials=None)
    with (
        patch(
            "custom_components.tuya_ble.config_flow.HASSTuyaBLEDeviceManager",
            return_value=manager,
        ),
        patch(
            "custom_components.tuya_ble.config_flow.async_check_cloud_drift",
            new=AsyncMock(),
        ) as check,
        patch.object(flow, "_async_current_ids", return_value=set()),
        patch(
            "custom_components.tuya_ble.config_flow.async_discovered_service_info",
            return_value=[],
        ),
    ):
        result = await flow.async_step_scan({})
        assert result["type"] in (
            FlowResultType.SHOW_PROGRESS,
            FlowResultType.SHOW_PROGRESS_DONE,
        )
        result = await _finish_qr_scan(flow)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "no_unconfigured_devices"
    check.assert_awaited_once_with(hass, manager)


async def test_options_qr_login_checks_configured_devices(hass: HomeAssistant) -> None:
    """Re-authentication passes the newly stored cloud login to the check."""
    flow, _ = build_options_flow(hass)
    with patch(
        "custom_components.tuya_ble.config_flow_options.async_check_drift_after_login",
        new=AsyncMock(),
    ) as check:
        result = await flow.async_step_scan({})
        assert result["type"] in (
            FlowResultType.SHOW_PROGRESS,
            FlowResultType.SHOW_PROGRESS_DONE,
        )
        await _finish_qr_scan(flow)
    check.assert_awaited_once()
    assert check.await_args is not None
    assert check.await_args.args[1][CONF_TOKEN_INFO]["uid"] == "uid"


async def finish_mobile_login(hass: HomeAssistant, flow: Any) -> None:
    """Deliver a completed app-login result through the public finish step."""

    async def result() -> MobileResult:
        return MobileResult(credentials=make_credentials())

    flow._mobile_task = hass.async_create_task(result())  # pylint: disable=protected-access
    await flow._mobile_task  # pylint: disable=protected-access
    await flow.async_step_mobile_finish()
    if flow._probe_task is not None:  # pylint: disable=protected-access
        await flow._probe_task  # pylint: disable=protected-access


async def test_app_login_with_qr_manager_checks_configured_devices(
    hass: HomeAssistant,
) -> None:
    """A mobile login following QR authorization uses the refreshed cloud list."""
    flow = build_flow(hass)
    manager = FlowFakeManager(credentials=None)
    flow._manager = cast(Any, manager)  # pylint: disable=protected-access
    flow._mobile_pending = cast(Any, (None, None, make_credentials(), ""))  # pylint: disable=protected-access
    with (
        patch(
            "custom_components.tuya_ble.config_flow_mobile.async_check_cloud_drift",
            new=AsyncMock(),
        ) as check,
        patch.object(
            flow,
            "_async_verify_v4",
            new=AsyncMock(return_value=(None, None, "")),
        ),
    ):
        await finish_mobile_login(hass, flow)
    check.assert_awaited_once_with(hass, manager)

    # An app-only login has no Tuya sharing manager, so no cloud list is available.
    flow._manager = None  # pylint: disable=protected-access
    with (
        patch(
            "custom_components.tuya_ble.config_flow_mobile.async_check_cloud_drift",
            new=AsyncMock(),
        ) as check,
        patch.object(
            flow,
            "_async_verify_v4",
            new=AsyncMock(return_value=(None, None, "")),
        ),
    ):
        await finish_mobile_login(hass, flow)
    check.assert_not_awaited()


async def test_reconfigure_checks_configured_devices(hass: HomeAssistant) -> None:
    """Opening Reconfigure also checks the stored Tuya login for drift."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Blind",
        unique_id="AA:BB:CC:DD:EE:FF",
        data={CONF_DEVICE_ID: "device-1"},
        options={CONF_TOKEN_INFO: {"t": "t"}},
        entry_id="reconfigure-entry",
    )
    entry.add_to_hass(hass)
    flow = build_flow(hass)
    flow.context = {"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    with (
        patch(RECONFIGURE_CHECK, new=AsyncMock()) as check,
        patch.object(flow, "_async_scan_device", return_value=None),
    ):
        result = await flow.async_step_reconfigure()
    assert result["type"] == FlowResultType.FORM
    check.assert_awaited_once_with(hass, entry.options)
