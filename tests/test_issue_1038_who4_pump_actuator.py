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
   state restoration, direct ``*#4*0#N*20##`` polling on supporting gateways
   (with Gen C ``F450``/``F454``/``F459`` ``*#4*0#0*20##`` fallback and Gen A
   ``H4684``/``MH200`` refusal), absence of bogus ``MyHOMEInvertSwitch`` or
   phantom Zone 0 ``climate`` entities.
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
from homeassistant.helpers import device_registry as dr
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
from custom_components.myhome.climate_discovery import (
    _calling_zones,
    _thermo_switch_zones,
)
from custom_components.myhome.config_flow_thermo_switch import (
    ThermoSwitchSubentryFlowHandler,
)
from custom_components.myhome.const import (
    CONF_BUS_INTERFACE,
    CONF_DEVICE_CLASS,
    CONF_ENTITY_NAME,
    CONF_ICON,
    CONF_ICON_ON,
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
from custom_components.myhome.discovery import (
    PlatformDiscovery,
    _keeps_thermo_pump_device,
    prune_entity,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.legacy_yaml import _apply_yaml_platforms
from custom_components.myhome.sensor import async_setup_entry as sensor_setup_entry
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
    _extract_pump_where_target,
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


# ---------------------------------------------------------------------------
# 6. Review Follow-Up Hardening & Full Branch / Edge-Case Coverage
# ---------------------------------------------------------------------------


def test_pump_grammar_malformed_what_params_00_wire_and_edge_branches() -> None:
    """Verify M1 (malformed what_params rejected), M5 (00#N wire parity), and _extract_pump_where_target edges."""
    # M1: out-of-range, multi-param, >2-digit, or non-numeric what_params must return None
    # instead of resurrecting calling_zone or triggering a pump-wide release (OWNd 2.0.2 & OWNd#190)
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002#999*0#1##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002#0*0#1##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4001#0*0#1##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4001#00*0#3##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4001#999*0#1##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4001#1#2*0#3##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002#1#2*0#3##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4001#001*0#3##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002#001*0#3##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4001#05*0#1##")) == (True, 5, "1", None)
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002*05##")) == (False, 5, None, None)
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002*001##")) is None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002*5#1##")) is None
    bad_param_evt = OWNHeatingEvent("*4*4002*0#1##")
    bad_param_evt._what_param = ["abc"]
    assert thermo_pump_call_info(bad_param_evt) is None
    # OWNd#190+ explicitly sets calling_zone=None on malformed what_param; trust it rather than
    # falling back to what_param[0], while still allowing genuine pump-wide release (empty what_param)
    assert (
        thermo_pump_call_info(
            SimpleNamespace(
                who=4,
                dimension=None,
                where="0",
                where_param=["3"],
                message_type="pump_call",
                pump_call_active=True,
                calling_zone=None,
                pump=3,
                _what="4001",
                _what_param=["1", "2"],
            )
        )
        is None
    )
    assert (
        thermo_pump_call_info(
            SimpleNamespace(
                who=4,
                dimension=None,
                where="0",
                where_param=["3"],
                message_type="pump_call",
                pump_call_active=False,
                calling_zone=None,
                pump=3,
                _what="4002",
                _what_param=["001"],
            )
        )
        is None
    )
    assert thermo_pump_call_info(
        SimpleNamespace(
            who=4,
            dimension=None,
            where="0",
            where_param=["1"],
            message_type="pump_call",
            pump_call_active=False,
            calling_zone=None,
            pump=1,
            _what="4002",
            _what_param=[],
        )
    ) == (False, None, "1", None)
    # Invalid typed calling_zone (OWNd#190+ duck-typed) also rejected
    assert (
        thermo_pump_call_info(
            SimpleNamespace(
                who=4,
                dimension=None,
                where="0",
                where_param=["1"],
                message_type="pump_call",
                pump_call_active=False,
                calling_zone=0,
            )
        )
        is None
    )
    assert (
        thermo_pump_call_info(
            SimpleNamespace(
                who=4,
                dimension=None,
                where="0",
                where_param=["1"],
                message_type="pump_call",
                pump_call_active=True,
                calling_zone=True,
            )
        )
        is None
    )

    # M5: 00#N wire frames match symmetrically with parse_thermo_actuator_where("00#1") -> "0#1"
    assert thermo_pump_dim20_target(OWNMessage.parse("*#4*00#1*20*1##")) == ("1", None)
    assert thermo_pump_dim20_target(OWNMessage.parse("*#4*00#2*#20*0##")) == ("2", None)
    assert thermo_pump_call_info(OWNMessage.parse("*4*4001#5*00#1##")) == (True, 5, "1", None)
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002#5*00#1##")) == (False, 5, "1", None)
    assert thermo_pump_call_info(OWNMessage.parse("*4*4002*00#1##")) == (False, None, "1", None)

    # _extract_pump_where_target edge branches: non-WHO-4, bad tail length, interface property
    assert _extract_pump_where_target(SimpleNamespace(who=1, where="0", where_param=["1"])) is None
    assert _extract_pump_where_target(SimpleNamespace(who=4, where="0", where_param=["1", "2"])) is None
    assert (
        _extract_pump_where_target(
            SimpleNamespace(who=4, where="0", where_param=["2"], interface="1")
        )
        == ("2", "01")
    )
    assert (
        _extract_pump_where_target(
            SimpleNamespace(who=4, where="0", where_param=["2"], interface="99")
        )
        is None
    )
    assert (
        _extract_pump_where_target(
            SimpleNamespace(who=4, where="0", where_param=["2"], interface="bad")
        )
        is None
    )

    # thermo_pump_call_info fallback to private _what, typed pump attribute, and no-target rejection
    assert thermo_pump_call_info(
        SimpleNamespace(
            who=4,
            dimension=None,
            where="0",
            where_param=["1"],
            _what="4001",
            _what_param=["4"],
        )
    ) == (True, 4, "1", None)
    assert thermo_pump_call_info(
        SimpleNamespace(
            who=4,
            dimension=None,
            where="5",
            where_param=[],
            message_type="pump_call",
            pump_call_active=True,
            pump=3,
            calling_zone=5,
        )
    ) == (True, 5, "3", None)
    # Broadcast WHAT 4002 with neither pump nor valid calling zone returns None
    assert thermo_pump_call_info(OWNHeatingEvent("*4*4002*0##")) is None


def test_yaml_switch_rejects_blank_command_zone0_pump() -> None:
    """Verify N2: YAML switch: requires paired turn_on/turn_off commands for zone-0 pumps (0#1..0#9)."""
    with pytest.raises(vol.Invalid, match="binary_sensor"):
        switch_schema(
            {
                "heating_pump": {
                    CONF_WHO: "4",
                    CONF_WHERE: "0#1",
                    CONF_NAME: "Heating Pump",
                }
            }
        )


async def test_climate_discovery_rejects_zone0_pump_call_and_live_climate_ignores_pump_calls(
    hass: HomeAssistant,
) -> None:
    """Verify N1.1 (no phantom Central Unit 0 on 4001#0) and N1.3 (live climate ignores 4001/4002)."""
    assert _calling_zones(OWNHeatingEvent("*4*4001#0*0#1##")) == ([], None)
    assert _calling_zones(OWNHeatingEvent("*4*4002#0*0#1##")) == ([], None)
    assert _calling_zones(OWNHeatingEvent("*4*4001#999*0#1##")) == ([], None)
    assert _calling_zones(OWNHeatingEvent("*4*4001#1#2*0#3##")) == ([], None)
    assert _calling_zones(OWNHeatingEvent("*4*4002#1#2*0#3##")) == ([], None)
    assert _calling_zones(OWNHeatingEvent("*4*4001#001*0#3##")) == ([], None)
    assert _calling_zones(OWNHeatingEvent("*4*4002#001*0#3##")) == ([], None)
    assert _calling_zones(
        SimpleNamespace(
            who=4,
            dimension=None,
            where="0",
            where_param=["3"],
            message_type="pump_call",
            pump_call_active=True,
            calling_zone=None,
            pump=3,
            _what="4001",
            _what_param=["1", "2"],
        )
    ) == ([], None)

    gw = _mock_gateway()
    gw.has_central_unit = False
    entry = _mock_entry(hass, gw)
    added: list[MyHOMEClimate] = []

    def _add(entities, update_before_add=False, **kw):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"climate.zone_{ent._where}"
            ent.async_write_ha_state = MagicMock()
            added.append(ent)

    await climate_setup_entry(hass, entry, _add)

    # Malformed *4*4001#0*0#1## must never spawn Central Unit 0 or flip has_central_unit
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*4001#0*0#1##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*4002#0*0#1##"))
    assert added == []
    assert gw.has_central_unit is False

    # Live zone 5 climate entity counts WHAT 4001/4002 as traffic without inferring an actuator state
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*#4*5*0*0215##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*1*5##"))
    assert [c._where for c in added] == ["5"]
    z5 = added[0]
    frames_before = z5._poll_health.frames
    z5.async_write_ha_state.reset_mock()
    for raw in ("*4*4001#5*0#1##", "*4*4002#5*0#1##", "*4*4002*5##"):
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent(raw))
    assert z5._poll_health.frames == frames_before + 3
    z5.async_write_ha_state.assert_not_called()


async def test_pump_binary_sensor_name_mac_case_yaml_restore_and_edge_branches(
    hass: HomeAssistant,
) -> None:
    """Verify M2 (_name_from_device_class), M4 (MAC-case fallback), YAML restore, and all binary_sensor edge paths."""
    # M4: classify_binary_sensor_registry_entry handles MAC case differences (use hex MAC with letters!)
    hex_mac = "00:03:50:aa:bb:cc"
    upper_entry = SimpleNamespace(
        unique_id=f"{hex_mac.upper()}-4-0#1",
        original_device_class=BinarySensorDeviceClass.RUNNING,
    )
    assert classify_binary_sensor_registry_entry(upper_entry, hex_mac.lower(), hex_mac.lower()) == ("4", "0#1")
    routed_entry = SimpleNamespace(
        unique_id=f"{hex_mac.upper()}-4-0#2#4#01-running",
        original_device_class=BinarySensorDeviceClass.RUNNING,
    )
    assert classify_binary_sensor_registry_entry(routed_entry, hex_mac.lower(), hex_mac.lower()) == (
        "4",
        "0#2#4#01",
    )

    # YAML-configured WHO=4 binary_sensor already in registry is NOT pruned by stale_thermo_pump
    # plus invalid / non-pump WHO=4 entries return None in build_thermo_pump, and M2 preserves entity_name + icon
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        platforms={
            "binary_sensor": {
                "4-0#1": {
                    CONF_WHO: "4",
                    CONF_WHERE: "0#1",
                    CONF_NAME: "Boiler Pump",
                    CONF_ENTITY_NAME: "Pump Running",
                    CONF_ICON: "mdi:pump",
                },
                "4-bad": {
                    CONF_WHO: "4",
                    CONF_WHERE: "bad",
                    CONF_NAME: "Invalid Pump",
                },
                "4-7#1": {
                    CONF_WHO: "4",
                    CONF_WHERE: "7#1",
                    CONF_NAME: "Not A Pump",
                },
            }
        },
    )
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-4-0#1",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.RUNNING,
    )
    added: list[MyHOMEThermoPumpBinarySensor] = []

    def _add(entities, update_before_add=False, **kw):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"binary_sensor.pump_{ent._actuator}"
            ent.async_write_ha_state = MagicMock()
            added.append(ent)

    await binary_sensor_setup_entry(hass, entry, _add)
    assert len(added) == 1
    pump = added[0]
    assert pump._name_from_device_class is True
    assert pump._attr_name == "Pump Running"
    assert pump._attr_icon == "mdi:pump"

    # handle_event edge branches: translation, wrong pump, unknown Dim 20 code, proportional -> discrete ON/OFF,
    # non-pump frame, wrong interface pump call
    pump.async_write_ha_state.reset_mock()
    pump.handle_event(SimpleNamespace(is_translation=True))  # type: ignore[arg-type]
    pump.handle_event(OWNHeatingEvent("*#4*0#2*20*1##"))
    pump.handle_event(OWNHeatingEvent("*#4*0#1*20*99##"))
    pump.handle_event(OWNHeatingEvent("*#4*1*0*0215##"))
    pump.handle_event(OWNHeatingEvent("*4*4001#5*0#1#4#01##"))
    assert pump.is_on is None
    pump.async_write_ha_state.assert_not_called()

    # Proportional 50% -> discrete ON clears output_level -> proportional 50% -> discrete OFF sets output_level=0
    pump.handle_event(OWNHeatingEvent("*#4*0#1*20*150##"))
    assert pump.is_on is True
    assert pump.extra_state_attributes["output_level"] == 50
    pump.handle_event(OWNHeatingEvent("*#4*0#1*20*1##"))
    assert pump.is_on is True
    assert "output_level" not in pump.extra_state_attributes
    pump.handle_event(OWNHeatingEvent("*#4*0#1*20*150##"))
    assert pump.extra_state_attributes["output_level"] == 50
    pump.handle_event(OWNHeatingEvent("*#4*0#1*20*0##"))
    assert pump.is_on is False
    assert pump.extra_state_attributes["output_level"] == 0

    # async_update fallback when gateway double lacks actuator_read_refused, and interface refusal
    simple_gw = SimpleNamespace(
        mac=MAC,
        log_id="[gw]",
        device_registry_id=None,
        actuator_request_refused=True,
        interface_zone_request_refused=True,
        send_status_request=AsyncMock(),
    )
    pump_fallback = MyHOMEThermoPumpBinarySensor(
        hass=hass,
        name="Fallback Pump",
        entity_name=None,
        icon=None,
        device_id="0#1",
        where="0#1",
        actuator="1",
        interface=None,
        device_class="running",
        manufacturer="BTicino S.p.A.",
        model="Thermo Pump Actuator",
        gateway=simple_gw,  # type: ignore[arg-type]
    )
    await pump_fallback.async_update()
    simple_gw.send_status_request.assert_not_awaited()

    gw_if_refused = _mock_gateway(actuator_refused=False, interface_zone_refused=True)
    pump_if_refused = MyHOMEThermoPumpBinarySensor(
        hass=hass,
        name="Routed Pump",
        entity_name=None,
        icon=None,
        device_id="0#1#4#01",
        where="0#1",
        actuator="1",
        interface="01",
        device_class="running",
        manufacturer="BTicino S.p.A.",
        model="Thermo Pump Actuator",
        gateway=gw_if_refused,
    )
    await pump_if_refused.async_update()
    gw_if_refused.send_status_request.assert_not_awaited()


async def test_pump_switch_edge_branches_sensor_skip_and_no_double_bus_dispatch(
    hass: HomeAssistant,
) -> None:
    """Verify M3 (no double delivery of *4*4002*Z##), sensor.py zone-0 skip, and all switch.py 0#N branches."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        platforms={
            "switch": {
                "4-0#2": {
                    CONF_WHO: "4",
                    CONF_WHERE: "0#2",
                    CONF_NAME: "Pump 2 Switch",
                    CONF_ICON: "mdi:pump-off",
                    CONF_ICON_ON: "mdi:pump",
                    CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                    CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
                }
            }
        },
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Pump 1 Sensor",
                "unique_id": "4-0#1",
                "data": {CONF_WHERE: "0#1", CONF_NAME: "Pump 1 Sensor"},
            },
        ],
    )

    bs_added: list[MyHOMEThermoPumpBinarySensor] = []
    sw_added: list[MyHOMEThermoSwitch] = []
    sensor_added: list = []

    def _add_bs(entities, update_before_add=False, **kw):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"binary_sensor.pump_{ent._actuator}"
            ent.async_write_ha_state = MagicMock()
            bs_added.append(ent)

    def _add_sw(entities, update_before_add=False, **kw):
        for ent in entities:
            ent.hass = hass
            ent.entity_id = f"switch.pump_{ent._actuator}"
            ent.async_write_ha_state = MagicMock()
            sw_added.append(ent)

    await binary_sensor_setup_entry(hass, entry, _add_bs)
    await switch_setup_entry(hass, entry, _add_sw)
    # Also run sensor_setup_entry to cover sensor.py `if sw_zone == "0": continue`
    await sensor_setup_entry(hass, entry, sensor_added.extend)

    assert len(bs_added) == 1 and len(sw_added) == 1
    pump_bs = bs_added[0]
    pump_sw = sw_added[0]

    # Restore requesting_zones on MyHOMEThermoSwitch(zone="0")
    await pump_sw.async_restore_last_state(
        State(
            "switch.pump_2",
            STATE_ON,
            {"requesting_zones": [3, 5, 0, True, "bad"]},
        )
    )
    assert pump_sw.is_on is True
    assert pump_sw.extra_state_attributes["requesting_zones"] == [3, 5]

    # M3: *4*4002*5## broadcast release must be delivered EXACTLY ONCE to each platform entity
    pump_bs.handle_event(OWNHeatingEvent("*4*4001#5*0#1##"))
    bs_pub = MagicMock()
    sw_pub = MagicMock()
    pump_bs._publish_state = bs_pub  # type: ignore[method-assign]
    pump_sw._publish_state = sw_pub  # type: ignore[method-assign]

    # Verify FrameRouter namespaces binary_sensor vs switch pump bus keys separately
    router_handlers_bs = entry.runtime_data.router._handlers.get(("4", "thermo_pump_bs_bus:local"), [])
    router_handlers_sw = entry.runtime_data.router._handlers.get(("4", "thermo_pump_sw_bus:local"), [])
    assert len(router_handlers_bs) == 1
    assert len(router_handlers_sw) == 1
    assert ("4", "thermo_pump_bus:local") not in entry.runtime_data.router._handlers

    with patch.object(
        entry.runtime_data.router, "publish", wraps=entry.runtime_data.router.publish
    ) as pub_spy:
        # Malformed pump-addressed releases on non-pump WHERE must NOT clear requesting_zones on any pump (R2)
        for bad_frame in (
            "*4*4002#5*6##",
            "*4*4002#5*999##",
            "*4*4002#5*0##",
            "*4*4001*5##",
        ):
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent(bad_frame))
        assert pump_bs.extra_state_attributes["requesting_zones"] == [5]
        assert pump_sw.extra_state_attributes["requesting_zones"] == [3, 5]
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNHeatingEvent("*4*4002*5##"))
    assert pump_bs.extra_state_attributes["requesting_zones"] == []
    assert pump_sw.extra_state_attributes["requesting_zones"] == [3]
    assert bs_pub.call_count == 1
    assert sw_pub.call_count == 1
    published_keys = [
        k for call in pub_spy.call_args_list for k in call.args[1] if "thermo_pump" in str(k)
    ]
    assert published_keys == ["thermo_pump_bs_bus:local", "thermo_pump_sw_bus:local"]

    # Cover all remaining switch.py 0#N handle_event branches:
    # wrong pump, unknown Dim 20 code, proportional -> discrete ON -> proportional -> discrete OFF (clears requesting_zones + flips icon),
    # non-pump frame, wrong interface pump call, targeted 4002#Z*0#2 release, and pump-wide 4002*0#2 release
    pump_sw.handle_event(OWNHeatingEvent("*#4*0#1*20*1##"))
    pump_sw.handle_event(OWNHeatingEvent("*#4*0#2*20*99##"))
    pump_sw.handle_event(OWNHeatingEvent("*#4*1*0*0215##"))
    pump_sw.handle_event(OWNHeatingEvent("*4*4001#6*0#2#4#01##"))

    pump_sw.handle_event(OWNHeatingEvent("*#4*0#2*20*150##"))
    assert pump_sw.is_on is True
    assert pump_sw._attr_icon == "mdi:pump"
    assert pump_sw.extra_state_attributes["output_level"] == 50

    pump_sw.handle_event(OWNHeatingEvent("*#4*0#2*20*1##"))
    assert "output_level" not in pump_sw.extra_state_attributes

    pump_sw.handle_event(OWNHeatingEvent("*#4*0#2*20*150##"))
    pump_sw.handle_event(OWNHeatingEvent("*#4*0#2*20*0##"))
    assert pump_sw.is_on is False
    assert pump_sw._attr_icon == "mdi:pump-off"
    assert pump_sw.extra_state_attributes["output_level"] == 0
    assert pump_sw.extra_state_attributes["requesting_zones"] == []

    # Targeted zone release (*4*4002#5*0#2##) and pump-wide release (*4*4002*0#2##)
    pump_sw.handle_event(OWNHeatingEvent("*4*4001#5*0#2##"))
    pump_sw.handle_event(OWNHeatingEvent("*4*4001#6*0#2##"))
    assert pump_sw.extra_state_attributes["requesting_zones"] == [5, 6]
    pump_sw.handle_event(OWNHeatingEvent("*4*4002#5*0#2##"))
    assert pump_sw.extra_state_attributes["requesting_zones"] == [6]
    pump_sw.handle_event(OWNHeatingEvent("*4*4002*0#2##"))
    assert pump_sw.extra_state_attributes["requesting_zones"] == []


async def test_reconfigure_preserves_device_metadata_and_shared_bus_cross_platform_dedup(
    hass: HomeAssistant,
) -> None:
    """Verify m1 (reconfigure 0#N preserves device area/name/labels) and N3 (shared-bus cross-platform dedup)."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Heating Pump",
                "unique_id": "4-0#1",
                "data": {
                    CONF_WHERE: "0#1",
                    CONF_NAME: "Heating Pump",
                    CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                    CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
                },
            }
        ],
    )
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import label_registry as lr

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    area = ar.async_get(hass).async_create("Boiler Room")
    label = lr.async_get(hass).async_create("Heating")
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-0#1")},
        name="Heating Pump",
    )
    dev_reg.async_update_device(
        device.id,
        area_id=area.id,
        name_by_user="Main Boiler Pump",
        labels={label.label_id},
    )
    old_bs = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-4-0#1",
        config_entry=entry,
        device_id=device.id,
        original_device_class=BinarySensorDeviceClass.RUNNING,
    )

    # Pruning stale binary_sensor while switch subentry exists keeps the device + user metadata intact
    prune_entity(hass, ent_reg, old_bs, entry.entry_id)
    assert ent_reg.async_get(old_bs.entity_id) is None
    kept_dev = dev_reg.async_get(device.id)
    assert kept_dev is not None
    assert kept_dev.area_id == area.id
    assert kept_dev.name_by_user == "Main Boiler Pump"
    assert kept_dev.labels == {label.label_id}

    # Missing config_entry_id returns False cleanly in _keeps_thermo_pump_device
    fake_entry = SimpleNamespace(
        domain="binary_sensor",
        device_id=device.id,
        unique_id=f"{MAC}-4-0#1",
    )
    assert _keeps_thermo_pump_device(hass, "nonexistent_entry_id", fake_entry) is False  # type: ignore[arg-type]

    # Deleting the subentry completely removes both the remaining entity and the device,
    # unless a sibling YAML entry keeps the 0#1 device on the other platform
    for sub_id in list(entry.subentries):
        hass.config_entries.async_remove_subentry(entry, sub_id)
    entry.runtime_data.platforms["binary_sensor"] = {
        "4-0#1": {CONF_WHO: "4", CONF_WHERE: "0#1", CONF_NAME: "Boiler Pump YAML"}
    }
    moved_sw = ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        f"{MAC}-4-0#1",
        config_entry=entry,
        device_id=device.id,
    )
    prune_entity(hass, ent_reg, moved_sw, entry.entry_id)
    assert ent_reg.async_get(moved_sw.entity_id) is None
    kept_yaml_dev = dev_reg.async_get(device.id)
    assert kept_yaml_dev is not None
    assert kept_yaml_dev.area_id == area.id
    assert kept_yaml_dev.name_by_user == "Main Boiler Pump"
    assert kept_yaml_dev.labels == {label.label_id}

    entry.runtime_data.platforms.pop("binary_sensor", None)
    old_sw = ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        f"{MAC}-4-0#1",
        config_entry=entry,
        device_id=device.id,
    )
    prune_entity(hass, ent_reg, old_sw, entry.entry_id)
    assert ent_reg.async_get(old_sw.entity_id) is None
    assert dev_reg.async_get(device.id) is None

    # N3: Shared-bus follower skips duplicating a WHO=4 pump already owned by primary on the sibling platform
    primary_mac = "00:03:50:aa:bb:01"
    follower_mac = "00:03:50:aa:bb:02"
    primary_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: primary_mac}, unique_id=primary_mac)
    primary_entry.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{primary_mac}-4-0#1",
        config_entry=primary_entry,
    )
    follower_gw = _mock_gateway(mac=follower_mac)
    follower_gw.is_follower = True
    follower_gw.primary_gateway_mac = primary_mac
    follower_entry = _mock_entry(hass, follower_gw)

    sw_disc = PlatformDiscovery(
        hass=hass,
        config_entry=follower_entry,
        async_add_entities=MagicMock(),
        platform="switch",
        who="4",
        event_type=None,
        build=MagicMock(),
    )
    assert sw_disc._owned_by_primary(ent_reg, f"{follower_mac}-4-0#1") is True
    assert sw_disc._owned_by_primary(ent_reg, f"{follower_mac}-4-0#2") is False


async def test_yaml_who4_pump_without_class_or_model_gen_c_refusal_and_ownd190_fallback(
    hass: HomeAssistant,
) -> None:
    """Cover YAML class/model defaults, Gen C *#4*0#N*20## refusal, 0#01 guard, and OWNd fallback."""
    from custom_components.myhome.gateway import (
        ALL_ACTUATORS_REQUEST,
        PUMP_ACTUATOR_REQUEST_REFUSED,
        MyHOMEGatewayHandler,
    )
    from custom_components.myhome.switch import MyHOMEThermoSwitch
    from custom_components.myhome.switch import async_setup_entry as switch_setup_entry
    from custom_components.myhome.validate import binary_sensor_schema

    # 1. YAML binary_sensor with who="4" and no class:/model: defaults to RUNNING & real model
    validated = binary_sensor_schema(
        {"heating_pump": {"who": "4", "where": "0#1", "name": "Heating Pump"}}
    )
    pump_cfg = next(iter(validated.values()))
    assert pump_cfg["class"] == BinarySensorDeviceClass.RUNNING
    assert pump_cfg["model"] is None

    gw = _mock_gateway()
    entry = _mock_entry(hass, gw)
    entry.runtime_data.platforms["binary_sensor"] = validated
    added: list[object] = []
    assert await binary_sensor_setup_entry(hass, entry, added.extend) is True
    pump_ent = next(e for e in added if isinstance(e, MyHOMEThermoPumpBinarySensor))
    assert pump_ent.device_class == BinarySensorDeviceClass.RUNNING
    assert pump_ent._model == "Thermo Pump Actuator"

    # Legacy migrated config carrying invalid device_class="switch" safely falls back to RUNNING
    migrated = MyHOMEThermoPumpBinarySensor(
        hass=hass,
        name="Migrated Pump",
        entity_name=None,
        icon=None,
        device_id="0#2",
        where="0#2",
        actuator="2",
        interface=None,
        device_class="switch",
        manufacturer="BTicino S.p.A.",
        model="Thermo Pump Actuator",
        gateway=gw,
    )
    assert migrated.device_class == BinarySensorDeviceClass.RUNNING
    empty_cls = MyHOMEThermoPumpBinarySensor(
        hass=hass,
        name="Empty Class Pump",
        entity_name=None,
        icon=None,
        device_id="0#4",
        where="0#4",
        actuator="4",
        interface=None,
        device_class="",
        manufacturer="BTicino S.p.A.",
        model="Thermo Pump Actuator",
        gateway=gw,
    )
    assert empty_cls.device_class == BinarySensorDeviceClass.RUNNING

    # YAML switch with who="4" and no model: falls back to real model (never literal "None")
    sw_validated = switch_schema(
        {
            "pump_sw": {
                CONF_WHO: "4",
                CONF_WHERE: "0#3",
                CONF_NAME: "Pump Switch",
                CONF_TURN_ON_COMMAND: "*1*1*11##",
                CONF_TURN_OFF_COMMAND: "*1*0*11##",
            }
        }
    )
    sw_entry = _mock_entry(hass, gw)
    sw_entry.runtime_data.platforms["switch"] = sw_validated
    sw_added: list[object] = []
    assert await switch_setup_entry(hass, sw_entry, sw_added.extend) is True
    sw_ent = next(e for e in sw_added if isinstance(e, MyHOMEThermoSwitch))
    assert sw_ent._model == "Thermo Actuator"

    # 2. Multi-digit pump token (0#01) is rejected consistently with OWNd#190
    assert thermo_pump_call_info(OWNMessage.parse("*4*4001#5*0#01##")) is None
    assert thermo_pump_dim20_target(OWNMessage.parse("*#4*0#01*20*1##")) is None

    # 3. OWNd 2.0.2 fallback branches stay covered even when OWNd#190 is installed
    assert (
        thermo_pump_call_info(
            SimpleNamespace(who="4", _what="4001", _what_param=["1", "2"], where="0", _where_param=["1"])
        )
        is None
    )
    assert (
        thermo_pump_call_info(
            SimpleNamespace(who="4", _what="4001", _what_param=["bad"], where="0", _where_param=["1"])
        )
        is None
    )
    assert thermo_pump_call_info(
        SimpleNamespace(who="4", _what="4001", _what_param=["5"], where="0", _where_param=["1"])
    ) == (True, 5, "1", None)
    assert thermo_pump_call_info(
        SimpleNamespace(who="4", _what="4002", _what_param=[], where="5", _where_param=[])
    ) == (False, 5, None, None)
    assert (
        thermo_pump_call_info(
            SimpleNamespace(who="4", _what="4002", _what_param=[], where="001", _where_param=[])
        )
        is None
    )

    # 4. Gen C (F450/F454/F459) & Gen A (H4684/MH200) refuse direct *#4*0#N*20##; Gen C uses *#4*0#0*20##
    assert {"F450", "F454", "F459", "H4684", "MH200"} <= PUMP_ACTUATOR_REQUEST_REFUSED
    for model, expect_refused in (
        ("F454", True),
        ("F459", True),
        ("F450", True),
        ("H4684", True),
        ("F461", False),
        ("F455", False),
    ):
        e = MockConfigEntry(
            domain=DOMAIN,
            data={
                "host": "192.0.2.10",
                "port": 20000,
                "password": "secret",
                CONF_MAC: f"00:03:50:aa:00:{model[-2:] if model[-2:].isdigit() else '99'}",
                "name": model,
            },
            options={"gateway_model": model},
            unique_id=f"test-{model}",
        )
        e.add_to_hass(hass)
        h = MyHOMEGatewayHandler(hass, e)
        assert h.actuator_read_refused("0#1") is expect_refused
        assert h.actuator_read_refused("0#1#4#01") is expect_refused
        assert h.actuator_read_refused("1#1") is (model == "H4684")

    # Verify _send_zone_requests on F454 sends *#4*0#0*20## for local 0#1, keeps per-zone 1, and drops routed 0#1#4#01
    f454_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "192.0.2.54",
            "port": 20000,
            "password": "secret",
            CONF_MAC: "00:03:50:aa:54:01",
            "name": "F454",
        },
        options={"gateway_model": "F454"},
        unique_id="00:03:50:aa:54:01",
    )
    f454_entry.add_to_hass(hass)
    f454 = MyHOMEGatewayHandler(hass, f454_entry)
    f454._initial_discovery_done.set()
    f454._sweep_idle.set()
    f454.send_paced = AsyncMock(side_effect=lambda frames: list(frames))
    f454._zone_requests = {("0#1", 20), ("1", 20), ("0#1#4#01", 20)}
    await f454._send_zone_requests()
    sent_batches = [call.args[0] for call in f454.send_paced.call_args_list]
    assert sent_batches == [[ALL_ACTUATORS_REQUEST, "*#4*1*20##"]]

    # Even if interface zone requests were allowed on a pump-refusing gateway, routed 0#1#4#01 is still dropped
    f454.send_paced.reset_mock()
    f454.gateway.profile = SimpleNamespace(supports_interface_zone_requests=True)
    f454._zone_requests = {("0#1#4#01", 20)}
    await f454._send_zone_requests()
    assert f454.send_paced.call_args_list == []

    # 5. Gen A (H4684 / MH200) drops direct local ("0#1", 20) in _send_zone_requests (no 0#0 fallback)
    for gen_a_model, mac_tail in (("H4684", "84"), ("MH200", "20")):
        ga_entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "host": "192.0.2.84",
                "port": 20000,
                "password": "secret",
                CONF_MAC: f"00:03:50:aa:{mac_tail}:01",
                "name": gen_a_model,
            },
            options={"gateway_model": gen_a_model},
            unique_id=f"00:03:50:aa:{mac_tail}:01",
        )
        ga_entry.add_to_hass(hass)
        ga_gw = MyHOMEGatewayHandler(hass, ga_entry)
        ga_gw._initial_discovery_done.set()
        ga_gw._sweep_idle.set()
        ga_gw.send_paced = AsyncMock(side_effect=lambda frames: list(frames))
        ga_gw._zone_requests = {("0#1", 20)}
        await ga_gw._send_zone_requests()
        assert ga_gw.send_paced.call_args_list == []

    # 6. _is_pump_actuator_where accepts un-normalized 00#N while rejecting 0#0, 00#0, 0#01, #0#1
    from custom_components.myhome.gateway import _is_pump_actuator_where

    for valid_pump in ("0#1", "0#9", "00#1", "00#9", "0#1#4#01", "00#3#4#15"):
        assert _is_pump_actuator_where(valid_pump) is True
    for invalid_pump in ("0#0", "00#0", "0#01", "0#10", "#0#1", "1#1", "0", "00"):
        assert _is_pump_actuator_where(invalid_pump) is False

    # 7. R1: YAML binary_sensor with device_class: alias preserves user class instead of overwriting to running
    for alias_cls in (
        BinarySensorDeviceClass.HEAT,
        BinarySensorDeviceClass.POWER,
        BinarySensorDeviceClass.PROBLEM,
    ):
        alias_validated = binary_sensor_schema(
            {
                "heating_pump": {
                    "who": "4",
                    "where": "0#1",
                    "name": "Heating Pump",
                    "device_class": alias_cls,
                }
            }
        )
        assert next(iter(alias_validated.values()))[CONF_DEVICE_CLASS] == alias_cls

    heat_validated = binary_sensor_schema(
        {
            "heating_pump": {
                "who": "4",
                "where": "0#1",
                "name": "Heating Pump",
                "device_class": BinarySensorDeviceClass.HEAT,
            }
        }
    )
    heat_entry = _mock_entry(hass, _mock_gateway())
    heat_entry.runtime_data.platforms["binary_sensor"] = heat_validated
    heat_added: list[object] = []
    assert await binary_sensor_setup_entry(hass, heat_entry, heat_added.extend) is True
    heat_ent = next(e for e in heat_added if isinstance(e, MyHOMEThermoPumpBinarySensor))
    assert heat_ent.device_class == BinarySensorDeviceClass.HEAT

    # Explicit class: takes precedence over device_class: (consistent with MyHomeDeviceSchema)
    both_validated = binary_sensor_schema(
        {
            "heating_pump": {
                "who": "4",
                "where": "0#1",
                "name": "Heating Pump",
                "class": BinarySensorDeviceClass.HEAT,
                "device_class": BinarySensorDeviceClass.POWER,
            }
        }
    )
    assert next(iter(both_validated.values()))[CONF_DEVICE_CLASS] == BinarySensorDeviceClass.HEAT

    # 8. R2: Malformed pump-addressed 4001#Z/4002#Z on non-pump WHERE and pump-less 4001*Z are rejected
    for raw in (
        "*4*4002#5*6##",
        "*4*4001#5*6##",
        "*4*4002#5*999##",
        "*4*4002#5*0##",
        "*4*4002#5*6#4#01##",
        "*4*4001*5##",
        "*4*4001*5#4#01##",
    ):
        assert thermo_pump_call_info(OWNMessage.parse(raw)) is None
    assert _calling_zones(OWNHeatingEvent("*4*4002#5*6##")) == (["6"], None)
    assert _calling_zones(OWNHeatingEvent("*4*4002*#0#3##")) == ([], None)
    assert _calling_zones(OWNHeatingEvent("*4*4001#5*0#10##")) == (["5"], None)

    # Also test BOTH OWNd 2.0.2 (no calling_zone attr) and OWNd#190+ (calling_zone attr) shapes directly
    for legacy_msg in (
        SimpleNamespace(who="4", _what="4002", _what_param=["5"], where="6", _where_param=[]),
        SimpleNamespace(who="4", _what="4002", _what_param=["5"], where="999", _where_param=[]),
        SimpleNamespace(who="4", _what="4002", _what_param=["5"], where="0", _where_param=[]),
        SimpleNamespace(who="4", _what="4001", _what_param=[], where="5", _where_param=[]),
    ):
        assert thermo_pump_call_info(legacy_msg) is None
    for typed_msg in (
        SimpleNamespace(
            who="4",
            message_type="pump_call",
            pump_call_active=False,
            calling_zone=5,
            pump=None,
            _what="4002",
            _what_param=["5"],
            where="6",
            _where_param=[],
        ),
        SimpleNamespace(
            who="4",
            message_type="pump_call",
            pump_call_active=True,
            calling_zone=5,
            pump=None,
            _what="4001",
            _what_param=[],
            where="5",
            _where_param=[],
        ),
    ):
        assert thermo_pump_call_info(typed_msg) is None
