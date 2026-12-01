"""End-to-end tests proving entity_id renames preserve live bus routing and bindings.

Home Assistant renames an entity's ``entity_id`` in ``Entity._async_process_registry_update_or_remove``
by calling ``await self.async_remove(force_remove=True)`` (which invokes every ``async_on_remove``
callback) and then re-adding the **same** entity instance via ``self.platform.async_add_entities([self])``.
These tests exercise real ``er.async_get(hass).async_update_entity(..., new_entity_id=...)``
across every platform binding that previously detached permanently until a config-entry reload.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_PASSWORD, CONF_PORT, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.actuator_lock import actuator_locks_of
from custom_components.myhome.const import (
    CONF_SOURCE_TUNER,
    DOMAIN,
)
from custom_components.myhome.data import get_runtime_data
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


def _entry(tmp_path, *, extra_options: dict | None = None) -> MockConfigEntry:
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
            "name": "F461",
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

    # Confirm initial bus delivery before rename
    _deliver(hass, "*1*1*11##")
    _deliver(hass, "*2*2*06##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot").state == "on"
    assert hass.states.get("cover.bedroom_shutter").state == "closing"
    assert hass.states.get("cover.all_shutters").state == "closing"

    # Rename light, point cover (twice in a row!), and scope cover via real HA Entity Registry updates
    ent_reg.async_update_entity("light.living_spot", new_entity_id="light.living_spot_renamed")
    ent_reg.async_update_entity("cover.bedroom_shutter", new_entity_id="cover.shutter_mid")
    await hass.async_block_till_done()
    ent_reg.async_update_entity("cover.shutter_mid", new_entity_id="cover.shutter_final")
    ent_reg.async_update_entity("cover.all_shutters", new_entity_id="cover.house_shutters")
    await hass.async_block_till_done()

    assert hass.states.get("light.living_spot") is None
    assert hass.states.get("cover.bedroom_shutter") is None
    assert hass.states.get("cover.shutter_mid") is None
    assert hass.states.get("cover.all_shutters") is None

    # 1. Router subscriptions re-attached with single delivery (zero duplicate callbacks)
    cover_ent = runtime.entities["cover"]["06"]
    assert cover_ent.entity_id == "cover.shutter_final"
    assert runtime.router.subscribers("2", "06") == 1
    assert runtime.router.subscribers("1", "11") == 1

    _deliver(hass, "*1*0*11##")
    _deliver(hass, "*2*0*06##")
    await hass.async_block_till_done()
    assert hass.states.get("light.living_spot_renamed").state == "off"
    assert hass.states.get("cover.shutter_final").state == "unknown"
    assert hass.states.get("cover.house_shutters").state == "unknown"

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

    # Final removal detaches cleanly; invoking the detach hook twice is idempotent
    detach_hook = ent._on_remove[-1]
    ent._call_on_remove_callbacks()
    assert runtime.router.subscribers("1", "15") == 0
    detach_hook()
    assert runtime.router.subscribers("1", "15") == 0
