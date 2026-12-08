"""Regression tests for form-field preservation across rejected options, topology, reconfigure, and port submits."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import probatio
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.config_flow import (
    MyhomeFlowHandler,
    MyhomeOptionsFlowHandler,
)
from custom_components.myhome.const import (
    CONF_ADDRESS,
    CONF_AUTO_JOIN_STREAMING,
    CONF_BROADCAST_RESYNC,
    CONF_BUS_TOPOLOGY,
    CONF_CLEAR_PASSWORD,
    CONF_DECODER_COMPANION,
    CONF_DECODER_ENTITY,
    CONF_DECODER_PRE_GAIN,
    CONF_DECODER_SLOTS,
    CONF_DECODER_SOURCE,
    CONF_DELEGATED_WHOS,
    CONF_GATEWAY_ROLE,
    CONF_GENERATE_EVENTS,
    CONF_IGNORED_ADDRESSES,
    CONF_OWN_PASSWORD,
    CONF_PRIMARY_GATEWAY,
    CONF_REAPPLY_ACTUATOR_LOCKS,
    CONF_SOURCE_DEFAULT_FIELD,
    CONF_SOURCE_DEFAULTS,
    CONF_SOURCE_NAME,
    CONF_SOURCE_SLOTS,
    CONF_SOURCE_TUNER,
    CONF_STANDALONE_ZONES,
    CONF_TRANSITION_MODE,
    CONF_WORKER_COUNT,
    DEFAULT_AUTO_JOIN_STREAMING,
    DEFAULT_TRANSITION_MODE,
    DOMAIN,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
    TOPOLOGY_STANDALONE,
)

MAC_PRIMARY = "00:03:50:11:11:11"
MAC_FOLLOWER = "00:03:50:22:22:22"


def _field_by_name(schema: Any, name: str) -> Any:
    """Return the voluptuous marker for ``name`` from a flow data_schema."""
    return next(key for key in schema.schema if key == name)


def _serialized_fields(schema: Any) -> dict[str, dict[str, Any]]:
    """Serialize a flow schema via HA's probatio serializer and index by field name."""
    fields = probatio.to_field_list(schema, custom_serializer=cv.custom_serializer)
    return {field["name"]: field for field in fields}


def _assert_masked_unfilled_password_field(field: dict[str, Any]) -> None:
    """Assert a serialized password field uses TextSelectorType.PASSWORD with no reflected value."""
    assert field["selector"] == {
        "text": {"type": "password", "multiline": False, "multiple": False}
    }
    assert field["optional"] is True
    assert field["allow_none"] is True
    assert "default" not in field
    assert "suggested_value" not in field.get("description", {})


def _register_audio_zone(hass: HomeAssistant, entry: MockConfigEntry, zone: str = "21") -> None:
    """Register a WHO=16 media_player zone so environment routing options appear."""
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player",
        DOMAIN,
        f"{entry.data['mac']}-{zone}#16",
        config_entry=entry,
        suggested_object_id=f"audio_zone_{zone}",
    )


def _register_decoder_players(hass: HomeAssistant, *object_ids: str) -> None:
    """Register third-party media_player entities eligible as decoders/companions."""
    ent_reg = er.async_get(hass)
    for object_id in object_ids:
        ent_reg.async_get_or_create(
            "media_player",
            "dlna_dmr",
            f"uid_{object_id}",
            suggested_object_id=object_id,
        )


def _full_default_options(workers: int = 1) -> dict[str, Any]:
    """Return a complete options dict matching what an already-saved standalone entry stores."""
    options: dict[str, Any] = {
        CONF_WORKER_COUNT: workers,
        CONF_GENERATE_EVENTS: False,
        CONF_BROADCAST_RESYNC: True,
        CONF_REAPPLY_ACTUATOR_LOCKS: False,
        CONF_TRANSITION_MODE: DEFAULT_TRANSITION_MODE,
        CONF_AUTO_JOIN_STREAMING: DEFAULT_AUTO_JOIN_STREAMING,
        CONF_IGNORED_ADDRESSES: [],
        CONF_STANDALONE_ZONES: [],
        CONF_SOURCE_DEFAULTS: {},
        CONF_BUS_TOPOLOGY: TOPOLOGY_STANDALONE,
        CONF_GATEWAY_ROLE: ROLE_PRIMARY,
    }
    for i in range(1, CONF_SOURCE_SLOTS + 1):
        options[CONF_SOURCE_NAME.format(i)] = ""
        options[CONF_SOURCE_TUNER.format(i)] = False
    for i in range(1, CONF_DECODER_SLOTS + 1):
        options[CONF_DECODER_ENTITY.format(i)] = ""
        options[CONF_DECODER_SOURCE.format(i)] = i
        options[CONF_DECODER_PRE_GAIN.format(i)] = 0
    return options


async def test_audio_fields_preserved_on_duplicate_decoder_source_and_non_audio_error(
    hass: HomeAssistant,
) -> None:
    """Rejected options submits preserve every audio field, update dropdown labels, and serialize cleanly via probatio."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F454",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_SOURCE_NAME.format(1): "Old Source 1",
            CONF_SOURCE_NAME.format(2): "Old Source 2",
            CONF_SOURCE_TUNER.format(1): True,
            CONF_SOURCE_TUNER.format(2): False,
            CONF_SOURCE_DEFAULTS: {"2": 3},
            CONF_DECODER_ENTITY.format(1): "media_player.old_box",
            CONF_DECODER_COMPANION.format(1): "media_player.old_dmr",
            CONF_DECODER_SOURCE.format(1): 3,
            CONF_DECODER_PRE_GAIN.format(1): 40,
            CONF_DECODER_ENTITY.format(2): "media_player.box_two",
            CONF_DECODER_SOURCE.format(2): 4,
            CONF_DECODER_PRE_GAIN.format(2): 15,
        },
        unique_id=MAC_FOLLOWER,
    )
    entry.add_to_hass(hass)
    _register_audio_zone(hass, entry, zone="21")
    _register_decoder_players(
        hass,
        "old_box",
        "old_dmr",
        "new_box",
        "new_dmr",
        "box_two",
    )

    init = await hass.config_entries.options.async_init(entry.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM

    # Case 1: Audio validation error (duplicate_decoder_source).
    # - source_1_name renamed, source_2_name omitted (cleared) -> must NOT resurrect "Old Source 2"
    # - source_1_tuner toggled False (falsy), source_2_tuner toggled True
    # - default_source_env_2 changed to "1"
    # - decoder_1_entity & companion edited, decoder_1_source & decoder_2_source collide on "2"
    # - decoder_1_pre_gain=0 (falsy int) & decoder_2_pre_gain=25.0 (float) preserved
    rejected_dup = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "192.0.2.40",
            CONF_OWN_PASSWORD: "12345",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_SOURCE_NAME.format(1): "Vinyl",
            CONF_SOURCE_TUNER.format(1): False,
            CONF_SOURCE_TUNER.format(2): True,
            CONF_SOURCE_DEFAULT_FIELD.format("2"): "1",
            CONF_DECODER_ENTITY.format(1): "media_player.new_box",
            CONF_DECODER_COMPANION.format(1): "media_player.new_dmr",
            CONF_DECODER_SOURCE.format(1): "2",
            CONF_DECODER_PRE_GAIN.format(1): 0,
            CONF_DECODER_ENTITY.format(2): "media_player.box_two",
            CONF_DECODER_SOURCE.format(2): "2",
            CONF_DECODER_PRE_GAIN.format(2): 25.0,
        },
    )
    assert rejected_dup["type"] == FlowResultType.FORM
    assert rejected_dup["errors"] == {
        CONF_DECODER_SOURCE.format(2): "duplicate_decoder_source"
    }
    # Entry options remain untouched on error.
    assert entry.options[CONF_SOURCE_NAME.format(1)] == "Old Source 1"
    assert entry.options[CONF_DECODER_PRE_GAIN.format(1)] == 40

    serialized = _serialized_fields(rejected_dup["data_schema"])
    assert serialized[CONF_SOURCE_NAME.format(1)]["description"]["suggested_value"] == "Vinyl"
    assert serialized[CONF_SOURCE_NAME.format(2)]["description"]["suggested_value"] == ""
    assert serialized[CONF_SOURCE_TUNER.format(1)]["default"] is False
    assert serialized[CONF_SOURCE_TUNER.format(2)]["default"] is True
    assert serialized[CONF_SOURCE_DEFAULT_FIELD.format("2")]["default"] == "1"
    env_labels = {
        opt["value"]: opt["label"]
        for opt in serialized[CONF_SOURCE_DEFAULT_FIELD.format("2")]["selector"]["select"]["options"]
    }
    assert env_labels["1"] == "S1 — Vinyl"
    assert env_labels["2"] == "S2 (unnamed)"
    dec_src_labels = {
        opt["value"]: opt["label"]
        for opt in serialized[CONF_DECODER_SOURCE.format(1)]["selector"]["select"]["options"]
    }
    assert dec_src_labels["1"] == "S1 — Vinyl"
    assert dec_src_labels["2"] == "S2 (unnamed)"

    assert (
        serialized[CONF_DECODER_ENTITY.format(1)]["description"]["suggested_value"]
        == "media_player.new_box"
    )
    assert (
        serialized[CONF_DECODER_COMPANION.format(1)]["description"]["suggested_value"]
        == "media_player.new_dmr"
    )
    assert serialized[CONF_DECODER_SOURCE.format(1)]["default"] == "2"
    assert serialized[CONF_DECODER_SOURCE.format(2)]["default"] == "2"
    assert serialized[CONF_DECODER_PRE_GAIN.format(1)]["default"] == 0
    assert serialized[CONF_DECODER_PRE_GAIN.format(2)]["default"] == 25

    # Case 2: Non-audio error (invalid_ip) with cleared optional entity, cleared companion,
    # cleared source name, default_source_env_2 reset to "none", and float 0.0 pre_gain.
    rejected_ip = await hass.config_entries.options.async_configure(
        rejected_dup["flow_id"],
        user_input={
            CONF_ADDRESS: "not-an-ip",
            CONF_OWN_PASSWORD: "12345",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_SOURCE_NAME.format(1): "Streaming",
            CONF_SOURCE_TUNER.format(1): False,
            CONF_SOURCE_DEFAULT_FIELD.format("2"): "none",
            # decoder_1_entity and decoder_1_companion intentionally omitted (cleared)
            CONF_DECODER_SOURCE.format(1): "4",
            CONF_DECODER_PRE_GAIN.format(1): 0.0,
        },
    )
    assert rejected_ip["type"] == FlowResultType.FORM
    assert rejected_ip["errors"] == {CONF_ADDRESS: "invalid_ip"}

    serialized_ip = _serialized_fields(rejected_ip["data_schema"])
    assert serialized_ip[CONF_SOURCE_NAME.format(1)]["description"]["suggested_value"] == "Streaming"
    assert serialized_ip[CONF_SOURCE_NAME.format(2)]["description"]["suggested_value"] == ""
    assert serialized_ip[CONF_SOURCE_TUNER.format(1)]["default"] is False
    assert serialized_ip[CONF_SOURCE_DEFAULT_FIELD.format("2")]["default"] == "none"
    # Cleared optional EntitySelectors must NOT resurrect old self.options values.
    assert "description" not in serialized_ip[CONF_DECODER_ENTITY.format(1)]
    assert "description" not in serialized_ip[CONF_DECODER_COMPANION.format(1)]
    assert serialized_ip[CONF_DECODER_SOURCE.format(1)]["default"] == "4"
    assert serialized_ip[CONF_DECODER_PRE_GAIN.format(1)]["default"] == 0


async def test_audio_companion_without_decoder_and_direct_edge_values(
    hass: HomeAssistant,
) -> None:
    """Cleared decoder entity is not resurrected on companion_without_decoder; omitted/invalid audio values fall back safely."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F454",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_SOURCE_NAME.format(1): "Stored Name",
            CONF_SOURCE_DEFAULTS: {"2": 3},
            CONF_DECODER_ENTITY.format(1): "media_player.stored_box",
            CONF_DECODER_COMPANION.format(1): "media_player.stored_dmr",
            CONF_DECODER_SOURCE.format(1): 3,
            CONF_DECODER_PRE_GAIN.format(1): 45,
        },
        unique_id=MAC_FOLLOWER,
    )
    entry.add_to_hass(hass)
    _register_audio_zone(hass, entry, zone="21")
    _register_decoder_players(hass, "stored_box", "stored_dmr", "chosen_dmr")

    # Via HA options flow: clear decoder_1_entity (omit key) while keeping companion -> companion_without_decoder
    init = await hass.config_entries.options.async_init(entry.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    rejected = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "192.0.2.40",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_DECODER_COMPANION.format(1): "media_player.chosen_dmr",
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {
        CONF_DECODER_COMPANION.format(1): "companion_without_decoder"
    }
    serialized = _serialized_fields(rejected["data_schema"])
    assert "description" not in serialized[CONF_DECODER_ENTITY.format(1)]
    assert (
        serialized[CONF_DECODER_COMPANION.format(1)]["description"]["suggested_value"]
        == "media_player.chosen_dmr"
    )

    # Direct flow call with omitted default_source_env_2, omitted decoder_1_source,
    # None entity/companion, and non-numeric pre_gain -> no resurrection, no crash.
    flow = MyhomeOptionsFlowHandler(entry)
    flow.hass = hass
    await flow.async_step_init()
    direct_rejected = await flow.async_step_user(
        {
            CONF_ADDRESS: "bad-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_DECODER_ENTITY.format(1): None,
            CONF_DECODER_COMPANION.format(1): "",
            CONF_DECODER_PRE_GAIN.format(1): "invalid",
        }
    )
    assert direct_rejected["type"] == FlowResultType.FORM
    assert direct_rejected["errors"] == {CONF_ADDRESS: "invalid_ip"}
    direct_ser = _serialized_fields(direct_rejected["data_schema"])
    assert direct_ser[CONF_SOURCE_NAME.format(1)]["description"]["suggested_value"] == ""
    assert direct_ser[CONF_SOURCE_DEFAULT_FIELD.format("2")]["default"] == "none"
    assert "description" not in direct_ser[CONF_DECODER_ENTITY.format(1)]
    assert "description" not in direct_ser[CONF_DECODER_COMPANION.format(1)]
    # Omitted decoder_1_source falls back to slot default "1", NOT stored 3.
    assert direct_ser[CONF_DECODER_SOURCE.format(1)]["default"] == "1"
    # Invalid pre_gain falls back safely to 0, NOT stored 45.
    assert direct_ser[CONF_DECODER_PRE_GAIN.format(1)]["default"] == 0


async def test_topology_delegated_whos_empty_omitted_and_none_not_clobbered(
    hass: HomeAssistant,
) -> None:
    """Switching to standby / clearing delegated_whos alongside an error is not overwritten by smart-default inference."""
    primary = MockConfigEntry(
        domain=DOMAIN,
        title="MyHomeServer1 Gateway",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            "mac": MAC_PRIMARY,
            CONF_NAME: "MyHomeServer1",
            CONF_PASSWORD: "12345",
        },
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_WORKER_COUNT: 1,
        },
        unique_id=MAC_PRIMARY,
    )
    # MH202 (Tier 2, has WHO 5/16/22) paired with MyHomeServer1 (Tier 1, lacks WHO 5/16/22)
    # triggers infer_shared_bus_topology -> role="secondary", non-empty delegated_whos.
    follower = MockConfigEntry(
        domain=DOMAIN,
        title="MH202 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            "mac": MAC_FOLLOWER,
            CONF_NAME: "MH202",
            CONF_PASSWORD: "12345",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
        },
        unique_id=MAC_FOLLOWER,
    )
    primary.add_to_hass(hass)
    follower.add_to_hass(hass)

    # Initial form (user_input is None) still populates inferred smart defaults.
    init = await hass.config_entries.options.async_init(follower.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM
    init_whos = _field_by_name(init["data_schema"], CONF_DELEGATED_WHOS).description[
        "suggested_value"
    ]
    assert init_whos != []

    # Switching to standby with delegated_whos=[] alongside invalid_ip must NOT be overwritten.
    rejected = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "not-an-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_DELEGATED_WHOS: [],
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {CONF_ADDRESS: "invalid_ip"}
    serialized = _serialized_fields(rejected["data_schema"])
    assert serialized[CONF_GATEWAY_ROLE]["description"]["suggested_value"] == ROLE_STANDBY
    assert serialized[CONF_DELEGATED_WHOS]["description"]["suggested_value"] == []

    # Now start from an entry that ALREADY stores delegated_whos=[1, 2]:
    # omitting CONF_DELEGATED_WHOS or passing None must clear to [], never resurrect [1, 2] or raise TypeError.
    hass.config_entries.async_update_entry(
        follower,
        options={
            **follower.options,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    flow = MyhomeOptionsFlowHandler(follower)
    flow.hass = hass
    await flow.async_step_init()

    omitted_res = await flow.async_step_user(
        {
            CONF_ADDRESS: "not-an-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
        }
    )
    assert omitted_res["type"] == FlowResultType.FORM
    assert (
        _field_by_name(omitted_res["data_schema"], CONF_DELEGATED_WHOS).description[
            "suggested_value"
        ]
        == []
    )

    none_res = await flow.async_step_user(
        {
            CONF_ADDRESS: "not-an-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_DELEGATED_WHOS: None,
        }
    )
    assert none_res["type"] == FlowResultType.FORM
    assert (
        _field_by_name(none_res["data_schema"], CONF_DELEGATED_WHOS).description[
            "suggested_value"
        ]
        == []
    )


async def test_orphaned_follower_preserves_standalone_choice_on_error(
    hass: HomeAssistant,
) -> None:
    """An orphaned follower switching bus_topology to standalone alongside an error keeps standalone."""
    orphaned = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F454",
            CONF_PASSWORD: "12345",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
        },
        unique_id=MAC_FOLLOWER,
    )
    orphaned.add_to_hass(hass)

    init = await hass.config_entries.options.async_init(orphaned.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM
    assert (
        _field_by_name(init["data_schema"], CONF_BUS_TOPOLOGY).description["suggested_value"]
        == TOPOLOGY_SHARED
    )

    rejected = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "not-an-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_STANDALONE,
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {CONF_ADDRESS: "invalid_ip"}
    serialized = _serialized_fields(rejected["data_schema"])
    assert (
        serialized[CONF_BUS_TOPOLOGY]["description"]["suggested_value"]
        == TOPOLOGY_STANDALONE
    )


async def test_async_step_port_preserves_submitted_invalid_port(
    hass: HomeAssistant,
) -> None:
    """async_step_port keeps 20000 initially and preserves invalid submitted ports (including falsy 0)."""
    handler = MyhomeFlowHandler()
    handler.hass = hass
    handler.context = {
        CONF_HOST: "192.0.2.40",
        CONF_NAME: "F454",
        "mac": MAC_FOLLOWER,
    }
    handler.gateway_handler = MagicMock()

    initial = await handler.async_step_port()
    assert initial["type"] == FlowResultType.FORM
    assert _serialized_fields(initial["data_schema"])[CONF_PORT]["description"][
        "suggested_value"
    ] == 20000

    rejected_zero = await handler.async_step_port({CONF_PORT: 0})
    assert rejected_zero["type"] == FlowResultType.FORM
    assert rejected_zero["errors"] == {CONF_PORT: "invalid_port"}
    assert _serialized_fields(rejected_zero["data_schema"])[CONF_PORT]["description"][
        "suggested_value"
    ] == 0

    rejected_high = await handler.async_step_port({CONF_PORT: 70000})
    assert rejected_high["type"] == FlowResultType.FORM
    assert rejected_high["errors"] == {CONF_PORT: "invalid_port"}
    assert _serialized_fields(rejected_high["data_schema"])[CONF_PORT]["description"][
        "suggested_value"
    ] == 70000


async def test_options_data_only_change_after_rejection_schedules_reload(
    hass: HomeAssistant,
) -> None:
    """When Submit 2 only changes entry.data (options identical) after a rejection, async_schedule_reload is called."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F454",
        },
        options=_full_default_options(workers=1),
        unique_id=MAC_FOLLOWER,
    )
    entry.add_to_hass(hass)

    init = await hass.config_entries.options.async_init(entry.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM

    # Submit 1 fails with invalid_ip while editing host, password, and model only.
    rejected = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "bad-ip",
            CONF_OWN_PASSWORD: "67890",
            CONF_NAME: "F455",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {CONF_ADDRESS: "invalid_ip"}
    assert entry.data[CONF_HOST] == "192.0.2.40"
    assert entry.data[CONF_PASSWORD] == "12345"
    assert entry.data[CONF_NAME] == "F454"

    # Submit 2 fixes only the IP; options remain identical -> explicit async_schedule_reload must fire.
    with patch.object(
        hass.config_entries, "async_schedule_reload"
    ) as mock_schedule_reload:
        accepted = await hass.config_entries.options.async_configure(
            rejected["flow_id"],
            user_input={
                CONF_ADDRESS: "192.0.2.99",
                CONF_OWN_PASSWORD: "67890",
                CONF_NAME: "F455",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
            },
        )
        await hass.async_block_till_done()

    assert accepted["type"] == FlowResultType.CREATE_ENTRY
    mock_schedule_reload.assert_called_once_with(entry.entry_id)
    assert entry.data[CONF_HOST] == "192.0.2.99"
    assert entry.data[CONF_PASSWORD] == "67890"
    assert entry.data[CONF_NAME] == "F455"
    assert entry.data["model_source"] == "manual"
    assert entry.title == "F455 Gateway"


async def test_reconfigure_password_selector_no_reflection_and_blank_keeps_existing(
    hass: HomeAssistant,
) -> None:
    """Reconfigure masks password, never reflects stored or submitted passwords, and keeps existing password on blank submit."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F454",
        },
        options={CONF_WORKER_COUNT: 1, CONF_GENERATE_EVENTS: False},
        unique_id=MAC_FOLLOWER,
    )
    entry.add_to_hass(hass)

    init = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    assert init["type"] == FlowResultType.FORM
    init_ser = _serialized_fields(init["data_schema"])
    _assert_masked_unfilled_password_field(init_ser[CONF_PASSWORD])
    assert init_ser[CONF_CLEAR_PASSWORD]["selector"] == {"boolean": {}}
    assert init_ser[CONF_CLEAR_PASSWORD]["default"] is False
    assert init_ser[CONF_CLEAR_PASSWORD]["description"]["suggested_value"] is False

    # Conflict: entering a new password AND checking clear_password is rejected without reflecting the password.
    conflict = await hass.config_entries.flow.async_configure(
        init["flow_id"],
        user_input={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: "typed-new-secret",
            CONF_CLEAR_PASSWORD: True,
        },
    )
    assert conflict["type"] == FlowResultType.FORM
    assert conflict["errors"] == {CONF_PASSWORD: "password_and_clear_conflict"}
    conflict_ser = _serialized_fields(conflict["data_schema"])
    _assert_masked_unfilled_password_field(conflict_ser[CONF_PASSWORD])
    assert conflict_ser[CONF_CLEAR_PASSWORD]["description"]["suggested_value"] is True
    assert entry.data[CONF_PASSWORD] == "12345"

    # Submit 1 (with invalid IP + newly typed password): host/port are preserved, password is NOT reflected.
    rejected = await hass.config_entries.flow.async_configure(
        conflict["flow_id"],
        user_input={
            CONF_HOST: "not-an-ip",
            CONF_PORT: 20005,
            CONF_PASSWORD: "typed-new-secret",
            CONF_CLEAR_PASSWORD: False,
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {CONF_HOST: "invalid_ip"}
    serialized = _serialized_fields(rejected["data_schema"])
    assert serialized[CONF_HOST]["default"] == "not-an-ip"
    assert serialized[CONF_PORT]["default"] == 20005
    _assert_masked_unfilled_password_field(serialized[CONF_PASSWORD])
    assert serialized[CONF_CLEAR_PASSWORD]["description"]["suggested_value"] is False
    assert entry.data[CONF_HOST] == "192.0.2.40"
    assert entry.data[CONF_PASSWORD] == "12345"

    # Submit 2 (real ha-form payload): fix IP while leaving password blank (CONF_PASSWORD omitted) -> keeps existing password.
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        accepted = await hass.config_entries.flow.async_configure(
            rejected["flow_id"],
            user_input={
                CONF_HOST: "192.0.2.88",
                CONF_PORT: 20005,
            },
        )
        await hass.async_block_till_done()

    assert accepted["type"] == FlowResultType.ABORT
    assert accepted["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.0.2.88"
    assert entry.data[CONF_PORT] == 20005
    assert entry.data[CONF_PASSWORD] == "12345"

    # Non-empty password updates entry.data[CONF_PASSWORD].
    upd_init = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload",
        return_value=True,
    ):
        upd_done = await hass.config_entries.flow.async_configure(
            upd_init["flow_id"],
            user_input={
                CONF_HOST: "192.0.2.90",
                CONF_PORT: 20000,
                CONF_PASSWORD: "77777",
            },
        )
        await hass.async_block_till_done()
    assert upd_done["type"] == FlowResultType.ABORT
    assert entry.data[CONF_PASSWORD] == "77777"

    # Omitted key, empty string, and None all preserve the existing password.
    for blank_payload in ({}, {CONF_PASSWORD: ""}, {CONF_PASSWORD: None}):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PASSWORD: "99999"}
        )
        re_init = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        with patch(
            "homeassistant.config_entries.ConfigEntries.async_reload",
            return_value=True,
        ):
            re_done = await hass.config_entries.flow.async_configure(
                re_init["flow_id"],
                user_input={
                    CONF_HOST: "192.0.2.89",
                    CONF_PORT: 20000,
                    **blank_payload,
                },
            )
            await hass.async_block_till_done()
        assert re_done["type"] == FlowResultType.ABORT
        assert re_done["reason"] == "reconfigure_successful"
        assert entry.data[CONF_PASSWORD] == "99999"

    # Explicit clear_password=True survives a validation error on host, clears password to None, and is never persisted.
    clear_init = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    clear_rejected = await hass.config_entries.flow.async_configure(
        clear_init["flow_id"],
        user_input={
            CONF_HOST: "not-an-ip",
            CONF_PORT: 20000,
            CONF_CLEAR_PASSWORD: True,
        },
    )
    assert clear_rejected["type"] == FlowResultType.FORM
    assert clear_rejected["errors"] == {CONF_HOST: "invalid_ip"}
    clear_rej_ser = _serialized_fields(clear_rejected["data_schema"])
    assert clear_rej_ser[CONF_CLEAR_PASSWORD]["description"]["suggested_value"] is True
    _assert_masked_unfilled_password_field(clear_rej_ser[CONF_PASSWORD])
    assert entry.data[CONF_PASSWORD] == "99999"

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        clear_done = await hass.config_entries.flow.async_configure(
            clear_rejected["flow_id"],
            user_input={
                CONF_HOST: "192.0.2.91",
                CONF_PORT: 20000,
                CONF_CLEAR_PASSWORD: True,
            },
        )
        await hass.async_block_till_done()
    assert clear_done["type"] == FlowResultType.ABORT
    assert clear_done["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] is None
    assert CONF_CLEAR_PASSWORD not in entry.data
    assert CONF_CLEAR_PASSWORD not in entry.options

    # Entry with no stored password hides clear_password, stays None on blank submit, and accepts setting one later.
    none_init = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    none_ser = _serialized_fields(none_init["data_schema"])
    assert CONF_CLEAR_PASSWORD not in none_ser
    _assert_masked_unfilled_password_field(none_ser[CONF_PASSWORD])
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        none_done = await hass.config_entries.flow.async_configure(
            none_init["flow_id"],
            user_input={CONF_HOST: "192.0.2.92", CONF_PORT: 20000},
        )
        await hass.async_block_till_done()
    assert none_done["type"] == FlowResultType.ABORT
    assert entry.data[CONF_PASSWORD] is None


async def test_topology_cleared_primary_gateway_not_resurrected_and_rejected_on_follower(
    hass: HomeAssistant,
) -> None:
    """Clearing CONF_PRIMARY_GATEWAY neither resurrects the stored MAC on error nor silently saves on a follower."""
    primary = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Gateway",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            "mac": MAC_PRIMARY,
            CONF_NAME: "F461",
            CONF_PASSWORD: "12345",
        },
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_WORKER_COUNT: 1,
        },
        unique_id=MAC_PRIMARY,
    )
    follower = MockConfigEntry(
        domain=DOMAIN,
        title="F455 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F455",
            CONF_PASSWORD: "12345",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_DELEGATED_WHOS: [1, 2],
        },
        unique_id=MAC_FOLLOWER,
    )
    primary.add_to_hass(hass)
    follower.add_to_hass(hass)

    init = await hass.config_entries.options.async_init(follower.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM
    init_ser = _serialized_fields(init["data_schema"])
    assert (
        init_ser[CONF_PRIMARY_GATEWAY]["description"]["suggested_value"]
        == MAC_PRIMARY
    )

    # Case 1 (live Playwright Submit 2B): omitting cleared primary_gateway and delegated_whos
    # alongside invalid_ip must omit description on primary_gateway (never resurrect MAC_PRIMARY).
    rejected_ip = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "not-an-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
        },
    )
    assert rejected_ip["type"] == FlowResultType.FORM
    assert rejected_ip["errors"] == {CONF_ADDRESS: "invalid_ip"}
    ser_ip = _serialized_fields(rejected_ip["data_schema"])
    assert "description" not in ser_ip[CONF_PRIMARY_GATEWAY]
    assert ser_ip[CONF_DELEGATED_WHOS]["description"]["suggested_value"] == []

    # Case 2: Fixing IP while leaving primary_gateway cleared (omitted) on a secondary follower
    # must reject with primary_gateway_required instead of silently falling back to MAC_PRIMARY.
    rejected_pri = await hass.config_entries.options.async_configure(
        rejected_ip["flow_id"],
        user_input={
            CONF_ADDRESS: "192.0.2.40",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
        },
    )
    assert rejected_pri["type"] == FlowResultType.FORM
    assert rejected_pri["errors"] == {
        CONF_PRIMARY_GATEWAY: "primary_gateway_required"
    }
    ser_pri = _serialized_fields(rejected_pri["data_schema"])
    assert "description" not in ser_pri[CONF_PRIMARY_GATEWAY]
    assert follower.options[CONF_PRIMARY_GATEWAY] == MAC_PRIMARY

    # Case 3: Switching to standalone while omitting primary_gateway succeeds and pops primary_gateway.
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        accepted = await hass.config_entries.options.async_configure(
            rejected_pri["flow_id"],
            user_input={
                CONF_ADDRESS: "192.0.2.40",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_BUS_TOPOLOGY: TOPOLOGY_STANDALONE,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            },
        )
        await hass.async_block_till_done()
    assert accepted["type"] == FlowResultType.FORM
    assert accepted["errors"] == {
        CONF_GATEWAY_ROLE: "secondary_requires_shared_topology"
    }

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        accepted_primary = await hass.config_entries.options.async_configure(
            accepted["flow_id"],
            user_input={
                CONF_ADDRESS: "192.0.2.40",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_BUS_TOPOLOGY: TOPOLOGY_STANDALONE,
            },
        )
        await hass.async_block_till_done()
    assert accepted_primary["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_PRIMARY_GATEWAY not in follower.options


async def test_onboarding_bus_topology_cleared_delegated_whos_not_resurrected_on_error(
    hass: HomeAssistant,
) -> None:
    """Onboarding async_step_bus_topology preserves cleared/omitted delegated_whos on error instead of resurrecting inferred WHOs."""
    mac_standby = "00:03:50:33:33:33"
    mac_new = "00:03:50:44:44:44"
    primary = MockConfigEntry(
        domain=DOMAIN,
        title="MyHomeServer1 Gateway",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            "mac": MAC_PRIMARY,
            CONF_NAME: "MyHomeServer1",
        },
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_WORKER_COUNT: 1,
        },
        unique_id=MAC_PRIMARY,
    )
    standby = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.11",
            CONF_PORT: 20000,
            "mac": mac_standby,
            CONF_NAME: "F454",
        },
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_WORKER_COUNT: 1,
        },
        unique_id=mac_standby,
    )
    primary.add_to_hass(hass)
    standby.add_to_hass(hass)

    handler = MyhomeFlowHandler()
    handler.hass = hass
    handler._pending_entry = (
        "MH202 Gateway",
        {
            CONF_HOST: "192.0.2.20",
            CONF_PORT: 20000,
            "mac": mac_new,
            CONF_NAME: "MH202",
        },
        {CONF_WORKER_COUNT: 1},
    )

    # Initial onboarding form recommends non-empty delegated_whos for MH202 next to MyHomeServer1.
    initial = await handler.async_step_bus_topology()
    assert initial["type"] == FlowResultType.FORM
    init_ser = _serialized_fields(initial["data_schema"])
    assert init_ser[CONF_DELEGATED_WHOS]["description"]["suggested_value"] != []

    # Rejecting with multiple_standbys while CONF_DELEGATED_WHOS is omitted (cleared) must render []
    # rather than resurrecting the inferred recommendation.
    rejected_omitted = await handler.async_step_bus_topology(
        {
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
        }
    )
    assert rejected_omitted["type"] == FlowResultType.FORM
    assert rejected_omitted["errors"] == {CONF_GATEWAY_ROLE: "multiple_standbys"}
    ser_omitted = _serialized_fields(rejected_omitted["data_schema"])
    assert ser_omitted[CONF_DELEGATED_WHOS]["description"]["suggested_value"] == []

    # Passing None on a secondary submit with unsupported WHOs or valid secondary also handles None safely.
    rejected_none = await handler.async_step_bus_topology(
        {
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_DELEGATED_WHOS: None,
        }
    )
    assert rejected_none["type"] == FlowResultType.FORM
    assert (
        _serialized_fields(rejected_none["data_schema"])[CONF_DELEGATED_WHOS][
            "description"
        ]["suggested_value"]
        == []
    )

    accepted_sec = await handler.async_step_bus_topology(
        {
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_DELEGATED_WHOS: None,
        }
    )
    assert accepted_sec["type"] == FlowResultType.CREATE_ENTRY
    assert accepted_sec["options"][CONF_DELEGATED_WHOS] == []


async def test_async_step_custom_preserves_zero_and_custom_port_on_invalid_ip(
    hass: HomeAssistant,
) -> None:
    """async_step_custom defaults to 20000 initially and preserves falsy port 0 and custom ports on invalid_ip."""
    handler = MyhomeFlowHandler()
    handler.hass = hass

    initial = await handler.async_step_custom()
    assert initial["type"] == FlowResultType.FORM
    init_ser = _serialized_fields(initial["data_schema"])
    assert init_ser["address"]["description"]["suggested_value"] == "192.168.1.100"
    assert init_ser["port"]["description"]["suggested_value"] == 20000

    rejected_zero = await handler.async_step_custom(
        {"address": "not-an-ip", "port": 0}
    )
    assert rejected_zero["type"] == FlowResultType.FORM
    assert rejected_zero["errors"] == {"address": "invalid_ip"}
    zero_ser = _serialized_fields(rejected_zero["data_schema"])
    assert zero_ser["address"]["description"]["suggested_value"] == "not-an-ip"
    assert zero_ser["port"]["description"]["suggested_value"] == 0

    rejected_custom = await handler.async_step_custom(
        {"address": "not-an-ip", "port": 20005}
    )
    assert rejected_custom["type"] == FlowResultType.FORM
    assert (
        _serialized_fields(rejected_custom["data_schema"])["port"]["description"][
            "suggested_value"
        ]
        == 20005
    )

    # Cleared empty address ("") must stay "" on error rather than resurrecting "192.168.1.100".
    rejected_empty_addr = await handler.async_step_custom(
        {"address": "", "port": 20005}
    )
    assert rejected_empty_addr["errors"] == {"address": "invalid_ip"}
    assert (
        _serialized_fields(rejected_empty_addr["data_schema"])["address"][
            "description"
        ]["suggested_value"]
        == ""
    )

    # Cleared empty serialNumber ("") in custom_manual must stay "" rather than resurrecting "00:03:50:00:00:00".
    handler._custom_address = "192.0.2.10"
    handler._custom_port = 20000
    initial_manual = await handler.async_step_custom_manual()
    assert (
        _serialized_fields(initial_manual["data_schema"])["serialNumber"][
            "description"
        ]["suggested_value"]
        == "00:03:50:00:00:00"
    )
    rejected_empty_mac = await handler.async_step_custom_manual(
        {"serialNumber": "", "modelName": "F454"}
    )
    assert rejected_empty_mac["errors"] == {"serialNumber": "invalid_mac"}
    assert (
        _serialized_fields(rejected_empty_mac["data_schema"])["serialNumber"][
            "description"
        ]["suggested_value"]
        == ""
    )


async def test_options_password_selector_no_reflection_and_blank_keeps_existing(
    hass: HomeAssistant,
) -> None:
    """Options flow masks password, never reflects stored/submitted values, keeps password on blank submit, and reloads on password update."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F454",
        },
        options=_full_default_options(workers=1),
        unique_id=MAC_FOLLOWER,
    )
    entry.add_to_hass(hass)

    for blank_payload in ({}, {CONF_OWN_PASSWORD: ""}, {CONF_OWN_PASSWORD: None}):
        init = await hass.config_entries.options.async_init(entry.entry_id)
        init = await hass.config_entries.options.async_configure(
            init["flow_id"], {"next_step_id": "user"}
        )
        assert init["type"] == FlowResultType.FORM
        _assert_masked_unfilled_password_field(
            _serialized_fields(init["data_schema"])[CONF_OWN_PASSWORD]
        )
        rejected = await hass.config_entries.options.async_configure(
            init["flow_id"],
            user_input={
                CONF_ADDRESS: "bad-ip",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                **blank_payload,
            },
        )
        assert rejected["type"] == FlowResultType.FORM
        assert rejected["errors"] == {CONF_ADDRESS: "invalid_ip"}
        _assert_masked_unfilled_password_field(
            _serialized_fields(rejected["data_schema"])[CONF_OWN_PASSWORD]
        )
        assert entry.data[CONF_PASSWORD] == "12345"

        with patch.object(
            hass.config_entries, "async_schedule_reload"
        ) as mock_schedule_reload:
            accepted = await hass.config_entries.options.async_configure(
                rejected["flow_id"],
                user_input={
                    CONF_ADDRESS: "192.0.2.40",
                    CONF_WORKER_COUNT: 1,
                    CONF_GENERATE_EVENTS: False,
                    **blank_payload,
                },
            )
            await hass.async_block_till_done()

        assert accepted["type"] == FlowResultType.CREATE_ENTRY
        assert entry.data[CONF_PASSWORD] == "12345"
        mock_schedule_reload.assert_not_called()

    # Conflict: providing both a new password and clear_password=True is rejected; clear_password checkbox is preserved while password is not reflected.
    init_clear = await hass.config_entries.options.async_init(entry.entry_id)
    init_clear = await hass.config_entries.options.async_configure(
        init_clear["flow_id"], {"next_step_id": "user"}
    )
    assert init_clear["type"] == FlowResultType.FORM
    init_clear_ser = _serialized_fields(init_clear["data_schema"])
    assert init_clear_ser[CONF_CLEAR_PASSWORD]["selector"] == {"boolean": {}}
    assert init_clear_ser[CONF_CLEAR_PASSWORD]["default"] is False
    assert init_clear_ser[CONF_CLEAR_PASSWORD]["description"]["suggested_value"] is False

    conflict = await hass.config_entries.options.async_configure(
        init_clear["flow_id"],
        user_input={
            CONF_ADDRESS: "192.0.2.40",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_OWN_PASSWORD: "new-secret",
            CONF_CLEAR_PASSWORD: True,
        },
    )
    assert conflict["type"] == FlowResultType.FORM
    assert conflict["errors"] == {CONF_OWN_PASSWORD: "password_and_clear_conflict"}
    conflict_ser = _serialized_fields(conflict["data_schema"])
    _assert_masked_unfilled_password_field(conflict_ser[CONF_OWN_PASSWORD])
    assert conflict_ser[CONF_CLEAR_PASSWORD]["description"]["suggested_value"] is True
    assert entry.data[CONF_PASSWORD] == "12345"

    # clear_password=True survives an invalid_ip rejection, clears password to None with a data-only reload, and is never persisted.
    clear_rejected = await hass.config_entries.options.async_configure(
        conflict["flow_id"],
        user_input={
            CONF_ADDRESS: "bad-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_CLEAR_PASSWORD: True,
        },
    )
    assert clear_rejected["type"] == FlowResultType.FORM
    assert clear_rejected["errors"] == {CONF_ADDRESS: "invalid_ip"}
    clear_rej_ser = _serialized_fields(clear_rejected["data_schema"])
    assert clear_rej_ser[CONF_CLEAR_PASSWORD]["description"]["suggested_value"] is True
    _assert_masked_unfilled_password_field(clear_rej_ser[CONF_OWN_PASSWORD])

    with patch.object(
        hass.config_entries, "async_schedule_reload"
    ) as mock_schedule_reload:
        cleared = await hass.config_entries.options.async_configure(
            clear_rejected["flow_id"],
            user_input={
                CONF_ADDRESS: "192.0.2.40",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_CLEAR_PASSWORD: True,
            },
        )
        await hass.async_block_till_done()

    assert cleared["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_PASSWORD] is None
    assert CONF_CLEAR_PASSWORD not in entry.data
    assert CONF_CLEAR_PASSWORD not in entry.options
    mock_schedule_reload.assert_called_once_with(entry.entry_id)

    # Once cleared, options hides clear_password; providing a new password does not reflect it on validation error, and triggers data-only reload when saved.
    init2 = await hass.config_entries.options.async_init(entry.entry_id)
    init2 = await hass.config_entries.options.async_configure(
        init2["flow_id"], {"next_step_id": "user"}
    )
    assert init2["type"] == FlowResultType.FORM
    assert CONF_CLEAR_PASSWORD not in _serialized_fields(init2["data_schema"])
    rejected2 = await hass.config_entries.options.async_configure(
        init2["flow_id"],
        user_input={
            CONF_ADDRESS: "bad-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_OWN_PASSWORD: "new-secret",
        },
    )
    assert rejected2["type"] == FlowResultType.FORM
    assert rejected2["errors"] == {CONF_ADDRESS: "invalid_ip"}
    _assert_masked_unfilled_password_field(
        _serialized_fields(rejected2["data_schema"])[CONF_OWN_PASSWORD]
    )

    with patch.object(
        hass.config_entries, "async_schedule_reload"
    ) as mock_schedule_reload:
        accepted2 = await hass.config_entries.options.async_configure(
            rejected2["flow_id"],
            user_input={
                CONF_ADDRESS: "192.0.2.40",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_OWN_PASSWORD: "new-secret",
            },
        )
        await hass.async_block_till_done()

    assert accepted2["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_PASSWORD] == "new-secret"
    assert CONF_CLEAR_PASSWORD not in entry.data
    assert CONF_CLEAR_PASSWORD not in entry.options
    mock_schedule_reload.assert_called_once_with(entry.entry_id)


async def test_password_step_selector_no_reflection_and_blank_payloads(
    hass: HomeAssistant,
) -> None:
    """Password step (initial setup + reauth) uses TextSelectorType.PASSWORD, never reflects secrets, surfaces password_required on blank submit, and supports open-LAN blank acceptance."""
    # 1. Initial setup: initial password_required shows NO premature error; blank submits surface password_required; password_error never reflects typed secret.
    with (
        patch("custom_components.myhome.config_flow.find_gateways", return_value=[]),
        patch("custom_components.myhome.config_flow.get_gateway", return_value=None),
        patch(
            "custom_components.myhome.config_flow.OWNSession.test_connection",
            side_effect=[
                {"Success": False, "Message": "password_required"},
                {"Success": False, "Message": "password_error"},
                {"Success": False, "Message": "password_required"},
                {"Success": False, "Message": "password_required"},
                {"Success": False, "Message": "password_required"},
                {"Success": True},
            ],
        ),
        patch(
            "custom_components.myhome.config_flow.identify_gateway",
            AsyncMock(return_value=(None, None, None)),
        ),
        patch("custom_components.myhome.async_setup_entry", return_value=True),
    ):
        r0 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        r1 = await hass.config_entries.flow.async_configure(
            r0["flow_id"], {"serial": "00:00:00:00:00:00"}
        )
        r2 = await hass.config_entries.flow.async_configure(
            r1["flow_id"], {"address": "192.0.2.55", "port": 20000}
        )
        r3 = await hass.config_entries.flow.async_configure(
            r2["flow_id"], {"serialNumber": "00:03:50:55:55:55", "modelName": "F454"}
        )
        assert r3["type"] == FlowResultType.FORM
        assert r3["step_id"] == "password"
        assert r3["errors"] == {}
        _assert_masked_unfilled_password_field(
            _serialized_fields(r3["data_schema"])[CONF_OWN_PASSWORD]
        )

        # Wrong password retry must NOT reflect the failed attempt.
        r4 = await hass.config_entries.flow.async_configure(
            r3["flow_id"], {CONF_OWN_PASSWORD: "wrong-attempt"}
        )
        assert r4["type"] == FlowResultType.FORM
        assert r4["step_id"] == "password"
        assert r4["errors"] == {CONF_OWN_PASSWORD: "password_error"}
        _assert_masked_unfilled_password_field(
            _serialized_fields(r4["data_schema"])[CONF_OWN_PASSWORD]
        )

        # Blank submits ({}, None, "") when gateway still requires password must surface errors[password] == "password_required".
        r5 = await hass.config_entries.flow.async_configure(r4["flow_id"], {})
        assert r5["type"] == FlowResultType.FORM
        assert r5["step_id"] == "password"
        assert r5["errors"] == {CONF_OWN_PASSWORD: "password_required"}
        r6 = await hass.config_entries.flow.async_configure(
            r5["flow_id"], {CONF_OWN_PASSWORD: None}
        )
        assert r6["type"] == FlowResultType.FORM
        assert r6["step_id"] == "password"
        assert r6["errors"] == {CONF_OWN_PASSWORD: "password_required"}
        r6b = await hass.config_entries.flow.async_configure(
            r6["flow_id"], {CONF_OWN_PASSWORD: ""}
        )
        assert r6b["type"] == FlowResultType.FORM
        assert r6b["step_id"] == "password"
        assert r6b["errors"] == {CONF_OWN_PASSWORD: "password_required"}

        # Final empty submit succeeds when gateway allows open LAN and stores None (not "None").
        r7 = await hass.config_entries.flow.async_configure(r6b["flow_id"], {})
        assert r7["type"] == FlowResultType.CREATE_ENTRY
        assert r7["data"][CONF_PASSWORD] is None

    # 2. Reauth: stored password never reflected; blank submit when password required shows password_required (does NOT silently clear error banner).
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.56",
            CONF_PORT: 20000,
            CONF_PASSWORD: "super-secret-stored",
            "mac": "00:03:50:56:56:56",
            CONF_NAME: "F454",
        },
        unique_id="00:03:50:56:56:56",
    )
    entry.add_to_hass(hass)

    reauth_init = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
            "unique_id": entry.unique_id,
        },
        data=entry.data,
    )
    assert reauth_init["type"] == FlowResultType.FORM
    assert reauth_init["step_id"] == "password"
    assert reauth_init["errors"] == {CONF_OWN_PASSWORD: "password_error"}
    _assert_masked_unfilled_password_field(
        _serialized_fields(reauth_init["data_schema"])[CONF_OWN_PASSWORD]
    )

    with (
        patch(
            "custom_components.myhome.config_flow.OWNSession.test_connection",
            side_effect=[
                {"Success": False, "Message": "password_required"},
                {"Success": False, "Message": "password_error"},
                {"Success": True, "Message": None},
            ],
        ),
        patch.object(hass.config_entries, "async_reload", return_value=True),
    ):
        reauth_blank = await hass.config_entries.flow.async_configure(
            reauth_init["flow_id"], {}
        )
        assert reauth_blank["type"] == FlowResultType.FORM
        assert reauth_blank["step_id"] == "password"
        assert reauth_blank["errors"] == {CONF_OWN_PASSWORD: "password_required"}
        _assert_masked_unfilled_password_field(
            _serialized_fields(reauth_blank["data_schema"])[CONF_OWN_PASSWORD]
        )

        reauth_err = await hass.config_entries.flow.async_configure(
            reauth_blank["flow_id"], {CONF_OWN_PASSWORD: "wrong-reauth-try"}
        )
        assert reauth_err["type"] == FlowResultType.FORM
        assert reauth_err["step_id"] == "password"
        assert reauth_err["errors"] == {CONF_OWN_PASSWORD: "password_error"}
        _assert_masked_unfilled_password_field(
            _serialized_fields(reauth_err["data_schema"])[CONF_OWN_PASSWORD]
        )

        reauth_ok = await hass.config_entries.flow.async_configure(
            reauth_err["flow_id"], {CONF_OWN_PASSWORD: "rotated-secret"}
        )
        await hass.async_block_till_done()

    assert reauth_ok["type"] == FlowResultType.ABORT
    assert reauth_ok["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "rotated-secret"

    # 3. Reauth when password was removed on gateway (open LAN): blank submit succeeds and stores None.
    reauth_open = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
            "unique_id": entry.unique_id,
        },
        data=entry.data,
    )
    assert reauth_open["type"] == FlowResultType.FORM
    assert reauth_open["step_id"] == "password"
    with (
        patch(
            "custom_components.myhome.config_flow.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch.object(hass.config_entries, "async_reload", return_value=True),
    ):
        reauth_cleared = await hass.config_entries.flow.async_configure(
            reauth_open["flow_id"], {}
        )
        await hass.async_block_till_done()
    assert reauth_cleared["type"] == FlowResultType.ABORT
    assert reauth_cleared["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] is None


async def test_options_f454_to_mh200n_submit2_recovery(
    hass: HomeAssistant,
) -> None:
    """Switching F454 -> MH200N rejected for 3 workers succeeds on Submit 2 when lowered to 1."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F454",
        },
        options={CONF_WORKER_COUNT: 3, CONF_GENERATE_EVENTS: False},
        unique_id=MAC_FOLLOWER,
    )
    entry.add_to_hass(hass)

    init = await hass.config_entries.options.async_init(entry.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM

    rejected = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "192.0.2.40",
            CONF_OWN_PASSWORD: "12345",
            CONF_NAME: "MH200N",
            CONF_WORKER_COUNT: 3,
            CONF_GENERATE_EVENTS: False,
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {
        CONF_WORKER_COUNT: "worker_count_above_gateway_limit"
    }
    assert _field_by_name(rejected["data_schema"], CONF_NAME).default() == "MH200N"
    assert (
        _field_by_name(rejected["data_schema"], CONF_WORKER_COUNT).description[
            "suggested_value"
        ]
        == 1
    )
    assert entry.data[CONF_NAME] == "F454"

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        accepted = await hass.config_entries.options.async_configure(
            rejected["flow_id"],
            user_input={
                CONF_ADDRESS: "192.0.2.40",
                CONF_OWN_PASSWORD: "12345",
                CONF_NAME: "MH200N",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
            },
        )
        await hass.async_block_till_done()

    assert accepted["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_NAME] == "MH200N"
    assert entry.data["model_source"] == "manual"
    assert entry.title == "MH200N Gateway"
    assert entry.options[CONF_WORKER_COUNT] == 1


async def test_topology_secondary_none_delegated_whos_and_cleared_dropdowns(
    hass: HomeAssistant,
) -> None:
    """Options topology handles CONF_DELEGATED_WHOS=None on secondary and simultaneous clearing of optional topology dropdowns."""
    from custom_components.myhome.topology import validate_shared_bus_topology

    primary = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Gateway",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            "mac": MAC_PRIMARY,
            CONF_NAME: "F461",
            CONF_PASSWORD: "12345",
        },
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_WORKER_COUNT: 1,
        },
        unique_id=MAC_PRIMARY,
    )
    follower = MockConfigEntry(
        domain=DOMAIN,
        title="F455 Gateway",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            "mac": MAC_FOLLOWER,
            CONF_NAME: "F455",
            CONF_PASSWORD: "12345",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_DELEGATED_WHOS: [1, 2],
        },
        unique_id=MAC_FOLLOWER,
    )
    primary.add_to_hass(hass)
    follower.add_to_hass(hass)

    # 1. validate_shared_bus_topology & async_step_user with CONF_DELEGATED_WHOS=None on ROLE_SECONDARY must not raise TypeError.
    assert (
        validate_shared_bus_topology(
            hass,
            follower,
            {
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
                CONF_DELEGATED_WHOS: None,
            },
        )
        == {}
    )

    flow = MyhomeOptionsFlowHandler(follower)
    flow.hass = hass
    await flow.async_step_init()
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        saved_none_whos = await flow.async_step_user(
            {
                CONF_ADDRESS: "192.0.2.40",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
                CONF_DELEGATED_WHOS: None,
            }
        )
    assert saved_none_whos["type"] == FlowResultType.CREATE_ENTRY
    assert saved_none_whos["data"][CONF_DELEGATED_WHOS] == []

    # 2. Clearing only bus_topology while keeping gateway_role=secondary rejects with secondary_requires_shared_topology
    #    and re-renders bus_topology="standalone" (never resurrecting stored "shared").
    hass.config_entries.async_update_entry(
        follower,
        options={
            **follower.options,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    init = await hass.config_entries.options.async_init(follower.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    cleared_topo_only = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            CONF_ADDRESS: "192.0.2.40",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
        },
    )
    assert cleared_topo_only["type"] == FlowResultType.FORM
    assert cleared_topo_only["errors"] == {
        CONF_GATEWAY_ROLE: "secondary_requires_shared_topology"
    }
    ser_topo_only = _serialized_fields(cleared_topo_only["data_schema"])
    assert (
        ser_topo_only[CONF_BUS_TOPOLOGY]["description"]["suggested_value"]
        == TOPOLOGY_STANDALONE
    )
    assert (
        ser_topo_only[CONF_GATEWAY_ROLE]["description"]["suggested_value"]
        == ROLE_SECONDARY
    )

    # 3. Simultaneously clearing all 4 topology fields (omitted by ha-form):
    #    - on invalid_ip error: renders standalone + primary + omitted primary_gateway + [] delegated_whos (never resurrects stored follower state);
    #    - on valid submit: resets entry to standalone + primary and pops primary_gateway & delegated_whos.
    cleared_all_err = await hass.config_entries.options.async_configure(
        cleared_topo_only["flow_id"],
        user_input={
            CONF_ADDRESS: "not-an-ip",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
        },
    )
    assert cleared_all_err["type"] == FlowResultType.FORM
    assert cleared_all_err["errors"] == {CONF_ADDRESS: "invalid_ip"}
    ser_all_err = _serialized_fields(cleared_all_err["data_schema"])
    assert (
        ser_all_err[CONF_BUS_TOPOLOGY]["description"]["suggested_value"]
        == TOPOLOGY_STANDALONE
    )
    assert (
        ser_all_err[CONF_GATEWAY_ROLE]["description"]["suggested_value"]
        == ROLE_PRIMARY
    )
    assert "description" not in ser_all_err[CONF_PRIMARY_GATEWAY]
    assert ser_all_err[CONF_DELEGATED_WHOS]["description"]["suggested_value"] == []

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        cleared_all_ok = await hass.config_entries.options.async_configure(
            cleared_all_err["flow_id"],
            user_input={
                CONF_ADDRESS: "192.0.2.40",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
            },
        )
        await hass.async_block_till_done()
    assert cleared_all_ok["type"] == FlowResultType.CREATE_ENTRY
    assert follower.options[CONF_BUS_TOPOLOGY] == TOPOLOGY_STANDALONE
    assert follower.options[CONF_GATEWAY_ROLE] == ROLE_PRIMARY
    assert CONF_PRIMARY_GATEWAY not in follower.options
    assert CONF_DELEGATED_WHOS not in follower.options


async def test_thermo_switch_reconfigure_cleared_optionals_and_unrouted_where_not_corrupted(
    hass: HomeAssistant,
) -> None:
    """ThermoSwitchSubentryFlowHandler.async_step_reconfigure neither resurrects cleared optional fields nor appends stale interface to edited where."""
    from custom_components.myhome.config_flow_thermo_switch import (
        ThermoSwitchSubentryFlowHandler,
    )
    from custom_components.myhome.const import (
        CONF_BUS_INTERFACE,
        CONF_TURN_OFF_COMMAND,
        CONF_TURN_ON_COMMAND,
        CONF_WHERE,
        CONF_WHO,
        SUBENTRY_TYPE_THERMO_SWITCH,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Gateway",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            "mac": MAC_PRIMARY,
            CONF_NAME: "F461",
        },
        unique_id=MAC_PRIMARY,
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_THERMO_SWITCH,
                "title": "Old Towel (WHO 4 / WHERE 7#1#4#01)",
                "unique_id": None,
                "data": {
                    CONF_WHO: "4",
                    CONF_WHERE: "7#1",
                    CONF_BUS_INTERFACE: "01",
                    CONF_NAME: "Old Towel",
                    CONF_TURN_ON_COMMAND: "*25*21#1*21##",
                    CONF_TURN_OFF_COMMAND: "*25*21#2*21##",
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub_id = next(iter(entry.subentries))

    init = await entry.start_subentry_reconfigure_flow(hass, sub_id)
    assert init["type"] == FlowResultType.FORM
    init_ser = _serialized_fields(init["data_schema"])
    assert init_ser[CONF_WHERE]["description"]["suggested_value"] == "7#1#4#01"
    assert init_ser[CONF_NAME]["description"]["suggested_value"] == "Old Towel"

    # Simulate ha-form omitting cleared CONF_NAME and CONF_TURN_OFF_COMMAND while editing where to unrouted "8#1".
    rejected = await hass.config_entries.subentries.async_configure(
        init["flow_id"],
        user_input={
            CONF_WHERE: "8#1",
            CONF_TURN_ON_COMMAND: "*25*21#1*21##",
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {CONF_TURN_OFF_COMMAND: "paired_commands_required"}
    rej_ser = _serialized_fields(rejected["data_schema"])
    assert rej_ser[CONF_WHERE]["description"]["suggested_value"] == "8#1"
    assert rej_ser[CONF_NAME]["description"]["suggested_value"] == ""
    assert (
        rej_ser[CONF_TURN_ON_COMMAND]["description"]["suggested_value"]
        == "*25*21#1*21##"
    )
    assert rej_ser[CONF_TURN_OFF_COMMAND]["description"]["suggested_value"] == ""

    # Submit 2 omits CONF_TURN_ON_COMMAND too -> saves unnamed unrouted 8#1 cleanly.
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", return_value=True
    ):
        done = await hass.config_entries.subentries.async_configure(
            rejected["flow_id"],
            user_input={CONF_WHERE: "8#1"},
        )
        await hass.async_block_till_done()
    assert done["type"] == FlowResultType.ABORT
    assert done["reason"] == "reconfigure_successful"
    updated_sub = entry.subentries[sub_id]
    assert dict(updated_sub.data) == {CONF_WHO: "4", CONF_WHERE: "8#1"}
    assert ThermoSwitchSubentryFlowHandler is not None
