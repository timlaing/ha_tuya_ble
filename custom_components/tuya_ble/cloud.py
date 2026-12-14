"""Cloud credential manager for Tuya BLE devices via the Tuya Sharing SDK."""
# pylint: disable=too-many-lines

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
import logging
import re
import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.util import dt as dt_util
from tuya_sharing import CustomerDevice, Manager, SharingTokenListener
from tuya_sharing.exceptions import ApiRequestException

from .const import (
    CONF_BLE_UNLOCK_CHECK,
    CONF_DEVICE_ID,
    CONF_ENDPOINT,
    CONF_TERMINAL_ID,
    CONF_TOKEN_INFO,
    CONF_USER_CODE,
    DOMAIN,
    TUYA_CLIENT_ID,
)
from .device_registry import async_setup_registry, get_registry
from .tuya_ble import TuyaBLEDeviceCredentials, is_valid_ble_unlock_check

_LOGGER = logging.getLogger(__name__)

# The SDK's device map is home-scoped. A device that was re-paired can still be
# listed on the account, so a UUID miss may be resolved through the account-wide
# endpoint. Its response shape is not part of the SDK's public API, so the
# parser below accepts only explicit, typed lists and refuses anything else.
_ACCOUNT_DEVICES_PATH = "/v1.0/iot-01/associated-users/devices"
_ACCOUNT_PAGE_SIZE = 100
_ACCOUNT_MAX_PAGES = 5
_ACCOUNT_MAX_RECORDS = 500
_ACCOUNT_LOOKUP_TIMEOUT = 10.0
_ACCOUNT_MIN_KEY_LENGTH = 6
_ACCOUNT_LIST_KEYS = ("devices", "deviceList", "list", "data")
_ACCOUNT_MORE_KEYS = ("hasMore", "has_more", "hasNext", "has_next")
_ACCOUNT_TOTAL_KEYS = ("total", "totalCount", "total_count")
_ACCOUNT_CURSOR_KEYS = ("last_row_key", "lastRowKey")

TUYA_SHARING_LOGGER = "tuya_sharing"

# Tuya API codes for a project that cannot serve the request.
TUYA_API_PERMISSION_DENIED_CODE = "60009001"
TUYA_API_SUBSCRIPTION_EXPIRED_CODE = "28841002"

# Why the last credential lookup failed, reported by the config flow instead of
# the generic "device not registered" message.
CLOUD_ERROR_PERMISSION_DENIED = "permission_denied"
CLOUD_ERROR_NO_DEVICES = "no_devices"
CLOUD_ERROR_SYNC_FAILED = "sync_failed"


def _classify_cloud_error(error_code: str | None) -> str:
    """Return the reason for a failed Tuya cloud request."""
    code = str(error_code) if error_code is not None else ""
    if code in (
        TUYA_API_PERMISSION_DENIED_CODE,
        TUYA_API_SUBSCRIPTION_EXPIRED_CODE,
    ):
        return CLOUD_ERROR_PERMISSION_DENIED
    return CLOUD_ERROR_SYNC_FAILED


_REDACTED = "<redacted>"
_REDACTED_UNLOCK_CHECK = _REDACTED
# The decrypted cloud response can carry the check in two shapes: as a field
# ("ble_unlock_check": "<check>") and as a status item ({"code": "ble_unlock_check",
# "value": "<check>"}). The latter is masked regardless of the check's validity.
_UNLOCK_CHECK_FIELD_RE = re.compile(
    r"(?P<prefix>[\"']?ble_unlock_check[\"']?\s*:\s*)(?P<quote>[\"']?)"
    r"(?P<value>[^\"'\s,}\]]+)"
)
_UNLOCK_CHECK_CODE_VALUE_RE = re.compile(
    r"(?P<prefix>[\"']?code[\"']?\s*:\s*[\"']?ble_unlock_check[\"']?\s*,"
    r"\s*[\"']?value[\"']?\s*:\s*)"
    r"(?P<quote>[\"']?)(?P<value>[^\"'\s,}\]]+)"
)
_UNLOCK_CHECK_VALUE_CODE_RE = re.compile(
    r"(?P<prefix>[\"']?value[\"']?\s*:\s*)(?P<quote>[\"']?)(?P<value>[^\"'\s,}\]]+)"
    r"(?P<closing>[\"']?)(?P<suffix>\s*,\s*[\"']?code[\"']?\s*:\s*[\"']?"
    r"ble_unlock_check[\"']?)"
)
_UNLOCK_CHECK_TOKEN_RE = re.compile(r"[A-Za-z0-9+/]{20,}={0,2}")
# The SDK logs decrypted responses before returning them. Account-wide replies
# can carry BLE keys, so mask those fields before any handler sees the record.
_CLOUD_KEY_FIELD_RE = re.compile(
    r"(?P<prefix>[\"']?(?:local_?key|sec_?key)[\"']?\s*:\s*)(?P<quote>[\"']?)"
    r"(?P<value>[^\"'\s,}\]]+)",
    re.IGNORECASE,
)
_REDACTED_SECRET = _REDACTED


def _redact_unlock_check(message: str) -> str:
    """Return *message* with any cloud unlock check replaced.

    The rest of the record is left untouched, so the SDK's own debug output
    stays readable.
    """
    message = _UNLOCK_CHECK_FIELD_RE.sub(
        lambda match: (
            f"{match.group('prefix')}{match.group('quote')}{_REDACTED_UNLOCK_CHECK}"
        ),
        message,
    )
    for regex in (_UNLOCK_CHECK_CODE_VALUE_RE, _UNLOCK_CHECK_VALUE_CODE_RE):
        message = regex.sub(
            lambda match: (
                f"{match.group('prefix')}{match.group('quote')}{_REDACTED_UNLOCK_CHECK}"
                f"{match.groupdict().get('closing', '')}"
                f"{match.groupdict().get('suffix', '')}"
            ),
            message,
        )
    return _UNLOCK_CHECK_TOKEN_RE.sub(
        lambda match: (
            _REDACTED_UNLOCK_CHECK
            if is_valid_ble_unlock_check(match.group(0))
            else match.group(0)
        ),
        message,
    )


def _redact_cloud_secrets(message: str) -> str:
    """Return a message with cloud unlock checks and BLE keys masked."""
    return _CLOUD_KEY_FIELD_RE.sub(
        lambda match: (
            f"{match.group('prefix')}{match.group('quote')}{_REDACTED_SECRET}"
        ),
        _redact_unlock_check(message),
    )


class _UnlockCheckRedactionFilter(logging.Filter):
    """Keep cloud unlock checks and BLE keys out of every handler's output."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact the record's message in place, never dropping the record."""
        try:
            message = record.getMessage()
        except KeyError, TypeError, ValueError:
            # A record no handler could format either is left as it is.
            message = ""
        redacted = _redact_cloud_secrets(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def install_unlock_check_redaction() -> None:
    """Attach the redaction filter to the Tuya Sharing SDK logger once.

    Every SDK module logs through that single shared logger, so the filter
    runs before each of its handlers, including the SDK's own stream handler.
    Repeated calls are no-ops, so callers may install it right before they
    hand control to the SDK.
    """
    sdk_logger = logging.getLogger(TUYA_SHARING_LOGGER)
    installed = any(
        isinstance(item, _UnlockCheckRedactionFilter) for item in sdk_logger.filters
    )
    if not installed:
        sdk_logger.addFilter(_UnlockCheckRedactionFilter())


install_unlock_check_redaction()


def _is_probe_candidate(
    device: CustomerDevice,
    advertised_uuid: str,
    configured: set[str | None],
    *,
    allow_advertised_uuid: bool = False,
) -> bool:
    """Allow only complete, unclaimed BLE cloud records with frame-safe IDs.

    A product/name resemblance is never proof: filtering only bounds the set
    that the encrypted read-only authentication probe may attempt. Records
    carrying the advertised UUID are excluded unless ``allow_advertised_uuid``
    opts them into probing, as an ambiguous identity cannot be looked up
    directly.
    """
    same_uuid = getattr(device, "uuid", None) == advertised_uuid
    if same_uuid and not allow_advertised_uuid:
        return False
    if getattr(device, "id", None) in configured:
        return False
    fields = ("uuid", "local_key", "id", "category", "product_id")
    if not all(
        isinstance(getattr(device, field, None), str) and getattr(device, field)
        for field in fields
    ):
        return False
    max_id_length = 22 if allow_advertised_uuid and same_uuid else 20
    return (
        len(device.local_key) >= 6
        and len(device.uuid) <= 16
        and len(device.id) <= max_id_length
    )


def _categories_for_product_id(product_id: str) -> frozenset[str]:
    """Return descriptor categories registered for a product ID."""
    return frozenset(
        product.category
        for product in get_registry().products.values()
        if product.product_id == product_id
    )


def _account_string(record: Mapping[str, Any], *keys: str) -> str | None:
    """Return the first non-empty string among *keys* of a cloud record."""
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _account_status(value: Any) -> dict[str, Any]:
    """Normalise a record's status list into the SDK's code-keyed mapping."""
    if isinstance(value, Mapping):
        return {str(code): item for code, item in value.items()}
    if isinstance(value, list):
        return {
            item["code"]: item["value"]
            for item in value
            if isinstance(item, Mapping)
            and isinstance(item.get("code"), str)
            and "value" in item
        }
    return {}


def _account_flag(payload: Any) -> bool | None:
    """Read an explicit pagination flag, if the response provides one."""
    if not isinstance(payload, Mapping):
        return None
    for key in _ACCOUNT_MORE_KEYS:
        value = payload.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
    return None


def _account_total(payload: Any) -> int | None:
    """Read an explicit total count, ignoring booleans and malformed values."""
    if not isinstance(payload, Mapping):
        return None
    for key in _ACCOUNT_TOTAL_KEYS:
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _account_records(result: Any) -> tuple[list[Any] | None, str | None]:
    """Return the account's typed record list and its next-page cursor."""
    if isinstance(result, Mapping):
        records = next(
            (
                value
                for key in _ACCOUNT_LIST_KEYS
                if isinstance((value := result.get(key)), list)
            ),
            None,
        )
        return records, _account_string(result, *_ACCOUNT_CURSOR_KEYS)
    if isinstance(result, list):
        return result, None
    return None, None


def _account_has_more(
    result: Any, response: Mapping[str, Any], page_size: int, received: int
) -> bool | None:
    """Read an explicit flag or total, falling back to the page size.

    A total is compared with the cumulative records already received, not with
    a page number: cursor pages need not be full. ``None`` means the response's
    flag and total contradict each other and cannot be trusted.
    """
    flag = _account_flag(result)
    if flag is None:
        flag = _account_flag(response)
    total = _account_total(result)
    if total is None:
        total = _account_total(response)
    if flag is not None and total is not None and not flag and received < total:
        return None
    if flag is not None:
        return flag
    return received >= page_size if total is None else received < total


def _account_page(
    response: Any, page: int, page_size: int, received: int | None = None
) -> tuple[list[Mapping[str, Any]], bool, str | None] | None:
    """Return typed records, a more-pages flag and the next cursor.

    Return ``None`` for a response that cannot be trusted as a complete page:
    an unrecognised shape, a page advertising more results without a cursor,
    or an empty page that still claims more. A valid empty terminal page is
    kept, so a completed scan can prove there was no match.
    """
    if not isinstance(response, Mapping) or response.get("success") is False:
        return None
    result = response.get("result")
    records, cursor = _account_records(result)
    if records is None:
        return None
    if cursor is None:
        cursor = _account_string(response, *_ACCOUNT_CURSOR_KEYS)
    has_more = _account_has_more(
        result, response, page_size, (received or 0) + len(records)
    )
    if has_more is None or (has_more and (not cursor or not records)):
        # Contradictory pagination, no way to advance, or an empty page that
        # still claims more: none of these is a complete answer.
        return None
    return [item for item in records if isinstance(item, Mapping)], has_more, cursor


def _account_matches(
    records: list[Mapping[str, Any]],
    uuid: str,
    product_id: str,
    categories: frozenset[str],
) -> list[Mapping[str, Any]]:
    """Keep only exact UUID matches with agreeing product and category."""
    return [
        record
        for record in records
        if _account_string(record, "uuid") == uuid
        and _account_string(record, "productId", "product_id") == product_id
        and _account_string(record, "category") in categories
    ]


def _account_descriptor_matches(record: Mapping[str, Any]) -> bool:
    """Return whether a record's product and category name a known descriptor."""
    product_id = _account_string(record, "productId", "product_id")
    category = _account_string(record, "category")
    return bool(
        product_id and category and category in _categories_for_product_id(product_id)
    )


def _account_uuid_matches(
    records: list[Mapping[str, Any]], uuid: str
) -> list[Mapping[str, Any]]:
    """Keep exact UUID matches whose product resolves to a known descriptor.

    Without an advertised product ID the UUID alone cannot be checked against
    the BLE identity, so a record is only a candidate when its own product and
    category are registered. The authenticated probe still verifies it.
    """
    return [
        record
        for record in records
        if _account_string(record, "uuid") == uuid
        and _account_descriptor_matches(record)
    ]


def _account_page_matches(
    records: list[Mapping[str, Any]],
    uuid: str,
    product_id: str | None,
    categories: frozenset[str],
) -> list[Mapping[str, Any]]:
    """Return page matches for the advertised-product or UUID-only mode."""
    if product_id is None:
        return _account_uuid_matches(records, uuid)
    return _account_matches(records, uuid, product_id, categories)


def _account_is_ambiguous(matches: list[Mapping[str, Any]]) -> bool:
    """Return whether matches span more than one distinct device ID."""
    return (
        len({_account_string(record, "id", "devId", "deviceId") for record in matches})
        > 1
    )


def _account_customer_device(record: Mapping[str, Any]) -> CustomerDevice | None:
    """Build a cloud device from allowlisted, complete account-wide fields."""
    device_id = _account_string(record, "id", "devId", "deviceId")
    uuid = _account_string(record, "uuid")
    local_key = _account_string(record, "localKey", "local_key")
    category = _account_string(record, "category")
    product_id = _account_string(record, "productId", "product_id")
    if not all((device_id, uuid, local_key, category, product_id)):
        return None
    assert local_key is not None  # narrows the value for the length check
    if len(local_key) < _ACCOUNT_MIN_KEY_LENGTH:
        return None
    device = CustomerDevice(
        id=device_id,
        uuid=uuid,
        local_key=local_key,
        category=category,
        product_id=product_id,
        name=_account_string(record, "name", "deviceName") or "",
        product_name=_account_string(record, "productName", "product_name") or "",
        status=_account_status(record.get("status")),
        function={},
        status_range={},
        local_strategy={},
        support_local=False,
    )
    if sec_key := _account_string(record, "secKey", "sec_key"):
        device.sec_key = sec_key
    return device


class TokenRefreshListener(SharingTokenListener):  # type: ignore[misc]
    """Persist refreshed tokens back to config entry data."""

    def __init__(self, hass: HomeAssistant, data: dict[str, Any]) -> None:
        """Retain the Home Assistant instance and mutable token storage."""
        self._hass = hass
        self._data = data

    def update_token(self, token_info: dict[str, Any]) -> None:
        """Update stored token info when refreshed."""
        self._data.update(token_info)
        _LOGGER.debug("Token refreshed for Tuya BLE")


class HASSTuyaBLEDeviceManager:
    """Cloud connected manager of the Tuya BLE devices credentials."""

    def __init__(self, hass: HomeAssistant, data: dict[str, Any]) -> None:
        """Store cloud login data without starting an SDK connection."""
        if hass is None:
            raise ValueError("hass must not be None")
        self._hass = hass
        self._data = data
        self._manager: Manager | None = None
        self._account_lookup_failed = False
        self._last_cloud_error: str | None = None

    @property
    def account_lookup_failed(self) -> bool:
        """Whether the last UUID lookup failed while consulting the account."""
        return self._account_lookup_failed

    @property
    def last_cloud_error(self) -> str | None:
        """Return why the last cloud request failed, or None if it worked."""
        return self._last_cloud_error

    async def initialize(self) -> None:
        """Create tuya_sharing.Manager from stored token info."""
        token_info = self._data.get(CONF_TOKEN_INFO, {})

        self._manager = Manager(
            client_id=TUYA_CLIENT_ID,
            user_code=self._data.get(CONF_USER_CODE, ""),
            terminal_id=self._data.get(CONF_TERMINAL_ID, ""),
            end_point=self._data.get(CONF_ENDPOINT, ""),
            token_response=token_info,
            listener=TokenRefreshListener(self._hass, self._data),
        )

        await self._async_reload_device_cache()
        _LOGGER.debug(
            "Tuya BLE manager initialized, found %d devices",
            len(self._manager.device_map),
        )

    async def _async_reload_device_cache(self) -> None:
        """Reload the SDK device list, recording why it failed if it did."""
        assert self._manager is not None
        self._last_cloud_error = None
        # The SDK clears device_map before querying, so a failed reload
        # would otherwise discard records that are still usable on their own.
        cached_devices = dict(self._manager.device_map)
        try:
            await self._hass.async_add_executor_job(self._manager.update_device_cache)
        except ApiRequestException as err:
            self._manager.device_map.clear()
            self._manager.device_map.update(cached_devices)
            self._last_cloud_error = _classify_cloud_error(err.error_code)
            _LOGGER.warning(
                "Tuya cloud device list request failed (code=%s): %s",
                err.error_code,
                err.error_message,
            )
            return
        if not self._manager.device_map:
            self._last_cloud_error = CLOUD_ERROR_NO_DEVICES
            _LOGGER.warning(
                "Tuya cloud returned no devices for this account; no device "
                "can be matched until the app account is linked"
            )

    async def get_cloud_device_by_uuid(
        self,
        uuid: str,
        *,
        force_update: bool = False,
        product_id: str | None = None,
    ) -> CustomerDevice | None:
        """Return the raw cloud device matching a decoded BLE device UUID.

        An exact miss falls back to the account-wide device list. With an
        advertised product ID the candidate's product and category must agree;
        without one, the record's own product and category must name a known
        descriptor. An ambiguous home-scoped match is never handed to that
        fallback.
        """
        if self._manager is None:
            await self.initialize()

        if self._manager is None:
            raise ConfigEntryNotReady("Failed to initialize Tuya cloud manager")

        self._account_lookup_failed = False
        if force_update:
            await self._async_reload_device_cache()

        matches = [
            device
            for device in self._manager.device_map.values()
            if device.uuid == uuid
        ]
        if len({device.id for device in matches}) > 1:
            _LOGGER.warning("Multiple Tuya cloud devices match UUID %s", uuid)
            return None
        if matches:
            return matches[0]
        return await self._async_account_wide_device(uuid, product_id)

    async def get_device_credentials_by_uuid(
        self,
        uuid: str,
        *,
        force_update: bool = False,
        product_id: str | None = None,
    ) -> TuyaBLEDeviceCredentials | None:
        """Get cloud credentials matching a decoded BLE device UUID."""
        device = await self.get_cloud_device_by_uuid(
            uuid, force_update=force_update, product_id=product_id
        )
        if device is None:
            _LOGGER.warning("No Tuya credentials found for UUID %s", uuid)
            return None

        _LOGGER.debug("Retrieved credentials for Tuya UUID %s", uuid)
        return _build_credentials(device)

    async def _async_account_wide_device(
        self, uuid: str, product_id: str | None
    ) -> CustomerDevice | None:
        """Resolve an exact UUID miss through the authenticated account API."""
        manager = self._manager
        api = getattr(manager, "customer_api", None)
        repository = getattr(manager, "device_repository", None)
        if not callable(getattr(api, "get", None)) or repository is None:
            _LOGGER.debug("Account-wide device lookup is unavailable")
            return None
        categories: frozenset[str] = frozenset()
        if product_id is None:
            # A bound device can hide its product ID, but the exact UUID plus
            # a registered descriptor still bounds the candidate.
            _LOGGER.debug(
                "No product ID advertised, matching account-wide device list by UUID"
            )
        else:
            categories = await self._hass.async_add_executor_job(
                _categories_for_product_id, product_id
            )
            if not categories:
                _LOGGER.debug("No descriptor category matches the advertised product")
                return None
        deadline = time.monotonic() + _ACCOUNT_LOOKUP_TIMEOUT
        try:
            async with asyncio.timeout(_ACCOUNT_LOOKUP_TIMEOUT):
                if product_id is None:
                    # UUID-only matching resolves each record's own product
                    # against the descriptor registry during the scan; warm
                    # its cache off the event loop first so a cold registry
                    # cannot block on YAML I/O. Inside the guard so a failed
                    # cold read is recorded like any other lookup failure.
                    await async_setup_registry(self._hass)
                record = await self._async_scan_account_pages(
                    api, uuid, product_id, categories, deadline
                )
                if record is None:
                    return None
                _LOGGER.debug(
                    "Account-wide device %s/%s matched UUID",
                    _account_string(record, "productId", "product_id"),
                    _account_string(record, "category"),
                )
                return await self._async_build_account_device(record, repository)
        except TimeoutError:
            self._account_lookup_failed = True
            _LOGGER.debug("Account-wide device lookup timed out")
        except Exception:  # pylint: disable=broad-exception-caught
            # SDK errors can carry credentials; never echo or log them.
            self._account_lookup_failed = True
            _LOGGER.debug("Account-wide device lookup failed")
        return None

    async def _async_build_account_device(
        self, record: Mapping[str, Any], repository: Any
    ) -> CustomerDevice | None:
        """Turn one matched record into a device with complete cloud metadata."""
        device = _account_customer_device(record)
        if device is None:
            _LOGGER.debug("Malformed account-wide device record")
            return None
        if not await self._async_enrich_account_device(device, repository):
            # The account did hold this device, so the miss is a failed
            # lookup rather than proof of absence; let callers retry.
            self._account_lookup_failed = True
            return None
        return device

    async def _async_fetch_account_page(
        self,
        api: Any,
        page: int,
        seen: int,
        cursor: str | None,
        deadline: float,
    ) -> tuple[list[Mapping[str, Any]], bool, str | None] | None:
        """Fetch and parse one account page, or mark the lookup failed."""
        if time.monotonic() >= deadline:
            self._account_lookup_failed = True
            _LOGGER.debug("Account-wide device lookup deadline reached")
            return None
        params: dict[str, Any] = {"size": _ACCOUNT_PAGE_SIZE}
        if cursor:
            params["last_row_key"] = cursor
        response = await self._hass.async_add_executor_job(
            api.get, _ACCOUNT_DEVICES_PATH, params
        )
        parsed = _account_page(response, page, _ACCOUNT_PAGE_SIZE, seen)
        if parsed is None:
            self._account_lookup_failed = True
            _LOGGER.debug("Account-wide device response was invalid or incomplete")
        return parsed

    async def _async_scan_account_pages(
        self,
        api: Any,
        uuid: str,
        product_id: str | None,
        categories: frozenset[str],
        deadline: float,
    ) -> Mapping[str, Any] | None:
        """Scan bounded cursor pages, refusing ambiguous or incomplete answers."""
        seen = 0
        matches: list[Mapping[str, Any]] = []
        cursor: str | None = None
        for page in range(1, _ACCOUNT_MAX_PAGES + 1):
            parsed = await self._async_fetch_account_page(
                api, page, seen, cursor, deadline
            )
            if parsed is None:
                return None
            records, has_more, cursor = parsed
            seen += len(records)
            if seen > _ACCOUNT_MAX_RECORDS:
                self._account_lookup_failed = True
                _LOGGER.debug("Account-wide device list exceeded the record cap")
                return None
            matches.extend(_account_page_matches(records, uuid, product_id, categories))
            if _account_is_ambiguous(matches):
                _LOGGER.warning("Multiple Tuya cloud devices match UUID %s", uuid)
                return None
            if not has_more:
                break
        else:
            # Every scanned page asked for another one; the remainder cannot
            # be checked for duplicate UUIDs, so refuse instead of guessing.
            self._account_lookup_failed = True
            _LOGGER.debug("Account-wide device list exceeded the page cap")
            return None
        return matches[0] if matches else None

    async def _async_enrich_account_device(
        self, device: CustomerDevice, repository: Any
    ) -> bool:
        """Fill specifications and local strategy through the SDK repository."""
        for name in (
            "update_device_specification",
            "update_device_strategy_info",
            "update_device_report_type",
        ):
            method = getattr(repository, name, None)
            if not callable(method):
                return False
            try:
                await self._hass.async_add_executor_job(method, device)
            except Exception:  # pylint: disable=broad-exception-caught
                # SDK errors can carry credentials; never echo or log them.
                _LOGGER.debug("Account-wide device enrichment failed")
                return False
        if not (device.function and device.status_range and device.local_strategy):
            # A successful repository call may still leave the local schema
            # empty; refusing avoids credentials with unusable DP metadata.
            _LOGGER.debug("Account-wide device enrichment was incomplete")
            return False
        return True

    async def async_refresh(self) -> None:
        """Reload the cloud device list, e.g. for a device added after login."""
        if self._manager is None:
            await self.initialize()
            return
        await self._async_reload_device_cache()

    async def get_probe_candidates(
        self,
        advertised_uuid: str,
        product_id: str | None,
        *,
        allow_advertised_uuid: bool = False,
    ) -> tuple[int, Iterator[TuyaBLEDeviceCredentials]]:
        """Count hinted records and lazily build eligible credentials in order.

        With ``allow_advertised_uuid``, records carrying that UUID are eligible
        and come first, followed by records of ``product_id`` and then the
        other eligible records, each group ordered by device ID. If any
        same-UUID records are eligible, only they are counted, so unrelated
        records cannot hide them; the iterator still yields the remaining
        records as fallbacks. Without the flag, matching UUID records are
        excluded so the direct credential lookup owns them.

        The count can be smaller than the iterator because fallback records are
        not counted when a hint matches. The caller counts the full iterator for
        progress and stops probing at its own cap.

        Without a decoded identity (empty ``advertised_uuid``) a readable
        product ID is the only hint. It is unverified (bound bytes can be
        printable), so it never excludes a record: when eligible records have
        that product only they are counted, and the others are fallbacks probed
        within the caller's remaining slots. A hint that matches no eligible
        record is ignored and every record is counted.
        """
        if self._manager is None:
            await self.initialize()
        if self._manager is None:
            raise ConfigEntryNotReady("Failed to initialize Tuya cloud manager")
        configured = {
            entry.data.get(CONF_DEVICE_ID)
            for entry in self._hass.config_entries.async_entries(DOMAIN)
        }
        candidates = sorted(
            (
                device
                for device in self._manager.device_map.values()
                if _is_probe_candidate(
                    device,
                    advertised_uuid,
                    configured,
                    allow_advertised_uuid=allow_advertised_uuid,
                )
            ),
            key=lambda device: (
                not (allow_advertised_uuid and device.uuid == advertised_uuid),
                device.product_id != product_id,
                device.id,
            ),
        )
        count = len(candidates)
        if allow_advertised_uuid:
            same_uuid = sum(device.uuid == advertised_uuid for device in candidates)
            if same_uuid:
                count = same_uuid
        if not advertised_uuid and product_id is not None:
            matching = sum(device.product_id == product_id for device in candidates)
            count = matching or count
        return count, _iter_probe_credentials(candidates)

    @property
    def data(self) -> dict[str, Any]:
        """Return the stored configuration data."""
        return self._data


def _iter_probe_credentials(
    candidates: list[CustomerDevice],
) -> Iterator[TuyaBLEDeviceCredentials]:
    """Build lazily while isolating malformed metadata to its own cloud record."""
    for device in candidates:
        try:
            credentials = _build_credentials(device)
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.debug("Skipping malformed Tuya BLE probe candidate")
            continue
        yield credentials


def _extract_local_strategy(
    device: CustomerDevice,
    supported_codes: set[str],
) -> list[dict[str, Any]]:
    """Extract DP metadata for selected codes from the local strategy."""
    result: list[dict[str, Any]] = []
    for dp_id, strategy in (getattr(device, "local_strategy", None) or {}).items():
        code = strategy.get("status_code")
        config = strategy.get("config_item") or {}
        dp_type = config.get("valueType")
        if code not in supported_codes or not isinstance(dp_id, int) or not dp_type:
            continue
        result.append({
            "code": code,
            "dp_id": dp_id,
            "type": dp_type,
            "values": config.get("valueDesc"),
        })
    return result


def _extract_functions(device: CustomerDevice) -> list[dict[str, Any]]:
    """Extract writable function specifications with their BLE DP IDs."""
    return _extract_local_strategy(device, set(device.function or {}))


def _extract_status_range(device: CustomerDevice) -> list[dict[str, Any]]:
    """Extract readable status specifications with their BLE DP IDs."""
    return _extract_local_strategy(device, set(device.status_range or {}))


def _extract_full_status_range(device: CustomerDevice) -> list[dict[str, Any]]:
    """Extract every status specification, including the SDK-resolved report type."""
    status_range: dict[str, Any] = getattr(device, "status_range", None) or {}
    return [
        {
            "code": code,
            "type": getattr(spec, "type", None),
            "values": getattr(spec, "values", None),
            "report_type": getattr(spec, "report_type", None),
        }
        for code, spec in status_range.items()
    ]


def _extract_full_local_strategy(device: CustomerDevice) -> list[dict[str, Any]]:
    """Return the device's local strategy unfiltered, keyed by dp id.

    The runtime ``function``/``status_range`` lists drop every field but
    ``code``/``dp_id``/``type``/``values``, so they cannot explain why a data
    point decodes or scales the way it does. Persist the strategy as the cloud
    returned it, keeping ``statusFormat``, ``enumMappingMap`` and
    ``valueConvert``, which are what the DP value handlers actually read.
    """
    strategy: dict[int, dict[str, Any]] = getattr(device, "local_strategy", None) or {}
    return [{"dp_id": dp_id, **details} for dp_id, details in sorted(strategy.items())]


def capture_local_schema(device: CustomerDevice) -> dict[str, Any]:
    """Capture the device's complete local schema for later diagnostics.

    This is DP metadata only — it deliberately carries no credentials, so it is
    safe to persist alongside the config entry. ``captured_at`` records when the
    cloud answered, because the schema is a one-off snapshot and never
    refreshed by the integration.
    """
    return {
        "captured_at": dt_util.utcnow().isoformat(),
        "local_strategy": _extract_full_local_strategy(device),
        "status_range": _extract_full_status_range(device),
    }


# Allowlist for the cloud device snapshot: only product identity, version and
# capability metadata that diagnostics need. The sharing SDK builds the device
# straight from the raw API payload, which also carries identifying fields
# (``ip``, ``asset_id``, ``time_zone``, and potentially ``lat``/``lon`` or
# owner/user ids); anything not named here is dropped, so those can never
# reach the config entry or a diagnostics download.
_CLOUD_INFO_ALLOW: frozenset[str] = frozenset({
    "category",
    "firmware_version",
    "mcu_sw_version",
    "online",
    "product_id",
    "product_model",
    "product_name",
    "pv",
    "sub",
    "support_local",
    "sw_version",
})

# What an exported snapshot may contain: the allowlisted fields plus the
# capture timestamp and sec_key presence flag this module adds itself.
_CLOUD_INFO_EXPORT: frozenset[str] = _CLOUD_INFO_ALLOW | {
    "captured_at",
    "sec_key_present",
}

# Cloud field names that may carry the Security V2 key. The sharing SDK keeps
# the raw payload's key names, which have not been confirmed for this field.
_SEC_KEY_FIELDS: tuple[str, ...] = ("sec_key", "secKey")


_JSON_SCALARS = str | int | float | bool


def _is_json_scalar(value: Any) -> bool:
    """Return True for values JSON can represent directly."""
    return value is None or isinstance(value, _JSON_SCALARS)


def _cloud_sec_key(device: CustomerDevice) -> str | None:
    """Return the device's Security V2 key from the cloud record, if any."""
    for name in _SEC_KEY_FIELDS:
        value = getattr(device, name, None)
        if isinstance(value, str) and value:
            return value
    return None


def _cloud_ble_unlock_check(device: CustomerDevice) -> str | None:
    """Return the lock's validated cloud ``ble_unlock_check``, if it has one.

    Only locks report this status code. The value is a credential, so a
    malformed one is dropped without being logged.
    """
    status = getattr(device, "status", None)
    if not isinstance(status, Mapping) or CONF_BLE_UNLOCK_CHECK not in status:
        return None
    value = status[CONF_BLE_UNLOCK_CHECK]
    if is_valid_ble_unlock_check(value):
        return str(value)
    if value:
        _LOGGER.warning("Ignoring a malformed ble_unlock_check from the Tuya cloud")
    return None


def _redacted_shape(value: Any) -> str:
    """Describe a withheld value by its type and size, never its content."""
    if value is None:
        return "<redacted none>"
    if isinstance(value, bool):
        return "<redacted bool>"
    if isinstance(value, int | float):
        return "<redacted number>"
    if isinstance(value, str):
        return f"<redacted str, {len(value)} chars>"
    if isinstance(value, Mapping | list | tuple | set):
        return f"<redacted {type(value).__name__}, {len(value)} items>"
    return f"<redacted {type(value).__name__}>"


# Matches every string _redacted_shape returns, so a stored field map can be
# re-checked on export without trusting its contents.
_REDACTED_SHAPE = re.compile(r"<redacted [A-Za-z_]\w*(, \d+ (chars|items))?>")


def _is_exportable_field(key: str, value: Any) -> bool:
    """Allow allowlisted scalars and redaction descriptions, nothing else."""
    if key in _CLOUD_INFO_ALLOW and _is_json_scalar(value):
        return True
    return isinstance(value, str) and _REDACTED_SHAPE.fullmatch(value) is not None


def capture_cloud_fields(device: CustomerDevice) -> dict[str, Any]:
    """List every top-level field of the raw cloud record.

    Allowlisted scalar fields keep their value; every other field is shown by
    name with only its type and size, so diagnostics reveal which fields the
    cloud sends (for example whether a ``sec_key`` exists) without its content.
    """
    return {
        key: value
        if key in _CLOUD_INFO_ALLOW and _is_json_scalar(value)
        else _redacted_shape(value)
        for key, value in sorted(vars(device).items())
    }


def capture_cloud_info(device: CustomerDevice) -> dict[str, Any]:
    """Capture the allowlisted product/version fields the cloud reports.

    The sharing SDK builds the device from the raw API payload, so the field
    set is restricted to ``_CLOUD_INFO_ALLOW`` rather than denylisted — the
    raw payload also carries network/location identifiers that must not be
    persisted. Only scalars are kept so the entry stays JSON-safe. Whether the
    record carries a sec_key is kept as a flag; the key itself never is.
    ``fields`` names every raw field, with values only for allowlisted ones.
    """
    info: dict[str, Any] = {
        "captured_at": dt_util.utcnow().isoformat(),
        "sec_key_present": _cloud_sec_key(device) is not None,
        "fields": capture_cloud_fields(device),
    }
    for key, value in vars(device).items():
        if key not in _CLOUD_INFO_ALLOW:
            continue
        if _is_json_scalar(value):
            info[key] = value
    return info


def filter_cloud_info(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Strip a stored cloud snapshot down to the allowlisted export fields.

    Entries captured before the allowlist existed may carry identifying
    fields; filtering on export keeps a diagnostics download free of them
    without rewriting stored entry data. The ``fields`` map is re-checked so
    only allowlisted values and redaction descriptions survive.
    """
    filtered = {
        key: value
        for key, value in snapshot.items()
        if key in _CLOUD_INFO_EXPORT and _is_json_scalar(value)
    }
    fields = snapshot.get("fields")
    if isinstance(fields, Mapping):
        filtered["fields"] = {
            str(key): value if _is_exportable_field(str(key), value) else _REDACTED
            for key, value in fields.items()
        }
    return filtered


def _build_credentials(device: CustomerDevice) -> TuyaBLEDeviceCredentials:
    """Build Tuya BLE credentials from a cloud device."""
    return TuyaBLEDeviceCredentials(
        uuid=device.uuid,
        local_key=device.local_key,
        device_id=device.id,
        category=device.category,
        product_id=device.product_id,
        device_name=device.name,
        product_model=None,
        product_name=device.product_name,
        functions=_extract_functions(device),
        status_range=_extract_status_range(device),
        local_schema=capture_local_schema(device),
        cloud_info=capture_cloud_info(device),
        sec_key=_cloud_sec_key(device),
        ble_unlock_check=_cloud_ble_unlock_check(device),
    )
