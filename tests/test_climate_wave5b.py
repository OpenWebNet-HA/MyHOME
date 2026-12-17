"""One-shot YAML snapshot removal and the unified 4695 master temperature probe."""

from __future__ import annotations

import importlib.util
import json
import logging
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import climate, sensor
from custom_components.myhome.config_flow_options import CONF_CLEAR_MIGRATED_YAML
from custom_components.myhome.const import (
    CONF_ADDRESS,
    CONF_GENERATE_EVENTS,
    CONF_STANDALONE_ZONES,
    CONF_WORKER_COUNT,
    DOMAIN,
    SIGNAL_NEW_CLIMATE_ZONE,
)
from custom_components.myhome.discovery import (
    install_removed_entity_companion_pruner,
    prune_climate_companions_for_removed,
    prune_entity,
)
from custom_components.myhome.legacy_yaml import CONF_MIGRATED_YAML_PLATFORMS, _apply_yaml_platforms
from custom_components.myhome.repairs import async_create_legacy_yaml_imported_issue
from custom_components.myhome.typing_compat import device_info_to_dict
from custom_components.myhome.validate import climate_schema, sensor_schema
from tests.test_issue_981_climate_companion_sensors import _make_entry, _make_gateway

MAC = "00:03:50:ab:cd:12"
OTHER = "00:03:50:ab:cd:13"
HOST = "192.0.2.10"
SNAPSHOT = {"climate": {"1": {"zone": "1", "name": "Office"}}}


def _options_entry(hass, mac, options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": mac, "host": HOST, "name": "F454"},
        options=options,
        unique_id=mac,
    )
    entry.add_to_hass(hass)
    return entry


async def _gateway_form(hass, entry):
    manager = hass.config_entries.options
    menu = await manager.async_init(entry.entry_id)
    return await manager.async_configure(menu["flow_id"], {"next_step_id": "user"})


async def test_empty_or_invalid_snapshots_leave_form_unchanged(hass: HomeAssistant) -> None:
    entry = _options_entry(hass, MAC, {})
    baseline = await _gateway_form(hass, entry)
    keys = list(baseline["data_schema"].schema)
    assert CONF_CLEAR_MIGRATED_YAML not in keys
    for raw in ({}, {"sensor": {}, "climate": {}}, ["invalid"], None):
        hass.config_entries.async_update_entry(entry, options={CONF_MIGRATED_YAML_PLATFORMS: raw})
        form = await _gateway_form(hass, entry)
        assert list(form["data_schema"].schema) == keys


async def test_clear_only_after_valid_submit_and_reload_only_that_entry(hass: HomeAssistant) -> None:
    """Normalise unrelated defaults first so clearing alone must trigger the reload."""
    entry = _options_entry(hass, MAC, {CONF_MIGRATED_YAML_PLATFORMS: SNAPSHOT})
    other = _options_entry(hass, OTHER, {CONF_MIGRATED_YAML_PLATFORMS: SNAPSHOT})
    registry = ir.async_get(hass)
    for gateway in (entry, other):
        async_create_legacy_yaml_imported_issue(hass, gateway.entry_id, gateway.title)
    issue = f"legacy_yaml_imported_{entry.entry_id}"
    manager = hass.config_entries.options
    fields = {CONF_ADDRESS: HOST, CONF_WORKER_COUNT: 1, CONF_GENERATE_EVENTS: False}
    form = await _gateway_form(hass, entry)
    assert form["data_schema"](fields)[CONF_CLEAR_MIGRATED_YAML] is False
    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        await manager.async_configure(form["flow_id"], user_input=fields)
        await hass.async_block_till_done()
        assert entry.options[CONF_MIGRATED_YAML_PLATFORMS] == SNAPSHOT
        assert registry.async_get_issue(DOMAIN, issue) is not None
        assert CONF_CLEAR_MIGRATED_YAML not in entry.options
        before = dict(entry.options)
        reload.reset_mock()
        form = await _gateway_form(hass, entry)
        checked = {**fields, CONF_CLEAR_MIGRATED_YAML: True}
        invalid = await manager.async_configure(
            form["flow_id"], user_input={**checked, CONF_ADDRESS: "bad"}
        )
        assert invalid["errors"][CONF_ADDRESS] == "invalid_ip"
        marker = next(k for k in invalid["data_schema"].schema if k == CONF_CLEAR_MIGRATED_YAML)
        assert marker.description["suggested_value"] is True
        assert entry.options == before
        assert registry.async_get_issue(DOMAIN, issue) is not None
        reload.assert_not_called()
        saved = await manager.async_configure(invalid["flow_id"], user_input=checked)
        assert registry.async_get_issue(DOMAIN, issue) is None
        assert registry.async_get_issue(DOMAIN, f"legacy_yaml_imported_{other.entry_id}") is not None
        await hass.async_block_till_done()
        assert saved["type"] is FlowResultType.CREATE_ENTRY
        reload.assert_awaited_once_with(entry.entry_id)
    before.pop(CONF_MIGRATED_YAML_PLATFORMS)
    assert entry.options == before
    assert other.options == {CONF_MIGRATED_YAML_PLATFORMS: SNAPSHOT}
    again = await _gateway_form(hass, entry)
    assert CONF_CLEAR_MIGRATED_YAML not in again["data_schema"].schema


@pytest.mark.parametrize("locale", ["en", "fr", "it", "nl"])
def test_clear_action_translation_parity(locale: str) -> None:
    root = Path(__file__).parents[1] / "custom_components" / DOMAIN
    source = json.loads((root / "strings.json").read_text())["options"]["step"]["user"]
    local = json.loads((root / "translations" / f"{locale}.json").read_text())["options"]["step"]["user"]
    for section in ("data", "data_description"):
        assert local[section].keys() == source[section].keys()
        value = local[section][CONF_CLEAR_MIGRATED_YAML]
        assert "myhome.yaml" in value and "{" not in value and "}" not in value
        assert (value == source[section][CONF_CLEAR_MIGRATED_YAML]) == (locale == "en")
    assert "Home Assistant" in local["data_description"][CONF_CLEAR_MIGRATED_YAML]


def _platform(hass, entry, module):
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain=module.PLATFORM,
        platform_name=DOMAIN,
        platform=module,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entry
    return platform


async def _start(hass, entry, module, queue=None):
    platform = _platform(hass, entry, module)

    def add(entities, update_before_add=False):
        entities = [e for e in entities if not isinstance(e, sensor.MyHOMEGatewayDiagnosticSensor)]
        if queue is not None:
            queue.extend(entities)
            return
        hass.async_create_task(
            platform.async_add_entities(entities, update_before_add), eager_start=False
        )

    await module.async_setup_entry(hass, entry, add)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
    await hass.async_block_till_done()
    return platform


async def _frames(hass, *frames):
    for frame in frames:
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(frame))
    await hass.async_block_till_done()


def _device(hass, key):
    identifier = (DOMAIN, f"{MAC}-4-{key}")
    return next((d for d in dr.async_get(hass).devices if identifier in d.identifiers), None)


def _plant(hass, **kwargs):
    gw = _make_gateway(mac=MAC)
    entry = _make_entry(hass, gw, **kwargs)
    gw.config_entry = entry
    gw.close_listener = AsyncMock(return_value=True)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.async_on_unload(install_removed_entity_companion_pruner(hass, entry))
    return entry


async def test_dual_and_routed_central_first_with_99_zone_unit(hass: HomeAssistant) -> None:
    entry = _plant(hass)
    await _start(hass, entry, sensor)
    await _start(hass, entry, climate)
    keys = ["1", "21", "1#4#01"]
    await _frames(hass, "*4*110#0180*#0##", *(f"*4*110#0180*#0#{key}##" for key in keys))
    sensors = entry.runtime_data.entities["sensor"]
    assert set(sensors) == {f"4-{key}-temperature" for key in keys}
    await _frames(hass, "*#4*1*0*0212##", "*#4*21*0*0200##", "*#4*1#4#01*0*0199##", "*#4*1*60*48##")
    assert len(sensors) == 3
    for key, reading in zip(keys, [21.2, 20.0, 19.9], strict=True):
        probe = sensors[f"4-{key}-temperature"]
        assert isinstance(probe, sensor.MyHOMEClimateTemperatureSensor)
        assert probe.unique_id == f"{MAC}-4-{key}-temperature"
        assert probe.should_poll is False
        assert probe.native_value == reading
        assert probe._device_id == f"#0#{key}"
        assert probe._model == "Central Unit (4695)"
        assert probe._manufacturer == "BTicino"
        assert probe.registry_entry.device_id == _device(hass, f"#0#{key}").id
        assert _device(hass, key) is None
        cu = entry.runtime_data.entities["climate"][f"#0#{key}"]
        payload = cu._companion_zone_payload(include_temperature=True)
        assert payload["zone"] == key.split("#")[0]
        assert payload["device_id"] == f"#0#{key}"
        assert not payload["humidity"] and payload["current_humidity"] is None
    assert sensors["4-1-temperature"]._device_name == "Central Unit 01"
    assert sensors["4-1#4#01-temperature"]._device_name == "Central Unit 01I01"


@pytest.mark.parametrize("restored", [False, True])
async def test_sensor_startup_after_live_central_uses_only_bus_seed(hass: HomeAssistant, restored) -> None:
    entry = _plant(hass)
    climates = []
    await _start(hass, entry, climate, climates)
    await _frames(hass, "*4*110#0180*#0#1##", "*#4*1*0*0215##", "*#4*1*60*55##")
    cu, = climates
    cu._current_temperature_restored = restored
    assert cu._companion_zone_payload(include_temperature=True)["temperature"] == (None if restored else 21.5)
    sensors = []
    await _start(hass, entry, sensor, sensors)
    probe, = sensors
    assert probe._device_id == "#0#1"
    assert probe.native_value == (None if restored else 21.5)
    await _frames(hass, "*#4*1*0*0231##")
    assert probe.native_value == 23.1


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("route", ["", "#4#01"])
async def test_zone_first_preserves_registered_probe_even_when_add_is_pending(
    hass: HomeAssistant, queued, route
) -> None:
    entry = _plant(hass)
    reg = er.async_get(hass)
    key = f"1{route}"
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-4-{key}")}, name="Old zone"
    )
    uid = f"{MAC}-4-{key}-temperature"
    old = reg.async_get_or_create(
        "sensor", DOMAIN, uid, config_entry=entry, device_id=device.id, suggested_object_id="my_probe"
    )
    area = ar.async_get(hass).async_create("Office")
    reg.async_update_entity(old.entity_id, name="Office probe", area_id=area.id)
    await _start(hass, entry, climate)
    pending = []
    platform = await _start(hass, entry, sensor, pending if queued else None)
    await _frames(hass, f"*#4*{key}*0*0205##", f"*#4*{key}*60*56##", f"*4*1*{key}##")
    runtime = entry.runtime_data
    probe = runtime.entities["sensor"][f"4-{key}-temperature"]
    assert probe._device_id == key
    assert probe.native_value == 20.5
    assert (probe.entity_id is None) == queued
    await _frames(hass, f"*4*110#0190*#0#{key}##")
    assert probe._device_id == f"#0#{key}"
    assert device_info_to_dict(probe.device_info)["identifiers"] == {(DOMAIN, f"{MAC}-4-#0#{key}")}
    if queued:
        assert pending.count(probe) == 1
        await platform.async_add_entities(pending)
        await hass.async_block_till_done()
    assert list(platform.entities.values()) == [probe]
    assert probe.entity_id == old.entity_id == "sensor.my_probe"
    moved = reg.async_get(old.entity_id)
    assert moved.id == old.id and moved.unique_id == uid
    assert moved.name == "Office probe" and moved.area_id == area.id
    assert moved.device_id == _device(hass, f"#0#{key}").id
    assert _device(hass, key) is None
    assert reg.async_get_entity_id("climate", DOMAIN, f"{MAC}-4-{key}") is None
    assert reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-4-{key}-humidity") is None
    await _frames(hass, f"*#4*{key}*0*0241##")
    assert probe.native_value == 24.1
    assert float(hass.states.get(old.entity_id).state) == 24.1
    cu = runtime.entities["climate"][f"#0#{key}"]
    reg.async_remove(cu.entity_id)
    await hass.async_block_till_done()
    assert reg.async_get(old.entity_id) is None
    assert _device(hass, f"#0#{key}") is None


@pytest.mark.parametrize("separate", ["yaml", "standalone", "explicit_sensor", "unified"])
async def test_yaml_4695_ownership_and_manual_deletion(hass: HomeAssistant, separate: str) -> None:
    raw = {"central": {"zone": "1", "central": True, "name": "Hall controller"}}
    if separate == "yaml":
        raw["thermostat"] = {"zone": "1", "name": "Separate zone"}
    validated = {"climate": climate_schema(raw)}
    if separate == "explicit_sensor":
        validated["sensor"] = sensor_schema(
            {"probe": {"who": 4, "where": "1", "class": "temperature", "name": "My probe"}}
        )
    platforms = {"climate": {}, "sensor": {}}
    _apply_yaml_platforms(validated, platforms)
    options = {CONF_STANDALONE_ZONES: ["1"]} if separate == "standalone" else {}
    entry = _plant(hass, platforms=platforms, options=options)
    sensor_platform = await _start(hass, entry, sensor)
    if separate == "unified":
        probe, = sensor_platform.entities.values()
        assert probe._device_name == "Hall controller"
    await _start(hass, entry, climate)
    await _frames(hass, "*#4*1*0*0211##", "*4*1*1##")
    cu = entry.runtime_data.entities["climate"]["#0#1"]
    assert cu._unified_master == (separate in ("unified", "explicit_sensor"))
    probe, = sensor_platform.entities.values()
    assert probe.unique_id == f"{MAC}-4-1-temperature"
    assert probe.native_value == 21.1
    assert isinstance(probe, sensor.MyHOMETemperatureSensor) == (separate == "explicit_sensor")
    expected = "#0#1" if separate == "unified" else "1"
    assert probe.registry_entry.device_id == _device(hass, expected).id
    reg = er.async_get(hass)
    reg.async_remove(cu.entity_id)
    await hass.async_block_till_done()
    assert (reg.async_get(probe.entity_id) is None) == (separate == "unified")
    assert _device(hass, "#0#1") is None
    await sensor_platform.async_reset()


@pytest.mark.parametrize("peer", ["#0#1", "1-temperature"])
async def test_primary_ownership_blocks_follower_probe(hass: HomeAssistant, peer) -> None:
    primary = _plant(hass)
    reg = er.async_get(hass)
    reg.async_get_or_create(
        "climate" if peer.startswith("#") else "sensor", DOMAIN, f"{MAC}-4-{peer}", config_entry=primary
    )
    gw = _make_gateway(mac=OTHER, is_follower=True, primary_mac=MAC, delegated_whos={4})
    follower = _make_entry(hass, gw)
    reg.async_get_or_create("climate", DOMAIN, f"{OTHER}-4-#0#1", config_entry=follower)
    sensors = []
    await _start(hass, follower, sensor, sensors)
    for device_id in ("1", "#0#1"):
        async_dispatcher_send(
            hass, SIGNAL_NEW_CLIMATE_ZONE.format(OTHER), {"zone": "1", "device_id": device_id}
        )
    await hass.async_block_till_done()
    assert not sensors


async def test_late_announcement_rebinds_queued_probe_and_seeds_once(hass: HomeAssistant) -> None:
    entry = _plant(hass)
    probes = []
    await _start(hass, entry, sensor, probes)
    signal = SIGNAL_NEW_CLIMATE_ZONE.format(MAC)
    async_dispatcher_send(hass, signal, {"zone": "1", "device_id": "1"})
    await hass.async_block_till_done()
    probe, = probes
    assert probe.native_value is None
    data = {
        "zone": "1", "device_id": "#0#1", "temperature": 19.2, "name": "Upstairs",
        "manufacturer": "BTicino", "model": "Central Unit (4695)",
    }
    async_dispatcher_send(hass, signal, data)
    await hass.async_block_till_done()
    assert probe.native_value == 19.2
    assert probe._device_id == "#0#1" and probe._device_name == "Upstairs"
    await _frames(hass, "*#4*1*0*0228##")
    async_dispatcher_send(hass, signal, data)
    await hass.async_block_till_done()
    assert probes == [probe] and probe.native_value == 22.8


async def test_original_yaml_master_address_and_unrelated_probe(hass: HomeAssistant) -> None:
    entry = _plant(hass, platforms={"climate": {"cu": {"zone": "1", "central": True}}})
    reg = er.async_get(hass)
    other = reg.async_get_or_create("sensor", DOMAIN, f"{MAC.upper()}-4-105-temperature", config_entry=entry)
    sensors = []
    await _start(hass, entry, sensor, sensors)
    master, = [s for s in sensors if isinstance(s, sensor.MyHOMEClimateTemperatureSensor)]
    assert master._device_id == "#0#1" and master.unique_id == f"{MAC}-4-1-temperature"
    assert reg.async_get(other.entity_id).unique_id == other.unique_id


@pytest.mark.parametrize("sensor_first", [True, False])
async def test_registry_upgrade_retains_history_across_mac_spellings(hass: HomeAssistant, sensor_first) -> None:
    entry = _plant(hass)
    reg = er.async_get(hass)
    zone = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-4-1")}, name="Old device"
    )
    reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-1", config_entry=entry, device_id=zone.id)
    reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-#0#1", config_entry=entry)
    compact = MAC.upper().replace(":", "")
    old = reg.async_get_or_create(
        "sensor", DOMAIN, f"{compact}-4-1-temperature", config_entry=entry, device_id=zone.id
    )
    for module in ((sensor, climate) if sensor_first else (climate, sensor)):
        await _start(hass, entry, module)
    row, = [e for e in er.async_entries_for_config_entry(reg, entry.entry_id) if e.domain == "sensor"]
    assert (row.entity_id, row.id) == (old.entity_id, old.id)
    assert row.unique_id == f"{MAC}-4-1-temperature"
    assert row.device_id == _device(hass, "#0#1").id
    assert _device(hass, "1") is None
    await _frames(hass, "*#4*1*0*0218##")
    assert float(hass.states.get(old.entity_id).state) == 21.8


@pytest.mark.parametrize("prefix", [MAC, MAC.upper().replace(":", "")])
async def test_registry_pruner_preserves_row_and_removes_only_unified_master(
    hass: HomeAssistant, prefix
) -> None:
    entry = _make_entry(hass, _make_gateway(mac=MAC))
    reg = er.async_get(hass)
    zone_dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-4-1")}
    )
    zone = reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-1", config_entry=entry, device_id=zone_dev.id)
    cu = reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-#0#1", config_entry=entry)
    probe = reg.async_get_or_create(
        "sensor", DOMAIN, f"{prefix}-4-1-temperature", config_entry=entry, device_id=zone_dev.id
    )
    hum = reg.async_get_or_create(
        "sensor", DOMAIN, f"{prefix}-4-1-humidity", config_entry=entry, device_id=zone_dev.id
    )
    prune_entity(hass, reg, zone, entry.entry_id)
    assert reg.async_get(hum.entity_id) is None
    assert _device(hass, "1") is None
    central = _device(hass, "#0#1")
    moved = reg.async_get(probe.entity_id)
    assert moved.id == probe.id and moved.unique_id == probe.unique_id
    assert moved.device_id == central.id
    reg.async_remove(cu.entity_id)
    prune_climate_companions_for_removed(hass, reg, cu.unique_id, central.id, entry.entry_id)
    assert reg.async_get(probe.entity_id) is None
    assert _device(hass, "#0#1") is None


async def test_manual_central_deletion_leaves_other_entry_probe_alone(hass: HomeAssistant) -> None:
    """A primary can own a follower's probe even when the unique ID matches."""
    entry = _make_entry(hass, _make_gateway(mac=MAC))
    other = _make_entry(hass, _make_gateway(mac=OTHER))
    reg = er.async_get(hass)
    probe = reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-1-temperature", config_entry=other)
    prune_climate_companions_for_removed(hass, reg, f"{MAC}-4-#0#1", None, entry.entry_id)
    assert reg.async_get(probe.entity_id) == probe


async def test_master_probe_uses_ambient_reading_on_legacy_core(hass: HomeAssistant) -> None:
    """On pre-2026.11 Core the probe must match current_temperature, never the setpoint."""
    # The integration chooses its temperature properties at import time. Load an
    # isolated copy against a base without native_* so the live platform is unchanged.
    legacy = climate
    if climate._NATIVE_TEMPERATURE_API:
        spec = importlib.util.spec_from_file_location(
            f"{climate.__package__}.legacy_climate", climate.__file__
        )
        legacy = importlib.util.module_from_spec(spec)
        with patch("homeassistant.components.climate.ClimateEntity", Entity):
            spec.loader.exec_module(legacy)

    entry = _plant(hass)
    climates = []
    await _start(hass, entry, legacy, climates)
    await _frames(hass, "*4*110#0180*#0#1##", "*#4*1*0*0215##")
    cu, = climates
    probes = []
    await _start(hass, entry, sensor, probes)
    probe, = probes
    assert probe.native_unit_of_measurement == cu.temperature_unit == "°C"
    assert probe.native_value == cu.current_temperature == 21.5
    assert cu.target_temperature == 18.0
