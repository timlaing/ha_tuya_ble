"""Pool Skimmer V1T (ycjqr / etyv1vi5) cleaning switch handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...tuya_ble import TuyaBLEDataPointType

if TYPE_CHECKING:
    from ...entity import TuyaBLEProductInfo
    from ...switch import TuyaBLESwitch

# DP 3 is the work mode: 0 = auto, 1 = manual. Writing auto resumes cleaning.
_MODE_DP = 3
# DP 4 is the direction control; 4 ("stop") toggles pause/run, like the
# pause button of the remote, so it must only be sent while running.
_DIRECTION_DP = 4
_DIRECTION_STOP = 4
# DP 5 enum reports the real run state: 2 = cleaning, 1 = paused.
_RUN_STATE_DP = 5
_RUNNING_VALUE = 2


def cleaning_running(
    switch: TuyaBLESwitch, _product: TuyaBLEProductInfo
) -> bool | None:
    """Return whether the skimmer reports cleaning on its run-state DP."""
    datapoint = switch.device.datapoints[_RUN_STATE_DP]
    if datapoint is None or datapoint.value is None:
        return None
    return int(datapoint.value) == _RUNNING_VALUE


def set_cleaning(
    switch: TuyaBLESwitch, _product: TuyaBLEProductInfo, value: bool
) -> None:
    """Start or pause cleaning, idempotently.

    Turning on writes work-mode auto (DP 3 = 0); turning off sends the
    direction stop toggle (DP 4 = 4). No command is sent when the reported
    state already matches, because the stop command toggles pause/run and
    sending it while paused would start the skimmer instead of stopping it.
    """
    running = cleaning_running(switch, _product)
    if value:
        if running is not True:
            switch.send_dp_value(_MODE_DP, TuyaBLEDataPointType.DT_ENUM, 0)
    elif running is True:
        switch.send_dp_value(
            _DIRECTION_DP, TuyaBLEDataPointType.DT_ENUM, _DIRECTION_STOP
        )
