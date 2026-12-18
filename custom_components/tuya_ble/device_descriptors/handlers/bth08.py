"""BTH08-layout probe presence and countdown handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...tuya_ble import TuyaBLEDataPointType

if TYPE_CHECKING:
    from ...devices import TuyaBLEProductInfo
    from ...number import TuyaBLENumber
    from ...sensor import TuyaBLESensor

# Countdown DP ids report through the matching probe temperature DP.
_TEMPERATURE_DP_BY_COUNTDOWN_DP = {24: 2, 25: 3, 26: 4, 27: 5, 40: 28, 41: 29}
_PROBE_BIT_BY_TEMPERATURE_DP = {2: 0, 3: 1, 4: 2, 5: 3, 28: 4, 29: 5}
# Longest countdown the cloud schema allows, in minutes.
_COUNTDOWN_MAX = 1440


def is_probe_available(
    entity: TuyaBLESensor | TuyaBLENumber, product: TuyaBLEProductInfo
) -> bool:
    """Use DP16 presence, falling back to a temperature report before it.

    DP16 is a one-byte raw presence bitmap whose bits 0-5 identify probe
    slots 1-6. Before its first report, a probe with a temperature report is
    available. Malformed presence data makes the probe unavailable.
    """
    del product  # The handler signature carries the product for every platform.
    temperature_dp = _TEMPERATURE_DP_BY_COUNTDOWN_DP.get(entity.dp_id, entity.dp_id)
    presence = entity.device.datapoints[16]
    if presence is None:
        temperature = entity.device.datapoints[temperature_dp]
        return (
            temperature is not None
            and temperature.dp_type == TuyaBLEDataPointType.DT_VALUE
        )
    if presence.dp_type != TuyaBLEDataPointType.DT_RAW:
        return False
    value = presence.value
    if not isinstance(value, (bytes, bytearray)) or len(value) != 1:
        return False
    return bool(value[0] & (1 << _PROBE_BIT_BY_TEMPERATURE_DP[temperature_dp]))


def countdown_minutes(entity: TuyaBLENumber, product: TuyaBLEProductInfo) -> int | None:
    """Read a countdown, treating values outside the schema range as unknown.

    Slots report arbitrary values such as 65369 although the schema allows
    0-1440 minutes. A value the device has not reported itself is unknown too.
    """
    del product  # The handler signature carries the product for every platform.
    datapoint = entity.device.datapoints[entity.dp_id]
    if datapoint is None or not datapoint.report_revision:
        return None
    if datapoint.dp_type != TuyaBLEDataPointType.DT_VALUE:
        return None
    value = datapoint.value
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not 0 <= value <= _COUNTDOWN_MAX:
        return None
    return value
