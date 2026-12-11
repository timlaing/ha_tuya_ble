"""Regression tests for the background QR login result poll."""

# pylint: disable=protected-access

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow, FlowResultType
import pytest

from custom_components.tuya_ble import config_flow_qr
from custom_components.tuya_ble.config_flow import TuyaBLEConfigFlow
from custom_components.tuya_ble.config_flow_options import TuyaBLEOptionsFlow
from custom_components.tuya_ble.const import CONF_USER_CODE
from tests.test_config_flow import _finish_qr_scan, build_flow, build_options_flow

pytestmark = pytest.mark.filterwarnings("ignore::RuntimeWarning")


async def _gated_login(
    gate: asyncio.Event, info: dict[str, Any], result: bool = True
) -> Any:
    """Hold an SDK reply until the test releases the gate."""
    await gate.wait()
    return result, info


async def test_qr_submit_shows_progress_without_waiting_for_login_result(
    hass: HomeAssistant,
) -> None:
    """Form submission returns before the SDK poll completes."""
    flow = build_flow(hass)
    gate = asyncio.Event()
    with patch.object(
        flow.hass,
        "async_add_executor_job",
        side_effect=lambda *_args: _gated_login(gate, {}),
    ):
        result = await flow.async_step_qr({})
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        assert result["step_id"] == "scan"
        assert result["progress_action"] == "wait_qr_scan"
        assert result["progress_task"] is flow._qr_task
        assert flow._qr_task is not None
        assert not flow._qr_task.done()
        gate.set()
        await flow._qr_task
    assert (await flow.async_step_scan())["type"] == FlowResultType.SHOW_PROGRESS_DONE


async def test_timeout_keeps_the_issued_qr_code(hass: HomeAssistant) -> None:
    """A bounded timeout is a pending scan, not a reason to reissue the token."""
    flow = build_flow(hass)
    flow._qr_login_control.qr_calls.clear()

    async def slow_login(*_args: Any) -> tuple[bool, dict[str, Any]]:
        await asyncio.sleep(0.05)
        return True, {"uid": "ignored"}

    with (
        patch.object(config_flow_qr, "_QR_SCAN_TIMEOUT", 0.001),
        patch.object(flow.hass, "async_add_executor_job", side_effect=slow_login),
    ):
        await flow.async_step_scan({})
        result = await _finish_qr_scan(flow)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "qr"
    assert result["errors"]["base"] == "qr_scan_pending"
    assert flow._qr_code == "token123"
    assert flow._qr_user_code == "user1"
    assert not flow._qr_login_control.qr_calls


async def test_unfinished_sdk_reply_is_not_a_failure(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A neutral rejection means the user has not scanned yet."""
    flow = build_flow(hass)
    with (
        patch.object(
            flow._qr_login_control,
            "login_result",
            return_value=(False, {"msg": "not scanned", "code": 3}),
        ),
        caplog.at_level(logging.DEBUG),
    ):
        await flow.async_step_scan({})
        result = await _finish_qr_scan(flow)
    assert result["errors"]["base"] == "qr_scan_pending"
    assert flow._qr_code == "token123"
    assert "token123" not in caplog.text
    assert "user1" not in caplog.text


async def test_explicit_rejection_shows_login_error(hass: HomeAssistant) -> None:
    """Only a real failure surfaces the SDK message, with the same QR token."""
    flow = build_flow(hass)
    with patch.object(
        flow._qr_login_control,
        "login_result",
        return_value=(False, {"msg": "expired", "code": 4}),
    ):
        await flow.async_step_scan({})
        result = await _finish_qr_scan(flow)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "login_error"
    assert result["description_placeholders"]["msg"] == "expired"
    assert flow._qr_code == "token123"


async def test_incomplete_success_never_advances(hass: HomeAssistant) -> None:
    """A successful flag without verified login fields cannot create an entry."""
    flow = build_flow(hass)
    with patch.object(
        flow._qr_login_control,
        "login_result",
        return_value=(True, {"uid": "incomplete"}),
    ):
        await flow.async_step_scan({})
        result = await _finish_qr_scan(flow)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "login_error"
    assert not flow._data


async def test_task_exception_is_not_logged(hass: HomeAssistant) -> None:
    """An unexpected task error becomes a generic failure, without its text."""

    async def broken() -> Any:
        raise RuntimeError("private-token-123")

    flow = build_flow(hass)
    flow._qr_task = hass.async_create_task(broken())
    with pytest.raises(RuntimeError):
        await flow._qr_task
    result = await flow.async_step_scan_finish()
    assert result["errors"]["base"] == "login_error"  # type: ignore[index]


async def test_sdk_exception_becomes_a_generic_failure(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """SDK errors never reach logs, because they can carry credentials."""

    async def broken_login(*_args: Any) -> Any:
        raise RuntimeError("private-user-code-1")

    flow = build_flow(hass)
    with (
        patch.object(flow.hass, "async_add_executor_job", side_effect=broken_login),
        caplog.at_level(logging.DEBUG),
    ):
        await flow.async_step_scan({})
        result = await _finish_qr_scan(flow)
    assert result["errors"]["base"] == "login_error"
    assert "QR login result request failed" in caplog.text
    assert "private-user-code-1" not in caplog.text


async def test_missing_token_aborts_scan(hass: HomeAssistant) -> None:
    """A scan cannot start without a QR token from the login step."""
    flow = build_flow(hass)
    flow._qr_code = ""
    result = await flow.async_step_scan({})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unknown"


async def test_finish_without_a_task_aborts(hass: HomeAssistant) -> None:
    """A progress completion without a scan is an unknown flow state."""
    flow = build_flow(hass)
    result = await flow.async_step_scan_finish({})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unknown"


async def test_cancelled_task_keeps_the_qr_code(hass: HomeAssistant) -> None:
    """An externally cancelled progress task is still a retryable scan."""

    async def pending() -> Any:
        await asyncio.Event().wait()

    flow = build_flow(hass)
    flow._qr_task = hass.async_create_task(pending())
    flow._qr_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flow._qr_task
    result = await flow.async_step_scan_finish()
    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "qr_scan_pending"  # type: ignore[index]
    assert flow._qr_code == "token123"


async def test_removed_config_flow_cancels_the_scan(hass: HomeAssistant) -> None:
    """Closing the form cancels the QR task and later finish attempts abort."""
    flow = build_flow(hass)
    gate = asyncio.Event()
    with patch.object(
        flow.hass,
        "async_add_executor_job",
        side_effect=lambda *_args: _gated_login(gate, {}),
    ):
        assert (await flow.async_step_scan({}))["type"] == FlowResultType.SHOW_PROGRESS
        task = flow._qr_task
        assert task is not None
        flow.async_remove()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert flow._qr_task is None
    with pytest.raises(AbortFlow):
        await flow.async_step_scan_finish()
    gate.set()


async def test_removed_options_flow_cancels_the_scan(
    hass: HomeAssistant,
) -> None:
    """The shared mixin is cancellable from the options flow too."""
    flow, _ = build_options_flow(hass)
    gate = asyncio.Event()
    with patch.object(
        flow.hass,
        "async_add_executor_job",
        side_effect=lambda *_args: _gated_login(gate, {}),
    ):
        assert (await flow.async_step_qr({}))["type"] == FlowResultType.SHOW_PROGRESS
        task = flow._qr_task
        assert task is not None
        flow.async_remove()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    with pytest.raises(AbortFlow):
        await flow.async_step_scan()
    gate.set()


async def test_options_flow_keeps_user_code_across_progress(
    hass: HomeAssistant,
) -> None:
    """The options flow advances through the same progress steps on success."""
    flow, entry = build_options_flow(hass)
    result = await flow.async_step_qr({})
    assert result["type"] in (
        FlowResultType.SHOW_PROGRESS,
        FlowResultType.SHOW_PROGRESS_DONE,
    )
    result = await _finish_qr_scan(flow)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USER_CODE] == "user1"
    assert result["data"]["token_info"]["uid"] == "uid"
    assert entry.options.get(CONF_USER_CODE) == "user1"


def test_flow_types_share_the_qr_mixin() -> None:
    """Both public flow classes use the shared QR implementation."""
    assert issubclass(TuyaBLEConfigFlow, config_flow_qr._QRCodeLoginMixin)
    assert issubclass(TuyaBLEOptionsFlow, config_flow_qr._QRCodeLoginMixin)


async def test_mixin_requires_subclass_hooks() -> None:
    """The shared mixin cannot persist credentials or show a form by itself."""
    mixin = config_flow_qr._QRCodeLoginMixin()
    with pytest.raises(NotImplementedError):
        mixin.async_show_form()
    with pytest.raises(NotImplementedError):
        mixin.async_abort(reason="unknown")
    with pytest.raises(NotImplementedError):
        mixin.async_show_progress(
            step_id="scan",
            progress_action="wait_qr_scan",
            progress_task=cast("asyncio.Task[Any]", None),
        )
    with pytest.raises(NotImplementedError):
        mixin.async_show_progress_done(next_step_id="scan_finish")
    with pytest.raises(NotImplementedError):
        await mixin._async_qr_login_store_and_advance({})
