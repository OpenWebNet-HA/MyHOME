"""Regression tests for myhome.yaml climate defaults parity with autodiscovery.

When ``cool`` or ``standalone`` is omitted from a ``myhome.yaml`` climate entry,
``validate.py`` must not inject ``False``:

- A central unit (``central: true``) without ``cool:`` defaults to supporting
  both heating and cooling (``climate.py`` ``cfg.get(CONF_COOLING_SUPPORT, True)``),
  avoiding ``state=unknown`` / post-restart ``state=off`` when the central unit
  reports cooling (e.g. ``*4*2101*#0##``).
- A zone without ``standalone:`` keeps ``_standalone_config = None`` (matching
  autodiscovery) so it automatically treats zones as standalone on plants without
  a central unit and allows ``_standalone_detected`` behind a central unit.
- A zone without ``cool:`` keeps ``_cooling_configured = False`` (matching
  autodiscovery) so it starts heating-only and learns cooling from the bus.
- Explicit ``cool: false`` and ``standalone: false`` still lock those behaviors.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate.const import ClimateEntityFeature, HVACMode
from homeassistant.core import State
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNEvent, OWNMessage

from custom_components.myhome.climate import MyHOMEClimate, async_setup_entry
from custom_components.myhome.const import (
    CONF_CENTRAL,
    CONF_COOLING_SUPPORT,
    CONF_PLATFORMS,
    CONF_STANDALONE,
    CONF_ZONE,
    DOMAIN,
    PLATFORMS,
)
from custom_components.myhome.legacy_yaml import (
    CONF_MIGRATED_YAML_PLATFORMS,
    migrate_legacy_yaml_to_entry_options,
)
from custom_components.myhome.sensor import MyHOMEActuatorOutputSensor
from custom_components.myhome.sensor import async_setup_entry as sensor_setup_entry
from custom_components.myhome.validate import climate_schema, config_schema
from tests.conftest import attach_runtime


def _make_gateway(*, has_central_unit: bool = False) -> MagicMock:
    gw = MagicMock()
    gw.mac = "00:03:50:9f:3f:97"
    gw.unique_id = gw.mac
    gw.log_id = "[F461 Test]"
    gw.has_central_unit = has_central_unit
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    gw.model = "F461"
    gw.model_name = "F461"
    return gw


async def _setup_from_yaml(
    hass: Any,
    yaml_climate: dict[str, dict[str, Any]],
    *,
    has_central_unit: bool = False,
) -> tuple[dict[str, MyHOMEClimate], MagicMock]:
    gw = _make_gateway(has_central_unit=has_central_unit)
    validated = config_schema({"gw": {"mac": gw.mac, "climate": yaml_climate}})
    platforms = {p: {} for p in PLATFORMS}
    platforms.update(validated[gw.mac][CONF_PLATFORMS])
    hass.data = {"myhome": {gw.mac: {"platforms": platforms, "entity": gw}}}
    config_entry = MagicMock()
    config_entry.data = {"mac": gw.mac}
    config_entry.entry_id = "yaml_parity_entry"
    config_entry.options = {}
    config_entry.subentries = {}

    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=[]),
        patch("custom_components.myhome.discovery.er.async_get"),
    ):
        attach_runtime(hass, config_entry)
        entities: list[Any] = []
        await async_setup_entry(hass, config_entry, entities.extend)

    by_where: dict[str, MyHOMEClimate] = {}
    for entity in entities:
        entity.hass = hass
        entity.platform = MagicMock()
        entity.entity_id = f"climate.test_{entity._where.replace('#', '_')}"
        entity.async_schedule_update_ha_state = MagicMock()
        entity.async_write_ha_state = MagicMock()
        by_where[entity._where] = entity
    return by_where, gw


def test_climate_schema_omits_unset_cool_and_standalone() -> None:
    """Omitted cool/standalone stay absent while explicit booleans are preserved."""
    res = climate_schema(
        {
            "central_default": {CONF_ZONE: "#0", CONF_CENTRAL: True},
            "zone_default": {CONF_ZONE: "2"},
            "zone_explicit_false": {
                CONF_ZONE: "3",
                CONF_COOLING_SUPPORT: False,
                CONF_STANDALONE: False,
            },
            "zone_explicit_true": {
                CONF_ZONE: "4",
                CONF_COOLING_SUPPORT: True,
                CONF_STANDALONE: True,
            },
        }
    )

    assert CONF_COOLING_SUPPORT not in res["#0"]
    assert CONF_STANDALONE not in res["#0"]
    assert CONF_COOLING_SUPPORT not in res["2"]
    assert CONF_STANDALONE not in res["2"]
    assert res["3"][CONF_COOLING_SUPPORT] is False
    assert res["3"][CONF_STANDALONE] is False
    assert res["4"][CONF_COOLING_SUPPORT] is True
    assert res["4"][CONF_STANDALONE] is True


async def test_yaml_central_omitted_cool_keeps_cooling_across_bus_and_restart(hass: Any) -> None:
    """Central unit in myhome.yaml without cool: supports cooling and handles *4*2101*#0##."""
    by_where, _gw = await _setup_from_yaml(
        hass,
        {"central_unit": {"zone": "#0", "central": True, "heat": True}},
    )
    central = by_where["#0"]
    assert central._cooling is True
    assert central.hvac_modes == [HVACMode.OFF, HVACMode.AUTO, HVACMode.HEAT, HVACMode.COOL]

    # Live BTicino 3550 COOL Program 1 status frame
    central.handle_event(OWNEvent.parse("*4*2101*#0##"))
    assert central.hvac_mode == HVACMode.COOL

    # Restart with saved COOL state keeps COOL rather than falling back to OFF
    by_where_2, _ = await _setup_from_yaml(
        hass,
        {"central_unit": {"zone": "#0", "central": True, "heat": True}},
    )
    central_restarted = by_where_2["#0"]
    await central_restarted.async_restore_last_state(
        State("climate.central_unit_0", "cool", {"season": "conditioning", "program": 1})
    )
    assert central_restarted.hvac_mode == HVACMode.COOL


async def test_yaml_central_explicit_cool_false_locks_heating_only(hass: Any) -> None:
    """Explicit cool: false on a YAML central unit still restricts it to heating."""
    by_where, _gw = await _setup_from_yaml(
        hass,
        {"central_unit": {"zone": "#0", "central": True, "heat": True, "cool": False}},
    )
    central = by_where["#0"]
    assert central._cooling is False
    assert HVACMode.COOL not in central.hvac_modes


async def test_yaml_zone_omitted_standalone_and_cool_matches_autodiscovery(hass: Any) -> None:
    """Omitted standalone/cool in YAML allows bus cooling learning and standalone auto-detection."""
    # 1. Plant with NO central unit (like Bus 2 MHS1 / 3488): omitted standalone writes direct *#4*49*#14*...
    by_where_no_central, gw_no_central = await _setup_from_yaml(
        hass,
        {"zone_49": {"zone": "49", "heat": True}},
        has_central_unit=False,
    )
    z49 = by_where_no_central["49"]
    assert z49._standalone_config is None
    assert z49._standalone is True
    assert z49._cooling_configured is False
    assert z49.hvac_modes == [HVACMode.OFF, HVACMode.AUTO, HVACMode.HEAT]

    z49._attr_hvac_mode = HVACMode.HEAT
    await z49.async_set_temperature(temperature=23.0)
    sent_no_central = [str(call.args[0]) for call in gw_no_central.send.await_args_list]
    assert "*#4*49*#14*0230*3##" in sent_no_central

    # 2. Plant WITH central unit #0: omitted standalone allows _standalone_detected and omitted cool learns cooling
    by_where_central, _gw_central = await _setup_from_yaml(
        hass,
        {
            "central_unit": {"zone": "#0", "central": True},
            "zone_2": {"zone": "2", "heat": True},
        },
        has_central_unit=True,
    )
    z2 = by_where_central["2"]
    assert z2._standalone_config is None
    assert z2._cooling_configured is False
    # Bus shows cooling fan coil on conditioning side -> learns cooling just like autodiscovery
    z2.handle_event(OWNEvent.parse("*#4*2*19*5*8##"))
    assert HVACMode.COOL in z2.hvac_modes
    assert z2.extra_state_attributes.get("cooling_seen") is True

    # Central unit reports COOL (*4*2101*#0##) while standalone zone 2 reports HEAT (*4*1*2##)
    central = by_where_central["#0"]
    central.handle_event(OWNEvent.parse("*4*2101*#0##"))
    _gw_central.central_season = "conditioning"
    _gw_central.central_season_changed_at = None
    _gw_central.wait_for_initial_discovery = AsyncMock(return_value=None)
    z2._handle_central_mode_update(HVACMode.COOL)
    z2.handle_event(OWNEvent.parse("*4*1*2##"))
    z2.handle_event(OWNEvent.parse("*#4*2*14*0245*3##"))
    assert z2._season_against_central() is True
    # Cancel any background season-check task auto-scheduled on the event above, then run cleanly
    z2._cancel_season_check()
    # Confirming the zone still reports heating on re-read marks it standalone_detected
    with (
        patch("custom_components.myhome.climate.STANDALONE_SEASON_CONFIRM_DELAY", 0.0),
        patch("custom_components.myhome.climate.PACED_READ_TIMEOUT", 0.5),
    ):
        def _reply_heat(*_args: Any, **_kwargs: Any) -> bool:
            z2.handle_event(OWNEvent.parse("*4*1*2##"))
            return True

        with patch.object(z2, "_request_zone_dimension", side_effect=_reply_heat):
            await z2._confirm_season_against_central()
    assert z2._standalone_detected is True
    assert z2.hvac_mode == HVACMode.HEAT
    assert HVACMode.AUTO not in z2.hvac_modes


async def test_yaml_zone_explicit_false_still_pins_central_and_heating_only(hass: Any) -> None:
    """Explicit standalone: false and cool: false in YAML still lock behavior."""
    by_where, gw = await _setup_from_yaml(
        hass,
        {"zone_3": {"zone": "3", "heat": True, "cool": False, "standalone": False}},
        has_central_unit=False,
    )
    z3 = by_where["3"]
    assert z3._standalone_config is False
    assert z3._standalone is False
    assert z3._cooling_configured is True
    assert z3._cooling is False

    # Bus cooling frame must not enable cooling when cool: false was explicit
    z3.handle_event(OWNEvent.parse("*#4*3*19*5*8##"))
    assert HVACMode.COOL not in z3.hvac_modes

    # Explicit standalone: false forces central #Z setpoint syntax even with no central unit
    z3._attr_hvac_mode = HVACMode.HEAT
    await z3.async_set_temperature(temperature=21.0)
    sent = [str(call.args[0]) for call in gw.send.await_args_list]
    assert "*#4*#3*#14*0210*3##" in sent


async def test_yaml_central_hash_zero_without_central_flag_keeps_cooling(hass: Any) -> None:
    """A ``#0`` YAML entry omitting ``central: true`` and ``cool:`` still behaves as a central unit."""
    res = climate_schema({"central_unit": {CONF_ZONE: "#0", "heat": True}})
    assert CONF_COOLING_SUPPORT not in res["#0"]
    assert CONF_STANDALONE not in res["#0"]

    by_where, gw = await _setup_from_yaml(
        hass,
        {"central_unit": {"zone": "#0", "heat": True}},
        has_central_unit=False,
    )
    central = by_where["#0"]
    assert central._central is True
    assert central._cooling is True
    assert gw.has_central_unit is True
    assert central.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert central.hvac_modes == [HVACMode.OFF, HVACMode.AUTO, HVACMode.HEAT, HVACMode.COOL]

    central.handle_event(OWNEvent.parse("*4*2101*#0##"))
    assert central.hvac_mode == HVACMode.COOL


async def test_yaml_heat_false_omitted_cool_gains_target_temperature_on_cooling(hass: Any) -> None:
    """``heat: false`` with omitted ``cool:`` gains ``TARGET_TEMPERATURE`` once cooling is learned."""
    # 1. Learned via Dimension 19 cooling fan coil (*#4*1*19*5*0##)
    by_where, _gw = await _setup_from_yaml(
        hass,
        {
            "zone_dim19": {"zone": "1", "heat": False},
            "zone_season": {"zone": "2", "heat": False},
            "zone_dim7": {"zone": "3", "heat": False},
            "zone_restore": {"zone": "4", "heat": False},
            "zone_locked": {"zone": "5", "heat": False, "cool": False},
        },
        has_central_unit=False,
    )

    z1 = by_where["1"]
    assert z1.hvac_modes == [HVACMode.OFF]
    assert not (z1.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)
    z1.handle_event(OWNEvent.parse("*#4*1*19*5*0##"))
    assert z1._cooling is True
    assert z1.hvac_modes == [HVACMode.OFF, HVACMode.AUTO, HVACMode.COOL]
    assert bool(z1.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)

    # 2. Learned via conditioning season report (*4*0*2##)
    z2 = by_where["2"]
    assert not (z2.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)
    z2.handle_event(OWNEvent.parse("*4*0*2##"))
    assert z2._cooling is True
    assert z2.hvac_mode == HVACMode.COOL
    assert bool(z2.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)

    # 3. Learned via Dimension 7 cooling protection (*#4*3*7*2*2##)
    z3 = by_where["3"]
    assert not (z3.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)
    z3.handle_event(OWNEvent.parse("*#4*3*7*2*2##"))
    assert z3._cooling is True
    assert HVACMode.COOL in z3.hvac_modes
    assert bool(z3.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)

    # 4. Learned via async_restore_last_state (cooling_seen=True)
    z4 = by_where["4"]
    assert not (z4.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)
    await z4.async_restore_last_state(
        State("climate.test_4", "cool", {"cooling_seen": True})
    )
    assert z4._cooling is True
    assert z4.hvac_mode == HVACMode.COOL
    assert bool(z4.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)

    # 5. Explicit cool: false stays locked to [OFF] without TARGET_TEMPERATURE
    z5 = by_where["5"]
    assert not (z5.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)
    z5.handle_event(OWNEvent.parse("*#4*5*19*5*0##"))
    z5.handle_event(OWNEvent.parse("*4*0*5##"))
    assert z5._cooling is False
    assert z5.hvac_modes == [HVACMode.OFF]
    assert not (z5.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)


async def test_sensor_actuator_output_standalone_yaml_parity(hass: Any) -> None:
    """MyHOMEActuatorOutputSensor preserves omitted vs explicit ``standalone:`` from YAML."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    gw = _make_gateway(has_central_unit=False)
    gw.device_registry_id = None
    gw.standalone_detected_zones = set()
    gw.watch_zone_actuators = MagicMock(return_value=lambda: None)
    gw.interface_zone_request_refused = True
    gw._who4_target = lambda: gw

    validated = config_schema(
        {
            "gw": {
                "mac": gw.mac,
                "climate": {
                    "zone_omitted": {"zone": "2", "heat": True},
                    "zone_explicit_false": {"zone": "3", "heat": True, "standalone": False},
                    "zone_explicit_true": {"zone": "4", "heat": True, "standalone": True},
                },
            }
        }
    )
    platforms = {p: {} for p in PLATFORMS}
    platforms.update(validated[gw.mac][CONF_PLATFORMS])
    hass.data = {"myhome": {gw.mac: {"platforms": platforms, "entity": gw}}}

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gw.mac}, options={})
    entry.add_to_hass(hass)
    attach_runtime(hass, entry)

    added: list[Any] = []

    def _add(entities: list[Any], update_before_add: bool = False) -> None:
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"sensor.yaml_parity_{len(added)}"
            ent.async_write_ha_state = MagicMock()
            ent.async_schedule_update_ha_state = MagicMock()
            added.append(ent)

    await sensor_setup_entry(hass, entry, _add)

    signal = f"myhome_message_{gw.mac}"
    for raw in ("*#4*2#1*20*155##", "*#4*3#1*20*160##", "*#4*4#1*20*170##"):
        async_dispatcher_send(hass, signal, OWNMessage.parse(raw))
    await hass.async_block_till_done()

    by_zone = {
        ent._zone: ent for ent in added if isinstance(ent, MyHOMEActuatorOutputSensor)
    }
    assert set(by_zone) == {"2", "3", "4"}

    # Omitted standalone -> None -> standalone=True when no central unit
    s2 = by_zone["2"]
    assert s2._standalone_config is None
    assert s2._standalone is True
    assert s2.native_value == 55

    # Explicit standalone: false -> False even with no central unit
    s3 = by_zone["3"]
    assert s3._standalone_config is False
    assert s3._standalone is False
    assert s3.native_value == 60
    s3._handle_central_mode_update(HVACMode.OFF)
    assert s3.native_value == 0

    # Explicit standalone: true -> True even behind a central unit
    s4 = by_zone["4"]
    assert s4._standalone_config is True
    gw.has_central_unit = True
    assert s4._standalone is True
    s4._handle_central_mode_update(HVACMode.OFF)
    assert s4.native_value == 70

    # Behind a central unit, omitted standalone follows gateway.standalone_detected_zones
    gw.standalone_detected_zones.add(("2", None))
    assert s2._standalone is True
    s2._handle_central_mode_update(HVACMode.OFF)
    assert s2.native_value == 55

    gw.standalone_detected_zones.discard(("2", None))
    assert s2._standalone is False
    s2._handle_central_mode_update(HVACMode.OFF)
    assert s2.native_value == 0


def test_live_yaml_reload_refreshes_stale_v200_migrated_snapshot(hass: Any) -> None:
    """Re-validating live YAML refreshes stale v2.0.0/v2.0.1 ``cool: False`` / ``standalone: False``."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mac = "00:03:50:9f:3f:97"
    validated = config_schema(
        {
            "gw": {
                "mac": mac,
                "climate": {
                    "central_unit": {"zone": "#0", "central": True, "heat": True},
                    "zone_2": {"zone": "2", "heat": True},
                },
            }
        }
    )
    yaml_platforms = validated[mac][CONF_PLATFORMS]

    # Simulate a pre-v2.0.2 snapshot where validate.py injected cool: False / standalone: False
    stale_climate = {
        k: {**v, CONF_COOLING_SUPPORT: False, CONF_STANDALONE: False}
        for k, v in yaml_platforms["climate"].items()
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": mac},
        options={CONF_MIGRATED_YAML_PLATFORMS: {"climate": stale_climate}},
    )
    entry.add_to_hass(hass)

    changed = migrate_legacy_yaml_to_entry_options(hass, entry, yaml_platforms)
    assert changed is True
    refreshed = entry.options[CONF_MIGRATED_YAML_PLATFORMS]["climate"]
    assert CONF_COOLING_SUPPORT not in refreshed["#0"]
    assert CONF_STANDALONE not in refreshed["#0"]
    assert CONF_COOLING_SUPPORT not in refreshed["2"]
    assert CONF_STANDALONE not in refreshed["2"]
