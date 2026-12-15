"""Comprehensive tests for WHO=22-only media player zones, streaming, announcements, and traces.

Covers stacked PR #3 (``feat/who22-media-player-zones-v2.1``):
- ``where_grammar.py`` (`parse_who22_zone_where`, `who22_event_zone`, `who22_speaker_address`)
- ``gateway_sessions.py`` (`_normalize_target_where` Area-4 `#4#` guard for `who == 22`)
- ``ignored.py`` (`3#A#P` / `5#3#A#P` <-> `EA` normalization including `"06"`)
- ``validate.py`` (`media_player_schema` for WHO=16 & WHO=22, optional `output_area` 1..9)
- ``sound_source.py`` (`who22_zones_enabled`, shared-bus `16 in delegated_away_whos`, WHO=22 cache eviction)
- ``gateway.py`` (`WHO22_GENERAL_STATUS_REQUEST` startup discovery, empty-bus NACK tolerance)
- ``services.py`` (`handle_sweep_bus` WHO=22 queries + `myhome.announce` on `#22` zones)
- ``config_flow_audio.py``, ``diagnostics.py``, ``media_player_pool.py`` (`#22` parity)
- ``media_player_zone.py``, ``media_player_power.py``, ``media_player_routing.py``,
  ``media_player_source.py``, ``media_player_group.py``, ``media_player.py``,
  ``media_player_announce.py``
- Real hardware traces (`who22_myhomeserver1_f500_h4562/trace1..3.json`) and
  synthetic firmware-oracle contract trace (`oracle_who22_zones/`).
"""

from __future__ import annotations

import asyncio
import json
import time
import warnings
from collections import deque
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.media_player.const import (
    MediaPlayerEnqueue,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.components.media_source import PlayMedia
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import (
    OWNMessage,
    OWNSoundDiffusionCommand,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.config_flow_audio import OptionsFlowAudioMixin
from custom_components.myhome.const import (
    ATTR_GATEWAY,
    CONF_BUS_TOPOLOGY,
    CONF_DECODER_ENTITY,
    CONF_DECODER_SOURCE,
    CONF_DELEGATED_WHOS,
    CONF_ENTITY,
    CONF_FIRMWARE,
    CONF_GATEWAY_ROLE,
    CONF_OUTPUT_AREA,
    CONF_PLATFORMS,
    CONF_PRIMARY_GATEWAY,
    CONF_SOURCE_DEFAULTS,
    CONF_SOURCE_NAME,
    CONF_SOURCE_TUNER,
    DOMAIN,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.decoder_companion import async_get_excluded_decoders
from custom_components.myhome.decoder_pool import DecoderPool
from custom_components.myhome.diagnostics import _registry_device_key
from custom_components.myhome.gateway import (
    WHO22_GENERAL_STATUS_REQUEST,
    MyHOMEGatewayHandler,
)
from custom_components.myhome.gateway_sessions import _normalize_target_where
from custom_components.myhome.ignored import IgnoredAddresses
from custom_components.myhome.media_player import (
    MyHOMEMediaPlayer,
    _audio_zone_peer_spellings,
    _is_valid_who22_zone_where,
    _who22_registry_address,
    _who22_zone_address,
    async_setup_entry,
)
from custom_components.myhome.media_player_announce import (
    AnnouncementCoordinator,
    AnnouncementRequest,
)
from custom_components.myhome.media_player_pool import sync_multiple_audio_gateways
from custom_components.myhome.media_player_power import (
    WAKE_ECHO_WINDOW,
    PowerTransition,
    determine_power_transition,
    is_volume_rocker_down,
    is_volume_rocker_up,
)
from custom_components.myhome.media_player_routing import (
    _WHO22_ECHO_PENDING_CAP,
    PendingWho22Echo,
    _who22_areas_for_eviction,
    async_send_who22_route,
    consume_who22_disconnect_echo,
    discard_who22_disconnect_echo,
    parse_who22_zone_routing,
    record_who22_disconnect_echo,
    refresh_who22_echo_when_written,
    source_off_cache_listener,
    who22_routing_listener,
)
from custom_components.myhome.services import (
    SERVICE_ANNOUNCE,
    SERVICE_SWEEP_BUS,
    async_setup_services,
)
from custom_components.myhome.sound_source import (
    MyHOMESoundSource,
    _follower_bus_has_who16_owner,
    is_who_remote_blocked,
    who22_zones_enabled,
)
from custom_components.myhome.topology import (
    _follower_delegation,
    recommend_follower,
)
from custom_components.myhome.typing_compat import MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE
from custom_components.myhome.validate import config_schema, media_player_schema
from custom_components.myhome.where_grammar import (
    parse_who22_zone_where,
    who22_event_zone,
    who22_speaker_address,
)
from tests.conftest import attach_platform, attach_runtime

SYNTHETIC_MAC = "00:03:50:00:22:01"
SYNTHETIC_MAC_2 = "00:03:50:00:22:02"
SYNTHETIC_HOST = "192.0.2.22"

TRACES_ROOT = Path(__file__).parent / "fixtures" / "traces"
COMMUNITY_WHO22_DIR = TRACES_ROOT / "who22_myhomeserver1_f500_h4562"
ORACLE_WHO22_ZONES_FILE = (
    TRACES_ROOT / "oracle_who22_zones" / "myhome_trace_oracle_myhomeserver1_who22_zones.json"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _done_future() -> asyncio.Future[float]:
    fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    fut.set_result(time.monotonic())
    return fut


def _make_gateway(
    *,
    model: str = "MyHomeServer1",
    mac: str = SYNTHETIC_MAC,
    delegated_away_whos: set[int] | None = None,
    profile_who22: bool = True,
) -> MagicMock:
    gw = MagicMock()
    gw.mac = mac
    gw.model = model
    gw.name = model
    gw.log_id = f"[MYHOME gateway - {SYNTHETIC_HOST}]"
    gw.device_registry_id = None
    gw.delegated_away_whos = set(delegated_away_whos or ())
    gw.profile_supports_who = MagicMock(side_effect=lambda who: profile_who22 if who == 22 else False)

    async def _send(_cmd):
        return _done_future()

    gw.send = AsyncMock(side_effect=_send)
    gw.send_status_request = AsyncMock()
    gw.close = AsyncMock()
    gw.close_listener = AsyncMock(return_value=True)
    return gw


def _make_who22_zone(
    hass: HomeAssistant,
    gateway: MagicMock,
    *,
    where: str = "75",
    name: str | None = None,
    entity_id: str | None = None,
    output_area: int | None = None,
    entry: MagicMock | None = None,
    runtime: MyHOMERuntimeData | None = None,
    who: str = "22",
) -> MyHOMEMediaPlayer:
    suffix = "#22" if who == "22" else "#16"
    dev_id = f"{where}{suffix}"
    zone = MyHOMEMediaPlayer(
        hass=hass,
        name=name or f"Audio Zone {where}",
        entity_name=None,
        device_id=dev_id,
        who=who,
        where=where,
        manufacturer="BTicino",
        model="Audio System",
        gateway=gateway,
        output_area=output_area,
    )
    zone.hass = hass
    zone.entity_id = entity_id or f"media_player.audio_zone_{where}"
    zone.async_write_ha_state = MagicMock()
    zone.async_schedule_update_ha_state = MagicMock()

    if entry is None:
        entry = MagicMock()
        entry.entry_id = f"entry_{gateway.mac.replace(':', '_')}"
        entry.data = {CONF_MAC: gateway.mac}
        entry.options = {}
    if runtime is None:
        runtime = getattr(entry, "runtime_data", None) or MyHOMERuntimeData(gateway=gateway)
    entry.runtime_data = runtime
    attach_platform(zone, entry)
    runtime.media_players[zone.entity_id] = zone
    return zone


def _sent_frames(gateway: MagicMock) -> list[str]:
    return [str(call.args[0]) for call in gateway.send.call_args_list]


def _make_real_handler(
    hass: HomeAssistant,
    model: str,
    *,
    host: str = SYNTHETIC_HOST,
    mac: str = SYNTHETIC_MAC,
) -> MyHOMEGatewayHandler:
    entry = MagicMock()
    entry.entry_id = f"entry-{model}-{host}"
    entry.data = {
        CONF_HOST: host,
        CONF_PORT: 20000,
        CONF_PASSWORD: "x",
        CONF_NAME: model,
        CONF_FIRMWARE: "2.82.6",
        CONF_MAC: mac,
    }
    entry.runtime_data = None
    return MyHOMEGatewayHandler(hass, entry)


# ===========================================================================
# 1. Grammar, Session Normalization & Ignored Addresses
# ===========================================================================


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3#7#5", "75"),
        (" 3#4#1 ", "41"),
        ("3#0#6", "06"),
        ("3#2#0", "20"),
        ("5#3#7#6", "76"),
        ("5#3#0#1", "01"),
        ("3#0#0", None),
        ("5#3#0#0", None),
        ("2#1", None),
        ("5#2#1", None),
        ("4#1", None),
        ("6", None),
        ("3#10#1", None),
        ("3#1#10", None),
        ("3#a#1", None),
        ("3#1#b", None),
        ("5#2#3#1", None),
        ("", None),
    ],
)
def test_parse_who22_zone_where(raw: str, expected: str | None) -> None:
    assert parse_who22_zone_where(raw) == expected


def test_who22_event_zone_handles_split_prejoined_and_real_ownd() -> None:
    assert who22_event_zone(SimpleNamespace(who="16", where="3#7#5")) is None
    assert who22_event_zone(SimpleNamespace(who="22", where=None)) is None
    assert who22_event_zone(SimpleNamespace(who="22", where="")) is None
    assert who22_event_zone(SimpleNamespace(who="22", where="3#4#1")) == "41"
    assert who22_event_zone(SimpleNamespace(who="22", where="3", where_param=["7", "5"])) == "75"
    assert who22_event_zone(SimpleNamespace(who="22", where="5", where_param=["3", "7", "6"])) == "76"
    assert who22_event_zone(SimpleNamespace(who="22", where="6", where_param=[])) is None

    # Real OWNd parsed frames (Area 4 must never be mangled as F422 #4#II)
    assert who22_event_zone(OWNMessage.parse("*22*1#4#1*3#4#1##")) == "41"
    assert who22_event_zone(OWNMessage.parse("*22*9*5#3#7#6##")) == "76"
    assert who22_event_zone(OWNMessage.parse("*#22*5#3#0#0*12##")) is None
    assert who22_event_zone(OWNMessage.parse("*22*1#4#1*2#1##")) is None


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        ("75", "3#7#5"),
        ("06", "3#0#6"),
        ("41", "3#4#1"),
        ("00", None),
        ("5", None),
        ("101", None),
        ("ab", None),
    ],
)
def test_who22_speaker_address(zone: str, expected: str | None) -> None:
    assert who22_speaker_address(zone) == expected


def test_gateway_sessions_normalize_target_where_preserves_who22_area4() -> None:
    """WHO=22 Area-4 ``3#4#1`` must not be rewritten as F422 ``3#4#01``."""
    assert _normalize_target_where(22, "3#4#1") == "3#4#1"
    assert _normalize_target_where(22, "5#3#4#1") == "5#3#4#1"
    # WHO=1 still normalizes F422 bus interface suffixes as before
    assert _normalize_target_where(1, "11#4#1") == "11#4#01"


def test_ignored_addresses_who22_zone_aliases_and_leading_zero() -> None:
    ignored = IgnoredAddresses(["22:3#7#5", "22:5#3#0#6", "22:41", "22:2#1", "22:00"])

    # 3#7#5 <-> 5#3#7#5 <-> 75
    assert ignored.is_ignored("22", "75") is True
    assert ignored.is_ignored("22", "3#7#5") is True
    assert ignored.is_ignored("22", "5#3#7#5") is True

    # Leading zero preserved: 3#0#6 <-> 5#3#0#6 <-> 06
    assert ignored.is_ignored("22", "06") is True
    assert ignored.is_ignored("22", "3#0#6") is True
    assert ignored.is_ignored("22", "5#3#0#6") is True

    # Area-4 3#4#1 <-> 41 (no F422 collision)
    assert ignored.is_ignored("22", "3#4#1") is True
    assert ignored.is_ignored("22", "41") is True

    # Non-zone WHO=22 addresses fall through cleanly
    assert ignored.is_ignored("22", "2#1") is True
    assert ignored.is_ignored("22", "76") is False


# ===========================================================================
# 2. YAML Validation (`validate.py`)
# ===========================================================================


def test_validate_media_player_schema_who22_and_who16() -> None:
    cfg = config_schema(
        {
            SYNTHETIC_MAC: {
                "media_player": {
                    "living": {
                        "who": "22",
                        "where": "3#7#5",
                        "name": "Living Sound",
                        "output_area": 1,
                    },
                    "bath_area0": {
                        "who": "22",
                        "where": "5#3#0#6",
                        "name": "Bath Sound",
                        "output_area": 2,
                    },
                    "area4_two_digit": {
                        "who": "22",
                        "where": "41",
                        "name": "Office Sound",
                    },
                    "legacy_who16": {
                        "where": "21",
                        "name": "Hall Sound",
                    },
                }
            }
        }
    )
    mps = cfg[SYNTHETIC_MAC][CONF_PLATFORMS]["media_player"]
    assert mps["22-75"]["who"] == "22"
    assert mps["22-75"]["where"] == "75"
    assert mps["22-75"][CONF_OUTPUT_AREA] == 1
    assert mps["22-75"]["manufacturer"] == "BTicino"
    assert mps["22-06"]["where"] == "06"
    assert mps["22-06"][CONF_OUTPUT_AREA] == 2
    assert mps["22-41"]["where"] == "41"
    assert mps["16-21"]["who"] == "16"
    assert mps["16-21"]["where"] == "21"
    assert mps["16-21"]["manufacturer"] == "BTicino"


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"who": "22", "where": "00", "name": "Bad Broadcast"},
        {"who": "22", "where": "3#0#0", "name": "Bad Broadcast"},
        {"who": "22", "where": "2#1", "name": "Tuner Not Zone"},
        {"who": "22", "where": "5", "name": "Single Digit"},
        {"who": "16", "where": "0", "name": "Broadcast 0"},
        {"who": "16", "where": "101", "name": "Source Not Zone"},
        {"who": "16", "where": "3#7#5", "name": "Wrong Syntax For 16"},
        {"who": "16", "where": "21", "name": "WHO16 With Area", "output_area": 1},
        {"where": "21", "name": "Default WHO16 With Area", "output_area": 2},
        {"who": "22", "where": "3#7#5", "name": "Bool Area", "output_area": True},
        {"who": "22", "where": "3#7#5", "name": "Zero Area", "output_area": 0},
        {"who": "22", "where": "3#7#5", "name": "Ten Area", "output_area": 10},
        {"who": "4", "where": "21", "name": "Wrong Who"},
        {"who": "22", "where": "3#7#5", "name": "Unused Entity Name", "entity_name": "living"},
    ],
)
def test_validate_media_player_schema_rejects_invalid(bad_entry: dict) -> None:
    with pytest.raises(vol.Invalid):
        media_player_schema({"bad": bad_entry})


# ===========================================================================
# 3. Gateway Gating, Startup Discovery & Bus Sweep
# ===========================================================================


@pytest.mark.parametrize(
    ("model", "host", "delegated_away", "expected"),
    [
        ("MyHomeServer1", SYNTHETIC_HOST, set(), True),
        ("F461", SYNTHETIC_HOST, set(), True),
        ("F460", SYNTHETIC_HOST, set(), False),  # Remote LAN F460 BlockWho drops WHO=22
        ("F460", "127.0.0.1", set(), True),  # Loopback F460 bypasses BlockWho
        ("F460", "127.0.0.1", {22}, False),  # Loopback F460 delegating WHO=22 away
        ("3488", SYNTHETIC_HOST, set(), True),
        ("MyHomeServer1", SYNTHETIC_HOST, {16}, False),  # Shared-bus WHO=16 delegated away
        ("MyHomeServer1", SYNTHETIC_HOST, {22}, False),  # Shared-bus WHO=22 delegated away
        ("MyHomeServer1", SYNTHETIC_HOST, {1, 2}, True),
        ("MH200N", SYNTHETIC_HOST, set(), False),
        ("MH200", SYNTHETIC_HOST, set(), False),
        ("MH202", SYNTHETIC_HOST, set(), False),
        ("F454", SYNTHETIC_HOST, set(), False),
        ("F459", SYNTHETIC_HOST, set(), False),
        ("H4684", SYNTHETIC_HOST, set(), False),
        ("Generic", SYNTHETIC_HOST, set(), False),
    ],
)
def test_who22_zones_enabled_gating(
    hass: HomeAssistant,
    model: str,
    host: str,
    delegated_away: set[int],
    expected: bool,
) -> None:
    handler = _make_real_handler(hass, model, host=host)
    with patch.object(
        MyHOMEGatewayHandler, "delegated_away_whos", new_callable=PropertyMock, return_value=delegated_away
    ):
        assert who22_zones_enabled(handler) is expected


def test_gateway_should_discover_who22_zones_all_branches(hass: HomeAssistant) -> None:
    mhs1 = _make_real_handler(hass, "MyHomeServer1")
    assert mhs1._should_discover_who22_zones() is True
    assert WHO22_GENERAL_STATUS_REQUEST in mhs1._discovery_frames()

    # Dual-stack / WHO=16 gateway never sends WHO22_GENERAL_STATUS_REQUEST
    f454 = _make_real_handler(hass, "F454")
    assert f454._should_discover_who22_zones() is False
    assert WHO22_GENERAL_STATUS_REQUEST not in f454._discovery_frames()

    # Shared-bus Primary delegating WHO=16 away suppresses WHO=22 discovery
    with patch.object(
        MyHOMEGatewayHandler, "delegated_away_whos", new_callable=PropertyMock, return_value={16}
    ):
        assert mhs1._should_discover_who22_zones() is False
        assert WHO22_GENERAL_STATUS_REQUEST not in mhs1._discovery_frames()

    # Delegating WHO=22 away suppresses WHO=22 discovery
    with patch.object(
        MyHOMEGatewayHandler, "delegated_away_whos", new_callable=PropertyMock, return_value={22}
    ):
        assert mhs1._should_discover_who22_zones() is False

    # Follower without WHO=22 delegation suppresses; follower with WHO=22 delegation enables
    with (
        patch.object(MyHOMEGatewayHandler, "is_follower", new_callable=PropertyMock, return_value=True),
        patch.object(MyHOMEGatewayHandler, "delegated_whos", new_callable=PropertyMock, return_value=set()),
    ):
        assert mhs1._should_discover_who22_zones() is False
    with (
        patch.object(MyHOMEGatewayHandler, "is_follower", new_callable=PropertyMock, return_value=True),
        patch.object(MyHOMEGatewayHandler, "delegated_whos", new_callable=PropertyMock, return_value={22}),
    ):
        assert mhs1._should_discover_who22_zones() is True

    # Remote F460 LAN TCP drops WHO 22 TX via BlockWho; loopback 127.0.0.1 runs discovery
    f460_lan = _make_real_handler(hass, "F460", host=SYNTHETIC_HOST)
    assert f460_lan._should_discover_who22_zones() is False
    f460_local = _make_real_handler(hass, "F460", host="127.0.0.1")
    assert f460_local._should_discover_who22_zones() is True


@pytest.mark.asyncio
async def test_sweep_bus_who22_shared_bus_and_who16_gate(
    hass: HomeAssistant, attach_gateway
) -> None:
    await async_setup_services(hass)

    # Shared-bus MyHomeServer1 with WHO=16 delegated away:
    # force=False skips WHO=22 queries; force=True includes them.
    mhs1 = _make_real_handler(hass, "MyHomeServer1")
    mhs1.send_status_request = AsyncMock()
    mhs1.send_paced = AsyncMock()
    attach_gateway(SYNTHETIC_MAC, mhs1)

    with patch.object(
        MyHOMEGatewayHandler, "delegated_away_whos", new_callable=PropertyMock, return_value={16}
    ):
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: SYNTHETIC_MAC, "force": False}, blocking=True
        )
        sent_normal = mhs1.send_paced.await_args.args[0]
        assert "*#22*5#3#0#0*12##" not in sent_normal
        assert "*#22*5#3#0#0*1##" not in sent_normal

        mhs1.send_paced.reset_mock()
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: SYNTHETIC_MAC, "force": True}, blocking=True
        )
        sent_forced = mhs1.send_paced.await_args.args[0]
        assert "*#22*5#3#0#0*12##" in sent_forced
        assert "*#22*5#3#0#0*1##" in sent_forced

    # WHO=16 gateway (F454) never sends WHO=22 queries even when forced
    f454 = _make_real_handler(hass, "F454", mac=SYNTHETIC_MAC_2)
    f454.send_status_request = AsyncMock()
    f454.send_paced = AsyncMock()
    attach_gateway(SYNTHETIC_MAC_2, f454)
    await hass.services.async_call(
        DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: SYNTHETIC_MAC_2, "force": True}, blocking=True
    )
    sent_f454 = f454.send_paced.await_args.args[0]
    assert "*#22*5#3#0#0*12##" not in sent_f454
    assert "*#22*5#3#0#0*1##" not in sent_f454


# ===========================================================================
# 4. Audio Parity (config_flow_audio, diagnostics, media_player_pool, sound_source)
# ===========================================================================


def test_config_flow_audio_environments_includes_who22_and_matrix_env(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: SYNTHETIC_MAC}, entry_id="cfg_who22")
    entry.add_to_hass(hass)
    gw = _make_gateway()
    runtime = MyHOMERuntimeData(gateway=gw)
    entry.runtime_data = runtime

    # F441 zone 3#7#5 with learned output_area=1 plus 3#0#6 (area 0, skipped)
    z75 = _make_who22_zone(hass, gw, where="75", output_area=1, entry=entry, runtime=runtime)
    _make_who22_zone(hass, gw, where="06", output_area=None, entry=entry, runtime=runtime)

    ent_reg = er.async_get(hass)
    # 75#22 is BOTH registered and loaded in runtime.media_players (output_area=1):
    # registry zone[0]="7" must be suppressed so Options UI does not show phantom env "7".
    ent_reg.async_get_or_create(
        "media_player", DOMAIN, str(z75.unique_id), config_entry=entry
    )
    ent_reg.async_get_or_create(
        "media_player", DOMAIN, f"{SYNTHETIC_MAC}-22-41#22", config_entry=entry
    )
    ent_reg.async_get_or_create(
        "media_player", DOMAIN, f"{SYNTHETIC_MAC}-16-101#16", config_entry=entry
    )

    flow = OptionsFlowAudioMixin()
    flow.hass = hass
    flow.config_entry = entry

    envs = flow._audio_environments()
    assert envs == ["1", "4"]  # runtime output_area="1" + unloaded registry "4"; no "7" or "0"


def test_diagnostics_registry_device_key_and_output_area(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: SYNTHETIC_MAC}, entry_id="diag_who22")
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    reg_22 = ent_reg.async_get_or_create(
        "media_player", DOMAIN, f"{SYNTHETIC_MAC}-22-41#22", config_entry=entry
    )
    reg_16 = ent_reg.async_get_or_create(
        "media_player", DOMAIN, f"{SYNTHETIC_MAC}-16-21#16", config_entry=entry
    )
    reg_light = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{SYNTHETIC_MAC}-1-11", config_entry=entry
    )

    assert _registry_device_key(reg_22, SYNTHETIC_MAC, SYNTHETIC_MAC) == ("22", "41", "", "")
    assert _registry_device_key(reg_16, SYNTHETIC_MAC, SYNTHETIC_MAC) == ("16", "21", "", "")
    assert _registry_device_key(reg_light, SYNTHETIC_MAC, SYNTHETIC_MAC) == ("1", "11", "", "")

    gw = _make_gateway()
    z_with_area = _make_who22_zone(hass, gw, where="75", output_area=1)
    z_no_area = _make_who22_zone(hass, gw, where="41", output_area=None)
    assert z_with_area.diagnostics_state()["output_area"] == 1
    assert "output_area" not in z_no_area.diagnostics_state()


def test_sync_multiple_audio_gateways_detects_who22_zones(hass: HomeAssistant) -> None:
    e1 = MockConfigEntry(domain=DOMAIN, title="GW1", data={CONF_MAC: SYNTHETIC_MAC}, entry_id="e1")
    e2 = MockConfigEntry(domain=DOMAIN, title="GW2", data={CONF_MAC: SYNTHETIC_MAC_2}, entry_id="e2")
    e1.add_to_hass(hass)
    e2.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("media_player", DOMAIN, f"{SYNTHETIC_MAC}-22-75#22", config_entry=e1)
    ent_reg.async_get_or_create("media_player", DOMAIN, f"{SYNTHETIC_MAC_2}-22-41#22", config_entry=e2)

    with patch(
        "custom_components.myhome.media_player_pool.async_sync_multiple_audio_gateways_issue"
    ) as mock_issue:
        sync_multiple_audio_gateways(hass)
        mock_issue.assert_called_once()
        assert sorted(mock_issue.call_args.args[1]) == ["GW1", "GW2"]


@pytest.mark.asyncio
async def test_sound_source_turn_off_evicts_who22_routing_recent(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    runtime = MyHOMERuntimeData(gateway=gw)
    entry = MagicMock()
    entry.data = {CONF_MAC: gw.mac}
    entry.runtime_data = runtime

    now = time.monotonic()
    runtime.routing_recent["*16*3*102##"] = now
    runtime.routing_recent["*22*1#4#1*2#2##"] = now
    runtime.routing_recent["*22*1#4#2*2#3##"] = now

    tuner = MyHOMESoundSource(
        hass=hass,
        name="Tuner 2",
        device_id="102#16",
        who="16",
        where="102",
        manufacturer="BTicino",
        model="Audio Source",
        gateway=gw,
    )
    tuner.hass = hass
    tuner.entity_id = "media_player.tuner_2"
    tuner.async_write_ha_state = MagicMock()
    attach_platform(tuner, entry)

    z_src2 = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    z_src3 = _make_who22_zone(
        hass, gw, where="21", output_area=2, entity_id="media_player.bed_21", entry=entry, runtime=runtime
    )
    z_src2._confirmed_hw_source = 2
    z_src3._confirmed_hw_source = 3

    await tuner.async_turn_off()
    assert "*16*3*102##" not in runtime.routing_recent
    assert "*22*1#4#1*2#2##" not in runtime.routing_recent
    # Unrelated environment 2 / source 3 remains intact
    assert "*22*1#4#2*2#3##" in runtime.routing_recent
    # NIT-3: turning source 2 off proactively clears _confirmed_hw_source == 2 without waiting for bus echo
    assert z_src2._confirmed_hw_source is None
    assert z_src3._confirmed_hw_source == 3

    # Area-scoped WHO=22 bus event through handle_who22_event does NOT cross-evict _confirmed_hw_source
    z_src2._confirmed_hw_source = 2
    tuner.handle_who22_event(OWNMessage.parse("*22*0#4#1*2#2##"))
    assert z_src2._confirmed_hw_source == 2


# ===========================================================================
# 5. Zone Core Commands, Power & Routing
# ===========================================================================


@pytest.mark.asyncio
async def test_who22_zone_commands_and_helpers(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    # F441 zone 3#7#5 with configured output_area=1
    zone = _make_who22_zone(hass, gw, where="75", output_area=1)
    assert zone._uses_who22_commands() is True
    assert zone._who22_speaker_addr() == "3#7#5"
    assert zone._who22_power_area() == 1
    assert zone._matrix_environment() == "1"

    # Area-0 zone 3#0#6 without output_area -> power area defaults to 1, matrix env is "0"
    z06 = _make_who22_zone(hass, gw, where="06", output_area=None)
    assert z06._who22_power_area() == 1
    assert z06._matrix_environment() == "0"
    assert not (z06.supported_features & MediaPlayerEntityFeature.GROUPING)

    # Normal F441M zone 3#4#1 without explicit output_area -> power area 4, matrix env "4"
    z41 = _make_who22_zone(hass, gw, where="41", output_area=None)
    assert z41._who22_power_area() == 4
    assert z41._matrix_environment() == "4"
    assert bool(z41.supported_features & MediaPlayerEntityFeature.GROUPING)

    # Non-two-digit fallback speaker address
    z_fallback = _make_who22_zone(hass, gw, where="5", output_area=True)  # type: ignore[arg-type]
    assert z_fallback._who22_output_area is None
    assert z_fallback._who22_speaker_addr() == "3#0#5"
    assert z_fallback._who22_power_area() == 1

    # Power ON (waking OFF zone sends atomic OFF then power-on with area)
    zone._attr_state = MediaPlayerState.OFF
    await zone.async_turn_on()
    assert _sent_frames(gw) == ["*22*0#4#0*3#7#5##", "*22*1#4#1*3#7#5##"]
    for call in gw.send.call_args_list:
        assert isinstance(call.args[0], OWNSoundDiffusionCommand)
        assert not str(call.args[0]).startswith(("*22*0*", "*22*1*"))

    # Volume up / down / absolute set / turn off / status poll
    gw.send.reset_mock()
    await zone.async_volume_up()
    await zone.async_volume_down()
    await zone.async_set_volume_level(20 / 31.0)
    await zone.async_turn_off()
    assert _sent_frames(gw) == [
        "*22*3#1*3#7#5##",
        "*22*4#1*3#7#5##",
        "*#22*3#7#5*#1*20##",
        "*22*0#4#0*3#7#5##",
    ]

    await zone.async_update()
    status_frames = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert status_frames == ["*#22*3#7#5*12##", "*#22*3#7#5*1##"]


@pytest.mark.asyncio
async def test_who22_zone_async_added_to_hass_polls_when_profile_lacks_who22(
    hass: HomeAssistant,
) -> None:
    gw = _make_gateway(profile_who22=False)
    zone = _make_who22_zone(hass, gw, where="75", output_area=1)
    with patch.object(zone, "async_get_last_state", new=AsyncMock(return_value=None)):
        await zone.async_added_to_hass()
    status_frames = [str(c.args[0]) for c in gw.send_status_request.call_args_list]
    assert status_frames == ["*#22*3#7#5*12##", "*#22*3#7#5*1##"]


def test_who22_power_rockers_and_source_target_guards() -> None:
    vol_up = OWNMessage.parse("*22*3#1*3#7#5##")
    vol_down = OWNMessage.parse("*22*4#1*3#7#5##")
    all_src_off = OWNMessage.parse("*22*0#4#1*6##")
    src_on = OWNMessage.parse("*22*1#4#1*2#1##")
    dim1_vol = OWNMessage.parse("*#22*3#7#5*1*14##")
    dim12_on = OWNMessage.parse("*#22*3#7#5*12*1*4##")
    dim12_off = OWNMessage.parse("*#22*3#7#5*12*0*10##")
    keypad = OWNMessage.parse("*22*9*5#3#7#6##")

    assert is_volume_rocker_up(vol_up) is True
    assert is_volume_rocker_down(vol_down) is True
    assert determine_power_transition(vol_up, is_parked=False, is_wake_echo=False) == PowerTransition.WAKE_ON
    assert determine_power_transition(vol_down, is_parked=False, is_wake_echo=False) == PowerTransition.NO_CHANGE
    assert determine_power_transition(all_src_off, is_parked=False, is_wake_echo=False) == PowerTransition.NO_CHANGE
    assert determine_power_transition(src_on, is_parked=False, is_wake_echo=False) == PowerTransition.NO_CHANGE
    assert determine_power_transition(dim1_vol, is_parked=False, is_wake_echo=False) == PowerTransition.NO_CHANGE
    assert determine_power_transition(dim12_on, is_parked=False, is_wake_echo=False) == PowerTransition.WAKE_ON
    assert determine_power_transition(dim12_off, is_parked=False, is_wake_echo=False) == PowerTransition.REAL_OFF
    assert determine_power_transition(keypad, is_parked=False, is_wake_echo=False) == PowerTransition.NO_CHANGE


def test_parse_who22_zone_routing_and_zero_deprecation_warnings() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        route_msg = OWNMessage.parse("*22*35#4#1#2*3#7#5##")
        power_on_msg = OWNMessage.parse("*22*1#4#1*3#7#5##")
        assert parse_who22_zone_routing(route_msg) == (2, "1")
        assert parse_who22_zone_routing(power_on_msg) is None
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]

    assert parse_who22_zone_routing(SimpleNamespace(who="16", is_route_source=True)) is None
    assert parse_who22_zone_routing(
        SimpleNamespace(who="22", is_route_source=True, requested_source=True, matrix_area=1)
    ) is None
    assert parse_who22_zone_routing(
        SimpleNamespace(who="22", is_route_source=True, requested_source=2, matrix_area=0)
    ) is None


@pytest.mark.asyncio
async def test_who22_routing_listener_and_source_off_cache_listener(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    runtime = MyHOMERuntimeData(gateway=gw)
    # Zone 75#22 is on F441 output_area=1 (matrix_env == "1", address env == "7")
    z75 = _make_who22_zone(hass, gw, where="75", output_area=1, runtime=runtime)
    z75._attr_state = MediaPlayerState.ON
    z75._attr_source = "Source 1"

    router = MagicMock()
    # MEDIUM-1: include bare clean_key "75" and YAML alias "22-75" as PlatformDiscovery stores in known
    listener = who22_routing_listener(
        router,
        ["75#22", "75", "22-75", "11#22", "41#22"],
        target_who="22",
        media_players=runtime.media_players,
    )
    # Unrelated area-7 route must NOT match "75" or "22-75" because output_area overrides env to "1"
    listener(OWNMessage.parse("*22*2#4#7*2#3##"))
    router.publish.assert_not_called()

    # Area-1 route matches all aliases of zone 75 plus unloaded zone 11#22, never 41#22
    msg = OWNMessage.parse("*22*23#4#1*5#2#2##")
    listener(msg)
    router.publish.assert_called_once_with("22", ["75#22", "75", "22-75", "11#22"], msg)

    # _who22_areas_for_eviction
    assert _who22_areas_for_eviction(SimpleNamespace(output_area=3)) == ("3",)
    assert _who22_areas_for_eviction(SimpleNamespace(output_area=0)) == tuple(str(i) for i in range(1, 10))
    assert _who22_areas_for_eviction(SimpleNamespace(output_area=True)) == tuple(str(i) for i in range(1, 10))

    # R-1 / R-2 / R-3 helper checks: PendingWho22Echo pending cap, post-write window, discard, and failure rollback
    now = time.monotonic()
    recent: dict[str, float] = {
        "*16*3*102##": now,
        "*22*1#4#1*2#2##": now,
        "*22*1#4#2*2#2##": now,
    }
    echoes: dict[str, deque[PendingWho22Echo]] = {}

    # Stale un-ACKed entry past 60 s pending cap is pruned when recording a fresh one
    stale_pending = record_who22_disconnect_echo(echoes, "1", now - _WHO22_ECHO_PENDING_CAP - 1.0)
    assert stale_pending in echoes["1"]
    fresh_pending = record_who22_disconnect_echo(echoes, "1", now)
    assert stale_pending not in echoes["1"]
    assert list(echoes["1"]) == [fresh_pending]

    # Queued (>3 s but <60 s, written_at=None) survives WAKE_ECHO_WINDOW (R-2A/R-2B)
    slow_queue_echoes: dict[str, deque[PendingWho22Echo]] = {}
    slow_pending = record_who22_disconnect_echo(slow_queue_echoes, "1", now - WAKE_ECHO_WINDOW - 5.0)
    assert slow_pending.written_at is None
    assert consume_who22_disconnect_echo(slow_queue_echoes, "1", now) is True
    assert slow_queue_echoes == {}

    # Non-Future written stamps written_at = time.monotonic() immediately
    non_fut_echoes: dict[str, deque[PendingWho22Echo]] = {}
    non_fut_p = record_who22_disconnect_echo(non_fut_echoes, "4", now)
    refresh_who22_echo_when_written(non_fut_echoes, "4", non_fut_p, None)
    assert non_fut_p.written_at is not None

    # Resolved Future updates written_at to fut.result()
    written_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    refresh_who22_echo_when_written(echoes, "1", fresh_pending, written_fut)
    written_fut.set_result(now + 0.25)
    await asyncio.sleep(0)
    assert fresh_pending.written_at == now + 0.25

    # Cancelled / errored / _not_written / _gateway_nack Futures discard their exact PendingWho22Echo (R-3)
    discard_who22_disconnect_echo(echoes, "9", fresh_pending)  # missing env is safe no-op
    for fail_kind in ("cancel", "exc", "not_written", "nack"):
        p_fail = record_who22_disconnect_echo(echoes, "1", now)
        f_fail: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        refresh_who22_echo_when_written(echoes, "1", p_fail, f_fail)
        if fail_kind == "cancel":
            f_fail.cancel()
        elif fail_kind == "exc":
            f_fail.set_exception(RuntimeError("tx error"))
            f_fail.exception()  # consume
        elif fail_kind == "not_written":
            setattr(f_fail, "_not_written", True)
            f_fail.set_result(now)
        else:
            setattr(f_fail, "_gateway_nack", True)
            f_fail.set_result(now)
        await asyncio.sleep(0)
        assert p_fail not in echoes["1"]
    assert list(echoes["1"]) == [fresh_pending]

    # Expired post-write echo skipped by consume_who22_disconnect_echo -> returns False & cleans env key
    exp_only: dict[str, deque[PendingWho22Echo]] = {}
    p_exp = record_who22_disconnect_echo(exp_only, "3", now - WAKE_ECHO_WINDOW - 2.0)
    p_exp.written_at = now - WAKE_ECHO_WINDOW - 1.0
    assert consume_who22_disconnect_echo(exp_only, "3", now) is False
    assert exp_only == {}
    assert consume_who22_disconnect_echo(exp_only, "3", now) is False

    # Two queued echoes in same env: consuming oldest leaves second queued
    second_pending = record_who22_disconnect_echo(echoes, "1", now)
    assert consume_who22_disconnect_echo(echoes, "1", now) is True
    assert list(echoes["1"]) == [second_pending]

    cache_listener = source_off_cache_listener(
        recent, who22_disconnect_echoes=echoes
    )

    # Area-1 source-2 OFF evicts area 1 only (area 2 stays cached)
    cache_listener(OWNMessage.parse("*22*0#4#1*2#2##"))
    assert "*16*3*102##" not in recent
    assert "*22*1#4#1*2#2##" not in recent
    assert "*22*1#4#2*2#2##" in recent

    # Single-area *22*0#4#1*6## with live PendingWho22Echo consumes echo and preserves area-1 route!
    recent["*22*1#4#1*2#1##"] = now
    cache_listener(OWNMessage.parse("*22*0#4#1*6##"))
    assert "1" not in echoes
    assert "*22*1#4#1*2#1##" in recent

    # External *22*0#4#2*6## (no PendingWho22Echo) evicts area-2 routing stamps ONLY without touching area 1
    cache_listener(OWNMessage.parse("*22*0#4#2*6##"))
    assert "*22*1#4#2*2#2##" not in recent
    assert "*22*1#4#1*2#1##" in recent

    # Broadcast *22*0#4#0*6## (output_area=0 -> not single env) evicts ALL areas immediately
    record_who22_disconnect_echo(echoes, "1", now)
    cache_listener(OWNMessage.parse("*22*0#4#0*6##"))
    assert "*22*1#4#1*2#1##" not in recent

    # Passing echoed *22*0#4#1*6## into zone.handle_event leaves zone ON and source intact!
    z75.handle_event(OWNMessage.parse("*22*0#4#1*6##"))
    assert z75.state == MediaPlayerState.ON
    assert z75.source == "Source 1"


@pytest.mark.asyncio
async def test_who22_routing_self_echo_race_never_emits_orphan_disconnect_or_breaks_coalescing(
    hass: HomeAssistant,
) -> None:
    """HIGH-1 / R-1 regression: self-echoed ``*22*0#4#1*6##`` survives routing_recent.clear() and never causes orphan disconnect."""
    gw = _make_gateway()
    entry = MagicMock()
    entry.entry_id = "who22_high1_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {CONF_SOURCE_NAME.format(2): "Streamer"}
    runtime = MyHOMERuntimeData(gateway=gw)
    entry.runtime_data = runtime
    cache_listener = source_off_cache_listener(
        runtime.routing_recent,
        runtime.media_players,
        who22_disconnect_echoes=runtime.who22_disconnect_echoes,
    )

    z75 = _make_who22_zone(hass, gw, where="75", output_area=1, entry=entry, runtime=runtime)
    z76 = _make_who22_zone(hass, gw, where="76", output_area=1, entry=entry, runtime=runtime)

    # Case A: monitor-session echoes *22*0#4#1*6## BETWEEN frame 1 and frame 2!
    async def _send_with_interleaved_echo(cmd):
        fut = _done_future()
        if str(cmd) == "*22*0#4#1*6##":
            cache_listener(OWNMessage.parse("*22*0#4#1*6##"))
        return fut

    gw.send = AsyncMock(side_effect=_send_with_interleaved_echo)
    assert await z75._route_to(2, coalesce=True) is True
    assert _sent_frames(gw) == ["*22*0#4#1*6##", "*22*1#4#1*2#2##"]

    # Co-area room z76 immediately joins/routes to source 2 -> MUST coalesce to 0 TX frames (no orphan disconnect!)
    gw.send.reset_mock()
    assert await z76._route_to(2, coalesce=True) is True
    assert _sent_frames(gw) == []
    assert z76.source == "Streamer"

    # Case B: `sent` batch set deduplication skips BOTH frames atomically
    batch_sent: set[str] = set()
    runtime.routing_recent.clear()
    gw.send.reset_mock()
    assert await z75._route_to(2, sent=batch_sent) is True
    assert _sent_frames(gw) == ["*22*0#4#1*6##", "*22*1#4#1*2#2##"]
    assert "*22*1#4#1*2#2##" in batch_sent
    gw.send.reset_mock()
    assert await z76._route_to(2, sent=batch_sent) is True
    assert _sent_frames(gw) == []

    # Case C: R-1 — even if routing_recent is cleared (e.g. _forget_recent_routing), pending echo survives!
    runtime.routing_recent.clear()
    runtime.who22_disconnect_echoes.clear()
    gw.send = AsyncMock(side_effect=lambda _cmd: _done_future())
    assert await z75._route_to(2, coalesce=True) is True
    saved_ts = runtime.routing_recent["*22*1#4#1*2#2##"]
    runtime.routing_recent.clear()
    runtime.routing_recent["*22*1#4#1*2#2##"] = saved_ts
    assert "1" in runtime.who22_disconnect_echoes
    cache_listener(OWNMessage.parse("*22*0#4#1*6##"))  # late self-echo after frame 2
    assert "1" not in runtime.who22_disconnect_echoes
    gw.send.reset_mock()
    assert await z76._route_to(2, coalesce=True) is True
    assert _sent_frames(gw) == []

    # Case D: an EXTERNAL *22*0#4#1*6## (no pending self-echo) immediately evicts cache -> re-sends full pair!
    cache_listener(OWNMessage.parse("*22*0#4#1*6##"))
    gw.send.reset_mock()
    assert await z76._route_to(2, coalesce=True) is True
    assert _sent_frames(gw) == ["*22*0#4#1*6##", "*22*1#4#1*2#2##"]


@pytest.mark.asyncio
async def test_who22_announce_back_to_back_prepare_and_restore_self_echoes(
    hass: HomeAssistant,
) -> None:
    """HIGH-1 regression: back-to-back prepare & restore ``*22*0#4#1*6##`` self-echoes preserve restored stamp."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_announce_echo"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
    }
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime
    coordinator = AnnouncementCoordinator(hass, runtime)
    runtime.announcement_coordinator = coordinator
    cache_listener = source_off_cache_listener(
        runtime.routing_recent,
        runtime.media_players,
        who22_disconnect_echoes=runtime.who22_disconnect_echoes,
    )

    # Echo every *22*0#4#1*6## back into source_off_cache_listener as soon as it is sent
    async def _send_with_echo(cmd):
        fut = _done_future()
        if str(cmd) == "*22*0#4#1*6##":
            cache_listener(OWNMessage.parse("*22*0#4#1*6##"))
        return fut

    gw.send = AsyncMock(side_effect=_send_with_echo)
    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Radio"
    hass.states.async_set(
        "media_player.cast_2",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )

    async def _fake_play_media(call):
        url = call.data.get("media_content_id", "")

        def _finish():
            hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})

        def _start():
            hass.states.async_set("media_player.cast_2", MediaPlayerState.PLAYING, {"media_content_id": url})
            hass.loop.call_later(0.01, _finish)

        hass.loop.call_later(0.01, _start)

    hass.services.async_register("media_player", "play_media", _fake_play_media)
    hass.services.async_register("media_player", "volume_set", AsyncMock())
    hass.services.async_register("media_player", "media_stop", AsyncMock())

    try:
        with (
            patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
            patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.0),
        ):
            await coordinator.async_announce(
                AnnouncementRequest(
                    target_zones=(living.entity_id,),
                    media_content_id="http://192.0.2.50/chime.mp3",
                    media_content_type=MediaType.MUSIC,
                    restore=True,
                    lead_in_ms=0,
                )
            )
        # Restored route stamp *22*1#4#1*2#1## survived its own *22*0#4#1*6## restore self-echo!
        assert "*22*1#4#1*2#1##" in runtime.routing_recent
        # A subsequent co-area coalesce to source 1 sends 0 frames!
        gw.send.reset_mock()
        assert await living._route_to(1, coalesce=True) is True
        assert _sent_frames(gw) == []
    finally:
        await coordinator.async_stop()
        living._cancel_auto_off()
        living._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_two_frame_routing_coalescing_and_default_source(
    hass: HomeAssistant,
) -> None:
    gw = _make_gateway()
    entry = MagicMock()
    entry.entry_id = "who22_route_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {CONF_SOURCE_DEFAULTS: {"7": 2}}  # configured on zone_env "7", matrix_env is "1"
    runtime = MyHOMERuntimeData(gateway=gw)
    entry.runtime_data = runtime

    z75 = _make_who22_zone(hass, gw, where="75", output_area=1, entry=entry, runtime=runtime)
    # _default_source falls back from matrix_env "1" to zone_env "7"
    assert z75._default_source() == 2
    entry.options[CONF_SOURCE_DEFAULTS] = "not-a-dict"
    assert z75._default_source() is None

    # 2-frame WHO=22 routing
    assert z75._routing_frames(2) == ["*22*0#4#1*6##", "*22*1#4#1*2#2##"]
    assert z75._routing_frames(99) is None

    # First select_source sends 2-frame WHO=22 route
    z75._attr_state = MediaPlayerState.ON
    await z75.async_select_source("Source 2")
    assert _sent_frames(gw) == ["*22*0#4#1*6##", "*22*1#4#1*2#2##"]

    # Duplicate route within coalesce window is skipped cleanly
    gw.send.reset_mock()
    assert await z75._route_to(2, coalesce=True) is True
    assert _sent_frames(gw) == []

    # Flipping S2 -> S1 -> S2 evicts S2 and *22*0#4#1*6## so S2 is NOT skipped
    await z75._route_to(1, coalesce=True)
    assert _sent_frames(gw) == ["*22*0#4#1*6##", "*22*1#4#1*2#1##"]
    gw.send.reset_mock()
    await z75._route_to(2, coalesce=True)
    assert _sent_frames(gw) == ["*22*0#4#1*6##", "*22*1#4#1*2#2##"]

    # Area-0 speaker 3#0#6 refuses select_source while matrix_env == "0", succeeds after learning area
    z06 = _make_who22_zone(hass, gw, where="06", output_area=None, entry=entry, runtime=runtime)
    assert z06._routing_frames(1) is None
    gw.send.reset_mock()
    z06._attr_state = MediaPlayerState.ON
    with pytest.raises(HomeAssistantError):
        await z06.async_select_source("Source 1")
    assert _sent_frames(gw) == []  # refused while env is "0"

    # Learn output_area=1 via WHAT 35 (matrix_area fallback when output_area is None)
    z06.handle_event(OWNMessage.parse("*22*35#4#1#2*3#0#6##"))
    assert z06._who22_output_area == 1
    assert z06._matrix_environment() == "1"
    assert z06.source == "Source 2"
    assert bool(z06.supported_features & MediaPlayerEntityFeature.GROUPING)
    gw.send.reset_mock()
    await z06.async_select_source("Source 1")
    assert _sent_frames(gw) == ["*22*0#4#1*6##", "*22*1#4#1*2#1##"]


def test_who22_environment_busy_error_and_fallback_zone(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    runtime = MyHOMERuntimeData(gateway=gw)
    z75 = _make_who22_zone(hass, gw, where="75", output_area=1, runtime=runtime)
    z76 = _make_who22_zone(hass, gw, where="76", output_area=1, runtime=runtime)
    # Include a bare object without _matrix_environment to cover fallback branch
    runtime.media_players["media_player.legacy_12"] = SimpleNamespace(_where="12")

    err = z75._environment_busy_error(z76.entity_id, "1")
    assert isinstance(err, HomeAssistantError)
    assert z76.entity_id in str(err)
    assert "media_player.legacy_12" in str(err)


# ===========================================================================
# 6. async_setup_entry Discovery, Registry Restore & Shared-Bus Deduplication
# ===========================================================================


@pytest.mark.asyncio
async def test_setup_entry_who22_discovery_and_tuner_preservation(
    hass: HomeAssistant,
) -> None:
    gw = _make_gateway(model="MyHomeServer1")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: SYNTHETIC_MAC},
        options={
            CONF_SOURCE_NAME.format(1): "FM Radio",
            CONF_SOURCE_TUNER.format(1): True,
        },
        entry_id="mhs1_setup",
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    # Pre-existing WHO=22 zone, WHO=16 tuner (must NOT be pruned!), and invalid WHO=22 entry (pruned)
    reg_zone = ent_reg.async_get_or_create(
        Platform.MEDIA_PLAYER, DOMAIN, f"{SYNTHETIC_MAC}-22-41#22", config_entry=entry
    )
    reg_tuner = ent_reg.async_get_or_create(
        Platform.MEDIA_PLAYER, DOMAIN, f"{SYNTHETIC_MAC}-16-101#16", config_entry=entry
    )
    reg_bad = ent_reg.async_get_or_create(
        Platform.MEDIA_PLAYER, DOMAIN, f"{SYNTHETIC_MAC}-22-00#22", config_entry=entry
    )

    hass.data.setdefault(DOMAIN, {})[SYNTHETIC_MAC] = {
        CONF_ENTITY: gw,
        CONF_PLATFORMS: {
            "media_player": {
                "living": {
                    "who": "22",
                    "where": "75",
                    "name": "Living YAML",
                    CONF_OUTPUT_AREA: 1,
                }
            }
        },
    }
    attach_runtime(hass, entry, gateway=gw)

    added: list = []

    def _add(entities, _update=False):
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    await hass.async_block_till_done()

    # Tuner (101#16), YAML zone (75#22 with output_area=1), and restored zone (41#22) all exist
    ids = {e._device_id: e for e in added}
    assert "101#16" in ids and isinstance(ids["101#16"], MyHOMESoundSource)
    assert "75#22" in ids and ids["75#22"]._who22_output_area == 1
    assert ids["75#22"]._device_name == "Living YAML"
    assert "41#22" in ids and ids["41#22"]._who == "22"

    # Tuner registry entry was preserved; invalid 00#22 was pruned!
    assert ent_reg.async_get(reg_tuner.entity_id) is not None
    assert ent_reg.async_get(reg_zone.entity_id) is not None
    assert ent_reg.async_get(reg_bad.entity_id) is None

    # Live bus discovery of 3#7#6 creates 76#22; broadcast 5#3#0#0 and source 2#1 do NOT
    async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", OWNMessage.parse("*22*19#1*5#3#0#0##"))
    async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", OWNMessage.parse("*22*1#4#1*2#1##"))
    async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", OWNMessage.parse("*22*1#4#1*3#7#6##"))
    await hass.async_block_till_done()

    zone_ids = {e._device_id for e in added if isinstance(e, MyHOMEMediaPlayer)}
    assert "76#22" in zone_ids
    assert "00#22" not in zone_ids

    # Direct unit checks on helper predicates
    assert _is_valid_who22_zone_where("75") is True
    assert _is_valid_who22_zone_where("00") is False
    assert _who22_zone_address(OWNMessage.parse("*22*1#4#1*3#7#5##")) is not None
    assert _who22_zone_address(OWNMessage.parse("*22*1#4#1*2#1##")) is None
    parser = _who22_registry_address(SYNTHETIC_MAC, SYNTHETIC_MAC)
    assert parser(reg_tuner) is None
    assert parser(reg_zone) is not None

    # Clean up entry unload hooks
    for unsub in entry._on_unload:
        unsub()


@pytest.mark.asyncio
async def test_setup_entry_shared_bus_who16_delegation_suppresses_who22_zones(
    hass: HomeAssistant,
) -> None:
    """MyHomeServer1 delegating WHO=16 away creates zero duplicate #22 room entities."""
    gw = _make_gateway(model="MyHomeServer1", delegated_away_whos={16})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: SYNTHETIC_MAC},
        options={
            CONF_SOURCE_NAME.format(1): "FM Radio",
            CONF_SOURCE_TUNER.format(1): True,
        },
        entry_id="mhs1_shared_bus",
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[SYNTHETIC_MAC] = {CONF_ENTITY: gw}
    attach_runtime(hass, entry, gateway=gw)

    added: list = []
    await async_setup_entry(hass, entry, lambda ents, _u=False: added.extend(ents))  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    await hass.async_block_till_done()

    # Tuner still attaches, but incoming WHO=22 speaker frames create zero room zones
    assert [type(e) for e in added] == [MyHOMESoundSource]
    async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", OWNMessage.parse("*22*1#4#1*3#7#5##"))
    async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", OWNMessage.parse("*#22*3#7#5*12*1*4##"))
    await hass.async_block_till_done()
    assert [e for e in added if isinstance(e, MyHOMEMediaPlayer)] == []

    for unsub in entry._on_unload:
        unsub()


# ===========================================================================
# 7. Dynamic Proxy Streaming, Speaker Groups & Anti-Hiss on WHO=22
# ===========================================================================


@pytest.mark.asyncio
async def test_who22_streaming_groups_parking_and_teardown(hass: HomeAssistant) -> None:
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_group_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_DECODER_ENTITY.format(1): "media_player.cast_1",
        CONF_DECODER_SOURCE.format(1): 1,
        CONF_SOURCE_NAME.format(1): "Cast 1",
    }
    pool = DecoderPool(hass, {"media_player.cast_1": 1})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    hass.states.async_set(
        "media_player.cast_1",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )

    # F441 living (3#7#5 -> area 1) and bedroom (3#2#1 -> area 2), plus area-0 (3#0#6 -> "0")
    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    bedroom = _make_who22_zone(
        hass, gw, where="21", output_area=2, entity_id="media_player.bedroom_21", entry=entry, runtime=runtime
    )
    bath_06 = _make_who22_zone(
        hass, gw, where="06", output_area=None, entity_id="media_player.bath_06", entry=entry, runtime=runtime
    )

    # Area-0 speaker 3#0#6 cannot lead or join a group until output_area is learned
    with pytest.raises(HomeAssistantError):
        await bath_06.async_join_players([bedroom.entity_id])
    with pytest.raises(HomeAssistantError):
        await living.async_join_players([bath_06.entity_id])

    # Register mock media_player backend services so ServiceRegistry executes cleanly
    hass.services.async_register("media_player", "play_media", AsyncMock())
    hass.services.async_register("media_player", "volume_set", AsyncMock())
    hass.services.async_register("media_player", "media_stop", AsyncMock())

    # Stream play_media on living claims decoder, wakes 3#7#5, routes area 1 -> S1 via 2-frame WHO=22
    await living.async_play_media(MediaType.MUSIC, "http://192.0.2.99/track.mp3")
    frames = _sent_frames(gw)
    assert "*22*0#4#0*3#7#5##" in frames
    assert "*22*1#4#1*3#7#5##" in frames
    assert "*22*0#4#1*6##" in frames
    assert "*22*1#4#1*2#1##" in frames

    # Join bedroom (area 2) -> routes area 2 -> S1 and wakes 3#2#1
    gw.send.reset_mock()
    await living.async_join_players([bedroom.entity_id])
    join_frames = _sent_frames(gw)
    assert "*22*0#4#2*6##" in join_frames
    assert "*22*1#4#2*2#1##" in join_frames
    assert "*22*1#4#2*3#2#1##" in join_frames
    assert pool.get_members(living.entity_id) == [bedroom.entity_id]

    # Park group -> both rooms powered off using atomic WHO=22 OFF
    gw.send.reset_mock()
    await living._async_park_group()
    park_frames = _sent_frames(gw)
    assert "*22*0#4#0*3#7#5##" in park_frames
    assert "*22*0#4#0*3#2#1##" in park_frames
    assert living._parked is True

    # Wake group back up on decoder PLAYING -> both rooms wake with WHO=22 ON
    gw.send.reset_mock()
    hass.states.async_set("media_player.cast_1", MediaPlayerState.PLAYING)
    wake_task = await living._async_unpark_group()
    if wake_task is not None:
        await wake_task
    wake_frames = _sent_frames(gw)
    assert "*22*1#4#1*3#7#5##" in wake_frames
    assert "*22*1#4#2*3#2#1##" in wake_frames

    # Leader hand-over powers off the departing leader using atomic WHO=22 OFF
    gw.send.reset_mock()
    await living._async_hand_over_leadership(pool, [bedroom.entity_id], from_bus=False)
    assert "*22*0#4#0*3#7#5##" in _sent_frames(gw)

    # New leader (bedroom) re-joins living while cast_1 is PLAYING -> turning bedroom off hands over to living
    await bedroom.async_join_players([living.entity_id])
    gw.send.reset_mock()
    await bedroom.async_turn_off()
    assert _sent_frames(gw) == ["*22*0#4#0*3#2#1##"]
    assert pool.get_decoder_owner("media_player.cast_1") == living.entity_id

    # Turning off a parked leader dissolves the whole group with atomic WHO=22 OFF on both rooms
    await living.async_join_players([bedroom.entity_id])
    living._parked = True
    gw.send.reset_mock()
    await living.async_turn_off()
    off_frames = _sent_frames(gw)
    assert "*22*0#4#0*3#7#5##" in off_frames
    assert "*22*0#4#0*3#2#1##" in off_frames

    # Ensure zero lingering timers
    for z in (living, bedroom, bath_06):
        z._cancel_auto_off()
        z._cancel_pending_off()


# ===========================================================================
# 8. Native MEDIA_ANNOUNCE, myhome.announce & MA sync_group on WHO=22
# ===========================================================================


@pytest.mark.asyncio
async def test_who22_announce_prepare_restore_co_env_and_ma_sync_group(
    hass: HomeAssistant,
) -> None:
    """End-to-end WHO=22 announcement:
    - Living (3#7#5, F441 output_area=1) is OFF; targeted for announce at volume 0.5
    - Kitchen (3#7#6, F441 output_area=1 — SAME matrix output!) is ON on Source 1 at muted/vol -> silenced & restored!
    - Bedroom (3#2#1, area 2) is ON on Source 1 with active MA sync_group -> zero-dissolution silence & resume!
    """
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_announce_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
    }
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime
    coordinator = AnnouncementCoordinator(hass, runtime)
    runtime.announcement_coordinator = coordinator

    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    kitchen = _make_who22_zone(
        hass, gw, where="76", output_area=1, entity_id="media_player.kitchen_76", entry=entry, runtime=runtime
    )
    bedroom = _make_who22_zone(
        hass, gw, where="21", output_area=2, entity_id="media_player.bedroom_21", entry=entry, runtime=runtime
    )

    # Initial states: living OFF, kitchen ON (Source 1, vol 10/31), bedroom ON (Source 1, muted)
    living._attr_state = MediaPlayerState.OFF
    living._attr_source = "Radio"
    living._attr_volume_level = 8 / 31.0

    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Radio"
    kitchen._attr_volume_level = 10 / 31.0

    bedroom._attr_state = MediaPlayerState.ON
    bedroom._attr_source = "Radio"
    bedroom._attr_volume_level = 12 / 31.0
    bedroom._attr_is_volume_muted = True

    hass.states.async_set(
        "media_player.cast_2",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )

    async def _fake_play_media(call):
        url = call.data.get("media_content_id", "")

        def _finish():
            hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})

        def _start():
            hass.states.async_set(
                "media_player.cast_2",
                MediaPlayerState.PLAYING,
                {"media_content_id": url},
            )
            hass.loop.call_later(0.01, _finish)

        hass.loop.call_later(0.01, _start)

    hass.services.async_register("media_player", "play_media", _fake_play_media)
    hass.services.async_register("media_player", "volume_set", AsyncMock())
    hass.services.async_register("media_player", "media_stop", AsyncMock())

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.0),
    ):
        # Target living (OFF, env 1) and bedroom (ON muted, env 2); kitchen (ON, env 1) is co-env bystander!
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id, bedroom.entity_id),
                media_content_id="http://192.0.2.50/chime.mp3",
                media_content_type=MediaType.MUSIC,
                volume=0.5,
                restore=True,
                lead_in_ms=0,
            )
        )

    frames = _sent_frames(gw)
    # 1. OFF living (3#7#5) woken with WHO=22 atomic OFF + ON (output_area=1)
    assert "*22*0#4#0*3#7#5##" in frames
    assert "*22*1#4#1*3#7#5##" in frames
    # 2. 2-frame WHO=22 routing for env 1 and env 2 -> decoder source 2
    assert "*22*0#4#1*6##" in frames
    assert "*22*1#4#1*2#2##" in frames
    assert "*22*0#4#2*6##" in frames
    assert "*22*1#4#2*2#2##" in frames
    # 3. Temporary volume override on living & bedroom (0.5 -> 16/31)
    assert "*#22*3#7#5*#1*16##" in frames
    assert "*#22*3#2#1*#1*16##" in frames
    # 4. Restore routing back to Source 1 via 2-frame WHO=22 (restoring co-env kitchen too!)
    assert "*22*1#4#1*2#1##" in frames
    assert "*22*1#4#2*2#1##" in frames
    # 5. Restore volume: living back to 8/31, bedroom back to muted 0
    assert "*#22*3#7#5*#1*8##" in frames
    assert "*#22*3#2#1*#1*0##" in frames
    # 6. Restore power: living OFF, kitchen stays ON on Radio, bedroom stays ON muted
    assert living.state == MediaPlayerState.OFF
    assert kitchen.state == MediaPlayerState.ON
    assert kitchen.source == "Radio"
    assert bedroom.state == MediaPlayerState.ON
    assert bedroom.is_volume_muted is True
    # Zero WHO=16 frames emitted on WHO=22 gateway!
    assert not any(f.startswith(("*16*", "*#16*")) for f in frames)

    await coordinator.async_stop()
    for z in (living, kitchen, bedroom):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_media_announce_service_and_feature_flag(
    hass: HomeAssistant, attach_gateway
) -> None:
    """`myhome.announce` service and `MEDIA_ANNOUNCE` feature flag work on WHO=22 zones."""
    await async_setup_services(hass)
    gw = _make_gateway(model="MyHomeServer1")
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: SYNTHETIC_MAC}, entry_id="svc_who22")
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    pool = DecoderPool(hass, {"media_player.cast_1": 1})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime
    coordinator = AnnouncementCoordinator(hass, runtime)
    coordinator.async_announce = AsyncMock()
    runtime.announcement_coordinator = coordinator
    attach_gateway(SYNTHETIC_MAC, gw)
    hass.data.setdefault(DOMAIN, {})[SYNTHETIC_MAC] = {CONF_ENTITY: gw}

    z75 = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    assert bool(z75.supported_features & MediaPlayerEntityFeature.MEDIA_ANNOUNCE)

    try:
        # Calling play_media with announce=True routes to coordinator
        await z75.async_play_media(
            MediaType.MUSIC,
            "http://192.0.2.50/bell.mp3",
            **{MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True},
        )
        coordinator.async_announce.assert_awaited_once()

        # Calling myhome.announce service targeting the WHO=22 zone
        coordinator.async_announce.reset_mock()
        await hass.services.async_call(
            DOMAIN,
            SERVICE_ANNOUNCE,
            {
                "entity_id": [z75.entity_id],
                "media_content_id": "http://192.0.2.50/bell.mp3",
            },
            blocking=True,
        )
        coordinator.async_announce.assert_awaited_once()
        req = coordinator.async_announce.await_args.args[0]
        assert isinstance(req, AnnouncementRequest)
        assert req.target_zones == (z75.entity_id,)
    finally:
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


@pytest.mark.asyncio
async def test_who22_ma_sync_group_zero_dissolution_announcement(hass: HomeAssistant) -> None:
    """MA sync_group announcement on WHO=22 silences bystanders physically with 0 unjoin calls."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: SYNTHETIC_MAC}, entry_id="ma_who22")
    entry.add_to_hass(hass)
    pool = DecoderPool(hass, {"media_player.cast_1": 1})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime
    coordinator = AnnouncementCoordinator(hass, runtime)
    runtime.announcement_coordinator = coordinator

    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    bedroom = _make_who22_zone(
        hass, gw, where="21", output_area=2, entity_id="media_player.bedroom_21", entry=entry, runtime=runtime
    )
    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Source 1"
    bedroom._attr_state = MediaPlayerState.ON
    bedroom._attr_source = "Source 1"

    # Register MA sync_group entity referencing bedroom (two-hop Entity Registry link)
    ent_reg = er.async_get(hass)
    ma_entry = MockConfigEntry(domain="music_assistant", data={}, entry_id="ma_cfg")
    ma_entry.add_to_hass(hass)
    ent_reg.async_get_or_create(
        Platform.MEDIA_PLAYER,
        "music_assistant",
        "sync_group_house",
        config_entry=ma_entry,
        suggested_object_id="ma_house_group",
    )
    hass.states.async_set(
        "media_player.ma_house_group",
        MediaPlayerState.PLAYING,
        {
            "group_members": [living.entity_id, bedroom.entity_id],
            "active_queue": "sync_group_house",
            ATTR_SUPPORTED_FEATURES: (
                MediaPlayerEntityFeature.PLAY_MEDIA
                | MediaPlayerEntityFeature.PAUSE
                | MediaPlayerEntityFeature.PLAY
            ),
        },
    )
    hass.states.async_set(
        "media_player.cast_1",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )

    # Living owns decoder 1 with bedroom grouped (claim while IDLE, then mark PLAYING)
    assert await pool.claim(living.entity_id, environment="1") is not None
    await pool.add_member(living.entity_id, bedroom.entity_id, environment="2")
    living._active_decoder = "media_player.cast_1"
    hass.states.async_set(
        "media_player.cast_1",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )

    unjoin_mock = AsyncMock()
    pause_mock = AsyncMock()
    play_mock = AsyncMock()

    async def _fake_play_media(call):
        url = call.data.get("media_content_id", "")

        def _finish():
            hass.states.async_set("media_player.cast_1", MediaPlayerState.IDLE, {})

        def _start():
            hass.states.async_set("media_player.cast_1", MediaPlayerState.PLAYING, {"media_content_id": url})
            hass.loop.call_later(0.01, _finish)

        hass.loop.call_later(0.01, _start)

    hass.services.async_register("media_player", "play_media", _fake_play_media)
    hass.services.async_register("media_player", "media_pause", pause_mock)
    hass.services.async_register("media_player", "media_play", play_mock)
    hass.services.async_register("media_player", "media_stop", AsyncMock())
    hass.services.async_register("media_player", "unjoin", unjoin_mock)

    try:
        with (
            patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
            patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.0),
        ):
            # Announce ONLY in living; bedroom is an active group member and must be physically silenced!
            await coordinator.async_announce(
                AnnouncementRequest(
                    target_zones=(living.entity_id,),
                    media_content_id="http://192.0.2.50/doorbell.mp3",
                    media_content_type=MediaType.MUSIC,
                    restore=True,
                    lead_in_ms=0,
                )
            )

        frames = _sent_frames(gw)
        # Zero group dissolution (unjoin NEVER called)
        unjoin_mock.assert_not_awaited()
        # Bedroom physically silenced with WHO=22 atomic OFF, then re-woken with WHO=22 ON
        assert "*22*0#4#0*3#2#1##" in frames
        assert "*22*1#4#2*3#2#1##" in frames
        assert bedroom.state == MediaPlayerState.ON
        assert pool.get_members(living.entity_id) == [bedroom.entity_id]
    finally:
        await coordinator.async_stop()
        for z in (living, bedroom):
            z._cancel_auto_off()
            z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_startup_discovery_empty_bus_nack_is_harmless(hass: HomeAssistant) -> None:
    """Empty-bus NACK to ``*#22*5#3#0#0*12##`` during initial_discovery leaves WHO=22 supported."""
    mhs1 = _make_real_handler(hass, "MyHomeServer1")
    sent: list[str] = []

    async def _send_status(frame: object):
        raw = str(frame)
        sent.append(raw)
        fut = _done_future()
        if raw == WHO22_GENERAL_STATUS_REQUEST:
            setattr(fut, "_gateway_nack", True)
        return fut

    mhs1.send_status_request = AsyncMock(side_effect=_send_status)  # type: ignore[method-assign]
    await mhs1.initial_discovery()
    assert WHO22_GENERAL_STATUS_REQUEST in sent
    # Empty-bus NACK must NOT disable WHO=22 support on the gateway
    assert mhs1.profile_supports_who(22) is True


# ===========================================================================
# 9. Real Community Trace Replay + Synthetic Firmware Oracle Trace Replay
# ===========================================================================


async def _setup_mhs1_trace_harness(
    hass: HomeAssistant, *, with_tuner: bool = True
) -> tuple[MockConfigEntry, MyHOMERuntimeData, dict[str, MyHOMEMediaPlayer], MyHOMESoundSource | None]:
    gw = _make_gateway(model="MyHomeServer1")
    options: dict = {
        CONF_SOURCE_NAME.format(1): "FM Radio",
        CONF_SOURCE_NAME.format(2): "AUX 2",
    }
    if with_tuner:
        options[CONF_SOURCE_TUNER.format(1)] = True

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: SYNTHETIC_MAC},
        options=options,
        entry_id="mhs1_trace_harness",
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[SYNTHETIC_MAC] = {CONF_ENTITY: gw}
    runtime = attach_runtime(hass, entry, gateway=gw)

    zones: dict[str, MyHOMEMediaPlayer] = {}
    tuner_holder: list[MyHOMESoundSource] = []

    def _add(entities, _update=False):
        for ent in entities:
            ent.hass = hass
            ent.async_write_ha_state = MagicMock()
            ent.async_schedule_update_ha_state = MagicMock()
            if isinstance(ent, MyHOMEMediaPlayer):
                ent.entity_id = f"media_player.zone_{ent._where}"
                attach_platform(ent, entry)
                runtime.media_players[ent.entity_id] = ent
                zones[ent._where] = ent
            elif isinstance(ent, MyHOMESoundSource):
                ent.entity_id = f"media_player.tuner_{ent._where}"
                attach_platform(ent, entry)
                tuner_holder.append(ent)

    await async_setup_entry(hass, entry, _add)  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    await hass.async_block_till_done()
    return entry, runtime, zones, (tuner_holder[0] if tuner_holder else None)


@pytest.mark.asyncio
async def test_replay_community_trace1_living_room_3_7_5(hass: HomeAssistant) -> None:
    """Replay real MyHomeServer1 + F500 + F441 + H4562 capture trace1_living_room_3-7-5.json."""
    entry, _runtime, zones, tuner = await _setup_mhs1_trace_harness(hass)
    assert tuner is not None
    data = json.loads((COMMUNITY_WHO22_DIR / "trace1_living_room_3-7-5.json").read_text(encoding="utf-8"))
    frames = [f["raw"] for f in data["frames"]]

    # Replay step by step checking state invariants at key checkpoints
    for idx, raw in enumerate(frames):
        msg = OWNMessage.parse(raw)
        assert msg is not None, f"Failed to parse {raw}"
        async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", msg)
        await hass.async_block_till_done()

        if idx == 0:
            # *22*1#4#1*3#7#5## -> discovered 75#22, ON, learned output_area=1
            assert "75" in zones
            assert zones["75"].state == MediaPlayerState.ON
            assert zones["75"]._who22_output_area == 1
            assert zones["75"]._matrix_environment() == "1"
        elif idx == 7:
            # *22*35#4#1#2*3#7#5## -> matrix switched to Source 2 ("AUX 2")
            assert zones["75"].source == "AUX 2"
        elif idx == 18:
            # *#22*3#7#5*1*18## -> hardware volume 18/31
            assert zones["75"].volume_level == pytest.approx(18 / 31.0)

    # Final state after *22*0#4#0*3#7#5## and *#22*3#7#5*12*0*10##
    assert set(zones) == {"75"}  # zero phantom entities from F500 tuner frames
    assert zones["75"].state == MediaPlayerState.OFF
    assert zones["75"]._who22_output_area == 1  # preserved across 0#4#0 atomic OFF!
    assert tuner.extra_state_attributes.get("station") == 1

    for unsub in entry._on_unload:
        unsub()


@pytest.mark.asyncio
async def test_replay_community_trace2_kitchen_3_7_6(hass: HomeAssistant) -> None:
    """Replay real capture trace2_kitchen_3-7-6.json (includes physical H4562 5#3#7#6 keypress)."""
    entry, _runtime, zones, tuner = await _setup_mhs1_trace_harness(hass)
    assert tuner is not None
    data = json.loads((COMMUNITY_WHO22_DIR / "trace2_kitchen_3-7-6.json").read_text(encoding="utf-8"))
    frames = [f["raw"] for f in data["frames"]]

    for idx, raw in enumerate(frames):
        msg = OWNMessage.parse(raw)
        assert msg is not None
        async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", msg)
        await hass.async_block_till_done()

        if idx == 2:
            # *22*9*5#3#7#6## physical keypress: safe no-op, no duplicate entity
            assert set(zones) == {"76"}
            assert zones["76"].state == MediaPlayerState.ON
        elif idx == 3:
            # *22*35#4#1#1*3#7#6## -> FM Radio
            assert zones["76"].source == "FM Radio"
        elif idx == 8:
            # *22*35#4#1#2*3#7#6## -> AUX 2
            assert zones["76"].source == "AUX 2"

    assert set(zones) == {"76"}
    assert zones["76"].state == MediaPlayerState.OFF
    assert zones["76"]._who22_output_area == 1
    assert tuner.extra_state_attributes.get("station") == 3

    for unsub in entry._on_unload:
        unsub()


@pytest.mark.asyncio
async def test_replay_community_trace3_whole_house_paging(hass: HomeAssistant) -> None:
    """Replay trace3_whole_house_paging.json: broadcast 5#3#0#0 ignored, ducking OFF, #669 Dim 1 guard."""
    entry, _runtime, zones, _tuner = await _setup_mhs1_trace_harness(hass, with_tuner=False)
    data = json.loads((COMMUNITY_WHO22_DIR / "trace3_whole_house_paging.json").read_text(encoding="utf-8"))

    for raw in (f["raw"] for f in data["frames"]):
        msg = OWNMessage.parse(raw)
        assert msg is not None
        async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", msg)
        await hass.async_block_till_done()

    # Broadcast 5#3#0#0 MUST NOT create a phantom zone "00"
    assert set(zones) == {"51", "72", "18"}
    # After 12*0*10 ducking + trailing Dim 1 (*#22*3#5#1*1*1##, *#22*3#7#2*1*1##),
    # all three zones MUST remain OFF (#669 guard), while volume updated to 1/31!
    assert zones["51"].state == MediaPlayerState.OFF
    assert zones["51"].volume_level == pytest.approx(1 / 31.0)
    assert zones["72"].state == MediaPlayerState.OFF
    assert zones["72"].volume_level == pytest.approx(1 / 31.0)
    assert zones["18"].state == MediaPlayerState.OFF

    for unsub in entry._on_unload:
        unsub()


@pytest.mark.asyncio
async def test_replay_synthetic_oracle_myhomeserver1_who22_zones_trace(
    hass: HomeAssistant,
) -> None:
    """Replay synthetic firmware-oracle WHO=22 zone trace end-to-end."""
    data = json.loads(ORACLE_WHO22_ZONES_FILE.read_text(encoding="utf-8"))
    capture = data["capture"]
    assert capture["synthetic"] is True
    assert capture["kind"] == "synthetic-firmware-oracle-trace"
    assert capture["source"] == "firmware-oracle-contract"
    assert "SYNTHETIC TRACE" in capture["provenance"]
    assert data["gateway"]["model"] == "MyHomeServer1"

    entry, _runtime, zones, _tuner = await _setup_mhs1_trace_harness(hass, with_tuner=False)

    rx_frames = [f["raw"] for f in data["frames"] if f["direction"] == "rx"]
    for idx, raw in enumerate(rx_frames):
        msg = OWNMessage.parse(raw)
        assert msg is not None, f"OWNd failed to parse {raw}"
        async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC}", msg)
        await hass.async_block_till_done()

        if idx == 0:
            # *#22*3#1#1*12*1*4## -> ON, but mm_type=4 (Stereo) MUST NOT infer source 4!
            assert zones["11"].state == MediaPlayerState.ON
            assert zones["11"].source is None
        elif idx == 2:
            # *#22*3#4#1*12*1*4## -> Area-4 normalized to "41" (never F422 #4#!)
            assert "41" in zones
            assert zones["41"].state == MediaPlayerState.ON
            assert zones["41"].source is None
        elif idx == 5:
            # *22*23#4#1*5#2#1## -> active source 1 ("FM Radio") on area 1
            assert zones["11"].source == "FM Radio"
        elif idx == 6:
            # *22*2#4#1*5#2#2## -> confirmed switch to source 2 ("AUX 2") on area 1
            assert zones["11"].source == "AUX 2"
        elif idx == 7:
            # *#22*3#1#1*1*20## -> volume 20/31
            assert zones["11"].volume_level == pytest.approx(20 / 31.0)

    # Final state assertions across all 4 discovered zones
    assert set(zones) == {"11", "41", "21", "06"}
    assert zones["11"].state == MediaPlayerState.ON
    assert zones["41"].state == MediaPlayerState.ON
    assert zones["41"].volume_level == pytest.approx(6 / 31.0)
    # Zone 21 received atomic OFF + 12*0*10 + Dim 1 volume 17 -> MUST stay OFF (#669 guard!)
    assert zones["21"].state == MediaPlayerState.OFF
    assert zones["21"].volume_level == pytest.approx(17 / 31.0)
    assert zones["21"]._who22_output_area == 2
    # Zone 06 preserved canonical leading zero
    assert zones["06"]._where == "06"
    assert zones["06"].state == MediaPlayerState.OFF

    for unsub in entry._on_unload:
        unsub()


@pytest.mark.asyncio
async def test_who22_stage3_async_send_route_rollback_and_pool_env_sync(
    hass: HomeAssistant,
) -> None:
    """Cover R-3/F-12 async_send_who22_route rollback & R-5 DecoderPool.update_zone_environment + _announcing guard."""
    # 1. R-3 / F-12: async_send_who22_route rolls back both PendingWho22Echo & routing_recent (prev_ts None vs restored)
    routing_recent: dict[str, float] = {
        "*16*3*111##": 100.0,
        "*22*1#4#1*2#1##": 100.0,
    }
    echoes: dict[str, deque[PendingWho22Echo]] = {}

    async def _fail_on_send(_cmd: OWNSoundDiffusionCommand) -> None:
        raise RuntimeError("socket closed")

    with pytest.raises(RuntimeError, match="socket closed"):
        await async_send_who22_route(
            _fail_on_send,
            "1",
            2,
            routing_recent=routing_recent,
            who22_disconnect_echoes=echoes,
        )
    # Other source stamps evicted (R-4); failed route stamp rolled back (popped); PendingWho22Echo discarded!
    assert "*16*3*111##" not in routing_recent
    assert "*22*1#4#1*2#1##" not in routing_recent
    assert "*22*1#4#1*2#2##" not in routing_recent
    assert echoes == {}

    # When prev_ts was present before an uncoalesced send() failed (coalesce_window=None),
    # the invalidated stamp is popped rather than restored so follow-up coalesced retries run!
    routing_recent["*22*1#4#1*2#2##"] = 42.5
    with pytest.raises(RuntimeError, match="socket closed"):
        await async_send_who22_route(
            _fail_on_send,
            "1",
            2,
            routing_recent=routing_recent,
            who22_disconnect_echoes=echoes,
            coalesce_window=None,
        )
    assert "*22*1#4#1*2#2##" not in routing_recent
    assert echoes == {}

    # Async delivery future NACK rolls back routing_recent; newer overwrite is preserved;
    # successful delivery keeps the stamp intact.
    loop = asyncio.get_running_loop()
    futs: list[asyncio.Future[float]] = []

    async def _send_future(_cmd: OWNSoundDiffusionCommand) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = loop.create_future()
        futs.append(fut)
        return fut

    routing_recent.clear()
    await async_send_who22_route(
        _send_future,
        "1",
        2,
        routing_recent=routing_recent,
        who22_disconnect_echoes=echoes,
    )
    assert "*22*1#4#1*2#2##" in routing_recent
    futs[0].set_result(time.monotonic())
    futs[1]._gateway_nack = True  # type: ignore[attr-defined]
    futs[1].set_result(time.monotonic())
    await asyncio.sleep(0)
    assert "*22*1#4#1*2#2##" not in routing_recent

    # Concurrent newer stamp must not be clobbered by an older failed delivery future
    futs.clear()
    await async_send_who22_route(
        _send_future,
        "1",
        2,
        routing_recent=routing_recent,
        who22_disconnect_echoes=echoes,
    )
    routing_recent["*22*1#4#1*2#2##"] = 999999.0
    futs[0].set_result(time.monotonic())
    futs[1].cancel()
    await asyncio.sleep(0)
    assert routing_recent["*22*1#4#1*2#2##"] == 999999.0

    # Successful delivery future preserves the new stamp
    futs.clear()
    routing_recent.clear()
    await async_send_who22_route(
        _send_future,
        "1",
        2,
        routing_recent=routing_recent,
        who22_disconnect_echoes=echoes,
    )
    futs[0].set_result(time.monotonic())
    futs[1].set_result(time.monotonic())
    await asyncio.sleep(0)
    assert "*22*1#4#1*2#2##" in routing_recent
    echoes.clear()

    # 2. R-5: DecoderPool.update_zone_environment + _announcing guard on _who22_output_area learning
    gw = _make_gateway(model="MyHomeServer1")
    pool = DecoderPool(hass, {"media_player.cast_1": 1})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    z06 = _make_who22_zone(
        hass, gw, where="06", output_area=None, entity_id="media_player.bath_06", runtime=runtime
    )
    hass.states.async_set("media_player.cast_1", MediaPlayerState.IDLE)

    # Untracked zone is a safe no-op
    pool.update_zone_environment("media_player.untracked", "3")
    assert pool.environment_owner("3") is None

    # Claim decoder on initial environment "0"
    assert await pool.claim(z06.entity_id, environment="0") is not None
    assert pool.environment_owner("0") == z06.entity_id

    # While _announcing=True, incoming WHO=22 frame must NOT mutate _who22_output_area or pool environment
    z06._announcing = True
    z06.handle_event(OWNMessage.parse("*22*1#4#3*3#0#6##"))
    assert z06._who22_output_area is None
    assert pool.environment_owner("0") == z06.entity_id
    assert pool.environment_owner("3") is None

    # Once _announcing=False, learning output_area=3 syncs pool._environments -> "3"
    z06._announcing = False
    z06.handle_event(OWNMessage.parse("*22*1#4#3*3#0#6##"))
    assert z06._who22_output_area == 3
    assert z06._matrix_environment() == "3"
    assert pool.environment_owner("3") == z06.entity_id
    assert pool.environment_owner("0") is None

    # Passing environment=None clears tracked environment
    pool.update_zone_environment(z06.entity_id, None)
    assert pool.environment_owner("3") is None
    await pool.release(z06.entity_id)
    z06._cancel_auto_off()
    z06._cancel_pending_off()

    # 3. _no_answer on disconnect delivery future discards pending WHO=22 disconnect echo
    echoes_na: dict[str, Any] = {}
    futs_na: list[asyncio.Future[float]] = []

    async def _send_na(_cmd: Any) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        futs_na.append(fut)
        return fut

    await async_send_who22_route(
        _send_na, "2", 1, routing_recent={}, who22_disconnect_echoes=echoes_na
    )
    assert "2" in echoes_na
    futs_na[0]._no_answer = True  # type: ignore[attr-defined]
    futs_na[0].set_result(time.monotonic())
    futs_na[1].set_result(time.monotonic())
    await asyncio.sleep(0)
    assert "2" not in echoes_na


async def test_who22_f441_multidecoder_restore_false_and_live_rename_restore(
    hass: HomeAssistant,
) -> None:
    """WHO=22 2-channel F441 multi-decoder restore=False + live rename restore preserve WHO=22 frames and pool invariants."""
    from custom_components.myhome.media_player_announce import (
        AnnouncementCoordinator,
        AnnouncementRequest,
    )

    gw = _make_gateway(model="MyHomeServer1")
    pool = DecoderPool(hass, {"media_player.cast_1": 1, "media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    coord = AnnouncementCoordinator(hass, runtime, entry_title="MyHomeServer1")
    runtime.announcement_coordinator = coord

    opts = {
        CONF_SOURCE_NAME.format(1): "Cast 1",
        CONF_SOURCE_NAME.format(2): "Cast 2",
        CONF_SOURCE_NAME.format(3): "FM Radio",
    }
    entry = MagicMock()
    entry.entry_id = f"entry_{gw.mac.replace(':', '_')}"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = opts
    entry.runtime_data = runtime
    # 2-channel F441: z11 (where=11) & z31 (where=31) share output_area=1; z41 (where=41) uses output_area=2
    z11 = _make_who22_zone(
        hass, gw, where="11", output_area=1, entity_id="media_player.living_11", entry=entry, runtime=runtime
    )
    z31 = _make_who22_zone(
        hass, gw, where="31", output_area=1, entity_id="media_player.dining_31", entry=entry, runtime=runtime
    )
    z41 = _make_who22_zone(
        hass, gw, where="41", output_area=2, entity_id="media_player.patio_41", entry=entry, runtime=runtime
    )

    hass.states.async_set("media_player.cast_1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE)
    z11._attr_state = MediaPlayerState.OFF
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Cast 2"
    z31._active_decoder = "media_player.cast_2"
    z41._attr_state = MediaPlayerState.ON
    z41._attr_source = "Cast 2"

    # z31 (output_area=1) leads group [z41 (output_area=2)] on cast_2; cast_1 is idle
    assert await pool.claim(z31.entity_id, preferred_source=2, environment="1") == (
        "media_player.cast_2",
        2,
    )
    assert await pool.add_member(z31.entity_id, z41.entity_id, environment="2") == (
        "media_player.cast_2",
        2,
    )
    hass.states.async_set("media_player.cast_2", MediaPlayerState.PLAYING)

    # 1. Target z11 (output_area=1) with restore=False:
    #    - cast_1 borrowed; z31 silenced via WHO=22 turn_off and detached from cast_2
    #    - cast_2 leadership transfers to z41 (output_area=2) without stopping cast_2!
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=(z11.entity_id,),
                media_content_id="http://ha:8123/local/bell.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )

    sent_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*22*0#4#0*3#3#1##" in sent_frames  # z31 silenced with WHO=22 turn_off
    assert "*22*1#4#1*2#1##" in sent_frames  # output_area=1 routed to cast_1 (S1)
    assert z31._attr_state == MediaPlayerState.OFF
    assert z31._active_decoder is None
    assert pool.get_decoder_owner("media_player.cast_2") == z41.entity_id
    assert z41._active_decoder == "media_player.cast_2"
    assert z41._attr_state == MediaPlayerState.ON

    # 2. Live entity rename mid-announcement on WHO=22 restores WHO=22 routing, volume, and power
    gw.send.reset_mock()
    z11._attr_state = MediaPlayerState.OFF
    z11._attr_volume_level = 0.25
    z11._attr_source = "FM Radio"

    async def _rename_during_play(*_args: Any, **_kwargs: Any) -> None:
        z11.entity_id = "media_player.living_renamed"
        runtime.media_players.pop("media_player.living_11")
        runtime.media_players["media_player.living_renamed"] = z11
        await pool.rename_zone("media_player.living_11", "media_player.living_renamed")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_rename_during_play),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.living_11",),
                media_content_id="http://ha:8123/local/bell.mp3",
                volume=0.8,
                lead_in_ms=0,
                restore=True,
            )
        )

    restore_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*22*0#4#1*6##" in restore_frames
    assert "*22*1#4#1*2#3##" in restore_frames  # WHO=22 route restored to FM Radio (S3)
    assert "*22*0#4#0*3#1#1##" in restore_frames  # WHO=22 turn_off sent to renamed z11
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._attr_volume_level == 0.25
    assert z11._announcing is False
    for z in (z11, z31, z41):
        z._cancel_auto_off()
        z._cancel_pending_off()


# ===========================================================================
# 12. PR #1081 Audit Regressions (Area-0 Echo, F460 LAN / Shared-Bus, Coalesce)
# ===========================================================================


@pytest.mark.asyncio
async def test_area0_fallback_turn_on_echo_does_not_poison_output_area(
    hass: HomeAssistant,
) -> None:
    """PR #1081 HIGH #2: area-0 (3#0#P) fallback ON echo must never poison _who22_output_area = 1."""
    gw = _make_gateway()
    runtime = MyHOMERuntimeData(gateway=gw)
    z06 = _make_who22_zone(
        hass,
        gw,
        where="06",
        output_area=None,
        entity_id="media_player.bath_06",
        runtime=runtime,
    )
    assert z06._matrix_environment() == "0"
    assert z06._uses_who22_fallback_area() is True
    assert MediaPlayerEntityFeature.GROUPING not in z06.supported_features

    # 1. async_turn_on sends fallback *22*1#4#1*3#0#6##; its echoed WHAT=1/output_area=1 must NOT poison!
    await z06.async_turn_on()
    assert _sent_frames(gw) == ["*22*0#4#0*3#0#6##", "*22*1#4#1*3#0#6##"]
    z06.handle_event(OWNMessage.parse("*22*1#4#1*3#0#6##"))
    assert z06._who22_output_area is None
    assert z06._matrix_environment() == "0"
    assert MediaPlayerEntityFeature.GROUPING not in z06.supported_features
    assert z06._attr_state == MediaPlayerState.ON
    with pytest.raises(HomeAssistantError):
        await z06.async_select_source("Source 1")

    # 2. Slow queued delivery future (pending before ACK): echo arriving after 4 s (within 15 s cap)
    #    is still suppressed, then genuine area-1 frame after NACK/cancel learns immediately.
    loop = asyncio.get_running_loop()
    pending_off: asyncio.Future[float] = loop.create_future()
    pending_on: asyncio.Future[float] = loop.create_future()
    futs = iter([pending_off, pending_on])
    gw.send = AsyncMock(side_effect=lambda _cmd: next(futs))
    z06._attr_state = MediaPlayerState.OFF

    t_now = 1000.0
    with patch("custom_components.myhome.media_player.time.monotonic", side_effect=lambda: t_now):
        await z06.async_turn_on()
        t_now = 1004.5  # > 3 s normal window, but < 15 s pending cap
        z06.handle_event(OWNMessage.parse("*22*1#4#1*3#0#6##"))
        assert z06._who22_output_area is None

        # Simulate NACK on the ON future -> window closes immediately
        setattr(pending_on, "_gateway_nack", True)
        pending_on.set_result(t_now)
        await asyncio.sleep(0)
        assert z06._fallback_area_sent_at is None
        assert z06._fallback_area_pending is False

    # 3. Non-Future send() return + expired window + stale-gen clear/callback safety
    gw.send = AsyncMock(return_value=True)
    z06._attr_state = MediaPlayerState.OFF
    t_now = 2000.0
    with patch("custom_components.myhome.media_player.time.monotonic", side_effect=lambda: t_now):
        await z06.async_turn_on()
        assert z06._fallback_area_pending is False
        assert z06._fallback_area_sent_at == 2000.0
        # Genuine output_area=2 inside the 3 s window is NOT our fallback echo -> learns 2!
        z06.handle_event(OWNMessage.parse("*22*1#4#2*3#0#6##"))
        assert z06._who22_output_area == 2

    # Reset and verify genuine WHAT=35 (matrix_area=1) inside window & expired WHAT=1 (area=1) both learn 1
    z06._who22_output_area = None
    z06._attr_state = MediaPlayerState.OFF
    t_now = 3000.0
    with patch("custom_components.myhome.media_player.time.monotonic", side_effect=lambda: t_now):
        await z06.async_turn_on()
        z06.handle_event(OWNMessage.parse("*22*35#4#1#3*3#0#6##"))
        assert z06._who22_output_area == 1

    z06._who22_output_area = None
    z06._attr_state = MediaPlayerState.OFF
    t_now = 4000.0
    with patch("custom_components.myhome.media_player.time.monotonic", side_effect=lambda: t_now):
        await z06.async_turn_on()
        t_now = 4005.0  # past _WAKE_ECHO_WINDOW (3.0 s)
        z06.handle_event(OWNMessage.parse("*22*1#4#1*3#0#6##"))
        assert z06._who22_output_area == 1

    # 4. send() failure during wake clears fallback echo; stale generation is ignored
    z06._who22_output_area = None
    z06._attr_state = MediaPlayerState.OFF
    stale_fut: asyncio.Future[float] = loop.create_future()
    gen1 = z06._arm_fallback_area_echo()
    assert gen1 is not None
    z06._stamp_fallback_area_echo_when_written(stale_fut, gen1)
    gen2 = z06._arm_fallback_area_echo()
    assert gen2 is not None
    z06._clear_fallback_area_echo(gen1)  # stale gen -> no-op
    assert z06._fallback_area_gen == gen2
    stale_fut.set_result(9999.0)
    await asyncio.sleep(0)
    assert z06._fallback_area_gen == gen2  # stale _on_written callback -> no-op
    z06._clear_fallback_area_echo(gen2)
    assert z06._fallback_area_sent_at is None

    call_n = 0

    async def _fail_on_turn_on(_cmd: Any) -> Any:
        nonlocal call_n
        call_n += 1
        if call_n == 2:
            raise RuntimeError("bus down")
        return _done_future()

    gw.send = AsyncMock(side_effect=_fail_on_turn_on)
    with pytest.raises(RuntimeError, match="bus down"):
        await z06.async_turn_on()
    assert z06._fallback_area_sent_at is None


@pytest.mark.asyncio
async def test_area0_announce_restore_turn_on_echo_after_announcing_false(
    hass: HomeAssistant,
) -> None:
    """Announcement prepare/restore fallback ON echo arriving after _announcing=False stays guarded."""
    gw = _make_gateway()
    pool = DecoderPool(hass, {"media_player.cast_1": 1})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    coord = AnnouncementCoordinator(hass, runtime, entry_title="MyHomeServer1")
    runtime.announcement_coordinator = coord
    entry = MagicMock()
    entry.entry_id = "entry_announce_area0"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {}
    entry.runtime_data = runtime
    z06 = _make_who22_zone(
        hass,
        gw,
        where="06",
        output_area=None,
        entity_id="media_player.bath_06",
        entry=entry,
        runtime=runtime,
    )
    z75 = _make_who22_zone(
        hass,
        gw,
        where="75",
        output_area=1,
        entity_id="media_player.living_75",
        entry=entry,
        runtime=runtime,
    )
    hass.states.async_set("media_player.cast_1", MediaPlayerState.IDLE)
    z06._attr_state = MediaPlayerState.OFF

    # 1. Prepare wake (line 1841) on OFF Area-0 target zone
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=(z06.entity_id,),
                media_content_id="http://ha:8123/local/bell.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )

    assert z06._announcing is False
    # Late echo of prepare's *22*1#4#1*3#0#6## arrives after _announcing returned to False
    z06.handle_event(OWNMessage.parse("*22*1#4#1*3#0#6##"))
    assert z06._who22_output_area is None
    assert z06._matrix_environment() == "0"

    # 2. Restore wake (line 2228) on silenced Area-0 non-target zone that was streaming
    z06._fallback_area_sent_at = None
    z06._attr_state = MediaPlayerState.ON
    z06._active_decoder = "media_player.cast_1"
    z75._attr_state = MediaPlayerState.OFF
    assert await pool.claim(z06.entity_id, preferred_source=1, environment=None) == (
        "media_player.cast_1",
        1,
    )
    hass.states.async_set("media_player.cast_1", MediaPlayerState.PLAYING)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=(z75.entity_id,),
                media_content_id="http://ha:8123/local/bell.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    assert z06._announcing is False
    # Late echo of restore's *22*1#4#1*3#0#6## arrives after _announcing returned to False
    z06.handle_event(OWNMessage.parse("*22*1#4#1*3#0#6##"))
    assert z06._who22_output_area is None
    assert z06._matrix_environment() == "0"

    # Exception in _async_send_frame(..., stamp_fallback_area_echo=True) clears fallback window
    z06._fallback_area_sent_at = None
    gw.send = AsyncMock(side_effect=RuntimeError("send boom"))
    with pytest.raises(RuntimeError, match="send boom"):
        await coord._async_send_frame(
            z06, z06._cmd_turn_on(), [], stamp_fallback_area_echo=True
        )
    assert z06._fallback_area_sent_at is None
    for z in (z06, z75):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_remote_f460_blocks_who22_zones_and_shared_bus_who22_delegation(
    hass: HomeAssistant, attach_gateway
) -> None:
    """PR #1081 MEDIUM #3: remote LAN F460 never polls blocked WHO=22; shared-bus WHO=22 delegation works."""
    from types import SimpleNamespace

    from custom_components.myhome.media_player import async_setup_entry
    from custom_components.myhome.services import SERVICE_SWEEP_BUS, async_setup_services

    # 1. Remote LAN F460 vs loopback 127.0.0.1 F460
    f460_lan = _make_real_handler(hass, "F460", host=SYNTHETIC_HOST, mac="00:03:50:f4:60:11")
    f460_lan.send = AsyncMock()
    f460_lan.send_status_request = AsyncMock()
    f460_lan.send_paced = AsyncMock()
    f460_local = _make_real_handler(hass, "F460", host="127.0.0.1", mac="00:03:50:f4:60:12")
    f460_local.send = AsyncMock()
    f460_local.send_status_request = AsyncMock()
    f460_local.send_paced = AsyncMock()

    assert is_who_remote_blocked(f460_lan, 22) is True
    assert is_who_remote_blocked(f460_local, 22) is False
    assert is_who_remote_blocked(_make_gateway(), 22) is False
    assert who22_zones_enabled(f460_lan) is False
    assert who22_zones_enabled(f460_local) is True

    # Stub gateway without profile_supports_who_tx falls back to profile_supports_who
    stub_ok = SimpleNamespace(profile_supports_who=lambda w: w == 22)
    assert who22_zones_enabled(stub_ok) is True
    stub_blocked = SimpleNamespace(
        profile_supports_who=lambda _w: False,
        gateway=SimpleNamespace(profile=SimpleNamespace(supported_who=(22,))),
    )
    assert who22_zones_enabled(stub_blocked) is False

    # Direct async_added_to_hass on remote LAN F460 must NOT poll blocked WHO=22
    z_f460 = _make_who22_zone(hass, f460_lan, where="75", output_area=1)
    with patch.object(z_f460, "async_get_last_state", new=AsyncMock(return_value=None)):
        await z_f460.async_added_to_hass()
    assert f460_lan.send_status_request.await_count == 0

    # async_setup_entry on remote LAN F460 mounts NO WHO=22 or WHO=16 PlatformDiscovery
    entry_f460 = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: SYNTHETIC_HOST, CONF_PORT: 20000, CONF_MAC: f460_lan.mac, CONF_NAME: "F460"},
        options={},
        unique_id=f460_lan.mac,
    )
    entry_f460.add_to_hass(hass)
    rt_f460 = attach_runtime(hass, entry_f460, gateway=f460_lan)
    rt_f460.platforms["media_player"] = {
        "22-75": {"who": "22", "where": "75", "name": "Blocked Zone"}
    }
    added_f460: list[Any] = []
    await async_setup_entry(hass, entry_f460, added_f460.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    assert added_f460 == []
    assert rt_f460.media_players == {}

    # 2. Shared-bus Primary delegating WHO=22 (without WHO=16) skips PlatformDiscovery(who="22")
    #    so Secondary F461 owns #22 zones without _owned_by_primary() suppression.
    mhs1_pri = _make_real_handler(hass, "MyHomeServer1", host=SYNTHETIC_HOST, mac="00:03:50:aa:22:01")
    entry_pri = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: SYNTHETIC_HOST, CONF_PORT: 20000, CONF_MAC: mhs1_pri.mac, CONF_NAME: "MyHomeServer1"},
        options={},
        unique_id=mhs1_pri.mac,
    )
    entry_pri.add_to_hass(hass)
    rt_pri = attach_runtime(hass, entry_pri, gateway=mhs1_pri)
    rt_pri.platforms["media_player"] = {
        "22-75": {"who": "22", "where": "75", "name": "Living"}
    }
    added_pri: list[Any] = []
    with patch.object(
        MyHOMEGatewayHandler, "delegated_away_whos", new_callable=PropertyMock, return_value={22}
    ):
        await async_setup_entry(hass, entry_pri, added_pri.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    assert added_pri == []

    # 3. myhome.sweep_bus skips WHO=22 on remote LAN F460 (force=False), sends on loopback F460
    await async_setup_services(hass)
    attach_gateway(f460_lan.mac, f460_lan)
    attach_gateway(f460_local.mac, f460_local)

    await hass.services.async_call(
        DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: f460_lan.mac, "force": False}, blocking=True
    )
    assert f460_lan.send_paced.await_args.args[0] == []

    await hass.services.async_call(
        DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: f460_local.mac, "force": False}, blocking=True
    )
    local_sent = f460_local.send_paced.await_args.args[0]
    assert "*#22*5#3#0#0*12##" in local_sent
    assert "*#22*5#3#0#0*1##" in local_sent


@pytest.mark.asyncio
async def test_async_send_who22_route_coalesce_does_not_slide_window() -> None:
    """PR #1081 LOW #4: coalesced skip in async_send_who22_route must not push expiration forward."""
    sent: list[str] = []

    async def _send(cmd: OWNSoundDiffusionCommand) -> bool:
        sent.append(str(cmd))
        return True

    routing_recent: dict[str, float] = {}
    echoes: dict[str, deque[PendingWho22Echo]] = {}
    t_now = 100.0

    with patch("custom_components.myhome.media_player_routing.time.monotonic", side_effect=lambda: t_now):
        assert (
            await async_send_who22_route(
                _send,
                "1",
                2,
                routing_recent=routing_recent,
                who22_disconnect_echoes=echoes,
                coalesce_window=8.0,
            )
            is True
        )
        assert sent == ["*22*0#4#1*6##", "*22*1#4#1*2#2##"]
        assert routing_recent["*22*1#4#1*2#2##"] == 100.0

        # Retry at +5 s: coalesced (skipped), timestamp MUST remain 100.0 (not slide to 105.0)
        t_now = 105.0
        assert (
            await async_send_who22_route(
                _send,
                "1",
                2,
                routing_recent=routing_recent,
                who22_disconnect_echoes=echoes,
                coalesce_window=8.0,
            )
            is False
        )
        assert len(sent) == 2
        assert routing_recent["*22*1#4#1*2#2##"] == 100.0

        # Retry at +8.1 s (< 105.0 + 8.0, >= 100.0 + 8.0): original window expired -> sends again!
        t_now = 108.1
        assert (
            await async_send_who22_route(
                _send,
                "1",
                2,
                routing_recent=routing_recent,
                who22_disconnect_echoes=echoes,
                coalesce_window=8.0,
            )
            is True
        )
        assert len(sent) == 4
        assert routing_recent["*22*1#4#1*2#2##"] == 108.1


@pytest.mark.asyncio
async def test_options_flow_preserves_who22_source_defaults_across_reload_learning_and_unload(
    hass: HomeAssistant,
) -> None:
    """PR #1081 Round-3 MEDIUM #1: saved CONF_SOURCE_DEFAULTS survive reload, dynamic learning, and unload."""
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.myhome.config_flow import MyhomeOptionsFlowHandler
    from custom_components.myhome.const import CONF_SOURCE_DEFAULT_FIELD

    ent_reg = er.async_get(hass)

    # 1. Post-reload on 2-channel F441 (3#7#5): output_area=1 was saved before reload,
    #    now _who22_output_area is None until next bus frame -> env "1" must stay in form & options!
    entry_reload = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: SYNTHETIC_HOST,
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: SYNTHETIC_MAC,
            CONF_NAME: "MyHomeServer1",
        },
        options={CONF_SOURCE_DEFAULTS: {"1": 2}},
        entry_id="cfg_who22_r3_reload",
        unique_id=SYNTHETIC_MAC,
    )
    entry_reload.add_to_hass(hass)
    gw = _make_gateway()
    runtime = MyHOMERuntimeData(gateway=gw)
    entry_reload.runtime_data = runtime
    z75 = _make_who22_zone(
        hass, gw, where="75", output_area=None, entry=entry_reload, runtime=runtime
    )
    ent_reg.async_get_or_create(
        "media_player", DOMAIN, str(z75.unique_id), config_entry=entry_reload
    )

    flow_reload = MyhomeOptionsFlowHandler(entry_reload)
    flow_reload.hass = hass
    menu = await flow_reload.async_step_init()
    assert menu["type"] == FlowResultType.MENU
    form = await flow_reload.async_step_user()
    assert form["type"] == FlowResultType.FORM
    assert flow_reload._audio_environments() == ["1", "7"]
    schema_keys = {str(k) for k in form["data_schema"].schema}
    assert CONF_SOURCE_DEFAULT_FIELD.format("1") in schema_keys
    assert CONF_SOURCE_DEFAULT_FIELD.format("7") in schema_keys

    with patch.object(hass.config_entries, "async_reload", return_value=True):
        saved = await flow_reload.async_step_user(
            {
                "address": SYNTHETIC_HOST,
                "password": "12345",
                "command_worker_count": 2,
                "generate_events": False,
                CONF_SOURCE_DEFAULT_FIELD.format("1"): "2",
                CONF_SOURCE_DEFAULT_FIELD.format("7"): "none",
            }
        )
    assert saved["type"] == FlowResultType.CREATE_ENTRY
    assert saved["data"][CONF_SOURCE_DEFAULTS] == {"1": 2}

    # 2. Pre-learning fallback wipe: user saved default for env "7", then z75 learns output_area=1.
    #    Env "7" must stay visible until the user explicitly clears it to "none".
    entry_learned = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: SYNTHETIC_HOST,
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: SYNTHETIC_MAC_2,
            CONF_NAME: "MyHomeServer1",
        },
        options={CONF_SOURCE_DEFAULTS: {"7": 2}},
        entry_id="cfg_who22_r3_learned",
        unique_id=SYNTHETIC_MAC_2,
    )
    entry_learned.add_to_hass(hass)
    gw2 = _make_gateway(mac=SYNTHETIC_MAC_2)
    runtime2 = MyHOMERuntimeData(gateway=gw2)
    entry_learned.runtime_data = runtime2
    z75_learned = _make_who22_zone(
        hass, gw2, where="75", output_area=1, entry=entry_learned, runtime=runtime2
    )
    ent_reg.async_get_or_create(
        "media_player", DOMAIN, str(z75_learned.unique_id), config_entry=entry_learned
    )

    flow_learned = MyhomeOptionsFlowHandler(entry_learned)
    flow_learned.hass = hass
    assert flow_learned._audio_environments() == ["1", "7"]
    flow_learned.options = dict(entry_learned.options)
    flow_learned._persist_audio_options(
        {
            CONF_SOURCE_DEFAULT_FIELD.format("1"): "none",
            CONF_SOURCE_DEFAULT_FIELD.format("7"): "none",
        }
    )
    assert flow_learned.options[CONF_SOURCE_DEFAULTS] == {}
    # Once explicitly cleared in self.options, env "7" must NOT be resurrected from config_entry.options
    assert flow_learned._audio_environments() == ["1"]

    # 3. Unloaded/retrying entry (runtime is None) with Area-0 3#0#6 and saved default on env "2"
    #    (plus invalid keys filtered out and non-mapping CONF_SOURCE_DEFAULTS tolerated).
    mac_unloaded = "00:03:50:00:22:03"
    entry_unloaded = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac_unloaded},
        options={CONF_SOURCE_DEFAULTS: {"2": 1, "0": 3, "10": 1, "bad": 2}},
        entry_id="cfg_who22_r3_unloaded",
        unique_id=mac_unloaded,
    )
    entry_unloaded.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "media_player", DOMAIN, f"{mac_unloaded}-22-06#22", config_entry=entry_unloaded
    )
    flow_unloaded = MyhomeOptionsFlowHandler(entry_unloaded)
    flow_unloaded.hass = hass
    assert flow_unloaded.options is None
    assert flow_unloaded._audio_environments() == ["2"]

    flow_unloaded.options = {CONF_SOURCE_DEFAULTS: "not-a-mapping"}
    assert flow_unloaded._audio_environments() == []


@pytest.mark.asyncio
async def test_who22_announce_partial_route_failure_restores_matrix_source(
    hass: HomeAssistant,
) -> None:
    """PR #1081 Round-3 LOW #2: WHO=22 disconnect frame 1 marks env touched/disconnected so restore reconnects it."""
    gw = _make_gateway()
    pool = DecoderPool(hass, {"media_player.cast_1": 1})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    coord = AnnouncementCoordinator(hass, runtime, entry_title="MyHomeServer1")
    runtime.announcement_coordinator = coord
    opts = {
        CONF_SOURCE_NAME.format(1): "Cast 1",
        CONF_SOURCE_NAME.format(3): "FM Radio",
    }
    entry = MagicMock()
    entry.entry_id = "entry_who22_r3_partial_route"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = opts
    entry.runtime_data = runtime

    z75 = _make_who22_zone(
        hass,
        gw,
        where="75",
        output_area=1,
        entity_id="media_player.living_75",
        entry=entry,
        runtime=runtime,
    )
    z76 = _make_who22_zone(
        hass,
        gw,
        where="76",
        output_area=1,
        entity_id="media_player.kitchen_76",
        entry=entry,
        runtime=runtime,
    )
    hass.states.async_set("media_player.cast_1", MediaPlayerState.IDLE)

    # 1. Frame 1 (*22*0#4#1*6##) succeeds, Frame 2 (*22*1#4#1*2#1##) raises -> orig_src (3) MUST be restored!
    z75._attr_state = MediaPlayerState.ON
    z75._attr_source = "FM Radio"
    z76._attr_state = MediaPlayerState.OFF
    z76._attr_source = None

    sent_case1: list[str] = []
    failed_once = False

    async def _fail_frame2_case1(cmd: Any) -> asyncio.Future[float]:
        nonlocal failed_once
        raw = str(cmd)
        sent_case1.append(raw)
        if raw == "*22*1#4#1*2#1##" and not failed_once:
            failed_once = True
            raise RuntimeError("frame 2 failed")
        return _done_future()

    gw.send = AsyncMock(side_effect=_fail_frame2_case1)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        pytest.raises(RuntimeError, match="frame 2 failed"),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=(z75.entity_id,),
                media_content_id="http://ha:8123/local/bell.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    # Prepare sent disconnect + failed on connect; restore MUST re-route env 1 back to S3!
    assert sent_case1 == [
        "*22*0#4#1*6##",
        "*22*1#4#1*2#1##",
        "*22*0#4#1*6##",
        "*22*1#4#1*2#3##",
    ]

    # 2. Adjacent case: orig_src == decoder_source (1), OFF target z75 forces WHO=22 route on env 1,
    #    Frame 1 disconnects env 1 (leaving co-env ON z76 silent), Frame 2 raises -> MUST restore S1!
    z75._attr_state = MediaPlayerState.OFF
    z75._attr_source = "Cast 1"
    z76._attr_state = MediaPlayerState.ON
    z76._attr_source = "Cast 1"

    sent_case2: list[str] = []
    failed_once_2 = False

    async def _fail_frame2_case2(cmd: Any) -> asyncio.Future[float]:
        nonlocal failed_once_2
        raw = str(cmd)
        sent_case2.append(raw)
        if raw == "*22*1#4#1*2#1##" and not failed_once_2:
            failed_once_2 = True
            raise RuntimeError("frame 2 failed same src")
        return _done_future()

    gw.send = AsyncMock(side_effect=_fail_frame2_case2)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        pytest.raises(RuntimeError, match="frame 2 failed same src"),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=(z75.entity_id,),
                media_content_id="http://ha:8123/local/bell.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    # After prepare's wake + disconnect + failed connect, restore reconnects env 1 to S1 and turns OFF z75.
    assert sent_case2.count("*22*1#4#1*2#1##") == 2
    assert "*22*0#4#0*3#7#5##" in sent_case2

    # 3. Frame 1 (*22*0#4#1*6##) raises BEFORE queuing -> env 1 untouched, no restore route sent!
    z75._attr_state = MediaPlayerState.ON
    z75._attr_source = "FM Radio"
    z76._attr_state = MediaPlayerState.OFF
    z76._attr_source = None

    sent_case3: list[str] = []

    async def _fail_frame1(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        sent_case3.append(raw)
        if raw == "*22*0#4#1*6##":
            raise RuntimeError("frame 1 failed")
        return _done_future()

    gw.send = AsyncMock(side_effect=_fail_frame1)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        pytest.raises(RuntimeError, match="frame 1 failed"),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=(z75.entity_id,),
                media_content_id="http://ha:8123/local/bell.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert sent_case3 == ["*22*0#4#1*6##"]
    for z in (z75, z76):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_exclusive_playback_silences_stray_on_same_source_and_preserves_radio(
    hass: HomeAssistant,
) -> None:
    """PR #1078 WHO=22 parity: play_media and async_media_play silence stray/co-env ON rooms via WHO=22."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_exclusive_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
    }
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    # F441 2-channel layout: living (3#7#5) & dining (3#4#1) share output_area=1;
    # kitchen (3#2#2) is on output_area=2 (stray ON on Streamer S2);
    # study (3#3#1) is on output_area=3 (ON on FM Radio S1 — MUST stay ON!).
    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    dining = _make_who22_zone(
        hass, gw, where="41", output_area=1, entity_id="media_player.dining_41", entry=entry, runtime=runtime
    )
    kitchen = _make_who22_zone(
        hass, gw, where="22", output_area=2, entity_id="media_player.kitchen_22", entry=entry, runtime=runtime
    )
    study = _make_who22_zone(
        hass, gw, where="31", output_area=3, entity_id="media_player.study_31", entry=entry, runtime=runtime
    )

    living._attr_state = MediaPlayerState.OFF
    dining._attr_state = MediaPlayerState.ON
    dining._attr_source = "Radio"
    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Streamer"
    study._attr_state = MediaPlayerState.ON
    study._attr_source = "Radio"

    hass.states.async_set(
        "media_player.cast_2",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.PLAY},
    )

    events: list[str] = []

    async def _track_send(cmd: Any) -> asyncio.Future[float]:
        events.append(f"tx:{cmd}")
        return _done_future()

    gw.send = AsyncMock(side_effect=_track_send)

    async def _track_play(call: Any) -> None:
        events.append(f"svc:{call.service}:{call.data['entity_id']}")

    hass.services.async_register("media_player", "play_media", _track_play)
    hass.services.async_register("media_player", "media_play", _track_play)

    await living.async_play_media(MediaType.MUSIC, "http://192.0.2.50/track.mp3")

    # Both kitchen (stray on S2) and dining (co-env F441 output_area=1) silenced BEFORE play_media
    assert kitchen._attr_state == MediaPlayerState.OFF
    assert dining._attr_state == MediaPlayerState.OFF
    assert study._attr_state == MediaPlayerState.ON  # FM Radio in env 3 untouched!
    assert living._attr_state == MediaPlayerState.ON

    play_idx = events.index("svc:play_media:media_player.cast_2")
    assert events.index("tx:*22*0#4#0*3#2#2##") < play_idx
    assert events.index("tx:*22*0#4#0*3#4#1##") < play_idx
    assert "tx:*22*0#4#0*3#3#1##" not in events
    assert not any(ev.startswith(("tx:*16*", "tx:*#16*")) for ev in events)

    # Resuming via async_media_play also silences a newly stray ON WHO=22 zone on S2
    events.clear()
    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Streamer"
    await living.async_media_play()
    assert kitchen._attr_state == MediaPlayerState.OFF
    resume_idx = events.index("svc:media_play:media_player.cast_2")
    assert events.index("tx:*22*0#4#0*3#2#2##") < resume_idx
    assert not any(ev.startswith(("tx:*16*", "tx:*#16*")) for ev in events)

    for z in (living, dining, kitchen, study):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_auto_join_epoch_guard_dim12_status_and_fallback_echo(
    hass: HomeAssistant,
) -> None:
    """PR #1078 WHO=22 parity: pre-existing ON, Dim-12 poll, and Area-0 fallback echo never auto-join; wall buttons do."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_autojoin_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {CONF_SOURCE_NAME.format(2): "Streamer"}
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    kitchen = _make_who22_zone(
        hass, gw, where="22", output_area=2, entity_id="media_player.kitchen_22", entry=entry, runtime=runtime
    )
    hall = _make_who22_zone(
        hass, gw, where="06", output_area=None, entity_id="media_player.hall_06", entry=entry, runtime=runtime
    )

    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Streamer"
    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Streamer"
    kitchen._status_seen = True

    hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})
    assert await pool.claim(living.entity_id, environment="1") is not None
    living._active_decoder = "media_player.cast_2"

    # 1. Pre-existing ON kitchen (_bus_wake_seq == 0 <= claim_seq) MUST NOT auto-join when decoder enters PLAYING
    kitchen._track_decoders()
    try:
        hass.states.async_set("media_player.cast_2", MediaPlayerState.PLAYING, {})
        await hass.async_block_till_done()
        assert pool.get_leader(kitchen.entity_id) is None

        # 2. WHO=22 Dimension 12 status poll reply (*#22*3#2#2*12*1*4##) MUST NOT bump _bus_wake_seq or auto-join
        hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})
        await hass.async_block_till_done()
        kitchen._attr_state = MediaPlayerState.OFF
        kitchen._bus_wake_seq = 0
        kitchen.handle_event(OWNMessage.parse("*#22*3#2#2*12*1*4##"))
        await hass.async_block_till_done()
        assert kitchen._attr_state == MediaPlayerState.ON
        assert kitchen._bus_wake_seq == 0
        hass.states.async_set("media_player.cast_2", MediaPlayerState.PLAYING, {})
        await hass.async_block_till_done()
        assert pool.get_leader(kitchen.entity_id) is None

        # 3. Area-0 fallback turn-on echo (*22*1#4#1*3#0#6##) MUST NOT bump _bus_wake_seq or auto-join
        hall._attr_state = MediaPlayerState.OFF
        hall._status_seen = True
        hall._arm_fallback_area_echo()
        hall.handle_event(OWNMessage.parse("*22*1#4#1*3#0#6##"))
        await hass.async_block_till_done()
        assert hall._bus_wake_seq == 0
        assert hall._who22_output_area is None
        assert pool.get_leader(hall.entity_id) is None

        # 4. Physical wall-button WHO=22 ON (*22*1#4#2*3#2#2##) AFTER claim (while decoder IDLE) DOES auto-join on PLAYING!
        hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})
        await hass.async_block_till_done()
        kitchen._attr_state = MediaPlayerState.OFF
        kitchen.handle_event(OWNMessage.parse("*22*1#4#2*3#2#2##"))
        await hass.async_block_till_done()
        assert kitchen._bus_wake_seq > pool.claim_seq("media_player.cast_2")
        hass.states.async_set("media_player.cast_2", MediaPlayerState.PLAYING, {})
        await hass.async_block_till_done()
        assert pool.get_leader(kitchen.entity_id) == living.entity_id

        # 5. Physical WHO=22 volume-up rocker (*22*3#1*3#2#2##) on already-ON room bumps _bus_wake_seq and auto-joins!
        await pool.remove_member(kitchen.entity_id)
        kitchen._bus_wake_seq = 0
        kitchen.handle_event(OWNMessage.parse("*22*3#1*3#2#2##"))
        await hass.async_block_till_done()
        assert kitchen._bus_wake_seq > pool.claim_seq("media_player.cast_2")
        assert pool.get_leader(kitchen.entity_id) == living.entity_id
    finally:
        kitchen._untrack_decoders()
        for z in (living, kitchen, hall):
            z._cancel_auto_off()
            z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_confirmed_hw_source_lifecycle_rollback_and_source_off(
    hass: HomeAssistant,
) -> None:
    """PR #1078/#1079 WHO=22 parity: _confirmed_hw_source confirmation, co-env rollback, output_area change & source-OFF."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_confirmed_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
    }
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    z75 = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    z76 = _make_who22_zone(
        hass, gw, where="76", output_area=1, entity_id="media_player.dining_76", entry=entry, runtime=runtime
    )
    z77 = _make_who22_zone(
        hass, gw, where="77", output_area=1, entity_id="media_player.off_77", entry=entry, runtime=runtime
    )
    z21 = _make_who22_zone(
        hass, gw, where="21", output_area=2, entity_id="media_player.bed_21", entry=entry, runtime=runtime
    )

    z75._attr_state = MediaPlayerState.ON
    z76._attr_state = MediaPlayerState.ON
    z77._attr_state = MediaPlayerState.OFF
    z77._confirmed_hw_source = 1
    z21._attr_state = MediaPlayerState.ON
    z21._confirmed_hw_source = 2

    # 1. WHO=22 _route_to(2) confirms z75 & co-env ON sibling z76, invalidates mismatched OFF sibling z77
    batch_sent: set[str] = set()
    assert await z75._route_to(2, sent=batch_sent) is True
    assert z75._confirmed_hw_source == 2
    assert z76._confirmed_hw_source == 2
    assert z77._confirmed_hw_source is None
    # Batch `sent` hit on z76 also confirms z76
    z76._confirmed_hw_source = None
    assert await z76._route_to(2, sent=batch_sent) is True
    assert z76._confirmed_hw_source == 2

    # 1b. LOW-1 WHO=22 parity: OFF zone calling _route_to() clears stale mismatched self._confirmed_hw_source
    # (both on batch `sent` hit and on live 2-frame WHO=22 routing), while leaving a matching value untouched.
    z77._attr_state = MediaPlayerState.OFF
    z77._confirmed_hw_source = 1
    assert await z77._route_to(2, sent=batch_sent) is True
    assert z77._confirmed_hw_source is None
    runtime.routing_recent.clear()
    z77._confirmed_hw_source = 1
    assert await z77._route_to(2) is True
    assert z77._confirmed_hw_source is None
    runtime.routing_recent.clear()
    z77._confirmed_hw_source = 2
    assert await z77._route_to(2) is True
    assert z77._confirmed_hw_source == 2

    # 2. Failed WHO=22 route future (NACK) rolls back BOTH z75 and co-env sibling z76
    runtime.routing_recent.clear()
    pending_route: asyncio.Future[float] = asyncio.get_running_loop().create_future()

    async def _nack_route(cmd: Any) -> asyncio.Future[float]:
        if str(cmd) == "*22*1#4#1*2#1##":
            return pending_route
        return _done_future()

    gw.send = AsyncMock(side_effect=_nack_route)
    assert await z75._route_to(1) is True
    assert z75._confirmed_hw_source == 1
    assert z76._confirmed_hw_source == 1
    pending_route._gateway_nack = True  # type: ignore[attr-defined]
    pending_route.set_result(time.monotonic())
    await hass.async_block_till_done()
    assert z75._confirmed_hw_source is None
    assert z76._confirmed_hw_source is None

    # 3. Frame-2 exception after Frame-1 disconnect clears _confirmed_hw_source on z75 & co-env z76
    z75._confirmed_hw_source = 1
    z76._confirmed_hw_source = 1
    runtime.routing_recent.clear()

    async def _fail_frame2(cmd: Any) -> asyncio.Future[float]:
        if str(cmd) == "*22*1#4#1*2#2##":
            raise RuntimeError("connect failed")
        return _done_future()

    gw.send = AsyncMock(side_effect=_fail_frame2)
    with pytest.raises(RuntimeError, match="connect failed"):
        await z75._route_to(2)
    assert z75._confirmed_hw_source is None
    assert z76._confirmed_hw_source is None

    # Also test async_send_who22_route on_route_failed when routing_recent is None
    failed_cb = MagicMock()
    nack_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    nack_fut._gateway_nack = True  # type: ignore[attr-defined]
    nack_fut.set_result(time.monotonic())
    await async_send_who22_route(
        AsyncMock(return_value=nack_fut),
        "1",
        2,
        routing_recent=None,
        on_route_failed=failed_cb,
    )
    await hass.async_block_till_done()
    failed_cb.assert_called_once()

    # 4. Dynamic WHO=22 output_area change clears _confirmed_hw_source
    z75._confirmed_hw_source = 2
    z75.handle_event(OWNMessage.parse("*22*1#4#2*3#7#5##"))
    assert z75._who22_output_area == 2
    assert z75._confirmed_hw_source is None
    z75._who22_output_area = 1

    # 5. source_off_cache_listener clears _confirmed_hw_source on WHO=22 source-OFF & external disconnect
    runtime.who22_disconnect_echoes.clear()
    z75._confirmed_hw_source = 2
    z76._confirmed_hw_source = 1
    z21._confirmed_hw_source = 2
    cache_listener = source_off_cache_listener(
        runtime.routing_recent,
        runtime.media_players,
        who22_disconnect_echoes=runtime.who22_disconnect_echoes,
    )
    # Single-area WHO=22 source-2 OFF clears env 1 source 2 only (leaves env 1 source 1 & env 2 source 2)
    cache_listener(OWNMessage.parse("*22*0#4#1*2#2##"))
    assert z75._confirmed_hw_source is None
    assert z76._confirmed_hw_source == 1
    assert z21._confirmed_hw_source == 2

    # Broadcast WHO=22 source-2 OFF clears remaining source-2 across all envs (z21)
    cache_listener(OWNMessage.parse("*22*0#4#0*2#2##"))
    assert z21._confirmed_hw_source is None
    assert z76._confirmed_hw_source == 1

    # Self-echoed *22*0#4#1*6## (with pending echo) preserves z76._confirmed_hw_source
    record_who22_disconnect_echo(runtime.who22_disconnect_echoes, "1", time.monotonic())
    cache_listener(OWNMessage.parse("*22*0#4#1*6##"))
    assert z76._confirmed_hw_source == 1

    # External single-area *22*0#4#1*6## clears env 1 (z76) only, leaving env 2 (z21) intact
    z21._confirmed_hw_source = 1
    cache_listener(OWNMessage.parse("*22*0#4#1*6##"))
    assert z76._confirmed_hw_source is None
    assert z21._confirmed_hw_source == 1

    # Broadcast *22*0#4#0*6## clears ALL envs (z21)
    cache_listener(OWNMessage.parse("*22*0#4#0*6##"))
    assert z21._confirmed_hw_source is None

    for z in (z75, z76, z77, z21):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_announce_stray_silent_unknown_vol_restore_order_and_route_skip(
    hass: HomeAssistant,
) -> None:
    """PR #1079 WHO=22 parity: stray silent non-resurrection, WHO=22 vol query, silent-first restore order, route skip & cancel."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_announce_parity"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
    }
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime
    coordinator = AnnouncementCoordinator(hass, runtime, entry_title="MyHomeServer1")
    runtime.announcement_coordinator = coordinator

    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    kitchen = _make_who22_zone(
        hass, gw, where="22", output_area=2, entity_id="media_player.kitchen_22", entry=entry, runtime=runtime
    )
    bedroom = _make_who22_zone(
        hass, gw, where="31", output_area=3, entity_id="media_player.bedroom_31", entry=entry, runtime=runtime
    )

    # Case A: living OFF with UNKNOWN volume on Radio (S1), bedroom ON on Radio (S1, vol 10/31),
    # kitchen is a STRAY SILENT ON room on Streamer (S2) while cast_2 is IDLE!
    living._attr_state = MediaPlayerState.OFF
    living._attr_source = "Radio"
    living._attr_volume_level = None

    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Streamer"
    kitchen._attr_volume_level = 20 / 31.0

    bedroom._attr_state = MediaPlayerState.ON
    bedroom._attr_source = "Radio"
    bedroom._attr_volume_level = 10 / 31.0

    hass.states.async_set(
        "media_player.cast_2",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )

    queried_frames: list[str] = []

    async def _answer_vol_query(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        queried_frames.append(raw)
        if raw == "*#22*3#7#5*1##":
            living.handle_event(OWNMessage.parse("*#22*3#7#5*1*7##"))
        return _done_future()

    gw.send_status_request = AsyncMock(side_effect=_answer_vol_query)

    async def _fake_play_media(call: Any) -> None:
        url = call.data.get("media_content_id", "")

        def _finish() -> None:
            hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})

        def _start() -> None:
            hass.states.async_set(
                "media_player.cast_2", MediaPlayerState.PLAYING, {"media_content_id": url}
            )
            hass.loop.call_later(0.01, _finish)

        hass.loop.call_later(0.01, _start)

    hass.services.async_register("media_player", "play_media", _fake_play_media)
    hass.services.async_register("media_player", "volume_set", AsyncMock())
    hass.services.async_register("media_player", "media_stop", AsyncMock())

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
    ):
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id, bedroom.entity_id),
                media_content_id="http://192.0.2.50/bell.mp3",
                media_content_type=MediaType.MUSIC,
                volume=0.75,
                restore=True,
                lead_in_ms=0,
            )
        )

    frames = _sent_frames(gw)
    # 1. WHO=22 volume query sent for living's unknown volume
    assert queried_frames == ["*#22*3#7#5*1##"]
    # 2. Stray silent kitchen silenced via WHO=22 atomic OFF and NEVER woken back ON!
    assert "*22*0#4#0*3#2#2##" in frames
    assert "*22*1#4#2*3#2#2##" not in frames
    assert kitchen._attr_state == MediaPlayerState.OFF
    # 3. Silent-first restore order: Volume (7/31, 10/31) -> OFF (living) -> 2-frame WHO=22 Routing (Radio S1)
    vol_living_restore_idx = frames.index("*#22*3#7#5*#1*7##")
    vol_bedroom_restore_idx = frames.index("*#22*3#3#1*#1*10##")
    off_living_restore_idx = len(frames) - 1 - frames[::-1].index("*22*0#4#0*3#7#5##")
    route_env1_restore_idx = frames.index("*22*1#4#1*2#1##")
    route_env3_restore_idx = frames.index("*22*1#4#3*2#1##")
    assert max(vol_living_restore_idx, vol_bedroom_restore_idx) < off_living_restore_idx
    assert off_living_restore_idx < min(route_env1_restore_idx, route_env3_restore_idx)
    assert living._attr_state == MediaPlayerState.OFF
    assert bedroom._attr_state == MediaPlayerState.ON
    assert living._confirmed_hw_source is None  # powered OFF before Phase 3 routing (A1)
    assert bedroom._confirmed_hw_source == 1
    assert not any(f.startswith(("*16*", "*#16*")) for f in frames)

    # Case B: Bus-confirmed WHO=22 env skips redundant 2-frame routing + tolerates NACK on *#22*...*1##
    gw.send.reset_mock()
    queried_frames.clear()
    living._attr_state = MediaPlayerState.OFF
    living._attr_source = "Streamer"
    living._confirmed_hw_source = 2
    living._attr_volume_level = None

    async def _nack_vol_query(cmd: Any) -> asyncio.Future[float]:
        queried_frames.append(str(cmd))
        fut = _done_future()
        fut._gateway_nack = True  # type: ignore[attr-defined]
        return fut

    gw.send_status_request = AsyncMock(side_effect=_nack_vol_query)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
    ):
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id,),
                media_content_id="http://192.0.2.50/bell.mp3",
                media_content_type=MediaType.MUSIC,
                volume=0.5,
                restore=True,
                lead_in_ms=0,
            )
        )
    frames_b = _sent_frames(gw)
    assert queried_frames == ["*#22*3#7#5*1##"]
    # Zero 2-frame WHO=22 routing frames sent because env 1 was already confirmed on S2!
    assert "*22*0#4#1*6##" not in frames_b
    assert "*22*1#4#1*2#2##" not in frames_b
    assert "*22*0#4#0*3#7#5##" in frames_b
    assert "*22*1#4#1*3#7#5##" in frames_b
    assert "*#22*3#7#5*#1*16##" in frames_b

    # Case C1 (PR #1081 Round-4 #3): CancelledError on WHO=22 Frame 1 (*22*0#4#1*6##)
    # before it is queued discards env 1 from touched_envs / disconnected_envs so
    # _async_restore_hardware() does NOT unnecessarily disconnect & re-route an untouched env.
    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Radio"
    living._confirmed_hw_source = 1
    living._attr_volume_level = 10 / 31.0
    sent_c1: list[str] = []

    async def _cancel_frame1(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        sent_c1.append(raw)
        if raw == "*22*0#4#1*6##":
            raise asyncio.CancelledError
        return _done_future()

    gw.send = AsyncMock(side_effect=_cancel_frame1)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        pytest.raises(asyncio.CancelledError),
    ):
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id,),
                media_content_id="http://192.0.2.50/bell.mp3",
                media_content_type=MediaType.MUSIC,
                restore=True,
                lead_in_ms=0,
            )
        )
    assert sent_c1 == ["*22*0#4#1*6##"]

    # Case C2: Mid-prepare CancelledError on WHO=22 Frame 2 (*22*1#4#1*2#2##) AFTER Frame 1
    # was queued still restores env 1, and failed restore NACK leaves _confirmed_hw_source None.
    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Radio"
    living._confirmed_hw_source = 1
    living._attr_volume_level = 10 / 31.0
    sent_c2: list[str] = []
    cancelled_once = False

    async def _cancel_frame2_then_nack_restore(cmd: Any) -> asyncio.Future[float]:
        nonlocal cancelled_once
        raw = str(cmd)
        sent_c2.append(raw)
        if raw == "*22*1#4#1*2#2##" and not cancelled_once:
            cancelled_once = True
            raise asyncio.CancelledError
        fut = _done_future()
        if raw == "*22*1#4#1*2#1##":
            fut._gateway_nack = True  # type: ignore[attr-defined]
        return fut

    gw.send = AsyncMock(side_effect=_cancel_frame2_then_nack_restore)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        pytest.raises(asyncio.CancelledError),
    ):
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id,),
                media_content_id="http://192.0.2.50/bell.mp3",
                media_content_type=MediaType.MUSIC,
                restore=True,
                lead_in_ms=0,
            )
        )
    # Restore ran 2-frame WHO=22 reconnect to Radio S1 despite frame-2 cancellation,
    # and because the restore route future was NACKed, _confirmed_hw_source stays None.
    assert sent_c2 == ["*22*0#4#1*6##", "*22*1#4#1*2#2##", "*22*0#4#1*6##", "*22*1#4#1*2#1##"]
    assert living._confirmed_hw_source is None

    # Case D: Frame 1 (*22*0#4#1*6##) ACKs while Frame 2 (*22*1#4#1*2#2##) NACKs during
    # strict future wait on an env whose orig_src == decoder_source (2, unconfirmed) ->
    # env MUST stay in disconnected_envs so restore reconnects Source 2!
    living._attr_state = MediaPlayerState.OFF
    living._attr_source = "Streamer"
    living._confirmed_hw_source = None
    living._attr_volume_level = 10 / 31.0
    sent_d: list[str] = []
    nacked_frame2_once = False

    async def _ack_frame1_nack_frame2(cmd: Any) -> asyncio.Future[float]:
        nonlocal nacked_frame2_once
        raw = str(cmd)
        sent_d.append(raw)
        fut = _done_future()
        if raw == "*22*1#4#1*2#2##" and not nacked_frame2_once:
            nacked_frame2_once = True
            fut._gateway_nack = True  # type: ignore[attr-defined]
        return fut

    gw.send = AsyncMock(side_effect=_ack_frame1_nack_frame2)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        pytest.raises(HomeAssistantError),
    ):
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id,),
                media_content_id="http://192.0.2.50/bell.mp3",
                media_content_type=MediaType.MUSIC,
                restore=True,
                lead_in_ms=0,
            )
        )
    # Prepare sent wake (OFF+ON) + disconnect + NACKed connect; restore powered OFF living
    # AND re-sent 2-frame WHO=22 reconnect to Source 2 because disconnected_envs was still armed!
    assert sent_d.count("*22*0#4#1*6##") == 2
    assert sent_d.count("*22*1#4#1*2#2##") == 2
    assert living._attr_state == MediaPlayerState.OFF
    assert living._confirmed_hw_source is None  # powered OFF before Phase 3 reconnect (A1)

    # Case E (Finding A1 WHO=22 parity): co-env OFF WHO=22 sibling is NEVER stamped
    # with _confirmed_hw_source on WHO=22 prepare (restore=False) or restore (restore=True).
    co_off = _make_who22_zone(
        hass,
        gw,
        where="76",
        output_area=1,
        entity_id="media_player.co_off_76",
        entry=entry,
        runtime=runtime,
    )
    co_off._attr_state = MediaPlayerState.OFF
    co_off._attr_source = "Radio"
    co_off._confirmed_hw_source = None
    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Radio"
    living._confirmed_hw_source = 1
    gw.send = AsyncMock(side_effect=lambda _cmd: _done_future())
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
    ):
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id,),
                media_content_id="http://192.0.2.50/bell.mp3",
                media_content_type=MediaType.MUSIC,
                restore=False,
                lead_in_ms=0,
            )
        )
    assert living._confirmed_hw_source == 2
    assert co_off._confirmed_hw_source is None

    living._attr_source = "Radio"
    living._confirmed_hw_source = 1
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
    ):
        await coordinator.async_announce(
            AnnouncementRequest(
                target_zones=(living.entity_id,),
                media_content_id="http://192.0.2.50/bell.mp3",
                media_content_type=MediaType.MUSIC,
                restore=True,
                lead_in_ms=0,
            )
        )
    assert living._confirmed_hw_source == 1
    assert co_off._confirmed_hw_source is None

    await coordinator.async_stop()
    for z in (living, kitchen, bedroom, co_off):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_auto_join_blocks_wake_echo_and_same_source_rebroadcast_while_playing(
    hass: HomeAssistant,
) -> None:
    """PR #1078/#1081 MEDIUM-1 WHO=22 parity: wake-echo race & same-source re-broadcast while PLAYING never auto-join."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_medium1_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
        CONF_SOURCE_DEFAULTS: {"2": 1},
    }
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    living = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", entry=entry, runtime=runtime
    )
    kitchen = _make_who22_zone(
        hass, gw, where="22", output_area=2, entity_id="media_player.kitchen_22", entry=entry, runtime=runtime
    )

    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Streamer"
    hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})
    assert await pool.claim(living.entity_id, environment="1") is not None
    living._active_decoder = "media_player.cast_2"
    hass.states.async_set("media_player.cast_2", MediaPlayerState.PLAYING, {})

    # (a) HA async_turn_on() wake-echo race: kitchen is OFF on Streamer (default Radio = 1).
    # Gateway echoes *22*1#4#2*3#2#2## right after wake ON, BEFORE _apply_default_source() routes Env 2 to Radio.
    kitchen._attr_state = MediaPlayerState.OFF
    kitchen._attr_source = "Streamer"
    kitchen._status_seen = True
    kitchen._bus_wake_seq = 0
    sent_frames: list[str] = []

    async def _send_with_wake_echo(cmd: Any) -> asyncio.Future[float]:
        frame = str(cmd)
        sent_frames.append(frame)
        fut = _done_future()
        if frame == "*22*1#4#2*3#2#2##":
            # Simulate gateway echoing our own wake ON before _apply_default_source runs
            kitchen._attr_state = MediaPlayerState.ON
            kitchen.handle_event(OWNMessage.parse("*22*1#4#2*3#2#2##"))
        return fut

    gw.send = AsyncMock(side_effect=_send_with_wake_echo)
    await kitchen.async_turn_on()
    await hass.async_block_till_done()

    assert kitchen._bus_wake_seq == 0
    assert pool.get_leader(kitchen.entity_id) is None
    assert kitchen._attr_source == "Radio"
    assert "*22*1#4#2*2#1##" in sent_frames
    assert all(not f.startswith("*16*") for f in sent_frames)

    # (b) Pre-existing ON room receiving same-source WHO=22 re-broadcasts or already-ON echo while PLAYING
    # MUST NOT bump _bus_wake_seq or auto-join.
    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Streamer"
    kitchen._bus_wake_seq = 0

    for stale_frame in (
        "*22*23#4#2*5#2#2##",      # WHO=22 active-source notification (same source 2)
        "*22*1#4#2*2#2##",         # WHO=22 area-source connect re-broadcast (same source 2)
        "*22*35#4#2#2*3#2#2##",    # WHO=22 WHAT 35 zone-addressed same-source route
        "*22*1#4#2*3#2#2##",       # WHO=22 already-ON echo while already ON
    ):
        kitchen.handle_event(OWNMessage.parse(stale_frame))
        await hass.async_block_till_done()
        assert kitchen._bus_wake_seq == 0, f"Unexpected seq bump for {stale_frame}"
        assert pool.get_leader(kitchen.entity_id) is None, f"False auto-join for {stale_frame}"

    # Direct _async_auto_join_active_stream() call also blocked by _bus_wake_seq <= claim_seq
    await kitchen._async_auto_join_active_stream()
    assert pool.get_leader(kitchen.entity_id) is None

    # (c) Positive controls: physical WHO=22 source switch (Radio -> Streamer) via active-source
    # notification OR WHAT 35 bumps _bus_wake_seq > claim_seq and DOES auto-join while PLAYING.
    hass.services.async_register("media_player", "volume_set", AsyncMock())
    kitchen._attr_source = "Radio"
    kitchen._bus_wake_seq = 0
    kitchen.handle_event(OWNMessage.parse("*22*23#4#2*5#2#2##"))
    await hass.async_block_till_done()
    assert kitchen._bus_wake_seq > pool.claim_seq("media_player.cast_2")
    assert pool.get_leader(kitchen.entity_id) == living.entity_id

    await pool.remove_member(kitchen.entity_id)
    kitchen._attr_source = "Radio"
    kitchen._bus_wake_seq = 0
    kitchen.handle_event(OWNMessage.parse("*22*35#4#2#2*3#2#2##"))
    await hass.async_block_till_done()
    assert kitchen._bus_wake_seq > pool.claim_seq("media_player.cast_2")
    assert pool.get_leader(kitchen.entity_id) == living.entity_id

    for z in (living, kitchen):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_join_players_silences_co_env_on_zones_including_area0_before_routing(
    hass: HomeAssistant,
) -> None:
    """PR #1078/#1079/#1081 MEDIUM-2 WHO=22 parity: async_join_players silences co-env ON rooms (incl. Area-0) first."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_medium2_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
    }
    pool = DecoderPool(hass, {"media_player.cast_2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    living = _make_who22_zone(
        hass, gw, where="35", output_area=3, entity_id="media_player.living_35", entry=entry, runtime=runtime
    )
    bedroom = _make_who22_zone(
        hass, gw, where="21", output_area=2, entity_id="media_player.bedroom_21", entry=entry, runtime=runtime
    )
    kitchen = _make_who22_zone(
        hass, gw, where="22", output_area=2, entity_id="media_player.kitchen_22", entry=entry, runtime=runtime
    )
    hall_06 = _make_who22_zone(
        hass, gw, where="06", output_area=2, entity_id="media_player.hall_06", entry=entry, runtime=runtime
    )
    study = _make_who22_zone(
        hass, gw, where="41", output_area=4, entity_id="media_player.study_41", entry=entry, runtime=runtime
    )
    announcing_23 = _make_who22_zone(
        hass, gw, where="23", output_area=2, entity_id="media_player.announcing_23", entry=entry, runtime=runtime
    )

    hass.services.async_register("media_player", "volume_set", AsyncMock())
    hass.states.async_set("media_player.cast_2", MediaPlayerState.IDLE, {})
    assert await pool.claim(living.entity_id, environment="3") is not None
    living._active_decoder = "media_player.cast_2"
    hass.states.async_set("media_player.cast_2", MediaPlayerState.PLAYING, {})
    living._attr_state = MediaPlayerState.ON
    living._attr_source = "Streamer"

    bedroom._attr_state = MediaPlayerState.OFF
    bedroom._attr_source = "Radio"

    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Radio"
    kitchen._status_seen = True

    # Area-0 speaker (3#0#6) with learned output_area=2 sharing Env 2
    hall_06._attr_state = MediaPlayerState.ON
    hall_06._attr_source = "Radio"
    hall_06._status_seen = True

    # Other environment (Env 4) ON room — MUST NOT be silenced
    study._attr_state = MediaPlayerState.ON
    study._attr_source = "Radio"

    # Co-env ON room currently announcing — MUST NOT be silenced (#1079 guard)
    announcing_23._attr_state = MediaPlayerState.ON
    announcing_23._attr_source = "Radio"
    announcing_23._announcing = True

    # Gate OFF futures to prove async_join_players awaits silencing delivery BEFORE 2-frame WHO=22 routing!
    wire_order: list[str] = []
    pending_offs: list[asyncio.Future[float]] = []

    async def _gated_send(cmd: Any) -> asyncio.Future[float]:
        frame = str(cmd)
        wire_order.append(frame)
        if frame in ("*22*0#4#0*3#2#2##", "*22*0#4#0*3#0#6##"):
            fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
            pending_offs.append(fut)
            return fut
        return _done_future()

    gw.send = AsyncMock(side_effect=_gated_send)

    join_task = asyncio.create_task(living.async_join_players([bedroom.entity_id]))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Both co-env ungrouped ON rooms (3#2#2 and Area-0 3#0#6) received atomic WHO=22 OFF;
    # routing has NOT started yet because their OFF futures are still pending!
    assert "*22*0#4#0*3#2#2##" in wire_order
    assert "*22*0#4#0*3#0#6##" in wire_order
    assert "*22*0#4#2*6##" not in wire_order
    assert "*22*1#4#2*2#2##" not in wire_order
    assert len(pending_offs) == 2

    # Release OFF futures -> 2-frame WHO=22 routing + bedroom wake now proceed
    for fut in pending_offs:
        fut.set_result(time.monotonic())
    await join_task

    route_idx = wire_order.index("*22*0#4#2*6##")
    connect_idx = wire_order.index("*22*1#4#2*2#2##")
    assert wire_order.index("*22*0#4#0*3#2#2##") < route_idx
    assert wire_order.index("*22*0#4#0*3#0#6##") < route_idx
    assert route_idx < connect_idx
    assert "*22*1#4#2*3#2#1##" in wire_order
    # Zero WHO=16 leaks
    assert all(not f.startswith("*16*") for f in wire_order)

    # Silenced zones are OFF; other-env & announcing zones remain untouched
    assert kitchen._attr_state == MediaPlayerState.OFF
    assert kitchen._bus_wake_seq == 0
    assert hall_06._attr_state == MediaPlayerState.OFF
    assert hall_06._bus_wake_seq == 0
    assert study._attr_state == MediaPlayerState.ON
    assert announcing_23._attr_state == MediaPlayerState.ON
    assert "*22*0#4#0*3#4#1##" not in wire_order
    assert "*22*0#4#0*3#2#3##" not in wire_order

    # Subsequent WHO=22 routing echo for Env 2 -> Source 2 does NOT wake or auto-join silenced rooms
    for z in (kitchen, hall_06):
        z.handle_event(OWNMessage.parse("*22*23#4#2*5#2#2##"))
    await hass.async_block_till_done()
    assert kitchen._attr_state == MediaPlayerState.OFF
    assert hall_06._attr_state == MediaPlayerState.OFF
    assert pool.get_leader(kitchen.entity_id) is None
    assert pool.get_leader(hall_06.entity_id) is None

    # Area-0 speaker (3#0#6, output_area=2) joining directly also silences co-env ON kitchen (3#2#2) first!
    await pool.remove_member(bedroom.entity_id)
    runtime.routing_recent.clear()
    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Radio"
    hall_06._attr_state = MediaPlayerState.OFF
    announcing_23._announcing = False
    announcing_23._attr_state = MediaPlayerState.OFF
    wire_order_2: list[str] = []

    async def _record_send(cmd: Any) -> asyncio.Future[float]:
        wire_order_2.append(str(cmd))
        return _done_future()

    gw.send = AsyncMock(side_effect=_record_send)
    await living.async_join_players([hall_06.entity_id])
    assert wire_order_2.index("*22*0#4#0*3#2#2##") < wire_order_2.index("*22*0#4#2*6##")
    assert "*22*1#4#2*2#2##" in wire_order_2
    assert "*22*1#4#2*3#0#6##" in wire_order_2
    assert kitchen._attr_state == MediaPlayerState.OFF
    assert all(not f.startswith("*16*") for f in wire_order_2)

    # Borrowed decoder skips co-env silencing on WHO=22 (#1079 integration guard)
    await pool.remove_member(hall_06.entity_id)
    runtime.routing_recent.clear()
    kitchen._attr_state = MediaPlayerState.ON
    kitchen._attr_source = "Radio"
    bedroom._attr_state = MediaPlayerState.OFF
    wire_order_3: list[str] = []

    async def _record_send_3(cmd: Any) -> asyncio.Future[float]:
        wire_order_3.append(str(cmd))
        return _done_future()

    gw.send = AsyncMock(side_effect=_record_send_3)
    pool.reserve_borrowed_decoder("media_player.cast_2")
    try:
        await living.async_join_players([bedroom.entity_id])
    finally:
        pool.release_borrowed_decoder("media_player.cast_2")
    assert "*22*0#4#0*3#2#2##" not in wire_order_3
    assert kitchen._attr_state == MediaPlayerState.ON

    for z in (living, bedroom, kitchen, hall_06, study, announcing_23):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_decoder_media_mirroring_companion_precedence_and_announcing_suppression(
    hass: HomeAssistant,
) -> None:
    """WHO=22 zones inherit all #1078/#1079 decoder mirroring, companion precedence, OFF & _announcing guards."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MagicMock()
    entry.entry_id = "who22_ma_mirror_entry"
    entry.data = {CONF_MAC: gw.mac}
    entry.options = {CONF_SOURCE_NAME.format(1): "Streamer"}

    pool = DecoderPool(
        hass,
        {"media_player.cxn": 1},
        companion_map={"media_player.cxn": "media_player.cxn_dlna"},
    )
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    zone = _make_who22_zone(
        hass,
        gw,
        where="75",
        output_area=1,
        entity_id="media_player.living_75",
        entry=entry,
        runtime=runtime,
    )
    zone._active_decoder = "media_player.cxn"
    zone._attr_state = MediaPlayerState.ON
    zone._attr_source = "Streamer"
    zone._companion_cache = {"media_player.cxn": "media_player.cxn_dlna"}

    cet_plus_2 = timezone(timedelta(hours=2))
    comp_ts = datetime(2026, 6, 15, 14, 30, 0, tzinfo=cet_plus_2)
    prim_ts = datetime(2026, 6, 15, 14, 35, 0, tzinfo=UTC)

    # 1. Active companion wins over idle primary; timestamp normalized to UTC
    hass.states.async_set(
        "media_player.cxn",
        MediaPlayerState.IDLE,
        {
            "media_content_id": "stale://primary",
            "media_content_type": "radio",
            "media_duration": 999,
            "media_position": 99,
            "media_position_updated_at": prim_ts,
            "entity_picture": "/api/primary_stale.jpg",
            "media_title": "Stale Primary",
        },
    )
    hass.states.async_set(
        "media_player.cxn_dlna",
        MediaPlayerState.PLAYING,
        {
            "media_content_id": "http://192.0.2.10:8097/flow/living.flac",
            "media_content_type": MediaType.MUSIC,
            "media_duration": 240.9,
            "media_position": 45.2,
            "media_position_updated_at": comp_ts.isoformat(),
            "entity_picture": "/api/ma/cover.jpg",
            "media_title": "MA Flow Track",
        },
    )
    assert zone._should_mirror_decoder_media() is True
    assert zone.media_content_id == "http://192.0.2.10:8097/flow/living.flac"
    assert zone.media_content_type == MediaType.MUSIC
    assert zone.media_duration == 240
    assert zone.media_position == 45
    assert zone.media_position_updated_at == datetime(2026, 6, 15, 12, 30, 0, tzinfo=UTC)
    assert zone.entity_picture == "/api/ma/cover.jpg"
    assert zone.media_title == "MA Flow Track"

    # 2. Active primary is NEVER shadowed by stale attributes on an idle companion
    hass.states.async_set(
        "media_player.cxn",
        MediaPlayerState.PLAYING,
        {
            "media_content_id": "radio://fip",
            "media_content_type": "radio",
            "media_duration": 0,  # <= 0 -> None (live/chunked stream)
            "media_position": 12,
            "media_position_updated_at": prim_ts,
            "entity_picture": "/api/radio_fip.png",
            "media_title": "FIP Live",
        },
    )
    hass.states.async_set(
        "media_player.cxn_dlna",
        MediaPlayerState.IDLE,
        {
            "media_content_id": "http://192.0.2.10:8097/stale_ma_stream.flac",
            "media_content_type": MediaType.MUSIC,
            "media_duration": 240,
            "media_position": 88,
            "media_position_updated_at": comp_ts,
            "entity_picture": "/api/stale_ma.jpg",
            "media_title": "Stale MA Track",
        },
    )
    assert zone.media_content_id == "radio://fip"
    assert zone.media_content_type == "radio"
    assert zone.media_duration is None
    assert zone.media_position == 12
    assert zone.media_position_updated_at == prim_ts
    assert zone.entity_picture == "/api/radio_fip.png"
    assert zone.media_title == "FIP Live"

    # 3. _announcing suppresses all 6 mirrored properties (both PLAYING and PAUSED hold)
    hass.states.async_set(
        "media_player.cxn_dlna",
        MediaPlayerState.PLAYING,
        {
            "media_content_id": "http://192.0.2.22:8123/api/myhome/announce/ephemeral.mp3",
            "media_content_type": MediaType.MUSIC,
            "media_duration": 8,
            "media_position": 3,
            "media_position_updated_at": prim_ts,
            "entity_picture": "/api/announce_art.jpg",
        },
    )
    for hold_state in (None, MediaPlayerState.PAUSED):
        zone._announcing = True
        zone._announce_hold_state = hold_state
        assert zone._should_mirror_decoder_media() is False
        assert zone.media_content_id is None
        assert zone.media_content_type is None
        assert zone.media_duration is None
        assert zone.media_position is None
        assert zone.media_position_updated_at is None
        assert zone.entity_picture is None

    # Recovers cleanly once _announcing ends
    zone._announcing = False
    zone._announce_hold_state = None
    assert zone._should_mirror_decoder_media() is True
    assert zone.media_content_id == "http://192.0.2.22:8123/api/myhome/announce/ephemeral.mp3"
    assert zone.media_duration == 8
    assert zone.media_position == 3
    assert zone.media_position_updated_at == prim_ts
    assert zone.entity_picture == "/api/announce_art.jpg"

    # 4. OFF guard suppresses all 6 properties (including entity_picture)
    zone._attr_state = MediaPlayerState.OFF
    assert zone.state == MediaPlayerState.OFF
    assert zone._should_mirror_decoder_media() is False
    assert zone.media_content_id is None
    assert zone.media_content_type is None
    assert zone.media_duration is None
    assert zone.media_position is None
    assert zone.media_position_updated_at is None
    assert zone.entity_picture is None


@pytest.mark.asyncio
async def test_who22_play_media_dlna_artwork_enqueue_gating_and_media_source_resolution(
    hass: HomeAssistant,
) -> None:
    """WHO=22 play_media inherits DLNA imageUrl translation, feature-gated enqueue, and media-source:// resolution."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: gw.mac},
        options={CONF_SOURCE_NAME.format(1): "Streamer"},
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    cambridge_entry = MockConfigEntry(domain="cambridge_audio", data={})
    cambridge_entry.add_to_hass(hass)
    dlna_entry = MockConfigEntry(domain="dlna_dmr", data={})
    dlna_entry.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "media_player",
        "cambridge_audio",
        "cxn_primary_uid",
        config_entry=cambridge_entry,
        suggested_object_id="cxn_primary",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "dlna_dmr",
        "cxn_dlna_uid",
        config_entry=dlna_entry,
        suggested_object_id="cxn_dlna",
    )

    pool = DecoderPool(
        hass,
        {"media_player.cxn_primary": 1},
        companion_map={"media_player.cxn_primary": "media_player.cxn_dlna"},
        stream_incompatible={"media_player.cxn_primary"},
    )
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime

    zone = _make_who22_zone(
        hass,
        gw,
        where="75",
        output_area=1,
        entity_id="media_player.living_75",
        entry=entry,
        runtime=runtime,
    )
    zone._companion_cache = {"media_player.cxn_primary": "media_player.cxn_dlna"}

    play_calls: list[dict[str, Any]] = []

    async def _handle_play_media(call: Any) -> None:
        play_calls.append(dict(call.data))

    hass.services.async_register("media_player", "play_media", _handle_play_media)
    hass.services.async_register("media_player", "volume_set", AsyncMock())

    # 1. DLNA artwork translation (without mutating caller dicts) + enqueue suppressed when unsupported
    hass.states.async_set(
        "media_player.cxn_primary",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA)},
    )
    hass.states.async_set(
        "media_player.cxn_dlna",
        MediaPlayerState.IDLE,
        {
            ATTR_SUPPORTED_FEATURES: int(
                MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP
            )
        },
    )

    caller_meta = {
        "title": "Blue in Green",
        "imageUrl": "http://192.0.2.10:8095/imageproxy?path=cover.jpg",
    }
    caller_extra: dict[str, Any] = {"metadata": caller_meta}

    await zone.async_play_media(
        MediaType.MUSIC,
        "http://192.0.2.10:8097/flow/living.flac",
        enqueue=MediaPlayerEnqueue.REPLACE,
        extra=caller_extra,
    )
    await hass.async_block_till_done()

    assert len(play_calls) == 1
    forwarded = play_calls[0]
    assert forwarded["entity_id"] == "media_player.cxn_dlna"
    assert "enqueue" not in forwarded
    assert forwarded["extra"]["thumb"] == "http://192.0.2.10:8095/imageproxy?path=cover.jpg"
    assert (
        forwarded["extra"]["metadata"]["album_art_uri"]
        == "http://192.0.2.10:8095/imageproxy?path=cover.jpg"
    )
    # Caller dicts were shallow-copied, never mutated
    assert "thumb" not in caller_extra
    assert "album_art_uri" not in caller_meta

    frames = _sent_frames(gw)
    assert "*22*0#4#0*3#7#5##" in frames
    assert "*22*1#4#1*3#7#5##" in frames
    assert "*22*0#4#1*6##" in frames
    assert "*22*1#4#1*2#1##" in frames
    assert all(not f.startswith("*16*") for f in frames)

    # 2. Feature-gated enqueue forwarded when supported + media-source:// resolution on WHO=22
    play_calls.clear()
    gw.send.reset_mock()
    hass.states.async_set(
        "media_player.cxn_dlna",
        MediaPlayerState.IDLE,
        {
            ATTR_SUPPORTED_FEATURES: int(
                MediaPlayerEntityFeature.PLAY_MEDIA
                | MediaPlayerEntityFeature.MEDIA_ENQUEUE
            )
        },
    )
    with (
        patch(
            "custom_components.myhome.media_player.media_source.async_resolve_media",
            new=AsyncMock(
                return_value=PlayMedia(url="/local/bell.mp3", mime_type="audio/mpeg")
            ),
        ) as mock_resolve,
        patch(
            "custom_components.myhome.media_player.async_process_play_media_url",
            return_value="http://192.0.2.22:8123/local/bell.mp3",
        ),
    ):
        await zone.async_play_media(
            MediaType.MUSIC,
            "media-source://media_source/local/bell.mp3",
            enqueue=MediaPlayerEnqueue.REPLACE,
        )
    await hass.async_block_till_done()

    mock_resolve.assert_awaited_once_with(
        hass, "media-source://media_source/local/bell.mp3", "media_player.cxn_dlna"
    )
    assert len(play_calls) == 1
    assert play_calls[0]["entity_id"] == "media_player.cxn_dlna"
    assert play_calls[0]["media_content_id"] == "http://192.0.2.22:8123/local/bell.mp3"
    assert play_calls[0]["media_content_type"] == "audio/mpeg"
    assert play_calls[0]["enqueue"] == MediaPlayerEnqueue.REPLACE
    assert all(not f.startswith("*16*") for f in _sent_frames(gw))

    zone._cancel_auto_off()
    zone._cancel_pending_off()


@pytest.mark.asyncio
async def test_who22_area0_grouping_feature_and_music_assistant_loop_guard(
    hass: HomeAssistant,
) -> None:
    """WHO=22 3#0#P advertises GROUPING once output_area is set/learned; loop guard blocks music_assistant & #22 zones."""
    gw = _make_gateway(model="MyHomeServer1")
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: gw.mac}, options={})
    entry.add_to_hass(hass)

    # 1. Pre-configured output_area on 3#0#6 exposes GROUPING immediately; dynamic 3#0#7 learns it from bus
    preconfigured = _make_who22_zone(
        hass, gw, where="06", output_area=2, entity_id="media_player.hall_06", entry=entry
    )
    dynamic = _make_who22_zone(
        hass, gw, where="07", output_area=None, entity_id="media_player.porch_07", entry=entry
    )
    assert bool(preconfigured.supported_features & MediaPlayerEntityFeature.GROUPING)
    assert not bool(dynamic.supported_features & MediaPlayerEntityFeature.GROUPING)

    dynamic.handle_event(OWNMessage.parse("*22*1#4#2*3#0#7##"))
    assert dynamic._who22_output_area == 2
    assert bool(dynamic.supported_features & MediaPlayerEntityFeature.GROUPING)

    # 2. Loop guard excludes both WHO=22 myhome zones and official music_assistant / mass_player_type entities
    ent_reg = er.async_get(hass)
    ma_entry = MockConfigEntry(domain="music_assistant", data={})
    ma_entry.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "media_player",
        DOMAIN,
        f"{gw.mac}-22-06#22",
        config_entry=entry,
        suggested_object_id="hall_06",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "music_assistant",
        "ma_shadow_uid",
        config_entry=ma_entry,
        suggested_object_id="ma_hall_06",
    )
    hass.states.async_set(
        "media_player.unregistered_ma_clone",
        MediaPlayerState.IDLE,
        {"mass_player_type": "player"},
    )

    excluded = set(async_get_excluded_decoders(hass))
    assert "media_player.hall_06" in excluded
    assert "media_player.ma_hall_06" in excluded
    assert "media_player.unregistered_ma_clone" in excluded

    mixin = OptionsFlowAudioMixin()
    mixin.hass = hass
    mixin.config_entry = entry
    errors: dict[str, str] = {}
    mixin._validate_audio_decoders(
        {
            CONF_DECODER_ENTITY.format(1): "media_player.hall_06",
            CONF_DECODER_SOURCE.format(1): 1,
            CONF_DECODER_ENTITY.format(2): "media_player.ma_hall_06",
            CONF_DECODER_SOURCE.format(2): 2,
            CONF_DECODER_ENTITY.format(3): "media_player.unregistered_ma_clone",
            CONF_DECODER_SOURCE.format(3): 3,
        },
        errors,
    )
    assert errors == {
        CONF_DECODER_ENTITY.format(1): "myhome_entity_not_allowed",
        CONF_DECODER_ENTITY.format(2): "mass_entity_not_allowed",
        CONF_DECODER_ENTITY.format(3): "mass_entity_not_allowed",
    }

    for z in (preconfigured, dynamic):
        z._cancel_auto_off()
        z._cancel_pending_off()


# ===========================================================================
# Round-4 Audit Regression Tests (PR #1081)
# ===========================================================================


def test_r4_audio_zone_peer_spellings_and_follower_delegation() -> None:
    """PR #1081 Round-4 #1: symmetric #22 <-> #16 peer spellings and WHO=16 primary delegation guard."""
    # 1. _audio_zone_peer_spellings symmetric mapping (including Area-0 leading zero)
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-22-75#22") == [
        f"{SYNTHETIC_MAC}-16-75#16"
    ]
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-22-05#22") == [
        f"{SYNTHETIC_MAC}-16-05#16",
        f"{SYNTHETIC_MAC}-16-5#16",
    ]
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-16-75#16") == [
        f"{SYNTHETIC_MAC}-22-75#22"
    ]
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-16-5#16") == [
        f"{SYNTHETIC_MAC}-22-05#22"
    ]
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-16-05#16") == [
        f"{SYNTHETIC_MAC}-22-05#22"
    ]
    # Colonless MACs also work
    assert _audio_zone_peer_spellings("000350002201-22-41#22") == ["000350002201-16-41#16"]
    # Tuner sources (101-109), malformed IDs, non-audio WHOs, and extra-hyphen stems return []
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-16-101#16") == []
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-22-00#22") == []
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-bad-22-75#22") == []
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-bad-16-75#16") == []
    assert _audio_zone_peer_spellings("-22-75#22") == []
    assert _audio_zone_peer_spellings("75#22") == []
    assert _audio_zone_peer_spellings(f"{SYNTHETIC_MAC}-1-11") == []

    # 2. _follower_delegation keeps audio on WHO=16 primary when follower is WHO=22-only
    assert _follower_delegation({1, 2, 16}, {1, 2, 22}) == (ROLE_STANDBY, set(), False)
    assert _follower_delegation({1, 2, 16}, {1, 2, 18, 22, 25}) == (
        ROLE_SECONDARY,
        {18, 25},
        False,
    )
    # Dual-stack follower still takes coupled {16, 22}; no-audio primary still delegates {22}
    assert _follower_delegation({1, 2, 16}, {1, 2, 16, 22}) == (
        ROLE_SECONDARY,
        {16, 22},
        True,
    )
    assert _follower_delegation({1, 2, 4, 9, 18, 25}, {1, 2, 4, 9, 15, 18, 22, 25}) == (
        ROLE_SECONDARY,
        {15, 22},
        False,
    )

    # 3. Real model pairings via recommend_follower
    for pri_model in ("MH200", "H4684", "L4686SDK"):
        pri = MagicMock(data={CONF_NAME: pri_model}, options={})
        for fol_model in ("MyHomeServer1", "F461", "3488"):
            fol = MagicMock(data={CONF_NAME: fol_model}, options={})
            _role, delegated = recommend_follower(pri, fol)
            assert 22 not in delegated, f"{pri_model} + {fol_model} must not split WHO 16 / WHO 22"


@pytest.mark.asyncio
async def test_r4_shared_bus_who16_primary_blocks_who22_follower_and_prunes_duplicates(
    hass: HomeAssistant,
) -> None:
    """PR #1081 Round-4 #1: WHO=16 primary + WHO=22-only follower never polls/discovers #22 and prunes stale #22."""
    pri_mac = "00:03:50:aa:16:01"
    sec_mac = "00:03:50:aa:22:02"
    sec2_mac = "00:03:50:aa:16:03"

    # ── Case A: Loaded MH200 primary (WHO=16-only) + MyHomeServer1 secondary with manual [18, 22, 25] ──
    pri_entry = MockConfigEntry(
        domain=DOMAIN,
        title="MH200 Primary",
        data={CONF_MAC: pri_mac, CONF_NAME: "MH200", CONF_HOST: "192.0.2.10", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        unique_id=pri_mac,
        entry_id="r4_mh200_pri",
    )
    pri_entry.add_to_hass(hass)
    pri_gw = MyHOMEGatewayHandler(hass, pri_entry)
    attach_runtime(hass, pri_entry, gateway=pri_gw)
    hass.data.setdefault(DOMAIN, {})[pri_mac] = {CONF_ENTITY: pri_gw}

    sec_entry = MockConfigEntry(
        domain=DOMAIN,
        title="MHS1 Secondary",
        data={CONF_MAC: sec_mac, CONF_NAME: "MyHomeServer1", CONF_HOST: "192.0.2.20", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: pri_mac,
            CONF_DELEGATED_WHOS: [18, 22, 25],  # manual/legacy delegation of WHO 22
            CONF_SOURCE_NAME.format(1): "FM Tuner",
            CONF_SOURCE_TUNER.format(1): True,
        },
        unique_id=sec_mac,
        entry_id="r4_mhs1_sec",
    )
    sec_entry.add_to_hass(hass)
    sec_gw = MyHOMEGatewayHandler(hass, sec_entry)
    attach_runtime(hass, sec_entry, gateway=sec_gw)
    hass.data[DOMAIN][sec_mac] = {CONF_ENTITY: sec_gw}

    # Gating: who22_zones_enabled & startup discovery are suppressed even with 22 in delegated_whos
    assert who22_zones_enabled(sec_gw) is False
    assert sec_gw._should_discover_who22_zones() is False
    assert WHO22_GENERAL_STATUS_REQUEST not in sec_gw._discovery_frames()

    # sweep_bus (force=False) skips WHO=22 general queries on the follower
    sec_gw.send_status_request = AsyncMock(return_value=_done_future())
    sec_gw.send_paced = AsyncMock(return_value=0)
    sec_gw.is_connected = True
    await async_setup_services(hass)
    await hass.services.async_call(
        DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: sec_mac, "force": False}, blocking=True
    )
    swept_frames = [
        str(frame)
        for call in sec_gw.send_paced.call_args_list
        for frame in call.args[0]
    ]
    assert "*#22*5#3#0#0*12##" not in swept_frames
    assert "*#22*5#3#0#0*1##" not in swept_frames

    # Pre-seed registry: Primary owns 75#16 & 5#16; Follower has stale duplicates 75#22 & 05#22,
    # an unowned 88#22, a WHO=16 tuner 101#16, and a non-media_player light entity.
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("media_player", DOMAIN, f"{pri_mac}-16-75#16", config_entry=pri_entry)
    ent_reg.async_get_or_create("media_player", DOMAIN, f"{pri_mac}-16-5#16", config_entry=pri_entry)
    dup_75 = ent_reg.async_get_or_create("media_player", DOMAIN, f"{sec_mac}-22-75#22", config_entry=sec_entry)
    dup_05 = ent_reg.async_get_or_create("media_player", DOMAIN, f"{sec_mac}-22-05#22", config_entry=sec_entry)
    unowned_88 = ent_reg.async_get_or_create("media_player", DOMAIN, f"{sec_mac}-22-88#22", config_entry=sec_entry)
    tuner_101 = ent_reg.async_get_or_create("media_player", DOMAIN, f"{sec_mac}-16-101#16", config_entry=sec_entry)
    light_11 = ent_reg.async_get_or_create("light", DOMAIN, f"{sec_mac}-1-11", config_entry=sec_entry)

    # Also add a myhome.yaml media_player config for zone 75 on the follower
    sec_entry.runtime_data.platforms[Platform.MEDIA_PLAYER] = {"75": {"name": "Living YAML"}}

    added_sec: list[Any] = []
    await async_setup_entry(hass, sec_entry, lambda ents, _u=False: added_sec.extend(ents))  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    await hass.async_block_till_done()

    # Duplicates 75#22 & 05#22 are pruned; tuner, light, and unowned registry entry are preserved;
    # zero MyHOMEMediaPlayer entities are restored/configured!
    assert ent_reg.async_get(dup_75.entity_id) is None
    assert ent_reg.async_get(dup_05.entity_id) is None
    assert ent_reg.async_get(unowned_88.entity_id) is not None
    assert ent_reg.async_get(tuner_101.entity_id) is not None
    assert ent_reg.async_get(light_11.entity_id) is not None
    assert [e for e in added_sec if isinstance(e, MyHOMEMediaPlayer)] == []
    assert [type(e) for e in added_sec] == [MyHOMESoundSource]

    # Incoming WHO=22 room reports create zero duplicate #22 entities
    async_dispatcher_send(hass, f"myhome_message_{sec_mac}", OWNMessage.parse("*#22*3#7#5*12*1*4##"))
    async_dispatcher_send(hass, f"myhome_message_{sec_mac}", OWNMessage.parse("*#22*3#4#1*12*1*4##"))
    await hass.async_block_till_done()
    assert [e for e in added_sec if isinstance(e, MyHOMEMediaPlayer)] == []

    # Remove unowned_88 and tuner_101 (tuner on follower is an intentional #16 entity tested above)
    # and verify sync_multiple_audio_gateways sees only 1 audio gateway (zero duplicate #22 zones).
    ent_reg.async_remove(unowned_88.entity_id)
    ent_reg.async_remove(tuner_101.entity_id)
    with patch(
        "custom_components.myhome.media_player_pool.async_sync_multiple_audio_gateways_issue"
    ) as mock_issue:
        sync_multiple_audio_gateways(hass)
        mock_issue.assert_called_once()
        assert mock_issue.call_args.args[1] == ["MH200 Primary"]

    for unsub in sec_entry._on_unload:
        unsub()

    # ── Case B: Unloaded primary fallback (follower loads before primary) & delegated-16 sibling ──
    pri_entry.runtime_data = None  # simulate primary not yet loaded
    assert who22_zones_enabled(sec_gw) is False

    # F455 primary (no WHO=16) unloaded -> WHO=22 follower enabled unless another secondary owns WHO=16
    f455_mac = "00:03:50:aa:f4:55"
    f461_mac = "00:03:50:aa:f4:61"
    f455_entry = MockConfigEntry(
        domain=DOMAIN,
        title="F455 Primary",
        data={CONF_MAC: f455_mac, CONF_NAME: "F455", CONF_HOST: "192.0.2.30", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        unique_id=f455_mac,
        entry_id="r4_f455_pri",
    )
    f455_entry.add_to_hass(hass)
    f461_entry = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Secondary",
        data={CONF_MAC: f461_mac, CONF_NAME: "F461", CONF_HOST: "192.0.2.31", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: f455_mac,
            CONF_DELEGATED_WHOS: [15, 22],
        },
        unique_id=f461_mac,
        entry_id="r4_f461_sec",
    )
    f461_entry.add_to_hass(hass)
    f461_gw = MyHOMEGatewayHandler(hass, f461_entry)
    # Unloaded F455 primary has no WHO=16 -> F461 WHO=22 zones enabled!
    assert who22_zones_enabled(f461_gw) is True

    # Add a third secondary owning WHO=16 on the same F455 bus -> blocks F461 both unloaded & loaded
    mh200_sec_entry = MockConfigEntry(
        domain=DOMAIN,
        title="MH200 Audio Sec",
        data={CONF_MAC: sec2_mac, CONF_NAME: "MH200", CONF_HOST: "192.0.2.32", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: f455_mac,
            CONF_DELEGATED_WHOS: [16],
        },
        unique_id=sec2_mac,
        entry_id="r4_mh200_sec2",
    )
    mh200_sec_entry.add_to_hass(hass)
    # Unloaded F455 path: delegated_away_whos(hass, f455_mac) contains 16
    assert who22_zones_enabled(f461_gw) is False

    # Loaded F455 path: primary_gw.delegated_away_whos contains 16
    f455_gw = MyHOMEGatewayHandler(hass, f455_entry)
    attach_runtime(hass, f455_entry, gateway=f455_gw)
    assert who22_zones_enabled(f461_gw) is False

    # Defensive branches of _follower_bus_has_who16_owner
    assert _follower_bus_has_who16_owner(SimpleNamespace(is_follower=False)) is False
    assert _follower_bus_has_who16_owner(
        SimpleNamespace(
            is_follower=True,
            _get_primary_gateway=lambda: SimpleNamespace(delegated_away_whos=set()),
        )
    ) is False
    assert _follower_bus_has_who16_owner(
        SimpleNamespace(
            is_follower=True,
            hass=hass,
            primary_gateway_mac="00:03:50:ff:ff:ff",  # non-existent primary entry
        )
    ) is False

    # ── Case C: Symmetric WHO=16 secondary deduplicates against previously-solo WHO=22 primary ──
    solo22_mac = "00:03:50:cc:22:01"
    f454_sec_mac = "00:03:50:cc:16:02"
    solo22_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Solo MHS1 Primary",
        data={CONF_MAC: solo22_mac, CONF_NAME: "MyHomeServer1"},
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        unique_id=solo22_mac,
        entry_id="r4_solo22_pri",
    )
    solo22_entry.add_to_hass(hass)
    f454_sec_entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Secondary",
        data={CONF_MAC: f454_sec_mac, CONF_NAME: "F454", CONF_HOST: "192.0.2.40", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: solo22_mac,
            CONF_DELEGATED_WHOS: [16, 22],
        },
        unique_id=f454_sec_mac,
        entry_id="r4_f454_sec",
    )
    f454_sec_entry.add_to_hass(hass)
    f454_sec_gw = MyHOMEGatewayHandler(hass, f454_sec_entry)
    attach_runtime(hass, f454_sec_entry, gateway=f454_sec_gw)
    hass.data[DOMAIN][f454_sec_mac] = {CONF_ENTITY: f454_sec_gw}

    # Primary already owns 75#22 in the registry; F454 secondary has stale 75#16
    ent_reg.async_get_or_create("media_player", DOMAIN, f"{solo22_mac}-22-75#22", config_entry=solo22_entry)
    stale_16 = ent_reg.async_get_or_create(
        "media_player", DOMAIN, f"{f454_sec_mac}-16-75#16", config_entry=f454_sec_entry
    )
    added_f454: list[Any] = []
    await async_setup_entry(hass, f454_sec_entry, lambda ents, _u=False: added_f454.extend(ents))  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    await hass.async_block_till_done()
    assert ent_reg.async_get(stale_16.entity_id) is None
    assert added_f454 == []

    # Bus *16*0*75## on F454 secondary also skips creating a duplicate 75#16
    async_dispatcher_send(hass, f"myhome_message_{f454_sec_mac}", OWNMessage.parse("*16*0*75##"))
    await hass.async_block_till_done()
    assert added_f454 == []

    for unsub in f454_sec_entry._on_unload:
        unsub()

    # ── Case D: Dual-stack F454 primary + Standby MyHomeServer1 follower with stale #22 & YAML ──
    f454_pri_mac = "00:03:50:dd:16:01"
    mhs1_sb_mac = "00:03:50:dd:22:02"
    f454_pri_entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Primary",
        data={CONF_MAC: f454_pri_mac, CONF_NAME: "F454", CONF_HOST: "192.0.2.50", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        unique_id=f454_pri_mac,
        entry_id="r4_f454_pri_d",
    )
    f454_pri_entry.add_to_hass(hass)
    f454_pri_gw = MyHOMEGatewayHandler(hass, f454_pri_entry)
    attach_runtime(hass, f454_pri_entry, gateway=f454_pri_gw)
    hass.data[DOMAIN][f454_pri_mac] = {CONF_ENTITY: f454_pri_gw}

    mhs1_sb_entry = MockConfigEntry(
        domain=DOMAIN,
        title="MHS1 Standby",
        data={CONF_MAC: mhs1_sb_mac, CONF_NAME: "MyHomeServer1", CONF_HOST: "192.0.2.51", CONF_PORT: 20000, CONF_PASSWORD: "12345"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: f454_pri_mac,
        },
        unique_id=mhs1_sb_mac,
        entry_id="r4_mhs1_sb_d",
    )
    mhs1_sb_entry.add_to_hass(hass)
    mhs1_sb_gw = MyHOMEGatewayHandler(hass, mhs1_sb_entry)
    attach_runtime(hass, mhs1_sb_entry, gateway=mhs1_sb_gw)
    hass.data[DOMAIN][mhs1_sb_mac] = {CONF_ENTITY: mhs1_sb_gw}

    assert who22_zones_enabled(mhs1_sb_gw) is False
    ent_reg.async_get_or_create("media_player", DOMAIN, f"{f454_pri_mac}-16-75#16", config_entry=f454_pri_entry)
    sb_dup_75 = ent_reg.async_get_or_create(
        "media_player", DOMAIN, f"{mhs1_sb_mac}-22-75#22", config_entry=mhs1_sb_entry
    )
    mhs1_sb_entry.runtime_data.platforms[Platform.MEDIA_PLAYER] = {"75": {"name": "Living Standby YAML"}}
    added_sb: list[Any] = []
    await async_setup_entry(hass, mhs1_sb_entry, lambda ents, _u=False: added_sb.extend(ents))  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    await hass.async_block_till_done()
    assert ent_reg.async_get(sb_dup_75.entity_id) is None
    assert added_sb == []

    for unsub in mhs1_sb_entry._on_unload:
        unsub()


@pytest.mark.asyncio
async def test_r4_what35_propagates_to_co_environment_siblings_without_double_delivery(
    hass: HomeAssistant,
) -> None:
    """PR #1081 Round-4 #2: WHAT 35 updates co-env siblings & drops streaming decoders without double-delivering."""
    # ── 1. Unit check of who22_routing_listener for target_who="22" vs "16" ──
    gw = _make_gateway(model="MyHomeServer1")
    runtime = MyHOMERuntimeData(gateway=gw)
    z75 = _make_who22_zone(
        hass, gw, where="75", output_area=1, entity_id="media_player.living_75", runtime=runtime
    )
    z76 = _make_who22_zone(
        hass, gw, where="76", output_area=1, entity_id="media_player.kitchen_76", runtime=runtime
    )
    z41 = _make_who22_zone(
        hass, gw, where="41", output_area=4, entity_id="media_player.bed_41", runtime=runtime
    )
    # Give z76 a symbolic device_id alias to exercise the player._where == addressed_zone branch
    z76_alias = MagicMock(_device_id="kitchen_alias", _where="76")
    z76_alias._matrix_environment.return_value = "1"
    players_map = {**runtime.media_players, "media_player.kitchen_alias": z76_alias}

    router = MagicMock()
    listener_22 = who22_routing_listener(
        router,
        ["75#22", "75", "76#22", "76", "22-76", "kitchen_alias", "41#22"],
        target_who="22",
        media_players=players_map,
    )
    msg_what35 = OWNMessage.parse("*22*35#4#1#1*3#7#6##")
    listener_22(msg_what35)
    # Only co-environment sibling 75 (and its clean key) is published; addressed speaker 76 & env-4 41 excluded!
    router.publish.assert_called_once_with("22", ["75#22", "75"], msg_what35)

    # When no co-environment sibling exists (only addressed speaker in env 1), publish is not called
    router.reset_mock()
    listener_solo = who22_routing_listener(
        router, ["76#22", "41#22"], target_who="22", media_players=runtime.media_players
    )
    listener_solo(msg_what35)
    router.publish.assert_not_called()

    # On dual-stack target_who="16", PlatformDiscovery(who="16") does NOT receive WHO=22 frames,
    # so ALL env-1 zones (including 12#16) receive the forwarded WHAT 35!
    router.reset_mock()
    listener_16 = who22_routing_listener(router, ["11#16", "12#16", "21#16"], target_who="16")
    msg_what35_env1 = OWNMessage.parse("*22*35#4#1#1*3#1#2##")
    listener_16(msg_what35_env1)
    router.publish.assert_called_once_with("16", ["11#16", "12#16"], msg_what35_env1)

    # Forwarded WHAT 35 addressed to 3#7#6 must NOT mutate an unlearned sibling's _who22_output_area
    z11_unlearned = _make_who22_zone(
        hass, gw, where="11", output_area=None, entity_id="media_player.hall_11", runtime=runtime
    )
    z11_unlearned._attr_state = MediaPlayerState.ON
    z11_unlearned.handle_event(msg_what35)
    assert z11_unlearned._who22_output_area is None
    assert z11_unlearned._attr_source == "Source 1"
    assert z11_unlearned._confirmed_hw_source == 1

    # ── 2. End-to-end async_setup_entry: WHAT 35 updates sibling, releases decoder, delivers once to addressed zone ──
    gw_e2e = _make_gateway(model="MyHomeServer1", mac=SYNTHETIC_MAC_2)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: SYNTHETIC_MAC_2},
        options={
            CONF_DECODER_ENTITY.format(1): "media_player.cast_2",
            CONF_DECODER_SOURCE.format(1): 2,
            CONF_SOURCE_NAME.format(1): "FM Radio",
            CONF_SOURCE_NAME.format(2): "Streamer",
        },
        entry_id="r4_what35_e2e",
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[SYNTHETIC_MAC_2] = {CONF_ENTITY: gw_e2e}
    rt = attach_runtime(hass, entry, gateway=gw_e2e)

    hass.states.async_set(
        "media_player.cast_2",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )
    stop_calls: list[Any] = []
    hass.services.async_register("media_player", "media_stop", AsyncMock(side_effect=stop_calls.append))

    added_e2e: list[MyHOMEMediaPlayer] = []

    def _add_e2e(ents: list[Any], _update: bool = False) -> None:
        for ent in ents:
            if isinstance(ent, MyHOMEMediaPlayer):
                ent.hass = hass
                ent.entity_id = f"media_player.zone_{ent._where}"
                ent.async_write_ha_state = MagicMock()
                attach_platform(ent, entry)
                rt.media_players[ent.entity_id] = ent
                added_e2e.append(ent)

    await async_setup_entry(hass, entry, _add_e2e)  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player entity setup callback
    await hass.async_block_till_done()
    pool = rt.decoder_pool
    assert pool is not None

    # Discover both F441 co-environment rooms on output_area=1
    async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC_2}", OWNMessage.parse("*22*1#4#1*3#7#5##"))
    async_dispatcher_send(hass, f"myhome_message_{SYNTHETIC_MAC_2}", OWNMessage.parse("*22*1#4#1*3#7#6##"))
    await hass.async_block_till_done()

    living_e2e = rt.media_players["media_player.zone_75"]
    kitchen_e2e = rt.media_players["media_player.zone_76"]
    assert living_e2e._matrix_environment() == "1"
    assert kitchen_e2e._matrix_environment() == "1"

    # Living Room claims cast_2 (Source 2) while both rooms are ON Source 2
    living_e2e._attr_state = MediaPlayerState.ON
    living_e2e._attr_source = "Streamer"
    living_e2e._confirmed_hw_source = 2
    living_e2e._status_seen = True
    kitchen_e2e._attr_state = MediaPlayerState.ON
    kitchen_e2e._attr_source = "Streamer"
    kitchen_e2e._confirmed_hw_source = 2
    kitchen_e2e._status_seen = True
    claimed = await pool.claim(living_e2e.entity_id)
    assert claimed == ("media_player.cast_2", 2)
    living_e2e._active_decoder = "media_player.cast_2"
    hass.states.async_set(
        "media_player.cast_2",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP},
    )

    # Spy on kitchen_e2e.handle_event to prove WHAT 35 is delivered EXACTLY ONCE to addressed speaker 76
    kitchen_calls = 0
    orig_kitchen_handle = kitchen_e2e.handle_event

    def _counted_kitchen_handle(msg: Any) -> None:
        nonlocal kitchen_calls
        kitchen_calls += 1
        orig_kitchen_handle(msg)

    # Re-bind handler spy via direct patch on the router's subscribed handler list
    for pair, handlers in rt.router._handlers.items():
        if pair == ("22", "76#22"):
            for idx, fn in enumerate(handlers):
                if fn == orig_kitchen_handle:
                    handlers[idx] = _counted_kitchen_handle

    # Bus sends ONLY zone-addressed WHAT 35 to Kitchen 3#7#6 switching output area 1 -> Source 1 (FM Radio)
    async_dispatcher_send(
        hass, f"myhome_message_{SYNTHETIC_MAC_2}", OWNMessage.parse("*22*35#4#1#1*3#7#6##")
    )
    await hass.async_block_till_done()

    assert kitchen_calls == 1
    assert kitchen_e2e._attr_source == "FM Radio"
    assert kitchen_e2e._confirmed_hw_source == 1
    # Co-environment sibling Living Room 75 ALSO received the routing update AND released its streaming decoder!
    assert living_e2e._attr_source == "FM Radio"
    assert living_e2e._confirmed_hw_source == 1
    assert living_e2e._active_decoder is None
    assert pool.owned_decoder(living_e2e.entity_id) is None
    assert len(stop_calls) == 1

    for z in (z75, z76, z41, z11_unlearned, living_e2e, kitchen_e2e):
        z._cancel_auto_off()
        z._cancel_pending_off()
    for unsub in entry._on_unload:
        unsub()


def test_r4_oracle_who22_zones_provenance_sha256() -> None:
    """PR #1081 Round-4 #4: synthetic trace & README record verified MyHomeServer1 028206 bt_multi SHA-256."""
    expected_sha = "64234f6fbd2be0c18c7567d9dff17fbb0a9c515f9e9241d1cf8129d6a2d25f92"
    trace_data = json.loads(ORACLE_WHO22_ZONES_FILE.read_text(encoding="utf-8"))
    assert expected_sha in trace_data["capture"]["provenance"]
    readme_text = (ORACLE_WHO22_ZONES_FILE.parent / "README.md").read_text(encoding="utf-8")
    assert expected_sha[:8] in readme_text


