"""Shared QR login steps for configuration and options flows."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import selector
import probatio
from tuya_sharing import LoginControl

from .const import (
    TUYA_CLIENT_ID,
    TUYA_RESPONSE_CODE,
    TUYA_RESPONSE_MSG,
    TUYA_RESPONSE_QR_CODE,
    TUYA_RESPONSE_RESULT,
    TUYA_RESPONSE_SUCCESS,
    TUYA_SCHEMA,
)

UNKNOWN_ERROR = "Unknown error"
# The SDK's login_result request defaults to a 60s timeout, longer than the
# config-flow frontend allows for a single form submission. Poll in the
# background and let the progress step finish on a much shorter deadline.
_QR_SCAN_TIMEOUT = 10
_QR_LOGIN_FIELDS = (
    "t",
    "uid",
    "expire_time",
    "access_token",
    "refresh_token",
    "terminal_id",
    "endpoint",
)
# The SDK reports explicit rejections in the response message. A neutral or
# empty rejection means the user has not finished scanning yet.
_QR_FAILURE_MARKERS = ("fail", "invalid", "expired", "cancel", "deny", "reject")
QRScanOutcome = tuple[str, dict[str, Any]]
_LOGGER = logging.getLogger(__name__)


def _consume_qr_result(task: asyncio.Task[QRScanOutcome]) -> None:
    """Observe QR task exceptions after flow removal without logging secrets."""
    if not task.cancelled():
        task.exception()


class _QRCodeLoginMixin:
    """Shared QR code login logic for config and options flows."""

    _qr_login_control: LoginControl
    _qr_user_code: str
    _qr_code: str
    _qr_task: asyncio.Task[QRScanOutcome] | None = None
    _qr_removed = False
    hass: HomeAssistant

    def async_show_form(
        self,
        *,
        step_id: str | None = None,
        data_schema: probatio.Schema | None = None,
        errors: dict[str, str] | None = None,
        description_placeholders: Mapping[str, str] | None = None,
        last_step: bool | None = None,
        preview: str | None = None,
    ) -> ConfigFlowResult:
        """Proxy to the actual async_show_form method."""
        raise NotImplementedError

    def async_abort(self, *, reason: str) -> ConfigFlowResult:
        """Proxy to the actual async_abort method."""
        raise NotImplementedError

    def async_show_progress(
        self,
        *,
        step_id: str,
        progress_action: str,
        progress_task: asyncio.Task[Any],
    ) -> ConfigFlowResult:
        """Proxy to the actual async_show_progress method."""
        raise NotImplementedError

    def async_show_progress_done(self, *, next_step_id: str) -> ConfigFlowResult:
        """Proxy to the actual async_show_progress_done method."""
        raise NotImplementedError

    async def _async_qr_login_store_and_advance(
        self, login_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """Require subclasses to persist login data and choose the next step."""
        raise NotImplementedError

    def _qr_code_form(
        self,
        step_id: str,
        errors: dict[str, str] | None = None,
        description_placeholders: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Show the QR code form."""
        return self.async_show_form(
            step_id=step_id,
            data_schema=probatio.Schema({
                probatio.Optional("QR"): selector.QrCodeSelector(
                    config=selector.QrCodeSelectorConfig(
                        data=f"tuyaSmart--qrLogin?token={self._qr_code}",
                        scale=5,
                        error_correction_level=selector.QrErrorCorrectionLevel.QUARTILE,
                    )
                )
            }),
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def _async_fetch_qr_code(self, user_code: str) -> tuple[bool, dict[str, Any]]:
        """Request a QR code token from the Tuya cloud for the given user code."""
        response = await self.hass.async_add_executor_job(
            self._qr_login_control.qr_code, TUYA_CLIENT_ID, TUYA_SCHEMA, user_code
        )
        if success := response.get(TUYA_RESPONSE_SUCCESS, False):
            self._qr_user_code = user_code
            self._qr_code = response[TUYA_RESPONSE_RESULT][TUYA_RESPONSE_QR_CODE]
            _LOGGER.debug("QR code issued")
        else:
            _LOGGER.debug(
                "QR code request rejected: %s (code %s)",
                response.get(TUYA_RESPONSE_MSG, UNKNOWN_ERROR),
                response.get(TUYA_RESPONSE_CODE, 0),
            )
        return success, response

    @callback
    def _qr_abort_if_removed(self) -> None:
        """Stop an executing QR step once Home Assistant removes the flow."""
        if self._qr_removed:
            raise AbortFlow("unknown")

    @callback
    def _cancel_qr_login(self) -> None:
        """Cancel an in-flight scan and forget the removed flow's task."""
        self._qr_removed = True
        if self._qr_task is not None and not self._qr_task.done():
            self._qr_task.cancel()
        self._qr_task = None

    @staticmethod
    def _qr_scan_outcome(ret: bool, info: dict[str, Any]) -> QRScanOutcome:
        """Classify an SDK reply without exposing its token or user code."""
        if not ret:
            message = str(info.get(TUYA_RESPONSE_MSG, "")).lower()
            if any(marker in message for marker in _QR_FAILURE_MARKERS):
                return "error", info
            return "pending", info
        if any(info.get(field) in (None, "") for field in _QR_LOGIN_FIELDS):
            _LOGGER.debug("QR login result incomplete")
            return "error", {}
        return "success", info

    async def _async_poll_qr_login(self) -> QRScanOutcome:
        """Poll once within a short deadline, outside the form submission."""
        try:
            async with asyncio.timeout(_QR_SCAN_TIMEOUT):
                ret, info = await self.hass.async_add_executor_job(
                    self._qr_login_control.login_result,
                    self._qr_code,
                    TUYA_CLIENT_ID,
                    self._qr_user_code,
                )
        except TimeoutError:
            _LOGGER.debug("QR scan wait timed out")
            return "pending", {}
        except Exception:  # pylint: disable=broad-exception-caught
            # SDK exceptions can contain credentials; never log their content.
            _LOGGER.debug("QR login result request failed")
            return "error", {}
        return self._qr_scan_outcome(ret, info)

    async def async_step_qr(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the QR code, or start a background scan when submitted."""
        if user_input is None:
            return self._qr_code_form("qr")
        return await self.async_step_scan()

    async def async_step_scan(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Return to the UI immediately and check the scan in the background."""
        self._qr_abort_if_removed()
        task = self._qr_task
        if task is None:
            if not self._qr_code or not self._qr_user_code:
                return self.async_abort(reason="unknown")
            task = self.hass.async_create_task(self._async_poll_qr_login())
            task.add_done_callback(_consume_qr_result)
            self._qr_task = task
        done, _ = await asyncio.wait((task,), timeout=0)
        if done:
            return self.async_show_progress_done(next_step_id="scan_finish")
        return self.async_show_progress(
            step_id="scan",
            progress_action="wait_qr_scan",
            progress_task=task,
        )

    async def async_step_scan_finish(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Advance only on verified success; keep the QR token otherwise."""
        self._qr_abort_if_removed()
        task = self._qr_task
        if task is None or not task.done():
            return self.async_abort(reason="unknown")
        self._qr_task = None
        if task.cancelled():
            return self._qr_code_form("qr", errors={"base": "qr_scan_pending"})
        try:
            status, info = task.result()
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.debug("QR login result could not be read")
            status, info = "error", {}
        if status == "success":
            return await self._async_qr_login_store_and_advance(info)
        if status == "pending":
            _LOGGER.debug("QR scan still pending, keeping the issued token")
            return self._qr_code_form("qr", errors={"base": "qr_scan_pending"})
        _LOGGER.debug(
            "QR login rejected: %s (code %s)",
            info.get(TUYA_RESPONSE_MSG, UNKNOWN_ERROR),
            info.get(TUYA_RESPONSE_CODE, 0),
        )
        return self._qr_code_form(
            "qr",
            errors={"base": "login_error"},
            description_placeholders={
                TUYA_RESPONSE_MSG: info.get(TUYA_RESPONSE_MSG, UNKNOWN_ERROR),
                TUYA_RESPONSE_CODE: info.get(TUYA_RESPONSE_CODE, 0),
            },
        )
