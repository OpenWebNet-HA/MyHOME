"""Tests for declarative OpenWebNet bus exposure (ExposeManager, validation, subentries)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from OWNd.message import (
    OWNAutomationEvent,
    OWNEnergyCommand,
    OWNEnergyEvent,
    OWNHeatingEvent,
    OWNLightingEvent,
    OWNMessage,
)
from OWNd.profiles import F461Profile, H4890Profile, MH202Profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.button import async_setup_entry as button_setup_entry
from custom_components.myhome.config_flow import ExposeSubentryFlowHandler, MyhomeFlowHandler
from custom_components.myhome.config_flow_expose import CONF_EXPOSE_AREA, CONF_EXPOSE_POINT
from custom_components.myhome.const import (
    CONF_BRIGHTNESS_STEP_PCT,
    CONF_BUS_INTERFACE,
    CONF_COOLDOWN,
    CONF_DIMENSION,
    CONF_EXPOSE,
    CONF_MIN_DELTA,
    CONF_PERIODIC_SEND,
    CONF_RESPOND_TO_READ,
    CONF_WHO,
    DOMAIN,
    SUBENTRY_TYPE_EXPOSE,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.diagnostics import async_get_config_entry_diagnostics
from custom_components.myhome.discovery import PlatformDiscovery
from custom_components.myhome.expose import ExposeBinding, ExposeManager
from custom_components.myhome.legacy_yaml import load_legacy_myhome_yaml
from custom_components.myhome.validate import expose_entry_schema, expose_schema, gateway_schema
from custom_components.myhome.where_grammar import (
    diagnose_apl_where,
    encode_apl_where,
    expose_message_where,
    is_probe,
    normalize_expose_where,
    parse_apl_where,
)


def _synthetic_full_injection_profile() -> SimpleNamespace:
    """Synthetic gateway profile with WHO 4 #0 and WHO 18 injection enabled for ExposeManager unit tests.

    Real F461 firmware (``F461Profile``) supports WHO 4 ``#0`` writes but ``bt_supervisione``
    discards WHO 18 reply-form payloads (``supports_who18_response_injection=False``), so tests
    exercising ExposeManager's WHO 18 mechanics use this synthetic profile explicitly.
    """
    return SimpleNamespace(
        model_name="F461",
        supports_dimension_response_injection=False,
        supports_who4_command_injection=True,
        supports_who18_response_injection=True,
    )


def _make_gateway(profile=None, mac: str = "00:03:50:aa:bb:cc"):
    """Build a mock MyHomeGateway with async send and send_status_request."""
    gw = MagicMock()
    gw.mac = mac
    gw.bus_group = mac
    gw.primary_gateway_mac = None
    gw.delegated_whos = set()
    gw.delegated_away_whos = set()
    gw.send = AsyncMock(return_value=True)
    gw.send_status_request = AsyncMock(return_value=True)
    gw.profile = profile if profile is not None else _synthetic_full_injection_profile()
    gw._gateway = SimpleNamespace(profile=gw.profile)
    return gw


def _make_entry(hass: HomeAssistant, gateway=None, expose_list=None, subentries=None):
    """Create a MockConfigEntry with runtime_data initialized for ExposeManager tests."""
    gw = gateway or _make_gateway()
    data = {"mac": gw.mac, "host": "192.168.1.35", "port": 20000}
    if expose_list is not None:
        data[CONF_EXPOSE] = expose_list
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=data,
        unique_id=gw.mac,
        subentries_data=subentries or [],
    )
    entry.add_to_hass(hass)
    entry.runtime_data = MyHOMERuntimeData(
        gateway=gw,
        platforms={},
        entities={},
        expose=list(expose_list or []),
    )
    return entry


# ---------------------------------------------------------------------------
# 1. Grammar & Validation Tests
# ---------------------------------------------------------------------------


def test_where_grammar_probe_and_expose_helpers():
    """Verify 3-digit probe recognition and expose WHERE normalization."""
    # 0ZZ is the group of all probes in zone ZZ, not a probe
    assert is_probe("000") is False
    assert is_probe("001") is False
    assert is_probe("099") is False
    assert is_probe("100") is True
    assert is_probe("101") is True
    assert is_probe("501") is True
    assert is_probe("1") is False
    assert is_probe("99") is False
    assert is_probe("") is False

    assert normalize_expose_where(1, "99") == "99"
    assert normalize_expose_where(1, "   ") == ""
    assert normalize_expose_where(4, "0") == "0"
    assert normalize_expose_where(4, "050") == "050"
    assert normalize_expose_where(4, "#100") == "100"
    assert normalize_expose_where(4, "102") == "102"
    assert normalize_expose_where(18, "51") == "51"
    assert normalize_expose_where(18, "511") == "511"
    assert normalize_expose_where(18, "71#0") == "71#0"
    assert normalize_expose_where(13, None) == ""

    msg = OWNMessage.parse("*1*1000#1*99##")
    assert expose_message_where(msg) == "99"
    assert expose_message_where(SimpleNamespace(who=1, where=None)) == ""
    assert expose_message_where(SimpleNamespace(who="custom", where="51")) == "51"


def test_expose_schema_validation():
    """Validate expose_entry_schema and expose_schema rules and error cases."""
    valid_entries = [
        {
            "who": 1,
            "where": "99",
            "entity_id": "media_player.living_room_tv",
        },
        {
            "who": 1,
            "where": "98",
            "entity_id": "media_player.kitchen_sonos",
            "on_states": ["playing"],
            "turn_on_action": {"action": "media_player.media_play"},
            "turn_off_action": {"action": "media_player.media_pause"},
            "step_up_action": [{"action": "media_player.volume_up"}],
            "step_down_action": [{"action": "media_player.volume_down"}],
            "brightness_step_pct": 15,
        },
        {
            "who": 2,
            "where": "97",
            "entity_id": "cover.pergola_somfy",
        },
        {
            "who": 4,
            "where": "100",
            "entity_id": "sensor.weather_station_outdoor_temperature",
            "cooldown": 30,
            "min_delta": 0.1,
            "periodic_send": 900,
        },
        {
            "who": 18,
            "where": "51",
            "dimension": 113,
            "entity_id": "sensor.p1_meter_active_power",
            "cooldown": 5,
            "min_delta": 25,
        },
        {
            "who": 13,
            "periodic_send": 3600,
            "respond_to_read": True,
        },
    ]
    validated = expose_schema(valid_entries)
    assert len(validated) == 6
    assert validated[3]["where"] == "100"
    assert validated[5]["who"] == 13
    assert expose_schema({}) == []

    with pytest.raises(vol.Invalid, match="must be a list of bindings or a mapping"):
        expose_schema("not_a_list_or_dict")

    # Duplicate (who, where, dimension) rejected
    with pytest.raises(vol.Invalid, match="Duplicate expose binding"):
        expose_schema(
            [
                {"who": 1, "where": "99", "entity_id": "switch.a"},
                {"who": 1, "where": "99", "entity_id": "switch.b"},
            ]
        )

    # WHO=1 missing where
    with pytest.raises(vol.Invalid, match="requires a non-empty 'where'"):
        expose_entry_schema({"who": 1, "entity_id": "light.test"})

    # WHO=4 missing entity_id
    with pytest.raises(vol.Invalid, match="requires 'entity_id'"):
        expose_entry_schema({"who": 4, "where": "100"})

    # WHO=1 missing entity_id
    with pytest.raises(vol.Invalid, match="requires 'entity_id'"):
        expose_entry_schema({"who": 1, "where": "99"})

    # WHO=1 invalid dimension
    with pytest.raises(vol.Invalid, match="does not support 'dimension'"):
        expose_entry_schema({"who": 1, "where": "99", "entity_id": "light.test", "dimension": 1})

    # WHO=1 invalid WHERE
    with pytest.raises(vol.Invalid, match="point-to-point actuator address"):
        expose_entry_schema({"who": 1, "where": "0", "entity_id": "light.test"})

    # WHO=4 invalid WHERE (all-probes 0 / zone all-probes 001..099 / central #Z not a probe)
    for bad_w4 in ("0", "001", "050", "#1", "#50"):
        with pytest.raises(vol.Invalid, match="must be a probe address"):
            expose_entry_schema({"who": 4, "where": bad_w4, "entity_id": "sensor.temp"})

    # WHO=4 valid zone master probe WHERE 1..99 (required for bt_termo #0 writes)
    for ok_w4 in ("1", "50", "99"):
        assert (
            expose_entry_schema({"who": 4, "where": ok_w4, "entity_id": "sensor.temp"})["where"]
            == ok_w4
        )

    # WHO=4 invalid dimension
    with pytest.raises(vol.Invalid, match="supports only dimension 0"):
        expose_entry_schema(
            {"who": 4, "where": "100", "dimension": 14, "entity_id": "sensor.temp"}
        )

    # WHO=18 missing dimension
    with pytest.raises(vol.Invalid, match="requires 'dimension'"):
        expose_entry_schema({"who": 18, "where": "51", "entity_id": "sensor.power"})

    # WHO=18 invalid dimension
    with pytest.raises(vol.Invalid, match="dimension must be one of"):
        expose_entry_schema(
            {"who": 18, "where": "51", "dimension": 99, "entity_id": "sensor.power"}
        )

    # WHO=18 invalid WHERE
    with pytest.raises(vol.Invalid, match="must be '5N'"):
        expose_entry_schema(
            {"who": 18, "where": "12", "dimension": 113, "entity_id": "sensor.power"}
        )

    # WHO=13 invalid dimension
    with pytest.raises(vol.Invalid, match="dimension must be one of"):
        expose_entry_schema({"who": 13, "dimension": 99})

    # WHO=13 non-empty WHERE rejected
    with pytest.raises(vol.Invalid, match="does not take a 'where' address"):
        expose_entry_schema({"who": 13, "where": "1", "dimension": 22})

    # gateway_schema accepts CONF_EXPOSE
    gw_cfg = gateway_schema(
        {
            "mac": "00:03:50:aa:bb:cc",
            "expose": [{"who": 13, "dimension": 22}],
        }
    )
    assert len(gw_cfg[CONF_EXPOSE]) == 1


def test_apl_where_encode_parse_and_diagnose():
    """Verify A/PL encoding, round-trip parsing, diagnostics hints, and YAML error guidance (#969)."""
    # Exact 6-row Discussion #969 table
    assert encode_apl_where(8, 8) == "88"
    assert encode_apl_where(0, 8) == "08"
    assert encode_apl_where(8, 12) == "0812"
    assert encode_apl_where(0, 12) == "0012"
    assert encode_apl_where(10, 8) == "1008"
    assert encode_apl_where(10, 12) == "1012"

    # Optional F422 local-bus interface encoding (01..09 and 11..15)
    assert encode_apl_where(8, 8, "01") == "88#4#01"
    assert encode_apl_where(8, 12, 1) == "0812#4#01"
    assert encode_apl_where(0, 8, "09") == "08#4#09"
    assert encode_apl_where(0, 8, "11") == "08#4#11"
    assert encode_apl_where(10, 12, "15") == "1012#4#15"
    assert encode_apl_where(8, 8, "") == "88"
    assert encode_apl_where(8, 8, None) == "88"

    # Exhaustive 165-pair (A=0..10, PL=1..15) round-trip across all valid F422 interfaces
    all_valid_ifaces = (
        None,
        *(f"{i:02d}" for i in range(1, 10)),
        *(f"{i:02d}" for i in range(11, 16)),
    )
    for iface in all_valid_ifaces:
        for a in range(11):
            for pl in range(1, 16):
                encoded = encode_apl_where(a, pl, iface)
                assert parse_apl_where(encoded) == (a, pl, iface)
                assert diagnose_apl_where(encoded) is None
                validated = expose_entry_schema(
                    {"who": 1, "where": encoded, "entity_id": "light.t"}
                )
                assert validated["where"] == encoded

    # Invalid bounds in encode_apl_where (including non-spec 00 and 10)
    for bad_a in (-1, 11, True, "8"):
        with pytest.raises(ValueError):
            encode_apl_where(bad_a, 1)  # type: ignore[arg-type]
    for bad_pl in (0, 16, False, "8"):
        with pytest.raises(ValueError):
            encode_apl_where(1, bad_pl)  # type: ignore[arg-type]
    for bad_if in (-1, 0, 10, 16, "00", "10", "16", "abc", True, 1.5):
        with pytest.raises(ValueError):
            encode_apl_where(8, 8, bad_if)  # type: ignore[arg-type]

    # parse_apl_where handles 0008 normalization target and rejects non-APL inputs
    assert parse_apl_where("0008") == (0, 8, None)
    assert parse_apl_where("0008#4#01") == (0, 8, "01")
    for non_apl in (
        "0808",
        "812",
        "#1",
        "0",
        "88#4#00",
        "88#4#10",
        "88#4#1",
        "",
        None,
    ):
        assert parse_apl_where(non_apl) is None

    # diagnose_apl_where covers every mistake class
    assert diagnose_apl_where("") is None
    assert diagnose_apl_where("88") is None
    assert diagnose_apl_where("0008") is None
    assert diagnose_apl_where("0808") == (
        "invalid_where_use_2_digits",
        {"raw": "0808", "suggested": "88", "area": "8", "point": "8"},
    )
    assert diagnose_apl_where("0808#4#01") == (
        "invalid_where_use_2_digits",
        {"raw": "0808#4#01", "suggested": "88#4#01", "area": "8", "point": "8"},
    )
    assert diagnose_apl_where("812") == (
        "invalid_where_use_4_digits",
        {"raw": "812", "suggested": "0812", "area": "8", "point": "12"},
    )
    assert diagnose_apl_where("012") == (
        "invalid_where_use_4_digits",
        {"raw": "012", "suggested": "0012", "area": "0", "point": "12"},
    )
    assert diagnose_apl_where("108") == (
        "invalid_where_use_4_digits",
        {"raw": "108", "suggested": "1008", "area": "10", "point": "8"},
    )
    assert diagnose_apl_where("812#4#02") == (
        "invalid_where_use_4_digits",
        {"raw": "812#4#02", "suggested": "0812#4#02", "area": "8", "point": "12"},
    )
    for pl0 in ("80", "0800", "1000"):
        assert diagnose_apl_where(pl0) == ("invalid_where_pl_zero", {"raw": pl0})
    for out_of_range in ("1105", "0816"):
        assert diagnose_apl_where(out_of_range) == (
            "invalid_where_apl_range",
            {"raw": out_of_range},
        )
    for scope in ("0", "00", "5", "100", "#1", "#1#4#01", "#1#3", "0#4#01", "5#4#01"):
        assert diagnose_apl_where(scope) == ("invalid_where_group_or_scope", {})
    for bad_if_str in (
        "88#4#1",
        "88#4#00",
        "88#4#10",
        "0808#4#00",
        "812#4#10",
        "88#4#16",
        "88#3",
        "88#4#0١",
    ):
        assert diagnose_apl_where(bad_if_str) == ("invalid_where_interface", {})
    for bad_apl in (
        "abc",
        "foo#bar",
        "foo#4#01",
        "*1*1*88##",
        "*1*1*88#4#01##",
        "#bad",
        "#1#bad",
        "12345",
        "899",
        "00016",
        "000088",
        "001012",
        "²",
        "1²",
        "1²#4#01",
        "¹²",
        "001²",
        "１２",
        "０８１２",
    ):
        assert parse_apl_where(bad_apl) is None
        assert diagnose_apl_where(bad_apl) == ("invalid_where_apl", {})

    # Unicode superscript & non-ASCII digits in is_probe / normalize_expose_where never crash or match
    from custom_components.myhome.where_grammar import (
        canonical_point_spelling,
        is_probe,
        normalize_expose_where,
    )

    for non_ascii_probe in ("1²", "¹²³", "１０５", "10٥", "5٠"):
        assert is_probe(non_ascii_probe) is False
    assert canonical_point_spelling("000²") == "000²"
    assert canonical_point_spelling("000４") == "000４"
    assert normalize_expose_where(1, "001²") == "001²"
    assert normalize_expose_where(4, "1²") == "1²"

    # YAML expose_entry_schema rejects 0016..0099, 001012, 000088 (no silent mutation) & non-ASCII
    for corrupt_candidate in (
        "0016",
        "0088",
        "0099",
        "0088#4#01",
        "00016",
        "000088",
        "001012",
        "1²",
        "¹²",
        "001²",
        "１２",
        "０８１２",
        "88#4#0١",
    ):
        with pytest.raises(vol.Invalid, match="point-to-point actuator address"):
            expose_entry_schema(
                {"who": 1, "where": corrupt_candidate, "entity_id": "light.t"}
            )
    for bad_w4 in ("1²", "5٠", "１０５"):
        with pytest.raises(vol.Invalid, match="probe address"):
            expose_entry_schema({"who": 4, "where": bad_w4, "entity_id": "sensor.t"})
    for bad_w18 in ("51٠", "51#٠", "５１", "1²"):
        with pytest.raises(vol.Invalid, match="WHO=18 expose 'where'"):
            expose_entry_schema(
                {"who": 18, "where": bad_w18, "dimension": 113, "entity_id": "sensor.p"}
            )
    for bad_dim_ascii in ("²", "０", "１１３"):
        with pytest.raises(vol.Invalid, match="expected an integer"):
            expose_entry_schema(
                {"who": 18, "where": "51", "dimension": bad_dim_ascii, "entity_id": "sensor.p"}
            )

    # YAML expose_entry_schema includes targeted hints on point-to-point errors
    with pytest.raises(vol.Invalid, match="use '88'"):
        expose_entry_schema({"who": 1, "where": "0808", "entity_id": "light.t"})
    with pytest.raises(vol.Invalid, match="use '0812'"):
        expose_entry_schema({"who": 1, "where": "812", "entity_id": "light.t"})
    with pytest.raises(vol.Invalid, match="PL=0 is invalid"):
        expose_entry_schema({"who": 1, "where": "80", "entity_id": "light.t"})
    for bad_yaml_iface in ("88#4#1", "88#4#00", "88#4#10", "0808#4#00", "812#4#10"):
        with pytest.raises(vol.Invalid, match="#4#01\\.\\.#4#09 or #4#11\\.\\.#4#15"):
            expose_entry_schema(
                {"who": 1, "where": bad_yaml_iface, "entity_id": "light.t"}
            )


# ---------------------------------------------------------------------------
# 2. Scenario 1: Unpopulated Wall Switch Toggling Non-SCS Device (WHO=1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario1_wall_switch_toggles_tv_with_led_feedback(hass: HomeAssistant):
    """Test *1*1000#1*99## and *1*1000#0*99## toggling TV and syncing LED feedback."""
    hass.states.async_set("media_player.living_room_tv", "off")
    calls = []

    async def _record_call(call):
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("media_player", "turn_on", _record_call)
    hass.services.async_register("media_player", "turn_off", _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "99",
                "entity_id": "media_player.living_room_tv",
                "cooldown": 0,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # Initial sync puts *1*0*99## on low-priority queue
    await mgr.async_sync_all()
    assert any(
        str(call.args[0]) == "*1*0*99##" for call in gw.send_status_request.call_args_list
    )
    gw.send.reset_mock()
    gw.send_status_request.reset_mock()

    # Physical button press ON via Command Translation (*1*1000#1*99##)
    msg_on = OWNMessage.parse("*1*1000#1*99##")
    assert isinstance(msg_on, OWNLightingEvent)
    await mgr.handle_bus_message(msg_on)

    # Virtual actuator immediately confirms ON on the bus (*1*1*99##) via high-priority send()
    sent_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*1*1*99##" in sent_frames
    assert calls == [("media_player", "turn_on", {"entity_id": "media_player.living_room_tv"})]

    # Echo guard: the gateway loops back our own *1*1*99## frame -> must NOT re-trigger turn_on
    calls.clear()
    gw.send.reset_mock()
    echo_msg = OWNMessage.parse("*1*1*99##")
    await mgr.handle_bus_message(echo_msg)
    assert calls == []

    # Physical button press OFF via Command Translation (*1*1000#0*99##)
    msg_off = OWNMessage.parse("*1*1000#0*99##")
    await mgr.handle_bus_message(msg_off)
    sent_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*1*0*99##" in sent_frames
    assert calls == [("media_player", "turn_off", {"entity_id": "media_player.living_room_tv"})]

    # External state change in HA (TV turned on by Apple TV remote) updates wall LED
    gw.send.reset_mock()
    gw.send_status_request.reset_mock()
    hass.states.async_set("media_player.living_room_tv", "playing")
    await hass.async_block_till_done()

    status_frames = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert "*1*1*99##" in status_frames

    # Bus status query *#1*99## replies on high-priority queue
    gw.send.reset_mock()
    query_msg = OWNMessage.parse("*#1*99##")
    await mgr.handle_bus_message(query_msg)
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*1*1*99##"]

    await mgr.async_stop()


# ---------------------------------------------------------------------------
# 3. Scenario 2: Dimmer Wall Button with Custom Actions & Step Up/Down
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario2_dimmer_button_sonos_custom_actions(hass: HomeAssistant):
    """Test custom actions, on_states, and step_up/step_down on *1*1000#30*98##."""
    hass.states.async_set("media_player.kitchen_sonos", "paused", {"volume_level": 0.4})
    calls = []

    async def _record_call(call):
        calls.append((call.domain, call.service, dict(call.data)))

    for svc in ("media_play", "media_pause", "volume_up", "volume_down"):
        hass.services.async_register("media_player", svc, _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "98",
                "entity_id": "media_player.kitchen_sonos",
                "on_states": ["playing"],
                "turn_on_action": {
                    "action": "media_player.media_play",
                    "target": {"entity_id": "media_player.kitchen_sonos"},
                },
                "turn_off_action": {
                    "action": "media_player.media_pause",
                    "target": {"entity_id": "media_player.kitchen_sonos"},
                },
                "step_up_action": {
                    "action": "media_player.volume_up",
                    "target": {"entity_id": "media_player.kitchen_sonos"},
                },
                "step_down_action": {
                    "action": "media_player.volume_down",
                    "target": {"entity_id": "media_player.kitchen_sonos"},
                },
                "cooldown": 0,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # "paused" is not in on_states=["playing"], so initial sync sends OFF (*1*0*98##)
    await mgr.async_sync_all()
    status_frames = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert "*1*0*98##" in status_frames

    # Short press ON (*1*1000#1*98##) runs turn_on_action (media_play)
    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*98##"))
    assert calls[-1][1] == "media_play"

    # Hold up (*1*1000#30*98##) runs step_up_action (volume_up)
    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#30*98##"))
    assert calls[-1][1] == "volume_up"

    # Hold down (*1*1000#31*98##) runs step_down_action (volume_down)
    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#31*98##"))
    assert calls[-1][1] == "volume_down"

    # Short press OFF (*1*1000#0*98##) runs turn_off_action (media_pause)
    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#0*98##"))
    assert calls[-1][1] == "media_pause"

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_who1_light_brightness_levels_and_default_stepping(hass: HomeAssistant):
    """Test WHO=1 virtual dimmer with a Home Assistant light entity (levels 2..10, step, dim query)."""
    hass.states.async_set("light.hue_lamp", "on", {"brightness": 128})
    calls = []

    async def _record_call(call):
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("light", "turn_on", _record_call)
    hass.services.async_register("light", "turn_off", _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "96",
                "entity_id": "light.hue_lamp",
                "brightness_step_pct": 15,
                "cooldown": 0,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # Explicit coarse dimmer preset WHAT 7 (50% on BTicino dimmerLevelTo100 curve) -> light.turn_on(brightness_pct=50)
    await mgr.handle_bus_message(OWNMessage.parse("*1*7*96##"))
    assert calls[-1] == (
        "light",
        "turn_on",
        {"entity_id": "light.hue_lamp", "brightness_pct": 50},
    )

    # Step up without custom action -> light.turn_on(brightness_step_pct=15)
    await mgr.handle_bus_message(OWNMessage.parse("*1*30*96##"))
    assert calls[-1] == (
        "light",
        "turn_on",
        {"entity_id": "light.hue_lamp", "brightness_step_pct": 15},
    )

    # Step down without custom action -> light.turn_on(brightness_step_pct=-15)
    await mgr.handle_bus_message(OWNMessage.parse("*1*31*96##"))
    assert calls[-1] == (
        "light",
        "turn_on",
        {"entity_id": "light.hue_lamp", "brightness_step_pct": -15},
    )

    # Brightness dimension query *#1*96*1## -> replies *#1*96*#1*150*0## (50% -> 100+50=150)
    gw.send.reset_mock()
    await mgr.handle_bus_message(OWNMessage.parse("*#1*96*1##"))
    sent_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert sent_frames == ["*#1*96*#1*150*0##"]

    await mgr.async_stop()


# ---------------------------------------------------------------------------
# 4. Scenario 3: WHO=2 Cover, WHO=4 Probe, WHO=18 Energy Meter, WHO=13 Clock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_who2_virtual_cover_actuator(hass: HomeAssistant):
    """Test WHO=2 virtual cover actuator handling UP/DOWN/STOP, position, and queries."""
    hass.states.async_set("cover.pergola_somfy", "open", {"current_position": 75})
    calls = []

    async def _record_call(call):
        calls.append((call.domain, call.service, dict(call.data)))

    for svc in ("open_cover", "close_cover", "stop_cover", "set_cover_position"):
        hass.services.async_register("cover", svc, _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 2,
                "where": "97",
                "entity_id": "cover.pergola_somfy",
                "cooldown": 0,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # Physical button UP via Command Translation (*2*1000#1*97##)
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#1*97##"))
    assert calls[-1] == ("cover", "open_cover", {"entity_id": "cover.pergola_somfy"})
    assert str(gw.send.call_args_list[-1].args[0]) == "*2*1*97##"
    # Gateway echoes pre-move STOP + UP confirmation on event session -> suppressed (H1)
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#0*97##"))
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#1*97##"))
    assert len(calls) == 1

    # Physical button DOWN (*2*1000#2*97##)
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#2*97##"))
    assert calls[-1] == ("cover", "close_cover", {"entity_id": "cover.pergola_somfy"})
    assert str(gw.send.call_args_list[-1].args[0]) == "*2*2*97##"
    # Gateway echoes pre-move STOP + DOWN confirmation on event session -> suppressed (H1)
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#0*97##"))
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#2*97##"))
    assert len(calls) == 2

    # Physical button STOP (*2*1000#0*97##)
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#0*97##"))
    assert calls[-1] == ("cover", "stop_cover", {"entity_id": "cover.pergola_somfy"})
    assert str(gw.send.call_args_list[-1].args[0]) == "*2*0*97##"

    # Dimension 10 position write (*#2*97*#10*11*40*0*0##) -> set_cover_position(position=40)
    await mgr.handle_bus_message(OWNMessage.parse("*#2*97*#10*11*40*0*0##"))
    assert calls[-1] == (
        "cover",
        "set_cover_position",
        {"entity_id": "cover.pergola_somfy", "position": 40},
    )
    assert str(gw.send.call_args_list[-1].args[0]) == "*#2*97*#11#001*40##"
    # Gateway translates *#2*97*#11#001*40## into *#2*97*#11#001#1*40## on the event session -> suppressed!
    count_before_echo = len(calls)
    await mgr.handle_bus_message(OWNMessage.parse("*#2*97*#11#001#1*40##"))
    assert len(calls) == count_before_echo

    # Dimension 10 query (*#2*97*10##) -> replies with current_position=75 via #11#001 write
    gw.send.reset_mock()
    await mgr.handle_bus_message(OWNMessage.parse("*#2*97*10##"))
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*#2*97*#11#001*75##"]

    # Standard status query (*#2*97##) -> replies *2*0*97## (stopped)
    gw.send.reset_mock()
    await mgr.handle_bus_message(OWNMessage.parse("*#2*97##"))
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*2*0*97##"]

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_who4_virtual_temperature_probe_and_deadband(hass: HomeAssistant):
    """Test WHO=4 virtual temperature probe encoding (+21.5°C, -3.2°C), min_delta, and query."""
    hass.states.async_set("sensor.outdoor_temp", "21.5")
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 4,
                "where": "50",
                "dimension": 0,
                "entity_id": "sensor.outdoor_temp",
                "cooldown": 0,
                "min_delta": 0.2,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()
    await mgr.async_sync_all()

    # Initial sync sends *#4*50*#0*0215## via low-priority queue
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == [
        "*#4*50*#0*0215##"
    ]
    gw.send_status_request.reset_mock()

    # Small fluctuation within min_delta (21.5 -> 21.6, delta 0.1 < 0.2) is suppressed
    hass.states.async_set("sensor.outdoor_temp", "21.6")
    await hass.async_block_till_done()
    assert gw.send_status_request.call_count == 0

    # Larger change (21.5 -> -3.2°C) is encoded with leading '1' -> 1032
    hass.states.async_set("sensor.outdoor_temp", "-3.2")
    await hass.async_block_till_done()
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == [
        "*#4*50*#0*1032##"
    ]

    # Bus query *#4*50*0## replies on high-priority queue with current value (-3.2°C -> 1032)
    gw.send.reset_mock()
    await mgr.handle_bus_message(OWNMessage.parse("*#4*50*0##"))
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*#4*50*#0*1032##"]

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_who18_virtual_energy_meter_and_dim1200_streaming(hass: HomeAssistant):
    """Test WHO=18 virtual energy meter dimensions and Dim 1200 touchscreen streaming handshake."""
    hass.states.async_set("sensor.p1_power", "1450")
    hass.states.async_set("sensor.p1_total_kwh", "12345.4")
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 18,
                "where": "51",
                "dimension": 113,
                "entity_id": "sensor.p1_power",
                "cooldown": 0,
            },
            {
                "who": 18,
                "where": "51",
                "dimension": 51,
                "entity_id": "sensor.p1_total_kwh",
                "cooldown": 0,
            },
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # Query Dimension 113 (*#18*51*113##) -> *#18*51*113*1450##
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*113##"))
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*#18*51*113*1450##"]
    gw.send.reset_mock()

    # Query Dimension 51 (*#18*51*51##) -> *#18*51*51*12345##
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*51##"))
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*#18*51*51*12345##"]
    gw.send.reset_mock()

    # Touchscreen sends Dimension 1200 streaming activation (*#18*51*#1200#1*65##)
    stream_msg = OWNMessage.parse("*#18*51*#1200#1*65##")
    assert isinstance(stream_msg, OWNEnergyCommand)
    assert stream_msg.is_auto_update_command is True
    assert stream_msg.stream_duration == 65
    await mgr.handle_bus_message(stream_msg)

    sent_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*#18*51*1200#1*65##" in sent_frames
    assert "*#18*51*113*1450##" in sent_frames

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_who13_bus_clock_sync(hass: HomeAssistant):
    """Test WHO=13 bus clock synchronization for Dimensions 0, 1, and 22."""
    await hass.config.async_set_time_zone("UTC")
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 13,
                "dimension": 22,
                "respond_to_read": True,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()
    try:
        fixed_dt = datetime(2026, 7, 15, 14, 30, 45, tzinfo=timezone.utc)
        with patch("custom_components.myhome.expose.dt_util.now", return_value=fixed_dt):
            # Initial sync pushes Dimension 22 write frame (*#13**#22*14*30*45*000*03*15*07*2026##)
            await mgr.async_sync_all()
            status_frames = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
            assert status_frames == ["*#13**#22*14*30*45*000*03*15*07*2026##"]

            # Bus query for Dimension 0 (*#13**0##) -> replies with time report frame
            gw.send.reset_mock()
            await mgr.handle_bus_message(OWNMessage.parse("*#13**0##"))
            assert [str(c.args[0]) for c in gw.send.call_args_list] == [
                "*#13**0*14*30*45*000##"
            ]

            # Bus query for Dimension 1 (*#13**1##) -> replies with date report frame
            gw.send.reset_mock()
            await mgr.handle_bus_message(OWNMessage.parse("*#13**1##"))
            assert [str(c.args[0]) for c in gw.send.call_args_list] == [
                "*#13**1*03*15*07*2026##"
            ]

            # When periodic_send=0 (NTP-synced gateway read-only mode), async_sync_all() skips proactive write
            mgr.bindings[0].periodic_send = 0.0
            gw.send_status_request.reset_mock()
            await mgr.async_sync_all()
            assert gw.send_status_request.call_count == 0
    finally:
        await mgr.async_stop()


@pytest.mark.asyncio
async def test_who13_clock_passes_tzinfo_without_zoneinfo_io(hass: HomeAssistant):
    """WHO=13 expose passes a cached tzinfo (never calling ZoneInfo on the event loop) across DST and fractional zones."""
    from homeassistant.util import dt as dt_util

    await hass.config.async_set_time_zone("Europe/Brussels")
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 13,
                "dimension": 22,
                "respond_to_read": True,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()
    try:
        # Summer DST (UTC 14:30:45 -> Europe/Brussels 16:30:45+02:00 -> offset 002)
        fixed_summer_utc = datetime(2026, 7, 15, 14, 30, 45, tzinfo=timezone.utc)
        with (
            patch(
                "OWNd.message.gateway.ZoneInfo",
                side_effect=AssertionError("ZoneInfo must not be called on the event loop"),
            ),
            patch("custom_components.myhome.expose.dt_util.now", return_value=fixed_summer_utc),
        ):
            # 1. async_sync_all (write DIM #22)
            await mgr.async_sync_all()
            assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == [
                "*#13**#22*16*30*45*002*03*15*07*2026##"
            ]

            # 2. Periodic send callback (write DIM #22)
            gw.send_status_request.reset_mock()
            periodic_cb = mgr._make_periodic_callback(mgr.bindings[0])
            await periodic_cb(fixed_summer_utc)
            assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == [
                "*#13**#22*16*30*45*002*03*15*07*2026##"
            ]

            # 3. Bus queries for DIM 0, 1, and 22
            for query, expected in (
                ("*#13**0##", "*#13**0*16*30*45*002##"),
                ("*#13**1##", "*#13**1*03*15*07*2026##"),
                ("*#13**22##", "*#13**22*16*30*45*002*03*15*07*2026##"),
            ):
                gw.send.reset_mock()
                await mgr.handle_bus_message(OWNMessage.parse(query))
                assert [str(c.args[0]) for c in gw.send.call_args_list] == [expected]

            # 4. Non-reply DIM 0 & DIM 1 frames
            frames_s0, _ = mgr._build_frames(
                ExposeBinding(who=13, where="", dimension=0), force=True, is_reply=False
            )
            assert [str(f) for f in frames_s0] == ["*#13**#0*16*30*45*002##"]
            frames_s1, _ = mgr._build_frames(
                ExposeBinding(who=13, where="", dimension=1), force=True, is_reply=False
            )
            assert [str(f) for f in frames_s1] == ["*#13**#1*03*15*07*2026##"]

        # Winter standard time (Europe/Brussels +01:00 -> offset 001)
        fixed_winter_local = datetime(
            2026, 1, 15, 10, 20, 30, tzinfo=dt_util.get_default_time_zone()
        )
        with (
            patch(
                "OWNd.message.gateway.ZoneInfo",
                side_effect=AssertionError("ZoneInfo must not be called on the event loop"),
            ),
            patch("custom_components.myhome.expose.dt_util.now", return_value=fixed_winter_local),
        ):
            frames_win, _ = mgr._build_frames(mgr.bindings[0], force=True, is_reply=False)
            assert [str(f) for f in frames_win] == ["*#13**#22*10*20*30*001*04*15*01*2026##"]

        # Non-whole-hour timezone (Asia/Kolkata, +05:30) degrades cleanly without ZoneInfo I/O
        await hass.config.async_set_time_zone("Asia/Kolkata")
        with (
            patch(
                "OWNd.message.gateway.ZoneInfo",
                side_effect=AssertionError("ZoneInfo must not be called on the event loop"),
            ),
            patch("custom_components.myhome.expose.dt_util.now", return_value=fixed_summer_utc),
        ):
            assert mgr._build_frames(mgr.bindings[0], force=True, is_reply=False) == ([], None)
    finally:
        await mgr.async_stop()


# ---------------------------------------------------------------------------
# 5. Cooldown, Periodic Send, and Gateway Profile Guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trailing_edge_cooldown_coalesces_rapid_updates(hass: HomeAssistant):
    """Verify trailing-edge cooldown sends the first update immediately and coalesces rapid changes."""
    hass.states.async_set("sensor.p1_power", "100")
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 18,
                "where": "51",
                "dimension": 113,
                "entity_id": "sensor.p1_power",
                "cooldown": 10,
                "min_delta": 1,
            }
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # First state change fires immediately
    hass.states.async_set("sensor.p1_power", "200")
    await hass.async_block_till_done()
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == [
        "*#18*51*113*200##"
    ]
    gw.send_status_request.reset_mock()

    # Rapid updates within the 10s cooldown window are deferred to a trailing-edge timer
    hass.states.async_set("sensor.p1_power", "300")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.p1_power", "450")
    await hass.async_block_till_done()
    assert gw.send_status_request.call_count == 0
    assert (18, "51", 113) in mgr._cooldown_unsubs

    await mgr.async_stop()


# ---------------------------------------------------------------------------
# 6. Phantom Entity Prevention in Discovery & Button Platform
# ---------------------------------------------------------------------------


def test_discovery_suppresses_phantom_entities_for_exposed_addresses(hass: HomeAssistant):
    """Verify PlatformDiscovery ignores traffic for exposed virtual addresses while preserving climate zones."""
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "99", "entity_id": "media_player.living_room_tv"},
            {"who": 2, "where": "97", "entity_id": "cover.pergola_somfy"},
            {"who": 4, "where": "100", "dimension": 0, "entity_id": "sensor.outdoor_temp"},
            {"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.p1_power"},
        ],
    )

    mgr = ExposeManager(hass, entry)
    entry.runtime_data.expose_manager = mgr
    entry.runtime_data.platforms["climate"] = {}

    added_lights: list = []

    def _build_dummy(ctx):
        ent = MagicMock()
        ent.unique_id = f"{gw.mac}-{ctx.who}-{ctx.key}"
        ent._poll_on_add = False
        ent.async_on_remove = MagicMock()
        ent.handle_event = MagicMock()
        return ent

    light_disc = PlatformDiscovery(
        hass,
        entry,
        added_lights.extend,
        platform="light",
        who="1",
        event_type=OWNLightingEvent,
        build=_build_dummy,
    )

    # Exposed WHO=1 WHERE=99 must NOT create a phantom light
    light_disc.handle_message(OWNMessage.parse("*1*1*99##"))
    assert len(added_lights) == 0

    # Unexposed WHO=1 WHERE=12 still discovers normally
    light_disc.handle_message(OWNMessage.parse("*1*1*12##"))
    assert len(added_lights) == 1

    # Exposed WHO=2 WHERE=97 must NOT create a phantom cover
    added_covers: list = []
    cover_disc = PlatformDiscovery(
        hass,
        entry,
        added_covers.extend,
        platform="cover",
        who="2",
        event_type=OWNAutomationEvent,
        build=_build_dummy,
    )
    cover_disc.handle_message(OWNMessage.parse("*2*1*97##"))
    assert len(added_covers) == 0

    # Exposed WHO=4 WHERE=000 must NOT create a phantom standalone probe sensor
    added_sensors: list = []
    sensor_disc_4 = PlatformDiscovery(
        hass,
        entry,
        added_sensors.extend,
        platform="sensor",
        who="4",
        event_type=OWNHeatingEvent,
        build=_build_dummy,
    )
    sensor_disc_4.handle_message(OWNMessage.parse("*#4*100*0*0215##"))
    assert len(added_sensors) == 0

    # Exposed WHO=18 WHERE=51 must NOT create a phantom energy sensor
    sensor_disc_18 = PlatformDiscovery(
        hass,
        entry,
        added_sensors.extend,
        platform="sensor",
        who="18",
        event_type=OWNEnergyEvent,
        build=_build_dummy,
    )
    sensor_disc_18.handle_message(OWNMessage.parse("*#18*51*113*1450##"))
    assert len(added_sensors) == 0


@pytest.mark.asyncio
async def test_button_platform_skips_exposed_virtual_actuators(hass: HomeAssistant):
    """Verify button.py does not create lock/unlock or calibration buttons for exposed virtual WHO=1/2 actuators."""
    from homeassistant.helpers import entity_registry as er

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "99", "entity_id": "media_player.living_room_tv"},
            {"who": 2, "where": "97", "entity_id": "cover.pergola_somfy"},
        ],
    )
    mgr = ExposeManager(hass, entry)
    entry.runtime_data.expose_manager = mgr
    entry.runtime_data.platforms["climate"] = {}
    entry.runtime_data.platforms["button"] = {
        "99": {"where": "99", "who": "1", "name": "Virtual TV Switch"},
        "12": {"where": "12", "who": "1", "name": "Physical Relay"},
    }

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gw.mac}-2-97",
        config_entry=entry,
        original_name="Exposed Cover 97",
    )

    added = []
    await button_setup_entry(hass, entry, added.extend)
    # Only physical actuator "12" gets lock/unlock buttons; virtual actuators "99" and "97" are skipped
    button_wheres = {
        getattr(btn, "_where", None)
        for btn in added
        if getattr(btn, "_where", None) is not None
    }
    assert button_wheres == {"12"}


# ---------------------------------------------------------------------------
# 7. Legacy YAML, Subentry Config Flow & Diagnostics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_yaml_loads_expose_section(hass: HomeAssistant, tmp_path):
    """Verify load_legacy_myhome_yaml parses and validates the top-level expose: block."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        """
light:
  office:
    where: '11'
    name: Office Light
    dimmable: false
expose:
  - who: 1
    where: '99'
    entity_id: media_player.living_room_tv
  - who: 4
    where: '100'
    dimension: 0
    entity_id: sensor.outdoor_temp
""",
        encoding="utf-8",
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": "00:03:50:aa:bb:cc", "host": "192.168.1.35", "port": 20000},
        options={"file_path": str(yaml_file)},
        unique_id="00:03:50:aa:bb:cc",
    )
    entry.add_to_hass(hass)

    platforms: dict = {"light": {}}
    expose_list: list = []
    await load_legacy_myhome_yaml(
        hass,
        entry,
        configured_platforms=platforms,
        configured_expose=expose_list,
    )
    assert "11" in platforms["light"]
    assert len(expose_list) == 2
    assert expose_list[0]["where"] == "99"
    assert expose_list[1]["where"] == "100"


@pytest.mark.asyncio
async def test_expose_subentry_flow_and_diagnostics(hass: HomeAssistant):
    """Test ExposeSubentryFlowHandler user/reconfigure steps and diagnostics export."""
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "99", "entity_id": "media_player.living_room_tv"},
        ],
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_1",
                "title": "WHO 1 / WHERE 98 (light.kitchen)",
                "unique_id": None,
                "data": {
                    "who": 1,
                    "where": "98",
                    "entity_id": "light.kitchen",
                    "on_states": ["on", "playing"],
                },
            }
        ],
    )
    hass.states.async_set("media_player.living_room_tv", "on")

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()
    entry.runtime_data.expose_manager = mgr

    # Supported subentry types includes SUBENTRY_TYPE_EXPOSE
    subentry_types = MyhomeFlowHandler.async_get_supported_subentry_types(entry)
    assert SUBENTRY_TYPE_EXPOSE in subentry_types
    assert subentry_types[SUBENTRY_TYPE_EXPOSE] is ExposeSubentryFlowHandler

    # Test ExposeSubentryFlowHandler user step directly
    flow = ExposeSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_EXPOSE)
    flow.context = {"source": "user"}

    form_res = await flow.async_step_user(None)
    assert form_res["type"] == FlowResultType.FORM
    assert form_res["step_id"] == "user"
    assert form_res["last_step"] is False
    assert [getattr(k, "schema", k) for k in form_res["data_schema"].schema] == [CONF_WHO]

    # Validation error branches in Step 1 & Step 2
    bad_who = await flow.async_step_user({CONF_WHO: "not_an_int"})
    assert bad_who["errors"][CONF_WHO] == "invalid_who"

    step_who13 = await flow.async_step_user({CONF_WHO: "13"})
    assert step_who13["type"] == FlowResultType.FORM
    assert step_who13["step_id"] == "who_13"

    bad_dim_str = await flow.async_step_who_13({CONF_DIMENSION: "abc"})
    assert bad_dim_str["errors"][CONF_DIMENSION] == "invalid_dimension"

    bad_who13_dim = await flow.async_step_who_13({CONF_DIMENSION: "99"})
    assert bad_who13_dim["errors"][CONF_DIMENSION] == "invalid_dimension"

    step_who4 = await flow.async_step_user({CONF_WHO: "4"})
    assert step_who4["type"] == FlowResultType.FORM
    assert step_who4["step_id"] == "who_4"

    missing_fields = await flow.async_step_who_4({CONF_DIMENSION: "14"})
    assert missing_fields["errors"]["where"] == "where_required"
    assert missing_fields["errors"]["entity_id"] == "entity_required"
    assert missing_fields["errors"][CONF_DIMENSION] == "invalid_dimension"

    step_who18 = await flow.async_step_user({CONF_WHO: "18"})
    assert step_who18["type"] == FlowResultType.FORM
    assert step_who18["step_id"] == "who_18"

    bad_who18_dim = await flow.async_step_who_18(
        {"where": "51", "entity_id": "sensor.p", CONF_DIMENSION: "99"}
    )
    assert bad_who18_dim["errors"][CONF_DIMENSION] == "invalid_dimension"

    # Field-level WHERE scope error (e.g. WHO=1 with general where="0")
    step_who1 = await flow.async_step_user({CONF_WHO: "1"})
    assert step_who1["type"] == FlowResultType.FORM
    assert step_who1["step_id"] == "who_1"

    bad_scope = await flow.async_step_who_1(
        {
            "where": "0",
            "entity_id": "light.test",
            "attribute": "brightness",
            "on_states": "on, playing",
            "value_template": "{{ value }}",
        }
    )
    assert bad_scope["errors"]["where"] == "invalid_where_group_or_scope"

    # Submitting duplicate binding (WHO=1 WHERE=99 already in entry) returns already_configured
    dup_res = await flow.async_step_who_1(
        {
            "where": "99",
            "entity_id": "switch.other",
            CONF_COOLDOWN: 0,
            CONF_PERIODIC_SEND: 0,
            CONF_RESPOND_TO_READ: True,
            CONF_BRIGHTNESS_STEP_PCT: 10,
        }
    )
    assert dup_res["type"] == FlowResultType.FORM
    assert dup_res["errors"]["base"] == "already_configured"

    # Submitting valid WHO=13 clock binding succeeds
    with patch.object(hass.config_entries, "async_schedule_reload"):
        clock_step = await flow.async_step_user({CONF_WHO: "13"})
        assert clock_step["step_id"] == "who_13"
        clock_res = await flow.async_step_who_13(
            {
                CONF_DIMENSION: "22",
                CONF_PERIODIC_SEND: 3600,
                CONF_RESPOND_TO_READ: True,
            }
        )
    assert clock_res["type"] == FlowResultType.CREATE_ENTRY
    assert "Bus Clock Sync" in clock_res["title"]

    # On F461 (#0-only bt_termo), 3-digit probe WHERE="100" is rejected in the UI flow
    bad_probe_res = await flow.async_step_who_4(
        {
            "where": "100",
            CONF_DIMENSION: 0,
            "entity_id": "sensor.outdoor_temp",
            CONF_COOLDOWN: 30,
            CONF_MIN_DELTA: 0.1,
            CONF_PERIODIC_SEND: 900,
            CONF_RESPOND_TO_READ: True,
        }
    )
    assert bad_probe_res["type"] == FlowResultType.FORM
    assert bad_probe_res["errors"]["where"] == "who4_probe_where_unsupported"

    # Submitting valid WHO=4 master-probe binding (WHERE="50") succeeds on F461
    with patch.object(hass.config_entries, "async_schedule_reload") as mock_reload:
        ok_res = await flow.async_step_who_4(
            {
                "where": "50",
                CONF_DIMENSION: 0,
                "entity_id": "sensor.outdoor_temp",
                CONF_COOLDOWN: 30,
                CONF_MIN_DELTA: 0.1,
                CONF_PERIODIC_SEND: 900,
                CONF_RESPOND_TO_READ: True,
            }
        )
        assert mock_reload.called
    assert ok_res["type"] == FlowResultType.CREATE_ENTRY
    assert ok_res["data"]["who"] == 4
    assert ok_res["data"]["where"] == "50"
    assert ok_res["data"]["dimension"] == 0

    # Reconfigure step on existing subentry "sub_1" (WHO=1, WHERE="98")
    flow.context = {"source": "reconfigure", "subentry_id": "sub_1"}
    reconf_form = await flow.async_step_reconfigure(None)
    assert reconf_form["type"] == FlowResultType.FORM
    assert reconf_form["step_id"] == "reconfigure"
    assert reconf_form["last_step"] is False

    reconf_step2 = await flow.async_step_reconfigure({CONF_WHO: "1"})
    assert reconf_step2["type"] == FlowResultType.FORM
    assert reconf_step2["step_id"] == "who_1"
    assert reconf_step2["last_step"] is True
    step2_keys = {getattr(k, "schema", k): k for k in reconf_step2["data_schema"].schema}
    assert step2_keys[CONF_EXPOSE_AREA].description == {"suggested_value": "9"}
    assert step2_keys[CONF_EXPOSE_POINT].description == {"suggested_value": "8"}
    assert step2_keys[CONF_BUS_INTERFACE].description == {"suggested_value": "none"}
    assert step2_keys["where"].description == {"suggested_value": ""}

    # Reconfigure with validation error re-renders form with user_input merged
    reconf_err = await flow.async_step_who_1(
        {"where": "", "entity_id": "light.kitchen"}
    )
    assert reconf_err["type"] == FlowResultType.FORM
    assert reconf_err["errors"][CONF_EXPOSE_AREA] == "area_required"
    assert reconf_err["errors"][CONF_EXPOSE_POINT] == "point_required"

    # Reconfigure keeping same (who=1, where="98") is allowed via exclude_subentry_id
    with patch.object(hass.config_entries, "async_schedule_reload"):
        reconf_ok = await flow.async_step_who_1(
            {
                CONF_EXPOSE_AREA: "9",
                CONF_EXPOSE_POINT: "8",
                CONF_BUS_INTERFACE: "none",
                "entity_id": "light.kitchen",
                CONF_COOLDOWN: 2,
                CONF_PERIODIC_SEND: 0,
                CONF_RESPOND_TO_READ: True,
                CONF_BRIGHTNESS_STEP_PCT: 15,
            }
        )
    assert reconf_ok["type"] == FlowResultType.ABORT
    assert reconf_ok["reason"] == "reconfigure_successful"
    assert entry.subentries["sub_1"].data["where"] == "98"
    assert CONF_EXPOSE_AREA not in entry.subentries["sub_1"].data
    assert CONF_EXPOSE_POINT not in entry.subentries["sub_1"].data
    assert CONF_BUS_INTERFACE not in entry.subentries["sub_1"].data

    # Diagnostics includes expose telemetry with anonymized entity_id and redacted subentry_id
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert "expose" in diag
    assert len(diag["expose"]) == 2
    assert diag["expose"][0]["who"] == 1
    assert diag["expose"][0]["where"] == "99"
    assert diag["expose"][0]["entity_id"] == "media_player.exposed_who1_99"
    assert diag["expose"][0]["subentry_id"] is None
    assert diag["expose"][0]["current_ha_state"] == "on"
    assert diag["expose"][1]["who"] == 1
    assert diag["expose"][1]["where"] == "98"
    assert diag["expose"][1]["entity_id"] == "light.exposed_who1_98"
    assert diag["expose"][1]["subentry_id"] == "**REDACTED**"
    diag_repr = repr(diag["expose"])
    assert "living_room_tv" not in diag_repr
    assert "kitchen" not in diag_repr
    assert "sub_1" not in diag_repr

    # Direct ExposeBinding diagnostics edge cases (entity_id=None and empty where)
    clock_binding = ExposeBinding(who=13, where="", entity_id=None, source="subentry", subentry_id="sub_clock")
    assert clock_binding.as_diagnostics_dict(hass)["entity_id"] is None
    assert clock_binding.as_diagnostics_dict(hass)["subentry_id"] == "**REDACTED**"
    empty_where_binding = ExposeBinding(who=13, where="", entity_id="sensor.private_clock", source="yaml")
    assert empty_where_binding.as_diagnostics_dict(hass)["entity_id"] == "sensor.exposed_who13"
    assert empty_where_binding.as_diagnostics_dict(hass)["subentry_id"] is None

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_expose_templates_attributes_defaults_and_unit_scaling(hass: HomeAssistant):
    """Test value_template, attribute extraction, unavailable default fallback, and WHO=18 kW/kWh scaling."""
    hass.states.async_set("sensor.grid_kw", "2.35", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.month_kwh", "120.5", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.partial_month_wh", "4500")
    hass.states.async_set("sensor.partial_day_wh", "890")
    hass.states.async_set("sensor.unavailable_temp", "unavailable")
    hass.states.async_set("climate.nest", "heat", {"current_temperature": 22.4})

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 18,
                "where": "51",
                "dimension": 113,
                "entity_id": "sensor.grid_kw",
                "cooldown": 0,
            },
            {
                "who": 18,
                "where": "51",
                "dimension": 52,
                "entity_id": "sensor.month_kwh",
                "cooldown": 0,
            },
            {
                "who": 18,
                "where": "51",
                "dimension": 53,
                "entity_id": "sensor.partial_month_wh",
                "cooldown": 0,
            },
            {
                "who": 18,
                "where": "51",
                "dimension": 54,
                "entity_id": "sensor.partial_day_wh",
                "cooldown": 0,
            },
            {
                "who": 4,
                "where": "51",
                "entity_id": "sensor.unavailable_temp",
                "default": 19.5,
                "cooldown": 0,
            },
            {
                "who": 4,
                "where": "52",
                "entity_id": "climate.nest",
                "attribute": "current_temperature",
                "value_template": "{{ (value | float) - 0.4 }}",
                "cooldown": 0,
            },
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()
    await mgr.async_sync_all()

    sent = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert "*#18*51*113*2350##" in sent
    assert "*#18*51*52*120500##" in sent
    assert "*#18*51*53*4500##" in sent
    assert "*#18*51*54*890##" in sent
    assert "*#4*51*#0*0195##" in sent
    assert "*#4*52*#0*0220##" in sent

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_who1_dim_write_and_default_media_cover_stepping(hass: HomeAssistant):
    """Test WHO=1 Dimension 1 write (*#1*96*#1*180*0##) and default media_player/cover stepping."""
    hass.states.async_set("light.hue_lamp", "off", {"brightness": 0})
    hass.states.async_set("media_player.sonos", "paused")
    hass.states.async_set("cover.blind", "closed")
    calls = []

    async def _record_call(call):
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("light", "turn_on", _record_call)
    hass.services.async_register("light", "turn_off", _record_call)
    for svc in ("media_play", "volume_up", "volume_down"):
        hass.services.async_register("media_player", svc, _record_call)
    for svc in ("open_cover", "close_cover"):
        hass.services.async_register("cover", svc, _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "96", "entity_id": "light.hue_lamp", "attribute": "brightness"},
            {"who": 1, "where": "95", "entity_id": "media_player.sonos"},
            {"who": 1, "where": "94", "entity_id": "cover.blind"},
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # Dimension 1 write on bus (*#1*96*#1*180*0## -> 80%)
    await mgr.handle_bus_message(OWNMessage.parse("*#1*96*#1*180*0##"))
    assert calls[-1] == ("light", "turn_on", {"entity_id": "light.hue_lamp", "brightness_pct": 80})
    assert [str(c.args[0]) for c in gw.send.call_args_list] == [
        "*1*1*96##",
        "*#1*96*#1*180*0##",
    ]
    gw.send.reset_mock()

    # Dimension 1 write on bus for 0% (*#1*96*#1*100*0## -> 0%) sends only *1*0*96##
    await mgr.handle_bus_message(OWNMessage.parse("*#1*96*#1*100*0##"))
    assert calls[-1] == ("light", "turn_off", {"entity_id": "light.hue_lamp"})
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*1*0*96##"]

    # Default WHO=1 ON on a paused media_player calls media_player.media_play
    await mgr.handle_bus_message(OWNMessage.parse("*1*1*95##"))
    assert calls[-1] == ("media_player", "media_play", {"entity_id": "media_player.sonos"})

    # Default WHO=1 step up/down on media_player calls volume_up/volume_down
    await mgr.handle_bus_message(OWNMessage.parse("*1*30*95##"))
    assert calls[-1] == ("media_player", "volume_up", {"entity_id": "media_player.sonos"})
    await mgr.handle_bus_message(OWNMessage.parse("*1*31*95##"))
    assert calls[-1] == ("media_player", "volume_down", {"entity_id": "media_player.sonos"})

    # Default WHO=1 step up/down on cover calls open_cover/close_cover
    await mgr.handle_bus_message(OWNMessage.parse("*1*30*94##"))
    assert calls[-1] == ("cover", "open_cover", {"entity_id": "cover.blind"})
    await mgr.handle_bus_message(OWNMessage.parse("*1*31*94##"))
    assert calls[-1] == ("cover", "close_cover", {"entity_id": "cover.blind"})

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_tx_echo_guard_suppresses_command_translation_and_who2_premove_stop(hass: HomeAssistant):
    """Verify _tx_echo_guard suppresses MH202 1000#WHAT translation echoes and F454/MHS1 WHO=2 pre-move STOP."""
    hass.states.async_set("switch.virtual_relay", "off")
    hass.states.async_set("cover.pergola_somfy", "closed", {"current_position": 0})
    calls: list[tuple[str, str, dict]] = []

    async def _record_call(call):
        calls.append((call.domain, call.service, dict(call.data)))

    for svc in ("turn_on", "turn_off"):
        hass.services.async_register("switch", svc, _record_call)
    for svc in ("open_cover", "close_cover", "stop_cover"):
        hass.services.async_register("cover", svc, _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "99", "entity_id": "switch.virtual_relay", "cooldown": 0},
            {"who": 2, "where": "97", "entity_id": "cover.pergola_somfy", "cooldown": 0},
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # 1. WHO=1 state transitions to "on" -> transmits *1*1*99##
    hass.states.async_set("switch.virtual_relay", "on")
    await hass.async_block_till_done()
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == ["*1*1*99##"]

    # MH202 echoes *1*1000#1*99## on the event session -> must be suppressed by echo guard
    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*99##"))
    assert len(calls) == 0

    # 2. WHO=2 state transitions to "opening" -> transmits *2*1*97##
    gw.send_status_request.reset_mock()
    hass.states.async_set("cover.pergola_somfy", "opening", {"current_position": 10})
    await hass.async_block_till_done()
    assert "*2*1*97##" in [str(c.args[0]) for c in gw.send_status_request.call_args_list]

    # F454 / MyHomeServer1 / F461 emit ['*2*1000#0*97##', '*2*1000#1*97##'] when *2*1*97## is sent
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#0*97##"))
    await mgr.handle_bus_message(OWNMessage.parse("*2*1000#1*97##"))
    assert len(calls) == 0

    # A subsequent real physical STOP button press (*2*0*97##) is NOT suppressed (pre-move STOP is one-shot)
    await mgr.handle_bus_message(OWNMessage.parse("*2*0*97##"))
    assert calls == [("cover", "stop_cover", {"entity_id": "cover.pergola_somfy"})]

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_physical_button_press_cancels_pending_cooldown_timer(hass: HomeAssistant):
    """Verify an incoming bus command cancels any pending trailing-edge cooldown timer."""
    hass.states.async_set("switch.virtual_relay", "off")
    calls: list[tuple[str, str, dict]] = []

    async def _record_call(call):
        calls.append((call.domain, call.service, dict(call.data)))

    for svc in ("turn_on", "turn_off"):
        hass.services.async_register("switch", svc, _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "99", "entity_id": "switch.virtual_relay", "cooldown": 30},
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # First HA state change fires immediately, starting the 30s cooldown window
    hass.states.async_set("switch.virtual_relay", "on")
    await hass.async_block_till_done()
    # Second HA state change within cooldown schedules a trailing-edge timer
    hass.states.async_set("switch.virtual_relay", "off")
    await hass.async_block_till_done()
    assert (1, "99", None) in mgr._cooldown_unsubs

    # Physical button press *1*1000#0*99## arrives during cooldown -> cancels stale timer
    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#0*99##"))
    assert (1, "99", None) not in mgr._cooldown_unsubs
    assert calls == [("switch", "turn_off", {"entity_id": "switch.virtual_relay"})]

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_media_player_default_on_states_keeps_led_on_when_idle_or_paused(hass: HomeAssistant):
    """Verify media_player entities default to keeping the wall-switch LED ON while idle/paused/buffering."""
    hass.states.async_set("media_player.smart_tv", "idle")
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "99", "entity_id": "media_player.smart_tv", "cooldown": 0},
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()
    await mgr.async_sync_all()

    # "idle" maps to *1*1*99## (LED ON)
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == ["*1*1*99##"]

    # "standby" maps to *1*0*99## (LED OFF)
    gw.send_status_request.reset_mock()
    hass.states.async_set("media_player.smart_tv", "standby")
    await hass.async_block_till_done()
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == ["*1*0*99##"]

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_legacy_yaml_named_slug_mapping_syntax(hass: HomeAssistant, tmp_path):
    """Verify load_legacy_myhome_yaml supports named-slug dict syntax for expose: without corrupting WHO=13."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        """
expose:
  tv_knop:
    who: 1
    where: '99'
    entity_id: media_player.living_room_tv
  bus_klok:
    who: 13
    dimension: 22
""",
        encoding="utf-8",
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": "00:03:50:aa:bb:cc", "host": "192.168.1.35", "port": 20000},
        options={"file_path": str(yaml_file)},
        unique_id="00:03:50:aa:bb:cc",
    )
    entry.add_to_hass(hass)

    platforms: dict = {}
    expose_list: list = []
    await load_legacy_myhome_yaml(
        hass,
        entry,
        configured_platforms=platforms,
        configured_expose=expose_list,
    )
    assert len(expose_list) == 2
    by_who = {item["who"]: item for item in expose_list}
    assert by_who[1]["where"] == "99"
    assert by_who[13]["where"] == ""
    assert by_who[13]["dimension"] == 22


@pytest.mark.asyncio
async def test_who18_dim1200_read_query_and_active_streaming_expiry(hass: HomeAssistant):
    """Test WHO=18 *#18*51*1200## status query and active streaming timer expiry notification."""
    hass.states.async_set("sensor.p1_power", "900")
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.p1_power", "cooldown": 0},
        ],
    )

    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    # Read query *#18*51*1200## while inactive -> replies *#18*51*1200#1*0##
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*1200##"))
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*#18*51*1200#1*0##"]
    gw.send.reset_mock()

    # Activate streaming for 65s -> schedules expiry timer
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*#1200#1*65##"))
    assert (18, "51", 113) in mgr._stream_timers

    # Read query *#18*51*1200## while active -> replies *#18*51*1200#1*65##
    gw.send.reset_mock()
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*1200##"))
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*#18*51*1200#1*65##"]

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_shared_bus_secondary_gateway_delegation_and_phantom_suppression(hass: HomeAssistant):
    """Verify WHO=18 delegated to a secondary gateway uses secondary profile and suppresses phantoms."""
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    hass.states.async_set("sensor.p1_power", "1800")

    # The primary gateway rejects WHO=18 reports; only the delegated secondary takes them
    gw_primary = _make_gateway(
        profile=SimpleNamespace(
            model_name="F455",
            supports_dimension_response_injection=False,
            supports_who18_response_injection=False,
        ),
        mac="00:03:50:11:11:11",
    )
    gw_primary.delegated_away_whos = {18}
    entry_primary = _make_entry(
        hass,
        gateway=gw_primary,
        expose_list=[
            {"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.p1_power", "cooldown": 0},
        ],
    )

    # Secondary gateway on the same bus with WHO=18 delegated to it (synthetic WHO 18-capable profile)
    gw_secondary = _make_gateway(profile=_synthetic_full_injection_profile(), mac="00:03:50:22:22:22")
    gw_secondary.bus_group = "00:03:50:11:11:11"
    gw_secondary.primary_gateway_mac = "00:03:50:11:11:11"
    gw_secondary.delegated_whos = {18}
    gw_secondary.is_follower = True
    gw_secondary.is_connected = True
    gw_primary._get_secondary_for_who = lambda w: gw_secondary if w == 18 else None

    entry_secondary = _make_entry(hass, gateway=gw_secondary, expose_list=[])

    mgr = ExposeManager(hass, entry_primary)
    entry_primary.runtime_data.expose_manager = mgr
    await mgr.async_start()
    await mgr.async_sync_all()

    # WHO=18 is delegated to the F461 secondary, whose profile accepts WHO=18 reports
    assert [str(c.args[0]) for c in gw_primary.send_status_request.call_args_list] == [
        "*#18*51*113*1800##"
    ]

    # Bus query arriving on the secondary gateway's dispatcher signal is answered by primary's ExposeManager
    gw_primary.send.reset_mock()
    async_dispatcher_send(
        hass,
        f"myhome_message_{gw_secondary.mac}",
        OWNMessage.parse("*#18*51*113##"),
    )
    await hass.async_block_till_done()
    assert [str(c.args[0]) for c in gw_primary.send.call_args_list] == [
        "*#18*51*113*1800##"
    ]

    # Secondary gateway's PlatformDiscovery suppresses phantom sensor for primary's exposed WHO=18 WHERE=51
    added_sensors: list = []

    def _build_dummy(ctx):
        ent = MagicMock()
        ent.unique_id = f"{gw_secondary.mac}-{ctx.who}-{ctx.key}"
        ent._poll_on_add = False
        ent.async_on_remove = MagicMock()
        ent.handle_event = MagicMock()
        return ent

    sensor_disc_secondary = PlatformDiscovery(
        hass,
        entry_secondary,
        added_sensors.extend,
        platform="sensor",
        who="18",
        event_type=OWNEnergyEvent,
        build=_build_dummy,
    )
    sensor_disc_secondary.handle_message(OWNMessage.parse("*#18*51*113*1800##"))
    assert len(added_sensors) == 0

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_gateway_reconnect_triggers_expose_sync_all(hass: HomeAssistant):
    """Verify MyHOMEGatewayHandler event-session reconnect schedules expose_manager.async_sync_all()."""
    from custom_components.myhome.gateway import MyHOMEGatewayHandler

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": "00:03:50:aa:bb:cc", "host": "192.168.1.35", "port": 20000, "name": "MH202"},
        unique_id="00:03:50:aa:bb:cc",
    )
    entry.add_to_hass(hass)

    handler = MyHOMEGatewayHandler(hass, entry)
    mock_mgr = MagicMock()
    mock_mgr.async_sync_all = AsyncMock()
    entry.runtime_data = MyHOMERuntimeData(
        gateway=handler,
        platforms={},
        entities={},
        expose=[],
        expose_manager=mock_mgr,
    )

    # Initial connection before _initial_discovery_done is set -> does not call async_sync_all yet
    handler._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert mock_mgr.async_sync_all.call_count == 0

    # Mark initial discovery done, simulate disconnect and reconnect
    handler._initial_discovery_done.set()
    with patch("custom_components.myhome.gateway.async_call_later", return_value=MagicMock()):
        handler._on_event_connection_state_change(False)
        handler._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert mock_mgr.async_sync_all.call_count == 1


@pytest.mark.asyncio
async def test_expose_edge_cases_and_timers(hass: HomeAssistant):
    """Exercise all remaining helper, coercion, timer, echo-guard, and bus-handler branches in expose.py."""
    import time
    from types import SimpleNamespace

    from homeassistant.util import dt as dt_util

    from custom_components.myhome.expose import (
        ExposeBinding,
        _coerce_action_list,
        _coerce_on_states,
        _EchoGuardEntry,
        is_exposed_on_bus,
    )

    # 1. Coercion helpers & is_exposed_on_bus edge cases
    assert _coerce_action_list([{"service": "light.turn_on"}]) == [
        {"action": "light.turn_on"}
    ]
    assert _coerce_action_list(None) is None
    assert _coerce_action_list([]) is None
    with pytest.raises(ValueError, match="Invalid expose action config"):
        _coerce_action_list([{"service": "light.turn_on"}, "not_a_dict"])
    with pytest.raises(ValueError, match="Invalid expose action config"):
        _coerce_action_list("invalid")
    with pytest.raises(ValueError, match="action must be a valid script action"):
        _coerce_action_list(True)
    assert _coerce_on_states("on, playing") == ("on", "playing")
    assert _coerce_on_states(123) == ("on", "playing", "open", "unlocked")

    assert is_exposed_on_bus(hass, None, 1, "99") is False
    dummy_entry = MockConfigEntry(domain=DOMAIN, data={}, unique_id="dummy_1")
    dummy_entry.add_to_hass(hass)
    assert is_exposed_on_bus(None, dummy_entry, 1, "99") is False
    assert is_exposed_on_bus(hass, dummy_entry, 1, "99") is False

    # 2. ExposeBinding.from_dict defaults for WHO=18, WHO=13, periodic_send, bidirectional
    b18 = ExposeBinding.from_dict({"who": 18, "where": "51", "entity_id": "sensor.p"})
    assert b18.dimension == 113
    b13 = ExposeBinding.from_dict({"who": 13})
    assert b13.dimension == 22
    b4 = ExposeBinding.from_dict(
        {
            "who": 4,
            "where": "100",
            "entity_id": "sensor.t",
            "periodic_send": 60,
            "bidirectional": False,
        }
    )
    assert b4.periodic_send == 60.0
    assert b4.bidirectional is False

    # 3. ExposeManager init fallbacks (config_entry.data["expose"] and empty) & invalid bindings
    gw = _make_gateway()
    entry_data_fallback = MockConfigEntry(
        domain=DOMAIN,
        data={"expose": [{"who": 13}, {"who": "invalid"}]},
        subentries_data=[
            {
                "subentry_type": "other_type",
                "subentry_id": "sub_other",
                "title": "Other",
                "unique_id": None,
                "data": {},
            },
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_bad",
                "title": "Bad",
                "unique_id": None,
                "data": {"who": "not_int"},
            },
        ],
        unique_id="fallback_1",
    )
    mgr_fb = ExposeManager(hass, entry_data_fallback, gateway=gw)
    assert len(mgr_fb.bindings) == 1
    assert mgr_fb.is_exposed("bad_who", "99") is False
    assert mgr_fb.is_exposed(1, None) is False

    entry_empty = MockConfigEntry(domain=DOMAIN, data={}, unique_id="empty_1")
    mgr_empty = ExposeManager(hass, entry_empty, gateway=gw)
    assert mgr_empty.bindings == []
    await mgr_empty.async_start()  # No-op when bindings is empty

    # 4. State listener with removed state (new_state=None), periodic callback, cooldown & streaming timers
    hass.states.async_set("sensor.power_stream", "500")
    entry_timers = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 18,
                "where": "51",
                "dimension": 113,
                "entity_id": "sensor.power_stream",
                "cooldown": 10.0,
                "periodic_send": 60.0,
            },
        ],
    )
    mgr_t = ExposeManager(hass, entry_timers, gateway=gw)
    await mgr_t.async_start()
    await mgr_t.async_start()  # Second start is a no-op

    # Remove entity state -> triggers _on_state_change with new_state=None
    hass.states.async_remove("sensor.power_stream")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.power_stream", "600")
    await hass.async_block_till_done()

    # Periodic callback direct invocation
    periodic_cb = mgr_t._make_periodic_callback(mgr_t.bindings[0])
    await periodic_cb(dt_util.now())

    # Active stream shortens effective_cooldown to min(cooldown, 2.0) and schedules trailing timer
    b_stream = mgr_t.bindings[0]
    b_stream.stream_expires_at = time.monotonic() + 120.0
    b_stream.last_sent_at = time.monotonic()
    captured_trailing = []

    def _capture_call_later(_hass, _delay, action):
        captured_trailing.append(action)
        return MagicMock()

    with patch("custom_components.myhome.expose.async_call_later", side_effect=_capture_call_later):
        mgr_t._schedule_binding_send(b_stream)
        # Second call while timer already present in _cooldown_timers is a no-op
        mgr_t._schedule_binding_send(b_stream)
    assert len(captured_trailing) == 1
    captured_trailing[0](dt_util.now())
    await hass.async_block_till_done()
    await mgr_t.async_stop()

    # 5. Echo guard expiration and WHO=2 direct move echo clearing pre-move STOP guard
    mgr_t._tx_echo_guard["*1*1*99##"] = _EchoGuardEntry(
        seq=1, target=(1, "99"), expiry=time.monotonic() - 5.0
    )
    mgr_t._pre_move_stop_guard[(2, "97")] = _EchoGuardEntry(
        seq=2, target=(2, "97"), expiry=time.monotonic() - 5.0
    )
    mgr_t._record_echo_guard("*1*0*99##")
    assert "*1*1*99##" not in mgr_t._tx_echo_guard
    assert (2, "97") not in mgr_t._pre_move_stop_guard

    mgr_t._pre_move_stop_guard[(2, "97")] = _EchoGuardEntry(
        seq=3, target=(2, "97"), expiry=time.monotonic() - 1.0
    )
    assert mgr_t._is_echo_guarded(OWNMessage.parse("*2*0*97##")) is False
    assert (2, "97") not in mgr_t._pre_move_stop_guard

    mgr_t._pre_move_stop_guard[(2, "97")] = _EchoGuardEntry(
        seq=4, target=(2, "97"), expiry=time.monotonic() + 5.0
    )
    mgr_t._is_echo_guarded(OWNMessage.parse("*2*1*97##"))
    assert (2, "97") not in mgr_t._pre_move_stop_guard

    # 6. _effective_profile fallback when profile is None
    gw_no_prof = _make_gateway()
    gw_no_prof.profile = None
    gw_no_prof._gateway = None
    mgr_np = ExposeManager(hass, entry_empty, gateway=gw_no_prof)
    assert mgr_np._effective_profile(4) is None

    # 7. _resolve_raw_value and _build_frames edge cases across WHO=1, 2, 4, 18, 13, 99
    hass.states.async_set("light.unavail_no_def", "unavailable")
    hass.states.async_set("light.unavail_bool_def", "unavailable")
    hass.states.async_set("light.attr_with_def", "on", {})
    hass.states.async_set("light.attr_no_def", "on", {})
    hass.states.async_set("light.bad_tpl", "on", {"brightness": 128})
    hass.states.async_set("light.bad_b_val", "on", {"brightness": "not_num"})
    hass.states.async_set("light.tpl_b_val", "on", {"brightness": 200})

    # Unavailable without default -> (None, state) -> [], None
    b_u1 = ExposeBinding(who=1, where="11", entity_id="light.unavail_no_def")
    assert mgr_t._build_frames(b_u1, force=True, is_reply=False) == ([], None)

    # Unavailable with boolean default=True -> raw is bool True
    b_u2 = ExposeBinding(who=1, where="11", entity_id="light.unavail_bool_def", default=True)
    frames_u2, val_u2 = mgr_t._build_frames(b_u2, force=True, is_reply=False)
    assert [str(f) for f in frames_u2] == ["*1*1*11##"]
    assert val_u2 == (True, None)
    # Dedup when force=False and last_sent_value matches
    b_u2.last_sent_value = val_u2
    assert mgr_t._build_frames(b_u2, force=False, is_reply=False) == ([], None)

    # Missing attribute with default and without default
    b_attr_def = ExposeBinding(
        who=1, where="11", entity_id="light.attr_with_def", attribute="missing", default="on"
    )
    assert mgr_t._resolve_raw_value(b_attr_def)[0] == "on"
    b_attr_nodef = ExposeBinding(
        who=1, where="11", entity_id="light.attr_no_def", attribute="missing"
    )
    assert mgr_t._resolve_raw_value(b_attr_nodef)[0] is None

    # Broken template logs warning and returns None
    b_bad_tpl = ExposeBinding(
        who=1, where="11", entity_id="light.bad_tpl", value_template="{{ 1 / 0 }}"
    )
    assert mgr_t._resolve_raw_value(b_bad_tpl)[0] is None

    # WHO=1 brightness with value_template (0..100 scale) and non-numeric brightness fallback
    b_tpl_b = ExposeBinding(
        who=1,
        where="11",
        entity_id="light.tpl_b_val",
        attribute="brightness",
        dimension=1,
        value_template="{{ 75 }}",
    )
    frames_tb, _ = mgr_t._build_frames(b_tpl_b, force=True, is_reply=False)
    assert [str(f) for f in frames_tb] == ["*1*1*11##", "*#1*11*#1*175*0##"]

    b_bad_b = ExposeBinding(
        who=1, where="11", entity_id="light.bad_b_val", attribute="brightness", dimension=1
    )
    frames_bb, _ = mgr_t._build_frames(b_bad_b, force=True, is_reply=False)
    assert [str(f) for f in frames_bb] == ["*1*0*11##"]

    # WHO=2 numeric state without current_position attribute, "closing" state, dedup, and dimension=10
    hass.states.async_set("sensor.shutter_pct", "55")
    b_w2_num = ExposeBinding(who=2, where="21", entity_id="sensor.shutter_pct", dimension=10)
    frames_w2n, val_w2n = mgr_t._build_frames(b_w2_num, force=True, is_reply=False)
    assert [str(f) for f in frames_w2n] == ["*2*0*21##", "*#2*21*#11#001*55##"]
    b_w2_num.last_sent_value = val_w2n
    assert mgr_t._build_frames(b_w2_num, force=False, is_reply=False) == ([], None)

    hass.states.async_set("cover.closing_cov", "closing", {"current_position": 40})
    b_w2_cl = ExposeBinding(who=2, where="21", entity_id="cover.closing_cov", dimension=10)
    frames_w2c, _ = mgr_t._build_frames(b_w2_cl, force=True, is_reply=False)
    assert [str(f) for f in frames_w2c] == ["*2*2*21##", "*#2*21*#11#001*40##"]

    # Profile with supports_dimension_response_injection=True emits un-hashed report_* frames
    gw_resp_inj = _make_gateway(
        profile=SimpleNamespace(
            supports_dimension_response_injection=True,
            supports_who4_command_injection=True,
            supports_who18_response_injection=True,
        )
    )
    mgr_resp = ExposeManager(hass, entry_empty, gateway=gw_resp_inj)
    frames_r1_q, _ = mgr_resp._build_frames(
        b_tpl_b, force=True, is_reply=True, query_dimension=1
    )
    assert [str(f) for f in frames_r1_q] == ["*#1*11*1*175*0##"]
    frames_r1_s, _ = mgr_resp._build_frames(b_tpl_b, force=True, is_reply=False)
    assert [str(f) for f in frames_r1_s] == ["*1*1*11##", "*#1*11*1*175*0##"]
    frames_r2_q, _ = mgr_resp._build_frames(
        b_w2_cl, force=True, is_reply=True, query_dimension=10
    )
    assert [str(f) for f in frames_r2_q] == ["*#2*21*10*12*40*0*0##"]
    frames_r2_s, _ = mgr_resp._build_frames(b_w2_cl, force=True, is_reply=False)
    assert [str(f) for f in frames_r2_s] == ["*2*2*21##", "*#2*21*10*12*40*0*0##"]
    hass.states.async_set("sensor.temp_ok", "21.5")
    frames_r4, _ = mgr_resp._build_frames(
        ExposeBinding(who=4, where="100", entity_id="sensor.temp_ok"),
        force=True,
        is_reply=False,
    )
    assert [str(f) for f in frames_r4] == ["*#4*100*0*0215##"]
    hass.services.async_register("light", "turn_on", AsyncMock())
    hass.services.async_register("cover", "set_cover_position", AsyncMock())
    mgr_resp.bindings = [
        ExposeBinding(who=1, where="11", entity_id="light.tpl_b_val", attribute="brightness", bidirectional=True),
        ExposeBinding(who=2, where="21", entity_id="cover.closing_cov", dimension=10, bidirectional=True),
    ]
    await mgr_resp.handle_bus_message(OWNMessage.parse("*#1*11*#1*160*0##"))
    assert [str(c.args[0]) for c in gw_resp_inj.send.call_args_list] == [
        "*1*1*11##",
        "*#1*11*1*160*0##",
    ]
    gw_resp_inj.send.reset_mock()
    await mgr_resp.handle_bus_message(OWNMessage.parse("*#2*21*#10*11*50*0*0##"))
    assert [str(c.args[0]) for c in gw_resp_inj.send.call_args_list] == [
        "*#2*21*10*10*50*0*0##"
    ]

    # WHO=4 & WHO=18 profile gate (supports_dimension_response_injection=False), non-numeric values, min_delta / equality dedup, unknown dim
    gw_f455 = _make_gateway(
        profile=SimpleNamespace(
            supports_dimension_response_injection=False,
            supports_who4_command_injection=True,
        )
    )
    mgr_f455 = ExposeManager(hass, entry_empty, gateway=gw_f455)
    gw_mh200n = _make_gateway(
        profile=SimpleNamespace(
            supports_dimension_response_injection=False,
            supports_who4_command_injection=False,
        )
    )
    mgr_mh200n = ExposeManager(hass, entry_empty, gateway=gw_mh200n)
    hass.states.async_set("sensor.temp_ok", "21.5")
    hass.states.async_set("sensor.temp_bad", "not_a_float")
    b_w4 = ExposeBinding(who=4, where="50", entity_id="sensor.temp_ok")
    f455_frames, f455_val = mgr_f455._build_frames(b_w4, force=True, is_reply=False)
    assert [str(f) for f in f455_frames] == ["*#4*50*#0*0215##"]
    assert f455_val == 21.5
    # 3-digit probe WHERE >= 100 is blocked on #0-only gateways (supports_dimension_response_injection=False)
    assert mgr_f455._build_frames(
        ExposeBinding(who=4, where="100", entity_id="sensor.temp_ok"),
        force=True,
        is_reply=False,
    ) == ([], None)
    assert mgr_mh200n._build_frames(b_w4, force=True, is_reply=False) == ([], None)
    assert mgr_t._build_frames(
        ExposeBinding(who=4, where="50", entity_id="sensor.temp_bad"),
        force=True,
        is_reply=False,
    ) == ([], None)
    b_w4.last_sent_value = 21.5
    assert mgr_t._build_frames(b_w4, force=False, is_reply=False) == ([], None)

    b_w18 = ExposeBinding(who=18, where="51", dimension=113, entity_id="sensor.temp_ok")
    assert mgr_f455._build_frames(b_w18, force=True, is_reply=False) == ([], None)
    assert mgr_t._build_frames(
        ExposeBinding(who=18, where="51", dimension=113, entity_id="sensor.temp_bad"),
        force=True,
        is_reply=False,
    ) == ([], None)
    b_w18_delta = ExposeBinding(
        who=18, where="51", dimension=113, entity_id="sensor.temp_ok", min_delta=50.0
    )
    b_w18_delta.last_sent_value = 20.0
    assert mgr_t._build_frames(b_w18_delta, force=False, is_reply=False) == ([], None)
    b_w18.last_sent_value = 21.5
    assert mgr_t._build_frames(b_w18, force=False, is_reply=False) == ([], None)
    b_w18_unk = ExposeBinding(who=18, where="51", dimension=999, entity_id="sensor.temp_ok")
    assert mgr_t._build_frames(b_w18_unk, force=True, is_reply=False) == ([], None)

    # WHO=13 dim 22 reply, dim 0 & dim 1 non-reply, and unsupported WHO=99
    b_w13_22 = ExposeBinding(who=13, where="", dimension=22)
    frames_13_r22, _ = mgr_t._build_frames(
        b_w13_22, force=True, is_reply=True, query_dimension=22
    )
    assert len(frames_13_r22) == 1
    assert str(frames_13_r22[0]).startswith("*#13**22*")
    frames_13_s0, _ = mgr_t._build_frames(
        ExposeBinding(who=13, where="", dimension=0), force=True, is_reply=False
    )
    assert str(frames_13_s0[0]).startswith("*#13**#0*")
    frames_13_s1, _ = mgr_t._build_frames(
        ExposeBinding(who=13, where="", dimension=1), force=True, is_reply=False
    )
    assert str(frames_13_s1[0]).startswith("*#13**#1*")
    assert mgr_t._build_frames(
        ExposeBinding(who=99, where="11", default="1"), force=True, is_reply=False
    ) == ([], None)

    # 8. _async_run_actions & _async_execute_who1_* edge cases
    calls = []

    async def _rec(call):
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("switch", "turn_on", _rec)
    hass.services.async_register("switch", "turn_off", _rec)
    await mgr_t._async_run_actions([])
    await mgr_t._async_run_actions([{"service": "invalid_no_dot"}])
    await mgr_t._async_run_actions(
        [
            {"service": "switch.turn_on", "entity_id": "switch.direct_ent"},
        ]
    )
    assert calls[-1] == ("switch", "turn_on", {"entity_id": ["switch.direct_ent"]})

    b_no_ent = ExposeBinding(who=1, where="99", entity_id=None)
    await mgr_t._async_execute_who1_on(b_no_ent)
    await mgr_t._async_execute_who1_off(b_no_ent)
    await mgr_t._async_execute_who1_step(b_no_ent, up=True)

    # 9. Bus message handler edge cases: unsupported WHO, respond_to_read=False, bidirectional=False,
    #    WHO=18 streaming timer replacement, expiry callback, duration=0 stop, WHO=1 preset on non-light,
    #    and WHO=2 custom turn_on_action / turn_off_action
    hass.states.async_set("switch.non_light", "off")
    hass.states.async_set("cover.custom_shutter", "closed", {"current_position": 0})
    b_noread = ExposeBinding(
        who=18,
        where="52",
        dimension=113,
        entity_id="sensor.temp_ok",
        respond_to_read=False,
    )
    b_stream51 = ExposeBinding(
        who=18,
        where="51",
        dimension=113,
        entity_id="sensor.temp_ok",
        respond_to_read=True,
    )
    b_nobidir = ExposeBinding(
        who=1,
        where="91",
        entity_id="switch.non_light",
        bidirectional=False,
    )
    b_switch92 = ExposeBinding(
        who=1,
        where="92",
        entity_id="switch.non_light",
        bidirectional=True,
    )
    b_shutter93 = ExposeBinding(
        who=2,
        where="93",
        entity_id="cover.custom_shutter",
        bidirectional=True,
        turn_on_action=[{"service": "switch.turn_on", "entity_id": "switch.shutter_up"}],
        turn_off_action=[{"service": "switch.turn_off", "entity_id": "switch.shutter_down"}],
    )
    mgr_t.bindings = [b_noread, b_stream51, b_nobidir, b_switch92, b_shutter93]

    # Unsupported WHO (WHO=9)
    await mgr_t.handle_bus_message(OWNMessage.parse("*#9*1*1##"))
    # Status/dim read & dim 1200 write when respond_to_read=False
    await mgr_t.handle_bus_message(OWNMessage.parse("*#18*52*113##"))
    await mgr_t.handle_bus_message(OWNMessage.parse("*#18*52*#1200#1*5##"))

    # WHO=18 dim 1200 write with synthetic message lacking stream_duration attribute, replacing existing timer,
    # firing expiry callback, and stopping with duration=0
    stream_callbacks = []

    def _capture_stream_timer(_hass, _delay, cb):
        stream_callbacks.append(cb)
        return MagicMock()

    fake_dim1200_msg = SimpleNamespace(
        who=18,
        where="51",
        is_status_request=False,
        is_dimension_request=False,
        is_dimension_writing=True,
        dimension=1200,
        stream_duration=None,
        dimension_value=["2"],
        _dimension_param=["1"],
    )
    with patch("custom_components.myhome.expose.async_call_later", side_effect=_capture_stream_timer):
        await mgr_t.handle_bus_message(fake_dim1200_msg)  # starts stream timer 1
        await mgr_t.handle_bus_message(fake_dim1200_msg)  # cancels timer 1, starts timer 2
    assert len(stream_callbacks) == 2
    stream_callbacks[-1](dt_util.now())  # fire _on_stream_expired
    await hass.async_block_till_done()
    assert b_stream51.stream_expires_at == 0.0

    # Stop streaming with duration=0 (*#18*51*#1200#1*0##)
    await mgr_t.handle_bus_message(OWNMessage.parse("*#18*51*#1200#1*0##"))
    assert b_stream51.stream_expires_at == 0.0

    # Command on bidirectional=False binding is ignored
    await mgr_t.handle_bus_message(OWNMessage.parse("*1*1*91##"))

    # WHO=1 preset level (*1*5*92##) on a switch entity falls back to _async_execute_who1_on
    await mgr_t.handle_bus_message(OWNMessage.parse("*1*5*92##"))
    assert calls[-1] == ("switch", "turn_on", {"entity_id": "switch.non_light"})

    # WHO=2 UP/DOWN on shutter with custom turn_on_action / turn_off_action
    await mgr_t.handle_bus_message(OWNMessage.parse("*2*1*93##"))
    assert calls[-1] == ("switch", "turn_on", {"entity_id": ["switch.shutter_up"]})
    await mgr_t.handle_bus_message(OWNMessage.parse("*2*2*93##"))
    assert calls[-1] == ("switch", "turn_off", {"entity_id": ["switch.shutter_down"]})


@pytest.mark.asyncio
async def test_audit_regressions_echo_futures_brightness_off_scope_and_actions(hass: HomeAssistant):
    """Test H1-H4, N1-N4, M1, M3, M4 regression fixes across expose.py, validate.py, config_flow.py, and gateway_sessions.py."""
    import asyncio
    import time

    from homeassistant.helpers.dispatcher import async_dispatcher_send

    from custom_components.myhome.expose import (
        ExposeBinding,
        _EchoGuardEntry,
        _where_matches_binding,
    )
    from custom_components.myhome.gateway_sessions import (
        CommandWorkerPool,
        FrameScheduler,
    )

    # 1. H3: WHO=1 attribute="brightness" when light turns OFF (HA omits brightness attribute)
    #    and WHO=2 attribute="current_position" when cover is closed/open without attribute
    hass.states.async_set("light.dimmer_h3", "on", {"brightness": 128})
    hass.states.async_set("cover.shutter_h3", "closed", {})
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "91",
                "entity_id": "light.dimmer_h3",
                "attribute": "brightness",
                "cooldown": 0,
            },
            {
                "who": 2,
                "where": "92",
                "entity_id": "cover.shutter_h3",
                "attribute": "current_position",
                "cooldown": 0,
            },
        ],
    )
    mgr = ExposeManager(hass, entry)
    entry.runtime_data.expose_manager = mgr
    entry.runtime_data.platforms["climate"] = {}
    await mgr.async_start()
    await mgr.async_sync_all()

    sent = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert "*1*1*91##" in sent
    assert "*#1*91*#1*150*0##" in sent
    assert "*2*0*92##" in sent
    assert "*#2*92*#11#001*0##" in sent
    gw.send_status_request.reset_mock()

    # Light turns off in HA and removes brightness attribute -> must send *1*0*91##
    hass.states.async_set("light.dimmer_h3", "off", {})
    await hass.async_block_till_done()
    sent_off = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert sent_off == ["*1*0*91##"]
    gw.send_status_request.reset_mock()

    # Cover opens without current_position attribute -> resolves to 100
    hass.states.async_set("cover.shutter_h3", "open", {})
    await hass.async_block_till_done()
    sent_open = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert sent_open == ["*2*0*92##", "*#2*92*#11#001*100##"]

    calls = []

    async def _rec(call):
        calls.append((call.domain, call.service, dict(call.data)))

    for svc in ("turn_on", "turn_off"):
        hass.services.async_register("light", svc, _rec)
    for svc in ("open_cover", "close_cover", "stop_cover"):
        hass.services.async_register("cover", svc, _rec)

    # 2. N4: WHO=2 cover WITH dimension=10 tracks cur_pos in handle_bus_message,
    #    while cover WITHOUT position reporting ignores intermediate position ticks while moving
    hass.states.async_set("cover.shutter_h3", "opening", {"current_position": 35})
    await mgr.handle_bus_message(OWNMessage.parse("*2*1*92##"))
    assert mgr.bindings[1].last_sent_value == ("*2*1*92##", 35)

    hass.states.async_set("cover.simple_shutter", "closed", {"current_position": 0})
    b_simple = ExposeBinding(who=2, where="94", entity_id="cover.simple_shutter", cooldown=0)
    mgr.bindings.append(b_simple)
    await mgr.handle_bus_message(OWNMessage.parse("*2*1*94##"))
    gw.send_status_request.reset_mock()
    # Position ticks while still "opening" must be deduplicated when reports_pos is False
    hass.states.async_set("cover.simple_shutter", "opening", {"current_position": 25})
    await mgr._async_send_binding_state(b_simple, high_priority=False, force=False, is_reply=False)
    assert gw.send_status_request.call_count == 0

    # 3. M3: General and Area scope matching for WHO=1 and WHO=2 (including Area 0/10 and local bus #4#xx isolation)
    assert _where_matches_binding(1, "12", "0", allow_scope=True) is True
    assert _where_matches_binding(1, "12", "1", allow_scope=True) is True
    assert _where_matches_binding(1, "12", "2", allow_scope=True) is False
    assert _where_matches_binding(1, "01", "00", allow_scope=True) is True
    assert _where_matches_binding(1, "11", "00", allow_scope=True) is False
    assert _where_matches_binding(1, "1001", "100", allow_scope=True) is True
    assert _where_matches_binding(1, "11", "100", allow_scope=True) is False
    assert _where_matches_binding(1, "12#4#01", "0#4#01", allow_scope=True) is True
    assert _where_matches_binding(1, "12#4#01", "0#4#02", allow_scope=True) is False

    # General OFF (*1*0*0##) turns off light.dimmer_h3 (WHERE=91)
    await mgr.handle_bus_message(OWNMessage.parse("*1*0*0##"))
    assert ("light", "turn_off", {"entity_id": "light.dimmer_h3"}) in calls
    # Area 9 DOWN (*2*2*9##) closes covers in Area 9 (WHERE=92 and WHERE=94)
    await mgr.handle_bus_message(OWNMessage.parse("*2*2*9##"))
    assert ("cover", "close_cover", {"entity_id": "cover.shutter_h3"}) in calls
    assert ("cover", "close_cover", {"entity_id": "cover.simple_shutter"}) in calls

    # 4. N3: Custom action target dict keys (area_id, device_id, floor_id) and validate.py service check
    await mgr._async_run_actions(
        [
            {
                "action": "light.turn_off",
                "target": {
                    "area_id": "living_room",
                    "device_id": "dev_123",
                    "floor_id": "ground_floor",
                },
            }
        ]
    )
    assert calls[-1] == (
        "light",
        "turn_off",
        {
            "area_id": ["living_room"],
            "device_id": ["dev_123"],
            "floor_id": ["ground_floor"],
        },
    )
    with pytest.raises(vol.Invalid, match="Unable to determine action"):
        expose_schema(
            [{"who": 1, "where": "99", "turn_on_action": [{"entity_id": "light.x"}]}]
        )

    # 5. Echo guard with attached write futures (pending, completed, cancelled) and expired/repeat checks
    loop = asyncio.get_running_loop()
    pending_fut = loop.create_future()
    entries_p = mgr._record_echo_guard(OWNMessage.parse("*2*1*92##"))
    mgr._attach_echo_guard_future(entries_p, pending_fut)
    # Even if expiry is in the past, is_expired() is False while future is pending
    for e in entries_p:
        e.expiry = time.monotonic() - 10.0
        assert e.is_expired(time.monotonic()) is False
    # Companion frames arriving while write future is still pending are guarded without consuming the guard
    assert mgr._is_echo_guarded(OWNMessage.parse("*2*1000#0*92##")) is True
    assert (2, "92") in mgr._pre_move_stop_guard
    assert mgr._is_echo_guarded(OWNMessage.parse("*2*1000#1*92##")) is True
    assert "*2*1000#1*92##" in mgr._tx_echo_guard
    # Cancelling the write future immediately removes the echo guard and pre-move stop guard
    pending_fut.cancel()
    await asyncio.sleep(0)
    assert "*2*1*92##" not in mgr._tx_echo_guard
    assert (2, "92") not in mgr._pre_move_stop_guard

    # Late-echo sync: write future resolves after initial TTL -> refreshes expiry and guards post-write echoes
    late_fut = loop.create_future()
    entries_late = mgr._record_echo_guard(OWNMessage.parse("*2*1*92##"))
    mgr._attach_echo_guard_future(entries_late, late_fut)
    for e in entries_late:
        e.expiry = time.monotonic() - 5.0
    late_fut.set_result(True)
    await asyncio.sleep(0)
    assert mgr._is_echo_guarded(OWNMessage.parse("*2*1000#0*92##")) is True
    assert mgr._is_echo_guarded(OWNMessage.parse("*2*1000#1*92##")) is True
    assert mgr._is_echo_guarded(OWNMessage.parse("*2*1*92##")) is True

    # Already-done future refreshes expiry immediately
    done_fut = loop.create_future()
    done_fut.set_result(True)
    entries_d = mgr._record_echo_guard(OWNMessage.parse("*1*1*91##"))
    mgr._attach_echo_guard_future(entries_d, done_fut)
    assert entries_d[0].is_expired(time.monotonic()) is False

    # _async_dispatch_frames attaches future when gateway returns an asyncio.Future
    fut_send = loop.create_future()
    gw.send.return_value = fut_send
    await mgr._async_dispatch_frames([OWNMessage.parse("*1*0*91##")], high_priority=True)
    fut_send.set_result(True)
    await asyncio.sleep(0)
    gw.send.return_value = None

    # Expired entry in _is_echo_guarded and already-seen source in _is_echo_guarded
    mgr._tx_echo_guard["*1*1*88##"] = _EchoGuardEntry(
        seq=99, target=(1, "88"), expiry=time.monotonic() - 5.0
    )
    assert mgr._is_echo_guarded(OWNMessage.parse("*1*1*88##")) is False
    assert "*1*1*88##" not in mgr._tx_echo_guard

    mgr._tx_echo_guard["*1*1*87##"] = _EchoGuardEntry(
        seq=100,
        target=(1, "87"),
        expiry=time.monotonic() + 5.0,
        seen_sources={gw.mac},
    )
    assert mgr._is_echo_guarded(OWNMessage.parse("*1*1*87##"), source_mac=gw.mac) is False

    # 6. N2: Late-starting secondary gateway subscription, multi-gateway echo guard, and cross-gateway RX dedup
    mgr_unstarted = ExposeManager(hass, entry, gateway=gw)
    mgr_unstarted.subscribe_secondary_gateways()  # no-op when _started is False

    gw_sec = _make_gateway(mac="00:03:50:99:99:99")
    gw_sec.primary_gateway_mac = gw.mac
    gw.delegated_away_whos = {1}
    entry_sec = _make_entry(hass, gateway=gw_sec, expose_list=[])
    mgr_sec = ExposeManager(hass, entry_sec, gateway=gw_sec)
    # Starting secondary gateway automatically notifies primary's ExposeManager to subscribe
    await mgr_sec.async_start()
    assert gw_sec.mac in mgr._subscribed_secondary_macs

    # External step-up command (*1*30*91##) arriving on primary then <0.5s later on secondary is deduplicated (N2)
    calls.clear()
    await mgr.handle_bus_message(OWNMessage.parse("*1*30*91##"), source_mac=gw.mac)
    assert len(calls) == 1
    async_dispatcher_send(
        hass, f"myhome_message_{gw_sec.mac}", OWNMessage.parse("*1*30*91##")
    )
    await hass.async_block_till_done()
    assert len(calls) == 1

    # _last_rx_by_frame pruning when > 64 entries
    now_m = time.monotonic()
    for i in range(70):
        mgr._last_rx_by_frame[f"*1*1*{i}##"] = ("old_src", now_m - 10.0)
    await mgr.handle_bus_message(OWNMessage.parse("*1*31*91##"), source_mac=gw.mac)
    assert len(mgr._last_rx_by_frame) < 10

    await mgr.async_stop()

    # 7. N1 & H4: FrameScheduler superseding status reports & CommandWorkerPool exposed NACK handling
    sched = FrameScheduler()
    w1 = loop.create_future()
    w2 = loop.create_future()
    msg_s1 = OWNMessage.parse("*#4*100*0*0210##")
    msg_s2 = OWNMessage.parse("*#4*100*0*0215##")
    sched.put_nowait(
        {
            "message": msg_s1,
            "is_status_request": True,
            "written": w1,
        }
    )
    sched.put_nowait(
        {
            "message": msg_s2,
            "is_status_request": True,
            "written": w2,
        }
    )
    assert w1.cancelled()
    assert sched.status_qsize == 1

    # CommandWorkerPool._is_exposed_target and NACK handling on exposed target
    gw.profile = MH202Profile()
    mock_gw_handler = MagicMock()
    mock_gw_handler.hass = hass
    mock_gw_handler.config_entry = entry
    mock_gw_handler.gateway = gw
    mock_gw_handler.log_id = "MH202"
    mock_gw_handler.mac = gw.mac
    mock_gw_handler.command_session_idle_timeout = 5.0
    mock_gw_handler.bus_monitor = MagicMock()
    mock_gw_handler._record_tx = MagicMock()
    ready_ev = asyncio.Event()
    ready_ev.set()
    pool = CommandWorkerPool(mock_gw_handler, event_session_ready=ready_ev)
    assert pool._is_exposed_target({"message": OWNMessage.parse("*1*1*91##")}) is True
    assert pool._is_exposed_target({"message": OWNMessage.parse("*1*1*55##")}) is False
    assert pool._is_exposed_target({"message": "not_a_frame"}) is False
    assert pool._is_exposed_target({"message": OWNMessage.parse("*#13**22##")}) is False

    mock_cmd_sess = MagicMock()
    mock_cmd_sess._stream_reader = object()
    mock_cmd_sess._stream_writer = object()
    mock_cmd_sess.connect = AsyncMock(return_value={"Success": True})
    # Simulate gateway returning NACK (None) while session stays open on an exposed command
    mock_cmd_sess.send = AsyncMock(return_value=None)

    with patch("custom_components.myhome.gateway.OWNCommandSession", return_value=mock_cmd_sess):
        w_exp = await pool.send(OWNMessage.parse("*1*1*91##"))
        await pool.send_buffer.put(None)
        await pool.sending_loop(0)

    mock_cmd_sess.send.assert_awaited_once()
    assert mock_cmd_sess.send.call_args.kwargs["is_status_request"] is True
    assert w_exp.done() and not w_exp.cancelled()


@pytest.mark.asyncio
async def test_who2_oracle_40_step_echo_loop_simulation(hass: HomeAssistant):
    """Simulate a 40-step oracle gateway echoing pre-move STOP + translation + raw status frames."""
    hass.states.async_set("cover.oracle_shutter", "closed", {"current_position": 0})
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 2,
                "where": "98",
                "entity_id": "cover.oracle_shutter",
                "bidirectional": True,
                "cooldown": 0,
            }
        ],
    )
    mgr = ExposeManager(hass, entry)
    entry.runtime_data.expose_manager = mgr
    entry.runtime_data.platforms["climate"] = {}
    await mgr.async_start()

    bus_q: list[OWNMessage] = []
    service_calls: list[str] = []

    async def _rec_service(call):
        service_calls.append(call.service)
        if call.service == "open_cover":
            hass.states.async_set("cover.oracle_shutter", "opening", {"current_position": 50})
        elif call.service == "close_cover":
            hass.states.async_set("cover.oracle_shutter", "closing", {"current_position": 50})
        elif call.service == "stop_cover":
            hass.states.async_set("cover.oracle_shutter", "open", {"current_position": 50})

    for svc in ("open_cover", "close_cover", "stop_cover"):
        hass.services.async_register("cover", svc, _rec_service)

    def _oracle_echo(msg, *args, **kwargs):
        s = str(msg)
        if s == "*2*1*98##":
            bus_q.append(OWNMessage.parse("*2*1000#0*98##"))
            bus_q.append(OWNMessage.parse("*2*1000#1*98##"))
            bus_q.append(OWNMessage.parse("*2*1*98##"))
        elif s == "*2*2*98##":
            bus_q.append(OWNMessage.parse("*2*1000#0*98##"))
            bus_q.append(OWNMessage.parse("*2*1000#2*98##"))
            bus_q.append(OWNMessage.parse("*2*2*98##"))
        elif s == "*2*0*98##":
            bus_q.append(OWNMessage.parse("*2*1000#0*98##"))
            bus_q.append(OWNMessage.parse("*2*0*98##"))

    gw.send.side_effect = _oracle_echo
    gw.send_status_request.side_effect = _oracle_echo

    async def _pump_bus(max_steps: int = 40) -> int:
        steps = 0
        while bus_q and steps < max_steps:
            steps += 1
            frame = bus_q.pop(0)
            await mgr.handle_bus_message(frame)
            await hass.async_block_till_done()
        return steps

    # 1. Physical UP press -> settles in 4 frames (1 press + 3 echoes) and 1 open_cover call
    bus_q.append(OWNMessage.parse("*2*1000#1*98##"))
    steps_up = await _pump_bus(40)
    assert steps_up == 4
    assert service_calls == ["open_cover"]

    # 2. Immediate physical STOP press -> not swallowed, settles in 3 frames and 1 stop_cover call
    bus_q.append(OWNMessage.parse("*2*1000#0*98##"))
    steps_stop = await _pump_bus(40)
    assert steps_stop == 3
    assert service_calls == ["open_cover", "stop_cover"]

    # 3. Immediate physical DOWN press -> settles in 4 frames and 1 close_cover call
    bus_q.append(OWNMessage.parse("*2*1000#2*98##"))
    steps_down = await _pump_bus(40)
    assert steps_down == 4
    assert service_calls == ["open_cover", "stop_cover", "close_cover"]

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_expose_infeasible_inputs_hardening(hass: HomeAssistant):
    """Verify expose schema, ExposeBinding.from_dict, _build_frames, and bus handlers reject infeasible inputs."""
    from custom_components.myhome.expose import (
        ExposeBinding,
        _parse_position_pct,
        _require_finite_float,
        _require_int,
    )
    from custom_components.myhome.where_grammar import is_probe, zone_number

    # 1. Schema validation: booleans, NaN/inf, fractional ints, out-of-range numbers, and malformed WHEREs
    infeasible_schema_cases = [
        {"who": True, "where": "99", "entity_id": "light.a"},
        {"who": 1.9, "where": "99", "entity_id": "light.a"},
        {"who": "not_int", "where": "99", "entity_id": "light.a"},
        {"who": float("nan"), "where": "99", "entity_id": "light.a"},
        {"who": float("inf"), "where": "99", "entity_id": "light.a"},
        {"who": 18, "where": "51", "dimension": False, "entity_id": "sensor.p"},
        {"who": 18, "where": "51", "dimension": 113.5, "entity_id": "sensor.p"},
        {"who": 1, "where": "99", "entity_id": "light.a", "brightness_step_pct": True},
        {"who": 1, "where": "99", "entity_id": "light.a", "brightness_step_pct": 10.5},
        {"who": 1, "where": "99", "entity_id": "light.a", "brightness_step_pct": 0},
        {"who": 1, "where": "99", "entity_id": "light.a", "brightness_step_pct": 101},
        {"who": 1, "where": "99", "entity_id": "light.a", "cooldown": True},
        {"who": 1, "where": "99", "entity_id": "light.a", "cooldown": "bad"},
        {"who": 1, "where": "99", "entity_id": "light.a", "cooldown": float("nan")},
        {"who": 1, "where": "99", "entity_id": "light.a", "cooldown": float("inf")},
        {"who": 1, "where": "99", "entity_id": "light.a", "cooldown": 10**400},
        {"who": 1, "where": "99", "entity_id": "light.a", "cooldown": -1},
        {"who": 1, "where": "99", "entity_id": "light.a", "periodic_send": False},
        {"who": 1, "where": "99", "entity_id": "light.a", "periodic_send": float("nan")},
        {"who": 1, "where": "99", "entity_id": "light.a", "min_delta": True},
        {"who": 1, "where": "99", "entity_id": "light.a", "min_delta": float("-inf")},
        {"who": 1, "where": "99", "entity_id": "light.a", "default": float("nan")},
        {"who": 1, "where": "99", "entity_id": "light.a", "default": float("inf")},
        {"who": 1, "where": "99", "entity_id": "light.a", "default": "nan"},
        {"who": 1, "where": "99", "entity_id": "light.a", "default": "-inf"},
        {"who": 1, "where": True, "entity_id": "light.a"},
        {"who": 1, "where": float("nan"), "entity_id": "light.a"},
        {"who": 1, "where": "99", "entity_id": "light.a", "attribute": True},
        {"who": 1, "where": "99", "entity_id": "light.a", "value_template": False},
        {"who": 1, "where": "99*1", "entity_id": "light.a"},
        {"who": 1, "where": "99999", "entity_id": "light.a"},
        {"who": 1, "where": "20", "entity_id": "light.a"},
        {"who": 1, "where": "1119", "entity_id": "light.a"},
        {"who": 1, "where": "#1", "entity_id": "light.a"},
        {"who": 1, "where": "99#99#99", "entity_id": "light.a"},
        {"who": 2, "where": "99#4#99", "entity_id": "cover.a"},
        {"who": 4, "where": "1000", "entity_id": "sensor.t"},
        {"who": 4, "where": "200#1", "entity_id": "sensor.t"},
        {"who": 4, "where": "9999", "entity_id": "sensor.t"},
        {"who": 4, "where": -105, "entity_id": "sensor.t"},
        {"who": 4, "where": "-0", "entity_id": "sensor.t"},
        {"who": 4, "where": "###105", "entity_id": "sensor.t"},
        {"who": 4, "where": "100", "entity_id": "sensor.t", "default": 150.0},
        {"who": 4, "where": "100", "entity_id": "sensor.t", "default": -100.0},
        {"who": 4, "where": "100", "entity_id": "sensor.t", "default": True},
        {"who": 4, "where": "100", "entity_id": "sensor.t", "default": "bad"},
        {"who": 18, "where": "50", "dimension": 113, "entity_id": "sensor.p"},
        {"who": 18, "where": "5256", "dimension": 113, "entity_id": "sensor.p"},
        {"who": 18, "where": "70#0", "dimension": 113, "entity_id": "sensor.p"},
        {"who": 18, "where": "7256#0", "dimension": 113, "entity_id": "sensor.p"},
        {"who": 18, "where": "71#1", "dimension": 113, "entity_id": "sensor.p"},
        {"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.p", "default": -5.0},
        {"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.p", "default": True},
    ]
    for bad_cfg in infeasible_schema_cases:
        with pytest.raises(vol.Invalid):
            expose_entry_schema(dict(bad_cfg))

    assert zone_number("-5") == "-5"
    assert zone_number("4-12") == "12"
    assert is_probe("-105") is False
    assert is_probe("###105") is False

    # WHO=4 group and central-zone addresses are not probes: all probes (0),
    # all probes of a zone (001..099), central zone (#50), probe P=9 (only 1..8 exist)
    for group_where in (0, "0", "000", "050", "099", "#50", "901", "999"):
        with pytest.raises(vol.Invalid, match="must be a probe address"):
            expose_entry_schema({"who": 4, "where": group_where, "entity_id": "sensor.t"})

    # Valid local-bus WHO=1, WHO=4 master/external/PZZ probes, WHO=13 with where=None, and valid WHO=4/18 defaults pass
    valid_local = expose_entry_schema(
        {"who": 1.0, "where": "99#4#01", "entity_id": "light.a"}
    )
    assert valid_local["where"] == "99#4#01"
    for probe_where, expected in (("50", "50"), (100, "100"), ("#900", "900"), ("899", "899")):
        valid_probe = expose_entry_schema(
            {"who": 4, "where": probe_where, "entity_id": "sensor.t"}
        )
        assert valid_probe["where"] == expected
    valid_clock_none_where = expose_entry_schema({"who": 13, "where": None})
    assert valid_clock_none_where["where"] == ""
    valid_t = expose_entry_schema(
        {"who": 4, "where": "101", "entity_id": "sensor.t", "default": -12.5}
    )
    assert valid_t["where"] == "101"
    valid_e = expose_entry_schema(
        {"who": 18, "where": "71#0", "dimension": 113, "entity_id": "sensor.p", "default": 0}
    )
    assert valid_e["where"] == "71#0"

    # 2. Helper & ExposeBinding.from_dict guards
    with pytest.raises(ValueError, match="finite"):
        _require_finite_float(True, "cooldown")
    with pytest.raises(ValueError, match="finite"):
        _require_finite_float(float("nan"), "cooldown")
    with pytest.raises(ValueError, match="finite"):
        _require_finite_float(float("inf"), "cooldown")
    with pytest.raises(ValueError, match="finite"):
        _require_finite_float(10**400, "cooldown")

    assert _require_int(1.0, "who") == 1
    with pytest.raises(ValueError, match="integer"):
        _require_int(1.5, "who")
    with pytest.raises(ValueError, match="integer"):
        _require_int(float("inf"), "who")
    with pytest.raises(ValueError, match="integer"):
        _require_int("not_int", "who")

    assert _parse_position_pct(None) is None
    assert _parse_position_pct(True) is None
    assert _parse_position_pct("bad") is None
    assert _parse_position_pct(float("nan")) is None
    assert _parse_position_pct(float("inf")) is None
    assert _parse_position_pct(10**400) is None
    assert _parse_position_pct("120") == 100
    assert _parse_position_pct("-10") == 0

    for bad_dict in (
        {"who": True, "where": "99", "entity_id": "light.a"},
        {"who": 99, "where": "99", "entity_id": "light.a"},
        {"who": 1, "where": "", "entity_id": "light.a"},
        {"who": 1, "where": "99*1", "entity_id": "light.a"},
        {"who": 18, "where": "51", "dimension": True, "entity_id": "sensor.p"},
        {"who": 1, "where": "99", "entity_id": "light.a", "brightness_step_pct": True},
        {"who": 1, "where": "99", "entity_id": "light.a", "cooldown": float("nan")},
        {"who": 1, "where": "99", "entity_id": "light.a", "periodic_send": float("inf")},
        {"who": 1, "where": "99", "entity_id": "light.a", "min_delta": True},
        {"who": 1, "where": "99", "entity_id": "light.a", "default": float("nan")},
    ):
        with pytest.raises(ValueError):
            ExposeBinding.from_dict(bad_dict)

    # 3. Runtime _build_frames and _async_handle_bus_message guards
    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "96", "entity_id": "light.bad_b", "attribute": "brightness"},
            {"who": 1, "where": "95", "entity_id": "switch.no_b"},
            {"who": 2, "where": "97", "entity_id": "cover.bad_p", "attribute": "current_position"},
            {"who": 4, "where": "50", "entity_id": "sensor.bad_t"},
            {"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.bad_e"},
            {"who": 13},
        ],
    )
    mgr = ExposeManager(hass, entry)
    b_light, b_switch, b_cover, b_temp, b_energy, b_clock = mgr.bindings

    # Subentry flow validation hardening against booleans and non-numeric strings
    flow = ExposeSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_EXPOSE)
    flow.context = {"source": "user"}
    assert (await flow.async_step_user({CONF_WHO: True}))["errors"][CONF_WHO] == "invalid_who"
    assert (await flow.async_step_user({CONF_WHO: 99}))["errors"][CONF_WHO] == "invalid_who"
    assert (
        await flow.async_step_who_18({"where": "51", "entity_id": "sensor.p", CONF_DIMENSION: True})
    )["errors"][CONF_DIMENSION] == "invalid_dimension"
    assert (
        await flow.async_step_who_1({"where": "99", "entity_id": "light.a", CONF_COOLDOWN: True})
    )["errors"]["base"] == "invalid_expose"
    assert (
        await flow.async_step_who_1({"where": "99", "entity_id": "light.a", CONF_COOLDOWN: "bad", CONF_BRIGHTNESS_STEP_PCT: "bad"})
    )["errors"]["base"] == "invalid_expose"

    # WHO=1 brightness: boolean or non-finite falls back safely without raising
    hass.states.async_set("light.bad_b", "on", {"brightness": True})
    frames, _ = mgr._build_frames(b_light, force=True, is_reply=False)
    assert [str(f) for f in frames] == ["*1*1*96##", "*#1*96*#1*200*0##"]

    hass.states.async_set("light.bad_b", "on", {"brightness": float("inf")})
    frames, _ = mgr._build_frames(b_light, force=True, is_reply=False)
    assert [str(f) for f in frames] == ["*1*0*96##"]

    # WHO=1 switch without brightness attribute (or brightness=None / False) queried on dimension=1
    hass.states.async_set("switch.no_b", "on", {"brightness": None})
    frames, _ = mgr._build_frames(b_switch, force=True, is_reply=True, query_dimension=1)
    assert [str(f) for f in frames] == ["*#1*95*#1*200*0##"]

    hass.states.async_set("switch.no_b", "on", {"brightness": False})
    frames, _ = mgr._build_frames(b_switch, force=True, is_reply=True, query_dimension=1)
    assert [str(f) for f in frames] == ["*#1*95*#1*200*0##"]

    # WHO=2 position: non-finite current_position omits shutter level frame cleanly
    hass.states.async_set("cover.bad_p", "open", {"current_position": float("nan")})
    frames, _ = mgr._build_frames(b_cover, force=True, is_reply=False)
    assert [str(f) for f in frames] == ["*2*0*97##"]

    # WHO=4 temperature: boolean, NaN, inf, huge int, and out-of-bounds temperatures produce no frames
    b_temp.default = True
    hass.states.async_set("sensor.bad_t", "unavailable")
    assert mgr._build_frames(b_temp, force=True, is_reply=False) == ([], None)
    b_temp.default = 10**400
    assert mgr._build_frames(b_temp, force=True, is_reply=False) == ([], None)
    b_temp.default = None
    for bad_state in ("nan", "inf", "-inf", "100.0", "-100.0", "150.0"):
        hass.states.async_set("sensor.bad_t", bad_state)
        assert mgr._build_frames(b_temp, force=True, is_reply=False) == ([], None)

    # WHO=18 energy: boolean, NaN, huge int, negative, and kW->W overflow produce no frames
    b_energy.default = True
    hass.states.async_set("sensor.bad_e", "unavailable")
    assert mgr._build_frames(b_energy, force=True, is_reply=False) == ([], None)
    b_energy.default = 10**400
    assert mgr._build_frames(b_energy, force=True, is_reply=False) == ([], None)
    b_energy.default = None
    for bad_state in ("nan", "inf", "-1", "-0.1"):
        hass.states.async_set("sensor.bad_e", bad_state)
        assert mgr._build_frames(b_energy, force=True, is_reply=False) == ([], None)
    hass.states.async_set("sensor.bad_e", "1e308", {"unit_of_measurement": "kW"})
    assert mgr._build_frames(b_energy, force=True, is_reply=False) == ([], None)

    # WHO=13 clock: out-of-range pre-NTP year (1970) degrades gracefully without raising
    import datetime as dt

    with patch(
        "custom_components.myhome.expose.dt_util.now",
        return_value=dt.datetime(1970, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc),
    ):
        assert mgr._build_frames(b_clock, force=True, is_reply=False) == ([], None)

    # Bus message handler ignores out-of-range dim writes without crashing
    gw.send.reset_mock()
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*#1200#9*65##"))
    await mgr.handle_bus_message(OWNMessage.parse("*#1*96*#1*999*0##"))
    await mgr.handle_bus_message(OWNMessage.parse("*#2*97*#10*10*255*0*0##"))
    assert gw.send.call_count == 0

    # 4. Direct expose frame builders (both OWNd >= 2.0.0b12 and where_grammar shim)
    from OWNd.message import (
        OWNAutomationCommand,
        OWNGatewayCommand,
        OWNHeatingCommand,
        OWNLightingCommand,
    )

    with pytest.raises((TypeError, ValueError)):
        OWNLightingCommand.report_brightness("99", True)
    with pytest.raises((TypeError, ValueError)):
        OWNLightingCommand.report_brightness("99", float("inf"))
    with pytest.raises((TypeError, ValueError)):
        OWNLightingCommand.report_brightness("99", 101)
    with pytest.raises((TypeError, ValueError)):
        OWNLightingCommand.report_brightness("", 50)

    assert (
        str(OWNAutomationCommand.report_shutter_level("31", 40, state=10, priority="001"))
        == "*#2*31*10*10*40*001*0##"
    )
    assert (
        str(OWNAutomationCommand.report_shutter_level("31", 40, state=10, priority="00001"))
        == "*#2*31*10*10*40*1*0##"
    )
    with pytest.raises((TypeError, ValueError)):
        OWNAutomationCommand.report_shutter_level("97", False)
    with pytest.raises((TypeError, ValueError)):
        OWNAutomationCommand.report_shutter_level("97", float("inf"))
    with pytest.raises((TypeError, ValueError)):
        OWNAutomationCommand.report_shutter_level("97", 101)
    with pytest.raises((TypeError, ValueError)):
        OWNAutomationCommand.report_shutter_level("97", 50, state=99)

    with pytest.raises((TypeError, ValueError)):
        OWNHeatingCommand.encode_temperature(True)
    with pytest.raises((TypeError, ValueError)):
        OWNHeatingCommand.encode_temperature(float("nan"))
    with pytest.raises((TypeError, ValueError)):
        OWNHeatingCommand.report_temperature("100", 100.0)
    with pytest.raises((TypeError, ValueError)):
        OWNHeatingCommand.write_temperature("100", -100.0)

    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_active_power("51", True)
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_active_power("51", -1)
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_total_energy("51", float("inf"))
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_current_month_energy("51", 100, year=float("inf"))
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_partial_month_energy("51", 100, month=float("inf"))
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_partial_day_energy("51", 100, day=float("inf"))
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_streaming_state("51", duration=float("inf"))
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_streaming_state("51", duration=256)
    with pytest.raises((TypeError, ValueError)):
        OWNEnergyCommand.report_streaming_state("51", duration=60, energy_type=5)

    with pytest.raises((TypeError, ValueError)):
        OWNGatewayCommand.set_datetime("2026-07-15")  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        OWNGatewayCommand.report_datetime("2026-07-15")  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        OWNGatewayCommand.set_date("2026-07-15")  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        OWNGatewayCommand.set_time("14:30:00")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_expose_script_helper_templates_conditions_startup_validation_and_error_containment(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
):
    """Test HA Script execution (templates, conditions, choose/if/repeat/parallel/sequence), startup service checks, and error containment."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState
    from homeassistant.helpers.template import Template as HATemplate

    from custom_components.myhome.expose import (
        ExposeBinding,
        _iter_static_service_calls,
        _stringify_templates,
    )
    from custom_components.myhome.validate import _validate_expose_action

    # 1. Schema validation edge cases for _validate_expose_action and _iter_static_service_calls
    with pytest.raises(vol.Invalid, match="action must be a valid script action"):
        _validate_expose_action(True)
    with pytest.raises(vol.Invalid, match="expose action sequence cannot be empty"):
        _validate_expose_action([])
    with pytest.raises(vol.Invalid, match="expose action sequence cannot be empty"):
        _validate_expose_action({})

    nested_actions = [
        "not_a_dict",
        {"action": "{{ dynamic_service }}"},
        {"action": "invalid_no_dot"},
        {
            "choose": [
                "bad_choice",
                {"conditions": [], "sequence": [{"action": "domain_a.svc_1"}]},
            ],
            "default": [{"action": "domain_b.svc_2"}],
        },
        {
            "if": [],
            "then": [{"repeat": {"count": 1, "sequence": [{"action": "domain_c.svc_3"}]}}],
            "else": [
                {
                    "parallel": [
                        {"action": "domain_d.svc_4"},
                        {"sequence": [{"action": "domain_e.svc_5"}]},
                    ]
                }
            ],
        },
    ]
    assert list(_iter_static_service_calls(nested_actions)) == [
        ("domain_a", "svc_1"),
        ("domain_b", "svc_2"),
        ("domain_c", "svc_3"),
        ("domain_d", "svc_4"),
        ("domain_e", "svc_5"),
    ]

    # 2. Templates ({{ this.state }}, {{ entity_id }}, {{ who }}, {{ where }}) and conditions in Script
    hass.states.async_set("media_player.living_tv", "paused", {"source": "HDMI1"})
    recorded: list[tuple[str, str, dict]] = []

    async def _rec(call):
        recorded.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("notify", "send", _rec)
    hass.services.async_register("light", "turn_on", _rec)

    raw_cfg = expose_schema(
        [
            {
                "who": 1,
                "where": "95",
                "entity_id": "media_player.living_tv",
                "turn_on_action": [
                    {
                        "condition": "template",
                        "value_template": "{{ this.state == 'paused' }}",
                    },
                    {
                        "action": "notify.send",
                        "data": {
                            "msg": "{{ entity_id }} state={{ this.state }} who={{ who }} where={{ where }}",
                        },
                    },
                ],
                "turn_off_action": [
                    {
                        "if": [
                            {
                                "condition": "template",
                                "value_template": "{{ this.state == 'playing' }}",
                            }
                        ],
                        "then": [{"action": "notify.send", "data": {"msg": "was_playing"}}],
                        "else": [{"action": "notify.send", "data": {"msg": "was_not_playing"}}],
                    }
                ],
            }
        ]
    )
    gw = _make_gateway()
    entry = _make_entry(hass, gateway=gw, expose_list=raw_cfg)
    mgr = ExposeManager(hass, entry, gateway=gw)
    await mgr.async_start()

    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*95##"))
    assert recorded[-1] == (
        "notify",
        "send",
        {"msg": "media_player.living_tv state=paused who=1 where=95"},
    )

    await mgr.handle_bus_message(OWNMessage.parse("*1*1000#0*95##"))
    assert recorded[-1] == ("notify", "send", {"msg": "was_not_playing"})
    await mgr.async_stop()

    # 3. Startup warning for unknown service (both when hass.is_running is True and via EVENT_HOMEASSISTANT_STARTED)
    caplog.clear()
    entry_unk = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "96",
                "entity_id": "media_player.living_tv",
                "turn_on_action": [{"action": "nonexistent_domain.typo_service"}],
            }
        ],
    )
    mgr_unk = ExposeManager(hass, entry_unk, gateway=gw)
    await mgr_unk.async_start()
    assert "references unknown service nonexistent_domain.typo_service" in caplog.text
    await mgr_unk.async_stop()

    # Deferred check when hass is not yet running -> fires on EVENT_HOMEASSISTANT_STARTED
    caplog.clear()
    hass.set_state(CoreState.starting)
    try:
        mgr_defer = ExposeManager(hass, entry_unk, gateway=gw)
        # Also test invalid mutated action handling in _async_prepare_action_scripts
        mgr_defer.bindings.append(
            ExposeBinding(
                who=1,
                where="97",
                entity_id="media_player.living_tv",
                turn_on_action=[{"invalid_key": "bad"}],
            )
        )
        await mgr_defer.async_start()
        assert "Invalid expose turn_on_action for WHO=1 WHERE=97" in caplog.text
        assert mgr_defer.bindings[-1].turn_on_action == []
        assert "references unknown service nonexistent_domain.typo_service" not in caplog.text

        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        assert "references unknown service nonexistent_domain.typo_service" in caplog.text
        await mgr_defer.async_stop()

        # Also verify stopping before EVENT_HOMEASSISTANT_STARTED unsubscribes the listener cleanly
        mgr_stop_early = ExposeManager(hass, entry_unk, gateway=gw)
        await mgr_stop_early.async_start()
        assert mgr_stop_early._unsub_ha_started is not None
        await mgr_stop_early.async_stop()
        assert mgr_stop_early._unsub_ha_started is None
    finally:
        hass.set_state(CoreState.running)

    # 4. Runtime error containment per binding: a failing action or service call on binding 1
    #    must not prevent binding 2 from running on a General ON (*1*1*0##) or General OFF (*1*0*0##) frame.
    hass.states.async_set("light.good_lamp", "off")
    entry_multi = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "11",
                "entity_id": "media_player.living_tv",
                "turn_on_action": [{"action": "missing_dom.missing_svc"}],
                "turn_off_action": [],
            },
            {
                "who": 1,
                "where": "12",
                "entity_id": "light.good_lamp",
            },
        ],
    )
    mgr_multi = ExposeManager(hass, entry_multi, gateway=gw)
    await mgr_multi.async_start()

    recorded.clear()
    caplog.clear()
    # General ON (*1*1*0##): binding 1's Script raises ServiceNotFound (caught & logged),
    # binding 2 still calls light.turn_on!
    await mgr_multi.handle_bus_message(OWNMessage.parse("*1*1*0##"))
    assert "Expose turn_on_action failed for WHO=1 WHERE=11" in caplog.text
    assert ("light", "turn_on", {"entity_id": "light.good_lamp"}) in recorded

    # General OFF (*1*0*0##): binding 1 calls missing homeassistant.turn_off (caught & logged by _async_call_service),
    # binding 2 calls missing light.turn_off (caught & logged) without killing the bus listener!
    caplog.clear()
    await mgr_multi.handle_bus_message(OWNMessage.parse("*1*0*0##"))
    assert "Expose service call homeassistant.turn_off failed for WHO=1 WHERE=11" in caplog.text
    assert "Expose service call homeassistant.turn_off failed for WHO=1 WHERE=12" in caplog.text

    # Dynamically added binding after async_start() compiles and caches Script on first run
    assert _stringify_templates(HATemplate("{{ 1 }}", hass)) == "{{ 1 }}"
    dyn_binding = ExposeBinding(
        who=1,
        where="13",
        entity_id="light.good_lamp",
        turn_on_action=[{"action": "notify.send", "data": {"msg": "dyn_13"}}],
    )
    mgr_multi.bindings.append(dyn_binding)
    await mgr_multi.handle_bus_message(OWNMessage.parse("*1*1*13##"))
    assert ("notify", "send", {"msg": "dyn_13"}) in recorded
    assert (dyn_binding.key, "turn_on_action") in mgr_multi._action_scripts
    await mgr_multi.async_stop()


@pytest.mark.asyncio
async def test_unverified_gateway_disables_who4_who18_with_one_warning(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
):
    """An unset OWNd injection flag disables WHO=4/18 bindings and is logged once per binding."""
    hass.states.async_set("sensor.temp", "21.5")
    hass.states.async_set("sensor.power", "450")
    hass.states.async_set("light.lamp", "on")
    expose_list = [
        {"who": 4, "where": "50", "entity_id": "sensor.temp"},
        {"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.power"},
        {"who": 1, "where": "25", "entity_id": "light.lamp"},
    ]
    gw = _make_gateway(profile=H4890Profile())
    entry = _make_entry(hass, gateway=gw, expose_list=expose_list)
    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    caplog.clear()
    await mgr.async_sync_all()
    await mgr.async_sync_all()
    sent = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert sent == ["*1*1*25##", "*1*1*25##"]
    warnings = [r.getMessage() for r in caplog.records if "is disabled" in r.getMessage()]
    assert warnings == [
        "Expose WHO=4 WHERE=50 dimension=0 (sensor.temp) is disabled: gateway H4890 is unverified for "
        "WHO 4 #0 temperature writes (supports_who4_command_injection is unset in OWNd). "
        "Nothing is sent for this binding.",
        "Expose WHO=18 WHERE=51 dimension=113 (sensor.power) is disabled: gateway H4890 is unverified for "
        "WHO 18 dimension reports (supports_who18_response_injection is unset in OWNd). "
        "Nothing is sent for this binding.",
    ]

    # WHO=18 Dim 1200 query & streaming handshake are also suppressed while WHO=18 is blocked
    gw.send.reset_mock()
    gw.send_status_request.reset_mock()
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*1200##"))
    await mgr.handle_bus_message(OWNMessage.parse("*#18*51*#1200#1*5##"))
    assert gw.send.call_count == 0
    assert gw.send_status_request.call_count == 0

    # Real F461 firmware: allows WHO 4 #0 writes, blocks WHO 18 reports (bt_supervisione turns them into READs)
    gw.profile = F461Profile()
    assert mgr._injection_block_reason(4) is None
    assert mgr._injection_block_reason(18) == (
        "gateway F461 does not accept WHO 18 dimension reports (supports_who18_response_injection=False)"
    )

    # Real MH202 firmware: both WHO 4 (#0) and WHO 18 injection explicitly rejected (oracle/backtrace)
    gw.profile = MH202Profile()
    assert mgr._injection_block_reason(4) == (
        "gateway MH202 does not accept WHO 4 #0 temperature writes (supports_who4_command_injection=False)"
    )
    assert mgr._injection_block_reason(18) == (
        "gateway MH202 does not accept WHO 18 dimension reports (supports_who18_response_injection=False)"
    )

    # A gateway that rejects the frames, or no profile yet, gives its own reason
    gw.profile = SimpleNamespace(
        model_name="MH200N",
        supports_dimension_response_injection=False,
        supports_who4_command_injection=False,
        supports_who18_response_injection=False,
    )
    assert mgr._injection_block_reason(4) == (
        "gateway MH200N does not accept WHO 4 #0 temperature writes (supports_who4_command_injection=False)"
    )
    gw.profile = None
    assert mgr._injection_block_reason(18) == (
        "the gateway profile is not known yet, so WHO 18 dimension reports are unverified"
    )
    assert mgr._injection_block_reason(1) is None

    # Once the model resolves to a verified profile, WHO 4 (#0) and WHO 1 send while F461 blocks WHO 18
    gw.profile = F461Profile()
    gw.send_status_request.reset_mock()
    caplog.clear()
    await mgr.async_sync_all()
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == [
        "*#4*50*#0*0215##",
        "*1*1*25##",
    ]
    assert "gateway F461 does not accept WHO 18 dimension reports" in caplog.text

    # On a synthetic profile that accepts both WHO 4 and WHO 18, all three bindings send cleanly
    gw.profile = _synthetic_full_injection_profile()
    gw.send_status_request.reset_mock()
    caplog.clear()
    await mgr.async_sync_all()
    assert [str(c.args[0]) for c in gw.send_status_request.call_args_list] == [
        "*#4*50*#0*0215##",
        "*#18*51*113*450##",
        "*1*1*25##",
    ]
    assert "is disabled" not in caplog.text

    # A 3-digit probe address (WHERE=150) on F461 logs the bt_termo 1..99 restriction once
    gw.profile = F461Profile()
    mgr.bindings[0].where = "150"
    gw.send_status_request.reset_mock()
    caplog.clear()
    await mgr.async_sync_all()
    await mgr.async_sync_all()
    probe_warnings = [r.getMessage() for r in caplog.records if "is disabled" in r.getMessage()]
    assert probe_warnings == [
        "Expose WHO=4 WHERE=150 dimension=0 (sensor.temp) is disabled: gateway F461 only translates "
        "WHO 4 #0 temperature writes on zone master probe addresses 1..99 "
        "(3-digit WHERE=150 is rejected by firmware). Nothing is sent for this binding."
    ]
    await mgr.async_stop()


@pytest.mark.asyncio
async def test_who1_coarse_what_2_to_10_and_translation_presets_map_to_bticino_curve(
    hass: HomeAssistant,
) -> None:
    """Verify WHO=1 virtual dimmer maps WHAT 2..10 and 1000#2..10 via COARSE_PRESET_TO_PERCENT (#466)."""
    hass.states.async_set("light.hue_lamp", "off")
    hass.states.async_set("media_player.sonos", "paused")
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _record_call(call: Any) -> None:
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("light", "turn_on", _record_call)
    hass.services.async_register("media_player", "media_play", _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 1, "where": "96", "entity_id": "light.hue_lamp", "cooldown": 0},
            {"who": 1, "where": "95", "entity_id": "media_player.sonos", "cooldown": 0},
        ],
    )
    mgr = ExposeManager(hass, entry)
    await mgr.async_start()

    expected_curve = [
        (2, 1),
        (3, 10),
        (4, 20),
        (5, 30),
        (6, 40),
        (7, 50),
        (8, 60),
        (9, 75),
        (10, 100),
    ]

    for frame_tpl in ("*1*{what}*96##", "*1*1000#{what}*96##"):
        for what_code, expected_pct in expected_curve:
            gw.send.reset_mock()
            # Clear rx deduplication window so consecutive test frames are never throttled
            mgr._last_rx_by_frame.clear()
            mgr._tx_echo_guard.clear()
            await mgr.handle_bus_message(
                OWNMessage.parse(frame_tpl.format(what=what_code))
            )
            assert calls[-1] == (
                "light",
                "turn_on",
                {"entity_id": "light.hue_lamp", "brightness_pct": expected_pct},
            )
            assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*1*1*96##"]
            assert mgr.bindings[0].last_sent_value == (True, expected_pct)

    # Non-light entity bound to WHO=1 still records mapped pct on last_sent_value and falls back to ON
    gw.send.reset_mock()
    mgr._last_rx_by_frame.clear()
    mgr._tx_echo_guard.clear()
    await mgr.handle_bus_message(OWNMessage.parse("*1*2*95##"))
    assert calls[-1] == (
        "media_player",
        "media_play",
        {"entity_id": "media_player.sonos"},
    )
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*1*1*95##"]
    assert mgr.bindings[1].last_sent_value == (True, 1)

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_expose_subentry_flow_hides_and_rejects_unsupported_gateway_whos(
    hass: HomeAssistant,
) -> None:
    """Gateways without WHO 4/18 injection (e.g. 067292 / H4890 / MH202) hide and reject WHO 4 & 18 (#832)."""
    from custom_components.myhome.expose import effective_expose_profile

    # Auto-created MagicMock gateway profiles (no str model_name and no bool injection flags) resolve to None
    assert effective_expose_profile(MagicMock(), 4) is None

    gw_h4890 = _make_gateway(
        profile=SimpleNamespace(
            model_name="H4890",
            supports_dimension_response_injection=False,
            supports_who4_command_injection=None,
            supports_who18_response_injection=None,
        )
    )
    entry = _make_entry(
        hass,
        gateway=gw_h4890,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_legacy_w4",
                "title": "Exposed WHO 4 WHERE 50",
                "unique_id": None,
                "data": {"who": 4, "where": "50", "entity_id": "sensor.temp"},
            }
        ],
    )
    mgr = ExposeManager(hass, entry)
    entry.runtime_data.expose_manager = mgr
    entry.runtime_data.platforms["climate"] = {}

    flow = ExposeSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_EXPOSE)
    flow.context = {"source": "user"}

    form = await flow.async_step_user(None)
    who_selector = next(iter(form["data_schema"].schema.values()))
    assert who_selector.config["translation_key"] == "expose_who"
    assert who_selector.config["options"] == ["1", "2", "13"]

    # Submitting WHO=4 or WHO=18 on H4890 returns who_injection_unsupported on Step 1 and Step 2
    for blocked_who in ("4", "18"):
        res = await flow.async_step_user({CONF_WHO: blocked_who})
        assert res["type"] == FlowResultType.FORM
        assert res["errors"][CONF_WHO] == "who_injection_unsupported"
    step2_w4 = await flow.async_step_who_4({"where": "51", "entity_id": "sensor.temp"})
    assert step2_w4["errors"]["base"] == "who_injection_unsupported"
    step2_w18 = await flow.async_step_who_18(
        {"where": "51", CONF_DIMENSION: 113, "entity_id": "sensor.temp"}
    )
    assert step2_w18["errors"]["base"] == "who_injection_unsupported"

    # Reconfiguring a pre-existing WHO=4 subentry keeps "4" in Step 1 options so the form renders cleanly
    flow.context = {"source": "reconfigure", "subentry_id": "sub_legacy_w4"}
    reconf_form = await flow.async_step_reconfigure(None)
    reconf_selector = next(iter(reconf_form["data_schema"].schema.values()))
    assert reconf_selector.config["translation_key"] == "expose_who"
    assert reconf_selector.config["options"] == ["1", "2", "4", "13"]

    # When runtime_data is unloaded/None, _gateway_profile_for_who returns None and all 5 WHOs appear
    entry.runtime_data = None
    flow.context = {"source": "user"}
    unloaded_form = await flow.async_step_user(None)
    unloaded_selector = next(iter(unloaded_form["data_schema"].schema.values()))
    assert unloaded_selector.config["translation_key"] == "expose_who"
    assert unloaded_selector.config["options"] == ["1", "2", "4", "13", "18"]


@pytest.mark.asyncio
async def test_climate_discovery_defers_exposed_who4_master_probe_until_real_zone_frame(
    hass: HomeAssistant,
) -> None:
    """Exposed WHO=4 master probes (1..99) do not spawn phantom climate zones, yet preserve real zones (#832)."""
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    from custom_components.myhome.climate import async_setup_entry as climate_setup_entry

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {"who": 4, "where": "50", "entity_id": "sensor.outdoor_temp"},
            {"who": 4, "where": "5", "entity_id": "sensor.living_temp"},
            {"who": 4, "where": "6#4#01", "entity_id": "sensor.annex_temp"},
        ],
    )
    mgr = ExposeManager(hass, entry)
    entry.runtime_data.expose_manager = mgr
    entry.runtime_data.platforms["climate"] = {}

    added_climates: list[Any] = []

    def _add_entities(entities: list[Any]) -> None:
        for ent in entities:
            ent.hass = hass
            added_climates.append(ent)

    await climate_setup_entry(hass, entry, _add_entities)

    async def _emit(raw: str) -> None:
        async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNHeatingEvent.parse(raw))
        await hass.async_block_till_done()

    # 1. Pure virtual master probes on unused zones 50 and 6#4#01 must NOT create phantom climate entities
    await _emit("*#4*50*0*0215##")
    await _emit("*#4*6#4#01*0*0195##")
    # Unexposed zone 8 confirms cleanly once a second distinct zone frame arrives (#966)
    await _emit("*#4*8*0*0204##")
    assert added_climates == []
    await _emit("*4*1*8##")
    assert [ent._where for ent in added_climates] == ["8"]

    # 2. Zone 5 receives exposed master-probe temperature first, then two real zone frames ->
    #    1st real frame is held as a candidate (#966); 2nd confirms Zone 5 AND replays both
    #    the deferred 21.5°C probe temperature and the held 21.0°C setpoint!
    await _emit("*#4*5*0*0215##")
    assert [ent._where for ent in added_climates] == ["8"]
    await _emit("*#4*5*14*0210*1##")
    assert [ent._where for ent in added_climates] == ["8"]
    await _emit("*4*1*5##")
    assert [ent._where for ent in added_climates] == ["8", "5"]
    assert added_climates[1].current_temperature == 21.5
    assert added_climates[1].target_temperature == 21.0


@pytest.mark.asyncio
async def test_who1_virtual_dimmer_unacknowledged_scs_retries_and_hold_up_repeat(
    hass: HomeAssistant,
) -> None:
    """Replay Issue #903: H4652/2 on MH200N virtual WHERE 83 (~0.2 s SCS retries + ~2.0 s 1000#1 hold UP)."""
    hass.states.async_set(
        "light.smart_schlafzimmer",
        "on",
        {"brightness": 128, "supported_color_modes": ["brightness"]},
    )
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _record_call(call: Any) -> None:
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("light", "turn_on", _record_call)
    hass.services.async_register("light", "turn_off", _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "83",
                "entity_id": "light.smart_schlafzimmer",
                "bidirectional": True,
                "brightness_step_pct": 25,
                "cooldown": 0,
            }
        ],
    )
    mgr = ExposeManager(hass, entry, gateway=gw)
    await mgr.async_start()

    clock = [100.0]
    with patch(
        "custom_components.myhome.expose.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        # 1. Exact Issue #903 held-UP trace (with _tx_echo_guard intact):
        #    19:22:17.5 -> *1*1000#1*83## (anchors hold, idempotent turn_on, arms *1*1*83## echo guard)
        #    19:22:17.7 -> *1*1000#1*83## (+0.2 s SCS retry -> absorbed by echo guard)
        #    19:22:19.5 -> *1*1000#1*83## (+2.0 s hold -> +25% step_up)
        #    19:22:19.7 -> *1*1000#1*83## (+0.2 s SCS retry -> dropped by SAME_GATEWAY_TRANSLATION_RETRY_S)
        #    19:22:21.6 -> *1*1000#1*83## (+2.1 s hold -> +25% step_up)
        clock[0] = 117.5
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*83##"))
        clock[0] = 117.7
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*83##"))
        clock[0] = 119.5
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*83##"))
        clock[0] = 119.7
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*83##"))
        clock[0] = 121.6
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*83##"))

        assert calls == [
            ("light", "turn_on", {"entity_id": "light.smart_schlafzimmer"}),
            (
                "light",
                "turn_on",
                {"entity_id": "light.smart_schlafzimmer", "brightness_step_pct": 25},
            ),
            (
                "light",
                "turn_on",
                {"entity_id": "light.smart_schlafzimmer", "brightness_step_pct": 25},
            ),
        ]

        # 2. Held-DOWN trace with ~0.2 s SCS retries applies -25% once per ~2 s cycle (never -50%)
        calls.clear()
        clock[0] = 130.0
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#31*83##"))
        clock[0] = 130.2
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#31*83##"))
        clock[0] = 132.0
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#31*83##"))
        clock[0] = 132.2
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#31*83##"))

        assert calls == [
            (
                "light",
                "turn_on",
                {"entity_id": "light.smart_schlafzimmer", "brightness_step_pct": -25},
            ),
            (
                "light",
                "turn_on",
                {"entity_id": "light.smart_schlafzimmer", "brightness_step_pct": -25},
            ),
        ]

        # 3. Fastest legitimate dimmer step cadence in repository fixtures (0.395 s / 0.402 s on H4890,
        #    0.445 s on MH201, 0.483 s on F454) is preserved, even if a 0.200 s retry arrived in between.
        calls.clear()
        clock[0] = 140.000
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#30*83##"))
        clock[0] = 140.200
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#30*83##"))
        clock[0] = 140.395
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#30*83##"))
        clock[0] = 140.797
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#30*83##"))

        assert len(calls) == 3
        assert all(
            c
            == (
                "light",
                "turn_on",
                {"entity_id": "light.smart_schlafzimmer", "brightness_step_pct": 25},
            )
            for c in calls
        )

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_who1_hold_up_safety_guards_scope_off_reset_and_non_dimmable_targets(
    hass: HomeAssistant,
) -> None:
    """Ensure 1000#1 hold-up respects the 1.6..3.0 s window, requires an already-on target, and resets cleanly."""
    hass.states.async_set(
        "light.dim_lamp",
        "on",
        {"supported_color_modes": ["brightness"]},
    )
    hass.states.async_set(
        "light.onoff_lamp",
        "on",
        {"supported_color_modes": ["onoff"]},
    )
    hass.states.async_set("switch.wall_plug", "on")
    hass.states.async_set("media_player.bedroom_sonos", "playing")
    hass.states.async_set("cover.bedroom_blind", "opening")

    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _record_call(call: Any) -> None:
        calls.append((call.domain, call.service, dict(call.data)))

    for dom, svc in (
        ("light", "turn_on"),
        ("light", "turn_off"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
        ("media_player", "volume_up"),
        ("cover", "open_cover"),
        ("homeassistant", "turn_on"),
        ("notify", "send"),
    ):
        hass.services.async_register(dom, svc, _record_call)

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        expose_list=[
            {
                "who": 1,
                "where": "81",
                "entity_id": "light.dim_lamp",
                "brightness_step_pct": 20,
                "cooldown": 0,
            },
            {
                "who": 1,
                "where": "82",
                "entity_id": "light.onoff_lamp",
                "brightness_step_pct": 20,
                "cooldown": 0,
            },
            {
                "who": 1,
                "where": "84",
                "entity_id": "switch.wall_plug",
                "cooldown": 0,
            },
            {
                "who": 1,
                "where": "85",
                "entity_id": "media_player.bedroom_sonos",
                "cooldown": 0,
            },
            {
                "who": 1,
                "where": "86",
                "turn_on_action": [{"action": "notify.send", "data": {"msg": "on_86"}}],
                "cooldown": 0,
            },
            {
                "who": 1,
                "where": "87",
                "turn_on_action": [{"action": "notify.send", "data": {"msg": "on_87"}}],
                "step_up_action": [{"action": "notify.send", "data": {"msg": "up_87"}}],
                "cooldown": 0,
            },
            {
                "who": 1,
                "where": "88",
                "entity_id": "cover.bedroom_blind",
                "cooldown": 0,
            },
            {
                "who": 1,
                "where": "89",
                "entity_id": "light.missing_state_object",
                "brightness_step_pct": 20,
                "cooldown": 0,
            },
        ],
    )
    mgr = ExposeManager(hass, entry, gateway=gw)
    await mgr.async_start()

    clock = [200.0]
    with patch(
        "custom_components.myhome.expose.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        # 1. Single short tap followed > 3.0 s later by another short tap stays idempotent turn_on
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 203.5
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        assert calls == [
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
        ]

        # 2. Quick double-presses (< 1.6 s, even after a +0.2 s SCS retry consumed the echo guard,
        #    and at +1.488 s as in MH200N trace 2026-09-25T18-53-55) stay idempotent turn_on
        calls.clear()
        clock[0] = 210.000
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 210.200  # SCS retry consumes _tx_echo_guard["*1*1000#1*81##"]
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 210.900  # quick second press at +0.9 s (< 1.6 s) -> turn_on
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 211.100  # SCS retry consumes _tx_echo_guard["*1*1000#1*81##"]
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 212.388  # +1.488 s after 210.900 (< 1.6 s) -> turn_on
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        assert calls == [
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
        ]

        # 3. Light still OFF or UNAVAILABLE (slow cloud bulb / hold started from off):
        #    +2.0 s repeat does NOT step from 0; once HA state becomes "on", next +2.0 s repeat steps!
        calls.clear()
        hass.states.async_set(
            "light.dim_lamp",
            "off",
            {"supported_color_modes": ["brightness"]},
        )
        clock[0] = 216.0
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 216.2
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 218.0  # +2.0 s, bulb still "off" -> plain turn_on, NOT brightness_step_pct
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 218.2
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        hass.states.async_set(
            "light.dim_lamp",
            "unavailable",
            {"supported_color_modes": ["brightness"]},
        )
        clock[0] = 220.0  # +2.0 s, bulb "unavailable" -> plain turn_on
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 220.2
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        hass.states.async_set(
            "light.dim_lamp",
            "on",
            {"brightness": 204, "supported_color_modes": ["brightness"]},
        )
        clock[0] = 222.0  # +2.0 s, bulb now "on" -> steps +20%!
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        assert calls == [
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
            (
                "light",
                "turn_on",
                {"entity_id": "light.dim_lamp", "brightness_step_pct": 20},
            ),
        ]

        # 4. ON -> OFF -> ON: OFF supersedes echo guard and resets hold state so next ON is turn_on
        calls.clear()
        clock[0] = 226.0
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        clock[0] = 226.8
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#0*81##"))
        clock[0] = 228.2  # 2.2 s after initial ON, 1.4 s after OFF -> turn_on, not step_up
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        assert calls == [
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
            ("light", "turn_off", {"entity_id": "light.dim_lamp"}),
            ("light", "turn_on", {"entity_id": "light.dim_lamp"}),
        ]

        # 5. Intervening coarse preset (*1*1000#5*81##) and dim write (*#1*81*#1*150*0##) reset hold state
        clock[0] = 228.6
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#5*81##"))
        clock[0] = 230.4  # 2.2 s after 228.2 ON (inside 1.6..3.0 s) and 1.8 s after preset (> 1.5 s echo guard)
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        assert calls[-1] == ("light", "turn_on", {"entity_id": "light.dim_lamp"})

        clock[0] = 230.8
        await mgr.handle_bus_message(OWNMessage.parse("*#1*81*#1*150*0##"))
        clock[0] = 232.6  # 2.2 s after 230.4 ON and 1.8 s after dim write -> turn_on
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        assert calls[-1] == ("light", "turn_on", {"entity_id": "light.dim_lamp"})

        # 6. Area / General ON (*1*1000#1*8##, *1*1*0##) and non-translation *1*1*81## never step brightness
        calls.clear()
        clock[0] = 234.6
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*8##"))
        clock[0] = 236.6
        await mgr.handle_bus_message(OWNMessage.parse("*1*1*0##"))
        clock[0] = 238.6
        await mgr.handle_bus_message(OWNMessage.parse("*1*1*81##"))
        assert not any("brightness_step_pct" in data for _, _, data in calls)

        # 7. Non-dimmable light (onoff), switch, missing-state light, and action-only without step_up_action
        calls.clear()
        for where_code in ("82", "84", "86", "89"):
            clock[0] += 2.0
            await mgr.handle_bus_message(OWNMessage.parse(f"*1*1000#1*{where_code}##"))
            clock[0] += 2.0
            await mgr.handle_bus_message(OWNMessage.parse(f"*1*1000#1*{where_code}##"))
        assert calls == [
            ("light", "turn_on", {"entity_id": "light.onoff_lamp"}),
            ("light", "turn_on", {"entity_id": "light.onoff_lamp"}),
            ("switch", "turn_on", {"entity_id": "switch.wall_plug"}),
            ("switch", "turn_on", {"entity_id": "switch.wall_plug"}),
            ("notify", "send", {"msg": "on_86"}),
            ("notify", "send", {"msg": "on_86"}),
            ("light", "turn_on", {"entity_id": "light.missing_state_object"}),
            ("light", "turn_on", {"entity_id": "light.missing_state_object"}),
        ]

        # 8. Media player, active cover, and action-only WITH step_up_action DO step up on held 1000#1
        calls.clear()
        for where_code in ("85", "87", "88"):
            clock[0] += 2.0
            await mgr.handle_bus_message(OWNMessage.parse(f"*1*1000#1*{where_code}##"))
            clock[0] += 2.0
            await mgr.handle_bus_message(OWNMessage.parse(f"*1*1000#1*{where_code}##"))
        assert calls == [
            ("homeassistant", "turn_on", {"entity_id": "media_player.bedroom_sonos"}),
            ("media_player", "volume_up", {"entity_id": "media_player.bedroom_sonos"}),
            ("notify", "send", {"msg": "on_87"}),
            ("notify", "send", {"msg": "up_87"}),
            ("homeassistant", "turn_on", {"entity_id": "cover.bedroom_blind"}),
            ("cover", "open_cover", {"entity_id": "cover.bedroom_blind"}),
        ]

        # 9. _last_translation_rx_by_target bounded pruning when > 64 entries
        for idx in range(70):
            mgr._last_translation_rx_by_target[("old_src", 1, str(idx))] = (
                f"*1*1000#1*{idx}##",
                clock[0] - 10.0,
            )
        clock[0] += 4.0
        await mgr.handle_bus_message(OWNMessage.parse("*1*1000#1*81##"))
        assert len(mgr._last_translation_rx_by_target) < 10

    await mgr.async_stop()


@pytest.mark.asyncio
async def test_expose_subentry_flow_custom_actions_and_action_only_bindings(
    hass: HomeAssistant,
) -> None:
    """Verify UI ExposeSubentryFlowHandler ActionSelectors, timedelta JSON persistence, and WHO gating (#903)."""
    from homeassistant.helpers import json as ha_json
    from homeassistant.helpers import selector

    from custom_components.myhome.const import (
        CONF_STEP_DOWN_ACTION,
        CONF_STEP_UP_ACTION,
        CONF_TURN_OFF_ACTION,
        CONF_TURN_ON_ACTION,
    )

    gw = _make_gateway()
    entry = _make_entry(
        hass,
        gateway=gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_act_1",
                "title": "WHO 1 / WHERE 83 (custom actions)",
                "unique_id": None,
                "data": {
                    "who": 1,
                    "where": "83",
                    "turn_on_action": [
                        {"action": "light.turn_on", "target": {"entity_id": "light.govee"}}
                    ],
                },
            },
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_who2",
                "title": "WHO 2 / WHERE 31 (cover.blind)",
                "unique_id": None,
                "data": {
                    "who": 2,
                    "where": "31",
                    "entity_id": "cover.blind",
                },
            },
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_who4",
                "title": "WHO 4 / WHERE 50 (sensor.temp)",
                "unique_id": None,
                "data": {
                    "who": 4,
                    "where": "50",
                    "entity_id": "sensor.temp",
                },
            },
        ],
    )
    mgr = ExposeManager(hass, entry, gateway=gw)
    entry.runtime_data.expose_manager = mgr

    flow = ExposeSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_EXPOSE)
    flow.context = {"source": "user"}

    # 1. Step 1 -> WHO=1 Step 2 form exposes all 4 ActionSelector fields
    step1_res = await flow.async_step_user(None)
    assert step1_res["step_id"] == "user"
    form_res = await flow.async_step_user({CONF_WHO: "1"})
    assert form_res["step_id"] == "who_1"
    schema_map = {
        getattr(k, "schema", k): v for k, v in form_res["data_schema"].schema.items()
    }
    for action_key in (
        CONF_TURN_ON_ACTION,
        CONF_TURN_OFF_ACTION,
        CONF_STEP_UP_ACTION,
        CONF_STEP_DOWN_ACTION,
    ):
        assert isinstance(schema_map[action_key], selector.ActionSelector)

    # 2. Empty [] / None action values from HA frontend are omitted cleanly
    with patch.object(hass.config_entries, "async_schedule_reload"):
        empty_act_res = await flow.async_step_who_1(
            {
                "where": "84",
                "entity_id": "light.govee",
                CONF_TURN_ON_ACTION: [],
                CONF_TURN_OFF_ACTION: None,
                CONF_STEP_UP_ACTION: [],
                CONF_STEP_DOWN_ACTION: [],
            }
        )
    assert empty_act_res["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_TURN_ON_ACTION not in empty_act_res["data"]

    # 3. WHO=1 without entity_id AND without actions requires entity_id; invalid non-dict/list action fails
    no_target = await flow.async_step_who_1({"where": "85"})
    assert no_target["errors"]["entity_id"] == "entity_required"

    bad_act = await flow.async_step_who_1(
        {
            "where": "85",
            CONF_TURN_ON_ACTION: 12345,
        }
    )
    assert bad_act["errors"]["base"] == "invalid_expose"

    # 4. WHO=4/13/18 reject non-empty custom actions with an explicit form error (instead of silently
    #    dropping them), omit action fields on the re-rendered WHO=4 form, and accept empty [] payloads
    who4_no_entity = await flow.async_step_who_4(
        {
            "where": "51",
            CONF_TURN_ON_ACTION: [{"action": "light.turn_on"}],
        }
    )
    assert who4_no_entity["errors"] == {
        "base": "action_not_supported_for_who",
        "entity_id": "entity_required",
    }
    who4_form_keys = {
        getattr(k, "schema", k) for k in who4_no_entity["data_schema"].schema
    }
    for action_key in (
        CONF_TURN_ON_ACTION,
        CONF_TURN_OFF_ACTION,
        CONF_STEP_UP_ACTION,
        CONF_STEP_DOWN_ACTION,
    ):
        assert action_key not in who4_form_keys

    who4_with_action = await flow.async_step_who_4(
        {
            "where": "51",
            "entity_id": "sensor.temp",
            CONF_TURN_ON_ACTION: [{"action": "light.turn_on"}],
        }
    )
    assert who4_with_action["type"] == FlowResultType.FORM
    assert who4_with_action["errors"] == {"base": "action_not_supported_for_who"}

    with patch.object(hass.config_entries, "async_schedule_reload"):
        who4_empty_action = await flow.async_step_who_4(
            {
                "where": "51",
                "entity_id": "sensor.temp",
                CONF_TURN_ON_ACTION: [],
            }
        )
    assert who4_empty_action["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_TURN_ON_ACTION not in who4_empty_action["data"]

    # WHO=2 accepts turn_on_action / turn_off_action, but rejects step_up_action / step_down_action
    who2_step_only = await flow.async_step_who_2(
        {
            "where": "32",
            CONF_STEP_UP_ACTION: [{"action": "cover.open_cover"}],
        }
    )
    assert who2_step_only["errors"] == {
        "base": "action_not_supported_for_who",
        "entity_id": "entity_required",
    }

    who2_entity_with_step = await flow.async_step_who_2(
        {
            "where": "32",
            "entity_id": "cover.blind",
            CONF_STEP_UP_ACTION: [{"action": "cover.open_cover"}],
        }
    )
    assert who2_entity_with_step["type"] == FlowResultType.FORM
    assert who2_entity_with_step["errors"] == {"base": "action_not_supported_for_who"}

    with patch.object(hass.config_entries, "async_schedule_reload"):
        who2_turn_on = await flow.async_step_who_2(
            {
                "where": "32",
                CONF_TURN_ON_ACTION: [{"action": "cover.open_cover"}],
                CONF_STEP_UP_ACTION: [],
            }
        )
    assert who2_turn_on["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_TURN_ON_ACTION in who2_turn_on["data"]
    assert CONF_STEP_UP_ACTION not in who2_turn_on["data"]

    # 5. Custom actions with delay / time values remain JSON-serializable for Store (prepare_save_json)
    #    in both list and single-dict forms, and compile cleanly when loaded by ExposeManager
    with patch.object(hass.config_entries, "async_schedule_reload"):
        delay_res = await flow.async_step_who_1(
            {
                "where": "86",
                CONF_TURN_ON_ACTION: [
                    {"delay": {"hours": 0, "minutes": 0, "seconds": 0, "milliseconds": 5}},
                    {"action": "light.turn_on", "target": {"entity_id": "light.govee"}},
                ],
                CONF_TURN_OFF_ACTION: {
                    "delay": {"hours": 0, "minutes": 0, "seconds": 0, "milliseconds": 5}
                },
                CONF_STEP_UP_ACTION: [
                    {
                        "action": "light.turn_on",
                        "target": {"entity_id": "light.govee"},
                        "data": {"brightness_step_pct": 25},
                    }
                ],
                CONF_STEP_DOWN_ACTION: [
                    {
                        "action": "light.turn_on",
                        "target": {"entity_id": "light.govee"},
                        "data": {"brightness_step_pct": -25},
                    }
                ],
            }
        )
    assert delay_res["type"] == FlowResultType.CREATE_ENTRY
    assert delay_res["title"] == "WHO 1 / WHERE 86 (custom actions)"
    # Must serialize through Home Assistant's config_entries Store serializer without SerializationError
    ha_json.prepare_save_json({"data": dict(delay_res["data"])}, encoder=None)
    assert delay_res["data"][CONF_TURN_ON_ACTION][0] == {
        "delay": {"hours": 0, "minutes": 0, "seconds": 0, "milliseconds": 5}
    }
    assert delay_res["data"][CONF_TURN_OFF_ACTION] == [
        {"delay": {"hours": 0, "minutes": 0, "seconds": 0, "milliseconds": 5}}
    ]

    # Verify ExposeManager loads and executes the persisted delay + service sequence
    ran_calls: list[str] = []

    async def _on_govee(call: Any) -> None:
        ran_calls.append(call.service)

    hass.services.async_register("light", "turn_on", _on_govee)
    entry_delay = _make_entry(
        hass,
        gateway=gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_delay",
                "title": delay_res["title"],
                "unique_id": None,
                "data": dict(delay_res["data"]),
            }
        ],
    )
    mgr_delay = ExposeManager(hass, entry_delay, gateway=gw)
    await mgr_delay.async_start()
    await mgr_delay.handle_bus_message(OWNMessage.parse("*1*1000#1*86##"))
    assert ran_calls == ["turn_on"]
    await mgr_delay.async_stop()

    # 6. Reconfigure forms: WHO=2 shows only turn_on/turn_off; WHO=4 shows none; WHO=1 pre-populates & clears
    flow.context = {"source": "reconfigure", "subentry_id": "sub_who2"}
    reconf_w2_s1 = await flow.async_step_reconfigure(None)
    assert reconf_w2_s1["step_id"] == "reconfigure"
    reconf_who2 = await flow.async_step_reconfigure({CONF_WHO: "2"})
    assert reconf_who2["step_id"] == "who_2"
    who2_keys = {getattr(k, "schema", k) for k in reconf_who2["data_schema"].schema}
    assert CONF_TURN_ON_ACTION in who2_keys
    assert CONF_TURN_OFF_ACTION in who2_keys
    assert CONF_STEP_UP_ACTION not in who2_keys
    assert CONF_STEP_DOWN_ACTION not in who2_keys

    flow.context = {"source": "reconfigure", "subentry_id": "sub_who4"}
    reconf_who4 = await flow.async_step_reconfigure({CONF_WHO: "4"})
    assert reconf_who4["step_id"] == "who_4"
    who4_reconf_keys = {
        getattr(k, "schema", k) for k in reconf_who4["data_schema"].schema
    }
    assert CONF_TURN_ON_ACTION not in who4_reconf_keys

    flow.context = {"source": "reconfigure", "subentry_id": "sub_act_1"}
    reconf_form = await flow.async_step_reconfigure({CONF_WHO: "1"})
    assert reconf_form["step_id"] == "who_1"
    reconf_keys = {
        getattr(k, "schema", k): k for k in reconf_form["data_schema"].schema
    }
    assert reconf_keys[CONF_EXPOSE_AREA].description == {"suggested_value": "8"}
    assert reconf_keys[CONF_EXPOSE_POINT].description == {"suggested_value": "3"}
    assert reconf_keys[CONF_TURN_ON_ACTION].description == {
        "suggested_value": [
            {"action": "light.turn_on", "target": {"entity_id": "light.govee"}}
        ]
    }

    with patch.object(hass.config_entries, "async_schedule_reload"):
        reconf_clear = await flow.async_step_who_1(
            {
                CONF_EXPOSE_AREA: "8",
                CONF_EXPOSE_POINT: "3",
                "entity_id": "light.govee",
                CONF_TURN_ON_ACTION: [],
                CONF_STEP_UP_ACTION: [
                    {"delay": {"hours": 0, "minutes": 0, "seconds": 2, "milliseconds": 0}},
                    {"condition": "time", "after": "00:00:00"},
                ],
            }
        )
    assert reconf_clear["type"] == FlowResultType.ABORT
    assert reconf_clear["reason"] == "reconfigure_successful"
    assert CONF_TURN_ON_ACTION not in entry.subentries["sub_act_1"].data
    ha_json.prepare_save_json(
        {"data": dict(entry.subentries["sub_act_1"].data)}, encoder=None
    )

    # 7. End-to-end Home Assistant SubentryFlowManager + ConfigEntries._data_to_save() Store serialization
    with patch.object(hass.config_entries, "async_schedule_reload"):
        e2e_init = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_EXPOSE),
            context={"source": "user"},
        )
        assert e2e_init["step_id"] == "user"
        e2e_step2 = await hass.config_entries.subentries.async_configure(
            e2e_init["flow_id"],
            {CONF_WHO: "1"},
        )
        assert e2e_step2["step_id"] == "who_1"
        e2e_done = await hass.config_entries.subentries.async_configure(
            e2e_step2["flow_id"],
            {
                "where": "89",
                CONF_TURN_ON_ACTION: [
                    {"delay": {"hours": 0, "minutes": 0, "seconds": 1, "milliseconds": 0}},
                    {"condition": "time", "after": "00:00:00"},
                    {"action": "light.turn_on", "target": {"entity_id": "light.govee"}},
                ],
            },
        )
    assert e2e_done["type"] == FlowResultType.CREATE_ENTRY
    ha_json.prepare_save_json(hass.config_entries._data_to_save(), encoder=None)


@pytest.mark.asyncio
async def test_expose_subentry_two_step_hybrid_wizard_and_reconfigure(
    hass: HomeAssistant,
) -> None:
    """Verify Option C 2-step WHO hybrid A/PL wizard, field hints, decluttering, and reconfigure (#969)."""
    gw = _make_gateway()
    entry = _make_entry(hass, gateway=gw)
    mgr = ExposeManager(hass, entry, gateway=gw)
    entry.runtime_data.expose_manager = mgr

    async def _start_who(who: str) -> Any:
        init_res = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_EXPOSE),
            context={"source": "user"},
        )
        assert init_res["step_id"] == "user"
        assert init_res["last_step"] is False
        return await hass.config_entries.subentries.async_configure(
            init_res["flow_id"],
            {CONF_WHO: who},
        )

    # 1. WHO=1 via A / PL / interface pickers -> canonical WHERE strings, zero form-only keys stored
    with patch.object(hass.config_entries, "async_schedule_reload"):
        s_w1_if = await _start_who("1")
        assert s_w1_if["step_id"] == "who_1"
        assert s_w1_if["last_step"] is True
        res_0812_if = await hass.config_entries.subentries.async_configure(
            s_w1_if["flow_id"],
            {
                CONF_EXPOSE_AREA: "8",
                CONF_EXPOSE_POINT: "12",
                CONF_BUS_INTERFACE: "01",
                "entity_id": "light.hue_living",
            },
        )
        assert res_0812_if["type"] == FlowResultType.CREATE_ENTRY
        assert res_0812_if["data"][CONF_WHO] == 1
        assert res_0812_if["data"]["where"] == "0812#4#01"
        for form_only_key in (CONF_EXPOSE_AREA, CONF_EXPOSE_POINT, CONF_BUS_INTERFACE):
            assert form_only_key not in res_0812_if["data"]

        s_w1_a0 = await _start_who("1")
        res_08 = await hass.config_entries.subentries.async_configure(
            s_w1_a0["flow_id"],
            {
                CONF_EXPOSE_AREA: "0",
                CONF_EXPOSE_POINT: "8",
                CONF_BUS_INTERFACE: "none",
                "entity_id": "light.hue_hall",
            },
        )
        assert res_08["type"] == FlowResultType.CREATE_ENTRY
        assert res_08["data"]["where"] == "08"

        # WHO=2 via A / PL without interface (defaults to Main bus)
        s_w2 = await _start_who("2")
        assert s_w2["step_id"] == "who_2"
        res_1008 = await hass.config_entries.subentries.async_configure(
            s_w2["flow_id"],
            {
                CONF_EXPOSE_AREA: "10",
                CONF_EXPOSE_POINT: "8",
                "entity_id": "cover.terrace",
            },
        )
        assert res_1008["type"] == FlowResultType.CREATE_ENTRY
        assert res_1008["data"][CONF_WHO] == 2
        assert res_1008["data"]["where"] == "1008"

        # 2. WHO=1 via raw WHERE override (including 0008->08 normalization and precedence over A/PL)
        s_raw = await _start_who("1")
        res_raw_88 = await hass.config_entries.subentries.async_configure(
            s_raw["flow_id"],
            {"where": "88", "entity_id": "light.raw"},
        )
        assert res_raw_88["type"] == FlowResultType.CREATE_ENTRY
        assert res_raw_88["data"]["where"] == "88"

        s_raw_norm = await _start_who("1")
        res_raw_0008 = await hass.config_entries.subentries.async_configure(
            s_raw_norm["flow_id"],
            {"where": "0008#4#02", "entity_id": "light.norm"},
        )
        assert res_raw_0008["type"] == FlowResultType.CREATE_ENTRY
        assert res_raw_0008["data"]["where"] == "08#4#02"

        s_prec = await _start_who("1")
        res_prec = await hass.config_entries.subentries.async_configure(
            s_prec["flow_id"],
            {
                CONF_EXPOSE_AREA: "1",
                CONF_EXPOSE_POINT: "1",
                CONF_BUS_INTERFACE: "05",
                "where": "77",
                "entity_id": "light.override",
            },
        )
        assert res_prec["type"] == FlowResultType.CREATE_ENTRY
        assert res_prec["data"]["where"] == "77"

    # 3. Targeted field-level validation errors & description_placeholders
    s_err = await _start_who("1")
    placeholder_cases = [
        (
            "0808",
            "invalid_where_use_2_digits",
            {"raw": "0808", "suggested": "88", "area": "8", "point": "8"},
        ),
        (
            "812",
            "invalid_where_use_4_digits",
            {"raw": "812", "suggested": "0812", "area": "8", "point": "12"},
        ),
        (
            "012",
            "invalid_where_use_4_digits",
            {"raw": "012", "suggested": "0012", "area": "0", "point": "12"},
        ),
        (
            "108",
            "invalid_where_use_4_digits",
            {"raw": "108", "suggested": "1008", "area": "10", "point": "8"},
        ),
        ("80", "invalid_where_pl_zero", {"raw": "80"}),
        ("1105", "invalid_where_apl_range", {"raw": "1105"}),
    ]
    for bad_where, exp_err, exp_placeholders in placeholder_cases:
        err_res = await hass.config_entries.subentries.async_configure(
            s_err["flow_id"],
            {"where": bad_where, "entity_id": "light.bad"},
        )
        assert err_res["type"] == FlowResultType.FORM
        assert err_res["errors"]["where"] == exp_err
        assert err_res["description_placeholders"] == exp_placeholders

    for bad_where, exp_err in (
        ("0", "invalid_where_group_or_scope"),
        ("88#4#16", "invalid_where_interface"),
        ("88#4#00", "invalid_where_interface"),
        ("0808#4#00", "invalid_where_interface"),
        ("812#4#10", "invalid_where_interface"),
        ("*1*1*88##", "invalid_where_apl"),
        ("*1*1*88#4#01##", "invalid_where_apl"),
        ("foo#bar", "invalid_where_apl"),
    ):
        err_res = await hass.config_entries.subentries.async_configure(
            s_err["flow_id"],
            {"where": bad_where, "entity_id": "light.bad"},
        )
        assert err_res["type"] == FlowResultType.FORM
        assert err_res["errors"]["where"] == exp_err

    missing_apl = await hass.config_entries.subentries.async_configure(
        s_err["flow_id"],
        {"entity_id": "light.missing_apl"},
    )
    assert missing_apl["errors"] == {
        CONF_EXPOSE_AREA: "area_required",
        CONF_EXPOSE_POINT: "point_required",
    }

    dup_err = await hass.config_entries.subentries.async_configure(
        s_err["flow_id"],
        {CONF_EXPOSE_AREA: "8", CONF_EXPOSE_POINT: "8", "entity_id": "light.dup"},
    )
    assert dup_err["type"] == FlowResultType.FORM
    assert dup_err["errors"] == {"base": "already_configured"}

    # WHO=4 & WHO=18 targeted WHERE validation
    s_w4_err = await _start_who("4")
    w4_bad = await hass.config_entries.subentries.async_configure(
        s_w4_err["flow_id"],
        {"where": "050", "entity_id": "sensor.t"},
    )
    assert w4_bad["errors"]["where"] == "invalid_where_who4"

    s_w18_err = await _start_who("18")
    w18_bad = await hass.config_entries.subentries.async_configure(
        s_w18_err["flow_id"],
        {"where": "12", CONF_DIMENSION: "113", "entity_id": "sensor.p"},
    )
    assert w18_bad["errors"]["where"] == "invalid_where_who18"

    # 4. Exact per-WHO schema decluttering across all 5 steps
    expected_step_keys = {
        "1": {
            "area",
            "point",
            "interface",
            "where",
            "entity_id",
            "attribute",
            "cooldown",
            "periodic_send",
            "respond_to_read",
            "bidirectional",
            "brightness_step_pct",
            "on_states",
            "value_template",
            "turn_on_action",
            "turn_off_action",
            "step_up_action",
            "step_down_action",
        },
        "2": {
            "area",
            "point",
            "interface",
            "where",
            "entity_id",
            "attribute",
            "cooldown",
            "periodic_send",
            "respond_to_read",
            "bidirectional",
            "value_template",
            "turn_on_action",
            "turn_off_action",
        },
        "4": {
            "where",
            "entity_id",
            "attribute",
            "cooldown",
            "min_delta",
            "periodic_send",
            "respond_to_read",
            "value_template",
        },
        "13": {
            "dimension",
            "periodic_send",
            "respond_to_read",
        },
        "18": {
            "where",
            "dimension",
            "entity_id",
            "attribute",
            "cooldown",
            "min_delta",
            "periodic_send",
            "respond_to_read",
            "value_template",
        },
    }
    for who_code, exp_keys in expected_step_keys.items():
        step_res = await _start_who(who_code)
        actual_keys = {getattr(k, "schema", k) for k in step_res["data_schema"].schema}
        assert actual_keys == exp_keys, f"WHO={who_code} schema mismatch"

    # 5. Reconfigure pre-fill (0812#4#01 -> area=8, point=12, interface=01, where="")
    #    & clearing interface via frontend 'x' (omitting CONF_BUS_INTERFACE) -> 0813 on main bus
    sub_0812_id = next(
        sid
        for sid, sub in entry.subentries.items()
        if sub.data.get("where") == "0812#4#01"
    )
    reconf_init = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_EXPOSE),
        context={"source": "reconfigure", "subentry_id": sub_0812_id},
    )
    assert reconf_init["step_id"] == "reconfigure"
    reconf_s2 = await hass.config_entries.subentries.async_configure(
        reconf_init["flow_id"],
        {CONF_WHO: "1"},
    )
    assert reconf_s2["step_id"] == "who_1"
    s2_map = {getattr(k, "schema", k): k for k in reconf_s2["data_schema"].schema}
    assert s2_map[CONF_EXPOSE_AREA].description == {"suggested_value": "8"}
    assert s2_map[CONF_EXPOSE_POINT].description == {"suggested_value": "12"}
    assert s2_map[CONF_BUS_INTERFACE].description == {"suggested_value": "01"}
    iface_selector = reconf_s2["data_schema"].schema[s2_map[CONF_BUS_INTERFACE]]
    assert iface_selector.config["options"] == [
        "none",
        *(f"{i:02d}" for i in range(1, 10)),
        *(f"{i:02d}" for i in range(11, 16)),
    ]
    assert s2_map["where"].description == {"suggested_value": ""}

    with patch.object(hass.config_entries, "async_schedule_reload"):
        reconf_done = await hass.config_entries.subentries.async_configure(
            reconf_s2["flow_id"],
            {
                CONF_EXPOSE_AREA: "8",
                CONF_EXPOSE_POINT: "13",
                "where": "",
                "entity_id": "light.hue_living",
            },
        )
    assert reconf_done["type"] == FlowResultType.ABORT
    assert reconf_done["reason"] == "reconfigure_successful"
    assert entry.subentries[sub_0812_id].data["where"] == "0813"
    assert CONF_EXPOSE_AREA not in entry.subentries[sub_0812_id].data

    # 6. Cross-WHO switching on reconfigure:
    #    (a) WHO=1 ("88") -> WHO=2 preserves A=8, PL=8
    sub_88_id = next(
        sid for sid, sub in entry.subentries.items() if sub.data.get("where") == "88"
    )
    sw12_init = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_EXPOSE),
        context={"source": "reconfigure", "subentry_id": sub_88_id},
    )
    sw12_s2 = await hass.config_entries.subentries.async_configure(
        sw12_init["flow_id"],
        {CONF_WHO: "2"},
    )
    assert sw12_s2["step_id"] == "who_2"
    sw12_map = {getattr(k, "schema", k): k for k in sw12_s2["data_schema"].schema}
    assert sw12_map[CONF_EXPOSE_AREA].description == {"suggested_value": "8"}
    assert sw12_map[CONF_EXPOSE_POINT].description == {"suggested_value": "8"}
    assert sw12_map[CONF_BUS_INTERFACE].description == {"suggested_value": "none"}

    with patch.object(hass.config_entries, "async_schedule_reload"):
        sw12_done = await hass.config_entries.subentries.async_configure(
            sw12_s2["flow_id"],
            {
                CONF_EXPOSE_AREA: "8",
                CONF_EXPOSE_POINT: "8",
                "entity_id": "cover.from_who1",
            },
        )
    assert sw12_done["type"] == FlowResultType.ABORT
    assert entry.subentries[sub_88_id].data[CONF_WHO] == 2
    assert entry.subentries[sub_88_id].data["where"] == "88"

    #    (b) WHO=4 ("50") -> WHO=1 clears incompatible WHERE and keeps entity_id
    with patch.object(hass.config_entries, "async_schedule_reload"):
        s_w4_create = await _start_who("4")
        w4_created = await hass.config_entries.subentries.async_configure(
            s_w4_create["flow_id"],
            {"where": "50", "entity_id": "sensor.temp_switch"},
        )
        assert w4_created["type"] == FlowResultType.CREATE_ENTRY
    sub_w4_id = next(
        sid
        for sid, sub in entry.subentries.items()
        if sub.data.get(CONF_WHO) == 4 and sub.data.get("where") == "50"
    )
    sw41_init = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_EXPOSE),
        context={"source": "reconfigure", "subentry_id": sub_w4_id},
    )
    sw41_s2 = await hass.config_entries.subentries.async_configure(
        sw41_init["flow_id"],
        {CONF_WHO: "1"},
    )
    assert sw41_s2["step_id"] == "who_1"
    sw41_map = {getattr(k, "schema", k): k for k in sw41_s2["data_schema"].schema}
    assert sw41_map[CONF_EXPOSE_AREA].description is None
    assert sw41_map[CONF_EXPOSE_POINT].description is None
    assert sw41_map["where"].description == {"suggested_value": ""}
    assert sw41_map["entity_id"].description == {"suggested_value": "sensor.temp_switch"}

    with patch.object(hass.config_entries, "async_schedule_reload"):
        sw41_done = await hass.config_entries.subentries.async_configure(
            sw41_s2["flow_id"],
            {
                CONF_EXPOSE_AREA: "6",
                CONF_EXPOSE_POINT: "4",
                "entity_id": "sensor.temp_switch",
            },
        )
    assert sw41_done["type"] == FlowResultType.ABORT
    assert entry.subentries[sub_w4_id].data[CONF_WHO] == 1
    assert entry.subentries[sub_w4_id].data["where"] == "64"
    assert CONF_DIMENSION not in entry.subentries[sub_w4_id].data


def test_expose_subentry_flow_edge_cases_and_full_validation_coverage() -> None:
    """Cover direct validation, defaults, and subentry duplicate-check fallbacks."""
    handler = ExposeSubentryFlowHandler()
    subentries: dict[str, Any] = {}
    mock_entry = SimpleNamespace(
        entry_id="entry_edge",
        runtime_data=None,
        subentries=subentries,
    )

    with patch.object(handler, "_get_entry", return_value=mock_entry):
        # _initial_step2_defaults edge branches
        assert handler._initial_step2_defaults(1, {CONF_WHO: "bad"}) == {}
        assert handler._initial_step2_defaults(1, {CONF_WHO: 1, "where": "#legacy"}) == {
            "where": "#legacy"
        }
        assert handler._initial_step2_defaults(1, {CONF_WHO: 1, "where": "88#4#00"}) == {
            "where": "88#4#00"
        }
        assert handler._initial_step2_defaults(1, {CONF_WHO: 1, "where": "88#4#10"}) == {
            "where": "88#4#10"
        }
        assert handler._initial_step2_defaults(
            18, {CONF_WHO: 18, "where": "51", CONF_DIMENSION: 54}
        ) == {"where": "51", CONF_DIMENSION: 54}
        assert handler._initial_step2_defaults(13, {CONF_WHO: 13, CONF_DIMENSION: 0}) == {
            CONF_DIMENSION: 0
        }

        # _validate_and_clean WHO, dimension, WHERE, and A/PL selector error branches
        assert handler._validate_and_clean(99, {}) == (
            {},
            {"base": "invalid_expose"},
            {},
            "",
        )

        _, err_w1_dim, _, _ = handler._validate_and_clean(
            1,
            {
                CONF_EXPOSE_AREA: "8",
                CONF_EXPOSE_POINT: "8",
                "entity_id": "light.x",
                CONF_DIMENSION: "51",
            },
        )
        assert err_w1_dim[CONF_DIMENSION] == "invalid_dimension"

        for bad_w4_dim in (True, "²", "０", "1"):
            _, err_w4_dim, _, _ = handler._validate_and_clean(
                4,
                {"where": "50", "entity_id": "sensor.t", CONF_DIMENSION: bad_w4_dim},
            )
            assert err_w4_dim[CONF_DIMENSION] == "invalid_dimension"

        cleaned_w13, err_w13, _, _ = handler._validate_and_clean(13, {})
        assert err_w13 == {}
        assert cleaned_w13[CONF_DIMENSION] == 22

        for bad_w13_dim in (True, "²", "２２", "99"):
            _, err_w13_bad, _, _ = handler._validate_and_clean(
                13, {CONF_DIMENSION: bad_w13_dim}
            )
            assert err_w13_bad[CONF_DIMENSION] == "invalid_dimension"

        cleaned_w18, err_w18, _, _ = handler._validate_and_clean(
            18,
            {"where": "51", "entity_id": "sensor.p"},
        )
        assert err_w18 == {}
        assert cleaned_w18[CONF_DIMENSION] == 113

        for bad_w18_dim in (True, "²", "１１３", "99"):
            _, err_w18_bad, _, _ = handler._validate_and_clean(
                18,
                {"where": "51", "entity_id": "sensor.p", CONF_DIMENSION: bad_w18_dim},
            )
            assert err_w18_bad[CONF_DIMENSION] == "invalid_dimension"

        for bad_w1_unicode in ("1²", "¹²", "001²", "１２", "88#4#0١"):
            _, err_w1_u, _, _ = handler._validate_and_clean(
                1, {"where": bad_w1_unicode, "entity_id": "light.x"}
            )
            assert "where" in err_w1_u
        for bad_w4_unicode in ("1²", "5٠", "１０５"):
            _, err_w4_u, _, _ = handler._validate_and_clean(
                4, {"where": bad_w4_unicode, "entity_id": "sensor.t"}
            )
            assert err_w4_u["where"] == "invalid_where_who4"
        for bad_w18_unicode in ("51٠", "51#٠", "５１", "1²"):
            _, err_w18_u, _, _ = handler._validate_and_clean(
                18, {"where": bad_w18_unicode, "entity_id": "sensor.p"}
            )
            assert err_w18_u["where"] == "invalid_where_who18"

        _, err_w18_req, _, _ = handler._validate_and_clean(
            18,
            {"where": "", "entity_id": "sensor.p"},
        )
        assert err_w18_req["where"] == "where_required"

        _, err_range, _, _ = handler._validate_and_clean(
            1,
            {
                CONF_EXPOSE_AREA: "11",
                CONF_EXPOSE_POINT: "16",
                CONF_BUS_INTERFACE: True,
                "entity_id": "light.x",
            },
        )
        assert err_range == {
            CONF_EXPOSE_AREA: "invalid_area",
            CONF_EXPOSE_POINT: "invalid_point",
            CONF_BUS_INTERFACE: "invalid_bus_interface",
        }

        _, err_nonint, _, _ = handler._validate_and_clean(
            1,
            {
                CONF_EXPOSE_AREA: "abc",
                CONF_EXPOSE_POINT: "xyz",
                CONF_BUS_INTERFACE: "zz",
                "entity_id": "light.x",
            },
        )
        assert err_nonint == {
            CONF_EXPOSE_AREA: "invalid_area",
            CONF_EXPOSE_POINT: "invalid_point",
            CONF_BUS_INTERFACE: "invalid_bus_interface",
        }

        for bad_iface_val in ("00", "10", "16", "０１"):
            _, err_iface_oob, _, _ = handler._validate_and_clean(
                1,
                {
                    CONF_EXPOSE_AREA: "8",
                    CONF_EXPOSE_POINT: "8",
                    CONF_BUS_INTERFACE: bad_iface_val,
                    "entity_id": "light.x",
                },
            )
            assert err_iface_oob == {CONF_BUS_INTERFACE: "invalid_bus_interface"}

        # Optional attribute, value_template, and comma-separated on_states formatting
        cleaned_opt, err_opt, _, _ = handler._validate_and_clean(
            1,
            {
                CONF_EXPOSE_AREA: "7",
                CONF_EXPOSE_POINT: "3",
                "entity_id": "light.x",
                "attribute": "brightness",
                "value_template": "{{ value }}",
                "on_states": "on, home",
            },
        )
        assert err_opt == {}
        assert cleaned_opt["attribute"] == "brightness"
        assert cleaned_opt["value_template"] == "{{ value }}"
        assert cleaned_opt["on_states"] == ["on", "home"]

        # Stored-subentry duplicate checks with malformed/defaulted subentry records
        subentries.update(
            {
                "s_none": SimpleNamespace(
                    subentry_type=SUBENTRY_TYPE_EXPOSE, data={CONF_WHO: None}
                ),
                "s_bad_who": SimpleNamespace(
                    subentry_type=SUBENTRY_TYPE_EXPOSE, data={CONF_WHO: "bad"}
                ),
                "s_bad_dim": SimpleNamespace(
                    subentry_type=SUBENTRY_TYPE_EXPOSE,
                    data={CONF_WHO: 18, "where": "51", CONF_DIMENSION: "bad"},
                ),
                "s_other_dim": SimpleNamespace(
                    subentry_type=SUBENTRY_TYPE_EXPOSE,
                    data={CONF_WHO: 18, "where": "51", CONF_DIMENSION: 54},
                ),
                "s_who13_default": SimpleNamespace(
                    subentry_type=SUBENTRY_TYPE_EXPOSE, data={CONF_WHO: 13}
                ),
                "s_who18_default": SimpleNamespace(
                    subentry_type=SUBENTRY_TYPE_EXPOSE,
                    data={CONF_WHO: 18, "where": "51"},
                ),
                "s_who18_empty_dim": SimpleNamespace(
                    subentry_type=SUBENTRY_TYPE_EXPOSE,
                    data={CONF_WHO: 18, "where": "52", CONF_DIMENSION: ""},
                ),
            }
        )

        _, err_dup13, _, _ = handler._validate_and_clean(13, {})
        assert err_dup13 == {"base": "already_configured"}

        _, err_dup18, _, _ = handler._validate_and_clean(
            18,
            {"where": "51", "entity_id": "sensor.p"},
        )
        assert err_dup18 == {"base": "already_configured"}

        _, err_dup18_empty, _, _ = handler._validate_and_clean(
            18,
            {"where": "52", "entity_id": "sensor.p"},
        )
        assert err_dup18_empty == {"base": "already_configured"}

