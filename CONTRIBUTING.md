# Contributing to Tuya BLE

## Adding a new device

New device support requires a **YAML device descriptor**. All device configuration lives in `custom_components/tuya_ble/device_descriptors/` — you do **not** need to edit the Python platform files.

### 0. Identify the category

The descriptor filename is `<category>_<product_id>.yaml`, so you need the category first. Add the
device through the config flow and look for the
`no descriptor for category <category> / product <product_id>` warning — both halves are in it, and it
is emitted at setup for every device with no descriptor.

Check the code in [docs/TUYA_CATEGORIES.md](docs/TUYA_CATEGORIES.md) before mapping anything. Several
category names do not mean what they suggest: `kg` is officially "Switch" and is where Fingerbot
Plus lives, `znhsb` is "Smart glass" although the product is a smart water bottle, and curtain
robots (`cljqr`, `jdcljqr`) are not curtain motors (`cl`) and must not reuse `_category_cl.yaml`.

### 1. Create a YAML device descriptor

Create a file named `<category>_<product_id>.yaml` under `custom_components/tuya_ble/device_descriptors/`. For example, for a device with category `sfkzq` and product ID `16wgjvck`, create `sfkzq_16wgjvck.yaml`:

```yaml
category: sfkzq
product_id: 16wgjvck
entities:
  sensor:
    - dp_id: 7
      translation_key: battery
      device_class: battery
      unit: "%"
      state_class: measurement
      entity_category: diagnostic
  switch:
    - dp_id: 1
      translation_key: water_valve
      icon: mdi:valve
device_name: Aldi/Ferrex Smart Water Valve
model_name: 16wgjvck
```

### 2. Descriptor schema

#### Top-level fields

| Field              | Required | Description                                                                                                                  |
| ------------------ | -------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `category`         | Yes      | Tuya category ID (e.g. `sfkzq`, `ggq`, `ms`)                                                                                 |
| `product_id`       | Yes      | Tuya product ID                                                                                                              |
| `entities`         | No       | Mapping of platform name → list of entity descriptors                                                                        |
| `device_name`      | No       | Human-readable device name (used as the device-name fallback in the device registry)                                         |
| `model_name`       | No       | Model identifier (used as the model fallback in the device registry)                                                         |
| `manufacturer`     | No       | Brand shown on the device in Home Assistant                                                                                  |
| `sensitive_dp_ids` | No       | Data points whose values carry credentials (e.g. a lock's DP 71 unlock command): never logged, and withheld from diagnostics |
| `status_handshake` | No       | Use [encrypted status verification](docs/PROTOCOL_4.md#status-handshake) for a tested FD50 4.8 product (default false)       |

#### Entity fields (common)

| Field                         | Required | Description                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ----------------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `dp_id`                       | Yes*     | Data-point ID on the device (*not required for `climate`, `cover`, `light`)                                                                                                                                                                                                                                                                                                                                                     |
| `translation_key`             | No       | Translation key / entity ID (also accepts `key`)                                                                                                                                                                                                                                                                                                                                                                                |
| `name`                        | No       | Literal display-name override (used when no translation exists for `translation_key`)                                                                                                                                                                                                                                                                                                                                           |
| `icon`                        | No       | MDI icon override (e.g. `mdi:valve`)                                                                                                                                                                                                                                                                                                                                                                                            |
| `device_class`                | No       | HA device class (e.g. `battery`, `temperature`, `carbon_dioxide`)                                                                                                                                                                                                                                                                                                                                                               |
| `unit`                        | No       | Unit of measurement (e.g. `%`, `°C`, `ppm`, `s`)                                                                                                                                                                                                                                                                                                                                                                                |
| `state_class`                 | No       | HA state class (`measurement`, `total_increasing`, `total`)                                                                                                                                                                                                                                                                                                                                                                     |
| `suggested_display_precision` | No       | Decimal places shown in Home Assistant. Set to `0` on integer count sensors so no decimals are rendered                                                                                                                                                                                                                                                                                                                         |
| `dp_type`                     | No       | Wire type used to serialise the value. `select` only — see [Entity fields (by platform)](#entity-fields-by-platform)                                                                                                                                                                                                                                                                                                            |
| `entity_category`             | No       | `config` or `diagnostic`                                                                                                                                                                                                                                                                                                                                                                                                        |
| `enabled_by_default`          | No       | Set to `false` to hide the entity by default                                                                                                                                                                                                                                                                                                                                                                                    |
| `force_add`                   | No       | Defaults to `true`: the entity is created even if the device has never reported the data point. Set to `false` to only create it once the device has been seen                                                                                                                                                                                                                                                                  |
| `restore`                     | No       | Set to `true` to restore the last known value across a Home Assistant restart. The restored value is only applied while the device has not reported the data point. A `repeat_reports` sensor restores until a live report has been accepted. Supported by `sensor` and `select`                                                                                                                                                |
| `repeat_reports`              | No       | Sensor only, default `false`. Publish from a packet whose every data point is also a `repeat_reports` sensor. One id is published again even when unchanged. Several ids publish only a changed value, so a stale companion does not fire. A mixed status dump is ignored. A unix event time older than two minutes is ignored and logged. Availability follows the coordinator and any `when` handler. Pair it with `restore`. |
| `legacy_keys`                 | No       | Previous `translation_key` values, so renaming one adopts the existing entity instead of recreating it                                                                                                                                                                                                                                                                                                                          |
| `handlers`                    | No       | Mapping of role → handler path (see [Handlers](#handlers))                                                                                                                                                                                                                                                                                                                                                                      |

> **Translations**: `translation_key` values are looked up against `entity.<platform>.<translation_key>` in `strings.json` / `translations/en.json`. When you introduce a new `translation_key`, add the corresponding `name` entry there too — otherwise use a literal `name:` instead.

> **`dp_type`**: on `select` this is the type used to encode the chosen option when writing it — `3` (`DT_STRING`) for a string table, `4` (`DT_ENUM`) for an enum code table, `2` (`DT_VALUE`) for a raw value. This is why a string option table whose values are not all numeric cannot be written at all. On every other platform `dp_type` is only a type filter on the data point that decides whether the entity is created, and that check is skipped for every current descriptor because `force_add` defaults to `true`; a sensor decodes the type the device actually pushed, not a declared one. Do not set it outside `select` — a test enforces this.

> **Battery and temperature sensors**: spell the entity out in full rather than relying on a shorthand. A `device_class: battery` sensor needs `unit: "%"`, `state_class: measurement` and `entity_category: diagnostic`; a `device_class: temperature` sensor needs `unit: "°C"` and `state_class: measurement`. These combinations are what Home Assistant needs to group, display and record the reading correctly, and a test enforces them for every descriptor in the registry.

#### Entity fields (by platform)

**sensor**: `unit` (mapped through the integration's unit table, so both `°C` and `C` work), `state_class`, `device_class`, `options` and `values` for an enum sensor, `coefficient` to divide a raw reading into its real unit, `suggested_display_precision` to choose the number of decimals, `unit_dp_id` to follow a `temperature_unit` select — the sensor then reports in whichever unit the device is set to instead of always declaring `°C` — `enabled_by_default: false` to hide the entity until enabled, `restore`, and `repeat_reports: true` when an identical value is itself a new event (the same lock user unlocking again). Set `restore: true` as well. The value is published when the packet contains no other data points. A packet with several opted-in data points publishes only the ones whose value changed, so a stale companion id is not a second event. The status dump after a restart or reconnect is not an event. The last value is restored until a live report has been accepted, even when that dump already stored the data point. Availability follows the coordinator and any `when` handler. A unix event time older than two minutes is ignored and logged. Do **not** set `dp_type` — a sensor decodes whatever type the device pushed, and a test rejects the field. Use an `event` entity instead when the data point has a closed set of event types, such as a button click.

**binary_sensor**: `device_class` (e.g. `problem`, `motion`, `moisture`) and `enabled_by_default: false` to hide the entity until enabled. No `unit` or `state_class` — Home Assistant rejects both on a binary sensor. Use `handlers` for anything derived.

**valve**: `device_class: water` only. A valve writes its own `dp_id` — a dual-zone timer has one valve entity per zone — and the translation key carries the zone (`valve_zone1`, `valve_zone2`). Use `handlers` on the `switch` entity when the value written differs from the one the device expects.

**button**: `press_value` (optional YAML boolean). A button is a momentary press, so it needs no unit, range or options; pressing it toggles the boolean `dp_id`. Set `press_value: true` (or `false`) to write that fixed value on every press instead — use it for write-only trigger data points, where a toggle would alternate the value sent. A `write` handler replaces the press entirely and cannot be combined with `press_value`.

**number**: `min_value`, `max_value`, `step`, `mode` (`box` or `slider`), `unit`, and `coefficient` to divide a raw reading into its real unit

**select**: `options` (display values), `values` (raw DP values), and the `dp_type` describing how the selected value is written to the device (`3` for a string table, `4` for enum codes, `2` for a raw value)

**text**: `pattern` (regex validation pattern), `min_length` and `max_length` (bounds on the value length, mapped to `native_min`/`native_max`)

**switch**: `bitmap_mask` (binary mask for splitting one bitmap DP into multiple switches — must be YAML `!!binary` bytes, e.g. `AQ==` for `0b00000001`)

**climate**: `hvac_mode_dp_id`, `hvac_switch_dp_id`, `hvac_switch_mode`, `hvac_modes`, `current_temperature_dp_id`, `current_temperature_coefficient`, `target_temperature_dp_id`, `target_temperature_coefficient`, `target_temperature_step`, `target_temperature_min`, `target_temperature_max`, `temperature_unit`, `current_humidity_dp_id`, `current_humidity_coefficient`, `target_humidity_dp_id`, `target_humidity_coefficient`, `target_humidity_min`, `target_humidity_max`, `preset_mode_dp_ids`

For explicit climate mode wire types, `hvac_mode_dp_type` is `2` (VALUE,
the existing default) or `4` (ENUM). Optional `hvac_mode_values` lists the
unique byte indices matching `hvac_modes`; unlisted reported values have no
HVAC mode rather than being silently mapped to heating. `hvac_action_dp_id`
reads a closed/opened enum (`0` idle, `1` heating), reporting off when the HVAC
mode is off. ENUM presets use `preset_enum_dp_id` plus `preset_enum_values`
(preset name → unique byte index), separately from existing Boolean
`preset_mode_dp_ids`. Mode-data-point, temperature-target and ENUM-preset
writes are awaited, so failures reach the caller. Switch-backed HVAC modes and
humidity targets use background writes, whose failures do not propagate.

Select `enum_values` similarly supplies unique byte indices matching `options`,
for non-contiguous ENUM choices such as up/down = 0/2. Do not combine it with
string `values`. Confirm enum ordering from device evidence, not option names.

**cover**: `state_dp_id`, `position_set_dp_id`, `position_dp_id`, `tilt_dp_id`

**light**: `switch_dp_id`, `color_mode_dp_id`, `brightness_dp_id`, `brightness_min`, `brightness_max`, `color_temp_dp_id`, `color_temp_min`, `color_temp_max`, `color_data_dp_id`, `brightness_dp_in_color_mode`

Set `brightness_dp_in_color_mode: true` when brightness stays on `brightness_dp_id` even in colour mode (e.g. the `dj_v2_color_alg` strips). By default HS-mode brightness is read from the colour data V field.

**lock**: `door_dp_id` (DP ID for door status sensor), plus the `*_dp_id` fields the shared lock handlers declare: `passage_dp_id`, `manual_lock_dp_id`, `unlock_dp_id` and `open_dp_id`. Without handlers a lock reads its `dp_id` as the bolt/motor state (on = unlocked) and writes it for lock/unlock. A lock that cannot report a truthful locked state should get a `bluetooth_unlock` button instead of a lock entity.

**vacuum**: `dp_id` is the bool data point that starts (`true`) and stops (`false`) cleaning. Optional `status_dp_id` with `status_activities`, a mapping from each status value to a Home Assistant activity (`cleaning`, `docked`, `idle`, `paused`, `returning`, `error`) written in the data point's enum order, and optional `mode_dp_id` with `fan_speeds`, the cleaning modes in enum order. Start and stop are always offered; fan speed only when `mode_dp_id` is set. Pause and return-to-base are not supported yet. Unknown activities, or a `mode_dp_id` without `fan_speeds`, are rejected at load time.

**lawn_mower**: `dp_id` is the status enum and `values` lists its states in enum order; `activities` maps each state to a Home Assistant activity (`mowing`, `paused`, `docked`, `returning`, `idle`, `error`). `command_dp_id` is the command enum and `commands` lists its values in enum order. `start_command`, `resume_command` (sent instead of the start command while paused), `pause_command`, `stop_command` and the `dock_commands` sequence name entries of `commands`; only the features whose command is declared are offered. Unknown states, activities or commands are rejected when the platform loads.

### 3. Handlers

Handlers are callables referenced by dotted path under `device_descriptors/handlers/`. They customise read, write, or availability (`when`) behaviour for an entity:

```yaml
entities:
  switch:
    - dp_id: 1
      translation_key: water_valve
      handlers:
        write: water_valve.set_16wgjvck_water_valve
```

These roles are supported. Note that handler signatures vary by platform:

| Role    | Sensor / binary_sensor             | Other platforms                   | Purpose                            |
| ------- | ---------------------------------- | --------------------------------- | ---------------------------------- |
| `read`  | `(entity)` — sets the entity value | `(entity, product)` → value       | Custom DP value reader             |
| `write` | `(entity, product, value)` → None  | `(entity, product, value)` → None | Custom DP value writer             |
| `when`  | `(entity, product)` → bool         | `(entity, product)` → bool        | Whether the entity should be added |
| `pulse` | —                                  | switch: `(entity, dp_id)` → secs  | Momentary switch duration          |
| `open`  | —                                  | lock only: `(entity, product)`    | Lock `open` action                 |

On `lock`, `write` and `open` handlers are coroutines: `write` is awaited as `(lock, product, locked)`. On `button`, a `write` handler is a coroutine awaited as `(button, product)` on every press, replacing the default toggle. A handler that needs further data points declares their `*_dp_id` field names with `requires_dp_ids`, and a descriptor that omits one is rejected.

`read` handlers on `sensor` and `binary_sensor` platforms are called with only the entity and must set its value directly (returning `None`); on `switch`, `number`, `text`, `valve`, and `lock` platforms they receive `(entity, product)` and return the value. `write` and `when` handlers use the same `(entity, product)` / `(entity, product, value)` signatures on every platform.

Available handler modules:

- `battery.battery_enum` — convert battery enum DP to percentage
- `raw.raw_hex` — read an undecodable DP payload as hex
- `rssi.rssi` — read RSSI signal strength
- `water_valve.is_water_valve_in_switch_mode` — when-role for water valve switches
- `water_valve.set_16wgjvck_water_valve` — Aldi/Ferrex water valve write handler
- `parkside_mower.*` — Parkside robot mower error/work logs and the shared rain delay payload
- `fingerbot.mode.*` — Fingerbot mode/availability helpers
- `fingerbot.program.*` — Fingerbot program read/write helpers
- `lock.state.*` — lock `read` handlers, which only use values the lock reported (never an unconfirmed write): `passage_or_bolt` (unlocked while passage mode or the bolt report is on) and `automatic_lock` (locked while automatic locking is on)
- `lock.command.*` — lock `write` handlers (`manual_lock_or_passage`, `manual_lock_or_raw_unlock`, `automatic_lock`), lock `open` handlers (`momentary_open`, `timestamped_open`) and lock button `write` handlers (`press_raw_unlock`, `press_timestamped_unlock`; a plain boolean unlock trigger uses `press_value: true` instead). The timestamped commands use the lock's `ble_unlock_check` from the Tuya cloud; mark the DP they write in `sensitive_dp_ids`

Invalid handler paths or unknown roles are **rejected at load time** — typos fail fast.

### 4. Category defaults

Create a `_category_<category>.yaml` file (e.g. `_category_cl.yaml`) to define entities shared by all products in a category. A product inherits a platform's category defaults, but **only if it defines no entities for that platform** — if a product lists any entities for a platform, those replace the category defaults for that platform entirely (there is no per-entity merge):

```yaml
# _category_cl.yaml — shared by all blind/curtain controllers
entities:
  cover:
    - translation_key: ble_cover
      state_dp_id: 1
      position_set_dp_id: 2
      position_dp_id: 3
```

### 5. Update `SUPPORTED_DEVICES.md`

Add the device to the supported devices list in `SUPPORTED_DEVICES.md` (and, if it's a new category, add a row to the category summary table in `README.md` and a row to the supported-categories table in `docs/TUYA_CATEGORIES.md`).

## Getting the data-point list

The data-point list tells you which dp_ids the device uses and their types. You can get this from:

1. **Smart Life / Tuya Smart app** — device info page (some apps show dp codes)
2. **Tuya IoT platform** — if you have developer access, Device Debug > Data Points
3. **Tuya BLE debug logs** — enable debug logging for `custom_components.tuya_ble` and look for the
   `Received DP id=... type=... flags=... raw=... decoded=...` lines described in the README

### Reporting the data points you found

When you open an issue for a device that is missing entities, include:

1. **The product identity** — the `category` and `product_id`, both of which appear in the
   `no descriptor for category <category> / product <product_id>` warning if the device is not in
   the registry yet, or — with the coordinator logger at `debug` — the
   `unknown product <category>/<product_id>` line once it sends an unmapped data point
2. **What you did** — the app action or physical interaction that produced the change
3. **The relevant `Received DP` and `Unmapped DP` lines** from the log, copied as text
4. **The integration version** — from the config entry or `manifest.json`

The `raw=` field is the payload exactly as the device sent it, so a data point's width, signedness
and leading zero bytes are all preserved. That is often what identifies a device that reports a
`DT_VALUE` as one byte where a guess would have assumed four.

If the device connects but setup fails before any data point arrives, see
[BLE_HANDSHAKE.md](docs/BLE_HANDSHAKE.md) for the classic handshake variants, what each failure
stage means, and the evidence (debug log, app-side HCI snoop) to collect.

Review the log before sharing it. The integration never logs credentials, but Home Assistant's
surrounding log may contain unrelated entries, so trim to the lines you need. See the README for
the full list of what is safe to share.

## Development setup

1. Clone the repo
2. Ensure Python 3.14.2 or newer (`python3 --version`) — the integration targets Python 3.14, as declared by `requires-python` in `pyproject.toml`, and linting/tests assume it
3. Create and activate a virtual environment: `python3 -m venv .venv && . .venv/bin/activate`
4. Install dev dependencies: `pip install -r requirements-dev.txt`
5. Place `custom_components/tuya_ble` inside your Home Assistant `config/` directory
6. Restart Home Assistant
7. Enable debug logging:
   ```yaml
   logger:
     logs:
       custom_components.tuya_ble: debug
   ```

## Running checks

Before submitting a PR, run the full check suite:

```sh
# Lint/format/mypy/pylint (all hooks)
.venv/bin/prek run --all-files

# Unit tests
.venv/bin/python -m pytest -q

# Tests with coverage report
.venv/bin/python -m pytest --cov=custom_components.tuya_ble --cov-branch --cov-report=term-missing
```

All prek hooks and tests must pass before submitting.

### Dependency lists

`requirements.txt` and `requirements-dev.txt` are the single hand-maintained dependency lists — there is no second copy to keep in sync. `pyproject.toml` loads them dynamically (runtime dependencies; the `dev` extra), and the `mypy`, `pylint`, and `pytest` hooks in `.pre-commit-config.yaml` run in isolated prek environments carrying `uv`, layering the dev extra on ephemerally:

```sh
uv run --active --with "{config_dir}[dev]" pytest
```

Ruff and yamllint use their upstream hook repos; keep those hook `rev`s in step with the `ruff`/`yamllint` pins in `requirements-dev.txt`. Bump the Home Assistant pins (`homeassistant`, `pytest-homeassistant[bluetooth]`, and the component requirements) together — see the header of `requirements-dev.txt`.

## PR process

1. Fork the repo
2. Create a branch (`git checkout -b feature/my-device`)
3. Make your changes
4. Run `prek run --all-files` and `pytest` — both must pass
5. Open a PR — include the device name, product_id, and category in the PR description
