"""Fan speed on a central unit or non-fancoil season is refused / hidden (OWNd#77, #1045).

The MyHomeServer1 firmware forwards ``*#4*Z*#11*S##`` only for a plain zone 1..99;
``*#4*#0*#11*1##`` and ``*#4*#0#2*#11*1##`` produce no bus frame. OWNd (PR #82)
therefore raises ValueError for a central unit or the general zone. The entity
must turn that into a ServiceValidationError, send nothing and keep its fan mode.
The OWNd builder is patched so the test does not depend on the OWNd release.

On mixed zones where Dimension 19 proves the active season's side has no fan coil
(e.g. heating valve + cooling fan coil during winter), ``ClimateEntityFeature.FAN_MODE``
and ``fan_mode`` are dynamically hidden for that season (so Thermostat cards stay clean,
winter scenes replay cleanly, and area-wide ``climate.set_fan_mode`` calls skip the zone),
while direct ``async_set_fan_mode`` calls still refuse to transmit ``*#4*Z*#11*S##``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate import (
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.climate.reproduce_state import async_reproduce_states
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ServiceNotSupported, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.const import CONF_ENTITY, DOMAIN


@pytest.fixture
def mock_gateway():
    gw = MagicMock()
    gw.mac = "00:03:50:11:22:77"
    gw.log_id = "[OWNd#77]"
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    return gw


def _central(hass: HomeAssistant, gateway, where: str) -> MyHOMEClimate:
    climate = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=True,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=gateway,
    )
    climate.hass = hass
    climate.entity_id = "climate.central_unit"
    return climate


@pytest.mark.parametrize("where", ["#0", "#0#1"])
async def test_fan_speed_on_central_unit_raises_service_error(
    hass: HomeAssistant, mock_gateway, where: str
) -> None:
    climate = _central(hass, mock_gateway, where)
    before = climate.fan_mode

    with (
        patch(
            "custom_components.myhome.climate.OWNHeatingCommand.set_fan_speed",
            side_effect=ValueError(f"Fan speed cannot be set on central unit or general zone: {where}"),
        ),
        pytest.raises(ServiceValidationError) as excinfo,
    ):
        await climate.async_set_fan_mode("high")

    assert excinfo.value.translation_domain == DOMAIN
    assert excinfo.value.translation_key == "fan_speed_zone_only"
    mock_gateway.send.assert_not_awaited()
    assert climate.fan_mode == before


def _zone(
    hass: HomeAssistant,
    gateway,
    where: str,
    *,
    fan: bool = True,
    standalone: bool = True,
) -> MyHOMEClimate:
    gateway.request_zone_dimension = MagicMock(return_value=True)
    gateway.has_central_unit = not standalone
    climate = MyHOMEClimate(
        hass=hass,
        name=f"Zone {where}",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=fan,
        standalone=standalone,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=gateway,
    )
    climate.hass = hass
    climate.entity_id = f"climate.zone_{where}"
    climate.async_write_ha_state = MagicMock()
    return climate


async def test_fan_speed_hidden_and_refused_in_heating_season_for_cooling_only_fancoil(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Cooling-only fan coil (Bus 2 Zone 47: *#4*47*19*5*1##) hides FAN_MODE and refuses writes in heating."""
    zone = _zone(hass, mock_gateway, "47")
    zone.handle_event(OWNEvent.parse("*#4*47*19*5*1##"))
    # Season unknown yet: FAN_MODE stays advertised until heating season arrives.
    assert zone.supported_features & ClimateEntityFeature.FAN_MODE
    assert zone.fan_mode == "auto"

    zone.handle_event(OWNEvent.parse("*4*1*47##"))
    assert zone._fan is True
    assert not (zone.supported_features & ClimateEntityFeature.FAN_MODE)
    assert zone.fan_mode is None
    assert zone.fan_modes is None
    assert "fan_mode" not in zone.extra_state_attributes

    with pytest.raises(ServiceValidationError) as excinfo:
        await zone.async_set_fan_mode("low")

    assert excinfo.value.translation_domain == DOMAIN
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    assert excinfo.value.translation_placeholders == {"name": "Zone 47"}
    mock_gateway.send.assert_not_awaited()
    assert zone.fan_mode is None

    # Stray Dimension 11 frame in the non-fancoil season never leaks fan_mode back.
    zone.handle_event(OWNEvent.parse("*#4*47*11*2##"))
    assert zone.fan_mode is None
    assert not (zone.supported_features & ClimateEntityFeature.FAN_MODE)

    # Once switched to cooling season, FAN_MODE re-advertises and accepts fan speed writes.
    zone.handle_event(OWNEvent.parse("*4*0*47##"))
    assert zone.supported_features & ClimateEntityFeature.FAN_MODE
    assert zone.fan_mode == "auto"
    assert zone.fan_modes == ["auto", "low", "medium", "high"]
    await zone.async_set_fan_mode("low")
    mock_gateway.send.assert_awaited_once()
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*47*#11*1##"
    assert zone.fan_mode == "low"


async def test_fan_speed_hidden_and_refused_in_cooling_season_for_heating_only_fancoil(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Heating-only fan coil hides FAN_MODE and refuses writes in cooling season, and allows them in heating."""
    zone = _zone(hass, mock_gateway, "2")
    zone.handle_event(OWNEvent.parse("*#4*2*19*0*5##"))
    zone.handle_event(OWNEvent.parse("*4*0*2##"))
    assert not (zone.supported_features & ClimateEntityFeature.FAN_MODE)
    assert zone.fan_mode is None

    with pytest.raises(ServiceValidationError) as excinfo:
        await zone.async_set_fan_mode("medium")

    assert excinfo.value.translation_domain == DOMAIN
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_cooling_season"
    assert excinfo.value.translation_placeholders == {"name": "Zone 2"}
    mock_gateway.send.assert_not_awaited()
    assert zone.fan_mode is None

    zone.handle_event(OWNEvent.parse("*4*1*2##"))
    assert zone.supported_features & ClimateEntityFeature.FAN_MODE
    assert zone.fan_mode == "auto"
    await zone.async_set_fan_mode("medium")
    mock_gateway.send.assert_awaited_once()
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*2##"
    assert zone.fan_mode == "medium"


async def test_fan_speed_allowed_for_dual_side_unknown_pending_and_partial_sides(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Dual-side fan coils, unknown season/sides, pending Dim 19, and partial #1030 dicts stay writable."""
    unknown_sides = _zone(hass, mock_gateway, "2")
    unknown_sides.handle_event(OWNEvent.parse("*4*1*2##"))
    assert unknown_sides.supported_features & ClimateEntityFeature.FAN_MODE
    await unknown_sides.async_set_fan_mode("low")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*1##"

    mock_gateway.send.reset_mock()
    unknown_season = _zone(hass, mock_gateway, "47")
    unknown_season.handle_event(OWNEvent.parse("*#4*47*19*5*1##"))
    assert unknown_season.supported_features & ClimateEntityFeature.FAN_MODE
    await unknown_season.async_set_fan_mode("high")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*47*#11*3##"

    mock_gateway.send.reset_mock()
    dual = _zone(hass, mock_gateway, "2")
    dual.handle_event(OWNEvent.parse("*#4*2*19*5*8##"))
    dual.handle_event(OWNEvent.parse("*4*1*2##"))
    assert dual.supported_features & ClimateEntityFeature.FAN_MODE
    await dual.async_set_fan_mode("low")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*1##"
    dual.handle_event(OWNEvent.parse("*4*0*2##"))
    assert dual.supported_features & ClimateEntityFeature.FAN_MODE
    await dual.async_set_fan_mode("high")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*3##"

    # Pending *#4*2*19## after Dimension 20 (*#4*2#2*20*5##) on a zero-YAML zone (fan=False):
    # active side is not yet proved False, so FAN_MODE stays advertised and writable.
    mock_gateway.send.reset_mock()
    pending = _zone(hass, mock_gateway, "2", fan=False)
    pending.handle_event(OWNEvent.parse("*4*1*2##"))
    pending.handle_event(OWNEvent.parse("*#4*2#2*20*5##"))
    assert pending._fan_coil_sides_pending() is True
    assert pending.supported_features & ClimateEntityFeature.FAN_MODE
    await pending.async_set_fan_mode("low")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*1##"

    # Sibling #1030 partial _fan_coil_sides dict (e.g. single-empty-field *#4*Z*19*5*## QUIRK-03):
    # heating side is unknown (missing key, NOT False), so heating fan writes are NOT blocked.
    mock_gateway.send.reset_mock()
    partial = _zone(hass, mock_gateway, "47", fan=False)
    partial._fan_coil_sides = {"cooling": True}
    partial._enable_fan_mode()
    partial.handle_event(OWNEvent.parse("*4*1*47##"))
    assert partial.supported_features & ClimateEntityFeature.FAN_MODE
    await partial.async_set_fan_mode("low")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*47*#11*1##"

    # Conversely, a partial dict that explicitly proves the active side False DOES hide and refuse.
    mock_gateway.send.reset_mock()
    partial._fan_coil_sides = {"heating": False}
    partial._refresh_fan_mode_feature()
    assert not (partial.supported_features & ClimateEntityFeature.FAN_MODE)
    with pytest.raises(ServiceValidationError) as excinfo:
        await partial.async_set_fan_mode("low")
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()


async def test_winter_restore_preserves_fancoil_capability_and_hides_feature(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Restored winter states (with or without saved fan_mode) hide FAN_MODE and restore it in summer."""
    # Option B winter restart: saved state has fan_coil_cooling=True, no fan_mode / FAN_MODE bit.
    restored_opt_b = _zone(hass, mock_gateway, "47", fan=False)
    await restored_opt_b.async_restore_last_state(
        State(
            "climate.zone_47",
            HVACMode.HEAT,
            {
                "season": "heating",
                "fan_coil_heating": False,
                "fan_coil_cooling": True,
            },
        )
    )
    assert restored_opt_b._fan is True
    assert not (restored_opt_b.supported_features & ClimateEntityFeature.FAN_MODE)
    assert restored_opt_b.fan_mode is None
    with pytest.raises(ServiceValidationError) as excinfo:
        await restored_opt_b.async_set_fan_mode("low")
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()

    # Switching to cooling after winter restart re-advertises FAN_MODE and polls *#4*47*11##.
    restored_opt_b.handle_event(OWNEvent.parse("*4*0*47##"))
    assert restored_opt_b.supported_features & ClimateEntityFeature.FAN_MODE
    assert restored_opt_b.fan_mode == "auto"
    assert ("47", 11) in [c.args for c in mock_gateway.request_zone_dimension.call_args_list]

    # Legacy v2.0.1 winter restart that still had fan_mode="auto" + FAN_MODE bit saved.
    restored_legacy = _zone(hass, mock_gateway, "47", fan=False)
    await restored_legacy.async_restore_last_state(
        State(
            "climate.zone_47",
            HVACMode.HEAT,
            {
                "fan_mode": "auto",
                "supported_features": int(ClimateEntityFeature.FAN_MODE),
                "season": "heating",
                "fan_coil_heating": False,
                "fan_coil_cooling": True,
            },
        )
    )
    assert restored_legacy._fan is True
    assert not (restored_legacy.supported_features & ClimateEntityFeature.FAN_MODE)
    assert restored_legacy.fan_mode is None

    # YAML-forced pure-valve zone hides FAN_MODE and refuses writes once Dimension 19 proves 0/0.
    valve_only = _zone(hass, mock_gateway, "3", fan=True)
    valve_only.handle_event(OWNEvent.parse("*#4*3*19*0*0##"))
    valve_only.handle_event(OWNEvent.parse("*4*1*3##"))
    assert not (valve_only.supported_features & ClimateEntityFeature.FAN_MODE)
    assert valve_only.fan_mode is None
    with pytest.raises(ServiceValidationError) as excinfo2:
        await valve_only.async_set_fan_mode("low")
    assert excinfo2.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()

    # Restarting that YAML-forced pure-valve zone from its Option B saved state (no fan_mode /
    # FAN_MODE bit, both fan_coil_* False) must immediately drop the __init__ FAN_MODE feature.
    valve_only_restored = _zone(hass, mock_gateway, "3", fan=True)
    assert valve_only_restored.supported_features & ClimateEntityFeature.FAN_MODE
    assert valve_only_restored.fan_mode == "auto"
    await valve_only_restored.async_restore_last_state(
        State(
            "climate.zone_3",
            HVACMode.HEAT,
            {
                "season": "heating",
                "fan_coil_heating": False,
                "fan_coil_cooling": False,
            },
        )
    )
    assert valve_only_restored._fan is True
    assert not (valve_only_restored.supported_features & ClimateEntityFeature.FAN_MODE)
    assert valve_only_restored.fan_mode is None
    assert valve_only_restored.fan_modes is None
    assert "fan_mode" not in valve_only_restored.extra_state_attributes
    with pytest.raises(ServiceValidationError) as excinfo3:
        await valve_only_restored.async_set_fan_mode("low")
    assert excinfo3.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()

    # Zero-YAML zone where a tentative Dim 20 frame arrived before async_restore_last_state()
    # restored a pure-valve 0/0 saved state must also drop FAN_MODE immediately.
    pre_event_valve = _zone(hass, mock_gateway, "4", fan=False)
    pre_event_valve.handle_event(OWNEvent.parse("*#4*4#1*20*5##"))
    assert pre_event_valve._fan is True
    assert pre_event_valve.supported_features & ClimateEntityFeature.FAN_MODE
    await pre_event_valve.async_restore_last_state(
        State(
            "climate.zone_4",
            HVACMode.HEAT,
            {
                "fan_mode": "auto",
                "supported_features": int(ClimateEntityFeature.FAN_MODE),
                "season": "heating",
                "fan_coil_heating": False,
                "fan_coil_cooling": False,
            },
        )
    )
    assert not (pre_event_valve.supported_features & ClimateEntityFeature.FAN_MODE)
    assert pre_event_valve.fan_mode is None
    assert pre_event_valve.fan_modes is None


async def test_dimension_7_and_mode_with_season_keep_fan_mode_and_poll_in_sync(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Dim 7 context and mode-with-season frames sync season, FAN_MODE visibility, and Dim 11 poll."""
    # 1. Live F461 Cooling Comfort (*#4*2*7*2*3##, no *4*0*2##) flips heating -> cooling.
    zone = _zone(hass, mock_gateway, "2", fan=False)
    zone.handle_event(OWNEvent.parse("*#4*2*19*5*0##"))
    zone.handle_event(OWNEvent.parse("*4*1*2##"))
    assert not (zone.supported_features & ClimateEntityFeature.FAN_MODE)
    mock_gateway.request_zone_dimension.reset_mock()

    zone.handle_event(OWNEvent.parse("*#4*2*7*2*3##"))
    assert zone.supported_features & ClimateEntityFeature.FAN_MODE
    assert zone.fan_mode == "auto"
    assert [c.args for c in mock_gateway.request_zone_dimension.call_args_list] == [("2", 11)]
    await zone.async_set_fan_mode("low")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*1##"

    # Heating Comfort (*#4*2*7*1*3##) flips back to heating and hides FAN_MODE again.
    mock_gateway.send.reset_mock()
    zone.handle_event(OWNEvent.parse("*#4*2*7*1*3##"))
    assert not (zone.supported_features & ClimateEntityFeature.FAN_MODE)
    assert zone.fan_mode is None
    with pytest.raises(ServiceValidationError) as excinfo:
        await zone.async_set_fan_mode("low")
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()

    # 2. Central-unit mode-with-season frame (*4*210*#2##) arriving BEFORE *4*0*2##:
    # must unhide FAN_MODE and queue *#4*2*11## ONCE (not suppressed, and not doubled on *4*0*2##).
    cu_zone = _zone(hass, mock_gateway, "2", fan=False, standalone=False)
    cu_zone.handle_event(OWNEvent.parse("*#4*2*19*5*0##"))
    cu_zone.handle_event(OWNEvent.parse("*4*1*2##"))
    assert not (cu_zone.supported_features & ClimateEntityFeature.FAN_MODE)
    mock_gateway.request_zone_dimension.reset_mock()

    cu_zone.handle_event(OWNEvent.parse("*4*210*#2##"))
    assert cu_zone.supported_features & ClimateEntityFeature.FAN_MODE
    assert cu_zone.fan_mode == "auto"
    assert [c.args for c in mock_gateway.request_zone_dimension.call_args_list] == [("2", 11)]

    # Trailing *4*0*2## repeats the already-active cooling season: no duplicate *#4*2*11## poll.
    cu_zone.handle_event(OWNEvent.parse("*4*0*2##"))
    assert [c.args for c in mock_gateway.request_zone_dimension.call_args_list] == [("2", 11)]


async def test_ha_service_layer_area_call_and_winter_scene_replay_zero_yaml(
    hass: HomeAssistant,
) -> None:
    """End-to-end HA service layer: v2 auto-discovery (fan=False), area_id skip, winter scene replay."""
    mac = "00:03:50:11:45:47"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Gateway",
        data={
            CONF_HOST: "192.0.2.47",
            CONF_PORT: 20000,
            CONF_PASSWORD: None,
            CONF_MAC: mac,
            CONF_NAME: "F461",
        },
        unique_id=mac,
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    handler = hass.data[DOMAIN][mac][CONF_ENTITY]
    handler._on_event_connection_state_change(True)

    sent: list[str] = []

    async def _record_send(cmd: Any, *_: Any, **__: Any) -> bool:
        sent.append(str(cmd))
        return True

    async def _feed(raw: str) -> None:
        msg = OWNEvent.parse(raw)
        assert msg is not None
        await handler._event_dispatcher.process_message(msg)
        await hass.async_block_till_done()

    with (
        patch.object(handler, "send", AsyncMock(side_effect=_record_send)),
        patch.object(handler, "send_status_request", AsyncMock(side_effect=_record_send)),
    ):
        # Discover two v2 (fan=False) mixed zones:
        # Zone 47 (cooling-only fan coil, currently in heating/winter)
        # Zone 48 (cooling-only fan coil, currently in cooling/summer)
        for frame in (
            "*#4*47*0*0215##",
            "*#4*47*14*0215*1##",
            "*#4*47*19*5*1##",
            "*4*1*47##",
            "*#4*48*0*0245##",
            "*#4*48*14*0220*2##",
            "*#4*48*19*5*1##",
            "*4*0*48##",
        ):
            await _feed(frame)

        ent_reg = er.async_get(hass)
        z47_eid = ent_reg.async_get_entity_id("climate", DOMAIN, f"{mac}-4-47")
        z48_eid = ent_reg.async_get_entity_id("climate", DOMAIN, f"{mac}-4-48")
        assert z47_eid is not None and z48_eid is not None

        area_reg = ar.async_get(hass)
        dev_reg = dr.async_get(hass)
        living_area = area_reg.async_create("Living Area")
        for eid in (z47_eid, z48_eid):
            reg_entry = ent_reg.async_get(eid)
            assert reg_entry is not None and reg_entry.device_id is not None
            dev_reg.async_update_device(reg_entry.device_id, area_id=living_area.id)
        await hass.async_block_till_done()

        st47 = hass.states.get(z47_eid)
        st48 = hass.states.get(z48_eid)
        assert st47 is not None and st48 is not None
        assert not (st47.attributes["supported_features"] & ClimateEntityFeature.FAN_MODE)
        assert "fan_mode" not in st47.attributes
        assert st48.attributes["supported_features"] & ClimateEntityFeature.FAN_MODE
        assert st48.attributes["fan_mode"] == "auto"

        # 1. Explicit entity_id call in winter raises ServiceNotSupported and sends nothing.
        sent.clear()
        with pytest.raises(ServiceNotSupported):
            await hass.services.async_call(
                "climate",
                "set_fan_mode",
                {"entity_id": z47_eid, "fan_mode": "low"},
                blocking=True,
            )
        assert sent == []

        # 2. Area-wide climate.set_fan_mode skips winter Zone 47 cleanly and drives Zone 48 only.
        await hass.services.async_call(
            "climate",
            "set_fan_mode",
            {"area_id": living_area.id, "fan_mode": "low"},
            blocking=True,
        )
        assert sent == ["*#4*48*#11*1##"]

        # 3. Winter scene snapshot & replay (reproduce_state) succeeds without raising or writing #11.
        sent.clear()
        await async_reproduce_states(hass, [st47])
        await hass.async_block_till_done()
        assert not any("*#11*" in frame for frame in sent)

        # 4. Switch Zone 47 to cooling: FAN_MODE appears and HA service call writes *#4*47*#11*1##.
        sent.clear()
        await _feed("*4*0*47##")
        st47_summer = hass.states.get(z47_eid)
        assert st47_summer is not None
        assert st47_summer.attributes["supported_features"] & ClimateEntityFeature.FAN_MODE
        assert st47_summer.attributes["fan_mode"] == "auto"

        sent.clear()
        await hass.services.async_call(
            "climate",
            "set_fan_mode",
            {"entity_id": z47_eid, "fan_mode": "low"},
            blocking=True,
        )
        assert sent == ["*#4*47*#11*1##"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
