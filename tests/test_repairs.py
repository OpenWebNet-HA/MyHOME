"""Test repair issues management for MyHOME integration."""
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.myhome.const import DOMAIN
from custom_components.myhome.repairs import (
    ISSUE_BUS_COLLISION,
    ISSUE_GATEWAY_AUTH,
    async_create_auth_issue,
    async_create_collision_issue,
    async_create_legacy_yaml_parse_error_issue,
    async_delete_auth_issue,
    async_delete_collision_issue,
)


async def test_legacy_yaml_error_details(hass: HomeAssistant) -> None:
    """Keep the useful part of a parser message without exposing credentials."""
    registry = ir.async_get(hass)
    issue_id = "legacy_yaml_parse_error_entry"
    path = "/config/myhome.yaml"
    async_create_legacy_yaml_parse_error_issue(
        hass, "entry", "F454", path, " \n line \t 32:  \n " + "x" * 500
    )
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_key == "legacy_yaml_parse_error"
    assert issue.learn_more_url == (
        "https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#legacy-yaml-load-error"
    )
    assert issue.translation_placeholders == {
        "gateway": "F454", "path": path, "error": "line 32: " + "x" * 390 + "…",
    }

    for detail in (
        "password: supersecret",
        "'PASSWORD': 'super secret'",
        "password: |\n  super\n  secret",
        "invalid option @ data['password']. Got 'supersecret'",
    ):
        async_create_legacy_yaml_parse_error_issue(hass, "entry", "F454", path, f"line 2: {detail}")
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert "secret" not in issue.translation_placeholders["error"]
        assert "[redacted]" in issue.translation_placeholders["error"]


async def test_legacy_yaml_error_markdown_code_fence_safety(hass: HomeAssistant) -> None:
    """Preserve PyYAML angle-bracket tokens verbatim and prevent backtick fence breakouts."""
    registry = ir.async_get(hass)
    issue_id = "legacy_yaml_parse_error_entry"
    path = "/config/myhome.yaml"

    # PyYAML tokens like <block end> / '<stream end>' must be kept intact for code-block rendering.
    pyyaml_err = "while parsing a block mapping: expected <block end>, but found '<stream end>'"
    async_create_legacy_yaml_parse_error_issue(hass, "entry", "F454", path, pyyaml_err)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders["error"] == pyyaml_err

    # Runs of 3+ backticks must be neutralized so they cannot close the Markdown fence,
    # while single and double backticks remain intact.
    async_create_legacy_yaml_parse_error_issue(
        hass, "entry", "F454", path, "bad `key` and ``val`` near ``` and ```` markers"
    )
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders["error"] == "bad `key` and ``val`` near ''' and ''' markers"
    assert "```" not in issue.translation_placeholders["error"]

    # Backtick runs straddling the 400-char cap and mixed with secrets must remain safe.
    async_create_legacy_yaml_parse_error_issue(
        hass, "entry", "F454", path, "a" * 397 + "```" + "b" * 20
    )
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert len(issue.translation_placeholders["error"]) == 400
    assert "```" not in issue.translation_placeholders["error"]
    assert issue.translation_placeholders["error"].endswith("''…")

    async_create_legacy_yaml_parse_error_issue(
        hass, "entry", "F454", path, "near ``` token: supersecret"
    )
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert "```" not in issue.translation_placeholders["error"]
    assert "supersecret" not in issue.translation_placeholders["error"]
    assert "[redacted]" in issue.translation_placeholders["error"]


async def test_auth_repair_issue_lifecycle(hass: HomeAssistant) -> None:
    """Test creating and deleting an authentication repair issue."""
    issue_registry = ir.async_get(hass)
    entry_id = "test_entry_123"
    issue_id = f"{ISSUE_GATEWAY_AUTH}_{entry_id}"

    # Initially no issue
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    # Create auth issue
    async_create_auth_issue(hass, entry_id, "TestGateway")
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.domain == DOMAIN
    assert issue.issue_id == issue_id
    assert issue.severity == ir.IssueSeverity.ERROR

    # Delete auth issue
    async_delete_auth_issue(hass, entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_collision_repair_issue_lifecycle(hass: HomeAssistant) -> None:
    """Test creating and deleting a bus collision repair issue."""
    issue_registry = ir.async_get(hass)
    entry_id = "test_entry_456"
    issue_id = f"{ISSUE_BUS_COLLISION}_{entry_id}"

    # Initially no issue
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    # Create collision issue
    async_create_collision_issue(hass, entry_id, 42)
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.domain == DOMAIN
    assert issue.issue_id == issue_id
    assert issue.severity == ir.IssueSeverity.WARNING

    # Delete collision issue
    async_delete_collision_issue(hass, entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_identity_repair_issues_lifecycle(hass: HomeAssistant) -> None:
    """Identity mismatch (ask) and identity corrected (inform) issues are created with their placeholders."""
    from custom_components.myhome.repairs import (
        ISSUE_GATEWAY_IDENTITY,
        ISSUE_GATEWAY_IDENTITY_CORRECTED,
        async_create_identity_corrected_issue,
        async_create_identity_issue,
        async_delete_identity_issue,
    )

    issue_registry = ir.async_get(hass)
    entry_id = "entry_identity"

    async_create_identity_issue(hass, entry_id, "F454", "MyHomeServer1", "200", "manual", False)
    issue = issue_registry.async_get_issue(DOMAIN, f"{ISSUE_GATEWAY_IDENTITY}_{entry_id}")
    assert issue is not None and issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_placeholders["reported"] == "MyHomeServer1"
    assert issue.translation_placeholders["basis"].startswith("field evidence")

    async_create_identity_issue(hass, entry_id, "F454", "MH200", "4", "ssdp", True)
    issue = issue_registry.async_get_issue(DOMAIN, f"{ISSUE_GATEWAY_IDENTITY}_{entry_id}")
    assert issue.translation_placeholders["basis"] == "the OpenWebNet specification"

    async_delete_identity_issue(hass, entry_id)
    assert issue_registry.async_get_issue(DOMAIN, f"{ISSUE_GATEWAY_IDENTITY}_{entry_id}") is None

    async_create_identity_corrected_issue(hass, entry_id, "F454", "F452", "6")
    issue = issue_registry.async_get_issue(DOMAIN, f"{ISSUE_GATEWAY_IDENTITY_CORRECTED}_{entry_id}")
    assert issue is not None
    assert issue.translation_placeholders == {"previous": "F454", "corrected": "F452", "code": "6"}


async def test_unknown_model_issues_lifecycle(hass: HomeAssistant) -> None:
    """Test the unknown model repair issue lifecycle."""
    from custom_components.myhome.repairs import (
        ISSUE_UNKNOWN_GATEWAY_MODEL,
        async_create_unknown_model_issue,
        async_delete_unknown_model_issue,
    )

    issue_registry = ir.async_get(hass)
    entry_id = "entry_unknown"

    async_create_unknown_model_issue(hass, entry_id, "999")
    issue = issue_registry.async_get_issue(DOMAIN, f"{ISSUE_UNKNOWN_GATEWAY_MODEL}_{entry_id}")
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_UNKNOWN_GATEWAY_MODEL
    assert issue.translation_placeholders["code"] == "999"
    assert not issue.is_fixable
    assert issue.learn_more_url == "https://github.com/OpenWebNet-HA/MyHOME/issues/new?template=device_request.yml"

    async_delete_unknown_model_issue(hass, entry_id)
    assert issue_registry.async_get_issue(DOMAIN, f"{ISSUE_UNKNOWN_GATEWAY_MODEL}_{entry_id}") is None


async def test_unconfigured_timezone_issues_lifecycle(hass: HomeAssistant) -> None:
    """Test the unconfigured timezone repair issue lifecycle."""
    from custom_components.myhome.repairs import (
        ISSUE_UNCONFIGURED_TIMEZONE,
        async_create_unconfigured_timezone_issue,
        async_delete_unconfigured_timezone_issue,
    )

    issue_registry = ir.async_get(hass)
    entry_id = "entry_tz"

    async_create_unconfigured_timezone_issue(hass, entry_id, "Mock Gateway")
    issue = issue_registry.async_get_issue(DOMAIN, f"{ISSUE_UNCONFIGURED_TIMEZONE}_{entry_id}")
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_UNCONFIGURED_TIMEZONE
    assert not issue.is_fixable
    assert issue.translation_placeholders == {"gateway": "Mock Gateway"}
    assert (
        issue.learn_more_url
        == "https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#unconfigured-timezone"
    )

    async_delete_unconfigured_timezone_issue(hass, entry_id)
    assert issue_registry.async_get_issue(DOMAIN, f"{ISSUE_UNCONFIGURED_TIMEZONE}_{entry_id}") is None


async def test_incompatible_decoder_issue_lifecycle(hass: HomeAssistant) -> None:
    """Test the incompatible decoder repair issue lifecycle."""
    from custom_components.myhome.repairs import (
        ISSUE_INCOMPATIBLE_DECODER,
        async_create_incompatible_decoder_issue,
        async_delete_incompatible_decoder_issue,
    )

    issue_registry = ir.async_get(hass)
    entry_id = "entry_dec"
    decoder_id = "media_player.cambridge_cxn"

    async_create_incompatible_decoder_issue(hass, entry_id, decoder_id, "cambridge_audio")
    slug_id = decoder_id.replace(".", "_")
    issue_id = f"{ISSUE_INCOMPATIBLE_DECODER}_{entry_id}_{slug_id}"
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_INCOMPATIBLE_DECODER
    assert issue.is_fixable
    assert issue.translation_placeholders == {"decoder": decoder_id, "platform": "cambridge_audio"}
    assert (
        issue.learn_more_url
        == "https://openwebnet-ha.github.io/MyHOME/latest/configuration/use_cases/#music-assistant"
    )

    async_delete_incompatible_decoder_issue(hass, entry_id, decoder_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.asyncio
async def test_incompatible_decoder_repair_flow_confirm(hass: HomeAssistant) -> None:
    """Test the repair flow adopts DLNA DMR companion when present."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import CONF_DECODER_ENTITY
    from custom_components.myhome.repairs import async_create_fix_flow

    cam_entry = MockConfigEntry(domain="cambridge_audio")
    cam_entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    device = dev_reg.async_get_or_create(
        config_entry_id=cam_entry.entry_id,
        identifiers={("cambridge_audio", "cxn_id")},
    )
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cxn_id", device_id=device.id, suggested_object_id="streamer"
    )
    ent_reg.async_get_or_create(
        "media_player", "dlna_dmr", "cxn_dlna_id", device_id=device.id, suggested_object_id="streamer_dlna"
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="MyHome Gateway",
        options={CONF_DECODER_ENTITY.format(1): "media_player.streamer"},
    )
    entry.add_to_hass(hass)

    flow = await async_create_fix_flow(
        hass,
        "incompatible_decoder_platform_test_gw",
        {"entry_id": entry.entry_id, "decoder_id": "media_player.streamer", "platform": "cambridge_audio"},
    )
    result = await flow.async_step_init()
    assert result["type"] == "form"
    assert result["step_id"] == "confirm_companion"
    assert result["description_placeholders"]["companion"] == "media_player.streamer_dlna"

    # User confirms the fix
    fix_result = await flow.async_step_confirm_companion(user_input={})
    assert fix_result["type"] == "create_entry"

    # Verify options entry was NOT modified
    assert entry.options[CONF_DECODER_ENTITY.format(1)] == "media_player.streamer"


@pytest.mark.asyncio
async def test_incompatible_decoder_repair_flow_missing_companion(hass: HomeAssistant) -> None:
    """Test the repair flow shows missing instructions when no DLNA companion is found."""
    from custom_components.myhome.repairs import async_create_fix_flow

    flow = await async_create_fix_flow(
        hass,
        "incompatible_decoder_platform_test_gw",
        {"entry_id": "mock_entry", "decoder_id": "media_player.unknown", "platform": "cambridge_audio"},
    )
    result = await flow.async_step_init()
    assert result["type"] == "form"
    assert result["step_id"] == "missing_companion"

    # Submitting without DLNA configured aborts with companion_still_missing
    abort_result = await flow.async_step_missing_companion(user_input={})
    assert abort_result["type"] == "abort"
    assert abort_result["reason"] == "companion_still_missing"

    # Retrying when companion is now discovered transitions to confirm_companion
    with patch(
        "custom_components.myhome.decoder_companion.async_find_streaming_companion",
        return_value="media_player.found_dlna",
    ):
        retry_result = await flow.async_step_missing_companion(user_input={})
        assert retry_result["type"] == "form"
        assert retry_result["step_id"] == "confirm_companion"


@pytest.mark.asyncio
async def test_create_fix_flow_fallback_confirm(hass: HomeAssistant) -> None:
    """Test creating fix flow for non-decoder issue falls back to ConfirmRepairFlow."""
    from homeassistant.components.repairs import ConfirmRepairFlow

    from custom_components.myhome.repairs import async_create_fix_flow

    flow = await async_create_fix_flow(hass, "other_generic_issue", None)
    assert isinstance(flow, ConfirmRepairFlow)
    assert flow.hass is hass


@pytest.mark.asyncio
async def test_prune_incompatible_decoder_issues(hass: HomeAssistant) -> None:
    """Test pruning incompatible decoder issues for decoders no longer configured."""
    from custom_components.myhome.repairs import (
        async_create_incompatible_decoder_issue,
        async_prune_incompatible_decoder_issues,
    )
    issue_registry = ir.async_get(hass)
    entry_id = "test_entry_prune"

    # Create issues for decoder_1 and decoder_2
    async_create_incompatible_decoder_issue(
        hass, entry_id, "media_player.dec1", "cambridge_audio"
    )
    async_create_incompatible_decoder_issue(
        hass, entry_id, "media_player.dec2", "cambridge_audio"
    )

    issue1_id = f"incompatible_decoder_platform_{entry_id}_media_player_dec1"
    issue2_id = f"incompatible_decoder_platform_{entry_id}_media_player_dec2"
    assert issue_registry.async_get_issue(DOMAIN, issue1_id) is not None
    assert issue_registry.async_get_issue(DOMAIN, issue2_id) is not None

    # Prune keeping only dec1
    async_prune_incompatible_decoder_issues(hass, entry_id, ["media_player.dec1"])
    assert issue_registry.async_get_issue(DOMAIN, issue1_id) is not None
    assert issue_registry.async_get_issue(DOMAIN, issue2_id) is None


@pytest.mark.asyncio
async def test_shared_bus_repair_flow(hass: HomeAssistant) -> None:
    """Test automated resolution of shared bus repair issue applies recommended topology."""
    from unittest.mock import AsyncMock, patch

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        TOPOLOGY_SHARED,
    )
    from custom_components.myhome.repairs import (
        async_create_fix_flow,
        async_create_shared_bus_issue,
    )
    from custom_components.myhome.topology import gateway_supported_whos

    pri_entry = MockConfigEntry(
        domain=DOMAIN,
        title="MyHomeServer1 Gateway",
        data={"name": "MyHomeServer1", "mac": "00:03:50:aa:bb:01"},
        options={},
    )
    sec_entry = MockConfigEntry(
        domain=DOMAIN,
        title="H4890 Gateway",
        data={"name": "H4890", "mac": "00:03:50:aa:bb:02"},
        options={},
    )
    pri_entry.add_to_hass(hass)
    sec_entry.add_to_hass(hass)

    async_create_shared_bus_issue(hass, "00:03:50:aa:bb:01", "00:03:50:aa:bb:02")

    flow = await async_create_fix_flow(
        hass,
        "shared_bus_detected_000350aabb01_000350aabb02",
        {"mac_a": "00:03:50:aa:bb:01", "mac_b": "00:03:50:aa:bb:02"},
    )
    result = await flow.async_step_init()
    assert result["type"] == "form"
    assert "MyHomeServer1" in result["description_placeholders"]["primary"]
    assert "H4890" in result["description_placeholders"]["secondary"]
    assert result["description_placeholders"]["role"] == "Secondary"

    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as mock_reload:
        fix_result = await flow.async_step_init(user_input={})
        assert fix_result["type"] == "create_entry"
        assert mock_reload.call_count == 2

    assert pri_entry.options[CONF_BUS_TOPOLOGY] == TOPOLOGY_SHARED
    assert pri_entry.options[CONF_GATEWAY_ROLE] == ROLE_PRIMARY
    assert sec_entry.options[CONF_BUS_TOPOLOGY] == TOPOLOGY_SHARED
    assert sec_entry.options[CONF_GATEWAY_ROLE] == ROLE_SECONDARY
    assert sec_entry.options[CONF_PRIMARY_GATEWAY] == "00:03:50:aa:bb:01"
    expected_whos = {5, 16, 22} if 5 in gateway_supported_whos("H4890") else {16, 22}
    assert set(sec_entry.options[CONF_DELEGATED_WHOS]) == expected_whos

    # Verify repair issue was dismissed
    assert ir.async_get(hass).async_get_issue(DOMAIN, "shared_bus_detected_000350aabb01_000350aabb02") is None


@pytest.mark.asyncio
async def test_shared_bus_repair_flow_missing_gateway(hass: HomeAssistant) -> None:
    """Test repair flow aborts if a gateway is missing."""
    from custom_components.myhome.repairs import async_create_fix_flow

    flow = await async_create_fix_flow(
        hass,
        "shared_bus_detected_000350aabb01_000350aabb02",
        {"mac_a": "00:03:50:ff:ff:01", "mac_b": "00:03:50:ff:ff:02"},
    )
    result = await flow.async_step_init()
    assert result["type"] == "abort"
    assert result["reason"] == "gateway_missing"


@pytest.mark.asyncio
async def test_repair_issue_canonical_manual_urls(hass: HomeAssistant) -> None:
    """Verify topology and decoder config repair issues point to canonical /MyHOME/latest/ manual URLs."""
    from custom_components.myhome.const import (
        ISSUE_GATEWAY_FAILOVER,
        ISSUE_PRIMARY_GATEWAY_MISSING,
        ISSUE_SHARED_BUS_DETECTED,
    )
    from custom_components.myhome.repairs import (
        ISSUE_INVALID_DECODER,
        async_create_decoder_config_issue,
        async_create_failover_issue,
        async_create_primary_missing_issue,
        async_create_shared_bus_issue,
    )

    reg = ir.async_get(hass)

    async_create_shared_bus_issue(hass, "00:03:50:aa:bb:01", "00:03:50:aa:bb:02")
    shared_issue = reg.async_get_issue(
        DOMAIN, f"{ISSUE_SHARED_BUS_DETECTED}_000350aabb01_000350aabb02"
    )
    assert shared_issue is not None
    assert (
        shared_issue.learn_more_url
        == "https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#unconfigured-shared-bus-detected"
    )

    async_create_failover_issue(
        hass, "00:03:50:aa:bb:01", "00:03:50:aa:bb:02", "Primary GW", "Standby GW"
    )
    failover_issue = reg.async_get_issue(DOMAIN, f"{ISSUE_GATEWAY_FAILOVER}_000350aabb01")
    assert failover_issue is not None
    assert (
        failover_issue.learn_more_url
        == "https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#gateway-failover-active-warm-standby-high-availability"
    )

    async_create_primary_missing_issue(hass, "sec_entry", "Secondary GW", "00:03:50:aa:bb:01")
    missing_pri = reg.async_get_issue(DOMAIN, f"{ISSUE_PRIMARY_GATEWAY_MISSING}_sec_entry")
    assert missing_pri is not None
    assert (
        missing_pri.learn_more_url
        == "https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#primary-gateway-missing"
    )

    async_create_decoder_config_issue(
        hass, "dec_entry", "media_player.loop_zone", ISSUE_INVALID_DECODER, {"platform": "myhome"}
    )
    dec_issue = reg.async_get_issue(
        DOMAIN, f"{ISSUE_INVALID_DECODER}_dec_entry_media_player_loop_zone"
    )
    assert dec_issue is not None
    assert (
        dec_issue.learn_more_url
        == "https://openwebnet-ha.github.io/MyHOME/latest/configuration/use_cases/#music-assistant"
    )


def _make_real_cover_repair_env(
    hass: HomeAssistant,
    *,
    mac: str = "00:03:50:00:00:01",
    device_id: str = "22#4#02",
    where: str = "22",
    interface: str | None = "02",
    name: str = "Gordijn woonkamer",
    object_id: str = "gordijn_woonkamer",
    options: dict | None = None,
    calibration: dict | None = None,
):
    """Build a real MyHOMECover + MockConfigEntry + fake bus gateway for RepairFlow tests."""
    import asyncio
    import time
    from unittest.mock import AsyncMock, MagicMock

    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.data import MyHOMERuntimeData

    entry = MockConfigEntry(
        domain=DOMAIN, data={"mac": mac}, unique_id=mac, options=options or {}
    )
    entry.add_to_hass(hass)

    gw = MagicMock()
    gw.mac = mac
    gw.log_id = "[Test GW]"
    gw.available = True
    gw.is_who_available = lambda _who: bool(gw.available)
    gw.availability_signal = f"myhome_avail_{mac}"
    gw.device_registry_id = None
    gw.config_entry = entry
    gw.deliveries = []

    async def _send(message):
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(time.monotonic())
        gw.deliveries.append((str(message), fut))
        return fut

    gw.send = AsyncMock(side_effect=_send)
    gw.send_status_request = AsyncMock()

    cover = MyHOMECover(
        hass=hass,
        name=name,
        entity_name=None,
        device_id=device_id,
        who="2",
        where=where,
        interface=interface,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
        calibration=calibration,
    )
    cover.hass = hass
    ent_reg = er.async_get(hass)
    reg_entry = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{mac}-2-{device_id}",
        suggested_object_id=object_id,
        config_entry=entry,
    )
    cover.entity_id = reg_entry.entity_id
    cover.registry_entry = reg_entry
    cover.async_write_ha_state = MagicMock()
    cover.async_schedule_update_ha_state = MagicMock()

    runtime = MyHOMERuntimeData(gateway=gw)
    runtime.entities["cover"] = {device_id: cover}
    entry.runtime_data = runtime
    return entry, gw, cover


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_guided_start_stop(hass: HomeAssistant) -> None:
    """Guided Start -> Stop checks end-stop arrival, rejects pre-tap cutoff stops, accepts M=1 ~61s user stops, and anchors 100% open."""
    from homeassistant.components import persistent_notification
    from OWNd.message import OWNEvent

    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        CoverManualCalibrationRepairFlow,
        async_create_cover_cutoff_issue,
        async_create_fix_flow,
        cover_calibration_notification_id,
    )

    entry, gw, cover = _make_real_cover_repair_env(hass)
    cover._attr_current_cover_position = None
    cover._start_position = None
    notif_id = cover_calibration_notification_id(entry.entry_id, "22#4#02")

    async_create_cover_cutoff_issue(
        hass, entry.entry_id, "22#4#02", cover.entity_id, "Gordijn woonkamer", 60.0, 60.9
    )
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22_4_02"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.is_fixable

    flow = await async_create_fix_flow(hass, issue_id, issue.data)
    assert isinstance(flow, CoverManualCalibrationRepairFlow)

    # 1. Menu step uses localized placeholders {name, seconds, limit}; reset_default hidden when uncalibrated
    step = await flow.async_step_init()
    assert step["type"] == "menu"
    assert step["step_id"] == "init"
    assert step["menu_options"] == ["timed_close_ready", "manual_entry"]
    assert step["description_placeholders"] == {
        "name": "Gordijn woonkamer",
        "seconds": "60.9",
        "limit": "60",
        "panel_url": f"/myhome?entry_id={entry.entry_id}&tab=calibration&cover={cover.entity_id}",
    }

    # 2. Close ready -> real async_close_cover queues *2*2*22#4#02## with _settles_on_timer=False
    step = await flow.async_step_timed_close_ready()
    assert step["type"] == "form" and step["step_id"] == "timed_close_ready"
    step = await flow.async_step_timed_close_ready(user_input={})
    assert step["type"] == "form" and step["step_id"] == "timed_close_stop"
    assert cover._settles_on_timer is False
    assert cover._manual_timing_owner is flow
    assert cover.is_closing is True
    assert [f for f, _ in gw.deliveries] == ["*2*2*22#4#02##"]

    # 3. Bus motor-start echo anchors run; Submit while moving sends *2*0*22#4#02## and shows timed_close_check
    with patch("custom_components.myhome.cover.time.monotonic", return_value=100.0):
        cover.handle_event(OWNEvent.parse("*2*2*22#4#02##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=138.4):
        async def _send_stop_and_echo(message):
            import asyncio

            fut = asyncio.get_running_loop().create_future()
            fut.set_result(138.4)
            gw.deliveries.append((str(message), fut))
            if str(message) == "*2*0*22#4#02##":
                cover.handle_event(OWNEvent.parse("*2*0*22#4#02##"))
            return fut

        gw.send.side_effect = _send_stop_and_echo
        step = await flow.async_step_timed_close_stop(user_input={})

    assert step["type"] == "menu" and step["step_id"] == "timed_close_check"
    assert step["menu_options"] == ["timed_open_ready", "timed_close_ready", "manual_entry"]
    assert step["description_placeholders"] == {
        "name": "Gordijn woonkamer",
        "down": "38.4",
    }
    assert cover._settles_on_timer is True
    assert cover._manual_timing_owner is None
    assert [f for f, _ in gw.deliveries] == ["*2*2*22#4#02##", "*2*0*22#4#02##"]

    # 4. Selecting timed_open_ready from timed_close_check shows zero-field form (no reuse_down_for_up!)
    gw.send.side_effect = None
    async def _default_send(message):
        import asyncio

        fut = asyncio.get_running_loop().create_future()
        fut.set_result(200.0)
        gw.deliveries.append((str(message), fut))
        return fut

    gw.send.side_effect = _default_send
    step = await flow.async_step_timed_open_ready()
    assert step["type"] == "form" and step["step_id"] == "timed_open_ready"
    assert step["data_schema"].schema == {}
    assert step["description_placeholders"] == {
        "name": "Gordijn woonkamer",
        "down": "38.4",
    }

    # 5. Late tap on open run: actuator hits M=1 120s cutoff (*2*0* BEFORE Submit) -> rejected to timed_open_retry without duplicate *2*0*, preserving _measured_down!
    step = await flow.async_step_timed_open_ready(user_input={})
    assert step["type"] == "form" and step["step_id"] == "timed_open_stop"
    assert cover._settles_on_timer is False
    assert cover.is_opening is True
    assert gw.deliveries[-1][0] == "*2*1*22#4#02##"

    with patch("custom_components.myhome.cover.time.monotonic", return_value=200.0):
        cover.handle_event(OWNEvent.parse("*2*1*22#4#02##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=321.0):
        cover.handle_event(OWNEvent.parse("*2*0*22#4#02##"))
    assert cover.is_opening is False
    tx_count_before_late_tap = len(gw.deliveries)

    step = await flow.async_step_timed_open_stop(user_input={})
    assert len(gw.deliveries) == tx_count_before_late_tap  # zero redundant *2*0* sent on already-stopped cover!
    assert step["type"] == "menu" and step["step_id"] == "timed_open_retry"
    assert step["menu_options"] == ["timed_open_ready", "manual_entry"]
    assert step["description_placeholders"] == {"name": "Gordijn woonkamer"}
    assert flow._measured_down == 38.4  # confirmed closing run preserved!
    assert flow._measured_up is None
    assert cover._settles_on_timer is True

    # 6. Repeating open run on M=1 (120s) cover where user genuinely taps Submit at 61.0s while STILL moving -> accepted into timed_open_check!
    step = await flow.async_step_timed_open_ready()
    assert step["step_id"] == "timed_open_ready" and step["description_placeholders"]["down"] == "38.4"
    step = await flow.async_step_timed_open_ready(user_input={})
    assert step["step_id"] == "timed_open_stop"
    with patch("custom_components.myhome.cover.time.monotonic", return_value=400.0):
        cover.handle_event(OWNEvent.parse("*2*1*22#4#02##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=461.0):
        async def _send_open_stop_echo(message):
            import asyncio

            fut = asyncio.get_running_loop().create_future()
            fut.set_result(461.0)
            gw.deliveries.append((str(message), fut))
            if str(message) == "*2*0*22#4#02##":
                cover.handle_event(OWNEvent.parse("*2*0*22#4#02##"))
            return fut

        gw.send.side_effect = _send_open_stop_echo
        step = await flow.async_step_timed_open_stop(user_input={})

    assert step["type"] == "menu" and step["step_id"] == "timed_open_check"
    assert step["menu_options"] == ["confirm_save", "timed_open_ready", "manual_entry"]
    assert step["description_placeholders"] == {
        "name": "Gordijn woonkamer",
        "up": "61.0",
    }

    # 7. Confirming "Yes" (-> confirm_save) pre-fills 38.4s / 61.0s, saves manual, anchors cover at 100% open, and clears issue/notification
    step = await flow.async_step_confirm_save()
    assert step["type"] == "form" and step["step_id"] == "confirm_save"
    assert step["description_placeholders"] == {
        "name": "Gordijn woonkamer",
        "down": "38.4",
        "up": "61.0",
    }
    with patch.object(persistent_notification, "async_dismiss") as mock_dismiss:
        done = await flow.async_step_confirm_save(
            user_input={"travel_time_down": 38.4, "travel_time_up": 61.0}
        )
        assert done["type"] == "create_entry"
        assert any(call.args[1] == notif_id for call in mock_dismiss.call_args_list)

    saved = cover.native_cover_fallback()
    assert saved["source"] == "manual"
    assert saved["down"] == pytest.approx(38.4)
    assert saved["up"] == pytest.approx(61.0)
    assert cover.current_cover_position == 100
    assert cover.is_closed is False
    assert cover._position_drift_bound == 0.0
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_interruptions_bounds_repeats_and_position_guard(
    hass: HomeAssistant,
) -> None:
    """Verify M=0 cutoff, external stop/reversal, suppressed start, WHO=14 lock, <1s/>300s/330s bounds, repeat/manual choices, and post-open movement guard."""
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from homeassistant.util import dt as dt_util
    from OWNd.message import OWNEvent
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.myhome.cover import MANUAL_TIMING_RUN_TIMEOUT
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_fix_flow,
    )

    entry, gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:09",
        device_id="31",
        where="31",
        interface=None,
        name="Terrace Shutter",
        object_id="terrace_shutter",
    )
    cover._slat_tilt = True
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_31"
    issue_data = {
        "entry_id": entry.entry_id,
        "device_id": "31",
        "entity_id": cover.entity_id,
        "cover_name": "Terrace Shutter",
    }

    # 1. Late tap after M=0 60s cutoff on close -> timed_close_retry (no duplicate *2*0*)
    flow = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.cover.time.monotonic", return_value=10.0):
        cover.handle_event(OWNEvent.parse("*2*2*31##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=70.8):
        cover.handle_event(OWNEvent.parse("*2*0*31##"))
    tx_before = len(gw.deliveries)
    res = await flow.async_step_timed_close_stop(user_input={})
    assert res["type"] == "menu" and res["step_id"] == "timed_close_retry"
    assert res["menu_options"] == ["timed_close_ready", "manual_entry"]
    assert len(gw.deliveries) == tx_before

    # 2. External wall-switch stop at 12.3s -> timed_close_retry, and picking manual_entry does NOT prefill 12.3s!
    await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.cover.time.monotonic", return_value=100.0):
        cover.handle_event(OWNEvent.parse("*2*2*31##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=112.3):
        cover.handle_event(OWNEvent.parse("*2*0*31##"))
    res = await flow.async_step_timed_close_stop(user_input={})
    assert res["step_id"] == "timed_close_retry"
    assert flow._default_travel_times(cover, cover.entity_id) == (25.0, 25.0)
    man_form = await flow.async_step_manual_entry()
    assert man_form["step_id"] == "manual_entry"

    # 3. External direction reversal mid-run (close reversed to open on bus) -> stops reversed motor and routes to timed_close_retry
    await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.cover.time.monotonic", return_value=200.0):
        cover.handle_event(OWNEvent.parse("*2*2*31##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=208.0):
        cover.handle_event(OWNEvent.parse("*2*1*31##"))
    assert cover.is_opening is True
    gw.deliveries.clear()
    res = await flow.async_step_timed_close_stop(user_input={})
    assert res["step_id"] == "timed_close_retry"
    assert [f for f, _ in gw.deliveries] == ["*2*0*31##"]
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    # 4. Suppressed _MoveSuperseded on start (close idle, and open externally reversed) -> routes straight from *_ready to *_retry
    with patch.object(cover, "async_close_cover", AsyncMock()):
        res_sup_close = await flow.async_step_timed_close_ready(user_input={})
    assert res_sup_close["step_id"] == "timed_close_retry"
    assert cover._manual_timing_owner is None

    async def _fake_open_reversed() -> None:
        cover._attr_is_closing = True

    gw.deliveries.clear()
    with patch.object(cover, "async_open_cover", side_effect=_fake_open_reversed):
        res_sup_open = await flow.async_step_timed_open_ready(user_input={})
    assert res_sup_open["step_id"] == "timed_open_retry"
    assert "*2*0*31##" in [f for f, _ in gw.deliveries]
    cover._attr_is_closing = False
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    # 5. Mid-run WHO=14 lock -> timed_close_retry
    await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.cover.time.monotonic", return_value=300.0):
        cover.handle_event(OWNEvent.parse("*2*2*31##"))
    cover.handle_actuator_lock(True)
    res_lock = await flow.async_step_timed_close_stop(user_input={})
    assert res_lock["step_id"] == "timed_close_retry"
    cover.handle_actuator_lock(False)

    # 6. < 1.0s double-tap (0.3s) and > 300.0s (450.0s) bus durations -> rejected to retry (never clamped!)
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=500.0):
        await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=500.3):
        res_short = await flow.async_step_timed_close_stop(user_input={})
    assert res_short["step_id"] == "timed_close_retry"

    await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.cover.time.monotonic", return_value=600.0):
        cover.handle_event(OWNEvent.parse("*2*2*31##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=1050.0):
        async def _send_450_stop(message):
            import asyncio

            fut = asyncio.get_running_loop().create_future()
            fut.set_result(1050.0)
            gw.deliveries.append((str(message), fut))
            if str(message) == "*2*0*31##":
                cover.handle_event(OWNEvent.parse("*2*0*31##"))
            return fut

        gw.send.side_effect = _send_450_stop
        res_long = await flow.async_step_timed_close_stop(user_input={})
    assert res_long["step_id"] == "timed_close_retry"

    async def _plain_send(message):
        import asyncio
        import time

        fut = asyncio.get_running_loop().create_future()
        fut.set_result(time.monotonic())
        gw.deliveries.append((str(message), fut))
        return fut

    gw.send.side_effect = _plain_send

    # 7. 330s failsafe expiry while modal is open -> Submit routes to timed_close_retry
    await flow.async_step_timed_close_ready(user_input={})
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MANUAL_TIMING_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    cover.handle_event(OWNEvent.parse("*2*0*31##"))
    res_timeout = await flow.async_step_timed_close_stop(user_input={})
    assert res_timeout["step_id"] == "timed_close_retry"

    # 8. timed_close_check "No (repeat)" clears _measured_down; then valid close + timed_open_check "No (repeat)" preserves _measured_down!
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1200.0):
        await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1222.4):
        chk_close = await flow.async_step_timed_close_stop(user_input={})
    assert chk_close["step_id"] == "timed_close_check" and flow._measured_down == 22.4
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    # User clicks "No, repeat" -> HA calls async_step_timed_close_ready(None), clearing _measured_down
    await flow.async_step_timed_close_ready()
    assert flow._measured_down is None

    # Repeat close -> 24.0s, confirm Yes -> open 26.5s -> timed_open_check
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1300.0):
        await flow.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1324.0):
        chk_close = await flow.async_step_timed_close_stop(user_input={})
    assert chk_close["step_id"] == "timed_close_check" and flow._measured_down == 24.0
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    await flow.async_step_timed_open_ready()
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1400.0):
        await flow.async_step_timed_open_ready(user_input={})
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1426.5):
        chk_open = await flow.async_step_timed_open_stop(user_input={})
    assert chk_open["step_id"] == "timed_open_check" and flow._measured_up == 26.5
    cover.handle_event(OWNEvent.parse("*2*0*31##"))
    assert flow._default_travel_times(cover, cover.entity_id) == (24.0, 26.5)

    # User clicks "No, repeat" on timed_open_check -> HA calls async_step_timed_open_ready(None), clearing _measured_up while keeping 24.0!
    rep_open = await flow.async_step_timed_open_ready()
    assert rep_open["description_placeholders"]["down"] == "24.0"
    assert flow._measured_down == 24.0 and flow._measured_up is None
    assert flow._default_travel_times(cover, cover.entity_id) == (24.0, 25.0)

    # Measure open again (27.2s), confirm -> test slat_tilt=100 anchoring AND skipping anchor when cover moved before confirm_save!
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1500.0):
        await flow.async_step_timed_open_ready(user_input={})
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1527.2):
        chk_open2 = await flow.async_step_timed_open_stop(user_input={})
    assert chk_open2["step_id"] == "timed_open_check"
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    # External move happens BEFORE user clicks Save on confirm_save -> _run_generation changes, so 100% open is NOT forced!
    cover._attr_current_cover_position = 42
    cover.handle_event(OWNEvent.parse("*2*2*31##"))
    cover.handle_event(OWNEvent.parse("*2*0*31##"))
    saved_moved = cover.current_cover_position
    done_moved = await flow.async_step_confirm_save(
        user_input={"travel_time_down": 24.0, "travel_time_up": 27.2}
    )
    assert done_moved["type"] == "create_entry"
    assert cover.current_cover_position == saved_moved

    # Now unmoved open run on Venetian tilt cover -> anchors position=100 and tilt=100!
    flow2 = await async_create_fix_flow(hass, issue_id, issue_data)
    flow2._measured_down = 24.0
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1600.0):
        await flow2.async_step_timed_open_ready(user_input={})
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=1627.2):
        await flow2.async_step_timed_open_stop(user_input={})
        cover.handle_event(OWNEvent.parse("*2*0*31##"))
    cover._attr_current_cover_position = None
    cover._attr_current_cover_tilt_position = None
    done_unmoved = await flow2.async_step_confirm_save(
        user_input={"travel_time_down": 24.0, "travel_time_up": 27.2}
    )
    assert done_unmoved["type"] == "create_entry"
    assert cover.current_cover_position == 100
    assert cover.current_cover_tilt_position == 100
    assert cover.is_closed is False

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_manual_and_reset(hass: HomeAssistant) -> None:
    """Manual entry & reset drive a real MyHOMECover, ignore 61s cutoff prefill, surface custom error keys, and reject unloaded entities."""

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES, DEFAULT_TRAVEL_TIME
    from custom_components.myhome.repairs import (
        ISSUE_COVER_LEGACY_CUTOFF,
        async_create_fix_flow,
        async_sync_legacy_cover_cutoff_issues,
    )

    legacy_cal = {"down": 60.9, "up": 61.0}
    entry, _gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:02",
        device_id="21",
        where="21",
        interface=None,
        name="Gordijn badkamer",
        object_id="gordijn_badkamer",
        options={CONF_COVER_TRAVEL_TIMES: {"21": dict(legacy_cal)}},
        calibration=dict(legacy_cal),
    )

    async_sync_legacy_cover_cutoff_issues(
        hass,
        entry.entry_id,
        [{"device_id": "21", "entity_id": cover.entity_id, "name": "Gordijn badkamer", "down": 60.9, "up": 61.0}],
    )
    issue_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_21"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.is_fixable

    flow = await async_create_fix_flow(hass, issue_id, issue.data)
    init_step = await flow.async_step_init()
    assert init_step["description_placeholders"] == {
        "name": "Gordijn badkamer",
        "down": "60.9",
        "up": "61.0",
        "panel_url": f"/myhome?entry_id={entry.entry_id}&tab=calibration&cover={cover.entity_id}",
    }

    # Minor #2: cutoff values (60.9 / 61.0) are NOT pre-filled; falls back to 25.0 s default
    assert flow._default_travel_times(cover, cover.entity_id) == (
        float(DEFAULT_TRAVEL_TIME),
        float(DEFAULT_TRAVEL_TIME),
    )
    form = await flow.async_step_manual_entry()
    assert form["type"] == "form" and form["step_id"] == "manual_entry"

    invalid = await flow.async_step_manual_entry(
        user_input={"travel_time_down": 0.2, "travel_time_up": 20.0}
    )
    assert invalid["type"] == "form"
    assert invalid["errors"] == {"base": "invalid_travel_time"}

    too_high = await flow.async_step_manual_entry(
        user_input={"travel_time_down": 350.0, "travel_time_up": 20.0}
    )
    assert too_high["type"] == "form"
    assert too_high["errors"] == {"base": "invalid_travel_time"}

    with patch.object(cover, "_active_cover_profile", {"id": "assigned"}):
        custom_err = await flow.async_step_manual_entry(
            user_input={"travel_time_down": 30.0, "travel_time_up": 30.0}
        )
        assert custom_err["type"] == "form"
        assert custom_err["errors"] == {"base": "panel_timing_managed"}

    done = await flow.async_step_manual_entry(
        user_input={"travel_time_down": 35.0, "travel_time_up": 37.5}
    )
    assert done["type"] == "create_entry"
    assert cover.native_cover_fallback()["source"] == "manual"
    assert cover.native_cover_fallback()["down"] == pytest.approx(35.0)
    assert cover.native_cover_fallback()["up"] == pytest.approx(37.5)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    # Reset to default path on real MyHOMECover (works even if gateway is temporarily offline)
    cover._gateway_handler.available = False
    async_sync_legacy_cover_cutoff_issues(
        hass,
        entry.entry_id,
        [{"device_id": "21", "entity_id": cover.entity_id, "name": "Gordijn badkamer", "down": 61.0, "up": 61.0}],
    )
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    flow_reset = await async_create_fix_flow(hass, issue_id, issue.data)
    confirm = await flow_reset.async_step_reset_default()
    assert confirm["type"] == "form" and confirm["step_id"] == "reset_default"
    done_reset = await flow_reset.async_step_reset_default(user_input={})
    assert done_reset["type"] == "create_entry"
    assert cover.native_cover_fallback() is None
    assert cover._travel_time_down == float(DEFAULT_TRAVEL_TIME)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    # M5: If cover entity is unloaded from runtime (even while present in registry/states), flow aborts cover_missing
    hass.states.async_set(cover.entity_id, "open", {"friendly_name": "Gordijn badkamer"})
    entry.runtime_data.entities["cover"].clear()
    unloaded_flow = await async_create_fix_flow(hass, issue_id, issue.data)
    aborted = await unloaded_flow.async_step_init()
    assert aborted["type"] == "abort" and aborted["reason"] == "cover_missing"

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_cancel_stops_motor(hass: HomeAssistant) -> None:
    """Dismissing the modal mid-run stops moving/pre-move-settling covers without double-stopping or stopping idle covers."""
    import asyncio

    from OWNd.message import OWNEvent

    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_fix_flow,
    )

    entry, gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:03",
        device_id="21",
        where="21",
        interface=None,
        name="Living Cover",
        object_id="living_cover",
    )
    issue_data = {
        "entry_id": entry.entry_id,
        "device_id": "21",
        "entity_id": cover.entity_id,
        "cover_name": "Living Cover",
    }

    # 1. Dismiss while actively closing -> restores _settles_on_timer and sends *2*0*21##
    flow = await async_create_fix_flow(
        hass, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21", issue_data
    )
    step = await flow.async_step_timed_close_ready(user_input={})
    assert step["step_id"] == "timed_close_stop"
    assert cover._settles_on_timer is False
    assert cover.is_closing is True
    assert flow._moving is True

    flow.async_remove()
    assert cover._settles_on_timer is True
    assert flow._moving is False
    await hass.async_block_till_done()
    assert [f for f, _ in gw.deliveries] == ["*2*2*21##", "*2*0*21##"]
    cover.handle_event(OWNEvent.parse("*2*0*21##"))

    # 2. Dismiss during MH201 0.6s pre-move stop settle pause -> *2*2*21## is NEVER sent after close!
    gw.deliveries.clear()
    cover._stop_before_move = True
    allow_settle_finish = asyncio.Event()
    entered_settle = asyncio.Event()
    real_sleep = asyncio.sleep

    async def _controlled_sleep(delay: float) -> None:
        if delay >= 0.5:
            entered_settle.set()
            await allow_settle_finish.wait()
        else:
            await real_sleep(delay)

    flow_pre = await async_create_fix_flow(
        hass, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21", issue_data
    )
    with (
        patch.object(cover, "_omits_bus_pre_move_stop", return_value=True),
        patch("custom_components.myhome.cover.asyncio.sleep", side_effect=_controlled_sleep),
    ):
        start_task = asyncio.create_task(flow_pre.async_step_timed_close_ready(user_input={}))
        await asyncio.wait_for(entered_settle.wait(), timeout=2.0)
        assert flow_pre._moving is True
        assert cover._pre_move_stop_gen is not None
        # User closes modal during the 0.6s pre-move settle pause
        flow_pre.async_remove()
        await real_sleep(0)
        await real_sleep(0)
        allow_settle_finish.set()
        await asyncio.wait_for(start_task, timeout=2.0)
        await hass.async_block_till_done()

    assert "*2*2*21##" not in [f for f, _ in gw.deliveries]
    assert cover._settles_on_timer is True
    cover._stop_before_move = None

    # 3. Dismiss while cover already stopped on bus -> zero redundant *2*0*21## sent
    gw.deliveries.clear()
    flow_idle = await async_create_fix_flow(
        hass, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21", issue_data
    )
    await flow_idle.async_step_timed_close_ready(user_input={})
    cover.handle_event(OWNEvent.parse("*2*2*21##"))
    cover.handle_event(OWNEvent.parse("*2*0*21##"))
    assert cover.is_closing is False
    gw.deliveries.clear()
    flow_idle.async_remove()
    await hass.async_block_till_done()
    assert gw.deliveries == []

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_preflight_guards_and_native_cleanup(
    hass: HomeAssistant,
) -> None:
    """RepairFlow aborts cleanly on unavailable, locked, calibrating, concurrent owner, and promoted native covers."""
    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.repairs import (
        ISSUE_COVER_LEGACY_CUTOFF,
        async_create_fix_flow,
        async_sync_legacy_cover_cutoff_issues,
    )

    entry, gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:04",
        device_id="04",
        where="04",
        interface=None,
        name="Study Shade",
        object_id="study_shade",
        options={
            CONF_COVER_TRAVEL_TIMES: {
                "04": {"down": 61.0, "up": 61.0},
                "0004": {"down": 61.0, "up": 61.0},
            }
        },
    )
    issue_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_04"
    issue_data = {
        "entry_id": entry.entry_id,
        "device_id": "04",
        "entity_id": cover.entity_id,
        "cover_name": "Study Shade",
        "reason": "legacy",
        "down": "61.0",
        "up": "61.0",
    }

    # 1. Unavailable cover -> timed run aborts cover_unavailable with 0 frames
    gw.available = False
    f_unavail = await async_create_fix_flow(hass, issue_id, issue_data)
    res = await f_unavail.async_step_timed_close_ready(user_input={})
    assert res["type"] == "abort" and res["reason"] == "cover_unavailable"
    assert gw.deliveries == []
    gw.available = True

    # 2. Actuator locked via WHO=14 -> timed run aborts cover_locked with 0 frames
    cover.handle_actuator_lock(True)
    f_locked = await async_create_fix_flow(hass, issue_id, issue_data)
    res = await f_locked.async_step_timed_close_ready(user_input={})
    assert res["type"] == "abort" and res["reason"] == "cover_locked"
    assert gw.deliveries == []
    cover.handle_actuator_lock(False)

    # 3. Active auto-calibration, queued calibration, or batch calibration -> timed run aborts calibration_in_progress
    cover._calibrating = True
    f_cal = await async_create_fix_flow(hass, issue_id, issue_data)
    res = await f_cal.async_step_timed_close_ready(user_input={})
    assert res["type"] == "abort" and res["reason"] == "calibration_in_progress"
    assert gw.deliveries == []
    cover._calibrating = False

    cover.calibration_hub.queued_covers.add(object())
    f_queued = await async_create_fix_flow(hass, issue_id, issue_data)
    res_q = await f_queued.async_step_timed_close_ready(user_input={})
    assert res_q["type"] == "abort" and res_q["reason"] == "calibration_in_progress"
    cover.calibration_hub.queued_covers.clear()

    b_gen = cover.calibration_hub.begin_batch()
    f_batch = await async_create_fix_flow(hass, issue_id, issue_data)
    res_b_hub = await f_batch.async_step_timed_close_ready(user_input={})
    assert res_b_hub["type"] == "abort" and res_b_hub["reason"] == "calibration_in_progress"
    cover.calibration_hub.end_batch(b_gen)

    # 4. Concurrent owner token -> second flow refused and its async_remove() never clobbers first flow
    flow_a = await async_create_fix_flow(hass, issue_id, issue_data)
    step_a = await flow_a.async_step_timed_close_ready(user_input={})
    assert step_a["step_id"] == "timed_close_stop"
    assert cover._settles_on_timer is False
    assert cover._manual_timing_owner is flow_a

    flow_b = await async_create_fix_flow(hass, issue_id, issue_data)
    res_b = await flow_b.async_step_timed_close_ready(user_input={})
    assert res_b["type"] == "abort" and res_b["reason"] == "calibration_in_progress"
    flow_b.async_remove()
    assert cover._settles_on_timer is False
    assert cover._manual_timing_owner is flow_a

    flow_a.async_remove()
    await hass.async_block_till_done()
    assert cover._settles_on_timer is True
    assert cover._manual_timing_owner is None

    # 5. M2: Native Dimension 10 cover prunes stale '04' + '0004' travel times, clears issue, and aborts cover_reports_position
    async_sync_legacy_cover_cutoff_issues(
        hass,
        entry.entry_id,
        [{"device_id": "04", "entity_id": cover.entity_id, "name": "Study Shade", "down": 61.0, "up": 61.0}],
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    cover._advanced = True
    f_native = await async_create_fix_flow(hass, issue_id, issue_data)
    res_native = await f_native.async_step_init()
    assert res_native["type"] == "abort" and res_native["reason"] == "cover_reports_position"
    assert CONF_COVER_TRAVEL_TIMES not in entry.options
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_repair_helpers_fallbacks_and_error_aborts(hass: HomeAssistant) -> None:
    """Exercise resolve_cover_label, entity_comp lookup, delayed stop echo, mid-flow aborts, and HomeAssistantError guards."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.entity_component import DATA_INSTANCES

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        ISSUE_COVER_LEGACY_CUTOFF,
        CoverManualCalibrationRepairFlow,
        async_create_fix_flow,
        async_sync_legacy_cover_cutoff_issues,
        cover_calibration_notification_id,
        resolve_cover_label,
    )

    assert cover_calibration_notification_id(None, "22#4#02") == "myhome_cover_calibration_22_4_02"

    entry, gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:05",
        device_id="22",
        where="22",
        interface=None,
        name="Patio Awning",
        object_id="patio_awning",
        options={
            CONF_COVER_TRAVEL_TIMES: {
                "22": {"down": 61.0, "up": 61.0},
                "99": {"down": 20.0, "up": 21.0, "source": "manual"},
            }
        },
    )

    # 1. async_sync_legacy_cover_cutoff_issues skips empty device_id and prunes resolved legacy issues
    async_sync_legacy_cover_cutoff_issues(
        hass,
        entry.entry_id,
        [
            {"device_id": ""},
            {"device_id": "22", "entity_id": cover.entity_id, "name": "Patio Awning", "down": None, "up": True},
        ],
    )
    legacy_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_22"
    legacy_issue = ir.async_get(hass).async_get_issue(DOMAIN, legacy_id)
    assert legacy_issue is not None
    assert legacy_issue.translation_placeholders == {"name": "Patio Awning", "down": "?", "up": "?"}
    async_sync_legacy_cover_cutoff_issues(hass, entry.entry_id, [])
    assert ir.async_get(hass).async_get_issue(DOMAIN, legacy_id) is None

    # 2. resolve_cover_label precedence: name, compat_name, device, original_name, _display_name, state friendly_name, fallback
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{gw.mac}-2-22")},
        name="Device Awning",
    )
    ent_reg.async_update_entity(cover.entity_id, name="Entity Custom Name")
    assert resolve_cover_label(hass, cover.entity_id, "Fallback") == "Entity Custom Name"

    with patch(
        "custom_components.myhome.repairs.er.async_get",
        return_value=SimpleNamespace(
            async_get=lambda _eid: SimpleNamespace(
                name=None, compat_name="Compat Label", device_id=None, original_name=None
            )
        ),
    ):
        assert resolve_cover_label(hass, cover.entity_id, "Fallback") == "Compat Label"

    with patch(
        "custom_components.myhome.repairs.er.async_get",
        return_value=SimpleNamespace(
            async_get=lambda _eid: SimpleNamespace(
                name=None, compat_name=None, device_id=dev.id, original_name="Orig Label"
            )
        ),
    ):
        assert resolve_cover_label(hass, cover.entity_id, "Fallback") == "Device Awning"

    with patch(
        "custom_components.myhome.repairs.er.async_get",
        return_value=SimpleNamespace(
            async_get=lambda _eid: SimpleNamespace(
                name=None, compat_name=None, device_id=None, original_name="Orig Label"
            )
        ),
    ):
        assert resolve_cover_label(hass, cover.entity_id, "Fallback") == "Orig Label"

    ent_reg.async_update_entity(cover.entity_id, name=None)
    cover.registry_entry = ent_reg.async_get(cover.entity_id)
    assert resolve_cover_label(hass, "cover.unregistered", "Fallback", cover=cover) == "Patio Awning"
    hass.states.async_set("cover.state_only", "open", {"friendly_name": "State Friendly"})
    assert resolve_cover_label(hass, "cover.state_only", "Fallback", cover=None) == "State Friendly"
    assert resolve_cover_label(hass, "cover.none_at_all", "Fallback", cover=None) == "Fallback"

    # 3. _resolve_live_cover via registry scan + DATA_INSTANCES EntityComponent (strict config entry + WHO=2 + bus address)
    from custom_components.myhome.cover import MyHOMECover

    ent_reg.async_get_or_create("button", DOMAIN, f"{gw.mac}-btn-22", config_entry=entry)
    cov_23_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gw.mac}-2-23", suggested_object_id="patio_23", config_entry=entry
    )
    cover_23 = MyHOMECover(
        hass=hass,
        name="Patio 23",
        entity_name=None,
        device_id="23",
        who="2",
        where="23",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
    )
    cover_23.hass = hass
    cover_23.entity_id = cov_23_reg.entity_id
    cover_23.registry_entry = cov_23_reg
    entry.runtime_data.entities["cover"].clear()
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: {cover.entity_id: cover, cov_23_reg.entity_id: cover_23}.get(eid)
    )
    try:
        flow_comp = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_23",
            {"entry_id": entry.entry_id, "device_id": "23", "entity_id": ""},
        )
        menu = await flow_comp.async_step_init()
        assert menu["type"] == "menu"

        flow_no_dev = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
            {"entry_id": entry.entry_id, "device_id": "", "entity_id": cover.entity_id},
        )
        aborted_no_dev = await flow_no_dev.async_step_init()
        assert aborted_no_dev["type"] == "abort" and aborted_no_dev["reason"] == "cover_missing"
        assert flow_no_dev._is_native_cover(cover, cover.entity_id) is False
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    # 4. Mid-flow cover disappearance aborts cleanly on all 11 step methods
    flow_missing = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    for step_fn in (
        flow_missing.async_step_timed_close_ready,
        flow_missing.async_step_timed_close_stop,
        flow_missing.async_step_timed_close_retry,
        flow_missing.async_step_timed_close_check,
        flow_missing.async_step_timed_open_ready,
        flow_missing.async_step_timed_open_stop,
        flow_missing.async_step_timed_open_retry,
        flow_missing.async_step_timed_open_check,
        flow_missing.async_step_manual_entry,
        flow_missing.async_step_confirm_save,
        flow_missing.async_step_reset_default,
    ):
        aborted = await step_fn()
        assert aborted["type"] == "abort" and aborted["reason"] == "cover_missing"

    # Restore cover into runtime for remaining checks
    entry.runtime_data.entities["cover"] = {"22": cover}

    # 5. State-based _read_last_run, _usable_prefill_value, _fresh_last_run_seconds guards, and delayed stop echo loop
    cover._last_run = {}
    hass.states.async_set(
        cover.entity_id,
        "closed",
        {"last_run_seconds": 29.4, "last_run_direction": "close", "last_run_ended_at": "t0"},
    )
    flow_meas = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    assert flow_meas._usable_prefill_value(None) is None
    assert flow_meas._usable_prefill_value(True) is None
    assert flow_meas._usable_prefill_value(0.5) is None
    assert flow_meas._read_last_run(cover, cover.entity_id) == {
        "seconds": 29.4,
        "direction": "close",
        "ended_at": "t0",
    }
    # _default_travel_times deliberately ignores unconfirmed _last_run so partial runs never leak into manual_entry
    assert flow_meas._default_travel_times(cover, cover.entity_id) == (25.0, 25.0)

    hass.states.async_set(cover.entity_id, "closed", {})
    assert flow_meas._fresh_last_run_seconds(cover, cover.entity_id, "close") is None
    cover._last_run = {"direction": "open", "seconds": 20.0, "ended_at": "t1"}
    assert flow_meas._fresh_last_run_seconds(cover, cover.entity_id, "close") is None
    cover._last_run = {"direction": "close", "seconds": 0.0, "ended_at": "t1"}
    assert flow_meas._fresh_last_run_seconds(cover, cover.entity_id, "close") is None
    flow_meas._pre_run_snapshot = {"direction": "close", "seconds": 21.0, "ended_at": "t1"}
    cover._last_run = {"direction": "close", "seconds": 21.0, "ended_at": "t1"}
    assert flow_meas._fresh_last_run_seconds(cover, cover.entity_id, "close") is None

    # Delayed stop echo arriving during _stop_motion_and_measure's short wait loop
    from OWNd.message import OWNEvent

    cover._last_run = {}
    await flow_meas.async_step_timed_close_ready(user_input={})
    with patch("custom_components.myhome.cover.time.monotonic", return_value=300.0):
        cover.handle_event(OWNEvent.parse("*2*2*22##"))
    assert cover._run_started_at is not None

    async def _deliver_delayed_echo(_delay: float) -> None:
        with patch("custom_components.myhome.cover.time.monotonic", return_value=326.8):
            cover.handle_event(OWNEvent.parse("*2*0*22##"))

    with (
        patch.object(cover, "async_stop_and_wait_written", AsyncMock(return_value=True)),
        patch("custom_components.myhome.repairs.asyncio.sleep", side_effect=_deliver_delayed_echo),
    ):
        step_after_stop = await flow_meas.async_step_timed_close_stop(user_input={})
    assert step_after_stop["step_id"] == "timed_close_check"
    assert step_after_stop["description_placeholders"]["down"] == "26.8"

    # 6. Error handling & motion preflight branches across start, stop, manual save, reset, and hass=None async_remove
    with patch.object(cover, "async_close_cover", AsyncMock(side_effect=HomeAssistantError("Close NACK"))):
        f_err = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
            {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
        )
        res_err = await f_err.async_step_timed_close_ready(user_input={})
        assert res_err["type"] == "abort" and res_err["reason"] == "save_failed"
        assert f_err._moving is False
        assert cover._settles_on_timer is True

    f_stop_err = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    await f_stop_err.async_step_timed_close_ready(user_input={})
    with patch.object(
        cover, "async_stop_and_wait_written", AsyncMock(side_effect=HomeAssistantError("Stop NACK"))
    ):
        res_err = await f_stop_err.async_step_timed_close_stop(user_input={})
        assert res_err["type"] == "abort" and res_err["reason"] == "save_failed"
    cover._attr_is_closing = False
    cover._pending_cmd = None

    f_open_unavail = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    gw.available = False
    res_err = await f_open_unavail.async_step_timed_open_ready(user_input={})
    assert res_err["type"] == "abort" and res_err["reason"] == "cover_unavailable"
    gw.available = True

    f_open_err = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    with patch.object(cover, "async_open_cover", AsyncMock(side_effect=HomeAssistantError("Open NACK"))):
        res_err = await f_open_err.async_step_timed_open_ready(user_input={})
        assert res_err["type"] == "abort" and res_err["reason"] == "save_failed"

    f_open_stop_err = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    await f_open_stop_err.async_step_timed_open_ready(user_input={})
    with patch.object(
        cover, "async_stop_and_wait_written", AsyncMock(side_effect=HomeAssistantError("Stop NACK"))
    ):
        res_err = await f_open_stop_err.async_step_timed_open_stop(user_input={})
        assert res_err["type"] == "abort" and res_err["reason"] == "save_failed"
    cover._attr_is_opening = False
    cover._pending_cmd = None

    f_val = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    bad_type = await f_val.async_step_manual_entry(
        user_input={"travel_time_down": "not-a-float", "travel_time_up": 20.0}
    )
    assert bad_type["type"] == "form" and bad_type["errors"] == {"base": "invalid_travel_time"}

    with patch.object(cover, "async_set_travel_time", AsyncMock(side_effect=HomeAssistantError("Disk full"))):
        res_err = await f_val.async_step_manual_entry(
            user_input={"travel_time_down": 20.0, "travel_time_up": 20.0}
        )
        assert res_err["type"] == "abort" and res_err["reason"] == "save_failed"

    f_rst_err = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    with patch.object(cover, "async_reset_travel_time", AsyncMock(side_effect=HomeAssistantError("Reset err"))):
        res_err = await f_rst_err.async_step_reset_default(user_input={})
        assert res_err["type"] == "abort" and res_err["reason"] == "save_failed"

    # async_remove when hass is not yet bound still restores manual timing cleanly
    detached_flow = CoverManualCalibrationRepairFlow({})
    assert cover.begin_manual_timing(detached_flow) is True
    detached_flow._moving = True
    detached_flow._manual_timing_cover = cover
    detached_flow.async_remove()
    assert cover._settles_on_timer is True

    # 7. Native cover prune on non-zero-padded id ("22") preserves other covers ("99") in options
    cover._advanced = True
    f_prune = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_22",
        {"entry_id": entry.entry_id, "device_id": "22", "entity_id": cover.entity_id},
    )
    res_prune = await f_prune.async_step_init()
    assert res_prune["type"] == "abort" and res_prune["reason"] == "cover_reports_position"
    assert entry.options[CONF_COVER_TRAVEL_TIMES] == {
        "99": {"down": 20.0, "up": 21.0, "source": "manual"}
    }

    await cover.async_will_remove_from_hass()
    await cover_23.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_rejects_reused_entity_id_and_mismatched_target(
    hass: HomeAssistant,
) -> None:
    """Repair flow requires matching config entry, WHO=2, and bus address; reused entity IDs abort cover_missing."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.entity_component import DATA_INSTANCES

    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_fix_flow,
    )

    entry1, gw1, orig_cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:11",
        device_id="22",
        where="22",
        interface=None,
        name="Original Cover",
        object_id="reused_shutter",
    )
    saved_entity_id = orig_cover.entity_id
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry1.entry_id}_22"
    issue_data = {
        "entry_id": entry1.entry_id,
        "device_id": "22",
        "entity_id": saved_entity_id,
        "cover_name": "Original Cover",
    }

    # Remove the original cover from runtime and entity registry
    ent_reg = er.async_get(hass)
    await orig_cover.async_will_remove_from_hass()
    ent_reg.async_remove(saved_entity_id)

    # 1. Another WHO=2 cover on the SAME gateway (different bus address "23") reuses the old entity_id
    other_addr_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gw1.mac}-2-23", suggested_object_id="reused_shutter", config_entry=entry1
    )
    assert other_addr_reg.entity_id == saved_entity_id
    other_addr_cover = MyHOMECover(
        hass=hass,
        name="Other Address Cover",
        entity_name=None,
        device_id="23",
        who="2",
        where="23",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw1,
        travel_time=25,
    )
    other_addr_cover.hass = hass
    other_addr_cover.entity_id = other_addr_reg.entity_id
    other_addr_cover.registry_entry = other_addr_reg
    entry1.runtime_data.entities["cover"] = {"23": other_addr_cover}

    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: other_addr_cover if eid == saved_entity_id else None
    )
    try:
        flow_reused_addr = await async_create_fix_flow(hass, issue_id, issue_data)
        assert (await flow_reused_addr.async_step_init()) == {
            "type": "abort",
            "flow_id": flow_reused_addr.flow_id,
            "handler": flow_reused_addr.handler,
            "reason": "cover_missing",
            "description_placeholders": None,
        }
        res_close = await flow_reused_addr.async_step_timed_close_ready(user_input={})
        assert res_close["type"] == "abort" and res_close["reason"] == "cover_missing"
        res_open = await flow_reused_addr.async_step_timed_open_ready(user_input={})
        assert res_open["type"] == "abort" and res_open["reason"] == "cover_missing"
        assert gw1.deliveries == []
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    await other_addr_cover.async_will_remove_from_hass()
    ent_reg.async_remove(other_addr_reg.entity_id)

    # 2. Another WHO=2 cover on a DIFFERENT gateway (same bus address "22") reuses the old entity_id
    entry2, gw2, other_gw_cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:22",
        device_id="22",
        where="22",
        interface=None,
        name="Other Gateway Cover",
        object_id="reused_shutter",
    )
    assert other_gw_cover.entity_id == saved_entity_id
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: other_gw_cover if eid == saved_entity_id else None
    )
    try:
        flow_other_gw = await async_create_fix_flow(hass, issue_id, issue_data)
        res_gw = await flow_other_gw.async_step_timed_close_ready(user_input={})
        assert res_gw["type"] == "abort" and res_gw["reason"] == "cover_missing"
        assert gw1.deliveries == []
        assert gw2.deliveries == []

        # Also verify _cover_matches_target rejects mismatched config_entry even if placed in runtime.entities
        entry1.runtime_data.entities["cover"] = {"22": other_gw_cover}
        res_gw_rt = await flow_other_gw.async_step_timed_close_ready(user_input={})
        assert res_gw_rt["type"] == "abort" and res_gw_rt["reason"] == "cover_missing"
        entry1.runtime_data.entities["cover"].clear()
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    await other_gw_cover.async_will_remove_from_hass()
    ent_reg.async_remove(other_gw_cover.entity_id)

    # 3. A WHO=1 impulse cover on the SAME gateway & SAME bus address "22" reuses the old entity_id
    who1_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gw1.mac}-1-22", suggested_object_id="reused_shutter", config_entry=entry1
    )
    assert who1_reg.entity_id == saved_entity_id
    who1_cover = SimpleNamespace(
        _who="1",
        _device_id="22",
        _gateway_handler=gw1,
        entity_id=who1_reg.entity_id,
        registry_entry=who1_reg,
        async_close_cover=AsyncMock(),
        async_open_cover=AsyncMock(),
    )
    entry1.runtime_data.entities["cover"] = {"22": who1_cover}
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: who1_cover if eid == saved_entity_id else None
    )
    try:
        flow_who1 = await async_create_fix_flow(hass, issue_id, issue_data)
        res_who1 = await flow_who1.async_step_timed_close_ready(user_input={})
        assert res_who1["type"] == "abort" and res_who1["reason"] == "cover_missing"
        who1_cover.async_close_cover.assert_not_called()
        who1_cover.async_open_cover.assert_not_called()
    finally:
        entry1.runtime_data.entities["cover"].clear()
        hass.data[DATA_INSTANCES].pop("cover", None)
    ent_reg.async_remove(who1_reg.entity_id)

    # 4. A third-party integration cover reuses the old entity_id
    foreign_cover = SimpleNamespace(
        entity_id=saved_entity_id,
        async_close_cover=AsyncMock(),
        async_open_cover=AsyncMock(),
    )
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: foreign_cover if eid == saved_entity_id else None
    )
    try:
        flow_foreign = await async_create_fix_flow(hass, issue_id, issue_data)
        res_foreign = await flow_foreign.async_step_timed_open_ready(user_input={})
        assert res_foreign["type"] == "abort" and res_foreign["reason"] == "cover_missing"
        foreign_cover.async_close_cover.assert_not_called()
        foreign_cover.async_open_cover.assert_not_called()
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    # 5. Missing/unknown entry_id, mismatched registry_entry/missing config_entry, or disabled registry entry abort cover_missing
    flow_unknown_entry = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_nonexistent_22",
        {"entry_id": "nonexistent", "device_id": "22", "entity_id": saved_entity_id},
    )
    res_unknown = await flow_unknown_entry.async_step_init()
    assert res_unknown["type"] == "abort" and res_unknown["reason"] == "cover_missing"

    mismatched_reg_cover = SimpleNamespace(
        _who="2",
        _device_id="22",
        _gateway_handler=SimpleNamespace(config_entry=None),
        registry_entry=SimpleNamespace(config_entry_id=entry2.entry_id),
        entity_id=saved_entity_id,
    )
    orphan_cover = SimpleNamespace(
        _who="2",
        _device_id="22",
        _gateway_handler=SimpleNamespace(config_entry=None),
        registry_entry=None,
        entity_id=saved_entity_id,
    )
    for bad_cov in (mismatched_reg_cover, orphan_cover):
        entry1.runtime_data.entities["cover"] = {"22": bad_cov}
        flow_bad = await async_create_fix_flow(hass, issue_id, issue_data)
        res_bad = await flow_bad.async_step_init()
        assert res_bad["type"] == "abort" and res_bad["reason"] == "cover_missing"
    entry1.runtime_data.entities["cover"].clear()

    # 6. Genuine renamed WHO=2 cover (including legacy unique_id without WHO) resolves and updates _entity_id;
    #    a mismatched bus address returned by DATA_INSTANCES or unloaded runtime_data=None still aborts cover_missing.
    legacy_reg = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gw1.mac}-22",
        suggested_object_id="renamed_original_cover",
        config_entry=entry1,
    )
    wrong_dev_cover = SimpleNamespace(
        _who="2",
        _device_id="99",
        _gateway_handler=gw1,
        registry_entry=legacy_reg,
        entity_id=legacy_reg.entity_id,
    )
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: wrong_dev_cover if eid == legacy_reg.entity_id else None
    )
    try:
        flow_wrong_dev = await async_create_fix_flow(hass, issue_id, issue_data)
        res_wrong_dev = await flow_wrong_dev.async_step_init()
        assert res_wrong_dev["type"] == "abort" and res_wrong_dev["reason"] == "cover_missing"
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    saved_runtime = entry1.runtime_data
    entry1.runtime_data = None
    try:
        flow_unloaded_rt = await async_create_fix_flow(hass, issue_id, issue_data)
        res_unloaded_rt = await flow_unloaded_rt.async_step_init()
        assert res_unloaded_rt["type"] == "abort" and res_unloaded_rt["reason"] == "cover_missing"
    finally:
        entry1.runtime_data = saved_runtime

    renamed_cover = MyHOMECover(
        hass=hass,
        name="Renamed Original",
        entity_name=None,
        device_id="22",
        who="2",
        where="22",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw1,
        travel_time=25,
    )
    renamed_cover.hass = hass
    renamed_cover.entity_id = legacy_reg.entity_id
    renamed_cover.registry_entry = legacy_reg
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: renamed_cover if eid == legacy_reg.entity_id else None
    )
    try:
        flow_renamed = await async_create_fix_flow(hass, issue_id, issue_data)
        res_ok = await flow_renamed.async_step_init()
        assert res_ok["type"] == "menu"
        assert flow_renamed._entity_id == legacy_reg.entity_id
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)
    await renamed_cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_expired_session_does_not_stop_newer_run(
    hass: HomeAssistant,
) -> None:
    """After session A expires and session B starts moving, Stop or dismiss in A leaves B running."""
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from homeassistant.util import dt as dt_util
    from OWNd.message import OWNEvent
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.myhome.cover import MANUAL_TIMING_RUN_TIMEOUT
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_fix_flow,
    )

    entry, gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:12",
        device_id="31",
        where="31",
        interface=None,
        name="Balcony Shutter",
        object_id="balcony_shutter",
    )
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_31"
    issue_data = {
        "entry_id": entry.entry_id,
        "device_id": "31",
        "entity_id": cover.entity_id,
        "cover_name": "Balcony Shutter",
    }

    # 1. Session A starts closing, times out (330s failsafe), then Session B starts closing.
    #    Pressing Stop in A must NOT stop B or clear B's ownership/timer suppression.
    flow_a1 = await async_create_fix_flow(hass, issue_id, issue_data)
    step_a1 = await flow_a1.async_step_timed_close_ready(user_input={})
    assert step_a1["step_id"] == "timed_close_stop"
    assert cover._manual_timing_owner is flow_a1
    assert cover.is_closing is True

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MANUAL_TIMING_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    cover.handle_event(OWNEvent.parse("*2*0*31##"))
    assert cover._manual_timing_owner is None
    assert cover.is_closing is False

    gw.deliveries.clear()
    flow_b1 = await async_create_fix_flow(hass, issue_id, issue_data)
    with patch("custom_components.myhome.cover.time.monotonic", return_value=2000.0):
        step_b1 = await flow_b1.async_step_timed_close_ready(user_input={})
        cover.handle_event(OWNEvent.parse("*2*2*31##"))
    assert step_b1["step_id"] == "timed_close_stop"
    assert cover._manual_timing_owner is flow_b1
    assert cover._settles_on_timer is False
    assert cover.is_closing is True
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##"]

    # Pressing Stop in expired A routes A to retry without sending STOP to B
    res_a1_stop = await flow_a1.async_step_timed_close_stop(user_input={})
    assert res_a1_stop["step_id"] == "timed_close_retry"
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##"]
    assert cover.is_closing is True
    assert cover._manual_timing_owner is flow_b1
    assert cover._settles_on_timer is False

    # Session B still completes its own Stop cleanly
    orig_send = gw.send.side_effect

    async def _send_with_stop_echo(message):
        fut = await orig_send(message)
        if str(message) == "*2*0*31##":
            cover.handle_event(OWNEvent.parse("*2*0*31##"))
        return fut

    with patch("custom_components.myhome.cover.time.monotonic", return_value=2024.5):
        gw.send.side_effect = _send_with_stop_echo
        res_b1_stop = await flow_b1.async_step_timed_close_stop(user_input={})
        gw.send.side_effect = orig_send
    assert res_b1_stop["step_id"] == "timed_close_check"
    assert res_b1_stop["description_placeholders"]["down"] == "24.5"
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##", "*2*0*31##"]

    # 2. Session A starts closing, times out, then Session B starts closing.
    #    Dismissing A's dialog (async_remove) must NOT stop B or clear B's ownership.
    flow_a2 = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_a2.async_step_timed_close_ready(user_input={})
    assert cover._manual_timing_owner is flow_a2

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MANUAL_TIMING_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    cover.handle_event(OWNEvent.parse("*2*0*31##"))
    assert cover._manual_timing_owner is None

    gw.deliveries.clear()
    flow_b2 = await async_create_fix_flow(hass, issue_id, issue_data)
    with patch("custom_components.myhome.cover.time.monotonic", return_value=3000.0):
        await flow_b2.async_step_timed_close_ready(user_input={})
        cover.handle_event(OWNEvent.parse("*2*2*31##"))
    assert cover._manual_timing_owner is flow_b2
    assert cover.is_closing is True
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##"]

    flow_a2.async_remove()
    await hass.async_block_till_done()
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##"]
    assert cover.is_closing is True
    assert cover._manual_timing_owner is flow_b2
    assert cover._settles_on_timer is False

    # Session B finishes cleanly
    with patch("custom_components.myhome.cover.time.monotonic", return_value=3025.0):
        gw.send.side_effect = _send_with_stop_echo
        res_b2_stop = await flow_b2.async_step_timed_close_stop(user_input={})
        gw.send.side_effect = orig_send
    assert res_b2_stop["step_id"] == "timed_close_check"
    assert res_b2_stop["description_placeholders"]["down"] == "25.0"

    # 3. Same guarantee on timed OPEN runs: expired A cannot stop B via Stop or dismiss
    flow_a3 = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_a3.async_step_timed_open_ready(user_input={})
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MANUAL_TIMING_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    gw.deliveries.clear()
    flow_b3 = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_b3.async_step_timed_open_ready(user_input={})
    assert cover._manual_timing_owner is flow_b3
    assert cover.is_opening is True
    assert [f for f, _ in gw.deliveries] == ["*2*1*31##"]

    res_a3 = await flow_a3.async_step_timed_open_stop(user_input={})
    assert res_a3["step_id"] == "timed_open_retry"
    assert [f for f, _ in gw.deliveries] == ["*2*1*31##"]
    assert cover.is_opening is True
    assert cover._manual_timing_owner is flow_b3

    flow_a3.async_remove()
    await hass.async_block_till_done()
    assert [f for f, _ in gw.deliveries] == ["*2*1*31##"]
    assert cover.is_opening is True
    assert cover._manual_timing_owner is flow_b3

    flow_b3.async_remove()
    await hass.async_block_till_done()
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    # 4. If A loses ownership during _start_motion() (e.g. another session takes over mid-await),
    #    A routes to retry without sending STOP to the new owner.
    gw.deliveries.clear()
    flow_a4 = await async_create_fix_flow(hass, issue_id, issue_data)
    flow_b4 = await async_create_fix_flow(hass, issue_id, issue_data)

    async def _hijack_during_close() -> None:
        cover.end_manual_timing(flow_a4)
        assert cover.begin_manual_timing(flow_b4) is True
        cover._attr_is_closing = True

    with patch.object(cover, "async_close_cover", side_effect=_hijack_during_close):
        res_a4 = await flow_a4.async_step_timed_close_ready(user_input={})
    assert res_a4["step_id"] == "timed_close_retry"
    assert gw.deliveries == []
    assert cover.is_closing is True
    assert cover._manual_timing_owner is flow_b4
    cover.end_manual_timing(flow_b4)
    cover._attr_is_closing = False

    # 5. Expired A also cannot stop a normal/auto-calibration movement where _manual_timing_owner is None
    flow_a5 = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_a5.async_step_timed_close_ready(user_input={})
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MANUAL_TIMING_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    cover.handle_event(OWNEvent.parse("*2*0*31##"))
    assert cover._manual_timing_owner is None

    gw.deliveries.clear()
    await cover.async_close_cover()
    assert cover.is_closing is True
    assert cover._manual_timing_owner is None
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##"]

    res_a5 = await flow_a5.async_step_timed_close_stop(user_input={})
    assert res_a5["step_id"] == "timed_close_retry"
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##"]
    assert cover.is_closing is True

    flow_a5._moving = True
    flow_a5._manual_timing_cover = cover
    flow_a5.async_remove()
    await hass.async_block_till_done()
    assert [f for f, _ in gw.deliveries] == ["*2*2*31##"]
    assert cover.is_closing is True
    cover.handle_event(OWNEvent.parse("*2*0*31##"))

    # 6. _owns_manual_timing edge branches: cover=None and minimal cover stub without begin_manual_timing
    assert flow_a4._owns_manual_timing(None) is False
    stub_cover = SimpleNamespace(
        is_closing=True,
        async_stop_cover=AsyncMock(),
    )
    flow_a4._manual_timing_cover = stub_cover
    assert flow_a4._owns_manual_timing(stub_cover) is True
    flow_a4._moving = True
    flow_a4.async_remove()
    await hass.async_block_till_done()
    stub_cover.async_stop_cover.assert_awaited_once()
    assert flow_a4._owns_manual_timing(stub_cover) is False

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_canonical_ids_disabled_shadowing_and_dismiss_race(
    hass: HomeAssistant,
) -> None:
    """Cover canonical bus IDs, disabled runtime covers, registry shadowing, mid-run reuse, and dismiss race."""
    from types import SimpleNamespace

    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.entity_component import DATA_INSTANCES
    from OWNd.message import OWNEvent

    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_fix_flow,
    )

    ent_reg = er.async_get(hass)

    # 1. Legacy "2-" prefixed _device_id ("2-22") and zero-padded "0004" / "04" resolve cleanly,
    #    while bare "2-" or unrelated bus addresses still abort cover_missing.
    entry, gw, prefixed_cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:13",
        device_id="2-22",
        where="22",
        interface=None,
        name="Prefixed Cover",
        object_id="prefixed_shutter",
    )
    flow_prefixed = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
        {
            "entry_id": entry.entry_id,
            "device_id": "22",
            "entity_id": prefixed_cover.entity_id,
        },
    )
    assert (await flow_prefixed.async_step_init())["type"] == "menu"

    # Also verify registry + DATA_INSTANCES path with "2-22" cover and "22" issue
    entry.runtime_data.entities["cover"].clear()
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: prefixed_cover if eid == prefixed_cover.entity_id else None
    )
    try:
        flow_prefixed_reg = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22",
            {
                "entry_id": entry.entry_id,
                "device_id": "22",
                "entity_id": "",
            },
        )
        assert (await flow_prefixed_reg.async_step_init())["type"] == "menu"

        flow_empty_prefix = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_empty",
            {"entry_id": entry.entry_id, "device_id": "2-", "entity_id": prefixed_cover.entity_id},
        )
        res_empty = await flow_empty_prefix.async_step_init()
        assert res_empty["type"] == "abort" and res_empty["reason"] == "cover_missing"
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    # Zero-padded "0004#4#01" issue resolves live "04#4#01" cover (and vice versa)
    padded_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gw.mac}-2-04#4#01", suggested_object_id="routed_04", config_entry=entry
    )
    padded_cover = MyHOMECover(
        hass=hass,
        name="Routed 04",
        entity_name=None,
        device_id="04#4#01",
        who="2",
        where="04",
        interface="01",
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
    )
    padded_cover.hass = hass
    padded_cover.entity_id = padded_reg.entity_id
    padded_cover.registry_entry = padded_reg
    entry.runtime_data.entities["cover"] = {"04#4#01": padded_cover}

    flow_padded = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_0004_4_01",
        {"entry_id": entry.entry_id, "device_id": "0004#4#01", "entity_id": ""},
    )
    assert (await flow_padded.async_step_init())["type"] == "menu"
    # Different interface must NOT match
    flow_diff_iface = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_0004_4_02",
        {"entry_id": entry.entry_id, "device_id": "0004#4#02", "entity_id": padded_cover.entity_id},
    )
    res_diff_iface = await flow_diff_iface.async_step_init()
    assert res_diff_iface["type"] == "abort" and res_diff_iface["reason"] == "cover_missing"
    await padded_cover.async_will_remove_from_hass()

    # 2. Stale/unloaded legacy registry entry ordered before the live WHO=2 entry must not shadow it
    entry.runtime_data.entities["cover"].clear()
    stale_legacy_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gw.mac}-45", suggested_object_id="stale_45", config_entry=entry
    )
    live_45_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gw.mac}-2-45", suggested_object_id="live_45", config_entry=entry
    )
    live_45 = MyHOMECover(
        hass=hass,
        name="Live 45",
        entity_name=None,
        device_id="45",
        who="2",
        where="45",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
    )
    live_45.hass = hass
    live_45.entity_id = live_45_reg.entity_id
    live_45.registry_entry = live_45_reg
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: live_45 if eid == live_45_reg.entity_id else None
    )
    try:
        assert stale_legacy_reg.entity_id != live_45_reg.entity_id
        flow_shadow = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_45",
            {"entry_id": entry.entry_id, "device_id": "45", "entity_id": ""},
        )
        res_shadow = await flow_shadow.async_step_init()
        assert res_shadow["type"] == "menu"
        assert flow_shadow._entity_id == live_45_reg.entity_id
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    # 3. Disabled cover or non-cover domain still present in runtime.entities["cover"] is rejected
    entry.runtime_data.entities["cover"] = {"45": live_45}
    ent_reg.async_update_entity(live_45_reg.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    # Note: live_45.registry_entry still holds the stale pre-disable snapshot!
    flow_disabled = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_45",
        {"entry_id": entry.entry_id, "device_id": "45", "entity_id": live_45_reg.entity_id},
    )
    res_disabled = await flow_disabled.async_step_init()
    assert res_disabled["type"] == "abort" and res_disabled["reason"] == "cover_missing"

    non_cover_stub = SimpleNamespace(
        _who="2",
        _device_id="45",
        _gateway_handler=gw,
        registry_entry=SimpleNamespace(
            domain="light",
            disabled_by=None,
            config_entry_id=entry.entry_id,
        ),
        entity_id="light.not_a_cover",
    )
    entry.runtime_data.entities["cover"] = {"45": non_cover_stub}
    flow_non_cover = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_45",
        {"entry_id": entry.entry_id, "device_id": "45", "entity_id": "light.not_a_cover"},
    )
    res_non_cover = await flow_non_cover.async_step_init()
    assert res_non_cover["type"] == "abort" and res_non_cover["reason"] == "cover_missing"

    # Re-enable for tests 4 & 5
    entry.runtime_data.entities["cover"] = {"45": live_45}
    live_45.registry_entry = ent_reg.async_update_entity(live_45_reg.entity_id, disabled_by=None)

    # 4. Dismiss race (non-eager task scheduling): active A is dismissed via async_remove(), releasing
    #    ownership and scheduling STOP; before A's deferred stop coroutine runs:
    #    (a) Session B claims ownership -> A's deferred stop must NOT stop B.
    #    (b) _run_generation advances -> A's deferred stop must NOT stop the newer movement.
    #    (c) Cover already stopped -> A's deferred stop sends no redundant STOP.
    for race_mode in ("new_owner", "new_gen", "already_stopped"):
        gw.deliveries.clear()
        flow_a = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_45",
            {"entry_id": entry.entry_id, "device_id": "45", "entity_id": live_45.entity_id},
        )
        await flow_a.async_step_timed_close_ready(user_input={})
        assert live_45._manual_timing_owner is flow_a
        assert live_45.is_closing is True

        gw.deliveries.clear()
        deferred_coros = []
        with patch.object(
            hass, "async_create_task", side_effect=lambda coro, *a, **kw: deferred_coros.append(coro)
        ):
            flow_a.async_remove()
        assert len(deferred_coros) == 1
        assert live_45._manual_timing_owner is None

        flow_b = None
        if race_mode == "new_owner":
            flow_b = await async_create_fix_flow(
                hass,
                f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_45",
                {"entry_id": entry.entry_id, "device_id": "45", "entity_id": live_45.entity_id},
            )
            assert live_45.begin_manual_timing(flow_b) is True
        elif race_mode == "new_gen":
            live_45._run_generation += 1
        else:
            live_45._attr_is_closing = False
            live_45._pending_cmd = None
            live_45._probing_p2p_direction = None

        await deferred_coros[0]
        assert gw.deliveries == []
        if flow_b is not None:
            assert live_45._manual_timing_owner is flow_b
            assert live_45.is_closing is True
            live_45.end_manual_timing(flow_b)
        if live_45.is_closing:
            live_45.handle_event(OWNEvent.parse("*2*2*45##"))
            live_45.handle_event(OWNEvent.parse("*2*0*45##"))

    # 5. Mid-run entity_id reuse on timed_close_stop: original cover removed and another cover reuses its
    #    entity_id while Session A is already on timed_close_stop -> Stop aborts cover_missing without stopping
    #    the replacement cover, and dismissing A also sends no STOP.
    gw.deliveries.clear()
    saved_eid = live_45.entity_id
    flow_mid = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_45",
        {"entry_id": entry.entry_id, "device_id": "45", "entity_id": saved_eid},
    )
    step_mid = await flow_mid.async_step_timed_close_ready(user_input={})
    assert step_mid["step_id"] == "timed_close_stop"

    await live_45.async_will_remove_from_hass()
    ent_reg.async_remove(saved_eid)
    hass.states.async_remove(saved_eid)
    ent_reg.async_remove(stale_legacy_reg.entity_id)

    replacement_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gw.mac}-2-46", suggested_object_id="live_45", config_entry=entry
    )
    assert replacement_reg.entity_id == saved_eid
    replacement_cover = MyHOMECover(
        hass=hass,
        name="Replacement 46",
        entity_name=None,
        device_id="46",
        who="2",
        where="46",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
    )
    replacement_cover.hass = hass
    replacement_cover.entity_id = replacement_reg.entity_id
    replacement_cover.registry_entry = replacement_reg
    replacement_cover._attr_is_closing = True
    entry.runtime_data.entities["cover"] = {"46": replacement_cover}

    gw.deliveries.clear()
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: replacement_cover if eid == saved_eid else None
    )
    try:
        res_mid_stop = await flow_mid.async_step_timed_close_stop(user_input={})
        assert res_mid_stop["type"] == "abort" and res_mid_stop["reason"] == "cover_missing"
        assert gw.deliveries == []
        assert replacement_cover.is_closing is True

        flow_mid.async_remove()
        await hass.async_block_till_done()
        assert gw.deliveries == []
        assert replacement_cover.is_closing is True
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    await replacement_cover.async_will_remove_from_hass()
    await prefixed_cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_audit_polish_guards(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cover stale failsafe timeout callback, canonical parity, scope/CONF_MAC=None guards, and dismiss error handling."""
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import AsyncMock

    from homeassistant.const import CONF_MAC
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.entity_component import DATA_INSTANCES
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.cover import MyHOMEScopeCover
    from custom_components.myhome.cover_scope import CoverScope
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        _canonical_cover_device_id,
        async_create_fix_flow,
    )

    # 1. _canonical_cover_device_id delegates to canonical_point_address (numeric 0001..0009 only)
    assert _canonical_cover_device_id("2-0004#4#01") == "04#4#01"
    assert _canonical_cover_device_id("000a") == "000a"
    assert _canonical_cover_device_id("2-0000") == "0000"

    # 2. Scope covers (scope is not None) are rejected even when WHO=2 and device_id matches
    entry, gw, point_cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:14",
        device_id="1",
        where="1",
        interface=None,
        name="Area 1 Scope",
        object_id="area_1_scope",
    )
    area_scope = CoverScope.of("1")
    assert area_scope is not None
    scope_cover = MyHOMEScopeCover(
        hass=hass,
        name="Area 1 Scope",
        entity_name=None,
        device_id="1",
        who="2",
        where="1",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
        scope=area_scope,
    )
    scope_cover.hass = hass
    scope_cover.entity_id = point_cover.entity_id
    scope_cover.registry_entry = point_cover.registry_entry
    assert scope_cover.scope == area_scope
    entry.runtime_data.entities["cover"] = {"1": scope_cover}
    flow_scope = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_1",
        {"entry_id": entry.entry_id, "device_id": "1", "entity_id": scope_cover.entity_id},
    )
    res_scope = await flow_scope.async_step_init()
    assert res_scope["type"] == "abort" and res_scope["reason"] == "cover_missing"

    # 3. Entry with explicit CONF_MAC=None and runtime=None does not stringify "None"
    ent_reg = er.async_get(hass)
    none_mac_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: None})
    none_mac_entry.add_to_hass(hass)
    none_mac_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, "2-55", suggested_object_id="no_mac_cover", config_entry=none_mac_entry
    )
    none_mac_cover = SimpleNamespace(
        _who="2",
        _device_id="55",
        _gateway_handler=SimpleNamespace(config_entry=none_mac_entry),
        entity_id=none_mac_reg.entity_id,
        registry_entry=none_mac_reg,
        _advanced=False,
    )
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: none_mac_cover if eid == none_mac_reg.entity_id else None
    )
    try:
        flow_none_mac = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{none_mac_entry.entry_id}_55",
            {"entry_id": none_mac_entry.entry_id, "device_id": "55", "entity_id": ""},
        )
        res_none_mac = await flow_none_mac.async_step_init()
        assert res_none_mac["type"] == "menu"
        assert flow_none_mac._entity_id == none_mac_reg.entity_id
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    # 4. Stale _restore_on_timeout callback from owner A must not affect owner B's run/timer
    entry2, gw2, cover2 = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:15",
        device_id="51",
        where="51",
        interface=None,
        name="Study Shutter",
        object_id="study_shutter",
    )
    captured_jobs: list[Any] = []

    def _capture_call_later(_hass: Any, _delay: Any, action: Any) -> Any:
        captured_jobs.append(action)
        return lambda: None

    owner_a = object()
    owner_b = object()
    with patch("custom_components.myhome.cover.async_call_later", side_effect=_capture_call_later):
        assert cover2.begin_manual_timing(owner_a) is True
        stale_cb = captured_jobs[0].target
        cover2._manual_timing_owner = owner_b
        assert cover2.begin_manual_timing(owner_b) is True
        b_unsub = cover2._manual_timing_failsafe_unsub
        cover2._attr_is_closing = True
        gw2.deliveries.clear()

        stale_cb(dt_util.utcnow())
        await hass.async_block_till_done()

    assert cover2._manual_timing_owner is owner_b
    assert cover2._manual_timing_failsafe_unsub is b_unsub
    assert cover2._settles_on_timer is False
    assert cover2.is_closing is True
    assert gw2.deliveries == []
    cover2.end_manual_timing(owner_b)
    cover2._attr_is_closing = False

    # 5. HomeAssistantError during async_remove() deferred stop task is caught and logged cleanly
    flow_err = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry2.entry_id}_51",
        {"entry_id": entry2.entry_id, "device_id": "51", "entity_id": cover2.entity_id},
    )
    step_stop = await flow_err.async_step_timed_close_ready(user_input={})
    assert step_stop["step_id"] == "timed_close_stop"
    with (
        caplog.at_level("WARNING"),
        patch.object(
            cover2, "async_stop_cover", AsyncMock(side_effect=HomeAssistantError("Gateway offline"))
        ),
    ):
        flow_err.async_remove()
        await hass.async_block_till_done()
    assert "Failed stopping cover" in caplog.text
    assert "Gateway offline" in caplog.text

    await cover2.async_will_remove_from_hass()
    await scope_cover.async_will_remove_from_hass()
    await point_cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_mid_run_reload_stops_reloaded_cover(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mid-run config-entry reload stops the freshly reloaded idle cover on Submit and Dismiss."""
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock

    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_fix_flow,
    )

    def _spawn_reloaded_cover(
        entry: Any, gw: Any, reg_entry: Any, platform: Any
    ) -> MyHOMECover:
        reloaded = MyHOMECover(
            hass=hass,
            name="Reloaded Shutter",
            entity_name=None,
            device_id="47",
            who="2",
            where="47",
            interface=None,
            advanced=False,
            manufacturer="BTicino",
            model="Shutter / Cover",
            gateway=gw,
            travel_time=25,
        )
        reloaded.hass = hass
        reloaded.entity_id = reg_entry.entity_id
        reloaded.registry_entry = reg_entry
        reloaded.platform = platform
        entry.runtime_data.entities["cover"] = {"47": reloaded}
        return reloaded

    entry, gw_old, cover_old = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:16",
        device_id="47",
        where="47",
        interface=None,
        name="Reloaded Shutter",
        object_id="reloaded_shutter",
    )
    reg_entry = er.async_get(hass).async_get(cover_old.entity_id)
    assert reg_entry is not None
    orig_platform = cover_old.platform

    # 1. Submit on timed_close_stop after mid-run config-entry reload stops the reloaded cover.
    flow_submit = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47",
        {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_old.entity_id},
    )
    assert (await flow_submit.async_step_timed_close_ready(user_input={}))["step_id"] == "timed_close_stop"
    assert cover_old.is_closing is True

    # Simulate entry reload: old cover removed, new gateway & idle cover loaded
    await cover_old.async_will_remove_from_hass()
    gw_old.deliveries.clear()
    gw_new = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:17",
        device_id="99",
        where="99",
        interface=None,
        name="Dummy",
        object_id="dummy_reloaded",
    )[1]
    gw_new.config_entry = entry
    gw_new.mac = gw_old.mac
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    assert cover_new.is_closing is False
    assert cover_new._manual_timing_owner is None

    res_submit = await flow_submit.async_step_timed_close_stop(user_input={})
    assert res_submit["type"] == "menu"
    assert res_submit["step_id"] == "timed_close_retry"
    assert gw_old.deliveries == []
    assert any(frame == "*2*0*47##" for frame, _ in gw_new.deliveries)

    # 2. HomeAssistantError while stopping reloaded cover on Submit aborts save_failed cleanly.
    gw_new.deliveries.clear()
    flow_submit_err = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47",
        {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_new.entity_id},
    )
    assert (await flow_submit_err.async_step_timed_close_ready(user_input={}))["step_id"] == "timed_close_stop"
    await cover_new.async_will_remove_from_hass()
    cover_new_2 = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    with patch.object(
        cover_new_2, "async_stop_and_wait_written", AsyncMock(side_effect=HomeAssistantError("Bus down"))
    ):
        res_err = await flow_submit_err.async_step_timed_close_stop(user_input={})
    assert res_err["type"] == "abort"
    assert res_err["reason"] == "save_failed"

    # 3. Dismiss (async_remove) after mid-run reload stops the freshly reloaded idle cover.
    gw_new.deliveries.clear()
    flow_dismiss = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47",
        {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_new_2.entity_id},
    )
    assert (await flow_dismiss.async_step_timed_open_ready(user_input={}))["step_id"] == "timed_open_stop"
    await cover_new_2.async_will_remove_from_hass()
    gw_new.deliveries.clear()
    cover_new_3 = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)

    flow_dismiss.async_remove()
    await hass.async_block_till_done()
    assert any(frame == "*2*0*47##" for frame, _ in gw_new.deliveries)

    # 4. Reloaded cover already claimed by Session B or already moving MUST NOT be stopped
    #    on either Submit or Dismiss (preserving #1060 session-ownership guarantees).
    for guard_mode in ("session_b", "panel", "already_moving"):
        gw_new.deliveries.clear()
        flow_guard_submit = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47",
            {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_new_3.entity_id},
        )
        assert (await flow_guard_submit.async_step_timed_close_ready(user_input={}))["step_id"] == "timed_close_stop"
        await cover_new_3.async_will_remove_from_hass()
        cover_new_3 = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
        gw_new.deliveries.clear()

        session_b = object()
        if guard_mode == "session_b":
            assert cover_new_3.begin_manual_timing(session_b) is True
        elif guard_mode == "panel":
            cover_new_3._calibration = MagicMock(active=True)
        else:
            cover_new_3._attr_is_opening = True

        res_guard = await flow_guard_submit.async_step_timed_close_stop(user_input={})
        assert res_guard["step_id"] == "timed_close_retry"
        assert gw_new.deliveries == []

        if guard_mode == "session_b":
            cover_new_3.end_manual_timing(session_b)
        elif guard_mode == "panel":
            cover_new_3._calibration = None
        else:
            cover_new_3._attr_is_opening = False

        # Same guard on Dismiss (async_remove)
        flow_guard_dismiss = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47",
            {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_new_3.entity_id},
        )
        assert (await flow_guard_dismiss.async_step_timed_close_ready(user_input={}))["step_id"] == "timed_close_stop"
        await cover_new_3.async_will_remove_from_hass()
        cover_new_3 = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
        gw_new.deliveries.clear()
        if guard_mode == "session_b":
            assert cover_new_3.begin_manual_timing(session_b) is True
        elif guard_mode == "panel":
            cover_new_3._calibration = MagicMock(active=True)
        else:
            cover_new_3._attr_is_opening = True

        flow_guard_dismiss.async_remove()
        await hass.async_block_till_done()
        assert gw_new.deliveries == []
        if guard_mode == "session_b":
            cover_new_3.end_manual_timing(session_b)
        elif guard_mode == "panel":
            cover_new_3._calibration = None
        else:
            cover_new_3._attr_is_opening = False

    # 5. Dismiss race on reloaded cover: deferred stop skips if cover starts moving before task runs,
    #    and catches HomeAssistantError cleanly when reloaded stop fails.
    gw_new.deliveries.clear()
    flow_race = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47",
        {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_new_3.entity_id},
    )
    assert (await flow_race.async_step_timed_close_ready(user_input={}))["step_id"] == "timed_close_stop"
    await cover_new_3.async_will_remove_from_hass()
    cover_new_3 = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    gw_new.deliveries.clear()

    deferred_coros = []
    with patch.object(
        hass, "async_create_task", side_effect=lambda coro, *a, **kw: deferred_coros.append(coro)
    ):
        flow_race.async_remove()
    assert len(deferred_coros) == 1
    cover_new_3._attr_is_opening = True
    await deferred_coros[0]
    assert gw_new.deliveries == []
    cover_new_3._attr_is_opening = False

    # HomeAssistantError on reloaded dismiss stop
    flow_dismiss_err = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47",
        {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_new_3.entity_id},
    )
    assert (await flow_dismiss_err.async_step_timed_close_ready(user_input={}))["step_id"] == "timed_close_stop"
    await cover_new_3.async_will_remove_from_hass()
    cover_new_3 = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    with (
        caplog.at_level("WARNING"),
        patch.object(
            cover_new_3, "async_stop_cover", AsyncMock(side_effect=HomeAssistantError("Reloaded bus offline"))
        ),
    ):
        flow_dismiss_err.async_remove()
        await hass.async_block_till_done()
    assert "Reloaded bus offline" in caplog.text

    await cover_new_3.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_manual_calibration_repair_flow_mid_run_reload_discovered_motion(
    hass: HomeAssistant,
) -> None:
    """Mid-run reload stops cover_new when startup discovery reports same-direction motion, while guarding fresh commands and opposite runs."""
    import asyncio
    from types import SimpleNamespace
    from typing import Any

    from homeassistant.helpers import entity_registry as er
    from OWNd.message import OWNEvent

    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        _can_stop_reloaded_cover,
        async_create_fix_flow,
    )

    def _spawn_reloaded_cover(
        entry: Any, gw: Any, reg_entry: Any, platform: Any
    ) -> MyHOMECover:
        reloaded = MyHOMECover(
            hass=hass,
            name="Reloaded Discovered Shutter",
            entity_name=None,
            device_id="47",
            who="2",
            where="47",
            interface=None,
            advanced=False,
            manufacturer="BTicino",
            model="Shutter / Cover",
            gateway=gw,
            travel_time=25,
        )
        reloaded.hass = hass
        reloaded.entity_id = reg_entry.entity_id
        reloaded.registry_entry = reg_entry
        reloaded.platform = platform
        entry.runtime_data.entities["cover"] = {"47": reloaded}
        return reloaded

    entry, gw_old, cover_old = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:18",
        device_id="47",
        where="47",
        interface=None,
        name="Reloaded Discovered Shutter",
        object_id="reloaded_discovered_shutter",
    )
    reg_entry = er.async_get(hass).async_get(cover_old.entity_id)
    assert reg_entry is not None
    orig_platform = cover_old.platform
    gw_new = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:19",
        device_id="98",
        where="98",
        interface=None,
        name="Dummy Reload GW",
        object_id="dummy_reload_gw",
    )[1]
    gw_new.config_entry = entry
    gw_new.mac = gw_old.mac
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_47"
    issue_data = {"entry_id": entry.entry_id, "device_id": "47", "entity_id": cover_old.entity_id}

    # 1. Submit on timed_close_stop after reload + startup bus discovery (*2*2*47##) stops cover_new.
    flow_close_submit = await async_create_fix_flow(hass, issue_id, issue_data)
    assert (await flow_close_submit.async_step_timed_close_ready(user_input={}))["step_id"] == "timed_close_stop"
    await cover_old.async_will_remove_from_hass()
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    gw_new.deliveries.clear()
    cover_new.handle_event(OWNEvent.parse("*2*2*47##"))
    assert cover_new.is_closing is True
    assert cover_new._wall_settle_unsub is not None

    res_close = await flow_close_submit.async_step_timed_close_stop(user_input={})
    assert res_close["type"] == "menu" and res_close["step_id"] == "timed_close_retry"
    assert any(frame == "*2*0*47##" for frame, _ in gw_new.deliveries)
    assert cover_new._wall_settle_unsub is None

    # 2. Submit on timed_open_stop after reload + startup bus discovery (*2*1*47##) stops cover_new.
    flow_open_submit = await async_create_fix_flow(hass, issue_id, issue_data)
    assert (await flow_open_submit.async_step_timed_open_ready(user_input={}))["step_id"] == "timed_open_stop"
    await cover_new.async_will_remove_from_hass()
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    gw_new.deliveries.clear()
    cover_new.handle_event(OWNEvent.parse("*2*1*47##"))
    assert cover_new.is_opening is True

    res_open = await flow_open_submit.async_step_timed_open_stop(user_input={})
    assert res_open["type"] == "menu" and res_open["step_id"] == "timed_open_retry"
    assert any(frame == "*2*0*47##" for frame, _ in gw_new.deliveries)

    # 3. Dismiss (async_remove) after reload + startup bus discovery (*2*2*47## & *2*1*47##) stops cover_new.
    for direction, discovery_frame in (("close", "*2*2*47##"), ("open", "*2*1*47##")):
        flow_dismiss = await async_create_fix_flow(hass, issue_id, issue_data)
        if direction == "close":
            await flow_dismiss.async_step_timed_close_ready(user_input={})
        else:
            await flow_dismiss.async_step_timed_open_ready(user_input={})
        await cover_new.async_will_remove_from_hass()
        cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
        gw_new.deliveries.clear()
        cover_new.handle_event(OWNEvent.parse(discovery_frame))

        flow_dismiss.async_remove()
        await hass.async_block_till_done()
        assert any(frame == "*2*0*47##" for frame, _ in gw_new.deliveries)

    # 4. Opposite direction or fresh HA command on cover_new MUST NOT be stopped (Submit and Dismiss).
    for direction, opp_frame in (("close", "*2*1*47##"), ("open", "*2*2*47##")):
        flow_opp = await async_create_fix_flow(hass, issue_id, issue_data)
        if direction == "close":
            await flow_opp.async_step_timed_close_ready(user_input={})
        else:
            await flow_opp.async_step_timed_open_ready(user_input={})
        await cover_new.async_will_remove_from_hass()
        cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
        gw_new.deliveries.clear()
        cover_new.handle_event(OWNEvent.parse(opp_frame))
        if direction == "close":
            res_opp = await flow_opp.async_step_timed_close_stop(user_input={})
            assert res_opp["step_id"] == "timed_close_retry"
        else:
            res_opp = await flow_opp.async_step_timed_open_stop(user_input={})
            assert res_opp["step_id"] == "timed_open_retry"
        assert gw_new.deliveries == []

    # Fresh HA command in SAME direction on cover_new sets _pending_cmd/_move_written/_stop_task -> skipped.
    flow_fresh_ha = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_fresh_ha.async_step_timed_close_ready(user_input={})
    await cover_new.async_will_remove_from_hass()
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    await cover_new.async_close_cover()
    gw_new.deliveries.clear()
    res_fresh = await flow_fresh_ha.async_step_timed_close_stop(user_input={})
    assert res_fresh["step_id"] == "timed_close_retry"
    assert gw_new.deliveries == []
    assert cover_new.is_closing is True

    flow_fresh_dismiss = await async_create_fix_flow(hass, issue_id, issue_data)
    await cover_new.async_stop_cover()
    await flow_fresh_dismiss.async_step_timed_close_ready(user_input={})
    await cover_new.async_will_remove_from_hass()
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    await cover_new.async_close_cover()
    gw_new.deliveries.clear()
    flow_fresh_dismiss.async_remove()
    await hass.async_block_till_done()
    assert gw_new.deliveries == []

    # 5. Deferred async_remove() races on reloaded cover:
    #    (a) idle at remove -> startup discovery *2*2*47## arrives before deferred task -> STILL stops
    await cover_new.async_stop_cover()
    flow_race_discover = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_race_discover.async_step_timed_close_ready(user_input={})
    await cover_new.async_will_remove_from_hass()
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    gw_new.deliveries.clear()
    deferred: list[Any] = []
    with patch.object(hass, "async_create_task", side_effect=lambda coro, *a, **kw: deferred.append(coro)):
        flow_race_discover.async_remove()
    assert len(deferred) == 1
    cover_new.handle_event(OWNEvent.parse("*2*2*47##"))
    await deferred.pop()
    assert any(frame == "*2*0*47##" for frame, _ in gw_new.deliveries)

    #    (b) idle at remove -> *2*0*47## arrives (already stopped, gen bumped) before deferred task -> skips
    flow_race_idle_stop = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_race_idle_stop.async_step_timed_close_ready(user_input={})
    await cover_new.async_will_remove_from_hass()
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    gw_new.deliveries.clear()
    with patch.object(hass, "async_create_task", side_effect=lambda coro, *a, **kw: deferred.append(coro)):
        flow_race_idle_stop.async_remove()
    assert len(deferred) == 1
    cover_new.handle_event(OWNEvent.parse("*2*0*47##"))
    await deferred.pop()
    assert gw_new.deliveries == []

    #    (c) moving at remove (*2*2*47##) -> *2*0*47## stops it before deferred task -> skips
    flow_race_moving_stop = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_race_moving_stop.async_step_timed_close_ready(user_input={})
    await cover_new.async_will_remove_from_hass()
    cover_new = _spawn_reloaded_cover(entry, gw_new, reg_entry, orig_platform)
    cover_new.handle_event(OWNEvent.parse("*2*2*47##"))
    gw_new.deliveries.clear()
    with patch.object(hass, "async_create_task", side_effect=lambda coro, *a, **kw: deferred.append(coro)):
        flow_race_moving_stop.async_remove()
    assert len(deferred) == 1
    cover_new.handle_event(OWNEvent.parse("*2*0*47##"))
    await deferred.pop()
    assert gw_new.deliveries == []

    # 6. Exhaustive guard checks for _can_stop_reloaded_cover
    assert _can_stop_reloaded_cover(SimpleNamespace(), "close") is False
    active_task = asyncio.create_task(asyncio.sleep(10))
    try:
        for bad_attrs in (
            {"is_calibrating": True},
            {"_manual_timing_owner": object()},
            {"_pending_cmd": "close"},
            {"_provisional_write_ts": 100.0},
            {"_move_written": object()},
            {"_pre_move_stop_gen": 1},
            {"_is_tilting": True},
            {"_calibrating": True},
            {"_following_scope": True},
            {"_stop_task": active_task},
        ):
            stub = SimpleNamespace(
                async_stop_cover=lambda: None,
                is_opening=False,
                is_closing=True,
                **bad_attrs,
            )
            assert _can_stop_reloaded_cover(stub, "close") is False
        assert _can_stop_reloaded_cover(
            SimpleNamespace(async_stop_cover=lambda: None, is_opening=False, is_closing=True),
            None,
        ) is False
    finally:
        active_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active_task

    # 7. Minor 1: real MyHOMECover promoted to native between preflight and save surfaces
    #    fix_flow.error.cover_reports_position cleanly via ServiceValidationError.
    cover_new._advanced = True
    flow_native_save = await async_create_fix_flow(hass, issue_id, issue_data)
    res_native_err = await flow_native_save._async_validate_and_save(
        "manual_entry",
        cover_new,
        cover_new.entity_id,
        {"travel_time_down": 20.0, "travel_time_up": 20.0},
        {"name": "Reloaded Discovered Shutter"},
    )
    assert res_native_err["type"] == "form"
    assert res_native_err["errors"] == {"base": "cover_reports_position"}

    await cover_new.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_cutoff_repair_simple_abort_reset_visibility_and_alias_cleanup(
    hass: HomeAssistant,
) -> None:
    """Cutoff repair hides reset_default when uncalibrated, aborts explicit simple, and cleans 000X aliases."""
    from homeassistant.components import persistent_notification

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        ISSUE_COVER_LEGACY_CUTOFF,
        async_create_cover_cutoff_issue,
        async_create_fix_flow,
        async_delete_cover_cutoff_issue,
        cover_calibration_notification_id,
    )

    entry, _gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:22",
        device_id="21",
        where="21",
        interface=None,
        name="Office Blind",
        object_id="office_blind",
    )
    issue_reg = ir.async_get(hass)

    async_create_cover_cutoff_issue(
        hass, entry.entry_id, "21", cover.entity_id, "Office Blind", 60.0, 61.0
    )
    cutoff_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21"
    issue = issue_reg.async_get_issue(DOMAIN, cutoff_id)
    assert issue is not None

    # 1. No stored record -> reset_default hidden; with stored record -> reset_default visible
    assert cover.stored_record() is None
    flow = await async_create_fix_flow(hass, cutoff_id, issue.data)
    step = await flow.async_step_init()
    assert step["type"] == "menu" and step["step_id"] == "init"
    assert step["menu_options"] == ["timed_close_ready", "manual_entry"]

    hass.config_entries.async_update_entry(
        entry,
        options={CONF_COVER_TRAVEL_TIMES: {"21": {"down": 22.0, "up": 23.0, "source": "manual"}}},
    )
    assert cover.stored_record() == {"down": 22.0, "up": 23.0, "source": "manual"}
    step_stored = await flow.async_step_init()
    assert step_stored["menu_options"] == ["timed_close_ready", "manual_entry", "reset_default"]

    # 2. Explicit strategy: simple cover aborts cover_not_calibratable and deletes cutoff issue
    cover._strategy_name = "simple"
    res_simple = await flow.async_step_init()
    assert res_simple["type"] == "abort" and res_simple["reason"] == "cover_not_calibratable"
    assert issue_reg.async_get_issue(DOMAIN, cutoff_id) is None

    # 3. async_delete_cover_cutoff_issue deletes canonical + 000X alias issues and dismisses both notifications
    async_create_cover_cutoff_issue(hass, entry.entry_id, "0004", None, "Hall 04", 60.0, 61.0)
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_0004") is not None
    with patch.object(persistent_notification, "async_dismiss") as mock_dismiss:
        async_delete_cover_cutoff_issue(hass, entry.entry_id, "04")
        dismissed_ids = [call.args[1] for call in mock_dismiss.call_args_list]
        assert cover_calibration_notification_id(entry.entry_id, "04") in dismissed_ids
        assert cover_calibration_notification_id(entry.entry_id, "0004") in dismissed_ids
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_0004") is None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_0004") is None

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_cutoff_repair_mh201_settle_timing_stop_delivery_dim10_and_concurrency_guards(
    hass: HomeAssistant,
) -> None:
    """Verify MH201 settle timing fix, stop-delivery/offline races, mid-run Dim10/disable stops, busy guards, and cross-reload identity guard."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er
    from OWNd.message import OWNEvent

    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        _async_stop_cover_and_wait,
        async_create_fix_flow,
    )

    entry, gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:24",
        device_id="32",
        where="32",
        interface=None,
        name="Patio Screen",
        object_id="patio_screen",
    )
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_32"
    issue_data = {
        "entry_id": entry.entry_id,
        "device_id": "32",
        "entity_id": cover.entity_id,
        "cover_name": "Patio Screen",
        "reason": "cutoff",
        "limit": "60",
        "seconds": "61.0",
    }

    # 1. _async_stop_cover_and_wait fallback for cover stubs without async_stop_and_wait_written
    stub = SimpleNamespace(async_stop_cover=AsyncMock())
    assert await _async_stop_cover_and_wait(stub) is True
    stub.async_stop_cover.assert_awaited_once()

    # 2. MH201/MH202 PRE_MOVE_STOP_SETTLE_DELAY (0.6 s) fallback timing fix + synchronous motor-start echo branch
    fake_now = [100.0]

    async def _advance_sleep(delay: float) -> None:
        fake_now[0] += delay

    cover._stop_before_move = True
    flow_mh201 = await async_create_fix_flow(hass, issue_id, issue_data)
    with (
        patch.object(cover, "_omits_bus_pre_move_stop", return_value=True),
        patch("custom_components.myhome.cover.asyncio.sleep", side_effect=_advance_sleep),
        patch("custom_components.myhome.cover.time.monotonic", side_effect=lambda: fake_now[0]),
        patch("custom_components.myhome.repairs.time.monotonic", side_effect=lambda: fake_now[0]),
    ):
        await flow_mh201.async_step_timed_close_ready(user_input={})
        assert flow_mh201._run_started_at == pytest.approx(100.6, abs=0.01)
        fake_now[0] += 20.0
        res_mh = await flow_mh201.async_step_timed_close_stop(user_input={})
    assert res_mh["step_id"] == "timed_close_check"
    assert res_mh["description_placeholders"]["down"] == "20.0"
    cover.handle_event(OWNEvent.parse("*2*0*32##"))

    cover._stop_before_move = None
    orig_close = cover.async_close_cover

    async def _close_with_sync_echo() -> None:
        await orig_close()
        with patch("custom_components.myhome.cover.time.monotonic", return_value=500.25):
            cover.handle_event(OWNEvent.parse("*2*2*32##"))

    with patch.object(cover, "async_close_cover", side_effect=_close_with_sync_echo):
        await flow_mh201.async_step_timed_close_ready(user_input={})
    assert flow_mh201._run_started_at == pytest.approx(500.25)
    flow_mh201.async_remove()
    await hass.async_block_till_done()
    cover.handle_event(OWNEvent.parse("*2*0*32##"))

    # 3. _actuation_unconfirmed (_pending_cmd without is_closing) triggers STOP cleanup on failed _start_motion
    flow_unc = await async_create_fix_flow(hass, issue_id, issue_data)

    async def _fake_unconfirmed_close() -> None:
        cover._pending_cmd = "close"

    with (
        patch.object(cover, "async_close_cover", side_effect=_fake_unconfirmed_close),
        patch.object(cover, "async_stop_and_wait_written", AsyncMock(return_value=True)) as mock_stop,
    ):
        res_unc = await flow_unc.async_step_timed_close_ready(user_input={})
    assert res_unc["step_id"] == "timed_close_retry"
    mock_stop.assert_awaited_once()
    cover._pending_cmd = None

    # 4. Stop-delivery failure (stop_ok=False) & offline vs online handling, plus live _run_started_at refresh
    flow_stop = await async_create_fix_flow(hass, issue_id, issue_data)

    # 4a. Delayed motor-start echo sets cover._run_started_at AFTER _start_motion; _stop_motion_and_measure refreshes started_at
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=100.0):
        await flow_stop.async_step_timed_close_ready(user_input={})
    assert flow_stop._run_started_at == pytest.approx(100.0)
    with patch("custom_components.myhome.cover.time.monotonic", return_value=101.2):
        cover.handle_event(OWNEvent.parse("*2*2*32##"))
    assert cover._run_started_at == pytest.approx(101.2)

    orig_send = gw.send.side_effect

    async def _send_stop_echo_at_121_2(message):
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(121.2)
        gw.deliveries.append((str(message), fut))
        if str(message) == "*2*0*32##":
            with patch("custom_components.myhome.cover.time.monotonic", return_value=121.2):
                cover.handle_event(OWNEvent.parse("*2*0*32##"))
        return fut

    gw.send.side_effect = _send_stop_echo_at_121_2
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=121.2):
        res_exact = await flow_stop.async_step_timed_close_stop(user_input={})
    gw.send.side_effect = orig_send
    assert res_exact["step_id"] == "timed_close_check"
    assert res_exact["description_placeholders"]["down"] == "20.0"

    # 4b. Failed stop write while online -> rejects measurement and routes to *_retry
    await flow_stop.async_step_timed_close_ready(user_input={})
    with patch.object(cover, "async_stop_and_wait_written", AsyncMock(return_value=False)):
        res_fail_close = await flow_stop.async_step_timed_close_stop(user_input={})
    assert res_fail_close["step_id"] == "timed_close_retry"
    assert flow_stop._measured_down is None
    cover._attr_is_closing = False

    await flow_stop.async_step_timed_open_ready(user_input={})
    with patch.object(cover, "async_stop_and_wait_written", AsyncMock(return_value=False)):
        res_fail_open = await flow_stop.async_step_timed_open_stop(user_input={})
    assert res_fail_open["step_id"] == "timed_open_retry"
    cover._attr_is_opening = False

    # 4c. Failed stop write when gateway drops offline mid-stop -> aborts cover_unavailable
    for start_fn, stop_fn, flag_attr in (
        (flow_stop.async_step_timed_close_ready, flow_stop.async_step_timed_close_stop, "_attr_is_closing"),
        (flow_stop.async_step_timed_open_ready, flow_stop.async_step_timed_open_stop, "_attr_is_opening"),
    ):
        gw.available = True
        await start_fn(user_input={})

        async def _drop_gw_and_fail() -> bool:
            gw.available = False
            return False

        with patch.object(cover, "async_stop_and_wait_written", side_effect=_drop_gw_and_fail):
            res_off = await stop_fn(user_input={})
        assert res_off["type"] == "abort" and res_off["reason"] == "cover_unavailable"
        setattr(cover, flag_attr, False)
    gw.available = True

    # 4d. Stop write returns True, echo loop finishes, yet _cover_is_moving_or_settling remains True -> retry
    await flow_stop.async_step_timed_close_ready(user_input={})
    with (
        patch.object(cover, "async_stop_and_wait_written", AsyncMock(return_value=True)),
        patch("custom_components.myhome.repairs.asyncio.sleep", AsyncMock()),
    ):
        res_still_moving = await flow_stop.async_step_timed_close_stop(user_input={})
    assert res_still_moving["step_id"] == "timed_close_retry"
    cover._attr_is_closing = False

    # 5. _motion_error_abort returns cover_unavailable when gateway drops inside HomeAssistantError
    async def _drop_and_raise(*_a, **_kw):
        gw.available = False
        raise HomeAssistantError("Socket closed")

    gw.available = True
    await flow_stop.async_step_timed_close_ready(user_input={})
    with patch.object(cover, "async_stop_and_wait_written", side_effect=_drop_and_raise):
        res_err_off = await flow_stop.async_step_timed_close_stop(user_input={})
    assert res_err_off["type"] == "abort" and res_err_off["reason"] == "cover_unavailable"
    cover._attr_is_closing = False
    gw.available = True

    # 6. Mid-run Dim 10 auto-promotion & mid-run entity disablement stop the moving motor
    flow_dim10_stop = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_dim10_stop.async_step_timed_close_ready(user_input={})
    assert cover.is_closing is True
    gw.deliveries.clear()
    cover._promote_to_native_strategy(50)
    assert cover._advanced is True and cover.is_closing is True
    res_dim10 = await flow_dim10_stop.async_step_timed_close_stop(user_input={})
    await hass.async_block_till_done()
    assert res_dim10["type"] == "abort" and res_dim10["reason"] == "cover_reports_position"
    assert any(frame == "*2*0*32##" for frame, _ in gw.deliveries)
    cover.handle_event(OWNEvent.parse("*2*0*32##"))
    cover._advanced = False
    hass.config_entries.async_update_entry(entry, options={})

    flow_dim10_rm = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_dim10_rm.async_step_timed_open_ready(user_input={})
    assert cover.is_opening is True
    gw.deliveries.clear()
    cover._promote_to_native_strategy(50)
    flow_dim10_rm.async_remove()
    await hass.async_block_till_done()
    assert any(frame == "*2*0*32##" for frame, _ in gw.deliveries)
    cover.handle_event(OWNEvent.parse("*2*0*32##"))
    cover._advanced = False
    hass.config_entries.async_update_entry(entry, options={})

    flow_dis = await async_create_fix_flow(hass, issue_id, issue_data)
    await flow_dis.async_step_timed_close_ready(user_input={})
    assert cover.is_closing is True
    gw.deliveries.clear()
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity(cover.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    res_dis = await flow_dis.async_step_timed_close_stop(user_input={})
    await hass.async_block_till_done()
    assert res_dis["type"] == "abort" and res_dis["reason"] == "cover_missing"
    assert any(frame == "*2*0*32##" for frame, _ in gw.deliveries)
    cover.handle_event(OWNEvent.parse("*2*0*32##"))
    cover.registry_entry = ent_reg.async_update_entity(cover.entity_id, disabled_by=None)

    # 7. Concurrent calibration busy guards on begin_manual_timing, _async_validate_and_save, and async_step_reset_default
    flow_busy = await async_create_fix_flow(hass, issue_id, issue_data)
    with patch.object(cover, "begin_manual_timing", return_value=False):
        res_bmt = await flow_busy.async_step_timed_close_ready(user_input={})
    assert res_bmt["type"] == "abort" and res_bmt["reason"] == "calibration_in_progress"
    cover._manual_timing_owner = object()
    res_busy_save = await flow_busy.async_step_manual_entry(
        user_input={"travel_time_down": 20.0, "travel_time_up": 20.0}
    )
    assert res_busy_save["type"] == "abort" and res_busy_save["reason"] == "calibration_in_progress"
    res_busy_rst = await flow_busy.async_step_reset_default(user_input={})
    assert res_busy_rst["type"] == "abort" and res_busy_rst["reason"] == "calibration_in_progress"
    cover._manual_timing_owner = None

    # 8. Cross-reload _open_stopped_cover identity guard prevents stamping reloaded cover with matching _run_generation
    flow_rel_id = await async_create_fix_flow(hass, issue_id, issue_data)
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=200.0):
        await flow_rel_id.async_step_timed_open_ready(user_input={})
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=220.0):
        await flow_rel_id.async_step_timed_open_stop(user_input={})
        cover.handle_event(OWNEvent.parse("*2*0*32##"))
    confirmed_gen = flow_rel_id._open_stopped_gen

    reg_32 = ent_reg.async_get(cover.entity_id)
    assert reg_32 is not None
    await cover.async_will_remove_from_hass()
    reloaded_32 = MyHOMECover(
        hass=hass,
        name="Patio Screen",
        entity_name=None,
        device_id="32",
        who="2",
        where="32",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
    )
    reloaded_32.hass = hass
    reloaded_32.entity_id = reg_32.entity_id
    reloaded_32.registry_entry = reg_32
    reloaded_32.async_write_ha_state = cover.async_write_ha_state
    reloaded_32.async_schedule_update_ha_state = cover.async_schedule_update_ha_state
    reloaded_32._run_generation = confirmed_gen  # exact generation collision across reload!
    reloaded_32._attr_current_cover_position = None
    entry.runtime_data.entities["cover"] = {"32": reloaded_32}

    done_rel = await flow_rel_id.async_step_confirm_save(
        user_input={"travel_time_down": 20.0, "travel_time_up": 20.0}
    )
    assert done_rel["type"] == "create_entry"
    assert reloaded_32.current_cover_position is None  # NOT stamped across reload!

    await reloaded_32.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_repair_panel_calibration_bus_contention_and_same_cover_guards(
    hass: HomeAssistant,
) -> None:
    """Gateway-wide and same-cover panel calibration block Repairs motion, save, and reset with zero bus frames."""
    from types import SimpleNamespace

    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.cover_profiles import DATA_KEY, get_store
    from custom_components.myhome.repairs import (
        ISSUE_COVER_LEGACY_CUTOFF,
        _can_stop_reloaded_cover,
        async_create_fix_flow,
        async_sync_legacy_cover_cutoff_issues,
    )

    entry, gw, cover_a = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:31",
        device_id="21",
        where="21",
        interface=None,
        name="Living Shutter A",
        object_id="living_shutter_a",
        options={CONF_COVER_TRAVEL_TIMES: {"21": {"down": 61.0, "up": 61.0}}},
        calibration={"down": 61.0, "up": 61.0},
    )
    # Add Cover B on the SAME gateway and Cover C on a DIFFERENT gateway.
    ent_reg = er.async_get(hass)
    reg_b = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gw.mac}-2-22",
        suggested_object_id="living_shutter_b",
        config_entry=entry,
    )
    cover_b = MyHOMECover(
        hass=hass,
        name="Living Shutter B",
        entity_name=None,
        device_id="22",
        who="2",
        where="22",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
    )
    cover_b.hass = hass
    cover_b.entity_id = reg_b.entity_id
    cover_b.registry_entry = reg_b
    entry.runtime_data.entities["cover"]["22"] = cover_b

    entry2, _gw2, cover_c = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:32",
        device_id="21",
        where="21",
        interface=None,
        name="Other Gateway Shutter C",
        object_id="other_gw_shutter_c",
    )

    async_sync_legacy_cover_cutoff_issues(
        hass,
        entry.entry_id,
        [
            {
                "device_id": "21",
                "entity_id": cover_a.entity_id,
                "name": "Living Shutter A",
                "down": 61.0,
                "up": 61.0,
            }
        ],
    )
    issue_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_21"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None

    store = get_store(hass, entry.entry_id)

    # 1. Cover B calibrating in the MyHOME panel (active=True AND waiting_for_stop reservation pending)
    #    must block Cover A across guided close, guided open, manual save, confirm save, and reset
    #    with calibration_in_progress and ZERO SCS bus frames on Cover A.
    for session_b in (
        SimpleNamespace(active=True, reservation=SimpleNamespace(pending=False)),
        SimpleNamespace(active=False, reservation=SimpleNamespace(pending=True)),
        object(),
    ):
        store.calibration = cover_b._calibration = session_b
        assert cover_a._calibration is None
        gw.deliveries.clear()

        flow_a = await async_create_fix_flow(hass, issue_id, issue.data)
        assert flow_a._is_busy_with_other_calibration(cover_a) is True

        res_close = await flow_a.async_step_timed_close_ready(user_input={})
        assert res_close["type"] == "abort" and res_close["reason"] == "calibration_in_progress"
        assert gw.deliveries == []
        assert cover_a._manual_timing_owner is None
        assert cover_a._settles_on_timer is True

        res_open = await flow_a.async_step_timed_open_ready(user_input={})
        assert res_open["type"] == "abort" and res_open["reason"] == "calibration_in_progress"
        assert gw.deliveries == []

        res_manual = await flow_a.async_step_manual_entry(
            user_input={"travel_time_down": 25.0, "travel_time_up": 26.0}
        )
        assert res_manual["type"] == "abort" and res_manual["reason"] == "calibration_in_progress"

        res_confirm = await flow_a.async_step_confirm_save(
            user_input={"travel_time_down": 25.0, "travel_time_up": 26.0}
        )
        assert res_confirm["type"] == "abort" and res_confirm["reason"] == "calibration_in_progress"

        res_reset = await flow_a.async_step_reset_default(user_input={})
        assert res_reset["type"] == "abort" and res_reset["reason"] == "calibration_in_progress"
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

        # Unrelated gateway (entry2 / cover_c) is NOT blocked by entry1's panel calibration.
        flow_c = await async_create_fix_flow(
            hass,
            f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry2.entry_id}_21",
            {"entry_id": entry2.entry_id, "device_id": "21", "entity_id": cover_c.entity_id},
        )
        assert flow_c._is_busy_with_other_calibration(cover_c) is False

    # Ended/interrupted panel session (active=False, reservation.pending=False) no longer holds the gateway.
    ended_session = SimpleNamespace(active=False, reservation=SimpleNamespace(pending=False))
    store.calibration = cover_b._calibration = ended_session
    assert flow_a._is_busy_with_other_calibration(cover_a) is False
    store.calibration = cover_b._calibration = None

    # 2. Same-cover panel calibration blocks reset_default (calibration_in_progress, NOT save_failed),
    #    guided motion (zero frames), and manual save — even when only cover._calibration is set.
    session_a = SimpleNamespace(active=True, reservation=SimpleNamespace(pending=False))
    cover_a._calibration = session_a
    gw.deliveries.clear()
    flow_same = await async_create_fix_flow(hass, issue_id, issue.data)
    assert flow_same._is_busy_with_other_calibration(cover_a) is True

    res_same_reset = await flow_same.async_step_reset_default(user_input={})
    assert res_same_reset["type"] == "abort" and res_same_reset["reason"] == "calibration_in_progress"

    res_same_close = await flow_same.async_step_timed_close_ready(user_input={})
    assert res_same_close["type"] == "abort" and res_same_close["reason"] == "calibration_in_progress"
    assert gw.deliveries == []

    res_same_save = await flow_same.async_step_manual_entry(
        user_input={"travel_time_down": 25.0, "travel_time_up": 26.0}
    )
    assert res_same_save["type"] == "abort" and res_same_save["reason"] == "calibration_in_progress"

    # Also verify _can_stop_reloaded_cover guards a closed panel session waiting for stop reservation,
    # while allowing cleanup once active=False and reservation.pending=False.
    cover_a._calibration = SimpleNamespace(active=False, reservation=SimpleNamespace(pending=True))
    assert _can_stop_reloaded_cover(cover_a, "close") is False
    cover_a._calibration = ended_session
    assert flow_same._is_busy_with_other_calibration(cover_a) is False
    assert _can_stop_reloaded_cover(cover_a, "close") is True
    cover_a._calibration = None

    # 3. Delegating to cover.is_panel_calibration_busy() and falling back to cover._profile_store.
    busy_stub = SimpleNamespace(is_panel_calibration_busy=lambda: True)
    assert flow_same._is_busy_with_other_calibration(busy_stub) is True
    saved_stores = hass.data.pop(DATA_KEY, None)
    try:
        cover_a._profile_store = SimpleNamespace(calibration=object())
        assert flow_same._is_busy_with_other_calibration(cover_a) is True
        cover_a._profile_store = None
        assert flow_same._is_busy_with_other_calibration(cover_a) is False
    finally:
        if saved_stores is not None:
            hass.data[DATA_KEY] = saved_stores

    await cover_a.async_will_remove_from_hass()
    await cover_b.async_will_remove_from_hass()
    await cover_c.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_repair_reset_default_validation_errors_and_preflight_panel_ownership(
    hass: HomeAssistant,
) -> None:
    """reset_default surfaces ServiceValidationError keys cleanly and _preflight_motion rejects panel-managed covers before moving."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
    from OWNd.message import OWNEvent

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.cover_profiles import get_store
    from custom_components.myhome.repairs import (
        ISSUE_COVER_LEGACY_CUTOFF,
        async_create_fix_flow,
        async_sync_legacy_cover_cutoff_issues,
    )

    entry, gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:33",
        device_id="25",
        where="25",
        interface=None,
        name="Dining Blind",
        object_id="dining_blind",
        options={CONF_COVER_TRAVEL_TIMES: {"25": {"down": 61.0, "up": 61.0}}},
        calibration={"down": 61.0, "up": 61.0},
    )
    async_sync_legacy_cover_cutoff_issues(
        hass,
        entry.entry_id,
        [
            {
                "device_id": "25",
                "entity_id": cover.entity_id,
                "name": "Dining Blind",
                "down": 61.0,
                "up": 61.0,
            }
        ],
    )
    issue_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_25"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None

    store = get_store(hass, entry.entry_id)
    store.loaded = True

    # 1. Assigned panel profile: reset_default re-renders with panel_timing_managed (NOT save_failed!),
    #    and _preflight_motion aborts panel_timing_managed BEFORE emitting any UP/DOWN frames.
    store.data["profiles"]["p1"] = {"name": "Living", "opening_time": 24.0, "closing_time": 22.0}
    store.data["assignments"][cover.unique_id] = "p1"
    gw.deliveries.clear()

    flow = await async_create_fix_flow(hass, issue_id, issue.data)
    res_reset_panel = await flow.async_step_reset_default(user_input={})
    assert res_reset_panel["type"] == "form"
    assert res_reset_panel["step_id"] == "reset_default"
    assert res_reset_panel["errors"] == {"base": "panel_timing_managed"}
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert cover.native_cover_fallback() == {"down": 61.0, "up": 61.0}

    res_close_panel = await flow.async_step_timed_close_ready(user_input={})
    assert res_close_panel["type"] == "abort" and res_close_panel["reason"] == "panel_timing_managed"
    assert gw.deliveries == []
    assert cover.is_closing is False
    assert cover._manual_timing_owner is None
    assert cover._settles_on_timer is True

    res_open_panel = await flow.async_step_timed_open_ready(user_input={})
    assert res_open_panel["type"] == "abort" and res_open_panel["reason"] == "panel_timing_managed"
    assert gw.deliveries == []
    assert cover.is_opening is False

    # If a panel calibration is ALSO active on the gateway, calibration_in_progress takes priority.
    store.calibration = SimpleNamespace(active=True, reservation=SimpleNamespace(pending=False))
    res_prio = await flow.async_step_timed_close_ready(user_input={})
    assert res_prio["type"] == "abort" and res_prio["reason"] == "calibration_in_progress"
    assert gw.deliveries == []
    store.calibration = None

    store.data["assignments"].pop(cover.unique_id, None)

    # 2. Partial directional panel override: blocks guided start (panel_timing_managed, zero frames),
    #    manual_entry (form error panel_timing_managed), and reset_default (form error panel_timing_managed).
    store.data["covers"][cover.unique_id] = {"overrides": {"closing": 22.5}}
    gw.deliveries.clear()

    res_ov_close = await flow.async_step_timed_close_ready(user_input={})
    assert res_ov_close["type"] == "abort" and res_ov_close["reason"] == "panel_timing_managed"
    assert gw.deliveries == []

    res_ov_manual = await flow.async_step_manual_entry(
        user_input={"travel_time_down": 22.5, "travel_time_up": 25.0}
    )
    assert res_ov_manual["type"] == "form" and res_ov_manual["step_id"] == "manual_entry"
    assert res_ov_manual["errors"] == {"base": "panel_timing_managed"}

    res_ov_reset = await flow.async_step_reset_default(user_input={})
    assert res_ov_reset["type"] == "form" and res_ov_reset["step_id"] == "reset_default"
    assert res_ov_reset["errors"] == {"base": "panel_timing_managed"}

    store.data["covers"].pop(cover.unique_id, None)

    # 3. Cover becomes panel-managed mid-flow (between closing and opening runs):
    #    Step 1 succeeds normally, then Step 2 aborts panel_timing_managed with ZERO open frames.
    flow_mid = await async_create_fix_flow(hass, issue_id, issue.data)
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=100.0):
        step_stop = await flow_mid.async_step_timed_close_ready(user_input={})
    assert step_stop["step_id"] == "timed_close_stop"
    with patch("custom_components.myhome.repairs.time.monotonic", return_value=122.0):
        step_chk = await flow_mid.async_step_timed_close_stop(user_input={})
        cover.handle_event(OWNEvent.parse("*2*0*25##"))
    assert step_chk["step_id"] == "timed_close_check"

    gw.deliveries.clear()
    store.data["assignments"][cover.unique_id] = "p1"
    res_mid_open = await flow_mid.async_step_timed_open_ready(user_input={})
    assert res_mid_open["type"] == "abort" and res_mid_open["reason"] == "panel_timing_managed"
    assert gw.deliveries == []
    store.data["assignments"].pop(cover.unique_id, None)

    # 4. Concurrent panel store lock also aborts _preflight_motion with panel_timing_managed and zero frames.
    gw.deliveries.clear()
    async with store.lock:
        res_locked_store = await flow.async_step_timed_close_ready(user_input={})
    assert res_locked_store["type"] == "abort" and res_locked_store["reason"] == "panel_timing_managed"
    assert gw.deliveries == []

    # 5. reset_default ServiceValidationError edge cases: custom translation_key, missing translation_key,
    #    and non-validation HomeAssistantError.
    with patch.object(
        cover,
        "async_reset_travel_time",
        AsyncMock(
            side_effect=ServiceValidationError(
                "Native cover",
                translation_domain=DOMAIN,
                translation_key="cover_reports_position",
            )
        ),
    ):
        res_custom_sve = await flow.async_step_reset_default(user_input={})
    assert res_custom_sve["type"] == "form" and res_custom_sve["step_id"] == "reset_default"
    assert res_custom_sve["errors"] == {"base": "cover_reports_position"}

    with patch.object(
        cover,
        "async_reset_travel_time",
        AsyncMock(side_effect=ServiceValidationError("No translation key")),
    ):
        res_empty_sve = await flow.async_step_reset_default(user_input={})
    assert res_empty_sve["type"] == "abort" and res_empty_sve["reason"] == "save_failed"

    with patch.object(
        cover,
        "async_reset_travel_time",
        AsyncMock(side_effect=HomeAssistantError("Storage I/O error")),
    ):
        res_hae = await flow.async_step_reset_default(user_input={})
    assert res_hae["type"] == "abort" and res_hae["reason"] == "save_failed"

    await cover.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_repair_interrupted_at_rest_panel_session_completes_without_rearming(
    hass: HomeAssistant,
) -> None:
    """An interrupted-at-rest, still-open panel session is closed when Repairs claims motion and never re-arms Step 2."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from homeassistant.helpers import entity_registry as er
    from OWNd.message import OWNEvent

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.cover_calibration import CalibrationSession
    from custom_components.myhome.cover_profiles import get_store
    from custom_components.myhome.repairs import (
        ISSUE_COVER_LEGACY_CUTOFF,
        async_create_fix_flow,
        async_sync_legacy_cover_cutoff_issues,
    )

    entry, gw, cover_a = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:41",
        device_id="21",
        where="21",
        interface=None,
        name="Living Blind A",
        object_id="living_blind_a",
        options={CONF_COVER_TRAVEL_TIMES: {"21": {"down": 61.0, "up": 61.0}}},
        calibration={"down": 61.0, "up": 61.0},
    )
    gw.automation_status_listeners = set()

    ent_reg = er.async_get(hass)
    reg_b = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gw.mac}-2-22",
        suggested_object_id="living_blind_b",
        config_entry=entry,
    )
    cover_b = MyHOMECover(
        hass=hass,
        name="Living Blind B",
        entity_name=None,
        device_id="22",
        who="2",
        where="22",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
    )
    cover_b.hass = hass
    cover_b.entity_id = reg_b.entity_id
    cover_b.registry_entry = reg_b
    cover_b.async_write_ha_state = MagicMock()
    cover_b.async_schedule_update_ha_state = MagicMock()
    entry.runtime_data.entities["cover"]["22"] = cover_b

    store = get_store(hass, entry.entry_id)
    store.loaded = True

    def _open_interrupted_session(target_cover: MyHOMECover) -> CalibrationSession:
        conn = MagicMock()
        session = CalibrationSession(hass, store, entry, target_cover, conn, 1)
        store.calibration = target_cover._calibration = session
        session.interrupt("unexpected_movement", send_stop=False)
        assert session.phase == "interrupted"
        assert session.active is False
        assert session.closed is False
        assert session.reservation.pending is False
        return session

    issue_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_21"

    # 1. Same-cover interrupted-at-rest session: full Step 1 -> Step 2 -> confirm_save succeeds
    #    BOTH without monitor stop echo AND with monitor stop echo, and never re-arms reservation.
    for with_stop_echo in (False, True):
        async_sync_legacy_cover_cutoff_issues(
            hass,
            entry.entry_id,
            [
                {
                    "device_id": "21",
                    "entity_id": cover_a.entity_id,
                    "name": "Living Blind A",
                    "down": 61.0,
                    "up": 61.0,
                }
            ],
        )
        issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        assert issue is not None

        session = _open_interrupted_session(cover_a)
        clock = [100.0]

        async def _send(message, *, _echo: bool = with_stop_echo, _clk: list[float] = clock):
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(_clk[0])
            gw.deliveries.append((str(message), fut))
            if _echo and str(message) == "*2*0*21##":
                cover_a.handle_event(OWNEvent.parse("*2*0*21##"))
            return fut

        gw.send.side_effect = _send
        gw.deliveries.clear()

        flow = await async_create_fix_flow(hass, issue_id, issue.data)
        with (
            patch("custom_components.myhome.repairs.time.monotonic", side_effect=lambda: clock[0]),
            patch("custom_components.myhome.cover.time.monotonic", side_effect=lambda: clock[0]),
        ):
            step1 = await flow.async_step_timed_close_ready(user_input={})
            assert step1["type"] == "form" and step1["step_id"] == "timed_close_stop"
            assert session.closed is True
            assert session.phase == "cancelled"
            assert session.reservation.pending is False
            assert cover_a._calibration is None
            assert store.calibration is None

            cover_a.handle_event(OWNEvent.parse("*2*2*21##"))
            assert session.reservation.pending is False

            clock[0] = 123.5
            step1_done = await flow.async_step_timed_close_stop(user_input={})
            assert step1_done["type"] == "menu" and step1_done["step_id"] == "timed_close_check"
            assert session.reservation.pending is False
            assert cover_a.is_panel_calibration_busy() is False

            # Step 2 MUST NOT abort with calibration_in_progress
            clock[0] = 130.0
            step2 = await flow.async_step_timed_open_ready(user_input={})
            assert step2["type"] == "form" and step2["step_id"] == "timed_open_stop"
            cover_a.handle_event(OWNEvent.parse("*2*1*21##"))
            assert session.reservation.pending is False

            clock[0] = 154.0
            step2_done = await flow.async_step_timed_open_stop(user_input={})
            assert step2_done["type"] == "menu" and step2_done["step_id"] == "timed_open_check"

            saved = await flow.async_step_confirm_save(
                user_input={"travel_time_down": 23.5, "travel_time_up": 24.0}
            )
            assert saved["type"] == "create_entry"
            assert store.calibration is None
            assert cover_a._calibration is None

    # 2. Sibling-cover interrupted-at-rest session is also closed cleanly when Cover A starts Repairs.
    session_b = _open_interrupted_session(cover_b)
    clock_sib = [200.0]

    async def _send_sib(message):
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(clock_sib[0])
        gw.deliveries.append((str(message), fut))
        return fut

    gw.send.side_effect = _send_sib
    flow_sib = await async_create_fix_flow(
        hass,
        issue_id,
        {"entry_id": entry.entry_id, "device_id": "21", "entity_id": cover_a.entity_id},
    )
    with (
        patch("custom_components.myhome.repairs.time.monotonic", side_effect=lambda: clock_sib[0]),
        patch("custom_components.myhome.cover.time.monotonic", side_effect=lambda: clock_sib[0]),
    ):
        step_sib = await flow_sib.async_step_timed_close_ready(user_input={})
        assert step_sib["type"] == "form" and step_sib["step_id"] == "timed_close_stop"
        assert session_b.closed is True
        assert session_b.phase == "cancelled"
        assert store.calibration is None
        assert cover_b._calibration is None
        clock_sib[0] = 220.0
        assert (await flow_sib.async_step_timed_close_stop(user_input={}))["step_id"] == "timed_close_check"

    # 3. Active OR pending-reservation panel sessions are NEVER closed and keep blocking with calibration_in_progress.
    active_session = CalibrationSession(hass, store, entry, cover_a, MagicMock(), 2)
    store.calibration = cover_a._calibration = active_session
    try:
        gw.deliveries.clear()
        res_active = await flow_sib.async_step_timed_close_ready(user_input={})
        assert res_active["type"] == "abort" and res_active["reason"] == "calibration_in_progress"
        assert active_session.closed is False
        assert active_session.active is True
        assert gw.deliveries == []

        # Interrupted while reservation is still pending -> MUST NOT be closed and MUST still block.
        active_session.reservation.dispatched()
        active_session.interrupt("unexpected_movement", send_stop=False)
        assert active_session.active is False and active_session.reservation.pending is True
        res_pending = await flow_sib.async_step_timed_close_ready(user_input={})
        assert res_pending["type"] == "abort" and res_pending["reason"] == "calibration_in_progress"
        assert active_session.closed is False
        assert gw.deliveries == []
    finally:
        active_session.close("cancelled", send_stop=False)
        active_session.reservation.completed()

    # 4. Defense-in-depth: lightweight stub cover without begin_manual_timing still closes an
    #    interrupted-at-rest session in _preflight_motion, while saving+close_asked and non-interrupted
    #    sessions are NEVER closed (post-#1101 race guard).
    closed_calls: list[tuple[str, bool]] = []
    stub_session = SimpleNamespace(
        active=False,
        closed=False,
        phase="interrupted",
        writing=None,
        reservation=SimpleNamespace(pending=False),
        close=lambda reason="cancelled", *, send_stop=True: closed_calls.append((reason, send_stop)),
    )
    stub_cover = SimpleNamespace(
        available=True,
        actuator_locked=False,
        _calibration=stub_session,
        _profile_store=None,
    )
    assert flow_sib._preflight_motion(stub_cover) is None
    assert closed_calls == [("cancelled", False)]
    flow_sib._restore_manual_timing()

    # Non-interrupted (e.g. phase="saved" or "cancelled", closed=False) must NOT be closed.
    non_interrupted_calls: list[tuple[str, bool]] = []
    saved_stub = SimpleNamespace(
        active=False,
        closed=False,
        phase="saved",
        writing=None,
        reservation=SimpleNamespace(pending=False),
        close=lambda reason="cancelled", *, send_stop=True: non_interrupted_calls.append(
            (reason, send_stop)
        ),
    )
    stub_cover._calibration = saved_stub
    assert flow_sib._preflight_motion(stub_cover) is None
    assert non_interrupted_calls == []
    flow_sib._restore_manual_timing()

    # 5. Post-#1101 saving + close_asked window: session.active flips False while write is in flight.
    #    Repairs MUST treat it as busy, refuse motion & reloaded-cover stop, and NEVER call close().
    from custom_components.myhome.repairs import _can_stop_reloaded_cover

    saving_session = CalibrationSession(hass, store, entry, cover_a, MagicMock(), 3)
    store.calibration = cover_a._calibration = saving_session
    saving_session.phase = "saving"
    saving_session.writing = asyncio.Event()
    saving_session.close("cancelled", send_stop=False)
    try:
        assert saving_session.phase == "saving"
        assert saving_session.writing is not None
        assert saving_session.close_asked == ("cancelled", False)
        assert saving_session.active is False
        assert saving_session.closed is False
        assert saving_session.reservation.pending is False

        assert flow_sib._is_busy_with_other_calibration(cover_a) is True
        assert flow_sib._is_busy_with_other_calibration(cover_b) is True
        assert _can_stop_reloaded_cover(cover_a, "close") is False
        assert _can_stop_reloaded_cover(cover_b, "close") is False
        flow_sib._release_interrupted_panel_session(cover_a)
        flow_sib._release_interrupted_panel_session(cover_b)
        assert saving_session.closed is False
        assert store.calibration is saving_session

        gw.deliveries.clear()
        res_saving = await flow_sib.async_step_timed_close_ready(user_input={})
        assert res_saving["type"] == "abort" and res_saving["reason"] == "calibration_in_progress"
        assert saving_session.closed is False
        assert store.calibration is saving_session
        assert gw.deliveries == []
    finally:
        saving_session.write_over()
        saving_session.close("cancelled", send_stop=False)
        saving_session.reservation.completed()

    # Also cover phase="saving" with writing=None on a lightweight stub cover.
    saving_stub_calls: list[tuple[str, bool]] = []
    saving_stub = SimpleNamespace(
        active=False,
        closed=False,
        phase="saving",
        writing=None,
        reservation=SimpleNamespace(pending=False),
        close=lambda reason="cancelled", *, send_stop=True: saving_stub_calls.append((reason, send_stop)),
    )
    stub_cover._calibration = saving_stub
    assert flow_sib._is_busy_with_other_calibration(stub_cover) is True
    flow_sib._release_interrupted_panel_session(stub_cover)
    assert saving_stub_calls == []
    res_stub_saving = flow_sib._preflight_motion(stub_cover)
    assert res_stub_saving is not None and res_stub_saving["reason"] == "calibration_in_progress"

    await cover_a.async_will_remove_from_hass()
    await cover_b.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_repair_gateway_wide_manual_timing_and_batch_contention(
    hass: HomeAssistant,
) -> None:
    """Gateway-wide manual timing, active_cover, and batch runs block sibling Repairs flows without self-blocking."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.cover import MyHOMECover
    from custom_components.myhome.repairs import (
        ISSUE_COVER_LEGACY_CUTOFF,
        _can_stop_reloaded_cover,
        async_create_fix_flow,
        async_sync_legacy_cover_cutoff_issues,
    )

    entry, gw, cover_a = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:42",
        device_id="21",
        where="21",
        interface=None,
        name="Gateway Cover A",
        object_id="gateway_cover_a",
        options={CONF_COVER_TRAVEL_TIMES: {"21": {"down": 61.0, "up": 61.0}, "22": {"down": 61.0, "up": 61.0}}},
        calibration={"down": 61.0, "up": 61.0},
    )
    ent_reg = er.async_get(hass)
    reg_b = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gw.mac}-2-22",
        suggested_object_id="gateway_cover_b",
        config_entry=entry,
    )
    cover_b = MyHOMECover(
        hass=hass,
        name="Gateway Cover B",
        entity_name=None,
        device_id="22",
        who="2",
        where="22",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=25,
        calibration={"down": 61.0, "up": 61.0},
    )
    cover_b.hass = hass
    cover_b.entity_id = reg_b.entity_id
    cover_b.registry_entry = reg_b
    cover_b.async_write_ha_state = MagicMock()
    cover_b.async_schedule_update_ha_state = MagicMock()
    entry.runtime_data.entities["cover"]["22"] = cover_b

    entry2, _gw2, cover_c = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:43",
        device_id="21",
        where="21",
        interface=None,
        name="Other Gateway Cover C",
        object_id="other_gateway_cover_c",
    )

    async_sync_legacy_cover_cutoff_issues(
        hass,
        entry.entry_id,
        [
            {"device_id": "21", "entity_id": cover_a.entity_id, "name": "Gateway Cover A", "down": 61.0, "up": 61.0},
            {"device_id": "22", "entity_id": cover_b.entity_id, "name": "Gateway Cover B", "down": 61.0, "up": 61.0},
        ],
    )
    issue_a = ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_21")
    issue_b = ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_22")
    assert issue_a is not None and issue_b is not None

    flow_a = await async_create_fix_flow(hass, issue_a.issue_id, issue_a.data)
    flow_b = await async_create_fix_flow(hass, issue_b.issue_id, issue_b.data)
    flow_c = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry2.entry_id}_21",
        {"entry_id": entry2.entry_id, "device_id": "21", "entity_id": cover_c.entity_id},
    )

    hub = cover_a.calibration_hub
    assert hub is cover_b.calibration_hub

    # 1. hub.is_batch_running blocks guided, manual, confirm_save, reset_default (0 bus frames)
    #    and _can_stop_reloaded_cover.
    b_gen = hub.begin_batch()
    gw.deliveries.clear()
    try:
        assert flow_b._is_busy_with_other_calibration(cover_b) is True
        assert _can_stop_reloaded_cover(cover_b, "close") is False
        for coro in (
            flow_b.async_step_timed_close_ready(user_input={}),
            flow_b.async_step_timed_open_ready(user_input={}),
            flow_b.async_step_manual_entry(user_input={"travel_time_down": 25.0, "travel_time_up": 25.0}),
            flow_b.async_step_confirm_save(user_input={"travel_time_down": 25.0, "travel_time_up": 25.0}),
            flow_b.async_step_reset_default(user_input={}),
        ):
            res = await coro
            assert res["type"] == "abort" and res["reason"] == "calibration_in_progress"
        assert gw.deliveries == []
        assert flow_c._is_busy_with_other_calibration(cover_c) is False
    finally:
        hub.end_batch(b_gen)
    assert flow_b._is_busy_with_other_calibration(cover_b) is False
    assert _can_stop_reloaded_cover(cover_b, "close") is True

    # 2. hub.active_cover set (even without _calibrating=True) blocks sibling Cover B & _can_stop_reloaded_cover.
    hub.active_cover = cover_a
    gw.deliveries.clear()
    try:
        assert flow_b._is_busy_with_other_calibration(cover_b) is True
        assert _can_stop_reloaded_cover(cover_b, "close") is False
        res_act = await flow_b.async_step_timed_close_ready(user_input={})
        assert res_act["type"] == "abort" and res_act["reason"] == "calibration_in_progress"
        assert gw.deliveries == []
    finally:
        hub.active_cover = None

    # 3. Gateway-wide manual timing via hub.has_manual_timing(exclude_owner=...):
    #    Cover A's own flow is NOT self-blocked; sibling Cover B aborts calibration_in_progress with 0 bus frames.
    owners: dict[object, object] = {cover_a: flow_a}

    def _has_manual(exclude_owner: object | None = None, exclude_cover: object | None = None) -> bool:
        return any(
            (exclude_owner is None or owner is not exclude_owner)
            and (exclude_cover is None or cov is not exclude_cover)
            for cov, owner in owners.items()
        )

    hub_with_manual = SimpleNamespace(
        active_cover=None,
        is_calibrating=False,
        queued_covers=set(),
        is_batch_running=False,
        has_manual_timing=_has_manual,
    )
    hub_c = cover_c.calibration_hub
    gw.deliveries.clear()
    with patch.object(
        type(cover_a),
        "calibration_hub",
        property(lambda s: hub_with_manual if s._gateway_handler is gw else hub_c),
    ):
        assert flow_a._is_busy_with_other_calibration(cover_a) is False
        assert flow_b._is_busy_with_other_calibration(cover_b) is True
        assert flow_c._is_busy_with_other_calibration(cover_c) is False
        assert _can_stop_reloaded_cover(cover_b, "close") is False
        assert _can_stop_reloaded_cover(cover_b, "close", exclude_owner=flow_b) is False
        assert _can_stop_reloaded_cover(cover_b, "close", exclude_owner=flow_a) is True

        for coro in (
            flow_b.async_step_timed_close_ready(user_input={}),
            flow_b.async_step_timed_open_ready(user_input={}),
            flow_b.async_step_manual_entry(user_input={"travel_time_down": 25.0, "travel_time_up": 25.0}),
            flow_b.async_step_confirm_save(user_input={"travel_time_down": 25.0, "travel_time_up": 25.0}),
            flow_b.async_step_reset_default(user_input={}),
        ):
            res = await coro
            assert res["type"] == "abort" and res["reason"] == "calibration_in_progress"
        assert gw.deliveries == []

        # Releasing Cover A's manual timing immediately unblocks Cover B.
        owners.clear()
        assert flow_b._is_busy_with_other_calibration(cover_b) is False
        assert _can_stop_reloaded_cover(cover_b, "close") is True

    # 4. Lightweight stub hub without has_manual_timing degrades gracefully.
    lightweight_hub = SimpleNamespace(is_calibrating=False, queued_covers=set(), is_batch_running=False)
    stub_cover = SimpleNamespace(
        async_stop_cover=lambda: None,
        calibration_hub=lightweight_hub,
        _profile_store=None,
    )
    assert flow_b._is_busy_with_other_calibration(stub_cover) is False
    assert _can_stop_reloaded_cover(stub_cover, "close") is True

    await cover_a.async_will_remove_from_hass()
    await cover_b.async_will_remove_from_hass()
    await cover_c.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_cover_repair_storage_errors_validation_allowlist_and_motor_only_fallback(
    hass: HomeAssistant,
) -> None:
    """Save/reset catch OSError & ProfileError cleanly, allowlist ServiceValidationError keys, and hide reset_default for motor-only records."""
    from unittest.mock import AsyncMock

    from homeassistant.exceptions import ServiceValidationError

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES
    from custom_components.myhome.cover_profiles import ProfileError, get_store
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_cover_cutoff_issue,
        async_create_fix_flow,
    )

    entry, _gw, cover = _make_real_cover_repair_env(
        hass,
        mac="00:03:50:00:00:44",
        device_id="26",
        where="26",
        interface=None,
        name="Kitchen Blind",
        object_id="kitchen_blind",
    )
    store = get_store(hass, entry.entry_id)
    store.loaded = True
    cover._profile_store = store

    async_create_cover_cutoff_issue(
        hass, entry.entry_id, "26", cover.entity_id, "Kitchen Blind", 60.0, 61.0
    )
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_26"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    flow = await async_create_fix_flow(hass, issue_id, issue.data)

    # 1. _has_stored_calibration: native_fallbacks with ONLY min_motor_pulse / slat_time (no down/up)
    #    must hide reset_default; once down or up is present, reset_default is shown.
    store.data["native_fallbacks"]["26"] = {"min_motor_pulse": 0.4, "slat_time": 1.8}
    init_motor_only = await flow.async_step_init()
    assert init_motor_only["type"] == "menu"
    assert init_motor_only["menu_options"] == ["timed_close_ready", "manual_entry"]

    store.data["native_fallbacks"]["26"] = {"down": 61.0, "up": 61.0, "min_motor_pulse": 0.4}
    init_with_travel = await flow.async_step_init()
    assert init_with_travel["menu_options"] == ["timed_close_ready", "manual_entry", "reset_default"]

    # 2. OSError and ProfileError abort cleanly with save_failed in manual_entry, confirm_save, and reset_default.
    for exc in (OSError("Read-only filesystem"), ProfileError("target_not_found")):
        with patch.object(cover, "async_set_travel_time", AsyncMock(side_effect=exc)):
            res_manual = await flow.async_step_manual_entry(
                user_input={"travel_time_down": 25.0, "travel_time_up": 26.0}
            )
            assert res_manual["type"] == "abort" and res_manual["reason"] == "save_failed"

            res_confirm = await flow.async_step_confirm_save(
                user_input={"travel_time_down": 25.0, "travel_time_up": 26.0}
            )
            assert res_confirm["type"] == "abort" and res_confirm["reason"] == "save_failed"

        with patch.object(cover, "async_reset_travel_time", AsyncMock(side_effect=exc)):
            res_reset = await flow.async_step_reset_default(user_input={})
            assert res_reset["type"] == "abort" and res_reset["reason"] == "save_failed"

        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    # 3. ServiceValidationError allowlist: travel_time_out_of_range maps to invalid_travel_time on save,
    #    while unlisted translation keys abort with save_failed on both save and reset (never leaking raw keys).
    with patch.object(
        cover,
        "async_set_travel_time",
        AsyncMock(
            side_effect=ServiceValidationError(
                "Out of range",
                translation_domain=DOMAIN,
                translation_key="travel_time_out_of_range",
            )
        ),
    ):
        res_oor = await flow.async_step_manual_entry(
            user_input={"travel_time_down": 25.0, "travel_time_up": 26.0}
        )
    assert res_oor["type"] == "form" and res_oor["step_id"] == "manual_entry"
    assert res_oor["errors"] == {"base": "invalid_travel_time"}

    for unlisted_exc in (
        ServiceValidationError(
            "Slat tilt disabled",
            translation_domain=DOMAIN,
            translation_key="slat_tilt_not_enabled",
        ),
        ServiceValidationError("Untranslated validation error"),
    ):
        with patch.object(cover, "async_set_travel_time", AsyncMock(side_effect=unlisted_exc)):
            res_save_unlisted = await flow.async_step_manual_entry(
                user_input={"travel_time_down": 25.0, "travel_time_up": 26.0}
            )
        assert res_save_unlisted["type"] == "abort" and res_save_unlisted["reason"] == "save_failed"

        with patch.object(cover, "async_reset_travel_time", AsyncMock(side_effect=unlisted_exc)):
            res_reset_unlisted = await flow.async_step_reset_default(user_input={})
        assert res_reset_unlisted["type"] == "abort" and res_reset_unlisted["reason"] == "save_failed"

    # travel_time_out_of_range is not allowlisted on reset_default -> aborts save_failed.
    with patch.object(
        cover,
        "async_reset_travel_time",
        AsyncMock(
            side_effect=ServiceValidationError(
                "Out of range",
                translation_domain=DOMAIN,
                translation_key="travel_time_out_of_range",
            )
        ),
    ):
        res_reset_oor = await flow.async_step_reset_default(user_input={})
    assert res_reset_oor["type"] == "abort" and res_reset_oor["reason"] == "save_failed"

    # Also verify options-backed fallback before profile store binding hides motor-only records.
    cover._profile_store = None
    hass.config_entries.async_update_entry(
        entry, options={CONF_COVER_TRAVEL_TIMES: {"26": {"min_motor_pulse": 0.5}}}
    )
    assert flow._has_stored_calibration(cover) is False

    await cover.async_will_remove_from_hass()
