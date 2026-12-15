"""Regression tests for GitHub Issue #1089: MH201 / F455 SSDP discovery & automatic IP update.

Covers:
1. ``manifest.json`` SSDP matchers using Home Assistant's ``PRIMARY_MATCH_KEYS`` pattern
   (``manufacturer`` + ``modelName``, omitting ``st``/``nt``) so ``M-SEARCH`` replies
   echoing ``ST: ssdp:all`` and ``NOTIFY`` bursts in any arrival order all match without
   over-matching unrelated manufacturers or unmapped models.
2. Live ``async_upnp_client`` ``SsdpDeviceTracker`` + HA ``IntegrationMatchers`` simulation
   when ``async_upnp_client`` is installed.
3. Exact #1089 MH201 entry update: ``source="user"``, ``ssdp_location`` set, ``UDN=None``,
   host ``.19 -> .29`` updates ``CONF_HOST`` + ``CONF_SSDP_LOCATION``, backfills ``CONF_UDN``,
   preserves ``CONF_FIRMWARE`` (no #947 reload loop), and reloads once.
4. Cold-start ``ConfigEntryState.SETUP_RETRY`` concurrent multi-packet SSDP burst coalescing
   via real ``FlowDispatcher`` / ``ConfigEntries`` reload paths, including recovery after a
   failed reload and listener cleanup on entry removal.
5. Defensive ``_host`` extraction fallback to ``urlsplit(ssdp_location).hostname`` without
   raising ``KeyError`` or ``ValueError``.
6. Preservation of ``waits_for_password``, ``SOURCE_IGNORE``, and manual ``Custom (IP Gateway)``
   invariants across both ``LOADED`` and ``SETUP_RETRY`` states.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import discovery_flow
from homeassistant.helpers.discovery_flow import DiscoveryKey, FlowDispatcher
from homeassistant.helpers.service_info.ssdp import (
    ATTR_NT,
    ATTR_ST,
    ATTR_UPNP_DEVICE_TYPE,
    ATTR_UPNP_MANUFACTURER,
    ATTR_UPNP_MANUFACTURER_URL,
    SsdpServiceInfo,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.myhome.config_flow_discovery import (
    _DATA_SSDP_HOST_GUARDS,
    _DATA_SSDP_RETRY_RELOADS,
    _async_probe_ssdp_old_host_alive,
    _async_probe_ssdp_openwebnet_greeting,
    _async_probe_ssdp_tcp,
    _clear_pending_ssdp_retry_reload,
    _clear_ssdp_host_guard,
    _is_valid_ssdp_lan_ip,
    _normalize_ip_literal,
    _ssdp_location_matches_host,
    _ssdp_model_compatible,
    _ssdp_udn_matches,
)
from custom_components.myhome.const import CONF_FIRMWARE, CONF_SSDP_LOCATION, CONF_UDN, DOMAIN
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.identity import IDENTIFICATION_MANUAL

_REAL_PROBE_SSDP_TCP = _async_probe_ssdp_tcp


@pytest.fixture(autouse=True)
def _mock_ssdp_openwebnet_probe():
    """Simulate OLD_HOST unreachable and NEW_HOST/THIRD_HOST answering OpenWebNet ``*#*1##``."""
    with patch(
        "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
        new_callable=AsyncMock,
        side_effect=lambda host, _port: "dead" if host == OLD_HOST else "ack",
    ) as probe:
        yield probe

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "myhome" / "manifest.json"
HA_PRIMARY_MATCH_KEYS = (
    ATTR_UPNP_MANUFACTURER,
    ATTR_ST,
    ATTR_UPNP_DEVICE_TYPE,
    ATTR_NT,
    ATTR_UPNP_MANUFACTURER_URL,
)

MH201_MAC = "00:03:50:11:22:33"
MH201_UDN = "uuid:11111111-2222-3333-4444-000350112233"
OLD_HOST = "192.168.1.19"
NEW_HOST = "192.168.1.29"
THIRD_HOST = "192.168.1.35"


def _load_ssdp_matchers() -> list[dict[str, str]]:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    matchers: list[dict[str, str]] = manifest["ssdp"]
    return matchers


def _ha_match_domains(
    integration_matchers: dict[str, list[dict[str, str]]],
    info_with_desc: dict[str, str],
) -> set[str]:
    """Mirror ``homeassistant.components.ssdp.scanner.IntegrationMatchers`` lookup."""
    match_by_key: dict[str, dict[str, list[tuple[str, dict[str, str]]]]] = {}
    for key in HA_PRIMARY_MATCH_KEYS:
        by_val = match_by_key[key] = {}
        for domain, matchers in integration_matchers.items():
            for matcher in matchers:
                if match_value := matcher.get(key):
                    by_val.setdefault(match_value, []).append((domain, matcher))

    lowered = {k.lower(): v for k, v in info_with_desc.items()}
    matched: set[str] = set()
    for key, by_val in match_by_key.items():
        match_value = lowered.get(key.lower())
        if not match_value:
            continue
        for domain, matcher in by_val.get(match_value, ()):
            if all(lowered.get(mk.lower()) == mv for mk, mv in matcher.items()):
                matched.add(domain)
    return matched


def _mh201_service_info(
    host: str = NEW_HOST,
    *,
    ssdp_st: str = "ssdp:all",
    ssdp_nt: str | None = None,
    ssdp_usn: str = f"{MH201_UDN}::upnp:rootdevice",
    ssdp_location: str | None = None,
    include_host_header: bool = True,
    mac: str = MH201_MAC,
    udn: str | None = MH201_UDN,
    model_number: str = "1.0",
) -> SsdpServiceInfo:
    """Build a realistic HA ``SsdpServiceInfo`` for a BTicino MH201."""
    location = ssdp_location if ssdp_location is not None else f"http://{host}/scenMod.xml"
    headers: dict[str, str] = {"location": location, "usn": ssdp_usn}
    if include_host_header:
        headers["_host"] = host
    if ssdp_nt is not None:
        headers["nt"] = ssdp_nt
        headers["nts"] = "ssdp:alive"
    else:
        headers["st"] = ssdp_st
    upnp: dict[str, Any] = {
        "manufacturer": "BTicino S.p.A.",
        "modelName": "MH201",
        "modelNumber": model_number,
        "serialNumber": mac,
        "friendlyName": "MH201",
    }
    if udn is not None:
        upnp["UDN"] = udn
    return SsdpServiceInfo(
        ssdp_usn=ssdp_usn,
        ssdp_st=ssdp_st,
        ssdp_nt=ssdp_nt,
        ssdp_udn=udn,
        ssdp_location=location,
        ssdp_headers=headers,
        upnp=upnp,
    )


def _mh201_burst(host: str = NEW_HOST, *, mac: str = MH201_MAC) -> list[SsdpServiceInfo]:
    """Four distinct SSDP packets from one MH201 burst (rootdevice, uuid, device, service)."""
    targets = (
        ("upnp:rootdevice", f"{MH201_UDN}::upnp:rootdevice"),
        (MH201_UDN, MH201_UDN),
        ("urn:schemas-upnp-org:device:Basic:1", f"{MH201_UDN}::urn:schemas-upnp-org:device:Basic:1"),
        (
            "urn:schemas-bticino-it:service:Reachability:1",
            f"{MH201_UDN}::urn:schemas-bticino-it:service:Reachability:1",
        ),
    )
    return [
        _mh201_service_info(host, ssdp_st=nt, ssdp_nt=nt, ssdp_usn=usn, mac=mac)
        for nt, usn in targets
    ]


def _make_mh201_entry(
    hass: HomeAssistant,
    *,
    host: str = OLD_HOST,
    source: str = config_entries.SOURCE_USER,
    state: ConfigEntryState = ConfigEntryState.LOADED,
    ssdp_location: str | None = f"http://{OLD_HOST}/scenMod.xml",
    udn: str | None = None,
    firmware: str | None = "3.5.10",
    extra_data: dict[str, Any] | None = None,
) -> MockConfigEntry:
    data: dict[str, Any] = {
        CONF_HOST: host,
        CONF_PORT: 20000,
        CONF_MAC: MH201_MAC,
        CONF_NAME: "MH201",
        CONF_SSDP_LOCATION: ssdp_location,
        CONF_FRIENDLY_NAME: "MH201",
        CONF_UDN: udn,
        CONF_FIRMWARE: firmware,
        **(extra_data or {}),
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        source=source,
        title="MH201 Gateway",
        data=data,
        unique_id=MH201_MAC,
    )
    entry.add_to_hass(hass)
    if state is not ConfigEntryState.NOT_LOADED:
        entry.mock_state(hass, state)
    return entry


# ---------------------------------------------------------------------------
# 1. manifest.json SSDP matcher schema & HA IntegrationMatchers semantics
# ---------------------------------------------------------------------------


def test_manifest_ssdp_matchers_are_primary_key_compliant_and_deduplicated() -> None:
    """Every SSDP rule uses manufacturer + modelName (no st/nt), satisfies hassfest PRIMARY_MATCH_KEYS, and has no duplicates."""
    matchers = _load_ssdp_matchers()
    assert len(matchers) >= 20

    seen: set[tuple[tuple[str, str], ...]] = set()
    for matcher in matchers:
        assert matcher, "SSDP matcher must not be empty"
        assert any(k in matcher for k in HA_PRIMARY_MATCH_KEYS), (
            f"Matcher missing HA PRIMARY_MATCH_KEYS: {matcher}"
        )
        assert "manufacturer" in matcher and "modelName" in matcher, matcher
        assert "st" not in matcher and "nt" not in matcher, matcher
        key = tuple(sorted(matcher.items()))
        assert key not in seen, f"Duplicate SSDP matcher in manifest.json: {matcher}"
        seen.add(key)

    pairs = {(m["manufacturer"], m["modelName"]) for m in matchers}
    assert ("BTicino S.p.A.", "MH201") in pairs
    assert ("BTicino S.p.A.", "F455") in pairs
    assert ("Legrand S.p.A.", "F455") in pairs
    # Unmapped models without an OWNd profile must not be added.
    assert ("BTicino S.p.A.", "LG-003566") not in pairs
    assert ("Legrand S.p.A.", "LG-003566") not in pairs


@pytest.mark.parametrize(
    ("manufacturer", "model_name"),
    [
        ("BTicino S.p.A.", "MH201"),
        ("BTicino S.p.A.", "F455"),
        ("Legrand S.p.A.", "F455"),
        ("BTicino S.p.A.", "F454"),
        ("BTicino S.p.A.", "MH202"),
        ("BTicino S.p.A.", "MH200N"),
        ("BTicino S.p.A.", "MyHomeServer1"),
    ],
)
def test_ha_integration_matchers_match_msearch_and_any_notify_burst_order(
    manufacturer: str, model_name: str
) -> None:
    """Both M-SEARCH (ST: ssdp:all / upnp:rootdevice) and NOTIFY bursts in any NT order match."""
    table = {DOMAIN: _load_ssdp_matchers()}
    desc = {"manufacturer": manufacturer, "modelName": model_name}

    packets = [
        {"st": "ssdp:all", **desc},
        {"st": "upnp:rootdevice", **desc},
        {"nt": "upnp:rootdevice", "nts": "ssdp:alive", **desc},
        {"nt": MH201_UDN, "nts": "ssdp:alive", **desc},
        {"nt": "urn:schemas-upnp-org:device:RoomC:1.0", "nts": "ssdp:alive", **desc},
        {"nt": "urn:schemas-bticino-it:service:Reachability:1", "nts": "ssdp:alive", **desc},
    ]
    for packet in packets:
        assert _ha_match_domains(table, packet) == {DOMAIN}, f"Failed to match {packet}"


@pytest.mark.parametrize(
    "packet",
    [
        {"st": "upnp:rootdevice", "manufacturer": "Philips", "modelName": "Hue bridge"},
        {"nt": "upnp:rootdevice", "manufacturer": "Sonos, Inc.", "modelName": "Sonos One"},
        {"st": "ssdp:all", "manufacturer": "BTicino S.p.A.", "modelName": "LG-003566"},
        {"st": "ssdp:all", "manufacturer": "BTicino S.p.A.", "modelName": "UnknownModel"},
        {"nt": "upnp:rootdevice", "manufacturer": "Legrand S.p.A.", "modelName": "MH201"},
        {"st": "ssdp:all", "manufacturer": "Legrand S.p.A.", "modelName": "MH200N"},
        {"st": "upnp:rootdevice", "manufacturer": "BTicino S.p.A."},
        {"st": "upnp:rootdevice", "modelName": "MH201"},
    ],
)
def test_unrelated_or_unmapped_devices_are_not_matched(packet: dict[str, str]) -> None:
    """Omitting st/nt never over-matches unrelated manufacturers or unmapped models."""
    table = {DOMAIN: _load_ssdp_matchers()}
    assert _ha_match_domains(table, packet) == set()


@pytest.mark.parametrize(
    ("manufacturer", "model_name", "xml_path"),
    [
        ("BTicino S.p.A.", "MH201", "/scenMod.xml"),
        ("BTicino S.p.A.", "F455", "/En_Data_Lg.xml"),
        ("Legrand S.p.A.", "F455", "/En_Data_Lg.xml"),
    ],
)
def test_real_async_upnp_client_tracker_live_dhcp_ip_change_and_steady_state(
    manufacturer: str, model_name: str, xml_path: str
) -> None:
    """Drive real async_upnp_client.SsdpDeviceTracker + HA IntegrationMatchers when installed."""
    pytest.importorskip("async_upnp_client")

    from async_upnp_client.const import SsdpSource
    from async_upnp_client.ssdp_listener import SsdpDeviceTracker
    from async_upnp_client.utils import CaseInsensitiveDict
    from homeassistant.components.ssdp.scanner import IntegrationMatchers

    matchers = IntegrationMatchers()
    matchers.async_setup({DOMAIN: _load_ssdp_matchers()})
    tracker = SsdpDeviceTracker()
    desc = {"manufacturer": manufacturer, "modelName": model_name}
    udn = f"uuid:test-{manufacturer.split()[0].lower()}-{model_name.lower()}"

    def _adv(ip: str, nt: str) -> CaseInsensitiveDict:
        return CaseInsensitiveDict(
            {
                "location": f"http://{ip}{xml_path}",
                "nt": nt,
                "nts": "ssdp:alive",
                "usn": udn if nt == udn else f"{udn}::{nt}",
                "cache-control": "max-age=500",
                "_udn": udn,
                "_host": ip,
                "_timestamp": datetime.now(UTC),
            }
        )

    def _search(ip: str, st: str = "ssdp:all") -> CaseInsensitiveDict:
        return CaseInsensitiveDict(
            {
                "location": f"http://{ip}{xml_path}",
                "st": st,
                "usn": f"{udn}::{st}",
                "cache-control": "max-age=500",
                "_udn": udn,
                "_host": ip,
                "_timestamp": datetime.now(UTC),
            }
        )

    # Initial cold-start advertisements on OLD_HOST register the device.
    for nt in ("upnp:rootdevice", udn, "urn:schemas-upnp-org:device:Basic:1"):
        propagate, dev, dst = tracker.see_advertisement(_adv(OLD_HOST, nt))
        assert propagate is True
        assert dev is not None
        assert dst == nt

    # Steady-state NOTIFY burst on OLD_HOST: propagate is False -> 0 flows.
    for nt in ("upnp:rootdevice", udn, "urn:schemas-upnp-org:device:Basic:1"):
        propagate, dev, dst = tracker.see_advertisement(_adv(OLD_HOST, nt))
        assert propagate is False
        assert dev is not None
        assert dst == nt

    # Live DHCP IP change OLD_HOST -> NEW_HOST with UUID arriving first and
    # upnp:rootdevice dropped on UDP multicast: must still match myhome!
    matched_flows = 0
    for nt in (udn, "urn:schemas-upnp-org:device:Basic:1"):
        propagate, dev, dst = tracker.see_advertisement(_adv(NEW_HOST, nt))
        if propagate and dev is not None and dst is not None:
            combined = dev.combined_headers(dst)
            assert combined is not None
            domains = matchers.async_matching_domains(
                CaseInsensitiveDict(combined.as_dict(), **desc)
            )
            assert domains == {DOMAIN}
            matched_flows += 1
    assert matched_flows == 1

    # M-SEARCH reply echoing ST: ssdp:all (CMX/Delta4 bare-metal behavior) matches myhome
    # via real IntegrationMatchers on discovery and returns SEARCH_ALIVE on steady-state repeat.
    search_tracker = SsdpDeviceTracker()
    propagate, dev, dst, source = search_tracker.see_search(_search(NEW_HOST, st="ssdp:all"))
    assert propagate is True
    assert dev is not None
    assert dst == "ssdp:all"
    assert source is SsdpSource.SEARCH_CHANGED
    combined_search = dev.combined_headers(dst)
    assert combined_search is not None
    assert matchers.async_matching_domains(
        CaseInsensitiveDict(combined_search.as_dict(), **desc)
    ) == {DOMAIN}

    propagate2, dev2, dst2, source2 = search_tracker.see_search(_search(NEW_HOST, st="ssdp:all"))
    assert propagate2 is True
    assert dev2 is not None
    assert dst2 == "ssdp:all"
    assert source2 is SsdpSource.SEARCH_ALIVE


# ---------------------------------------------------------------------------
# 2. Exact #1089 MH201 live IP update + CONF_SSDP_LOCATION sync + #947 guard
# ---------------------------------------------------------------------------


async def test_issue_1089_mh201_user_entry_updates_host_location_udn_and_preserves_firmware(
    hass: HomeAssistant,
) -> None:
    """Exact #1089 scenario: source='user', ssdp_location set, UDN=None, host .19 -> .29."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        source=config_entries.SOURCE_USER,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=None,
        firmware="3.5.10",
    )
    key = DiscoveryKey(domain="ssdp", key=MH201_UDN, version=1)

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
            data=_mh201_service_info(NEW_HOST, ssdp_st="ssdp:all"),
        )
        await hass.async_block_till_done()

        assert result["type"] == FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == NEW_HOST
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{NEW_HOST}/scenMod.xml"
        assert entry.data[CONF_UDN] == MH201_UDN
        assert entry.data[CONF_FIRMWARE] == "3.5.10"
        schedule_reload.assert_called_once_with(entry.entry_id)

        # Follow-up announcement on the same IP (even with an alternate location URL)
        # must NOT touch CONF_SSDP_LOCATION or reload again (#947 invariant).
        result2 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
            data=_mh201_service_info(
                NEW_HOST,
                ssdp_st="upnp:rootdevice",
                ssdp_nt="upnp:rootdevice",
                ssdp_location=f"http://{NEW_HOST}:80/alt.xml",
            ),
        )
        await hass.async_block_till_done()

        assert result2["type"] == FlowResultType.ABORT
        assert result2["reason"] == "already_configured"
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{NEW_HOST}/scenMod.xml"
        assert entry.data[CONF_FIRMWARE] == "3.5.10"
        schedule_reload.assert_called_once_with(entry.entry_id)


# ---------------------------------------------------------------------------
# 3. Cold-start SETUP_RETRY reload coalescing + real FlowDispatcher + recovery
# ---------------------------------------------------------------------------


async def test_setup_retry_concurrent_ssdp_burst_via_flow_dispatcher_reloads_once_and_allows_next_ip(
    hass: HomeAssistant, _mock_ssdp_openwebnet_probe: AsyncMock
) -> None:
    """Real FlowDispatcher flush against SETUP_RETRY coalesces 4 packets to 1 real reload, then allows later IP change."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        source=config_entries.SOURCE_USER,
        state=ConfigEntryState.NOT_LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=None,
        firmware="3.5.10",
    )

    setup_hosts: list[str] = []
    new_host_setup_started = asyncio.Event()
    release_new_host_setup = asyncio.Event()

    async def _fake_setup_entry(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        host = str(cfg.data[CONF_HOST])
        setup_hosts.append(host)
        if host == OLD_HOST:
            raise ConfigEntryNotReady(f"Old IP {host} unreachable")
        if host == NEW_HOST:
            # Yield on a gate so HA's eager_start=True does not finish Packet 1
            # synchronously before Packets 2-4 run concurrently in FlowDispatcher.
            new_host_setup_started.set()
            await release_new_host_setup.wait()
        return True

    async def _fake_unload_entry(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        return True

    with (
        patch("custom_components.myhome.async_setup", return_value=True),
        patch("custom_components.myhome.async_setup_entry", side_effect=_fake_setup_entry),
        patch("custom_components.myhome.async_unload_entry", side_effect=_fake_unload_entry),
    ):
        # 1. Startup fails on stale OLD_HOST -> entry enters real ConfigEntryState.SETUP_RETRY.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert setup_hosts == [OLD_HOST]

        # 2. Queue a 4-packet SSDP burst in HA's real FlowDispatcher while starting,
        # then flush all 4 concurrently on EVENT_HOMEASSISTANT_STARTED.
        key = DiscoveryKey(domain="ssdp", key=MH201_UDN, version=1)
        prev_state = hass.state
        hass.set_state(CoreState.starting)
        dispatcher = FlowDispatcher(hass)
        hass.data[discovery_flow.DISCOVERY_FLOW_DISPATCHER] = dispatcher
        dispatcher.async_setup()
        try:
            for pkt in _mh201_burst(NEW_HOST):
                discovery_flow.async_create_flow(
                    hass,
                    DOMAIN,
                    {"source": config_entries.SOURCE_SSDP},
                    pkt,
                    discovery_key=key,
                )
            assert len(dispatcher.pending_flows[(DOMAIN, config_entries.SOURCE_SSDP)]) == 4

            hass.set_state(CoreState.running)
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
            await asyncio.wait_for(new_host_setup_started.wait(), timeout=5)
            # Let all 4 concurrent FlowDispatcher flows execute while setup #1 is still in progress.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
            assert setup_hosts == [OLD_HOST, NEW_HOST]

            release_new_host_setup.set()
            await hass.async_block_till_done()
        finally:
            release_new_host_setup.set()
            hass.set_state(prev_state)
            hass.data.pop(discovery_flow.DISCOVERY_FLOW_DISPATCHER, None)

        # Exactly ONE setup against NEW_HOST (not 4), entry is LOADED, no leaked guard.
        assert setup_hosts == [OLD_HOST, NEW_HOST]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_HOST] == NEW_HOST
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{NEW_HOST}/scenMod.xml"
        assert entry.data[CONF_UDN] == MH201_UDN
        assert hass.data.get(_DATA_SSDP_RETRY_RELOADS, {}) == {}

        # 3. A subsequent live DHCP IP change (NEW_HOST -> THIRD_HOST) still triggers a reload!
        _mock_ssdp_openwebnet_probe.side_effect = (
            lambda host, _port: "ack" if host == THIRD_HOST else "dead"
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
            data=_mh201_service_info(THIRD_HOST, ssdp_st="upnp:rootdevice", ssdp_nt="upnp:rootdevice"),
        )
        await hass.async_block_till_done()

        assert result["type"] == FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        assert setup_hosts == [OLD_HOST, NEW_HOST, THIRD_HOST]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_HOST] == THIRD_HOST
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{THIRD_HOST}/scenMod.xml"

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_failed_setup_retry_reload_clears_guard_so_later_ip_change_recovers(
    hass: HomeAssistant, _mock_ssdp_openwebnet_probe: AsyncMock
) -> None:
    """If the coalesced SETUP_RETRY reload fails and returns to SETUP_RETRY, a later IP change still reloads."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        source=config_entries.SOURCE_USER,
        state=ConfigEntryState.NOT_LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
        firmware="3.5.10",
    )

    setup_hosts: list[str] = []

    async def _fake_setup_entry(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        host = str(cfg.data[CONF_HOST])
        setup_hosts.append(host)
        if host in (OLD_HOST, NEW_HOST):
            raise ConfigEntryNotReady(f"{host} not ready yet")
        return True

    async def _fake_unload_entry(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        return True

    with (
        patch("custom_components.myhome.async_setup", return_value=True),
        patch("custom_components.myhome.async_setup_entry", side_effect=_fake_setup_entry),
        patch("custom_components.myhome.async_unload_entry", side_effect=_fake_unload_entry),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert setup_hosts == [OLD_HOST]

        key = DiscoveryKey(domain="ssdp", key=MH201_UDN, version=1)
        # Concurrent 4-packet burst for NEW_HOST: coalesced to 1 reload, which fails -> back to SETUP_RETRY.
        results = await asyncio.gather(
            *(
                hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
                    data=pkt,
                )
                for pkt in _mh201_burst(NEW_HOST)
            )
        )
        await hass.async_block_till_done()

        assert all(r["reason"] == "already_configured" for r in results)
        assert setup_hosts == [OLD_HOST, NEW_HOST]
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert entry.data[CONF_HOST] == NEW_HOST
        # Guard stayed active with started=True only to coalesce the remaining burst packets
        # for NEW_HOST; a later IP change to THIRD_HOST must recover immediately!
        pending = hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})
        assert entry.entry_id in pending and pending[entry.entry_id].started is True

        # NEW_HOST just failed setup (unreachable) while THIRD_HOST answers *#*1##.
        _mock_ssdp_openwebnet_probe.side_effect = (
            lambda host, _port: "ack" if host == THIRD_HOST else "dead"
        )
        result2 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
            data=_mh201_service_info(THIRD_HOST, ssdp_st="ssdp:all"),
        )
        await hass.async_block_till_done()

        assert result2["reason"] == "already_configured"
        assert setup_hosts == [OLD_HOST, NEW_HOST, THIRD_HOST]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_HOST] == THIRD_HOST
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{THIRD_HOST}/scenMod.xml"
        # Reaching LOADED cleared the guard and unsubscribed its listener.
        assert hass.data.get(_DATA_SSDP_RETRY_RELOADS, {}) == {}

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_failed_setup_retry_reload_allows_same_host_retry_after_burst_window(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a failed SETUP_RETRY reload, a later announcement on the same IP triggers a reload once the burst window expires."""
    import custom_components.myhome.config_flow_discovery as cfd

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        source=config_entries.SOURCE_USER,
        state=ConfigEntryState.NOT_LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
        firmware="3.5.10",
    )

    attempts: list[str] = []

    async def _fake_setup_entry(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        host = str(cfg.data[CONF_HOST])
        attempts.append(host)
        if len(attempts) <= 2:
            raise ConfigEntryNotReady(f"Attempt {len(attempts)} at {host} not ready")
        return True

    async def _fake_unload_entry(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        return True

    now = 1000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    with (
        patch("custom_components.myhome.async_setup", return_value=True),
        patch("custom_components.myhome.async_setup_entry", side_effect=_fake_setup_entry),
        patch("custom_components.myhome.async_unload_entry", side_effect=_fake_unload_entry),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert attempts == [OLD_HOST]

        key = DiscoveryKey(domain="ssdp", key=MH201_UDN, version=1)
        # First burst on NEW_HOST coalesces to 1 reload, which fails -> back to SETUP_RETRY.
        await asyncio.gather(
            *(
                hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
                    data=pkt,
                )
                for pkt in _mh201_burst(NEW_HOST)
            )
        )
        await hass.async_block_till_done()
        assert attempts == [OLD_HOST, NEW_HOST]
        assert entry.state is ConfigEntryState.SETUP_RETRY

        # Within M16 same-host cooldown (>2.0 s burst window, <30.0 s cooldown):
        # unchanged-host SSDP retry is throttled to protect MH201's 26-refusal watchdog.
        now += cfd._SSDP_RETRY_BURST_COALESCE_S + 0.5
        throttled = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
            data=_mh201_service_info(NEW_HOST, ssdp_st="upnp:rootdevice", ssdp_nt="upnp:rootdevice"),
        )
        await hass.async_block_till_done()
        assert throttled["reason"] == "already_configured"
        assert attempts == [OLD_HOST, NEW_HOST]
        assert entry.state is ConfigEntryState.SETUP_RETRY

        # Advance past same-host cooldown; gateway finishes booting and announces NEW_HOST again.
        now += cfd._SSDP_SAME_HOST_RETRY_COOLDOWN_S + 0.5
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
            data=_mh201_service_info(NEW_HOST, ssdp_st="upnp:rootdevice", ssdp_nt="upnp:rootdevice"),
        )
        await hass.async_block_till_done()

        assert result["reason"] == "already_configured"
        assert attempts == [OLD_HOST, NEW_HOST, NEW_HOST]
        assert entry.state is ConfigEntryState.LOADED
        assert hass.data.get(_DATA_SSDP_RETRY_RELOADS, {}) == {}

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_removing_entry_with_pending_setup_retry_reload_clears_listener(
    hass: HomeAssistant,
) -> None:
    """Removing a SETUP_RETRY entry while a reload is pending unsubscribes and drops its guard entry."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
    )
    key = DiscoveryKey(domain="ssdp", key=MH201_UDN, version=1)

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
            data=_mh201_service_info(NEW_HOST),
        )
        schedule_reload.assert_called_once_with(entry.entry_id)
        assert entry.entry_id in hass.data[_DATA_SSDP_RETRY_RELOADS]

    with patch("custom_components.myhome.async_remove_entry", return_value=None):
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})


async def test_cold_start_ssdp_burst_for_new_gateway_creates_single_discovery_flow(
    hass: HomeAssistant,
) -> None:
    """Four concurrent SSDP packets for an unconfigured MH201 yield exactly 1 discovery card."""
    key = DiscoveryKey(domain="ssdp", key=MH201_UDN, version=1)
    results = await asyncio.gather(
        *(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": config_entries.SOURCE_SSDP, "discovery_key": key},
                data=pkt,
            )
            for pkt in _mh201_burst(NEW_HOST)
        )
    )

    forms = [r for r in results if r["type"] == FlowResultType.FORM]
    aborts = [r for r in results if r["type"] == FlowResultType.ABORT]
    assert len(forms) == 1
    assert forms[0]["step_id"] == "discovery_confirm"
    assert len(aborts) == 3
    assert all(r["reason"] == "already_in_progress" for r in aborts)
    assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1


# ---------------------------------------------------------------------------
# 4. Defensive _host fallback, waits_for_password, manual & SOURCE_IGNORE
# ---------------------------------------------------------------------------


async def test_ssdp_missing_host_header_falls_back_to_ssdp_location_hostname(
    hass: HomeAssistant,
) -> None:
    """Missing ``_host`` in ``ssdp_headers`` falls back to ``urlsplit(ssdp_location).hostname`` without KeyError."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )
    info = _mh201_service_info(NEW_HOST, include_host_header=False)
    assert "_host" not in info.ssdp_headers

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=info,
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.data[CONF_SSDP_LOCATION] == f"http://{NEW_HOST}/scenMod.xml"
    schedule_reload.assert_called_once_with(entry.entry_id)

    # Malformed ssdp_location with missing _host must not raise KeyError or ValueError.
    malformed = _mh201_service_info(
        NEW_HOST,
        include_host_header=False,
        ssdp_location="http://[invalid-ipv6/scenMod.xml",
    )
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload2:
        result_bad = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=malformed,
        )
        await hass.async_block_till_done()
    assert result_bad["type"] == FlowResultType.ABORT
    assert result_bad["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == NEW_HOST
    schedule_reload2.assert_not_called()


async def test_waits_for_password_in_setup_retry_updates_host_without_reloading(
    hass: HomeAssistant,
) -> None:
    """An entry waiting for reauth in SETUP_RETRY stores the new IP/location without reloading."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )

    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    assert any(entry.async_get_active_flows(hass, {config_entries.SOURCE_REAUTH}))

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.data[CONF_SSDP_LOCATION] == f"http://{NEW_HOST}/scenMod.xml"
    schedule_reload.assert_not_called()
    assert hass.data.get(_DATA_SSDP_RETRY_RELOADS, {}) == {}


async def test_manual_gateway_in_setup_retry_preserves_manual_host_and_coalesces_burst(
    hass: HomeAssistant,
) -> None:
    """Custom (IP Gateway) keeps its manual host/ssdp_location/UDN untouched and never reloads from SSDP."""
    entry = _make_mh201_entry(
        hass,
        host="10.20.30.40",
        source=config_entries.SOURCE_USER,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=None,
        udn=None,
        firmware="3.5.10",
        extra_data={"model_source": IDENTIFICATION_MANUAL},
    )

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        results = await asyncio.gather(
            *(
                hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": config_entries.SOURCE_SSDP},
                    data=pkt,
                )
                for pkt in _mh201_burst(NEW_HOST)
            )
        )
        await hass.async_block_till_done()

    assert all(r["reason"] == "already_configured" for r in results)
    assert entry.data[CONF_HOST] == "10.20.30.40"
    assert entry.data[CONF_SSDP_LOCATION] is None
    assert entry.data[CONF_UDN] is None
    schedule_reload.assert_not_called()

    # Clean up via real ConfigEntries.async_unload (acquires entry.setup_lock).
    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})


async def test_ignored_gateway_never_updates_or_reloads(hass: HomeAssistant) -> None:
    """A SOURCE_IGNORE entry stays empty and never reloads."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        source=config_entries.SOURCE_IGNORE,
        data={},
        unique_id=MH201_MAC,
    )
    entry.add_to_hass(hass)

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == {}
    schedule_reload.assert_not_called()


async def test_clear_pending_ssdp_retry_reload_is_noop_when_domain_or_map_absent(
    hass: HomeAssistant,
) -> None:
    """Clearing a pending reload when the HassKey tracking map is absent or empty is a safe no-op."""
    hass.data.pop(_DATA_SSDP_RETRY_RELOADS, None)
    _clear_pending_ssdp_retry_reload(hass, "missing-entry")
    assert _DATA_SSDP_RETRY_RELOADS not in hass.data

    hass.data[_DATA_SSDP_RETRY_RELOADS] = {}
    _clear_pending_ssdp_retry_reload(hass, "missing-entry")
    assert hass.data[_DATA_SSDP_RETRY_RELOADS] == {}


async def test_coalesced_setup_retry_burst_applies_later_updates_and_ignores_unrelated_entries(
    hass: HomeAssistant, _mock_ssdp_openwebnet_probe: AsyncMock
) -> None:
    """A coalesced SETUP_RETRY packet still persists newer data, and unrelated entry changes leave the guard intact."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=None,
    )
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        source=config_entries.SOURCE_USER,
        title="F454 Gateway",
        data={CONF_HOST: "192.168.1.50", CONF_PORT: 20000, CONF_MAC: "00:03:50:aa:bb:cc"},
        unique_id="00:03:50:aa:bb:cc",
    )
    other_entry.add_to_hass(hass)
    other_entry.mock_state(hass, ConfigEntryState.LOADED)

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        # Packet 1 schedules reload #1 (without UDN) and arms the pending guard.
        res1 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST, udn=None),
        )
        assert res1["reason"] == "already_configured"
        schedule_reload.assert_called_once_with(entry.entry_id)

        # State change on a different entry must NOT clear entry's pending guard.
        other_entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        assert entry.entry_id in hass.data[_DATA_SSDP_RETRY_RELOADS]

        # Packet 2 arrives while reload #1 is still queued, carrying a newer IP and UDN:
        # coalesced (no 2nd reload), yet entry.data is updated so reload #1 picks up the latest data.
        _mock_ssdp_openwebnet_probe.side_effect = (
            lambda host, _port: "ack" if host == THIRD_HOST else "dead"
        )
        res2 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(THIRD_HOST, udn=MH201_UDN),
        )
        assert res2["reason"] == "already_configured"
        schedule_reload.assert_called_once_with(entry.entry_id)
        assert entry.data[CONF_HOST] == THIRD_HOST
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{THIRD_HOST}/scenMod.xml"
        assert entry.data[CONF_UDN] == MH201_UDN
        assert hass.data[_DATA_SSDP_RETRY_RELOADS][entry.entry_id].host == THIRD_HOST

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})


async def test_schedule_reload_exception_rolls_back_pending_setup_retry_guard(
    hass: HomeAssistant,
) -> None:
    """If async_schedule_reload raises, the pending guard and listener are rolled back cleanly."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )

    with (
        patch.object(
            hass.config_entries,
            "async_schedule_reload",
            side_effect=RuntimeError("reload scheduling failed"),
        ),
        pytest.raises(RuntimeError, match="reload scheduling failed"),
    ):
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )

    assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})


async def test_standalone_async_unload_clears_pending_setup_retry_record_and_listeners(
    hass: HomeAssistant,
) -> None:
    """Real standalone ConfigEntries.async_unload() acquires setup_lock and still clears the guard & listeners."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )
        assert result["reason"] == "already_configured"
        schedule_reload.assert_called_once_with(entry.entry_id)

    record = hass.data[_DATA_SSDP_RETRY_RELOADS][entry.entry_id]
    assert record.unsub_state is not None
    assert record.unsub_timer is not None
    assert record.unsub_stop is not None

    # Standalone real async_unload acquires entry.setup_lock and transitions SETUP_RETRY -> NOT_LOADED.
    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})
    assert record.unsub_state is None
    assert record.unsub_timer is None
    assert record.unsub_stop is None


async def test_unstarted_reload_ttl_expiry_prevents_permanent_ssdp_wedge(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    _mock_ssdp_openwebnet_probe: AsyncMock,
) -> None:
    """If a scheduled reload never starts (started stays False), TTL expiry prevents permanent coalescing."""
    import custom_components.myhome.config_flow_discovery as cfd

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )

    now = 5000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        # Packet 1 queues reload #1 (mocked -> simulates async task failing/cancelling before start).
        res1 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )
        assert res1["reason"] == "already_configured"
        assert schedule_reload.call_count == 1
        assert hass.data[_DATA_SSDP_RETRY_RELOADS][entry.entry_id].started is False

        # Packet 2 within TTL window coalesces cleanly.
        now += 0.5
        res2 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )
        assert res2["reason"] == "already_configured"
        assert schedule_reload.call_count == 1

        # Past TTL window: even though started remained False, a later announcement (new IP)
        # MUST NOT stay wedged and triggers a fresh reload.
        now += cfd._SSDP_RETRY_BURST_COALESCE_S + 0.5
        _mock_ssdp_openwebnet_probe.side_effect = (
            lambda host, _port: "ack" if host == THIRD_HOST else "dead"
        )
        res3 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(THIRD_HOST),
        )
        assert res3["reason"] == "already_configured"
        assert schedule_reload.call_count == 2
        assert entry.data[CONF_HOST] == THIRD_HOST
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{THIRD_HOST}/scenMod.xml"

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()
    assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})


async def test_prolonged_setup_retry_expiry_timer_clears_listener_automatically(
    hass: HomeAssistant,
) -> None:
    """After a failed reload stays in SETUP_RETRY, the bounded expiry timer cleans up the record & listeners."""
    import custom_components.myhome.config_flow_discovery as cfd

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        source=config_entries.SOURCE_USER,
        state=ConfigEntryState.NOT_LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
        firmware="3.5.10",
    )

    async def _always_not_ready(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        raise ConfigEntryNotReady("Gateway still offline")

    async def _fake_unload(hass_obj: HomeAssistant, cfg: ConfigEntry) -> bool:
        return True

    with (
        patch("custom_components.myhome.async_setup", return_value=True),
        patch("custom_components.myhome.async_setup_entry", side_effect=_always_not_ready),
        patch("custom_components.myhome.async_unload_entry", side_effect=_fake_unload),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY

        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY

        record = hass.data[_DATA_SSDP_RETRY_RELOADS][entry.entry_id]
        assert record.started is True

        # Advance HA's virtual clock past the bounded expiry window so the timer cleans up.
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=cfd._SSDP_RETRY_BURST_COALESCE_S + 0.1)
        )
        await hass.async_block_till_done()

        assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})
        assert record.unsub_state is None
        assert record.unsub_timer is None
        assert record.unsub_stop is None


async def test_unconfigured_gateway_without_address_aborts_unknown(
    hass: HomeAssistant,
) -> None:
    """An unconfigured SSDP gateway with missing _host and missing/malformed ssdp_location aborts unknown."""
    malformed = _mh201_service_info(
        NEW_HOST,
        include_host_header=False,
        ssdp_location="http://[invalid-ipv6/scenMod.xml",
    )
    res_malformed = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_SSDP},
        data=malformed,
    )
    assert res_malformed["type"] == FlowResultType.ABORT
    assert res_malformed["reason"] == "unknown"

    missing_loc = SsdpServiceInfo(
        ssdp_usn=f"{MH201_UDN}::upnp:rootdevice",
        ssdp_st="ssdp:all",
        ssdp_location=None,
        ssdp_headers={},
        upnp={
            "manufacturer": "BTicino S.p.A.",
            "modelName": "MH201",
            "serialNumber": MH201_MAC,
            "UDN": MH201_UDN,
        },
    )
    res_missing = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_SSDP},
        data=missing_loc,
    )
    assert res_missing["type"] == FlowResultType.ABORT
    assert res_missing["reason"] == "unknown"
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_homeassistant_stop_clears_pending_setup_retry_timer_without_lingering_handles(
    hass: HomeAssistant,
) -> None:
    """EVENT_HOMEASSISTANT_STOP cancels the active expiry timer and clears listeners cleanly."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )

    with patch.object(hass.config_entries, "async_schedule_reload"):
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(NEW_HOST),
        )

    record = hass.data[_DATA_SSDP_RETRY_RELOADS][entry.entry_id]
    assert record.unsub_timer is not None

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    assert entry.entry_id not in hass.data.get(_DATA_SSDP_RETRY_RELOADS, {})
    assert record.unsub_state is None
    assert record.unsub_timer is None
    assert record.unsub_stop is None


# ---------------------------------------------------------------------------
# 5. S3 SSDP IP-hijack / reauth-hijack defense & M16 watchdog hardening
# ---------------------------------------------------------------------------


def test_ssdp_zero_io_validators_enforce_lan_ip_location_udn_and_model() -> None:
    """Zero-I/O validators reject loopback, unspecified, public, CGNAT, bad UDN, and wrong models."""
    assert _normalize_ip_literal(" 192.168.1.29 ") == "192.168.1.29"
    assert _normalize_ip_literal("fe80::1%eth0") == "fe80::1"
    assert _normalize_ip_literal("") is None
    assert _normalize_ip_literal("not-an-ip") is None

    for valid_ip in (
        "192.168.1.29",
        "10.0.0.5",
        "172.16.0.1",
        "169.254.1.5",
        "fe80::1%eth0",
        "fc00::1",
        "192.0.2.77",
        "::ffff:192.168.1.29",
    ):
        assert _is_valid_ssdp_lan_ip(valid_ip) is True, valid_ip
    for invalid_ip in (
        None,
        "",
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "0.0.0.1",
        "::ffff:0.0.0.1",
        "2002:0808:0808::1",
        "239.255.255.250",
        "8.8.8.8",
        "100.64.0.1",
        "gateway.local",
    ):
        assert _is_valid_ssdp_lan_ip(invalid_ip) is False, invalid_ip

    assert _ssdp_location_matches_host(None, NEW_HOST) is True
    assert _ssdp_location_matches_host(f"http://{NEW_HOST}/scenMod.xml", NEW_HOST) is True
    assert _ssdp_location_matches_host("http://[fe80::1]/scenMod.xml", "fe80::0001") is True
    assert _ssdp_location_matches_host("http://gw.local/scenMod.xml", "GW.LOCAL") is True
    assert _ssdp_location_matches_host("http://192.168.1.99/scenMod.xml", NEW_HOST) is False
    assert _ssdp_location_matches_host("http://[invalid/scenMod.xml", NEW_HOST) is False
    assert _ssdp_location_matches_host("http:///scenMod.xml", NEW_HOST) is False
    assert _ssdp_location_matches_host(f"http://{NEW_HOST}/scenMod.xml", None) is False

    assert _ssdp_udn_matches(None, "uuid:any") is True
    assert _ssdp_udn_matches("", None) is True
    assert _ssdp_udn_matches(MH201_UDN, MH201_UDN.upper()) is True
    assert _ssdp_udn_matches(MH201_UDN, "uuid:spoofed") is False
    assert _ssdp_udn_matches(MH201_UDN, None) is False

    assert _ssdp_model_compatible("Generic", "MH201") is True
    assert _ssdp_model_compatible(None, "MH201") is True
    assert _ssdp_model_compatible("My own name", "F454") is True
    assert _ssdp_model_compatible("MH201", "") is False
    assert _ssdp_model_compatible("H/L4684", "HL4684") is True
    assert _ssdp_model_compatible("067292", "H4890") is True
    assert _ssdp_model_compatible("MH201", "F454") is False


async def test_ssdp_openwebnet_greeting_probe_is_unauthenticated_and_single_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greeting probe requires strict ``*#*1##`` for new_host, while old_host also treats ``*#*0##``/EOF as alive."""
    import custom_components.myhome.config_flow_discovery as cfd

    def _make_stream(
        banner: bytes | Exception, *, hang_close: bool = False
    ) -> tuple[AsyncMock, MagicMock]:
        reader = AsyncMock()
        if isinstance(banner, Exception):
            reader.readuntil.side_effect = banner
        else:
            reader.readuntil.return_value = banner
        writer = MagicMock()
        writer.close = MagicMock()
        if hang_close:
            writer.wait_closed = AsyncMock(side_effect=TimeoutError)
        else:
            writer.wait_closed = AsyncMock()
        return reader, writer

    with patch(
        "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
        side_effect=_REAL_PROBE_SSDP_TCP,
    ):
        reader_ok, writer_ok = _make_stream(b"*#*1##")
        with patch("asyncio.open_connection", new_callable=AsyncMock, return_value=(reader_ok, writer_ok)) as open_conn:
            assert await _async_probe_ssdp_openwebnet_greeting(NEW_HOST, 20000) is True
            open_conn.assert_awaited_once_with(NEW_HOST, 20000)
            writer_ok.write.assert_not_called()
            writer_ok.close.assert_called_once()
            writer_ok.wait_closed.assert_awaited_once()

        # new_host strictly requires *#*1##; *#*0## and accept+FIN (IncompleteReadError) are rejected.
        reader_nack, writer_nack = _make_stream(b"*#*0##")
        with patch("asyncio.open_connection", new_callable=AsyncMock, return_value=(reader_nack, writer_nack)):
            assert await _async_probe_ssdp_openwebnet_greeting(NEW_HOST, 20000) is False
            writer_nack.close.assert_called_once()

        reader_eof, writer_eof = _make_stream(asyncio.IncompleteReadError(b"", 6))
        with patch("asyncio.open_connection", new_callable=AsyncMock, return_value=(reader_eof, writer_eof)):
            assert await _async_probe_ssdp_openwebnet_greeting(NEW_HOST, 20000) is False
            writer_eof.close.assert_called_once()

        with patch("asyncio.open_connection", new_callable=AsyncMock, side_effect=OSError("unreachable")):
            assert await _async_probe_ssdp_openwebnet_greeting(NEW_HOST, 20000) is False

        # old_host predicate treats *#*1##, *#*0## (Gen 2/3 MaxClient), and accept+FIN (HMAC 60s ban / MH201 slot-full) as alive.
        for banner in (b"*#*1##", b"*#*0##", asyncio.IncompleteReadError(b"", None)):
            r_old, w_old = _make_stream(banner)
            with patch("asyncio.open_connection", new_callable=AsyncMock, return_value=(r_old, w_old)):
                assert await _async_probe_ssdp_old_host_alive(OLD_HOST, 20000) is True
                w_old.write.assert_not_called()
                w_old.close.assert_called_once()

        # Non-empty partial EOF (non-OWN service closing mid-stream) is treated as dead even on old_host.
        r_partial, w_partial = _make_stream(asyncio.IncompleteReadError(b"HTTP/1.1", None))
        with patch("asyncio.open_connection", new_callable=AsyncMock, return_value=(r_partial, w_partial)):
            assert await _async_probe_ssdp_old_host_alive(OLD_HOST, 20000) is False
            w_partial.close.assert_called_once()

        # Non-OWN banner or unreachable TCP on old_host returns False; tarpitted wait_closed is bounded.
        monkeypatch.setattr(cfd, "_SSDP_CLOSE_TIMEOUT_S", 0.01)
        r_garbage, w_garbage = _make_stream(b"HTTP/1.1 200 OK##", hang_close=True)
        with patch("asyncio.open_connection", new_callable=AsyncMock, return_value=(r_garbage, w_garbage)):
            assert await _async_probe_ssdp_old_host_alive(OLD_HOST, 20000) is False
            w_garbage.close.assert_called_once()

        with patch("asyncio.open_connection", new_callable=AsyncMock, side_effect=TimeoutError):
            assert await _async_probe_ssdp_old_host_alive(OLD_HOST, 20000) is False


async def test_s3_spoofed_ssdp_rejected_by_local_guards_without_network_io(
    hass: HomeAssistant, _mock_ssdp_openwebnet_probe: AsyncMock
) -> None:
    """Bad UDN, wrong model, non-LAN IP, or location mismatch aborts with zero probes/writes."""
    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )
    bad_packets = [
        _mh201_service_info(NEW_HOST, udn="uuid:spoofed-udn"),
        SsdpServiceInfo(
            ssdp_usn=f"{MH201_UDN}::upnp:rootdevice",
            ssdp_st="ssdp:all",
            ssdp_location=f"http://{NEW_HOST}/scenMod.xml",
            ssdp_headers={"_host": NEW_HOST},
            upnp={"manufacturer": "BTicino S.p.A.", "modelName": "F454", "serialNumber": MH201_MAC, "UDN": MH201_UDN},
        ),
        _mh201_service_info("127.0.0.1"),
        _mh201_service_info("8.8.8.8"),
        _mh201_service_info(NEW_HOST, ssdp_location="http://192.168.1.99/scenMod.xml"),
    ]
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        for pkt in bad_packets:
            res = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=pkt
            )
            assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()
        _mock_ssdp_openwebnet_probe.assert_not_called()

    # Legacy UDN=None entry must not have its UDN poisoned by a rejected spoofed IP.
    legacy = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=None,
    )
    legacy.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    hass.config_entries.async_update_entry(entry, unique_id="00:03:50:ff:ff:01")
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        res = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info("127.0.0.1", udn="uuid:poison"),
        )
        assert res["reason"] == "already_configured"
        assert legacy.data[CONF_HOST] == OLD_HOST
        assert legacy.data[CONF_UDN] is None
        schedule_reload.assert_not_called()


async def test_s3_auth_refused_and_reachable_old_host_block_reauth_and_live_hijack(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuse CONF_HOST overwrite when _auth_refused is True or old_host still responds."""
    import custom_components.myhome.config_flow_discovery as cfd

    now = 2000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )
    entry.runtime_data = SimpleNamespace(
        gateway=SimpleNamespace(_auth_refused=True, is_connected=False)
    )
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
            return_value="ack",
        ) as probe,
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()
        probe.assert_not_called()

    # SETUP_RETRY + active SOURCE_REAUTH with HMAC-banned / slot-full OLD_HOST (accept+FIN or *#*0##):
    # refuse hijack using real _async_probe_ssdp_tcp logic, then enforce 30s cooldown.
    entry.runtime_data = None
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()

    def _make_fake_open_conn(old_banner: bytes | Exception):
        async def _open_conn(host: str, _port: int):
            reader = AsyncMock()
            writer = MagicMock()
            writer.close = MagicMock()
            writer.wait_closed = AsyncMock()
            if host == OLD_HOST:
                if isinstance(old_banner, Exception):
                    reader.readuntil.side_effect = old_banner
                else:
                    reader.readuntil.return_value = old_banner
            else:
                reader.readuntil.return_value = b"*#*1##"
            return reader, writer

        return _open_conn

    # Exercise real _async_probe_ssdp_tcp (bypassing the autouse fixture):
    # 1) 60s HMAC IP-banned / slot-full MH201 (accept+FIN -> IncompleteReadError) blocks SOURCE_REAUTH hijack.
    with (
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_REAL_PROBE_SSDP_TCP,
        ),
        patch(
            "asyncio.open_connection",
            new_callable=AsyncMock,
            side_effect=_make_fake_open_conn(asyncio.IncompleteReadError(b"", None)),
        ) as open_conn,
    ):
        res1 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res1["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        assert open_conn.await_count == 1
        assert open_conn.await_args_list[0].args == (OLD_HOST, 20000)

        # Second attempt at +35s (>30s standard cooldown, <65s HMAC ban cooldown) STILL refuses with zero
        # additional old_host probes so spoofed SSDP traffic cannot refresh the 60s HMAC IP-ban timer!
        now += cfd._SSDP_OLD_HOST_PROBE_COOLDOWN_S + 5.0
        res2 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(THIRD_HOST)
        )
        assert res2["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        assert open_conn.await_count == 1

    # 2) After 65s ban cooldown, Gen 2/3 MaxClient (*#*0##) on OLD_HOST also blocks SOURCE_REAUTH hijack.
    now += cfd._SSDP_OLD_HOST_BAN_COOLDOWN_S
    with (
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_REAL_PROBE_SSDP_TCP,
        ),
        patch(
            "asyncio.open_connection",
            new_callable=AsyncMock,
            side_effect=_make_fake_open_conn(b"*#*0##"),
        ) as open_conn,
    ):
        res3 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res3["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        assert open_conn.await_count == 1
        assert open_conn.await_args_list[0].args == (OLD_HOST, 20000)

    # 3) SETUP_RETRY WITHOUT SOURCE_REAUTH (e.g. startup 60s HMAC ban / MH201 slot-full / transient hiccup)
    # MUST STILL probe OLD_HOST before accepting NEW_HOST (blocking hijack + auto-reload).
    for flow in list(entry.async_get_active_flows(hass, {config_entries.SOURCE_REAUTH})):
        hass.config_entries.flow.async_abort(flow["flow_id"])
    assert not any(entry.async_get_active_flows(hass, {config_entries.SOURCE_REAUTH}))
    now += cfd._SSDP_OLD_HOST_PROBE_COOLDOWN_S + 1.0
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_REAL_PROBE_SSDP_TCP,
        ),
        patch(
            "asyncio.open_connection",
            new_callable=AsyncMock,
            side_effect=_make_fake_open_conn(asyncio.IncompleteReadError(b"", None)),
        ) as open_conn,
    ):
        res4 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res4["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        assert open_conn.await_count == 1
        assert open_conn.await_args_list[0].args == (OLD_HOST, 20000)
        schedule_reload.assert_not_called()


async def test_s3_recent_rx_defers_with_zero_io_and_recovers_only_when_old_host_unreachable(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recent bus RX avoids old_host probes; disconnect recovery checks old_host is dead before switching."""
    import custom_components.myhome.config_flow_discovery as cfd

    now = 3000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=None,
    )
    handler = MyHOMEGatewayHandler(hass, entry)
    handler.is_connected = True
    handler._available = True
    handler._last_event_frame_at = now - 2.0
    entry.runtime_data = SimpleNamespace(gateway=handler)

    # 1. Transient disconnect while OLD_HOST is still reachable -> abort recovery, never probe NEW_HOST.
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
            return_value="ack",
        ) as probe,
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        probe.assert_not_called()
        schedule_reload.assert_not_called()
        assert callable(getattr(handler, "_on_ssdp_host_recovery_disconnect", None))

        handler._on_event_connection_state_change(False)
        await hass.async_block_till_done()
        probe.assert_awaited_once_with(OLD_HOST, 20000)
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # 2. Genuine DHCP IP change: reconnect briefly, re-stash, then disconnect with OLD_HOST unreachable -> switches!
    handler.is_connected = True
    handler._last_event_frame_at = now - 1.0
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
            side_effect=lambda host, _port: "ack" if host == NEW_HOST else "dead",
        ) as probe,
    ):
        res2 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res2["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        probe.assert_not_called()

        handler._on_event_connection_state_change(False)
        await hass.async_block_till_done()

        assert probe.await_count == 2
        assert probe.await_args_list[0].args == (OLD_HOST, 20000)
        assert probe.await_args_list[1].args == (NEW_HOST, 20000)
        assert entry.data[CONF_HOST] == NEW_HOST
        assert entry.data[CONF_SSDP_LOCATION] == f"http://{NEW_HOST}/scenMod.xml"
        assert entry.data[CONF_UDN] == MH201_UDN
        schedule_reload.assert_called_once_with(entry.entry_id)

    if handler._unavailable_timer is not None:
        handler._unavailable_timer()
        handler._unavailable_timer = None


async def test_s3_loaded_direct_old_host_probe_busy_pool_cooldown_and_disconnected_handler(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loaded entry probes old_host directly (immune to busy _command_pool), does not stash on cooldown, and checks old_host even when disconnected."""
    import custom_components.myhome.config_flow_discovery as cfd

    now = 4000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )

    # Busy _command_pool (_TIER_STATUS congestion) must NEVER be used or trigger a false-dead hijack.
    busy_pool = SimpleNamespace(
        sending_workers=[object()],
        send_status_request=AsyncMock(side_effect=AssertionError("must not enqueue on busy _command_pool")),
    )
    handler = SimpleNamespace(
        _auth_refused=False,
        is_connected=True,
        _last_event_frame_at=now - 60.0,
        _command_pool=busy_pool,
    )
    entry.runtime_data = SimpleNamespace(gateway=handler)

    # 1. Idle connected gateway with alive OLD_HOST -> refused directly via TCP liveness check (0 pool calls).
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
            return_value="ack",
        ) as probe,
    ):
        res1 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res1["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        probe.assert_awaited_once_with(OLD_HOST, 20000)
        busy_pool.send_status_request.assert_not_called()
        schedule_reload.assert_not_called()

        # 2. Second packet within 30s cooldown refuses WITHOUT probing again AND WITHOUT stashing a candidate!
        now += 5.0
        res2 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res2["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        assert probe.await_count == 1
        assert getattr(handler, "_on_ssdp_host_recovery_disconnect", None) is None
        guard = hass.data[_DATA_SSDP_HOST_GUARDS][entry.entry_id]
        assert guard.candidate_host is None

    # 3. LOADED entry with handler.is_connected == False still probes OLD_HOST (never skips old_host check).
    handler.is_connected = False
    now += cfd._SSDP_OLD_HOST_PROBE_COOLDOWN_S + 1.0
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
            return_value="ack",
        ) as probe,
    ):
        res3 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res3["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        probe.assert_awaited_once_with(OLD_HOST, 20000)
        schedule_reload.assert_not_called()

    # 4. Disconnected LOADED entry when OLD_HOST is genuinely unreachable and NEW_HOST answers *#*1## -> switches.
    now += cfd._SSDP_OLD_HOST_PROBE_COOLDOWN_S + 1.0
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
            side_effect=lambda host, _port: "ack" if host == NEW_HOST else "dead",
        ) as probe,
    ):
        res4 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res4["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == NEW_HOST
        assert probe.await_count == 2
        schedule_reload.assert_called_once_with(entry.entry_id)

    # 5. Stashed candidate expires cleanly when disconnect fires past TTL.
    handler.is_connected = True
    handler._last_event_frame_at = now - 1.0
    cfd._stash_ssdp_host_candidate(
        hass, entry, handler, THIRD_HOST, f"http://{THIRD_HOST}/scenMod.xml", MH201_UDN
    )
    now += cfd._SSDP_CANDIDATE_TTL_S + 1.0
    handler._on_ssdp_host_recovery_disconnect()
    assert getattr(handler, "_on_ssdp_host_recovery_disconnect", None) is None


async def test_s3_auth_refused_and_entry_toctou_during_ssdp_probe_abort_safely(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auth refusal, reauth start, disable, reconfigure, removal, or SETUP_RETRY->LOADED mid-probe all abort safely."""
    import custom_components.myhome.config_flow_discovery as cfd

    now = 5000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )
    handler = SimpleNamespace(_auth_refused=False, is_connected=False)
    entry.runtime_data = SimpleNamespace(gateway=handler)

    # Case 1: handler._auth_refused flips True while awaiting old_host probe -> abort before probing new_host.
    async def _flip_auth_on_old(host: str, _port: int) -> str:
        assert host == OLD_HOST
        handler._auth_refused = True
        return "dead"

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_flip_auth_on_old,
        ) as probe,
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        assert probe.call_count == 1
        schedule_reload.assert_not_called()

    # Case 2: handler._auth_refused flips True while awaiting new_host probe -> abort without updating CONF_HOST.
    handler._auth_refused = False
    now += cfd._SSDP_OLD_HOST_PROBE_COOLDOWN_S + 1.0

    async def _flip_auth_on_new(host: str, _port: int) -> str:
        if host == OLD_HOST:
            return "dead"
        handler._auth_refused = True
        return "ack"

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_flip_auth_on_new,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case 3: post-await TOCTOU in async_step_ssdp when _auth_refused flips after verify returns True.
    handler._auth_refused = False

    async def _verify_then_auth_refused(*_args: Any, **_kwargs: Any) -> bool:
        handler._auth_refused = True
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_auth_refused,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case 4a: SOURCE_REAUTH opens mid-await in async_step_ssdp -> aborts without writing CONF_HOST or reloading.
    handler._auth_refused = False
    reauth_active = False
    orig_get_flows = entry.async_get_active_flows

    def _dynamic_active_flows(hass_obj: HomeAssistant, sources: set[str]):
        if reauth_active and config_entries.SOURCE_REAUTH in sources:
            return [{"flow_id": "reauth-mid-await"}]
        return orig_get_flows(hass_obj, sources)

    async def _verify_then_start_reauth(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal reauth_active
        reauth_active = True
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch.object(entry, "async_get_active_flows", side_effect=_dynamic_active_flows),
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_start_reauth,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case 4b: real SOURCE_REAUTH open before SSDP is aborted/completed mid-await -> aborts safely.
    await entry.start_reauth_flow(hass)
    assert any(entry.async_get_active_flows(hass, {config_entries.SOURCE_REAUTH}))

    async def _verify_then_finish_reauth(*_args: Any, **_kwargs: Any) -> bool:
        for flow in list(entry.async_get_active_flows(hass, {config_entries.SOURCE_REAUTH})):
            hass.config_entries.flow.async_abort(flow["flow_id"])
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_finish_reauth,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case 5: manual reconfigure updates CONF_HOST mid-await -> aborts without clobbering user's host.
    async def _verify_then_reconfigure(*_args: Any, **_kwargs: Any) -> bool:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: THIRD_HOST})
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_reconfigure,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == THIRD_HOST
        schedule_reload.assert_not_called()

    # Case 6: SETUP_RETRY transitions to LOADED mid-await -> aborts without overwriting live host.
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: OLD_HOST})
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)

    async def _verify_then_loaded(*_args: Any, **_kwargs: Any) -> bool:
        entry.mock_state(hass, ConfigEntryState.LOADED)
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_loaded,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case 6b: SETUP_RETRY transitions to SETUP_IN_PROGRESS mid-await -> aborts without mutating entry.data.
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)

    async def _verify_then_setup_in_progress(*_args: Any, **_kwargs: Any) -> bool:
        entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_setup_in_progress,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case 6c: LOADED transitions to NOT_LOADED mid-await -> aborts without mutating entry.data.
    entry.mock_state(hass, ConfigEntryState.LOADED)

    async def _verify_then_not_loaded(*_args: Any, **_kwargs: Any) -> bool:
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_not_loaded,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case 7: entry disabled mid-await -> aborts cleanly; already-disabled entry skips all TCP probes!
    entry.mock_state(hass, ConfigEntryState.LOADED)

    async def _verify_then_disable(*_args: Any, **_kwargs: Any) -> bool:
        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, config_entries.ConfigEntryDisabler.USER
        )
        return True

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_verify_ssdp_host_change",
            side_effect=_verify_then_disable,
        ),
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Now entry is already disabled: SSDP must abort BEFORE opening any TCP probes.
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
        ) as probe,
    ):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_mh201_service_info(NEW_HOST)
        )
        assert res["reason"] == "already_configured"
        assert entry.data[CONF_HOST] == OLD_HOST
        probe.assert_not_called()
        schedule_reload.assert_not_called()


async def test_s3_disconnect_recovery_aborts_on_reconnect_failed_probe_or_removal(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferred disconnect recovery exits safely on reconnect, failed new_host probe, same host, or unload/stop."""
    import custom_components.myhome.config_flow_discovery as cfd

    now = 6000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    # Missing/empty map cleanup is a no-op.
    hass.data.pop(_DATA_SSDP_HOST_GUARDS, None)
    _clear_ssdp_host_guard(hass, "missing")
    hass.data[_DATA_SSDP_HOST_GUARDS] = {}
    _clear_ssdp_host_guard(hass, "missing")

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.LOADED,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=MH201_UDN,
    )
    other_entry = _make_mh201_entry(
        hass,
        host="192.168.1.90",
        state=ConfigEntryState.LOADED,
        ssdp_location="http://192.168.1.90/scenMod.xml",
        udn="uuid:other-entry",
    )
    hass.config_entries.async_update_entry(other_entry, unique_id="00:03:50:aa:bb:cc")

    handler = SimpleNamespace(_auth_refused=False, is_connected=False)

    # Case A: old_host unreachable but new_host probe returns "dead" -> no update/reload.
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            new_callable=AsyncMock,
            return_value="dead",
        ),
    ):
        cfd._stash_ssdp_host_candidate(
            hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
        )
        handler._on_ssdp_host_recovery_disconnect()
        await hass.async_block_till_done()
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case B: handler reconnects while probe is in flight -> aborts after await.
    gate = asyncio.Event()
    started = asyncio.Event()

    async def _slow_probe(host: str, _port: int) -> str:
        if host == OLD_HOST:
            return "dead"
        started.set()
        await gate.wait()
        return "ack"

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_slow_probe,
        ),
    ):
        cfd._stash_ssdp_host_candidate(
            hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
        )
        handler._on_ssdp_host_recovery_disconnect()
        await started.wait()
        handler.is_connected = True
        gate.set()
        await hass.async_block_till_done()
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Case B2: entry enters SOURCE_REAUTH while new_host probe is in flight -> aborts after await.
    handler.is_connected = False
    gate_reauth = asyncio.Event()
    started_reauth = asyncio.Event()

    async def _slow_probe_reauth(host: str, _port: int) -> str:
        if host == OLD_HOST:
            return "dead"
        started_reauth.set()
        await gate_reauth.wait()
        return "ack"

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_slow_probe_reauth,
        ),
    ):
        cfd._stash_ssdp_host_candidate(
            hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
        )
        handler._on_ssdp_host_recovery_disconnect()
        await started_reauth.wait()
        await entry.start_reauth_flow(hass)
        assert any(entry.async_get_active_flows(hass, {config_entries.SOURCE_REAUTH}))
        gate_reauth.set()
        await hass.async_block_till_done()
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    for flow in list(entry.async_get_active_flows(hass, {config_entries.SOURCE_REAUTH})):
        hass.config_entries.flow.async_abort(flow["flow_id"])

    # Case B3: entry reloads (NOT_LOADED -> SETUP_IN_PROGRESS -> LOADED with new_handler) mid-probe:
    # recovery_task is cancelled on SETUP_IN_PROGRESS, AND swapping runtime_data.gateway to a new
    # connected/_auth_refused handler is rejected by _can_recover() even without a state transition.
    gate_reload = asyncio.Event()
    started_reload = asyncio.Event()

    async def _slow_probe_reload(host: str, _port: int) -> str:
        if host == OLD_HOST:
            return "dead"
        started_reload.set()
        await gate_reload.wait()
        return "ack"

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_slow_probe_reload,
        ),
    ):
        cfd._stash_ssdp_host_candidate(
            hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
        )
        handler._on_ssdp_host_recovery_disconnect()
        await started_reload.wait()
        recovery_task = hass.data[_DATA_SSDP_HOST_GUARDS][entry.entry_id].recovery_task
        assert recovery_task is not None and not recovery_task.done()
        # Simulate reload transition NOT_LOADED -> SETUP_IN_PROGRESS -> LOADED with new live handler.
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
        new_handler = SimpleNamespace(_auth_refused=True, is_connected=True)
        entry.runtime_data = SimpleNamespace(gateway=new_handler)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        gate_reload.set()
        await hass.async_block_till_done()
        assert recovery_task.cancelled()
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    # Direct stale-handler check in _can_recover(): even if state stays LOADED while runtime_data.gateway
    # is replaced mid-probe, old handler's recovery task refuses to overwrite over new_handler.
    gate_swap = asyncio.Event()
    started_swap = asyncio.Event()

    async def _slow_probe_swap(host: str, _port: int) -> str:
        if host == OLD_HOST:
            return "dead"
        started_swap.set()
        await gate_swap.wait()
        return "ack"

    entry.runtime_data = SimpleNamespace(gateway=handler)
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
        patch(
            "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
            side_effect=_slow_probe_swap,
        ),
    ):
        cfd._stash_ssdp_host_candidate(
            hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
        )
        handler._on_ssdp_host_recovery_disconnect()
        await started_swap.wait()
        entry.runtime_data = SimpleNamespace(
            gateway=SimpleNamespace(_auth_refused=False, is_connected=True)
        )
        gate_swap.set()
        await hass.async_block_till_done()
        assert entry.data[CONF_HOST] == OLD_HOST
        schedule_reload.assert_not_called()

    entry.runtime_data = None
    handler.is_connected = True

    # Case C: handler already connected before task runs / already at candidate host / SETUP_IN_PROGRESS clears candidate.
    cfd._stash_ssdp_host_candidate(
        hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
    )
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    guard = hass.data[_DATA_SSDP_HOST_GUARDS][entry.entry_id]
    assert guard.handler_ref is None
    assert getattr(handler, "_on_ssdp_host_recovery_disconnect", None) is None
    entry.mock_state(hass, ConfigEntryState.LOADED)

    cfd._stash_ssdp_host_candidate(
        hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
    )
    handler._on_ssdp_host_recovery_disconnect()
    await hass.async_block_till_done()
    assert entry.data[CONF_HOST] == OLD_HOST

    handler.is_connected = False
    cfd._stash_ssdp_host_candidate(
        hass, entry, handler, OLD_HOST, f"http://{OLD_HOST}/scenMod.xml", MH201_UDN
    )
    handler._on_ssdp_host_recovery_disconnect()
    await hass.async_block_till_done()

    # Unrelated entry state change does not clear entry's guard.
    other_entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert entry.entry_id in hass.data[_DATA_SSDP_HOST_GUARDS]

    # Running recovery task cancelled cleanly on standalone unload / NOT_LOADED.
    gate2 = asyncio.Event()
    started2 = asyncio.Event()

    async def _slow_probe2(host: str, _port: int) -> str:
        if host == OLD_HOST:
            return "dead"
        started2.set()
        await gate2.wait()
        return "ack"

    with patch(
        "custom_components.myhome.config_flow_discovery._async_probe_ssdp_tcp",
        side_effect=_slow_probe2,
    ):
        cfd._stash_ssdp_host_candidate(
            hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
        )
        handler._on_ssdp_host_recovery_disconnect()
        await started2.wait()
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        await hass.async_block_till_done()
        assert entry.entry_id not in hass.data.get(_DATA_SSDP_HOST_GUARDS, {})

    # Entry in NOT_LOADED when recovery starts returns immediately; EVENT_HOMEASSISTANT_STOP cleans guard.
    cfd._stash_ssdp_host_candidate(
        hass, entry, handler, NEW_HOST, f"http://{NEW_HOST}/scenMod.xml", MH201_UDN
    )
    handler._on_ssdp_host_recovery_disconnect()
    await hass.async_block_till_done()
    assert entry.entry_id in hass.data[_DATA_SSDP_HOST_GUARDS]

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert entry.entry_id not in hass.data.get(_DATA_SSDP_HOST_GUARDS, {})


async def test_m16_setup_retry_rejects_spoofed_udn_records_cooldown_on_backfill_and_cleans_on_delete(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spoofed UDN in SETUP_RETRY never reloads; metadata backfill still engages 30s cooldown; delete cleans guard."""
    import custom_components.myhome.config_flow_discovery as cfd

    now = 7000.0
    monkeypatch.setattr(cfd.time, "monotonic", lambda: now)

    entry = _make_mh201_entry(
        hass,
        host=OLD_HOST,
        state=ConfigEntryState.SETUP_RETRY,
        ssdp_location=f"http://{OLD_HOST}/scenMod.xml",
        udn=None,
    )
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        # First same-host announcement backfills UDN, schedules 1 reload, AND records same-host cooldown.
        res_backfill = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(OLD_HOST, udn=MH201_UDN),
        )
        assert res_backfill["reason"] == "already_configured"
        assert entry.data[CONF_UDN] == MH201_UDN
        schedule_reload.assert_called_once_with(entry.entry_id)
        assert entry.entry_id in hass.data[_DATA_SSDP_HOST_GUARDS]

        # Past 2.0s burst window but inside 30.0s cooldown -> throttled with 0 extra reloads!
        now += cfd._SSDP_RETRY_BURST_COALESCE_S + 1.0
        res_throttled = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(OLD_HOST, udn=MH201_UDN),
        )
        assert res_throttled["reason"] == "already_configured"
        schedule_reload.assert_called_once_with(entry.entry_id)

        # Spoofed UDN in SETUP_RETRY is rejected even after cooldown expires.
        now += cfd._SSDP_SAME_HOST_RETRY_COOLDOWN_S + 1.0
        res_bad = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_SSDP},
            data=_mh201_service_info(OLD_HOST, udn="uuid:rotating-attacker"),
        )
        assert res_bad["reason"] == "already_configured"
        schedule_reload.assert_called_once_with(entry.entry_id)

    with patch("custom_components.myhome.async_remove_entry", return_value=None):
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.entry_id not in hass.data.get(_DATA_SSDP_HOST_GUARDS, {})
