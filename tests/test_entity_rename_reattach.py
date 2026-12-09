"""End-to-end tests proving entity_id renames preserve live bus routing and bindings.

Home Assistant renames an entity's ``entity_id`` in ``Entity._async_process_registry_update_or_remove``
by calling ``await self.async_remove(force_remove=True)`` (which invokes every ``async_on_remove``
callback) and then re-adding the **same** entity instance via ``self.platform.async_add_entities([self])``.
These tests exercise real ``er.async_get(hass).async_update_entity(..., new_entity_id=...)``
across every platform binding that previously detached permanently until a config-entry reload.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.media_player.const import MediaPlayerState
from homeassistant.const import (
    CONF_HOST,
    CONF_MAC,
    CONF_PASSWORD,
    CONF_PORT,
    STATE_HOME,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.myhome.access_policy import EVENT_NOTIFICATION_ACTION, Phase
from custom_components.myhome.actuator_lock import actuator_locks_of
from custom_components.myhome.const import (
    CONF_DECODER_ENTITY,
    CONF_DECODER_SOURCE,
    CONF_SOURCE_TUNER,
    DOMAIN,
)
from custom_components.myhome.data import get_runtime_data
from custom_components.myhome.decoder_pool import DecoderPool
from custom_components.myhome.discovery import DeviceContext, PlatformDiscovery
from custom_components.myhome.myhome_device import bind_entity_lifecycle

MAC = "00:03:50:00:42:99"

PLANT = f"""
{MAC}:
  light:
    l1:
      where: "11"
      name: "Living Spot"
    lg1:
      where: "#1"
      name: "Living Group"
      members:
        - "11"
  cover:
    c1:
      where: "06"
      name: "Bedroom Shutter"
    c_all:
      where: "0"
      name: "All Shutters"
  climate:
    z2:
      zone: "2"
      name: "Living Room"
      humidity: true
"""


def _entry(
    tmp_path, *, extra_options: dict | None = None, gateway_name: str = "F461"
) -> MockConfigEntry:
    (tmp_path / "myhome.yaml").write_text(PLANT, encoding="utf-8")
    options = {"file_path": str(tmp_path / "myhome.yaml")}
    if extra_options:
        options.update(extra_options)
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": gateway_name,
        },
        options=options,
        unique_id=MAC,
    )


async def _setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    patches = [
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.send", new_callable=AsyncMock),
        patch(
            "custom_components.myhome.gateway.MyHOMEGatewayHandler.send_status_request",
            new_callable=AsyncMock,
        ),
    ]
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()
    runtime = get_runtime_data(entry)
    assert runtime is not None
    runtime.gateway._available = True
    async_dispatcher_send(hass, runtime.gateway.availability_signal)
    await hass.async_block_till_done()


def _deliver(hass: HomeAssistant, raw_frame: str) -> None:
    """Dispatch a parsed OpenWebNet event frame onto the gateway's live message bus."""
    msg = OWNEvent.parse(raw_frame)
    assert msg is not None, raw_frame
    async_dispatcher_send(hass, f"myhome_message_{MAC}", msg)


@pytest.mark.asyncio
async def test_rename_preserves_router_availability_lock_and_scope_tracking(
    hass: HomeAssistant, tmp_path
) -> None:
    """Renaming a light, cover, or scope cover keeps bus routing, locks, availability, and family intact."""
    entry = _entry(tmp_path)
    await _setup_entry(hass, entry)

    runtime = get_runtime_data(entry)
    assert runtime is not None
    gateway = runtime.gateway
    ent_reg = er.async_get(hass)

    # Confirm initial bus delivery before rename (including member-backed light group!)
    _deliver(hass, "*1*1*11##")
    _deliver(hass, "*2*2*06##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot").state == "on"
    assert hass.states.get("light.living_group").state == "on"
    assert hass.states.get("cover.bedroom_shutter").state == "closing"
    assert hass.states.get("cover.all_shutters").state == "closing"

    # Track light.living_group transitions while its member is renamed (group NOT renamed yet)
    group_states: list[str] = []
    unsub_group_watch = async_track_state_change_event(
        hass,
        ["light.living_group"],
        lambda event: group_states.append(event.data["new_state"].state)
        if event.data.get("new_state") is not None
        else None,
    )

    # Rename light, point cover (twice in a row!), and scope cover via real HA Entity Registry updates
    ent_reg.async_update_entity("light.living_spot", new_entity_id="light.living_spot_renamed")
    ent_reg.async_update_entity("cover.bedroom_shutter", new_entity_id="cover.shutter_mid")
    await hass.async_block_till_done()
    ent_reg.async_update_entity("cover.shutter_mid", new_entity_id="cover.shutter_final")
    ent_reg.async_update_entity("cover.all_shutters", new_entity_id="cover.house_shutters")
    await hass.async_block_till_done()
    unsub_group_watch()

    assert hass.states.get("light.living_spot") is None
    assert hass.states.get("cover.bedroom_shutter") is None
    assert hass.states.get("cover.shutter_mid") is None
    assert hass.states.get("cover.all_shutters") is None

    # Member rename keeps light.living_group available (never stuck unavailable!) before renaming the group
    assert STATE_UNAVAILABLE not in group_states
    assert hass.states.get("light.living_group").state == "on"

    # Non-rename ER update on member (name change without old_entity_id) is ignored cleanly
    ent_reg.async_update_entity("light.living_spot_renamed", name="Living Spot Friendly")
    await hass.async_block_till_done()

    # 1. Router subscriptions re-attached with single delivery (zero duplicate callbacks)
    cover_ent = runtime.entities["cover"]["06"]
    assert cover_ent.entity_id == "cover.shutter_final"
    assert runtime.router.subscribers("2", "06") == 1
    assert runtime.router.subscribers("1", "11") == 1

    _deliver(hass, "*1*0*11##")
    _deliver(hass, "*2*0*06##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot_renamed").state == "off"
    assert hass.states.get("light.living_group").state == "off"
    assert hass.states.get("cover.shutter_final").state == "unknown"
    assert hass.states.get("cover.house_shutters").state == "unknown"

    # Member turn-on also propagates to light.living_group under its original entity_id
    _deliver(hass, "*1*1*11##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "on"
    _deliver(hass, "*1*0*11##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "off"

    # 2. Scope cover follows renamed point cover under its new entity_id AND CoverFamily includes both
    _deliver(hass, "*2*1*06##")
    await hass.async_block_till_done()
    assert hass.states.get("cover.shutter_final").state == "opening"
    assert hass.states.get("cover.house_shutters").state == "opening"
    assert "06" in cover_ent._family.keys_moved_by("0", None)

    _deliver(hass, "*2*0*06##")
    await hass.async_block_till_done()
    assert hass.states.get("cover.shutter_final").state == "unknown"
    assert hass.states.get("cover.house_shutters").state == "unknown"

    # 3. WHO=14 ActuatorLockManager tracking survived rename on both light and cover
    lock_mgr = actuator_locks_of(gateway)
    assert lock_mgr is not None
    lock_mgr.observe(OWNEvent.parse("*14*0*11##"))
    lock_mgr.observe(OWNEvent.parse("*14*0*06##"))
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot_renamed").attributes.get("actuator_locked") is True
    assert hass.states.get("cover.shutter_final").attributes.get("actuator_locked") is True

    lock_mgr.observe(OWNEvent.parse("*14*1*11##"))
    lock_mgr.observe(OWNEvent.parse("*14*1*06##"))
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot_renamed").attributes.get("actuator_locked") is False
    assert hass.states.get("cover.shutter_final").attributes.get("actuator_locked") is False

    # 4. Gateway availability listener survived rename
    gateway._available = False
    async_dispatcher_send(hass, gateway.availability_signal)
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot_renamed").state == STATE_UNAVAILABLE
    assert hass.states.get("cover.shutter_final").state == STATE_UNAVAILABLE
    assert hass.states.get("cover.house_shutters").state == STATE_UNAVAILABLE

    gateway._available = True
    async_dispatcher_send(hass, gateway.availability_signal)
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot_renamed").state == "off"
    assert hass.states.get("cover.shutter_final").state == "unknown"

    # 5. Light group rename does not duplicate _member_entity_ids
    ent_reg.async_update_entity("light.living_group", new_entity_id="light.living_group_renamed")
    await hass.async_block_till_done()
    grp_comp = hass.data["entity_components"]["light"].get_entity("light.living_group_renamed")
    assert grp_comp is not None
    assert grp_comp._member_entity_ids == ["light.living_spot_renamed"]

    # 6. Real config-entry unload detaches everything cleanly (no leaked subscriptions)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert runtime.router.subscribers("2", "06") == 0
    assert runtime.router.subscribers("1", "11") == 0
    assert lock_mgr._entities == {}


@pytest.mark.asyncio
async def test_rename_preserves_climate_companion_sensors_and_sound_source(
    hass: HomeAssistant, tmp_path
) -> None:
    """Renaming climate, its companion sensors, actuator output sensor, and sound source keeps routing."""
    entry = _entry(
        tmp_path,
        extra_options={
            CONF_SOURCE_TUNER.format(1): True,
        },
        gateway_name="F454",
    )
    await _setup_entry(hass, entry)

    runtime = get_runtime_data(entry)
    assert runtime is not None
    gateway = runtime.gateway
    ent_reg = er.async_get(hass)

    # Seed initial WHO=4 readings so climate, companion temp/humidity, and actuator output sensor are live
    _deliver(hass, "*#4*2*0*0215##")
    _deliver(hass, "*#4*2*60*48##")
    _deliver(hass, "*#4*2#1*20*150##")
    await hass.async_block_till_done()

    clim_ent = runtime.entities["climate"]["2"]
    clim_ent._set_standalone_detected(True)
    assert ("2", None) in gateway.standalone_detected_zones

    # Find entity_ids of the climate companion sensors, actuator output sensor, and sound source
    temp_sensor = runtime.entities["sensor"]["4-2-temperature"]
    hum_sensor = runtime.entities["sensor"]["4-2-humidity"]
    act_sensor = runtime.entities["sensor"]["4-2#1-output-level"]
    sound_source = runtime.sound_sources["101"]
    assert temp_sensor.entity_id is not None
    assert hum_sensor.entity_id is not None
    assert act_sensor.entity_id is not None
    assert sound_source.entity_id is not None

    # Rename every single one via real HA Entity Registry updates
    ent_reg.async_update_entity(clim_ent.entity_id, new_entity_id="climate.living_renamed")
    ent_reg.async_update_entity(temp_sensor.entity_id, new_entity_id="sensor.living_temp_renamed")
    ent_reg.async_update_entity(hum_sensor.entity_id, new_entity_id="sensor.living_hum_renamed")
    ent_reg.async_update_entity(act_sensor.entity_id, new_entity_id="sensor.living_valve_renamed")
    ent_reg.async_update_entity(sound_source.entity_id, new_entity_id="media_player.tuner_1_renamed")
    await hass.async_block_till_done()

    # Runtime entity maps and standalone_detected_zones still hold the renamed entities
    assert runtime.entities["climate"]["2"] is clim_ent
    assert ("2", None) in gateway.standalone_detected_zones
    assert runtime.entities["sensor"]["4-2-temperature"] is temp_sensor
    assert runtime.entities["sensor"]["4-2-humidity"] is hum_sensor
    assert runtime.entities["sensor"]["4-2#1-output-level"] is act_sensor

    # Fresh WHO=4 frames still reach the renamed climate and companion sensors
    _deliver(hass, "*#4*2*0*0234##")
    _deliver(hass, "*#4*2*60*55##")
    _deliver(hass, "*#4*2#1*20*180##")
    await hass.async_block_till_done()
    assert hass.states.get("climate.living_renamed").attributes.get("current_temperature") == 23.4
    assert hass.states.get("sensor.living_temp_renamed").state == "23.4"
    assert hass.states.get("sensor.living_hum_renamed").state == "55.0"
    assert hass.states.get("sensor.living_valve_renamed").state == "80"

    # Fresh WHO=16 frame still reaches the renamed sound source (and only 1 router listener exists)
    assert runtime.router.subscribers("16", sound_source.device_key) == 1
    _deliver(hass, "*#16*101*6*0*103500##")
    await hass.async_block_till_done()
    assert sound_source._frequency_khz == 103500

    # Clean unload removes all bindings
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert runtime.router.subscribers("16", sound_source.device_key) == 0
    assert runtime.router.subscribers("4", "climate_sensor_zone:2") == 0
    assert ("2", None) not in gateway.standalone_detected_zones


@pytest.mark.asyncio
async def test_synchronous_discovery_routing_and_stub_fallback(hass: HomeAssistant) -> None:
    """PlatformDiscovery routes triggering frame before add, never double-subscribes, and supports stubs."""
    # 1. Stub entity without bind_lifecycle falls back to attach + async_on_remove
    unsub_called = 0
    remove_hooks: list = []

    def _stub_attach():
        def _unsub():
            nonlocal unsub_called
            unsub_called += 1

        return _unsub

    stub = SimpleNamespace(async_on_remove=remove_hooks.append)
    bind_entity_lifecycle(stub, _stub_attach)
    assert len(remove_hooks) == 1
    remove_hooks[0]()
    assert unsub_called == 1

    # MagicMock auto-creates callable attributes like .bind_lifecycle; must still attach immediately
    mock_ent = MagicMock()
    mock_unsub = MagicMock()
    bind_entity_lifecycle(mock_ent, lambda: mock_unsub)
    mock_ent.bind_lifecycle.assert_not_called()
    mock_ent.async_on_remove.assert_called_once_with(mock_unsub)

    # 2. PlatformDiscovery synchronous discovery frame routing still fires before async_added_to_hass
    from custom_components.myhome.const import DOMAIN as MH_DOMAIN
    from custom_components.myhome.light import MyHOMELight
    from tests.conftest import attach_runtime

    entry = MockConfigEntry(domain=MH_DOMAIN, data={"mac": MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    gw = MagicMock()
    gw.mac = MAC
    gw.log_id = "[gw]"
    gw.device_registry_id = None
    gw.availability_signal = f"myhome_avail_{MAC}"
    gw.is_who_available = MagicMock(return_value=True)
    gw.config_entry = entry
    gw._actuator_locks = None
    gw.send_status_request = AsyncMock()
    runtime = attach_runtime(hass, entry, MAC, gw)

    added: list = []

    def _build(ctx: DeviceContext):
        ent = MyHOMELight(
            hass=hass,
            name="Spot 15",
            entity_name=None,
            device_id=ctx.key,
            who="1",
            where=ctx.address.where,
            interface=ctx.address.interface,
            manufacturer="BTicino",
            model="Light",
            icon=None,
            icon_on=None,
            dimmable=False,
            gateway=gw,
        )
        ent._poll_on_add = False
        return ent

    disc = PlatformDiscovery(
        hass,
        entry,
        added.extend,
        platform="light",
        who="1",
        event_type=None,
        build=_build,
    )
    disc.handle_message(OWNEvent.parse("*1*1*15##"))
    assert len(added) == 1
    ent = added[0]
    # Triggering discovery frame was routed synchronously BEFORE async_added_to_hass()
    assert ent.is_on is True
    assert runtime.router.subscribers("1", "15") == 1

    # Calling async_added_to_hass() on first add does NOT double-subscribe
    ent.hass = hass
    ent.entity_id = "light.spot_15"
    await ent.async_added_to_hass()
    assert runtime.router.subscribers("1", "15") == 1

    # Simulated remove + re-add (rename) detaches then re-attaches once
    ent._call_on_remove_callbacks()
    assert runtime.router.subscribers("1", "15") == 0
    ent.entity_id = "light.spot_15_renamed"
    await ent.async_added_to_hass()
    assert runtime.router.subscribers("1", "15") == 1
    disc.handle_message(OWNEvent.parse("*1*0*15##"))
    assert ent.is_on is False

    # Calling _activate_lifecycle_binding while already active is a safe no-op
    assert ent._lifecycle_bindings is not None
    ent._activate_lifecycle_binding(ent._lifecycle_bindings[0])
    assert runtime.router.subscribers("1", "15") == 1

    # Final removal detaches cleanly; invoking the _detach hook twice is idempotent
    detach_hook = [cb for cb in ent._on_remove if cb.__name__ == "_detach"][0]
    ent._call_on_remove_callbacks()
    assert runtime.router.subscribers("1", "15") == 0
    detach_hook()
    assert runtime.router.subscribers("1", "15") == 0


@pytest.mark.asyncio
async def test_light_group_tracks_late_created_member_with_existing_state(
    hass: HomeAssistant, tmp_path
) -> None:
    """MyHOMELightGroup subscribes to a declared member registered after group startup."""
    yaml_text = f"""
{MAC}:
  light:
    lg_late:
      where: "#3"
      name: "Late Group"
      members:
        - "19"
"""
    (tmp_path / "myhome.yaml").write_text(yaml_text, encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F461",
        },
        options={"file_path": str(tmp_path / "myhome.yaml")},
        unique_id=MAC,
    )
    await _setup_entry(hass, entry)

    ent_reg = er.async_get(hass)
    grp_ent = hass.data["entity_components"]["light"].get_entity("light.late_group")
    assert grp_ent is not None
    assert grp_ent._member_entity_ids == []

    # Live bus discovery creates the declared member after group startup (action="create")
    _deliver(hass, "*1*1*19##")
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.light_19"]
    assert hass.states.get("light.late_group").state == "on"

    # Renaming the late-discovered member also keeps the group synchronized
    ent_reg.async_update_entity("light.light_19", new_entity_id="light.late_member_19_renamed")
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.late_member_19_renamed"]
    assert hass.states.get("light.late_group").state == "on"
    _deliver(hass, "*1*0*19##")
    await hass.async_block_till_done()
    assert hass.states.get("light.late_group").state == "off"


@pytest.mark.asyncio
async def test_round_trip_rename_preserves_live_state_and_skips_redundant_polls(
    hass: HomeAssistant, tmp_path
) -> None:
    """Round-trip A -> B -> A rename preserves live state, re-arms timers, and sends zero bus polls."""
    yaml_text = f"""
{MAC}:
  light:
    d1:
      where: "12"
      name: "Living Dimmer"
      dimmable: true
    lg_assumed:
      where: "#2"
      name: "Assumed Group"
  cover:
    c_timed:
      where: "07"
      name: "Timed Shutter"
      travel_time: 20
  climate:
    z2:
      zone: "2"
      name: "Living Room"
      fan: true
  binary_sensor:
    m1:
      who: 1
      where: "52"
      device_class: "motion"
      name: "Hall Motion"
  alarm_control_panel:
    a0:
      where: "0"
      name: "Home Alarm"
"""
    (tmp_path / "myhome.yaml").write_text(yaml_text, encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F454",
        },
        options={
            "file_path": str(tmp_path / "myhome.yaml"),
            CONF_SOURCE_TUNER.format(1): True,
        },
        unique_id=MAC,
    )

    # Record router subscription count when MyHOMEMotionSensor sends its initial PIR/timeout queries
    motion_subscribers_at_query: list[int] = []
    send_mock = AsyncMock()

    async def _record_status_request(cmd, *args, **kwargs):
        raw = str(cmd)
        if "*#1*52*" in raw:
            rt = get_runtime_data(entry)
            assert rt is not None
            motion_subscribers_at_query.append(rt.router.subscribers("1", "light_motion:52"))

    status_mock = AsyncMock(side_effect=_record_status_request)
    entry.add_to_hass(hass)
    patches = [
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.send", send_mock),
        patch(
            "custom_components.myhome.gateway.MyHOMEGatewayHandler.send_status_request",
            status_mock,
        ),
    ]
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        runtime = get_runtime_data(entry)
        assert runtime is not None
        runtime.gateway._available = True
        async_dispatcher_send(hass, runtime.gateway.availability_signal)
        await hass.async_block_till_done()

        # Verify MyHOMEMotionSensor attached its FrameRouter subscription BEFORE sending startup queries
        assert len(motion_subscribers_at_query) >= 2
        assert all(count == 1 for count in motion_subscribers_at_query)

        # Discover a WHO=16 audio zone too (with profile_supports_who(16) == False so startup would poll)
        runtime.gateway.profile_supports_who = MagicMock(return_value=False)
        _deliver(hass, "*16*0*01##")
        await hass.async_block_till_done()
        audio_ent = hass.data["entity_components"]["media_player"].get_entity(
            "media_player.audio_zone_01"
        )
        assert audio_ent is not None
        assert audio_ent.entity_id is not None

        ent_reg = er.async_get(hass)

        # 1. Dimmer MyHOMELight: brightness 255 -> A->B -> dim 51 -> B->A stays 51 (no stale restore, 0 polls)
        _deliver(hass, "*#1*12*1*200*0##")
        await hass.async_block_till_done()
        dimmer_ent = hass.data["entity_components"]["light"].get_entity("light.living_dimmer")
        assert dimmer_ent is not None
        assert hass.states.get("light.living_dimmer").attributes["brightness"] == 255
        assert dimmer_ent._brightness_restored is False

        send_mock.reset_mock()
        status_mock.reset_mock()
        ent_reg.async_update_entity("light.living_dimmer", new_entity_id="light.living_dimmer_tmp")
        await hass.async_block_till_done()
        assert send_mock.call_count == 0
        assert status_mock.call_count == 0

        _deliver(hass, "*#1*12*1*120*0##")
        await hass.async_block_till_done()
        assert hass.states.get("light.living_dimmer_tmp").attributes["brightness"] == 51

        ent_reg.async_update_entity("light.living_dimmer_tmp", new_entity_id="light.living_dimmer")
        await hass.async_block_till_done()
        assert hass.states.get("light.living_dimmer").attributes["brightness"] == 51
        assert dimmer_ent._brightness_restored is False
        assert send_mock.call_count == 0
        assert status_mock.call_count == 0

        # 2. MyHOMEMotionSensor: on -> A->B (timer re-armed, 0 polls) -> off -> B->A stays off (0 polls)
        _deliver(hass, "*1*34*52##")
        await hass.async_block_till_done()
        motion_ent = hass.data["entity_components"]["binary_sensor"].get_entity(
            "binary_sensor.hall_motion_motion"
        )
        assert motion_ent is not None
        assert hass.states.get("binary_sensor.hall_motion_motion").state == "on"
        assert motion_ent._timeout_unsub is not None

        send_mock.reset_mock()
        status_mock.reset_mock()
        ent_reg.async_update_entity(
            "binary_sensor.hall_motion_motion", new_entity_id="binary_sensor.hall_motion_tmp"
        )
        await hass.async_block_till_done()
        assert hass.states.get("binary_sensor.hall_motion_tmp").state == "on"
        assert motion_ent._timeout_unsub is not None
        assert send_mock.call_count == 0
        assert status_mock.call_count == 0

        _deliver(hass, "*1*39*52##")
        await hass.async_block_till_done()
        assert hass.states.get("binary_sensor.hall_motion_tmp").state == "off"

        ent_reg.async_update_entity(
            "binary_sensor.hall_motion_tmp", new_entity_id="binary_sensor.hall_motion_motion"
        )
        await hass.async_block_till_done()
        assert hass.states.get("binary_sensor.hall_motion_motion").state == "off"
        assert send_mock.call_count == 0
        assert status_mock.call_count == 0

        # 3. Timed MyHOMECover (_ran_since_start == False): 80 -> A->B -> 30 -> B->A stays 30 (0 polls)
        cover_ent = hass.data["entity_components"]["cover"].get_entity("cover.timed_shutter")
        assert cover_ent is not None
        cover_ent._position = 80
        cover_ent._attr_current_cover_position = 80
        cover_ent._attr_is_closed = False
        cover_ent._ran_since_start = False
        cover_ent.async_write_ha_state()
        await hass.async_block_till_done()
        assert hass.states.get("cover.timed_shutter").attributes["current_position"] == 80

        send_mock.reset_mock()
        status_mock.reset_mock()
        ent_reg.async_update_entity("cover.timed_shutter", new_entity_id="cover.timed_shutter_tmp")
        await hass.async_block_till_done()
        assert send_mock.call_count == 0
        assert status_mock.call_count == 0

        cover_ent._position = 30
        cover_ent._attr_current_cover_position = 30
        cover_ent.async_write_ha_state()
        await hass.async_block_till_done()

        ent_reg.async_update_entity("cover.timed_shutter_tmp", new_entity_id="cover.timed_shutter")
        await hass.async_block_till_done()
        assert hass.states.get("cover.timed_shutter").attributes["current_position"] == 30
        assert send_mock.call_count == 0
        assert status_mock.call_count == 0

        # 4. Assumed light group, fan climate, sound source, WHO=16 audio zone, and alarm: 0 polls on rename
        clim_ent = runtime.entities["climate"]["2"]
        sound_source = runtime.sound_sources["101"]
        alarm_ent = hass.data["entity_components"]["alarm_control_panel"].get_entity(
            "alarm_control_panel.home_alarm"
        )
        assert alarm_ent is not None

        send_mock.reset_mock()
        status_mock.reset_mock()
        with patch.object(
            runtime.gateway,
            "request_zone_dimension",
            wraps=runtime.gateway.request_zone_dimension,
        ) as req_dim_mock:
            ent_reg.async_update_entity("light.assumed_group", new_entity_id="light.assumed_group_renamed")
            ent_reg.async_update_entity(clim_ent.entity_id, new_entity_id="climate.living_fan_renamed")
            ent_reg.async_update_entity(sound_source.entity_id, new_entity_id="media_player.tuner_renamed")
            ent_reg.async_update_entity(audio_ent.entity_id, new_entity_id="media_player.audio_zone_renamed")
            ent_reg.async_update_entity(alarm_ent.entity_id, new_entity_id="alarm_control_panel.alarm_renamed")
            await hass.async_block_till_done()
            assert req_dim_mock.call_count == 0
        assert runtime.gateway._actuator_zones.get("2") == 1
        assert send_mock.call_count == 0
        assert status_mock.call_count == 0

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_light_group_handles_member_removal_and_prepopulated_create(
    hass: HomeAssistant, tmp_path
) -> None:
    """Deleting a member cleans _member_entity_ids & falls back; late create with existing state syncs."""
    yaml_text = f"""
{MAC}:
  light:
    l1:
      where: "11"
      name: "Spot 11"
    l2:
      where: "12"
      name: "Spot 12"
    l_other:
      where: "15"
      name: "Other 15"
    lg:
      where: "#1"
      name: "Living Group"
      members:
        - "11"
        - "12"
        - "19"
"""
    (tmp_path / "myhome.yaml").write_text(yaml_text, encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F461",
        },
        options={"file_path": str(tmp_path / "myhome.yaml")},
        unique_id=MAC,
    )
    await _setup_entry(hass, entry)

    ent_reg = er.async_get(hass)
    grp_ent = hass.data["entity_components"]["light"].get_entity("light.living_group")
    assert grp_ent is not None
    assert grp_ent._member_entity_ids == ["light.spot_11", "light.spot_12"]

    _deliver(hass, "*1*1*11##")
    _deliver(hass, "*1*0*12##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "on"

    # Removing an unrelated entity does not disturb member tracking
    ent_reg.async_remove("light.other_15")
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.spot_11", "light.spot_12"]
    assert hass.states.get("light.living_group").state == "on"

    # Removing the ON member recalculates the group state from the remaining OFF member
    ent_reg.async_remove("light.spot_11")
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.spot_12"]
    assert hass.states.get("light.living_group").state == "off"

    # Removing the last member clears _member_entity_ids, keeps the group available, and
    # restores assumed-state group bus handling instead of sticking unavailable forever.
    ent_reg.async_remove("light.spot_12")
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == []
    assert hass.states.get("light.living_group").state != STATE_UNAVAILABLE

    # A late-created member whose state ALREADY exists in hass.states when the
    # registry-update callback runs syncs group state immediately without waiting
    # for a subsequent state_changed event.
    created = ent_reg.async_get_or_create(
        "light",
        DOMAIN,
        f"{MAC}-1-19",
        suggested_object_id="late_preexisting_19",
        config_entry=entry,
    )
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.late_preexisting_19"]
    grp_ent._unsub_member_tracker()
    grp_ent._member_entity_ids = []
    grp_ent._attr_is_on = False
    grp_ent.async_write_ha_state()
    hass.states.async_set(created.entity_id, "on")
    hass.bus.async_fire(
        er.EVENT_ENTITY_REGISTRY_UPDATED,
        {"action": "create", "entity_id": created.entity_id},
    )
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.late_preexisting_19"]
    assert hass.states.get("light.living_group").state == "on"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_lock_rename_while_unlocked_rearms_auto_relock_timer(
    hass: HomeAssistant, tmp_path
) -> None:
    """Renaming a MyHOMELock while unlocked re-arms its auto-relock timer so it does not stick open."""
    import asyncio

    yaml_text = f"""
{MAC}:
  lock:
    gate:
      where: "21"
      name: "Front Gate"
      pulse_duration: 0.1
"""
    (tmp_path / "myhome.yaml").write_text(yaml_text, encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F461",
        },
        options={"file_path": str(tmp_path / "myhome.yaml")},
        unique_id=MAC,
    )
    await _setup_entry(hass, entry)

    lock_ent = hass.data["entity_components"]["lock"].get_entity("lock.front_gate")
    assert lock_ent is not None
    assert lock_ent.is_locked is True

    # Simulate bus-observed unlock (arms auto-relock timer)
    _deliver(hass, "*6*10*21##")
    await hass.async_block_till_done()
    assert lock_ent.is_locked is False
    assert lock_ent._relock_unsub is not None

    # Rename while unlocked: auto-relock timer must be re-armed on the renamed entity
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("lock.front_gate", new_entity_id="lock.front_gate_renamed")
    await hass.async_block_till_done()
    assert lock_ent.entity_id == "lock.front_gate_renamed"
    assert lock_ent.is_locked is False
    assert lock_ent._relock_unsub is not None

    # Wait for the re-armed auto-relock timer to fire naturally
    await asyncio.sleep(0.15)
    await hass.async_block_till_done()
    assert hass.states.get("lock.front_gate_renamed").state == "locked"
    assert lock_ent._relock_unsub is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_media_player_rename_preserves_stream_and_group_and_removal_clears_parked(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Renaming a streaming or parked media player re-keys DecoderPool; real removal clears state."""
    (tmp_path / "myhome.yaml").write_text(f"{MAC}:\n", encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F454",
        },
        options={
            "file_path": str(tmp_path / "myhome.yaml"),
            CONF_DECODER_ENTITY.format(1): "media_player.dec1",
            CONF_DECODER_SOURCE.format(1): 1,
            CONF_DECODER_ENTITY.format(2): "media_player.dec2",
            CONF_DECODER_SOURCE.format(2): 2,
        },
        unique_id=MAC,
    )
    await _setup_entry(hass, entry)

    runtime = get_runtime_data(entry)
    assert runtime is not None
    pool = runtime.decoder_pool
    assert pool is not None
    ent_reg = er.async_get(hass)

    async_mock_service(hass, "media_player", "play_media")
    async_mock_service(hass, "media_player", "media_stop")
    async_mock_service(hass, "media_player", "turn_on")
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    # Discover 4 audio zones (environments 1, 2, 3, 4)
    for where in ("11", "22", "33", "44"):
        _deliver(hass, f"*16*0*{where}##")
    await hass.async_block_till_done()

    z1 = runtime.media_players["media_player.audio_zone_11"]
    z2 = runtime.media_players["media_player.audio_zone_22"]
    z3 = runtime.media_players["media_player.audio_zone_33"]
    z4 = runtime.media_players["media_player.audio_zone_44"]

    with patch.object(runtime.gateway, "send", new_callable=AsyncMock):
        # 1. Start streaming on z1 and group z2 + z3 under z1
        await z1.async_play_media("music", "http://stream.example/1")
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
        await hass.async_block_till_done()
        await z1.async_join_players(
            ["media_player.audio_zone_22", "media_player.audio_zone_33"]
        )
        await hass.async_block_till_done()

        assert z1._active_decoder == "media_player.dec1"
        assert pool.owned_decoder("media_player.audio_zone_11") == "media_player.dec1"

        # Rename active leader z1 -> media_player.living_audio
        ent_reg.async_update_entity(
            "media_player.audio_zone_11", new_entity_id="media_player.living_audio"
        )
        await hass.async_block_till_done()

        assert z1.entity_id == "media_player.living_audio"
        assert z1._active_decoder == "media_player.dec1"
        assert pool.owned_decoder("media_player.living_audio") == "media_player.dec1"
        assert pool.owned_decoder("media_player.audio_zone_11") is None
        expected_group = [
            "media_player.living_audio",
            "media_player.audio_zone_22",
            "media_player.audio_zone_33",
        ]
        assert pool.get_group_members("media_player.living_audio") == expected_group
        assert hass.states.get("media_player.living_audio").state == MediaPlayerState.PLAYING
        assert (
            hass.states.get("media_player.audio_zone_22").attributes["group_members"]
            == expected_group
        )
        assert (
            hass.states.get("media_player.audio_zone_33").attributes["group_members"]
            == expected_group
        )

        # Rename member z2 -> media_player.kitchen_audio: leader AND sibling z3 update
        ent_reg.async_update_entity(
            "media_player.audio_zone_22", new_entity_id="media_player.kitchen_audio"
        )
        await hass.async_block_till_done()

        expected_group_2 = [
            "media_player.living_audio",
            "media_player.audio_zone_33",
            "media_player.kitchen_audio",
        ]
        assert pool.get_group_members("media_player.living_audio") == expected_group_2
        assert (
            hass.states.get("media_player.living_audio").attributes["group_members"]
            == expected_group_2
        )
        assert (
            hass.states.get("media_player.audio_zone_33").attributes["group_members"]
            == expected_group_2
        )

        # Another zone claiming a decoder must get dec2 (not steal dec1) and must NOT
        # displace z1 via _reconcile_pool_loss.
        await z4.async_play_media("music", "http://stream.example/2")
        hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)
        await hass.async_block_till_done()
        assert z4._active_decoder == "media_player.dec2"
        assert z1._active_decoder == "media_player.dec1"
        assert z1._pending_off_task is None
        assert pool.owned_decoder("media_player.living_audio") == "media_player.dec1"

        # 2. Park z1's group, then rename the parked leader: group stays parked & intact
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
        await z1._async_park_group()
        await hass.async_block_till_done()
        assert z1._parked is True
        assert z2._parked is True
        assert z3._parked is True

        ent_reg.async_update_entity(
            "media_player.living_audio", new_entity_id="media_player.salon_audio"
        )
        await hass.async_block_till_done()
        assert z1.entity_id == "media_player.salon_audio"
        assert z1._parked is True
        assert z2._parked is True
        assert z3._parked is True
        assert pool.owned_decoder("media_player.salon_audio") == "media_player.dec1"
        assert hass.states.get("media_player.salon_audio").state == MediaPlayerState.IDLE
        assert hass.states.get("media_player.kitchen_audio").state == MediaPlayerState.IDLE

        # 3. Disabling parked member z3 drops z3 while keeping parked leader z1 parked
        ent_reg.async_update_entity(
            "media_player.audio_zone_33", disabled_by=er.RegistryEntryDisabler.USER
        )
        await hass.async_block_till_done()
        assert z3._parked is False
        assert z3._wake_pending is False
        assert z1._parked is True
        assert pool.owned_decoder("media_player.salon_audio") == "media_player.dec1"
        assert pool.get_members("media_player.salon_audio") == [
            "media_player.kitchen_audio"
        ]

        # 4. Disabling parked leader z1 disbands the group and clears _parked on z1 AND z2
        z2._wake_pending = True
        ent_reg.async_update_entity(
            "media_player.salon_audio", disabled_by=er.RegistryEntryDisabler.USER
        )
        await hass.async_block_till_done()
        assert z1._active_decoder is None
        assert z1._parked is False
        assert z1._wake_pending is False
        assert z2._parked is False
        assert z2._wake_pending is False
        assert pool.owned_decoder("media_player.salon_audio") is None
        assert pool.get_group_members("media_player.kitchen_audio") is None
        assert hass.states.get("media_player.kitchen_audio").state == MediaPlayerState.OFF

    # 5. Direct edge coverage: DecoderPool.rename_zone handles all internal sets/maps + no-ops,
    # and removal without a pool or with a missing peer entity stays clean.
    unit_pool = DecoderPool(hass, {"media_player.d1": 1})
    unit_pool._assignments["media_player.d1"] = "media_player.old_lead"
    unit_pool._groups["media_player.old_lead"] = {"media_player.old_mem"}
    unit_pool._environments["media_player.old_lead"] = "1"
    unit_pool._environments["media_player.old_mem"] = "2"
    unit_pool._unconfirmed = {"media_player.old_lead", "media_player.old_mem"}
    unit_pool._displaced_zones = {"media_player.old_lead"}
    unit_pool._former_leaders = {
        "media_player.old_lead": ("media_player.other", 1.0),
        "media_player.ex_mem": ("media_player.old_lead", 2.0),
    }

    assert await unit_pool.rename_zone("", "media_player.x") is False
    assert await unit_pool.rename_zone("media_player.a", "media_player.a") is False
    assert await unit_pool.rename_zone("media_player.unknown", "media_player.y") is False

    assert await unit_pool.rename_zone("media_player.old_lead", "media_player.new_lead") is True
    assert unit_pool.owned_decoder("media_player.new_lead") == "media_player.d1"
    assert unit_pool.get_members("media_player.new_lead") == ["media_player.old_mem"]
    assert unit_pool._environments["media_player.new_lead"] == "1"
    assert "media_player.new_lead" in unit_pool._unconfirmed
    assert "media_player.new_lead" in unit_pool._displaced_zones
    assert unit_pool._former_leaders["media_player.new_lead"] == ("media_player.other", 1.0)
    assert unit_pool._former_leaders["media_player.ex_mem"] == ("media_player.new_lead", 2.0)

    # Removal with missing peer in runtime.media_players + removal/rename when pool is None
    runtime.decoder_pool = None
    z4._active_decoder = "media_player.dec2"
    z4._parked = True
    z4._wake_pending = True
    ent_reg.async_update_entity(
        "media_player.audio_zone_44", new_entity_id="media_player.audio_zone_44_renamed"
    )
    await hass.async_block_till_done()
    assert z4._active_decoder == "media_player.dec2"
    assert z4._parked is True
    ent_reg.async_update_entity(
        "media_player.audio_zone_44_renamed", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert z4._active_decoder is None
    assert z4._parked is False
    assert z4._wake_pending is False

    # Restore pool with a phantom peer (absent from runtime.media_players) and a detached peer
    # (hass=None) to cover every peer cleanup branch on unload.
    runtime.decoder_pool = pool
    detached_peer = SimpleNamespace(
        hass=None, _parked=True, _wake_pending=True, async_write_ha_state=MagicMock()
    )
    runtime.media_players["media_player.detached_zone"] = detached_peer
    await pool.add_group_member("media_player.kitchen_audio", "media_player.ghost_zone")
    await pool.add_group_member("media_player.kitchen_audio", "media_player.detached_zone")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert detached_peer._parked is False
    assert detached_peer._wake_pending is False
    detached_peer.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_memberless_scope_cover_rename_rearms_run_timeout_and_live_refresh(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """A memberless MyHOMEScopeCover renamed while moving re-arms _run_timeout and settles."""
    yaml_text = f"""
{MAC}:
  cover:
    g5:
      where: "#5"
      name: "Group Five"
      travel_time: 10
"""
    (tmp_path / "myhome.yaml").write_text(yaml_text, encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F461",
        },
        options={"file_path": str(tmp_path / "myhome.yaml")},
        unique_id=MAC,
    )
    await _setup_entry(hass, entry)

    ent_reg = er.async_get(hass)
    scope_ent = hass.data["entity_components"]["cover"].get_entity("cover.group_five")
    assert scope_ent is not None

    # 1. Start opening via bus frame, then rename while opening
    _deliver(hass, "*2*1*#5##")
    await hass.async_block_till_done()
    assert hass.states.get("cover.group_five").state == "opening"
    assert scope_ent._run_timeout is not None

    ent_reg.async_update_entity("cover.group_five", new_entity_id="cover.group_five_open")
    await hass.async_block_till_done()
    assert scope_ent.entity_id == "cover.group_five_open"
    assert scope_ent.is_opening is True
    assert scope_ent._run_timeout is not None

    # Advancing past travel_time settles the renamed scope cover to open (not stuck opening)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert hass.states.get("cover.group_five_open").state == "open"
    assert scope_ent._run_timeout is None
    assert scope_ent.current_cover_position == 100

    # 2. Now position is known (100); start closing, rename while closing -> both _run_timeout
    #    and _live_refresh_unsub re-arm, and closing settles cleanly to closed.
    _deliver(hass, "*2*2*#5##")
    await hass.async_block_till_done()
    assert hass.states.get("cover.group_five_open").state == "closing"
    assert scope_ent._run_timeout is not None
    assert scope_ent._live_refresh_unsub is not None

    ent_reg.async_update_entity("cover.group_five_open", new_entity_id="cover.group_five_close")
    await hass.async_block_till_done()
    assert scope_ent.entity_id == "cover.group_five_close"
    assert scope_ent.is_closing is True
    assert scope_ent._run_timeout is not None
    assert scope_ent._live_refresh_unsub is not None

    # Re-invoking _follow_members while already running keeps the live refresh ticker intact
    scope_ent._follow_members()
    assert scope_ent._live_refresh_unsub is not None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert hass.states.get("cover.group_five_close").state == "closed"
    assert scope_ent._run_timeout is None

    # 3. Standalone MyHOMEScopeCover without a CoverFamily still re-arms on async_added_to_hass
    orig_family = scope_ent._family
    try:
        scope_ent._family = None
        _deliver(hass, "*2*1*#5##")
        await hass.async_block_till_done()
        scope_ent._cancel_run_timeout()
        scope_ent._stop_live_refresh()
        await scope_ent.async_added_to_hass()
        assert scope_ent._run_timeout is not None
    finally:
        scope_ent._family = orig_family

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_impulse_cover_rename_rearms_travel_timer_and_settles_access_policy(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Impulse cover re-arms travel timer on rename and AccessController settles instead of wedging."""
    owner = await hass.auth.async_create_user("Owner")
    hass.states.async_set("person.owner", STATE_HOME, {"user_id": owner.id})
    hass.states.async_set("binary_sensor.garage_contact", STATE_OFF)
    hass.states.async_set("binary_sensor.plain_contact", STATE_OFF)
    notify_calls = async_mock_service(hass, "notify", "mobile_app_owner")

    today = dt_util.now().date().isoformat()
    yaml_text = f"""
{MAC}:
  cover:
    gate_sensorless:
      who: 1
      where: "61"
      name: "Plain Gate"
      travel_time: 10
      min_cycle_time: 1.0
    gate_sensored:
      who: 1
      where: "63"
      name: "Sensored Gate"
      state_sensor: "binary_sensor.plain_contact"
      travel_time: 10
      min_cycle_time: 1.0
    garage_access:
      who: 1
      where: "62"
      name: "Supervised Garage"
      state_sensor: "binary_sensor.garage_contact"
      travel_time: 10
      min_cycle_time: 1.0
      access:
        allowed_users:
          - "{owner.id}"
        approvers:
          "{owner.id}": "notify.mobile_app_owner"
        remote_close: "at_home"
        safety_devices_verified: "{today}"
        prewarn_seconds: 3
        watchdog_margin: 5
        approval_timeout: 60
"""
    (tmp_path / "myhome.yaml").write_text(yaml_text, encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F461",
        },
        options={"file_path": str(tmp_path / "myhome.yaml")},
        unique_id=MAC,
    )
    await _setup_entry(hass, entry)

    runtime = get_runtime_data(entry)
    assert runtime is not None
    ent_reg = er.async_get(hass)

    plain = hass.data["entity_components"]["cover"].get_entity("cover.plain_gate")
    sensored = hass.data["entity_components"]["cover"].get_entity("cover.sensored_gate")
    garage = hass.data["entity_components"]["cover"].get_entity("cover.supervised_garage")
    assert plain is not None
    assert sensored is not None
    assert garage is not None
    assert garage._access is not None

    with patch.object(runtime.gateway, "send", new_callable=AsyncMock):
        # 1. Sensorless impulse cover closing -> rename -> timer re-armed -> settles closed
        await plain.async_close_cover()
        await hass.async_block_till_done()
        assert hass.states.get("cover.plain_gate").state == "closing"
        assert plain._travel_timer_cancel is not None

        ent_reg.async_update_entity("cover.plain_gate", new_entity_id="cover.plain_gate_closing")
        await hass.async_block_till_done()
        assert plain.entity_id == "cover.plain_gate_closing"
        assert hass.states.get("cover.plain_gate_closing").state == "closing"
        assert plain._travel_timer_cancel is not None

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
        await hass.async_block_till_done()
        assert hass.states.get("cover.plain_gate_closing").state == "closed"
        assert plain._travel_timer_cancel is None

        # Sensorless impulse cover opening (with deadline=None fallback branch too) -> settles open
        plain._last_pulse_time = -1e9
        await plain.async_open_cover()
        await hass.async_block_till_done()
        assert hass.states.get("cover.plain_gate_closing").state == "opening"
        plain._travel_deadline = None

        ent_reg.async_update_entity(
            "cover.plain_gate_closing", new_entity_id="cover.plain_gate_opening"
        )
        await hass.async_block_till_done()
        assert plain._travel_timer_cancel is not None

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
        await hass.async_block_till_done()
        assert hass.states.get("cover.plain_gate_opening").state == "open"
        assert plain._travel_timer_cancel is None

        # 2. Sensor-backed impulse cover opening (contact already ON) -> rename -> settles open
        await sensored.async_open_cover()
        hass.states.async_set("binary_sensor.plain_contact", STATE_ON)
        await hass.async_block_till_done()
        assert hass.states.get("cover.sensored_gate").state == "opening"

        ent_reg.async_update_entity(
            "cover.sensored_gate", new_entity_id="cover.sensored_gate_renamed"
        )
        await hass.async_block_till_done()
        assert hass.states.get("cover.sensored_gate_renamed").state == "opening"
        assert sensored._travel_timer_cancel is not None

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
        await hass.async_block_till_done()
        assert hass.states.get("cover.sensored_gate_renamed").state == "open"
        assert sensored._travel_timer_cancel is None

        # 3. Supervised impulse cover renamed during Phase.PENDING settles to IDLE (not wedged)
        garage._context = Context(user_id=owner.id)
        await garage.async_open_cover()
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.PENDING
        assert len(notify_calls) == 1

        ent_reg.async_update_entity(
            "cover.supervised_garage", new_entity_id="cover.garage_after_pending"
        )
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.IDLE
        assert garage._access._pending is None
        assert hass.states.get("cover.garage_after_pending").attributes["access_phase"] == "idle"

        # A fresh request succeeds (proving phase is not wedged) -> approve -> enters MONITORING
        garage._context = Context(user_id=owner.id)
        await garage.async_open_cover()
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.PENDING
        approve_action = notify_calls[-1].data["data"]["actions"][0]["action"]
        hass.bus.async_fire(
            EVENT_NOTIFICATION_ACTION,
            {"action": approve_action},
            context=Context(user_id=owner.id),
        )
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.MONITORING
        assert garage._access._unsub_watchdog is not None

        # 4. Supervised impulse cover renamed during Phase.MONITORING settles to IDLE
        ent_reg.async_update_entity(
            "cover.garage_after_pending", new_entity_id="cover.garage_after_monitoring"
        )
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.IDLE
        assert garage._access._unsub_watchdog is None
        assert garage._access._expected_sensor_state is None
        assert (
            hass.states.get("cover.garage_after_monitoring").attributes["access_phase"] == "idle"
        )

        # Fresh request succeeds again after MONITORING rename
        garage._last_pulse_time = -1e9
        garage._context = Context(user_id=owner.id)
        await garage.async_open_cover()
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.PENDING
        await garage.async_cancel_request()
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.IDLE

        # 5. Latched FAULT survives rename (preserved by _settle)
        garage._access.restore_fault("did not close: possible obstacle or reversal")
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.FAULT

        ent_reg.async_update_entity(
            "cover.garage_after_monitoring", new_entity_id="cover.garage_after_fault"
        )
        await hass.async_block_till_done()
        assert garage._access.phase is Phase.FAULT
        assert garage._access.fault_reason == "did not close: possible obstacle or reversal"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_light_group_handles_disabled_and_reenabled_members(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Disabling members updates group tracking without sticking unavailable; re-enabling resumes."""
    yaml_text = f"""
{MAC}:
  light:
    l1:
      where: "11"
      name: "Spot 11"
    l2:
      where: "12"
      name: "Spot 12"
    lg:
      where: "#1"
      name: "Living Group"
      members:
        - "11"
        - "12"
"""
    (tmp_path / "myhome.yaml").write_text(yaml_text, encoding="utf-8")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_PORT: 20000,
            CONF_PASSWORD: "p",
            CONF_MAC: MAC,
            "name": "F461",
        },
        options={"file_path": str(tmp_path / "myhome.yaml")},
        unique_id=MAC,
    )
    await _setup_entry(hass, entry)

    ent_reg = er.async_get(hass)
    grp_ent = hass.data["entity_components"]["light"].get_entity("light.living_group")
    assert grp_ent is not None
    assert grp_ent._member_entity_ids == ["light.spot_11", "light.spot_12"]

    _deliver(hass, "*1*1*11##")
    _deliver(hass, "*1*0*12##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "on"

    # Disabling the ON member recalculates immediately from the remaining OFF member
    ent_reg.async_update_entity("light.spot_11", disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.spot_12"]
    assert hass.states.get("light.living_group").state == "off"

    # Disabling the last remaining member clears _member_entity_ids and stays available
    ent_reg.async_update_entity("light.spot_12", disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == []
    assert hass.states.get("light.living_group").state != STATE_UNAVAILABLE

    # Assumed-state group bus frames work while all declared members are disabled
    grp_ent.handle_event(OWNEvent.parse("*1*1*#1##"))
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "on"

    # Re-enabling a member resumes tracking without falsely flipping unavailable before state arrives
    ent_reg.async_update_entity("light.spot_12", disabled_by=None)
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.spot_12"]
    assert hass.states.get("light.living_group").state != STATE_UNAVAILABLE
    hass.states.async_set("light.spot_12", STATE_OFF)
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "off"

    # HA 2026.12+ sync_restored_state writes a restored unavailable placeholder before listeners run;
    # re-enabling a member must ignore that placeholder and wait for the live state instead.
    ent_reg.async_update_entity("light.spot_12", disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    grp_ent.handle_event(OWNEvent.parse("*1*1*#1##"))
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "on"

    hass.states.async_set("light.spot_11", STATE_UNAVAILABLE, {"restored": True})
    ent_reg.async_update_entity("light.spot_11", disabled_by=None)
    await hass.async_block_till_done()
    assert grp_ent._member_entity_ids == ["light.spot_11"]
    assert hass.states.get("light.living_group").state == "on"
    # Even when sync_restored_state's state_changed event arrives on the next loop tick
    # (after _handle_registry_updated has subscribed), the restored placeholder must be ignored.
    hass.states.async_set("light.spot_11", STATE_UNAVAILABLE, {"restored": True, "seq": 2})
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "on"
    hass.states.async_set("light.spot_11", STATE_OFF)
    await hass.async_block_till_done()
    assert hass.states.get("light.living_group").state == "off"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
