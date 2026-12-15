"""Regression tests for WHO 4 FrameRouter namespace isolation (P0-1).

When both ``climate`` and ``sensor`` are loaded on the same gateway, ``sensor.py``'s
``discovery_for["4"]`` previously subscribed and published raw WHO 4 zone keys
(``"2"``, ``"#0"``, ``"#0#1"``, ``"2#4#01"``) on the shared ``runtime.router``.
That delivered every WHO 4 frame twice synchronously to ``MyHOMEClimate`` — destroying
``#383`` protection-nominal restoration (overwriting ``_nominal_before_dim12`` with
``7.0 °C`` on the second delivery of ``*#4*2*12*0070*3##``) and double-delivering
temperature frames to YAML zone temperature sensors.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate import HVACMode
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message.heating import OWNHeatingEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import climate, sensor
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.sensor import (
    MyHOMEClimateTemperatureSensor,
    MyHOMETemperatureSensor,
)

MAC = "000350aabbcc"


def _make_gateway() -> MagicMock:
    gw = MagicMock()
    gw.mac = MAC
    gw.log_id = "[F461]"
    gw.has_central_unit = True
    gw.central_season = None
    gw.model = "F461"
    gw.gateway_model = "F461"
    gw.is_connected = True
    gw.send_status_request = AsyncMock()
    gw.send = AsyncMock()
    gw.request_zone_dimension = MagicMock()
    gw.watch_zone_actuators = MagicMock()
    gw.supports_zone_status = True
    gw.actuator_request_refused = False
    gw.zone_actuator_request_refused = False
    gw.unanswered_zone_read_is_cheap = False
    gw.asks_every_actuator_at_start = False
    gw.device_registry_id = None
    return gw


async def _attach_entities(hass: HomeAssistant, entities: list[Any]) -> None:
    for idx, ent in enumerate(entities):
        ent.hass = hass
        ent.entity_id = f"{type(ent).__name__.lower()}.e_{idx}"
        ent.async_write_ha_state = MagicMock()
        await ent.async_added_to_hass()


async def test_who4_climate_and_sensor_loaded_preserves_383_protection_nominal_and_single_delivery(
    hass: HomeAssistant,
) -> None:
    """``*#4*2*12*0070*3##`` + ``*4*303*2##`` must deliver once to climate and preserve 21.0 °C (#383)."""
    gw = _make_gateway()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    platforms: dict[str, dict[str, Any]] = {
        "climate": {
            "2": {
                "where": "2",
                "zone": "2",
                "name": "Zone 2",
                "heating": True,
                "cooling": False,
            },
            "#0": {
                "where": "#0",
                "zone": "#0",
                "name": "Central 0",
                "central": True,
                "heating": True,
                "cooling": True,
            },
            "#0#1": {
                "where": "#0#1",
                "zone": "#0#1",
                "name": "Central 4-Zone 1",
                "central": True,
                "heating": True,
                "cooling": True,
            },
        },
        "sensor": {},
    }
    entry.runtime_data = MyHOMERuntimeData(gateway=gw, platforms=platforms)

    climates: list[Any] = []
    sensors: list[Any] = []
    await climate.async_setup_entry(hass, entry, climates.extend)
    await sensor.async_setup_entry(hass, entry, sensors.extend)
    await _attach_entities(hass, climates + sensors)

    c2 = next(c for c in climates if c._where == "2")
    cu99 = next(c for c in climates if c._where == "#0")
    cu4 = next(c for c in climates if c._where == "#0#1")

    # Seed Zone 2 heating at 21.0 °C via live bus frames
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*1*2##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*2*14*0210*3##"))
    assert c2.hvac_mode == HVACMode.HEAT
    assert c2._target_temperature == 21.0

    # Spy on actual FrameRouter delivery counts for Zone 2, #0, and #0#1
    deliveries: dict[str, int] = {"2": 0, "#0": 0, "#0#1": 0}

    def _wrap_router_handler(ent: Any, key: str) -> None:
        orig = ent.handle_event

        def _counted(msg: Any) -> Any:
            deliveries[key] += 1
            return orig(msg)

        for handlers in entry.runtime_data.router._handlers.values():
            for i, h in enumerate(handlers):
                if h == orig:
                    handlers[i] = _counted

    _wrap_router_handler(c2, "2")
    _wrap_router_handler(cu99, "#0")
    _wrap_router_handler(cu4, "#0#1")

    # #383 protection sequence: Dim 12 (7.0 °C) followed by OFF (*4*303*2##)
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*2*12*0070*3##"))
    assert deliveries["2"] == 1
    assert c2._nominal_before_dim12 is not None
    assert c2._nominal_before_dim12[0] == 21.0

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*303*2##"))
    assert deliveries["2"] == 2  # 1 for Dim 12 + 1 for OFF 303
    assert c2.hvac_mode == HVACMode.OFF
    assert c2._target_temperature == 21.0  # NOT corrupted to 7.0 °C!

    # Central-addressed zone report delivers exactly once
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*110*#2##"))
    assert deliveries["2"] == 3

    # 99-zone (#0) and 4-zone (#0#1) central frames deliver once and increment _central_report_count by 1
    before_cu99 = cu99._central_report_count
    before_cu4 = cu4._central_report_count
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*1101*#0##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*1103*#0#1##"))
    assert deliveries["#0"] == 1
    assert deliveries["#0#1"] == 1
    assert cu99._central_report_count == before_cu99 + 1
    assert cu4._central_report_count == before_cu4 + 1

    # Dim 0 temperature frame delivers 1x to MyHOMEClimate and 1x to its companion sensor
    comp_temp = next(s for s in sensors if isinstance(s, MyHOMEClimateTemperatureSensor))
    comp_deliveries = 0
    orig_comp = comp_temp.handle_event

    def _counted_comp(msg: Any) -> Any:
        nonlocal comp_deliveries
        comp_deliveries += 1
        return orig_comp(msg)

    for handlers in entry.runtime_data.router._handlers.values():
        for i, h in enumerate(handlers):
            if h == orig_comp:
                handlers[i] = _counted_comp

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*2*0*0215##"))
    assert deliveries["2"] == 4
    assert comp_deliveries == 1
    assert c2.current_temperature == 21.5
    assert comp_temp.native_value == 21.5


async def test_who4_yaml_zone_temp_sensor_and_climate_have_disjoint_router_delivery(
    hass: HomeAssistant,
) -> None:
    """YAML ``MyHOMETemperatureSensor`` at plain zone ``2`` (and F422 ``2#4#01``) gets 1x delivery."""
    gw = _make_gateway()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    platforms: dict[str, dict[str, Any]] = {
        "climate": {
            "2": {
                "where": "2",
                "zone": "2",
                "name": "Zone 2",
                "heating": True,
                "cooling": False,
            },
            "2#4#01": {
                "where": "2#4#01",
                "zone": "2",
                "bus_interface": "01",
                "name": "Zone 2 I01",
                "heating": True,
                "cooling": False,
            },
        },
        "sensor": {
            "4-2": {
                "who": "4",
                "where": "2",
                "name": "Zone 2 YAML Temp",
                "device_class": "temperature",
                "manufacturer": "BTicino",
                "model": "Probe",
            },
            "4-2#4#01": {
                "who": "4",
                "where": "2#4#01",
                "name": "Zone 2 I01 YAML Temp",
                "device_class": "temperature",
                "manufacturer": "BTicino",
                "model": "Probe",
            },
        },
    }
    entry.runtime_data = MyHOMERuntimeData(gateway=gw, platforms=platforms)

    climates: list[Any] = []
    sensors: list[Any] = []
    await climate.async_setup_entry(hass, entry, climates.extend)
    await sensor.async_setup_entry(hass, entry, sensors.extend)
    await _attach_entities(hass, climates + sensors)

    c2 = next(c for c in climates if c._where == "2" and c._interface is None)
    c2_i01 = next(c for c in climates if c._where == "2" and c._interface == "01")
    yaml_temp_local = next(
        s for s in sensors if isinstance(s, MyHOMETemperatureSensor) and s._where == "2"
    )
    yaml_temp_i01 = next(
        s for s in sensors if isinstance(s, MyHOMETemperatureSensor) and s._where == "2#4#01"
    )
    comp_local = [
        s for s in sensors if isinstance(s, MyHOMEClimateTemperatureSensor) and s._interface is None
    ]

    # YAML zone temperature sensors suppress companion sensors (#981)
    assert comp_local == []

    # Router subscription namespaces are completely disjoint
    router = entry.runtime_data.router
    assert [getattr(h, "__self__", None) for h in router._handlers[("4", "2")]] == [c2]
    assert [getattr(h, "__self__", None) for h in router._handlers[("4", "2#4#01")]] == [c2_i01]
    assert router.subscribers("4", "thermo_temp:2") == 1
    assert router.subscribers("4", "thermo_temp:2#4#01") == 1

    # Local Dim 0 reading reaches climate (1x) and YAML temp sensor (1x), isolated from F422 I01
    c2_deliveries = 0
    orig_c2 = c2.handle_event

    def _counted_c2(msg: Any) -> Any:
        nonlocal c2_deliveries
        c2_deliveries += 1
        return orig_c2(msg)

    for handlers in router._handlers.values():
        for i, h in enumerate(handlers):
            if h == orig_c2:
                handlers[i] = _counted_c2

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*2*0*0215##"))
    assert c2_deliveries == 1
    assert c2.current_temperature == 21.5
    assert yaml_temp_local.native_value == 21.5
    assert yaml_temp_local._pushes == 1
    assert yaml_temp_i01.native_value is None
    assert yaml_temp_i01._pushes == 0

    # Zero-padded Gen A / F455 reading (*#4*02*0*0220## & *#4*02#4#01*0*0195##) still routes cleanly
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*02*0*0220##"))
    assert yaml_temp_local.native_value == 22.0
    assert yaml_temp_local._pushes == 2
    assert yaml_temp_i01._pushes == 0

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*02#4#01*0*0195##"))
    assert c2_i01.current_temperature == 19.5
    assert yaml_temp_i01.native_value == 19.5
    assert yaml_temp_i01._pushes == 1
    assert yaml_temp_local._pushes == 2

    # Non-temperature, foreign-param, invalid-interface, and dimension-write frames must NOT publish onto thermo_temp:*
    with patch.object(router, "publish", wraps=router.publish) as pub_spy:
        for raw in (
            "*#4*2*12*0070*3##",
            "*4*303*2##",
            "*#4*2*60*055##",
            "*#4*2#1*0*0777##",
            "*#4*2#4#99*0*0215##",
            "*#4*2*#0*0555##",
        ):
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent(raw))
    thermo_temp_publishes = [
        k for call in pub_spy.call_args_list for k in call.args[1] if str(k).startswith("thermo_temp:")
    ]
    assert thermo_temp_publishes == []
    assert yaml_temp_local.native_value == 22.0
    assert yaml_temp_local._pushes == 2
    assert yaml_temp_i01.native_value == 19.5
    assert yaml_temp_i01._pushes == 1


async def test_who4_bus_discovered_probe_uses_thermo_temp_namespace_and_survives_rename(
    hass: HomeAssistant,
) -> None:
    """Bus-discovered probes dedup on ``known``, subscribe on ``thermo_temp:``, and survive rename (#1062)."""
    gw = _make_gateway()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    entry.runtime_data = MyHOMERuntimeData(gateway=gw, platforms={"sensor": {}})

    added: list[Any] = []
    await sensor.async_setup_entry(hass, entry, added.extend)
    added[:] = [
        e for e in added if not isinstance(e, sensor.MyHOMEGatewayDiagnosticSensor)
    ]

    # Two independent readings confirm probe 105 (#967)
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*105*0*0185##"))
    assert added == []
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*105*0*0190##"))
    assert len(added) == 1
    probe = added[0]
    assert isinstance(probe, MyHOMETemperatureSensor)
    assert probe.native_value == 19.0
    assert probe._pushes == 1

    router = entry.runtime_data.router
    assert router.subscribers("4", "105") == 0
    assert router.subscribers("4", "thermo_temp:105") == 1

    # Third reading (dim 15) must NOT create a duplicate entity and must update once
    probe.hass = hass
    probe.entity_id = "sensor.probe_105"
    probe.async_write_ha_state = MagicMock()
    await probe.async_added_to_hass()
    async_dispatcher_send(
        hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*105*15*1*0205*0001##")
    )
    assert len(added) == 1
    assert probe.native_value == 20.5
    assert probe._pushes == 2

    # Entity rename cycle (#1062): remove detaches thermo_temp:105, re-add re-attaches it cleanly
    probe._call_on_remove_callbacks()
    assert router.subscribers("4", "thermo_temp:105") == 0
    probe.entity_id = "sensor.outdoor_probe_renamed"
    await probe.async_added_to_hass()
    assert router.subscribers("4", "thermo_temp:105") == 1
    assert router.subscribers("4", "105") == 0

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*0105*0*0210##"))
    assert probe.native_value == 21.0
    assert probe._pushes == 3

    # Foreign where_param / invalid F422 interface frames never poison existing probe 105
    for bad in ("*#4*105#1*0*0999##", "*#4*105#1#4#01*0*0888##", "*#4*105#4#99*0*0215##"):
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent(bad))
    assert probe.native_value == 21.0
    assert probe._pushes == 3

    # Dimension-0 write and central #0/#Z dim-0 frames never publish onto thermo_temp:* or update probe 105
    with patch.object(router, "publish", wraps=router.publish) as pub_spy:
        for bad in ("*#4*105*#0*0555##", "*#4*#0*0*0215##", "*#4*#2*0*0215##"):
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent(bad))
    thermo_temp_publishes = [
        k for call in pub_spy.call_args_list for k in call.args[1] if str(k).startswith("thermo_temp:")
    ]
    assert thermo_temp_publishes == []
    assert probe.handle_event(OWNHeatingEvent("*#4*105*#0*0555##")) is None
    assert probe.native_value == 21.0
    assert probe._pushes == 3

    # Zero degrees (0.0 C) IS a valid numeric reading.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*105*0*0000##"))
    assert probe.native_value == 0.0
    assert probe._pushes == 4

    # #967 phantom-probe bypass: empty status requests (*#4*107*0##, *#4*109*15##, *#4*109*15*1##)
    # and #0 writes (*#4*108*#0*0555##) must NOT satisfy the second-reading confirmation in accept_temperature.
    for pair in (
        ("*#4*107*0*0215##", "*#4*107*0##"),
        ("*#4*108*0*0215##", "*#4*108*#0*0555##"),
        ("*#4*109*15*1*0215*0001##", "*#4*109*15##"),
        ("*#4*109*15*1*0215*0001##", "*#4*109*15*1##"),
    ):
        for raw in pair:
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent(raw))
    assert len(added) == 1
