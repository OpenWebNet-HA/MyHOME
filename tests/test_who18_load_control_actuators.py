"""Tests for WHO=18 load-control actuators (F522 / F523, Dimension 71 & WHAT 71/73/74, issue #1097).

Includes unit tests for address validation, Dimension 71 parsing, command builders
(both native OWNd >= 2.0.4 and OWNd==2.0.3 fallback), gateway capability gating,
YAML validation, F522 device co-location, companion button lifecycle/pruning,
and a full Home Assistant replay of the authentic real-hardware MyHomeServer1
+ F521 + F523 capture from issue #466.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_PASSWORD, CONF_PORT, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNCommand, OWNEnergyCommand, OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.binary_sensor import (
    MyHOMELoadControlBinarySensor,
    classify_binary_sensor_registry_entry,
)
from custom_components.myhome.binary_sensor import (
    async_setup_entry as binary_sensor_async_setup_entry,
)
from custom_components.myhome.button import (
    LoadControlEnableButtonEntity,
    LoadControlEndForceButtonEntity,
    LoadControlForceButtonEntity,
    prune_who18_actuator_buttons,
)
from custom_components.myhome.const import CONF_IGNORED_ADDRESSES, DOMAIN
from custom_components.myhome.discovery import prune_entity
from custom_components.myhome.gateway import (
    WHO18_ACTUATOR_COMMANDS_REFUSED,
)
from custom_components.myhome.load_control import (
    SIGNAL_NEW_LOAD_CONTROL_ACTUATOR,
    _parse_ascii_uint,
    build_enable_actuator,
    build_end_force_actuator,
    build_force_actuator,
    build_request_actuator_status,
    extract_load_control_where,
    normalize_load_control_where,
    parse_actuator_status,
    parse_load_control_button_unique_id,
    resolve_load_control_device_name,
    wire_load_control_where,
)
from custom_components.myhome.validate import binary_sensor_schema

MAC = "00:03:50:18:72:01"
TRACE_FILE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "traces"
    / "issue_466"
    / "myhome_trace_MyHomeServer1_WHO18_F523_load_control_2026-12-11.jsonl"
)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Pure helpers: addressing, Dimension 71 parsing, command builders
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected_norm", "expected_wire"),
    [
        ("71", "71", "71#0"),
        ("71#0", "71", "71#0"),
        ("72#0", "72", "72#0"),
        ("763", "763", "763#0"),
        ("763#0", "763", "763#0"),
        ("18-72#0", "72", "72#0"),
        ("18-77", "77", "77#0"),
        (72, "72", "72#0"),
    ],
)
def test_load_control_where_valid(raw: Any, expected_norm: str, expected_wire: str) -> None:
    """Valid actuator addresses 71..763 / 71#0..763#0 normalize cleanly."""
    assert normalize_load_control_where(raw) == expected_norm
    assert wire_load_control_where(raw) == expected_wire


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        True,
        False,
        "0",
        "7",
        "70",
        "70#0",
        "701",
        "701#0",
        "764",
        "764#0",
        "7255#0",
        "51",
        "51#0",
        "11",
        "72#1",
        "72#4#01",
        "72#0#4#01",
        "#72",
    ],
)
def test_load_control_where_invalid(raw: Any) -> None:
    """Reject out-of-range (>=64), zero, leading-zero, meter, non-#0, and F422-routed addresses."""
    assert normalize_load_control_where(raw) is None
    assert wire_load_control_where(raw) is None


def test_parse_actuator_status_all_flags_and_advanced_variants() -> None:
    """Decode all 6 Dimension 71 bits, including real-firmware 0/1 and WHO_18.pdf advanced=2."""
    ev_shed = OWNMessage.parse("*#18*72#0*71*1*0*0*0*0*0##")
    status_shed = parse_actuator_status(ev_shed)
    assert status_shed is not None
    assert status_shed.disabled is True
    assert status_shed.forced is False
    assert status_shed.below_threshold is False
    assert status_shed.protection is False
    assert status_shed.local_phase is False
    assert status_shed.advanced is False
    assert status_shed.advanced_mode == "basic"
    assert status_shed.advanced_raw == 0
    assert extract_load_control_where(ev_shed) == "72"

    ev_all_set = OWNMessage.parse("*#18*75#0*71*1*1*1*1*1*1##")
    status_all = parse_actuator_status(ev_all_set)
    assert status_all is not None
    assert status_all.disabled is True
    assert status_all.forced is True
    assert status_all.below_threshold is True
    assert status_all.protection is True
    assert status_all.local_phase is True
    assert status_all.advanced is True
    assert status_all.advanced_mode == "advanced"
    assert status_all.advanced_raw == 1

    # WHO_18.pdf specifies advanced=2 for Basic; accept gracefully as basic / advanced=False.
    ev_pdf_basic = OWNMessage.parse("*#18*72#0*71*0*0*0*0*0*2##")
    status_pdf = parse_actuator_status(ev_pdf_basic)
    assert status_pdf is not None
    assert status_pdf.disabled is False
    assert status_pdf.advanced is False
    assert status_pdf.advanced_mode == "basic"
    assert status_pdf.advanced_raw == 2

    # Native actuator_status with ASCII string advanced_mode parses cleanly via _parse_ascii_uint.
    status_str_adv = parse_actuator_status(
        SimpleNamespace(
            who=18,
            is_dimension_writing=False,
            is_dimension_request=False,
            dimension_param=[],
            message_type="actuator_status",
            is_disabled=False,
            is_forced=False,
            is_below_threshold=False,
            is_in_protection=False,
            is_local_phase_disabled=False,
            advanced_mode="2",
        )
    )
    assert status_str_adv is not None
    assert status_str_adv.advanced is False
    assert status_str_adv.advanced_mode == "basic"
    assert status_str_adv.advanced_raw == 2

    # Malformed parameterized Dimension 71 frames (*#18*72#0*71#1*...##) must be rejected.
    ev_param = OWNMessage.parse("*#18*72#0*71#1*0*0*0*0*0*0##")
    assert parse_actuator_status(ev_param) is None

    # Synthetic frames lacking native OWNd actuator_status or carrying dimension_param are rejected.
    legacy_msg = SimpleNamespace(
        who=18,
        is_general=False,
        is_dimension_writing=False,
        is_dimension_request=False,
        message_type=None,
        dimension=71,
        dimension_value=["1", "0", "1", "0", "1", "2"],
    )
    assert parse_actuator_status(legacy_msg) is None
    assert (
        parse_actuator_status(
            SimpleNamespace(
                who=18,
                is_dimension_writing=False,
                is_dimension_request=False,
                dimension_param=["1"],
                message_type="actuator_status",
                is_disabled=False,
                is_forced=False,
                is_below_threshold=False,
                is_in_protection=False,
                is_local_phase_disabled=False,
                advanced_mode=0,
            )
        )
        is None
    )


def test_parse_actuator_status_ignores_non_dim71_and_invalid_frames() -> None:
    """Power, energy, requests, F455 command echoes, and malformed DIM 71 frames return None."""
    for raw in (
        "*#18*72#0*113*250##",
        "*#18*72#0*51*12345##",
        "*#18*72#0*71##",
        "*18*71*72#0##",
        "*18*73*72#0##",
        "*18*73#15*72#0##",
        "*18*74*72#0##",
        "*#18*72#0*71*1*0*0##",
        "*#18*72#0*71*2*0*0*0*0*0##",
        "*#18*72#0*71*0*0*0*0*0*9##",
        "*#18*72#0*71#1*0*0*0*0*0*0##",
        "*1*0*72##",
    ):
        msg = OWNMessage.parse(raw)
        assert parse_actuator_status(msg) is None, f"Should not parse as DIM 71 status: {raw}"


def test_extract_load_control_where_rejects_bare_f422_and_non_zero_suffix() -> None:
    """Bare 7N without #0, non-#0 suffixes, and F422 routing parameters are rejected on wire frames."""
    assert extract_load_control_where(OWNMessage.parse("*#18*72*71*1*0*0*0*0*0##")) is None
    assert extract_load_control_where(OWNMessage.parse("*#18*72#1*71*1*0*0*0*0*0##")) is None
    assert extract_load_control_where(OWNMessage.parse("*#18*72#4#01*71*1*0*0*0*0*0##")) is None
    assert extract_load_control_where(OWNMessage.parse("*#18*764#0*71*1*0*0*0*0*0##")) is None
    assert (
        extract_load_control_where(
            SimpleNamespace(who=18, is_general=False, target_address=None, where="72")
        )
        is None
    )


def test_command_builders_native_and_ownd203_fallback() -> None:
    """Command builders emit exact wire frames both with native OWNd methods and OWNd==2.0.3 fallback."""
    assert str(build_request_actuator_status("72")) == "*#18*72#0*71##"
    assert str(build_request_actuator_status("72#0")) == "*#18*72#0*71##"
    assert str(build_enable_actuator("72")) == "*18*71*72#0##"
    assert str(build_force_actuator("72")) == "*18*73*72#0##"
    assert str(build_force_actuator("72", 15)) == "*18*73#15*72#0##"
    assert str(build_end_force_actuator("72")) == "*18*74*72#0##"

    assert build_request_actuator_status("764#0") is None
    assert build_enable_actuator("51") is None
    assert build_force_actuator("72#1") is None
    assert build_end_force_actuator("70#0") is None

    for bad_duration in (0, 255, -1, True, False):
        with pytest.raises(ValueError, match="WHO 18 force duration_tens must be an int"):
            build_force_actuator("72", bad_duration)  # type: ignore[arg-type]

    # Exercise explicit OWNd==2.0.3 fallback (when OWNEnergyCommand lacks the new classmethods)
    with (
        patch.object(OWNEnergyCommand, "request_actuator_status", None, create=True),
        patch.object(OWNEnergyCommand, "enable_actuator", None, create=True),
        patch.object(OWNEnergyCommand, "force_actuator", None, create=True),
        patch.object(OWNEnergyCommand, "end_force_actuator", None, create=True),
    ):
        assert str(build_request_actuator_status("72")) == "*#18*72#0*71##"
        assert str(build_enable_actuator("72")) == "*18*71*72#0##"
        assert str(build_force_actuator("72")) == "*18*73*72#0##"
        assert str(build_force_actuator("72", 15)) == "*18*73#15*72#0##"
        assert str(build_end_force_actuator("72")) == "*18*74*72#0##"


# ─────────────────────────────────────────────────────────────────────────────
# 2. YAML validation & gateway model capability gating
# ─────────────────────────────────────────────────────────────────────────────


def test_binary_sensor_yaml_schema_who18() -> None:
    """YAML binary_sensor schema supports who=18 71..763 / 71#0..763#0 and rejects invalid forms."""
    valid = binary_sensor_schema(
        {
            "oven_lc": {
                "who": "18",
                "where": "72#0",
                "name": "Oven Load Control",
            }
        }
    )
    cfg = valid["18-72"]
    assert cfg["who"] == "18"
    assert cfg["where"] == "72"
    assert cfg["class"] == BinarySensorDeviceClass.PROBLEM

    for bad_cfg in (
        {"who": "18", "where": "764#0", "name": "Bad Range"},
        {"who": "18", "where": "51", "name": "Meter Not Actuator"},
        {"who": "18", "where": "72#0", "name": "Inverted", "inverted": True},
        {"who": "18", "where": "72#0", "name": "Routed", "interface": "01"},
    ):
        with pytest.raises(vol.Invalid):
            binary_sensor_schema({"bad": bad_cfg})


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("MyHomeServer1", True),
        ("F454", True),
        ("F455", True),
        ("F461", True),
        ("MH200N", True),
        ("MH201", True),
        ("MH202", True),
        ("F453AV", True),
        ("F453", False),
        ("F450", False),
        ("H4684", False),
        ("MH200", False),
    ],
)
async def test_gateway_supports_who18_actuator_commands(
    hass: HomeAssistant, model: str, expected: bool
) -> None:
    """Gateway capability gate matches own-firmware-oracle energy-actuators verdicts."""
    entry = await _setup_entry(hass, model=model)
    handler = entry.runtime_data.gateway
    assert handler.supports_who18_actuator_commands is expected
    assert (model.upper() in WHO18_ACTUATOR_COMMANDS_REFUSED) is (not expected)


def test_classify_binary_sensor_registry_entry_who18_not_who25_or_who1_where18() -> None:
    """WHO=18 load-control binary sensors classify as WHO=18 without hijacking WHO=1/25 at WHERE=18."""
    reg_lc = MagicMock(
        unique_id=f"{MAC}-18-72-load-control",
        original_device_class=BinarySensorDeviceClass.PROBLEM,
    )
    assert classify_binary_sensor_registry_entry(reg_lc, MAC, MAC) == ("18", "72")

    reg_prob = MagicMock(
        unique_id=f"{MAC}-18-72-problem",
        original_device_class=BinarySensorDeviceClass.PROBLEM,
    )
    assert classify_binary_sensor_registry_entry(reg_prob, MAC, MAC) == ("18", "72")

    # WHO=1 motion sensor discovered at SCS lighting address WHERE=18 (A=1, PL=8)
    reg_motion_18 = MagicMock(
        unique_id=f"{MAC}-18-motion",
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    assert classify_binary_sensor_registry_entry(reg_motion_18, MAC, MAC) == ("1", "18")

    reg_motion_1_18 = MagicMock(
        unique_id=f"{MAC}-1-18-motion",
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    assert classify_binary_sensor_registry_entry(reg_motion_1_18, MAC, MAC) == ("1", "18")

    # Legacy WHO=25 dry contacts at WHERE=18 (including device_class=problem) stay WHO=25
    reg_opening_18 = MagicMock(
        unique_id=f"{MAC}-18-opening",
        original_device_class=BinarySensorDeviceClass.OPENING,
    )
    assert classify_binary_sensor_registry_entry(reg_opening_18, MAC, MAC) == ("25", "18")

    reg_dc_prob_18 = MagicMock(
        unique_id=f"{MAC}-18-problem",
        original_device_class=BinarySensorDeviceClass.PROBLEM,
    )
    assert classify_binary_sensor_registry_entry(reg_dc_prob_18, MAC, MAC) == ("25", "18")


# ─────────────────────────────────────────────────────────────────────────────
# 3. Real-hardware issue #466 bus trace replay & full HA integration lifecycle
# ─────────────────────────────────────────────────────────────────────────────


def _gateway_patches() -> list[Any]:
    return [
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.send"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.send_status_request"),
    ]


async def _setup_entry(
    hass: HomeAssistant,
    *,
    model: str = "MyHomeServer1",
    options: dict[str, Any] | None = None,
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: MAC,
            "name": model,
            "model": model,
        },
        options=options or {},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    patches = _gateway_patches()
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()
    gw = entry.runtime_data.gateway
    gw._available = True
    gw._notify_availability()
    await hass.async_block_till_done()
    return entry


async def _dispatch_raw(hass: HomeAssistant, raw: str) -> None:
    msg = OWNMessage.parse(raw)
    assert msg is not None, f"Failed to parse {raw}"
    async_dispatcher_send(hass, f"myhome_message_{MAC}", msg)
    await hass.async_block_till_done()


async def test_issue_466_f523_load_control_trace_replay_end_to_end(hass: HomeAssistant) -> None:
    """Replay the authentic MyHomeServer1 + F521 + F523 issue #466 capture end to end."""
    assert TRACE_FILE.is_file(), f"Trace fixture missing: {TRACE_FILE}"
    records = [json.loads(line) for line in TRACE_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 31

    entry = await _setup_entry(hass, model="MyHomeServer1")
    gateway = entry.runtime_data.gateway

    def _ack_future(*_args: Any, **_kwargs: Any) -> asyncio.Future[None]:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        fut.set_result(None)
        return fut

    def _nack_future(*_args: Any, **_kwargs: Any) -> asyncio.Future[None]:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        setattr(fut, "_gateway_nack", True)
        fut.cancel()
        return fut

    gateway.send = AsyncMock(side_effect=_ack_future)
    gateway.send_status_request = AsyncMock()

    reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    # Phase 1: F521 sheds loads 71..75 (lines 1-10: *1*0*7n## + *#18*7n#0*71*1*0*0*0*0*0##)
    for rec in records[:10]:
        assert rec["type"] == "frame" and rec["direction"] == "rx"
        await _dispatch_raw(hass, rec["raw"])

    for n in range(1, 6):
        where = f"7{n}"
        # Existing WHO 1 light entity remains independent & OFF
        light_eid = reg.async_get_entity_id("light", DOMAIN, f"{MAC}-1-{where}")
        assert light_eid is not None
        assert hass.states.get(light_eid).state == STATE_OFF  # type: ignore[union-attr]

        # WHO 18 binary_sensor discovered & ON (Problem = load disconnected)
        bs_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-{where}-load-control")
        assert bs_eid is not None
        bs_state = hass.states.get(bs_eid)
        assert bs_state is not None
        assert bs_state.state == STATE_ON
        assert bs_state.attributes["device_class"] == BinarySensorDeviceClass.PROBLEM
        assert bs_state.attributes["where"] == f"{where}#0"
        assert bs_state.attributes["forced"] is False
        assert bs_state.attributes["below_threshold"] is None
        assert bs_state.attributes["protection"] is False
        assert bs_state.attributes["local_phase"] is False
        assert bs_state.attributes["advanced"] is False
        assert bs_state.attributes["advanced_mode"] == "basic"

        # WHO 18 device is separate from WHO 1 light device
        light_ent = reg.async_get(light_eid)
        bs_ent = reg.async_get(bs_eid)
        assert light_ent is not None and bs_ent is not None
        assert light_ent.device_id != bs_ent.device_id

        # Three companion buttons created on the SAME WHO 18 device
        for suffix in ("enable", "force", "end-force"):
            btn_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-{where}-{suffix}")
            assert btn_eid is not None, f"Missing button {suffix} for {where}"
            btn_ent = reg.async_get(btn_eid)
            assert btn_ent is not None
            assert btn_ent.device_id == bs_ent.device_id

        # NO WHO 25 Invert-state switch created for WHO 18 binary sensor
        assert reg.async_get_entity_id("switch", DOMAIN, f"{MAC}-18-{where}-invert") is None
        assert reg.async_get_entity_id("switch", DOMAIN, f"{MAC}-25-{where}-invert") is None

    # Phase 2: Physical F523 button press 1 (forced=True, disabled=False) & press 2 (normal)
    # Test 71#0 step by step (lines 11-13)
    await _dispatch_raw(hass, records[10]["raw"])  # *1*1*71##
    await _dispatch_raw(hass, records[11]["raw"])  # *#18*71#0*71*0*1*0*0*0*0##
    bs71 = hass.states.get(
        reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-71-load-control")  # type: ignore[arg-type]
    )
    assert bs71 is not None
    assert bs71.state == STATE_OFF
    assert bs71.attributes["forced"] is True

    await _dispatch_raw(hass, records[12]["raw"])  # *#18*71#0*71*0*0*0*0*0*0##
    bs71_after = hass.states.get(
        reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-71-load-control")  # type: ignore[arg-type]
    )
    assert bs71_after is not None
    assert bs71_after.state == STATE_OFF
    assert bs71_after.attributes["forced"] is False

    # Replay remaining physical presses (lines 14-25)
    for rec in records[13:25]:
        await _dispatch_raw(hass, rec["raw"])

    for n in range(1, 6):
        bs_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-7{n}-load-control")
        assert bs_eid is not None
        st = hass.states.get(bs_eid)
        assert st is not None
        assert st.state == STATE_OFF
        assert st.attributes["forced"] is False

    # Phase 3: Re-shed of 72#0 (line 28: *#18*72#0*71*1*0*0*0*0*0##)
    assert records[27]["raw"] == "*#18*72#0*71*1*0*0*0*0*0##"
    await _dispatch_raw(hass, records[27]["raw"])
    bs72_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control")
    assert bs72_eid is not None
    assert hass.states.get(bs72_eid).state == STATE_ON  # type: ignore[union-attr]

    # Press HA Enable button -> sends exact frame *18*71*72#0## (line 29)
    assert records[28]["raw"] == "*18*71*72#0##"
    enable72_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-enable")
    assert enable72_eid is not None
    await hass.services.async_call("button", "press", {"entity_id": enable72_eid}, blocking=True)
    gateway.send.assert_awaited_once()
    sent_cmd = gateway.send.await_args.args[0]
    assert str(sent_cmd) == "*18*71*72#0##"

    # Actuator answers 176 ms later (line 31: *#18*72#0*71*0*0*0*0*0*0##) -> state returns OFF
    assert records[30]["raw"] == "*#18*72#0*71*0*0*0*0*0*0##"
    await _dispatch_raw(hass, records[30]["raw"])
    assert hass.states.get(bs72_eid).state == STATE_OFF  # type: ignore[union-attr]

    # Verify Force and End-force button presses send exact frames
    gateway.send.reset_mock()
    force72_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-force")
    end_force72_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-end-force")
    assert force72_eid is not None and end_force72_eid is not None

    await hass.services.async_call("button", "press", {"entity_id": force72_eid}, blocking=True)
    assert str(gateway.send.await_args.args[0]) == "*18*73*72#0##"

    gateway.send.reset_mock()
    await hass.services.async_call("button", "press", {"entity_id": end_force72_eid}, blocking=True)
    assert str(gateway.send.await_args.args[0]) == "*18*74*72#0##"

    # NACK on button press raises HomeAssistantError visibly
    gateway.send = AsyncMock(side_effect=_nack_future)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("button", "press", {"entity_id": enable72_eid}, blocking=True)

    # F455 command echo arriving on event session does NOT corrupt state
    await _dispatch_raw(hass, "*18*71*72#0##")
    assert hass.states.get(bs72_eid).state == STATE_OFF  # type: ignore[union-attr]

    # Verify F522 co-location: power sensor on 72#0 shares the EXACT same WHO 18 device
    await _dispatch_raw(hass, "*#18*72#0*113*420##")
    power72_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-18-72-power")
    assert power72_eid is not None
    power72_ent = reg.async_get(power72_eid)
    bs72_ent = reg.async_get(bs72_eid)
    assert power72_ent is not None and bs72_ent is not None
    assert power72_ent.device_id == bs72_ent.device_id
    dev72 = dev_reg.async_get(bs72_ent.device_id)
    assert dev72 is not None
    assert (DOMAIN, f"{MAC}-18-72") in dev72.identifiers
    assert hass.states.get(power72_eid).state == "420"  # type: ignore[union-attr]
    # Binary sensor state remains unaffected by DIM 113 power frames
    assert hass.states.get(bs72_eid).state == STATE_OFF  # type: ignore[union-attr]


async def test_f523_restore_and_companion_pruning_preserves_f522_sensors(
    hass: HomeAssistant,
) -> None:
    """Deleting the load-control binary_sensor prunes its 3 WHO=18 buttons without touching F522 power."""
    entry = await _setup_entry(hass, model="MyHomeServer1")
    await _dispatch_raw(hass, "*#18*72#0*113*150##")
    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")

    reg = er.async_get(hass)
    bs_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control")
    power_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-18-72-power")
    assert bs_eid is not None and power_eid is not None
    for suffix in ("enable", "force", "end-force"):
        assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-{suffix}") is not None

    # Unload & reload: registry restores binary_sensor + 3 buttons + previous state
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    patches = _gateway_patches()
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()
    entry.runtime_data.gateway._available = True
    entry.runtime_data.gateway._notify_availability()
    await hass.async_block_till_done()

    restored_state = hass.states.get(bs_eid)
    assert restored_state is not None
    assert restored_state.state == STATE_ON
    assert restored_state.attributes["where"] == "72#0"
    assert restored_state.attributes["forced"] is False
    assert restored_state.attributes["below_threshold"] is None
    assert restored_state.attributes["advanced"] is False
    assert restored_state.attributes["advanced_mode"] == "basic"
    for suffix in ("enable", "force", "end-force"):
        assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-{suffix}") is not None

    # Remove binary_sensor: prunes its 3 buttons, keeps F522 power sensor intact
    reg.async_remove(bs_eid)
    await hass.async_block_till_done()
    for suffix in ("enable", "force", "end-force"):
        assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-{suffix}") is None
    assert reg.async_get(power_eid) is not None


async def test_f453_omits_and_prunes_who18_actuator_buttons_and_skips_dim71_poll(
    hass: HomeAssistant,
) -> None:
    """Gen 1A F453 does not create WHO=18 actuator buttons, prunes stale ones, and skips DIM 71 poll."""
    entry = await _setup_entry(hass, model="F453")
    gateway = entry.runtime_data.gateway
    gateway.send_status_request = AsyncMock()
    assert gateway.supports_who18_actuator_commands is False

    reg = er.async_get(hass)
    # Seed stale WHO 18 button in registry and verify pruning
    stale = reg.async_get_or_create(
        "button",
        DOMAIN,
        f"{MAC}-18-72-enable",
        config_entry=entry,
    )
    assert prune_who18_actuator_buttons(hass, entry, gateway) == 1
    assert reg.async_get(stale.entity_id) is None

    # Even if a DIM 71 frame were injected, F453 creates NO WHO=18 actuator buttons
    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")
    for suffix in ("enable", "force", "end-force"):
        assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-{suffix}") is None

    # Direct async_update on F453 must NOT send *#18*72#0*71## (F453 NACKs it)
    sensor = MyHOMELoadControlBinarySensor(
        hass=hass,
        name="Load Control Actuator 72",
        entity_name=None,
        device_id="72",
        where="72",
        manufacturer="BTicino",
        model="F523",
        gateway=gateway,
    )
    assert sensor._poll_on_add is False
    await sensor.async_update()
    gateway.send_status_request.assert_not_awaited()

    # Button entities report unavailable on F453
    btn = LoadControlEnableButtonEntity(
        hass=hass,
        name="Load Control Actuator 72",
        device_id="72",
        where="72",
        manufacturer="BTicino",
        model="F523",
        gateway=gateway,
    )
    assert btn.available is False
    assert isinstance(
        LoadControlForceButtonEntity(
            hass=hass,
            name="Load Control Actuator 72",
            device_id="72",
            where="72",
            manufacturer="BTicino",
            model="F523",
            gateway=gateway,
        ),
        LoadControlForceButtonEntity,
    )
    assert isinstance(
        LoadControlEndForceButtonEntity(
            hass=hass,
            name="Load Control Actuator 72",
            device_id="72",
            where="72",
            manufacturer="BTicino",
            model="F523",
            gateway=gateway,
        ),
        LoadControlEndForceButtonEntity,
    )


async def test_ignored_who18_actuator_address_suppressed(hass: HomeAssistant) -> None:
    """Ignoring 18/72#0 suppresses discovery of both binary_sensor and companion buttons."""
    await _setup_entry(
        hass,
        model="MyHomeServer1",
        options={CONF_IGNORED_ADDRESSES: ["18/72#0"]},
    )
    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")
    reg = er.async_get(hass)
    assert reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control") is None
    for suffix in ("enable", "force", "end-force"):
        assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-{suffix}") is None


async def test_binary_sensor_async_update_sends_dim71_request(hass: HomeAssistant) -> None:
    """Calling async_update on a supported gateway sends *#18*72#0*71##."""
    entry = await _setup_entry(hass, model="MyHomeServer1")
    gateway = entry.runtime_data.gateway
    gateway.send_status_request = AsyncMock()

    sensor = MyHOMELoadControlBinarySensor(
        hass=hass,
        name="Load Control Actuator 72",
        entity_name=None,
        device_id="72",
        where="72",
        manufacturer="BTicino",
        model="F523",
        gateway=gateway,
    )
    assert sensor._poll_on_add is True
    await sensor.async_update()
    gateway.send_status_request.assert_awaited_once()
    assert str(gateway.send_status_request.await_args.args[0]) == "*#18*72#0*71##"


async def test_yaml_who18_binary_sensor_preserves_registry_across_reload(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Reloading a YAML-configured WHO=18 binary_sensor preserves custom entity_id and YAML metadata."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        f"""
{MAC}:
  binary_sensor:
    oven_lc:
      who: "18"
      where: "72#0"
      name: "Oven Load Control"
""",
        encoding="utf-8",
    )
    entry = await _setup_entry(
        hass,
        model="MyHomeServer1",
        options={"file_path": str(yaml_file)},
    )
    reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    bs_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control")
    assert bs_eid is not None
    bs_ent = reg.async_get(bs_eid)
    assert bs_ent is not None and bs_ent.device_id is not None
    dev = dev_reg.async_get(bs_ent.device_id)
    assert dev is not None and dev.name == "Oven Load Control"

    # Customize entity_id and user-defined entity name before reload
    reg.async_update_entity(
        bs_eid,
        new_entity_id="binary_sensor.custom_oven_shed",
        name="Custom Oven Shed",
    )
    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")
    assert hass.states.get("binary_sensor.custom_oven_shed").state == STATE_ON  # type: ignore[union-attr]

    # Reload entry: registry entry & customizations MUST survive (never pruned & recreated)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    patches = _gateway_patches()
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()
    entry.runtime_data.gateway._available = True
    entry.runtime_data.gateway._notify_availability()
    await hass.async_block_till_done()

    reloaded = reg.async_get("binary_sensor.custom_oven_shed")
    assert reloaded is not None
    assert reloaded.name == "Custom Oven Shed"
    assert reloaded.unique_id == f"{MAC}-18-72-load-control"
    assert reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control") == "binary_sensor.custom_oven_shed"
    reloaded_state = hass.states.get("binary_sensor.custom_oven_shed")
    assert reloaded_state is not None and reloaded_state.state == STATE_ON
    for suffix in ("enable", "force", "end-force"):
        assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-{suffix}") is not None


async def test_who25_yaml_key_72_coexists_with_discovered_who18_actuator_across_reload(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """A WHO=25 YAML binary_sensor at '72' does not prune or leak metadata into WHO=18 '72#0'."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        f"""
{MAC}:
  binary_sensor:
    "72":
      who: "25"
      where: "72"
      name: "Front Door Contact"
      class: door
""",
        encoding="utf-8",
    )
    entry = await _setup_entry(
        hass,
        model="MyHomeServer1",
        options={"file_path": str(yaml_file)},
    )
    reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    # Discover WHO=18 actuator 72#0 on the bus
    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")
    who18_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control")
    who25_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-25-72-door")
    assert who18_eid is not None and who25_eid is not None

    who18_ent = reg.async_get(who18_eid)
    who25_ent = reg.async_get(who25_eid)
    assert who18_ent is not None and who25_ent is not None
    assert who18_ent.device_id != who25_ent.device_id
    who18_dev = dev_reg.async_get(who18_ent.device_id)  # type: ignore[arg-type]
    assert who18_dev is not None
    assert who18_dev.name == "Load Control Actuator 72"

    # Reload entry: neither entity is pruned, and WHO=18 keeps its own name/metadata
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    patches = _gateway_patches()
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()
    entry.runtime_data.gateway._available = True
    entry.runtime_data.gateway._notify_availability()
    await hass.async_block_till_done()

    assert reg.async_get(who25_eid) is not None
    assert reg.async_get(who18_eid) is not None
    assert hass.states.get(who18_eid).state == STATE_ON  # type: ignore[union-attr]
    who18_dev_after = dev_reg.async_get(reg.async_get(who18_eid).device_id)  # type: ignore[union-attr, arg-type]
    assert who18_dev_after is not None
    assert who18_dev_after.name == "Load Control Actuator 72"
    for suffix in ("enable", "force", "end-force"):
        assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-{suffix}") is not None


async def test_f450_setup_prunes_both_who14_and_who18_buttons(hass: HomeAssistant) -> None:
    """F450 (refusing both WHO=14 and WHO=18) prunes BOTH stale WHO=14 and WHO=18 buttons on setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: MAC,
            "name": "F450",
            "model": "F450",
        },
        options={},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    stale_who14 = reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-1-12-disable", config_entry=entry
    )
    stale_who18 = reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-18-72-enable", config_entry=entry
    )

    patches = _gateway_patches()
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()

    assert reg.async_get(stale_who14.entity_id) is None
    assert reg.async_get(stale_who18.entity_id) is None


# ─────────────────────────────────────────────────────────────────────────────
# 4. Compatibility, defensive edge cases, and registry / pruning branch coverage
# ─────────────────────────────────────────────────────────────────────────────


def test_parse_ascii_uint_and_extract_where_edge_cases() -> None:
    """Cover bool/int/invalid uint inputs and general/fallback WHERE extraction."""
    assert _parse_ascii_uint(True) is None
    assert _parse_ascii_uint(False) is None
    assert _parse_ascii_uint(0) == 0
    assert _parse_ascii_uint(2) == 2
    assert _parse_ascii_uint(-1) is None
    assert _parse_ascii_uint("abc") is None
    assert _parse_ascii_uint(None) is None

    # Non-WHO=18 message is rejected
    assert extract_load_control_where(SimpleNamespace(who=1, where="72")) is None
    # General address (is_general=True) is rejected
    assert extract_load_control_where(SimpleNamespace(who=18, is_general=True, where="0")) is None
    # Fallback to `where` when `target_address` is absent/empty
    assert (
        extract_load_control_where(
            SimpleNamespace(who=18, is_general=False, target_address=None, where="72#0")
        )
        == "72"
    )


def test_parse_actuator_status_typed_ownd204_and_malformed_inputs() -> None:
    """Cover OWNd>=2.0.4 typed properties, dimension-writing rejection, and invalid raw payloads."""
    # Dimension-writing frames are rejected
    assert (
        parse_actuator_status(SimpleNamespace(who=18, is_dimension_writing=True, dimension=71))
        is None
    )
    # Non-digit raw dimension_value items are rejected
    assert (
        parse_actuator_status(
            SimpleNamespace(
                who=18,
                dimension=71,
                dimension_value=["x", "0", "0", "0", "0", "0"],
            )
        )
        is None
    )
    # Dimension 71 with missing/empty dimension_value is rejected
    assert parse_actuator_status(SimpleNamespace(who=18, dimension=71, dimension_value=None)) is None
    assert parse_actuator_status(SimpleNamespace(who=18, dimension=71, dimension_value=[])) is None

    # Synthetic OWNd >= 2.0.4 typed event with full typed properties
    typed_full = SimpleNamespace(
        who=18,
        message_type="actuator_status",
        is_disabled=True,
        is_forced=False,
        is_below_threshold=True,
        is_in_protection=False,
        is_local_phase_disabled=True,
        advanced_mode=1,
        is_advanced=True,
        advanced_mode_name="advanced",
        dimension=71,
        dimension_value=["1", "0", "1", "0", "1", "1"],
    )
    status_full = parse_actuator_status(typed_full)
    assert status_full is not None
    assert status_full.disabled is True
    assert status_full.forced is False
    assert status_full.below_threshold is True
    assert status_full.protection is False
    assert status_full.local_phase is True
    assert status_full.advanced is True
    assert status_full.advanced_mode == "advanced"
    assert status_full.advanced_raw == 1

    # Synthetic OWNd >= 2.0.4 typed event without optional is_advanced / advanced_mode_name
    typed_min = SimpleNamespace(
        who=18,
        message_type="actuator_status",
        is_disabled=False,
        is_forced=True,
        is_below_threshold=False,
        is_in_protection=False,
        is_local_phase_disabled=False,
        advanced_mode=2,
    )
    status_min = parse_actuator_status(typed_min)
    assert status_min is not None
    assert status_min.disabled is False
    assert status_min.forced is True
    assert status_min.advanced is False
    assert status_min.advanced_mode == "basic"
    assert status_min.advanced_raw == 2


def test_command_builders_delegate_to_ownd204_classmethods() -> None:
    """When OWNEnergyCommand exposes OWNd>=2.0.4 actuator builders, delegation uses them."""
    req_cmd = OWNCommand.parse("*#18*72#0*71##")
    en_cmd = OWNCommand.parse("*18*71*72#0##")
    force_cmd = OWNCommand.parse("*18*73*72#0##")
    force_timed_cmd = OWNCommand.parse("*18*73#15*72#0##")
    end_cmd = OWNCommand.parse("*18*74*72#0##")

    def _fake_force(where: str, duration_tens: int | None = None) -> OWNCommand | None:
        return force_timed_cmd if duration_tens is not None else force_cmd

    with (
        patch.object(
            OWNEnergyCommand, "request_actuator_status", MagicMock(return_value=req_cmd), create=True
        ) as mock_req,
        patch.object(
            OWNEnergyCommand, "enable_actuator", MagicMock(return_value=en_cmd), create=True
        ) as mock_en,
        patch.object(
            OWNEnergyCommand, "force_actuator", MagicMock(side_effect=_fake_force), create=True
        ) as mock_force,
        patch.object(
            OWNEnergyCommand, "end_force_actuator", MagicMock(return_value=end_cmd), create=True
        ) as mock_end,
    ):
        assert build_request_actuator_status("72") is req_cmd
        assert build_enable_actuator("72") is en_cmd
        assert build_force_actuator("72") is force_cmd
        assert build_force_actuator("72", 15) is force_timed_cmd
        assert build_end_force_actuator("72") is end_cmd

    mock_req.assert_called_once_with("72#0")
    mock_en.assert_called_once_with("72#0")
    assert mock_force.call_args_list[0].args == ("72#0",)
    assert mock_force.call_args_list[1].args == ("72#0", 15)
    mock_end.assert_called_once_with("72#0")


async def test_binary_sensor_symbolic_config_invalid_where_entity_name_and_restore(
    hass: HomeAssistant,
) -> None:
    """Cover symbolic WHO=18 config lookup, invalid where skip, entity_name, legacy dr, and restore fallback."""
    entry = await _setup_entry(hass, model="MyHomeServer1")
    gateway = entry.runtime_data.gateway
    reg = er.async_get(hass)

    # Restore fallback when `advanced_mode` attribute is missing/empty
    sensor = MyHOMELoadControlBinarySensor(
        hass=hass,
        name="Oven Load",
        entity_name="Oven Shed",
        device_id="72",
        where="72",
        manufacturer="BTicino",
        model="F523",
        gateway=gateway,
    )
    assert sensor._attr_name == "Oven Shed"
    await sensor.async_restore_last_state(
        State(
            "binary_sensor.oven_shed",
            STATE_ON,
            {
                "forced": False,
                "below_threshold": False,
                "protection": False,
                "local_phase": False,
                "advanced": True,
                "advanced_mode": "",
            },
        )
    )
    assert sensor._status is not None
    assert sensor._status.advanced is True
    assert sensor._status.advanced_mode == "advanced"
    assert sensor.extra_state_attributes["below_threshold"] is False

    # Legacy DeviceRegistry fallback (no async_get_device_by_identifier) during bus discovery
    real_dr = dr.async_get(hass)

    class _LegacyDeviceRegistry:
        def __init__(self, real: Any, device: Any) -> None:
            self._real = real
            self.async_get_device = MagicMock(return_value=device)

        def __getattr__(self, name: str) -> Any:
            if name == "async_get_device_by_identifier":
                raise AttributeError(name)
            return getattr(self._real, name)

    legacy_dev = SimpleNamespace(name_by_user=None, name="Legacy F523 73")
    legacy_dr = _LegacyDeviceRegistry(real_dr, legacy_dev)
    with patch("custom_components.myhome.load_control.dr.async_get", return_value=legacy_dr):
        await _dispatch_raw(hass, "*#18*73#0*71*1*0*0*0*0*0##")
    legacy_dr.async_get_device.assert_called_once_with(identifiers={(DOMAIN, f"{MAC}-18-73")})
    bs73_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-73-load-control")
    assert bs73_eid is not None

    # Symbolic-keyed WHO=18 config ("oven_load" -> where "72#0", custom class) and invalid WHO=18 config ("51")
    reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-18-72-load-control",
        config_entry=entry,
    )
    entry.runtime_data.platforms["binary_sensor"] = {
        "oven_load": {
            "who": "18",
            "where": "72#0",
            "name": "Oven Load",
            "entity_name": "Oven Shed",
            "class": BinarySensorDeviceClass.SAFETY,
        },
        "bad_lc": {
            "who": "18",
            "where": "51",
            "name": "Meter Not Actuator",
        },
    }
    added: list[Any] = []
    await binary_sensor_async_setup_entry(hass, entry, added.extend)
    lc_by_id = {
        e._device_id: e for e in added if isinstance(e, MyHOMELoadControlBinarySensor)
    }
    assert set(lc_by_id) == {"72", "73"}
    assert lc_by_id["72"]._attr_name == "Oven Shed"
    assert lc_by_id["72"].device_class == BinarySensorDeviceClass.SAFETY


async def test_load_control_below_threshold_gated_on_advanced_and_restore_compat(
    hass: HomeAssistant,
) -> None:
    """Expose boolean below_threshold only on advanced (F522) units, None on basic (F523) units, and preserve restore compatibility."""
    entry = await _setup_entry(hass, model="MyHomeServer1")
    gateway = entry.runtime_data.gateway
    reg = er.async_get(hass)

    # Advanced F522 (advanced=1) exposes boolean below_threshold; basic F523 (advanced=0/2) exposes None
    await _dispatch_raw(hass, "*#18*76#0*71*0*0*1*0*0*1##")
    bs76_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-76-load-control")
    assert bs76_eid is not None
    bs76_state = hass.states.get(bs76_eid)
    assert bs76_state is not None
    assert bs76_state.attributes["advanced"] is True
    assert bs76_state.attributes["below_threshold"] is True

    await _dispatch_raw(hass, "*#18*76#0*71*0*0*0*0*0*1##")
    assert hass.states.get(bs76_eid).attributes["below_threshold"] is False  # type: ignore[union-attr]

    await _dispatch_raw(hass, "*#18*76#0*71*0*0*0*0*0*2##")
    assert hass.states.get(bs76_eid).attributes["below_threshold"] is None  # type: ignore[union-attr]

    # Basic frame carrying raw threshold=1 (advanced=0 or 2): parser stays lossless,
    # while the entity's advanced gate suppresses below_threshold to None.
    for basic_raw1_frame in (
        "*#18*76#0*71*0*0*1*0*0*0##",
        "*#18*76#0*71*0*0*1*0*0*2##",
    ):
        parsed_basic_raw1 = parse_actuator_status(OWNMessage.parse(basic_raw1_frame))
        assert parsed_basic_raw1 is not None
        assert parsed_basic_raw1.below_threshold is True
        assert parsed_basic_raw1.advanced is False
        assert parsed_basic_raw1.advanced_mode == "basic"

        await _dispatch_raw(hass, basic_raw1_frame)
        bs76_basic_state = hass.states.get(bs76_eid)
        assert bs76_basic_state is not None
        assert bs76_basic_state.attributes["advanced"] is False
        assert bs76_basic_state.attributes["advanced_mode"] == "basic"
        assert bs76_basic_state.attributes["below_threshold"] is None

    # Backward-compatible restore: 2.1.0b1 basic snapshot (below_threshold=False) normalizes to None
    sensor_b1 = MyHOMELoadControlBinarySensor(
        hass=hass,
        name="Dryer Load",
        entity_name=None,
        device_id="74",
        where="74",
        manufacturer="BTicino",
        model="F523",
        gateway=gateway,
    )
    await sensor_b1.async_restore_last_state(
        State(
            "binary_sensor.dryer_load",
            STATE_OFF,
            {
                "forced": False,
                "below_threshold": False,
                "protection": False,
                "local_phase": False,
                "advanced": False,
                "advanced_mode": "",
            },
        )
    )
    assert sensor_b1._status is not None
    assert sensor_b1._status.advanced is False
    assert sensor_b1._status.advanced_mode == "basic"
    assert sensor_b1.extra_state_attributes["below_threshold"] is None

    # Incomplete advanced snapshot (advanced=True with below_threshold=None) restores is_on only
    sensor_adv_incomplete = MyHOMELoadControlBinarySensor(
        hass=hass,
        name="Heater Load",
        entity_name=None,
        device_id="75",
        where="75",
        manufacturer="BTicino",
        model="F522",
        gateway=gateway,
    )
    await sensor_adv_incomplete.async_restore_last_state(
        State(
            "binary_sensor.heater_load",
            STATE_ON,
            {
                "forced": False,
                "below_threshold": None,
                "protection": False,
                "local_phase": False,
                "advanced": True,
            },
        )
    )
    assert sensor_adv_incomplete._attr_is_on is True
    assert sensor_adv_incomplete._status is None


async def test_button_load_control_guards_nameless_fallback_and_ignored_pruning(
    hass: HomeAssistant,
) -> None:
    """Cover ignored/exposed/follower button guards, nameless device lookup, invalid BS restore, and ignored pruning."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: MAC,
            "name": "MyHomeServer1",
            "model": "MyHomeServer1",
        },
        options={CONF_IGNORED_ADDRESSES: ["18/72#0"]},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    # Seed an invalid WHO=18 binary_sensor (meter 51) and stale ignored WHO=18 buttons (all 3 suffixes)
    reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-18-51-load-control", config_entry=entry
    )
    stale_btns = [
        reg.async_get_or_create(
            "button", DOMAIN, f"{MAC}-18-72-{suffix}", config_entry=entry
        )
        for suffix in ("enable", "force", "end-force")
    ]

    patches = _gateway_patches()
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()

    # All 3 stale ignored WHO=18 buttons were pruned; invalid meter 51 created no buttons
    for btn in stale_btns:
        assert reg.async_get(btn.entity_id) is None
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-51-enable") is None

    signal = SIGNAL_NEW_LOAD_CONTROL_ACTUATOR.format(MAC)

    # 1. Ignored actuator address suppressed via signal
    async_dispatcher_send(hass, signal, {"where": "72", "name": "Ignored Actuator"})
    await hass.async_block_till_done()
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-enable") is None

    # 2. Exposed-on-bus actuator suppressed via signal
    with patch("custom_components.myhome.button.is_exposed_on_bus", return_value=True):
        async_dispatcher_send(hass, signal, {"where": "75", "name": "Exposed Actuator"})
        await hass.async_block_till_done()
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-75-enable") is None

    # 3. Follower gateway without WHO=18 delegated suppressed via signal
    with (
        patch.object(type(entry.runtime_data), "is_follower", new_callable=PropertyMock, return_value=True),
        patch.object(type(entry.runtime_data), "delegated_whos", new_callable=PropertyMock, return_value=frozenset()),
    ):
        async_dispatcher_send(hass, signal, {"where": "76", "name": "Follower Actuator"})
        await hass.async_block_till_done()
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-76-enable") is None

    # 4. Nameless signal adopts existing device name via async_get_device_by_identifier
    dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-18-73")},
        name="Kitchen Load Control",
    )
    async_dispatcher_send(hass, signal, {"where": "73"})
    await hass.async_block_till_done()
    btn73_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-73-enable")
    assert btn73_eid is not None
    btn73_ent = reg.async_get(btn73_eid)
    assert btn73_ent is not None and btn73_ent.device_id is not None
    dev73 = dev_reg.async_get(btn73_ent.device_id)
    assert dev73 is not None and dev73.name == "Kitchen Load Control"

    # 5. Nameless signal with legacy DeviceRegistry (no async_get_device_by_identifier)
    class _LegacyDeviceRegistry:
        def __init__(self, real: Any) -> None:
            self._real = real
            self.async_get_device = MagicMock(return_value=None)

        def __getattr__(self, name: str) -> Any:
            if name == "async_get_device_by_identifier":
                raise AttributeError(name)
            return getattr(self._real, name)

    legacy_dr = _LegacyDeviceRegistry(dev_reg)
    with patch("custom_components.myhome.load_control.dr.async_get", return_value=legacy_dr):
        async_dispatcher_send(hass, signal, {"where": "74"})
        await hass.async_block_till_done()
    legacy_dr.async_get_device.assert_called_once_with(identifiers={(DOMAIN, f"{MAC}-18-74")})
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-74-enable") is not None


async def test_prune_deviceless_who18_binary_sensor_removes_companion_buttons(
    hass: HomeAssistant,
) -> None:
    """Pruning a deviceless WHO=18 binary_sensor removes its 3 companion buttons by unique_id."""
    entry = await _setup_entry(hass, model="MyHomeServer1")
    reg = er.async_get(hass)

    bs_entry = reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-18-72-load-control",
        config_entry=entry,
    )
    assert bs_entry.device_id is None
    btn_entries = [
        reg.async_get_or_create(
            "button",
            DOMAIN,
            f"{MAC}-18-72-{suffix}",
            config_entry=entry,
        )
        for suffix in ("enable", "force", "end-force")
    ]

    prune_entity(hass, reg, bs_entry, entry.entry_id)

    assert reg.async_get(bs_entry.entity_id) is None
    for btn in btn_entries:
        assert reg.async_get(btn.entity_id) is None


def test_parse_load_control_button_unique_id_and_resolve_device_name_helpers(
    hass: HomeAssistant,
) -> None:
    """WHO=14 lock/unlock buttons on WHERE=18 or hyphenated -18- MACs never match WHO=18 pruning."""
    mac_18 = "00:03:50:00:00:18"
    mac_18_dash = "00-03-50-00-00-18"
    foreign_mac = "00:03:50:99:99:99"

    assert parse_load_control_button_unique_id(None) is None
    assert parse_load_control_button_unique_id("") is None
    assert parse_load_control_button_unique_id(f"{MAC}-1-18-enable", MAC) is None
    assert parse_load_control_button_unique_id(f"{MAC}-2-18-enable", MAC) is None
    assert parse_load_control_button_unique_id(f"{mac_18_dash}-1-72-enable", mac_18) is None
    assert parse_load_control_button_unique_id(f"{foreign_mac}-18-72-enable", MAC) is None
    assert parse_load_control_button_unique_id(f"{MAC}-18-51-enable", MAC) is None

    assert parse_load_control_button_unique_id(f"{MAC}-18-72-enable", "", MAC) == "72"
    assert parse_load_control_button_unique_id(f"{mac_18_dash}-18-72-end-force", mac_18) == "72"
    assert parse_load_control_button_unique_id(f"{MAC}-18-72-force") == "72"
    assert parse_load_control_button_unique_id("18-72-enable") == "72"

    # resolve_load_control_device_name with hass=None and unnamed device entry
    assert (
        resolve_load_control_device_name(None, "entry1", MAC, "72", None)
        == "Load Control Actuator 72"
    )
    unnamed_dev = SimpleNamespace(name_by_user=None, name=None)
    fake_dr = SimpleNamespace(
        async_get_device_by_identifier=MagicMock(return_value=unnamed_dev)
    )
    with patch("custom_components.myhome.load_control.dr.async_get", return_value=fake_dr):
        assert (
            resolve_load_control_device_name(hass, "entry1", MAC, "72", None)
            == "Load Control Actuator 72"
        )

    # Direct prune_who18_actuator_buttons guard branches (entities=None & non-button entry)
    unsupported_gw = SimpleNamespace(supports_who18_actuator_commands=False, mac=MAC)
    stub_entry = SimpleNamespace(entry_id="entry1", data={CONF_MAC: MAC})
    with patch("custom_components.myhome.button.er.async_get", return_value=SimpleNamespace(entities=None)):
        assert prune_who18_actuator_buttons(hass, stub_entry, unsupported_gw) == 0
    non_btn_entry = SimpleNamespace(domain="sensor", platform=DOMAIN, unique_id=f"{MAC}-18-72-power")
    fake_er = SimpleNamespace(entities={"sensor.x": non_btn_entry})
    with (
        patch("custom_components.myhome.button.er.async_get", return_value=fake_er),
        patch("custom_components.myhome.button.er.async_entries_for_config_entry", return_value=[non_btn_entry]),
    ):
        assert prune_who18_actuator_buttons(hass, stub_entry, unsupported_gw) == 0


async def test_who1_where18_motion_restore_and_pruning_preserves_who14_unlock_button(
    hass: HomeAssistant,
) -> None:
    """WHO=1 motion sensor & light at WHERE=18 (A=1, PL=8) survive reload and pruning without WHO=18 collision."""
    entry = await _setup_entry(hass, model="MyHomeServer1")
    reg = er.async_get(hass)

    # Discover a WHO=1 light at WHERE=18 (*1*1*18##), a WHO=1 motion sensor at WHERE=18 (*1*34*18##),
    # and a WHO=18 load-control actuator at 72#0.
    await _dispatch_raw(hass, "*1*1*18##")
    await _dispatch_raw(hass, "*1*34*18##")
    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")

    light_eid = reg.async_get_entity_id("light", DOMAIN, f"{MAC}-18")
    if light_eid is None:
        light_eid = reg.async_get_entity_id("light", DOMAIN, f"{MAC}-1-18")
    assert light_eid is not None
    motion_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-motion")
    assert motion_eid is not None
    lock_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-1-18-disable")
    unlock_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-1-18-enable")
    assert lock_eid is not None
    assert unlock_eid is not None

    light_ent = reg.async_get(light_eid)
    motion_ent = reg.async_get(motion_eid)
    unlock_ent = reg.async_get(unlock_eid)
    assert light_ent is not None and motion_ent is not None and unlock_ent is not None
    assert light_ent.device_id == motion_ent.device_id == unlock_ent.device_id

    # Reload the config entry: {MAC}-18-motion must restore as WHO=1 motion (not get hijacked by WHO=18!)
    patches = _gateway_patches()
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()
    entry.runtime_data.gateway._available = True
    entry.runtime_data.gateway._notify_availability()
    await hass.async_block_till_done()

    motion_state = hass.states.get(motion_eid)
    assert motion_state is not None
    assert motion_state.state != "unavailable"
    assert motion_state.attributes.get("device_class") == BinarySensorDeviceClass.MOTION
    # No phantom WHO=18 buttons for "18"
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-18-enable") is None

    # Deleting the WHO=1 motion sensor on shared device {MAC}-1-18 MUST NOT delete the light's WHO=14 Unlock button!
    reg.async_remove(motion_eid)
    await hass.async_block_till_done()

    assert reg.async_get(motion_eid) is None
    assert reg.async_get(light_eid) is not None
    assert reg.async_get(lock_eid) is not None
    assert reg.async_get(unlock_eid) is not None


async def test_deleted_load_control_actuator_rediscovers_companion_buttons_without_reload(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Deleting all 3 WHO=18 companion buttons prunes known_load_control_actuators; partial deletion avoids duplicate IDs."""
    await _setup_entry(hass, model="MyHomeServer1")
    reg = er.async_get(hass)

    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")

    bs_eid = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control")
    en_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-enable")
    fo_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-force")
    ef_eid = reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-end-force")
    assert bs_eid is not None
    assert en_eid is not None and fo_eid is not None and ef_eid is not None

    # 1. Partial deletion (only 1 of 3 buttons removed): key stays tracked so rediscovery
    # does NOT attempt to re-add duplicate unique_ids for the 2 surviving buttons.
    caplog.clear()
    reg.async_remove(en_eid)
    await hass.async_block_till_done()
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-enable") is None

    await _dispatch_raw(hass, "*#18*72#0*71*0*0*0*0*0*0##")
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-enable") is None
    assert "does not generate unique IDs" not in caplog.text

    # 2. Full device deletion (binary_sensor + remaining 2 buttons removed): key is pruned,
    # and the next Dimension 71 frame recreates the sensor and all 3 companion buttons without reload.
    reg.async_remove(bs_eid)
    reg.async_remove(fo_eid)
    reg.async_remove(ef_eid)
    await hass.async_block_till_done()
    assert reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control") is None
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-force") is None
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-end-force") is None

    await _dispatch_raw(hass, "*#18*72#0*71*1*0*0*0*0*0##")
    assert reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-18-72-load-control") is not None
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-enable") is not None
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-force") is not None
    assert reg.async_get_entity_id("button", DOMAIN, f"{MAC}-18-72-end-force") is not None
    assert "does not generate unique IDs" not in caplog.text



