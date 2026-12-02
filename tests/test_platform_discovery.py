"""The shared platform skeleton (custom_components/myhome/discovery.py).

Frames follow the OpenWebNet WHERE conventions: point-to-point ``APL``
(``12``), area ``A`` (``1``), group ``#G`` (``#5``), general ``0`` and the
F422 bus-routing form ``APL#4#<bus>`` (``0311#4#01``).
"""
from unittest.mock import MagicMock, patch

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.cover import CoverEntity
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from OWNd.message import OWNAutomationEvent, OWNEvent, OWNLightingEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import CONF_IGNORED_ADDRESSES, DOMAIN
from custom_components.myhome.discovery import (
    Address,
    DeviceContext,
    KnownDevices,
    PlatformDiscovery,
    config_for,
    parse_unique_id,
)
from tests.conftest import attach_runtime

MAC = "00:03:50:00:00:01"


def test_address_forms_follow_openwebnet_where_conventions():
    plain = Address.from_device_id("12")
    assert (plain.where, plain.interface, plain.key, plain.suffix) == ("12", None, "12", "12")
    routed = Address.from_device_id("0311#4#01")
    assert (routed.where, routed.interface, routed.key, routed.suffix) == ("0311", "01", "0311#4#01", "0311I01")
    legacy = Address.from_device_id("1-12")  # who-prefixed ids written by old versions
    assert (legacy.clean_where, legacy.clean_key) == ("12", "12")
    zone = Address.from_device_id("3#16", key_suffix="#16")
    assert (zone.where, zone.key) == ("3", "3#16")
    assert Address.from_device_id("2#4#4#01") == Address("2#4", "01")
    assert Address.from_device_id("#4#01") == Address("#4#01", None)
    assert Address.from_device_id("2#4#100") == Address("2#4#100", None)
    assert Address.from_config("kitchen", {"where": "12", "bus_interface": "02"}).key == "12#4#02"
    assert Address.from_config("upstairs", {"zone": "2#4#1"}) == Address("2", "01")
    assert Address.from_config("malformed", {"zone": "2#4#100"}) == Address("2#4#100", None)
    assert Address.from_config("12", {}).where == "12"  # the yaml key is the WHERE when omitted
    assert Address.from_message(MagicMock(where="", interface=None)) is None
    assert Address.from_message(OWNEvent.parse("*1*1*0311#4#01##")) == Address("0311", "01")


def test_unique_id_parsing_handles_old_and_new_forms():
    assert parse_unique_id(f"{MAC}-1-12#4#01", MAC) == ("1", "12#4#01")
    assert parse_unique_id(f"{MAC}-12", MAC) == (None, "12")  # ids from before the WHO part
    assert parse_unique_id("AA:BB-2-31", MAC, entry_mac="AA:BB") == ("2", "31")


def test_config_lookup_and_known_devices():
    configured = {"12": {"name": "By where"}, "12#4#01": {"name": "By key"}, "extra": {"name": "Extra"}}
    assert config_for(configured, Address("12", "01"))["name"] == "By key"
    assert config_for(configured, Address("1-12"))["name"] == "By where"  # falls back to the clean WHERE
    assert config_for(configured, Address("99"), "extra")["name"] == "Extra"
    assert config_for(configured, Address("99")) == {}

    multibus_configured = {
        "13": {"name": "Bus 0 Light"},
        "13#4#03": {"name": "Bus 3 Light"},
    }
    assert config_for(multibus_configured, Address("13"))["name"] == "Bus 0 Light"
    assert config_for(multibus_configured, Address("13", "03"))["name"] == "Bus 3 Light"
    assert config_for(multibus_configured, Address("13", "3"))["name"] == "Bus 3 Light"
    assert config_for(multibus_configured, Address("1-13", "3"))["name"] == "Bus 3 Light"
    assert config_for(multibus_configured, Address("13", "04")) == {}  # must not fall back to Bus 0
    known = KnownDevices()
    known.add("12", None, "13")
    assert "12" in known and "13" in known and None not in known and len(known) == 2
    known.discard("12")
    assert sorted(known) == ["13"]


def _entry(hass, platforms, options=None):
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC}, options=options or {}, unique_id=MAC)
    entry.add_to_hass(hass)
    gateway = MagicMock()
    gateway.mac = MAC
    runtime = attach_runtime(hass, entry, MAC, gateway)
    runtime.platforms.update(platforms)
    return entry


def _entity(name):
    entity = MagicMock()
    entity._device_name = name
    return entity


async def test_skeleton_configures_discovers_and_routes(hass):
    entry = _entry(hass, {"light": {"kitchen": {"where": "12", "name": "Kitchen"}, "bad": "not a dict"}})
    added, built, routed, announced = [], [], [], []

    def build(ctx: DeviceContext):
        built.append(ctx)
        if ctx.address.where == "99":
            return None  # a platform may decline an address
        return _entity(ctx.cfg.get("name", f"Light {ctx.suffix}"))

    @callback
    def on_announced(device):
        announced.append(device)

    async_dispatcher_connect(hass, f"myhome_new_device_{MAC}", on_announced)
    entry.runtime_data.router.subscribe("1", ["12"], routed.append)

    discovery = PlatformDiscovery(
        hass, entry, added.extend, platform="light", who="1", event_type=OWNLightingEvent, build=build, announce=True,
    )
    entities = discovery.start()
    # the yaml device is created (the non-dict entry skipped) and announced to the button platform
    assert len(entities) == 1 and built[0].source == "yaml" and built[0].cfg["name"] == "Kitchen"
    assert announced[-1]["device_id"] == "12" and announced[-1]["name"] == "Kitchen"
    assert "12" in discovery.known and "kitchen" in discovery.known

    # a frame for a known address is routed, not re-created
    discovery.handle_message(OWNEvent.parse("*1*1*12##"))
    assert len(routed) == 1 and len(built) == 1

    # an unknown address is discovered from its first frame, then routed
    discovery.handle_message(OWNEvent.parse("*1*1*13##"))
    assert built[-1].source == "bus" and built[-1].key == "13" and "13" in discovery.known
    assert added[-1]._device_name == "Light 13"
    added[-1].handle_event.assert_called_once()  # subscribed before the frame is published: it is the first state
    added[-1].async_on_remove.assert_called_once()  # ... and unsubscribed with the entity

    # a declined address is not remembered, so it can be offered again later
    discovery.handle_message(OWNEvent.parse("*1*1*99##"))
    assert "99" not in discovery.known

    # translation, general, group and area frames never create entities
    for frame in ("*1*1000#1*14##", "*1*1*0##", "*1*1*#5##", "*1*1*1##"):
        discovery.handle_message(OWNEvent.parse(frame))
    assert not {"14", "0", "#5", "1"} & set(discovery.known)
    # an event of the platform class that carries another WHO is not this subsystem's
    discovery.handle_message(MagicMock(spec=OWNLightingEvent, who=2, where="15", is_translation=False))
    assert "15" not in discovery.known
    # frames of another subsystem are ignored
    discovery.handle_message(OWNEvent.parse("*2*1*21##"))
    assert "21" not in discovery.known
    assert discovery.mac == MAC


async def test_skeleton_hooks(hass):
    entry = _entry(hass, {"cover": {"c1": {"where": "31"}, "c2": {"where": "32"}, "c3": {"where": "33"}}})
    registry_entry = MagicMock(domain="cover", unique_id=f"{MAC}-2-40", entity_id="cover.old")
    ghost_entry = MagicMock(domain="cover", unique_id=f"{MAC}-2-41", entity_id="cover.ghost", device_id=None)
    foreign_entry = MagicMock(domain="cover", unique_id=f"{MAC}-2-32", entity_id="cover.foreign")
    declined_entry = MagicMock(domain="cover", unique_id=f"{MAC}-2-42", entity_id="cover.declined")
    other_domain = MagicMock(domain="light", unique_id=f"{MAC}-1-12", entity_id="light.x")
    registry = MagicMock()
    registry.async_get_entity_id.return_value = None
    generals, pre = [], []

    def build(ctx: DeviceContext):
        if ctx.address.where in ("42", "33"):
            return None
        return _entity(f"Cover {ctx.suffix}")

    def pre_message(message, address, known):
        pre.append(address.where)
        return address.where == "50"

    with patch("custom_components.myhome.discovery.er.async_get", return_value=registry), patch(
        "custom_components.myhome.discovery.er.async_entries_for_config_entry",
        return_value=[registry_entry, ghost_entry, foreign_entry, declined_entry, other_domain],
    ):
        discovery = PlatformDiscovery(
            hass, entry, lambda ents: None, platform="cover", who="2", event_type=OWNAutomationEvent, build=build,
            reject_registry_entry=lambda e, ctx: e.entity_id == "cover.ghost",
            accept=lambda ctx: ctx.address.where != "32",
            pre_message=pre_message,
            on_general=generals.append,
            yaml_device_id=lambda address: address.clean_key,
        )
        entities = discovery.start(listen=False)
    registry.async_remove.assert_called_once_with("cover.ghost")  # a ghost is removed, not restored
    assert "40" in discovery.known and "41" not in discovery.known
    assert "42" not in discovery.known  # build() declined the registry entry
    assert "31" in discovery.known and "32" not in discovery.known  # accept() vetoed 32 twice
    assert "33" not in discovery.known  # build() declined the yaml device
    assert [e._device_name for e in entities] == ["Cover 40", "Cover 31"]

    discovery.handle_message(OWNEvent.parse("*2*1*0##"))
    assert len(generals) == 1  # general frames go to on_general
    discovery.handle_message(OWNEvent.parse("*2*1*50##"))
    assert pre == ["50"] and "50" not in discovery.known  # pre_message handled the frame
    discovery.handle_message(OWNEvent.parse("*2*1*32##"))
    assert "32" not in discovery.known  # accept() also vetoes bus discovery
    discovery.handle_message(OWNEvent.parse("*2*1*51##"))
    assert "51" in discovery.known


async def test_general_where_can_be_a_device_and_registry_absence_is_tolerated(hass):
    entry = _entry(hass, {"alarm_control_panel": {}})
    built = []
    with patch("custom_components.myhome.discovery.er.async_get", side_effect=RuntimeError("no registry")):
        discovery = PlatformDiscovery(
            hass, entry, lambda ents: None, platform="alarm_control_panel", who="5", event_type=None,
            build=lambda ctx: built.append(ctx) or _entity("Central"), general_is_device=True,
        )
        assert discovery.registry_entries() == (None, [])
        assert discovery.start(listen=False) == []
    discovery.handle_message(MagicMock(where="0", interface=None, who="5", is_translation=False))
    assert built and built[0].address.where == "0" and "0" in discovery.known


async def test_key_suffix_and_custom_address(hass):
    entry = _entry(hass, {"media_player": {"3": {}}})
    discovery = PlatformDiscovery(
        hass, entry, lambda ents: None, platform="media_player", who="16", event_type=None,
        build=lambda ctx: _entity(f"Zone {ctx.suffix}"), key_suffix="#16",
        address=lambda msg: Address(str(msg.zone), key_suffix="#16") if msg.zone else None,
    )
    discovery.start(listen=False)
    assert "3#16" in discovery.known
    discovery.handle_message(MagicMock(zone=None, where="4"))
    assert "4#16" not in discovery.known  # the address hook ignored the frame
    discovery.handle_message(MagicMock(zone=4, where="4"))
    assert "4#16" in discovery.known


async def test_build_may_return_several_entities_or_none(hass):
    """A meter is one address with one entity per measurement; an empty list creates nothing."""
    entry = _entry(hass, {"sensor": {"m1": {"where": "51"}, "m2": {"where": "52"}}})
    fed = []

    def build(ctx: DeviceContext):
        if ctx.address.where == "52":
            return []
        a, b = _entity("Power"), _entity("Energy")
        a.handle_event.side_effect = lambda m: fed.append(("a", m.where))
        b.handle_event.side_effect = lambda m: fed.append(("b", m.where))
        return [a, b]

    discovery = PlatformDiscovery(
        hass, entry, lambda ents: None, platform="sensor", who="18", event_type=None, build=build,
        route_keys=lambda msg, address: [str(msg.where)],
    )
    entities = discovery.start(listen=False)
    assert len(entities) == 2 and "51" in discovery.known and "52" not in discovery.known
    assert entry.runtime_data.router.subscribers("18", "51") == 2
    discovery.handle_message(MagicMock(where="51", interface=None, is_translation=False))
    assert fed == [("a", "51"), ("b", "51")]  # both entities of the address, once each
    discovery.handle_message(MagicMock(where="53", interface=None, is_translation=False))  # discovered: fed once
    assert fed[2:] == [("a", "53"), ("b", "53")]


def test_message_has_state_cover():
    """Test message_has_state for covers (#578)."""
    from custom_components.myhome.discovery import message_has_state

    cover = MagicMock(spec=CoverEntity)

    # Moving message without position
    msg_moving = MagicMock(current_position=None, dimension=None)
    assert message_has_state(cover, msg_moving) is False

    # Status message with position
    msg_status = MagicMock(current_position=50, dimension=10)
    assert message_has_state(cover, msg_status) is True

    # Dimension 10 reply
    msg_dim10 = MagicMock(current_position=None, dimension=10)
    assert message_has_state(cover, msg_dim10) is True


def test_message_has_state_light_and_switch():
    """Test message_has_state for lights (on/off vs dimmer) and switches (#578)."""
    from custom_components.myhome.discovery import message_has_state

    # Simple on/off light
    light = MagicMock(spec=LightEntity)
    light.supported_color_modes = {ColorMode.ONOFF}
    msg_on = MagicMock(is_on=True, brightness=None, dimension=None)
    assert message_has_state(light, msg_on) is True

    # Dimmable light
    dimmer = MagicMock(spec=LightEntity)
    dimmer.supported_color_modes = {ColorMode.BRIGHTNESS}
    assert message_has_state(dimmer, msg_on) is False

    msg_dimmer = MagicMock(is_on=True, brightness=128, dimension=None)
    assert message_has_state(dimmer, msg_dimmer) is True

    # Dimmable light with dimension reply (no explicit brightness)
    msg_dimmer_dim = MagicMock(is_on=True, brightness=None, dimension=1)
    assert message_has_state(dimmer, msg_dimmer_dim) is True

    # None message
    assert message_has_state(light, None) is False


def test_message_has_state_climate_needs_poll():
    """A heating zone seen through a temperature-only frame still polls mode and setpoint (#578)."""
    from custom_components.myhome.discovery import message_has_state

    zone = MagicMock(spec=ClimateEntity)
    msg_temp = MagicMock(is_on=None, dimension=0)
    assert message_has_state(zone, msg_temp) is False


async def test_bus_discovery_poll_on_add_scoping(hass):
    """Test _poll_on_add is suppressed only when bus message carries state (#578)."""
    entry = _entry(hass, {"light": {}})
    added = []

    def build_light(ctx):
        ent = MagicMock(spec=["_poll_on_add", "async_on_remove", "handle_event", "_device_name"])
        ent._poll_on_add = True
        return ent

    discovery = PlatformDiscovery(
        hass, entry, lambda ents: added.extend(ents), platform="light", who="1", event_type=None,
        build=build_light,
    )
    discovery.start(listen=False)

    # Bus message with state: _poll_on_add suppressed
    msg_with_state = MagicMock(spec=["where", "interface", "is_translation", "is_on", "dimension", "current_position", "brightness"])
    msg_with_state.where = "21"
    msg_with_state.interface = None
    msg_with_state.is_translation = False
    msg_with_state.is_on = True
    msg_with_state.dimension = None
    msg_with_state.current_position = None
    msg_with_state.brightness = None
    discovery.handle_message(msg_with_state)
    assert len(added) == 1
    assert added[0]._poll_on_add is False

    # Bus message without state: _poll_on_add retained
    msg_no_state = MagicMock(spec=["where", "interface", "is_translation", "is_on", "dimension", "current_position", "brightness"])
    msg_no_state.where = "22"
    msg_no_state.interface = None
    msg_no_state.is_translation = False
    msg_no_state.is_on = None
    msg_no_state.dimension = None
    msg_no_state.current_position = None
    msg_no_state.brightness = None
    discovery.handle_message(msg_no_state)
    assert len(added) == 2
    assert added[1]._poll_on_add is True


async def test_discovery_with_ignored_addresses(hass):
    """Ignored addresses are skipped in YAML, pruned from registry, and ignored on bus."""
    entry = _entry(
        hass,
        {"light": {"kitchen": {"where": "12", "name": "Kitchen"}, "silenced": {"where": "74", "name": "Faulty"}}},
        options={CONF_IGNORED_ADDRESSES: ["1/74"]},
    )

    kitchen_entry = MagicMock(domain="light", unique_id=f"{MAC}-1-12", entity_id="light.kitchen", device_id=None)
    ignored_entry = MagicMock(domain="light", unique_id=f"{MAC}-1-74", entity_id="light.silenced", device_id=None)
    registry = MagicMock()
    registry.async_get_entity_id.return_value = None

    added, built = [], []

    def build(ctx: DeviceContext):
        built.append(ctx)
        return _entity(ctx.cfg.get("name", f"Light {ctx.suffix}"))

    with patch("custom_components.myhome.discovery.er.async_get", return_value=registry), patch(
        "custom_components.myhome.discovery.er.async_entries_for_config_entry",
        return_value=[kitchen_entry, ignored_entry],
    ):
        discovery = PlatformDiscovery(
            hass,
            entry,
            added.extend,
            platform="light",
            who="1",
            event_type=OWNLightingEvent,
            build=build,
        )
        entities = discovery.start(listen=False)

    # 1. Silenced entity is pruned from entity registry
    registry.async_remove.assert_called_once_with("light.silenced")

    # 2. Ignored address 74 was not built or added, but 12 was
    assert "74" not in discovery.known
    assert "12" in discovery.known
    assert [e._device_name for e in entities] == ["Light 12"]

    # 3. Incoming message for ignored address is discarded immediately
    routed = []
    entry.runtime_data.router.subscribe("1", ["74"], routed.append)
    discovery.handle_message(OWNEvent.parse("*1*1*74##"))
    assert "74" not in discovery.known
    assert len(routed) == 0

    # 4. Non-numeric who returns False safely
    discovery.who = "not_int"
    assert discovery._is_ignored(Address("74")) is False


def test_prune_companions_binary_sensor_scope_and_shared_device_isolation(
    hass: HomeAssistant,
) -> None:
    """Companion and empty-device pruning must stay scoped to MyHOME's config entry."""
    from types import SimpleNamespace

    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome.discovery import (
        prune_climate_companions_for_removed,
        prune_companions_for_removed_entry,
    )

    myhome_entry = MockConfigEntry(domain=DOMAIN, data={"mac": MAC})
    other_myhome_entry = MockConfigEntry(domain=DOMAIN, data={"mac": "00:03:50:11:22:33"})
    foreign_entry = MockConfigEntry(domain="other_integration", data={})
    myhome_entry.add_to_hass(hass)
    other_myhome_entry.add_to_hass(hass)
    foreign_entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    # 1. Shared device with a foreign binary_sensor, a foreign "-invert" switch,
    #    and MyHOME's own "-invert" switch: deleting MyHOME's binary_sensor must
    #    prune ONLY MyHOME's "-invert" switch and keep foreign entities & shared device.
    shared_dev = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-25-31")},
        name="Contact 31",
    )
    dev_reg.async_get_or_create(
        config_entry_id=foreign_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-25-31")},
    )
    foreign_bs = ent_reg.async_get_or_create(
        "binary_sensor",
        "other_integration",
        "foreign-bs-1",
        config_entry=foreign_entry,
        device_id=shared_dev.id,
    )
    foreign_inv = ent_reg.async_get_or_create(
        "switch",
        "other_integration",
        "foreign-1-invert",
        config_entry=foreign_entry,
        device_id=shared_dev.id,
    )
    other_entry_inv = ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        "other-entry-25-31-invert",
        config_entry=other_myhome_entry,
        device_id=shared_dev.id,
    )
    own_inv = ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        f"{MAC}-25-31-invert",
        config_entry=myhome_entry,
        device_id=shared_dev.id,
    )
    removed_bs = SimpleNamespace(
        domain="binary_sensor",
        entity_id="binary_sensor.myhome_contact_31",
        unique_id=f"{MAC}-25-31",
        device_id=shared_dev.id,
        original_device_class=None,
    )

    prune_companions_for_removed_entry(hass, ent_reg, removed_bs, myhome_entry.entry_id)

    assert ent_reg.async_get(own_inv.entity_id) is None
    assert ent_reg.async_get(foreign_bs.entity_id) is not None
    assert ent_reg.async_get(foreign_inv.entity_id) is not None
    assert ent_reg.async_get(other_entry_inv.entity_id) is not None
    assert dev_reg.async_get(shared_dev.id) is not None

    # 2. Empty device owned by foreign_entry (HA 2026.10+ single config_entry_id): untouched.
    foreign_only_dev = dev_reg.async_get_or_create(
        config_entry_id=foreign_entry.entry_id,
        identifiers={("other_integration", "foreign-climate-1")},
        name="Foreign Only Device",
    )
    prune_climate_companions_for_removed(
        hass,
        ent_reg,
        f"{MAC}-4-1",
        foreign_only_dev.id,
        myhome_entry.entry_id,
    )
    surviving_foreign = dev_reg.async_get(foreign_only_dev.id)
    assert surviving_foreign is not None
    assert surviving_foreign.config_entry_id == foreign_entry.entry_id

    # 3. Pre-migration composite device (is_composite_device=True): never deleted.
    composite_dev = SimpleNamespace(
        id="composite-dev-1",
        is_composite_device=True,
        config_entry_id=myhome_entry.entry_id,
    )
    mock_dev_reg = MagicMock()
    mock_dev_reg.async_get.return_value = composite_dev
    with patch("custom_components.myhome.discovery.dr.async_get", return_value=mock_dev_reg):
        prune_companions_for_removed_entry(
            hass,
            ent_reg,
            SimpleNamespace(
                domain="light",
                entity_id="light.composite_55",
                unique_id=f"{MAC}-1-55",
                device_id="composite-dev-1",
                original_device_class=None,
            ),
            myhome_entry.entry_id,
        )
    mock_dev_reg.async_remove_device.assert_not_called()

    # 4. Pre-HA 2026.10 device (no config_entry_id, multi-entry config_entries): never deleted.
    legacy_shared_dev = SimpleNamespace(
        id="legacy-shared-dev-1",
        config_entries={myhome_entry.entry_id, foreign_entry.entry_id},
    )
    mock_dev_reg_legacy = MagicMock()
    mock_dev_reg_legacy.async_get.return_value = legacy_shared_dev
    with patch(
        "custom_components.myhome.discovery.dr.async_get", return_value=mock_dev_reg_legacy
    ):
        prune_companions_for_removed_entry(
            hass,
            ent_reg,
            SimpleNamespace(
                domain="light",
                entity_id="light.legacy_shared_56",
                unique_id=f"{MAC}-1-56",
                device_id="legacy-shared-dev-1",
                original_device_class=None,
            ),
            myhome_entry.entry_id,
        )
    mock_dev_reg_legacy.async_remove_device.assert_not_called()

    # 5. Empty device owned solely by myhome_entry is removed cleanly.
    sole_myhome_dev = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-2")},
        name="Sole MyHOME Zone 2",
    )
    prune_climate_companions_for_removed(
        hass,
        ent_reg,
        f"{MAC}-4-2",
        sole_myhome_dev.id,
        myhome_entry.entry_id,
    )
    assert dev_reg.async_get(sole_myhome_dev.id) is None


def test_platform_discovery_subscribe_keys_separates_router_from_known_keys(
    hass: HomeAssistant,
) -> None:
    """``subscribe_keys`` keeps ``known`` unprefixed for dedup while isolating router keys."""
    from OWNd.message.heating import OWNHeatingEvent

    entry = _entry(hass, {})
    added: list[MagicMock] = []
    received: list[object] = []

    def build(ctx: DeviceContext):
        ent = _entity(f"Temp {ctx.suffix}")
        ent.handle_event = MagicMock(side_effect=received.append)
        return ent

    discovery = PlatformDiscovery(
        hass,
        entry,
        added.extend,
        platform="sensor",
        who="4",
        event_type=OWNHeatingEvent,
        build=build,
        known_keys=lambda ctx: [ctx.key],
        subscribe_keys=lambda ctx: [f"thermo_temp:{ctx.key}"],
        route_keys=lambda msg, addr: [f"thermo_temp:{addr.key}"] if addr is not None else [],
    )
    discovery.start(listen=False)

    # First frame discovers probe 105: known keeps "105", router subscribes ONLY "thermo_temp:105"
    first = OWNEvent.parse("*#4*105*0*0215##")
    discovery.handle_message(first)
    assert len(added) == 1
    assert "105" in discovery.known
    assert "thermo_temp:105" not in discovery.known
    assert entry.runtime_data.router.subscribers("4", "105") == 0
    assert entry.runtime_data.router.subscribers("4", "thermo_temp:105") == 1
    assert received == [first]

    # Publishing onto raw ("4", "105") (e.g. another platform) never reaches this entity
    entry.runtime_data.router.publish("4", ["105"], OWNEvent.parse("*#4*105*0*0220##"))
    assert len(received) == 1

    # Second bus frame hits dedup via unprefixed known["105"] and routes once via "thermo_temp:105"
    second = OWNEvent.parse("*#4*105*0*0225##")
    discovery.handle_message(second)
    assert len(added) == 1
    assert received == [first, second]

