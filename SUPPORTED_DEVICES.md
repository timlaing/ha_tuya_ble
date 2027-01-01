# Supported devices

<!-- cspell:ignore dxkj ZNXGY -->

## Research subsets (#181)

- **Yieryi BLE-YL01 (`sh/v1jqz5cy`)**: read-only TDS, temperature, battery, pH, EC, ORP, chlorine and salinity. Gateway-schema-backed. No calibration, thresholds, backlight, actions or enum writes.
- **HCT-626 (`sfkzq/smd9kj1n`)**: read-only valve and smart-weather BOOL reports, weather-delay remaining and runtime/spray-time sensors. Gateway-schema-backed. No valves/switches, timers, battery-scale guesses, schedules or enum writes.
- **KC8B105 (`gcj/7yr5iwga`) remains unsupported**: missing DP types/scales; no sibling mower profile or provisioning changes.

Entities require matching reported types at platform setup. See [evidence and every omission](docs/research-device-subsets.md).

## Fingerbots (category_id `szjqr`)

- **Fingerbot** (product_ids `ltak7e1p`, `y6kttvd6`, `yrnk7mnn`, `nvr2rocq`, `bnt7wajf`, `rvdceqjh`, `5xhbk964`): original device, powered by CR2 battery.
- **Fingerbot Plus** (product_ids `blliqpsj`, `ndvkgsrm`, `yiihr7zh`, `neq16kgd`, `6jcvqwh0`, `riecov42`, `h8kdwywx`): has sensor button for manual control and program support.
- **CubeTouch 1s** (product_id `3yqdo5yt`): built-in battery with USB type C charging.
- **CubeTouch II** (product_id `xhf790if`): built-in battery with USB type C charging. Uses legacy key derivation (#311).
- **Nedis SmartLife Finger Robot** (product_id `yn4x5fa7`).
- **Finger Robot CBF02V2** (product_id `bo25vaxy`, sold as KKmoon): Click/Switch mode (DP 2), switch (DP 1, in both modes), push button and hold time 0.3–10 s (DPs 1/3, Click mode), up/down position 0–30 (DPs 4/5), battery (DP 8) and an **Invert switch status** button (DP 102) that flips the on/off indication without moving the arm. The switch reads and writes DP 1 inverted, as tested by the owner; if your unit shows the wrong state, press Invert switch status once. No program, reverse-position or charge-status entities: the device has only two modes, and charge status (DP 7) was never reported by the CR2-powered test unit. Auto adjustment (DP 101) is not exposed.
- **Luminea ZX-5816 Fingerbot** (product_id `knp8dybt`): push button (DP 1), mode select (DP 2) with only the app's "click" mode verified, hold time 0.3–10 s (DP 3), up/down position 0–30 % (DPs 4/5) and battery (DP 8). No switch or program entities: the rest of the mode enum is unknown.

Programming (series of actions) is implemented for Fingerbot Plus. Exposed entities: Program (switch), Repeat forever, Repeats count, Idle position, and Program (text). Format: `position[/time];...` where position is in percent, optional time is in seconds.

## Fingerbot Plus / Switch Robot (category_id `kg`)

- **Fingerbot Plus** (product_ids `mknd4lci`, `riecov42`, `6jcvqwh0`): uses kg DP IDs. `mknd4lci` and `riecov42` use legacy key derivation (#311); the `szjqr` registration of `riecov42` is not marked.
- **Fingerbot Touch** (product_id `bs3ubslo`): two independent capacitive touch channels, each controlled by one switch. In **Switch** mode, the switch sends ON and OFF to the device. In **Push** mode, ON sends one press and Home Assistant returns the switch to OFF after the configured touch duration. Each channel has its own mode, touch duration, double-tap interval, touch input, and switch inversion settings. OFF touch duration is available in Switch mode. The device reports battery percentage.
- **Switch Robot** (product_id `4ctjfrzq`): switch (DP 1), battery (DP 105) and charging state (DP 118).
- **Simart Akilli Parmak** (product_id `gnpbj0bq`): battery (DP 105), push button (DP 108), down/up position (DPs 102/106), hold time (DP 103), Push/Switch mode (DP 101), switch (DP 1), and manual control (DP 107). Uses the verified Fingerbot Touch reconnect handling to tolerate duplicate notification fragments and stale clients. DP 104 is an enum, so no reverse-position switch is exposed; no program controls or Program mode are offered because DP 109 is absent. Other undocumented datapoints remain unmapped. Based on the reporter-tested descriptor and reconnect fix in #148, with the unverified Program mode omitted.

## Temperature and humidity sensors (category_id `wsdcg`)

- Soil moisture sensor (product_id `ojzlzzsw`).
- Bluetooth Temperature Humidity Sensor (product_ids `iv7hudlj`, `jm6iasmb`, `vlzqwckk`, `tr0kabuq`).
- Soil Thermo-Hygrometer (product_id `tv6peegl`).
- **SS302 Temperature Humidity Sensor** (product_id `6lbesej0`): temperature (DP 1, tenths of a degree), humidity (DP 2) and battery (DP 4). No calibration or temperature-unit entities, because the source mapping deliberately left them out.
- **TH05 / TH05F Temperature Humidity Sensor** (product_ids `vyfoip9h`, `1jvidcsf`): temperature (DP 1, tenths of a degree), humidity (DP 2) and battery (DP 4), a disabled-by-default °C/°F select (DP 9) that the temperature sensor follows, and disabled-by-default temperature (DP 23, −2.0 to 2.0 °C) and humidity (DP 24, −10 to 10 %) calibration. DP layout from the tuya-local TH05-BLE definition.
- **RainPoint TCS024B Soil Moisture Sensor** (product_id `j5mynqs3`): soil temperature (DP 1, whole degrees Celsius), soil moisture (DP 2) and battery percentage (DP 4). DP layout from the Tuya cloud schema and the tuya-local TCS024B definition. The cloud schema claims one decimal for DP 1; it is mapped unscaled, as tuya-local does, because the cloud reported 14 for an outdoor soil reading. No °C/°F select: this product's cloud schema has no DP 9.
- **Luminea Home Control ZX-7662** (product_id `2u2pufry`, advertised as TH05): temperature (DP 1, tenths of a degree), humidity (DP 2) and battery (DP 4), and a disabled-by-default °C/°F select (DP 9) that the temperature sensor follows. DP layout from the device's cloud schema; verified on two devices. DPs 23 and 24 stay unmapped because the schema has no metadata for them.
- **Temperature Humidity Sensor** (product_id `ccqhvfjx`): temperature (DP 1, tenths of a degree), humidity (DP 2) and battery (DP 4), from the reporter's BLE debug logs. DPs 9, 23 and 24 stay unmapped because their meaning is unconfirmed.

## Luminance sensors (category_id `ldcg`)

- **Brightness Thermometer (BLE Version)** (product_id `nbb3feq2`): illuminance (DP 2, lx), temperature (DP 6, tenths of a degree), humidity (DP 7, tenths of a percent) and battery (DP 4). DP layout from the device's cloud schema; verified on a real device. DP 9 (brightness sensitivity, a 10–100 lx setting) stays unmapped.

- **RV Tank Sensor Monitor** (product_id `vsa5hkds`): an ultrasonic tank level sensor that Tuya files under this category. Distance from the sensor to the liquid surface (DP 2, mm; the cloud schema names it `bright_value`, range 0-4000). It is the only data point the device reports; verified on a real device.

## CO2 sensors (category_id `co2bj`)

- CO2 Detector (product_id `59s19z5m`): bitmap alarm switches.
- **XZ-JCO01 CO2 Detector** (product_id `wmb2xzj6`): the `59s19z5m` layout, which the reporter of ha-tuya-ble/ha_tuya_ble#317 uses unchanged. No cloud schema has been captured.

## Wireless buttons (category_id `wxkg`)

- **Arlec Smart Button SG022HA** (product_id `kpzc6pm8`).
- **Arlec Smart Button ZG101Z** (product_id `ja5osu5g`).

Battery percentage (DP 10) and single/double-click/long-press events (DP 1).
The descriptors accept only the verified gateway strings `single_click`,
`double_click` and `long_press`; no BLE enum order is inferred from those names.
Based on ha-tuya-ble/ha_tuya_ble#228 and make-all/tuya-local#1828/#3153.
The first DP 1 report after setup or a physical disconnect is a silent baseline,
preventing an initial status from triggering automations. Subsequent identical
click reports each emit. A device that sends a click instead of an initial status
can lose that first click, especially if it disconnects between presses.
The wire protocol does not label status snapshots separately from live presses.
Existing Fingerbot bus events are unaffected. The C-014S lock now has a DP24
doorbell event; other lock doorbell mappings await device evidence.

## Smart Locks (category_id `ms`)

- Smart Lock (product_ids `ludzroix`, `isk2p555`, `uamrw6h3`, `sidhzylo`, `mqc2hevy`, `a6nttc41`, `okkyfgfs`, `k53ok3u9`). Supports lock/unlock, alarm events, door status, and per-device unlock tracking (BLE, fingerprint, password, card, phone remote, dynamic code).
- Unnamed lock (product_id `bvclwu9b`). Lock/unlock on DP 47 from the `_category_ms.yaml` default, plus battery, door status and lock alarm status.
- Bluetooth Cabinet Lock (`gumrixyt`, experimental, #220, #263). The firmware's numbered cloud schema has no DP 40 or 47: battery on DP 8, low-battery alarm on DP 21, the automatic-lock setting on DP 33, and the passwordless key pair on DP 60/61. Commands activate a one-time key on DP60 and wait for a fresh successful reply before sending DP61 separately. Replies carry no request identifier, so a delayed reply for the same member cannot be told apart from the current one; replies left by an abandoned attempt are drained before the next sequence. Unlocking physically released the reporter's cabinet latch with this sequence; the latch automatically returns to the locked position. Open uses the same unlock sequence. Hardware validation covers one device. The lock state stays unknown because no bolt report is known. DP 60/61 values are redacted. The device does not answer status requests, so on-demand status polling is not recommended.
- Smart Lock (product_id `boamwzo9`). No DP 46/47 lock motor: DP 33 (cloud `automatic_lock`) is the lock state, read and written with the shared automatic-lock handlers. Unlock leaves the lock in free passage until it is locked again; it does not relock by itself. Plus the automatic-lock switch, battery, lock alarm and per-method unlock counters (disabled by default). The DP 60/61 passwordless key pair is not mapped.
- AppLoki N1 Fingerprint Door Handle (`2cpoglg6`, #347). Battery on DP 8, fingerprint-unlock record on DP 12, lock alarm on DP 21, beep volume on DP 31, the automatic-lock setting on DP 33, and lock/unlock through the passwordless key pair on DP 60/61, instead of the `ms` category-default DP 47 command; Open sends the same unlock command because there is no separate open DP. DP 60/61 values are redacted. The lock state stays unknown because DP 61 carries the command, not a bolt report; DP 28 and DP 47 are not mapped.
- TenixLox KB150A (product_id `0binhnjg`). Lock/unlock on DP 47, plus battery, alarm events and the lock motor-state switch.
- Pulido P13 (product_id `kdq0tdbz`, when reported as category `ms`). Lock/unlock on DP 47, plus alarm events and the lock motor-state switch. Units reporting `jtmspro` use the separate descriptor below.

Additional products:

- Pulido PLD_P130 (`0qxp5u7s`): lock, held-open passage unlock, momentary Open/button, passage switch, battery and fingerprint/Bluetooth diagnostics. Uses shared lock handlers; state remains unknown until reported.
- Pirnar Securosmart (`uyf1ewof`): read-only battery, fingerprint/Bluetooth user numbers, motor, hijack and automatic-lock diagnostics. No commands: supplied DP6 is RAW, not the BOOL used by the source patch.
- Lock P1 (`7a4xvbtt`), Foxgard (`99gv5nmz`), BSTUOKEY Invisible Lock (`kpn4zaf7`) and Guard Dog BS_PLD01 (`wgv4haro`): metadata only, no mapped control or state until product-specific BLE evidence is available. Primebras Athenas (`6fibxtph`) units reporting `ms` keep the metadata registration; units reporting `jtmspro` use the descriptor below.

## Smart Locks (category_id `jtmspro`)

- **Tuya 291Y Smart Lock** (`jc9nsr2y`): battery, DP46 lock and timestamped DP71 unlock buttons, DP47 motor-state binary sensor, automatic locking and delay, language and volume. Original descriptor hardware-tested on v2.11.0; revised descriptor observed at startup, but command and enum writes have not been independently repeated. DP47 can be absent at startup/reconnect; cached state is not proof of physical bolt position. No native lock entity or alarm/fingerprint event mappings.

- Raycube K7 Pro+ (product_id `xicdxood`).
- LA-01 Smart lock (product_id `oyqux5vv`).
- A1 PRO MAX (product_id `rlyxv7pe`).
- B16 (product_id `ajk32biq`).
- Smart Cylinder Lock (product_ids `z7lj676i`, `hs21i377`).
- CentralAcesso (product_id `ebd5e0uauqx0vfsp`).
- HU06 Smart Lock (product_id `stugc8dl`).

Supports lock/unlock, alarm events, fingerprint/card/password unlock tracking, and battery status.

New descriptors (see [DP evidence](docs/PRIMARY_LOCKS.md)):

- **EL605A Knob Lock** (`2hmqh0ty`): battery and empty-RAW DP71 unlock button. Lock state is deferred until this model's redacted schema confirms its numeric state DP.
- **K10plus-lock** (`3jblysur`, #376): battery (DP 8), with the classic login forced even when a cloud `sec_key` is present; the FD50 handshake profile follows the advertisement. No lock or unlock entity is exposed.
- **Smart Key Box FP** (`1lwmryrn`): key safe with fingerprint reader. Battery (DP8), last fingerprint ID (DP12), lock alarm (DP21) and an empty-RAW DP71 unlock button following the EL605A pattern. No bolt-state DP exists in the schema; DP19 (`unlock_ble`) is reported but not mapped.
- **8052F66 Smart Lock** (`dappsdq4`): DP33 automatic-lock mode (Lock/Unlock), timestamped DP71 **Open**, battery, alarm, last-used user IDs, automatic-lock switch, auto-lock delay (5–20 s), volume and verification mode. The lock state is the automatic-lock mode, not a temporary physical handle release.
- **8052F Handle Lock** (`houvhl93`): DP33 automatic-lock mode (Lock/Unlock), timestamped DP71 **Open**, battery, raw alarm code, last-used user IDs (disabled by default), automatic-lock switch and auto-lock delay. The lock state is the automatic-lock mode, not a temporary physical handle release. The volume and verification-mode selects, the alarm labels and the auto-lock range await a redacted schema capture.
- **Smart Lock C-014S** (`djrqe0q6`, also sold as LOOCK A04 TUYA): DP46 lock / empty-RAW DP71 unlock, DP47 state, battery, alarm, last-used user IDs, automatic-lock switch, auto-lock delay (3–600 s), volume and verification mode, and a DP24 doorbell event.
- **Drawer Lock CTL20** (`tkbdvrzr`): timestamped DP71 unlock button only; no reliable lock-state DP. Other CTL20H-like mappings need this product's redacted schema before they can be added.
- **Drawer Lock** (`ahz7wpy9`, #257): battery, DP47 motor state, DP40 door status (unknown/open/closed) and last-used Bluetooth/remote-phone user IDs (disabled by default). The firmware uses the SecKey login (flags 14/15) on the classic transport, so setup forces that channel and needs a `sec_key` (from the app login or manual entry) paired with the local key. DP71 `ble_unlock_check` is marked sensitive but no unlock command is exposed: no unlock payload was captured for this product.
- **GHome Smart K10 Pro** (`mqoq7pir`, #362): lock state reported on DP47 (on = released, off = locked) with manual lock on DP46 and stored-check unlock on DP71; battery, door status, motor-state, anti-lock-outside and hijack diagnostics, the 4-value lock alarm, last-used fingerprint/password/key/Bluetooth/remote-phone user IDs, and beep-volume and reverse-lock settings. Same cloud schema as the KLLOQUE knob below; no open/unlatch (knob lock), DP18 open_inside unmapped, and the RAW record/check DPs 20/69/70/71/73 are marked sensitive.
- **IKOED Finger Print Door Lock / PLD_P140-YSW** (`srdah8wr`, #358): battery state, DP47 motor-state diagnostic, the 2-value lock alarm, last-used fingerprint/remote-phone/remote-voice user IDs (disabled by default), and reverse-lock, automatic-lock and RTC-lock settings from cloud DP metadata. No lock or unlock entity: the BLE schema, enum order and actuation still need local verification; RAW DPs 1/2/3/54/61/70/71/73 are marked sensitive. Ported from ha-tuya-ble/ha_tuya_ble#379.
- **KLLOQUE Fingerprint Knob Lock** (`pkhl2zbs`, #306): lock state reported on DP47 (on = released, off = locked) with manual lock on DP46 and stored-check unlock on DP71; battery, DP40 door status (unknown/open/closed), DP47 motor state, DP46 manual-lock, DP11 anti-lock-outside and DP22 hijack diagnostics, the 4-value lock alarm, last-used fingerprint/key/Bluetooth/remote-phone user IDs (disabled by default), and the beep-volume and reverse-lock settings. Same cloud schema as the GHome Smart K10 Pro above; no open/unlatch (knob lock), DP18 open_inside unmapped, and the RAW record/check DPs 20/69/70/71/73 are marked sensitive.
- **Pulido P13** (`kdq0tdbz`, #296): for units reporting `jtmspro` rather than `ms`. Battery state, DP47 motor state and DP40 door status, the 14-value lock alarm, last-used fingerprint/password/card/Bluetooth/temporary/remote-phone/remote-voice IDs (disabled by default), and the verified volume, reverse-lock, automatic-lock and auto-lock-delay settings. No lock or unlock command is exposed: DP47 is status-only, the RAW key/check DPs 61/71/73 are marked sensitive, and no BLE report or unlock payload was captured.
- **EKAZA Fechadura Digital Biométrica Lyra WiFi (EKMG-T5332)** (`jumqicobb9avmnph`, #355): battery (DP 12) and last fingerprint unlock slot/id (DP 1) as diagnostic sensors. No lock or unlock command is exposed.
- **Primebras Athenas Lock** (`6fibxtph` as `jtmspro`, #329): lock state on DP47 with door status on DP40, battery, the 15-value lock alarm, motor-state diagnostic, DP24 doorbell event, auto-lock delay (0–1800 s), beep-volume and language selects, and manual/automatic-lock switches, ported from ha-tuya-ble/ha_tuya_ble#373 where reporting was verified on hardware; lock/unlock actuation was not tested upstream. DP28 has been observed reporting value 11, outside the two mapped language options. Connecting needs the legacy key derivation tracked in #311 (this fork needs no FD50 product list: framing follows the advertisement).

Timestamped unlock needs the cloud `ble_unlock_check` captured during initial setup;
an older entry can refresh it through **Refresh the lock unlock check** in the
integration options (link your Smart Life or Tuya account with **Log in again with
the QR code** there first if no cloud login is stored), without removing the device.
Never share that check or DP71 values.

**FB61 keypad lock** (`cwbkvo2r`) is reported working via a Bluetooth proxy on Home Assistant with a Tuya BLE v2.10.0 build that includes this descriptor (contributor hardware report). It exposes last-used fingerprint, password, dynamic, card and Bluetooth user IDs (DP 12/13/14/15/19), volume (DP 31: mute/low/normal/high), an automatic-lock switch (DP 33) and auto-lock time (DP 36, 1–1800 s as reported). Unlocks on this keypad trigger a separate smart lock, and no truthful locked-state data point has been confirmed, so the descriptor has no lock entity. The last user id is restored after a restart, including when the status dump arrives before the sensor is added. A live unlock is a packet that contains only these unlock data points. One id is published again when the same user unlocks; a packet with several ids publishes only the id that changed, so a stale companion does not fire. A status dump, including the values the lock sends again after a restart or reconnect, does not change the sensor. A signed event time is kept, and an unlock whose device clock is more than two minutes behind is ignored and logged. Availability follows the lock's connection.

Additional products:

- Smart Lock H13 (`kholoaew`): battery, password user number, motor diagnostic, volume/language and automatic-lock settings, and a lock-only button. Unlock explicitly failed in source testing; no lock entity.
- **Drawer Lock CTL20H (`y2yaegze`)**: lock state from DP47, lock on DP46 and unlock on DP71 with the stored cloud `ble_unlock_check`, plus battery, card/Bluetooth/remote user-number and automatic-lock diagnostics. The unlock path is owner-verified on one lock (ha-tuya-ble/ha_tuya_ble#361). CTL20H_8018 (`qcrilcpr`): battery only; source handshake quirks are not ported here, so connection can still fail, and no unlock command is exposed.
- A1 Ultra-JM (`hc7n0urm`), CS-9 (`pyawczjj`), Gainsborough Liberty GGC01HA (`yfqp0shy`) and XCase NX-4964 (`qicggi0m`): metadata only, no mapped control or state. The preceding lock/unlock summary applies to the existing products, not these entries.

## Climate (category_id `wk`)

- Thermostatic Radiator Valve (product_ids `drlajpqc`, `nhj2j7su`, `zmachryv`). Supports temperature set, modes, and calibration. Additional switches: window check, antifreeze, child lock, water scale proof, programming mode.
- Waterworks Smart Radiator Thermostat (`7saimfjd`): Heat/Off, eco/program presets, target temperature 7–35 °C, measured temperature and temperature calibration.

## Climate (category_id `wkf`)

- Bluetooth Smart TRV (`i34l2qqv`): Auto mode, target temperature 5–35 °C in 0.5 °C steps (scale 1), measured temperature, heating/idle action from the work state, child lock and window check switches, upper/lower temperature limits, battery, work-state and window-state diagnostics, from the reporter's cloud schema in #269.
- Bluetooth Smart TRV (`llflaywg`): Auto/Heat/Off, explicit Full open select, comfort/eco presets, temperature correction, eco deviation, window detection, child lock, brightness, up/down orientation and read-only diagnostics. Target writes follow the owner code; schedules and uncertain writable settings are omitted. See [evidence](docs/LLFLAYWG_TRV.md).
- essentials Radiator Thermostat Round Bluetooth (`ftduq25v`): Auto/Heat, 5–30 °C target temperature, measured temperature, holiday temperature, temperature correction, open-window detection, child lock and battery. Built from the device owner's working custom descriptor and the device's cloud schema in #267.

## Bluetooth car fridges (category_id `xbx`)

- **Bluetooth car fridge / cooler box (`boagb65r`)**: power, control-panel lock and per-zone cooling switches; zone A/B and heating-box target temperatures; mode (`MAX`/`ECO`), battery-protection and heating-box selects; zone A/B temperatures, battery percentage and per-zone voltage; charging flags, compressor and error diagnostics. Built from the reporter's Tuya cloud DP schema in #242.

## Heaters (category_id `qn`)

- **MaXpeedingRods diesel parking heater** (product_id `vmdizama`): on/off (DP 1) and set point (DP 2, 0–40 °C) as a climate entity, heat exchanger temperature (DP 3), heater mode (DP 4, `smart`/`auto`), heater level (DP 5) and a work-state diagnostic (DP 11). DP 3 is the heat exchanger, reaching about 230 °C while burning, so it is a separate sensor rather than the climate's current temperature, and the climate reports heating whenever DP 1 is on. The exchanger reading is blank while the heater is off. The heater reports it about once a second while running, so after the first reading the latest value is shown when the heater reports any data point and it differs from the shown value by at least 5 °C or at least 30 seconds have passed since the last shown reading. Time passing on its own does not update it. Levels 1–5 are shown but only 1–3 can be set, matching the cloud's command range. Limitations: the meaning of `smart` and `auto` is unconfirmed; the heater ignores the level in its thermostat mode; the °C/°F setting (DP 13) is not exposed, so keep the heater in °C. Based on ha-tuya-ble/ha_tuya_ble#358.

## Smart water bottle (category_id `znhsb`)

- Smart water bottle (product_id `cdlandip`).

## Irrigation computer (category_id `ggq`)

- Irrigation computer (product_ids `6pahkcau`, `hfgdqhho`).
- Dual-outlet irrigation computer (product_ids `fnlw6npo`, `jjqi2syk`): separate water valve and countdown entities for each outlet.
- Diivoo WT-05 dual water timer (product_id `fdrbxxbg`): separate water valve and countdown entities for each outlet.
- Insoma dual water timer (product_id `jntxv3q4`): separate water valve and countdown entities for each outlet.
- Yohgee dual water timer (product_id `qycalacn`): separate water valve and countdown entities for each outlet.

## Water valve controllers (category_id `sfkzq`)

- Aldi/Ferrex Smart Water Valve (product_id `16wgjvck`).
- SOP10 water timer (product_ids `nxquc5lb`, `c8800fd30884068f`, `so5ybnw9`).
- Valve controller (product_ids `svhikeyq`, `0axr5s0b`).
- Water valve controller (product_ids `46zia2nz`, `1fcnd8xk`).
- HCT-611 water timer (product_id `tqzkwarw`).
- ZX-7378 Smart Irrigation Controller (product_id `ldcdnigc`).
- YZD05 water valve (product_id `d4vpmigg`). Valve and water-valve switch (DP 1), countdown (DP 11, 0–86400 s), weather-delay select (DP 10), weather select (DP 13), battery (DP 7), operation (DP 12), last and accumulated use time (DPs 15/9) and fault (DP 4), taken from the cloud schema in home-assistant-libs/tuya-device-handlers#348. The weather switch (DP 14) and raw schedules (DPs 16/17) are not exposed.
- Unistyle WT-04W dual water timer (product_id `ojrvmfkk`). Separate valve, switch, countdown (0–86400 s), remaining time and operation entities per outlet (DPs 1/11/103/12 and 121/122/124/123), a 1–7 day weather-delay select (DP 10), a use-weather switch (DP 14) and battery (DP 101), from the tuya-local descriptor for this model. The weather select (DP 13), irrigation logs and schedules are not exposed.
- MoistenLand water timer (product_id `8t5hebn0`). Valve and water-valve switch (DP 1), countdown (DP 11, 0–86400 s), weather-delay select (DP 10), battery and battery state (DPs 7/8), operation (DP 12), last use time (DP 15) and fault (DP 4), from the tuya-local descriptor for this model.
- The Rainpoint TTV102B (`e1poaiwa`) is not supported yet: the only source mapping shares a generic product entry and has no data-point report for this model.

Entities available across this category: valve (open/close/stop), the matching water-valve switch, battery (with battery-state and alternate-percentage diagnostics on some models), countdown/irrigation timers, accumulated use time, work state, weather forecast, weather-delay select, smart-weather switch, fault code, soak and irrigation schedules, and valve opening percentage on `16wgjvck`.

The enum order of the WT-04W and MoistenLand selects and status sensors is inferred.

Per-product coverage varies — `0axr5s0b` exposes only five entities, while the SOP10 timers expose twelve. Check the descriptor for the exact set.

## PARKSIDE Smart batteries (category_id `dcb`)

- PARKSIDE Smart battery 4Ah (product_id `z5ztlw3k`).
- PARKSIDE Smart battery 8Ah (product_id `ajrhf1aj`).
- PARKSIDE Smart battery 4Ah (2026 revision, product_id `vllfabvs`).
- PARKSIDE Smart battery 8Ah (2026 revision, product_id `r04rvmaq`).
- PARKSIDE Smart battery 4Ah (2026 revision, PAPP 204 A1, product_id `fab74vxu`).
- PARKSIDE Smart battery 12Ah (product_id `fay1puxy`): read-only sensors only (battery, temperatures, charge/discharge current and voltage, cycle and protection-event counters, fault and tool diagnostics). The layout comes from the source fork's PR 283. Battery status (DP 102), the configuration switches and numbers, the work-mode select and the identify switch are not exposed.

Entities: battery, temperature, charge/discharge current and voltage, tool diagnostics (rotation speed, torque, runtime), fault counters, configuration switches (upper temp, security, kickback, lamp, laser), identify switch (DP 115) and battery work mode select (DP 105, Performance/Balanced/Eco/Expert) — all three on the 2026 revisions. Tool current (DP 157) is a plain measurement without a unit. `z5ztlw3k`/`ajrhf1aj` expose battery status (DP 102) and discharging current (DP 101, mA). `ajrhf1aj`, `fay1puxy`, `r04rvmaq` and `fab74vxu` use legacy key derivation (#311).

## LED strip lights and lamps (category_id `dd`)

- Magiacous LGB102 Magic Strip Lights (product_id `nvfrtxlq`).
- Magiacous Floor Lamp (product_id `umzu0c2y`).
- Comfamoli Sunset Lamp (product_id `6jxcdae1`).
- RGB Strip Light (product_id `0qgrjxum`).
- RGBWIC Strip Light-3M (product_id `erx2ivxa`): brightness stays on DP3 (10–1000) even in colour mode; colour data DP5 carries only colour, so brightness and colour commands now work. No colour-temperature DP is reported.
- Smart Ceiling Light 2 (product_id `oy3fp6n7`): on/off (DP 1), internal `work_mode` (DP 2), brightness (DP 3, 10–1000), colour temperature (DP 4, 0–1000) and colour data (DP 5, `dj_v2_color_alg` 12-digit hex). Brightness stays on DP 3 in colour mode; countdown (DP 7) is not exposed.

Entities: on/off, brightness, RGB color; color temperature on products that report a color-temperature DP.

## Ceiling lights (category_id `xdd`)

- Globo CCT Ceiling Light (product_id `6tny2vqxktdzowt1`): WiFi/BLE ceiling light from Globo Lighting.

Entities: on/off, brightness, color temperature. `work_mode` is driven internally for color-temperature writes but not exposed as an entity; no `color_data` or `scene_data` data points are reported.

## Lights (category_id `dj`)

- MiBoxer BS64 Stair Light Controller (product_id `c2twgywo`). Mode-based on/off, atomic white-mode brightness writes and mode/auto-effect selects. Auto reads as off. Temperature and timing controls are deferred pending schema/calibration; see [DP evidence](docs/devices/miboxer-bs64.md).
- Tuya Smart LED Wall Lamp (product_id `joe8qqgiwhpqgwex`).
- SMS-ZNXGY-025 RGB+CCT bulb (product_id `xk5dxkj9rp1vu3xk`). Uses the standard light DPs 20–24 and the [FD50 4.8 status handshake](docs/PROTOCOL_4.md#status-handshake). Verified status on ten bulbs and brightness control on one.
- LED BULB B509Z2 (product_id `bpqbwf8y`). On/off, brightness and colour temperature only (no RGB), on the standard `dj` DPs 20–23 because the cloud report has no DP IDs. The countdown (`countdown_1`) is not exposed until its DP ID is known.
- BLE 14W Light Bulb CCT (product_id `gf4cztzx`, the LUX FACT bulb sold on Amazon). Owner-tested over BLE. On/off (DP 1), brightness (DP 3, 10–1000) and colour temperature (DP 4, 0–1000), with work mode (DP 2) driven internally; no RGB. Uses the DP IDs from the product's cloud `local_strategy`, not the `dj` default DPs 20–24, which the bulb ignores. Scene (DP 6), countdown (DP 7) and do-not-disturb (DP 34) are not exposed.
- Lumi-Charge III / LC3 (product_id `aasnzgg3`, #328). On/off (DP 1), brightness (DP 3, 10–1000) and colour temperature (DP 4, 0–1000) from the diagnostics cloud schema; no work-mode DP and no RGB. Control is unconfirmed on hardware (tested only at RSSI −92 dBm).
- AQUA CREATIV TITAN PRO 300 aquarium light (product_id `e2kdgdsu`). Tested on the real device over BLE. Power (DP101) and total brightness (DP3, which sets all four channels to one value), four 0–100 % channel numbers (DP105–108: A white, B blue, C green, D red), a light-mode select (Manual / Auto / Simple setup, DP102), an effect-demo select (DP103) and a 24-hour clock switch (DP104). The DP101 BOOL and DP102 numeric diagnostics from the research subset are kept. The raw schedule and effect programs (DP109–113) and the accessory data points are not exposed. The Moon option of the demo select showed no effect when tested; see [the device notes](docs/research-device-subsets.md#aqua-creativ-titan-pro-300--dje2kdgdsu).
- hygger RGB PRO HG028 aquarium light (product_id `pcowrdrm`). On/off (DP 1), internal `work_mode` (DP 2), brightness (DP 3, 10–1000) and colour data (DP 5, `dj_v2_color_alg` 12-digit hex). Brightness stays on DP 3 in colour mode; no colour-temperature DP is reported, so white is represented on the HS entity as saturation 0.

Entities: on/off, brightness, color temperature, RGB color (where the light has it).

## Water meters (category_id `slj`)

- RESTMO FML026A water meter (product_id `mqqna0px`). Flow rate (DP 5, L/min), battery (DP 4) and water counters in litres: total (DP 1), current session (DP 2), today (DP 101), and total and today since the last reset (DPs 107/108). Every reading is reported in 0.1 units. The counters are `total_increasing`, so a daily, session or manual reset back to zero is recorded as a new cycle rather than negative usage. Resetting the counters from Home Assistant is not supported.

## Aroma diffusers (category_id `jsq`)

- Dituo DT-T2190A aroma diffuser (product_id `if1nolcm`). Power and mist switches (DPs 1/2), mist mode, timer and light scene selects (DPs 3/5/101), time remaining (DP 6, minutes), fault (DP 12) and a light with on/off and brightness (DPs 7/9). Light colour and work mode (DPs 8/10) are not exposed because this model uses a non-standard work-mode list. The select option order is inferred from the tuya-local descriptor.

## Blind / curtain controllers (category_id `cl`)

- Blind Controller (product_ids `4pbr8eig`, `vlwf3ud6`).
- LY curtain motor (product_id `ulughw4g`). Open/close/stop and position (DPs 1–3; the device only reports 0, 50 and 100 %), battery (DP 13), work state (DP 7), temperature (DP 103), fault (DP 12), auto-close temperature (DP 105, 10–60 °C in steps of 10), closing side (DP 101), learning start/end (DP 102), a disabled-by-default reset (DP 107) and a disabled-by-default timer schedules payload (DP 22).
- Curtain Controller (product_id `kcy0x4pi`).
- Rechargeable Curtain Robot (product_id `cq7xquhj`). Open/close/stop and target/current position (DPs 1–3), with commands, movement reports and percentage reversed together, plus battery (DP 13). Hardware-tested in ha-tuya-ble/ha_tuya_ble#359. Uses the generic Bluetooth key selection, not a product-specific login override.
- AM25 Plus L Tubular Motor (product_id `y0dtvgqf`). Open/close/stop and target/current position (DPs 1–3), hardware-tested in ha-tuya-ble/ha_tuya_ble#320. Mains-powered, with no battery entity. Direction (DP 5), fault (DP 12) and limit controls (DP 105) are not exposed; work state (DP 7) awaits numeric BLE reports.
- Roller Blind Robot RSH-MC27 (product_id `ousymtkt`). Open/close/stop (DP 1), target/current position (DPs 9/8) and battery (DP 13), hardware-tested in ha-tuya-ble/ha_tuya_ble#332.
- AOK AM25 Roller Blinds Motor (product_id `v3fzfd2y`). Open/close/stop and target/current position (DPs 1–3), plus battery (DP 13), from ha-tuya-ble/ha_tuya_ble#126. Work state (DP 7), reset (DP 102), direction and limit controls are not exposed.
- A-OK AM25A Roller Blind Motor (product_id `dmpnppa5`). Open/close/stop and target/current position (DPs 1–3, enum state report), battery (DP 13), motor direction (DP 5) and running mode (DP 103, continuous/micro adjust) selects, from ha-tuya-ble/ha_tuya_ble#371. Uses legacy key derivation (#311).
- A-OK AM20 Plantation Shutter Motor (product_id `csgbipwn`). Open/close/stop and target/current position (DPs 1–3, enum state report, 100 = closed), motor direction select (DP 5, `forward`/`back`) and motor fault binary sensor (DP 12, bitmap). Limit/border DP 105 (`up`/`down`) is not exposed because its declared enum range omits values some firmware reports.
- AOK AM24 Venetian Blinds Motor (product_id `dy4dh1q0`).
- Battery BLE Roller (product_id `jetlwvfm`). Cloud-schema-based mapping for open/close/stop and position (DPs 1–3), battery percentage (DP 13), and last operation duration (DP 10). This descriptor does not resolve the cloud identity matching error in #39.
- Maxmarr Tubular Motor (product_id `mnet9kgf`). Open/close/stop (DP 1), target/current position (DPs 2/3, inverted because the device reports 0 = fully open), battery percentage (DP 13), motor fault (DP 12), motor direction (DP 5, Forward/Back), limit setting (DP 16), run mode (DP 103), speed (DP 105), and a disabled-by-default work-state sensor (DP 7, opening/closing). Based on the device reports in #145 and #270. Angle (DP 101) is not exposed because its scale-1 1–10 range has no confirmed real unit, and the Reset/copy-remote enum commands have no generic write handler.
- Unnamed curtain motor (product_id `qqdxfdht`). Identical coverage to `kcy0x4pi`: open/close/stop via the `_category_cl.yaml` cover default (state DP 1, position set DP 2, position DP 3), plus battery, work state and speed (DP 105).

Entities: open/close/stop, battery, work state and cover speed.

## Plant sensors (category_id `zwjcy`)

- SRB-PM01 Soil Moisture Sensor (product_id `jabotj1z`).
- Smartlife Plant Sensor SGS01 (product_id `gvygg3m8`).
- SGS01B-JR Soil Sensor (product_id `gpkyrocn`). Also has a disabled-by-default °C/°F select (DP 9) that the soil temperature sensor follows, from the cloud schema in ha-tuya-ble/ha_tuya_ble#328.

Entities: soil temperature, soil moisture, battery state, battery percentage. Soil moisture (DP 3) uses the moisture device class; existing installs keep its entity ID.

## Electric blankets (category_id `dr`)

- **Goldair Platinum SmartSleep multi-zone electric blanket** (product_id `mqcffjumdpuahxmi`): power switch (DP 1), body and feet heat levels 0–6 (DPs 14/15, ENUM `level_1`–`level_7`), body and feet timers (DPs 16/17, ENUM) and body and feet time remaining in seconds (DPs 18/19). DP layout from the Tuya cloud schema and the tuya-local Goldair SmartSleep definition. The cloud schema lists timers 1–6 h; tuya-local maps 1–12 h and the device reported 12 h over Wi-Fi, so all twelve are readable but only 1–6 h can be set.

## Cooking thermometers (category_id `swtz`)

- **GRILLMEISTER Bluetooth Cooking Thermometer** (Lidl, SK-T100, product_id `iv13iqhf`): battery (DP 1) and two probe temperatures (DPs 2/3, 0.1 °C, negative readings confirmed). An unplugged probe reports `±655350` (`±65535.0 °C`) and is shown as 0 °C; readings outside −100…1000 °C are shown as 0 °C too. Probe presence (DP 16) and temperature unit (DP 17) are not yet confirmed and are not exposed.
- **GRILLMEISTER Grill Thermometer GTGT 2.4 A2** (Lidl, BBQ-SHUNKANG, product_id `3rzngbyy`): battery (DP 1) and two probe temperatures (DPs 2/3, 0.1 °C), sharing the `iv13iqhf` layout and unplugged-probe handling. Ported from ha-tuya-ble/ha_tuya_ble#368.
- **BTH08 Smart Meat Thermometer** (product_id `o3nnpkat`): battery percentage (DP 1) and state (DP 14), six probe temperatures (DPs 2–5, 28, 29, 0.1 °C; availability follows the DP 16 presence bitmap), six target temperatures (DPs 10–13, 36, 37, −30–300 °C), six minute countdowns (DPs 24–27, 40, 41, 0–1440 min), a °C/°F display-unit select (DP 17), per-probe countdown and target-temperature alarm sensors (DPs 22/23 bitmaps, unknown until reported in the current session) and a Silence alarm button (DP 44). From ha-tuya-ble/ha_tuya_ble#372; other alarm slots use the inferred six-bit layout. See the [BTH08 device guide](docs/devices/bth08.md).
- **Smart Meat Thermometer** (product_id `b40agju2`, experimental): the BTH08 layout without the Silence alarm button (DP 44 is not reported). Probe temperatures are always reported in °C; DP 17 only changes the device's display. Countdown values outside 0–1440 min are shown as unknown. From a diagnostics capture.
- **GRILLMEISTER BT Grill Thermometer GTGT 2.4 A1** (Lidl, product_id `hquo4gah`): battery (DP 1), two whole-degree probe temperatures that follow the °C/°F unit select (DPs 2/3), probe target temperatures (DPs 10/11, −30 to 300 °C), temperature unit (DP 17) and alarm (DP 44), from the reporter's cloud DP schema.

## Category notes

Category codes come from Tuya and several of them do not mean what their name suggests. The full
reference, including every category this integration does not use, is in
[docs/TUYA_CATEGORIES.md](docs/TUYA_CATEGORIES.md).

- **`kg` is officially "Switch."** That is why Fingerbot Plus and Switch Robot sit under it rather
  than under `szjqr`. `szjqr` is itself undocumented — it is what Tuya uses for the plain
  Fingerbot. Both use the same `mode.*` handlers, so their descriptors look nearly identical,
  which makes the category easy to mistake.
- **`jtmspro` is "Residential Lock PRO"** and **`ms` is "Residential Lock."** The two have the same
  entity layout, so they are listed separately here only because the category ids differ.
- **`ms_category` is "DoorLock Accessories."** It is a separate category from `ms`, reported by a
  lock's accessory sub-devices (key modules, fingerprint readers). No descriptor covers it.
- **`cljqr` and `jdcljqr` are curtain robots, not curtain motors.** `cl` covers motors, which
  report a controllable position. A robot only reports the two end states, so the curtain robot
  must not reuse `_category_cl.yaml` — it would produce a cover entity with a position slider
  that can never move. No robot is supported yet.
- **`znhsb` officially means "Smart glass,"** although the `cdlandip` product listed above is a
  smart water bottle. There is no glass device to compare it to, so the name is not a guide.

## Pool skimmers (category_id `ycjqr`)

- **Pool Skimmer V1T** (product_id `etyv1vi5`, sold as Gadnic and other brands, ported from ha-tuya-ble/ha_tuya_ble#378): cleaning switch (run state on DP 5: 2 = cleaning, 1 = paused; turning on writes work-mode auto on DP 3, turning off sends the DP 4 stop toggle, which pause/run toggles, so commands are only sent when the reported state differs), direction select (DP 4: forward, backward, turn left, turn right, stop), suction select (DP 7: strong, normal), battery (DP 6) and cleaning time in minutes (DP 9). Legacy key derivation (`security_mode: classic`).

## Window cleaning robots (category_id `ccjqr`)

- **CHYW200.ABIR Window Cleaner Robot** (product_id `pnxl0r3l`). A vacuum entity starts and stops cleaning (DP 1), reports its activity from the status (DP 4) and offers the cleaning mode (DP 2: smart, Z pattern, N pattern, edge, spot) as its fan speed. Also exposed: cleaning mode and direction (DP 3) selects, a status sensor, cleaning time in minutes (DP 6), a fault problem sensor (DP 11), an automatic water spray switch (DP 103) and a hidden-by-default cleaning switch on DP 1. Limitations: no pause or return-to-base (the device has no data point for them); choosing a cleaning mode does not start cleaning; the status and mode orders come from the reporter's mapping, not the Tuya cloud schema.

## Generators (category_id `qt`)

- **MaXpeedingRods MXR4000GT** (product_id `jlblyn8z`): engine start/stop, eco mode, output voltage, frequency and power, fuel level, current and total run time.

## Robot mowers (category_id `gcj`)

- **PARKSIDE Robot Mower PAMRC 250 A1 (BT) City** (product_id `9hdajpiw`): lawn mower entity (start, pause, stop and dock, from the machine status on DP 101 and the command DP 115), battery, activity, warning, problem and (disabled by default) cover sensors, error and work logs, firmware version, rain delay switch and time, rain mode, hedgehog protection, backward blade stop and running time. Start resumes with ContinueWork while the mower is paused, because the mower rejects StartMowing in that state; dock cancels the job before returning. Ported from ha-tuya-ble/ha_tuya_ble#291. The schedule (DP 110/140) and zone (DP 113) data points, the schedule/zone clear and refresh triggers, and the generic vacuum DPs 2 and 3 are not exposed: their layouts are unverified or superseded by DP 115. Edge mowing (command EDGE) is not exposed yet.

## Laser cat toys (category_id `dcq`)

- **Petoneer Smart Dot TY011** (product_id `rpin4n8q`, Tuya BT3L module, firmware 1.2, protocol 4.2): laser switch (DP 105) and play pattern select (DP 104: off, small, medium, large; a pattern runs about 5 minutes). Tested by the owner on one unit through an ESPHome Bluetooth proxy. The Tuya cloud returns no schema for this product; the data points come from the module-swap teardown of the same model (templates.blakadder.com/petoneer_TY011.html). Not exposed: manual X/Y position (DP 102, raw), schedule (DP 103, raw) and DP 106, which factory-resets the toy's MCU. The toy reports a value only when it changes.

## Smart toilets (category_id `mt`)

- **Smart Toilet Seat** (product_id `axcgw2ox`): power (DP 1), deodorization (DP 6), night light (DP 8), economy mode (DP 10) and automatic lid (DP 11, config) switches, seat (DP 111) and water (DP 113) temperature level selects, and seat (DP 25) / water (DP 17) temperature sensors. From ha-tuya-ble/ha_tuya_ble#364; registered `mt` products inherit these defaults unless they override them. Uses legacy key derivation (#311) — this product only, not the category defaults.

## Sockets (category_ids `cz`, `pc`, `tdq`)

- **Smart Outlet** (product_id `ciiedxtu4taxzjcl`, non-metering Wi-Fi + BLE plug): outlet switch (DP 1, state restored), countdown timer in seconds (DP 9, 0–86400 s, config) and power-on relay state select (DP 38: `power_off`, `power_on`, `last`, config).
- **Smart plug with energy metering** (any product id in these categories): the outlet switch is built from the writable Boolean `switch`/`switch_1` data point the device itself declares in its cloud specification, together with at least one metering data point (`cur_power`, `cur_voltage`, `cur_current` or `add_ele`) that identifies it as a socket. Only the primary switch of a power strip is exposed. No metering entities are created; the metering data points only identify the device as a socket. The last switch state is restored after a restart. From ha-tuya-ble/ha_tuya_ble#365.
