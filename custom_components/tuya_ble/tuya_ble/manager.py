"""Abstract device manager for Tuya BLE credentials."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import logging
from typing import Any

from .const import (
    MAX_DEVICE_ID_LENGTH,
    MAX_UUID_LENGTH,
    ConnectionProfile,
    SecurityMode,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class TuyaBLEDeviceCredentials:
    """Credentials needed to connect to a Tuya BLE device."""

    uuid: str = field(repr=False)
    local_key: str
    device_id: str = field(repr=False)
    category: str
    product_id: str
    device_name: str | None
    product_model: str | None
    product_name: str | None
    functions: list[Any] | None = None
    status_range: list[Any] | None = None
    local_schema: dict[str, Any] | None = None
    cloud_info: dict[str, Any] | None = None
    connection_profile: ConnectionProfile | None = None
    sec_key: str | None = field(default=None, repr=False)
    ble_unlock_check: str | None = field(default=None, repr=False)
    # The verified login channel. None keeps the original rule: a stored
    # sec_key selects Security V2.
    security_mode: SecurityMode | None = None
    # The advertised protocol version the profile was verified against.
    # Runtime needs it to rebuild the same handshake without an advertisement.
    protocol_version: int | None = None
    # Loaded from the product descriptor for setup and each runtime session.
    status_handshake: bool = False

    @property
    def login_sec_key(self) -> str | None:
        """Return the sec_key the login uses.

        A verified classic login leaves the stored key unused, so a later
        Reconfigure can still verify Security V2.
        """
        if self.security_mode is SecurityMode.CLASSIC:
            return None
        return self.sec_key

    def __str__(self) -> str:
        return (
            "uuid: xxxxxxxxxxxxxxxx, "
            "local_key: xxxxxxxxxxxxxxxx, "
            "device_id: xxxxxxxxxxxxxxxx, "
            f"sec_key: {'xxxxxxxxxxxxxxxx' if self.sec_key else None}, "
            "ble_unlock_check: "
            f"{'xxxxxxxxxxxxxxxx' if self.ble_unlock_check else None}, "
            f"category: {self.category}, "
            f"product_id: {self.product_id}, "
            f"device_name: {self.device_name}, "
            f"product_model: {self.product_model}, "
            f"product_name: {self.product_name}"
        )


class AbstractTuyaBLEDeviceManager(ABC):
    """Abstract manager of the Tuya BLE devices credentials."""

    @abstractmethod
    async def get_device_credentials(
        self,
        address: str,
    ) -> TuyaBLEDeviceCredentials | None:
        """Get stored runtime credentials for a BLE address."""

    @staticmethod
    def check_and_create_device_credentials(
        uuid: str | None,
        local_key: str | None,
        device_id: str | None,
        category: str | None,
        product_id: str | None,
        device_name: str | None,
        product_model: str | None,
        product_name: str | None,
    ) -> TuyaBLEDeviceCredentials | None:
        """Checks and creates credentials of the Tuya BLE device.

        The pairing request packs uuid + local_key + device_id into a fixed
        44-byte frame, so over-long values are rejected here rather than
        producing a frame the device silently drops.
        """
        if not (uuid and local_key and device_id and category and product_id):
            return None
        if len(uuid) > MAX_UUID_LENGTH or len(device_id) > MAX_DEVICE_ID_LENGTH:
            _LOGGER.warning(
                "Rejecting device credentials with out-of-range uuid (%d > %d) or "
                "device_id (%d > %d) length",
                len(uuid),
                MAX_UUID_LENGTH,
                len(device_id),
                MAX_DEVICE_ID_LENGTH,
            )
            return None
        return TuyaBLEDeviceCredentials(
            uuid,
            local_key,
            device_id,
            category,
            product_id,
            device_name,
            product_model,
            product_name,
        )
