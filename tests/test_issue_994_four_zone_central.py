"""A plant with a 4-zone central unit (issue 994): found on the bus, its zones written directly.

Fixture: ``tests/fixtures/traces/issue_994`` (an F454 2.0.51; the central unit reports as
``#0#1``, zones 1, 3 and 4). What the plant answered, by frame number of the second file:

- ``*#4*#0#1*#14*0175*1##`` (19): the central unit confirms with ``*4*110#0175*#0#1##`` (20);
- ``*4*303*#0#1##`` (38): it confirms with ``*4*103*#0#1##`` (39) and every zone goes off;
- ``*#4*3*#14*0170*3##`` (33): zone 3 confirms with ``*#4*3*12*0170*3##`` (35);
- ``*#4*#3#1*#14*0175*3##`` (37): nothing in the 47.9 s until the next send.

The form a 99-zone central unit's zones require (``*#4*#Z*#14*TTTT*3##``,
``tests/fixtures/traces/issue_697``) is what version 2.0.0 wrote on this plant. The first file
holds one such write, ``*#4*#1*#14*0150*3##`` (13), and ends 0.08 s after it; that the plant
does not act on it is the reporter's account in the issue ("the command is ignored").

Master zone 1 is unified into ``Central Unit 01`` (``#0#1``) under Option A because BTicino
4695 firmware (``LH4695_AM5875_010103.fwz``, ROM ``0x0E987C..0x0E989C``) drops direct zone
writes to its built-in master zone, while subordinate zones 3 and 4 are written directly
(``*#4*Z*#14*TTTT*3##``, ``*4*303*Z##``) unless a 99-zone central unit (``#0``) is present.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNEvent, OWNHeatingEvent, OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.climate import MyHOMEClimate, async_setup_entry
from custom_components.myhome.climate_discovery import ZoneDiscovery, _zone_config
from custom_components.myhome.const import CONF_STANDALONE_ZONES, DOMAIN
from custom_components.myhome.discovery import Address
from custom_components.myhome.legacy_yaml import _apply_yaml_platforms
from custom_components.myhome.sensor import MyHOMEActuatorOutputSensor
from custom_components.myhome.validate import climate_schema
from custom_components.myhome.where_grammar import (
    four_zone_central_where,
    four_zone_central_zone,
    is_actuator_where,
    is_four_zone_central_where,
)
from scripts.anonymize_plant_fixture import findings as privacy_findings
from tests.conftest import attach_runtime
from tests.test_climate_mode_state_2026_11_08 import _dispatcher, _gateway

MAC = "00:03:50:44:55:66"
TRACES = Path(__file__).parent / "fixtures" / "traces" / "issue_994"
FIRST = TRACES / "myhome_trace_F454_all_2026-11-22T18-38-46.json"
SECOND = TRACES / "myhome_trace_F454_all_2026-11-22T21-40-54.json"
THIRD = TRACES / "myhome_trace_F454_all_2026-11-26T20-03-46.json"
THIRD_SHA256 = "b97ab2691c3e046f10a25d84a4e84afea1b03a9f5121b70599e2c2316ee92127"

# The reporter's ``myhome.yaml`` of version 0.9.3 (issue 994), with the names replaced.
REPORTERS_FILE = {
    "centrale": {"zone": "1", "name": "Centrale", "heat": True, "cool": False, "central": True, "standalone": False},
    "zona3": {"zone": "3", "name": "Zona 3", "heat": True, "cool": False, "standalone": True},
    "zona4": {"zone": "4", "name": "Zona 4", "heat": True, "cool": False, "standalone": True},
}


def _received(*files: Path) -> list[str]:
    return [frame["raw"] for file in files for frame in json.loads(file.read_text(encoding="utf-8"))["frames"] if frame["direction"] == "rx"]


async def _plant(
    hass: HomeAssistant,
    yaml_cfg: dict | None,
    *files: Path,
    options: dict | None = None,
) -> tuple[MagicMock, dict[str, MyHOMEClimate]]:
    """The climate platform of a gateway that received the frames of ``files``, in order."""
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, options=options or {}, unique_id=MAC)
    entry.add_to_hass(hass)
    gateway = MagicMock()
    gateway.mac = MAC
    gateway.is_connected = True
    gateway.log_id = "[issue 994]"
    gateway.has_central_unit = False
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gateway)
    configured: dict[str, dict] = {"climate": {}}
    if yaml_cfg is not None:
        _apply_yaml_platforms({"climate": climate_schema(yaml_cfg)}, configured)
    runtime.platforms["climate"] = configured["climate"]
    entities: list[MyHOMEClimate] = []
    await async_setup_entry(hass, entry, entities.extend)

    def _attach() -> None:
        for entity in entities:
            if entity.entity_id is None:
                entity.hass = hass
                entity.entity_id = f"climate.{entity._where.replace('#', 'c')}"
                entity.async_write_ha_state = MagicMock()
                entity.async_schedule_update_ha_state = MagicMock()

    _attach()
    for raw in _received(*files):
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(raw))
        await hass.async_block_till_done()
        _attach()
    return gateway, {entity._where: entity for entity in entities}


def _sent(gateway: MagicMock) -> list[str]:
    return [str(call.args[0]) for call in gateway.send.await_args_list]


# ── found on the bus ──


async def test_the_central_unit_and_its_zones_are_found_on_the_bus(hass: HomeAssistant) -> None:
    gateway, found = await _plant(hass, None, FIRST, SECOND)
    # Option A: #0#1 unifies built-in master zone 1 (no separate dead Climate Zone 1).
    assert set(found) == {"#0#1", "3", "4"}
    central = found["#0#1"]
    assert central._central is True
    assert central.current_temperature == 19.4  # *#4*1*0*0194## routed onto Central Unit 01
    assert central.extra_state_attributes["knob_pos"] == "0"  # *#4*1*13*00##
    assert central.target_temperature == 14.0  # *#4*1*12*0140*3## active schedule setpoint of program 3
    assert central.extra_state_attributes["program"] == 3
    assert [found[zone]._central for zone in ("3", "4")] == [False, False]
    assert gateway.has_central_unit is False  # no 99-zone central unit on this plant


@pytest.mark.parametrize("zone", ["3", "4"])
async def test_a_zone_found_on_the_bus_is_written_directly(hass: HomeAssistant, zone: str) -> None:
    gateway, found = await _plant(hass, None, FIRST, SECOND)
    await found[zone].async_set_temperature(temperature=18.0)
    assert _sent(gateway) == [f"*#4*{zone}*#14*0180*3##"]  # the form of frame 33, not `*#4*#Z*#14*...`
    gateway.send.reset_mock()
    await found[zone].async_set_hvac_mode(HVACMode.OFF)
    assert _sent(gateway) == [f"*4*303*{zone}##"]


async def test_the_central_unit_found_on_the_bus_is_written_at_its_own_address(hass: HomeAssistant) -> None:
    gateway, found = await _plant(hass, None, FIRST, SECOND)
    central = found["#0#1"]
    assert central.hvac_mode == HVACMode.HEAT  # `*4*1103*#0#1##`, the last report of the second file
    await central.async_set_temperature(temperature=18.0)
    assert _sent(gateway)[0] == "*#4*#0#1*#14*0180*3##"  # generic manual M=3 (frame 5; works in heat & cool)
    gateway.send.reset_mock()
    await central.async_set_hvac_mode(HVACMode.OFF)
    assert _sent(gateway)[0] == "*4*303*#0#1##"  # frame 38


async def test_heat_and_cool_on_the_four_zone_central_unit_same_and_cross_season(hass: HomeAssistant) -> None:
    """Same-season preserves weekly program via 3100 (or writes M=3 in manual); cross-season sends season + 3100."""
    gateway, found = await _plant(hass, None, FIRST, SECOND)
    central = found["#0#1"]
    assert central.target_temperature == 14.0  # `*#4*1*12*0140*3##` during program 3
    assert central._program == 3 and central._nominal_from_dim12 is True

    # [N-P2-2] Same-season HEAT while running Weekly Program 3 keeps/resumes the schedule via 3100,
    # never overwriting the schedule with a permanent manual 14.0 °C night-setback override.
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gateway) == ["*4*3100*#0#1##"]
    gateway.send.reset_mock()

    # [N-P2-2] Going OFF and waking HEAT from a Dim-12 schedule setpoint also resumes via 3100.
    await central.async_set_hvac_mode(HVACMode.OFF)
    assert central.hvac_action == HVACAction.OFF
    gateway.send.reset_mock()
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gateway) == ["*4*3100*#0#1##"]
    assert central.hvac_mode == HVACMode.HEAT
    assert central.hvac_action == HVACAction.IDLE

    # Manual setpoint (*4*110#0175*#0#1##) -> OFF -> same-season wake writes M=3 manual setpoint.
    central.handle_event(OWNHeatingEvent("*4*110#0175*#0#1##"))
    assert central._program is None and central._nominal_from_dim12 is False
    await central.async_set_hvac_mode(HVACMode.OFF)
    gateway.send.reset_mock()
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gateway) == ["*#4*#0#1*#14*0175*3##"]
    assert central.hvac_mode == HVACMode.HEAT
    assert central.hvac_action == HVACAction.IDLE
    assert central.target_temperature == 17.5

    # Cross-season switch (heating -> cool): sends season frame + 3100 restore, waits for bus report.
    gateway.send.reset_mock()
    await central.async_set_hvac_mode(HVACMode.COOL)
    assert _sent(gateway) == ["*4*0*#0#1##", "*4*3100*#0#1##"]
    central.handle_event(OWNHeatingEvent("*4*2101*#0#1##"))
    assert central.hvac_mode == HVACMode.COOL

    # Cross-season switch back (cooling -> heat): sends *4*1*#0#1## + *4*3100*#0#1##.
    gateway.send.reset_mock()
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gateway) == ["*4*1*#0#1##", "*4*3100*#0#1##"]


async def test_heat_on_a_four_zone_central_unit_without_setpoint_wakes_with_3100(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """OFF/protection/program with no reported setpoint wakes via ``*4*3100*#0#1##`` instead of failing."""
    only_off = tmp_path / "off.json"
    only_off.write_text(json.dumps({"frames": [{"direction": "rx", "raw": "*4*103*#0#1##"}]}), encoding="utf-8")
    gateway, found = await _plant(hass, None, only_off)
    central = found["#0#1"]
    assert central.target_temperature is None
    assert central.hvac_action == HVACAction.OFF
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gateway) == ["*4*3100*#0#1##"]
    assert central.hvac_mode == HVACMode.HEAT
    assert central.hvac_action == HVACAction.IDLE


async def test_off_and_the_program_of_the_central_unit_are_written_as_before(hass: HomeAssistant) -> None:
    gateway, found = await _plant(hass, None, FIRST, SECOND)
    central = found["#0#1"]
    await central.async_set_hvac_mode(HVACMode.OFF)
    assert central.hvac_action == HVACAction.OFF
    await central.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gateway) == ["*4*303*#0#1##", "*4*3100*#0#1##"]
    assert central.hvac_action == HVACAction.IDLE  # P2-3: OFF -> AUTO resets action to IDLE


# ── not a 99-zone central unit ──


@pytest.mark.parametrize("raw", ["*4*110#0160*#0#1##", "*4*21*#0#1##", "*4*31*#0#1##", "*4*103*#0#1##", "*4*1103*#0#1##"])
async def test_a_report_of_a_four_zone_central_unit_does_not_put_the_zones_under_a_central_unit(raw: str) -> None:
    gateway = _gateway(has_central_unit=False)
    await _dispatcher(gateway).process_message(OWNEvent.parse(raw))
    assert gateway.has_central_unit is False


async def test_a_report_of_a_99_zone_central_unit_still_does() -> None:
    gateway = _gateway(has_central_unit=False)
    await _dispatcher(gateway).process_message(OWNEvent.parse("*4*102*#0##"))  # tests/fixtures/traces/issue_697
    assert gateway.has_central_unit is True


def test_the_output_sensor_does_not_take_a_four_zone_central_unit_for_a_99_zone_one(hass: HomeAssistant) -> None:
    gateway = _gateway(has_central_unit=False)
    sensor = MyHOMEActuatorOutputSensor(
        hass=hass, name="Climate Zone 3", device_id="3", where="3#1", zone="3", actuator="1", interface=None,
        standalone=None, manufacturer="BTicino", model="Heating Zone", gateway=gateway,
    )
    sensor.handle_event(OWNHeatingEvent("*4*110#0160*#0#1##"))
    assert gateway.has_central_unit is False
    sensor.handle_event(OWNHeatingEvent("*4*102*#0##"))
    assert gateway.has_central_unit is True


def test_the_entity_of_a_four_zone_central_unit_does_not_set_the_flag_either(hass: HomeAssistant) -> None:
    from tests.test_climate_mode_state_2026_11_08 import _climate

    gateway = _gateway(has_central_unit=False)
    _climate(gateway, "#0#1", standalone=None, central=True)
    assert gateway.has_central_unit is False
    _climate(gateway, "#0", standalone=None, central=True)
    assert gateway.has_central_unit is True


# ── the reporter's file ──


async def test_the_file_that_worked_on_0_9_3_writes_the_same_addresses(hass: HomeAssistant) -> None:
    gateway, found = await _plant(hass, REPORTERS_FILE, FIRST, SECOND)
    # Master zone 1 is unified into Centrale (#0#1) unless explicitly configured standalone: true.
    assert set(found) == {"#0#1", "3", "4"}
    assert (found["#0#1"]._device_name, found["3"]._device_name, found["4"]._device_name) == ("Centrale", "Zona 3", "Zona 4")
    await found["#0#1"].async_set_temperature(temperature=18.0)
    await found["3"].async_set_temperature(temperature=18.0)
    await found["4"].async_set_temperature(temperature=18.0)
    assert _sent(gateway) == ["*#4*#0#1*#14*0180*3##", "*#4*3*#14*0180*3##", "*#4*4*#14*0180*3##"]


async def test_zone_1_marked_standalone_in_options_remains_separate_entity(hass: HomeAssistant) -> None:
    """Listing zone 1 in gateway ``standalone_zones`` opts out of Option A unification."""
    gateway, found = await _plant(hass, REPORTERS_FILE, FIRST, SECOND, options={CONF_STANDALONE_ZONES: ["1"]})
    assert set(found) == {"#0#1", "1", "3", "4"}
    zone = found["1"]
    assert zone._central is False
    assert zone._device_name != "Centrale"
    assert zone._standalone is True  # not the central unit's `standalone: false`
    await zone.async_set_temperature(temperature=18.0)
    assert _sent(gateway) == ["*#4*1*#14*0180*3##"]


@pytest.mark.parametrize(
    ("zone", "extra", "address"),
    [
        ("1", {}, Address("#0#1")),
        ("4", {"interface": "01"}, Address("#0#4", "01")),  # a 4-zone central unit behind an interface
        ("4#4#01", {}, Address("#0#4", "01")),  # the same, the interface written in the zone
        ("0", {"interface": "01"}, Address("#0", "01")),  # a 99-zone central unit behind an interface
        ("0#4#01", {}, Address("#0", "01")),  # the same, written in the zone: stored as `#0#4#01`
    ],
)
def test_a_central_unit_keeps_its_own_entry(zone: str, extra: dict, address: Address) -> None:
    """Only a plain zone loses the entry of a 4-zone central unit; `#0#4#01` is no 4-zone central unit."""
    validated = climate_schema({"plant": {"zone": zone, "central": True, "name": "Plant", "cool": False, **extra}})
    configured: dict[str, dict] = {"climate": {}}
    _apply_yaml_platforms({"climate": validated}, configured)
    assert _zone_config(configured["climate"], address, address.key).get("name") == "Plant"


# ── the master panel is unified with zone 1 ──


async def test_unified_four_zone_central_ingests_master_zone_telemetry_and_actuators(hass: HomeAssistant) -> None:
    """Option A: ``Central Unit 01`` owns master zone 1's probe, knob, actuators and setpoint."""
    gateway, found = await _plant(hass, None, FIRST)
    assert set(found) == {"#0#1", "3", "4"}
    central = found["#0#1"]
    assert central.current_temperature == 20.1
    assert central.target_temperature == 16.0
    assert central.hvac_mode == HVACMode.HEAT
    assert found["3"].target_temperature == 16.0

    # Master zone 1 actuator reports update hvac_action without polling *#4*#0#1*20##.
    gateway.request_zone_dimension = MagicMock()
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1#1*20*1##"))
    await hass.async_block_till_done()
    assert central.hvac_action == HVACAction.HEATING
    assert central.extra_state_attributes["actuators"] == {"1": "on"}

    # Going OFF and waking back up queries master zone 1's actuators (*#4*1*20##) for short-OFF
    # recovery, never #0#1 (*#4*#0#1*20##).
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*103*#0#1##"))
    await hass.async_block_till_done()
    assert central.hvac_action == HVACAction.OFF
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*110#0170*#0#1##"))
    await hass.async_block_till_done()
    assert central.hvac_mode == HVACMode.HEAT
    assert central.target_temperature == 17.0
    gateway.request_zone_dimension.assert_called_once_with("1", 20, again=True)

    # Plain master-zone season frame does not clobber AUTO mode on #0#1, and plain zone mode is ignored.
    await central.async_set_hvac_mode(HVACMode.AUTO)
    assert central.hvac_mode == HVACMode.AUTO
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*1*1##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*303*1##"))
    await hass.async_block_till_done()
    assert central.hvac_mode == HVACMode.AUTO


async def test_unconfigured_master_zone_updates_own_off_and_season_on_four_zone_central_report() -> None:
    """P2-4: if an unconfigured non-central master zone sees ``#0#1`` reports, ``_own_off`` & ``_own_season`` track them."""
    from tests.test_climate_mode_state_2026_11_08 import _climate

    gw = _gateway(has_central_unit=False)
    zone = _climate(gw, "1", standalone=None, central=False)
    zone.handle_event(OWNHeatingEvent("*4*303*1##"))
    assert zone._own_off is True
    zone.handle_event(OWNHeatingEvent("*4*110#0170*#0#1##"))
    assert zone._own_off is False
    assert zone._own_season == "heating"
    assert (zone.hvac_mode, zone.target_temperature) == (HVACMode.HEAT, 17.0)


async def test_a_zone_configured_standalone_keeps_ignoring_reports_through_a_central_unit(hass: HomeAssistant) -> None:
    """`standalone: true` in `myhome.yaml` is the owner's word: nothing addressed `#0#N` or `#Z` is its state."""
    file = {**REPORTERS_FILE, "zona1": {"zone": "1", "name": "Zona 1", "heat": True, "cool": False, "standalone": True}}
    _gateway_, found = await _plant(hass, file, FIRST)
    zone = found["1"]
    assert zone._device_name == "Zona 1"
    before = (zone.hvac_mode, zone.target_temperature)
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*110#0170*#0#1##"))
    await hass.async_block_till_done()
    assert (zone.hvac_mode, zone.target_temperature) == before


# ── audit & UI fixes ──


async def test_central_unit_set_temperature_waits_for_bus_report(hass: HomeAssistant) -> None:
    """Setting temperature on `#0#1` or `#0` must not write state optimistically; it follows the bus report."""
    gateway, found = await _plant(hass, None, FIRST, SECOND)
    central4 = found["#0#1"]
    assert central4.target_temperature == 14.0
    await central4.async_set_temperature(temperature=19.0)
    assert central4.target_temperature == 14.0
    central4.handle_event(OWNHeatingEvent("*4*110#0190*#0#1##"))
    assert central4.target_temperature == 19.0

    from tests.test_climate_mode_state_2026_11_08 import _climate

    gw99 = _gateway(has_central_unit=False)
    central99 = _climate(gw99, "#0", standalone=None, central=True)
    central99.handle_event(OWNHeatingEvent("*4*110#0240*#0##"))
    assert central99.target_temperature == 24.0
    await central99.async_set_temperature(temperature=24.5)
    assert central99.target_temperature == 24.0
    central99.handle_event(OWNHeatingEvent("*4*110#0245*#0##"))
    assert central99.target_temperature == 24.5

    # P2-3: #0 OFF -> AUTO resets hvac_action from OFF to IDLE.
    await central99.async_set_hvac_mode(HVACMode.OFF)
    assert central99.hvac_action == HVACAction.OFF
    await central99.async_set_hvac_mode(HVACMode.AUTO)
    assert central99.hvac_action == HVACAction.IDLE


async def test_zero_padded_and_hashed_central_zone_in_yaml_normalize_to_four_zone_central(
    hass: HomeAssistant,
) -> None:
    from custom_components.myhome.where_grammar import canonical_central_zone

    assert canonical_central_zone("01") == "#0#1"
    assert canonical_central_zone("#0#01") == "#0#1"
    assert canonical_central_zone("#1") == "#0#1"
    assert canonical_central_zone("#0##1") == "#0#1"
    assert canonical_central_zone("00") == "#0"
    assert canonical_central_zone("#0#00") == "#0"
    assert canonical_central_zone("01#4#01") == "#0#1#4#01"
    assert canonical_central_zone("foo") == "#0#foo"

    padded = {**REPORTERS_FILE, "centrale": {**REPORTERS_FILE["centrale"], "zone": "01"}}
    gateway, found = await _plant(hass, padded, FIRST, SECOND)
    assert set(found) == {"#0#1", "3", "4"}
    assert gateway.has_central_unit is False


def test_routed_central_unit_and_output_sensor_do_not_set_local_has_central_unit(hass: HomeAssistant) -> None:
    gateway = _gateway(has_central_unit=False)
    MyHOMEClimate(
        hass=hass, device_id="#0#4#01", who="4", where="#0", interface="01", name="Remote CU",
        heating=True, cooling=True, fan=False, humidity=False, standalone=False, central=True,
        manufacturer="BTicino", model="Central Unit (3550)", gateway=gateway,
    )
    assert gateway.has_central_unit is False

    sensor = MyHOMEActuatorOutputSensor(
        hass=hass, name="Climate Zone 3", device_id="3#4#01", where="3#1", zone="3", actuator="1",
        interface="01", standalone=None, manufacturer="BTicino", model="Heating Zone", gateway=gateway,
    )
    sensor.handle_event(OWNHeatingEvent("*4*110*#3#4#01##"))
    assert gateway.has_central_unit is False


async def test_actuator_status_with_four_zone_central_where_discovers_and_mutates_nothing(
    hass: HomeAssistant,
) -> None:
    from custom_components.myhome.climate_discovery import _zone_address, _zone_route_keys
    from custom_components.myhome.where_grammar import is_central_unit_actuator_status

    for raw in ("*#4*#0#1*20*5##", "*#4*#0#1*#20*1##", "*#4*#0#1#4#01*20*1##"):
        msg = OWNEvent.parse(raw)
        assert is_central_unit_actuator_status(msg) is True
        assert _zone_address(msg) is None
        assert _zone_route_keys(msg, None) == []

    _gateway_, found = await _plant(hass, None, FIRST, SECOND)
    central = found["#0#1"]
    before_action = central.hvac_action
    before_attrs = dict(central.extra_state_attributes)
    central.handle_event(OWNHeatingEvent("*#4*#0#1*20*5##"))
    assert central.hvac_action == before_action
    assert dict(central.extra_state_attributes) == before_attrs


async def test_standalone_zone_ignores_four_zone_central_dim14_writes(hass: HomeAssistant) -> None:
    file = {**REPORTERS_FILE, "zona1": {"zone": "1", "name": "Zona 1", "heat": True, "cool": False, "standalone": True}}
    _gateway_, found = await _plant(hass, file, FIRST)
    zone = found["1"]
    before = zone.target_temperature
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*#0#1*#14*0195*1##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*#1*14*0195*1##"))
    await hass.async_block_till_done()
    assert zone.target_temperature == before


def test_inline_interface_central_unit_does_not_alias_local_zone_number() -> None:
    validated = climate_schema(
        {
            "remote_cu": {"zone": "0#4#01", "central": True, "name": "Remote CU"},
            "remote_zone": {"zone": "3#4#01", "name": "Remote Zone 3"},
        }
    )
    assert "01" not in validated and "zone_01" not in validated
    assert "0#4#01" in validated and "3#4#01" in validated
    configured: dict[str, dict] = {"climate": {}}
    _apply_yaml_platforms({"climate": validated}, configured)
    assert "01" not in configured["climate"] and "zone_01" not in configured["climate"]
    assert _zone_config(configured["climate"], Address("#0", "01"), "#0#4#01").get("name") == "Remote CU"
    assert _zone_config(configured["climate"], Address("3", "01"), "3#4#01").get("name") == "Remote Zone 3"


async def test_four_zone_central_supports_base_zones_beyond_four_up_to_99(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """P1-4: 4695 base zone N can be any zone 1..96 (gateway grammar 1..99), e.g. #0#5, #0#21, #0#96."""
    assert four_zone_central_zone("#0#5") == "5"
    assert four_zone_central_zone("#0#21") == "21"
    assert four_zone_central_zone("#0#96#4#01") == "96"
    assert four_zone_central_zone("#0") is None
    assert four_zone_central_zone("#0#0") is None
    assert four_zone_central_zone("#0#4#01") is None
    assert four_zone_central_zone("#0#100") is None
    assert is_four_zone_central_where("#0#21") is True
    assert is_actuator_where("#0#5") is False
    assert is_actuator_where("#0#21") is False
    assert four_zone_central_where(OWNEvent.parse("*4*110#0200*#0#21##")) == "#0#21"
    assert four_zone_central_where(OWNEvent.parse("*4*110#0200*#0#96##")) == "#0#96"
    assert four_zone_central_where(OWNEvent.parse("*4*110#0200*#0#4#01##")) is None

    high_base = tmp_path / "base21.json"
    high_base.write_text(
        json.dumps(
            {
                "frames": [
                    {"direction": "rx", "raw": "*#4*21*0*0213##"},  # held master zone 21 frame before #0#21
                    {"direction": "rx", "raw": "*4*110#0200*#0#21##"},
                    {"direction": "rx", "raw": "*#4*22*0*0198##"},
                    {"direction": "rx", "raw": "*#4*22*12*0200*3##"},
                ]
            }
        ),
        encoding="utf-8",
    )
    gateway, found = await _plant(hass, None, high_base)
    assert set(found) == {"#0#21", "22"}
    central = found["#0#21"]
    assert central._central is True
    assert central.current_temperature == 21.3  # held master-zone frame replayed onto #0#21
    assert central.target_temperature == 20.0
    assert gateway.has_central_unit is False
    await central.async_set_temperature(temperature=21.5)
    assert _sent(gateway) == ["*#4*#0#21*#14*0215*3##"]


async def test_stale_master_zone_registry_entry_is_pruned_when_four_zone_central_present(
    hass: HomeAssistant,
) -> None:
    """Option A upgrade: an unconfigured registry entry for zone 1 is pruned beside ``#0#1``."""
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    zone1_reg = registry.async_get_or_create("climate", DOMAIN, f"{MAC}-4-1", config_entry=entry)
    cu_reg = registry.async_get_or_create("climate", DOMAIN, f"{MAC}-4-#0#1", config_entry=entry)
    registry.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-1-temperature", config_entry=entry)

    gateway = MagicMock()
    gateway.mac = MAC
    gateway.is_connected = True
    gateway.log_id = "[issue 994]"
    gateway.has_central_unit = False
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gateway)
    runtime.platforms["climate"] = {}
    entities: list[MyHOMEClimate] = []
    await async_setup_entry(hass, entry, entities.extend)

    assert [e._where for e in entities] == ["#0#1"]
    assert registry.async_get(zone1_reg.entity_id) is None
    assert registry.async_get(cu_reg.entity_id) is not None

    # Exercise registry-unavailable fallback in _four_zone_central_pairs and zero-padded standalone yaml check.
    discovery = ZoneDiscovery(hass, entry, runtime, lambda ctx, cfg: entities[0])
    discovery._configured = {
        "non_dict": "ignored",
        "01": {"zone": "01", "standalone": True},
        "cu5": {"zone": "#0#5"},
    }
    assert discovery._has_separate_master_zone("1", None) is True
    discovery._hass = None  # type: ignore[assignment]
    assert discovery._four_zone_central_pairs() == {("5", None)}


async def test_four_zone_central_mode_report_mid_send_keeps_reported_state() -> None:
    """If a central report arrives while same-season wake awaits delivery, optimistic write is skipped."""
    from tests.test_climate_mode_state_2026_11_08 import _climate

    gw = _gateway(has_central_unit=False)
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNHeatingEvent("*4*103*#0#1##"))

    async def send_and_report(cmd: object) -> None:
        central.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))

    gw.send.side_effect = send_and_report
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert central.extra_state_attributes["program"] == 3
    assert central.hvac_mode == HVACMode.HEAT


async def test_unified_four_zone_central_ignores_plain_master_season_and_knob_offset(
    hass: HomeAssistant,
) -> None:
    """Bugs 1 & 2: plain master-zone season frames (*4*1*1## / *4*0*1##) never corrupt #0#1 state,
    and master Zone N knob offset (*#4*1*13*02##) never shifts plant-wide central setpoints.
    """
    from homeassistant.core import State

    from tests.test_climate_mode_state_2026_11_08 import _climate

    gw = _gateway(has_central_unit=False)
    central = _climate(gw, "#0#1", standalone=None, central=True)

    # Bug 1a: OFF central unit stays OFF when plain *4*1*1## arrives.
    central.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    assert central.hvac_mode == HVACMode.OFF and central.hvac_action == HVACAction.OFF
    central.handle_event(OWNHeatingEvent("*4*1*1##"))
    assert central.hvac_mode == HVACMode.OFF and central.hvac_action == HVACAction.OFF

    # Bug 1b: Heating central unit keeps heating season when plain *4*0*1## arrives.
    central.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    assert central._season == "heating" and central._central_reported_season == "heating"
    central.handle_event(OWNHeatingEvent("*4*0*1##"))
    assert central._season == "heating" and central.hvac_mode == HVACMode.HEAT

    # Bug 2: Master zone 1 knob +2 is exposed in attributes, never shifts display or central write.
    central.handle_event(OWNHeatingEvent("*#4*1*13*02##"))
    assert central.extra_state_attributes["local_offset"] == 2
    assert central.extra_state_attributes["knob_pos"] == "+2"
    assert central.target_temperature == 18.0
    central._show_nominal()
    assert central.target_temperature == 18.0
    await central.async_set_temperature(temperature=20.0)
    assert _sent(gw)[-1] == "*#4*#0#1*#14*0200*3##"
    # Even restoring with saved local_offset=2 preserves exact 18.0 nominal target.
    restored = _climate(gw, "#0#1", standalone=None, central=True)
    await restored.async_restore_last_state(
        State(
            "climate.central_unit_01",
            "heat",
            {"temperature": 18.0, "local_offset": 2, "season": "heating"},
        )
    )
    assert restored.target_temperature == 18.0
    assert restored._target_temperature == 18.0

    # Bug 3: Cross-season HEAT -> COOL right after restart uses restored self._season ("heating").
    gw.send.reset_mock()
    assert restored._central_reported_season is None and restored._season == "heating"
    await restored.async_set_hvac_mode(HVACMode.COOL)
    assert _sent(gw) == ["*4*0*#0#1##", "*4*3100*#0#1##"]


async def test_live_four_zone_central_discovery_prunes_existing_unconfigured_master_zone(
    hass: HomeAssistant,
) -> None:
    """Bug 4 (2.0.0 -> 2.0.1 upgrade / reverse discovery): when #0#1 arrives on the bus while
    an unconfigured Climate Zone 1 is already in the entity & device registries, it is pruned
    immediately instead of waiting for a second restart.
    """
    from homeassistant.helpers import device_registry as dr

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    zone1_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-4-1")}, name="Climate Zone 1"
    )
    zone1_ent = ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-1", config_entry=entry, device_id=zone1_dev.id
    )
    # Unrelated non-climate and other-zone entries must stay untouched.
    other_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-4-3")}, name="Climate Zone 3"
    )
    other_ent = ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-3", config_entry=entry, device_id=other_dev.id
    )
    ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-1-temperature", config_entry=entry)

    gateway = MagicMock()
    gateway.mac = MAC
    gateway.is_connected = True
    gateway.log_id = "[issue 994]"
    gateway.has_central_unit = False
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gateway)
    runtime.platforms["climate"] = {}
    entities: list[MyHOMEClimate] = []
    await async_setup_entry(hass, entry, entities.extend)
    assert any(e._where == "1" for e in entities)

    # First #0#1 report arrives dynamically on the bus -> prunes Climate Zone 1 entity & empty device.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*110#0160*#0#1##"))
    await hass.async_block_till_done()
    assert any(e._where == "#0#1" for e in entities)
    assert ent_reg.async_get(zone1_ent.entity_id) is None
    assert dev_reg.async_get(zone1_dev.id) is None
    assert ent_reg.async_get(other_ent.entity_id) is not None

    # Configured (non-standalone) YAML entry for zone 1 is NOT auto-pruned by _prune_superseded_master_zone.
    zone2_ent = ent_reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-2", config_entry=entry)
    discovery = ZoneDiscovery(hass, entry, runtime, lambda ctx, cfg: entities[0])
    discovery._configured = {"2": {"zone": "2", "name": "Manual Zone 2"}}
    discovery._prune_superseded_master_zone(("2", None))
    assert ent_reg.async_get(zone2_ent.entity_id) is not None


def test_saved_central_doubled_and_where_grammar_edge_cases() -> None:
    """Bug 5: _SAVED_CENTRAL_DOUBLED catches #0#00/#0##0/#0##00, canonical_central_zone pads
    single-digit #4#1 -> #4#01, and four_zone_central_where validates interface params.
    """
    from custom_components.myhome.climate_discovery import _SAVED_CENTRAL_DOUBLED
    from custom_components.myhome.where_grammar import (
        canonical_central_zone,
        four_zone_central_where,
    )

    for bad in ("#0#0", "#0#00", "#0##0", "#0##00", "#0#01", "#0##1", "#0##0#1"):
        m = _SAVED_CENTRAL_DOUBLED.fullmatch(f"{MAC}-4-{bad}")
        assert m is not None, f"missed {bad}"
    for good in ("#0", "#0#1", "#0#21", "#0#96"):
        assert _SAVED_CENTRAL_DOUBLED.fullmatch(f"{MAC}-4-{good}") is None

    assert canonical_central_zone("0#4#1") == "#0#4#01"
    assert canonical_central_zone("1#4#1") == "#0#1#4#01"
    assert canonical_central_zone("00#4#1") == "#0#4#01"

    bad_iface = MagicMock(where="#0", where_param=["1", "4", "abc"])
    assert four_zone_central_where(bad_iface) is None
    ok_iface = MagicMock(where="#0", where_param=["1", "4", "01"])
    assert four_zone_central_where(ok_iface) == "#0#1"


# ── review 6040005040 regressions ──


async def test_four_zone_central_protection_dim12_preserves_nominal_setpoint() -> None:
    """[N-P0-1] Antifreeze/thermal protection + master Zone N Dim 12 never clobbers #0#N nominal."""
    from tests.test_climate_mode_state_2026_11_08 import _climate

    # 1. Antifreeze (*4*102*#0#1##) followed by master Zone 1 Dim 12 (7.0 °C) + *4*102*1##.
    gw = _gateway(has_central_unit=False)
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    assert central.target_temperature == 20.0
    central.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    central.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    central.handle_event(OWNHeatingEvent("*4*102*1##"))
    assert central._central_operation == "antifreeze"
    assert central._target_temperature == 20.0
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*#4*#0#1*#14*0200*3##"]
    assert central._central_operation is None
    assert central.target_temperature == 20.0

    # 2. Thermal protection (*4*202*#0#1##) followed by master Zone 1 Dim 12 (35.0 °C).
    gw.send.reset_mock()
    central.handle_event(OWNHeatingEvent("*4*210#0250*#0#1##"))
    central.handle_event(OWNHeatingEvent("*4*202*#0#1##"))
    central.handle_event(OWNHeatingEvent("*#4*1*12*0350*3##"))
    assert central._central_operation == "thermal_protection"
    assert central._target_temperature == 25.0
    await central.async_set_hvac_mode(HVACMode.COOL)
    assert _sent(gw) == ["*#4*#0#1*#14*0250*3##"]
    assert central.target_temperature == 25.0

    # 3. Reverse arrival (*#4*1*12*0070*3## before *4*102*#0#1##) + bus exit from protection.
    gw2 = _gateway(has_central_unit=False)
    central2 = _climate(gw2, "#0#1", standalone=None, central=True)
    central2.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    central2.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    central2.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    assert central2._target_temperature == 20.0
    assert central2._nominal_from_dim12 is False
    # Leaving central protection via bus report restores displayed nominal setpoint (20.0, not 7.0).
    central2.handle_event(OWNHeatingEvent("*4*110*#0#1##"))
    assert central2._central_operation is None
    assert central2.target_temperature == 20.0

    # 4. Boot straight into Antifreeze with no known nominal: Dim 12 7.0 °C must not leak into HEAT wake.
    gw3 = _gateway(has_central_unit=False)
    central3 = _climate(gw3, "#0#1", standalone=None, central=True)
    central3.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    central3.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    assert central3._effective_nominal_temperature() is None
    await central3.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw3) == ["*4*3100*#0#1##"]


async def test_four_zone_central_upgrade_prunes_companions_empty_device_and_attaches_0_10v_actuator(
    hass: HomeAssistant,
) -> None:
    """Upgrade moves the probe and actuator outputs to the 4695 and removes the old zone."""
    from homeassistant.components.sensor import SensorDeviceClass
    from homeassistant.helpers import device_registry as dr

    from custom_components.myhome.sensor import async_setup_entry as sensor_setup_entry

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    zone1_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-4-1")}, name="Climate Zone 1"
    )
    cu_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#1")},
        name="Central Unit 01",
    )
    zone1_ent = ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-1", config_entry=entry, device_id=zone1_dev.id
    )
    temp_ent = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MAC}-4-1-temperature",
        config_entry=entry,
        device_id=zone1_dev.id,
        original_device_class=SensorDeviceClass.TEMPERATURE,
    )
    hum_ent = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MAC}-4-1-humidity",
        config_entry=entry,
        device_id=zone1_dev.id,
        original_device_class=SensorDeviceClass.HUMIDITY,
    )
    ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-#0#1", config_entry=entry, device_id=cu_dev.id
    )

    gateway = MagicMock()
    gateway.mac = MAC
    gateway.is_connected = True
    gateway.log_id = "[issue 994]"
    gateway.has_central_unit = False
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gateway)
    runtime.platforms["climate"] = {}
    runtime.platforms["sensor"] = {}

    from custom_components.myhome.sensor import MyHOMEGatewayDiagnosticSensor

    # Run sensor setup FIRST (worst-case concurrent startup order) then climate setup.
    sensors: list = []
    climates: list[MyHOMEClimate] = []
    await sensor_setup_entry(
        hass,
        entry,
        lambda ents: sensors.extend(
            e for e in ents if not isinstance(e, MyHOMEGatewayDiagnosticSensor)
        ),
    )
    await async_setup_entry(hass, entry, climates.extend)
    await hass.async_block_till_done()

    assert [c._where for c in climates] == ["#0#1"]
    assert [s.unique_id for s in sensors] == [temp_ent.unique_id]
    assert sensors[0]._device_id == "#0#1"
    assert ent_reg.async_get(zone1_ent.entity_id) is None
    moved = ent_reg.async_get(temp_ent.entity_id)
    assert moved.unique_id == temp_ent.unique_id and moved.device_id == cu_dev.id
    assert ent_reg.async_get(hum_ent.entity_id) is None
    assert dev_reg.async_get(zone1_dev.id) is None
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1*0*0225##"))
    await hass.async_block_till_done()
    assert sensors[0].native_value == 22.5

    # 0-10V proportional actuator output on master Zone 1 (1#1) attaches to Central Unit 01 (#0#1).
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1#1*20*150##"))
    await hass.async_block_till_done()
    assert len(sensors) == 2
    out_sensor = sensors[1]
    assert isinstance(out_sensor, MyHOMEActuatorOutputSensor)
    assert out_sensor._device_id == "#0#1"
    assert out_sensor._device_name == "Central Unit 01"
    assert out_sensor._model == "Central Unit (4695)"
    assert out_sensor.native_value == 50

    # Live bus-discovered #0#5 (no YAML, no registry entry yet) also routes 5#1 output sensor to #0#5.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*110#0200*#0#5##"))
    await hass.async_block_till_done()
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*5#1*20*140##"))
    await hass.async_block_till_done()
    out5 = [s for s in sensors if isinstance(s, MyHOMEActuatorOutputSensor) and s._zone == "5"]
    assert len(out5) == 1 and out5[0]._device_id == "#0#5" and out5[0].native_value == 40

    # YAML-configured #0#9 (zone: "9", central: true) also routes 9#1 output sensor to #0#9 with YAML name.
    yaml_cfg: dict[str, dict] = {"climate": {}}
    _apply_yaml_platforms(
        {"climate": climate_schema({"cu9": {"zone": "9", "central": True, "name": "Centrale 9"}})},
        yaml_cfg,
    )
    runtime.platforms["climate"].update(yaml_cfg["climate"])
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*9#1*20*160##"))
    await hass.async_block_till_done()
    out9 = [s for s in sensors if isinstance(s, MyHOMEActuatorOutputSensor) and s._zone == "9"]
    assert len(out9) == 1 and out9[0]._device_id == "#0#9" and out9[0]._device_name == "Centrale 9"


async def test_live_reverse_discovery_from_f454_sweep_transfers_master_telemetry_to_four_zone_central(
    hass: HomeAssistant,
) -> None:
    """[N-P1-1] On live reverse discovery (F454 + LN4695 sweep #1002 creates Climate Zone 1 first,
    then #0#1 arrives later), Central Unit 01 inherits live temperature, humidity, knob, and actuators.
    """
    sweep = (
        Path(__file__).parent
        / "fixtures"
        / "traces"
        / "issue_994_f454_sweep_2026-11-22"
        / "myhome_sweep_F454_all_2026-11-22T21-35-56.json"
    )
    _gateway_, found = await _plant(hass, None, sweep)
    assert "1" in found and "#0#1" not in found
    zone1 = found["1"]
    assert zone1.current_temperature == 19.4
    # Also feed humidity & knob onto live Zone 1 before #0#1 arrives.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1*60*48##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1*13*01##"))
    await hass.async_block_till_done()
    assert zone1.current_humidity == 48.0
    assert zone1.extra_state_attributes["knob_pos"] == "+1"

    # Now #0#1 reports dynamically on the bus -> inherits Zone 1's live telemetry cleanly.
    created: list[MyHOMEClimate] = []
    # Re-run via full setup capturing newly added #0#1 entity from runtime/entities list.
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": "00:03:50:44:55:77"}, unique_id="00:03:50:44:55:77")
    entry.add_to_hass(hass)
    gw2 = MagicMock(mac="00:03:50:44:55:77", is_connected=True, log_id="[sweep]", has_central_unit=False)
    gw2.send = AsyncMock()
    gw2.send_status_request = AsyncMock()
    rt2 = attach_runtime(hass, entry, gw2.mac, gw2)
    rt2.platforms["climate"] = {}
    await async_setup_entry(hass, entry, created.extend)
    for raw in (*_received(sweep), "*#4*1*60*48##", "*#4*1*13*01##"):
        async_dispatcher_send(hass, f"myhome_message_{gw2.mac}", OWNEvent.parse(raw))
        await hass.async_block_till_done()
    assert any(e._where == "1" for e in created)
    async_dispatcher_send(hass, f"myhome_message_{gw2.mac}", OWNEvent.parse("*4*110#0160*#0#1##"))
    await hass.async_block_till_done()
    central = next(e for e in created if e._where == "#0#1")
    assert central.current_temperature == 19.4
    assert central.current_humidity == 48.0
    assert central.extra_state_attributes["knob_pos"] == "+1"
    assert central.extra_state_attributes["actuators"] == {"1": "off"}
    assert central.target_temperature == 16.0


async def test_four_zone_central_polls_status_and_master_temp_after_f454_sweep(
    hass: HomeAssistant,
) -> None:
    """[N-P1-2] #0#N polls *#4*#0#N## on startup/update (even if #0 central_status_just_asked is True),
    and polls master Zone N temperature (*#4*N*0##) on gateways dropping *#4*0## when unreported.
    """
    sweep = (
        Path(__file__).parent
        / "fixtures"
        / "traces"
        / "issue_994_f454_sweep_2026-11-22"
        / "myhome_sweep_F454_all_2026-11-22T21-35-56.json"
    )
    gateway, found = await _plant(hass, REPORTERS_FILE, sweep)
    central = found["#0#1"]
    gateway.general_zone_request_refused = True
    gateway.central_status_just_asked = True  # #0 sweep must NOT suppress #0#1's own *#4*#0#1## poll
    assert central._poll_on_add is True
    assert central.current_temperature == 19.4  # already reported by sweep

    # Startup poll (skip_reported=True) with temperature already reported skips redundant *#4*1*0##.
    await central._async_send_zone_polls(skip_reported=True)
    assert [str(c.args[0]) for c in gateway.send_status_request.await_args_list] == ["*#4*#0#1##"]

    # Manual update_entity (skip_reported=False) refreshes both *#4*#0#1## and master *#4*1*0##.
    gateway.send_status_request.reset_mock()
    await central.async_update()
    assert [str(c.args[0]) for c in gateway.send_status_request.await_args_list] == [
        "*#4*#0#1##",
        "*#4*1*0##",
    ]

    # Startup poll without a live temperature report polls both *#4*#0#1## and *#4*1*0##.
    gateway.send_status_request.reset_mock()
    central._attr_native_current_temperature = None
    await central._async_send_zone_polls(skip_reported=True)
    assert [str(c.args[0]) for c in gateway.send_status_request.await_args_list] == [
        "*#4*#0#1##",
        "*#4*1*0##",
    ]


async def test_four_zone_central_sensor_event_validation_and_pre_report_season() -> None:
    """[N-P2-1] & [N-P2-3]: #0#N enforces thermo_zone_sensor_target + 0..100% humidity bounds,
    and accepts pre-report plain *4*1*N## / *4*0*N## until #0#N itself reports.
    """
    from tests.test_climate_mode_state_2026_11_08 import _climate

    gw = _gateway(has_central_unit=False)
    central = _climate(gw, "#0#1", standalone=None, central=True)

    # [N-P2-3] Before any #0#1 report (_central_report_count == 0), *4*1*1## seeds season & mode.
    central.handle_event(OWNHeatingEvent("*4*1*1##"))
    assert central._central_report_count == 0
    assert central._season == "heating"
    assert central.hvac_mode == HVACMode.HEAT

    # [N-P2-1] Valid master Zone 1 temperature & humidity update #0#1; invalid selectors & 255% rejected.
    central.handle_event(OWNHeatingEvent("*#4*1*0*0194##"))
    central.handle_event(OWNHeatingEvent("*#4*1*60*47##"))
    assert central.current_temperature == 19.4
    assert central.current_humidity == 47.0

    for bad_raw in (
        "*#4*001*0*0299##",
        "*#4*1#1*0*0299##",
        "*#4*#1*0*0299##",
        "*#4*1*#0*0299##",
        "*#4*1*60*255##",
    ):
        central.handle_event(OWNHeatingEvent(bad_raw))
    assert central.current_temperature == 19.4
    assert central.current_humidity == 47.0


# ── critical PR #1000 state-machine regressions (F-1, F-2, F-3) ──


async def test_four_zone_central_restart_preserves_protection_program_and_manual_semantics() -> None:
    """F-1: protection/OFF/program Dim 12 never leaks across HA restarts as a manual setpoint,
    while genuine central manual setpoints (*4*110#TTTT*#0#N##) do survive restarts.
    """
    from homeassistant.core import State

    from tests.test_climate_mode_state_2026_11_08 import _climate

    def _saved(entity: MyHOMEClimate) -> State:
        assert entity.hvac_mode is not None
        return State(
            "climate.central_unit_01",
            entity.hvac_mode.value,
            {"temperature": entity.target_temperature, **entity.extra_state_attributes},
        )

    # 1. Antifreeze (7.0 °C) across restart -> HEAT must send 3100, never manual 7.0 °C.
    gw = _gateway(has_central_unit=False)
    live = _climate(gw, "#0#1", standalone=None, central=True)
    live.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    live.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    assert live.target_temperature == 7.0
    assert live.extra_state_attributes["central_operation"] == "antifreeze"
    assert "nominal_temperature" not in live.extra_state_attributes
    saved_af = _saved(live)

    restored_af = _climate(gw, "#0#1", standalone=None, central=True)
    await restored_af.async_restore_last_state(saved_af)
    assert restored_af.target_temperature == 7.0
    assert restored_af._target_temperature is None
    assert restored_af.extra_state_attributes["central_operation"] == "antifreeze"
    restored_af.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    await restored_af.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*4*3100*#0#1##"]
    assert restored_af.target_temperature is None
    assert "central_operation" not in restored_af.extra_state_attributes
    # Subsequent *4*1103*#0#1## without a fresh Dim 12 (plant-cu4695.tsv:46) stays None until fresh Dim 12.
    restored_af.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert restored_af.target_temperature is None
    restored_af.handle_event(OWNHeatingEvent("*#4*1*12*0185*3##"))
    assert restored_af.target_temperature == 18.5
    assert restored_af._nominal_from_dim12 is True

    # 2. Thermal protection (35.0 °C) across restart -> COOL must send 3100, never manual 35.0 °C.
    gw.send.reset_mock()
    live_tp = _climate(gw, "#0#1", standalone=None, central=True)
    live_tp.handle_event(OWNHeatingEvent("*4*202*#0#1##"))
    live_tp.handle_event(OWNHeatingEvent("*#4*1*12*0350*3##"))
    assert "nominal_temperature" not in live_tp.extra_state_attributes
    restored_tp = _climate(gw, "#0#1", standalone=None, central=True)
    await restored_tp.async_restore_last_state(_saved(live_tp))
    assert restored_tp._target_temperature is None
    restored_tp.handle_event(OWNHeatingEvent("*4*202*#0#1##"))
    await restored_tp.async_set_hvac_mode(HVACMode.COOL)
    assert _sent(gw) == ["*4*3100*#0#1##"]
    assert restored_tp.target_temperature is None

    # 3. Weekly Program 3 (14.0 °C) -> OFF across restart -> HEAT must send 3100, never manual 14.0 °C.
    gw.send.reset_mock()
    live_prog = _climate(gw, "#0#1", standalone=None, central=True)
    live_prog.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    live_prog.handle_event(OWNHeatingEvent("*#4*1*12*0140*3##"))
    assert "nominal_temperature" not in live_prog.extra_state_attributes
    saved_running_prog = _saved(live_prog)
    live_prog.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    assert "nominal_temperature" not in live_prog.extra_state_attributes
    restored_off_prog = _climate(gw, "#0#1", standalone=None, central=True)
    await restored_off_prog.async_restore_last_state(_saved(live_prog))
    assert restored_off_prog._target_temperature is None
    restored_off_prog.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    await restored_off_prog.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*4*3100*#0#1##"]

    # 4. Weekly Program 3 saved while running -> restart -> OFF -> HEAT also resumes via 3100.
    gw.send.reset_mock()
    restored_prog = _climate(gw, "#0#1", standalone=None, central=True)
    await restored_prog.async_restore_last_state(saved_running_prog)
    assert restored_prog.target_temperature == 14.0
    assert restored_prog._nominal_from_dim12 is True
    assert "nominal_temperature" not in restored_prog.extra_state_attributes
    restored_prog.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    await restored_prog.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*4*3100*#0#1##"]

    # 5. Control: genuine manual 20.0 °C persists nominal_temperature across running, antifreeze, and OFF restarts.
    live_man = _climate(gw, "#0#1", standalone=None, central=True)
    live_man.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    assert live_man.extra_state_attributes["nominal_temperature"] == 20.0
    saved_man_run = _saved(live_man)

    gw.send.reset_mock()
    restored_man_run = _climate(gw, "#0#1", standalone=None, central=True)
    await restored_man_run.async_restore_last_state(saved_man_run)
    assert restored_man_run.target_temperature == 20.0
    assert restored_man_run.extra_state_attributes["nominal_temperature"] == 20.0
    await restored_man_run.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*#4*#0#1*#14*0200*3##"]

    live_man.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    live_man.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    assert live_man.target_temperature == 7.0
    assert live_man.extra_state_attributes["nominal_temperature"] == 20.0
    saved_man_af = _saved(live_man)

    gw.send.reset_mock()
    restored_man_af = _climate(gw, "#0#1", standalone=None, central=True)
    await restored_man_af.async_restore_last_state(saved_man_af)
    assert restored_man_af.target_temperature == 7.0
    assert restored_man_af.extra_state_attributes["nominal_temperature"] == 20.0
    await restored_man_af.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*#4*#0#1*#14*0200*3##"]
    assert restored_man_af.target_temperature == 20.0

    live_man.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    saved_man_off = _saved(live_man)
    gw.send.reset_mock()
    restored_man_off = _climate(gw, "#0#1", standalone=None, central=True)
    await restored_man_off.async_restore_last_state(saved_man_off)
    assert restored_man_off.extra_state_attributes["nominal_temperature"] == 20.0
    restored_man_off.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    await restored_man_off.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*#4*#0#1*#14*0200*3##"]

    # 6. Pre-restore live bus frames:
    # 6a. Live antifreeze + Dim 12 before restore still recovers saved manual 20.0 nominal.
    gw.send.reset_mock()
    live_before_af = _climate(gw, "#0#1", standalone=None, central=True)
    live_before_af.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    live_before_af.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    await live_before_af.async_restore_last_state(saved_man_af)
    assert live_before_af.target_temperature == 7.0
    assert live_before_af.extra_state_attributes["nominal_temperature"] == 20.0
    await live_before_af.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*#4*#0#1*#14*0200*3##"]

    # 6b. Live weekly program before restore never inherits a stale saved manual nominal.
    gw.send.reset_mock()
    live_before_prog = _climate(gw, "#0#1", standalone=None, central=True)
    live_before_prog.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    await live_before_prog.async_restore_last_state(saved_man_off)
    assert live_before_prog.target_temperature is None
    assert live_before_prog._target_temperature is None
    await live_before_prog.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*4*3100*#0#1##"]

    # 6c. Live active pre-report season before restore discards saved antifreeze 7.0 display.
    live_before_season = _climate(gw, "#0#1", standalone=None, central=True)
    live_before_season.handle_event(OWNHeatingEvent("*4*1*1##"))
    await live_before_season.async_restore_last_state(saved_af)
    assert live_before_season.target_temperature is None


async def test_four_zone_central_leaving_protection_or_off_into_program_ignores_stale_dim12() -> None:
    """F-2: transitioning from antifreeze/OFF/manual into a weekly program without a fresh
    active master-zone Dim 12 clears stale 7/35 °C or old manual setpoints, while preserving
    active-master Dim 12 in both F454 and F461/MHS1/MH200N frame orders.
    """
    from tests.test_climate_mode_state_2026_11_08 import _climate

    # 1. Manual 19.0 -> Antifreeze -> master Dim 12 (7.0 °C) -> Program 3 (*4*1103*#0#1##, no new Dim 12).
    gw = _gateway(has_central_unit=False)
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNHeatingEvent("*4*110#0190*#0#1##"))
    central.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    central.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    assert central.target_temperature == 7.0
    central.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert central.hvac_mode == HVACMode.HEAT
    assert central.extra_state_attributes["program"] == 3
    assert central.target_temperature is None
    assert central._target_temperature is None
    assert "nominal_temperature" not in central.extra_state_attributes
    # Fresh schedule Dim 12 updates display and survives periodic *4*1103*#0#1## poll repeats.
    central.handle_event(OWNHeatingEvent("*#4*1*12*0180*3##"))
    assert central.target_temperature == 18.0
    assert central._nominal_from_dim12 is True
    central.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert central.target_temperature == 18.0

    # 2. Manual 19.0 -> OFF -> master Dim 12 (7.0 °C) + *4*303*1## -> Program 3 (no new Dim 12).
    gw2 = _gateway(has_central_unit=False)
    central2 = _climate(gw2, "#0#1", standalone=None, central=True)
    central2.handle_event(OWNHeatingEvent("*4*110#0190*#0#1##"))
    central2.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    central2.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    central2.handle_event(OWNHeatingEvent("*4*303*1##"))
    central2.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert central2.target_temperature is None
    assert central2._target_temperature is None
    central2.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    await central2.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw2) == ["*4*3100*#0#1##"]

    # 3. F461/MHS1/MH200N wake order (Dim 12 immediately before *4*1*1##, ahead of *4*1103*#0#1##).
    central2.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    central2.handle_event(OWNHeatingEvent("*#4*1*12*0140*3##"))
    central2.handle_event(OWNHeatingEvent("*4*1*1##"))
    central2.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert central2.target_temperature == 14.0
    assert central2._nominal_from_dim12 is True

    # 4a. Direct Manual 20.0 -> Program 3 without fresh Dim 12 clears old manual 20.0.
    gw3 = _gateway(has_central_unit=False)
    central3 = _climate(gw3, "#0#1", standalone=None, central=True)
    central3.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    central3.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert central3.target_temperature is None
    assert central3._target_temperature is None
    central3.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    await central3.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw3) == ["*4*3100*#0#1##"]

    # 4b. Direct Manual 20.0 -> *4*1*1## + *#4*1*12*0140*3## -> *4*1103*#0#1## adopts fresh 14.0.
    central3.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    central3.handle_event(OWNHeatingEvent("*4*1*1##"))
    central3.handle_event(OWNHeatingEvent("*#4*1*12*0140*3##"))
    assert central3.target_temperature == 20.0  # manual stays untouched until #0#1 confirms Program 3
    central3.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert central3.target_temperature == 14.0
    assert central3._nominal_from_dim12 is True
    assert "nominal_temperature" not in central3.extra_state_attributes

    # 5. Optimistic AUTO wake from Antifreeze clears stale 7.0 °C display.
    gw4 = _gateway(has_central_unit=False)
    central4 = _climate(gw4, "#0#1", standalone=None, central=True)
    central4.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    central4.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    assert central4.target_temperature == 7.0
    await central4.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gw4) == ["*4*3100*#0#1##"]
    assert central4.target_temperature is None


async def test_four_zone_central_master_dim12_and_dim14_do_not_corrupt_manual_or_program_state() -> None:
    """F-3: master-zone Dim 12 / Dim 14 reports (*#4*1##, plant-cu4695.tsv:23) never turn a
    weekly program or antifreeze into a manual setpoint, and never flip manual mode into program.
    """
    from tests.test_climate_mode_state_2026_11_08 import _climate

    # 1. Weekly Program 3 + *#4*1## Dim 12 & Dim 14 -> OFF -> HEAT stays 3100 (never manual 18.0).
    gw = _gateway(has_central_unit=False)
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    central.handle_event(OWNHeatingEvent("*#4*1*12*0180*3##"))
    central.handle_event(OWNHeatingEvent("*#4*1*14*0180*3##"))
    assert central.target_temperature == 18.0
    assert central._nominal_from_dim12 is True
    assert "nominal_temperature" not in central.extra_state_attributes
    central.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*4*3100*#0#1##"]

    # 2. Antifreeze + master Dim 14 (*#4*1*14*0070*3##) never plants 7.0 °C manual nominal.
    gw2 = _gateway(has_central_unit=False)
    central2 = _climate(gw2, "#0#1", standalone=None, central=True)
    central2.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    central2.handle_event(OWNHeatingEvent("*#4*1*14*0070*3##"))
    assert central2._target_temperature is None
    await central2.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw2) == ["*4*3100*#0#1##"]

    # 2b. Manual 20.0 -> Antifreeze + master Dim 14 (7.0 °C) preserves genuine manual 20.0.
    gw2.send.reset_mock()
    central2.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    central2.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    central2.handle_event(OWNHeatingEvent("*#4*1*14*0070*3##"))
    assert central2._target_temperature == 20.0
    await central2.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw2) == ["*#4*#0#1*#14*0200*3##"]

    # 3. Manual 20.0 + master knob +2 & delayed Dim 12 (22.0 °C) -> OFF -> HEAT keeps manual 20.0.
    gw3 = _gateway(has_central_unit=False)
    central3 = _climate(gw3, "#0#1", standalone=None, central=True)
    central3.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    central3.handle_event(OWNHeatingEvent("*#4*1*13*02##"))
    central3.handle_event(OWNHeatingEvent("*#4*1*12*0220*3##"))
    assert central3.target_temperature == 20.0
    assert central3._target_temperature == 20.0
    assert central3._nominal_from_dim12 is False
    assert central3.extra_state_attributes["nominal_temperature"] == 20.0
    central3.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    await central3.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw3) == ["*#4*#0#1*#14*0200*3##"]

    # 4. Reverse-arrival Program 3 -> Dim 12 (7.0 °C) -> OFF preserves _nominal_from_dim12=True.
    gw4 = _gateway(has_central_unit=False)
    central4 = _climate(gw4, "#0#1", standalone=None, central=True)
    central4.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    central4.handle_event(OWNHeatingEvent("*#4*1*12*0140*3##"))
    central4.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    central4.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    assert central4._nominal_from_dim12 is True
    assert "nominal_temperature" not in central4.extra_state_attributes
    await central4.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw4) == ["*4*3100*#0#1##"]


# ── medium PR #1000 fixes (M-01, M-02, M-03) ──


@pytest.mark.parametrize("central_first", [True, False], ids=["centrale-first", "zona1-first"])
async def test_yaml_four_zone_central_and_explicit_master_zone_are_order_independent(
    hass: HomeAssistant, central_first: bool
) -> None:
    """M-01: explicit YAML ``centrale (#0#1)`` + ``zona1 (zone: '1', standalone omitted)``
    creates both entities regardless of YAML key order, keeps ``#0#1`` non-unified, and keeps
    ``zona1``'s #981 companion sensors and 1#A actuators attached to ``zona1``.
    """
    from custom_components.myhome.sensor import (
        MyHOMEClimateTemperatureSensor,
    )
    from custom_components.myhome.sensor import (
        async_setup_entry as sensor_setup_entry,
    )

    centrale_cfg = {"zone": "#0#1", "name": "Centrale", "central": True}
    zona1_cfg = {"zone": "1", "name": "Zona 1"}
    yaml_cfg = (
        {"centrale": centrale_cfg, "zona1": zona1_cfg}
        if central_first
        else {"zona1": zona1_cfg, "centrale": centrale_cfg}
    )

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    gateway = MagicMock(mac=MAC, is_connected=True, log_id="[m01]", has_central_unit=False)
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gateway)
    configured: dict[str, dict] = {"climate": {}}
    _apply_yaml_platforms({"climate": climate_schema(yaml_cfg)}, configured)
    runtime.platforms["climate"] = configured["climate"]
    runtime.platforms["sensor"] = {}

    climates: list[MyHOMEClimate] = []
    sensors: list = []
    await async_setup_entry(hass, entry, climates.extend)
    await sensor_setup_entry(hass, entry, sensors.extend)
    await hass.async_block_till_done()

    by_where = {c._where: c for c in climates}
    assert set(by_where) == {"#0#1", "1"}
    assert by_where["#0#1"]._central is True
    assert by_where["#0#1"]._unified_master is False
    assert by_where["1"]._central is False
    assert by_where["1"]._device_name == "Zona 1"

    # #981 companion temperature sensor stays on Zona 1 (never suppressed/hijacked by #0#1).
    temp_sensors = [s for s in sensors if isinstance(s, MyHOMEClimateTemperatureSensor)]
    assert len(temp_sensors) == 1
    assert temp_sensors[0]._device_id == "1"
    assert temp_sensors[0]._device_name == "Zona 1"

    # 1#1 proportional 0-10V actuator attaches to Zona 1 (not Central Unit 01).
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1#1*20*150##"))
    await hass.async_block_till_done()
    out_sensors = [s for s in sensors if isinstance(s, MyHOMEActuatorOutputSensor)]
    assert len(out_sensors) == 1
    assert out_sensors[0]._device_id == "1"
    assert out_sensors[0]._device_name == "Zona 1"


async def test_yaml_padded_four_zone_central_without_central_flag_canonicalizes_and_clears_faults(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """M-02: YAML ``zone: '#0#01'`` with ``central`` omitted canonicalizes to ``#0#1``,
    avoids duplicate bus entities, writes canonical ``#0#1`` frames, and matches device_health.
    """
    from custom_components.myhome.device_health import DeviceHealth, FaultKind

    prog_trace = tmp_path / "prog.json"
    prog_trace.write_text(
        json.dumps({"frames": [{"direction": "rx", "raw": "*4*1103*#0#1##"}]}),
        encoding="utf-8",
    )
    yaml_cfg = {"c1": {"zone": "#0#01", "name": "C1"}}
    gateway, found = await _plant(hass, yaml_cfg, prog_trace)

    assert set(found) == {"#0#1"}
    central = found["#0#1"]
    assert central._central is True
    assert central._where == "#0#1"
    assert central._health_address == (4, "#0#1")

    await central.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gateway) == ["*4*3100*#0#1##"]

    # DeviceHealth files battery fault under canonical (4, "#0#1"), matching _health_address.
    gateway.hass = hass
    gateway.config_entry = None
    tracker = DeviceHealth(gateway)
    tracker.observe(OWNEvent.parse("*4*31*#0#1##"))
    assert (4, "#0#1", FaultKind.CENTRAL_BATTERY_FAULT) in tracker._active
    gateway.device_health = tracker
    central._clear_fault(FaultKind.CENTRAL_BATTERY_FAULT)
    assert (4, "#0#1", FaultKind.CENTRAL_BATTERY_FAULT) not in tracker._active


async def test_rapid_reverse_discovery_prunes_inflight_master_zone_rehomes_output_sensor_and_clears_tracking(
    hass: HomeAssistant,
) -> None:
    """M-03: pre-ER-commit reverse discovery silences & removes in-flight Climate Zone 1 cleanly
    (no zombie HA state, no orphan registry/device entry), re-homes any pre-existing 1#1 0-10V
    output sensor onto Central Unit 01, and clears sensor.py tracking sets on companion removal.
    """
    import logging
    from datetime import timedelta

    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.entity_platform import EntityPlatform

    from custom_components.myhome import climate as climate_mod
    from custom_components.myhome.sensor import (
        MyHOMEClimateHumiditySensor,
        MyHOMEClimateTemperatureSensor,
    )
    from custom_components.myhome.sensor import (
        async_setup_entry as sensor_setup_entry,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    # Pre-existing 1#1 proportional 0-10V output sensor on Climate Zone 1's device before #0#1 arrives.
    zone1_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-1")},
        name="Climate Zone 1",
    )
    out_ent = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MAC}-4-1#1-output-level",
        config_entry=entry,
        device_id=zone1_dev.id,
    )

    gateway = MagicMock(
        mac=MAC,
        is_connected=True,
        log_id="[m03]",
        has_central_unit=False,
        device_registry_id=None,
    )
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gateway)
    runtime.platforms["climate"] = {}
    runtime.platforms["sensor"] = {}

    # Use a real HA EntityPlatform for climate so add_to_platform_finish + async_added_to_hass run for real.
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="climate",
        platform_name=DOMAIN,
        platform=climate_mod,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entry

    scheduled: list[MyHOMEClimate] = []

    def _defer_add(new_entities, update_before_add: bool = False) -> None:
        scheduled.extend(new_entities)

    await async_setup_entry(hass, entry, _defer_add)

    # Same-burst pre-ER-commit race: Zone 1 confirms (2 distinct frames -> queued in _defer_add,
    # NOT committed to er yet), then #0#1 arrives immediately in the same burst!
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1*0*0205##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1*12*0190*3##"))
    assert len(scheduled) == 1 and scheduled[0]._where == "1"
    zone1_inflight = scheduled[0]
    assert ent_reg.async_get_entity_id("climate", DOMAIN, f"{MAC}-4-1") is None

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*1103*#0#1##"))
    assert len(scheduled) == 2 and scheduled[1]._where == "#0#1"
    assert zone1_inflight._superseded_by_central is True
    assert scheduled[1].current_temperature == 20.5  # live telemetry transferred before commit

    # Superseded in-flight entity ignores further bus events immediately.
    zone1_inflight.handle_event(OWNHeatingEvent("*#4*1*0*0299##"))
    assert zone1_inflight.current_temperature == 20.5

    # Pre-existing 1#1 output sensor was re-homed onto Central Unit 01 and empty Zone 1 device removed!
    rehomed_out = ent_reg.async_get(out_ent.entity_id)
    assert rehomed_out is not None and rehomed_out.device_id is not None
    cu_dev = dev_reg.async_get(rehomed_out.device_id)
    assert cu_dev is not None and (DOMAIN, f"{MAC}-4-#0#1") in cu_dev.identifiers
    assert dev_reg.async_get(zone1_dev.id) is None

    # Now HA finishes adding both queued entities through real EntityPlatform!
    await platform.async_add_entities(scheduled)
    await hass.async_block_till_done()

    # In-flight Climate Zone 1 pruned cleanly: no registry entry, no platform entry, no zombie HA state!
    assert ent_reg.async_get_entity_id("climate", DOMAIN, f"{MAC}-4-1") is None
    assert zone1_inflight.entity_id not in platform.entities
    assert hass.states.get(zone1_inflight.entity_id) is None
    assert scheduled[1].entity_id is not None
    assert list(platform.entities) == [scheduled[1].entity_id]
    assert [s.entity_id for s in hass.states.async_all("climate")] == [scheduled[1].entity_id]

    # Verify sensor.py removes pruned climate companions from known_climate_temp / known_climate_humidity.
    from custom_components.myhome import sensor as sensor_mod

    sensor_platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=sensor_mod,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    sensor_platform.config_entry = entry

    sensors: list = []

    def _add_sensors(new_entities, update_before_add: bool = False) -> None:
        sensors.extend(new_entities)
        hass.async_create_task(sensor_platform.async_add_entities(new_entities))

    await sensor_setup_entry(hass, entry, _add_sensors)
    async_dispatcher_send(
        hass,
        f"myhome_new_climate_zone_{MAC}",
        {
            "zone": "3",
            "interface": None,
            "device_id": "3",
            "name": "Climate Zone 3",
            "manufacturer": "BTicino",
            "model": "Heating Zone",
            "humidity": True,
            "temperature": 21.0,
            "current_humidity": 50.0,
        },
    )
    await hass.async_block_till_done()
    temp3 = [s for s in sensors if isinstance(s, MyHOMEClimateTemperatureSensor) and s._zone == "3"]
    hum3 = [s for s in sensors if isinstance(s, MyHOMEClimateHumiditySensor) and s._zone == "3"]
    assert len(temp3) == 1 and len(hum3) == 1
    # Removing the companions clears tracking sets so re-announcing zone 3 recreates them cleanly.
    await temp3[0].async_remove(force_remove=True)
    await hum3[0].async_remove(force_remove=True)
    sensors.clear()
    async_dispatcher_send(
        hass,
        f"myhome_new_climate_zone_{MAC}",
        {
            "zone": "3",
            "interface": None,
            "device_id": "3",
            "name": "Climate Zone 3",
            "manufacturer": "BTicino",
            "model": "Heating Zone",
            "humidity": True,
            "temperature": 21.5,
            "current_humidity": 52.0,
        },
    )
    await hass.async_block_till_done()
    assert any(isinstance(s, MyHOMEClimateTemperatureSensor) and s._zone == "3" for s in sensors)
    assert any(isinstance(s, MyHOMEClimateHumiditySensor) and s._zone == "3" for s in sensors)


async def test_four_zone_controlled_zone_frames_do_not_poison_has_central_unit(
    hass: HomeAssistant,
) -> None:
    """H-1: 4695 controlled-zone reports (#Z#C, e.g. *4*110*#3#1## / *#4*#3#1*14*0180*1## /
    *4*110*#3#1#4#01##) never set gateway.has_central_unit, never trigger *#4*#0##, and never
    flip subordinate zones from direct writes to 99-zone #Z writes (plant-cu4695.tsv:27,35-36).
    """
    from custom_components.myhome.gateway_events import note_central_unit_report
    from custom_components.myhome.sensor import MyHOMEActuatorOutputSensor
    from custom_components.myhome.where_grammar import (
        central_report_zone,
        is_four_zone_controlled_zone_where,
    )

    for raw in ("*4*110*#3#1##", "*#4*#3#1*14*0180*1##", "*4*110*#3#1#4#01##"):
        ev = OWNEvent.parse(raw)
        assert is_four_zone_controlled_zone_where(ev) is True
        assert central_report_zone(ev) is None
    for raw in ("*4*110*#3##", "*4*110*#3#4#01##", "*4*110*#0#1##", "*4*1*3##", "*4*110*#0##"):
        ev = OWNEvent.parse(raw)
        assert is_four_zone_controlled_zone_where(ev) is False
    assert central_report_zone(OWNEvent.parse("*4*110*#3##")) == "3"

    gw = _gateway(has_central_unit=False)
    gw.request_central_status = MagicMock()
    assert note_central_unit_report(gw, OWNEvent.parse("*4*110*#3#1##")) == (False, False)
    assert note_central_unit_report(gw, OWNEvent.parse("*#4*#3#1*14*0180*1##")) == (False, False)
    assert gw.has_central_unit is False

    # Actuator output sensor also ignores #Z#C for has_central_unit detection.
    out_sensor = MyHOMEActuatorOutputSensor(
        hass=hass,
        name="Zone 3",
        device_id="3",
        where="3#1",
        zone="3",
        actuator="1",
        interface=None,
        standalone=None,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=gw,
    )
    out_sensor.handle_event(OWNHeatingEvent("*4*110*#3#1##"))
    assert gw.has_central_unit is False

    # Live subordinate Zone 3 keeps direct writes after #3#1 reports arrive on the bus.
    from tests.test_climate_mode_state_2026_11_08 import _climate

    z3 = _climate(gw, "3", standalone=None, central=False)
    z3.handle_event(OWNHeatingEvent("*#4*3*0*0195##"))
    z3.handle_event(OWNHeatingEvent("*4*110*#3#1##"))
    z3.handle_event(OWNHeatingEvent("*#4*#3#1*14*0180*1##"))
    assert gw.has_central_unit is False
    assert z3._central_zone_seen is False
    gw.request_central_status.assert_not_called()
    await z3.async_set_temperature(temperature=20.0)
    assert [str(c.args[0]) for c in gw.send.await_args_list] == ["*#4*3*#14*0200*3##"]


async def test_four_zone_central_ignores_dim7_zone_state_fan_speed_and_post_restart_plain_frames(
    hass: HomeAssistant,
) -> None:
    """H-2, M-1, M-4, L-1: #0#N ignores Dim 7 zone_state (MHS1), Dim 11 fan_speed, and
    post-restart plain Zone N mode/season frames before *#4*#0#N## arrives; Manual -> Antifreeze
    applies a fresh stashed Dim 12 protection setpoint (7.0 C) while preserving nominal.
    """
    from homeassistant.core import State

    from tests.test_climate_mode_state_2026_11_08 import _climate

    gw = _gateway(has_central_unit=False)
    cu = _climate(gw, "#0#1", standalone=None, central=True)

    # Restore weekly program 3 after restart (_central_report_count == 0, hvac_mode == HEAT).
    await cu.async_restore_last_state(
        State(
            "climate.central_unit_01",
            "heat",
            {
                "temperature": 14.0,
                "program": 3,
                "season": "heating",
                "current_temperature": 19.5,
            },
        )
    )
    assert cu._central_report_count == 0
    assert cu.hvac_mode == HVACMode.HEAT
    assert cu._program == 3

    # M-1: Plain Zone 1 mode/season frames arriving before *#4*#0#1## must NOT overwrite restored state.
    cu.handle_event(OWNHeatingEvent("*4*303*1##"))
    cu.handle_event(OWNHeatingEvent("*4*102*1##"))
    cu.handle_event(OWNHeatingEvent("*4*0*1##"))
    assert cu.hvac_mode == HVACMode.HEAT
    assert cu._program == 3
    assert cu._central_operation is None

    # H-2 & L-1: MHS1 Dim 7 zone_state and Dim 11 fan_speed are ignored on central units.
    cu.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    cu.handle_event(OWNHeatingEvent("*#4*1*12*0140*3##"))
    cu.handle_event(OWNHeatingEvent("*#4*1*7*1*1*0200##"))
    cu.handle_event(OWNHeatingEvent("*#4*1*7*1*2##"))
    cu.handle_event(OWNHeatingEvent("*#4*1*11*2##"))
    assert cu.hvac_mode == HVACMode.HEAT
    assert cu._program == 3
    assert cu.target_temperature == 14.0
    assert cu._nominal_from_dim12 is True
    assert cu.fan_mode is None

    # M-4: Manual 18.0 -> Antifreeze when *#4*1*12*0070*3## arrives right before *4*102*#0#1##.
    cu.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    assert cu.target_temperature == 18.0
    assert cu._has_four_zone_manual_nominal() is True
    cu.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
    cu.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    assert cu.extra_state_attributes["central_operation"] == "antifreeze"
    assert cu.target_temperature == 7.0
    assert cu.extra_state_attributes["nominal_temperature"] == 18.0


async def test_four_zone_central_base_zone_21_naming_and_actuator_watch_and_delegation(
    hass: HomeAssistant,
) -> None:
    """H-3 & M-2: #0#21 builds as 'Central Unit 21' (not 'Central Unit 021'), unified #0#N
    registers watch_zone_actuators for master zone N, and MyHOMEGatewayHandler.general_zone_request_refused
    delegates to _who4_target().
    """
    from custom_components.myhome.gateway import MyHOMEGatewayHandler

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    unsub = MagicMock()
    gw = MagicMock(
        mac=MAC,
        is_connected=True,
        log_id="[h3]",
        has_central_unit=False,
        device_registry_id=None,
    )
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    gw.watch_zone_actuators = MagicMock(return_value=unsub)
    runtime = attach_runtime(hass, entry, MAC, gw)
    runtime.platforms["climate"] = {}
    added: list[MyHOMEClimate] = []
    await async_setup_entry(hass, entry, added.extend)

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*1103*#0#21##"))
    await hass.async_block_till_done()
    assert len(added) == 1
    cu21 = added[0]
    from custom_components.myhome.typing_compat import device_info_to_dict

    assert cu21._where == "#0#21"
    assert cu21._device_name == "Central Unit 21"
    assert device_info_to_dict(cu21.device_info)["name"] == "Central Unit 21"

    cu21.hass = hass
    cu21.entity_id = "climate.central_unit_21"
    await cu21.async_added_to_hass()
    gw.watch_zone_actuators.assert_called_once_with("21")
    # Non-20 dimensions remain blocked on central units; dimension 20 routes to master zone 21.
    gw.request_zone_dimension = MagicMock()
    assert cu21._request_zone_dimension(19) is False
    assert cu21._request_zone_dimension(20) is True
    gw.request_zone_dimension.assert_called_once_with("21", 20)

    # M-2: general_zone_request_refused delegates to _who4_target() when WHO 4 is delegated.
    primary = MyHOMEGatewayHandler.__new__(MyHOMEGatewayHandler)
    secondary = MagicMock(general_zone_request_refused=True)
    primary._who4_target = MagicMock(return_value=secondary)  # type: ignore[method-assign]
    assert primary.general_zone_request_refused is True


async def test_four_zone_central_season_write_guards_unknown_season_disabled_remote_and_timeout(
    hass: HomeAssistant,
) -> None:
    """M-3: _write_four_zone_central_season does not optimistically flip mode when season is
    unknown or remote_control is disabled; _write_central_setpoint cancels timed-out futures and
    returns False without optimistic state mutation.
    """
    import asyncio

    from tests.test_climate_mode_state_2026_11_08 import _climate

    # 1. Unknown season: sends *4*3100*#0#1##, does NOT optimistically display COOL.
    gw = _gateway(has_central_unit=False)
    cu = _climate(gw, "#0#1", standalone=None, central=True)
    assert cu._season is None and cu.hvac_mode is None
    await cu.async_set_hvac_mode(HVACMode.COOL)
    assert [str(c.args[0]) for c in gw.send.await_args_list] == ["*4*3100*#0#1##"]
    assert cu.hvac_mode is None

    # 2. Remote control disabled (*4*20*#0#1##): sends command, does NOT optimistically flip to HEAT.
    gw2 = _gateway(has_central_unit=False)
    cu2 = _climate(gw2, "#0#1", standalone=None, central=True)
    cu2.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    cu2.handle_event(OWNHeatingEvent("*4*20*#0#1##"))
    cu2.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    assert cu2.hvac_mode == HVACMode.OFF
    assert cu2.extra_state_attributes["remote_control"] == "disabled"
    await cu2.async_set_hvac_mode(HVACMode.HEAT)
    assert [str(c.args[0]) for c in gw2.send.await_args_list] == ["*#4*#0#1*#14*0180*3##"]
    assert cu2.hvac_mode == HVACMode.OFF

    # 3. Timed-out Future in _write_central_setpoint is cancelled cleanly and suppresses optimistic flip.
    gw3 = _gateway(has_central_unit=False)
    cu3 = _climate(gw3, "#0#1", standalone=None, central=True)
    cu3.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    cu3.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    pending_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    gw3.send = AsyncMock(return_value=pending_fut)
    from unittest.mock import patch

    with patch("custom_components.myhome.climate.SETPOINT_DELIVERY_TIMEOUT", 0.01):
        await cu3.async_set_hvac_mode(HVACMode.HEAT)
    assert pending_fut.cancelled() is True
    assert cu3.hvac_mode == HVACMode.OFF

    # 4. Non-NACK cancelled Future returns False without raising.
    cancelled_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    cancelled_fut.cancel()
    gw3.send = AsyncMock(return_value=cancelled_fut)
    assert await cu3._write_central_setpoint(19.0) is False


async def test_reverse_discovery_telemetry_transfer_restore_rehome_and_inline_routing_validation(
    hass: HomeAssistant,
) -> None:
    """M-5, M-6, L-3, L-4:
    - Reverse discovery (Zone 1 active schedule + idle actuator -> #0#1) carries live target & idle hvac_action.
    - Startup restore() duplicate() pruning re-homes 1#1-output-level from Zone 1 onto #0#1 and removes empty device.
    - validate.py + legacy_yaml.py avoid doubling #4#01 when zone carries inline #4#01 alongside interface: 01,
      and canonicalise_imported_platforms normalizes #0#01 even when central: false.
    - correct_saved_central_address zero-pads 1-digit interface suffixes (#4#1 -> #4#01).
    - sensor.py _has_climate_zone_entity recognises unified #0#1 when a thermo switch sits on 1#2.
    """
    from homeassistant.helpers import device_registry as dr

    from custom_components.myhome.legacy_yaml import canonicalise_imported_platforms
    from custom_components.myhome.sensor import (
        MyHOMEActuatorOutputSensor,
    )
    from custom_components.myhome.sensor import (
        async_setup_entry as sensor_setup_entry,
    )
    from custom_components.myhome.validate import climate_schema

    # M-6: inline #4#01 + interface: "01" must not double #4#01#4#01.
    res = climate_schema({"cu1": {"zone": "#0#1#4#01", "interface": "01", "name": "CU1"}})
    assert "#0#1#4#01" in res
    assert "#0#1#4#01#4#01" not in res
    assert "01#4#01" not in res
    assert res["cu1"]["central"] is True
    assert res["cu1"]["zone"] == "#0#1"
    assert res["1#4#01"] is res["cu1"]

    # M-6: canonicalise_imported_platforms canonicalizes #0#01 even when central: False.
    canon, rewritten = canonicalise_imported_platforms(
        {"climate": {"#0#01": {"who": "4", "zone": "#0#01", "central": False}}}
    )
    assert "#0#1" in canon["climate"]
    assert canon["climate"]["#0#1"]["zone"] == "#0#1"
    assert canon["climate"]["#0#1"]["central"] is True
    assert rewritten == ["climate: #0#01 -> #0#1"]

    # M-5 (reverse discovery idle hvac_action + active schedule setpoint) & L-4 (#4#1 -> #4#01).
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    # L-4: saved #0#01#4#1 unique_id is normalized to #0#1#4#01.
    ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-#0#01#4#1", config_entry=entry
    )
    # M-5 restore() duplicate() pruning: pre-existing Zone 1 climate + 1#1-output-level + #0#1 climate.
    z1_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-01")},
        name="Climate Zone 01",
    )
    z1_ent = ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-01", config_entry=entry, device_id=z1_dev.id
    )
    out_ent = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{MAC}-4-1#1-output-level", config_entry=entry, device_id=z1_dev.id
    )
    ent_reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-#0#1", config_entry=entry)

    gw = MagicMock(
        mac=MAC, is_connected=True, log_id="[m5]", has_central_unit=False, device_registry_id=None
    )
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gw)
    runtime.platforms["climate"] = {}
    runtime.platforms["sensor"] = {}
    added: list[MyHOMEClimate] = []
    await async_setup_entry(hass, entry, added.extend)
    await hass.async_block_till_done()

    # L-4 verified: #0#01#4#1 migrated to #0#1#4#01.
    assert ent_reg.async_get_entity_id("climate", DOMAIN, f"{MAC}-4-#0#1#4#01") is not None
    # M-5 restore() verified: Zone 01 pruned, 1#1-output-level re-homed to #0#1, empty Zone 01 device removed.
    assert ent_reg.async_get(z1_ent.entity_id) is None
    rehomed = ent_reg.async_get(out_ent.entity_id)
    assert rehomed is not None and rehomed.device_id is not None
    cu_dev = dev_reg.async_get(rehomed.device_id)
    assert cu_dev is not None and (DOMAIN, f"{MAC}-4-#0#1") in cu_dev.identifiers
    assert dev_reg.async_get(z1_dev.id) is None

    # L-3: sensor.py _has_climate_zone_entity recognises unified #0#1 beside a thermo switch on 1#2.
    entry2 = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": "00:03:50:aa:bb:cc"},
        unique_id="00:03:50:aa:bb:cc",
    )
    entry2.add_to_hass(hass)
    ent_reg.async_get_or_create("climate", DOMAIN, "00:03:50:aa:bb:cc-4-#0#1", config_entry=entry2)
    gw2 = MagicMock(
        mac="00:03:50:aa:bb:cc",
        is_connected=True,
        log_id="[l3]",
        has_central_unit=False,
        device_registry_id=None,
    )
    gw2.send = AsyncMock()
    gw2.send_status_request = AsyncMock()
    rt2 = attach_runtime(hass, entry2, "00:03:50:aa:bb:cc", gw2)
    rt2.platforms["climate"] = {}
    rt2.platforms["sensor"] = {}
    rt2.platforms["switch"] = {"1#2": {"who": "4", "where": "1#2", "name": "Towel"}}
    sensors2: list = []
    await sensor_setup_entry(hass, entry2, sensors2.extend)
    async_dispatcher_send(
        hass, "myhome_message_00:03:50:aa:bb:cc", OWNEvent.parse("*#4*1#1*20*150##")
    )
    await hass.async_block_till_done()
    assert any(
        isinstance(s, MyHOMEActuatorOutputSensor) and s._zone == "1" and s._actuator == "1"
        for s in sensors2
    )

    # M-5 live reverse discovery: Zone 5 active Dim 12 + idle actuator transfers onto #0#5.
    entry3 = MockConfigEntry(
        domain=DOMAIN, data={"mac": "00:03:50:dd:ee:ff"}, unique_id="00:03:50:dd:ee:ff"
    )
    entry3.add_to_hass(hass)
    gw3 = MagicMock(
        mac="00:03:50:dd:ee:ff",
        is_connected=True,
        log_id="[m5b]",
        has_central_unit=False,
        device_registry_id=None,
    )
    gw3.send = AsyncMock()
    gw3.send_status_request = AsyncMock()
    rt3 = attach_runtime(hass, entry3, "00:03:50:dd:ee:ff", gw3)
    rt3.platforms["climate"] = {}
    added3: list[MyHOMEClimate] = []
    await async_setup_entry(hass, entry3, added3.extend)
    for frame in ("*#4*5*0*0194##", "*#4*5*12*0140*3##", "*4*1*5##", "*#4*5#1*20*0##"):
        async_dispatcher_send(hass, "myhome_message_00:03:50:dd:ee:ff", OWNEvent.parse(frame))
    await hass.async_block_till_done()
    async_dispatcher_send(hass, "myhome_message_00:03:50:dd:ee:ff", OWNEvent.parse("*4*1103*#0#5##"))
    await hass.async_block_till_done()
    cu5 = next(e for e in added3 if e._where == "#0#5")
    assert cu5.target_temperature == 14.0
    assert cu5.hvac_action == HVACAction.IDLE
    assert cu5.extra_state_attributes["actuators"] == {"1": "off"}


async def test_live_actuator_output_rehome_and_dual_central_isolation(
    hass: HomeAssistant,
) -> None:
    """Bugs #2 and #3: live/in-flight actuator output re-homing and dual-central (#0 + #0#1) isolation."""
    import logging
    from datetime import timedelta

    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.entity_platform import EntityPlatform

    from custom_components.myhome import climate as climate_mod
    from custom_components.myhome import sensor as sensor_mod
    from custom_components.myhome.const import central_mode_signal
    from custom_components.myhome.sensor import (
        async_setup_entry as sensor_setup_entry,
    )
    from custom_components.myhome.typing_compat import device_info_to_dict

    mac = "00:03:50:77:88:99"
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": mac}, unique_id=mac)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    gw_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"gateway-{mac}")},
        name="Gateway",
    )
    gw = MagicMock(
        mac=mac,
        is_connected=True,
        log_id="[rehome]",
        has_central_unit=True,
        device_registry_id=gw_dev.id,
    )
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, mac, gw)
    runtime.platforms["climate"] = {}
    runtime.platforms["sensor"] = {}

    climate_platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="climate",
        platform_name=DOMAIN,
        platform=climate_mod,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    climate_platform.config_entry = entry
    sensor_platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=sensor_mod,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    sensor_platform.config_entry = entry

    def _add_climates(new_entities, update_before_add: bool = False) -> None:
        hass.async_create_task(
            climate_platform.async_add_entities(list(new_entities), update_before_add),
            eager_start=False,
        )

    def _add_sensors(new_entities, update_before_add: bool = False) -> None:
        hass.async_create_task(
            sensor_platform.async_add_entities(list(new_entities), update_before_add),
            eager_start=False,
        )

    await async_setup_entry(hass, entry, _add_climates)
    await sensor_setup_entry(hass, entry, _add_sensors)
    await hass.async_block_till_done()

    def _dev_by_ident(ident: str):
        return next(
            (
                d
                for d in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
                if (DOMAIN, ident) in d.identifiers
            ),
            None,
        )

    # 1. Committed 1#1-output-level arrives BEFORE #0#1 on a dual-central plant (#0 + #0#1).
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*#4*1#1*20*160##"))
    await hass.async_block_till_done()
    out1 = runtime.entities["sensor"]["4-1#1-output-level"]
    assert isinstance(out1, MyHOMEActuatorOutputSensor)
    assert out1.native_value == 60
    assert out1._central_mode_unsub is not None
    assert _dev_by_ident(f"{mac}-4-1") is not None

    # Now #0#1 arrives: live sensor re-homes to #0#1, detaches from #0's central_mode_signal,
    # updates device_info (including via_device_id), and removes empty Zone 1 device.
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*4*110#0180*#0#1##"))
    await hass.async_block_till_done()
    assert _dev_by_ident(f"{mac}-4-1") is None
    cu_dev = _dev_by_ident(f"{mac}-4-#0#1")
    assert cu_dev is not None
    out1_entry = ent_reg.async_get(out1.entity_id)
    assert out1_entry is not None and out1_entry.device_id == cu_dev.id
    out1_info = device_info_to_dict(out1.device_info)
    assert out1_info["identifiers"] == {(DOMAIN, f"{mac}-4-#0#1")}
    assert out1_info["via_device_id"] == gw_dev.id
    assert out1._central_mode_unsub is None
    assert out1._four_zone_central_where == "#0#1"

    # Bug #3: 99-zone #0 OFF signal and *4*303*#1## must NOT zero #0#1's master actuator.
    async_dispatcher_send(hass, central_mode_signal(mac, None), HVACMode.OFF)
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*4*303*#1##"))
    await hass.async_block_till_done()
    assert out1.native_value == 60
    # #0#1's own OFF resets its master actuator to 0%.
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*4*303*#0#1##"))
    await hass.async_block_till_done()
    assert out1.native_value == 0

    # 2. Sensor built AFTER #0#1 is live: directly bound to #0#1, never subscribes to #0.
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*#4*1#2*20*155##"))
    await hass.async_block_till_done()
    out2 = runtime.entities["sensor"]["4-1#2-output-level"]
    assert isinstance(out2, MyHOMEActuatorOutputSensor)
    assert out2.native_value == 55
    assert out2._central_mode_unsub is None
    assert out2._four_zone_central_where == "#0#1"
    async_dispatcher_send(hass, central_mode_signal(mac, None), HVACMode.OFF)
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*4*303*#1##"))
    await hass.async_block_till_done()
    assert out2.native_value == 55
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*4*303*#0#1##"))
    await hass.async_block_till_done()
    assert out2.native_value == 0

    # 3. In-flight race: 5#1-output-level queued BEFORE #0#5 arrives in the SAME event-loop tick
    # (also covers device_registry_id=None branch in rehome_to_four_zone_central).
    gw.device_registry_id = None
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*#4*5#1*20*170##"))
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*4*110#0190*#0#5##"))
    await hass.async_block_till_done()
    assert _dev_by_ident(f"{mac}-4-5") is None
    cu5_dev = _dev_by_ident(f"{mac}-4-#0#5")
    assert cu5_dev is not None
    out5 = runtime.entities["sensor"]["4-5#1-output-level"]
    out5_entry = ent_reg.async_get(out5.entity_id)
    assert out5_entry is not None and out5_entry.device_id == cu5_dev.id
    assert out5._central_mode_unsub is None
    assert "via_device_id" not in device_info_to_dict(out5.device_info)

    # Removing sensors cleans up runtime.entities["sensor"] via _forget_actuator_output.
    await out1.async_remove(force_remove=True)
    assert "4-1#1-output-level" not in runtime.entities["sensor"]


async def test_master_probe_preserved_and_humidity_pruned_inflight_and_live(
    hass: HomeAssistant,
) -> None:
    """The master probe stays live on the 4695, even during queued entity adds."""
    import logging
    from datetime import timedelta

    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.entity_platform import EntityPlatform

    from custom_components.myhome import climate as climate_mod
    from custom_components.myhome import sensor as sensor_mod
    from custom_components.myhome.sensor import (
        MyHOMEClimateTemperatureSensor,
    )
    from custom_components.myhome.sensor import (
        async_setup_entry as sensor_setup_entry,
    )

    mac = "00:03:50:66:77:88"
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": mac}, unique_id=mac)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    gw = MagicMock(
        mac=mac,
        is_connected=True,
        log_id="[comp]",
        has_central_unit=False,
        device_registry_id=None,
    )
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, mac, gw)
    runtime.platforms["climate"] = {}
    runtime.platforms["sensor"] = {}

    climate_platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="climate",
        platform_name=DOMAIN,
        platform=climate_mod,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    climate_platform.config_entry = entry
    sensor_platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=sensor_mod,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    sensor_platform.config_entry = entry

    def _add_climates(new_entities, update_before_add: bool = False) -> None:
        hass.async_create_task(
            climate_platform.async_add_entities(list(new_entities), update_before_add),
            eager_start=False,
        )

    def _add_sensors(new_entities, update_before_add: bool = False) -> None:
        hass.async_create_task(
            sensor_platform.async_add_entities(list(new_entities), update_before_add),
            eager_start=False,
        )

    await async_setup_entry(hass, entry, _add_climates)
    await sensor_setup_entry(hass, entry, _add_sensors)
    await hass.async_block_till_done()

    def _dev_by_ident(ident: str):
        return next(
            (
                d
                for d in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
                if (DOMAIN, ident) in d.identifiers
            ),
            None,
        )

    # Case A: In-flight race — Zone 1 climate + companion temp & humidity queued, then #0#1 arrives
    # in the same tick before EntityPlatform finishes adding the Zone 1 entities.
    for frame in ("*#4*1*0*0215##", "*#4*1*60*55##", "*4*1*1##", "*4*110#0180*#0#1##"):
        async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse(frame))
    await hass.async_block_till_done()

    assert ent_reg.async_get_entity_id("climate", DOMAIN, f"{mac}-4-#0#1") is not None
    assert ent_reg.async_get_entity_id("climate", DOMAIN, f"{mac}-4-1") is None
    temp1 = runtime.entities["sensor"]["4-1-temperature"]
    assert temp1.unique_id == f"{mac}-4-1-temperature"
    assert ent_reg.async_get(temp1.entity_id).device_id == _dev_by_ident(f"{mac}-4-#0#1").id
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}-4-1-humidity") is None
    assert _dev_by_ident(f"{mac}-4-1") is None
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*#4*1*0*0230##"))
    await hass.async_block_till_done()
    assert temp1.native_value == 23.0
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, temp1.unique_id) == temp1.entity_id
    assert hass.states.get("sensor.climate_zone_1_humidity") is None

    # Case B: Already-committed — Zone 2 climate + companion temp & humidity finish adding first,
    # then #0#2 arrives later and keeps just the probe.
    for frame in ("*#4*2*0*0205##", "*#4*2*60*48##", "*4*1*2##"):
        async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse(frame))
    await hass.async_block_till_done()
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}-4-2-temperature") is not None
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}-4-2-humidity") is not None

    comp_temp2 = runtime.entities["sensor"]["4-2-temperature"]
    original_id = comp_temp2.entity_id
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*4*110#0190*#0#2##"))
    await hass.async_block_till_done()
    assert ent_reg.async_get_entity_id("climate", DOMAIN, f"{mac}-4-#0#2") is not None
    assert ent_reg.async_get_entity_id("climate", DOMAIN, f"{mac}-4-2") is None
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}-4-2-temperature") == original_id
    assert ent_reg.async_get(original_id).device_id == _dev_by_ident(f"{mac}-4-#0#2").id
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}-4-2-humidity") is None
    assert _dev_by_ident(f"{mac}-4-2") is None
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*#4*2*0*0240##"))
    await hass.async_block_till_done()
    assert comp_temp2.native_value == 24.0
    assert runtime.entities["sensor"]["4-2-temperature"] is comp_temp2

    # Case C: Direct is_superseded callback check when sensor is added via EntityPlatform.
    late_temp = MyHOMEClimateTemperatureSensor(
        hass=hass,
        name="Climate Zone 9",
        device_id="9",
        zone="9",
        interface=None,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=gw,
        is_superseded=lambda: True,
    )
    await sensor_platform.async_add_entities([late_temp])
    await hass.async_block_till_done()
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}-4-9-temperature") is None
    assert _dev_by_ident(f"{mac}-4-9") is None

    # Normal subordinate Zone 3 stays alive and cleans up runtime.entities on removal.
    for frame in ("*#4*3*0*0220##", "*#4*3*60*50##", "*4*1*3##"):
        async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse(frame))
    await hass.async_block_till_done()
    z3_temp = runtime.entities["sensor"]["4-3-temperature"]
    z3_hum = runtime.entities["sensor"]["4-3-humidity"]
    await z3_temp.async_remove(force_remove=True)
    await z3_hum.async_remove(force_remove=True)
    assert "4-3-temperature" not in runtime.entities["sensor"]
    assert "4-3-humidity" not in runtime.entities["sensor"]


async def test_four_zone_auto_schedule_delivery_knob_and_burst_window(
    hass: HomeAssistant,
) -> None:
    """Bugs #5a, #5b, #5c, #5d, and #7 on 4-zone central units (#0#N)."""
    import asyncio
    from unittest.mock import patch

    from tests.test_climate_mode_state_2026_11_08 import _climate

    # #5a: AUTO from OFF / active Manual / Holiday clears stale manual/holiday setpoint.
    gw = _gateway(has_central_unit=False)
    cu = _climate(gw, "#0#1", standalone=None, central=True)
    cu.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    cu.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    cu.handle_event(OWNHeatingEvent("*#4*1*12*0070*1##"))
    assert cu.target_temperature == 7.0
    await cu.async_set_hvac_mode(HVACMode.AUTO)
    assert cu.hvac_mode == HVACMode.AUTO
    assert cu.target_temperature is None

    cu.handle_event(OWNHeatingEvent("*4*110#0185*#0#1##"))
    assert cu.target_temperature == 18.5
    await cu.async_set_hvac_mode(HVACMode.AUTO)
    assert cu.hvac_mode == HVACMode.AUTO
    assert cu.target_temperature is None

    cu.handle_event(OWNHeatingEvent("*4*33003*#0#1##"))
    cu.handle_event(OWNHeatingEvent("*#4*1*12*0070*1##"))
    assert cu.extra_state_attributes["holiday_days"] == 3
    await cu.async_set_hvac_mode(HVACMode.AUTO)
    assert cu.target_temperature is None
    assert "holiday_days" not in cu.extra_state_attributes

    # #5b: Schedule-to-schedule transitions clear stale setpoints, preserve fresh bursts and repeats.
    cu2 = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu2.handle_event(OWNHeatingEvent("*4*1*#0#1##"))
    cu2.handle_event(OWNHeatingEvent("*4*33003*#0#1##"))
    cu2.handle_event(OWNHeatingEvent("*#4*1*12*0070*1##"))
    assert cu2.target_temperature == 7.0
    # Holiday (7.0) -> Program 3 without fresh active burst: clears 7.0.
    cu2.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu2.target_temperature is None
    assert cu2.extra_state_attributes["program"] == 3
    # Program 3 receives 21.0; periodic repeat keeps 21.0.
    cu2.handle_event(OWNHeatingEvent("*#4*1*12*0210*1##"))
    cu2.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu2.target_temperature == 21.0
    # Program 3 (21.0) -> Holiday clears 21.0 even right after a *4*1*1## + Dim 12 burst.
    cu2.handle_event(OWNHeatingEvent("*4*1*1##"))
    cu2.handle_event(OWNHeatingEvent("*#4*1*12*0210*1##"))
    cu2.handle_event(OWNHeatingEvent("*4*33003*#0#1##"))
    assert cu2.target_temperature is None
    assert cu2.extra_state_attributes["holiday_days"] == 3
    # Holiday (7.0) -> fresh active burst (*#4*1*12*0215*1## + *4*1*1##) + Program 3 keeps 21.5.
    cu2.handle_event(OWNHeatingEvent("*#4*1*12*0070*1##"))
    cu2.handle_event(OWNHeatingEvent("*#4*1*12*0215*1##"))
    cu2.handle_event(OWNHeatingEvent("*4*1*1##"))
    cu2.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu2.target_temperature == 21.5
    # Scenario (19.5) -> Program 3 without fresh burst clears 19.5.
    cu2.handle_event(OWNHeatingEvent("*4*1201*#0#1##"))
    cu2.handle_event(OWNHeatingEvent("*#4*1*12*0195*1##"))
    assert cu2.target_temperature == 19.5
    cu2.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu2.target_temperature is None
    # Holiday (7.0) -> HA HEAT (same season): sends *4*3100*#0#1##, clears holiday_days & 7.0.
    cu2.handle_event(OWNHeatingEvent("*4*33003*#0#1##"))
    cu2.handle_event(OWNHeatingEvent("*#4*1*12*0070*1##"))
    assert cu2.target_temperature == 7.0
    await cu2.async_set_hvac_mode(HVACMode.HEAT)
    assert cu2.hvac_mode == HVACMode.HEAT
    assert cu2.target_temperature is None
    assert "holiday_days" not in cu2.extra_state_attributes

    # #5c: Undelivered (cancelled) future and remote_control=="disabled" suppress optimistic flips.
    gw3 = _gateway(has_central_unit=False)
    cu3 = _climate(gw3, "#0#1", standalone=None, central=True)
    cu3.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    cu3.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    cancelled_restore: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    cancelled_restore.cancel()
    gw3.send = AsyncMock(return_value=cancelled_restore)
    await cu3.async_set_hvac_mode(HVACMode.HEAT)
    assert cu3.hvac_mode == HVACMode.OFF

    cu3.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu3.hvac_mode == HVACMode.HEAT
    cancelled_off: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    cancelled_off.cancel()
    gw3.send = AsyncMock(return_value=cancelled_off)
    await cu3.async_set_hvac_mode(HVACMode.OFF)
    assert cu3.hvac_mode == HVACMode.HEAT

    # Telegestione disabled suppresses optimistic OFF/AUTO on both #0#1 and #0.
    gw3.send = AsyncMock(return_value=None)
    cu3.handle_event(OWNHeatingEvent("*4*20*#0#1##"))
    await cu3.async_set_hvac_mode(HVACMode.OFF)
    assert cu3.hvac_mode == HVACMode.HEAT
    await cu3.async_set_hvac_mode(HVACMode.AUTO)
    assert cu3.hvac_mode == HVACMode.HEAT

    # On a 3550 (#0), live remote_control == "disabled" (*4*20*#0##) refuses writes under lock (F-17(3)).
    gw99 = _gateway(has_central_unit=True)
    cu99 = _climate(gw99, "#0", standalone=None, central=True)
    cu99.handle_event(OWNHeatingEvent("*4*1101*#0##"))
    cu99.handle_event(OWNHeatingEvent("*4*20*#0##"))
    with pytest.raises(ServiceValidationError):
        await cu99.async_set_hvac_mode(HVACMode.OFF)
    gw99.send.assert_not_awaited()
    assert cu99.hvac_mode == HVACMode.HEAT

    # #5d: Delayed master Dim 12 matching manual + local_offset must NOT be stashed in pending.
    cu4 = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu4.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    cu4.handle_event(OWNHeatingEvent("*#4*1*13*02##"))  # knob +2
    assert cu4.extra_state_attributes["local_offset"] == 2
    cu4.handle_event(OWNHeatingEvent("*#4*1*12*0200*1##"))  # 18.0 + 2 = 20.0 (delayed manual echo)
    assert cu4._pending_master_dim12 is None
    cu4.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    assert cu4.target_temperature != 20.0
    # Re-enter manual 18.0 with +2 knob, delayed 20.0 -> Program 3 must NOT adopt 20.0.
    cu4.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    cu4.handle_event(OWNHeatingEvent("*#4*1*12*0200*1##"))
    cu4.handle_event(OWNHeatingEvent("*4*1*1##"))
    cu4.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu4.target_temperature is None
    # Genuine new schedule Dim 12 (21.5 != 20.0) IS stashed and adopted on Program 3.
    cu4.handle_event(OWNHeatingEvent("*4*110#0180*#0#1##"))
    cu4.handle_event(OWNHeatingEvent("*#4*1*12*0215*1##"))
    assert cu4._pending_master_dim12 is not None
    cu4.handle_event(OWNHeatingEvent("*4*1*1##"))
    cu4.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu4.target_temperature == 21.5

    # #7: 3.0 s gap (> 2.0 s _PROTECTION_FRAME_WINDOW, <= 5.0 s _FOUR_ZONE_BURST_WINDOW) pairs both ways.
    cu5 = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu5.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    clock = [100.0]
    with patch("custom_components.myhome.climate.time.monotonic", side_effect=lambda: clock[0]):
        cu5.handle_event(OWNHeatingEvent("*#4*1*12*0210*1##"))
        clock[0] = 103.0
        cu5.handle_event(OWNHeatingEvent("*4*1*1##"))
        clock[0] = 103.5
        cu5.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu5.target_temperature == 21.0

    cu5.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    clock[0] = 200.0
    with patch("custom_components.myhome.climate.time.monotonic", side_effect=lambda: clock[0]):
        cu5.handle_event(OWNHeatingEvent("*4*1*1##"))
        clock[0] = 203.0
        cu5.handle_event(OWNHeatingEvent("*#4*1*12*0215*1##"))
        clock[0] = 203.5
        cu5.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu5.target_temperature == 21.5


def test_legacy_yaml_duplicate_central_drop_and_central_false_persisted(
    hass: HomeAssistant,
) -> None:
    """Bug #6: dropping a duplicate #0#01 or normalizing central: False persists cleaned options."""
    from custom_components.myhome.legacy_yaml import (
        CONF_MIGRATED_YAML_PLATFORMS,
        _apply_imported_copy,
        canonicalise_imported_platforms,
    )

    dup_snapshot = {
        "climate": {
            "#0#1": {"who": "4", "zone": "#0#1", "central": True, "name": "Keep"},
            "#0#01": {"who": "4", "zone": "#0#01", "central": True, "name": "Dup"},
        }
    }
    canon_dup, rewritten_dup = canonicalise_imported_platforms(dup_snapshot)
    assert list(canon_dup["climate"]) == ["#0#1"]
    assert canon_dup["climate"]["#0#1"]["name"] == "Keep"
    assert rewritten_dup == []

    # _apply_imported_copy persists the cleaned snapshot even when rewritten_dup == []!
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": MAC},
        options={CONF_MIGRATED_YAML_PLATFORMS: dup_snapshot},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    configured: dict[str, dict] = {"climate": {}}
    _apply_imported_copy(hass, entry, configured)
    assert list(entry.options[CONF_MIGRATED_YAML_PLATFORMS]["climate"]) == ["#0#1"]

    canon_flag, rewritten_flag = canonicalise_imported_platforms(
        {"climate": {"#0#1": {"who": "4", "zone": "#0#1", "central": False, "name": "CU1"}}}
    )
    assert canon_flag["climate"]["#0#1"]["central"] is True
    assert rewritten_flag == ["climate: #0#1 central -> True"]


async def test_review_6054026044_four_zone_hardening(hass: HomeAssistant) -> None:
    """Verify PR #1000 review 6054026044 fixes: 35C cap, guards, season nominal clear,
    Dim 12/daily holiday/cold-start bursts, restore, F422 bounds, dual-central, and exception safety.
    """
    import asyncio
    from unittest.mock import patch

    from homeassistant.core import State

    from custom_components.myhome.where_grammar import (
        central_report_zone,
        central_unit_where,
        four_zone_central_where,
        four_zone_central_zone,
        is_central_unit_report,
        is_four_zone_controlled_zone_where,
    )
    from tests.test_climate_mode_state_2026_11_08 import _climate

    # [P1-1] 4695 35.0 C ceiling + clamping in _write_central_setpoint.
    gw = _gateway(has_central_unit=False)
    cu = _climate(gw, "#0#1", standalone=None, central=True)
    assert cu.max_temp == 35
    await cu.async_set_temperature(temperature=38.0)
    assert _sent(gw)[-1] == "*#4*#0#1*#14*0350*3##"

    # [P1-3] Foreign central frames (#1, #1#2, #0#2) and plain *4*20*1## never mutate #0#1.
    cu.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    cu.handle_event(OWNHeatingEvent("*4*110#0210*#1##"))
    cu.handle_event(OWNHeatingEvent("*4*110#0210*#1#2##"))
    cu.handle_event(OWNHeatingEvent("*4*20*1##"))
    cu.handle_event(OWNHeatingEvent("*4*20*#1##"))
    assert cu.hvac_mode == HVACMode.OFF
    assert cu._remote_control is None

    # [P1-4] Cross-season nominal setpoint clears on season switch & cross-season restore.
    gw.send.reset_mock()
    cu.handle_event(OWNHeatingEvent("*4*210#0260*#0#1##"))
    assert cu._season == "conditioning" and cu.target_temperature == 26.0
    cu.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    assert cu._season == "heating" and cu._target_temperature is None
    await cu.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*4*3100*#0#1##"]

    cu_r = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu_r.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    await cu_r.async_restore_last_state(
        State(
            "climate.central_unit_01",
            "cool",
            {"temperature": 26.0, "nominal_temperature": 26.0, "season": "conditioning"},
        )
    )
    assert cu_r._target_temperature is None

    # [P1-5] Dedicated _master_dim12_at survives Dim 0 / Dim 13, and cold-start Dim 12 -> 1101 -> *4*1*1## keeps target.
    cu_p = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu_p.handle_event(OWNHeatingEvent("*4*1101*#0#1##"))
    cu_p.handle_event(OWNHeatingEvent("*#4*1*12*0210*3##"))
    cu_p.handle_event(OWNHeatingEvent("*4*1*1##"))
    cu_p.handle_event(OWNHeatingEvent("*#4*1*0*0195##"))
    cu_p.handle_event(OWNHeatingEvent("*#4*1*13*00##"))
    cu_p.handle_event(OWNHeatingEvent("*4*1103*#0#1##"))
    assert cu_p.target_temperature == 21.0

    cu_cold = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu_cold.handle_event(OWNHeatingEvent("*#4*1*12*0195*3##"))
    cu_cold.handle_event(OWNHeatingEvent("*4*1101*#0#1##"))
    cu_cold.handle_event(OWNHeatingEvent("*4*1*1##"))
    assert cu_cold.target_temperature == 19.5
    assert cu_cold._target_temperature == 19.5

    # [P1-6] Daily holiday 115#1101 <-> 1101 triggers schedule_changed and clears stale setpoint.
    cu_dh = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu_dh.handle_event(OWNHeatingEvent("*4*115#1101*#0#1##"))
    assert cu_dh.extra_state_attributes["daily_holiday"] is True
    cu_dh.handle_event(OWNHeatingEvent("*#4*1*12*0165*3##"))
    assert cu_dh.target_temperature == 16.5
    cu_dh.handle_event(OWNHeatingEvent("*4*1101*#0#1##"))
    assert "daily_holiday" not in cu_dh.extra_state_attributes
    assert cu_dh.target_temperature is None

    # [P2-2] & [P2-7] _write_central_setpoint handles Future.exception() and async_set_temperature(no temp) is safe.
    gw_err = _gateway(has_central_unit=False)
    err_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    err_fut.set_exception(RuntimeError("boom"))
    gw_err.send = AsyncMock(return_value=err_fut)
    cu_err = _climate(gw_err, "#0#1", standalone=None, central=True)
    assert await cu_err._write_central_setpoint(20.0) is False
    await cu_err.async_set_temperature(hvac_mode=HVACMode.HEAT)

    # [P2-3] Optimistic OFF marks actuators off so next temp frame keeps hvac_action=OFF.
    cu_off = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    cu_off.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
    cu_off.handle_event(OWNHeatingEvent("*#4*1#1*20*1##"))
    assert cu_off.hvac_action == HVACAction.HEATING
    await cu_off.async_set_hvac_mode(HVACMode.OFF)
    assert cu_off.hvac_action == HVACAction.OFF
    cu_off.handle_event(OWNHeatingEvent("*#4*1*0*0195##"))
    assert cu_off.hvac_action == HVACAction.OFF

    # [P2-4] Restore AUTO -> _nominal_from_dim12=True; coerced unavailable still allows pre-report *4*1*1##.
    cu_auto = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    await cu_auto.async_restore_last_state(
        State("climate.central_unit_01", "auto", {"temperature": 19.0, "season": "heating"})
    )
    assert cu_auto._nominal_from_dim12 is True
    cu_unavail = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    await cu_unavail.async_restore_last_state(State("climate.central_unit_01", "unavailable", {}))
    cu_unavail.handle_event(OWNHeatingEvent("*4*1*1##"))
    assert cu_unavail.hvac_mode == HVACMode.HEAT

    # [P2-5] Protection restore window on #0#N is 5.0 s and _reconcile_local_target subtracts master knob.
    cu_win = _climate(_gateway(has_central_unit=False), "#0#1", standalone=None, central=True)
    clock = [100.0]
    with patch("custom_components.myhome.climate.time.monotonic", side_effect=lambda: clock[0]):
        cu_win.handle_event(OWNHeatingEvent("*4*110#0200*#0#1##"))
        cu_win.handle_event(OWNHeatingEvent("*4*1101*#0#1##"))
        cu_win.handle_event(OWNHeatingEvent("*#4*1*13*02##"))
        cu_win.handle_event(OWNHeatingEvent("*#4*1*12*0220*3##"))
        assert cu_win._target_temperature == 20.0
        cu_win.handle_event(OWNHeatingEvent("*#4*1*12*0070*3##"))
        clock[0] = 103.5
        cu_win.handle_event(OWNHeatingEvent("*4*102*#0#1##"))
    assert cu_win._target_temperature == 20.0

    # [P2-8] F422 sub-bus zone ignores local has_central_unit (advertises AUTO and is
    # safely gated by _write_blocked_by_interface rather than raising auto_standalone_zone);
    # #3#1 marks zone standalone on dual-central bus.
    gw_dual = _gateway(has_central_unit=True)
    z_sub = _climate(gw_dual, "3#4#01", standalone=None, central=False)
    assert z_sub._interface == "01"
    assert z_sub._standalone is True
    assert HVACMode.AUTO in z_sub.hvac_modes
    z_sub._target_temperature = 21.0
    z_sub._nominal_temperature = 21.0
    await z_sub.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gw_dual) == []
    z_dual = _climate(gw_dual, "3", standalone=None, central=False)
    assert z_dual._standalone is False
    z_dual.handle_event(OWNHeatingEvent("*4*110*#3#1##"))
    assert z_dual._standalone is True

    # [P2-9] F422 interface bound (<=15) and malformed #0#0 / #0#100 / #3#0 rejections.
    assert four_zone_central_zone("#0#1#4#15") == "1"
    assert four_zone_central_zone("#0#1#4#20") is None
    assert four_zone_central_where(OWNHeatingEvent("*4*103*#0#1#4#20##")) is None
    assert central_unit_where(OWNHeatingEvent("*4*103*#0#4#20##")) is None
    assert is_four_zone_controlled_zone_where(OWNHeatingEvent("*4*110*#3#1#4#20##")) is False
    assert is_central_unit_report(OWNHeatingEvent("*4*110#0160*#0#0##")) is False
    assert is_central_unit_report(OWNHeatingEvent("*4*110#0160*#0#100##")) is False
    assert is_central_unit_report(OWNHeatingEvent("*4*110*#3#0##")) is False
    assert central_report_zone(OWNHeatingEvent("*4*110*#3#0##")) is None


async def test_review_6054026044_coverage_edges(hass: HomeAssistant) -> None:
    """Cover edge branches added for PR #1000 review 6054026044 (100 % line coverage)."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from homeassistant.core import State
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    from custom_components.myhome.ignored import IgnoredAddresses
    from custom_components.myhome.myhome_device import MyHOMEEntity
    from custom_components.myhome.sensor import MyHOMEClimateTemperatureSensor
    from tests.test_climate_mode_state_2026_11_08 import _climate

    # 1. climate.py:1178 (daily_holiday restore) & 1343 / 1353 (_master_zone_polling_blocked)
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": "00:03:50:aa:bb:cc", "host": "127.0.0.1"})
    entry.add_to_hass(hass)
    gw = _gateway(has_central_unit=False)
    gw.mac = "00:03:50:aa:bb:cc"
    gw.config_entry = entry
    gw.device_registry_id = None
    cu = _climate(gw, "#0#1", standalone=None, central=True)
    cu.hass = hass
    await cu.async_restore_last_state(
        State("climate.central_unit_01", "auto", {"daily_holiday": True, "season": "heating"})
    )
    assert cu._daily_holiday is True
    gw.ignored_addresses = IgnoredAddresses(["4/1"])
    assert cu._master_zone_polling_blocked("1") is True
    gw.ignored_addresses = IgnoredAddresses([])
    with patch("custom_components.myhome.climate.is_exposed_on_bus", return_value=True):
        assert cu._master_zone_polling_blocked("1") is True

    # 2. climate.py:4986 (plain-zone WHAT#PARAM ignored on unified #0#1)
    cu.handle_event(OWNHeatingEvent("*4*103*#0#1##"))
    cu.handle_event(OWNHeatingEvent("*4*110#0200*1##"))
    assert cu.hvac_mode == HVACMode.OFF

    # 3. climate.py:2445, 2843, 3047, 3071 (interface mismatch guards on zone helpers)
    z1 = _climate(gw, "1", standalone=None, central=False)
    z1._cooling = False
    z1._cooling_configured = False
    z1._note_own_state(OWNHeatingEvent("*4*303*1#4#01##"))
    assert z1._own_off is None
    z1._note_own_season(OWNHeatingEvent("*4*0*1#4#01##"))
    assert z1._own_season is None
    z1._note_conditioning_report(OWNHeatingEvent("*4*0*1#4#01##"))
    z1._note_conditioning_side(OWNHeatingEvent("*#4*1#4#01*19*5*1##"))
    assert z1._cooling is False

    # 4. climate.py:1975-1976 & 2026-2031 (mid-async_added_to_hass superseding & zombie state)
    z_sup = _climate(gw, "1", standalone=None, central=False)
    z_sup.hass = hass
    z_sup.entity_id = "climate.climate_zone_1_superseded"
    hass.states.async_set(z_sup.entity_id, "heat")

    async def _supersede_mid_add(self_ent: MyHOMEEntity) -> None:
        z_sup._superseded_by_central = True

    with patch.object(MyHOMEEntity, "async_added_to_hass", autospec=True, side_effect=_supersede_mid_add):
        await z_sup.async_added_to_hass()
    await hass.async_block_till_done()
    assert hass.states.get(z_sup.entity_id) is None

    # 5. sensor.py:2727 & 2757-2762 (companion sensor mid-async_added_to_hass superseding & zombie state)
    comp = MyHOMEClimateTemperatureSensor(
        hass=hass,
        name="Climate Zone 1",
        device_id="4-1",
        zone="1",
        interface=None,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=gw,
    )
    comp.hass = hass
    comp.entity_id = "sensor.climate_zone_1_temp_superseded"
    hass.states.async_set(comp.entity_id, "21.0")

    async def _supersede_sensor_mid_add(self_ent: MyHOMEEntity) -> None:
        comp._superseded_by_central = True

    with patch.object(MyHOMEEntity, "async_added_to_hass", autospec=True, side_effect=_supersede_sensor_mid_add):
        await comp.async_added_to_hass()
    await hass.async_block_till_done()
    assert hass.states.get(comp.entity_id) is None

    # 6. climate_discovery.py:630, 665, 671 (_rehome_master_output_sensors edge cases)
    area = ar.async_get(hass).async_create("Utility")
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    src_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{gw.mac}-4-1")},
        name="Climate Zone 1",
    )
    dev_reg.async_update_device(src_dev.id, area_id=area.id, name_by_user="Boiler Room")
    # Non-matching -output-level suffix hits line 630
    ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{gw.mac}-4-bad-output-level", config_entry=entry, device_id=src_dev.id
    )
    # Matching output-level sensor on src_dev triggers handover (line 665)
    out_ent = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{gw.mac}-4-1#1-output-level", config_entry=entry, device_id=src_dev.id
    )
    runtime = SimpleNamespace(
        gateway=gw,
        mac=gw.mac,
        platforms={"climate": {}, "sensor": {}},
        entities={"climate": {}, "sensor": {}},
    )
    disc = ZoneDiscovery(hass, entry, runtime, lambda _ctx, _cfg: cu)
    disc._rehome_master_output_sensors(
        ent_reg, ("1", None), cu, source_device_id=src_dev.id, hand_over_settings=True
    )
    cu_dev = next(
        (
            d
            for d in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
            if (DOMAIN, f"{gw.mac}-4-#0#1") in d.identifiers
        ),
        None,
    )
    assert cu_dev is not None
    assert cu_dev.area_id == area.id
    assert cu_dev.name_by_user == "Boiler Room"
    out_reg = ent_reg.async_get(out_ent.entity_id)
    assert out_reg is not None and out_reg.device_id == cu_dev.id
    # Second call with out_ent already on cu_dev hits src_dev_id == cu_device.id (line 671)
    disc._rehome_master_output_sensors(ent_reg, ("1", None), cu)


def test_third_trace_provenance_privacy_and_v201_frames() -> None:
    """Pin SHA-256, zero PII, non-truncation, and OWNd parsing on the v2.0.1 verification trace."""
    raw_bytes = THIRD.read_bytes()
    raw_text = raw_bytes.decode("utf-8")
    assert hashlib.sha256(raw_bytes).hexdigest() == THIRD_SHA256
    assert privacy_findings(raw_text, data_file=True) == []

    payload = json.loads(raw_text)
    assert payload["capture"]["kind"] == "trace"
    assert payload["capture"]["window"]["truncated"] is False
    assert payload["capture"]["window"]["frames"] == 18
    assert payload["environment"]["integration_version"] == "2.0.1"
    assert payload["environment"]["ownd_version"] == "2.0.2"
    assert payload["gateway"]["model"] == "F454"
    assert payload["gateway"]["firmware"] == "2.0.51"
    assert payload["gateway"]["identification"]["who13_code"] == "200"
    assert payload["gateway"]["identification"]["who1013_code"] == "51"

    frames = payload["frames"]
    assert len(frames) == 18
    tx_frames = [f["raw"] for f in frames if f["direction"] == "tx"]
    rx_frames = [f["raw"] for f in frames if f["direction"] == "rx"]
    assert tx_frames == ["*#4*#0#1*#14*0185*3##", "*#4*3*#14*0180*3##"]
    assert len(rx_frames) == 16
    for frame in frames:
        parsed = OWNMessage.parse(frame["raw"])
        assert parsed is not None, f"Failed to parse {frame['raw']!r}"
        assert parsed.who == 4


async def test_third_trace_replay_verifies_master_propagation_actuators_and_zone3_override(
    hass: HomeAssistant,
) -> None:
    """Replay the v2.0.1 verification trace: #0#1 sets 18.5 C + actuators ON, then zone 3 overrides to 18.0 C."""
    gateway, found = await _plant(hass, None, THIRD)
    assert set(found) == {"#0#1", "3", "4"}
    assert gateway.has_central_unit is False

    central = found["#0#1"]
    zone3 = found["3"]
    zone4 = found["4"]

    # Master zone 1 unified into #0#1: manual heating at 18.5 C, measured 14.3 C, knob 0, actuator 1#1 ON
    assert central._central is True
    assert central.hvac_mode == HVACMode.HEAT
    assert central.target_temperature == 18.5
    assert central.current_temperature == 14.3
    assert central.extra_state_attributes["knob_pos"] == "0"
    assert central.hvac_action == HVACAction.HEATING

    # Zone 3: propagated to 18.5 C first, then overridden directly to 18.0 C (frames 15-18)
    assert zone3._central is False
    assert zone3.hvac_mode == HVACMode.HEAT
    assert zone3.target_temperature == 18.0
    assert zone3.current_temperature == 16.2

    # Zone 4: propagated to 18.5 C and stayed there after zone 3's write; actuator 4#1 ON
    assert zone4._central is False
    assert zone4.hvac_mode == HVACMode.HEAT
    assert zone4.target_temperature == 18.5
    assert zone4.current_temperature == 15.9
    assert zone4.hvac_action == HVACAction.HEATING

    # Confirm MyHOME emits the exact two wire writes captured in the v2.0.1 verification trace
    gateway.send.reset_mock()
    await central.async_set_temperature(temperature=18.5)
    await zone3.async_set_temperature(temperature=18.0)
    assert _sent(gateway) == ["*#4*#0#1*#14*0185*3##", "*#4*3*#14*0180*3##"]


# ── 4-zone central unit (4695 / #0#N / #Z#C) audit regression tests ──


async def test_four_zone_quirk10_unnumbered_schedule_whats_and_99zone_isolation(hass: HomeAssistant) -> None:
    """QUIRK-10 *00 schedule codes (1100/2100/1200/2200/3100/3200/3000) keep _has_central_schedule accurate on #0#N."""
    from homeassistant.core import State

    gw = _gateway("F454")
    gw.request_zone_dimension = MagicMock()
    cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu.hass = hass
    cu.entity_id = "climate.central_unit_01"
    cu.async_write_ha_state = MagicMock()

    # Manual 19.0 °C -> QUIRK-10 Program 1 (*4*1100*#0#1##, OWNd 2.0.3 program=None)
    cu.handle_event(OWNEvent.parse("*4*110#0190*#0#1##"))
    assert cu._has_four_zone_manual_nominal() is True
    assert cu.target_temperature == 19.0

    cu.handle_event(OWNEvent.parse("*4*1100*#0#1##"))
    assert cu._has_central_schedule is True
    assert cu._has_four_zone_manual_nominal() is False
    assert cu.hvac_mode == HVACMode.HEAT
    assert cu.target_temperature is None  # stale manual target cleared

    # Master-zone Dim 12 is accepted during 1100 schedule (not dropped as manual echo)
    cu.handle_event(OWNEvent.parse("*#4*1*12*0215*3##"))
    assert cu.target_temperature == 21.5
    assert cu._nominal_from_dim12 is True

    # Repeated *4*1100*#0#1## preserves live Dim 12 setpoint
    cu.handle_event(OWNEvent.parse("*4*1100*#0#1##"))
    assert cu.target_temperature == 21.5

    # Switching from 1100 to 1200 marks schedule_changed and clears stale setpoint
    cu.handle_event(OWNEvent.parse("*4*1200*#0#1##"))
    assert cu._has_central_schedule is True
    assert cu.target_temperature is None

    # Cross-season COOL from 1200 sends season + 3100 (must NOT write Manual #14)
    cu.handle_event(OWNEvent.parse("*#4*1*12*0210*3##"))
    gw.send.reset_mock()
    await cu.async_set_hvac_mode(HVACMode.COOL)
    sent_frames = _sent(gw)
    assert sent_frames == ["*4*0*#0#1##", "*4*3100*#0#1##"]

    # Conditioning QUIRK-10 2100/2200 and generic 3100/3200/3000 all set _has_central_schedule
    for raw in ("*4*2100*#0#1##", "*4*2200*#0#1##", "*4*3100*#0#1##", "*4*3200*#0#1##", "*4*3000*#0#1##"):
        cu.handle_event(OWNEvent.parse(raw))
        assert cu._has_central_schedule is True, raw

    # Manual MODE_TARGET clears _central_schedule_what
    cu.handle_event(OWNEvent.parse("*4*110#0185*#0#1##"))
    assert cu._has_central_schedule is False
    assert cu._has_four_zone_manual_nominal() is True

    # Restoring AUTO without program/scenario restores _has_central_schedule
    cu_restored = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    await cu_restored.async_restore_last_state(State("climate.central_unit_01", HVACMode.AUTO.value, {}))
    assert cu_restored._has_central_schedule is True

    # [M2] QUIRK-10 1100 save + restore round-trip persists schedule provenance and knob-separated nominal
    cu_q10 = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu_q10.hass = hass
    cu_q10.entity_id = "climate.central_unit_01_q10"
    cu_q10.async_write_ha_state = MagicMock()
    cu_q10.handle_event(OWNEvent.parse("*4*1100*#0#1##"))
    cu_q10.handle_event(OWNEvent.parse("*#4*1*12*0215*3##"))
    cu_q10.handle_event(OWNEvent.parse("*#4*1*13*02##"))
    saved_attrs = dict(cu_q10.extra_state_attributes)
    saved_attrs["temperature"] = cu_q10.target_temperature
    assert saved_attrs["central_schedule_what"] == "1100"
    assert "nominal_temperature" not in saved_attrs

    cu_q10_restored = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    await cu_q10_restored.async_restore_last_state(
        State("climate.central_unit_01_q10", HVACMode.HEAT.value, saved_attrs)
    )
    assert cu_q10_restored._has_central_schedule is True
    assert cu_q10_restored._has_four_zone_manual_nominal() is False
    assert cu_q10_restored._central_schedule_what == "1100"
    assert cu_q10_restored._target_temperature == 19.5
    assert cu_q10_restored.target_temperature == 21.5
    assert cu_q10_restored._nominal_from_dim12 is True

    # [M3] Optimistic *4*3100*#0#1## wake from OFF via _write_four_zone_central_season sets _central_schedule_what
    cu_wake = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu_wake.hass = hass
    cu_wake.entity_id = "climate.central_unit_01_wake"
    cu_wake.async_write_ha_state = MagicMock()
    cu_wake.handle_event(OWNEvent.parse("*4*103*#0#1##"))
    gw.send.reset_mock()
    await cu_wake.async_set_hvac_mode(HVACMode.HEAT)
    assert _sent(gw) == ["*4*3100*#0#1##"]
    assert cu_wake.hvac_mode == HVACMode.HEAT
    assert cu_wake._central_schedule_what == "3100"
    assert cu_wake._has_central_schedule is True

    # 99-zone central unit (#0) non-regression: seasonless *4*3100*#0## keeps _central_reported_idle None
    cu99 = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id="4-#0",
        who="4",
        where="#0",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=gw,
    )
    cu99.hass = hass
    cu99.entity_id = "climate.central_unit"
    cu99.async_write_ha_state = MagicMock()
    cu99.handle_event(OWNEvent.parse("*4*3100*#0##"))
    assert cu99.hvac_mode == HVACMode.AUTO
    assert cu99._central_reported_idle is None
    assert "central_schedule_what" not in cu99.extra_state_attributes


def test_four_zone_dim12_then_dim13_and_what40_recompute_nominal_without_shifting_manual(hass: HomeAssistant) -> None:
    """DIM 12 -> DIM 13 (plant-cu4695.tsv:23), WHAT 40, and live knob moves update #0#N schedule nominal without shifting Manual."""
    gw = _gateway("F454")
    gw.request_zone_dimension = MagicMock()
    cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu.hass = hass
    cu.entity_id = "climate.central_unit_01"
    cu.async_write_ha_state = MagicMock()

    # Program 3: Dim 12 (20.0 °C = 18.0 + 2 knob) arrives BEFORE Dim 13 (+2), as in *#4*1## (plant-cu4695.tsv:23)
    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0200*3##"))
    assert cu.target_temperature == 20.0
    cu.handle_event(OWNEvent.parse("*#4*1*13*02##"))
    assert cu.target_temperature == 20.0
    assert cu._target_temperature == 18.0
    assert cu._local_target_base == 18.0
    assert cu._effective_nominal_temperature() == 18.0

    # WHAT 40 (*4*40*1##) triggers Dim 12 + Dim 13 refresh; Dim 12 (19.0) -> Dim 13 (+1) recomputes base 18.0
    gw.request_zone_dimension.reset_mock()
    cu.handle_event(OWNEvent.parse("*4*40*1##"))
    assert ("1", 12) in [call.args for call in gw.request_zone_dimension.call_args_list]
    assert ("1", 13) in [call.args for call in gw.request_zone_dimension.call_args_list]
    cu.handle_event(OWNEvent.parse("*#4*1*12*0190*3##"))
    cu.handle_event(OWNEvent.parse("*#4*1*13*01##"))
    assert cu.target_temperature == 19.0
    assert cu._target_temperature == 18.0
    assert cu._local_target_base == 18.0

    # Subsequent standalone knob move (+3) shifts displayed target to 21.0 while keeping base 18.0
    cu._unpaired_dim12_at = None
    cu.handle_event(OWNEvent.parse("*#4*1*13*03##"))
    assert cu.target_temperature == 21.0
    assert cu._target_temperature == 18.0

    # Switching to Manual 18.0 clears _local_target_base and ignores knob offset on displayed target
    cu.handle_event(OWNEvent.parse("*4*110#0180*#0#1##"))
    assert cu._local_target_base is None
    assert cu.target_temperature == 18.0
    cu.handle_event(OWNEvent.parse("*#4*1*13*02##"))
    assert cu.target_temperature == 18.0
    assert cu._target_temperature == 18.0


def test_four_zone_zero_padded_bus_where_and_health_address(hass: HomeAssistant) -> None:
    """Zero-padded #0#01..#0#09 canonicalize in _bus_where and _health_address so #0#N frames are not dropped."""
    gw = _gateway("F454")
    cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#01",
        who="4",
        where="#0#01",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu.hass = hass
    cu.entity_id = "climate.central_unit_01"
    cu.async_write_ha_state = MagicMock()

    assert cu._bus_where == "#0#1"
    assert cu._health_address == (4, "#0#1")

    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    cu.handle_event(OWNEvent.parse("*4*21*#0#1##"))
    cu.handle_event(OWNEvent.parse("*4*22*#0#1##"))
    assert cu.hvac_mode == HVACMode.HEAT
    assert cu._program == 3
    assert cu._remote_control == "enabled"
    assert cu._at_least_one_probe_off is True

    cu_routed = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01 Bus 01",
        device_id="4-#0#01#4#01",
        who="4",
        where="#0#01",
        interface="01",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    assert cu_routed._bus_where == "#0#1"
    assert cu_routed._health_address == (4, "#0#1#4#01")

    cu._who = "invalid"
    assert cu._health_address is None


async def test_four_zone_controlled_zone_grammar_and_request_where(hass: HomeAssistant) -> None:
    """#Z#C (including #4#C) is central-addressed, zone-level in gateway.py, resolves _request_where to Z; #0#0 never polls."""
    from custom_components.myhome.gateway import _is_zone_level_where

    for addr in ("#3#1", "#3#10", "#3#1#4#01", "#4#1", "#0#0", "#0#1", "#0#10", "2#4#01"):
        assert is_actuator_where(addr) is False, addr
        assert _is_zone_level_where(addr) is True, addr

    for actuator in ("3#1", "0#1", "3#1#4#01", "2#4#4#01", "0#4#4#01", "2#0", "0#0"):
        assert is_actuator_where(actuator) is True, actuator
        assert _is_zone_level_where(actuator) is False, actuator

    gw = _gateway("F454")
    gw.send_status_request = AsyncMock()
    for raw_where, expected in (("#3#1", "3"), ("#3#10", "3"), ("#03#1", "3"), ("#4#1", "4"), ("#4#2", "4"), ("#4#10", "4")):
        z = MyHOMEClimate(
            hass=hass,
            name=f"Zone {raw_where}",
            device_id=f"4-{raw_where}",
            who="4",
            where=raw_where,
            heating=True,
            cooling=False,
            fan=False,
            humidity=False,
            standalone=None,
            central=False,
            manufacturer="BTicino",
            model="Heating Zone",
            gateway=gw,
        )
        assert z._request_where == expected

    # [M4] Hand-typed legacy zone: "#0#0" (central: false) must never poll *#4*00##, *#4*00*0##, or *#4*00*19##
    gw.request_zone_dimension = MagicMock()
    z00 = MyHOMEClimate(
        hass=hass,
        name="Legacy 00",
        device_id="4-#0#0",
        who="4",
        where="#0#0",
        heating=True,
        cooling=False,
        fan=True,
        humidity=True,
        standalone=None,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=gw,
    )
    assert z00._poll_on_add is False
    assert z00._request_zone_dimension(19) is False
    gw.request_zone_dimension.assert_not_called()
    z00._enable_fan_mode()
    z00._enable_humidity()
    assert z00._poll_on_add is False
    assert z00._silent_zone_reads() == []
    await z00.async_update()
    gw.send_status_request.assert_not_awaited()


def test_four_zone_controlled_zone_reports_conditioning_and_4695_only_nack_guard(hass: HomeAssistant) -> None:
    """#Z#C and #0#N reports deliver mode/setpoint/conditioning to unconfigured zones; 4695-only NACKs never drop standalone."""
    import asyncio

    gw = _gateway("F454")
    gw.has_central_unit = False

    # Unconfigured Zone 3 receiving #3#1 conditioning mode + Dim 14 setpoint
    z3 = MyHOMEClimate(
        hass=hass,
        name="Climate Zone 3",
        device_id="4-3",
        who="4",
        where="3",
        heating=True,
        cooling=None,
        fan=False,
        humidity=False,
        standalone=None,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=gw,
    )
    z3.hass = hass
    z3.entity_id = "climate.zone_3"
    z3.async_write_ha_state = MagicMock()

    z3.handle_event(OWNEvent.parse("*4*210*#3#1##"))
    z3.handle_event(OWNEvent.parse("*#4*#3#1*14*0225*2##"))
    assert z3._standalone_detected is True
    assert z3._cooling is True
    assert z3.hvac_mode == HVACMode.COOL
    assert z3.target_temperature == 22.5
    assert z3._own_off is False
    assert z3._own_season == "conditioning"

    # On a 4695-only plant (has_central_unit=False), a NACK must NOT clear _standalone_detected to retry #3
    nacked: asyncio.Future[None] = asyncio.get_event_loop().create_future()
    nacked.cancel()
    setattr(nacked, "_gateway_nack", True)
    assert z3._drop_refused_standalone_finding(nacked, "*4*303*3##") is False
    assert z3._standalone_detected is True

    # Separate unconfigured master Zone 1 learns cooling from #0#1 conditioning report
    z1 = MyHOMEClimate(
        hass=hass,
        name="Climate Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=None,
        fan=False,
        humidity=False,
        standalone=None,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=gw,
    )
    z1.hass = hass
    z1.entity_id = "climate.zone_1"
    z1.async_write_ha_state = MagicMock()
    z1.handle_event(OWNEvent.parse("*4*210#0220*#0#1##"))
    assert z1._cooling is True

    # Explicitly standalone Zone 3 still ignores #3#1 central-addressed reports
    z3_sa = MyHOMEClimate(
        hass=hass,
        name="Standalone Zone 3",
        device_id="4-3",
        who="4",
        where="3",
        heating=True,
        cooling=None,
        fan=False,
        humidity=False,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=gw,
    )
    z3_sa.hass = hass
    z3_sa.entity_id = "climate.zone_3_sa"
    z3_sa.async_write_ha_state = MagicMock()
    z3_sa.handle_event(OWNEvent.parse("*4*210*#3#1##"))
    z3_sa.handle_event(OWNEvent.parse("*#4*#3#1*14*0225*2##"))
    assert z3_sa.hvac_mode is None
    assert z3_sa.target_temperature is None
    assert z3_sa._cooling is False

    # [H2] None==None & interface isolation: probe 105 never matches #0/#5, and local Zone 3 rejects #3#1#4#01
    probe = MyHOMEClimate(
        hass=hass,
        name="Probe 105",
        device_id="4-105",
        who="4",
        where="105",
        heating=True,
        cooling=None,
        fan=False,
        humidity=False,
        standalone=None,
        central=False,
        manufacturer="BTicino",
        model="Temperature Probe",
        gateway=gw,
    )
    assert probe._is_own_four_zone_controlled_report(OWNEvent.parse("*4*210*#0##")) is False
    assert probe._is_own_four_zone_central_report(OWNEvent.parse("*4*210*#0##")) is False
    assert z3._is_own_four_zone_controlled_report(OWNEvent.parse("*4*210*#3#1#4#01##")) is False
    assert z1._is_own_four_zone_central_report(OWNEvent.parse("*4*210#0220*#0#1#4#01##")) is False


def test_correct_saved_central_address_skips_noop_invalid_interface(hass: HomeAssistant) -> None:
    """When canonical_central_zone is a no-op (#0#0#4#16), correct_saved_central_address must not self-delete."""
    from homeassistant.helpers import device_registry as dr

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    gw = _gateway("F454")
    gw.mac = MAC
    gw.device_registry_id = None
    runtime = attach_runtime(hass, entry, MAC, gw)

    devices = dr.async_get(hass)
    dev = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#0#4#16")},
        name="Bad Interface CU",
    )
    registry = er.async_get(hass)
    ent = registry.async_get_or_create(
        "climate",
        DOMAIN,
        f"{MAC}-4-#0#0#4#16",
        config_entry=entry,
        device_id=dev.id,
    )

    discovery = ZoneDiscovery(hass, entry, runtime, lambda _ctx, _cfg: MagicMock())
    discovery.correct_saved_central_address()

    assert registry.async_get(ent.entity_id) is not None
    assert devices.async_get(dev.id) is not None


def test_rehome_master_output_sensors_matches_mac_case_insensitively(hass: HomeAssistant) -> None:
    """_rehome_master_output_sensors matches MAC prefixes case-insensitively on runtime #0#N unification."""
    from homeassistant.helpers import device_registry as dr

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    gw = _gateway("F454")
    gw.mac = MAC
    gw.device_registry_id = None
    runtime = attach_runtime(hass, entry, MAC, gw)

    devices = dr.async_get(hass)
    z1_dev = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-1")},
        name="Climate Zone 1",
    )
    other_dev = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-11")},
        name="Light 11",
    )
    registry = er.async_get(hass)
    sensor_ent = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MAC.upper()}-4-1#1-output-level",
        config_entry=entry,
        device_id=z1_dev.id,
    )
    other_who_sensor = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MAC}-1-1#1-output-level",
        config_entry=entry,
        device_id=other_dev.id,
    )

    discovery = ZoneDiscovery(hass, entry, runtime, lambda _ctx, _cfg: MagicMock())
    discovery._rehome_master_output_sensors(registry, ("1", None), source_device_id=z1_dev.id)

    rehomed = registry.async_get(sensor_ent.entity_id)
    assert rehomed is not None
    assert rehomed.device_id is not None
    cu_dev = devices.async_get(rehomed.device_id)
    assert cu_dev is not None
    assert (DOMAIN, f"{MAC}-4-#0#1") in cu_dev.identifiers
    untouched = registry.async_get(other_who_sensor.entity_id)
    assert untouched is not None
    assert untouched.device_id == other_dev.id


def test_four_zone_season_switch_to_antifreeze_clears_stale_local_target(hass: HomeAssistant) -> None:
    """plant-cu4695.tsv:33-34: cross-season cooling manual -> heating Antifreeze clears stale 20.0 °C target."""
    gw = _gateway("F454")
    cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu.hass = hass
    cu.entity_id = "climate.central_unit_01"
    cu.async_write_ha_state = MagicMock()

    # Cooling manual 20.0 °C (plant-cu4695.tsv:33) -> heating Antifreeze *4*102*#0#1## (plant-cu4695.tsv:34)
    cu.handle_event(OWNEvent.parse("*4*210#0200*#0#1##"))
    assert cu.target_temperature == 20.0
    cu.handle_event(OWNEvent.parse("*4*102*#0#1##"))
    assert cu._central_operation == "antifreeze"
    assert cu._target_temperature is None
    assert cu._local_target_temperature is None
    assert cu.target_temperature is None

    # Reverse-order Antifreeze burst (master Dim 12 7.0 °C arrives right before *4*102*#0#1##) still shows 7.0 °C
    cu.handle_event(OWNEvent.parse("*4*210#0200*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0070*3##"))
    cu.handle_event(OWNEvent.parse("*4*102*#0#1##"))
    assert cu._central_operation == "antifreeze"
    assert cu.target_temperature == 7.0

    # [M1] Cooling Prog 3 -> fresh new-season Dim 12 (20.0) + *4*1*1## -> Heating Prog 3 reconciles 20.0
    gw.request_zone_dimension = MagicMock()
    cu.handle_event(OWNEvent.parse("*4*2103*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0220*3##"))
    assert cu.target_temperature == 22.0
    cu.handle_event(OWNEvent.parse("*#4*1*12*0200*3##"))
    cu.handle_event(OWNEvent.parse("*4*1*1##"))
    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    assert cu.target_temperature == 20.0
    assert cu._target_temperature == 20.0

    # [M1] Reverse burst order (*4*1*1## -> Dim 12 19.5 -> *4*1103*#0#1##) also reconciles 19.5
    cu.handle_event(OWNEvent.parse("*4*2103*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0220*3##"))
    cu.handle_event(OWNEvent.parse("*4*1*1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0195*3##"))
    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    assert cu.target_temperature == 19.5
    assert cu._target_temperature == 19.5

    # [M1] Cooling Prog 3 -> direct Heating Prog 3 (no Dim 12 in burst) clears stale 22.0 and polls *#4*1*12##
    cu.handle_event(OWNEvent.parse("*4*2103*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0220*3##"))
    cu.handle_event(OWNEvent.parse("*4*0*1##"))  # cooling active season must NOT protect 22.0 across heating switch
    gw.request_zone_dimension.reset_mock()
    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    assert cu.target_temperature is None
    assert ("1", 12) in [call.args for call in gw.request_zone_dimension.call_args_list]

    # [M1b] Cooling Manual (20.0) + cooling Dim 12 (22.0) + *4*0*1## -> Heating Prog 3 must NOT promote cooling 22.0
    cu.handle_event(OWNEvent.parse("*4*210#0200*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0220*3##"))
    cu.handle_event(OWNEvent.parse("*4*0*1##"))
    gw.request_zone_dimension.reset_mock()
    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    assert cu.target_temperature is None
    assert ("1", 12) in [call.args for call in gw.request_zone_dimension.call_args_list]

    # Routine *#4*1## poll (Dim 12 + *4*1*1##) during Prog 3 must NOT arm sticky promotion for later Holiday / Prog 2
    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0200*3##"))
    cu.handle_event(OWNEvent.parse("*4*1*1##"))
    cu._master_dim12_at = (cu._master_dim12_at or 0.0) - 3600.0
    cu._master_season_active_at = (cu._master_season_active_at or 0.0) - 3600.0
    gw.request_zone_dimension.reset_mock()
    cu.handle_event(OWNEvent.parse("*4*33003*#0#1##"))
    assert cu.target_temperature is None
    assert ("1", 12) in [call.args for call in gw.request_zone_dimension.call_args_list]

    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0200*3##"))
    cu.handle_event(OWNEvent.parse("*4*1*1##"))
    cu._master_dim12_at = (cu._master_dim12_at or 0.0) - 3600.0
    cu._master_season_active_at = (cu._master_season_active_at or 0.0) - 3600.0
    gw.request_zone_dimension.reset_mock()
    cu.handle_event(OWNEvent.parse("*4*1102*#0#1##"))
    assert cu.target_temperature is None
    assert ("1", 12) in [call.args for call in gw.request_zone_dimension.call_args_list]


def test_four_zone_schedule_branch2_holiday_guard_and_restored_flag_clear(hass: HomeAssistant) -> None:
    """Branch 2 guards against holiday promotion and branches 1/2 clear _target_temperature_restored."""
    gw = _gateway("F454")
    cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu.hass = hass
    cu.entity_id = "climate.central_unit_01"
    cu.async_write_ha_state = MagicMock()

    # Manual 20.0 °C -> fresh distinct master Dim 12 (22.0) stashed + master active season -> Holiday
    cu.handle_event(OWNEvent.parse("*4*110#0200*#0#1##"))
    cu.handle_event(OWNEvent.parse("*#4*1*12*0220*3##"))
    cu.handle_event(OWNEvent.parse("*4*1*1##"))
    cu.handle_event(OWNEvent.parse("*4*33003*#0#1##"))
    assert cu._holiday_days == 3
    assert cu.target_temperature is None  # branch 2 must NOT promote pending 22.0 over holiday

    # Branch 2 (Manual -> Program with pending distinct Dim 12) clears _target_temperature_restored / _restored_nominal
    cu.handle_event(OWNEvent.parse("*4*110#0200*#0#1##"))
    cu._target_temperature_restored = True
    cu._restored_nominal = (20.0, 20.0)
    cu.handle_event(OWNEvent.parse("*#4*1*12*0225*3##"))
    cu.handle_event(OWNEvent.parse("*4*1*1##"))
    cu.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    assert cu.target_temperature == 22.5
    assert cu._target_temperature_restored is False
    assert cu._restored_nominal is None

    # Branch 1 (OFF restored -> active master Dim 12 -> Program 3) clears _target_temperature_restored
    cu2 = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu2.hass = hass
    cu2.entity_id = "climate.central_unit_01_b"
    cu2.async_write_ha_state = MagicMock()
    cu2._attr_hvac_mode = HVACMode.OFF
    cu2._target_temperature_restored = True
    cu2._restored_nominal = (18.0, 18.0)
    cu2.handle_event(OWNEvent.parse("*4*1*1##"))
    cu2.handle_event(OWNEvent.parse("*#4*1*12*0210*3##"))
    cu2.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    assert cu2.target_temperature == 21.0
    assert cu2._target_temperature_restored is False
    assert cu2._restored_nominal is None


async def test_four_zone_schedule_restore_subtracts_saved_offset_without_breaking_manual_restore(
    hass: HomeAssistant,
) -> None:
    """Restoring #0#N in Program + knob offset separates nominal from offset; legacy manual restore stays unshifted."""
    from homeassistant.core import State

    gw = _gateway("F454")
    cu_sched = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    await cu_sched.async_restore_last_state(
        State(
            "climate.central_unit_01",
            HVACMode.HEAT.value,
            {"temperature": 21.5, "local_offset": 2, "knob_pos": "+2", "program": 3},
        )
    )
    assert cu_sched._target_temperature == 19.5
    assert cu_sched.target_temperature == 21.5
    assert cu_sched._nominal_from_dim12 is True

    # [M5] Live knob move (+3) on restored schedule before first Dim 12 updates displayed target to 22.5
    cu_sched.hass = hass
    cu_sched.entity_id = "climate.central_unit_01"
    cu_sched.async_write_ha_state = MagicMock()
    cu_sched.handle_event(OWNEvent.parse("*#4*1*13*03##"))
    assert cu_sched._target_temperature == 19.5
    assert cu_sched.target_temperature == 22.5

    cu_manual = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    await cu_manual.async_restore_last_state(
        State(
            "climate.central_unit_01",
            HVACMode.HEAT.value,
            {"temperature": 18.0, "local_offset": 2, "knob_pos": "+2"},
        )
    )
    assert cu_manual._target_temperature == 18.0
    assert cu_manual.target_temperature == 18.0
    assert cu_manual._nominal_from_dim12 is False


def test_thermo_event_zone_four_zone_bounds_and_legacy_yaml_central_rewrite_log() -> None:
    """thermo_event_zone keeps #0#1 -> '1', rejects #0#105 / #0, and legacy_yaml logs actual central zone rewrites."""
    from custom_components.myhome.legacy_yaml import canonicalise_imported_platforms
    from custom_components.myhome.where_grammar import thermo_event_zone

    assert thermo_event_zone(OWNEvent.parse("*4*303*#0#1##")) == "1"
    assert thermo_event_zone(OWNEvent.parse("*4*303*#0#99##")) == "99"
    assert thermo_event_zone(OWNEvent.parse("*4*1103*#0#105##")) is None
    assert thermo_event_zone(OWNEvent.parse("*4*303*#00#105##")) is None
    assert thermo_event_zone(OWNEvent.parse("*4*303*#0##")) is None

    # Non-zone key holding a 4-zone central unit logs the actual zone rewrite, not "#0#0 -> #0"
    rewritten_snap, notes = canonicalise_imported_platforms(
        {"climate": {"centrale": {"zone": "2", "central": True, "who": "4"}}}
    )
    assert rewritten_snap["climate"]["centrale"]["zone"] == "#0#2"
    assert notes == ["climate: central unit zone 2 -> #0#2"]

    # Two independent central units in one snapshot report both rewrites
    _, dual_notes = canonicalise_imported_platforms(
        {
            "climate": {
                "#0#0": {"zone": "#0#0", "central": True, "who": "4"},
                "centrale2": {"zone": "2", "central": True, "who": "4"},
            }
        }
    )
    assert "climate: #0#0 -> #0" in dual_notes
    assert "climate: central unit zone 2 -> #0#2" in dual_notes

    # Legacy #0#0 still logs "#0#0 -> #0"
    rewritten_99, notes_99 = canonicalise_imported_platforms(
        {"climate": {"cu": {"zone": "#0#0", "central": True, "who": "4"}}}
    )
    assert rewritten_99["climate"]["cu"]["zone"] == "#0"
    assert notes_99 == ["climate: central unit zone #0#0 -> #0"]


async def test_unified_four_zone_central_enables_and_polls_master_zone_humidity(hass: HomeAssistant) -> None:
    """Unified #0#N enables humidity and polls master zone *#4*N*60## (never *#4*#0#N*60##); 99-zone #0 ignores it."""
    from homeassistant.core import State

    gw = _gateway("F461")
    gw.humidity_request_refused = False
    gw.request_zone_dimension = MagicMock()
    gw.send_status_request = AsyncMock()

    cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    cu.hass = hass
    cu.entity_id = "climate.central_unit_01"
    cu.async_write_ha_state = MagicMock()

    await cu.async_restore_last_state(
        State("climate.central_unit_01", HVACMode.HEAT.value, {"current_humidity": 52.0})
    )
    assert cu._humidity is True
    assert cu.current_humidity == 52.0

    # Dimension 60 coalesced request targets master zone "1" (never "#0#1")
    assert cu._request_zone_dimension(60) is True
    gw.request_zone_dimension.assert_called_with("1", 60)

    # Direct dispatch sends *#4*1*60## (never *#4*#0#1*60##)
    await cu._async_dispatch_zone_polls(skip_reported=True, humidity_coalesced=False, pace=False)
    polled = [str(call.args[0]) for call in gw.send_status_request.await_args_list]
    assert "*#4*1*60##" in polled
    assert "*#4*#0#1*60##" not in polled

    # Non-unified #0#1 (separate Zone 1 exists) and ignored/blocked master zone do not enable/poll Dim 60
    cu_sep = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=True,
        standalone=False,
        central=True,
        unified_master=False,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    assert cu_sep._humidity is False
    assert cu_sep._request_zone_dimension(60) is False

    gw_blocked = _gateway("F461")
    gw_blocked.humidity_request_refused = False
    gw_blocked.request_zone_dimension = MagicMock()
    gw_blocked.send_status_request = AsyncMock()
    gw_blocked.ignored_addresses = MagicMock()
    gw_blocked.ignored_addresses.is_ignored = MagicMock(side_effect=lambda who, where, iface=None: who == 4 and where == "1")
    cu_blocked = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=True,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw_blocked,
    )
    assert cu_blocked._request_zone_dimension(60) is False
    await cu_blocked._async_dispatch_zone_polls(skip_reported=True, humidity_coalesced=False, pace=False)
    assert "*#4*1*60##" not in [str(c.args[0]) for c in gw_blocked.send_status_request.await_args_list]

    # Constructor humidity=True on unified #0#1 enables humidity; _seed_master_zone_telemetry enables it too
    cu_init_hum = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=True,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    assert cu_init_hum._humidity is True

    src_z1 = MyHOMEClimate(
        hass=hass,
        name="Climate Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=False,
        fan=False,
        humidity=True,
        standalone=None,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=gw,
    )
    src_z1._attr_current_humidity = 48.0
    src_z1._humidity_reported = True
    dst_cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    ZoneDiscovery._seed_master_zone_telemetry(src_z1, dst_cu)
    assert dst_cu._humidity is True
    assert dst_cu.current_humidity == 48.0

    # 99-zone central unit (#0) does not enable humidity polling
    cu99 = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id="4-#0",
        who="4",
        where="#0",
        heating=True,
        cooling=True,
        fan=False,
        humidity=True,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=gw,
    )
    assert cu99._humidity is False
    assert cu99._request_zone_dimension(60) is False

    # Post-discovery startup poll coalesces Dim 60 against master zone (plain and F422-routed),
    # and skips Dim 60 when unified_master is False.
    gw_poll = _gateway("F461")
    gw_poll._who4_startup_poll_lock = asyncio.Lock()
    gw_poll.wait_for_initial_discovery = AsyncMock()
    gw_poll.wait_for_zone_requests = AsyncMock()
    gw_poll.humidity_request_refused = False
    gw_poll.request_zone_dimension = MagicMock()
    gw_poll.send_status_request = AsyncMock()

    cu_poll = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=True,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw_poll,
    )
    cu_poll.hass = hass
    cu_poll.entity_id = "climate.central_unit_01_poll"
    cu_poll.async_write_ha_state = MagicMock()
    await cu_poll._async_poll_after_discovery()
    assert ("1", 60) in [call.args for call in gw_poll.request_zone_dimension.call_args_list]
    assert "*#4*1*60##" not in [str(c.args[0]) for c in gw_poll.send_status_request.await_args_list]

    gw_poll.request_zone_dimension.reset_mock()
    gw_poll.send_status_request.reset_mock()
    cu_poll_routed = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01 Bus 01",
        device_id="4-#0#1#4#01",
        who="4",
        where="#0#1",
        interface="01",
        heating=True,
        cooling=True,
        fan=False,
        humidity=True,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw_poll,
    )
    cu_poll_routed.hass = hass
    cu_poll_routed.entity_id = "climate.central_unit_01_routed_poll"
    cu_poll_routed.async_write_ha_state = MagicMock()
    await cu_poll_routed._async_poll_after_discovery()
    assert ("1#4#01", 60) in [call.args for call in gw_poll.request_zone_dimension.call_args_list]

    gw_poll.request_zone_dimension.reset_mock()
    cu_poll_sep = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01 Separate",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=True,
        standalone=False,
        central=True,
        unified_master=False,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw_poll,
    )
    cu_poll_sep.hass = hass
    cu_poll_sep.entity_id = "climate.central_unit_01_sep_poll"
    cu_poll_sep.async_write_ha_state = MagicMock()
    await cu_poll_sep._async_poll_after_discovery()
    assert all(call.args[1] != 60 for call in gw_poll.request_zone_dimension.call_args_list)


def test_four_zone_discovery_central_flag_and_output_suffix_bounds(hass: HomeAssistant) -> None:
    """_own_entry / _four_zone_central_pairs check CONF_CENTRAL and _ACTUATOR_OUTPUT_SUFFIX_RE validates #4#00..15."""
    from custom_components.myhome.climate_discovery import _ACTUATOR_OUTPUT_SUFFIX_RE, _own_entry

    # _ACTUATOR_OUTPUT_SUFFIX_RE accepts valid interfaces 00..15 and rejects 16..99 / non-ASCII
    assert _ACTUATOR_OUTPUT_SUFFIX_RE.fullmatch("4-1#1-output-level") is not None
    assert _ACTUATOR_OUTPUT_SUFFIX_RE.fullmatch("4-1#1#4#15-output-level") is not None
    assert _ACTUATOR_OUTPUT_SUFFIX_RE.fullmatch("4-1#1#4#16-output-level") is None
    assert _ACTUATOR_OUTPUT_SUFFIX_RE.fullmatch("4-1#1#4#99-output-level") is None
    assert _ACTUATOR_OUTPUT_SUFFIX_RE.fullmatch("4-\u0661#1-output-level") is None

    # _own_entry protects plain zone 2 from a central: True config spelling zone: "2"
    cfg_central_2 = {"zone": "2", "central": True, "who": "4"}
    assert _own_entry(Address(where="2"), cfg_central_2) == {}
    assert _own_entry(Address(where="#0#2"), cfg_central_2) == cfg_central_2
    # [L1] Zero-padded #0#02 matches canonical #0#2 in both directions
    cfg_padded = {"zone": "#0#02", "who": "4"}
    assert _own_entry(Address(where="#0#2"), cfg_padded) == cfg_padded
    assert _own_entry(Address(where="#0#02"), {"zone": "#0#02", "central": True, "who": "4"}) == {
        "zone": "#0#02",
        "central": True,
        "who": "4",
    }
    # Non-central zone 2 config still matches zone 2
    cfg_zone_2 = {"zone": "2", "central": False, "who": "4"}
    assert _own_entry(Address(where="2"), cfg_zone_2) == cfg_zone_2

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    gw = _gateway("F454")
    gw.mac = MAC
    gw.device_registry_id = None
    runtime = attach_runtime(hass, entry, MAC, gw)
    runtime.platforms["climate"] = {
        "cu2": cfg_central_2,
        "z3": {"zone": "3", "central": False, "who": "4"},
    }
    discovery = ZoneDiscovery(hass, entry, runtime, lambda _ctx, _cfg: MagicMock())
    assert discovery._four_zone_central_pairs() == {("2", None)}


def test_four_zone_health_address_routed_zone4_and_pump_actuator_rpartition(hass: HomeAssistant) -> None:
    """F422-routed #0#4#4#II keeps canonical #0#4#4#II in _health_address; _is_pump_actuator_where uses rpartition."""
    from custom_components.myhome.gateway import _is_pump_actuator_where

    gw = _gateway("F454")
    cu4_routed = MyHOMEClimate(
        hass=hass,
        name="Central Unit 04 Bus 01",
        device_id="4-#0#4#4#01",
        who="4",
        where="#0#4",
        interface="01",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    assert cu4_routed._bus_where == "#0#4"
    assert cu4_routed._health_address == (4, "#0#4#4#01")

    cu04_routed = MyHOMEClimate(
        hass=hass,
        name="Central Unit 04 Padded Bus 01",
        device_id="4-#0#04#4#01",
        who="4",
        where="#0#04",
        interface="01",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    assert cu04_routed._health_address == (4, "#0#4#4#01")

    cu4_plain = MyHOMEClimate(
        hass=hass,
        name="Central Unit 04",
        device_id="4-#0#4",
        who="4",
        where="#0#4",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=gw,
    )
    assert cu4_plain._health_address == (4, "#0#4")

    assert _is_pump_actuator_where("0#4#4#01") is True
    assert _is_pump_actuator_where("00#4#4#15") is True
    assert _is_pump_actuator_where("0#4") is True
    assert _is_pump_actuator_where("0#4#4#16") is False
    assert _is_pump_actuator_where("#0#4#4#01") is False


def test_four_zone_holiday_and_opposite_season_dim12_promotion_guards(hass: HomeAssistant) -> None:
    """Neither Branch 1 nor cold-start MESSAGE_TYPE_SEASON promotes DIM 12 into Holiday or the opposite season."""

    def _cu(gw_model: str = "F454") -> MyHOMEClimate:
        c = MyHOMEClimate(
            hass=hass,
            name="Central Unit 01",
            device_id="4-#0#1",
            who="4",
            where="#0#1",
            heating=True,
            cooling=True,
            fan=False,
            humidity=False,
            standalone=False,
            central=True,
            manufacturer="BTicino",
            model="Central Unit (4-zone)",
            gateway=_gateway(gw_model),
        )
        c.hass = hass
        c.entity_id = "climate.central_unit_01"
        c.async_write_ha_state = MagicMock()
        return c

    # 1. Branch 1 (_local_target_from_active_master) must not promote into Holiday.
    cu1 = _cu()
    cu1.handle_event(OWNEvent.parse("*4*103*#0#1##"))
    cu1.handle_event(OWNEvent.parse("*4*1*1##"))
    cu1.handle_event(OWNEvent.parse("*#4*1*12*0210*3##"))
    cu1.handle_event(OWNEvent.parse("*4*33003*#0#1##"))
    assert cu1._holiday_days == 3
    assert cu1.target_temperature is None
    assert cu1._target_temperature is None

    # 2. Cold-start MESSAGE_TYPE_SEASON must not promote DIM 12 into Holiday.
    cu2 = _cu()
    cu2.handle_event(OWNEvent.parse("*#4*1*12*0070*3##"))
    cu2.handle_event(OWNEvent.parse("*4*33003*#0#1##"))
    cu2.handle_event(OWNEvent.parse("*4*1*1##"))
    assert cu2._holiday_days == 3
    assert cu2.target_temperature is None
    assert cu2._target_temperature is None

    # 3. Cold-start MESSAGE_TYPE_SEASON must not promote opposite-season (cooling) DIM 12 into Heating.
    cu3 = _cu()
    cu3.handle_event(OWNEvent.parse("*#4*1*12*0250*3##"))
    cu3.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    cu3.handle_event(OWNEvent.parse("*4*0*1##"))
    assert cu3._season == "heating"
    assert cu3.target_temperature is None
    assert cu3._target_temperature is None

    # 4. Branch 1 (_local_target_from_active_master) must not promote opposite-season DIM 12 into Heating.
    cu4 = _cu()
    cu4.handle_event(OWNEvent.parse("*4*103*#0#1##"))
    cu4.handle_event(OWNEvent.parse("*4*0*1##"))
    cu4.handle_event(OWNEvent.parse("*#4*1*12*0250*3##"))
    cu4.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    assert cu4.target_temperature is None
    assert cu4._target_temperature is None


def test_four_zone_off_to_schedule_wake_burst_does_not_double_count_knob_offset(hass: HomeAssistant) -> None:
    """Trailing DIM 13 after OFF/Manual/cold-start -> Schedule reconciliation pairs across the 4695
    5 s burst window (real #994 F454 trace span 2.085 s), and never re-arms pairing when DIM 13
    already arrived before 110x or immediately before DIM 12.
    """
    from unittest.mock import patch

    clock = [0.0]

    def _cu() -> MyHOMEClimate:
        c = MyHOMEClimate(
            hass=hass,
            name="Central Unit 01",
            device_id="4-#0#1",
            who="4",
            where="#0#1",
            heating=True,
            cooling=True,
            fan=False,
            humidity=False,
            standalone=False,
            central=True,
            manufacturer="BTicino",
            model="Central Unit (4-zone)",
            gateway=_gateway("F454"),
        )
        c.hass = hass
        c.entity_id = "climate.central_unit_01"
        c.async_write_ha_state = MagicMock()
        return c

    def _send(entity: MyHOMEClimate, at: float, raw: str) -> None:
        clock[0] = at
        entity.handle_event(OWNEvent.parse(raw))

    with patch("custom_components.myhome.climate.time.monotonic", side_effect=lambda: clock[0]):
        # 1. Branch 1 (OFF -> Schedule) at exact #994 F454 trace timing:
        #    Frame 57 (*4*1*1## -0.577 s), Frame 58 (DIM 12 0.000 s), Frame 66 (1103 +1.558 s),
        #    Frame 70 (DIM 13 +2.085 s > _PROTECTION_FRAME_WINDOW 2.0 s).
        cu1 = _cu()
        _send(cu1, 0.0, "*4*1103*#0#1##")
        _send(cu1, 0.5, "*#4*1*13*00##")
        _send(cu1, 50.0, "*4*103*#0#1##")
        _send(cu1, 99.423, "*4*1*1##")
        _send(cu1, 100.000, "*#4*1*12*0160*3##")
        _send(cu1, 101.558, "*4*1103*#0#1##")
        _send(cu1, 102.085, "*#4*1*13*02##")
        assert cu1.target_temperature == 16.0
        assert cu1._target_temperature == 14.0
        assert cu1._local_target_base == 14.0
        # Subsequent live knob turn (+3) shifts displayed target relative to base 14.0 -> 17.0.
        _send(cu1, 103.000, "*#4*1*13*03##")
        assert cu1.target_temperature == 17.0
        assert cu1._target_temperature == 14.0

        # 1b. Branch 1 with 4-zone burst span (~2.64 s) and burst-window expiry (> 5.0 s).
        _send(cu1, 150.0, "*4*103*#0#1##")
        _send(cu1, 199.5, "*4*1*1##")
        _send(cu1, 200.000, "*#4*1*12*0160*3##")
        _send(cu1, 202.110, "*4*1103*#0#1##")
        _send(cu1, 202.640, "*#4*1*13*02##")
        assert cu1.target_temperature == 16.0
        assert cu1._target_temperature == 14.0
        # Window expiry: DIM 13 > 5.0 s after DIM 12 is a standalone live knob move.
        _send(cu1, 250.0, "*4*103*#0#1##")
        _send(cu1, 250.5, "*#4*1*13*00##")
        _send(cu1, 299.5, "*4*1*1##")
        _send(cu1, 300.000, "*#4*1*12*0160*3##")
        _send(cu1, 301.558, "*4*1103*#0#1##")
        _send(cu1, 305.500, "*#4*1*13*02##")
        assert cu1.target_temperature == 18.0
        assert cu1._target_temperature == 16.0

        # 2. Branch 2 (Manual -> Schedule) with stashed pending DIM 12 at real 2.085 s span.
        cu2 = _cu()
        _send(cu2, 0.0, "*4*110#0190*#0#1##")
        _send(cu2, 0.5, "*#4*1*13*00##")
        _send(cu2, 99.423, "*4*1*1##")
        _send(cu2, 100.000, "*#4*1*12*0160*3##")
        _send(cu2, 101.558, "*4*1103*#0#1##")
        _send(cu2, 102.085, "*#4*1*13*02##")
        assert cu2.target_temperature == 16.0
        assert cu2._target_temperature == 14.0
        _send(cu2, 103.000, "*#4*1*13*03##")
        assert cu2.target_temperature == 17.0
        assert cu2._target_temperature == 14.0

        # 3. Cold-start MESSAGE_TYPE_SEASON promotion followed by trailing DIM 13 +2 at 2.085 s.
        cu3 = _cu()
        cu3._local_offset_reported = True
        _send(cu3, 100.000, "*#4*1*12*0160*3##")
        _send(cu3, 101.000, "*4*1103*#0#1##")
        _send(cu3, 101.558, "*4*1*1##")
        _send(cu3, 102.085, "*#4*1*13*02##")
        assert cu3.target_temperature == 16.0
        assert cu3._target_temperature == 14.0
        _send(cu3, 103.000, "*#4*1*13*03##")
        assert cu3.target_temperature == 17.0
        assert cu3._target_temperature == 14.0

        # 4. Ordering guard: DIM 13 arriving AFTER DIM 12 and BEFORE 110x must NOT arm
        #    _unpaired_dim12_at, so a genuine live knob move (+3) afterward shifts displayed target.
        # 4a. Branch 1 (OFF -> DIM 12 -> DIM 13 +2 -> 1103 -> live knob +3) + post-consumption DIM 12.
        cu4 = _cu()
        _send(cu4, 0.0, "*4*103*#0#1##")
        _send(cu4, 99.5, "*4*1*1##")
        _send(cu4, 100.000, "*#4*1*12*0160*3##")
        _send(cu4, 100.500, "*#4*1*13*02##")
        _send(cu4, 101.558, "*4*1103*#0#1##")
        assert cu4.target_temperature == 16.0
        assert cu4._target_temperature == 14.0
        assert cu4._unpaired_dim12_at is None
        assert cu4._dim13_at is None
        _send(cu4, 103.000, "*#4*1*13*03##")
        assert cu4.target_temperature == 17.0
        assert cu4._target_temperature == 14.0

        # Also verify clearing _dim13_at prevents a subsequent DIM 12 within 2 s from pairing with
        # the already-consumed DIM 13.
        cu4b = _cu()
        _send(cu4b, 0.0, "*4*103*#0#1##")
        _send(cu4b, 99.5, "*4*1*1##")
        _send(cu4b, 100.000, "*#4*1*12*0160*3##")
        _send(cu4b, 100.500, "*#4*1*13*02##")
        _send(cu4b, 101.558, "*4*1103*#0#1##")
        _send(cu4b, 102.000, "*#4*1*12*0170*3##")
        _send(cu4b, 102.200, "*#4*1*13*03##")
        assert cu4b.target_temperature == 17.0
        assert cu4b._target_temperature == 14.0

        # 4b. Branch 2 (Manual -> DIM 12 -> DIM 13 +2 -> 1103 -> live knob +3).
        cu5 = _cu()
        _send(cu5, 0.0, "*4*110#0190*#0#1##")
        _send(cu5, 99.5, "*4*1*1##")
        _send(cu5, 100.000, "*#4*1*12*0160*3##")
        _send(cu5, 100.500, "*#4*1*13*02##")
        _send(cu5, 101.558, "*4*1103*#0#1##")
        assert cu5.target_temperature == 16.0
        assert cu5._target_temperature == 14.0
        assert cu5._unpaired_dim12_at is None
        _send(cu5, 103.000, "*#4*1*13*03##")
        assert cu5.target_temperature == 17.0
        assert cu5._target_temperature == 14.0

        # 4c. Cold-start MESSAGE_TYPE_SEASON (DIM 12 -> DIM 13 +2 -> 1103 -> *4*1*1## -> live knob +3).
        cu6 = _cu()
        _send(cu6, 100.000, "*#4*1*12*0160*3##")
        _send(cu6, 100.500, "*#4*1*13*02##")
        _send(cu6, 101.000, "*4*1103*#0#1##")
        _send(cu6, 101.558, "*4*1*1##")
        assert cu6.target_temperature == 16.0
        assert cu6._target_temperature == 14.0
        assert cu6._unpaired_dim12_at is None
        _send(cu6, 103.000, "*#4*1*13*03##")
        assert cu6.target_temperature == 17.0
        assert cu6._target_temperature == 14.0

        # 5. DIM 13 immediately BEFORE DIM 12 (Branch 1 and Branch 2): must stay already-paired
        #    so a subsequent live knob turn (+3) shifts displayed target to 17.0.
        cu7 = _cu()
        _send(cu7, 0.0, "*4*103*#0#1##")
        _send(cu7, 99.800, "*#4*1*13*02##")
        _send(cu7, 99.900, "*4*1*1##")
        _send(cu7, 100.000, "*#4*1*12*0160*3##")
        _send(cu7, 101.558, "*4*1103*#0#1##")
        assert cu7._unpaired_dim12_at is None
        _send(cu7, 103.000, "*#4*1*13*03##")
        assert cu7.target_temperature == 17.0
        assert cu7._target_temperature == 14.0

        cu8 = _cu()
        _send(cu8, 0.0, "*4*110#0190*#0#1##")
        _send(cu8, 99.800, "*#4*1*13*02##")
        _send(cu8, 99.900, "*4*1*1##")
        _send(cu8, 100.000, "*#4*1*12*0160*3##")
        _send(cu8, 101.558, "*4*1103*#0#1##")
        assert cu8._unpaired_dim12_at is None
        _send(cu8, 103.000, "*#4*1*13*03##")
        assert cu8.target_temperature == 17.0
        assert cu8._target_temperature == 14.0

        # 6. Non-4-zone standalone zone keeps the 2.0 s _PROTECTION_FRAME_WINDOW cutoff.
        standalone = MyHOMEClimate(
            hass=hass,
            name="Zone 2",
            device_id="4-2",
            who="4",
            where="2",
            heating=True,
            cooling=True,
            fan=False,
            humidity=False,
            standalone=True,
            central=False,
            manufacturer="BTicino",
            model="Thermostat",
            gateway=_gateway("F454"),
        )
        standalone.hass = hass
        standalone.entity_id = "climate.zone_2"
        standalone.async_write_ha_state = MagicMock()
        _send(standalone, 0.0, "*4*1*2##")
        _send(standalone, 0.5, "*#4*2*13*00##")
        _send(standalone, 100.000, "*#4*2*12*0160*3##")
        _send(standalone, 102.085, "*#4*2*13*02##")
        assert standalone.target_temperature == 18.0
        assert standalone._target_temperature == 16.0


async def test_four_zone_restored_schedule_dim13_local_off_and_schedule_what_cleanup(hass: HomeAssistant) -> None:
    """Restored #0#N clears stale offset on DIM 13 Local OFF; season flip clears _central_schedule_what; #0 ignores it."""
    from homeassistant.core import State

    cu = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="4-#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (4-zone)",
        gateway=_gateway("F454"),
    )
    cu.hass = hass
    cu.entity_id = "climate.central_unit_01"
    cu.async_write_ha_state = MagicMock()

    await cu.async_restore_last_state(
        State(
            "climate.central_unit_01",
            HVACMode.HEAT.value,
            {
                "temperature": 21.5,
                "local_offset": 2,
                "knob_pos": "+2",
                "program": 1,
                "season": "heating",
            },
        )
    )
    assert cu.target_temperature == 21.5
    assert cu._local_target_reported is False

    # DIM 13 Local OFF (*#4*1*13*4##) before first DIM 12 resets offset to 0 and clears stale 21.5 display.
    cu.handle_event(OWNEvent.parse("*#4*1*13*4##"))
    assert cu._knob_pos == "OFF"
    assert cu._local_offset == 0
    assert cu.target_temperature == 19.5

    # Cross-season MESSAGE_TYPE_SEASON (*4*0*#0#1##) clears stale heating _central_schedule_what "1100".
    cu.handle_event(OWNEvent.parse("*4*1100*#0#1##"))
    assert cu._central_schedule_what == "1100"
    cu.handle_event(OWNEvent.parse("*4*0*#0#1##"))
    assert cu.hvac_mode == HVACMode.COOL
    assert cu._central_schedule_what is None

    # 99-zone central unit (#0) never mutates _central_schedule_what or _has_central_schedule on *4*3100*#0##.
    cu99 = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id="4-#0",
        who="4",
        where="#0",
        heating=True,
        cooling=True,
        fan=False,
        humidity=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=_gateway("F461"),
    )
    cu99.hass = hass
    cu99.entity_id = "climate.central_unit_0"
    cu99.async_write_ha_state = MagicMock()
    cu99.handle_event(OWNEvent.parse("*4*3100*#0##"))
    assert cu99._central_schedule_what is None
    assert cu99._has_central_schedule is False
