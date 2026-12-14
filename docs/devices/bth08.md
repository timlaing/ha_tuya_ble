# BTH08 Smart Meat Thermometer (`swtz` / `o3nnpkat`)

Ported from [ha-tuya-ble/ha_tuya_ble#372](https://github.com/ha-tuya-ble/ha_tuya_ble/pull/372).
Descriptor: `custom_components/tuya_ble/device_descriptors/swtz_o3nnpkat.yaml`.
See also [Supported devices](../../SUPPORTED_DEVICES.md) and the
[category summary](../../README.md#supported-device-categories).

## Controls and readings

- Six probe temperatures (DPs 2–5, 28, 29; 0.1 resolution in the reported
  unit, °C or °F following DP 17) and six target temperatures
  (DPs 10–13, 36, 37; −30–300 °C, 1 °C step).
- Six countdowns in minutes (DPs 24–27, 40, 41; 0–1440, 1-minute step).
  Zero means expired or stopped.
- Battery percentage (DP 1), battery state (DP 14) and a °C/°F
  display-unit selector (DP 17); probe temperatures follow DP 17.
- Targets and countdowns remain unknown until the device reports them;
  setting a value that has never reported does not by itself make it known.

## Probe availability

Probe availability follows DP 16's presence bitmap: bits 0–5 identify
slots 1–6. Before DP 16 first reports, a temperature report makes that
probe available; malformed presence data makes probes unavailable.
Countdowns follow their probe's presence.

## Alarms

| Datapoint | Purpose                                                |
| --------- | ------------------------------------------------------ |
| DP 22     | Countdown alarm bitmap (bits 0–5 = slots 1–6)          |
| DP 23     | Target-temperature alarm bitmap (bits 0–5 = slots 1–6) |
| DP 44     | Silence alarm command: write `false`                   |

Each bitmap has six binary sensors. They follow the device's alarm
reports, not a local temperature comparison, and remain unknown until
their bitmap is reported in the current connection session.

**Silence alarm** stops the current buzzer without preventing a later
alarm. DP 44 is not a reported switch state or a physical-button event;
an alarm clearing does not identify how it was acknowledged.

## Limitations

- Other alarm slots use the inferred six-bit layout.
- Simultaneous alarms and whether one silence command clears multiple
  alarms are not established by the mapping.
- Reported countdown values above 1440 remain unexplained and are not
  clamped.
