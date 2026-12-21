"""Tests for Issue #1158: WHO=1 standalone motion sensor (HS4659 on unused WHERE 1015).

Covers:
1. YAML ``binary_sensor_schema`` validation & ``motion_sensor.py`` helpers (``timeout`` bounds,
   auto-default ``class: motion``, F422 routing, symbolic YAML keys, precedence over subentries).
2. ``MotionSensorSubentryFlowHandler`` UI add/reconfigure flows, OpenZigBee gating, all 12 error
   keys + placeholders, pre-existing bus-discovered sensor upgrade without duplication, and
   pruning of moved/removed subentry rows.
3. ``MyHOMEMotionSensor`` explicit ``timeout`` override precedence (beats Dim 7, 600 s safety
   hold, and 303 s fallback with no +3 s grace), immediate ``WHAT 39`` clear, ``Device timeout``
   attribute, disabled stale-timeout adaptation, ``inverted=True``, and ``RestoreEntity``.
4. ``light.py`` discovery exclusion for configured YAML & subentry WHO=1 motion sensors, ghost
   light pruning, and ``#777`` shared-address coexistence with explicit ``light:`` declarations.
5. End-to-end replay of ``tests/fixtures/traces/issue_1158/mhs1_hs4659_unused_where1015.json``
   across all four ``WHERE=0`` / ``00`` / ``00#4#IF`` + NACK/ACK timings (event-before-NACK,
   immediate-ACK, Gap 4A command-session replies before ACK/NACK & back-to-back dedup, Gap 4B
   fast-NACK remaining window vs slow-NACK zero delay), Gap 4C single Dim 6 startup probe,
   ``0 lx`` handling, zero retries, zero WARNING/ERROR logs, and zero spurious general light
   events/resyncs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined, unused-ignore]
    BinarySensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MAC, CONF_NAME, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.util import dt as dt_util
from OWNd.exceptions import OWNNackError
from OWNd.message import OWNCommand, OWNEvent, OWNMessage
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed_exact,
)

from custom_components.myhome.binary_sensor import (
    DEFAULT_MOTION_TIMEOUT,
    MOTION_END_SAFETY_TIMEOUT,
    MOTION_TIMEOUT_GRACE,
    MyHOMEMotionSensor,
)
from custom_components.myhome.binary_sensor import (
    async_setup_entry as binary_sensor_setup_entry,
)
from custom_components.myhome.bus_monitor import BusMonitor
from custom_components.myhome.config_flow import MyhomeFlowHandler
from custom_components.myhome.config_flow_motion_sensor import (
    MotionSensorSubentryFlowHandler,
)
from custom_components.myhome.const import (
    CONF_BUS_INTERFACE,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_ENTITIES,
    CONF_FILE_PATH,
    CONF_IGNORED_ADDRESSES,
    CONF_INVERTED,
    CONF_MANUFACTURER,
    CONF_SERIAL_PORT,
    CONF_TIMEOUT,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    PLATFORMS,
    SUBENTRY_TYPE_EXPOSE,
    SUBENTRY_TYPE_MOTION_SENSOR,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_events import GatewayEventDispatcher
from custom_components.myhome.gateway_sessions import (
    CommandWorkerPool,
    _has_matching_dimension_reply,
    _is_matching_anonymous_who1_dim_reply,
)
from custom_components.myhome.legacy_yaml import load_legacy_myhome_yaml
from custom_components.myhome.light import MyHOMELight
from custom_components.myhome.light import async_setup_entry as light_setup_entry
from custom_components.myhome.motion_sensor import (
    CONF_MOTION_SUBENTRY_ADDRESSES,
    clear_motion_sensor_subentry_runtime,
    has_motion_sensor_subentry,
    load_motion_sensor_subentries,
    motion_sensor_subentry_addresses,
    parse_motion_sensor_timeout,
    parse_motion_sensor_where,
    prune_stale_configured_motion_sensors,
    resolve_who1_device_meta,
    shares_who1_device,
)
from custom_components.myhome.sensor import MyHOMEIlluminanceSensor
from custom_components.myhome.sensor import async_setup_entry as sensor_setup_entry
from custom_components.myhome.validate import binary_sensor_schema, config_schema

MAC = "00:03:50:11:58:00"
TRACE_PATH = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "traces"
    / "issue_1158"
    / "mhs1_hs4659_unused_where1015.json"
)


def _load_trace() -> dict[str, Any]:
    return json.loads(TRACE_PATH.read_text(encoding="utf-8"))


def _mock_gateway(mac: str = MAC) -> MagicMock:
    gw = MagicMock()
    gw.name = "MyHomeServer1"
    gw.mac = mac
    gw.unique_id = mac
    gw.log_id = f"[MyHomeServer1 - {mac}]"
    gw.model = "MyHomeServer1"
    gw.manufacturer = "BTicino S.p.A."
    gw.firmware = "3.87.13"
    gw.device_registry_id = None
    gw.is_connected = True
    gw.is_follower = False
    gw.is_zigbee_address_family = False
    gw.is_serial_transport = False
    gw.primary_gateway_mac = None
    gw.delegated_whos = set()
    gw.delegated_away_whos = set()
    gw.event_connections = 1
    gw.sweep_active = False
    gw.initial_discovery_pending = False
    gw.illuminance_request_refused = False
    gw.sending_workers = []
    gw.availability_signal = f"myhome_gw_available_{mac}"
    gw.is_who_available = MagicMock(return_value=True)
    gw.send = AsyncMock(return_value=True)
    gw.send_status_request = AsyncMock(return_value=True)
    gw.close_listener = AsyncMock(return_value=True)
    gw.wait_for_initial_discovery = AsyncMock()
    return gw


def _mock_entry(
    hass: HomeAssistant,
    gateway: Any | None = None,
    *,
    platforms: dict[str, dict[str, Any]] | None = None,
    subentries: list[dict[str, Any]] | None = None,
    options: dict[str, Any] | None = None,
    data_extra: dict[str, Any] | None = None,
) -> MockConfigEntry:
    gw = gateway or _mock_gateway()
    data: dict[str, Any] = {CONF_MAC: gw.mac, "host": "192.0.2.158", "port": 20000}
    if data_extra:
        data.update(data_extra)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=data,
        options=options or {},
        unique_id=gw.mac,
        subentries_data=subentries or [],
    )
    entry.add_to_hass(hass)
    plat_dict: dict[str, dict[str, Any]] = {p: {} for p in PLATFORMS}
    if platforms:
        for k, v in platforms.items():
            plat_dict[k] = dict(v)
    entry.runtime_data = MyHOMERuntimeData(
        gateway=gw,
        platforms=plat_dict,
        entities={p: {} for p in PLATFORMS},
    )
    return entry


def _make_pool_gateway(
    hass: HomeAssistant, mac: str = MAC
) -> tuple[MagicMock, CommandWorkerPool]:
    """Create a gateway mock backed by a real ``CommandWorkerPool``."""
    gw = _mock_gateway(mac)
    gw.hass = hass
    gw.command_session_idle_timeout = 15.0
    gw.bus_monitor = BusMonitor()
    gw.gateway = MagicMock()
    gw.gateway.profile = SimpleNamespace(
        command_queue_delay=0.0,
        max_queue_size=0,
        command_pacing=0.0,
        command_workers=1,
        name="MyHomeServer1",
    )
    gw._get_standby_gateway = MagicMock(return_value=None)
    gw._record_tx = MagicMock()
    gw._bridge_to_primary = MagicMock()
    gw._event_dispatcher = None
    ready = asyncio.Event()
    ready.set()
    pool = CommandWorkerPool(handler=gw, event_session_ready=ready)
    gw._command_pool = pool
    gw.send_status_request = pool.send_status_request
    gw._who1_target = MagicMock(return_value=gw)

    def _claim(
        who: int,
        dimension: int,
        *,
        interface: Any = None,
        request_frame: str | None = None,
    ) -> str | None:
        return MyHOMEGatewayHandler.claim_in_flight_dimension_where(
            gw,
            who,
            dimension,
            interface=interface,
            request_frame=request_frame,
        )

    gw.claim_in_flight_dimension_where = _claim
    return gw, pool


def _make_motion_sensor(
    hass: HomeAssistant,
    *,
    where: str = "1015",
    inverted: bool = False,
    timeout: int | None = None,
    subentry_id: str | None = None,
) -> MyHOMEMotionSensor:
    gw = _mock_gateway()
    sensor = MyHOMEMotionSensor(
        hass=hass,
        name=f"Motion Sensor {where}",
        entity_name=None,
        device_id=f"1-{where}",
        who="1",
        where=where,
        inverted=inverted,
        device_class=BinarySensorDeviceClass.MOTION,
        manufacturer="BTicino",
        model="HS4659",
        gateway=gw,
        timeout=timeout,
        subentry_id=subentry_id,
    )
    sensor.hass = hass
    sensor.entity_id = f"binary_sensor.motion_sensor_{where}"
    sensor.async_write_ha_state = MagicMock()
    sensor.async_schedule_update_ha_state = MagicMock()
    return sensor


# ---------------------------------------------------------------------------
# 1. YAML validation & motion_sensor.py helpers
# ---------------------------------------------------------------------------


def test_parse_motion_sensor_where_and_timeout_helpers() -> None:
    """Verify parse_motion_sensor_where and parse_motion_sensor_timeout edge cases."""
    assert parse_motion_sensor_where("1015") == ("1015", None)
    assert parse_motion_sensor_where("0004") == ("04", None)
    assert parse_motion_sensor_where("41#4#02") == ("41", "02")
    assert parse_motion_sensor_where("1015", "2") == ("1015", "02")
    assert parse_motion_sensor_where("1015", 2) == ("1015", "02")
    assert parse_motion_sensor_where("1015", "  ") == ("1015", None)
    assert parse_motion_sensor_where("1015#4#02", "02") == ("1015", "02")

    for bad_where, bad_if in (
        (None, None),
        (True, None),
        (False, None),
        ("", None),
        ("   ", None),
        ("0", None),
        ("00", None),
        ("#1", None),
        ("1", None),
        ("20", None),
        ("1016", None),
        ("41#4#2", None),
        ("1015#4#10", None),
        ("1015#4#99", None),
        ("bad#4#02", None),
        ("1015", True),
        ("1015", "abc"),
        ("1015", "10"),
        ("1015", "16"),
        ("1015#4#02", "03"),
    ):
        with pytest.raises(
            ValueError,
            match=r"Invalid|required|Conflicting|must be",
        ):
            parse_motion_sensor_where(bad_where, bad_if)

    assert parse_motion_sensor_timeout(None) is None
    assert parse_motion_sensor_timeout("") is None
    assert parse_motion_sensor_timeout("   ") is None
    assert parse_motion_sensor_timeout(5) == 5
    assert parse_motion_sensor_timeout(60) == 60
    assert parse_motion_sensor_timeout(3600) == 3600
    assert parse_motion_sensor_timeout("45") == 45
    assert parse_motion_sensor_timeout(60.0) == 60

    for bad_timeout in (
        True,
        False,
        4,
        3601,
        0,
        -1,
        "abc",
        "\uff16\uff10",
        12.5,
        float("inf"),
        float("nan"),
        object(),
    ):
        with pytest.raises(
            ValueError,
            match=r"Invalid motion sensor timeout|must be between",
        ):
            parse_motion_sensor_timeout(bad_timeout)


def test_yaml_binary_sensor_schema_who1_motion_and_timeout() -> None:
    """Verify binary_sensor_schema & config_schema for WHO=1 motion sensors and timeout."""
    # Explicit class: motion + boundary timeout=5 and timeout=3600
    parsed = binary_sensor_schema(
        {
            "hallway_presence": {
                "who": "1",
                "where": "1015",
                "name": "Hallway Presence",
                "class": "motion",
                "timeout": 5,
            },
            "garage_presence": {
                "who": "1",
                "where": "0004",
                "name": "Garage Presence",
                "timeout": 3600,
            },
            "routed_inline": {
                "who": "1",
                "where": "1015#4#02",
                "name": "Routed Inline",
                "timeout": 60,
            },
            "routed_split": {
                "who": "1",
                "where": "41",
                "interface": "02",
                "name": "Routed Split",
            },
            "legacy_fixture": {
                "who": "1",
                "where": "102",
                "name": "Legacy Motion",
                "class": "motion",
            },
        }
    )
    assert parsed["1-1015"][CONF_DEVICE_CLASS] == BinarySensorDeviceClass.MOTION
    assert parsed["1-1015"][CONF_TIMEOUT] == 5
    # Omitted class on who="1" auto-defaults to BinarySensorDeviceClass.MOTION and 0004 -> 04
    assert parsed["1-04"][CONF_DEVICE_CLASS] == BinarySensorDeviceClass.MOTION
    assert parsed["1-04"][CONF_WHERE] == "04"
    assert parsed["1-04"][CONF_TIMEOUT] == 3600
    assert parsed["1-1015#4#02"][CONF_WHERE] == "1015"
    assert parsed["1-1015#4#02"][CONF_BUS_INTERFACE] == "02"
    assert parsed["1-41#4#02"][CONF_WHERE] == "41"
    assert parsed["1-41#4#02"][CONF_BUS_INTERFACE] == "02"
    assert "1-102" in parsed
    assert parsed["1-102"][CONF_WHO] == "1"

    # Full config_schema accepts symbolic WHO=1 motion sensor with timeout under a gateway key
    full = config_schema(
        {
            "my_gateway": {
                "binary_sensor": {
                    "hallway_presence": {
                        "who": "1",
                        "where": "1015",
                        "name": "Hallway Presence",
                        "timeout": 60,
                    }
                }
            }
        }
    )
    assert full["my_gateway"]["platforms"]["binary_sensor"]["1-1015"][CONF_TIMEOUT] == 60
    assert (
        full["my_gateway"]["platforms"]["binary_sensor"]["1-1015"][CONF_DEVICE_CLASS]
        == BinarySensorDeviceClass.MOTION
    )

    # Explicit non-motion class on who="1" rejected
    with pytest.raises(vol.Invalid):
        binary_sensor_schema(
            {"bad_cls": {"who": "1", "where": "1015", "name": "Bad", "class": "door"}}
        )

    # Out-of-range / wrong-type timeout values rejected
    for bad_timeout in (4, 3601, 0, -1, True, False, "abc", 12.5):
        with pytest.raises(vol.Invalid):
            binary_sensor_schema(
                {
                    "bad_t": {
                        "who": "1",
                        "where": "1015",
                        "name": "Bad Timeout",
                        "timeout": bad_timeout,
                    }
                }
            )

    # timeout on non-WHO=1 binary sensors rejected
    for non_who1, where in (("25", "31"), ("4", "0#1"), ("9", "1"), ("18", "71")):
        with pytest.raises(vol.Invalid):
            binary_sensor_schema(
                {
                    "bad_who": {
                        "who": non_who1,
                        "where": where,
                        "name": "Non WHO1",
                        "timeout": 30,
                    }
                }
            )

    # Broadcast 0 / 00 / 0000 (and F422-routed broadcast) rejected for who="1"
    for broadcast in ("0", "00", "0000", "0#4#02", "00#4#02", "0000#4#02"):
        with pytest.raises(vol.Invalid, match="broadcast addresses 0 and 00"):
            binary_sensor_schema(
                {"bcast": {"who": "1", "where": broadcast, "name": "Broadcast"}}
            )

    # Legacy 102 fixture compatibility supports optional valid F422 routing
    legacy_routed = binary_sensor_schema(
        {"leg_r": {"who": "1", "where": "102#4#02", "name": "Legacy Routed"}}
    )
    assert legacy_routed["1-102#4#02"][CONF_WHERE] == "102"
    assert legacy_routed["1-102#4#02"][CONF_BUS_INTERFACE] == "02"

    # V1 & V2: reject non-canonical 4-digit padding (0203), 3-digit shorthand (101),
    # PL=0 (10, 20, 0100, 1000), area/group (1, 100, #1), out-of-range (1016), empty/malformed,
    # conflicting interfaces, and invalid F422 interfaces (00, 10).
    with pytest.raises(vol.Invalid, match="for A=2, PL=3 use '23'"):
        binary_sensor_schema({"v1": {"who": "1", "where": "0203", "name": "Padded 0203"}})
    with pytest.raises(vol.Invalid, match="for A=10, PL=1 use '1001'"):
        binary_sensor_schema({"v1_3d": {"who": "1", "where": "101", "name": "Short 101"}})
    for pl_zero in ("10", "20", "0100", "1000"):
        with pytest.raises(vol.Invalid, match="PL=0 is invalid"):
            binary_sensor_schema({"v2_pl0": {"who": "1", "where": pl_zero, "name": "PL0"}})
    for bad_where_cfg in (
        {"who": "1", "where": "", "name": "Empty"},
        {"who": "1", "where": "   ", "name": "Blank"},
        {"who": "1", "where": "1", "name": "Area 1"},
        {"who": "1", "where": "100", "name": "Area 10"},
        {"who": "1", "where": "#1", "name": "Group 1"},
        {"who": "1", "where": "1016", "name": "PL 16"},
        {"who": "1", "where": "#4#02", "name": "Missing base"},
        {"who": "1", "where": "1015#4#02#4#03", "name": "Double routing"},
        {"who": "1", "where": "1015#4#00", "name": "Inline iface 00"},
        {"who": "1", "where": "1015#4#10", "name": "Inline iface 10"},
        {"who": "1", "where": "1015", "interface": "00", "name": "Explicit iface 00"},
        {"who": "1", "where": "1015", "interface": "10", "name": "Explicit iface 10"},
        {"who": "1", "where": "102", "interface": "10", "name": "Legacy 102 bad iface"},
        {"who": "1", "where": "1015#4#02", "interface": "03", "name": "Conflicting iface"},
    ):
        with pytest.raises(
            vol.Invalid,
            match=r"Invalid|required|Conflicting|F422 bus interface",
        ):
            binary_sensor_schema({"bad_v": bad_where_cfg})


def test_load_and_has_motion_sensor_subentries_precedence_and_edge_cases() -> None:
    """Verify load_motion_sensor_subentries & has_motion_sensor_subentry edge cases."""
    platforms: dict[str, dict[str, Any]] = {
        "binary_sensor": {
            "hallway_presence": {
                CONF_WHO: "1",
                CONF_WHERE: "1015",
                CONF_NAME: "YAML Hallway",
                CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                CONF_TIMEOUT: 90,
            },
            "contact_31": {CONF_WHO: "25", CONF_WHERE: "31", CONF_NAME: "Door"},
            "bad_who1": {CONF_WHO: "1", CONF_WHERE: "0", CONF_NAME: "Broken"},
            "non_dict": "ignored",  # type: ignore[dict-item]
        }
    }

    # Non-mapping subentries attribute
    bad_entry = MagicMock(subentries=123)
    load_motion_sensor_subentries(bad_entry, platforms)
    assert has_motion_sensor_subentry(bad_entry, "1015") is False
    assert has_motion_sensor_subentry(MagicMock(subentries={}), "0") is False

    sub_other = MagicMock(subentry_type="other", data={"where": "1014"})
    sub_yaml_clash = MagicMock(
        subentry_type=SUBENTRY_TYPE_MOTION_SENSOR,
        data={"where": "1015", "name": "Subentry Clash", "timeout": 30},
    )
    sub_bad_where = MagicMock(
        subentry_type=SUBENTRY_TYPE_MOTION_SENSOR,
        data={"where": "0"},
    )
    sub_bad_timeout = MagicMock(
        subentry_type=SUBENTRY_TYPE_MOTION_SENSOR,
        data={"where": "1014", "timeout": 9999},
    )
    sub_routed = MagicMock(
        subentry_type=SUBENTRY_TYPE_MOTION_SENSOR,
        data={"where": "1014", "interface": "2", "inverted": True},
    )
    sub_local = MagicMock(
        subentry_type=SUBENTRY_TYPE_MOTION_SENSOR,
        data={"where": "0004", "name": "Garage PIR", "timeout": 45},
    )
    entry = MagicMock(
        subentries={
            "s_other": sub_other,
            "s_clash": sub_yaml_clash,
            "s_bad_w": sub_bad_where,
            "s_bad_t": sub_bad_timeout,
            "s_routed": sub_routed,
            "s_local": sub_local,
        }
    )

    load_motion_sensor_subentries(entry, platforms)
    bs = platforms["binary_sensor"]

    # Symbolic YAML entry at 1015 wins over subentry at 1015
    assert bs["hallway_presence"][CONF_NAME] == "YAML Hallway"
    assert bs["hallway_presence"][CONF_TIMEOUT] == 90
    assert "1-1015" not in bs

    # Invalid subentries skipped
    assert "1-0" not in bs
    assert "1-1014" not in bs

    # Valid routed subentry (no name, no timeout -> default name, CONF_TIMEOUT omitted)
    assert bs["1-1014#4#02"][CONF_NAME] == "Motion Sensor 1014I02"
    assert bs["1-1014#4#02"][CONF_BUS_INTERFACE] == "02"
    assert bs["1-1014#4#02"][CONF_INVERTED] is True
    assert CONF_TIMEOUT not in bs["1-1014#4#02"]
    assert bs["1-1014#4#02"]["subentry_id"] == "s_routed"

    # Valid local subentry (0004 -> 04, timeout=45)
    assert bs["1-04"][CONF_WHERE] == "04"
    assert bs["1-04"][CONF_NAME] == "Garage PIR"
    assert bs["1-04"][CONF_TIMEOUT] == 45

    # Idempotent reload preserves existing CONF_ENTITIES reference
    sentinel = object()
    bs["1-04"][CONF_ENTITIES]["motion"] = sentinel
    load_motion_sensor_subentries(entry, platforms)
    assert bs["1-04"][CONF_ENTITIES]["motion"] is sentinel

    # has_motion_sensor_subentry lookups
    assert has_motion_sensor_subentry(entry, "04") is True
    assert has_motion_sensor_subentry(entry, "0004", subentry_id="s_local") is True
    assert has_motion_sensor_subentry(entry, "04", subentry_id="wrong") is False
    assert has_motion_sensor_subentry(entry, "1014", "02", subentry_id="s_routed") is True
    assert has_motion_sensor_subentry(entry, "1014", None) is True  # matches s_bad_t
    # Temporarily corrupt subentry preserves registry row when subentry_id matches
    assert has_motion_sensor_subentry(entry, "1013", None, subentry_id="s_bad_w") is True
    assert has_motion_sensor_subentry(entry, "1013", None) is False


# ---------------------------------------------------------------------------
# 2. UI MotionSensorSubentryFlowHandler & registry lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_motion_sensor_subentry_flow_supported_types_and_user_reconfigure(
    hass: HomeAssistant,
) -> None:
    """Verify supported subentry types, async_step_user, and async_step_reconfigure."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_existing",
                "title": "Hallway PIR (WHO 1 / WHERE 1015)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1015",
                    CONF_NAME: "Hallway PIR",
                    CONF_TIMEOUT: 60,
                    CONF_INVERTED: False,
                },
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_bad_stored_timeout",
                "title": "Bad Timeout",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1012",
                    CONF_TIMEOUT: "not_an_int",
                },
            },
        ],
    )

    # IP SCS entry exposes SUBENTRY_TYPE_MOTION_SENSOR; serial OpenZigBee entry returns {}
    supported = MyhomeFlowHandler.async_get_supported_subentry_types(entry)
    assert supported[SUBENTRY_TYPE_MOTION_SENSOR] is MotionSensorSubentryFlowHandler

    zb_entry = _mock_entry(
        hass,
        _mock_gateway("00:03:50:11:58:99"),
        data_extra={CONF_SERIAL_PORT: "/dev/ttyUSB0"},
    )
    assert MyhomeFlowHandler.async_get_supported_subentry_types(zb_entry) == {}

    # User step: initial form + full, minimal (omits CONF_TIMEOUT), and F422 routed creation
    flow = MotionSensorSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
    flow.context = {"source": "user"}

    form = await flow.async_step_user(None)
    assert form["type"] == FlowResultType.FORM
    assert form["step_id"] == "user"

    with patch.object(hass.config_entries, "async_schedule_reload") as mock_reload:
        res_full = await flow.async_step_user(
            {
                CONF_WHERE: "1014",
                CONF_NAME: "Corridor PIR",
                CONF_TIMEOUT: 60,
                CONF_INVERTED: True,
            }
        )
        assert res_full["type"] == FlowResultType.CREATE_ENTRY
        assert res_full["title"] == "Corridor PIR (WHO 1 / WHERE 1014)"
        assert res_full["data"] == {
            CONF_WHO: "1",
            CONF_WHERE: "1014",
            CONF_NAME: "Corridor PIR",
            CONF_TIMEOUT: 60,
            CONF_INVERTED: True,
        }

        res_min = await flow.async_step_user(
            {CONF_WHERE: "0004", CONF_NAME: "", CONF_TIMEOUT: ""}
        )
        assert res_min["type"] == FlowResultType.CREATE_ENTRY
        assert res_min["title"] == "Motion Sensor (WHO 1 / WHERE 04)"
        assert res_min["data"] == {
            CONF_WHO: "1",
            CONF_WHERE: "04",
            CONF_INVERTED: False,
        }
        assert CONF_TIMEOUT not in res_min["data"]

        res_routed = await flow.async_step_user({CONF_WHERE: "1015#4#02"})
        assert res_routed["type"] == FlowResultType.CREATE_ENTRY
        assert res_routed["title"] == "Motion Sensor (WHO 1 / WHERE 1015#4#02)"
        assert res_routed["data"] == {
            CONF_WHO: "1",
            CONF_WHERE: "1015",
            CONF_BUS_INTERFACE: "02",
            CONF_INVERTED: False,
        }
        assert mock_reload.call_count == 3

    # Reconfigure step: initial form (including corrupt stored timeout fallback), error, update, clear timeout
    reconf_corrupt = MotionSensorSubentryFlowHandler()
    reconf_corrupt.hass = hass
    reconf_corrupt.handler = (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
    reconf_corrupt.context = {
        "source": "reconfigure",
        "subentry_id": "sub_bad_stored_timeout",
    }
    corrupt_form = await reconf_corrupt.async_step_reconfigure(None)
    assert corrupt_form["type"] == FlowResultType.FORM

    reconf = MotionSensorSubentryFlowHandler()
    reconf.hass = hass
    reconf.handler = (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
    reconf.context = {"source": "reconfigure", "subentry_id": "sub_existing"}

    r_form = await reconf.async_step_reconfigure(None)
    assert r_form["type"] == FlowResultType.FORM
    assert r_form["step_id"] == "reconfigure"

    r_err = await reconf.async_step_reconfigure({CONF_WHERE: "1015", CONF_TIMEOUT: 2})
    assert r_err["type"] == FlowResultType.FORM
    assert r_err["errors"] == {CONF_TIMEOUT: "invalid_timeout"}

    # Update name, timeout (60 -> 120), inverted (False -> True)
    with patch.object(hass.config_entries, "async_schedule_reload") as mock_reload:
        r_upd = await reconf.async_step_reconfigure(
            {
                CONF_WHERE: "1015",
                CONF_NAME: "Updated Hallway",
                CONF_TIMEOUT: 120,
                CONF_INVERTED: True,
            }
        )
        assert r_upd["type"] == FlowResultType.ABORT
        assert r_upd["reason"] == "reconfigure_successful"
        mock_reload.assert_called_once_with(entry.entry_id)

    sub_after_upd = entry.subentries["sub_existing"]
    assert sub_after_upd.data[CONF_NAME] == "Updated Hallway"
    assert sub_after_upd.data[CONF_TIMEOUT] == 120
    assert sub_after_upd.data[CONF_INVERTED] is True

    # Clear timeout back to blank -> CONF_TIMEOUT omitted (never stored as 0)
    reconf2 = MotionSensorSubentryFlowHandler()
    reconf2.hass = hass
    reconf2.handler = (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
    reconf2.context = {"source": "reconfigure", "subentry_id": "sub_existing"}
    with patch.object(hass.config_entries, "async_schedule_reload"):
        r_clear = await reconf2.async_step_reconfigure(
            {
                CONF_WHERE: "1015",
                CONF_NAME: "Updated Hallway",
                CONF_TIMEOUT: "",
                CONF_INVERTED: False,
            }
        )
        assert r_clear["type"] == FlowResultType.ABORT
        assert r_clear["reason"] == "reconfigure_successful"
    assert CONF_TIMEOUT not in entry.subentries["sub_existing"].data
    assert entry.subentries["sub_existing"].data[CONF_INVERTED] is False


@pytest.mark.asyncio
async def test_motion_sensor_subentry_flow_via_real_subentries_flow_manager(
    hass: HomeAssistant,
    enable_custom_integrations: None,
) -> None:
    """F1: exercise MotionSensorSubentryFlowHandler through real subentries.async_init/async_configure."""
    entry = _mock_entry(hass, _mock_gateway("00:03:50:11:58:20"))

    with patch.object(hass.config_entries, "async_schedule_reload") as mock_reload:
        # 1. Add subentry with explicit timeout=60 and inverted=True via real SubentriesFlowManager
        init_full = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR),
            context={"source": "user"},
        )
        assert init_full["type"] == FlowResultType.FORM
        assert init_full["step_id"] == "user"

        # NumberSelector rejects out-of-range (< 5.0) and non-numeric strings/None at schema layer
        with pytest.raises(InvalidData) as exc_small:
            await hass.config_entries.subentries.async_configure(
                init_full["flow_id"],
                {CONF_WHERE: "1015", CONF_TIMEOUT: 2},
            )
        assert CONF_TIMEOUT in exc_small.value.schema_errors
        with pytest.raises(InvalidData) as exc_empty:
            await hass.config_entries.subentries.async_configure(
                init_full["flow_id"],
                {CONF_WHERE: "1015", CONF_TIMEOUT: ""},
            )
        assert CONF_TIMEOUT in exc_empty.value.schema_errors

        # Fractional float inside [5.0, 3600.0] reaches _validate_and_clean -> translated invalid_timeout
        frac_res = await hass.config_entries.subentries.async_configure(
            init_full["flow_id"],
            {CONF_WHERE: "1015", CONF_TIMEOUT: 12.5},
        )
        assert frac_res["type"] == FlowResultType.FORM
        assert frac_res["errors"] == {CONF_TIMEOUT: "invalid_timeout"}

        created_full = await hass.config_entries.subentries.async_configure(
            init_full["flow_id"],
            {
                CONF_WHERE: "1015",
                CONF_NAME: "Hallway PIR",
                CONF_TIMEOUT: 60,
                CONF_INVERTED: True,
            },
        )
        assert created_full["type"] == FlowResultType.CREATE_ENTRY
        sub_id = next(iter(entry.subentries))
        assert entry.subentries[sub_id].data == {
            CONF_WHO: "1",
            CONF_WHERE: "1015",
            CONF_NAME: "Hallway PIR",
            CONF_TIMEOUT: 60,
            CONF_INVERTED: True,
        }

        # 2. Add minimal subentry omitting CONF_TIMEOUT (matching ha-selector-number cleared value)
        init_min = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR),
            context={"source": "user"},
        )
        created_min = await hass.config_entries.subentries.async_configure(
            init_min["flow_id"],
            {CONF_WHERE: "0004"},
        )
        assert created_min["type"] == FlowResultType.CREATE_ENTRY
        min_sub = next(
            s for sid, s in entry.subentries.items() if sid != sub_id
        )
        assert min_sub.data == {
            CONF_WHO: "1",
            CONF_WHERE: "04",
            CONF_INVERTED: False,
        }
        assert CONF_TIMEOUT not in min_sub.data

        # 3. Reconfigure sub_id via real SubentriesFlowManager and clear timeout by omitting CONF_TIMEOUT
        reconf_init = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR),
            context={"source": "reconfigure", "subentry_id": sub_id},
        )
        assert reconf_init["type"] == FlowResultType.FORM
        assert reconf_init["step_id"] == "reconfigure"

        reconf_done = await hass.config_entries.subentries.async_configure(
            reconf_init["flow_id"],
            {
                CONF_WHERE: "1015",
                CONF_NAME: "Hallway PIR",
                CONF_INVERTED: False,
            },
        )
        assert reconf_done["type"] == FlowResultType.ABORT
        assert reconf_done["reason"] == "reconfigure_successful"
        assert CONF_TIMEOUT not in entry.subentries[sub_id].data
        assert entry.subentries[sub_id].data[CONF_INVERTED] is False
        assert mock_reload.call_count == 3


@pytest.mark.asyncio
async def test_motion_sensor_subentry_flow_all_error_paths(
    hass: HomeAssistant,
) -> None:
    """Cover every error key & placeholder in MotionSensorSubentryFlowHandler."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        options={CONF_IGNORED_ADDRESSES: ["1:1011"]},
        platforms={
            "binary_sensor": {
                "yaml_motion": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1010",
                    CONF_NAME: "YAML Motion",
                },
                "sub_runtime_stale": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1008",
                    CONF_NAME: "Stale Subentry Runtime",
                    "subentry_id": "deleted_sub",
                },
                "yaml_corrupt": {CONF_WHO: "1", CONF_WHERE: "0", CONF_NAME: "Corrupt"},
                "contact_25": {CONF_WHO: "25", CONF_WHERE: "31", CONF_NAME: "Door"},
            }
        },
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1015",
                "title": "Existing 1015",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1015"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_corrupt",
                "title": "Corrupt",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "0"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_expose_1012",
                "title": "Expose 1012",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1012"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_expose_who4",
                "title": "Expose WHO4",
                "unique_id": None,
                "data": {CONF_WHO: "4", CONF_WHERE: "1"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_EXPOSE,
                "subentry_id": "sub_expose_corrupt",
                "title": "Expose Corrupt",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "0"},
            },
            {
                "subentry_type": "other",
                "subentry_id": "sub_other",
                "title": "Other",
                "unique_id": None,
                "data": {},
            },
        ],
    )

    flow = MotionSensorSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
    flow.context = {"source": "user"}

    # 1. where_required
    assert (await flow.async_step_user({CONF_WHERE: ""}))["errors"] == {
        CONF_WHERE: "where_required"
    }
    assert (await flow.async_step_user({CONF_WHERE: True}))["errors"] == {
        CONF_WHERE: "where_required"
    }

    # 2. invalid_where_apl
    assert (await flow.async_step_user({CONF_WHERE: "abc"}))["errors"] == {
        CONF_WHERE: "invalid_where_apl"
    }

    # 3. invalid_where_group_or_scope
    for scope in ("#1", "0", "00", "1", "100"):
        assert (await flow.async_step_user({CONF_WHERE: scope}))["errors"] == {
            CONF_WHERE: "invalid_where_group_or_scope"
        }

    # 4. invalid_where_interface (bad suffix & conflicting bus interface)
    assert (await flow.async_step_user({CONF_WHERE: "1015#4#10"}))["errors"] == {
        CONF_WHERE: "invalid_where_interface"
    }
    assert (
        await flow.async_step_user({CONF_WHERE: "1015#4#02", CONF_BUS_INTERFACE: "03"})
    )["errors"] == {CONF_WHERE: "invalid_where_interface"}

    # 5. invalid_where_pl_zero
    res_pl0 = await flow.async_step_user({CONF_WHERE: "20"})
    assert res_pl0["errors"] == {CONF_WHERE: "invalid_where_pl_zero"}
    assert res_pl0["description_placeholders"] == {"raw": "20"}

    # 6. invalid_where_use_2_digits
    res_2d = await flow.async_step_user({CONF_WHERE: "0203"})
    assert res_2d["errors"] == {CONF_WHERE: "invalid_where_use_2_digits"}
    assert res_2d["description_placeholders"] == {
        "raw": "0203",
        "suggested": "23",
        "area": "2",
        "point": "3",
    }

    # 7. invalid_where_use_4_digits
    res_4d = await flow.async_step_user({CONF_WHERE: "101"})
    assert res_4d["errors"] == {CONF_WHERE: "invalid_where_use_4_digits"}
    assert res_4d["description_placeholders"] == {
        "raw": "101",
        "suggested": "1001",
        "area": "10",
        "point": "1",
    }

    # 8. invalid_where_apl_range
    res_rng = await flow.async_step_user({CONF_WHERE: "1016"})
    assert res_rng["errors"] == {CONF_WHERE: "invalid_where_apl_range"}
    assert res_rng["description_placeholders"] == {"raw": "1016"}

    # 9. invalid_timeout
    for bad_t in (4, 3601, True, "abc", 12.5):
        assert (
            await flow.async_step_user({CONF_WHERE: "1009", CONF_TIMEOUT: bad_t})
        )["errors"] == {CONF_TIMEOUT: "invalid_timeout"}

    # 10. address_ignored
    assert (await flow.async_step_user({CONF_WHERE: "1011"}))["errors"] == {
        CONF_WHERE: "address_ignored"
    }

    # 11. address_exposed (both SUBENTRY_TYPE_EXPOSE and is_exposed_on_bus)
    assert (await flow.async_step_user({CONF_WHERE: "1012"}))["errors"] == {
        CONF_WHERE: "address_exposed"
    }
    with patch(
        "custom_components.myhome.config_flow_motion_sensor.is_exposed_on_bus",
        return_value=True,
    ):
        assert (await flow.async_step_user({CONF_WHERE: "1009"}))["errors"] == {
            CONF_WHERE: "address_exposed"
        }

    # 12. already_configured (duplicate subentry AND duplicate YAML; stale deleted subentry allowed)
    assert (await flow.async_step_user({CONF_WHERE: "1015"}))["errors"] == {
        "base": "already_configured"
    }
    assert (await flow.async_step_user({CONF_WHERE: "1010"}))["errors"] == {
        "base": "already_configured"
    }
    with patch.object(hass.config_entries, "async_schedule_reload"):
        res_readd = await flow.async_step_user({CONF_WHERE: "1008"})
        assert res_readd["type"] == FlowResultType.CREATE_ENTRY


@pytest.mark.asyncio
async def test_motion_sensor_subentry_upgrades_bus_discovered_entity_and_prunes_moved(
    hass: HomeAssistant,
) -> None:
    """Verify bus-discovered upgrade without duplication, symbolic YAML upgrade, and moved subentry pruning."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        platforms={
            "binary_sensor": {
                "hallway_yaml": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1014",
                    CONF_NAME: "Hallway YAML",
                    CONF_TIMEOUT: 90,
                    CONF_INVERTED: True,
                }
            }
        },
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1015",
                "title": "Upgraded PIR (WHO 1 / WHERE 1015)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1015",
                    CONF_NAME: "Upgraded PIR",
                    CONF_TIMEOUT: 60,
                    CONF_INVERTED: True,
                },
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_moved",
                "title": "Moved PIR (WHO 1 / WHERE 1013)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1013",
                    CONF_NAME: "Moved PIR",
                    CONF_TIMEOUT: 45,
                },
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_temp_invalid",
                "title": "Invalid Sub",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "0"},
            },
        ],
    )

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    # Pre-existing bus-discovered sensor at 1015 (config_subentry_id=None)
    bus_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-1015")},
        name="Motion Sensor 1015",
    )
    bus_reg_1015 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1015-motion",
        config_entry=entry,
        device_id=bus_dev.id,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # Pre-existing bus-discovered sensor at 1014 (upgraded via symbolic YAML hallway_yaml)
    bus_reg_1014 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1014-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # Pre-existing standalone bus-discovered sensor at 1011 (must remain intact)
    bus_reg_1011 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1011-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # Stale row left behind when sub_moved moved from 1012 -> 1013 (must be pruned!)
    stale_moved_1012 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1-1012-motion",
        config_entry=entry,
        config_subentry_id="sub_moved",
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # Row belonging to a temporarily invalid subentry (must be preserved!)
    preserved_invalid = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1-1009-motion",
        config_entry=entry,
        config_subentry_id="sub_temp_invalid",
        original_device_class=BinarySensorDeviceClass.MOTION,
    )

    # Also verify UI flow allows creating a subentry over bus-discovered 1011
    flow = MotionSensorSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
    flow.context = {"source": "user"}
    with patch.object(hass.config_entries, "async_schedule_reload"):
        res_upgrade_bus = await flow.async_step_user(
            {CONF_WHERE: "1011", CONF_TIMEOUT: 30}
        )
        assert res_upgrade_bus["type"] == FlowResultType.CREATE_ENTRY

    added: list[MyHOMEMotionSensor] = []
    subentry_links: dict[str, str | None] = {}

    def _add_bs(
        entities: list[Any],
        update_before_add: bool = False,
        *,
        config_subentry_id: str | None = None,
    ) -> None:
        for ent in entities:
            added.append(ent)
            subentry_links[str(ent.unique_id)] = config_subentry_id

    await binary_sensor_setup_entry(hass, entry, _add_bs)  # type: ignore[arg-type]

    by_where = {e._where: e for e in added if isinstance(e, MyHOMEMotionSensor)}
    assert set(by_where) == {"1015", "1014", "1011", "1013", "1009"}
    assert len(added) == 5  # ZERO duplicates!

    # 1015 upgraded in place: preserved unique_id, applied subentry timeout/inverted,
    # kept on parent entry (config_subentry_id=None) so shared WHO=1 devices never collide
    assert by_where["1015"].unique_id == bus_reg_1015.unique_id
    assert by_where["1015"]._timeout_override == timedelta(seconds=60)
    assert by_where["1015"]._inverted is True
    assert by_where["1015"]._motion_subentry_id == "sub_1015"
    assert subentry_links[bus_reg_1015.unique_id] is None

    # 1014 upgraded via symbolic YAML: preserved unique_id, applied timeout=90, no subentry_id
    assert by_where["1014"].unique_id == bus_reg_1014.unique_id
    assert by_where["1014"]._timeout_override == timedelta(seconds=90)
    assert by_where["1014"]._inverted is True
    assert subentry_links[bus_reg_1014.unique_id] is None

    # 1011 untouched bus-discovered row
    assert by_where["1011"].unique_id == bus_reg_1011.unique_id
    assert subentry_links[bus_reg_1011.unique_id] is None

    # Moved subentry: old 1012 pruned, new 1013 created on parent entry with metadata sub_moved
    assert ent_reg.async_get(stale_moved_1012.entity_id) is None
    assert by_where["1013"]._timeout_override == timedelta(seconds=45)
    assert by_where["1013"]._motion_subentry_id == "sub_moved"
    assert subentry_links[str(by_where["1013"].unique_id)] is None

    # Temporarily invalid subentry row preserved
    assert ent_reg.async_get(preserved_invalid.entity_id) is not None


# ---------------------------------------------------------------------------
# 3. MyHOMEMotionSensor timeout override precedence & state machine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_motion_sensor_timeout_override_precedence_dim7_what39_and_no_adapt(
    hass: HomeAssistant,
) -> None:
    """Explicit timeout override beats Dim 7, 600 s safety hold, and 303 s fallback with no +3 s grace."""
    sensor = _make_motion_sensor(hass, where="1015", timeout=45, subentry_id="sub_1015")
    assert sensor._timeout_override == timedelta(seconds=45)
    assert sensor._effective_timeout == timedelta(seconds=45)
    assert sensor.extra_state_attributes["Timeout"] == 45.0
    assert "Device timeout" not in sensor.extra_state_attributes
    assert sensor.is_on is False

    # WHAT 34 starts motion with exact 45 s timer (no +3 s grace)
    t0 = dt_util.utcnow()
    sensor.handle_event(OWNEvent.parse("*1*34*1015##"))
    assert sensor.is_on is True
    assert sensor._timeout_unsub is not None
    orig_unsub = sensor._timeout_unsub

    # Dim 7 (*#1*0*7*0*0*30##) arrives while override timer is active:
    # exposes Device timeout=30.0, keeps Timeout=45.0, does NOT alter/reschedule active timer!
    sensor.handle_event(OWNEvent.parse("*#1*0*7*0*0*30##"))
    assert sensor.extra_state_attributes["Device timeout"] == 30.0
    assert sensor.extra_state_attributes["Timeout"] == 45.0
    assert sensor._effective_timeout == timedelta(seconds=45)
    assert sensor._timeout_unsub is orig_unsub

    # Still ON at 35 s (beats Dim 7 30 s + 3 s grace) and at 44.5 s
    async_fire_time_changed_exact(hass, t0 + timedelta(seconds=35))
    await hass.async_block_till_done()
    assert sensor.is_on is True

    async_fire_time_changed_exact(hass, t0 + timedelta(seconds=44.5))
    await hass.async_block_till_done()
    assert sensor.is_on is True

    # Clears at exact 45 s (no +3 s grace!)
    async_fire_time_changed_exact(hass, t0 + timedelta(seconds=45.1))
    await hass.async_block_till_done()
    assert sensor.is_on is False
    assert sensor._timeout_unsub is None
    assert sensor._cleared_by_timeout_at is not None

    # Rapid post-clear retrigger MUST NOT adapt timeout or re-query Dim 7
    sensor._last_motion_at = sensor._cleared_by_timeout_at - timedelta(seconds=120)
    sensor._gateway_handler.send_status_request.reset_mock()
    sensor._maybe_adapt_stale_timeout(sensor._cleared_by_timeout_at + timedelta(seconds=5))
    assert sensor.extra_state_attributes["Timeout"] == 45.0
    assert sensor._gateway_handler.send_status_request.call_count == 0

    # Longer Dim 7 (120 s) also loses to explicit 45 s override
    sensor.handle_event(OWNEvent.parse("*#1*0*7*0*2*0##"))
    assert sensor.extra_state_attributes["Device timeout"] == 120.0
    assert sensor.extra_state_attributes["Timeout"] == 45.0
    assert sensor._effective_timeout == timedelta(seconds=45)

    # WHAT 39 still clears immediately and cancels the timer
    sensor.handle_event(OWNEvent.parse("*1*34*1015##"))
    assert sensor.is_on is True
    assert sensor._timeout_unsub is not None
    sensor.handle_event(OWNEvent.parse("*1*39*1015##"))
    assert sensor.is_on is False
    assert sensor._timeout_unsub is None
    assert sensor.extra_state_attributes["Supports motion end"] is True

    # Subsequent WHAT 34 STILL uses 45 s override (wins over 600 s MOTION_END_SAFETY_TIMEOUT!)
    assert sensor._effective_timeout == timedelta(seconds=45)
    t1 = dt_util.utcnow()
    sensor.handle_event(OWNEvent.parse("*1*34*1015##"))
    assert sensor.is_on is True
    async_fire_time_changed_exact(hass, t1 + timedelta(seconds=45.1))
    await hass.async_block_till_done()
    assert sensor.is_on is False


@pytest.mark.asyncio
async def test_motion_sensor_timeout_override_restore_and_inverted(
    hass: HomeAssistant,
) -> None:
    """Verify RestoreEntity remaining-hold calculation and inverted=True with timeout override."""
    # 1. Restore active non-inverted sensor with Supports motion end=True: 30 s elapsed of 45 s -> 15 s left
    s_rem = _make_motion_sensor(hass, where="1015", timeout=45)
    now = dt_util.utcnow()
    restored_active = SimpleNamespace(
        state=STATE_ON,
        last_updated=now - timedelta(seconds=30),
        attributes={"Supports motion end": True},
    )
    await s_rem.async_restore_last_state(restored_active)
    assert s_rem.is_on is True
    assert s_rem._supports_motion_end is True
    assert s_rem._timeout_unsub is not None
    async_fire_time_changed_exact(hass, now + timedelta(seconds=15.1))
    await hass.async_block_till_done()
    assert s_rem.is_on is False

    # 2. Restore expired non-inverted sensor (50 s > 45 s override, even with Supports motion end=True)
    s_exp = _make_motion_sensor(hass, where="1015", timeout=45)
    restored_expired = SimpleNamespace(
        state=STATE_ON,
        last_updated=dt_util.utcnow() - timedelta(seconds=50),
        attributes={"Supports motion end": True},
    )
    await s_exp.async_restore_last_state(restored_expired)
    assert s_exp.is_on is False
    assert s_exp._timeout_unsub is None

    # 3. Inverted sensor: initial idle True, WHAT 34 -> False, WHAT 39 -> True, timer expiry -> True
    s_inv = _make_motion_sensor(hass, where="1015", inverted=True, timeout=45)
    assert s_inv.is_on is True

    s_inv.handle_event(OWNEvent.parse("*1*34*1015##"))
    assert s_inv.is_on is False
    assert s_inv._timeout_unsub is not None

    s_inv.handle_event(OWNEvent.parse("*1*39*1015##"))
    assert s_inv.is_on is True
    assert s_inv._timeout_unsub is None

    t_inv = dt_util.utcnow()
    s_inv.handle_event(OWNEvent.parse("*1*34*1015##"))
    assert s_inv.is_on is False
    async_fire_time_changed_exact(hass, t_inv + timedelta(seconds=45.1))
    await hass.async_block_till_done()
    assert s_inv.is_on is True

    # 4. Inverted RestoreEntity: active STATE_OFF 20 s ago -> clears to True after 25 s; 50 s ago -> immediate True
    s_inv_rem = _make_motion_sensor(hass, where="1015", inverted=True, timeout=45)
    t_rest = dt_util.utcnow()
    await s_inv_rem.async_restore_last_state(
        SimpleNamespace(
            state=STATE_OFF,
            last_updated=t_rest - timedelta(seconds=20),
            attributes={"Supports motion end": True},
        )
    )
    assert s_inv_rem.is_on is False
    assert s_inv_rem._timeout_unsub is not None
    async_fire_time_changed_exact(hass, t_rest + timedelta(seconds=25.1))
    await hass.async_block_till_done()
    assert s_inv_rem.is_on is True

    s_inv_exp = _make_motion_sensor(hass, where="1015", inverted=True, timeout=45)
    await s_inv_exp.async_restore_last_state(
        SimpleNamespace(
            state=STATE_OFF,
            last_updated=dt_util.utcnow() - timedelta(seconds=50),
            attributes={"Supports motion end": True},
        )
    )
    assert s_inv_exp.is_on is True

    # 5. Polarity toggle via RestoreEntity.extra_restore_state_data (RestoredExtraData, no public "Inverted" attr):
    # (a) Idle inverted=True (state="on", extra inverted=True) toggled to inverted=False -> idle "off", NO timer!
    s_toggle_idle_to_normal = _make_motion_sensor(
        hass, where="1015", inverted=False, timeout=60
    )
    assert "Inverted" not in s_toggle_idle_to_normal.extra_state_attributes
    assert s_toggle_idle_to_normal.extra_restore_state_data.as_dict() == {
        "inverted": False,
        "timeout": DEFAULT_MOTION_TIMEOUT.total_seconds(),
    }
    s_toggle_idle_to_normal.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData({"inverted": True, "timeout": 303.0})
    )
    await s_toggle_idle_to_normal.async_restore_last_state(
        SimpleNamespace(
            state=STATE_ON,
            last_updated=dt_util.utcnow() - timedelta(seconds=15),
            attributes={"Timeout": 60.0},
        )
    )
    assert s_toggle_idle_to_normal.is_on is False
    assert s_toggle_idle_to_normal._timeout_unsub is None

    # (b) Idle inverted=False (state="off", extra inverted=False) toggled to inverted=True -> idle "on", NO timer!
    s_toggle_idle_to_inv = _make_motion_sensor(
        hass, where="1015", inverted=True, timeout=60
    )
    assert "Inverted" not in s_toggle_idle_to_inv.extra_state_attributes
    assert s_toggle_idle_to_inv.extra_restore_state_data.as_dict() == {
        "inverted": True,
        "timeout": DEFAULT_MOTION_TIMEOUT.total_seconds(),
    }
    s_toggle_idle_to_inv.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData({"inverted": False, "timeout": 303.0})
    )
    await s_toggle_idle_to_inv.async_restore_last_state(
        SimpleNamespace(
            state=STATE_OFF,
            last_updated=dt_util.utcnow() - timedelta(seconds=15),
            attributes={"Timeout": 60.0},
        )
    )
    assert s_toggle_idle_to_inv.is_on is True
    assert s_toggle_idle_to_inv._timeout_unsub is None

    # (c) Mid-motion inverted=False (state="on", extra inverted=False at t-15s) toggled to inverted=True:
    # stays active under new polarity ("off") for remaining 45s, then clears to idle ("on")!
    t_mid1 = dt_util.utcnow()
    s_toggle_active_to_inv = _make_motion_sensor(
        hass, where="1015", inverted=True, timeout=60
    )
    s_toggle_active_to_inv.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData({"inverted": False})
    )
    await s_toggle_active_to_inv.async_restore_last_state(
        SimpleNamespace(
            state=STATE_ON,
            last_updated=t_mid1 - timedelta(seconds=15),
            attributes={"Timeout": 60.0},
        )
    )
    assert s_toggle_active_to_inv.is_on is False
    assert s_toggle_active_to_inv._timeout_unsub is not None
    async_fire_time_changed_exact(hass, t_mid1 + timedelta(seconds=45.1))
    await hass.async_block_till_done()
    assert s_toggle_active_to_inv.is_on is True

    # (d) Mid-motion inverted=True (state="off", extra inverted=True at t-15s) toggled to inverted=False:
    # stays active under new polarity ("on") for remaining 45s, then clears to idle ("off")!
    t_mid2 = dt_util.utcnow()
    s_toggle_active_to_norm = _make_motion_sensor(
        hass, where="1015", inverted=False, timeout=60
    )
    s_toggle_active_to_norm.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData({"inverted": True})
    )
    await s_toggle_active_to_norm.async_restore_last_state(
        SimpleNamespace(
            state=STATE_OFF,
            last_updated=t_mid2 - timedelta(seconds=15),
            attributes={"Timeout": 60.0},
        )
    )
    assert s_toggle_active_to_norm.is_on is True
    assert s_toggle_active_to_norm._timeout_unsub is not None
    async_fire_time_changed_exact(hass, t_mid2 + timedelta(seconds=45.1))
    await hass.async_block_till_done()
    assert s_toggle_active_to_norm.is_on is False

    # 6. Learned Dim 7 + 3s Timeout restored (both fallback attributes["Timeout"] when extra_data=None
    #    and unbound entity_id="" path) + F422 "Int" via extra_where_attributes
    t_learn = dt_util.utcnow()
    s_learned = _make_motion_sensor(hass, where="41#4#02", inverted=False, timeout=None)
    assert s_learned.extra_state_attributes == {
        "A": "4",
        "PL": "1",
        "Int": "02",
        "Timeout": DEFAULT_MOTION_TIMEOUT.total_seconds(),
        "Sensitivity": "medium",
    }
    await s_learned.async_restore_last_state(
        SimpleNamespace(
            state=STATE_ON,
            last_updated=t_learn - timedelta(seconds=400),
            attributes={"Timeout": 603.0},
        )
    )
    assert s_learned._timeout == timedelta(seconds=603.0)
    assert s_learned.extra_state_attributes["Timeout"] == 603.0
    assert s_learned.is_on is True
    assert s_learned._timeout_unsub is not None
    async_fire_time_changed_exact(hass, t_learn + timedelta(seconds=203.1))
    await hass.async_block_till_done()
    assert s_learned.is_on is False

    s_unbound = _make_motion_sensor(hass, where="1015", inverted=False, timeout=None)
    s_unbound.entity_id = ""
    await s_unbound.async_restore_last_state(
        SimpleNamespace(
            state=STATE_OFF,
            last_updated=t_learn,
            attributes={"Timeout": 48.0},
        )
    )
    assert s_unbound._timeout == timedelta(seconds=48.0)


def test_motion_sensor_default_timeout_parity_without_override(
    hass: HomeAssistant,
) -> None:
    """Verify timeout=None preserves legacy Dim 7 +3 s grace, 303 s default, and 600 s safety hold."""
    sensor = _make_motion_sensor(hass, where="1015", timeout=None)
    assert sensor._timeout_override is None
    assert sensor._effective_timeout == DEFAULT_MOTION_TIMEOUT
    assert sensor.extra_state_attributes["Timeout"] == 303.0
    assert "Device timeout" not in sensor.extra_state_attributes

    sensor.handle_event(OWNEvent.parse("*#1*0*7*0*0*30##"))
    assert sensor._timeout == timedelta(seconds=30) + MOTION_TIMEOUT_GRACE
    assert sensor.extra_state_attributes["Timeout"] == 33.0
    assert "Device timeout" not in sensor.extra_state_attributes

    sensor.handle_event(OWNEvent.parse("*1*39*1015##"))
    assert sensor._effective_timeout == MOTION_END_SAFETY_TIMEOUT


# ---------------------------------------------------------------------------
# 4. Light discovery exclusion & #777 shared-address coexistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("source_mode", ["yaml_symbolic", "subentry"])
async def test_light_discovery_excludes_configured_who1_motion_sensors_and_prunes_ghost(
    hass: HomeAssistant, source_mode: str
) -> None:
    """Configured YAML/subentry WHO=1 motion sensors block light discovery and prune ghost lights."""
    gw = _mock_gateway()
    if source_mode == "yaml_symbolic":
        entry = _mock_entry(
            hass,
            gw,
            platforms={
                "binary_sensor": {
                    "hallway_presence": {
                        CONF_WHO: "1",
                        CONF_WHERE: "1015",
                        CONF_NAME: "Hallway Presence",
                        CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                        CONF_TIMEOUT: 60,
                    }
                }
            },
        )
    else:
        entry = _mock_entry(
            hass,
            gw,
            subentries=[
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": "sub_1015",
                    "title": "Hallway Presence (WHO 1 / WHERE 1015)",
                    "unique_id": None,
                    "data": {
                        CONF_WHO: "1",
                        CONF_WHERE: "1015",
                        CONF_NAME: "Hallway Presence",
                        CONF_TIMEOUT: 60,
                    },
                }
            ],
        )

    # Pre-existing unconfigured ghost light at 1015 must be pruned!
    ent_reg = er.async_get(hass)
    ghost_light = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{MAC}-1015", config_entry=entry
    )

    added_lights: list[Any] = []
    with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
        await light_setup_entry(hass, entry, added_lights.extend)

    assert added_lights == []
    assert ent_reg.async_get(ghost_light.entity_id) is None

    # WHAT 34, WHAT 39, WHAT 0, WHAT 1, and WHERE=0 dims must NEVER propose or create a light!
    for raw in (
        "*1*34*1015##",
        "*1*39*1015##",
        "*1*1*1015##",
        "*1*0*1015##",
        "*#1*0*5*3##",
        "*#1*0*6*0##",
        "*#1*0*7*0*0*30##",
    ):
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(raw))
    await hass.async_block_till_done()
    assert added_lights == []


@pytest.mark.asyncio
async def test_light_coexists_with_configured_motion_sensor_when_explicit_in_yaml(
    hass: HomeAssistant,
) -> None:
    """Explicit light: declaration in myhome.yaml coexists with a configured motion sensor (#777)."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        platforms={
            "light": {
                "hallway_light": {
                    CONF_WHERE: "1015",
                    CONF_NAME: "Hallway Light",
                }
            }
        },
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1015",
                "title": "Hallway Presence (WHO 1 / WHERE 1015)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1015",
                    CONF_NAME: "Hallway Presence",
                    CONF_TIMEOUT: 60,
                },
            }
        ],
    )

    added_lights: list[Any] = []
    added_bs: list[Any] = []
    with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
        await light_setup_entry(hass, entry, added_lights.extend)
    await binary_sensor_setup_entry(hass, entry, added_bs.extend)

    assert [type(e) for e in added_lights] == [MyHOMELight]
    assert added_lights[0]._where == "1015"
    assert [type(e) for e in added_bs] == [MyHOMEMotionSensor]
    assert added_bs[0]._where == "1015"
    assert added_bs[0]._timeout_override == timedelta(seconds=60)


# ---------------------------------------------------------------------------
# 5. E2E HS4659 WHERE=1015 trace replay & all 4 WHERE=0/00 + NACK timings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue_1158_trace_replay_event_before_slow_nack_and_f422_variants(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Timing 1: replay #1158 HS4659 trace (event WHERE=0 before ~2 s NACK), plus 00/00#4#02/MH202 & Gap 4C."""
    trace = _load_trace()
    exchanges = {ex["request_raw"]: ex["event_reply_raw"] for ex in trace["dimension_query_exchanges"]}
    assert exchanges == {
        "*#1*1015*5##": "*#1*0*5*3##",
        "*#1*1015*7##": "*#1*0*7*0*0*30##",
        "*#1*1015*6##": "*#1*0*6*0##",
    }

    gw, pool = _make_pool_gateway(hass)
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1015",
                "title": "Hallway PIR (WHO 1 / WHERE 1015)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1015",
                    CONF_NAME: "Hallway PIR",
                    CONF_TIMEOUT: 60,
                },
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_41_i02",
                "title": "Sub-bus PIR (WHO 1 / WHERE 41#4#02)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "41",
                    CONF_BUS_INTERFACE: "02",
                    CONF_NAME: "Sub-bus PIR",
                },
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_42_i02",
                "title": "MH202 Bare Sub-bus PIR (WHO 1 / WHERE 42#4#02)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "1",
                    CONF_WHERE: "42",
                    CONF_BUS_INTERFACE: "02",
                    CONF_NAME: "MH202 Bare Sub-bus PIR",
                },
            },
        ],
    )

    # Map queries -> event replies: 1015 uses exact #1158 trace WHERE=0; 41#4#02 uses 00#4#02;
    # 42#4#02 uses MH202 bare WHERE=00 (strips #4#02 across all 3 dims!).
    event_replies = {
        **exchanges,
        "*#1*41#4#02*5##": "*#1*00#4#02*5*2##",
        "*#1*41#4#02*7##": "*#1*00#4#02*7*0*1*0##",
        "*#1*41#4#02*6##": "*#1*00#4#02*6*0##",
        "*#1*42#4#02*5##": "*#1*00*5*0##",
        "*#1*42#4#02*7##": "*#1*00*7*0*0*45##",
        "*#1*42#4#02*6##": "*#1*00*6*150##",
    }
    sent_frames: list[str] = []

    clock = [1000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=time.time,
    )

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    async def fake_send(message: Any, is_status_request: bool = False) -> Any:
        assert is_status_request is True
        raw = str(message)
        sent_frames.append(raw)
        reply = event_replies.get(raw)
        if reply is not None:
            await asyncio.sleep(0)
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(reply))
            await asyncio.sleep(0)
        # Simulate normal ~2 s empty-bus NACK
        clock[0] += 2.0
        fake_session.last_error = OWNNackError(f"NACK {raw}", frame=raw, responses=[])
        return None

    fake_session.send = AsyncMock(side_effect=fake_send)

    added_bs: list[MyHOMEMotionSensor] = []
    added_sensors: list[Any] = []
    added_lights: list[Any] = []

    def _add_bs(
        ents: list[Any], update_before_add: bool = False, *, config_subentry_id: str | None = None
    ) -> None:
        for e in ents:
            e.hass = hass
            e.entity_id = f"binary_sensor.motion_{e._where.replace('#', '_')}"
            e.async_write_ha_state = MagicMock()
            e.async_schedule_update_ha_state = MagicMock()
            added_bs.append(e)

    def _add_sensors(ents: list[Any], update_before_add: bool = False) -> None:
        for e in ents:
            e.hass = hass
            if isinstance(e, MyHOMEIlluminanceSensor):
                e.entity_id = f"sensor.lux_{e._where.replace('#', '_')}"
            e.async_write_ha_state = MagicMock()
            e.async_schedule_update_ha_state = MagicMock()
            added_sensors.append(e)

    with (
        caplog.at_level(logging.WARNING, logger="custom_components.myhome"),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
        patch("custom_components.myhome.gateway_sessions.time", fake_time),
        patch("custom_components.myhome.light.async_register_turn_on_timed_service"),
    ):
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            # Setup sensor BEFORE binary_sensor to verify Gap 4C startup Dim 6 probe!
            await sensor_setup_entry(hass, entry, _add_sensors)
            await light_setup_entry(hass, entry, added_lights.extend)
            await binary_sensor_setup_entry(hass, entry, _add_bs)  # type: ignore[arg-type]

            for mot in added_bs:
                await mot.async_added_to_hass()

            await hass.async_block_till_done(wait_background_tasks=True)
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            await hass.async_block_till_done()

            # Replay WHAT 34 and WHAT 39 from the trace fixture
            motion_frames = [
                f["raw"]
                for f in trace["frames"]
                if f["section"] == "2_motion_detection_and_end_of_motion_cycle"
            ]
            assert motion_frames == ["*1*34*1015##", "*1*39*1015##"]
            mot_1015 = next(m for m in added_bs if m._where == "1015")
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(motion_frames[0]))
            assert mot_1015.is_on is True
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(motion_frames[1]))
            assert mot_1015.is_on is False
        finally:
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    # Zero WARNING/ERROR logs from integration/OWNd and zero retries (each query sent strictly once!)
    assert [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(("custom_components.myhome", "OWNd"))
    ] == []
    assert sent_frames.count("*#1*1015*5##") == 1
    assert sent_frames.count("*#1*1015*7##") == 1
    assert sent_frames.count("*#1*1015*6##") == 1  # Gap 4C single probe dedup!
    assert added_lights == []

    by_mot = {m._where: m for m in added_bs}
    assert by_mot["1015"].extra_state_attributes["Sensitivity"] == "very high"
    assert by_mot["1015"].extra_state_attributes["Timeout"] == 60.0
    assert by_mot["1015"].extra_state_attributes["Device timeout"] == 30.0

    assert by_mot["41#4#02"].extra_state_attributes["Sensitivity"] == "high"
    assert by_mot["41#4#02"].extra_state_attributes["Timeout"] == 63.0
    assert by_mot["41#4#02"].extra_state_attributes["Int"] == "02"

    assert by_mot["42#4#02"].extra_state_attributes["Sensitivity"] == "low"
    assert by_mot["42#4#02"].extra_state_attributes["Timeout"] == 48.0

    lux_by_where = {
        s._where: s for s in added_sensors if isinstance(s, MyHOMEIlluminanceSensor)
    }
    assert set(lux_by_where) == {"1015", "41#4#02", "42#4#02"}
    assert lux_by_where["1015"].native_value == 0  # 0 lx explicitly accepted!
    assert lux_by_where["41#4#02"].native_value == 0
    assert lux_by_where["42#4#02"].native_value == 150


@pytest.mark.asyncio
async def test_issue_1158_timing2_immediate_ack_before_event_where0_and_where00(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Timing 2: immediate *#*1## ACK (MH202/MH201/L4686SDK) before ~140-170 ms event WHERE=0/00 reply."""
    gw, pool = _make_pool_gateway(hass)
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1015",
                "title": "Hallway PIR",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
            }
        ],
    )

    event_replies = {
        "*#1*1015*5##": "*#1*0*5*3##",
        "*#1*1015*7##": "*#1*00*7*0*0*30##",
        "*#1*1015*6##": "*#1*0*6*0##",
    }
    pending_tasks: list[asyncio.Task[None]] = []

    async def _deliver_after_ack(raw_reply: str) -> None:
        await asyncio.sleep(0)
        assert pool._recent_acked_dimension_requests
        assert pool.send_buffer.status_paused is True
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(raw_reply))

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    async def fake_send_ack(message: Any, is_status_request: bool = False) -> Any:
        reply = event_replies.get(str(message))
        if reply is not None:
            pending_tasks.append(asyncio.create_task(_deliver_after_ack(reply)))
        return True

    fake_session.send = AsyncMock(side_effect=fake_send_ack)

    added_bs: list[MyHOMEMotionSensor] = []
    added_sensors: list[Any] = []

    def _add_bs(ents: list[Any], update_before_add: bool = False, *, config_subentry_id: str | None = None) -> None:
        for e in ents:
            e.hass = hass
            e.entity_id = f"binary_sensor.motion_{e._where}"
            e.async_write_ha_state = MagicMock()
            added_bs.append(e)

    def _add_sensors(ents: list[Any], update_before_add: bool = False) -> None:
        for e in ents:
            e.hass = hass
            e.async_write_ha_state = MagicMock()
            added_sensors.append(e)

    with (
        caplog.at_level(logging.WARNING, logger="custom_components.myhome"),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            await sensor_setup_entry(hass, entry, _add_sensors)
            await binary_sensor_setup_entry(hass, entry, _add_bs)  # type: ignore[arg-type]
            await added_bs[0].async_added_to_hass()
            await hass.async_block_till_done(wait_background_tasks=True)
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            if pending_tasks:
                await asyncio.gather(*pending_tasks)
            await hass.async_block_till_done()
        finally:
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    assert [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(("custom_components.myhome", "OWNd"))
    ] == []
    assert added_bs[0].extra_state_attributes["Sensitivity"] == "very high"
    assert added_bs[0].extra_state_attributes["Device timeout"] == 30.0
    assert added_bs[0].extra_state_attributes["Timeout"] == 60.0
    lux = [s for s in added_sensors if isinstance(s, MyHOMEIlluminanceSensor)]
    assert len(lux) == 1 and lux[0]._where == "1015" and lux[0].native_value == 0


@pytest.mark.asyncio
async def test_issue_1158_timing3_command_session_where0_before_ack_and_nack_gap4a(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Timing 3 (Gap 4A): command-session WHERE=0 before ACK/NACK, back-to-back dedup, and request_frame isolation."""
    gw, pool = _make_pool_gateway(hass)
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1015",
                "title": "PIR 1015",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1014",
                "title": "PIR 1014",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1014"},
            },
        ],
    )

    # 1015 returns WHERE=0 in OWNNackError.responses before NACK;
    # 1014 returns IDENTICAL *#1*0*5*3## bytes within < 200 ms (tests BusMonitor dedup bypass)
    # and returns Dim 7 in `collected` before ACK!
    nack_replies = {
        "*#1*1015*5##": OWNEvent.parse("*#1*0*5*3##"),
        "*#1*1014*5##": OWNEvent.parse("*#1*0*5*3##"),
        "*#1*1015*7##": OWNEvent.parse("*#1*0*7*0*0*30##"),
        "*#1*1015*6##": OWNEvent.parse("*#1*0*6*0##"),
    }
    ack_replies = {
        "*#1*1014*7##": OWNEvent.parse("*#1*0*7*0*0*45##"),
        "*#1*1014*6##": OWNEvent.parse("*#1*0*6*0##"),
    }

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    async def fake_send_cmd(message: Any, is_status_request: bool = False) -> Any:
        raw = str(message)
        if raw in ack_replies:
            fake_session.last_error = None
            return [ack_replies[raw]]
        resp = nack_replies.get(raw)
        fake_session.last_error = OWNNackError(
            f"NACK {raw}", frame=raw, responses=[resp] if resp is not None else []
        )
        return None

    fake_session.send = AsyncMock(side_effect=fake_send_cmd)

    added_bs: list[MyHOMEMotionSensor] = []
    added_sensors: list[Any] = []

    def _add_bs(ents: list[Any], update_before_add: bool = False, *, config_subentry_id: str | None = None) -> None:
        for e in ents:
            e.hass = hass
            e.entity_id = f"binary_sensor.motion_{e._where}"
            e.async_write_ha_state = MagicMock()
            added_bs.append(e)

    def _add_sensors(ents: list[Any], update_before_add: bool = False) -> None:
        for e in ents:
            e.hass = hass
            e.async_write_ha_state = MagicMock()
            added_sensors.append(e)

    with (
        caplog.at_level(logging.WARNING, logger="custom_components.myhome"),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            await sensor_setup_entry(hass, entry, _add_sensors)
            await binary_sensor_setup_entry(hass, entry, _add_bs)  # type: ignore[arg-type]
            for mot in added_bs:
                await mot.async_added_to_hass()
            await hass.async_block_till_done(wait_background_tasks=True)
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            await hass.async_block_till_done()

            # Synchronous command-session replies must NOT enqueue recent window or pause status
            assert len(pool._recent_acked_dimension_requests) == 0
            assert pool.send_buffer.status_paused is False
        finally:
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    assert [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(("custom_components.myhome", "OWNd"))
    ] == []
    by_mot = {m._where: m for m in added_bs}
    # Both 1015 and 1014 received identical *#1*0*5*3## bytes back-to-back within 200 ms!
    assert by_mot["1015"].extra_state_attributes["Sensitivity"] == "very high"
    assert by_mot["1014"].extra_state_attributes["Sensitivity"] == "very high"
    assert by_mot["1015"].extra_state_attributes["Device timeout"] == 30.0
    assert by_mot["1015"].extra_state_attributes["Timeout"] == 60.0
    assert by_mot["1014"].extra_state_attributes["Timeout"] == 48.0  # 45 + 3 grace (before ACK)

    lux_by_where = {
        s._where: s for s in added_sensors if isinstance(s, MyHOMEIlluminanceSensor)
    }
    assert lux_by_where["1015"].native_value == 0
    assert lux_by_where["1014"].native_value == 0

    # Mismatched / invalid / broadcast / wrong-interface request_frame must return None
    # and NEVER steal an unrelated in-flight request!
    unrelated = OWNMessage.parse("*#1*52*5##")
    pool._in_flight_messages.append(unrelated)
    for bad_req, iface in (
        ("*#1*1015*7##", None),  # wrong dimension
        ("*1*1*1015##", None),  # action, not dimension request
        ("*#1*0*5##", None),  # broadcast
        ("*#1*00*5##", None),  # broadcast 00
        ("*#1*#1*5##", None),  # group
        ("*#1*1*5##", None),  # area
        ("*#1*41#4#02*5##", "03"),  # wrong F422 interface
        ("*#1*1015*5##", "02"),  # interface on local request
        ("not_a_frame", None),
        ("", None),
    ):
        assert (
            pool.claim_in_flight_dimension_where(
                1, 5, interface=iface, request_frame=bad_req
            )
            is None
        )
    assert unrelated in pool._in_flight_messages


@pytest.mark.asyncio
async def test_issue_1158_timing4_fast_nack_window_slow_nack_zero_delay_and_silent_unused_gap4b(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Timing 4 (Gap 4B): fast NACK (<0.75 s) opens remaining window; slow NACK (~2 s) adds 0 s; silent unused NACK clean."""
    gw, pool = _make_pool_gateway(hass)
    entry = _mock_entry(
        hass,
        gw,
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1015",
                "title": "Fast-NACK PIR",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1013",
                "title": "Silent Unused PIR",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1013", CONF_TIMEOUT: 30},
            },
        ],
    )

    clock = [5000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=time.time,
    )
    observed_holds: list[float] = []
    orig_pause = pool.send_buffer.pause_status

    def _spy_pause(seconds: float) -> None:
        observed_holds.append(seconds)
        orig_pause(seconds)

    pool.send_buffer.pause_status = _spy_pause  # type: ignore[method-assign]

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None
    attempts: dict[str, int] = {}

    async def fake_send(message: Any, is_status_request: bool = False) -> Any:
        assert is_status_request is True
        raw = str(message)
        attempts[raw] = attempts.get(raw, 0) + 1
        if raw == "*#1*1015*5##":
            # Fast NACK in 0.15 s (< 0.75 s) before ~160 ms event reply!
            clock[0] += 0.15
        else:
            # Slow ~2.0 s NACK (>= 0.75 s) -> 0 s extra pause!
            clock[0] += 2.0
        fake_session.last_error = OWNNackError(f"NACK {raw}", frame=raw, responses=[])
        return None

    fake_session.send = AsyncMock(side_effect=fake_send)

    added_bs: list[MyHOMEMotionSensor] = []

    def _add_bs(ents: list[Any], update_before_add: bool = False, *, config_subentry_id: str | None = None) -> None:
        for e in ents:
            e.hass = hass
            e.entity_id = f"binary_sensor.motion_{e._where}"
            e.async_write_ha_state = MagicMock()
            added_bs.append(e)

    with (
        caplog.at_level(logging.WARNING, logger="custom_components.myhome"),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
        patch("custom_components.myhome.gateway_sessions.time", fake_time),
    ):
        await binary_sensor_setup_entry(hass, entry, _add_bs)  # type: ignore[arg-type]
        by_mot = {m._where: m for m in added_bs}

        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            # 1. Fast NACK (0.15 s) -> pauses status for remaining 0.60 + 0.02 = 0.62 s
            fut_fast = await pool.send_status_request(
                OWNCommand.parse("*#1*1015*5##")  # type: ignore[arg-type]
            )
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            assert fut_fast.cancelled()
            assert getattr(fut_fast, "_gateway_nack", False) is True
            assert len(pool._recent_acked_dimension_requests) == 1
            assert pool._recent_acked_dimension_requests[0][0] == 5000.0
            assert len(observed_holds) == 1
            assert abs(observed_holds[0] - 0.62) < 1e-6
            assert pool.send_buffer.status_paused is True

            # Late event-session WHERE=0 reply arrives 50 ms after fast NACK (200 ms after TX)
            clock[0] = 5000.20
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*5*3##"))
            assert by_mot["1015"].extra_state_attributes["Sensitivity"] == "very high"
            assert len(pool._recent_acked_dimension_requests) == 0
            assert pool.send_buffer.status_paused is False  # resumed immediately!

            # 2. Slow NACK (~2.0 s) on silent unused address 1013 -> 0 s pause, 0 retries, 0 warnings
            fut_slow = await pool.send_status_request(
                OWNCommand.parse("*#1*1013*7##")  # type: ignore[arg-type]
            )
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            assert fut_slow.cancelled()
            assert getattr(fut_slow, "_gateway_nack", False) is True
            assert len(pool._recent_acked_dimension_requests) == 0
            assert pool.send_buffer.status_paused is False
            assert len(observed_holds) == 1  # No extra pause on slow NACK!

            # Silent unused sensor 1013 still responds cleanly to WHAT 34 / WHAT 39
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*1013##"))
            assert by_mot["1013"].is_on is True
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*39*1013##"))
            assert by_mot["1013"].is_on is False
        finally:
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    assert attempts == {"*#1*1015*5##": 1, "*#1*1013*7##": 1}  # 0 retries!
    assert [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(("custom_components.myhome", "OWNd"))
    ] == []


@pytest.mark.asyncio
async def test_where0_and_where00_dimension_replies_never_trigger_general_light_events_or_turn_off_lights(
    hass: HomeAssistant,
) -> None:
    """WHERE=0 / 00 / 00#4#IF Dim 5/6/7 replies never fire general/area light events, resyncs, or turn off ON lights."""
    gw = _mock_gateway()
    gw.hass = hass
    gw._schedule_resync = MagicMock()
    gw._is_active_for_who = MagicMock(return_value=True)
    gw.gateway = MagicMock()
    gw.gateway.profile = SimpleNamespace(name="MyHomeServer1")

    entry = _mock_entry(
        hass,
        gw,
        platforms={
            "light": {"11": {CONF_WHERE: "11", CONF_NAME: "Living Room Light"}},
        },
    )

    added_lights: list[MyHOMELight] = []

    def _add_lights(ents: list[Any], update_before_add: bool = False) -> None:
        for e in ents:
            e.hass = hass
            e.entity_id = f"light.light_{e._where}"
            e.async_write_ha_state = MagicMock()
            e.async_schedule_update_ha_state = MagicMock()
            added_lights.append(e)

    with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
        await light_setup_entry(hass, entry, _add_lights)

    assert len(added_lights) == 1
    living_light = added_lights[0]
    # Turn living room light ON via bus event
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*1*11##"))
    assert living_light.is_on is True

    bus_events: list[tuple[str, dict[str, Any]]] = []
    for ev_name in (
        "myhome_general_light_event",
        "myhome_area_light_event",
        "myhome_group_light_event",
    ):
        hass.bus.async_listen(
            ev_name, lambda ev, name=ev_name: bus_events.append((name, dict(ev.data)))
        )

    dispatcher = GatewayEventDispatcher(gw)
    for raw in (
        "*#1*0*5*3##",
        "*#1*0*7*0*0*30##",
        "*#1*0*6*0##",
        "*#1*00*5*3##",
        "*#1*00*7*0*0*30##",
        "*#1*00*6*0##",
        "*#1*00#4#02*6*0##",
    ):
        msg = OWNEvent.parse(raw)
        await dispatcher.process_message(msg)
    await hass.async_block_till_done()

    assert bus_events == []
    assert gw._schedule_resync.call_count == 0
    assert living_light.is_on is True
    assert len(added_lights) == 1


# ---------------------------------------------------------------------------
# 6. Real HA EntityPlatform shared-device ownership, move/delete lifecycle & 100% branch coverage
# ---------------------------------------------------------------------------


def _make_real_platform(
    hass: HomeAssistant, entry: MockConfigEntry, domain: str
) -> EntityPlatform:
    """Create a real Home Assistant EntityPlatform wired to ``entry``."""
    plat = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(f"test.{domain}"),
        domain=domain,
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    plat.config_entry = entry
    return plat


@pytest.mark.asyncio
async def test_real_entity_platform_shared_who1_device_zero_warnings_and_no_deletion(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify real HA EntityPlatform across all 4 shared-device scenarios with 0 frame warnings.

    Covers:
    (a) Fresh motion_sensor subentry + dynamic Dim 6 (0 lx) MyHOMEIlluminanceSensor + reload.
    (b) Upgrading pre-existing bus-discovered WHO=1 device (with existing illuminance sensor).
    (c) Shared #777 YAML light + motion_sensor subentry (both together AND YAML light added later).
    (d) Reconfigure WHERE move (1015 -> 1014) + subentry delete pruning via __init__.py.
    """
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    created_platforms: list[EntityPlatform] = []

    def _plat(entry_obj: MockConfigEntry, domain: str) -> EntityPlatform:
        p = _make_real_platform(hass, entry_obj, domain)
        created_platforms.append(p)
        return p

    try:
        with caplog.at_level(logging.WARNING, logger="homeassistant.helpers.frame"):
            # --- (a) Fresh motion_sensor subentry on unused 1015 + dynamic Dim 6 0 lx + reload ---
            gw_a, pool_a = _make_pool_gateway(hass, MAC)
            entry_a = _mock_entry(
                hass,
                gw_a,
                subentries=[
                    {
                        "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                        "subentry_id": "sub_1015",
                        "title": "Hallway PIR (WHO 1 / WHERE 1015)",
                        "unique_id": None,
                        "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
                    }
                ],
            )
            bs_plat_a = _plat(entry_a, "binary_sensor")
            sens_plat_a = _plat(entry_a, "sensor")
            await binary_sensor_setup_entry(
                hass, entry_a, bs_plat_a._async_schedule_add_entities_for_entry
            )
            await sensor_setup_entry(
                hass, entry_a, sens_plat_a._async_schedule_add_entities_for_entry
            )
            await hass.async_block_till_done()

            # Simulate HS4659 dynamic Dim 6 0 lx reply correlated via in-flight query
            pool_a._in_flight_messages.append(OWNMessage.parse("*#1*1015*6##"))
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*6*0##"))
            await hass.async_block_till_done()

            bs_id_a = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-1015-motion")
            lux_id_a = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-1015-illuminance")
            assert bs_id_a is not None
            assert lux_id_a is not None
            bs_row_a = ent_reg.async_get(bs_id_a)
            lux_row_a = ent_reg.async_get(lux_id_a)
            assert bs_row_a is not None and lux_row_a is not None
            assert bs_row_a.device_id == lux_row_a.device_id
            assert bs_row_a.config_subentry_id is None
            assert lux_row_a.config_subentry_id is None
            dev_a = dev_reg.async_get(bs_row_a.device_id) if bs_row_a.device_id else None
            assert dev_a is not None and dev_a.config_subentry_id is None

            # Simulate reload + adding a #777 YAML light: on the SAME 1015 device later! (Scenario c2)
            entry_a.runtime_data = MyHOMERuntimeData(
                gateway=gw_a,
                platforms={
                    **{p: {} for p in PLATFORMS},
                    "light": {"1-1015": {CONF_WHERE: "1015", CONF_NAME: "Hallway Light"}},
                },
                entities={p: {} for p in PLATFORMS},
            )
            light_plat_a = _plat(entry_a, "light")
            bs_plat_a2 = _plat(entry_a, "binary_sensor")
            sens_plat_a2 = _plat(entry_a, "sensor")
            with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
                await light_setup_entry(
                    hass, entry_a, light_plat_a._async_schedule_add_entities_for_entry
                )
            await binary_sensor_setup_entry(
                hass, entry_a, bs_plat_a2._async_schedule_add_entities_for_entry
            )
            await sensor_setup_entry(
                hass, entry_a, sens_plat_a2._async_schedule_add_entities_for_entry
            )
            await hass.async_block_till_done()

            assert ent_reg.async_get(bs_id_a) is not None
            assert ent_reg.async_get(lux_id_a) is not None
            light_id_a = ent_reg.async_get_entity_id("light", DOMAIN, f"{MAC}-1-1015")
            assert light_id_a is not None
            light_row_a = ent_reg.async_get(light_id_a)
            assert light_row_a is not None and light_row_a.device_id == bs_row_a.device_id

            # --- (b) Upgrading pre-existing bus-discovered device (motion + illuminance) ---
            mac_b = "00:03:50:11:58:02"
            gw_b = _mock_gateway(mac_b)
            entry_b = _mock_entry(
                hass,
                gw_b,
                subentries=[
                    {
                        "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                        "subentry_id": "sub_bus_upgrade",
                        "title": "Upgraded PIR (WHO 1 / WHERE 1015)",
                        "unique_id": None,
                        "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 90, CONF_INVERTED: True},
                    }
                ],
            )
            bus_dev = dev_reg.async_get_or_create(
                config_entry_id=entry_b.entry_id,
                identifiers={(DOMAIN, f"{mac_b}-1-1015")},
                name="Motion Sensor 1015",
            )
            bus_bs = ent_reg.async_get_or_create(
                "binary_sensor",
                DOMAIN,
                f"{mac_b}-1015-motion",
                config_entry=entry_b,
                device_id=bus_dev.id,
                original_device_class=BinarySensorDeviceClass.MOTION,
            )
            bus_lux = ent_reg.async_get_or_create(
                "sensor",
                DOMAIN,
                f"{mac_b}-1015-illuminance",
                config_entry=entry_b,
                device_id=bus_dev.id,
            )
            bs_plat_b = _plat(entry_b, "binary_sensor")
            sens_plat_b = _plat(entry_b, "sensor")
            await binary_sensor_setup_entry(
                hass, entry_b, bs_plat_b._async_schedule_add_entities_for_entry
            )
            await sensor_setup_entry(
                hass, entry_b, sens_plat_b._async_schedule_add_entities_for_entry
            )
            await hass.async_block_till_done()

            bs_entries_b = [
                e
                for e in er.async_entries_for_config_entry(ent_reg, entry_b.entry_id)
                if e.domain == "binary_sensor"
            ]
            assert len(bs_entries_b) == 1
            assert bs_entries_b[0].entity_id == bus_bs.entity_id
            assert ent_reg.async_get(bus_lux.entity_id) is not None

            # Moving sub_bus_upgrade away from bus-discovered 1015 -> 1014 preserves bus_bs!
            reconf_b = MotionSensorSubentryFlowHandler()
            reconf_b.hass = hass
            reconf_b.handler = (entry_b.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
            reconf_b.context = {"source": "reconfigure", "subentry_id": "sub_bus_upgrade"}
            with patch.object(hass.config_entries, "async_schedule_reload"):
                res_move_b = await reconf_b.async_step_reconfigure({CONF_WHERE: "1014"})
                assert res_move_b["type"] == FlowResultType.ABORT
            assert ent_reg.async_get(bus_bs.entity_id) is not None

            # --- (c1) #777 YAML light + motion_sensor subentry created together ---
            mac_c = "00:03:50:11:58:03"
            gw_c = _mock_gateway(mac_c)
            entry_c = _mock_entry(
                hass,
                gw_c,
                platforms={"light": {"1-1015": {CONF_WHERE: "1015", CONF_NAME: "Coexist Light"}}},
                subentries=[
                    {
                        "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                        "subentry_id": "sub_c",
                        "title": "Coexist PIR",
                        "unique_id": None,
                        "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
                    }
                ],
            )
            light_plat_c = _plat(entry_c, "light")
            bs_plat_c = _plat(entry_c, "binary_sensor")
            with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
                await light_setup_entry(
                    hass, entry_c, light_plat_c._async_schedule_add_entities_for_entry
                )
            await binary_sensor_setup_entry(
                hass, entry_c, bs_plat_c._async_schedule_add_entities_for_entry
            )
            await hass.async_block_till_done()
            assert ent_reg.async_get_entity_id("light", DOMAIN, f"{mac_c}-1-1015") is not None
            assert (
                ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac_c}-1-1015-motion")
                is not None
            )

            # --- (d) Reconfiguring a subentry-created unused 1015 -> 1014 prunes old 1015 cleanly ---
            mac_d = "00:03:50:11:58:04"
            gw_d = _mock_gateway(mac_d)
            entry_d = _mock_entry(
                hass,
                gw_d,
                subentries=[
                    {
                        "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                        "subentry_id": "sub_d",
                        "title": "Unused 1015",
                        "unique_id": None,
                        "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 45},
                    },
                    {
                        "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                        "subentry_id": "sub_d_corrupt",
                        "title": "Corrupt",
                        "unique_id": None,
                        "data": {CONF_WHO: "1", CONF_WHERE: "0"},
                    },
                ],
            )
            bs_plat_d = _plat(entry_d, "binary_sensor")
            await binary_sensor_setup_entry(
                hass, entry_d, bs_plat_d._async_schedule_add_entities_for_entry
            )
            await hass.async_block_till_done()
            sub_bs_d = ent_reg.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{mac_d}-1-1015-motion"
            )
            assert sub_bs_d is not None

            reconf_d = MotionSensorSubentryFlowHandler()
            reconf_d.hass = hass
            reconf_d.handler = (entry_d.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
            reconf_d.context = {"source": "reconfigure", "subentry_id": "sub_d"}
            with patch.object(hass.config_entries, "async_schedule_reload"):
                res_d = await reconf_d.async_step_reconfigure({CONF_WHERE: "1014"})
                assert res_d["type"] == FlowResultType.ABORT
            prune_stale_configured_motion_sensors(hass, entry_d, entry_d.runtime_data.platforms)
            assert ent_reg.async_get(sub_bs_d) is None

            # Reconfiguring a corrupt stored subentry (where="0" -> "1012") updates cleanly
            reconf_corrupt_d = MotionSensorSubentryFlowHandler()
            reconf_corrupt_d.hass = hass
            reconf_corrupt_d.handler = (entry_d.entry_id, SUBENTRY_TYPE_MOTION_SENSOR)
            reconf_corrupt_d.context = {"source": "reconfigure", "subentry_id": "sub_d_corrupt"}
            with patch.object(hass.config_entries, "async_schedule_reload"):
                res_cd = await reconf_corrupt_d.async_step_reconfigure({CONF_WHERE: "1012"})
                assert res_cd["type"] == FlowResultType.ABORT
    finally:
        for plat in created_platforms:
            await plat.async_reset()
        await hass.async_block_till_done()

    frame_warnings = [
        r.message
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("homeassistant.helpers.frame")
    ]
    assert frame_warnings == []


@pytest.mark.asyncio
async def test_moved_subentry_light_setup_before_binary_sensor_preserves_real_light_and_skips_sensor_probe(
    hass: HomeAssistant,
) -> None:
    """Blocker #2: light_setup_entry & sensor_setup_entry before binary_sensor_setup_entry skip moved subentry rows."""
    gw = _mock_gateway()
    entry = _mock_entry(
        hass,
        gw,
        options={CONF_MOTION_SUBENTRY_ADDRESSES: ["1015"]},
        platforms={
            "binary_sensor": {
                "door_31": {CONF_WHO: "25", CONF_WHERE: "31", CONF_NAME: "Door"},
                "weird_who1": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1007",
                    CONF_NAME: "Non Motion",
                    CONF_DEVICE_CLASS: BinarySensorDeviceClass.DOOR,
                },
            }
        },
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_1",
                "title": "PIR 1014",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1014"},
            }
        ],
    )
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    stale_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-1015")},
        name="Motion Sensor 1015",
    )
    # Stale binary_sensor + 0 lx companion illuminance row (config_subentry_id=None, matching production!)
    stale_bs = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1-1015-motion",
        config_entry=entry,
        device_id=stale_dev.id,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    stale_lux = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MAC}-1015-illuminance",
        config_entry=entry,
        device_id=stale_dev.id,
    )
    # Pre-existing real discovered light at 1015
    real_light = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{MAC}-1015", config_entry=entry
    )

    added_lights: list[Any] = []
    added_sensors: list[Any] = []
    added_bs: list[Any] = []
    with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
        await light_setup_entry(hass, entry, added_lights.extend)
    await sensor_setup_entry(hass, entry, added_sensors.extend)
    await binary_sensor_setup_entry(hass, entry, added_bs.extend)
    await hass.async_block_till_done(wait_background_tasks=True)

    # Real light at 1015 was NOT pruned and was restored immediately!
    assert ent_reg.async_get(real_light.entity_id) is not None
    assert len(added_lights) == 1 and added_lights[0]._where == "1015"
    # Stale 1015 motion sensor, 0 lx illuminance sensor, and device were ALL pruned before light setup!
    assert ent_reg.async_get(stale_bs.entity_id) is None
    assert ent_reg.async_get(stale_lux.entity_id) is None
    assert dev_reg.async_get(stale_dev.id) is None

    # sensor_setup_entry probed 1014 (active subentry) and NEVER probed stale 1015 or non-motion 1007!
    probed_frames = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert "*#1*1014*6##" in probed_frames
    assert "*#1*1015*6##" not in probed_frames
    assert "*#1*1007*6##" not in probed_frames

    # Also verify a brand-new real light at 1015 discovers on *1*1*1015## when no pre-existing light existed
    mac2 = "00:03:50:11:58:05"
    gw2 = _mock_gateway(mac2)
    entry2 = _mock_entry(
        hass,
        gw2,
        options={CONF_MOTION_SUBENTRY_ADDRESSES: ["1015"]},
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_2",
                "title": "PIR 1014",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1014"},
            }
        ],
    )
    stale_dev2 = dev_reg.async_get_or_create(
        config_entry_id=entry2.entry_id,
        identifiers={(DOMAIN, f"{mac2}-1-1015")},
        name="Motion Sensor 1015",
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac2}-1-1015-motion",
        config_entry=entry2,
        device_id=stale_dev2.id,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{mac2}-1015-illuminance",
        config_entry=entry2,
        device_id=stale_dev2.id,
    )
    added_lights2: list[Any] = []
    with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
        await light_setup_entry(hass, entry2, added_lights2.extend)
    async_dispatcher_send(hass, f"myhome_message_{mac2}", OWNEvent.parse("*1*1*1015##"))
    await hass.async_block_till_done()
    assert len(added_lights2) == 1 and added_lights2[0]._where == "1015"
    assert dev_reg.async_get(stale_dev2.id) is None


@pytest.mark.asyncio
async def test_init_subentry_delete_listener_prunes_motion_sensor_and_reloads(
    hass: HomeAssistant,
    enable_custom_integrations: None,
) -> None:
    """Verify __init__.py _on_config_entry_changed prunes removed motion_sensor subentry before reload."""
    mac = "00:03:50:11:58:06"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac, "host": "192.0.2.106", "port": 20000, "password": "12345"},
        unique_id=mac,
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_del",
                "title": "Delete Me PIR",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1015"},
            }
        ],
    )
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    sub_ent = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac}-1-1015-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )

    with (
        patch(
            "custom_components.myhome.gateway.MyHOMEGatewayHandler.test",
            new_callable=AsyncMock,
            return_value={"Success": True, "Message": None},
        ),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.initial_discovery"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.options[CONF_MOTION_SUBENTRY_ADDRESSES] == ["1015"]

        # Deleting sub_del clears runtime entry and triggers reload; startup reconciliation
        # prunes {mac}-1-1015-motion AFTER load_legacy_myhome_yaml runs on reload!
        hass.config_entries.async_remove_subentry(entry, "sub_del")
        await hass.async_block_till_done()
        assert ent_reg.async_get(sub_ent.entity_id) is None
        assert CONF_MOTION_SUBENTRY_ADDRESSES not in entry.options

        assert await hass.config_entries.async_unload(entry.entry_id) is True
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_l1_l2_l3_subentry_move_delete_offline_yaml_preservation_and_fast_nack_lux_poll(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    enable_custom_integrations: None,
) -> None:
    """E2E regression suite for audit findings L1, L2, L3 (C2 & C3), and fast-NACK illuminance poll deferral."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    def _gw_patches() -> list[Any]:
        return [
            patch(
                "custom_components.myhome.gateway.MyHOMEGatewayHandler.test",
                new_callable=AsyncMock,
                return_value={"Success": True, "Message": None},
            ),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.initial_discovery"),
            patch(
                "custom_components.myhome.gateway.MyHOMEGatewayHandler.send_status_request",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.myhome.gateway.MyHOMEGatewayHandler.is_who_available",
                return_value=True,
            ),
        ]

    # --- 1. L1 (move 1015 -> 1014 AND delete 1014 with 0 lx illuminance) unblocks light discovery ---
    mac_l1 = "00:03:50:11:58:31"
    entry_l1 = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac_l1, "host": "192.0.2.131", "port": 20000, "password": "12345"},
        unique_id=mac_l1,
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_l1",
                "title": "Hallway PIR (WHO 1 / WHERE 1015)",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
            }
        ],
    )
    entry_l1.add_to_hass(hass)
    patches_ok = _gw_patches()
    for p in patches_ok:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry_l1.entry_id) is True
        await hass.async_block_till_done()

        # Simulate HS4659 Dim 6 0 lx reply creating sensor.illuminance_1015 on {mac}-1-1015
        entry_l1.runtime_data.gateway.claim_in_flight_dimension_where = MagicMock(
            return_value="1015"
        )
        async_dispatcher_send(hass, f"myhome_message_{mac_l1}", OWNEvent.parse("*#1*0*6*0##"))
        await hass.async_block_till_done()

        bs_1015 = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac_l1}-1-1015-motion")
        lux_1015 = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac_l1}-1015-illuminance")
        assert bs_1015 is not None and lux_1015 is not None
        dev_1015_id = ent_reg.async_get(bs_1015).device_id  # type: ignore[union-attr]
        assert dev_1015_id is not None and dev_reg.async_get(dev_1015_id) is not None

        # Move sub_l1 1015 -> 1014 via real SubentriesFlowManager -> reloads entry_l1!
        reconf_init = await hass.config_entries.subentries.async_init(
            (entry_l1.entry_id, SUBENTRY_TYPE_MOTION_SENSOR),
            context={"source": "reconfigure", "subentry_id": "sub_l1"},
        )
        reconf_res = await hass.config_entries.subentries.async_configure(
            reconf_init["flow_id"],
            {CONF_WHERE: "1014", CONF_TIMEOUT: 60},
        )
        assert reconf_res["type"] == FlowResultType.ABORT
        await hass.async_block_till_done()

        # L1 verified on move: motion, 0 lx illuminance, AND device {mac}-1-1015 are ALL pruned!
        assert ent_reg.async_get(bs_1015) is None
        assert ent_reg.async_get(lux_1015) is None
        assert dev_reg.async_get(dev_1015_id) is None
        # Real light at vacated 1015 immediately discovers on *1*1*1015##!
        async_dispatcher_send(hass, f"myhome_message_{mac_l1}", OWNEvent.parse("*1*1*1015##"))
        await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("light", DOMAIN, f"{mac_l1}-1-1015") is not None

        # Now create 0 lx illuminance at 1014 and DELETE sub_l1 -> prunes 1014 motion, 0 lx lux, & device!
        entry_l1.runtime_data.gateway.claim_in_flight_dimension_where = MagicMock(
            return_value="1014"
        )
        async_dispatcher_send(hass, f"myhome_message_{mac_l1}", OWNEvent.parse("*#1*0*6*0##"))
        await hass.async_block_till_done()
        bs_1014 = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac_l1}-1-1014-motion")
        lux_1014 = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac_l1}-1014-illuminance")
        assert bs_1014 is not None and lux_1014 is not None
        dev_1014_id = ent_reg.async_get(bs_1014).device_id  # type: ignore[union-attr]
        assert dev_1014_id is not None

        hass.config_entries.async_remove_subentry(entry_l1, "sub_l1")
        await hass.async_block_till_done()
        assert ent_reg.async_get(bs_1014) is None
        assert ent_reg.async_get(lux_1014) is None
        assert dev_reg.async_get(dev_1014_id) is None
        async_dispatcher_send(hass, f"myhome_message_{mac_l1}", OWNEvent.parse("*1*1*1014##"))
        await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("light", DOMAIN, f"{mac_l1}-1-1014") is not None
        assert await hass.config_entries.async_unload(entry_l1.entry_id) is True

        # --- 2. L2: offline / SETUP_RETRY subentry delete cleaned up on next setup ---
        mac_l2 = "00:03:50:11:58:32"
        entry_l2 = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_MAC: mac_l2, "host": "192.0.2.132", "port": 20000, "password": "12345"},
            unique_id=mac_l2,
            subentries_data=[
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": "sub_l2",
                    "title": "Offline PIR (WHO 1 / WHERE 1015)",
                    "unique_id": None,
                    "data": {CONF_WHO: "1", CONF_WHERE: "1015"},
                }
            ],
        )
        entry_l2.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_l2.entry_id) is True
        await hass.async_block_till_done()
        entry_l2.runtime_data.gateway.claim_in_flight_dimension_where = MagicMock(
            return_value="1015"
        )
        async_dispatcher_send(hass, f"myhome_message_{mac_l2}", OWNEvent.parse("*#1*0*6*0##"))
        await hass.async_block_till_done()
        bs_l2 = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac_l2}-1-1015-motion")
        lux_l2 = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac_l2}-1015-illuminance")
        assert bs_l2 is not None and lux_l2 is not None

        # Simulate gateway going unreachable -> reload enters SETUP_RETRY (ConfigEntryNotReady)!
        with patch(
            "custom_components.myhome.gateway.MyHOMEGatewayHandler.test",
            new_callable=AsyncMock,
            side_effect=ConnectionError("offline"),
        ):
            await hass.config_entries.async_reload(entry_l2.entry_id)
            await hass.async_block_till_done()
        assert entry_l2.state is ConfigEntryState.SETUP_RETRY
        assert getattr(entry_l2, "runtime_data", None) is None

        # Delete subentry while in SETUP_RETRY (no _on_config_entry_changed listener active!)
        hass.config_entries.async_remove_subentry(entry_l2, "sub_l2")
        await hass.async_block_till_done()

        # Gateway recovers -> reload from SETUP_RETRY reconciles and prunes zombie motion & 0 lx illuminance!
        assert await hass.config_entries.async_reload(entry_l2.entry_id) is True
        await hass.async_block_till_done()
        assert ent_reg.async_get(bs_l2) is None
        assert ent_reg.async_get(lux_l2) is None
        assert CONF_MOTION_SUBENTRY_ADDRESSES not in entry_l2.options
        assert await hass.config_entries.async_unload(entry_l2.entry_id) is True

        # --- 3. L3 (C2: pre-delete YAML edit preserves DeviceEntry area_id/name_by_user/labels;
        #            C3: unloaded reconfigure move while YAML defines 1015 preserves YAML entity) ---
        mac_l3 = "00:03:50:11:58:33"
        yaml_l3 = tmp_path / "myhome_l3.yaml"
        yaml_l3.write_text("", encoding="utf-8")
        entry_l3 = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_MAC: mac_l3, "host": "192.0.2.133", "port": 20000, "password": "12345"},
            options={"file_path": str(yaml_l3)},
            unique_id=mac_l3,
            subentries_data=[
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": "sub_l3",
                    "title": "Hallway Subentry (WHO 1 / WHERE 1015)",
                    "unique_id": None,
                    "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 45},
                }
            ],
        )
        entry_l3.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_l3.entry_id) is True
        await hass.async_block_till_done()

        bs_l3_eid = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac_l3}-1-1015-motion")
        assert bs_l3_eid is not None
        bs_l3_row = ent_reg.async_get(bs_l3_eid)
        assert bs_l3_row is not None and bs_l3_row.device_id is not None
        orig_dev_id = bs_l3_row.device_id
        hallway_area = ar.async_get(hass).async_create("Hallway")
        security_label = lr.async_get(hass).async_create("Security")
        dev_reg.async_update_device(
            orig_dev_id,
            area_id=hallway_area.id,
            name_by_user="Custom Hallway PIR",
            labels={security_label.label_id},
        )

        # C2: user writes 1015 to myhome.yaml on disk, then immediately deletes sub_l3 in UI!
        yaml_l3.write_text(
            f"""
{mac_l3}:
  binary_sensor:
    hallway_pir:
      who: "1"
      where: "1015"
      name: "Hallway YAML PIR"
      timeout: 90
""",
            encoding="utf-8",
        )
        hass.config_entries.async_remove_subentry(entry_l3, "sub_l3")
        await hass.async_block_till_done()

        # Entity and DeviceEntry (including area_id, name_by_user, labels) survived untouched!
        bs_l3_after = ent_reg.async_get(bs_l3_eid)
        assert bs_l3_after is not None
        assert bs_l3_after.device_id == orig_dev_id
        dev_l3_after = dev_reg.async_get(orig_dev_id)
        assert dev_l3_after is not None
        assert dev_l3_after.area_id == hallway_area.id
        assert dev_l3_after.name_by_user == "Custom Hallway PIR"
        assert dev_l3_after.labels == {security_label.label_id}
        assert hass.states.get(bs_l3_eid).attributes["Timeout"] == 90.0  # type: ignore[union-attr]

        # C3: unload entry (runtime_data=None), add sub_c3 on 1015 while unloaded, then reconfigure
        # sub_c3 1015 -> 1014 while unloaded; YAML 1015 entity & device MUST NOT be deleted!
        assert await hass.config_entries.async_unload(entry_l3.entry_id) is True
        assert getattr(entry_l3, "runtime_data", None) is None

        add_c3_offline = await hass.config_entries.subentries.async_init(
            (entry_l3.entry_id, SUBENTRY_TYPE_MOTION_SENSOR),
            context={"source": "user"},
        )
        await hass.config_entries.subentries.async_configure(
            add_c3_offline["flow_id"],
            {CONF_WHERE: "1015", CONF_TIMEOUT: 30},
        )
        sub_c3_id = next(iter(entry_l3.subentries))

        reconf_c3 = await hass.config_entries.subentries.async_init(
            (entry_l3.entry_id, SUBENTRY_TYPE_MOTION_SENSOR),
            context={"source": "reconfigure", "subentry_id": sub_c3_id},
        )
        res_c3 = await hass.config_entries.subentries.async_configure(
            reconf_c3["flow_id"],
            {CONF_WHERE: "1014", CONF_TIMEOUT: 30},
        )
        assert res_c3["type"] == FlowResultType.ABORT
        assert ent_reg.async_get(bs_l3_eid) is not None
        assert dev_reg.async_get(orig_dev_id) is not None

        # Bring gateway back online -> BOTH YAML 1015 (with custom device) AND subentry 1014 exist!
        if entry_l3.state is ConfigEntryState.NOT_LOADED:
            assert await hass.config_entries.async_setup(entry_l3.entry_id) is True
        await hass.async_block_till_done()
        assert entry_l3.state is ConfigEntryState.LOADED
        assert ent_reg.async_get(bs_l3_eid) is not None
        assert dev_reg.async_get(orig_dev_id).name_by_user == "Custom Hallway PIR"  # type: ignore[union-attr]
        assert (
            ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac_l3}-1-1014-motion")
            is not None
        )
        assert await hass.config_entries.async_unload(entry_l3.entry_id) is True
    finally:
        for p in patches_ok:
            p.stop()

    # --- 4. MyHOMEIlluminanceSensor._poll_read_done fast-NACK deferral (#43 §3 nit) ---
    mac_fn = "00:03:50:11:58:34"
    gw_fn, pool_fn = _make_pool_gateway(hass, mac_fn)
    lux_fn = MyHOMEIlluminanceSensor(
        hass=hass,
        name="Illuminance 1015",
        device_id="1015",
        who="1",
        where="1015",
        device_class="illuminance",  # type: ignore[arg-type]
        manufacturer="BTicino",
        model="K4659",
        gateway=gw_fn,
    )
    lux_fn.hass = hass
    lux_fn.entity_id = "sensor.illuminance_1015"
    lux_fn.async_write_ha_state = MagicMock()
    lux_fn.async_schedule_update_ha_state = MagicMock()

    clock_fn = [2000.0]
    fake_time_fn = SimpleNamespace(
        monotonic=lambda: clock_fn[0],
        monotonic_ns=lambda: int(clock_fn[0] * 1_000_000_000),
        time=time.time,
    )
    fake_sess_fn = MagicMock()
    fake_sess_fn.connect = AsyncMock(return_value={"Success": True})
    fake_sess_fn.close = AsyncMock()
    fake_sess_fn.last_error = None

    async def _fast_nack_send(message: Any, is_status_request: bool = False) -> Any:
        raw = str(message)
        clock_fn[0] += 0.15  # Fast NACK (< 0.75 s)
        fake_sess_fn.last_error = OWNNackError(f"Fast NACK {raw}", frame=raw, responses=[])
        return None

    fake_sess_fn.send = AsyncMock(side_effect=_fast_nack_send)
    captured_timers: list[tuple[float, Any, asyncio.TimerHandle]] = []
    real_call_later = hass.loop.call_later

    def _spy_call_later(delay: float, cb: Any, *args: Any, **kwargs: Any) -> asyncio.TimerHandle:
        h = real_call_later(delay, cb, *args, **kwargs)
        captured_timers.append((delay, cb, h))
        return h

    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.myhome"),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_sess_fn),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
        patch("custom_components.myhome.gateway_sessions.time", fake_time_fn),
        patch("custom_components.myhome.sensor.time", fake_time_fn),
        patch.object(hass.loop, "call_later", side_effect=_spy_call_later),
    ):
        worker_fn = asyncio.create_task(pool_fn.sending_loop(0))
        try:
            # (a) Fast NACK at +0.15 s -> deferred, NOT prematurely refused or logged!
            caplog.clear()
            await lux_fn.async_update()
            await asyncio.wait_for(pool_fn.send_buffer.join(), timeout=2.0)
            await asyncio.sleep(0)
            assert lux_fn._fallback_read_refused is False
            assert len(lux_fn._empty_ack_refusal_handles) == 1
            assert not any("pausing polls" in r.message for r in caplog.records)

            # Event-session WHERE=0 reply arrives at +0.20 s -> cancels timer, never logs pausing polls!
            clock_fn[0] = 2000.20
            assert pool_fn.claim_in_flight_dimension_where(1, 6) == "1015"
            lux_fn.handle_event(OWNEvent.parse("*#1*0*6*253##"))
            assert lux_fn.native_value == 253
            assert lux_fn._fallback_read_refused is False
            assert lux_fn._empty_ack_refusal_handles == []
            assert not any("pausing polls" in r.message for r in caplog.records)

            # (b) Fast NACK with NO event reply -> latches refusal only when deferred window expires!
            await lux_fn.async_update()
            await asyncio.wait_for(pool_fn.send_buffer.join(), timeout=2.0)
            await asyncio.sleep(0)
            assert lux_fn._fallback_read_refused is False
            assert len(lux_fn._empty_ack_refusal_handles) == 1
            handle_silent = lux_fn._empty_ack_refusal_handles[0]
            _d, timeout_cb, _h = next(t for t in captured_timers if t[2] is handle_silent)
            handle_silent.cancel()
            timeout_cb()
            assert lux_fn._fallback_read_refused is True
            assert any("pausing polls" in r.message for r in caplog.records)
        finally:
            pool_fn.close()
            await asyncio.wait_for(worker_fn, timeout=2.0)


@pytest.mark.asyncio
async def test_e2e_reconfigure_reload_inverted_polarity_idle_and_active_both_directions(
    hass: HomeAssistant,
    enable_custom_integrations: None,
) -> None:
    """E2E HA setup + subentry reconfigure + reload across all 4 (idle/active) x (False<->True) polarity flips."""
    mac = "00:03:50:11:58:35"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac, "host": "192.0.2.135", "port": 20000, "password": "12345"},
        unique_id=mac,
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_inv_e2e",
                "title": "Hallway PIR (WHO 1 / WHERE 1015)",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_INVERTED: False},
            }
        ],
    )
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)

    async def _reconfigure_subentry(inverted: bool, timeout: int | None = None) -> None:
        init_res = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_MOTION_SENSOR),
            context={"source": "reconfigure", "subentry_id": "sub_inv_e2e"},
        )
        payload: dict[str, Any] = {CONF_WHERE: "1015", CONF_INVERTED: inverted}
        if timeout is not None:
            payload[CONF_TIMEOUT] = timeout
        done_res = await hass.config_entries.subentries.async_configure(
            init_res["flow_id"], payload
        )
        assert done_res["type"] == FlowResultType.ABORT
        await hass.async_block_till_done()

    def _live_motion_entity(entity_id: str) -> MyHOMEMotionSensor:
        comp = hass.data["entity_components"]["binary_sensor"]
        ent = comp.get_entity(entity_id)
        assert isinstance(ent, MyHOMEMotionSensor)
        return ent

    with (
        patch(
            "custom_components.myhome.gateway.MyHOMEGatewayHandler.test",
            new_callable=AsyncMock,
            return_value={"Success": True, "Message": None},
        ),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.initial_discovery"),
        patch(
            "custom_components.myhome.gateway.MyHOMEGatewayHandler.send_status_request",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.myhome.gateway.MyHOMEGatewayHandler.is_who_available",
            return_value=True,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

        eid = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac}-1-1015-motion")
        assert eid is not None
        st0 = hass.states.get(eid)
        assert st0 is not None and st0.state == STATE_OFF
        assert "Inverted" not in st0.attributes

        # Deliver Dim 7 = 45s (0h 0m 45s) -> learned timeout 48.0s while sensor is still IDLE (inverted=False, state="off")
        async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*#1*1015*7*0*0*45##"))
        await hass.async_block_till_done()
        assert hass.states.get(eid).attributes["Timeout"] == 48.0  # type: ignore[union-attr]
        assert _live_motion_entity(eid)._timeout_unsub is None

        # 1. IDLE False -> True via real UI Reconfigure + reload:
        # restores directly to idle ("on"), NO phantom occupancy timer, AND preserves learned 48.0s timeout!
        await _reconfigure_subentry(inverted=True, timeout=None)
        st_idle_inv = hass.states.get(eid)
        assert st_idle_inv is not None and st_idle_inv.state == STATE_ON
        assert "Inverted" not in st_idle_inv.attributes
        assert st_idle_inv.attributes["Timeout"] == 48.0
        assert _live_motion_entity(eid)._timeout_unsub is None

        # 2. IDLE True -> False via real UI Reconfigure + reload:
        # restores directly to idle ("off") with NO phantom occupancy timer!
        await _reconfigure_subentry(inverted=False, timeout=60)
        st_idle_norm = hass.states.get(eid)
        assert st_idle_norm is not None and st_idle_norm.state == STATE_OFF
        assert _live_motion_entity(eid)._timeout_unsub is None

        # 3. ACTIVE False -> True via real UI Reconfigure + reload:
        # trigger real motion (*1*34*1015##) -> state="on", hold timer armed -> reconfigure inverted=True ->
        # reloads into state="off" (active under inverted polarity!) with remaining hold timer armed!
        async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*1*34*1015##"))
        await hass.async_block_till_done()
        assert hass.states.get(eid).state == STATE_ON  # type: ignore[union-attr]
        assert _live_motion_entity(eid)._timeout_unsub is not None

        await _reconfigure_subentry(inverted=True, timeout=60)
        st_act_inv = hass.states.get(eid)
        assert st_act_inv is not None and st_act_inv.state == STATE_OFF
        assert _live_motion_entity(eid)._timeout_unsub is not None

        # 4. ACTIVE True -> False via real UI Reconfigure + reload:
        # while still active ("off" under inverted=True), reconfigure inverted=False ->
        # reloads into state="on" (active under normal polarity!) and clears to "off" when remaining hold expires!
        await _reconfigure_subentry(inverted=False, timeout=60)
        st_act_norm = hass.states.get(eid)
        assert st_act_norm is not None and st_act_norm.state == STATE_ON
        assert _live_motion_entity(eid)._timeout_unsub is not None

        async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done()
        assert hass.states.get(eid).state == STATE_OFF  # type: ignore[union-attr]
        assert _live_motion_entity(eid)._timeout_unsub is None

        assert await hass.config_entries.async_unload(entry.entry_id) is True


@pytest.mark.asyncio
async def test_motion_sensor_helpers_binary_sensor_and_gateway_100pct_coverage(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Exercise all remaining defensive branches in motion_sensor, binary_sensor, gateway, and gateway_sessions."""
    # 1. motion_sensor_subentry_addresses, clear_motion_sensor_subentry_runtime & prune_stale_configured_motion_sensors
    assert motion_sensor_subentry_addresses(MagicMock(subentries=123)) == {}
    unloaded_stub = SimpleNamespace(runtime_data=None, entry_id=None, data={})
    clear_motion_sensor_subentry_runtime(unloaded_stub, "sub_none")
    assert prune_stale_configured_motion_sensors(hass, unloaded_stub) is False
    # LOADED entry skips async_update_entry in _sync_tracked_subentry_addresses
    loaded_entry = _mock_entry(
        hass,
        _mock_gateway("00:03:50:11:58:17"),
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_loaded",
                "title": "Loaded",
                "unique_id": None,
                "data": {CONF_WHERE: "1015"},
            }
        ],
    )
    loaded_entry.mock_state(hass, ConfigEntryState.LOADED)
    assert prune_stale_configured_motion_sensors(hass, loaded_entry) is False
    for exc in (AttributeError, KeyError, RuntimeError):
        with patch(
            "custom_components.myhome.motion_sensor.er.async_get",
            side_effect=exc("registry unavailable"),
        ):
            assert prune_stale_configured_motion_sensors(hass, loaded_entry) is False

    mixed_mac = "00:03:50:11:58:07"
    mixed_entry = _mock_entry(
        hass,
        _mock_gateway(mixed_mac),
        options={CONF_MOTION_SUBENTRY_ADDRESSES: ["1014", "1011", "bad_where"]},
        platforms={
            "binary_sensor": {
                "non_dict": "ignored",  # type: ignore[dict-item]
                "door_25": {CONF_WHO: "25", CONF_WHERE: "31", CONF_NAME: "Door"},
                "non_motion_who1": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1006",
                    CONF_NAME: "Door WHO1",
                    CONF_DEVICE_CLASS: "door",
                },
                "bad_who1": {CONF_WHO: "1", CONF_WHERE: "0", CONF_NAME: "Bad"},
                "yaml_1015": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_NAME: "YAML PIR"},
                "1-1014": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1014",
                    CONF_NAME: "Sub 1014",
                    "subentry_id": "sub_1014",
                },
            },
            "sensor": {
                "non_dict": "ignored",  # type: ignore[dict-item]
                "temp_4": {CONF_WHO: "4", CONF_WHERE: "101", CONF_DEVICE_CLASS: "temperature"},
                "bad_lux": {CONF_WHO: "1", CONF_WHERE: "0", CONF_DEVICE_CLASS: "illuminance"},
                "yaml_lux_1011": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1011",
                    CONF_DEVICE_CLASS: "illuminance",
                },
            },
        },
        subentries=[
            {
                "subentry_type": "other",
                "subentry_id": "s_other",
                "title": "Other",
                "unique_id": None,
                "data": {},
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "s_bad",
                "title": "Bad",
                "unique_id": None,
                "data": {CONF_WHERE: "0"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "s_sib_a",
                "title": "Sib A",
                "unique_id": None,
                "data": {CONF_WHERE: "1013"},
            },
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "s_sib_b",
                "title": "Sib B",
                "unique_id": None,
                "data": {CONF_WHERE: "1013"},
            },
        ],
    )
    assert motion_sensor_subentry_addresses(mixed_entry) == {
        "s_sib_a": ("1013", None),
        "s_sib_b": ("1013", None),
    }

    ent_reg = er.async_get(hass)
    # Foreign MAC, WHO=25 motion, ZigBee #9 motion/illuminance, YAML-prefixed 1-1014-illuminance,
    # YAML-protected 1-1015-motion, YAML-lux-protected 1011-illuminance, and stale 1-1014-motion + 1014-illuminance
    ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, "ff:ff:ff:ff:ff:ff-1-1012-motion", config_entry=mixed_entry
    )
    ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{mixed_mac}-25-31-motion", config_entry=mixed_entry
    )
    ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{mixed_mac}-1-700111101#9-motion", config_entry=mixed_entry
    )
    ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{mixed_mac}-1-1014-illuminance", config_entry=mixed_entry
    )
    ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{mixed_mac}-700111101#9-illuminance", config_entry=mixed_entry
    )
    yaml_lux_protected = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{mixed_mac}-1011-illuminance", config_entry=mixed_entry
    )
    yaml_bs_1015 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mixed_mac}-1-1015-motion",
        config_entry=mixed_entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    sib_bs_1013 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mixed_mac}-1-1013-motion",
        config_entry=mixed_entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    sub_bs_1014 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mixed_mac}-1-1014-motion",
        config_entry=mixed_entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    sub_lux_1014 = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{mixed_mac}-1014-illuminance",
        config_entry=mixed_entry,
    )

    clear_motion_sensor_subentry_runtime(mixed_entry, "sub_1014")
    assert "1-1014" not in mixed_entry.runtime_data.platforms["binary_sensor"]
    assert prune_stale_configured_motion_sensors(hass, mixed_entry) is True
    assert ent_reg.async_get(sub_bs_1014.entity_id) is None
    assert ent_reg.async_get(sub_lux_1014.entity_id) is None
    assert ent_reg.async_get(yaml_bs_1015.entity_id) is not None
    assert ent_reg.async_get(sib_bs_1013.entity_id) is not None
    assert ent_reg.async_get(yaml_lux_protected.entity_id) is not None
    assert mixed_entry.options[CONF_MOTION_SUBENTRY_ADDRESSES] == ["1013"]

    mock_non_ce = MagicMock(
        entry_id="mock_entry_id",
        data={CONF_MAC: "00:03:50:11:58:96"},
        options={},
        subentries={},
        runtime_data=None,
    )
    assert prune_stale_configured_motion_sensors(hass, mock_non_ce) is False

    nosub_entry = _mock_entry(hass, _mock_gateway("00:03:50:11:58:97"))
    nosub_bs = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, "00:03:50:11:58:97-1-1015-motion", config_entry=nosub_entry
    )
    assert prune_stale_configured_motion_sensors(hass, nosub_entry) is False
    assert ent_reg.async_get(nosub_bs.entity_id) is not None

    # 2. binary_sensor.py: _motion_config_for (key hit & non-WHO=1 skip), reject duplicate,
    #    YAML-over-subentry return False, and build_motion invalid timeout warning
    mac_bs = "00:03:50:11:58:08"
    gw_bs = _mock_gateway(mac_bs)
    entry_bs = _mock_entry(
        hass,
        gw_bs,
        platforms={
            "binary_sensor": {
                "door_25": {CONF_WHO: "25", CONF_WHERE: "31", CONF_NAME: "Door"},
                "1-1015": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1015",
                    CONF_NAME: "YAML Overrides Sub",
                    CONF_TIMEOUT: "not_a_number",
                },
                "sym_04": {
                    CONF_WHO: "1",
                    CONF_WHERE: "04",
                    CONF_NAME: "Symbolic 04",
                },
            }
        },
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_overridden",
                "title": "Overridden",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1014"},
            }
        ],
    )
    # Registry row with config_subentry_id on 1015 (now backed by non-subentry YAML 1-1015 -> preserved!)
    yaml_sub_row = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac_bs}-1-1015-motion",
        config_entry=entry_bs,
        config_subentry_id="sub_overridden",
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # Duplicate registry spellings for 04 (04 and 0004 -> second triggers duplicate() True!)
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac_bs}-04-motion",
        config_entry=entry_bs,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    dup_0004 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac_bs}-0004-motion",
        config_entry=entry_bs,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    added_bs: list[Any] = []
    with caplog.at_level(logging.WARNING, logger="custom_components.myhome"):
        await binary_sensor_setup_entry(hass, entry_bs, added_bs.extend)
    assert ent_reg.async_get(yaml_sub_row.entity_id) is not None
    assert ent_reg.async_get(dup_0004.entity_id) is None
    assert any("Ignoring invalid motion sensor timeout" in r.message for r in caplog.records)

    # 3. gateway.py:4151,4154 (claim_in_flight_dimension_where with omitted interface, with/without request_frame)
    gw_p, pool_p = _make_pool_gateway(hass, "00:03:50:11:58:09")
    assert (
        MyHOMEGatewayHandler.claim_in_flight_dimension_where(
            gw_p, 1, 5, request_frame="*#1*1015*5##"
        )
        == "1015"
    )
    assert MyHOMEGatewayHandler.claim_in_flight_dimension_where(gw_p, 1, 5) is None

    # 3b. binary_sensor.py:461-464 & sensor.py:851-854 (legacy 3-arg & 2-arg claim mock fallbacks)
    for idx, claim_fn in enumerate(
        (
            lambda who, dim, *, interface=None: "1015",
            lambda who, dim: "1015",
        )
    ):
        mac_fb = f"00:03:50:11:58:1{idx}"
        gw_fb = _mock_gateway(mac_fb)
        gw_fb.claim_in_flight_dimension_where = claim_fn
        entry_fb = _mock_entry(
            hass,
            gw_fb,
            subentries=[
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": f"sub_fb_{idx}",
                    "title": "Fallback PIR",
                    "unique_id": None,
                    "data": {CONF_WHO: "1", CONF_WHERE: "1015"},
                }
            ],
        )
        fb_bs: list[Any] = []
        fb_sens: list[Any] = []
        await binary_sensor_setup_entry(hass, entry_fb, fb_bs.extend)
        await sensor_setup_entry(hass, entry_fb, fb_sens.extend)
        async_dispatcher_send(hass, f"myhome_message_{mac_fb}", OWNEvent.parse("*#1*0*5*3##"))
        async_dispatcher_send(hass, f"myhome_message_{mac_fb}", OWNEvent.parse("*#1*0*6*0##"))
        await hass.async_block_till_done()
        assert fb_bs[0].extra_state_attributes["Sensitivity"] == "very high"
        assert any(
            isinstance(s, MyHOMEIlluminanceSensor) and s._where == "1015"
            for s in fb_sens
        )

    # 4. gateway_sessions.py negative & edge branches
    assert _has_matching_dimension_reply(OWNMessage.parse("*1*1*11##"), [OWNEvent.parse("*#1*0*5*3##")]) is False
    assert (
        _has_matching_dimension_reply(
            SimpleNamespace(is_dimension_request=True, who=None, dimension=None),
            [OWNEvent.parse("*#1*0*5*3##")],
        )
        is False
    )
    assert (
        _has_matching_dimension_reply(
            OWNMessage.parse("*#1*1015*5##"),
            [None, OWNMessage.parse("*#1*1015*5##"), OWNEvent.parse("*#1*0*7*0*0*30##")],
        )
        is False
    )
    assert _is_matching_anonymous_who1_dim_reply(OWNMessage.parse("*#1*1015*5##"), "raw") is False
    assert (
        _is_matching_anonymous_who1_dim_reply(
            OWNMessage.parse("*#4*1*0##"), OWNEvent.parse("*#1*0*5*3##")
        )
        is False
    )

    # Invalid F422 interface guards in claim_in_flight_dimension_where (both request_frame and in_flight)
    bad_who1_iface = OWNMessage.parse("*#1*41#4#02*5##")
    assert bad_who1_iface is not None
    bad_who1_iface._where_param = ["4", "99"]
    bad_who1_iface._interface = "99"
    bad_who4_iface = OWNMessage.parse("*#4*1*0##")
    assert bad_who4_iface is not None
    bad_who4_iface._where_param = ["4", "99"]
    with patch(
        "custom_components.myhome.gateway_sessions.OWNMessage.parse",
        return_value=bad_who1_iface,
    ):
        assert (
            pool_p.claim_in_flight_dimension_where(1, 5, request_frame="*#1*41#4#99*5##")
            is None
        )
    with patch(
        "custom_components.myhome.gateway_sessions.OWNMessage.parse",
        return_value=bad_who4_iface,
    ):
        assert (
            pool_p.claim_in_flight_dimension_where(4, 0, request_frame="*#4*1#4#99*0##")
            is None
        )
    pool_p._in_flight_messages.extend([bad_who1_iface, bad_who4_iface])
    assert pool_p.claim_in_flight_dimension_where(1, 5) is None
    assert pool_p.claim_in_flight_dimension_where(4, 0) is None
    pool_p._in_flight_messages.clear()

    # _pause_status_for_anonymous_reply(0.0) early return
    pool_p._pause_status_for_anonymous_reply(0.0)
    assert pool_p.send_buffer.status_paused is False

    # Empty-list ACK (collected=[]) on WHO=1 Dim 5 opens remaining correlation window
    clock = [9000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=time.time,
    )
    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    async def fake_send_empty_list(message: Any, is_status_request: bool = False) -> Any:
        clock[0] += 0.10
        return []

    fake_session.send = AsyncMock(side_effect=fake_send_empty_list)
    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
        patch("custom_components.myhome.gateway_sessions.time", fake_time),
    ):
        worker = asyncio.create_task(pool_p.sending_loop(0))
        try:
            await pool_p.send_status_request(OWNCommand.parse("*#1*1015*5##"))  # type: ignore[arg-type]
            await asyncio.wait_for(pool_p.send_buffer.join(), timeout=2.0)
            assert len(pool_p._recent_acked_dimension_requests) == 1
            assert pool_p.send_buffer.status_paused is True
        finally:
            pool_p.close()
            await asyncio.wait_for(worker, timeout=2.0)


@pytest.mark.asyncio
async def test_issue_1158_illuminance_recent_acked_staleness_window(
    hass: HomeAssistant,
) -> None:
    """Only fresh _recent_acked_dimension_requests entries defer illuminance NACK refusal (#1158)."""
    from custom_components.myhome.gateway_sessions import RECENT_ACKED_DIMENSION_WINDOW_S

    gw, pool = _make_pool_gateway(hass, "00:03:50:11:58:44")
    lux = MyHOMEIlluminanceSensor(
        hass=hass,
        name="Illuminance 1015",
        device_id="1015",
        who="1",
        where="1015",
        device_class="illuminance",  # type: ignore[arg-type]
        manufacturer="BTicino",
        model="K4659",
        gateway=gw,
    )
    lux.hass = hass
    lux.entity_id = "sensor.illuminance_1015"
    lux.async_write_ha_state = MagicMock()
    lux.async_schedule_update_ha_state = MagicMock()

    clock = [5000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=time.time,
    )
    req_frame = "*#1*1015*6##"

    def _make_nack_future() -> asyncio.Future[Any]:
        fut: asyncio.Future[Any] = hass.loop.create_future()
        fut.cancel()
        setattr(fut, "_gateway_nack", True)
        return fut

    with patch("custom_components.myhome.sensor.time", fake_time):
        # Stale entry (> RECENT_ACKED_DIMENSION_WINDOW_S): latches refusal immediately.
        pool._recent_acked_dimension_requests.append(
            (clock[0] - (RECENT_ACKED_DIMENSION_WINDOW_S + 0.05), req_frame)
        )
        lux._poll_read_done(_make_nack_future(), readings_before=0, served_by=gw, asked_on=1)
        assert lux._fallback_read_refused is True
        assert lux._empty_ack_refusal_handles == []

        # Fresh entry (<= RECENT_ACKED_DIMENSION_WINDOW_S): defers refusal until window expires.
        lux._fallback_read_refused = False
        pool._recent_acked_dimension_requests.clear()
        pool._recent_acked_dimension_requests.append((clock[0] - 0.10, req_frame))
        lux._poll_read_done(_make_nack_future(), readings_before=0, served_by=gw, asked_on=1)
        assert lux._fallback_read_refused is False
        assert len(lux._empty_ack_refusal_handles) == 1
        lux._cancel_empty_ack_refusal_timers()


@pytest.mark.asyncio
async def test_unrelated_subentry_preserves_untracked_and_yaml_parse_error_motion_sensors(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Regression (#1162 review): unrelated subentries must never prune untracked WHO=1 rows."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)
    label_reg = lr.async_get(hass)
    hallway = area_reg.async_create("Hallway")
    motion_label = label_reg.async_create("Motion")

    # Case 1: Former-YAML sensor at 1015 survives adding an unrelated UI subentry at 1014.
    mac1 = "00:03:50:11:58:21"
    entry1 = _mock_entry(
        hass,
        _mock_gateway(mac1),
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_garage_1",
                "title": "Garage PIR 1014",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1014"},
            }
        ],
    )
    dev1 = dev_reg.async_get_or_create(
        config_entry_id=entry1.entry_id,
        identifiers={(DOMAIN, f"{mac1}-1-1015")},
        name="Motion Sensor 1015",
    )
    dev_reg.async_update_device(
        dev1.id,
        name_by_user="Hallway PIR",
        area_id=hallway.id,
        labels={motion_label.label_id},
    )
    bs1 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac1}-1-1015-motion",
        config_entry=entry1,
        device_id=dev1.id,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    lux1 = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{mac1}-1015-illuminance",
        config_entry=entry1,
        device_id=dev1.id,
    )
    load_motion_sensor_subentries(entry1, entry1.runtime_data.platforms)
    assert prune_stale_configured_motion_sensors(hass, entry1, entry1.runtime_data.platforms) is False
    assert ent_reg.async_get(bs1.entity_id) is not None
    assert ent_reg.async_get(lux1.entity_id) is not None
    surviving_dev1 = dev_reg.async_get(dev1.id)
    assert surviving_dev1 is not None
    assert surviving_dev1.name_by_user == "Hallway PIR"
    assert surviving_dev1.area_id == hallway.id
    assert surviving_dev1.labels == {motion_label.label_id}
    assert entry1.options[CONF_MOTION_SUBENTRY_ADDRESSES] == ["1014"]

    # Case 2: Transient myhome.yaml syntax error alongside unrelated subentry 1014 preserves 1015.
    bad_yaml = tmp_path / "myhome.yaml"
    bad_yaml.write_text("binary_sensor:\n  - [unclosed\n", encoding="utf-8")
    mac2 = "00:03:50:11:58:22"
    entry2 = _mock_entry(
        hass,
        _mock_gateway(mac2),
        options={CONF_FILE_PATH: str(bad_yaml)},
        subentries=[
            {
                "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                "subentry_id": "sub_garage_2",
                "title": "Garage PIR 1014",
                "unique_id": None,
                "data": {CONF_WHO: "1", CONF_WHERE: "1014"},
            }
        ],
    )
    dev2 = dev_reg.async_get_or_create(
        config_entry_id=entry2.entry_id,
        identifiers={(DOMAIN, f"{mac2}-1-1015")},
        name="Motion Sensor 1015",
    )
    dev_reg.async_update_device(
        dev2.id,
        name_by_user="Entryway PIR",
        area_id=hallway.id,
        labels={motion_label.label_id},
    )
    bs2 = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac2}-1-1015-motion",
        config_entry=entry2,
        device_id=dev2.id,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    lux2 = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{mac2}-1015-illuminance",
        config_entry=entry2,
        device_id=dev2.id,
    )
    platforms2: dict[str, dict[str, Any]] = {p: {} for p in PLATFORMS}
    await load_legacy_myhome_yaml(hass, entry2, platforms2)
    assert platforms2["binary_sensor"] == {}
    load_motion_sensor_subentries(entry2, platforms2)
    assert prune_stale_configured_motion_sensors(hass, entry2, platforms2) is False
    assert ent_reg.async_get(bs2.entity_id) is not None
    assert ent_reg.async_get(lux2.entity_id) is not None
    surviving_dev2 = dev_reg.async_get(dev2.id)
    assert surviving_dev2 is not None
    assert surviving_dev2.name_by_user == "Entryway PIR"
    assert surviving_dev2.area_id == hallway.id
    assert surviving_dev2.labels == {motion_label.label_id}
    assert entry2.options[CONF_MOTION_SUBENTRY_ADDRESSES] == ["1014"]


@pytest.mark.asyncio
async def test_who1_illuminance_preserves_yaml_subentry_and_light_device_names_and_heals_clobbered(
    hass: HomeAssistant,
) -> None:
    """Auto-discovered/restored illuminance sensors never clobber WHO=1 co-resident device metadata (#1158).

    Covers @St3f4n1n0's Finding 1 across all real EntityPlatform scenarios:
    (a) YAML WHO=1 motion sensor ("Presenza Corridoio Notte") + dynamic Dim 6 0 lx discovery.
    (b) Previously clobbered device ("Illuminance 1015" / "Light Sensor") + disabled lux entity
        heals on reload in BOTH platform startup orders (sensor-first AND binary_sensor-first).
    (c) UI motion_sensor subentry with custom name + dynamic 0 lx lux + reload.
    (d) Co-hosted #777 YAML light + bus-discovered motion sensor + dynamic illuminance sensor.
    (e) Co-hosted YAML WHO=1 switch + dynamic illuminance sensor.
    (f) Previously clobbered bus-discovered motion + illuminance pair (no YAML/subentry).
    (g) Standalone bus-discovered illuminance sensor + explicit YAML illuminance sensor.
    (h) F422 bus isolation (local 1015 name does not leak onto 1015#4#02).
    """
    from homeassistant.components.sensor import SensorDeviceClass

    from custom_components.myhome.switch import async_setup_entry as switch_setup_entry

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    created_platforms: list[EntityPlatform] = []

    def _plat(entry_obj: MockConfigEntry, domain: str) -> EntityPlatform:
        p = _make_real_platform(hass, entry_obj, domain)
        created_platforms.append(p)
        return p

    try:
        # (a) YAML motion sensor ("Presenza Corridoio Notte") + dynamic 0 lx illuminance
        mac_a = "00:03:50:11:58:31"
        gw_a, pool_a = _make_pool_gateway(hass, mac_a)
        entry_a = _mock_entry(
            hass,
            gw_a,
            platforms={
                "binary_sensor": {
                    "1015": {
                        CONF_WHO: "1",
                        CONF_WHERE: "1015",
                        CONF_NAME: "Presenza Corridoio Notte",
                        CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                        CONF_TIMEOUT: 45,
                    }
                }
            },
        )
        bs_plat_a = _plat(entry_a, "binary_sensor")
        sens_plat_a = _plat(entry_a, "sensor")
        await binary_sensor_setup_entry(
            hass, entry_a, bs_plat_a._async_schedule_add_entities_for_entry
        )
        await sensor_setup_entry(
            hass, entry_a, sens_plat_a._async_schedule_add_entities_for_entry
        )
        await hass.async_block_till_done()

        pool_a._in_flight_messages.append(OWNMessage.parse("*#1*1015*6##"))
        async_dispatcher_send(hass, f"myhome_message_{mac_a}", OWNEvent.parse("*#1*0*6*0##"))
        await hass.async_block_till_done()

        bs_id_a = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{mac_a}-1015-motion")
        lux_id_a = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac_a}-1015-illuminance")
        assert bs_id_a is not None and lux_id_a is not None
        bs_row_a = ent_reg.async_get(bs_id_a)
        lux_row_a = ent_reg.async_get(lux_id_a)
        assert bs_row_a is not None and lux_row_a is not None
        assert bs_row_a.device_id == lux_row_a.device_id
        dev_a = dev_reg.async_get(bs_row_a.device_id) if bs_row_a.device_id else None
        assert dev_a is not None
        assert dev_a.name == "Presenza Corridoio Notte"
        assert dev_a.model == "Motion Sensor"
        motion_state_a = hass.states.get(bs_id_a)
        assert motion_state_a is not None
        assert motion_state_a.attributes["friendly_name"].startswith("Presenza Corridoio Notte")

        # (h) F422 bus isolation on the same gateway: local 1015 name must NOT leak onto 1015#4#02
        pool_a._in_flight_messages.append(OWNMessage.parse("*#1*1015#4#02*6##"))
        async_dispatcher_send(
            hass, f"myhome_message_{mac_a}", OWNEvent.parse("*#1*00#4#02*6*250##")
        )
        await hass.async_block_till_done()
        routed_lux_id = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{mac_a}-1015#4#02-illuminance"
        )
        assert routed_lux_id is not None
        routed_lux_row = ent_reg.async_get(routed_lux_id)
        assert routed_lux_row is not None and routed_lux_row.device_id is not None
        routed_dev = dev_reg.async_get(routed_lux_row.device_id)
        assert routed_dev is not None
        assert routed_dev.name == "Illuminance 1015I02"
        assert routed_dev.model == "Light Sensor"

        # (b) Previously clobbered registry + disabled illuminance entity heals in BOTH orders
        for order_idx, sensor_first in enumerate((True, False)):
            mac_b = f"00:03:50:11:58:3{2 + order_idx}"
            gw_b = _mock_gateway(mac_b)
            entry_b = _mock_entry(
                hass,
                gw_b,
                platforms={
                    "binary_sensor": {
                        "presenza_corridoio_notte": {
                            CONF_WHO: "1",
                            CONF_WHERE: "1015",
                            CONF_NAME: "Presenza Corridoio Notte",
                            CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                            CONF_TIMEOUT: 45,
                        }
                    }
                },
            )
            clobbered_dev = dev_reg.async_get_or_create(
                config_entry_id=entry_b.entry_id,
                identifiers={(DOMAIN, f"{mac_b}-1-1015")},
                name="Illuminance 1015",
                manufacturer="BTicino",
                model="Light Sensor",
            )
            ent_reg.async_get_or_create(
                "binary_sensor",
                DOMAIN,
                f"{mac_b}-1015-motion",
                config_entry=entry_b,
                device_id=clobbered_dev.id,
                original_device_class=BinarySensorDeviceClass.MOTION,
            )
            ent_reg.async_get_or_create(
                "sensor",
                DOMAIN,
                f"{mac_b}-1015-illuminance",
                config_entry=entry_b,
                device_id=clobbered_dev.id,
                original_device_class=SensorDeviceClass.ILLUMINANCE,
                disabled_by=er.RegistryEntryDisabler.USER,
            )
            bs_plat_b = _plat(entry_b, "binary_sensor")
            sens_plat_b = _plat(entry_b, "sensor")
            if sensor_first:
                await sensor_setup_entry(
                    hass, entry_b, sens_plat_b._async_schedule_add_entities_for_entry
                )
                await binary_sensor_setup_entry(
                    hass, entry_b, bs_plat_b._async_schedule_add_entities_for_entry
                )
            else:
                await binary_sensor_setup_entry(
                    hass, entry_b, bs_plat_b._async_schedule_add_entities_for_entry
                )
                await sensor_setup_entry(
                    hass, entry_b, sens_plat_b._async_schedule_add_entities_for_entry
                )
            await hass.async_block_till_done()
            healed = dev_reg.async_get(clobbered_dev.id)
            assert healed is not None
            assert healed.name == "Presenza Corridoio Notte"
            assert healed.model == "Motion Sensor"

        # (c) UI motion_sensor subentry with custom name + dynamic 0 lx illuminance
        mac_c = "00:03:50:11:58:34"
        gw_c, pool_c = _make_pool_gateway(hass, mac_c)
        entry_c = _mock_entry(
            hass,
            gw_c,
            subentries=[
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": "sub_corridoio",
                    "title": "Corridoio Notte",
                    "unique_id": None,
                    "data": {
                        CONF_WHO: "1",
                        CONF_WHERE: "1015",
                        CONF_NAME: "Corridoio Notte",
                        CONF_TIMEOUT: 45,
                    },
                }
            ],
        )
        bs_plat_c = _plat(entry_c, "binary_sensor")
        sens_plat_c = _plat(entry_c, "sensor")
        await binary_sensor_setup_entry(
            hass, entry_c, bs_plat_c._async_schedule_add_entities_for_entry
        )
        await sensor_setup_entry(
            hass, entry_c, sens_plat_c._async_schedule_add_entities_for_entry
        )
        await hass.async_block_till_done()
        pool_c._in_flight_messages.append(OWNMessage.parse("*#1*1015*6##"))
        async_dispatcher_send(hass, f"myhome_message_{mac_c}", OWNEvent.parse("*#1*0*6*0##"))
        await hass.async_block_till_done()
        dev_c = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_c}-1-1015"), config_entry_id=entry_c.entry_id
        )
        assert dev_c is not None
        assert dev_c.name == "Corridoio Notte"
        assert dev_c.model == "Motion Sensor"

        # (d) Co-hosted #777 YAML light + bus-discovered motion sensor + dynamic illuminance
        mac_d = "00:03:50:11:58:35"
        gw_d, pool_d = _make_pool_gateway(hass, mac_d)
        entry_d = _mock_entry(
            hass,
            gw_d,
            platforms={
                "light": {
                    "1-15": {CONF_WHO: "1", CONF_WHERE: "15", CONF_NAME: "Hallway Light"},
                },
                "switch": {
                    "1-16": {CONF_WHO: "1", CONF_WHERE: "16", CONF_NAME: "Boiler Relay"},
                },
                "sensor": {
                    "garden_lux": {
                        CONF_WHO: "1",
                        CONF_WHERE: "32",
                        CONF_NAME: "Garden Lux",
                        CONF_DEVICE_CLASS: SensorDeviceClass.ILLUMINANCE,
                    }
                },
            },
        )
        light_plat_d = _plat(entry_d, "light")
        switch_plat_d = _plat(entry_d, "switch")
        bs_plat_d = _plat(entry_d, "binary_sensor")
        sens_plat_d = _plat(entry_d, "sensor")
        with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
            await light_setup_entry(
                hass, entry_d, light_plat_d._async_schedule_add_entities_for_entry
            )
        await switch_setup_entry(
            hass, entry_d, switch_plat_d._async_schedule_add_entities_for_entry
        )
        await binary_sensor_setup_entry(
            hass, entry_d, bs_plat_d._async_schedule_add_entities_for_entry
        )
        await sensor_setup_entry(
            hass, entry_d, sens_plat_d._async_schedule_add_entities_for_entry
        )
        await hass.async_block_till_done()

        # Bus-discovered motion + illuminance on co-hosted light 15
        async_dispatcher_send(hass, f"myhome_message_{mac_d}", OWNEvent.parse("*1*34*15##"))
        async_dispatcher_send(hass, f"myhome_message_{mac_d}", OWNEvent.parse("*#1*15*6*200##"))
        # (e) Dynamic illuminance on co-hosted WHO=1 switch 16
        async_dispatcher_send(hass, f"myhome_message_{mac_d}", OWNEvent.parse("*#1*16*6*300##"))
        # (g) Standalone bus-discovered illuminance on unused 31
        async_dispatcher_send(hass, f"myhome_message_{mac_d}", OWNEvent.parse("*#1*31*6*400##"))
        await hass.async_block_till_done()

        dev_d_light = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_d}-1-15"), config_entry_id=entry_d.entry_id
        )
        assert dev_d_light is not None
        assert dev_d_light.name == "Hallway Light"
        assert dev_d_light.model == "Lighting Device"

        dev_d_switch = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_d}-1-16"), config_entry_id=entry_d.entry_id
        )
        assert dev_d_switch is not None
        assert dev_d_switch.name == "Boiler Relay"
        assert dev_d_switch.model == "Switch / Relay"

        dev_d_standalone = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_d}-1-31"), config_entry_id=entry_d.entry_id
        )
        assert dev_d_standalone is not None
        assert dev_d_standalone.name == "Illuminance 31"
        assert dev_d_standalone.model == "Light Sensor"

        dev_d_yaml_lux = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_d}-1-garden_lux"), config_entry_id=entry_d.entry_id
        )
        assert dev_d_yaml_lux is not None
        assert dev_d_yaml_lux.name == "Garden Lux"
        assert dev_d_yaml_lux.model == "Light Sensor"

        # (f) Previously clobbered bus-discovered motion + illuminance (no YAML/subentry)
        mac_f = "00:03:50:11:58:36"
        gw_f = _mock_gateway(mac_f)
        entry_f = _mock_entry(hass, gw_f)
        clobbered_bus_dev = dev_reg.async_get_or_create(
            config_entry_id=entry_f.entry_id,
            identifiers={(DOMAIN, f"{mac_f}-1-22")},
            name="Illuminance 22",
            manufacturer="BTicino",
            model="Light Sensor",
        )
        ent_reg.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"{mac_f}-22-motion",
            config_entry=entry_f,
            device_id=clobbered_bus_dev.id,
            original_device_class=BinarySensorDeviceClass.MOTION,
        )
        ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{mac_f}-22-illuminance",
            config_entry=entry_f,
            device_id=clobbered_bus_dev.id,
            original_device_class=SensorDeviceClass.ILLUMINANCE,
        )
        sens_plat_f = _plat(entry_f, "sensor")
        bs_plat_f = _plat(entry_f, "binary_sensor")
        await sensor_setup_entry(
            hass, entry_f, sens_plat_f._async_schedule_add_entities_for_entry
        )
        await binary_sensor_setup_entry(
            hass, entry_f, bs_plat_f._async_schedule_add_entities_for_entry
        )
        await hass.async_block_till_done()
        healed_f = dev_reg.async_get(clobbered_bus_dev.id)
        assert healed_f is not None
        assert healed_f.name == "Motion Sensor 22"
        assert healed_f.model == "Motion Sensor"

        # (i) Co-hosted #777 YAML light/switch + UI motion_sensor subentry (blank name) loaded
        #     light/switch -> sensor -> binary_sensor must preserve light/switch device metadata
        #     with zero flapping, while symbolic-key YAML binary_sensor keeps its separate device.
        mac_i = "00:03:50:11:58:37"
        gw_i, _pool_i = _make_pool_gateway(hass, mac_i)
        entry_i = _mock_entry(
            hass,
            gw_i,
            platforms={
                "light": {
                    "1-1015": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_NAME: "Hallway Light"},
                    "1-1013": {CONF_WHERE: "1013", CONF_NAME: "Landing Light"},
                },
                "switch": {
                    "1-1014": {CONF_WHO: "1", CONF_WHERE: "1014", CONF_NAME: "Hallway Relay"},
                },
                "binary_sensor": {
                    "landing_pir": {
                        CONF_WHO: "1",
                        CONF_WHERE: "1013",
                        CONF_NAME: "Landing PIR",
                        CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                    },
                },
            },
            subentries=[
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": "sub_cohost_light",
                    "title": "Motion Sensor (WHO 1 / WHERE 1015)",
                    "unique_id": None,
                    "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
                },
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": "sub_cohost_switch",
                    "title": "Motion Sensor (WHO 1 / WHERE 1014)",
                    "unique_id": None,
                    "data": {CONF_WHO: "1", CONF_WHERE: "1014", CONF_TIMEOUT: 60},
                },
            ],
        )
        light_plat_i = _plat(entry_i, "light")
        switch_plat_i = _plat(entry_i, "switch")
        sens_plat_i = _plat(entry_i, "sensor")
        bs_plat_i = _plat(entry_i, "binary_sensor")
        with patch("custom_components.myhome.light.async_register_turn_on_timed_service"):
            await light_setup_entry(
                hass, entry_i, light_plat_i._async_schedule_add_entities_for_entry
            )
        await switch_setup_entry(
            hass, entry_i, switch_plat_i._async_schedule_add_entities_for_entry
        )
        await sensor_setup_entry(
            hass, entry_i, sens_plat_i._async_schedule_add_entities_for_entry
        )
        await binary_sensor_setup_entry(
            hass, entry_i, bs_plat_i._async_schedule_add_entities_for_entry
        )
        await hass.async_block_till_done()

        dev_i_light = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_i}-1-1015"), config_entry_id=entry_i.entry_id
        )
        assert dev_i_light is not None
        assert dev_i_light.name == "Hallway Light"
        assert dev_i_light.model == "Lighting Device"
        dev_i_switch = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_i}-1-1014"), config_entry_id=entry_i.entry_id
        )
        assert dev_i_switch is not None
        assert dev_i_switch.name == "Hallway Relay"
        assert dev_i_switch.model == "Switch / Relay"
        # Symbolic YAML binary_sensor owns its own separate device while light keeps 1013
        dev_i_landing_light = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_i}-1-1013"), config_entry_id=entry_i.entry_id
        )
        dev_i_landing_pir = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{mac_i}-1-landing_pir"), config_entry_id=entry_i.entry_id
        )
        assert dev_i_landing_light is not None
        assert dev_i_landing_light.name == "Landing Light"
        assert dev_i_landing_pir is not None
        assert dev_i_landing_pir.name == "Landing PIR"

        # (j) Standalone UI motion_sensor subentry Reconfigure rename applies immediately
        mac_j = "00:03:50:11:58:38"
        gw_j = _mock_gateway(mac_j)
        entry_j = _mock_entry(
            hass,
            gw_j,
            subentries=[
                {
                    "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                    "subentry_id": "sub_rename",
                    "title": "New Corridor",
                    "unique_id": None,
                    "data": {
                        CONF_WHO: "1",
                        CONF_WHERE: "1015",
                        CONF_NAME: "New Corridor",
                        CONF_TIMEOUT: 45,
                    },
                }
            ],
        )
        old_dev_j = dev_reg.async_get_or_create(
            config_entry_id=entry_j.entry_id,
            identifiers={(DOMAIN, f"{mac_j}-1-1015")},
            name="Old Corridor",
            manufacturer="BTicino",
            model="Motion Sensor",
        )
        bs_plat_j = _plat(entry_j, "binary_sensor")
        await binary_sensor_setup_entry(
            hass, entry_j, bs_plat_j._async_schedule_add_entities_for_entry
        )
        await hass.async_block_till_done()
        renamed_j = dev_reg.async_get(old_dev_j.id)
        assert renamed_j is not None
        assert renamed_j.name == "New Corridor"
        assert renamed_j.model == "Motion Sensor"

        # (k) Bus-discovered / registry-only (non-YAML) WHO=1 light & switch + UI motion_sensor
        #     subentry + illuminance in BOTH platform load orders (including healing previously
        #     clobbered Motion Sensor / Light Sensor devices) — @gdluck review finding (#1173).
        for order_idx, binary_last in enumerate((True, False)):
            mac_k = f"00:03:50:11:58:4{order_idx}"
            gw_k = _mock_gateway(mac_k)
            entry_k = _mock_entry(
                hass,
                gw_k,
                subentries=[
                    {
                        "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                        "subentry_id": "sub_bus_light",
                        "title": "Motion Sensor (WHO 1 / WHERE 1015)",
                        "unique_id": None,
                        "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
                    },
                    {
                        "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
                        "subentry_id": "sub_bus_switch",
                        "title": "Motion Sensor (WHO 1 / WHERE 1014)",
                        "unique_id": None,
                        "data": {
                            CONF_WHO: "1",
                            CONF_WHERE: "1014",
                            CONF_NAME: "Hallway PIR",
                            CONF_TIMEOUT: 45,
                        },
                    },
                ],
            )
            # Non-YAML bus-discovered light on 1015 (custom device model / name preserved)
            bus_light_dev = dev_reg.async_get_or_create(
                config_entry_id=entry_k.entry_id,
                identifiers={(DOMAIN, f"{mac_k}-1-1015")},
                name="Light 1015",
                manufacturer="BTicino",
                model="Lighting Device",
            )
            ent_reg.async_get_or_create(
                "light",
                DOMAIN,
                f"{mac_k}-1-1015",
                config_entry=entry_k,
                device_id=bus_light_dev.id,
            )
            ent_reg.async_get_or_create(
                "sensor",
                DOMAIN,
                f"{mac_k}-1015-illuminance",
                config_entry=entry_k,
                device_id=bus_light_dev.id,
                original_device_class=SensorDeviceClass.ILLUMINANCE,
            )
            # Non-YAML registry-only switch on 1014 previously clobbered to Motion Sensor
            clobbered_sw_dev = dev_reg.async_get_or_create(
                config_entry_id=entry_k.entry_id,
                identifiers={(DOMAIN, f"{mac_k}-1-1014")},
                name="Motion Sensor 1014",
                manufacturer="BTicino",
                model="Motion Sensor",
            )
            ent_reg.async_get_or_create(
                "switch",
                DOMAIN,
                f"{mac_k}-1-1014",
                config_entry=entry_k,
                device_id=clobbered_sw_dev.id,
            )
            ent_reg.async_get_or_create(
                "sensor",
                DOMAIN,
                f"{mac_k}-1014-illuminance",
                config_entry=entry_k,
                device_id=clobbered_sw_dev.id,
                original_device_class=SensorDeviceClass.ILLUMINANCE,
            )

            sw_plat_k = _plat(entry_k, "switch")
            sens_plat_k = _plat(entry_k, "sensor")
            bs_plat_k = _plat(entry_k, "binary_sensor")
            if binary_last:
                await switch_setup_entry(
                    hass, entry_k, sw_plat_k._async_schedule_add_entities_for_entry
                )
                await sensor_setup_entry(
                    hass, entry_k, sens_plat_k._async_schedule_add_entities_for_entry
                )
                await binary_sensor_setup_entry(
                    hass, entry_k, bs_plat_k._async_schedule_add_entities_for_entry
                )
            else:
                await binary_sensor_setup_entry(
                    hass, entry_k, bs_plat_k._async_schedule_add_entities_for_entry
                )
                await switch_setup_entry(
                    hass, entry_k, sw_plat_k._async_schedule_add_entities_for_entry
                )
                await sensor_setup_entry(
                    hass, entry_k, sens_plat_k._async_schedule_add_entities_for_entry
                )
            await hass.async_block_till_done()

            dev_k_light = dev_reg.async_get(bus_light_dev.id)
            assert dev_k_light is not None
            assert dev_k_light.name == "Light 1015"
            assert dev_k_light.model == "Lighting Device"
            dev_k_sw = dev_reg.async_get(clobbered_sw_dev.id)
            assert dev_k_sw is not None
            assert dev_k_sw.name == "Switch 1014"
            assert dev_k_sw.model == "Switch / Relay"
    finally:
        for plat in created_platforms:
            await plat.async_reset()


def test_resolve_who1_device_meta_edge_cases_and_100pct_coverage(
    hass: HomeAssistant,
) -> None:
    """Cover every defensive guard and fallback branch in resolve_who1_device_meta (#1158)."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    mac = "00:03:50:11:58:39"
    gw = _mock_gateway(mac)
    entry = _mock_entry(hass, gw)

    # 1. platforms=None + missing mac/config_entry_id returns caller defaults
    assert resolve_who1_device_meta(
        hass,
        SimpleNamespace(mac=None),
        None,
        "1015",
        config_entry_id=entry.entry_id,
        default_name="Illuminance 1015",
        default_manufacturer="BTicino",
        default_model="Light Sensor",
    ) == ("Illuminance 1015", "BTicino", "Light Sensor")

    # 2. Non-mapping platform section, non-WHO=1 entries, non-motion WHO=1 binary_sensor,
    #    non-matching address, and blank CONF_NAME/CONF_MANUFACTURER/CONF_DEVICE_MODEL
    platforms: dict[str, Any] = {
        "light": "not-a-mapping",
        "switch": {
            "bad_item": "not-a-dict",
            "who4_sw": {CONF_WHO: "4", CONF_WHERE: "1015", CONF_NAME: "Thermo"},
        },
        "binary_sensor": {
            "dry": {CONF_WHO: "25", CONF_WHERE: "1015", CONF_NAME: "Dry"},
            "non_motion": {
                CONF_WHO: "1",
                CONF_WHERE: "1015",
                CONF_DEVICE_CLASS: BinarySensorDeviceClass.DOOR,
                CONF_NAME: "Wrong Class",
            },
            "other_addr": {CONF_WHO: "1", CONF_WHERE: "1014", CONF_NAME: "Other"},
            "1015": {
                CONF_WHO: "1",
                CONF_WHERE: "0004",
                CONF_NAME: "  ",
                CONF_MANUFACTURER: "",
                CONF_DEVICE_MODEL: " ",
            },
        },
    }
    assert resolve_who1_device_meta(
        hass,
        gw,
        platforms,
        "04",
        config_entry_id=entry.entry_id,
        default_name="Illuminance 04",
        default_manufacturer="BTicino",
        default_model="Light Sensor",
    ) == ("Motion Sensor 04", "BTicino", "Motion Sensor")

    # 3. Registry lookup errors (dr.async_get and er.async_get) fail closed to defaults
    with patch(
        "custom_components.myhome.motion_sensor.dr.async_get",
        side_effect=RuntimeError("no dr"),
    ):
        assert resolve_who1_device_meta(
            hass,
            gw,
            {},
            "1015",
            config_entry_id=entry.entry_id,
            default_name="Illuminance 1015",
            default_manufacturer="BTicino",
            default_model="Light Sensor",
        ) == ("Illuminance 1015", "BTicino", "Light Sensor")

    # 4. Existing non-generic device preserved (incl. ZigBee identifier lookup)
    zb_gw = _mock_gateway(mac)
    zb_gw.is_zigbee_address_family = True
    dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-zigbee-7004444")},
        name="ZigBee Hallway",
        manufacturer="Legrand",
        model="067723",
    )
    assert resolve_who1_device_meta(
        hass,
        zb_gw,
        {},
        "700444401#9",
        config_entry_id=entry.entry_id,
        default_name="Illuminance 700444401#9",
        default_manufacturer="Legrand / BTicino",
        default_model="Light Sensor",
    ) == ("ZigBee Hallway", "Legrand", "067723")

    # 5. Generic Illuminance device with er.async_get error falls back to defaults
    clobbered_err = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-41")},
        name="Illuminance 41",
        manufacturer="BTicino",
        model="Light Sensor",
    )
    with patch(
        "custom_components.myhome.motion_sensor.er.async_get",
        side_effect=RuntimeError("no er"),
    ):
        assert resolve_who1_device_meta(
            hass,
            gw,
            {},
            "41",
            config_entry_id=entry.entry_id,
            default_name="Illuminance 41",
            default_manufacturer="BTicino",
            default_model="Light Sensor",
        ) == ("Illuminance 41", "BTicino", "Light Sensor")

    # 6. include_motion=False ignores generic Motion Sensor 42 and heals when light co-exists
    dev_motion_only = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-42")},
        name="Motion Sensor 42",
        manufacturer="BTicino",
        model="Motion Sensor",
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{mac}-42-motion",
        config_entry=entry,
        device_id=dev_motion_only.id,
    )
    assert resolve_who1_device_meta(
        hass,
        gw,
        {},
        "42",
        config_entry_id=entry.entry_id,
        default_name="Motion Sensor 42",
        default_manufacturer="BTicino",
        default_model="Motion Sensor",
        include_motion=False,
    ) == ("Motion Sensor 42", "BTicino", "Motion Sensor")

    # Co-resident light on clobbered device 41 heals to Light 41 / Lighting Device
    ent_reg.async_get_or_create(
        "light",
        DOMAIN,
        f"{mac}-1-41",
        config_entry=entry,
        device_id=clobbered_err.id,
    )
    assert resolve_who1_device_meta(
        hass,
        gw,
        {},
        "41",
        config_entry_id=entry.entry_id,
        default_name="Illuminance 41",
        default_manufacturer="BTicino",
        default_model="Light Sensor",
    ) == ("Light 41", "BTicino", "Lighting Device")

    # 7. Legacy DeviceRegistry fallback (lacking async_get_device_by_identifier) + config_entry scoping
    other_entry = _mock_entry(hass, _mock_gateway("00:03:50:11:58:99"))

    class _LegacyDeviceRegistry:
        def __init__(self, target_dev: Any) -> None:
            self._target_dev = target_dev

        def async_get_device(self, *, identifiers: set[tuple[str, str]]) -> Any:
            return self._target_dev

    with patch(
        "custom_components.myhome.motion_sensor.dr.async_get",
        return_value=_LegacyDeviceRegistry(clobbered_err),
    ):
        # Matching config_entry_id heals via fallback registry
        assert resolve_who1_device_meta(
            hass,
            gw,
            {},
            "41",
            config_entry_id=entry.entry_id,
            default_name="Illuminance 41",
            default_manufacturer="BTicino",
            default_model="Light Sensor",
        ) == ("Light 41", "BTicino", "Lighting Device")
        # Different config_entry_id must NOT leak cross-gateway device metadata
        assert resolve_who1_device_meta(
            hass,
            gw,
            {},
            "41",
            config_entry_id=other_entry.entry_id,
            default_name="Illuminance 41",
            default_manufacturer="BTicino",
            default_model="Light Sensor",
        ) == ("Illuminance 41", "BTicino", "Light Sensor")

    # 8. Non-canonical primary ("0004") matches canonical ("04") in DeviceRegistry + shares_who1_device
    dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-04")},
        name="Kitchen PIR",
        manufacturer="BTicino",
        model="Motion Sensor",
    )
    assert resolve_who1_device_meta(
        hass,
        gw,
        {},
        "0004",
        config_entry_id=entry.entry_id,
        default_name="Illuminance 0004",
        default_manufacturer="BTicino",
        default_model="Light Sensor",
    ) == ("Kitchen PIR", "BTicino", "Motion Sensor")
    assert shares_who1_device(gw, "1-1015", "1015") is True
    assert shares_who1_device(gw, "hallway_presence", "1015") is False
    assert shares_who1_device(zb_gw, "custom_key", "700444401#9") is True
    # Explicit CONF_WHO: None on a configured light still resolves via default_who="1"
    assert resolve_who1_device_meta(
        hass,
        gw,
        {"light": {"1-1015": {CONF_WHO: None, CONF_WHERE: "1015", CONF_NAME: "Hall Light"}}},
        "1015",
        config_entry_id=entry.entry_id,
        default_name="Motion Sensor 1015",
        default_manufacturer="BTicino",
        default_model="Motion Sensor",
        include_motion=False,
        require_registry_co_resident=True,
    ) == ("Hall Light", "BTicino", "Lighting Device")


@pytest.mark.asyncio
async def test_live_mhs1_hs4659_jsonl_bus_monitor_trace_replay(
    hass: HomeAssistant,
) -> None:
    """Replay the address-filtered v2.1.1 MyHomeServer1 (3.87.13) + HS4659 Bus Monitor JSONL trace (#1158)."""
    jsonl_path = (
        Path(__file__).resolve().parent
        / "fixtures"
        / "traces"
        / "issue_1158"
        / "myhome_trace_MyHomeServer1_HS4659_where1015_2026-12-21.jsonl"
    )
    records = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    header = records[0]
    assert header["schema"] == "myhome_bus_trace_v1"
    assert header["gateway_model"] == "MyHomeServer1"
    assert header["firmware_version"] == "3.87.13"
    assert header["redacted"] is True
    assert header["abbreviated"] is True

    # Privacy invariant: fixture contains strictly WHO=1 WHERE=1015 and anonymous WHERE=0 DIM 5/7 frames
    frames = [r for r in records if r.get("type") == "frame"]
    assert len(frames) == 16
    for rec in frames:
        assert rec["who"] == "1"
        assert rec["where"] in ("1015", "0")
        if rec["where"] == "0":
            assert rec["dimension"] in ("5", "7")

    # Replay Reload 1 (timeout=45, WHAT 34 -> WHAT 39 early clear) & Reload 2 (timeout=10, override-only)
    mac = "00:03:50:11:58:40"
    gw, pool = _make_pool_gateway(hass, mac)
    entry = _mock_entry(
        hass,
        gw,
        platforms={
            "binary_sensor": {
                "1015": {
                    CONF_WHO: "1",
                    CONF_WHERE: "1015",
                    CONF_NAME: "Presenza Corridoio Notte",
                    CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                    CONF_TIMEOUT: 45,
                }
            }
        },
    )
    added: list[MyHOMEMotionSensor] = []
    await binary_sensor_setup_entry(hass, entry, lambda ents: added.extend(ents))  # type: ignore[arg-type]
    assert len(added) == 1
    sensor = added[0]
    sensor.hass = hass
    sensor.entity_id = "binary_sensor.presenza_corridoio_notte_motion"
    sensor.async_write_ha_state = MagicMock()
    sensor.async_schedule_update_ha_state = MagicMock()

    # Reload 1 startup exchanges (seq 8..16) + WHAT 39 (seq 274)
    reload1_frames = [r for r in frames if r["seq"] <= 274]
    for rec in reload1_frames:
        if rec["direction"] == "tx":
            pool._in_flight_messages.append(OWNMessage.parse(rec["raw"]))
        elif rec["channel"] == "event":
            async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse(rec["raw"]))
            await hass.async_block_till_done()
    assert sensor.extra_state_attributes["Sensitivity"] == "very high"
    assert sensor.extra_state_attributes["Device timeout"] == 30.0
    assert sensor.extra_state_attributes["Timeout"] == 45.0
    assert sensor.extra_state_attributes["Supports motion end"] is True
    assert sensor.is_on is False
    assert sensor._timeout_unsub is None

    # Reload 2 override-only cycle (timeout=10 s, seq 1021 WHAT 34 without WHAT 39)
    sensor._timeout_override = timedelta(seconds=10)
    sensor._attr_extra_state_attributes["Timeout"] = 10.0
    seq_1021 = next(r for r in frames if r["seq"] == 1021)
    t0 = dt_util.utcnow()
    with patch("custom_components.myhome.binary_sensor.dt_util.utcnow", return_value=t0):
        async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse(seq_1021["raw"]))
        await hass.async_block_till_done()
    assert sensor.is_on is True
    assert sensor._timeout_unsub is not None
    async_fire_time_changed_exact(hass, t0 + timedelta(seconds=9.5))
    await hass.async_block_till_done()
    assert sensor.is_on is True
    async_fire_time_changed_exact(hass, t0 + timedelta(seconds=10.1))
    await hass.async_block_till_done()
    assert sensor.is_on is False
