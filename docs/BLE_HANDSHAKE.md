# Tuya BLE handshake variants and failure stages

<!-- cspell:ignore btsnoop HCI hci snoop -->

Classic A201 devices (protocol 2/3) use the protocol-3 three-request
handshake: DEVICE_INFO (`0x0000`) with the login key, PAIR (`0x0001`) with the
session key derived from the reply, and the status query (`0x0003`). This page
documents the frame variants setup tries for such a device and what the stage a
probe stopped at means. FD50 protocol-4 handling is in
[PROTOCOL_4.md](PROTOCOL_4.md).

## Handshake shapes

The frame marker is the high nibble of the first fragment's version byte
(`0x30` for protocol 3, `0x20` for protocol 2, `0x40` for protocol 4). Only the
DEVICE_INFO frame's marker and payload are affected by the connection profile;
PAIR and the status query use the protocol version the device reported in its
DEVICE_INFO reply.

| Profile  | DEVICE_INFO marker                                     | DEVICE_INFO payload | What it changes                                 |
| -------- | ------------------------------------------------------ | ------------------- | ----------------------------------------------- |
| default  | from the advertisement (`0x30` on a protocol-3 record) | empty               | The protocol's own frame                        |
| `v2_20`  | `0x20`                                                 | empty               | The protocol-2 marker only                      |
| `v2_app` | `0x20`                                                 | `00 f3`             | The marker plus the Tuya app's receive capacity |

- `v2_app` announces 243 bytes (`0xF3`) because that is the Tuya app's hardcoded
  receive capacity, regardless of the negotiated ATT MTU. It does not negotiate
  a larger MTU: the frame is still sent in 20-byte fragments.
- On a classic device every other profile sends an empty DEVICE_INFO payload.
  Protocol 4 fills it with the selected safe capacity instead.
- These variants use the classic login (security flags 4/5) unless the product
  descriptor forces the SecKey login. A classic A201 record cannot announce
  the Security V2 channel, but some classic firmware still expects the
  flags-14/15 login keyed with the cloud `sec_key` (#257); for such a product
  only that login is tried, on the same bounded frame shapes, and a missing
  `sec_key` stops verification before any connection is attempted.

Setup tries the shapes in a fixed order, each on its own fresh connection:
default, then `v2_app`, then `v2_20` (`CLASSIC_CONNECTION_PROFILES`). A shape is
saved with the credentials only after the same authenticated read as any other
probe: an encrypted DEVICE_INFO reply, an accepted PAIR, and a status report
containing a mapped datapoint. An explicit pair refusal ends the search,
because the device decrypted the request and refused this identity; another
frame shape cannot make the same keys match. The set is deliberately fixed and
small so a silent device is never asked to try profile after profile, which
keeps its wrong-key counter bounded.

## Failure stages

Each attempt records the furthest stage it reached (`ProbeStage`). Setup picks
its message from the furthest stage of all attempts.

| Stage             | Meaning                                                                                                                                                                         |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ineligible`      | The advertisement could not be decoded or advertises an unbound classic identity, it is a protocol-4 device, or no datapoint mapping exists for the product. Nothing was tried. |
| `credentials`     | The pairing request could not be built from the stored credentials (for example an over-long identity). No I/O was attempted.                                                   |
| `connect`         | No connection: the device was not found, out of range, a proxy was unavailable, or the previous probe's cleanup was not confirmed.                                              |
| `notify`          | Connected, but subscribing to notifications or configuring the fragment capacity failed.                                                                                        |
| `device_info`     | DEVICE_INFO got no usable reply: the device stayed silent, the login key did not decrypt it, or the reply was malformed.                                                        |
| `missing_sec_key` | The login needs a `sec_key` the cloud record does not carry, so no connection was attempted (the app login can fetch the matching key pair).                                    |
| `unbound`         | The encrypted DEVICE_INFO reply reports that the device is not bound to an account. The probe stops before any pair request.                                                    |
| `unsupported`     | The DEVICE_INFO reply reports a protocol version other than 3 or 4.                                                                                                             |
| `pair`            | PAIR was sent but no reply arrived before the deadline or a disconnect. This is not a refusal.                                                                                  |
| `pair_rejected`   | The device answered PAIR with a result other than `0` (accepted) or `2` (already paired). It decrypted the request and refused this identity.                                   |
| `status`          | PAIR was accepted, but the status query was not accepted or answered. On protocol 3 the acknowledgement is required; protocol 4 may report datapoints without it.               |
| `datapoints`      | The status query was accepted, but no report containing a mapped datapoint arrived before the probe's overall deadline (12 seconds).                                            |

The probe outcome is separate from the stage: `matched` requires all of the
above, `retryable` covers timeouts and silent disconnects (so a caller can retry
the identity once before advancing), `rejected` is only an explicit pair
refusal, and `inconclusive` is everything else. Neither failure outcome proves
that the credentials match.

## Disconnect versus a device error code

When a request waits for its reply, the integration registers a future for that
packet's sequence number. If the link drops first, `_cancel_pending_responses()`
fails every pending future with `TuyaBLEConnectionLostError` ("BLE connection
lost before the device responded"). The device never sent a result: the
disconnect cancelled the wait, and the debug log names the pending command,
e.g. `FUN_SENDER_DEVICE_INFO`. `TuyaBLEConnectionLostError` subclasses
`TuyaBLEDeviceError`, so existing handlers still catch it, but its message must
not be read as a device-reported error. Older logs instead show
"BLE device returned error code 0" for the same event; treat that as "the
request was abandoned locally" and inspect the link or the keys. The same
sentinel is raised locally for other client-side failures, such as no connected
client, a missing login or session key, an unusable local key, or an
unsupported command.

A real device error is a non-zero result byte in a response: the PAIR result
(`0` accepted, `2` already paired, anything else refused), the status result, or
a protocol-4 write result. It surfaces as `TuyaBLEDeviceError(<code>)`, and in a
probe an explicit PAIR refusal becomes `pair_rejected` / `rejected`. A reply that
never arrives instead times out (`RESPONSE_WAIT_TIMEOUT`, 60 seconds at runtime;
the probe's overall deadline is 12 seconds) or is cancelled by the disconnect,
which the probe reports as `retryable`, not `rejected`.

## Evidence for a device that drops right after DEVICE_INFO

Please provide:

1. **A debug log** covering the setup attempt, with
   `custom_components.tuya_ble: debug` (and its sub-loggers) enabled. The
   integration never logs keys, so the log can be attached as-is; trim
   unrelated Home Assistant entries.
2. **An app-side HCI snoop / btsnoop capture from Smart Life.** On Android,
   enable _Bluetooth HCI snoop log_ in the developer options, reproduce the
   operation in Smart Life (add or connect the device), then retrieve the
   `btsnoop_hci.log` (for example from an `adb bugreport`). This shows what the
   app sends and how the device answers on the connection that succeeds, which
   the Home Assistant log cannot see. Snooping records all Bluetooth traffic
   while enabled: turn it off afterwards and share only the relevant window.
3. **The device identity**: category and product ID, model, firmware version,
   and the protocol version from the advertisement.
4. **What you did and what happened**: the exact app action or setup step, the
   error shown, whether Smart Life can still control the device, and which
   adapter or Bluetooth proxy Home Assistant used.
