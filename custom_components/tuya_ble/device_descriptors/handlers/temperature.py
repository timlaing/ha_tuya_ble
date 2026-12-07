"""Probe temperature handlers for cooking and grill thermometers.

An unplugged thermometer probe keeps reporting its temperature data point,
but with a sentinel value instead of a reading: ``+/-655350`` raw, which is
``+/-65535.0`` degrees at the usual 0.1 degree scale. Other values outside a
physically plausible probe range are equally unusable, for example a probe
that is shorted or not seated. Both are shown as ``0`` so a history graph
keeps a usable Y axis, while normal signed readings -- including below-zero
ones -- are kept.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...sensor import TuyaBLESensor

# The unplugged-probe sentinel in degrees, after applying the coefficient.
PROBE_DISCONNECTED = 65535.0
# Plausible probe range in degrees Celsius. Outside it a reading is not a
# temperature the probe can actually measure.
PROBE_MIN = -100.0
PROBE_MAX = 1000.0


def probe_temperature(sensor: TuyaBLESensor) -> None:
    """Read a probe temperature, showing 0 for absent or impossible readings."""
    datapoint = sensor.device.datapoints[sensor.dp_id]
    value = datapoint.value if datapoint is not None else None
    if not isinstance(value, int) or isinstance(value, bool):
        return
    temperature = value / sensor.coefficient
    if (
        abs(temperature) == PROBE_DISCONNECTED
        or not PROBE_MIN <= temperature <= PROBE_MAX
    ):
        temperature = 0.0
    sensor.set_native_value(temperature)
