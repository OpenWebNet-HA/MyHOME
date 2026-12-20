"""Tests for BTicino F460 remote LAN unsupported-gateway warning and repair issue (#1080)."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from OWNd.message import OWNGatewayDiagnosticEvent, OWNGatewayEvent
from OWNd.profiles import F460Profile, GenericGatewayProfile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.config_flow import GatewayIdentity, MyhomeConfigFlow
from custom_components.myhome.const import (
    CONF_AUTO_JOIN_STREAMING,
    CONF_BROADCAST_RESYNC,
    CONF_FIRMWARE,
    CONF_GENERATE_EVENTS,
    CONF_OWN_PASSWORD,
    CONF_REAPPLY_ACTUATOR_LOCKS,
    CONF_SSDP_LOCATION,
    CONF_TRANSITION_MODE,
    CONF_UDN,
    CONF_WORKER_COUNT,
    DEFAULT_AUTO_JOIN_STREAMING,
    DEFAULT_TRANSITION_MODE,
    DOMAIN,
    IDENTIFICATION_SSDP,
)
from custom_components.myhome.gateway import (
    MyHOMEGatewayHandler,
    gateway_remote_blocked_whos,
    is_remote_tcp_host,
)
from custom_components.myhome.identity import CodeReading, GatewayIdentityResolution
from custom_components.myhome.repairs import (
    ISSUE_GATEWAY_IDENTITY,
    ISSUE_UNSUPPORTED_GATEWAY,
    async_create_unsupported_gateway_issue,
    async_delete_unsupported_gateway_issue,
)


def test_is_remote_tcp_host_and_remote_blocked_whos() -> None:
    """Loopback hosts bypass BlockWho; LAN F460 (including brand-prefixed) returns blocked WHOs."""
    assert is_remote_tcp_host(None) is False
    assert is_remote_tcp_host("") is False
    assert is_remote_tcp_host("127.0.0.1") is False
    assert is_remote_tcp_host("::1") is False
    assert is_remote_tcp_host("[::1]") is False
    assert is_remote_tcp_host("localhost") is False
    assert is_remote_tcp_host("192.0.2.60") is True

    expected = (0, 1, 2, 4, 9, 14, 15, 18, 22, 29)
    assert gateway_remote_blocked_whos("F460", "192.0.2.60", "2.0.18") == expected
    assert (
        gateway_remote_blocked_whos(
            "F460", "192.0.2.60", "2.0.18", profile=F460Profile()
        )
        == expected
    )
    assert (
        gateway_remote_blocked_whos(
            "BTicino F460",
            "192.0.2.60",
            None,
            profile=GenericGatewayProfile(model_name="BTicino F460"),
        )
        == expected
    )
    assert gateway_remote_blocked_whos("F460", "127.0.0.1", "2.0.12") == ()
    assert gateway_remote_blocked_whos("F460", "[::1]", "2.0.12") == ()
    assert gateway_remote_blocked_whos("F461", "192.0.2.61", "2.0.11") == ()
    assert gateway_remote_blocked_whos("Generic", "192.0.2.99", None) == ()


async def _start_manual_flow(
    hass: HomeAssistant,
    *,
    address: str,
    serial: str = "00:03:50:f4:60:01",
    model_name: str = "MyHomeServer1",
    identity: GatewayIdentity,
) -> dict[str, object]:
    """Run manual config flow up to the step returned after test_connection succeeds."""
    with (
        patch("custom_components.myhome.config_flow.find_gateways", return_value=[]),
        patch("custom_components.myhome.config_flow.get_gateway", return_value=None),
        patch(
            "custom_components.myhome.config_flow.OWNSession.test_connection",
            return_value={"Success": True},
        ),
        patch(
            "custom_components.myhome.config_flow.identify_gateway",
            AsyncMock(return_value=identity),
        ),
        patch("custom_components.myhome.async_setup_entry", return_value=True),
    ):
        r1 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        r2 = await hass.config_entries.flow.async_configure(
            r1["flow_id"], {"serial": "00:00:00:00:00:00"}
        )
        r3 = await hass.config_entries.flow.async_configure(
            r2["flow_id"], {"address": address, "port": 20000}
        )
        assert r3["step_id"] == "custom_manual"
        result = await hass.config_entries.flow.async_configure(
            r3["flow_id"],
            {"serialNumber": serial, "modelName": model_name},
        )
        await hass.async_block_till_done()
    return dict(result)


@pytest.mark.asyncio
async def test_config_flow_f460_lan_warns_and_cancel_aborts(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Recognizing an F460 over LAN shows the warning menu; Cancel aborts without creating an entry."""
    caplog.set_level(logging.WARNING, logger="custom_components.myhome")
    result = await _start_manual_flow(
        hass,
        address="192.0.2.60",
        model_name="MyHomeServer1",
        identity=GatewayIdentity(None, "200", "132", False, "2.0.18"),
    )

    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "unsupported_gateway"
    assert result["menu_options"] == [
        "cancel_unsupported_gateway",
        "confirm_unsupported_gateway",
    ]
    placeholders = result["description_placeholders"]
    assert isinstance(placeholders, dict)
    assert placeholders["host"] == "192.0.2.60"
    assert placeholders["name"] == "F460"
    assert placeholders["firmware_info"] == " (firmware 2.0.18)"
    assert placeholders["blocked_whos"] == "0, 1, 2, 4, 9, 14, 15, 18, 22, 29"
    assert any(
        "Recognized F460 at 192.0.2.60:20000" in rec.message for rec in caplog.records
    )

    aborted = await hass.config_entries.flow.async_configure(
        str(result["flow_id"]),
        {"next_step_id": "cancel_unsupported_gateway"},
    )
    assert aborted["type"] == FlowResultType.ABORT
    assert aborted["reason"] == "unsupported_gateway"
    assert aborted["description_placeholders"] == {"name": "F460"}
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.asyncio
async def test_config_flow_f460_lan_confirm_creates_entry_standalone(
    hass: HomeAssistant,
) -> None:
    """Confirming past the LAN F460 warning creates the entry when no other gateway exists."""
    with patch("custom_components.myhome.async_setup_entry", return_value=True):
        result = await _start_manual_flow(
            hass,
            address="192.0.2.60",
            model_name="F460",
            identity=GatewayIdentity(None, "200", "132", False, None),
        )
        assert result["type"] == FlowResultType.MENU
        assert result["step_id"] == "unsupported_gateway"
        placeholders = result["description_placeholders"]
        assert isinstance(placeholders, dict)
        assert placeholders["firmware_info"] == ""

        created = await hass.config_entries.flow.async_configure(
            str(result["flow_id"]),
            {"next_step_id": "confirm_unsupported_gateway"},
        )
        await hass.async_block_till_done()

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["title"] == "F460 Gateway"
    assert created["data"]["name"] == "F460"


@pytest.mark.asyncio
async def test_config_flow_f460_lan_confirm_routes_to_bus_topology_when_primary_exists(
    hass: HomeAssistant,
) -> None:
    """Confirming past the LAN F460 warning still offers bus_topology when another gateway exists."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Gateway",
        data={
            "host": "192.0.2.61",
            "port": 20000,
            "mac": "00:03:50:f4:61:01",
            "name": "F461",
        },
        unique_id="00:03:50:f4:61:01",
    )
    existing.add_to_hass(hass)

    result = await _start_manual_flow(
        hass,
        address="192.0.2.60",
        serial="00:03:50:f4:60:02",
        model_name="F460",
        identity=GatewayIdentity(None, "200", "132", False, "2.0.18"),
    )
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "unsupported_gateway"

    next_step = await hass.config_entries.flow.async_configure(
        str(result["flow_id"]),
        {"next_step_id": "confirm_unsupported_gateway"},
    )
    assert next_step["type"] == FlowResultType.FORM
    assert next_step["step_id"] == "bus_topology"


@pytest.mark.asyncio
async def test_config_flow_f460_loopback_skips_unsupported_warning(
    hass: HomeAssistant,
) -> None:
    """Loopback 127.0.0.1 F460 connections bypass BlockWho and skip the warning menu."""
    result = await _start_manual_flow(
        hass,
        address="127.0.0.1",
        serial="00:03:50:f4:60:03",
        model_name="F460",
        identity=GatewayIdentity(None, "200", "132", False, "2.0.12"),
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "F460 Gateway"


@pytest.mark.asyncio
async def test_runtime_setup_and_inband_f460_repair_issue_lifecycle(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Setup and in-band WHO=1013 F460 detection raise, deduplicate, and clear the repair issue."""
    caplog.set_level(logging.WARNING, logger="custom_components.myhome")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F460 Gateway",
        data={
            "host": "192.0.2.60",
            "port": 20000,
            "mac": "00:03:50:f4:60:10",
            "name": "F460",
            "firmware": "2.0.18",
        },
        unique_id="00:03:50:f4:60:10",
    )
    entry.add_to_hass(hass)

    with (
        patch.object(
            MyHOMEGatewayHandler, "test", AsyncMock(return_value={"Success": True})
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

        issue_reg = ir.async_get(hass)
        issue_id = f"{ISSUE_UNSUPPORTED_GATEWAY}_{entry.entry_id}"
        issue = issue_reg.async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.severity == ir.IssueSeverity.ERROR
        assert issue.translation_key == ISSUE_UNSUPPORTED_GATEWAY
        assert issue.translation_placeholders == {
            "gateway": "F460 Gateway",
            "model": "F460",
            "blocked_whos": "0, 1, 2, 4, 9, 14, 15, 18, 22, 29",
        }
        assert (
            issue.learn_more_url
            == "https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#unsupported-gateway-blocks-lan-openwebnet-bticino-f460"
        )

        # Calling sync again keeps the repair without duplicating the WARNING log.
        handler: MyHOMEGatewayHandler = entry.runtime_data.gateway
        before_warnings = [
            rec for rec in caplog.records if "blocks remote LAN OpenWebNet traffic" in rec.message
        ]
        assert len(before_warnings) == 1
        handler.sync_remote_blocked_gateway_issue()
        after_warnings = [
            rec for rec in caplog.records if "blocks remote LAN OpenWebNet traffic" in rec.message
        ]
        assert len(after_warnings) == 1

        # Removing the entry cleans up the repair issue automatically.
        assert await hass.config_entries.async_remove(entry.entry_id) is not None
        await hass.async_block_till_done()
        assert issue_reg.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.asyncio
async def test_inband_who1013_correction_to_f460_raises_and_clears_repair(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """In-band WHO=1013 code 132 raises the F460 repair issue; switching to F461 or loopback clears it."""
    caplog.set_level(logging.WARNING, logger="custom_components.myhome")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="MyHomeServer1 Gateway",
        data={
            "host": "192.0.2.60",
            "port": 20000,
            "mac": "00:03:50:f4:60:20",
            "name": "MyHomeServer1",
        },
        unique_id="00:03:50:f4:60:20",
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)

    issue_reg = ir.async_get(hass)
    issue_id = f"{ISSUE_UNSUPPORTED_GATEWAY}_{entry.entry_id}"

    # Starts as MyHomeServer1 -> no unsupported-gateway repair.
    handler.sync_remote_blocked_gateway_issue()
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None

    # Receives WHO=13 200 + WHO=1013 132 -> resolves to F460 and raises the repair issue.
    handler._handle_gateway_diagnostics(OWNGatewayEvent.parse("*#13**15*200##"))
    handler._handle_gateway_identity_diagnostics(
        OWNGatewayDiagnosticEvent.parse("*#1013**1*132*15*5*0##")
    )
    assert handler.model == "F460"
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None
    assert any(
        "blocks remote LAN OpenWebNet traffic" in rec.message for rec in caplog.records
    )

    # Switching to loopback clears the issue and resets the once-warned guard.
    handler.gateway.address = "127.0.0.1"
    handler.sync_remote_blocked_gateway_issue()
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None
    assert handler._remote_blocked_warned is False

    # Returning to LAN re-raises the issue, then switching model to F461 clears it.
    handler.gateway.address = "192.0.2.60"
    handler.sync_remote_blocked_gateway_issue()
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None
    assert handler._remote_blocked_warned is True

    handler._handle_gateway_identity_diagnostics(
        OWNGatewayDiagnosticEvent.parse("*#1013**1*134*15*5*0##")
    )
    assert handler.model == "F461"
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None
    assert handler._remote_blocked_warned is False

    # Missing config_entry is a clean no-op.
    handler.config_entry = SimpleNamespace(entry_id=None)
    handler.sync_remote_blocked_gateway_issue()

    # Direct repairs helpers create and delete cleanly.
    async_create_unsupported_gateway_issue(
        hass, "direct_entry", "F460 Gateway", "F460", "0, 1, 2"
    )
    assert (
        issue_reg.async_get_issue(DOMAIN, f"{ISSUE_UNSUPPORTED_GATEWAY}_direct_entry")
        is not None
    )
    async_delete_unsupported_gateway_issue(hass, "direct_entry")
    assert (
        issue_reg.async_get_issue(DOMAIN, f"{ISSUE_UNSUPPORTED_GATEWAY}_direct_entry")
        is None
    )


def test_menu_titles_contain_no_intl_placeholders() -> None:
    """HA Frontend renderMenuHeader() does not pass description_placeholders to menu titles."""
    integration_dir = Path(__file__).resolve().parent.parent / "custom_components" / "myhome"
    files = [
        integration_dir / "strings.json",
        *(integration_dir / "translations" / f"{lang}.json" for lang in ("en", "fr", "it", "nl")),
    ]
    placeholder_re = re.compile(r"\{[^{}]+\}")

    def _iter_menu_steps(node: object, path: str = "") -> list[tuple[str, dict[str, object]]]:
        found: list[tuple[str, dict[str, object]]] = []
        if isinstance(node, dict):
            if "menu_options" in node:
                found.append((path, node))
            for key, value in node.items():
                found.extend(_iter_menu_steps(value, f"{path}.{key}" if path else str(key)))
        return found

    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        step = data["config"]["step"]["unsupported_gateway"]
        assert step["title"]
        assert not placeholder_re.search(step["title"]), f"{path}: menu title has placeholder"
        assert "{name}" in step["description"]
        assert "{name}" in data["config"]["abort"]["unsupported_gateway"]

        for step_path, menu_step in _iter_menu_steps(data):
            title = str(menu_step.get("title") or "")
            assert not placeholder_re.search(title), (
                f"{path} ({step_path}): menu title {title!r} must not contain placeholders"
            )


@pytest.mark.asyncio
async def test_config_flow_f460_firmware_placeholders_ignored(
    hass: HomeAssistant,
) -> None:
    """Placeholder firmware values ('unknown', 'none', 'null') must not render '(firmware unknown)'."""
    result = await _start_manual_flow(
        hass,
        address="192.0.2.60",
        serial="00:03:50:f4:60:04",
        model_name="F460",
        identity=GatewayIdentity(None, "200", "132", False, "unknown"),
    )
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "unsupported_gateway"
    placeholders = result["description_placeholders"]
    assert isinstance(placeholders, dict)
    assert placeholders["firmware_info"] == ""

    # Confirming setup must not persist the 'unknown' placeholder into entry.data.
    with patch("custom_components.myhome.async_setup_entry", return_value=True):
        created = await hass.config_entries.flow.async_configure(
            str(result["flow_id"]),
            {"next_step_id": "confirm_unsupported_gateway"},
        )
        await hass.async_block_till_done()
    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["data"][CONF_FIRMWARE] is None

    # When entry data holds a placeholder ('unknown'), fall back to gateway_handler.firmware.
    flow = MyhomeConfigFlow()
    flow.hass = hass
    flow.gateway_handler = SimpleNamespace(firmware="2.0.18", profile=F460Profile())
    flow._pending_entry = (
        "F460 Gateway",
        {"host": "192.0.2.60", "name": "F460", CONF_FIRMWARE: "unknown"},
        {},
    )
    menu = await flow.async_step_unsupported_gateway()
    assert menu["description_placeholders"]["firmware_info"] == " (firmware 2.0.18)"

    # When both entry data and gateway_handler hold placeholders, omit firmware_info.
    flow.gateway_handler = SimpleNamespace(firmware="null", profile=F460Profile())
    flow._pending_entry = (
        "F460 Gateway",
        {"host": "192.0.2.60", "name": "F460", CONF_FIRMWARE: "none"},
        {},
    )
    menu_none = await flow.async_step_unsupported_gateway()
    assert menu_none["description_placeholders"]["firmware_info"] == ""


@pytest.mark.asyncio
async def test_stale_f460_repair_cleared_before_early_setup_failure(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Switching away from F460 clears a stale ERROR repair even if reload fails auth or times out."""
    caplog.set_level(logging.WARNING, logger="custom_components.myhome")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F460 Gateway",
        data={
            "host": "192.0.2.60",
            "port": 20000,
            "mac": "00:03:50:f4:60:30",
            "name": "F460",
            "firmware": "2.0.18",
        },
        unique_id="00:03:50:f4:60:30",
    )
    entry.add_to_hass(hass)
    issue_reg = ir.async_get(hass)
    issue_id = f"{ISSUE_UNSUPPORTED_GATEWAY}_{entry.entry_id}"

    # 1. Still LAN F460, unreachable -> ConfigEntryNotReady preserves existing repair without re-logging.
    async_create_unsupported_gateway_issue(
        hass, entry.entry_id, "F460 Gateway", "F460", "0, 1, 2, 4, 9, 14, 15, 18, 22, 29"
    )
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None
    caplog.clear()
    with patch.object(
        MyHOMEGatewayHandler, "test", AsyncMock(side_effect=TimeoutError("offline"))
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is False
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None
    assert not any(
        "blocks remote LAN OpenWebNet traffic" in rec.message for rec in caplog.records
    )

    # 2. User switches model to F461, but replacement unit rejects old password -> ConfigEntryAuthFailed.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "name": "F461"}, title="F461 Gateway"
    )
    with patch.object(
        MyHOMEGatewayHandler,
        "test",
        AsyncMock(return_value={"Success": False, "Message": "password_error"}),
    ):
        assert await hass.config_entries.async_reload(entry.entry_id) is False
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None

    # 3. Re-seed F460 LAN repair, then switch host to loopback while unreachable -> ConfigEntryNotReady.
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, "name": "F460", "host": "127.0.0.1"},
        title="F460 Gateway",
    )
    async_create_unsupported_gateway_issue(
        hass, entry.entry_id, "F460 Gateway", "F460", "0, 1, 2, 4, 9, 14, 15, 18, 22, 29"
    )
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None
    with patch.object(
        MyHOMEGatewayHandler, "test", AsyncMock(side_effect=TimeoutError("offline"))
    ):
        assert await hass.config_entries.async_reload(entry.entry_id) is False
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.asyncio
async def test_ssdp_entry_reconfigured_to_f460_raises_and_clears_unsupported_repair(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An SSDP entry repointed to an F460 via Reconfigure raises unsupported_gateway_remote_blocked."""
    caplog.set_level(logging.WARNING, logger="custom_components.myhome")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="MyHomeServer1 Gateway",
        data={
            "host": "192.0.2.50",
            "port": 20000,
            "mac": "00:03:50:f4:60:40",
            "name": "MyHomeServer1",
            CONF_SSDP_LOCATION: "http://192.0.2.50:49152/description.xml",
            CONF_UDN: "uuid:myhomeserver1-original",
        },
        unique_id="00:03:50:f4:60:40",
    )
    entry.add_to_hass(hass)

    # Reconfigure preserves SSDP metadata (ssdp_location / udn) while pointing at the F460 IP.
    with patch("custom_components.myhome.async_setup_entry", return_value=True):
        init_res = await entry.start_reconfigure_flow(hass)
        assert init_res["type"] == FlowResultType.FORM
        assert init_res["step_id"] == "reconfigure"
        done_res = await hass.config_entries.flow.async_configure(
            init_res["flow_id"],
            {"host": "192.0.2.60", "port": 20000, "password": ""},
        )
        await hass.async_block_till_done()
    assert done_res["type"] == FlowResultType.ABORT
    assert done_res["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "192.0.2.60"
    assert entry.data[CONF_SSDP_LOCATION] == "http://192.0.2.50:49152/description.xml"
    assert entry.data[CONF_UDN] == "uuid:myhomeserver1-original"

    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    assert handler.identification_source == IDENTIFICATION_SSDP

    issue_reg = ir.async_get(hass)
    unsupported_id = f"{ISSUE_UNSUPPORTED_GATEWAY}_{entry.entry_id}"
    mismatch_id = f"{ISSUE_GATEWAY_IDENTITY}_{entry.entry_id}"

    # F460 reports WHO=13 200 + WHO=1013 OBJECT_MODEL 132 -> SSDP keeps MyHomeServer1,
    # records certain F460 conflict, and raises BOTH mismatch and unsupported_gateway repairs.
    caplog.clear()
    handler._handle_gateway_diagnostics(OWNGatewayEvent.parse("*#13**15*200##"))
    handler._handle_gateway_identity_diagnostics(
        OWNGatewayDiagnosticEvent.parse("*#1013**1*132*15*5*0##")
    )
    assert handler.model == "MyHomeServer1"
    assert issue_reg.async_get_issue(DOMAIN, mismatch_id) is not None
    unsupported = issue_reg.async_get_issue(DOMAIN, unsupported_id)
    assert unsupported is not None
    assert unsupported.severity == ir.IssueSeverity.ERROR
    assert unsupported.translation_placeholders == {
        "gateway": "MyHomeServer1 Gateway",
        "model": "F460",
        "blocked_whos": "0, 1, 2, 4, 9, 14, 15, 18, 22, 29",
    }
    warn_lines = [
        rec.message
        for rec in caplog.records
        if "Gateway model `F460` blocks remote LAN OpenWebNet traffic" in rec.message
    ]
    assert len(warn_lines) == 1

    # Re-syncing does not duplicate the warning.
    handler.sync_remote_blocked_gateway_issue()
    assert (
        len(
            [
                rec
                for rec in caplog.records
                if "Gateway model `F460` blocks remote LAN OpenWebNet traffic" in rec.message
            ]
        )
        == 1
    )

    # Switching to loopback clears the conflict-triggered repair issue too.
    handler.gateway.address = "127.0.0.1"
    handler.sync_remote_blocked_gateway_issue()
    assert issue_reg.async_get_issue(DOMAIN, unsupported_id) is None
    assert handler._remote_blocked_warned is False

    # Back on LAN: re-raises, then resolving the conflict to MyHomeServer1 (67) clears it.
    handler.gateway.address = "192.0.2.60"
    handler.sync_remote_blocked_gateway_issue()
    assert issue_reg.async_get_issue(DOMAIN, unsupported_id) is not None

    handler._handle_gateway_identity_diagnostics(
        OWNGatewayDiagnosticEvent.parse("*#1013**1*67*15*5*0##")
    )
    assert issue_reg.async_get_issue(DOMAIN, mismatch_id) is None
    assert issue_reg.async_get_issue(DOMAIN, unsupported_id) is None
    assert handler._remote_blocked_warned is False

    # An uncertain (field-evidence) conflict reading must NOT raise the unsupported repair.
    handler._identity_resolution = GatewayIdentityResolution(
        model="MyHomeServer1",
        source=IDENTIFICATION_SSDP,
        conflict="uncertain conflict",
        conflict_reading=CodeReading(
            label="WHO=1013 OBJECT_MODEL",
            code="132",
            raw="1013-1-132",
            models=("F460",),
            basis="field evidence",
            certain=False,
            shared=False,
        ),
    )
    handler.sync_remote_blocked_gateway_issue()
    assert issue_reg.async_get_issue(DOMAIN, unsupported_id) is None


@pytest.mark.asyncio
async def test_options_and_reconfigure_clear_stale_f460_repair_including_disabled_entries(
    hass: HomeAssistant,
) -> None:
    """OptionsFlow and Reconfigure clear stale F460 repairs without relying on async_setup_entry."""

    def _options_payload(
        *, model: str, address: str, password: str | None = None
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": model,
            "address": address,
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BROADCAST_RESYNC: True,
            CONF_REAPPLY_ACTUATOR_LOCKS: False,
            CONF_TRANSITION_MODE: DEFAULT_TRANSITION_MODE,
            CONF_AUTO_JOIN_STREAMING: DEFAULT_AUTO_JOIN_STREAMING,
        }
        if password is not None:
            payload[CONF_OWN_PASSWORD] = password
        return payload

    issue_reg = ir.async_get(hass)

    # 1. Active F460 entry switched to F461 via OptionsFlow while replacement fails auth -> cleared.
    active = MockConfigEntry(
        domain=DOMAIN,
        title="F460 Gateway",
        data={
            "host": "192.0.2.60",
            "port": 20000,
            "mac": "00:03:50:f4:60:51",
            "name": "F460",
            CONF_FIRMWARE: "2.0.18",
        },
        options={CONF_WORKER_COUNT: 1},
        unique_id="00:03:50:f4:60:51",
    )
    active.add_to_hass(hass)
    active_issue_id = f"{ISSUE_UNSUPPORTED_GATEWAY}_{active.entry_id}"
    with (
        patch.object(MyHOMEGatewayHandler, "test", AsyncMock(return_value={"Success": True})),
        patch.object(MyHOMEGatewayHandler, "listening_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(active.entry_id) is True
        await hass.async_block_till_done()
    assert issue_reg.async_get_issue(DOMAIN, active_issue_id) is not None

    with patch.object(
        MyHOMEGatewayHandler,
        "test",
        AsyncMock(return_value={"Success": False, "Message": "password_error"}),
    ):
        opt0 = await hass.config_entries.options.async_init(active.entry_id)
        opt1 = await hass.config_entries.options.async_configure(
            opt0["flow_id"], {"next_step_id": "user"}
        )
        opt2 = await hass.config_entries.options.async_configure(
            opt1["flow_id"],
            _options_payload(model="F461", address="192.0.2.60"),
        )
        await hass.async_block_till_done()
    assert opt2["type"] == FlowResultType.CREATE_ENTRY
    assert active.state is ConfigEntryState.SETUP_ERROR
    assert issue_reg.async_get_issue(DOMAIN, active_issue_id) is None

    # 2. Enabled F460 entry with async_setup_entry mocked out (proves the flow handlers
    #    themselves preserve/clear the repair even when setup never runs on HA >= 2027.1):
    #    - Reconfigure keeping LAN F460 preserves repair; switching to loopback clears it.
    #    - OptionsFlow keeping LAN F460 preserves repair; switching model to F461 clears it.
    enabled = MockConfigEntry(
        domain=DOMAIN,
        title="F460 Gateway",
        data={
            "host": "192.0.2.60",
            "port": 20000,
            "mac": "00:03:50:f4:60:53",
            "name": "F460",
            CONF_FIRMWARE: "2.0.18",
        },
        options={CONF_WORKER_COUNT: 1},
        unique_id="00:03:50:f4:60:53",
    )
    enabled.add_to_hass(hass)
    enabled_issue_id = f"{ISSUE_UNSUPPORTED_GATEWAY}_{enabled.entry_id}"
    async_create_unsupported_gateway_issue(
        hass, enabled.entry_id, "F460 Gateway", "F460", "0, 1, 2, 4, 9, 14, 15, 18, 22, 29"
    )

    with patch("custom_components.myhome.async_setup_entry", AsyncMock(return_value=True)):
        en_rec1 = await enabled.start_reconfigure_flow(hass)
        en_rec_lan = await hass.config_entries.flow.async_configure(
            en_rec1["flow_id"], {"host": "192.0.2.60", "port": 20000, "password": "12345"}
        )
        await hass.async_block_till_done()
        assert en_rec_lan["type"] == FlowResultType.ABORT
        assert en_rec_lan["reason"] == "reconfigure_successful"
        assert issue_reg.async_get_issue(DOMAIN, enabled_issue_id) is not None

        en_rec2 = await enabled.start_reconfigure_flow(hass)
        en_rec_loopback = await hass.config_entries.flow.async_configure(
            en_rec2["flow_id"], {"host": "127.0.0.1", "port": 20000, "password": "12345"}
        )
        await hass.async_block_till_done()
        assert en_rec_loopback["type"] == FlowResultType.ABORT
        assert en_rec_loopback["reason"] == "reconfigure_successful"
        assert issue_reg.async_get_issue(DOMAIN, enabled_issue_id) is None

        hass.config_entries.async_update_entry(
            enabled, data={**enabled.data, "host": "192.0.2.60"}
        )
        async_create_unsupported_gateway_issue(
            hass, enabled.entry_id, "F460 Gateway", "F460", "0, 1, 2, 4, 9, 14, 15, 18, 22, 29"
        )

        en_opt_lan0 = await hass.config_entries.options.async_init(enabled.entry_id)
        en_opt_lan1 = await hass.config_entries.options.async_configure(
            en_opt_lan0["flow_id"], {"next_step_id": "user"}
        )
        en_opt_lan2 = await hass.config_entries.options.async_configure(
            en_opt_lan1["flow_id"],
            _options_payload(model="F460", address="192.0.2.60", password="54321"),
        )
        await hass.async_block_till_done()
        assert en_opt_lan2["type"] == FlowResultType.CREATE_ENTRY
        assert issue_reg.async_get_issue(DOMAIN, enabled_issue_id) is not None

        en_opt_f461_0 = await hass.config_entries.options.async_init(enabled.entry_id)
        en_opt_f461_1 = await hass.config_entries.options.async_configure(
            en_opt_f461_0["flow_id"], {"next_step_id": "user"}
        )
        en_opt_f461_2 = await hass.config_entries.options.async_configure(
            en_opt_f461_1["flow_id"],
            _options_payload(model="F461", address="192.0.2.60", password="54321"),
        )
        await hass.async_block_till_done()
        assert en_opt_f461_2["type"] == FlowResultType.CREATE_ENTRY
        assert issue_reg.async_get_issue(DOMAIN, enabled_issue_id) is None

    # 3. Disabled F460 entry:
    #    - On HA >= 2027.1 (home-assistant/core#198584), core aborts reconfigure and
    #      options flows on disabled entries with reason="entry_disabled".
    #    - On HA < 2027.1, core permits both flows while async_reload skips
    #      async_setup_entry; verify the flow handlers preserve/clear the repair.
    disabled = MockConfigEntry(
        domain=DOMAIN,
        title="F460 Gateway",
        data={
            "host": "192.0.2.60",
            "port": 20000,
            "mac": "00:03:50:f4:60:52",
            "name": "F460",
            CONF_FIRMWARE: "2.0.18",
        },
        options={CONF_WORKER_COUNT: 1},
        unique_id="00:03:50:f4:60:52",
        disabled_by=ConfigEntryDisabler.USER,
    )
    disabled.add_to_hass(hass)
    disabled_issue_id = f"{ISSUE_UNSUPPORTED_GATEWAY}_{disabled.entry_id}"
    async_create_unsupported_gateway_issue(
        hass, disabled.entry_id, "F460 Gateway", "F460", "0, 1, 2, 4, 9, 14, 15, 18, 22, 29"
    )

    rec1 = await disabled.start_reconfigure_flow(hass)
    if (
        rec1["type"] == FlowResultType.ABORT
        and rec1.get("reason") == "entry_disabled"
        and rec1.get("translation_domain") == HOMEASSISTANT_DOMAIN
    ):
        assert issue_reg.async_get_issue(DOMAIN, disabled_issue_id) is not None
        opt_disabled = await hass.config_entries.options.async_init(disabled.entry_id)
        assert opt_disabled["type"] == FlowResultType.ABORT
        assert opt_disabled.get("reason") == "entry_disabled"
        assert opt_disabled.get("translation_domain") == HOMEASSISTANT_DOMAIN
        assert issue_reg.async_get_issue(DOMAIN, disabled_issue_id) is not None
        return

    assert rec1["type"] == FlowResultType.FORM
    rec_lan = await hass.config_entries.flow.async_configure(
        rec1["flow_id"], {"host": "192.0.2.60", "port": 20000, "password": "12345"}
    )
    await hass.async_block_till_done()
    assert rec_lan["type"] == FlowResultType.ABORT
    assert rec_lan["reason"] == "reconfigure_successful"
    assert issue_reg.async_get_issue(DOMAIN, disabled_issue_id) is not None

    rec2 = await disabled.start_reconfigure_flow(hass)
    rec_loopback = await hass.config_entries.flow.async_configure(
        rec2["flow_id"], {"host": "127.0.0.1", "port": 20000, "password": "12345"}
    )
    await hass.async_block_till_done()
    assert rec_loopback["type"] == FlowResultType.ABORT
    assert rec_loopback["reason"] == "reconfigure_successful"
    assert issue_reg.async_get_issue(DOMAIN, disabled_issue_id) is None

    # Restore LAN F460 + repair on disabled entry, then test OptionsFlow preserve vs clear.
    hass.config_entries.async_update_entry(
        disabled, data={**disabled.data, "host": "192.0.2.60"}
    )
    async_create_unsupported_gateway_issue(
        hass, disabled.entry_id, "F460 Gateway", "F460", "0, 1, 2, 4, 9, 14, 15, 18, 22, 29"
    )

    opt_lan0 = await hass.config_entries.options.async_init(disabled.entry_id)
    opt_lan1 = await hass.config_entries.options.async_configure(
        opt_lan0["flow_id"], {"next_step_id": "user"}
    )
    opt_lan2 = await hass.config_entries.options.async_configure(
        opt_lan1["flow_id"],
        _options_payload(model="F460", address="192.0.2.60", password="54321"),
    )
    await hass.async_block_till_done()
    assert opt_lan2["type"] == FlowResultType.CREATE_ENTRY
    assert issue_reg.async_get_issue(DOMAIN, disabled_issue_id) is not None

    opt_f461_0 = await hass.config_entries.options.async_init(disabled.entry_id)
    opt_f461_1 = await hass.config_entries.options.async_configure(
        opt_f461_0["flow_id"], {"next_step_id": "user"}
    )
    opt_f461_2 = await hass.config_entries.options.async_configure(
        opt_f461_1["flow_id"],
        _options_payload(model="F461", address="192.0.2.60", password="54321"),
    )
    await hass.async_block_till_done()
    assert opt_f461_2["type"] == FlowResultType.CREATE_ENTRY
    assert issue_reg.async_get_issue(DOMAIN, disabled_issue_id) is None
