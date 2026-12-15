"""Unit tests for the data-driven device registry."""
# pylint: disable=protected-access,too-many-lines

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.sensor.const import DEVICE_CLASS_UNITS
import pytest

import custom_components.tuya_ble.device_registry as dr
from custom_components.tuya_ble.device_registry import (
    DeviceEntities,
    DeviceRegistry,
    DeviceRegistryError,
    EntityDescriptor,
    get_entity_descriptors,
    get_registry,
)
from custom_components.tuya_ble.devices import get_product_info_by_ids
from custom_components.tuya_ble.tuya_ble import SecurityMode
from custom_components.tuya_ble.util import resolve_unit


def _descriptor() -> EntityDescriptor:
    """Build a representative sensor entity descriptor."""
    return EntityDescriptor(
        platform="sensor",
        dp_id=1,
        translation_key="foo",
        device_class="battery",
        unit="%",
        state_class="measurement",
        entity_category="diagnostic",
    )


def _load_product(registry: DeviceRegistry, entities: dict[str, object]) -> None:
    """Load a single product with a fixed category/pid and given entities."""
    registry._load_product({
        "category": "ms",
        "product_id": "foo",
        "entities": entities,
    })


def test_registry_loads_all_real_products() -> None:
    """The cached registry loads every shipped YAML descriptor."""
    registry = get_registry()
    assert len(registry._products) > 50
    device = registry.get("co2bj", "59s19z5m")
    assert device is not None
    assert device.category == "co2bj"
    assert device.product_id == "59s19z5m"


def test_get_entity_descriptors_returns_sensor_entities() -> None:
    """The co2 detector sensor descriptors are exposed in order."""
    descriptors = get_entity_descriptors("co2bj", "59s19z5m", "sensor")
    assert [d.dp_id for d in descriptors] == [1, 2, 15, 18, 19]


def test_co2_alarm_sensor_key_is_adopted_from_its_legacy_name() -> None:
    """The renamed status sensor keeps the unique id of existing entities."""
    status = get_entity_descriptors("co2bj", "59s19z5m", "sensor")[0]
    assert status.translation_key == "co2_status"
    assert status.legacy_keys == ["carbon_dioxide_alarm"]


def test_get_entity_descriptors_unknown_product_returns_empty() -> None:
    """Unknown products and categories yield no descriptors."""
    assert get_entity_descriptors("co2bj", "nope", "sensor") == []
    assert get_entity_descriptors("nope", "59s19z5m", "sensor") == []


def test_translation_key_maps_from_key() -> None:
    """A raw `key` is adopted as the translation_key fallback."""
    registry = DeviceRegistry()
    _load_product(registry, {"sensor": [{"dp_id": 5, "key": "carbon_dioxide"}]})
    desc = registry.get("ms", "foo").get("sensor")[0]  # type: ignore[union-attr]
    assert desc.translation_key == "carbon_dioxide"


def test_extra_fields_captured() -> None:
    """Platform-specific extra fields are preserved on the descriptor."""
    registry = DeviceRegistry()
    _load_product(
        registry,
        {
            "sensor": [
                {
                    "dp_id": 5,
                    "translation_key": "x",
                    "icons": ["mdi:alert"],
                    "coefficient": 2.0,
                    "force_add": False,
                }
            ]
        },
    )
    desc = registry.get("ms", "foo").get("sensor")[0]  # type: ignore[union-attr]
    assert desc.extra["icons"] == ["mdi:alert"]
    assert desc.coefficient == 2.0
    assert desc.force_add is False


def test_restore_flag_captured() -> None:
    """The restore opt-in is read from the descriptor."""
    registry = DeviceRegistry()
    _load_product(
        registry,
        {
            "sensor": [
                {"dp_id": 5, "translation_key": "x", "restore": True},
                {"dp_id": 6, "translation_key": "y", "restore": False},
                {"dp_id": 7, "translation_key": "z"},
            ]
        },
    )
    descriptors = registry.get("ms", "foo").get("sensor")  # type: ignore[union-attr]
    assert [desc.restore for desc in descriptors] == [True, False, False]
    assert "restore" not in descriptors[0].extra


def test_category_default_fallback_merge() -> None:
    """Specific platform entries win and unmapped platforms fall back."""
    registry = DeviceRegistry()
    registry._load_category_defaults(
        "_category_ggq.yaml",
        {
            "entities": {
                "sensor": [{"dp_id": 9, "translation_key": "category_dp"}],
                "button": [{"dp_id": 10, "translation_key": "button_dp"}],
            }
        },
    )
    registry._load_product({
        "category": "ggq",
        "product_id": "hfgdqhho",
        "entities": {"sensor": [{"dp_id": 7, "translation_key": "specific"}]},
    })
    device = registry.get("ggq", "hfgdqhho")
    assert device is not None
    assert [d.dp_id for d in device.get("sensor")] == [7]
    assert [d.dp_id for d in device.get("button")] == [10]
    assert device.get("unknown_platform") == []


def test_parse_entity_missing_dp_id_raises() -> None:
    """An entity without dp_id is rejected."""
    registry = DeviceRegistry()
    try:
        _load_product(registry, {"sensor": [{"translation_key": "x"}]})
    except DeviceRegistryError as exc:
        assert "dp_id" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_parse_entity_non_dict_handlers_raises() -> None:
    """Handlers must be a mapping."""
    registry = DeviceRegistry()
    try:
        _load_product(registry, {"sensor": [{"dp_id": 5, "handlers": "bad"}]})
    except DeviceRegistryError as exc:
        assert "handlers" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_parse_entity_non_dict_handlers_raises_without_dp_id() -> None:
    """A single-entity platform without dp_id still reports a valid error."""
    registry = DeviceRegistry()
    try:
        _load_product(
            registry, {"light": [{"translation_key": "x", "handlers": "bad"}]}
        )
    except DeviceRegistryError as exc:
        assert "handlers" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_parse_entity_unknown_handler_role_raises() -> None:
    """An unrecognised handler role (e.g. a typo) is rejected, not silently dropped."""
    registry = DeviceRegistry()
    try:
        _load_product(
            registry,
            {
                "sensor": [
                    {"dp_id": 5, "handlers": {"unknown_key": "battery.battery_enum"}}
                ]
            },
        )
    except DeviceRegistryError as exc:
        assert "unknown handler roles" in str(exc)
        assert "unknown_key" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_parse_entity_removed_kind_field_raises() -> None:
    """A descriptor still carrying the removed 'kind' field fails loudly.

    Unknown keys are otherwise collected into ``extra`` and silently ignored,
    which would let a reintroduced ``kind:`` look like it worked.
    """
    registry = DeviceRegistry()
    with pytest.raises(DeviceRegistryError, match="removed 'kind' field"):
        _load_product(
            registry,
            {"sensor": [{"dp_id": 7, "kind": "battery", "device_class": "battery"}]},
        )


def test_parse_entity_legacy_keys_string_coerced() -> None:
    """A single-string legacy_keys is coerced to a list."""
    registry = DeviceRegistry()
    _load_product(
        registry,
        {"sensor": [{"dp_id": 5, "translation_key": "new", "legacy_keys": "old"}]},
    )
    products = registry.get("ms", "foo")
    assert products is not None
    desc = products.get("sensor")[0]
    assert desc.legacy_keys == ["old"]


def test_parse_entity_legacy_keys_invalid_type_raises() -> None:
    """An unsupported legacy_keys type is rejected."""
    registry = DeviceRegistry()
    try:
        _load_product(registry, {"sensor": [{"dp_id": 5, "legacy_keys": 42}]})
    except DeviceRegistryError as exc:
        assert "legacy_keys" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_parse_entity_legacy_keys_non_string_item_raises() -> None:
    """A list item that is not a string is rejected."""
    registry = DeviceRegistry()
    try:
        _load_product(registry, {"sensor": [{"dp_id": 5, "legacy_keys": [123]}]})
    except DeviceRegistryError as exc:
        assert "legacy_keys" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_climate_valid_hvac_modes_are_captured() -> None:
    """Valid climate HVAC modes and switch mode parse into the descriptor."""
    registry = DeviceRegistry()
    _load_product(
        registry,
        {"climate": [{"translation_key": "thermostat", "hvac_modes": ["off", "heat"]}]},
    )
    desc = registry.get("ms", "foo").get("climate")[0]  # type: ignore[union-attr]
    assert desc.extra["hvac_modes"] == ["off", "heat"]

    registry = DeviceRegistry()
    _load_product(registry, {"climate": [{"hvac_switch_mode": "heat"}]})
    switch_desc = registry.get("ms", "foo").get("climate")[0]  # type: ignore[union-attr]
    assert switch_desc.extra["hvac_switch_mode"] == "heat"


def test_climate_unknown_hvac_mode_raises() -> None:
    """An HVAC mode that is not a valid HVACMode is rejected."""
    registry = DeviceRegistry()
    try:
        _load_product(registry, {"climate": [{"hvac_modes": ["off", "warp"]}]})
    except DeviceRegistryError as exc:
        assert "unknown hvac_mode" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_climate_hvac_modes_non_list_raises() -> None:
    """A non-list hvac_modes value is rejected."""
    registry = DeviceRegistry()
    try:
        _load_product(registry, {"climate": [{"hvac_modes": "off"}]})
    except DeviceRegistryError as exc:
        assert "hvac_modes must be a list" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_climate_unknown_hvac_switch_mode_raises() -> None:
    """An invalid hvac_switch_mode is rejected."""
    registry = DeviceRegistry()
    try:
        _load_product(registry, {"climate": [{"hvac_switch_mode": "warp"}]})
    except DeviceRegistryError as exc:
        assert "unknown hvac_switch_mode" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_validate_descriptor_missing_product_id_raises() -> None:
    """A descriptor without product_id is rejected."""
    registry = DeviceRegistry()
    try:
        registry._load_product({"category": "ms", "entities": {}})
    except DeviceRegistryError as exc:
        assert "product_id" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_validate_descriptor_missing_category_raises() -> None:
    """A descriptor without category is rejected."""
    registry = DeviceRegistry()
    try:
        registry._load_product({"product_id": "foo", "entities": {}})
    except DeviceRegistryError as exc:
        assert "category" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


@pytest.mark.parametrize("field", ["model_name", "device_name"])
def test_validate_descriptor_non_string_name_field_raises(field: str) -> None:
    """A non-string model_name/device_name is rejected."""
    registry = DeviceRegistry()
    try:
        registry._load_product({
            "category": "ms",
            "product_id": "foo",
            "entities": {},
            field: ["not", "a", "string"],
        })
    except DeviceRegistryError as exc:
        assert field in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_load_product_non_dict_entities_raises() -> None:
    """A non-mapping entities value is rejected."""
    registry = DeviceRegistry()
    try:
        registry._load_product({
            "category": "ms",
            "product_id": "foo",
            "entities": "oops",
        })
    except DeviceRegistryError as exc:
        assert "entities" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_load_category_defaults_non_dict_entities_raises() -> None:
    """A category-default file with non-mapping entities is rejected."""
    registry = DeviceRegistry()
    try:
        registry._load_category_defaults("_category_ggq.yaml", {"entities": "oops"})
    except DeviceRegistryError as exc:
        assert "entities" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_load_product_non_list_platform_raises() -> None:
    """A platform whose entities value is not a list is rejected."""
    registry = DeviceRegistry()
    try:
        registry._load_product({
            "category": "ms",
            "product_id": "foo",
            "entities": {"sensor": "oops"},
        })
    except DeviceRegistryError as exc:
        assert "must be a list" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_load_category_defaults_non_list_platform_raises() -> None:
    """A category-default platform whose entities value is not a list is rejected."""
    registry = DeviceRegistry()
    try:
        registry._load_category_defaults(
            "_category_ggq.yaml", {"entities": {"sensor": "oops"}}
        )
    except DeviceRegistryError as exc:
        assert "must be a list" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_resolved_entity_category() -> None:
    """A valid entity_category resolves to an HA enum."""
    resolved = _descriptor().resolved_entity_category()
    assert resolved is not None
    assert resolved.value == "diagnostic"


def test_resolved_entity_category_unknown_raises() -> None:
    """An unknown entity_category raises DeviceRegistryError."""
    desc = EntityDescriptor(platform="sensor", dp_id=1, entity_category="nope")
    try:
        desc.resolved_entity_category()
    except DeviceRegistryError as exc:
        assert "entity_category" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_resolved_entity_category_none() -> None:
    """A descriptor without entity_category resolves to None."""
    assert (
        EntityDescriptor(platform="sensor", dp_id=1).resolved_entity_category() is None
    )


def test_resolved_handler_none_when_unset() -> None:
    """Handlers that are not set resolve to None."""
    assert _descriptor().resolved_handler("read") is None
    assert _descriptor().resolved_handler("when") is None


def test_resolved_handler_bad_path_raises_descriptor_error() -> None:
    """A bad handler path surfaces as a descriptor-scoped DeviceRegistryError."""
    desc = EntityDescriptor(
        platform="sensor", dp_id=7, handlers={"read": "battery.does_not_exist"}
    )
    try:
        desc.resolved_handler("read")
    except DeviceRegistryError as exc:
        assert "read" in str(exc)
        assert "battery.does_not_exist" in str(exc)
        assert "sensor" in str(exc)
    else:
        raise AssertionError("expected DeviceRegistryError")


def test_load_skips_schema_and_loads_category_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load() skips _schema.yaml and loads _category_ prefix files."""
    monkeypatch.setattr(dr, "_DEVICES_DIR", tmp_path)
    (tmp_path / "_schema.yaml").write_text("schema: true\n", encoding="utf-8")
    (tmp_path / "_category_ggq.yaml").write_text(
        "entities:\n  sensor:\n    - dp_id: 9\n      translation_key: cat_dp\n",
        encoding="utf-8",
    )
    (tmp_path / "g_prod.yaml").write_text(
        "category: ggq\n"
        "product_id: prod\n"
        "entities:\n"
        "  sensor:\n"
        "    - dp_id: 1\n"
        "      translation_key: x\n"
        "      handlers:\n"
        "        when: fingerbot.mode.in_program_mode\n",
        encoding="utf-8",
    )
    registry = DeviceRegistry.load()
    assert registry.get("ggq", "prod") is not None
    desc = registry.get("ggq", "prod").get("sensor")[0]  # type: ignore[union-attr]
    resolved = desc.resolved_handler("when")
    assert resolved is not None
    assert resolved.__name__ == "in_program_mode"
    assert registry._category_defaults["ggq"]["sensor"][0].dp_id == 9


def test_state_class_and_precision_passthrough() -> None:
    """state_class and suggested_display_precision are preserved."""
    desc = EntityDescriptor(
        platform="sensor",
        dp_id=1,
        state_class="measurement",
        suggested_display_precision=2,
    )
    assert desc.state_class == "measurement"
    assert desc.suggested_display_precision == 2


def test_parse_yaml_non_mapping_root_raises(tmp_path: Path) -> None:
    """A YAML root that is not a mapping raises DeviceRegistryError."""
    bad = tmp_path / "bad.yaml"
    bad.write_text("- just\n- a\n- list\n", encoding="utf-8")

    with pytest.raises(DeviceRegistryError, match="must be a mapping"):
        dr._parse_yaml(bad)


def test_device_entities_get_specific_over_default() -> None:
    """Specific platform entries take precedence over category defaults."""
    de = DeviceEntities(category="c", product_id="p")
    de.category_defaults = {"sensor": [EntityDescriptor(platform="sensor", dp_id=1)]}
    de.entities = {}
    assert [e.dp_id for e in de.get("sensor")] == [1]
    de.entities = {"sensor": [EntityDescriptor(platform="sensor", dp_id=9)]}
    assert [e.dp_id for e in de.get("sensor")] == [9]


def test_device_entities_empty_list_suppresses_default() -> None:
    """An explicitly empty per-product list suppresses the category default."""
    de = DeviceEntities(category="c", product_id="p")
    de.category_defaults = {"sensor": [EntityDescriptor(platform="sensor", dp_id=1)]}
    de.entities = {"sensor": []}
    assert de.get("sensor") == []


def _mapped_ids(device: DeviceEntities) -> frozenset[int]:
    """Return the mapped ids for a registry entry patched into the singleton."""
    return dr.get_mapped_dp_ids(device.category, device.product_id)


def test_get_mapped_dp_ids_unknown_product_is_empty() -> None:
    """An unregistered product has no known ids."""
    assert dr.get_mapped_dp_ids("nope", "missing") == frozenset()


def test_get_mapped_dp_ids_collects_entity_and_auxiliary_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Composite descriptors contribute their own and their auxiliary ids."""
    registry = DeviceRegistry()
    device = DeviceEntities(category="zz", product_id="zz1")
    device.entities = {
        "sensor": [
            EntityDescriptor(
                platform="sensor",
                dp_id=7,
                extra={"icons": ["mdi:battery"], "battery_dp_id": 13},
            )
        ],
        "cover": [
            EntityDescriptor(
                platform="cover",
                dp_id=0,
                extra={"state_dp_id": 1, "position_set_dp_id": 2, "position_dp_id": 3},
            )
        ],
        "lock": [EntityDescriptor(platform="lock", dp_id=47, door_dp_id=40)],
    }
    registry._products[("zz", "zz1")] = device
    monkeypatch.setattr(dr, "get_registry", lambda: registry)
    assert _mapped_ids(device) == frozenset({7, 13, 1, 2, 3, 47, 40})


def test_get_mapped_dp_ids_ignores_non_dp_extras() -> None:
    """Extras that are not data point references must not be collected."""
    assert dr._descriptor_dp_ids(
        EntityDescriptor(
            platform="sensor",
            dp_id=105,
            extra={"bitmap_mask": 3, "brightness_min": 1, "brightness_max": 100},
        )
    ) == {105}


def test_get_mapped_dp_ids_expands_nested_dp_references() -> None:
    """A dict of preset-mode ids contributes every value it holds."""
    descriptor = EntityDescriptor(
        platform="climate",
        dp_id=0,
        extra={"preset_mode_dp_ids": {"away": 106, "none": 106}},
    )
    assert dr._descriptor_dp_ids(descriptor) == {106}


def test_get_mapped_dp_ids_expands_list_dp_references() -> None:
    """A list of ids contributes each entry."""
    descriptor = EntityDescriptor(
        platform="number", dp_id=0, extra={"state_dp_ids": [2, 3]}
    )
    assert dr._descriptor_dp_ids(descriptor) == {2, 3}


@pytest.mark.parametrize("value", [True, False, "3", 3.5, None])
def test_descriptor_dp_ids_skips_non_integer_references(value: object) -> None:
    """Only plain integer data point ids are collected."""
    descriptor = EntityDescriptor(platform="sensor", dp_id=0, extra={"x_dp_id": value})
    assert dr._descriptor_dp_ids(descriptor) == set()


def test_descriptor_dp_ids_skips_zero_reference() -> None:
    """A zero id is a placeholder, not a data point."""
    descriptor = EntityDescriptor(
        platform="sensor", dp_id=0, extra={"state_dp_id": 0}, door_dp_id=0
    )
    assert dr._descriptor_dp_ids(descriptor) == set()


def test_get_mapped_dp_ids_uses_category_defaults() -> None:
    """A product with no per-platform override still inherits its category."""
    mapped = dr.get_mapped_dp_ids("ms", "bvclwu9b")
    assert {21, 8, 40} <= mapped
    assert 47 in mapped


def test_get_mapped_dp_ids_prefers_product_over_category_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The category default is not merged in when the product overrides it."""
    registry = DeviceRegistry()
    device = DeviceEntities(category="zz2", product_id="zz2")
    device.category_defaults = {
        "sensor": [EntityDescriptor(platform="sensor", dp_id=1)]
    }
    device.entities = {"sensor": [EntityDescriptor(platform="sensor", dp_id=2)]}
    registry._products[("zz2", "zz2")] = device
    monkeypatch.setattr(dr, "get_registry", lambda: registry)
    assert _mapped_ids(device) == frozenset({2})


def test_get_mapped_dp_ids_includes_handler_only_specs() -> None:
    """Data points known only from a shared handler spec count as mapped."""
    assert {8, 15, 17, 121} <= dr.get_mapped_dp_ids("szjqr", "riecov42")


# The ``kg`` Fingerbot Plus products, and the data points upstream's
# mapping declares for them. Held here so a future edit that renumbers a data
# point is caught rather than silently reaching for the wrong one on-device.
_KG_FINGERBOT_PLUS = ("6jcvqwh0", "mknd4lci", "riecov42")

_KG_FINGERBOT_PLUS_MAPPING: dict[str, list[tuple[int, str, str | None]]] = {
    "button": [(108, "push", "fingerbot.mode.in_push_mode")],
    "number": [
        (102, "down_position", "fingerbot.mode.not_in_program_mode"),
        (103, "hold_time", "fingerbot.mode.in_push_mode"),
        (106, "up_position", "fingerbot.mode.not_in_program_mode"),
        (109, "program_repeats_count", "fingerbot.mode.repeat_count_available"),
        (109, "program_idle_position", "fingerbot.mode.in_program_mode"),
    ],
    "select": [(101, "fingerbot_mode", None)],
    "text": [(109, "program", "fingerbot.mode.in_program_mode")],
}

_KG_DOWN_POSITION_FLOOR = 50


def test_fingerbot_touch_exposes_channels_settings_and_battery() -> None:
    """Map both channels, their settings, and the battery percentage."""
    product = get_registry().get("kg", "bs3ubslo")
    assert product is not None
    assert product.device_name == "Fingerbot Touch"
    assert product.entities.keys() == {"number", "select", "sensor", "switch"}
    assert not product.get("button")
    modes = product.get("select")
    assert [(desc.dp_id, desc.translation_key) for desc in modes] == [
        (101, "fingerbot_mode_1"),
        (102, "fingerbot_mode_2"),
    ]
    assert all(desc.options == ["Push", "Switch", "Program"] for desc in modes)
    assert all(desc.entity_category == "config" for desc in modes)
    switches = product.get("switch")
    assert [(desc.dp_id, desc.translation_key) for desc in switches] == [
        (1, "switch"),
        (2, "switch_2"),
        (105, "touch_switch_1"),
        (106, "touch_switch_2"),
        (107, "switch_invert_1"),
        (108, "switch_invert_2"),
    ]
    assert all(desc.resolved_handler("when") is None for desc in switches[2:])
    assert all(desc.entity_category == "config" for desc in switches[2:])
    assert all(desc.icon == "mdi:gesture-tap" for desc in switches[:2])
    numbers = product.get("number")
    assert [(desc.dp_id, desc.translation_key) for desc in numbers] == [
        (103, "touch_duration_1"),
        (104, "touch_duration_2"),
        (117, "touch_off_duration_1"),
        (118, "touch_off_duration_2"),
        (119, "double_tap_interval_1"),
        (120, "double_tap_interval_2"),
    ]
    assert all(desc.entity_category == "config" for desc in numbers)
    config_entities = [*modes, *switches[2:], *numbers]
    assert [
        desc.translation_key
        for desc in sorted(config_entities, key=lambda desc: desc.name or "")
    ] == [
        f"{key}_{channel}"
        for key in (
            "double_tap_interval",
            "switch_invert",
            "fingerbot_mode",
            "touch_off_duration",
            "touch_duration",
            "touch_switch",
        )
        for channel in (1, 2)
    ]
    for duration in numbers[:4]:
        assert duration.unit == "s"
        assert duration.coefficient == 1000.0
        assert (duration.min_value, duration.max_value, duration.step) == (0.1, 10, 0.1)
    for interval in numbers[4:]:
        assert interval.unit == "ms"
        assert interval.coefficient == 1.0
        assert (interval.min_value, interval.max_value, interval.step) == (0, 100, 1)
    (battery,) = product.get("sensor")
    assert battery.dp_id == 115
    assert battery.translation_key == "battery"
    assert battery.device_class == "battery"
    assert battery.unit == "%"
    assert dr.get_mapped_dp_ids("kg", "bs3ubslo") == frozenset({
        1,
        2,
        101,
        102,
        103,
        104,
        105,
        106,
        107,
        108,
        115,
        117,
        118,
        119,
        120,
    })


@pytest.mark.parametrize(
    "modes",
    [(0, 1), (1, 0), (2, 0), (None, 2)],
)
def test_fingerbot_touch_actions_and_off_duration_follow_channel_mode(
    modes: tuple[int | None, int | None],
) -> None:
    """Check Push and Switch availability independently for both channels."""
    product = get_registry().get("kg", "bs3ubslo")
    assert product is not None
    datapoints = {
        dp_id: SimpleNamespace(value=value) if value is not None else None
        for dp_id, value in zip((101, 102, 103, 104), (*modes, 300, 2000), strict=True)
    }
    entity = SimpleNamespace(device=SimpleNamespace(datapoints=datapoints))
    switches = product.get("switch")[:2]
    off_durations = product.get("number")[2:4]
    for switch_desc, duration_desc, mode, seconds in zip(
        switches, off_durations, modes, (0.3, 2.0), strict=True
    ):
        switch_available = switch_desc.resolved_handler("when")
        off_duration_available = duration_desc.resolved_handler("when")
        pulse_duration = switch_desc.resolved_handler("pulse")
        assert switch_available is not None
        assert off_duration_available is not None
        assert pulse_duration is not None
        assert switch_available(entity, product) is (mode in (0, 1))
        assert off_duration_available(entity, product) is (mode == 1)
        assert pulse_duration(entity, switch_desc.dp_id) == (
            seconds if mode == 0 else None
        )


@pytest.mark.parametrize("product_id", _KG_FINGERBOT_PLUS)
def test_kg_fingerbot_mapping_matches_upstream(product_id: str) -> None:
    """Each ``kg`` data point, its translation key and its mode gate are as upstream.

    These products shipped with only their ``switch`` and ``sensor`` blocks, so
    the upstream numbers, mode select, push button and program text were never
    reachable, and ``6jcvqwh0`` had no ``kg`` descriptor at all so it loaded
    with no entities. The data points are not the same as the ``szjqr``
    Fingerbot's, so each one is asserted individually.
    """
    product = get_registry().get("kg", product_id)
    assert product is not None, f"kg/{product_id} is not in the registry"

    for platform, expected in _KG_FINGERBOT_PLUS_MAPPING.items():
        declared = [
            (desc.dp_id, desc.translation_key, desc.handlers.get("when"))
            for desc in product.get(platform)
        ]
        assert declared == expected, f"kg/{product_id} {platform} is not as upstream"


@pytest.mark.parametrize("product_id", _KG_FINGERBOT_PLUS)
def test_kg_fingerbot_products_are_identical(product_id: str) -> None:
    """The ``kg`` products are one device, so their descriptors must agree."""
    for other in _KG_FINGERBOT_PLUS:
        reference = get_registry().get("kg", other)
        product = get_registry().get("kg", product_id)
        assert reference is not None, f"kg/{other} is not in the registry"
        assert product is not None, f"kg/{product_id} is not in the registry"
        for platform in _KG_FINGERBOT_PLUS_MAPPING:
            assert product.get(platform) == reference.get(platform), (
                f"kg/{product_id} {platform} differs from kg/{other}"
            )


@pytest.mark.parametrize("product_id", _KG_FINGERBOT_PLUS)
def test_kg_mode_gated_descriptors_expose_a_mode_select(product_id: str) -> None:
    """A ``fingerbot.mode.*`` gate is inert without a mode select to read.

    As with the ``szjqr`` Fingerbots, these descriptors hide and show entities
    from the device's mode, but nothing exposed the mode itself.
    """
    product = get_registry().get("kg", product_id)
    assert product is not None
    gates = [
        role_path
        for platform in _KG_FINGERBOT_PLUS_MAPPING
        for desc in product.get(platform)
        for role_path in desc.handlers.values()
        if role_path.startswith("fingerbot.mode.")
    ]
    mode_selects = [
        desc
        for desc in product.get("select")
        if desc.translation_key == "fingerbot_mode"
    ]
    assert gates, f"kg/{product_id} unexpectedly gates on nothing"
    assert len(mode_selects) == 1, f"kg/{product_id} needs exactly one mode select"


@pytest.mark.parametrize("product_id", _KG_FINGERBOT_PLUS)
def test_kg_down_position_can_reach_half_way(product_id: str) -> None:
    """``down_position`` must not exclude 50 %, the finger's mid-travel position.

    Matches the floor the ``szjqr`` descriptors use. Upstream's shared
    ``TuyaBLEDownPositionDescription`` still defaults to 51, so this is stated
    explicitly rather than inherited.
    """
    product = get_registry().get("kg", product_id)
    assert product is not None
    down = [
        desc
        for desc in product.get("number")
        if desc.translation_key == "down_position"
    ]
    assert len(down) == 1, f"kg/{product_id} needs exactly one down_position"
    assert down[0].min_value == _KG_DOWN_POSITION_FLOOR
    assert down[0].max_value is not None, f"kg/{product_id} down_position has no max"
    assert down[0].max_value >= 50


def test_sensor_dp_types_require_a_report_gate() -> None:
    """A declared sensor wire type must participate in the setup ``has_id`` gate.

    Force-added sensors still omit the inert field. Report-only
    subsets use ``force_add: false`` so a mismatched type creates no entity.
    """
    offenders = [
        f"{product.category}/{product.product_id} dp_id {desc.dp_id}"
        for product in get_registry().products.values()
        for desc in product.get("sensor")
        if desc.dp_type is not None and desc.force_add
    ]
    assert offenders == []


# The field set every sensor must carry to be a well-formed battery or
# temperature reading. These replace the ``kind: battery`` / ``kind:
# temperature`` annotations, which were inert: the sensor builder always
# passes an explicit ``description``, so a kind class's ``default_factory``
# could never take effect. Keyed on ``device_class`` so the rule still holds
# for descriptors that never carried the annotation.
_REQUIRED_SENSOR_FIELDS: dict[str, dict[str, str]] = {
    "battery": {
        "unit": "%",
        "state_class": "measurement",
        "entity_category": "diagnostic",
    },
    "temperature": {"unit": "°C", "state_class": "measurement"},
}


def _missing_required_fields(desc: dr.EntityDescriptor) -> list[str]:
    """Return the required fields a battery/temperature sensor does not set."""
    required = _REQUIRED_SENSOR_FIELDS.get(desc.device_class or "", {})
    return sorted(
        field for field, value in required.items() if getattr(desc, field) != value
    )


@pytest.mark.parametrize("device_class", sorted(_REQUIRED_SENSOR_FIELDS))
def test_battery_and_temperature_sensors_are_fully_described(
    device_class: str,
) -> None:
    """Battery and temperature sensors carry every field their class needs.

    ``kind`` used to name a mapping class here, but the sensor builder always
    passes its own ``description``, so the class defaults never applied and the
    annotation was documentation at best. Asserting the fields directly makes
    the rule enforceable and catches a partially declared sensor.
    """
    offenders = [
        f"{product.category}/{product.product_id} dp_id {desc.dp_id}"
        f" is missing {_missing_required_fields(desc)}"
        for product in get_registry().products.values()
        for desc in product.get("sensor")
        if desc.device_class == device_class and _missing_required_fields(desc)
    ]
    assert offenders == []


def _szjqr_products() -> list[DeviceEntities]:
    """Every Fingerbot-family product, in product-id order."""
    return sorted(
        (
            product
            for product in get_registry().products.values()
            if product.category == "szjqr"
        ),
        key=lambda product: product.product_id,
    )


def _szjqr_modes(product: DeviceEntities) -> list[str]:
    """Every handler path in a descriptor that gates on the device's mode."""
    return [
        role_path
        for desc in (
            product.get("button")
            + product.get("number")
            + product.get("select")
            + product.get("switch")
            + product.get("text")
        )
        for role_path in desc.handlers.values()
        if role_path.startswith("fingerbot.mode.")
    ]


def _mode_selects(product: DeviceEntities) -> list[EntityDescriptor]:
    """The mode selects a descriptor declares."""
    return [
        desc
        for desc in product.get("select")
        if desc.translation_key == "fingerbot_mode"
    ]


def test_every_mode_gated_descriptor_exposes_a_mode_select() -> None:
    """A ``fingerbot.mode.*`` gate is inert without a mode select to read.

    The gates decide which entities are available from the device's operating
    mode, but the mode itself lives on its own data point that no other entity
    exposes. A descriptor that used the gates without declaring that select had
    nothing to read the mode from, so the gated entities could not be offered.
    """
    missing = [
        f"{product.product_id} gates on mode "
        f"({sorted(set(_szjqr_modes(product)))}) but declares no mode select"
        for product in _szjqr_products()
        if _szjqr_modes(product) and not _mode_selects(product)
    ]
    assert missing == []


# Mode selects that differ from the Fingerbot Plus default
# ["push", "switch", "program"], mapped to the options they declare. The
# options map positionally onto the wire values the mode data point accepts.
_MODE_OPTIONS_BY_PRODUCT = {
    # The CBF02V2 reports ``mode`` as ``[click, long_press]``: no Program mode.
    "bo25vaxy": ["push", "switch"],
    # Only the ZX-5816's app "click" mode (wire value 0) is verified; the rest
    # of its mode enum is unknown, so no further options are claimed.
    "knp8dybt": ["click"],
}


def test_fingerbot_mode_select_is_uniform() -> None:
    """Every mode select offers the same modes, in the same order.

    The options map positionally onto the wire values the mode data point
    accepts, so the order is part of the contract rather than a preference. A
    product whose schema has no Program mode drops only that trailing option,
    and a product with an unverified mode enum declares only the options it has
    evidence for -- both are listed in ``_MODE_OPTIONS_BY_PRODUCT``.
    """
    offenders = [
        f"{product.product_id} declares {desc.options}"
        for product in _szjqr_products()
        for desc in _mode_selects(product)
        if desc.options
        != _MODE_OPTIONS_BY_PRODUCT.get(
            product.product_id, ["push", "switch", "program"]
        )
    ]
    assert offenders == []


def _declared_mode_dp(product: DeviceEntities) -> int:
    """The data point the product's descriptor resolves the mode to."""
    info = get_product_info_by_ids(product.category, product.product_id)
    mode_dp_id = info.fingerbot_mode_dp_id
    assert mode_dp_id is not None, (
        f"{product.category}/{product.product_id} declares no fingerbot mode"
    )
    return mode_dp_id


def test_fingerbot_mode_select_matches_the_declared_mode_data_point() -> None:
    """The mode select sits on the same data point the product declares.

    ``products.py`` is the only remaining record of which data point carries
    the mode for these devices; nothing else in a descriptor references it. This
    pins the select to that data point until the registry takes ownership of it.
    """
    offenders = [
        f"{product.product_id} mode select is on dp_id {desc.dp_id}, "
        f"but the product declares mode on {_declared_mode_dp(product)}"
        for product in _szjqr_products()
        for desc in _mode_selects(product)
        if desc.dp_id != _declared_mode_dp(product)
    ]
    assert offenders == []


def test_szjqr_down_position_never_excludes_half_way() -> None:
    """Any ``down_position`` that can reach 50 % must not start above it.

    The finger pushes from its fully raised position, which the devices report
    as 100 %, and 50 % is mid-travel. A floor of 51 meant the slider could not
    be returned to the centre by hand once it had been moved. Descriptors that
    legitimately travel less far -- the CubeTouch and Nedis models stop at 30 %
    or start at 0 -- are unaffected, so the rule is stated as reachability
    rather than as a fixed floor.
    """
    offenders = [
        f"{product.product_id} down_position dp_id {desc.dp_id} spans "
        f"{desc.min_value}-{desc.max_value}"
        for product in _szjqr_products()
        for desc in product.get("number")
        if desc.translation_key == "down_position"
        and desc.max_value is not None
        and desc.max_value >= 50
        and desc.min_value is not None
        and desc.min_value > 50
    ]
    assert offenders == []


@pytest.mark.parametrize("product_id", ["6jcvqwh0", "h8kdwywx", "riecov42"])
def test_fingerbot_plus_products_are_fully_described(product_id: str) -> None:
    """The three incomplete Fingerbot Plus descriptors now match the complete one.

    ``blliqpsj`` is the reference: the same hardware under a different product
    id, with its push button, mode select and program text all declared. The
    other three shipped without them, so a push could not be triggered, the mode
    could not be read, and a program could not be edited from the UI.
    """
    reference = get_registry().get("szjqr", "blliqpsj")
    assert reference is not None
    product = get_registry().get("szjqr", product_id)
    assert product is not None

    for platform in ("button", "select", "text"):
        assert product.get(platform) == reference.get(platform), (
            f"{product_id} {platform} differs from blliqpsj"
        )


# A product is only worth a descriptor entry if the descriptor can stand on its
# own: the display name and the manufacturer both have to be declared there, or
# the device falls back to ``products.py``. Both rules below catch descriptors
# that would silently lose their name or their brand when that file goes away.
_MANUFACTURER_FROM_PRODUCTS = {
    "dd/6jxcdae1": "Comfamoli",
    "dd/nvfrtxlq": "Magiacous",
    "dd/umzu0c2y": "Magiacous",
    "ggq/fdrbxxbg": "Diivoo",
    "ggq/jntxv3q4": "Insoma",
    "ggq/qycalacn": "Yohgee",
    "sfkzq/16wgjvck": "Ferrex",
    "dcb/fab74vxu": "PARKSIDE",
    "dcb/r04rvmaq": "PARKSIDE",
    "dcb/vllfabvs": "PARKSIDE",
    "xdd/6tny2vqxktdzowt1": "Globo Lighting",
}

_NAMES_FROM_PRODUCTS = {
    "dd/nvfrtxlq": "LGB102 Magic Strip Lights",
    "ggq/fnlw6npo": "Irrigation computer",
    "ggq/jjqi2syk": "Irrigation computer",
    "ggq/qycalacn": "Dual water timer",
}

# Products that had no descriptor of their own until their entities were lifted
# out of the category defaults, the lock added in a previous change, and the
# 2026 Parkside 4 Ah battery (PAPP 204 A1) added for issue #103.
_NEW_DESCRIPTORS = (
    "dd/0qgrjxum",
    "dd/6jxcdae1",
    "dd/umzu0c2y",
    "jtmspro/ebd5e0uauqx0vfsp",
    "sfkzq/tqzkwarw",
    "cl/ulughw4g",
    "jtmspro/stugc8dl",
    "ms/0binhnjg",
    "ms/kdq0tdbz",
    "dcb/fab74vxu",
    "xdd/6tny2vqxktdzowt1",
)


@pytest.mark.parametrize(
    ("product_key", "manufacturer"), sorted(_MANUFACTURER_FROM_PRODUCTS.items())
)
def test_descriptor_declares_the_manufacturer(
    product_key: str, manufacturer: str
) -> None:
    """A branded product declares its manufacturer in its own descriptor.

    ``products.py`` is the only other record of this. Until a descriptor
    declares it, the manufacturer is invisible to anything reading the registry,
    and it disappears along with that file.
    """
    category, product_id = product_key.split("/")
    product = get_registry().get(category, product_id)
    assert product is not None, f"{product_key} is not in the registry"
    assert product.manufacturer == manufacturer


@pytest.mark.parametrize(
    ("product_key", "device_name"), sorted(_NAMES_FROM_PRODUCTS.items())
)
def test_descriptor_declares_a_device_name_that_lived_in_products(
    product_key: str, device_name: str
) -> None:
    """A descriptor must not rely on ``products.py`` for its display name."""
    category, product_id = product_key.split("/")
    product = get_registry().get(category, product_id)
    assert product is not None, f"{product_key} is not in the registry"
    assert product.device_name == device_name


@pytest.mark.parametrize("product_key", _NEW_DESCRIPTORS)
def test_new_descriptors_are_registered(product_key: str) -> None:
    """The products added in this change resolve, with a model name to match."""
    category, product_id = product_key.split("/")
    product = get_registry().get(category, product_id)
    assert product is not None, f"{product_key} is not in the registry"
    assert product.device_name, f"{product_key} has no device_name"
    assert product.model_name == product_id


# The 2026 Parkside batteries (issue #103) report DP 102 with Tuya enum
# indexes Charging=0, Discharging=1, Ready=2, Full=3, Sleep=4, Error=5. The
# descriptors had "Ready" first, so every label was shifted: a charging
# battery displayed "Ready", a finished charge displayed "Discharging", and
# "Full" never appeared -- the batteries report Ready once charged, not
# Full. DP 101 is in amperes: declared as mA, a drill load showed up in HA
# as 2 mA.
_2026_PARKSIDE_BATTERIES = ("fab74vxu", "vllfabvs", "r04rvmaq")


@pytest.mark.parametrize("product_id", _2026_PARKSIDE_BATTERIES)
def test_2026_parkside_battery_status_matches_tuya_enum_order(
    product_id: str,
) -> None:
    """DP 102 option order must line up with the device's enum indexes."""
    product = get_registry().get("dcb", product_id)
    assert product is not None
    status = next(desc for desc in product.get("sensor") if desc.dp_id == 102)
    assert status.options == [
        "Charging",
        "Discharging",
        "Ready",
        "Full",
        "Sleep",
        "Error",
    ]


@pytest.mark.parametrize("product_id", _2026_PARKSIDE_BATTERIES)
def test_2026_parkside_discharging_current_is_in_amperes(
    product_id: str,
) -> None:
    """DP 101 reports amperes; declaring mA made a drill load read as 2 mA."""
    product = get_registry().get("dcb", product_id)
    assert product is not None
    current = next(desc for desc in product.get("sensor") if desc.dp_id == 101)
    assert current.unit == "A"


@pytest.mark.parametrize("product_id", ["0qgrjxum", "6jxcdae1", "umzu0c2y", "nvfrtxlq"])
def test_dd_descriptors_inherit_the_strip_light_mapping(product_id: str) -> None:
    """The ``dd`` descriptors are identity-only and inherit ``_category_dd.yaml``.

    ``dd_nvfrtxlq.yaml`` used to restate the category's light mapping field for
    field, so editing the category would have left that one product behind.
    All four now carry no entities of their own.
    """
    product = get_registry().get("dd", product_id)
    assert product is not None
    assert product.entities == {}, f"dd/{product_id} should inherit, not restate"

    light = product.get("light")
    assert light, f"dd/{product_id} inherits no light mapping"
    assert light[0].translation_key == "switch_led"
    assert light[0].extra == {
        "switch_dp_id": 1,
        "color_mode_dp_id": 2,
        "brightness_dp_id": 3,
        "color_temp_dp_id": 4,
        "color_data_dp_id": 5,
        "brightness_min": 0,
        "brightness_max": 1000,
    }


def test_globo_ceiling_light_maps_the_reported_data_points() -> None:
    """The Globo ``xdd`` ceiling light exposes on/off, brightness and colour temp.

    The reporter's cloud functions name ``switch_led``, ``work_mode``,
    ``bright_value`` (10-1000) and ``temp_value`` (0-1000), which is the Tuya
    light template's data points 1-4. No ``color_data`` data point is reported,
    so the light must not advertise a colour mode, and ``work_mode`` is still
    driven so a light left in scene mode follows a colour temperature write.
    """
    product = get_registry().get("xdd", "6tny2vqxktdzowt1")
    assert product is not None
    light = product.get("light")
    assert len(light) == 1
    assert light[0].translation_key == "switch_led"
    assert light[0].name == "Ceiling light"
    assert light[0].extra == {
        "switch_dp_id": 1,
        "color_mode_dp_id": 2,
        "brightness_dp_id": 3,
        "brightness_min": 10,
        "brightness_max": 1000,
        "color_temp_dp_id": 4,
        "color_temp_min": 0,
        "color_temp_max": 1000,
    }
    assert product.entities == {"light": light}


def test_dj_wall_lamp_inherits_the_dj_light_mapping() -> None:
    """The ``dj`` wall lamp is identity-only and inherits ``_category_dj.yaml``.

    ``dj`` lights use the standard Tuya light DPs 20-24 rather than the
    ``dd`` strip-light DPs 1-5, so the category needs its own default.
    """
    product = get_registry().get("dj", "joe8qqgiwhpqgwex")
    assert product is not None
    assert product.entities == {}
    assert product.manufacturer == "Tuya"
    assert product.device_name == "Smart LED Wall Lamp"

    light = product.get("light")
    assert len(light) == 1, "dj/joe8qqgiwhpqgwex must inherit exactly one light mapping"
    assert light[0].translation_key == "switch_led"
    assert light[0].extra == {
        "switch_dp_id": 20,
        "color_mode_dp_id": 21,
        "brightness_dp_id": 22,
        "color_temp_dp_id": 23,
        "color_data_dp_id": 24,
        "brightness_min": 10,
        "brightness_max": 1000,
        "color_temp_min": 0,
        "color_temp_max": 1000,
    }


def test_central_acesso_descriptor_matches_the_smart_cylinder_lock() -> None:
    """The new lock descriptor is the existing one under a new product id.

    All seven ``jtmspro`` products are the same lock, so a hand-written copy
    could drift freely. Asserting equality against an existing descriptor means
    a change to one has to be made to the other.
    """
    reference = get_registry().get("jtmspro", "hs21i377")
    product = get_registry().get("jtmspro", "ebd5e0uauqx0vfsp")
    assert reference is not None
    assert product is not None
    assert product.entities == reference.entities

    lock = product.get("lock")
    assert len(lock) == 1
    assert lock[0].dp_id == 47
    assert lock[0].door_dp_id == 40


def test_sgs01b_jr_descriptor_matches_the_sgs01_plant_sensor() -> None:
    """The ``gpkyrocn`` soil sensor is the SGS01 descriptor under a new product id.

    Issue #123 got the device working by copying ``zwjcy_gvygg3m8.yaml`` and
    changing only the product id. The cloud schema in ha-tuya-ble#328 added the
    DP 9 temperature unit, which only ``gpkyrocn`` declares, so the layouts must
    otherwise stay identical: a change to one descriptor has to be made to the
    other.
    """
    reference = get_registry().get("zwjcy", "gvygg3m8")
    product = get_registry().get("zwjcy", "gpkyrocn")
    assert reference is not None
    assert product is not None
    assert set(product.entities) == {"sensor", "select"}
    assert set(reference.entities) == {"sensor"}
    assert [desc.dp_id for desc in product.get("select")] == [9]
    temperature, *others = product.get("sensor")
    assert temperature.extra == {"unit_dp_id": 9}
    sensors_without_unit = [replace(temperature, extra={}), *others]
    assert sensors_without_unit == reference.get("sensor")
    assert product.device_name == "SGS01B-JR Soil Sensor"
    assert product.model_name == "gpkyrocn"


def test_numeric_sensor_device_classes_declare_a_valid_unit() -> None:
    """A sensor's device class must accept the unit its descriptor declares.

    Home Assistant logs a warning for a sensor whose unit is not valid for its
    device class -- for example a ``current`` sensor with no unit, which is
    what DP 157 on the older Parkside batteries had.
    """
    invalid = []
    for (category, product_id), product in get_registry().products.items():
        for desc in product.get("sensor"):
            if desc.device_class is None:
                continue
            units = DEVICE_CLASS_UNITS.get(SensorDeviceClass(desc.device_class))
            unit = resolve_unit(desc.unit)
            if units is not None and unit not in units:
                invalid.append(f"{category}/{product_id} DP {desc.dp_id}")
    assert not invalid, invalid


def test_climate_switch_action_valid_is_captured() -> None:
    """A switch-driven hvac action with a usable switch parses."""
    registry = DeviceRegistry()
    _load_product(
        registry,
        {
            "climate": [
                {
                    "hvac_switch_dp_id": 1,
                    "hvac_switch_mode": "heat",
                    "hvac_action_from_switch": True,
                },
                {"hvac_action_from_switch": False},
            ]
        },
    )
    descriptors = registry.get("ms", "foo").get("climate")  # type: ignore[union-attr]
    assert descriptors[0].extra["hvac_action_from_switch"] is True
    assert descriptors[1].extra["hvac_action_from_switch"] is False


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"hvac_action_from_switch": "yes"}, "must be a boolean"),
        ({"hvac_action_from_switch": True}, "positive hvac_switch_dp_id"),
        (
            {
                "hvac_action_from_switch": True,
                "hvac_switch_dp_id": True,
                "hvac_switch_mode": "heat",
            },
            "positive hvac_switch_dp_id",
        ),
        (
            {
                "hvac_action_from_switch": True,
                "hvac_switch_dp_id": 0,
                "hvac_switch_mode": "heat",
            },
            "positive hvac_switch_dp_id",
        ),
        (
            {"hvac_action_from_switch": True, "hvac_switch_dp_id": 1},
            "needs hvac_switch_mode",
        ),
        (
            {
                "hvac_action_from_switch": True,
                "hvac_switch_dp_id": 1,
                "hvac_switch_mode": "auto",
            },
            "needs hvac_switch_mode",
        ),
    ],
)
def test_climate_switch_action_invalid_raises(
    raw: dict[str, object], message: str
) -> None:
    """A switch-driven action without a usable switch is rejected."""
    with pytest.raises(DeviceRegistryError, match=message):
        _load_product(DeviceRegistry(), {"climate": [raw]})


def test_select_settable_options_valid_is_captured() -> None:
    """Settable options that are a subset of the options parse."""
    registry = DeviceRegistry()
    _load_product(
        registry,
        {
            "select": [
                {"dp_id": 5, "options": ["1", "2", "3"], "settable_options": ["1"]},
                {"dp_id": 6, "options": ["a"]},
            ]
        },
    )
    descriptors = registry.get("ms", "foo").get("select")  # type: ignore[union-attr]
    assert descriptors[0].extra["settable_options"] == ["1"]
    assert "settable_options" not in descriptors[1].extra


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"options": ["1"], "settable_options": "1"}, "list of strings"),
        ({"options": ["1"], "settable_options": [1]}, "list of strings"),
        ({"options": ["1"], "settable_options": ["2"]}, "subset of options"),
        ({"settable_options": ["1"]}, "subset of options"),
    ],
)
def test_select_settable_options_invalid_raises(
    raw: dict[str, object], message: str
) -> None:
    """Settable options must be strings drawn from the declared options."""
    with pytest.raises(DeviceRegistryError, match=message):
        _load_product(DeviceRegistry(), {"select": [{"dp_id": 5, **raw}]})


def test_sensor_report_options_valid_are_captured() -> None:
    """Gating and throttling options parse into the descriptor extras."""
    registry = DeviceRegistry()
    _load_product(
        registry,
        {
            "sensor": [
                {
                    "dp_id": 3,
                    "active_dp_id": 1,
                    "report_min_change": 5,
                    "report_max_interval": 0.5,
                }
            ]
        },
    )
    desc = registry.get("ms", "foo").get("sensor")[0]  # type: ignore[union-attr]
    assert desc.extra == {
        "active_dp_id": 1,
        "report_min_change": 5,
        "report_max_interval": 0.5,
    }


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"active_dp_id": 0}, "active_dp_id must be a positive integer"),
        ({"active_dp_id": True}, "active_dp_id must be a positive integer"),
        ({"active_dp_id": "1"}, "active_dp_id must be a positive integer"),
        ({"report_min_change": -1}, "report_min_change must be a non-negative"),
        ({"report_min_change": True}, "report_min_change must be a non-negative"),
        ({"report_max_interval": "30"}, "report_max_interval must be a non-negative"),
    ],
)
def test_sensor_report_options_invalid_raises(
    raw: dict[str, object], message: str
) -> None:
    """Gating and throttling options must be well-formed numbers."""
    with pytest.raises(DeviceRegistryError, match=message):
        _load_product(DeviceRegistry(), {"sensor": [{"dp_id": 3, **raw}]})


def test_ldcg_brightness_thermometer_maps_the_reported_data_points() -> None:
    """The ``ldcg`` Brightness Thermometer reports lux, temperature and humidity.

    The device's cloud schema names ``bright_value`` (DP 2, lux, scale 0),
    ``battery_percentage`` (DP 4), ``temp_current`` (DP 6, scale 1) and
    ``humidity_value`` (DP 7, scale 1). The bare DP ids are kept as legacy
    keys so an entity created by a hand-written descriptor is adopted.
    """
    product = get_registry().get("ldcg", "nbb3feq2")
    assert product is not None
    assert product.manufacturer == "Tuya"
    assert product.device_name == "Brightness Thermometer"
    by_key = {
        desc.translation_key: (desc.dp_id, desc.coefficient, desc.legacy_keys)
        for desc in product.get("sensor")
    }
    assert by_key == {
        "illuminance": (2, 1.0, ["2"]),
        "temperature": (6, 10.0, ["6"]),
        "humidity": (7, 10.0, ["7"]),
        "battery": (4, 1.0, None),
    }


def test_ldcg_rv_tank_sensor_maps_distance_to_liquid() -> None:
    """The ``ldcg`` RV Tank Sensor Monitor reports one distance, not a brightness.

    Tuya files this ultrasonic tank sensor under the luminance category and its
    cloud schema names the only data point ``bright_value`` (DP 2), but the
    value is the distance from the sensor to the liquid surface in millimetres.
    ``liquid_depth`` is kept as a legacy key so an entity created by a
    hand-written descriptor is adopted.
    """
    product = get_registry().get("ldcg", "vsa5hkds")
    assert product is not None
    assert product.device_name == "RV Tank Sensor Monitor"
    (desc,) = product.get("sensor")
    assert (desc.dp_id, desc.translation_key, desc.legacy_keys) == (
        2,
        "distance_to_liquid",
        ["liquid_depth"],
    )
    assert (desc.device_class, desc.unit) == ("distance", "mm")


def test_product_security_mode_is_loaded() -> None:
    """A descriptor can force the classic login channel."""
    registry = DeviceRegistry()
    registry._load_product({
        "category": "ms",
        "product_id": "foo",
        "security_mode": "classic",
        "entities": {},
    })
    device = registry.get("ms", "foo")
    assert device is not None
    assert device.security_mode is SecurityMode.CLASSIC


@pytest.mark.parametrize(
    ("category", "product_id"),
    [
        ("mt", "axcgw2ox"),
        ("cl", "dmpnppa5"),
        ("kg", "riecov42"),
        ("szjqr", "xhf790if"),
        ("dcb", "ajrhf1aj"),
        ("dcb", "fay1puxy"),
        ("dcb", "r04rvmaq"),
        ("dcb", "fab74vxu"),
    ],
)
def test_legacy_key_products_force_classic_login(
    category: str, product_id: str
) -> None:
    """Products silent under the v2 login key are marked classic (#311)."""
    device = get_registry().get(category, product_id)
    assert device is not None
    assert device.security_mode is SecurityMode.CLASSIC


def test_seckey_classic_product_forces_v2_login() -> None:
    """A classic product needing the SecKey login is marked v2 (#257)."""
    device = get_registry().get("jtmspro", "ahz7wpy9")
    assert device is not None
    assert device.security_mode is SecurityMode.V2


def test_szjqr_riecov42_twin_is_not_marked_classic() -> None:
    """Only the kg Fingerbot Plus evidence exists; the szjqr twin stays unmarked."""
    device = get_registry().get("szjqr", "riecov42")
    assert device is not None
    assert device.security_mode is None


def test_product_security_mode_rejects_unknown_value() -> None:
    """Only the known login channels are accepted."""
    registry = DeviceRegistry()
    with pytest.raises(DeviceRegistryError):
        registry._load_product({
            "category": "ms",
            "product_id": "foo",
            "security_mode": "legacy",
            "entities": {},
        })
