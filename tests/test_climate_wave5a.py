"""Wave 5a regression tests: F-16(2) missing/None YAML device models across platforms,
F-16(3) zone '0'/'#0' canonicalization and climate-only -4-0 -> -4-#0 registry migration,
and F-17(1) Gen B deferred *#4*0#0*20## sweep decoupled from critical startup readiness.
"""

from __future__ import annotations

import asyncio
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from OWNd.message import OWNHeatingEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import (
    alarm_control_panel,
    binary_sensor,
    button,
    climate,
    light,
    sensor,
    switch,
)
from custom_components.myhome import (
    gateway as gateway_module,
)
from custom_components.myhome.climate_discovery import ZoneDiscovery
from custom_components.myhome.const import (
    CONF_BUS_INTERFACE,
    CONF_CENTRAL,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_ENTITIES,
    CONF_FILE_PATH,
    CONF_FIRMWARE,
    CONF_MANUFACTURER,
    CONF_WHERE,
    CONF_WHO,
    CONF_ZONE,
    DOMAIN,
)
from custom_components.myhome.discovery import DeviceContext
from custom_components.myhome.gateway import (
    ALL_ACTUATORS_REQUEST,
    CENTRAL_STATUS_REQUEST,
    DEFERRED_STARTUP_ALL_ACTUATORS_REQUEST,
    MyHOMEGatewayHandler,
)
from custom_components.myhome.legacy_yaml import (
    CONF_MIGRATED_YAML_PLATFORMS,
    canonicalise_imported_platforms,
)
from custom_components.myhome.typing_compat import device_info_to_dict
from custom_components.myhome.validate import (
    climate_schema,
    light_schema,
    media_player_schema,
    sensor_schema,
)
from tests.conftest import attach_runtime


def _make_entry(hass: HomeAssistant, mac: str, model: str = "F461") -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.185",
            CONF_PORT: 20000,
            CONF_PASSWORD: "x",
            CONF_NAME: model,
            CONF_FIRMWARE: "1.1.8" if model == "MH200N" else "2.0.11",
            CONF_MAC: mac,
        },
        unique_id=mac,
    )
    entry.add_to_hass(hass)
    return entry


def _mock_gateway(entry: MockConfigEntry, mac: str) -> Any:
    gw = MagicMock()
    gw.mac = mac
    gw.unique_id = mac
    gw.id = mac
    gw.model = "F461"
    gw.log_id = "[TestGW]"
    gw.config_entry = entry
    gw.is_connected = True
    gw.is_follower = False
    gw.is_secondary = False
    gw.is_standby = False
    gw.has_central_unit = False
    gw.supports_who14_commands = True
    gw.availability_signal = f"myhome_avail_{mac}"
    gw.initial_discovery_pending = False
    gw.sweep_active = False
    gw.send = AsyncMock(return_value=None)
    gw.send_status_request = AsyncMock(return_value=None)
    gw.wait_for_initial_discovery = AsyncMock(return_value=None)
    gw.wait_for_actuator_sweep = AsyncMock(return_value=None)
    return gw


# ───────────────────────────────────────────────────────────────────────────
# F-16(2): Missing or None model across all platforms & migrated_yaml_platforms
# ───────────────────────────────────────────────────────────────────────────


async def test_f16_2_missing_and_none_models_across_all_platforms(hass: HomeAssistant) -> None:
    """Omitting model: (or model: None in migrated_yaml_platforms) never yields None or 'None'."""
    # validate.py keeps None injection (test_validate.py:277 invariant)
    validated_light = light_schema({"lamp": {CONF_WHERE: "11", CONF_NAME: "Lamp"}})
    assert validated_light["1-11"][CONF_DEVICE_MODEL] is None
    validated_sensor = sensor_schema(
        {
            "ext_probe": {
                CONF_WHERE: "103",
                CONF_NAME: "Office External Probe",
                CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
            }
        }
    )
    assert validated_sensor["4-103"][CONF_DEVICE_MODEL] is None

    mac = "00:03:50:5a:00:01"
    entry = _make_entry(hass, mac)
    gw = _mock_gateway(entry, mac)
    runtime = attach_runtime(hass, entry, mac, gw)

    # Snapshot with both explicit model=None AND completely absent model key
    runtime.platforms = {
        "climate": {
            "4-#0": {CONF_WHO: "4", CONF_ZONE: "#0", CONF_CENTRAL: True, CONF_NAME: "CU 3550", CONF_DEVICE_MODEL: None},
            "4-#0#1": {CONF_WHO: "4", CONF_ZONE: "#0#1", CONF_CENTRAL: True, CONF_NAME: "CU 4695"},
            "4-2": {CONF_WHO: "4", CONF_ZONE: "2", CONF_CENTRAL: False, CONF_NAME: "Living", CONF_DEVICE_MODEL: None},
        },
        "sensor": {
            "4-103": {
                CONF_WHO: "4",
                CONF_WHERE: "103",
                CONF_NAME: "Office External Probe",
                CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
                CONF_MANUFACTURER: None,
                CONF_DEVICE_MODEL: None,
            },
            "1-55": {
                CONF_WHO: "1",
                CONF_WHERE: "55",
                CONF_NAME: "Lux Sensor",
                CONF_DEVICE_CLASS: SensorDeviceClass.ILLUMINANCE,
            },
            "18-52": {
                CONF_WHO: "18",
                CONF_WHERE: "52",
                CONF_NAME: "Energy Only",
                CONF_DEVICE_CLASS: SensorDeviceClass.ENERGY,
                CONF_DEVICE_MODEL: None,
                CONF_ENTITIES: {f"total-{SensorDeviceClass.ENERGY}": {}},
            },
            "18-51": {
                CONF_WHO: "18",
                CONF_WHERE: "51",
                CONF_NAME: "Main Meter",
                CONF_DEVICE_CLASS: SensorDeviceClass.POWER,
                CONF_ENTITIES: {SensorDeviceClass.POWER: {}, f"total-{SensorDeviceClass.ENERGY}": {}},
            },
        },
        "light": {
            "1-11": {CONF_WHO: "1", CONF_WHERE: "11", CONF_NAME: "Lamp", CONF_DEVICE_MODEL: None},
        },
        "switch": {
            "1-21": {CONF_WHO: "1", CONF_WHERE: "21", CONF_NAME: "Relay", CONF_DEVICE_MODEL: None},
        },
        "alarm_control_panel": {
            "5-0": {CONF_WHO: "5", CONF_WHERE: "0", CONF_NAME: "Alarm", CONF_DEVICE_MODEL: None},
        },
        "binary_sensor": {
            "25-31": {
                CONF_WHO: "25",
                CONF_WHERE: "31",
                CONF_NAME: "Front Door",
                CONF_DEVICE_CLASS: BinarySensorDeviceClass.DOOR,
                CONF_DEVICE_MODEL: None,
            },
            "9-1": {CONF_WHO: "9", CONF_WHERE: "1", CONF_NAME: "Aux 1", CONF_DEVICE_MODEL: None},
            "1-41": {
                CONF_WHO: "1",
                CONF_WHERE: "41",
                CONF_NAME: "Hall Motion",
                CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                CONF_DEVICE_MODEL: None,
            },
        },
        "button": {
            "1-11": {
                CONF_WHO: "1",
                CONF_WHERE: "11",
                CONF_NAME: "Hall Light",
                CONF_DEVICE_MODEL: None,
            },
        },
    }

    collected: dict[str, list[Any]] = {}
    for name, mod in (
        ("climate", climate),
        ("sensor", sensor),
        ("light", light),
        ("switch", switch),
        ("alarm_control_panel", alarm_control_panel),
        ("binary_sensor", binary_sensor),
        ("button", button),
    ):
        ents: list[Any] = []
        await mod.async_setup_entry(hass, entry, ents.extend)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
        collected[name] = ents

    # The gateway's own diagnostic sensors (#1108) have no YAML metadata to default.
    collected["sensor"] = [
        e for e in collected["sensor"] if not isinstance(e, sensor.MyHOMEGatewayDiagnosticSensor)
    ]

    # Climate models
    climate_models = {e._where: device_info_to_dict(e.device_info)["model"] for e in collected["climate"]}
    assert climate_models["#0"] == "Central Unit (3550)"
    assert climate_models["#0#1"] == "Central Unit (4695)"
    assert climate_models["2"] == "Heating Zone"

    # Sensor models (no KeyError, no None)
    sensor_models = {
        device_info_to_dict(e.device_info)["name"]: device_info_to_dict(e.device_info)["model"]
        for e in collected["sensor"]
    }
    assert sensor_models["Office External Probe"] == "Temperature Probe"
    assert sensor_models["Lux Sensor"] == "Light Sensor"
    assert sensor_models["Main Meter"] == "Power Meter"
    assert sensor_models["Energy Only"] == "Energy Meter"
    for platform, entities in collected.items():
        for entity in entities:
            info = device_info_to_dict(entity.device_info)
            if info.get("name") in {"Office External Probe", "Energy Only", "Lux Sensor", "Main Meter",
                                    "CU 3550", "CU 4695", "Living", "Lamp", "Relay", "Front Door",
                                    "Hall Motion", "Aux 1", "Hall Light", "Alarm"}:
                assert info["manufacturer"] == "BTicino", (platform, info)
                assert info["model"] not in (None, "None"), (platform, info)

    # Light, Switch (incl. invert switches), Alarm, Binary Sensor, Button: never None or "None"
    assert device_info_to_dict(collected["light"][0].device_info)["model"] == "Lighting Device"
    switch_models = {device_info_to_dict(e.device_info)["model"] for e in collected["switch"]}
    assert "Switch / Relay" in switch_models
    assert "Dry Contact" in switch_models
    assert "Auxiliary Channel" in switch_models
    assert "None" not in switch_models and None not in switch_models

    assert device_info_to_dict(collected["alarm_control_panel"][0].device_info)["model"] == "Burglar Alarm"

    bs_models = {device_info_to_dict(e.device_info)["model"] for e in collected["binary_sensor"]}
    assert bs_models == {"Dry Contact", "Auxiliary Channel", "Motion Sensor"}

    lock_buttons = [
        e
        for e in collected["button"]
        if isinstance(e, (button.DisableCommandButtonEntity, button.EnableCommandButtonEntity))
    ]
    assert len(lock_buttons) == 2
    assert {device_info_to_dict(e.device_info)["model"] for e in lock_buttons} == {"Actuator"}


@pytest.mark.parametrize(
    ("who", "where", "key"), [("16", "21", "16-21"), ("22", "3#7#5", "22-75")]
)
@pytest.mark.parametrize(
    ("metadata", "model", "manufacturer"),
    [
        ({}, None, "BTicino"),
        ({CONF_DEVICE_MODEL: None, CONF_MANUFACTURER: None}, None, None),
        ({CONF_DEVICE_MODEL: "None", CONF_MANUFACTURER: "None"}, None, None),
        ({CONF_DEVICE_MODEL: 1234, CONF_MANUFACTURER: "Legrand"}, "1234", "Legrand"),
    ],
    ids=["missing", "null", "stringified", "explicit"],
)
def test_f16_2_media_player_schema_leaves_nulls_to_the_platform(
    who: str,
    where: str,
    key: str,
    metadata: dict[str, Any],
    model: str | None,
    manufacturer: str | None,
) -> None:
    """A blank ``manufacturer:`` is no longer invalid, a blank ``model:`` no longer the text None (#1081)."""
    validated = media_player_schema(
        {"zone": {CONF_WHO: who, CONF_WHERE: where, CONF_NAME: "Audio", **metadata}}
    )
    assert validated[key][CONF_DEVICE_MODEL] == model
    assert validated[key][CONF_MANUFACTURER] == manufacturer


@pytest.mark.parametrize("source", ["myhome.yaml", "imported copy"])
@pytest.mark.parametrize(
    ("gateway_model", "who", "wheres"),
    [("F454", "16", ("21", "22", "23", "24")), ("F461", "22", ("75", "76", "77", "78"))],
)
async def test_f16_2_media_player_metadata_on_the_device_page(
    hass: HomeAssistant,
    tmp_path: Path,
    fast_bus_pacing: None,
    source: str,
    gateway_model: str,
    who: str,
    wheres: tuple[str, ...],
) -> None:
    """An audio zone shows its defaults, never None, from the file and from a copy a beta stored."""
    defaults = ("BTicino", "Audio System")
    expected = {"Omitted": defaults, "Blank": defaults, "Literal": defaults, "Explicit": ("Legrand", "Amplifier")}
    mac = "00:03:50:5a:00:0c"
    entry = _make_entry(hass, mac, gateway_model)
    omitted, blank, literal, explicit = wheres
    if source == "myhome.yaml":
        path = tmp_path / "myhome.yaml"
        path.write_text(
            f"""
"{mac}":
  media_player:
    omitted: {{who: "{who}", where: "{omitted}", name: Omitted}}
    blank:
      who: "{who}"
      where: "{blank}"
      name: Blank
      manufacturer:
      model:
    literal: {{who: "{who}", where: "{literal}", name: Literal, manufacturer: None, model: None}}
    explicit: {{who: "{who}", where: "{explicit}", name: Explicit, manufacturer: Legrand, model: Amplifier}}
""",
            encoding="utf-8",
        )
        options: dict[str, Any] = {CONF_FILE_PATH: str(path)}
    else:
        stored: dict[str, dict[str, Any]] = {
            "Omitted": {CONF_MANUFACTURER: "BTicino", CONF_DEVICE_MODEL: None},
            "Blank": {CONF_MANUFACTURER: None, CONF_DEVICE_MODEL: "None"},
            "Literal": {CONF_MANUFACTURER: "None", CONF_DEVICE_MODEL: "None"},
            "Explicit": {CONF_MANUFACTURER: "Legrand", CONF_DEVICE_MODEL: "Amplifier"},
        }
        options = {
            CONF_FILE_PATH: str(tmp_path / "removed.yaml"),
            CONF_MIGRATED_YAML_PLATFORMS: {
                "media_player": {
                    f"{who}-{where}": {CONF_WHO: who, CONF_WHERE: where, CONF_NAME: name, **metadata}
                    for where, (name, metadata) in zip(wheres, stored.items(), strict=True)
                }
            },
        }
    hass.config_entries.async_update_entry(entry, options=options)
    with (
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    shown = {
        device.name: (device.manufacturer, device.model)
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if device.name in expected
    }
    assert shown == expected
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# ───────────────────────────────────────────────────────────────────────────
# F-16(3): zone "0"/"#0" canonicalization & climate-only -4-0 -> -4-#0 migration
# ───────────────────────────────────────────────────────────────────────────


def test_f16_3_yaml_and_snapshot_canonicalize_zone_zero_without_central_flag() -> None:
    """zone: '0' and zone: '#0' without central: true canonicalize to #0 and central: True."""
    res_zero = climate_schema({"cu": {CONF_ZONE: "0"}})
    assert "4-#0" in res_zero
    assert res_zero["4-#0"][CONF_ZONE] == "#0"
    assert res_zero["4-#0"][CONF_CENTRAL] is True
    assert res_zero["4-#0"][CONF_NAME] == "Central unit"

    res_hash = climate_schema({"cu": {CONF_ZONE: "#0", CONF_NAME: "My 3550"}})
    assert "4-#0" in res_hash
    assert res_hash["4-#0"][CONF_ZONE] == "#0"
    assert res_hash["4-#0"][CONF_CENTRAL] is True
    assert res_hash["4-#0"][CONF_NAME] == "My 3550"

    res_routed = climate_schema({"cu": {CONF_ZONE: "0#4#01"}})
    assert "4-#0#4#01" in res_routed
    assert res_routed["4-#0#4#01"][CONF_ZONE] == "#0#4#01"
    assert res_routed["4-#0#4#01"][CONF_CENTRAL] is True

    # Legacy migrated_yaml_platforms snapshot with zone: "0", central: False rewrites to 4-#0 / #0 / central: True
    old_snapshot = {
        "climate": {
            "4-0": {CONF_WHO: "4", CONF_ZONE: "0", CONF_CENTRAL: False, CONF_NAME: "Central Unit 0", CONF_DEVICE_MODEL: None},
            "0": {CONF_WHO: "4", CONF_ZONE: "0", CONF_CENTRAL: False, CONF_NAME: "Central Unit 0", CONF_DEVICE_MODEL: None},
            "zone_0": {CONF_WHO: "4", CONF_ZONE: "0", CONF_CENTRAL: False, CONF_NAME: "Central Unit 0", CONF_DEVICE_MODEL: None},
        }
    }
    rewritten, notes = canonicalise_imported_platforms(old_snapshot)
    assert "4-#0" in rewritten["climate"]
    assert "#0" in rewritten["climate"]
    assert "4-0" not in rewritten["climate"]
    assert rewritten["climate"]["4-#0"][CONF_ZONE] == "#0"
    assert rewritten["climate"]["4-#0"][CONF_CENTRAL] is True
    assert any("4-0 -> 4-#0" in n for n in notes)


async def test_f16_3_registry_migration_bare_zero_preserves_settings_handles_collisions_and_climate_only(
    hass: HomeAssistant,
) -> None:
    """correct_saved_central_address migrates -4-0 -> -4-#0 for climate only, preserving settings & handling collisions."""
    mac = "00:03:50:5a:00:02"
    entry = _make_entry(hass, mac)
    gw = _mock_gateway(entry, mac)
    runtime = attach_runtime(hass, entry, mac, gw)
    runtime.platforms = {
        "climate": {
            "4-0": {CONF_WHO: "4", CONF_ZONE: "0", CONF_CENTRAL: False, CONF_NAME: "Old 3550", CONF_DEVICE_MODEL: None},
        }
    }

    areas = ar.async_get(hass)
    living_room = areas.async_create("Living Room").id
    boiler = areas.async_create("Boiler").id
    reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    # 1. Non-collision migration: climate -4-0 and -4-0#4#01 migrate, sensor -4-0 untouched
    dev_old = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-4-0")},
        name="Old Central",
    )
    dev_reg.async_update_device(dev_old.id, name_by_user="Main Plant", area_id=living_room)
    ent_old = reg.async_get_or_create(
        domain=Platform.CLIMATE,
        platform=DOMAIN,
        unique_id=f"{mac}-4-0",
        config_entry=entry,
        device_id=dev_old.id,
        suggested_object_id="zone_0",
    )
    reg.async_update_entity(ent_old.entity_id, name="Plant Thermostat", icon="mdi:home-thermometer")

    ent_routed = reg.async_get_or_create(
        domain=Platform.CLIMATE,
        platform=DOMAIN,
        unique_id=f"{mac}-4-0#4#01",
        config_entry=entry,
        suggested_object_id="zone_0_i01",
    )
    # Non-climate entity with -4-0 must NOT be touched!
    ent_sensor = reg.async_get_or_create(
        domain=Platform.SENSOR,
        platform=DOMAIN,
        unique_id=f"{mac}-4-0",
        config_entry=entry,
        suggested_object_id="sensor_zone_0",
    )

    zd = ZoneDiscovery(hass, entry, runtime, lambda _ctx, _cfg: MagicMock())
    zd.correct_saved_central_address()

    migrated = reg.async_get(ent_old.entity_id)
    assert migrated is not None
    assert migrated.unique_id == f"{mac}-4-#0"
    assert migrated.name == "Plant Thermostat"
    assert migrated.icon == "mdi:home-thermometer"
    moved_dev = dev_reg.async_get(dev_old.id)
    assert moved_dev is not None
    assert (DOMAIN, f"{mac}-4-#0") in moved_dev.identifiers
    assert moved_dev.name_by_user == "Main Plant"

    migrated_routed = reg.async_get(ent_routed.entity_id)
    assert migrated_routed is not None
    assert migrated_routed.unique_id == f"{mac}-4-#0#4#01"

    untouched_sensor = reg.async_get(ent_sensor.entity_id)
    assert untouched_sensor is not None
    assert untouched_sensor.unique_id == f"{mac}-4-0"

    # 2. Collision case: both -4-0 and -4-#0 exist -> merges settings onto -4-#0 and removes -4-0 & orphan device
    mac2 = "00:03:50:5a:00:03"
    entry2 = _make_entry(hass, mac2)
    gw2 = _mock_gateway(entry2, mac2)
    runtime2 = attach_runtime(hass, entry2, mac2, gw2)
    runtime2.platforms = {"climate": {}}

    dev_keep = dev_reg.async_get_or_create(
        config_entry_id=entry2.entry_id,
        identifiers={(DOMAIN, f"{mac2}-4-#0")},
        name="Central Unit 0",
    )
    ent_keep = reg.async_get_or_create(
        domain=Platform.CLIMATE,
        platform=DOMAIN,
        unique_id=f"{mac2}-4-#0",
        config_entry=entry2,
        device_id=dev_keep.id,
        suggested_object_id="central_unit_0",
    )
    dev_dup = dev_reg.async_get_or_create(
        config_entry_id=entry2.entry_id,
        identifiers={(DOMAIN, f"{mac2}-4-0")},
        name="Zone 0",
    )
    dev_reg.async_update_device(dev_dup.id, name_by_user="Boiler Room CU", area_id=boiler)
    ent_dup = reg.async_get_or_create(
        domain=Platform.CLIMATE,
        platform=DOMAIN,
        unique_id=f"{mac2}-4-0",
        config_entry=entry2,
        device_id=dev_dup.id,
        suggested_object_id="zone_0_dup",
    )
    reg.async_update_entity(
        ent_dup.entity_id, name="My Central", icon="mdi:thermometer", area_id=boiler,
        aliases=["Plant"], disabled_by=er.RegistryEntryDisabler.USER, hidden_by=er.RegistryEntryHider.USER,
    )

    zd2 = ZoneDiscovery(hass, entry2, runtime2, lambda _ctx, _cfg: MagicMock())
    zd2.correct_saved_central_address()

    assert reg.async_get(ent_dup.entity_id) is None
    assert dev_reg.async_get(dev_dup.id) is None
    kept_after = reg.async_get(ent_keep.entity_id)
    assert kept_after is not None
    assert kept_after.name == "My Central"
    assert kept_after.icon == "mdi:thermometer"
    assert kept_after.area_id == boiler
    assert kept_after.aliases == ["Plant"]
    assert kept_after.disabled_by == er.RegistryEntryDisabler.USER
    assert kept_after.hidden_by == er.RegistryEntryHider.USER
    kept_dev_after = dev_reg.async_get(dev_keep.id)
    assert kept_dev_after is not None
    assert kept_dev_after.name_by_user == "Boiler Room CU"
    assert kept_dev_after.area_id == boiler

    # 3. Direct climate setup from unmigrated zone: "0" snapshot still builds canonical #0 / Central Unit (3550)
    mac3 = "00:03:50:5a:00:32"
    entry3 = _make_entry(hass, mac3)
    gw3 = _mock_gateway(entry3, mac3)
    runtime3 = attach_runtime(hass, entry3, mac3, gw3)
    runtime3.platforms = {
        "climate": {
            "4-0": {CONF_WHO: "4", CONF_ZONE: "0", CONF_CENTRAL: False, CONF_DEVICE_MODEL: None},
            "4-0#4#01": {CONF_WHO: "4", CONF_ZONE: "0#4#01", CONF_CENTRAL: False, CONF_DEVICE_MODEL: None},
        }
    }
    built: list[Any] = []
    await climate.async_setup_entry(hass, entry3, built.extend)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
    by_uid = {e.unique_id: e for e in built}
    assert f"{mac3}-4-#0" in by_uid
    assert f"{mac3}-4-#0#4#01" in by_uid
    assert device_info_to_dict(by_uid[f"{mac3}-4-#0"].device_info)["model"] == "Central Unit (3550)"
    assert device_info_to_dict(by_uid[f"{mac3}-4-#0#4#01"].device_info)["model"] == "Central Unit (3550)"


# ───────────────────────────────────────────────────────────────────────────
# F-17(1): Gen B deferred *#4*0#0*20## sweep & actuator-only discovery invariant
# ───────────────────────────────────────────────────────────────────────────


async def test_f17_1_gen_b_critical_readiness_unblocks_before_slow_actuator_sweep(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    """Gen B (MH200N) unblocks wait_for_initial_discovery immediately after critical reads while *#4*0#0*20## drains in background."""
    assert DEFERRED_STARTUP_ALL_ACTUATORS_REQUEST == frozenset({"F453", "F453AV", "MH200N"})
    monkeypatch.setattr(gateway_module, "BUS_QUIET_PERIOD", 0.01)
    monkeypatch.setattr(gateway_module, "BUS_QUIET_CAP", 0.05)

    # Case 1: Without pump (8 s stall -> NACK) + partial evt: actuator traffic + _ask_actuator_only_zones invariant
    mac = "00:03:50:5a:01:01"
    entry = _make_entry(hass, mac, model="MH200N")
    gw = MyHOMEGatewayHandler(hass, entry)
    gw.register_known_central_status("#0")

    sent_order: list[str] = []
    actuator_release = asyncio.Event()
    actuator_started = asyncio.Event()

    async def _fake_status_request(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        sent_order.append(raw)
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        if raw == ALL_ACTUATORS_REQUEST:
            actuator_started.set()

            async def _stall_then_nack() -> None:
                await actuator_release.wait()
                if not fut.done():
                    setattr(fut, "_gateway_nack", True)
                    fut.cancel()

            hass.async_create_background_task(_stall_then_nack(), name="test_genb_nack")
            return fut
        fut.set_result(time.monotonic())
        return fut

    gw.send_status_request = AsyncMock(side_effect=_fake_status_request)  # type: ignore[method-assign]

    # Set up ZoneDiscovery with _ask_actuator_only_zones waiting on actuator sweep completion
    runtime = attach_runtime(hass, entry, mac, gw)
    runtime.platforms = {"climate": {}}
    zd = ZoneDiscovery(hass, entry, runtime, lambda _ctx, _cfg: MagicMock())
    gw.read_zone_temperature = AsyncMock(return_value=True)  # type: ignore[method-assign]
    ask_task = hass.async_create_background_task(
        zd._ask_actuator_only_zones(), name="test_ask_actuators"
    )

    await gw.initial_discovery()
    # Critical readiness is ALREADY unblocked while *#4*0#0*20## is still stalled!
    await asyncio.wait_for(gw.wait_for_initial_discovery(), timeout=0.5)
    assert gw._initial_discovery_done.is_set()
    assert not gw.sweep_active
    await asyncio.wait_for(actuator_started.wait(), timeout=0.5)
    assert sent_order[-2:] == [CENTRAL_STATUS_REQUEST, ALL_ACTUATORS_REQUEST]
    assert sent_order.count(CENTRAL_STATUS_REQUEST) == 1
    assert not gw._actuator_sweep_done.is_set()
    assert not ask_task.done()  # MUST NOT have exited early with empty _held!

    # Wait timeout guard on wait_for_actuator_sweep
    await gw.wait_for_actuator_sweep(timeout=0.01)
    assert not gw._actuator_sweep_done.is_set()

    # Delayed partial actuator frame arrives on evt: during background sweep
    gw.note_event_frame()
    message = OWNHeatingEvent("*#4*7#1*20*0##")
    address = zd.address(message)
    assert address is not None
    assert not zd.accept(DeviceContext(address=address, who="4", message=message))
    assert ("7", None) in zd._held
    gw.read_zone_temperature.assert_not_awaited()

    # Release NACK (no pump) -> background sweep finishes -> _ask_actuator_only_zones runs and sees Zone 7!
    actuator_release.set()
    await asyncio.wait_for(gw.wait_for_actuator_sweep(), timeout=1.0)
    await asyncio.wait_for(ask_task, timeout=1.0)
    gw.read_zone_temperature.assert_awaited_once_with("7")
    assert gw._all_actuators_swept_at == 0.0  # NACKed without pump, not falsely marked swept

    await gw.close_listener()


async def test_f17_1_gen_b_with_pump_disconnect_and_non_task_hass(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    """Gen B with pump marks _all_actuators_swept_at; disconnect cancels task cleanly; non-Task hass closes coro."""
    monkeypatch.setattr(gateway_module, "BUS_QUIET_PERIOD", 0.005)
    monkeypatch.setattr(gateway_module, "BUS_QUIET_CAP", 0.02)

    # 1. Gen B WITH pump 0#1 -> ACKed -> sets _all_actuators_swept_at
    mac1 = "00:03:50:5a:01:02"
    entry1 = _make_entry(hass, mac1, model="MH200N")
    gw1 = MyHOMEGatewayHandler(hass, entry1)

    async def _ack_all(cmd: Any) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(time.monotonic())
        return fut

    gw1.send_status_request = AsyncMock(side_effect=_ack_all)  # type: ignore[method-assign]
    await gw1.initial_discovery()
    await asyncio.wait_for(gw1.wait_for_actuator_sweep(), timeout=1.0)
    assert gw1._all_actuators_swept_at > 0.0
    await gw1.close_listener()

    # 2. Disconnect / close_listener mid-deferred-sweep cancels background task & unblocks waiter
    mac2 = "00:03:50:5a:01:03"
    entry2 = _make_entry(hass, mac2, model="F453")
    gw2 = MyHOMEGatewayHandler(hass, entry2)
    started2 = asyncio.Event()

    async def _hang_actuators(cmd: Any) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        if str(cmd) == ALL_ACTUATORS_REQUEST:
            started2.set()
            return fut
        fut.set_result(time.monotonic())
        return fut

    gw2.send_status_request = AsyncMock(side_effect=_hang_actuators)  # type: ignore[method-assign]
    await gw2.initial_discovery()
    await asyncio.wait_for(started2.wait(), timeout=0.5)
    waiter = asyncio.create_task(gw2.wait_for_actuator_sweep())
    await asyncio.sleep(0.01)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    assert not waiter.done()
    await gw2.close_listener()
    await asyncio.wait_for(waiter, timeout=0.5)
    assert gw2._deferred_actuator_sweep_task is None
    assert gw2._actuator_sweep_done.is_set()

    # 3. Non-Task hass double closes deferred coroutine cleanly and sets _actuator_sweep_done
    fake_hass = MagicMock()
    fake_hass.async_create_background_task = MagicMock(return_value="not-a-task")
    entry3 = _make_entry(hass, "00:03:50:5a:01:04", model="F453AV")
    gw3 = MyHOMEGatewayHandler(fake_hass, entry3)
    gw3.send_paced = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await gw3.initial_discovery()
    assert gw3._actuator_sweep_done.is_set()
    assert gw3._initial_discovery_done.is_set()

    # 4. Non-Gen-B (F461) runs *#4*0#0*20## inline and sets _actuator_sweep_done immediately
    mac4 = "00:03:50:5a:01:05"
    entry4 = _make_entry(hass, mac4, model="F461")
    gw4 = MyHOMEGatewayHandler(hass, entry4)
    gw4.send_status_request = AsyncMock(side_effect=_ack_all)  # type: ignore[method-assign]
    await gw4.initial_discovery()
    assert gw4._actuator_sweep_done.is_set()
    assert gw4._all_actuators_swept_at > 0.0
    await gw4.close_listener()

    # 5. Bare gateway double without wait_for_actuator_sweep falls back to wait_for_initial_discovery
    mac5 = "00:03:50:5a:01:06"
    entry5 = _make_entry(hass, mac5, model="F461")
    bare_gw = SimpleNamespace(
        mac=mac5,
        wait_for_initial_discovery=AsyncMock(),
        asks_every_actuator_at_start=False,
    )
    runtime5 = attach_runtime(hass, entry5, mac5, bare_gw)  # type: ignore[arg-type]
    runtime5.platforms = {"climate": {}}
    zd5 = ZoneDiscovery(hass, entry5, runtime5, lambda _ctx, _cfg: MagicMock())
    await zd5._ask_actuator_only_zones()
    bare_gw.wait_for_initial_discovery.assert_awaited_once()


@pytest.mark.parametrize("model", [None, "None", 3550])
def test_explicit_yaml_null_and_old_stringified_null(model: Any) -> None:
    config = {CONF_ZONE: "0", CONF_DEVICE_MODEL: model, CONF_MANUFACTURER: "None" if model == "None" else None}
    validated = climate_schema({"plant": config})["4-#0"]
    assert validated[CONF_DEVICE_MODEL] == ("3550" if model == 3550 else None)
    assert validated[CONF_MANUFACTURER] is None
    snapshot = {"light": {"1-11": {CONF_DEVICE_MODEL: "None", CONF_MANUFACTURER: "None"}}}
    rewritten, _ = canonicalise_imported_platforms(snapshot)
    assert rewritten["light"]["1-11"] == {CONF_DEVICE_MODEL: None, CONF_MANUFACTURER: None}
    assert snapshot["light"]["1-11"][CONF_DEVICE_MODEL] == "None"


@pytest.mark.parametrize("central", [True, False, None])
@pytest.mark.parametrize("zone", ["0", "#0", "0#4#01", "#0#4#01"])
def test_central_zero_in_yaml_and_snapshots(zone: str, central: bool | None) -> None:
    cfg = {CONF_ZONE: zone, CONF_WHO: "4"}
    if central is not None:
        cfg[CONF_CENTRAL] = central
    expected = "#" + zone.removeprefix("#")
    key = f"4-{expected}"
    yaml = climate_schema({"plant": dict(cfg)})
    imported, _ = canonicalise_imported_platforms({"climate": {f"4-{zone}": cfg}})
    for devices in (yaml, imported["climate"]):
        assert devices[key][CONF_ZONE] == expected
        assert devices[key][CONF_CENTRAL] is True
    assert canonicalise_imported_platforms(imported) == (imported, [])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("prefix", ["", "4-"])
@pytest.mark.parametrize("routed", [True, False])
def test_collision_preserves_canonical_snapshot_and_missing_settings(
    reverse: bool, prefix: str, routed: bool
) -> None:
    route = "#4#01" if routed else ""
    old = {CONF_ZONE: "0" + route, CONF_NAME: "Old", CONF_DEVICE_MODEL: "3550", "heat": True}
    kept = {CONF_ZONE: "#0", CONF_NAME: "Kept", CONF_DEVICE_MODEL: None, "heat": False}
    if routed:
        kept[CONF_BUS_INTERFACE] = "01"
    key = f"{prefix}#0{route}"
    pairs = [(f"{prefix}0{route}", old), (key, kept)]
    snapshot = {"climate": dict(reversed(pairs) if reverse else pairs)}
    original = deepcopy(snapshot)
    result, _ = canonicalise_imported_platforms(snapshot)
    assert result == {"climate": {key: {**kept, CONF_DEVICE_MODEL: "3550", CONF_CENTRAL: True}}}
    assert snapshot == original
    assert canonicalise_imported_platforms(result) == (result, [])


async def test_mixed_mac_routed_registry_collision_and_broadcast_pruning(hass: HomeAssistant) -> None:
    mac = "00:03:50:5a:aa:06"
    entry = _make_entry(hass, mac)
    runtime = attach_runtime(hass, entry, mac, _mock_gateway(entry, mac))
    runtime.platforms = {"climate": {}}
    hall = ar.async_get(hass).async_create("Hall").id
    devices, registry = dr.async_get(hass), er.async_get(hass)
    old_mac = mac.upper().replace(":", "-")
    compact = mac.upper().replace(":", "")
    old_device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{mac}-4-0#4#1")}
    )
    devices.async_update_device(old_device.id, name_by_user="Plant", area_id=hall)
    old = registry.async_get_or_create(
        Platform.CLIMATE, DOMAIN, f"{old_mac}-4-0#4#1", config_entry=entry, device_id=old_device.id
    )
    registry.async_update_entity(old.entity_id, name="Old", icon="mdi:home", aliases=["Old"])
    kept = registry.async_get_or_create(
        Platform.CLIMATE, DOMAIN, f"{compact}-4-#0#4#01", config_entry=entry
    )
    registry.async_update_entity(kept.entity_id, name="Keep", aliases=["Kept"])
    phantoms = [
        registry.async_get_or_create(Platform.CLIMATE, DOMAIN, f"{mac}-4-{addr}", config_entry=entry)
        for addr in ("00", "00#4#01")
    ]
    zones = ZoneDiscovery(hass, entry, runtime, lambda *_: MagicMock())
    zones.correct_saved_central_address()
    assert registry.async_get(old.entity_id) is None
    survivor = registry.async_get(kept.entity_id)
    assert survivor.unique_id == f"{mac}-4-#0#4#01"
    assert (survivor.name, survivor.icon, survivor.aliases) == ("Keep", "mdi:home", ["Kept"])
    assert survivor.device_id == old_device.id
    device = devices.async_get(old_device.id)
    assert (device.name_by_user, device.area_id) == ("Plant", hall)
    assert device.identifiers == {(DOMAIN, survivor.unique_id)}
    for phantom in phantoms:
        assert registry.async_get(phantom.entity_id).unique_id == phantom.unique_id
    built: list[Any] = []
    await climate.async_setup_entry(hass, entry, built.extend)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
    assert [entity.unique_id for entity in built] == [survivor.unique_id]
    assert all(registry.async_get(phantom.entity_id) is None for phantom in phantoms)


async def test_central_collision_without_legacy_device(hass: HomeAssistant) -> None:
    mac = "00:03:50:5a:aa:08"
    entry = _make_entry(hass, mac)
    runtime = attach_runtime(hass, entry, mac, _mock_gateway(entry, mac))
    devices, registry = dr.async_get(hass), er.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{mac}-4-#0")}
    )
    old = registry.async_get_or_create(Platform.CLIMATE, DOMAIN, f"{mac}-4-0", config_entry=entry)
    registry.async_update_entity(old.entity_id, name="Plant")
    kept = registry.async_get_or_create(
        Platform.CLIMATE, DOMAIN, f"{mac}-4-#0", config_entry=entry, device_id=device.id
    )
    ZoneDiscovery(hass, entry, runtime, lambda *_: MagicMock()).correct_saved_central_address()
    assert registry.async_get(old.entity_id) is None
    survivor = registry.async_get(kept.entity_id)
    assert survivor.device_id == device.id
    assert survivor.name == "Plant"


async def test_device_only_collision_and_unrelated_entries(hass: HomeAssistant) -> None:
    mac = "00:03:50:5a:aa:07"
    entry = _make_entry(hass, mac)
    runtime = attach_runtime(hass, entry, mac, _mock_gateway(entry, mac))
    runtime.platforms = {"climate": {}}
    hall = ar.async_get(hass).async_create("Hall").id
    devices, registry = dr.async_get(hass), er.async_get(hass)
    old, kept, unrelated = [
        devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{mac}-4-{addr}")})
        for addr in ("0", "#0", "5")
    ]
    devices.async_update_device(old.id, name_by_user="Old", area_id=hall)
    devices.async_update_device(kept.id, name_by_user="Keep")
    saved = registry.async_get_or_create(Platform.CLIMATE, DOMAIN, f"{mac}-4-0", config_entry=entry, device_id=old.id)
    registry.async_get_or_create(
        Platform.CLIMATE, DOMAIN, f"{mac}-4-0#4#02", config_entry=entry, device_id=unrelated.id
    )
    other_mac = "00:03:50:ff:ff:ff"
    foreign = registry.async_get_or_create(Platform.CLIMATE, DOMAIN, f"{other_mac}-4-0", config_entry=entry)
    other_entry = _make_entry(hass, other_mac)
    reserved = registry.async_get_or_create(Platform.CLIMATE, DOMAIN, f"{mac}-4-#0#4#03", config_entry=other_entry)
    conflict = registry.async_get_or_create(Platform.CLIMATE, DOMAIN, f"{mac}-4-0#4#03", config_entry=entry)
    zones = ZoneDiscovery(hass, entry, runtime, lambda *_: MagicMock())
    zones.correct_saved_central_address()
    assert registry.async_get(saved.entity_id).device_id == kept.id
    assert devices.async_get(old.id) is None
    assert devices.async_get(kept.id).name_by_user == "Keep"
    assert devices.async_get(kept.id).area_id == hall
    assert devices.async_get(unrelated.id).identifiers == unrelated.identifiers
    for untouched in (foreign, reserved, conflict):
        assert registry.async_get(untouched.entity_id).unique_id == untouched.unique_id


@pytest.mark.parametrize("model", ["F453", "F453AV", "MH200N"])
async def test_restart_pending_sweep_and_disconnect_with_real_command_queue(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    gw = MyHOMEGatewayHandler(hass, _make_entry(hass, "00:03:50:5a:aa:08", model))
    assert ALL_ACTUATORS_REQUEST in gw._discovery_frames()
    monkeypatch.setattr(gw, "_discovery_frames", lambda: [ALL_ACTUATORS_REQUEST])
    quiet = AsyncMock()
    recovery = AsyncMock()
    monkeypatch.setattr(gw, "_wait_for_bus_quiet", quiet)
    monkeypatch.setattr(gw, "_wait_for_who4_recovery", recovery)
    gw._on_event_connection_state_change(True)

    async def start_sweep() -> asyncio.Future[float]:
        await gw.initial_discovery()
        await asyncio.wait_for(gw.wait_for_initial_discovery(), 0.5)
        assert not gw.sweep_active
        assert not gw._actuator_sweep_done.is_set()
        item = await asyncio.wait_for(gw.send_buffer.get(), 0.5)
        assert item["is_status_request"] and str(item["message"]) == ALL_ACTUATORS_REQUEST
        assert gw.send_buffer.empty()
        return item["written"]

    first = await start_sweep()
    previous = gw._deferred_actuator_sweep_task
    waiting = asyncio.create_task(gw.wait_for_actuator_sweep())
    await asyncio.sleep(0)
    second = await start_sweep()
    await asyncio.sleep(0)
    assert previous.cancelled() and first.cancelled()
    assert not waiting.done() and not gw._actuator_sweep_done.is_set()
    second.set_result(time.monotonic())
    await asyncio.wait_for(waiting, 0.5)
    quiet.assert_awaited_once()
    recovery.assert_awaited_once_with(second)
    assert gw._all_actuators_swept_at > 0

    third = await start_sweep()
    assert gw._all_actuators_swept_at == 0
    waiting = asyncio.create_task(gw.wait_for_actuator_sweep())
    await asyncio.sleep(0)
    gw._on_event_connection_state_change(False)
    await asyncio.wait_for(waiting, 0.5)
    assert third.cancelled() and gw._deferred_actuator_sweep_task is None
    assert gw._actuator_sweep_done.is_set()
    gw._on_event_connection_state_change(True)
    fourth = await start_sweep()
    fourth.cancel()
    await asyncio.wait_for(gw.wait_for_actuator_sweep(), 0.5)
    assert gw._all_actuators_swept_at == 0
    await gw.close_listener()


async def test_failed_or_interrupted_discovery_unblocks_without_false_success(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = MyHOMEGatewayHandler(hass, _make_entry(hass, "00:03:50:5a:aa:09", "MH200N"))
    paced = AsyncMock(side_effect=[[], [], OSError("disconnected")])
    monkeypatch.setattr(gw, "send_paced", paced)
    await gw.initial_discovery()
    await asyncio.wait_for(gw.wait_for_actuator_sweep(), 0.5)
    assert gw._all_actuators_swept_at == 0
    assert gw._deferred_actuator_sweep_task is None

    for failure in (OSError("critical read failed"), asyncio.CancelledError()):
        paced = AsyncMock(side_effect=failure)
        monkeypatch.setattr(gw, "send_paced", paced)
        with pytest.raises(type(failure)):
            await gw.initial_discovery()
        paced.assert_awaited_once()
        assert gw._deferred_actuator_sweep_task is None
        assert gw._actuator_sweep_done.is_set() and not gw.initial_discovery_pending
    await gw.close_listener()


def test_missing_zone_and_symbolic_zero_prefix_do_not_corrupt_snapshot() -> None:
    snapshot = {"climate": {"empty": {}, "0plant": {CONF_ZONE: "0"}, "4-00": {CONF_ZONE: "00"}}}
    result, _ = canonicalise_imported_platforms(snapshot)
    assert result["climate"] == {
        "empty": {},
        "0plant": {CONF_ZONE: "#0", CONF_CENTRAL: True},
        "4-00": {CONF_ZONE: "00"},
    }


@pytest.mark.parametrize("reason", ["reauth", "inband", "close"])
async def test_shutdown_cancels_pending_delivery_before_it_can_mark_the_sweep(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    entry = _make_entry(hass, "00:03:50:5a:aa:10", "F453")
    monkeypatch.setattr(entry, "async_start_reauth", MagicMock())
    gw = MyHOMEGatewayHandler(hass, entry)
    monkeypatch.setattr(gw, "_discovery_frames", lambda: [ALL_ACTUATORS_REQUEST])
    await gw.initial_discovery()
    delivery = await asyncio.wait_for(gw.send_buffer.get(), 0.5)
    pending = gw._deferred_actuator_sweep_task
    if reason == "reauth":
        gw._on_auth_refused("password_error", "command")
    elif reason == "inband":
        gw._on_event_inband_reconnect()
    else:
        await gw.close_listener()
    await asyncio.wait_for(gw.wait_for_actuator_sweep(), 0.5)
    assert gw._all_actuators_swept_at == 0
    assert gw._deferred_actuator_sweep_task is None
    assert pending.cancelled() and delivery["written"].cancelled()
    if reason != "close":
        await gw.close_listener()


async def test_cancel_before_first_background_turn_and_ignore_late_ack(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = MyHOMEGatewayHandler(hass, _make_entry(hass, "00:03:50:5a:aa:11", "MH200N"))
    monkeypatch.setattr(gw, "_discovery_frames", lambda: [ALL_ACTUATORS_REQUEST])
    await gw.initial_discovery()
    pending = gw._deferred_actuator_sweep_task
    gw._on_event_connection_state_change(False)
    await asyncio.wait_for(gw.wait_for_actuator_sweep(), 0.5)
    assert pending.cancelled() and gw.send_buffer.empty()
    gw._on_event_connection_state_change(True)

    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_ack(frames: list[str], *, hold_sweep: bool = True) -> list[str]:
        if not hold_sweep:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # A transport can finish processing the old ACK while cancellation propagates.
                return frames
        return frames

    monkeypatch.setattr(gw, "send_paced", delayed_ack)
    await gw.initial_discovery()
    await asyncio.wait_for(started.wait(), 0.5)
    await gw.initial_discovery()
    await asyncio.sleep(0)
    assert gw._all_actuators_swept_at == 0
    assert not gw._actuator_sweep_done.is_set()
    release.set()
    await asyncio.wait_for(gw.wait_for_actuator_sweep(), 0.5)
    assert gw._all_actuators_swept_at > 0
    await gw.close_listener()
