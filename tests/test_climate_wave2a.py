"""WHO 4 compound identities, controller evidence and zone delivery."""

import asyncio

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import climate, climate_discovery
from custom_components.myhome.const import CONF_STANDALONE_ZONES, DOMAIN
from custom_components.myhome.gateway_events import note_central_unit_report
from custom_components.myhome.legacy_yaml import (
    CONF_MIGRATED_YAML_PLATFORMS,
    _apply_imported_copy,
    canonicalise_imported_platforms,
    migrate_legacy_yaml_to_entry_options,
)
from custom_components.myhome.validate import climate_schema
from custom_components.myhome.where_grammar import zone_number
from tests.conftest import attach_runtime
from tests.test_climate_wave1b_dial_and_dim14 import _feed, _make_gateway, _make_zone
from tests.test_issue_994_four_zone_central import _plant, _sent


@pytest.mark.parametrize("compound_first", [False, True])
@pytest.mark.parametrize("suffix", ["", "#4#01"])
async def test_compound_snapshot_and_routing(hass: HomeAssistant, compound_first: bool, suffix: str) -> None:
    """A migrated #3#1 belongs to neither zone 3 nor zone 1, including on an F422."""
    assert zone_number("4-#3#1") == "#3#1"
    gw = _make_gateway(has_central_unit=False)
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gw.mac}, unique_id=gw.mac)
    entry.add_to_hass(hass)
    runtime = attach_runtime(hass, entry, gw.mac, gw)
    items = ["#3#1", "1", "3"]
    if not compound_first:
        items.reverse()
    cfg = climate_schema({f"key{i}": {"zone": i + suffix, "name": f"Room {i}"} for i in items})
    assert migrate_legacy_yaml_to_entry_options(hass, entry, {"climate": cfg})
    snapshot = entry.options[CONF_MIGRATED_YAML_PLATFORMS]["climate"]
    runtime.platforms["climate"] = {}
    _apply_imported_copy(hass, entry, runtime.platforms)
    for mapping in (cfg, snapshot, runtime.platforms["climate"]):
        for where in items:
            for prefix in ("", "4-"):
                assert mapping[prefix + where + suffix]["zone"] == where + suffix
        assert "31" not in mapping
        if suffix:
            assert not {"1", "3", "#3#1"} & mapping.keys()
        else:
            assert mapping["zone_1"]["name"] == "Room 1"
    created = []
    await climate.async_setup_entry(hass, entry, created.extend)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
    by_where = {entity._where: entity for entity in created}
    assert sorted(by_where) == ["#3#1", "1", "3"]
    slave = by_where["#3#1"]
    assert slave._request_where == f"3{suffix}"
    assert slave._zone_request_number(slave._where) == "3"
    assert slave._device_name == "Room #3#1"
    assert HVACMode.AUTO not in slave.hvac_modes
    for where, temp in [("3", "0215"), ("#3#1", "0190")]:
        async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNEvent.parse(f"*#4*{where}{suffix}*14*{temp}*1##"))
    await hass.async_block_till_done()
    _feed(slave, f"*#4*#3#2{suffix}*14*0260*1##")
    assert slave.target_temperature == 19
    assert by_where["3"].target_temperature == 21.5
    assert by_where["1"].target_temperature is None
    assert len(created) == 3
    await slave.async_set_temperature(temperature=22)
    await slave.async_set_hvac_mode(HVACMode.OFF)
    assert _sent(gw) == ([] if suffix else ["*#4*3*#14*0220*3##", "*4*303*3##"])


def test_old_snapshot_alias_is_not_replayed() -> None:
    compound = {"zone": "#3#1", "interface": "01"}
    old = {"climate": {"1#4#01": compound, "#3#1#4#01": compound, "zone_1": {"zone": "#3#1"}}}
    migrated, notes = canonicalise_imported_platforms(old)
    assert migrated == {"climate": {"#3#1#4#01": compound}}
    assert len(notes) == 2


async def test_bare_telemetry_for_only_compound(hass: HomeAssistant) -> None:
    gw, zones = await _plant(hass, {"probe": {"zone": "#3#1"}})
    for raw in ("*#4*3*0*0199##", "*#4*3*12*0200*3##"):
        async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNEvent.parse(raw))
    assert zones["#3#1"].current_temperature == 19.9
    assert zones["#3#1"].target_temperature == 20
    assert not gw.has_central_unit


@pytest.mark.parametrize(("masters", "zone", "mixed"), [
    (["1"], "3", False),
    (["1", "21"], "22", False),
    (["1", "21"], "4", True),
])
async def test_candidate_until_attributed(
    hass: HomeAssistant, masters: list[str], zone: str, mixed: bool
) -> None:
    gw = _make_gateway(has_central_unit=mixed)
    probe = _make_zone(hass, where=zone, gateway=gw)
    _feed(probe, f"*#4*{zone}*14*0200*3##")
    for master in masters:
        _make_zone(hass, where=f"#0#{master}", gateway=gw)
    assert gw.has_central_unit is mixed
    assert probe._slave_controller is None
    with pytest.raises(ServiceValidationError) as caught:
        await probe.async_set_hvac_mode(HVACMode.AUTO)
    assert caught.value.translation_key == "four_zone_candidate_auto"
    assert caught.value.translation_placeholders["controller"] == ("#0#21" if zone == "22" else "#0#1")
    gw.send.assert_not_awaited()
    _feed(probe, f"*4*110*#{zone}##")
    await probe.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gw) == [f"*4*311*#{zone}##"]


@pytest.mark.parametrize("option", [True, False])
async def test_explicit_standalone_wins(hass: HomeAssistant, option: bool) -> None:
    gw, zones = await _plant(
        hass, {"cu": {"zone": "#0#1"}, "probe": {"zone": "3", **({} if option else {"standalone": True})}},
        options={CONF_STANDALONE_ZONES: ["3"]} if option else {},
    )
    zone = zones["3"]
    _feed(zone, "*#4*3*14*0200*3##", "*4*110*#3#1##")
    assert zone._slave_controller is None
    await zone.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gw) == ["*#4*3*#14*0200*3##"]


async def test_late_confirmation_after_restore_is_bus_local(hass: HomeAssistant) -> None:
    gw = _make_gateway(has_central_unit=True)
    zone = _make_zone(hass, where="3", gateway=gw)
    _make_zone(hass, where="#0#1", gateway=gw)
    await zone.async_restore_last_state(State("climate.test", "auto", {"temperature": 19.0}))
    assert zone.hvac_mode == HVACMode.AUTO
    _feed(zone, "*4*110*#3#1#4#01##", "*#4*#3#1*#14*0220*1##")
    assert zone._slave_controller is None
    _feed(zone, "*#4*#3#1*14*0200*1##")
    assert zone._slave_controller == "1"
    assert HVACMode.AUTO not in zone.hvac_modes and zone.hvac_mode != HVACMode.AUTO
    sub = _make_zone(hass, where="3", gateway=gw, interface="01")
    assert sub._slave_controller is None
    assert HVACMode.AUTO in sub.hvac_modes
    with pytest.raises(ServiceValidationError) as exc:
        await zone.async_set_hvac_mode(HVACMode.AUTO)
    assert exc.value.translation_key == "four_zone_slave_auto"
    nack = asyncio.get_running_loop().create_future()
    nack._gateway_nack = True
    nack.cancel()
    gw.send.return_value = nack
    with pytest.raises(HomeAssistantError):
        await zone.async_set_temperature(temperature=21)
    assert _sent(gw) == ["*#4*3*#14*0210*3##"]
    assert zone._pending_dim12_echo is None and zone._standalone_detected


async def test_integrated_master_yaml_opt_out(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    gw, zones = await _plant(hass, {"probe": {"zone": "1"}, "cu": {"zone": "#0#1"}})
    assert set(zones) == {"#0#1", "1"}
    assert "integrated master of #0#1" in caplog.text
    for call in (zones["1"].async_set_temperature(temperature=21), zones["1"].async_set_hvac_mode(HVACMode.OFF)):
        with pytest.raises(ServiceValidationError) as exc:
            await call
        assert exc.value.translation_key == "four_zone_master_write"
    gw.send.assert_not_awaited()


@pytest.mark.parametrize("central", [True, False])
@pytest.mark.parametrize("result", ["ack", "nack", "queue", "in_flight", "error", "cancel", "no_answer", "caller"])
async def test_auto_delivery_outcomes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    central: bool, result: str,
) -> None:
    gw = _make_gateway(has_central_unit=central)
    zone = _make_zone(hass, where="5", gateway=gw)
    _feed(zone, "*#4*5*14*0200*3##")
    pending = asyncio.get_running_loop().create_future()
    gw.send.return_value = pending
    gw.command_in_flight.return_value = result == "in_flight"
    monkeypatch.setattr(climate, "SETPOINT_DELIVERY_TIMEOUT", 1 if result == "caller" else 0)
    if result == "ack":
        pending.set_result(1.0)
    if result == "error":
        pending.set_exception(ConnectionError("lost socket"))
    if result in ("nack", "cancel", "no_answer"):
        pending._no_answer = result == "no_answer"
        pending._gateway_nack = result == "nack"
        pending.cancel()
    task = asyncio.create_task(zone.async_set_hvac_mode(HVACMode.AUTO))
    if result == "caller":
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif result == "nack":
        with pytest.raises(HomeAssistantError) as raised:
            await task
        assert raised.value.translation_key == "zone_command_refused"
    else:
        await task
    assert _sent(gw) == ["*4*311*#5##" if central else "*#4*5*#14*0200*3##"]
    assert zone._setpoint_check is None
    assert (zone._pending_dim12_echo is not None) == (result == "ack" and not central)
    assert pending.cancelled() == (result in ("nack", "cancel", "queue", "caller", "no_answer"))
    if result == "in_flight":
        assert "delivery uncertain" in caplog.text
        pending.set_result(1.0)
        assert zone._pending_dim12_echo is None
    if result == "no_answer":
        assert "sent without a reply" in caplog.text
    if result == "queue":
        assert "withdrawn" in caplog.text
    if result == "error":
        assert "lost socket" in caplog.text
    if result == "cancel":
        assert "delivery cancelled" in caplog.text


@pytest.mark.parametrize("nack", [True, False])
async def test_fan_failure_does_not_change_state(hass: HomeAssistant, nack: bool) -> None:
    gw = _make_gateway(has_central_unit=False)
    zone = _make_zone(hass, gateway=gw)
    pending = asyncio.get_running_loop().create_future()
    pending._gateway_nack = nack
    pending.cancel()
    gw.send.return_value = pending
    if nack:
        with pytest.raises(HomeAssistantError):
            await zone.async_set_fan_mode("high")
    else:
        await zone.async_set_fan_mode("high")
    assert zone.fan_mode is None


async def test_setpoint_too_large_for_half_degree_conversion(hass: HomeAssistant) -> None:
    zone = _make_zone(hass, standalone=True)
    with pytest.raises(ServiceValidationError) as exc:
        await zone.async_set_temperature(temperature=1e308)
    assert exc.value.translation_key == "invalid_temperature"


@pytest.mark.parametrize("outcome", ["central", "zone", "unload", "evicted"])
async def test_actuator_first_cold_boot(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """During startup the actuator and newest thermostat frames await a possible #0#N."""
    gw = _make_gateway(has_central_unit=False)
    gw.initial_discovery_pending = True
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gw.mac}, unique_id=gw.mac)
    entry.add_to_hass(hass)
    runtime = attach_runtime(hass, entry, gw.mac, gw)
    runtime.platforms["climate"] = {}
    created = []
    monkeypatch.setattr(climate_discovery, "MASTER_DISCOVERY_GRACE", 0.02)
    await climate.async_setup_entry(hass, entry, created.extend)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
    for raw in ("*#4*1#1*20*1##", "*#4*1*0*0200##", "*#4*1*0*0210##", "*#4*1*60*48##"):
        async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNEvent.parse(raw))
    assert created == []
    if outcome in ("central", "evicted"):
        async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNEvent.parse("*4*1103*#0#1##"))
    if outcome == "evicted":
        await created[0].async_removed_from_registry()
        # A new actuator and a different confirmation slot arrive before the old timer expires.
        for raw in ("*#4*1#2*20*1##", "*#4*1*60*55##"):
            async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNEvent.parse(raw))
        assert len(created) == 1
    if outcome == "unload":
        await entry._async_process_on_unload(hass)
    await hass.async_block_till_done()
    if outcome == "unload":
        assert not created
        return
    if outcome == "evicted":
        assert [z._where for z in created] == ["#0#1", "1"]
        assert created[1].current_temperature is None
        assert created[1].current_humidity == 55
        assert created[1].extra_state_attributes["actuators"] == {"2": "on"}
    else:
        assert [z._where for z in created] == (["#0#1"] if outcome == "central" else ["1"])
    assert created[0].current_temperature == 21
    assert created[0].current_humidity == 48
    assert created[0].extra_state_attributes["actuators"] == {"1": "on"}


@pytest.mark.parametrize("retry_nack", [True, False])
async def test_off_zone_holds_unchanged_setpoint(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, retry_nack: bool
) -> None:
    """An off zone holding the same setpoint before and after the retry teaches no topology."""
    gw = _make_gateway()
    zone = _make_zone(hass, gateway=gw)
    _feed(zone, "*#4*1*14*0210*3##", "*4*303*1##")
    monkeypatch.setattr(climate, "SETPOINT_CONFIRM_TIMEOUT", 0)

    async def read(_command: object) -> None:
        _feed(zone, "*#4*1*14*0210*3##")

    first = asyncio.get_running_loop().create_future()
    first.set_result(1.0)
    retry = asyncio.get_running_loop().create_future()
    if retry_nack:
        retry._gateway_nack = True
        retry.cancel()
    else:
        retry.set_result(2.0)
    gw.send.side_effect = [first, retry]
    gw.send_status_request.side_effect = read
    await zone.async_set_temperature(temperature=21)
    assert _sent(gw) == ["*#4*#1*#14*0210*3##", "*#4*1*#14*0210*3##"]
    assert not zone._standalone_detected
    assert zone._pending_dim12_echo is None


async def test_legacy_fan_delivery(hass: HomeAssistant) -> None:
    gw = _make_gateway(has_central_unit=False)
    zone = _make_zone(hass, gateway=gw)
    await zone.async_set_fan_mode("high")
    assert zone.fan_mode == "high"


async def test_reports_precede_entity_creation(hass: HomeAssistant) -> None:
    gw = _make_gateway(has_central_unit=False)
    for raw in ("*4*1103*#0#1##", "*4*1103*#0#21##", "*4*110*#3#1#4#01##", "*4*110*#23#21##"):
        assert note_central_unit_report(gw, OWNEvent.parse(raw)) == (False, False)
    assert gw.has_central_unit is False
    assert gw.four_zone_topology.masters == {(None, "1"), (None, "21")}
    assert gw.four_zone_topology.slaves == {("01", "1"): {"3"}, (None, "21"): {"23"}}
    zone = _make_zone(hass, where="23", gateway=gw)
    await zone.async_restore_last_state(State("climate.test", "auto", {"temperature": 19.0}))
    assert zone.hvac_mode != HVACMode.AUTO
    assert HVACMode.AUTO not in zone.hvac_modes
    for where, reason in [("3", "four_zone_candidate_auto"), ("23", "four_zone_slave_auto")]:
        with pytest.raises(ServiceValidationError) as exc:
            await _make_zone(hass, where=where, gateway=gw).async_set_hvac_mode(HVACMode.AUTO)
        assert exc.value.translation_key == reason
    direct = _make_zone(hass, where="8", gateway=gw)
    _feed(direct, "*#4*8*14*0200*3##")
    await direct.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gw) == ["*#4*8*#14*0200*3##"]


async def test_3550_evidence_before_restore_resolves_candidate(hass: HomeAssistant) -> None:
    gw = _make_gateway(has_central_unit=False)
    for raw in ("*4*1103*#0#1##", "*4*110*#3##"):
        note_central_unit_report(gw, OWNEvent.parse(raw))
    zone = _make_zone(hass, where="3", gateway=gw)
    await zone.async_restore_last_state(State("climate.test", "heat", {"standalone_detected": True}))
    await zone.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gw) == ["*4*311*#3##"]
