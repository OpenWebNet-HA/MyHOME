"""Tests for Issue #1038: WHO=4 zone-0 circulation pump actuators (``0#1``..``0#9``).

Covers:
1. Grammar & parsers in ``where_grammar.py`` (``parse_thermo_actuator_where``,
   ``is_thermo_pump_where``, ``thermo_pump_dim20_target``, ``thermo_pump_call_info``,
   and compatibility with both OWNd 2.0.2 and OWNd#190 typed ``pump_call`` frames).
2. YAML validation in ``validate.py`` and ``legacy_yaml.py`` for ``binary_sensor``
   and ``switch`` entries with ``who: "4"`` and ``where: "0#N"``.
3. UI subentry flow (``ThermoSwitchSubentryFlowHandler``), duplicate checking across
   ``binary_sensor`` and ``switch``, default platform routing (read-only ``binary_sensor``
   vs paired custom-command ``switch``), and reconfigure platform transitions + stale pruning.
4. ``MyHOMEThermoPumpBinarySensor`` and ``MyHOMEThermoSwitch`` (``0#N``) live state,
   ``WHAT 4001``/``4002`` ``requesting_zones`` tracking, F422 interface isolation,
   state restoration, direct ``*#4*0#N*20##`` polling (never coalesced into ``0#0``),
   absence of bogus ``MyHOMEInvertSwitch`` or phantom Zone 0 ``climate`` entities.
5. Verbatim replay of both real ``MyHomeServer1`` 2.87.13 traces from Issue #1038.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import CONF_MAC, CONF_NAME, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import (
    OWNHeatingCommand,
    OWNHeatingEvent,
    OWNLightingEvent,
    OWNMessage,
)
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)

from custom_components.myhome.binary_sensor import (
    MyHOMEThermoPumpBinarySensor,
    classify_binary_sensor_registry_entry,
)
from custom_components.myhome.binary_sensor import (
    async_setup_entry as binary_sensor_setup_entry,
)
from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.climate import (
    async_setup_entry as climate_setup_entry,
)
from custom_components.myhome.climate_discovery import _thermo_switch_zones
from custom_components.myhome.config_flow_thermo_switch import (
    ThermoSwitchSubentryFlowHandler,
)
from custom_components.myhome.const import (
    CONF_BUS_INTERFACE,
    CONF_DEVICE_CLASS,
    CONF_INVERTED,
    CONF_TURN_OFF_COMMAND,
    CONF_TURN_ON_COMMAND,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    PLATFORMS,
    SUBENTRY_TYPE_THERMO_SWITCH,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.legacy_yaml import _apply_yaml_platforms
from custom_components.myhome.switch import (
    MyHOMEInvertSwitch,
    MyHOMEThermoSwitch,
)
from custom_components.myhome.switch import (
    async_setup_entry as switch_setup_entry,
)
from custom_components.myhome.thermo_switch import (
    has_thermo_switch_subentry,
    load_thermo_switch_subentries,
    thermo_subentry_platform,
)
from custom_components.myhome.validate import (
    binary_sensor_schema,
    config_schema,
    switch_schema,
)
from custom_components.myhome.where_grammar import (
    is_thermo_pump_where,
    parse_thermo_actuator_where,
    thermo_event_zone,
    thermo_pump_call_info,
    thermo_pump_dim20_target,
)

MAC = "00:03:50:10:38:01"
TRACE_DIR = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "traces"
    / "issue_1038_mhs1_pump"
)
TRACE_OFF = TRACE_DIR / "myhome_trace_MyHomeServer1_all_2026-11-28T21-16-50.json"
TRACE_ON = TRACE_DIR / "myhome_trace_MyHomeServer1_all_2026-11-28T21-19-14.json"


def _mock_gateway(
    mac: str = MAC,
    *,
    actuator_refused: bool = False,
    interface_zone_refused: bool = True,
    with_watch: bool = True,
) -> MagicMock:
    gw = MagicMock()
    gw.name = "MHS1"
    gw.mac = mac
    gw.unique_id = mac
    gw.log_id = f"[MyHomeServer1 gateway - {mac}]"
    gw.model = "MyHomeServer1"
    gw.manufacturer = "BTicino S.p.A."
    gw.firmware = "2.87.13"
    gw.is_connected = True
    gw.has_central_unit = False
    gw.is_follower = False
    gw.primary_gateway_mac = None
    gw.delegated_whos = set()
    gw.delegated_away_whos = set()
    gw.sending_workers = []
    gw.availability_signal = f"myhome_gw_available_{mac}"
    gw.is_who_available = MagicMock(return_value=True)
    gw.actuator_request_refused = actuator_refused
    gw.actuator_read_refused = MagicMock(return_value=actuator_refused)
    gw.interface_zone_request_refused = interface_zone_refused
    gw.send = AsyncMock(return_value=True)
    gw.send_status_request = AsyncMock(return_value=True)
    gw.close_listener = AsyncMock(return_value=True)
    gw.device_registry_id = None
    if with_watch:
        gw.watch_zone_actuators = MagicMock(return_value=MagicMock())
    else:
        del gw.watch_zone_actuators
    return gw


def _mock_entry(
    hass: HomeAssistant,
    gateway: MagicMock | None = None,
    *,
    platforms: dict | None = None,
    subentries: list[dict] | None = None,
) -> MockConfigEntry:
    gw = gateway or _mock_gateway()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: gw.mac, "host": "192.0.2.38", "port": 20000},
        unique_id=gw.mac,
        subentries_data=subentries or [],
    )
    entry.add_to_hass(hass)
    plat_dict = {p: {} for p in PLATFORMS}
    if platforms:
        for k, v in platforms.items():
            plat_dict[k] = dict(v)
    entry.runtime_data = MyHOMERuntimeData(
        gateway=gw,
        platforms=plat_dict,
        entities={p: {} for p in PLATFORMS},
    )
    return entry


def _make_subentry_handler(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    source: str = "user",
    subentry_id: str | None = None,
) -> ThermoSwitchSubentryFlowHandler:
    handler = ThermoSwitchSubentryFlowHandler()
    handler.hass = hass
    handler.handler = (entry.entry_id, SUBENTRY_TYPE_THERMO_SWITCH)
    ctx: dict[str, object] = {"source": source, "entry_id": entry.entry_id}
    if subentry_id is not None:
        ctx["subentry_id"] = subentry_id
    handler.context = ctx  # type: ignore[assignment]
    return handler


# ---------------------------------------------------------------------------
# 1. Grammar & Message Helpers (where_grammar.py)
# ---------------------------------------------------------------------------


def test_parse_thermo_pump_where_and_helpers() -> None:
    """Zone-0 pump addresses 0#1..0#9 (and optional #4#IF) parse cleanly; bad forms fail."""
    assert parse_thermo_actuator_where("0#1") == ("0#1", "0", "1", None)
    assert parse_thermo_actuator_where("0#9") == ("0#9", "0", "9", None)
    assert parse_thermo_actuator_where("00#1") == ("0#1", "0", "1", None)
    assert parse_thermo_actuator_where("4-0#2") == ("0#2", "0", "2", None)
    assert parse_thermo_actuator_where("0#1#4#1") == ("0#1", "0", "1", "01")
    assert parse_thermo_actuator_where("0#2", "0") == ("0#2", "0", "2", "00")
    assert parse_thermo_actuator_where("0#3#4#05", "5") == ("0#3", "0", "3", "05")

    assert is_thermo_pump_where("0#1") is True
    assert is_thermo_pump_where("00#9#4#02") is True
    assert is_thermo_pump_where("7#1") is False
    assert is_thermo_pump_where("7") is False
    assert is_thermo_pump_where("0") is False
    assert is_thermo_pump_where("#0#1") is False
    assert is_thermo_pump_where("0#0") is False

    for bad in ("0", "00", "#0", "#0#1", "#0#9", "0#0", "0#10", "0#1#4#16", "000#1"):
        with pytest.raises(ValueError):
            parse_thermo_actuator_where(bad)

    with pytest.raises(ValueError, match="Conflicting F422"):
        parse_thermo_actuator_where("0#1#4#01", "02")


def test_thermo_pump_dim20_and_call_parsers() -> None:
    """Verify Dim 20 pump targeting and WHAT 4001/4002 parsing (OWNd 2.0.2 & OWNd#190)."""
    # Dimension 20 status & write echoes
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*0#1*20*1##")) == ("1", None)
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*0#9*20*0##")) == ("9", None)
    assert thermo_pump_dim20_target(OWNHeatingCommand("*#4*0#1*#20*1##")) == ("1", None)
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*0#2#4#01*20*1##")) == ("2", "01")

    # Zone 0 must never leak into thermo_event_zone (prevents phantom climate zone 0)
    assert thermo_event_zone(OWNHeatingEvent("*#4*0#1*20*1##")) is None
    assert thermo_event_zone(OWNHeatingEvent("*4*4001#5*0#1##")) is None

    # Rejected Dim 20 targets
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*0#0*20*0##")) is None
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*#0#1*20*1##")) is None
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*5#1*20*1##")) is None
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*0#1#4#99*20*1##")) is None
    assert thermo_pump_dim20_target(OWNHeatingEvent("*#4*0#1*19*0*1##")) is None
    assert thermo_pump_dim20_target(OWNLightingEvent("*1*1*11##")) is None

    # WHAT 4001 / 4002 parsed by OWNd 2.0.2
    assert thermo_pump_call_info(OWNMessage.parse("*4*4001#5*0#1##")) == (
        True,
        5,
        "1",
        None,
    )
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002#5*0#1##")) == (
        False,
        5,
        "1",
        None,
    )
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002*5##")) == (
        False,
        5,
        None,
        None,
    )
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002*0#1##")) == (
        False,
        None,
        "1",
        None,
    )
    assert thermo_pump_call_info(OWNMessage.parse("*4*4001#5*0#1#4#01##")) == (
        True,
        5,
        "1",
        "01",
    )
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002*5#4#01##")) == (
        False,
        5,
        None,
        "01",
    )

    # Rejected WHAT 4001/4002 forms
    assert thermo_pump_call_info(OWNMessage.parse("*4*4001#5*0#0##")) is None
    assert thermo_pump_call_info(OWNMessage.parse("*4*4001#5*0#1#4#99##")) is None
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002*5#4#99##")) is None
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002*#0#1##")) is None
    assert thermo_pump_call_info(OWNMessage.parse("*4*1*5##")) is None
    assert thermo_pump_call_info(OWNLightingEvent("*1*1*11##")) is None

    # Compatibility with OWNd#190 typed pump_call objects
    ownd190_req = SimpleNamespace(
        who="4",
        dimension=None,
        message_type="pump_call",
        pump_call_active=True,
        calling_zone=6,
        pump=1,
        where="0",
        where_param=["1"],
        interface=None,
    )
    assert thermo_pump_call_info(ownd190_req) == (True, 6, "1", None)

    ownd190_rel = SimpleNamespace(
        who="4",
        dimension=None,
        message_type="pump_call",
        pump_call_active=False,
        calling_zone=6,
        pump=None,
        where="6",
        where_param=[],
        interface="02",
    )
    assert thermo_pump_call_info(ownd190_rel) == (False, 6, None, "02")


# ---------------------------------------------------------------------------
# 2. YAML Validation & Legacy YAML Namespacing
# ---------------------------------------------------------------------------


def test_yaml_validation_for_who4_pump_binary_sensor_and_switch() -> None:
    """YAML binary_sensor accepts who: '4' only for 0#1..0#9 (and rejects inverted)."""
    validated_bs = binary_sensor_schema(
        {
            "heating_pump": {
                CONF_WHO: "4",
                CONF_WHERE: "0#1",
                CONF_NAME: "Heating Pump",
                CONF_DEVICE_CLASS: "running",
            },
            "routed_pump": {
                CONF_WHO: "4",
                CONF_WHERE: "0#2#4#01",
                CONF_NAME: "Routed Pump",
            },
        }
    )
    assert validated_bs["4-0#1"][CONF_WHERE] == "0#1"
    assert validated_bs["4-0#2#4#01"][CONF_WHERE] == "0#2"
    assert validated_bs["4-0#2#4#01"][CONF_BUS_INTERFACE] == "01"

    # Non-pump WHO=4 or inverted WHO=4 rejected in binary_sensor
    for bad_cfg in (
        {CONF_WHO: "4", CONF_WHERE: "7#1", CONF_NAME: "Zone Actuator"},
        {CONF_WHO: "4", CONF_WHERE: "7", CONF_NAME: "Whole Zone"},
        {CONF_WHO: "4", CONF_WHERE: "0", CONF_NAME: "Zone Zero"},
        {CONF_WHO: "4", CONF_WHERE: "0#0", CONF_NAME: "All Pumps"},
        {CONF_WHO: "4", CONF_WHERE: "#0#1", CONF_NAME: "Central Unit"},
        {
            CONF_WHO: "4",
            CONF_WHERE: "0#1",
            CONF_NAME: "Inverted Pump",
            CONF_INVERTED: True,
        },
    ):
        with pytest.raises(vol.Invalid):
            binary_sensor_schema({"bad": bad_cfg})

    # YAML switch also accepts 0#1 (for explicit controllable pump relay override)
    validated_sw = switch_schema(
        {
            "pump_override": {
                CONF_WHO: "4",
                CONF_WHERE: "0#1",
                CONF_NAME: "Pump Override",
                CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
            }
        }
    )
    assert validated_sw["4-0#1"][CONF_WHERE] == "0#1"

    # Full config_schema + _apply_yaml_platforms stores WHO=4 binary_sensor under 4-0#1
    full_cfg = config_schema(
        {
            MAC: {
                "binary_sensor": {
                    "heating_pump": {
                        CONF_WHO: "4",
                        CONF_WHERE: "0#1",
                        CONF_NAME: "Heating Pump",
                    },
                    "front_door": {
                        CONF_WHO: "25",
                        CONF_WHERE: "31",
                        CONF_NAME: "Front Door",
                    },
                }
            }
        }
    )
    platforms: dict[str, dict] = {p: {} for p in PLATFORMS}
    _apply_yaml_platforms(full_cfg[MAC]["platforms"], platforms)
    assert "4-0#1" in platforms["binary_sensor"]
    assert platforms["binary_sensor"]["4-0#1"][CONF_WHO] == "4"
    assert platforms["binary_sensor"]["4-0#1"][CONF_WHERE] == "0#1"
    assert "25-31" in platforms["binary_sensor"] or "31" in platforms["binary_sensor"]


# ---------------------------------------------------------------------------
# 3. Subentry Flow, Platform Routing & Reconfigure Lifecycle
# ---------------------------------------------------------------------------


async def test_subentry_flow_pump_add_duplicate_and_reconfigure(
    hass: HomeAssistant,
) -> None:
    """0#N subentry routes to binary_sensor by default, switch with custom commands, and rejects duplicates."""
    entry = _mock_entry(hass)

    assert thermo_subentry_platform("0", None, None) == "binary_sensor"
    assert (
        thermo_subentry_platform("0", "*25*21#1*21##", "*25*21#2*21##") == "switch"
    )
    assert thermo_subentry_platform("7", None, None) == "switch"

    # Invalid inputs still fail cleanly
    handler = _make_subentry_handler(hass, entry)
    for bad in ("0", "00", "#0", "#0#1", "0#0", "0#10"):
        res = await handler.async_step_user({CONF_WHERE: bad})
        assert res["type"] is FlowResultType.FORM
        assert res["errors"][CONF_WHERE] == "invalid_where"

    # Add read-only pump 0#1 -> creates binary_sensor platform config
    with patch.object(hass.config_entries, "async_reload", AsyncMock()):
        res = await handler.async_step_user({CONF_WHERE: "0#1", CONF_NAME: ""})
        assert res["type"] is FlowResultType.CREATE_ENTRY
        assert res["title"] == "Thermo Pump (WHO 4 / WHERE 0#1)"
        assert res["data"][CONF_WHERE] == "0#1"

        # Add custom-command pump 0#2 -> creates switch platform config
        res2 = await handler.async_step_user(
            {
                CONF_WHERE: "0#2",
                CONF_NAME: "Boiler Pump",
                CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
            }
        )
        assert res2["type"] is FlowResultType.CREATE_ENTRY
        assert res2["title"] == "Boiler Pump (WHO 4 / WHERE 0#2)"

    # Simulate both subentries present on entry and run load_thermo_switch_subentries
    entry_with_subs = _mock_entry(
        hass,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Heating Pump",
                "unique_id": "4-0#1",
                "data": {CONF_WHERE: "0#1", CONF_NAME: "Heating Pump"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Boiler Pump",
                "unique_id": "4-0#2",
                "data": {
                    CONF_WHERE: "0#2",
                    CONF_NAME: "Boiler Pump",
                    CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                    CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
                },
            },
        ],
    )
    load_thermo_switch_subentries(
        entry_with_subs, entry_with_subs.runtime_data.platforms
    )
    assert "4-0#1" in entry_with_subs.runtime_data.platforms["binary_sensor"]
    assert "4-0#1" not in entry_with_subs.runtime_data.platforms["switch"]
    assert "4-0#2" in entry_with_subs.runtime_data.platforms["switch"]
    assert "4-0#2" not in entry_with_subs.runtime_data.platforms["binary_sensor"]

    # Platform-scoped has_thermo_switch_subentry distinguishes binary_sensor vs switch
    assert has_thermo_switch_subentry(
        entry_with_subs, "0#1", None, platform="binary_sensor"
    )
    assert not has_thermo_switch_subentry(
        entry_with_subs, "0#1", None, platform="switch"
    )
    assert has_thermo_switch_subentry(
        entry_with_subs, "0#2", None, platform="switch"
    )
    assert not has_thermo_switch_subentry(
        entry_with_subs, "0#2", None, platform="binary_sensor"
    )

    # Duplicate check blocks both 0#1 (in binary_sensor) and 0#2 (in switch)
    dup_handler = _make_subentry_handler(hass, entry_with_subs)
    for dup_where in ("0#1", "00#1", "0#2"):
        dup_res = await dup_handler.async_step_user({CONF_WHERE: dup_where})
        assert dup_res["type"] is FlowResultType.FORM
        assert dup_res["errors"]["base"] == "already_configured"

    # Reconfigure 0#1 -> add paired custom commands (title & data update cleanly)
    sub_01_id = next(
        sid
        for sid, sub in entry_with_subs.subentries.items()
        if sub.data.get(CONF_WHERE) == "0#1"
    )
    reconf_handler = _make_subentry_handler(
        hass, entry_with_subs, source="reconfigure", subentry_id=sub_01_id
    )
    with patch.object(hass.config_entries, "async_reload", AsyncMock()):
        reconf_res = await reconf_handler.async_step_reconfigure(
            {
                CONF_WHERE: "0#1",
                CONF_NAME: "Heating Pump Override",
                CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
            }
        )
        assert reconf_res["type"] is FlowResultType.ABORT
        assert reconf_res["reason"] == "reconfigure_successful"
        updated_sub = entry_with_subs.subentries[sub_01_id]
        assert updated_sub.data[CONF_TURN_ON_COMMAND] == "*25*21#1*21##"
        assert updated_sub.data[CONF_TURN_OFF_COMMAND] == "*25*21#2*21##"

    # Deleting a subentry in HA UI removes it from entry.subentries without reloading
    # runtime.platforms; re-adding the same WHERE must succeed immediately (while a
    # YAML-sourced entry without subentry_id still blocks duplicates).
    stale_entry = _mock_entry(
        hass,
        platforms={
            "binary_sensor": {
                "4-0#1": {
                    CONF_WHO: "4",
                    CONF_WHERE: "0#1",
                    CONF_NAME: "Deleted Pump",
                    "subentry_id": "deleted_sub_01",
                },
                "4-0#3": {
                    CONF_WHO: "4",
                    CONF_WHERE: "0#3",
                    CONF_NAME: "YAML Pump",
                },
            }
        },
    )
    stale_handler = _make_subentry_handler(hass, stale_entry)
    with patch.object(hass.config_entries, "async_reload", AsyncMock()):
        readd_res = await stale_handler.async_step_user(
            {CONF_WHERE: "0#1", CONF_NAME: "Heating Pump"}
        )
        assert readd_res["type"] is FlowResultType.CREATE_ENTRY
    yaml_dup = await stale_handler.async_step_user({CONF_WHERE: "0#3"})
    assert yaml_dup["type"] is FlowResultType.FORM
    assert yaml_dup["errors"]["base"] == "already_configured"

    # Zone 0 pumps never enter climate suppression set
    whole_zones, actuator_zones = _thermo_switch_zones(
        entry_with_subs.runtime_data.platforms, {}
    )
    assert ("0", None) not in whole_zones
    assert ("0", None) not in actuator_zones


# ---------------------------------------------------------------------------
# 4. Platform Entities, Lifecycle, Isolation, Restore & Gateway Polling
# ---------------------------------------------------------------------------


async def test_pump_binary_sensor_lifecycle_f422_and_no_invert_switch(
    hass: HomeAssistant,
) -> None:
    """Verify MyHOMEThermoPumpBinarySensor behavior, multi-pump release, F422 isolation, and no invert switch."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Main Pump",
                "unique_id": "4-0#1",
                "data": {CONF_WHERE: "0#1", CONF_NAME: "Main Pump"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Second Pump",
                "unique_id": "4-0#2",
                "data": {CONF_WHERE: "0#2", CONF_NAME: "Second Pump"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Routed Pump",
                "unique_id": "4-0#1#4#01",
                "data": {
                    CONF_WHERE: "0#1",
                    CONF_BUS_INTERFACE: "01",
                    CONF_NAME: "Routed Pump",
                },
            },
        ],
    )

    bs_added: list = []
    sw_added: list = []
    subentry_links: dict[str, str | None] = {}

    def _add_bs(entities, update_before_add=False, *, config_subentry_id=None):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"binary_sensor.{ent._where.replace('#', '_')}_{ent._interface or 'local'}"
            ent.async_write_ha_state = MagicMock()
            bs_added.append(ent)
            subentry_links[ent.unique_id] = config_subentry_id

    def _add_sw(entities, update_before_add=False, *, config_subentry_id=None):
        sw_added.extend(entities)

    await binary_sensor_setup_entry(hass, entry, _add_bs)
    await switch_setup_entry(hass, entry, _add_sw)

    # 3 pump binary sensors created, 0 switches (and crucially 0 MyHOMEInvertSwitch!)
    assert len(bs_added) == 3
    assert all(isinstance(e, MyHOMEThermoPumpBinarySensor) for e in bs_added)
    assert not any(isinstance(e, MyHOMEInvertSwitch) for e in sw_added)
    assert sw_added == []

    p1 = next(e for e in bs_added if e._where == "0#1" and e._interface is None)
    p2 = next(e for e in bs_added if e._where == "0#2" and e._interface is None)
    p1_if01 = next(e for e in bs_added if e._where == "0#1" and e._interface == "01")

    assert p1.device_class == BinarySensorDeviceClass.RUNNING
    assert p1.unique_id == f"{MAC}-4-0#1"
    assert subentry_links[p1.unique_id] is not None
    assert p1.is_on is None

    # Registry classification matches WHO=4 (never WHO=25 dry contact!)
    reg_stub = SimpleNamespace(
        unique_id=p1.unique_id,
        original_device_class=BinarySensorDeviceClass.RUNNING,
    )
    assert classify_binary_sensor_registry_entry(reg_stub, MAC, MAC) == ("4", "0#1")

    # async_added_to_hass watches 0#1 and 0#2 on local bus, skips routed 0#1#4#01 when interface refused
    await p1.async_added_to_hass()
    await p2.async_added_to_hass()
    await p1_if01.async_added_to_hass()
    watched = [call.args[0] for call in gw.watch_zone_actuators.call_args_list]
    assert watched == ["0#1", "0#2"]

    # Pump demand + Dim 20 ON on local bus
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4001#5*0#1##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4001#6*0#1##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4001#5*0#2##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*0#1*20*1##"))
    assert p1.is_on is True
    assert p1.extra_state_attributes == {
        "zone": 0,
        "pump": 1,
        "actuator": 1,
        "requesting_zones": [5, 6],
    }
    assert p2.is_on is None
    assert p2.extra_state_attributes["requesting_zones"] == [5]
    # F422 routed pump 0#1#4#01 stays untouched by local frames
    assert p1_if01.is_on is None
    assert p1_if01.extra_state_attributes["requesting_zones"] == []

    # Zone-level broadcast release *4*4002*5## removes zone 5 from BOTH local pumps (not routed)
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4002*5##"))
    assert p1.extra_state_attributes["requesting_zones"] == [6]
    assert p2.extra_state_attributes["requesting_zones"] == []

    # Routed frames hit ONLY p1_if01
    async_dispatcher_send(
        hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4001#3*0#1#4#01##")
    )
    async_dispatcher_send(
        hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*0#1#4#01*20*1##")
    )
    assert p1_if01.is_on is True
    assert p1_if01.extra_state_attributes["requesting_zones"] == [3]
    assert p1_if01.extra_state_attributes["Int"] == "01"
    assert p1.extra_state_attributes["requesting_zones"] == [6]

    # Dim 20 OFF on p1 reconciles/clears any remaining requesting_zones
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*0#1*20*0##"))
    assert p1.is_on is False
    assert p1.extra_state_attributes["requesting_zones"] == []

    # Pump-level release *4*4002*0#1#4#01## clears p1_if01 requesting_zones
    async_dispatcher_send(
        hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4002*0#1#4#01##")
    )
    assert p1_if01.extra_state_attributes["requesting_zones"] == []

    # Proportional 0-10V Dim 20 on pump 0#1 exposes output_level (0..100%)
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*0#1*20*165##"))
    assert p1.is_on is True
    assert p1.extra_state_attributes["output_level"] == 65
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*0#1*20*100##"))
    assert p1.is_on is False
    assert p1.extra_state_attributes["output_level"] == 0


async def test_pump_binary_sensor_restore_and_async_update(hass: HomeAssistant) -> None:
    """Verify state restoration and async_update gating on H4684/MH200 vs normal gateways."""
    gw = _mock_gateway(actuator_refused=False)
    pump = MyHOMEThermoPumpBinarySensor(
        hass=hass,
        name="Heating Pump",
        entity_name=None,
        icon=None,
        device_id="0#1",
        where="0#1",
        actuator="1",
        interface=None,
        device_class=BinarySensorDeviceClass.RUNNING,
        manufacturer="BTicino S.p.A.",
        model="Thermo Pump Actuator",
        gateway=gw,
    )
    pump.hass = hass
    pump.entity_id = "binary_sensor.heating_pump"
    mock_restore_cache(
        hass,
        [
            State(
                "binary_sensor.heating_pump",
                STATE_ON,
                {"requesting_zones": [3, 5, "bad", True, 0, 100]},
            )
        ],
    )
    await pump.async_added_to_hass()
    assert pump.is_on is True
    assert pump.extra_state_attributes["requesting_zones"] == [3, 5]

    # async_update sends *#4*0#1*20##
    await pump.async_update()
    gw.send_status_request.assert_awaited_once()
    sent_cmd = gw.send_status_request.await_args.args[0]
    assert str(sent_cmd) == "*#4*0#1*20##"

    # On H4684 / MH200 (actuator_read_refused=True), async_update sends nothing
    gw_refused = _mock_gateway(actuator_refused=True)
    pump_refused = MyHOMEThermoPumpBinarySensor(
        hass=hass,
        name="Heating Pump",
        entity_name=None,
        icon=None,
        device_id="0#1",
        where="0#1",
        actuator="1",
        interface=None,
        device_class=BinarySensorDeviceClass.RUNNING,
        manufacturer="BTicino S.p.A.",
        model="Thermo Pump Actuator",
        gateway=gw_refused,
    )
    await pump_refused.async_update()
    gw_refused.send_status_request.assert_not_awaited()

    # Restoring OFF does NOT restore stale requesting_zones
    pump_off = MyHOMEThermoPumpBinarySensor(
        hass=hass,
        name="Pump Off",
        entity_name=None,
        icon=None,
        device_id="0#2",
        where="0#2",
        actuator="2",
        interface=None,
        device_class=BinarySensorDeviceClass.RUNNING,
        manufacturer="BTicino S.p.A.",
        model="Thermo Pump Actuator",
        gateway=gw,
    )
    pump_off.hass = hass
    pump_off.entity_id = "binary_sensor.pump_off"
    mock_restore_cache(
        hass,
        [State("binary_sensor.pump_off", STATE_OFF, {"requesting_zones": [3, 5]})],
    )
    await pump_off.async_added_to_hass()
    assert pump_off.is_on is False
    assert pump_off.extra_state_attributes["requesting_zones"] == []


async def test_pump_switch_with_custom_commands_receives_dim20_and_4001_4002(
    hass: HomeAssistant,
) -> None:
    """A 0#1 subentry with paired custom commands exposes MyHOMEThermoSwitch and tracks 4001/4002."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Pump Override",
                "unique_id": "4-0#1",
                "data": {
                    CONF_WHERE: "0#1",
                    CONF_NAME: "Pump Override",
                    CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                    CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
                },
            }
        ],
    )
    sw_added: list = []

    def _add_sw(entities, update_before_add=False, *, config_subentry_id=None):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = "switch.pump_override"
            ent.async_write_ha_state = MagicMock()
            sw_added.append(ent)

    await switch_setup_entry(hass, entry, _add_sw)
    assert len(sw_added) == 1
    pump_sw = sw_added[0]
    assert isinstance(pump_sw, MyHOMEThermoSwitch)
    assert pump_sw.unique_id == f"{MAC}-4-0#1"

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4001#5*0#1##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*0#1*20*1##"))
    assert pump_sw.is_on is True
    assert pump_sw.extra_state_attributes["zone"] == 0
    assert pump_sw.extra_state_attributes["pump"] == 1
    assert pump_sw.extra_state_attributes["requesting_zones"] == [5]

    # Zone-level release *4*4002*5## also reaches MyHOMEThermoSwitch for 0#1!
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*4*4002*5##"))
    assert pump_sw.extra_state_attributes["requesting_zones"] == []

    # Turn on / off sends the custom paired CEN+ commands
    await pump_sw.async_turn_on()
    assert str(gw.send.await_args.args[0]) == "*25*21#1*21##"
    await pump_sw.async_turn_off()
    assert str(gw.send.await_args.args[0]) == "*25*21#2*21##"


async def test_stale_entity_pruned_when_switching_between_binary_sensor_and_switch(
    hass: HomeAssistant,
) -> None:
    """Reconfiguring 0#1 from read-only binary_sensor to switch (or deleting) prunes stale registry entry."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Pump Override",
                "unique_id": "4-0#1",
                "data": {
                    CONF_WHERE: "0#1",
                    CONF_NAME: "Pump Override",
                    CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                    CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
                },
            }
        ],
    )
    sub_id = next(iter(entry.subentries))
    ent_reg = er.async_get(hass)
    stale_bs = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-4-0#1",
        config_entry=entry,
        config_subentry_id=sub_id,
    )
    assert ent_reg.async_get(stale_bs.entity_id) is not None

    bs_added: list = []
    await binary_sensor_setup_entry(
        hass, entry, lambda ents, *a, **kw: bs_added.extend(ents)
    )
    assert bs_added == []
    assert ent_reg.async_get(stale_bs.entity_id) is None


async def test_gateway_polls_zone0_pump_directly_without_0_0_coalescing(
    hass: HomeAssistant,
) -> None:
    """watch_zone_actuators('0#1') sends direct *#4*0#1*20## instead of coalescing into *#4*0#0*20##."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: MAC,
            "host": "192.0.2.38",
            "port": 20000,
            "password": "",
            CONF_NAME: "MyHomeServer1",
        },
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    gw = MyHOMEGatewayHandler(hass, entry)
    sent_frames: list[str] = []

    async def _fake_paced(frames, *, status_request: bool = True) -> list[str]:
        sent = list(frames)
        sent_frames.extend(sent)
        return sent

    gw.send_paced = _fake_paced  # type: ignore[method-assign]
    gw.is_connected = True
    gw._initial_discovery_done.set()
    gw._zone_requests = {("0#1", 20), ("1", 20), ("2", 20)}

    await gw._send_zone_requests()
    assert "*#4*0#1*20##" in sent_frames
    # Normal zones still coalesce into *#4*0#0*20## on gateways that support it
    assert "*#4*0#0*20##" in sent_frames
    assert "*#4*1*20##" not in sent_frames
    assert "*#4*2*20##" not in sent_frames

    # Also verify initial_discovery ALL_ACTUATORS_REQUEST sweep never drops ("0#1", 20)
    gw._zone_requests = {("0#1", 20), ("1", 20)}
    gw._discovery_frames = lambda: ["*#4*0#0*20##"]  # type: ignore[method-assign]
    await gw.initial_discovery()
    assert ("0#1", 20) in gw._zone_requests
    assert ("1", 20) not in gw._zone_requests


# ---------------------------------------------------------------------------
# 5. Verbatim Replay of Both Real MyHomeServer1 Traces from Issue #1038
# ---------------------------------------------------------------------------


async def test_replay_issue_1038_real_myhomeserver1_pump_traces(
    hass: HomeAssistant,
) -> None:
    """Replay both real-user MyHomeServer1 2.87.13 captures end-to-end with climate + binary_sensor + switch."""
    assert TRACE_ON.is_file()
    assert TRACE_OFF.is_file()
    on_frames = json.loads(TRACE_ON.read_text(encoding="utf-8"))["frames"]
    off_frames = json.loads(TRACE_OFF.read_text(encoding="utf-8"))["frames"]
    assert len(on_frames) == 45
    assert len(off_frames) == 47

    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Heating Pump",
                "unique_id": "4-0#1",
                "data": {CONF_WHERE: "0#1", CONF_NAME: "Heating Pump"},
            }
        ],
    )

    climates: list[MyHOMEClimate] = []
    binary_sensors: list = []
    switches: list = []

    def _add_climates(entities, update_before_add=False, **kw):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"climate.zone_{ent._where}"
            ent.async_write_ha_state = MagicMock()
            climates.append(ent)

    def _add_bs(entities, update_before_add=False, **kw):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"binary_sensor.{ent._where.replace('#', '_')}"
            ent.async_write_ha_state = MagicMock()
            binary_sensors.append(ent)

    def _add_sw(entities, update_before_add=False, **kw):
        switches.extend(entities)

    await climate_setup_entry(hass, entry, _add_climates)
    await binary_sensor_setup_entry(hass, entry, _add_bs)
    await switch_setup_entry(hass, entry, _add_sw)

    assert len(binary_sensors) == 1
    pump = binary_sensors[0]
    assert isinstance(pump, MyHOMEThermoPumpBinarySensor)
    assert switches == []

    # --- Phase A: replay heating ON trace (45 frames) ---
    for idx, frame in enumerate(on_frames, 1):
        msg = OWNMessage.parse(frame["raw"])
        assert msg is not None, f"Failed to parse ON frame #{idx}: {frame['raw']}"
        async_dispatcher_send(hass, f"myhome_message_{MAC}", msg)
        if idx == 42:
            # *4*4001#5*0#1## — zone 5 requests pump before Dim 20 ON arrives
            assert pump.is_on is None
            assert pump.extra_state_attributes["requesting_zones"] == [5]
        elif idx == 43:
            # *#4*0#1*20*1## — pump turns ON
            assert pump.is_on is True
            assert pump.extra_state_attributes["requesting_zones"] == [5]

    # End of ON trace: pump ON with zones 3, 5, 6 requesting; all 8 real thermostats discovered, ZERO zone 0!
    assert pump.is_on is True
    assert pump.extra_state_attributes["requesting_zones"] == [3, 5, 6]
    climate_zones = sorted(c._where for c in climates)
    assert climate_zones == ["1", "2", "3", "4", "5", "6", "7", "8"]
    assert "0" not in climate_zones
    assert "0#1" not in climate_zones

    # --- Phase B: replay frost guard / pump OFF trace (47 frames) ---
    for idx, frame in enumerate(off_frames, 1):
        msg = OWNMessage.parse(frame["raw"])
        assert msg is not None, f"Failed to parse OFF frame #{idx}: {frame['raw']}"
        async_dispatcher_send(hass, f"myhome_message_{MAC}", msg)
        if idx == 35:
            # *4*4002#5*0#1##
            assert pump.is_on is True
            assert pump.extra_state_attributes["requesting_zones"] == [3, 6]
        elif idx == 37:
            # *4*4002#6*0#1##
            assert pump.is_on is True
            assert pump.extra_state_attributes["requesting_zones"] == [3]
        elif idx == 39:
            # *4*4002#3*0#1##
            assert pump.is_on is True
            assert pump.extra_state_attributes["requesting_zones"] == []
        elif idx == 40:
            # *#4*0#1*20*0##
            assert pump.is_on is False
            assert pump.extra_state_attributes["requesting_zones"] == []

    # Final state after OFF trace: pump OFF, no requesting zones, still exactly 8 climates, 0 switches
    assert pump.is_on is False
    assert pump.extra_state_attributes["requesting_zones"] == []
    assert sorted(c._where for c in climates) == ["1", "2", "3", "4", "5", "6", "7", "8"]
    assert switches == []
