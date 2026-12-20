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
from homeassistant.const import CONF_MAC, CONF_NAME, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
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
    CONF_ENTITIES,
    CONF_IGNORED_ADDRESSES,
    CONF_INVERTED,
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
from custom_components.myhome.gateway_sessions import CommandWorkerPool
from custom_components.myhome.light import MyHOMELight
from custom_components.myhome.light import async_setup_entry as light_setup_entry
from custom_components.myhome.motion_sensor import (
    has_motion_sensor_subentry,
    load_motion_sensor_subentries,
    parse_motion_sensor_timeout,
    parse_motion_sensor_where,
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
        with pytest.raises(ValueError):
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
        with pytest.raises(ValueError):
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

    # Broadcast 0 / 00 rejected for who="1"
    for broadcast in ("0", "00"):
        with pytest.raises(vol.Invalid):
            binary_sensor_schema(
                {"bcast": {"who": "1", "where": broadcast, "name": "Broadcast"}}
            )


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

    # 1015 upgraded in place: preserved unique_id, applied subentry timeout/inverted & linked subentry
    assert by_where["1015"].unique_id == bus_reg_1015.unique_id
    assert by_where["1015"]._timeout_override == timedelta(seconds=60)
    assert by_where["1015"]._inverted is True
    assert subentry_links[bus_reg_1015.unique_id] == "sub_1015"

    # 1014 upgraded via symbolic YAML: preserved unique_id, applied timeout=90, no subentry_id
    assert by_where["1014"].unique_id == bus_reg_1014.unique_id
    assert by_where["1014"]._timeout_override == timedelta(seconds=90)
    assert by_where["1014"]._inverted is True
    assert subentry_links[bus_reg_1014.unique_id] is None

    # 1011 untouched bus-discovered row
    assert by_where["1011"].unique_id == bus_reg_1011.unique_id
    assert subentry_links[bus_reg_1011.unique_id] is None

    # Moved subentry: old 1012 pruned, new 1013 created and linked to sub_moved
    assert ent_reg.async_get(stale_moved_1012.entity_id) is None
    assert by_where["1013"]._timeout_override == timedelta(seconds=45)
    assert subentry_links[str(by_where["1013"].unique_id)] == "sub_moved"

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
