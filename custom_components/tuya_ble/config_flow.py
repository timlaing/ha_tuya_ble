"""Config flow for Tuya BLE integration."""
# pylint: disable=too-many-lines

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterator, Mapping
from dataclasses import dataclass, replace
import logging
import time
from typing import Any, TypedDict

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
import probatio
from tuya_sharing import LoginControl

from .cloud import (
    CLOUD_ERROR_NO_DEVICES,
    CLOUD_ERROR_PERMISSION_DENIED,
    CLOUD_ERROR_SYNC_FAILED,
    HASSTuyaBLEDeviceManager,
)
from .cloud_drift import async_check_cloud_drift
from .config_flow_manual import MANUAL_STEP, _ManualCredentialsMixin
from .config_flow_mobile import _MobileLoginMixin, needs_mobile_login
from .config_flow_options import TuyaBLEOptionsFlow
from .config_flow_qr import UNKNOWN_ERROR, _QRCodeLoginMixin
from .config_flow_reconfigure import _ReconfigureMixin
from .config_flow_scan import (
    async_scan_device,
    awaits_fd50_scan_response,
    scanned_identity,
)
from .config_flow_state import (
    ProbeClaim,
    ProbeResult,
    _consume_probe_result,
    build_entry_data,
    claimed_elsewhere,
    probe_task_result,
    reserve_device,
    verified_login_data,
)
from .config_flow_state import advertisement_hex as _advertisement_hex
from .config_flow_state import probe_state as _probe_state
from .config_flow_unverified import (
    UnverifiedSetup,
    _UnverifiedSetupMixin,
    unverified_error,
)
from .const import (
    CONF_DEVICE_ID,
    CONF_ENDPOINT,
    CONF_TERMINAL_ID,
    CONF_TOKEN_INFO,
    CONF_USER_CODE,
    DOMAIN,
    SMART_PLUG_CATEGORIES,
    TUYA_RESPONSE_CODE,
    TUYA_RESPONSE_MSG,
)
from .device_registry import (
    async_setup_registry,
    get_mapped_dp_ids,
    get_registry,
    with_descriptor_handshake,
)
from .tuya_ble import (
    SERVICE_UUID_V4,
    SERVICE_UUIDS,
    ConnectionProfile,
    ProbeOutcome,
    ProbeStage,
    SecurityMode,
    TuyaBLEAdvertisementInfo,
    TuyaBLEDeviceCredentials,
    async_detect_classic_credentials,
    async_detect_v4_credentials,
    async_probe_authenticated_status,
    decode_tuya_ble_advertisement,
)


def _forced_classic_login(category: str | None, product_id: str | None) -> bool:
    """Return whether the product descriptor forces the classic login."""
    return _forced_security_mode(category, product_id) is SecurityMode.CLASSIC


class _ForcedModeKwargs(TypedDict, total=False):
    """Keyword arguments for a probe whose login channel is forced."""

    forced_security_mode: SecurityMode


def _forced_security_mode(
    category: str | None, product_id: str | None
) -> SecurityMode | None:
    """Return the login channel the product descriptor forces, if any."""
    if not category or not product_id:
        return None
    device = get_registry().get(category, product_id)
    return None if device is None else device.security_mode


def _probe_expected_dp_ids(
    credentials: TuyaBLEDeviceCredentials,
) -> frozenset[int]:
    """Return the DP ids an authenticated probe reports must include.

    Descriptor products use their mapped ids. A product without a descriptor
    (for example a socket resolved from its cloud specification) falls back
    to the DP ids that specification declares.
    """
    mapped = get_mapped_dp_ids(credentials.category, credentials.product_id)
    if mapped or credentials.category not in SMART_PLUG_CATEGORIES:
        return mapped
    dp_ids: set[int] = set()
    for entry in (
        *(credentials.functions or []),
        *(credentials.status_range or []),
    ):
        if not isinstance(entry, Mapping):
            continue
        dp_id = entry.get("dp_id")
        if isinstance(dp_id, int) and not isinstance(dp_id, bool) and dp_id > 0:
            dp_ids.add(dp_id)
    return frozenset(dp_ids)


PROBE_MAX_CANDIDATES = 10
_CLOUD_REFRESH_FAILED_LOG = "%s: Tuya cloud refresh failed"
# Cloud request failures that get their own setup error instead of the
# misleading "device not registered" message.
_CLOUD_ERROR_KEYS = {
    CLOUD_ERROR_PERMISSION_DENIED: "cloud_permission_denied",
    CLOUD_ERROR_NO_DEVICES: "cloud_no_devices",
    CLOUD_ERROR_SYNC_FAILED: "cloud_sync_failed",
}

_LOGGER = logging.getLogger(__name__)


@dataclass
class _ProbeBudget:
    """Probes completed across all passes of one setup."""

    completed: int = 0


# Small workflow mixins keep independent HA form lifecycles out of this module.
# pylint: disable-next=too-many-ancestors
class TuyaBLEConfigFlow(
    ConfigFlow,
    _QRCodeLoginMixin,
    _UnverifiedSetupMixin,
    _ManualCredentialsMixin,
    _MobileLoginMixin,
    _ReconfigureMixin,
    domain=DOMAIN,
):
    """Handle a config flow for Tuya BLE."""

    VERSION = 1

    def __init__(self) -> None:
        """Set up mutable state for the QR-code login flow."""
        super().__init__()
        self.discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, BluetoothServiceInfoBleak] = {}
        self._data: dict[str, Any] = {}
        self._manager: HASSTuyaBLEDeviceManager | None = None
        self._get_device_info_error = False
        self._probe_refresh_failed = False
        self._probe_claim_owner = object()
        self._setup_lock = asyncio.Lock()
        self._flow_removed = False
        self._probe_task: (
            asyncio.Task[tuple[TuyaBLEDeviceCredentials | None, str | None, str]] | None
        ) = None
        self._probe_discovery: BluetoothServiceInfoBleak | None = None
        self._probe_advertisement: TuyaBLEAdvertisementInfo | None = None
        self._probe_source_step = "device"
        self._probe_error: str | None = None
        self._probe_progress_action = "verify_device"
        self._probe_progress_placeholders: dict[str, str] | None = None
        self._verified_profile: ConnectionProfile | None = None
        self._verified_security_mode: SecurityMode | None = None
        self._unverified_credentials: tuple[TuyaBLEDeviceCredentials, str] | None = None
        self._unverified_setup: UnverifiedSetup | None = None
        self._reconfigure_unloaded = False
        self._manual_defaults: dict[str, Any] = {}
        self._qr_user_code: str = ""
        self._qr_code: str = ""
        self._qr_login_control = LoginControl()
        self._qr_task = None
        self._qr_removed = False

    @callback
    def async_remove(self) -> None:
        """Cancel pending verification and release only this flow's device claims."""
        self._flow_removed = True
        self._cancel_qr_login()
        self._cancel_mobile_login()
        if self._probe_task is not None and not self._probe_task.done():
            self._probe_task.cancel()
        if self._reconfigure_unloaded:
            self.hass.async_create_task(self._async_restore_entry())
        claims = _probe_state(self.hass)[1]
        for device_id, claim in tuple(claims.items()):
            if claim[0] is self._probe_claim_owner:
                claims.pop(device_id, None)
        super().async_remove()

    def is_matching(self, other_flow: ConfigFlow) -> bool:
        """Return True if other_flow is matching this flow."""
        return (
            isinstance(other_flow, TuyaBLEConfigFlow)
            and self.discovery_info is not None
            and other_flow.discovery_info is not None
            and self.discovery_info.address == other_flow.discovery_info.address
        )

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle the bluetooth discovery step."""
        _LOGGER.debug(
            "Bluetooth discovery started: %s (name: %s, RSSI: %s)",
            discovery_info.address,
            discovery_info.name,
            discovery_info.rssi,
        )
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        complete_info = await self._async_resolve_discovery(discovery_info)
        if complete_info is None:
            return self.async_abort(reason="unsupported_device")
        self.discovery_info = complete_info
        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the QR-code login first, with manual credentials as a fallback."""
        return self.async_show_menu(step_id="user", menu_options=["login", MANUAL_STEP])

    async def async_step_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the Tuya user code that starts the QR-code login."""
        errors: dict[str, str] = {}
        placeholders: dict[str, Any] = {}

        if user_input is not None:
            success, response = await self._async_fetch_qr_code(
                user_input[CONF_USER_CODE]
            )
            if success:
                self._data[CONF_USER_CODE] = user_input[CONF_USER_CODE]
                return await self.async_step_qr()

            errors["base"] = "login_error"
            placeholders = {
                TUYA_RESPONSE_MSG: response.get(TUYA_RESPONSE_MSG, UNKNOWN_ERROR),
                TUYA_RESPONSE_CODE: response.get(TUYA_RESPONSE_CODE, "0"),
            }
            _LOGGER.debug(
                "Login failed: %s (code %s)",
                placeholders[TUYA_RESPONSE_MSG],
                placeholders[TUYA_RESPONSE_CODE],
            )
        else:
            user_input = {}

        return self.async_show_form(
            step_id="login",
            data_schema=probatio.Schema({
                probatio.Required(
                    CONF_USER_CODE, default=user_input.get(CONF_USER_CODE, "")
                ): str,
            }),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_scan_device(
        self, address: str
    ) -> BluetoothServiceInfoBleak | None:
        """Actively scan until Tuya service and manufacturer data are available."""
        return await async_scan_device(self.hass, address)

    async def _async_setup_address(
        self, address: str
    ) -> tuple[ConfigFlowResult | None, str | None]:
        """Scan, decode, and create an entry for one BLE address."""
        async with self._setup_lock:
            return await self._async_setup_address_locked(address)

    @callback
    def _abort_if_flow_removed(self) -> None:
        """Stop an executing setup step once Home Assistant removes its flow."""
        if self._flow_removed:
            raise AbortFlow("unknown")

    def _device_id_configured(self, device_id: str) -> bool:
        """Return whether an existing entry already claims a cloud device ID."""
        return any(
            entry.data.get(CONF_DEVICE_ID) == device_id
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def _async_exact_uuid_credentials(
        self,
        manager: HASSTuyaBLEDeviceManager,
        address: str,
        uuid: str,
        product_id: str | None,
    ) -> tuple[TuyaBLEDeviceCredentials | None, bool, bool]:
        """Resolve an exact UUID, marking records owned by another entry."""
        credentials, refresh_failed = await self._async_lookup_credentials(
            manager, address, uuid, product_id
        )
        claimed = credentials is not None and self._device_id_configured(
            credentials.device_id
        )
        if claimed:
            _LOGGER.debug(
                "%s: cloud device ID already configured, verifying ownership over BLE",
                address,
            )
        return credentials, refresh_failed, claimed

    def _identity_verification(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        credentials: TuyaBLEDeviceCredentials | None,
        claimed: bool,
    ) -> Coroutine[Any, Any, ProbeResult] | None:
        """Return the authenticated probe needed for this identity, if any.

        A decoded classic identity is probed too: its advertisement proves the
        product and UUID but not that the stored keys complete a handshake, and
        a silent device must fail visibly instead of creating a dead entry.
        """
        if credentials is None:
            return self._async_probe_fallback(discovery_info, advertisement)
        if advertisement.protocol_version == 4:
            return self._async_verify_v4(discovery_info, credentials)
        if claimed:
            return self._async_probe_fallback(
                discovery_info, advertisement, credentials
            )
        return self._async_verify_classic(discovery_info, credentials)

    async def _async_setup_address_locked(
        self, address: str
    ) -> tuple[ConfigFlowResult | None, str | None]:
        """Keep the flow identity stable while setup submissions overlap."""
        self._abort_if_flow_removed()
        if self._probe_task is not None:
            return await self.async_step_probe(), None
        await self.async_set_unique_id(address, raise_on_progress=False)
        self._abort_if_flow_removed()
        self._abort_if_unique_id_configured()
        if self._manager is None:
            _LOGGER.warning(
                "%s: cannot set up device, cloud manager is not initialised", address
            )
            return self.async_abort(reason="unknown"), None

        discovery_info, advertisement, error = await self._async_scan_identity(address)
        if discovery_info is None or advertisement is None:
            return None, error
        if advertisement.uuid:
            lookup = await self._async_exact_uuid_credentials(
                self._manager, address, advertisement.uuid, advertisement.product_id
            )
            credentials, refresh_failed, claimed = lookup
        else:
            _LOGGER.debug(
                "%s: bound classic identity not decoded, probing cloud candidates, %s",
                address,
                _advertisement_hex(discovery_info),
            )
            credentials = None
            refresh_failed = await self._async_refresh_cloud(self._manager, address)
            claimed = False
        self._abort_if_flow_removed()
        self._verified_profile = None
        self._verified_security_mode = None
        verification = self._identity_verification(
            discovery_info, advertisement, credentials, claimed
        )
        if verification is not None:
            self._get_device_info_error = credentials is None
            self._probe_refresh_failed = refresh_failed
            return self._start_probe(
                discovery_info,
                advertisement,
                verification,
                "discovered_device"
                if self.discovery_info is not None
                and self.discovery_info.address == address
                else "device",
            ), None
        # Every supported identity is either verified by a probe or rejected
        # with an error; never create a trusted entry from an advertisement.
        return None, "identity_not_decoded"

    async def _async_scan_identity(
        self, address: str
    ) -> tuple[
        BluetoothServiceInfoBleak | None, TuyaBLEAdvertisementInfo | None, str | None
    ]:
        """Actively scan one address and decode the identity it advertises."""
        discovery_info = await self._async_scan_device(address)
        self._abort_if_flow_removed()
        if discovery_info is None:
            _LOGGER.debug("%s: bluetooth_scan_failed", address)
            return None, None, "bluetooth_scan_failed"
        if (advertisement := scanned_identity(discovery_info)) is None:
            return discovery_info, None, "identity_not_decoded"
        return discovery_info, advertisement, None

    def _start_probe(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        verification: Coroutine[
            Any, Any, tuple[TuyaBLEDeviceCredentials | None, str | None, str]
        ],
        source_step: str,
    ) -> ConfigFlowResult:
        """Run one Bluetooth verification in the background behind a progress step."""
        self._probe_discovery = discovery_info
        self._probe_advertisement = advertisement
        self._probe_source_step = source_step
        self._probe_progress_action = "verify_device"
        self._probe_progress_placeholders = None
        self._probe_task = self.hass.async_create_task(verification)
        self._probe_task.add_done_callback(_consume_probe_result)
        return self.async_show_progress(
            step_id="probe",
            progress_action="verify_device",
            progress_task=self._probe_task,
        )

    async def _async_lookup_credentials(
        self,
        manager: HASSTuyaBLEDeviceManager,
        address: str,
        uuid: str,
        product_id: str | None = None,
    ) -> tuple[TuyaBLEDeviceCredentials | None, bool]:
        """Look up a decoded identity, forcing one cache refresh on a miss."""
        try:
            credentials = await manager.get_device_credentials_by_uuid(
                uuid,
                force_update=self._get_device_info_error,
                product_id=product_id,
            )
            self._abort_if_flow_removed()
            if credentials is None and not self._get_device_info_error:
                credentials = await manager.get_device_credentials_by_uuid(
                    uuid, force_update=True, product_id=product_id
                )
        except AbortFlow:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            # A cached candidate may still pass a genuine authenticated read.
            # Do not log SDK exceptions: they can contain cloud credentials.
            _LOGGER.warning(_CLOUD_REFRESH_FAILED_LOG, address)
            return None, True
        if credentials is None and getattr(manager, "account_lookup_failed", False):
            # A failed account-wide fallback is not proof the device is absent.
            _LOGGER.warning(_CLOUD_REFRESH_FAILED_LOG, address)
            return None, True
        return credentials, False

    async def _async_refresh_cloud(
        self, manager: HASSTuyaBLEDeviceManager, address: str
    ) -> bool:
        """Refresh cloud candidates, returning True when the refresh failed."""
        try:
            await manager.async_refresh()
        except Exception:  # pylint: disable=broad-exception-caught
            # Do not log SDK exceptions: they can contain cloud credentials.
            _LOGGER.warning(_CLOUD_REFRESH_FAILED_LOG, address)
            return True
        return False

    def _create_device_entry(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        credentials: TuyaBLEDeviceCredentials,
        pairing_uuid: str | None,
        unverified: bool = False,
    ) -> ConfigFlowResult:
        """Persist both identities, the pairing UUID and unverified acceptance."""
        entry_data = build_entry_data(
            discovery_info, advertisement, credentials, pairing_uuid, unverified
        )
        entry_data.update(self._mobile_entry_updates())
        _LOGGER.debug(
            "%s: config entry created (category: %s, product_id: %s, device_name: %s)",
            discovery_info.address,
            credentials.category,
            credentials.product_id,
            credentials.device_name,
        )
        try:
            result = self.async_create_entry(
                title=credentials.device_name
                or discovery_info.name
                or discovery_info.address,
                data=entry_data,
            )
        except Exception:
            if pairing_uuid is not None:
                claims = _probe_state(self.hass)[1]
                claim = claims.get(credentials.device_id)
                if claim is not None and claim[0] is self._probe_claim_owner:
                    claims.pop(credentials.device_id, None)
            raise
        return result

    async def async_step_probe(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show progress while testing bound cloud candidates over Bluetooth."""
        task = self._probe_task
        if task is None:
            return self.async_abort(reason="unknown")
        if not task.done():
            return self.async_show_progress(
                step_id="probe",
                progress_action=self._probe_progress_action,
                description_placeholders=self._probe_progress_placeholders,
                progress_task=task,
            )
        return self.async_show_progress_done(next_step_id="probe_finish")

    async def async_step_probe_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Finish entry creation, or return to the originating device form."""
        async with self._setup_lock:
            return await self._async_finish_probe()

    async def _async_finish_probe(self) -> ConfigFlowResult:
        """Complete verification without permitting a concurrent identity change."""
        task = self._probe_task
        discovery = self._probe_discovery
        advertisement = self._probe_advertisement
        if (
            task is None
            or discovery is None
            or advertisement is None
            or not task.done()
        ):
            return self.async_abort(reason="unknown")
        self._probe_task = None
        self._probe_discovery = None
        self._probe_advertisement = None
        credentials, pairing_uuid, error = probe_task_result(task)
        if credentials is not None and self._reconfigure_keys_changed():
            # The probe verified a key pair the options flow has since replaced.
            credentials, error = None, "reconfigure_keys_changed"
            self._discard_staged_mobile_keys()
        if credentials is not None and pairing_uuid is not None:
            result = self._complete_verified_probe(
                discovery, advertisement, credentials, pairing_uuid
            )
            if result is not None:
                return result
            error = "device_verification_expired"
        elif error == "device_not_registered":
            cloud_error = self._cloud_setup_error()
            if cloud_error is not None:
                error = cloud_error
            elif self._probe_refresh_failed:
                error = "cloud_refresh_failed"
        return await self._async_probe_failed(discovery, advertisement, error)

    def _cloud_setup_error(self) -> str | None:
        """Map the manager's last cloud failure reason to a setup error key."""
        reason = getattr(self._manager, "last_cloud_error", None)
        if not isinstance(reason, str):
            return None
        return _CLOUD_ERROR_KEYS.get(reason)

    async def _async_probe_failed(
        self,
        discovery: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        error: str,
    ) -> ConfigFlowResult:
        """Return to the originating step, or offer an unverified v4 setup."""
        unverified, self._unverified_credentials = self._unverified_credentials, None
        if error in ("v4_verification_failed", "classic_verification_failed"):
            self._get_device_info_error = True
        if unverified is not None:
            # Only a failed v4 verification leaves these; show why it failed.
            error = unverified[1]
            if not self._mobile_attempted and needs_mobile_login(
                advertisement, unverified[0], error
            ):
                await self._async_restore_entry()
                self._mobile_pending = (discovery, advertisement, *unverified)
                self._unverified_setup = self._mobile_pending
                return await self.async_step_mobile_offer()
        if self._probe_source_step == "reconfigure":
            self._probe_error = error
            await self._async_restore_entry()
            self._store_mobile_diagnostics()
            return await self._async_reconfigure_locked(None)
        if unverified is not None:
            self._unverified_setup = (discovery, advertisement, *unverified)
            return self._show_unverified_form(discovery, error)
        self._probe_error = error
        if self._probe_source_step == MANUAL_STEP:
            return await self.async_step_manual()
        if self._probe_source_step == "discovered_device":
            return await self.async_step_discovered_device()
        return await self.async_step_device()

    def _complete_verified_probe(
        self,
        discovery: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        credentials: TuyaBLEDeviceCredentials,
        pairing_uuid: str,
    ) -> ConfigFlowResult | None:
        """Persist a verified profile or complete the original ownership check."""
        profile = credentials.connection_profile
        if profile is not None and self.source == SOURCE_RECONFIGURE:
            self._reconfigure_unloaded = False
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(),
                data_updates={
                    **self._mobile_reconfigure_updates(credentials),
                    **verified_login_data(credentials),
                },
                reload_even_if_entry_is_unchanged=True,
            )
        if profile is not None:
            self._abort_if_unique_id_configured()
        return self._create_verified_entry(
            discovery, advertisement, credentials, pairing_uuid
        )

    def _create_verified_entry(
        self,
        discovery: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        credentials: TuyaBLEDeviceCredentials,
        pairing_uuid: str,
    ) -> ConfigFlowResult | None:
        """Atomically validate ownership and create an entry on the event loop."""
        # Claim validation and creation are atomic: no awaits or unrelated probe waits.
        claims = _probe_state(self.hass)[1]
        claim = claims.get(credentials.device_id)
        still_owned = (
            claim is not None
            and claim[0] is self._probe_claim_owner
            and claim[1] == discovery.address
            and claim[2] > time.monotonic()
            and not any(
                entry.data.get(CONF_DEVICE_ID) == credentials.device_id
                for entry in self.hass.config_entries.async_entries(DOMAIN)
            )
        )
        if still_owned:
            return self._create_device_entry(
                discovery, advertisement, credentials, pairing_uuid
            )
        if claim is not None and claim[0] is self._probe_claim_owner:
            claims.pop(credentials.device_id, None)
        return None

    async def _async_probe_fallback(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        claimed_credentials: TuyaBLEDeviceCredentials | None = None,
    ) -> tuple[TuyaBLEDeviceCredentials | None, str | None, str]:
        """Use only an authenticated read to associate a cloud record with BLE."""
        if not advertisement.is_bound:
            return None, None, "device_not_registered"
        manager = self._manager
        if manager is None:
            return None, None, "device_not_registered"
        await async_setup_registry(self.hass)
        lock, claims = _probe_state(self.hass)
        async with lock:
            _count, candidates = await manager.get_probe_candidates(
                advertisement.uuid,
                advertisement.product_id,
                allow_advertised_uuid=True,
            )
            # The iterator is consumed lazily: the status text reports each
            # probe as it happens, so no progress total is needed.
            for device_id, (_, _, expires) in tuple(claims.items()):
                if expires < time.monotonic():
                    claims.pop(device_id, None)
            budget = _ProbeBudget()
            claimed_error = ""
            if claimed_credentials is not None:
                result = await self._async_probe_candidates(
                    discovery_info,
                    advertisement,
                    iter((claimed_credentials,)),
                    claims,
                    budget,
                )
                if result[0] is not None:
                    return result
                claimed_error = result[2]
                if budget.completed >= PROBE_MAX_CANDIDATES:
                    return result
                candidates = (
                    candidate
                    for candidate in candidates
                    if candidate.device_id != claimed_credentials.device_id
                )
            result = await self._async_probe_candidates(
                discovery_info, advertisement, candidates, claims, budget
            )
            if (
                result[0] is None
                and result[2] == "device_not_registered"
                and claimed_error not in ("", "device_not_registered")
            ):
                return None, None, claimed_error
            return result

    async def _async_probe_candidates(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        candidates: Iterator[TuyaBLEDeviceCredentials],
        claims: dict[str, ProbeClaim],
        budget: _ProbeBudget,
    ) -> tuple[TuyaBLEDeviceCredentials | None, str | None, str]:
        """Probe unclaimed candidates in order, within the shared probe budget.

        Claimed and unmapped records do no BLE I/O, so they use no slot. Every
        match is collected: two indistinguishable matches are not resolved by
        silently choosing one.
        """
        probe_failed = False
        matches: list[tuple[TuyaBLEDeviceCredentials, str]] = []
        reported = 0
        for credentials in candidates:
            self._abort_if_flow_removed()
            if credentials.device_id in claims:
                continue
            # Publish the credential being tried while its BLE probe runs.
            reported = budget.completed + 1
            self._async_report_probe_progress(reported)
            outcome, pairing_uuid = await self._async_try_probe_cloud_candidate(
                discovery_info, advertisement, credentials
            )
            self._abort_if_flow_removed()
            match, failed = self._probe_result(credentials, outcome, pairing_uuid)
            if match is not None:
                matches.append(match)
            probe_failed = probe_failed or failed
            if outcome is not None:
                budget.completed += 1
            if budget.completed >= PROBE_MAX_CANDIDATES:
                break
        if budget.completed and reported != budget.completed:
            # The last candidate did no BLE I/O (e.g. unmapped): correct the count.
            self._async_report_probe_progress(budget.completed)
        if len(matches) > 1:
            return None, None, "ambiguous_cloud_identity"
        if matches:
            matched, pairing_uuid = matches[0]
            reserve_device(
                claims,
                matched.device_id,
                self._probe_claim_owner,
                discovery_info.address,
            )
            return matched, pairing_uuid, ""
        return (
            None,
            None,
            ("bluetooth_probe_failed" if probe_failed else "device_not_registered"),
        )

    @callback
    def _probe_result(
        self,
        credentials: TuyaBLEDeviceCredentials,
        outcome: ProbeOutcome | None,
        pairing_uuid: str | None,
    ) -> tuple[tuple[TuyaBLEDeviceCredentials, str] | None, bool]:
        """Return a collected match and whether the probe failed."""
        if outcome == ProbeOutcome.MATCHED and pairing_uuid is not None:
            return (
                replace(
                    credentials,
                    connection_profile=self._verified_profile,
                    security_mode=self._verified_security_mode,
                ),
                pairing_uuid,
            ), False
        return None, outcome in (ProbeOutcome.INCONCLUSIVE, ProbeOutcome.RETRYABLE)

    def _async_report_probe_progress(self, done: int) -> None:
        """Publish the credential probe now being attempted."""
        self._probe_progress_action = "testing_credentials"
        self._probe_progress_placeholders = {"done": str(done)}
        self.async_notify_flow_changed()

    async def _async_try_probe_cloud_candidate(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        credentials: TuyaBLEDeviceCredentials,
    ) -> tuple[ProbeOutcome | None, str | None]:
        """Isolate candidate-specific failures without suppressing flow aborts."""
        try:
            return await self._async_probe_cloud_candidate(
                discovery_info, advertisement, credentials
            )
        except AbortFlow:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.debug("Cloud credential candidate verification failed")
            return ProbeOutcome.INCONCLUSIVE, None

    async def _async_probe_cloud_candidate(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        advertisement: TuyaBLEAdvertisementInfo,
        credentials: TuyaBLEDeviceCredentials,
    ) -> tuple[ProbeOutcome | None, str | None]:
        """Try each distinct pairing UUID, advancing after every probe failure."""
        expected = _probe_expected_dp_ids(credentials)
        if not expected:
            return None, None
        failure = ProbeOutcome.REJECTED
        # An undecoded identity has no advertised UUID to try.
        for uuid in dict.fromkeys(filter(None, (advertisement.uuid, credentials.uuid))):
            if advertisement.protocol_version == 4:
                verified = await async_detect_v4_credentials(
                    discovery_info.device,
                    discovery_info.advertisement,
                    with_descriptor_handshake(replace(credentials, uuid=uuid)),
                    expected,
                    legacy_login=_forced_classic_login(
                        credentials.category, credentials.product_id
                    ),
                )
                if verified is not None:
                    self._verified_profile = verified.connection_profile
                    self._verified_security_mode = verified.security_mode
                    return ProbeOutcome.MATCHED, uuid
                failure = ProbeOutcome.INCONCLUSIVE
                continue
            outcome = await self._async_probe_uuid(
                discovery_info, credentials, uuid, expected
            )
            if outcome == ProbeOutcome.MATCHED:
                return outcome, uuid
            if outcome != ProbeOutcome.REJECTED:
                failure = outcome
        return failure, None

    async def _async_probe_uuid(
        self,
        discovery_info: BluetoothServiceInfoBleak,
        credentials: TuyaBLEDeviceCredentials,
        uuid: str,
        expected_dp_ids: frozenset[int],
    ) -> ProbeOutcome:
        """Retry a timeout or silent disconnect once, using a fresh probe."""
        # Only the SecKey login (#257) needs the forced-mode argument; the
        # probe then refuses to connect without a usable sec_key.
        extra: _ForcedModeKwargs = (
            {"forced_security_mode": SecurityMode.V2}
            if _forced_security_mode(credentials.category, credentials.product_id)
            is SecurityMode.V2
            else {}
        )
        for attempt in range(2):
            self._abort_if_flow_removed()
            try:
                outcome = await async_probe_authenticated_status(
                    discovery_info.device,
                    discovery_info.advertisement,
                    credentials,
                    uuid,
                    expected_dp_ids,
                    **extra,
                )
            except TimeoutError, ConnectionError:
                outcome = ProbeOutcome.RETRYABLE
            except AbortFlow:
                raise
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.debug("Authenticated cloud credential probe failed")
                outcome = ProbeOutcome.INCONCLUSIVE
            self._abort_if_flow_removed()
            _LOGGER.debug(
                "%s: credential probe attempt %s returned %s",
                discovery_info.address,
                attempt + 1,
                outcome,
            )
            if outcome != ProbeOutcome.RETRYABLE:
                return outcome
        return ProbeOutcome.RETRYABLE

    async def _async_verify_v4(
        self,
        discovery: BluetoothServiceInfoBleak,
        credentials: TuyaBLEDeviceCredentials,
    ) -> tuple[TuyaBLEDeviceCredentials | None, str | None, str]:
        """Automatically verify a cloud-matched v4 device before saving its entry."""
        await async_setup_registry(self.hass)
        lock, claims = _probe_state(self.hass)
        async with lock:
            if claimed_elsewhere(
                claims, credentials.device_id, self._probe_claim_owner
            ):
                return None, None, "device_verification_expired"
            stages: list[ProbeStage] = []
            verified = await async_detect_v4_credentials(
                discovery.device,
                discovery.advertisement,
                with_descriptor_handshake(credentials),
                _probe_expected_dp_ids(credentials),
                stages=stages,
                legacy_login=_forced_classic_login(
                    credentials.category, credentials.product_id
                ),
            )
            self._abort_if_flow_removed()
            if verified is not None:
                reserve_device(
                    claims,
                    credentials.device_id,
                    self._probe_claim_owner,
                    discovery.address,
                )
        self._abort_if_flow_removed()
        if verified is None:
            # Kept so the user may still add the device to collect diagnostics.
            self._unverified_credentials = (credentials, unverified_error(stages))
            return None, None, "v4_verification_failed"
        return verified, credentials.uuid, ""

    async def _async_verify_classic(
        self,
        discovery: BluetoothServiceInfoBleak,
        credentials: TuyaBLEDeviceCredentials,
    ) -> tuple[TuyaBLEDeviceCredentials | None, str | None, str]:
        """Verify a classic identity with a bounded set of handshake variants."""
        await async_setup_registry(self.hass)
        lock, claims = _probe_state(self.hass)
        async with lock:
            if claimed_elsewhere(
                claims, credentials.device_id, self._probe_claim_owner
            ):
                return None, None, "device_verification_expired"
            stages: list[ProbeStage] = []
            verified = await async_detect_classic_credentials(
                discovery.device,
                discovery.advertisement,
                credentials,
                _probe_expected_dp_ids(credentials),
                stages=stages,
                forced_security_mode=_forced_security_mode(
                    credentials.category, credentials.product_id
                ),
            )
            self._abort_if_flow_removed()
            if verified is not None:
                reserve_device(
                    claims,
                    credentials.device_id,
                    self._probe_claim_owner,
                    discovery.address,
                )
        self._abort_if_flow_removed()
        if verified is None:
            # Kept so the user may still add the device to collect diagnostics.
            self._unverified_credentials = (credentials, unverified_error(stages))
            return None, None, "classic_verification_failed"
        return verified, credentials.uuid, ""

    async def _async_restore_entry(self) -> None:
        """Restore runtime ownership after failed or cancelled reconfiguration."""
        if self._reconfigure_unloaded:
            self._reconfigure_unloaded = False
            if self._probe_task is not None:
                await asyncio.gather(self._probe_task, return_exceptions=True)
            await self.hass.config_entries.async_reload(
                self._get_reconfigure_entry().entry_id
            )

    async def async_step_discovered_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up the device that initiated this Bluetooth discovery flow."""
        if self.discovery_info is None:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}
        if self._probe_error is not None:
            errors["base"], self._probe_error = self._probe_error, None
        if user_input is not None:
            result, error = await self._async_setup_address(self.discovery_info.address)
            if result is not None:
                return result
            if error is not None:
                errors["base"] = error

        return self.async_show_form(
            step_id="discovered_device",
            data_schema=probatio.Schema({}),
            errors=errors,
            description_placeholders={
                CONF_ADDRESS: self.discovery_info.address,
                "name": self.discovery_info.name or self.discovery_info.address,
            },
        )

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the user step to pick discovered device."""
        errors: dict[str, str] = {}
        if self._probe_error is not None:
            errors["base"], self._probe_error = self._probe_error, None

        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            result, error = await self._async_setup_address(address)
            if result is not None:
                return result
            if error is not None:
                errors["base"] = error

        await self._async_refresh_discovered_devices()

        if not self._discovered_devices:
            _LOGGER.debug("No unconfigured Tuya BLE devices discovered")
            return self.async_abort(reason="no_unconfigured_devices")

        def_address = str(user_input.get(CONF_ADDRESS, "")) if user_input else ""
        if def_address not in self._discovered_devices:
            def_address = next(iter(self._discovered_devices))

        return self.async_show_form(
            step_id="device",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_ADDRESS,
                        default=def_address,
                    ): probatio.In({
                        service_info.address: service_info.name or service_info.address
                        for service_info in self._discovered_devices.values()
                    }),
                },
            ),
            errors=errors,
        )

    async def _async_refresh_discovered_devices(self) -> None:
        """Collect discovered devices, actively completing partial v4 identities."""
        self._discovered_devices.clear()
        current_addresses = self._async_current_ids()
        candidates = [
            discovery
            for discovery in async_discovered_service_info(self.hass)
            if discovery.address not in current_addresses
            and discovery.service_data is not None
            and any(uuid in discovery.service_data for uuid in SERVICE_UUIDS)
        ]
        resolved, deferred = await self._async_resolve_candidates(candidates)
        for discovery in candidates:
            complete_info = resolved.get(discovery.address)
            if complete_info is None:
                continue
            discovery = complete_info
            self._discovered_devices[discovery.address] = discovery
            _LOGGER.debug(
                "Discovered Tuya BLE device %s (name: %s, total: %d)",
                discovery.address,
                discovery.name,
                len(self._discovered_devices),
            )
        # Keep deferred v4 candidates selectable after ready entries. Setup always
        # actively validates the selected address before requesting credentials.
        for discovery in candidates:
            if discovery.address in deferred:
                self._discovered_devices[discovery.address] = deferred[
                    discovery.address
                ]
        # Another flow can finish configuration while an active scan is awaiting.
        for address in self._async_current_ids():
            if address is not None:
                self._discovered_devices.pop(address, None)

    async def _async_resolve_candidates(
        self, candidates: list[BluetoothServiceInfoBleak]
    ) -> tuple[
        dict[str, BluetoothServiceInfoBleak | None],
        dict[str, BluetoothServiceInfoBleak],
    ]:
        """Resolve in parallel until eligible devices are ready for selection."""
        if not candidates:
            return {}, {}
        tasks = {
            asyncio.create_task(self._async_resolve_discovery(discovery)): discovery
            for discovery in candidates
        }
        pending = set(tasks)
        resolved: dict[str, BluetoothServiceInfoBleak | None] = {}
        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    resolved[tasks[task].address] = task.result()
                configured = self._async_current_ids()
                if any(
                    discovery is not None and discovery.address not in configured
                    for discovery in resolved.values()
                ):
                    break
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        deferred = {
            discovery.address: discovery
            for task, discovery in tasks.items()
            if task.cancelled()
        }
        return resolved, deferred

    async def _async_resolve_discovery(
        self, discovery: BluetoothServiceInfoBleak
    ) -> BluetoothServiceInfoBleak | None:
        """Reject unsupported records, scanning incomplete FD50 candidates first."""
        if (
            SERVICE_UUID_V4 not in (discovery.service_data or {})
            or decode_tuya_ble_advertisement(discovery.advertisement) is not None
        ):
            return discovery
        if not awaits_fd50_scan_response(discovery):
            return None
        return await self._async_scan_device(discovery.address)

    async def _async_qr_login_store_and_advance(
        self, login_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """Store login data and initialise the device manager."""
        self._data[CONF_TOKEN_INFO] = {
            "t": login_info["t"],
            "uid": login_info["uid"],
            "expire_time": login_info["expire_time"],
            "access_token": login_info["access_token"],
            "refresh_token": login_info["refresh_token"],
        }
        self._data[CONF_TERMINAL_ID] = login_info[CONF_TERMINAL_ID]
        self._data[CONF_ENDPOINT] = login_info[CONF_ENDPOINT]

        self._manager = HASSTuyaBLEDeviceManager(self.hass, self._data)
        await self._manager.initialize()
        await async_check_cloud_drift(self.hass, self._manager)
        if self._mobile_region_login:
            return await self._async_mobile_region_ready()
        if self.discovery_info is not None:
            _LOGGER.debug(
                "Login complete, setting up discovered device %s directly",
                self.discovery_info.address,
            )
            return await self.async_step_discovered_device(user_input={})
        _LOGGER.debug("Login complete, selecting a device to set up")
        return await self.async_step_device()

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> TuyaBLEOptionsFlow:
        """Get the options flow for this handler."""
        return TuyaBLEOptionsFlow(config_entry)
