"""Regression tests for PR #1082 OpenZigBee grammar bounds, triggers/events, and serial redaction (M4, M5, M6)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.const import CONF_MAC, CONF_TYPE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from OWNd.message import OWNMessage
from OWNd.profiles import Legrand3578Profile
from pytest_homeassistant_custom_component.common import MockConfigEntry
from voluptuous import Invalid

from custom_components.myhome.const import (
    CONF_PLATFORMS,
    CONF_SERIAL_PORT,
    DOMAIN,
    redact_serial_port_for_log,
)
from custom_components.myhome.device_trigger import (
    GATEWAY_TRIGGER_TYPES,
    TRIGGER_SUBTYPES,
    TRIGGER_TYPES,
    async_get_triggers,
)
from custom_components.myhome.diagnostics import _redact_serial_paths
from custom_components.myhome.gateway_events import GatewayEventDispatcher
from custom_components.myhome.trace_recorder import BusTraceRecorder
from custom_components.myhome.validate import PointToPoint, config_schema
from custom_components.myhome.where_grammar import is_zigbee_where, parse_zigbee_where

EUI64_MAC = "00:12:4b:00:01:02:03:04"
SCS_MAC = "00:03:50:ab:cd:ef"


# ---------------------------------------------------------------------------
# M4: OpenZigBee #9 1..4294967295 bounds & wired SCS myhome.yaml rejection
# ---------------------------------------------------------------------------


def test_m4_zigbee_where_bounds_match_ownd() -> None:
    """parse_zigbee_where, is_zigbee_where, and PointToPoint enforce 1 <= addr <= 4294967295."""
    assert parse_zigbee_where("101#9", address_family="zigbee") == ("1", "01")
    assert parse_zigbee_where("429496729599#9", address_family="zigbee") == ("4294967295", "99")
    assert is_zigbee_where("429496729599#9", address_family="zigbee") is True

    p2p = PointToPoint()
    assert p2p("101#9") == "101#9"
    assert p2p("429496729501#9") == "429496729501#9"

    for invalid in (
        "000#9",
        "001#9",
        "012#9",
        "0004#9",
        "429496729601#9",
        "999999999901#9",
    ):
        assert parse_zigbee_where(invalid, address_family="zigbee") is None
        assert is_zigbee_where(invalid, address_family="zigbee") is False
        with pytest.raises(Invalid):
            p2p(invalid)


def test_m4_validate_gates_hash9_on_eui64_gateway_mac() -> None:
    """config_schema rejects OpenZigBee #9 WHERE/members under wired 6-octet SCS gateways."""
    # Allowed on 8-octet EUI-64 gateway (either top-level key or mac: field)
    cfg = config_schema(
        {
            "zigbee_3578": {
                "mac": EUI64_MAC,
                "light": {
                    "lamp": {"where": "32818401#9", "name": "ZigBee Lamp"},
                    "grp": {
                        "where": "#25#9",
                        "name": "ZigBee Group",
                        "members": ["32818401#9"],
                    },
                },
                "cover": {"all": {"where": "0#00#9", "name": "All ZigBee Covers"}},
            },
            # Wired SCS group 9 (#9) and local bus #4#09 remain valid on 6-octet SCS MAC
            SCS_MAC: {
                "light": {
                    "grp9": {"where": "#9", "name": "SCS Group 9"},
                    "local": {"where": "12", "interface": "09", "name": "Local Light"},
                },
                "climate": {
                    "living": {"zone": "1", "name": "Living Room"},
                },
                "switch": {
                    "pump9": {
                        "who": "4",
                        "where": "0#9",
                        "name": "Circulation Pump 9",
                        "turn_on_command": "*4*20*0#9##",
                        "turn_off_command": "*4*0*0#9##",
                    }
                },
                "alarm_control_panel": {
                    "panel": {"where": "0", "name": "Home Alarm"},
                },
            },
        }
    )
    assert "1-32818401#9" in cfg[EUI64_MAC][CONF_PLATFORMS]["light"]
    assert "1-#9" in cfg[SCS_MAC][CONF_PLATFORMS]["light"]
    assert "4-0#9" in cfg[SCS_MAC][CONF_PLATFORMS]["switch"]
    assert "5-0" in cfg[SCS_MAC][CONF_PLATFORMS]["alarm_control_panel"]

    # WHO 5 (alarm_control_panel) rejects OpenZigBee #9 addresses on BOTH SCS and EUI-64 gateways
    for gw_key in (SCS_MAC, EUI64_MAC):
        for bad_alarm_where in ("32818401#9", "#25#9", "0#9", "0#00#9"):
            with pytest.raises(Invalid):
                config_schema(
                    {
                        gw_key: {
                            "alarm_control_panel": {
                                "bad": {"where": bad_alarm_where, "name": "Bad Alarm"}
                            }
                        }
                    }
                )

    # Rejected on 6-octet wired SCS gateway: unicast, group, broadcast, and group members
    for bad_section in (
        {"light": {"lamp": {"where": "32818401#9", "name": "Bad ZigBee Light"}}},
        {"light": {"grp": {"where": "#25#9", "name": "Bad ZigBee Group"}}},
        {"cover": {"all": {"where": "0#00#9", "name": "Bad ZigBee Broadcast"}}},
        {
            "light": {
                "grp": {
                    "where": "#1",
                    "name": "SCS Group with ZigBee Member",
                    "members": ["32818401#9"],
                }
            }
        },
    ):
        with pytest.raises(Invalid, match="8-octet EUI-64"):
            config_schema({SCS_MAC: bad_section})

    # Also rejected on a named gateway without an 8-octet EUI-64 mac:
    with pytest.raises(Invalid, match="8-octet EUI-64"):
        config_schema(
            {
                "unnamed_wired_gw": {
                    "light": {"lamp": {"where": "32818401#9", "name": "Bad"}}
                }
            }
        )


# ---------------------------------------------------------------------------
# M5: ZigBee 3578 device triggers & myhome_zigbee_light_event gateway context
# ---------------------------------------------------------------------------


async def test_m5_zigbee_gateway_omits_cen_triggers_but_keeps_gateway_triggers(
    hass: HomeAssistant,
) -> None:
    """ZigBee/serial 3578 gateways expose only GATEWAY_TRIGGER_TYPES (no 288 wired CEN triggers)."""
    dev_reg = dr.async_get(hass)

    # 1. Serial OpenZigBee gateway entry (CONF_SERIAL_PORT)
    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: EUI64_MAC, CONF_SERIAL_PORT: "/dev/ttyUSB0"},
    )
    zb_entry.add_to_hass(hass)
    zb_device = dev_reg.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, EUI64_MAC)},
        connections={(dr.CONNECTION_ZIGBEE, EUI64_MAC)},
        name="BTicino 3578",
    )

    zb_triggers = await async_get_triggers(hass, zb_device.id)
    assert {t[CONF_TYPE] for t in zb_triggers} == GATEWAY_TRIGGER_TYPES
    assert len(zb_triggers) == len(GATEWAY_TRIGGER_TYPES)

    # 2. Gateway identified via runtime_data.gateway.is_zigbee_address_family (even without serial_port key)
    rt_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: SCS_MAC})
    rt_entry.add_to_hass(hass)
    rt_entry.runtime_data = SimpleNamespace(
        gateway=SimpleNamespace(is_zigbee_address_family=True)
    )
    rt_device = dev_reg.async_get_or_create(
        config_entry_id=rt_entry.entry_id,
        identifiers={(DOMAIN, "custom-zb-runtime-id")},
        name="ZigBee Runtime GW",
    )
    rt_triggers = await async_get_triggers(hass, rt_device.id)
    assert {t[CONF_TYPE] for t in rt_triggers} == GATEWAY_TRIGGER_TYPES

    # 2b. Loaded wired-SCS serial gateway (is_zigbee_address_family=False) keeps CEN triggers
    #     even when CONF_SERIAL_PORT is present (runtime_data checked BEFORE CONF_SERIAL_PORT).
    scs_serial_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: SCS_MAC, CONF_SERIAL_PORT: "/dev/ttyUSB1"},
    )
    scs_serial_entry.add_to_hass(hass)
    scs_serial_entry.runtime_data = SimpleNamespace(
        gateway=SimpleNamespace(is_zigbee_address_family=False)
    )
    scs_serial_device = dev_reg.async_get_or_create(
        config_entry_id=scs_serial_entry.entry_id,
        identifiers={(DOMAIN, "scs-serial-l4686sdk")},
        name="L4686SDK USB",
    )
    scs_serial_triggers = await async_get_triggers(hass, scs_serial_device.id)
    expected_scs_count = len(TRIGGER_TYPES) * len(TRIGGER_SUBTYPES) + len(
        GATEWAY_TRIGGER_TYPES
    )
    assert len(scs_serial_triggers) == expected_scs_count

    # 3. Orphan config_entry_id + 8-octet EUI-64 fallback still skips CEN triggers
    eui_only_device = MagicMock()
    eui_only_device.identifiers = {(DOMAIN, EUI64_MAC)}
    eui_only_device.connections = {(dr.CONNECTION_ZIGBEE, EUI64_MAC)}
    eui_only_device.config_entry_id = "missing_entry_id"
    eui_only_device.via_device_id = None
    with pytest.MonkeyPatch.context() as mp:
        mock_reg = MagicMock()
        mock_reg.async_get.return_value = eui_only_device
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda _h: mock_reg)
        eui_triggers = await async_get_triggers(hass, "eui_only_id")
    assert {t[CONF_TYPE] for t in eui_triggers} == GATEWAY_TRIGGER_TYPES

    # 4. Wired SCS gateway retains all 288 CEN/CEN+ triggers + 3 GATEWAY_TRIGGER_TYPES
    scs_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: SCS_MAC})
    scs_entry.add_to_hass(hass)
    scs_device = dev_reg.async_get_or_create(
        config_entry_id=scs_entry.entry_id,
        identifiers={(DOMAIN, SCS_MAC)},
        connections={(dr.CONNECTION_NETWORK_MAC, SCS_MAC)},
        name="F454",
    )
    scs_triggers = await async_get_triggers(hass, scs_device.id)
    assert len(scs_triggers) == expected_scs_count
    assert GATEWAY_TRIGGER_TYPES <= {t[CONF_TYPE] for t in scs_triggers}


async def test_m5_zigbee_light_toggle_event_includes_gateway_mac_and_entry_id(
    hass: HomeAssistant,
) -> None:
    """myhome_zigbee_light_event includes gateway_mac, entry_id, and address_family-aware where."""
    events: list[dict[str, object]] = []
    hass.bus.async_listen(
        "myhome_zigbee_light_event",
        callback(lambda ev: events.append(dict(ev.data))),
    )

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry.add_to_hass(hass)

    handler = MagicMock()
    handler.hass = hass
    handler.mac = EUI64_MAC
    handler.config_entry = entry
    handler.log_id = "[3578]"
    handler.is_zigbee_address_family = True
    handler.gateway = SimpleNamespace(host="", profile=Legrand3578Profile())
    handler.generate_events = False
    handler.is_standby = False
    handler.is_secondary = False
    handler.delegated_away_whos = set()
    handler._resync_manager = MagicMock()

    dispatcher = GatewayEventDispatcher(handler)
    # Also verify fallback where message is parsed without profile (address_family resolves #9!)
    toggle_with_profile = OWNMessage.parse(
        "*1*32*32818401#9##", gateway=Legrand3578Profile()
    )
    toggle_no_profile = OWNMessage.parse("*1*32*702053501#9##")
    await dispatcher.process_message(toggle_with_profile)
    await dispatcher.process_message(toggle_no_profile)
    await hass.async_block_till_done()

    assert events == [
        {
            "message": "*1*32*32818401#9##",
            "where": "32818401#9",
            "event": "toggle",
            "gateway_mac": EUI64_MAC,
            "entry_id": entry.entry_id,
        },
        {
            "message": "*1*32*702053501#9##",
            "where": "702053501#9",
            "event": "toggle",
            "gateway_mac": EUI64_MAC,
            "entry_id": entry.entry_id,
        },
    ]

    # WHO 2 general automation event also passes address_family to effective_message_where()
    auto_events: list[dict[str, object]] = []
    hass.bus.async_listen(
        "myhome_general_automation_event",
        callback(lambda ev: auto_events.append(dict(ev.data))),
    )
    shutter_bcast_no_profile = OWNMessage.parse("*2*1*0#9##")
    await dispatcher.process_message(shutter_bcast_no_profile)
    await hass.async_block_till_done()
    assert auto_events == [
        {
            "message": "*2*1*0#9##",
            "event": "open",
            "where": "0#9",
            "gateway_mac": EUI64_MAC,
            "entry_id": entry.entry_id,
        }
    ]


# ---------------------------------------------------------------------------
# M6: Serial URI (socket/rfc2217/spy/hwgrep) & macOS /dev/cu.* / /dev/tty.* redaction
# ---------------------------------------------------------------------------


def test_m6_serial_redaction_covers_bridge_uris_and_macos_devices(
    hass: HomeAssistant,
) -> None:
    """const.py, diagnostics.py, and trace_recorder.py scrub remote serial URIs and macOS paths."""
    # 1. const.redact_serial_port_for_log preserves safe prefix while redacting secrets
    assert (
        redact_serial_port_for_log("socket://192.168.1.50:20000")
        == "socket://**REDACTED**"
    )
    assert (
        redact_serial_port_for_log("rfc2217://bridge.home.arpa:4001?logging=debug")
        == "rfc2217://**REDACTED**"
    )
    assert (
        redact_serial_port_for_log("spy:///dev/ttyUSB0?file=/tmp/capture.log")
        == "spy://**REDACTED**"
    )
    assert (
        redact_serial_port_for_log("hwgrep://0403:6001&ser=FT99999")
        == "hwgrep://**REDACTED**"
    )
    assert (
        redact_serial_port_for_log("tcp://192.168.1.50:20000")
        == "tcp://**REDACTED**"
    )
    assert (
        redact_serial_port_for_log(
            "esphome://192.168.1.60:6053?noise_psk=TopSecretKey&password=MyPass&port_serial_number=SN98765"
        )
        == "esphome://**REDACTED**"
    )
    assert (
        redact_serial_port_for_log("[3578 - /dev/cu.usbserial-FT12345]")
        == "[3578 - /dev/cu.**REDACTED**]"
    )
    assert (
        redact_serial_port_for_log("/dev/tty.usbmodem14201")
        == "/dev/tty.**REDACTED**"
    )
    # Generic Linux/Windows device names without serial tokens remain intact
    assert redact_serial_port_for_log("/dev/ttyUSB0") == "/dev/ttyUSB0"
    assert redact_serial_port_for_log("COM3") == "COM3"

    # 2. diagnostics._redact_serial_paths redacts all bridge URIs and macOS serial paths
    payload = {
        "socket": "Connecting via socket://10.0.0.42:5555]",
        "rfc2217": "rfc2217://my-bridge.example:4001",
        "spy": "spy:///dev/ttyUSB0?raw=1",
        "hwgrep": "hwgrep://0403:6001",
        "tcp": "Connecting via tcp://10.0.0.43:6638]",
        "esphome": "esphome://esp-zb.local:6053?noise_psk=SecretPsk123&password=EspPass&port_serial_number=DEV42",
        "cu": "Opened /dev/cu.usbserial-A50285BI:1 at 19200",
        "tty_mac": "Opened /dev/tty.usbmodem14101+0 at 19200",
        "linux": "/dev/ttyUSB0",
    }
    redacted = _redact_serial_paths(payload)
    assert "10.0.0.42" not in redacted["socket"]
    assert "my-bridge.example" not in redacted["rfc2217"]
    assert "ttyUSB0?raw=1" not in redacted["spy"]
    assert "0403:6001" not in redacted["hwgrep"]
    assert "10.0.0.43" not in redacted["tcp"]
    assert "esp-zb.local" not in redacted["esphome"]
    assert "SecretPsk123" not in redacted["esphome"]
    assert "EspPass" not in redacted["esphome"]
    assert "DEV42" not in redacted["esphome"]
    assert "A50285BI" not in redacted["cu"]
    assert "usbmodem14101" not in redacted["tty_mac"]
    assert redacted["linux"] == "/dev/ttyUSB0"

    # 3. trace_recorder._scrub_non_frame_text redacts all bridge URIs and macOS serial paths
    gw = MagicMock()
    gw.hass = hass
    gw.mac = EUI64_MAC
    gw.gateway = SimpleNamespace(host="", password=None)
    gw.config_entry = None
    recorder = BusTraceRecorder(gw)

    for sensitive, leaked_tokens in (
        ("Connecting [3578 - socket://192.168.1.99:20000]", ("192.168.1.99",)),
        ("Bridge rfc2217://serial-gw.local:4001 failed", ("serial-gw.local",)),
        ("spy:///dev/ttyUSB0?file=/var/log/s.log", ("/var/log/s.log",)),
        ("hwgrep://0403:6001&ser=FT9999", ("FT9999",)),
        ("Connecting [3578 - tcp://192.168.1.77:6638]", ("192.168.1.77",)),
        (
            "Bridge esphome://esp-proxy.local:6053?noise_psk=PskSecret9&password=PwSecret&port_serial_number=SER777",
            ("esp-proxy.local", "PskSecret9", "PwSecret", "SER777"),
        ),
        ("Port /dev/cu.usbserial-FT12345:1 disconnected", ("FT12345",)),
        ("Port /dev/tty.usbmodem98765+2 disconnected", ("usbmodem98765",)),
    ):
        scrubbed = recorder._scrub_non_frame_text(sensitive)
        for token in leaked_tokens:
            assert token not in scrubbed, (sensitive, scrubbed)
        assert "[REDACTED]" in scrubbed, (sensitive, scrubbed)


def test_ipv6_bracketed_uri_redaction_preserves_outer_log_brackets(
    hass: HomeAssistant,
) -> None:
    """#1120-NB1: Bracketed IPv6 literal URIs redact full :port?query suffix while keeping outer log brackets."""
    esphome_v6 = "esphome://[2001:db8::1]:6053?noise_psk=TopSecretPsk&password=MyPw"
    socket_v6 = "socket://[fe80::1%25eth0]:20000"
    https_v6 = "https://[2001:db8::1]:8443/secret?token=abc123"
    https_v6_auth = "://".join(("https", "alice:pw99@[2001:db8::1]:8443/secret?token=xyz"))

    # 1. const.redact_serial_port_for_log
    assert (
        redact_serial_port_for_log(f"[3578 - {esphome_v6}]")
        == "[3578 - esphome://**REDACTED**]"
    )
    assert (
        redact_serial_port_for_log(f"[3578 - {socket_v6}]")
        == "[3578 - socket://**REDACTED**]"
    )
    assert (
        redact_serial_port_for_log("Failed socket://192.168.1.50:20000 [retry 1]")
        == "Failed socket://**REDACTED** [retry 1]"
    )

    # 2. diagnostics._redact_serial_paths
    diag_redacted = _redact_serial_paths(
        {
            "esphome_v6": f"[3578 - {esphome_v6}]",
            "socket_v6": f"[3578 - {socket_v6}]",
            "retry_note": "Failed tcp://10.0.0.5:6638 [retry 2]",
        }
    )
    assert diag_redacted["esphome_v6"] == "[3578 - **REDACTED**]"
    assert diag_redacted["socket_v6"] == "[3578 - **REDACTED**]"
    assert diag_redacted["retry_note"] == "Failed **REDACTED** [retry 2]"
    for secret in ("2001:db8::1", "6053", "TopSecretPsk", "MyPw", "fe80::1", "20000"):
        assert secret not in diag_redacted["esphome_v6"]
        assert secret not in diag_redacted["socket_v6"]

    # 3. trace_recorder._scrub_non_frame_text
    gw = MagicMock()
    gw.hass = hass
    gw.mac = EUI64_MAC
    gw.gateway = SimpleNamespace(host="", password=None)
    gw.config_entry = None
    recorder = BusTraceRecorder(gw)

    assert (
        recorder._scrub_non_frame_text(f"[3578 - {esphome_v6}]")
        == "[3578 - [REDACTED]]"
    )
    assert (
        recorder._scrub_non_frame_text(f"Fetch {https_v6} [done]")
        == "Fetch [REDACTED] [done]"
    )
    scrubbed_auth = recorder._scrub_non_frame_text(f"Link [{https_v6_auth}]")
    assert scrubbed_auth == "Link [[REDACTED]]"
    for secret in ("alice", "pw99", "2001:db8::1", "8443", "secret", "xyz"):
        assert secret not in scrubbed_auth
