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
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_PASSWORD, CONF_PORT, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNEnergyCommand, OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.binary_sensor import (
    MyHOMELoadControlBinarySensor,
    classify_binary_sensor_registry_entry,
)
from custom_components.myhome.button import (
    LoadControlEnableButtonEntity,
    LoadControlEndForceButtonEntity,
    LoadControlForceButtonEntity,
    prune_who18_actuator_buttons,
)
from custom_components.myhome.const import CONF_IGNORED_ADDRESSES, DOMAIN
from custom_components.myhome.gateway import (
    WHO18_ACTUATOR_COMMANDS_REFUSED,
)
from custom_components.myhome.load_control import (
    build_enable_actuator,
    build_end_force_actuator,
    build_force_actuator,
    build_request_actuator_status,
    extract_load_control_where,
    normalize_load_control_where,
    parse_actuator_status,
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
        "*1*0*72##",
    ):
        msg = OWNMessage.parse(raw)
        assert parse_actuator_status(msg) is None, f"Should not parse as DIM 71 status: {raw}"


def test_extract_load_control_where_rejects_f422_and_non_zero_suffix() -> None:
    """Non-#0 suffixes and F422 routing parameters are rejected."""
    assert extract_load_control_where(OWNMessage.parse("*#18*72#1*71*1*0*0*0*0*0##")) is None
    assert extract_load_control_where(OWNMessage.parse("*#18*72#4#01*71*1*0*0*0*0*0##")) is None
    assert extract_load_control_where(OWNMessage.parse("*#18*764#0*71*1*0*0*0*0*0##")) is None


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
        with pytest.raises(ValueError):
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


def test_classify_binary_sensor_registry_entry_who18_not_who25() -> None:
    """WHO=18 load-control binary sensors classify as WHO=18, never WHO=25."""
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
        assert bs_state.attributes["below_threshold"] is False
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

