"""Tests for BTicino F460 remote LAN unsupported-gateway warning and repair issue (#1080)."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from OWNd.message import OWNGatewayDiagnosticEvent, OWNGatewayEvent
from OWNd.profiles import F460Profile, GenericGatewayProfile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.config_flow import GatewayIdentity
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.gateway import (
    MyHOMEGatewayHandler,
    gateway_remote_blocked_whos,
    is_remote_tcp_host,
)
from custom_components.myhome.repairs import (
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
