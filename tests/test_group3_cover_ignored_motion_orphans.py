"""Regression tests for Group 3 audit fixes (advanced Venetian tilt restore, ignored.py, WHO=1 motion 0004/04, manual-delete orphans)."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from homeassistant.const import (
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.restore_state import RestoredExtraData
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import binary_sensor as binary_sensor_mod
from custom_components.myhome import number as number_mod
from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.const import CONF_IGNORED_ADDRESSES, DOMAIN
from custom_components.myhome.cover import MyHOMECover
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.ignored import (
    IgnoredAddresses,
    parse_ignored_address,
    validate_ignored_addresses,
)

MAC = "00:03:50:aa:33:01"


def _make_gateway(
    hass: HomeAssistant,
    *,
    model: str = "F454",
    options: dict | None = None,
) -> tuple[MockConfigEntry, MyHOMEGatewayHandler]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.33",
            CONF_PORT: 20000,
            CONF_PASSWORD: "secret",
            CONF_MAC: MAC,
            CONF_NAME: model,
        },
        options=options or {},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    handler.send = AsyncMock()
    handler.send_status_request = AsyncMock()
    entry.runtime_data = MyHOMERuntimeData(gateway=handler)
    return entry, handler


async def test_group3a_advanced_venetian_persists_and_restores_slat_tilt(
    hass: HomeAssistant,
) -> None:
    """Advanced (Dimension 10) Venetian blinds persist and restore slat tilt across restarts (available & unavailable)."""
    _, handler = _make_gateway(hass, model="F461")

    cov = MyHOMECover(
        hass=hass,
        name="Venetian 21",
        entity_name=None,
        device_id="21",
        who="2",
        where="21",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
    )
    cov._attr_current_cover_position = 60
    cov._attr_current_cover_tilt_position = 50
    extra = cov.extra_restore_state_data
    assert extra is not None
    assert extra.as_dict().get("tilt") == 50

    # 1. Restore from normal state attributes (even if Dim 10 height already set _live_position_seen)
    cov_norm = MyHOMECover(
        hass=hass,
        name="Venetian 21",
        entity_name=None,
        device_id="21",
        who="2",
        where="21",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
    )
    cov_norm._live_position_seen = True
    cov_norm.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(extra.as_dict()))  # type: ignore[method-assign]
    await cov_norm.async_restore_last_state(
        State("cover.venetian_21", "open", {"current_position": 60, "current_tilt_position": 50})
    )
    assert cov_norm.current_cover_tilt_position == 50

    # 2. Restore from STATE_UNAVAILABLE via extra_restore_state_data record["tilt"]
    cov_unavail = MyHOMECover(
        hass=hass,
        name="Venetian 21",
        entity_name=None,
        device_id="21",
        who="2",
        where="21",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
    )
    cov_unavail.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(extra.as_dict()))  # type: ignore[method-assign]
    await cov_unavail.async_restore_last_state(State("cover.venetian_21", STATE_UNAVAILABLE, {}))
    assert cov_unavail.current_cover_tilt_position == 50


async def test_group3b_ignored_4001_param_wheres_and_hyphenated_yaml_key(
    hass: HomeAssistant,
) -> None:
    """Verify 4/001..099 distinct from 4/1..99, #-parameterized WHO!=4 accepted, and gate-31 not pruned."""
    # 3b-1: 4/001..4/099 ("all probes of zone Z") stays distinct from climate zone 1..99
    assert parse_ignored_address("4/001") == (4, "001")
    assert parse_ignored_address("4/099") == (4, "099")
    assert parse_ignored_address("4/01") == (4, "1")
    ign_probes = IgnoredAddresses(["4/001", "4/005#4#01"])
    assert ign_probes.is_ignored(4, "001") is True
    assert ign_probes.is_ignored(4, "1") is False
    assert ign_probes.is_ignored(4, "01") is False
    assert ign_probes.is_ignored(4, "005#4#01") is True
    assert ign_probes.is_ignored(4, "5#4#01") is False

    # 3b-2: #-parameterized WHEREs on WHO != 4 are accepted and matched cleanly
    for addr, expected in (
        ("18/71#0", (18, "71#0")),
        ("6/1#2", (6, "1#2")),
        ("1/701234501#9", (1, "701234501#9")),
        ("22/5#2#1", (22, "5#2#1")),
    ):
        assert parse_ignored_address(addr) == expected
        canon, ok = validate_ignored_addresses(addr)
        assert ok is True
        assert canon == [addr]
        who_i, where_s = expected
        assert IgnoredAddresses([addr]).is_ignored(who_i, where_s) is True

    # Invalid # forms remain rejected
    for bad in ("1/abc#xyz", "1/#1#2", "18/71#", "18/71##0", "1/74#4#20"):
        assert validate_ignored_addresses(bad) == ([], False)

    # 3b-3: Hyphenated YAML key "gate-31" (where="32") is NOT pruned when 25/31 is ignored
    entry, _ = _make_gateway(hass, options={CONF_IGNORED_ADDRESSES: ["25/31"]})
    assert entry.runtime_data is not None
    entry.runtime_data.platforms["binary_sensor"] = {
        "gate-31": {
            "who": "25",
            "where": "32",
            "name": "Gate 31",
            "device_class": "opening",
        }
    }
    ent_reg = er.async_get(hass)
    existing = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-gate-31-opening",
        config_entry=entry,
        original_device_class="opening",
    )
    added: list = []
    assert await binary_sensor_mod.async_setup_entry(hass, entry, added.extend) is True
    assert ent_reg.async_get(existing.entity_id) is not None
    assert len(added) == 1


async def test_group3c_who1_motion_area00_0004_vs_04_anonymous_reply_and_dedup(
    hass: HomeAssistant,
) -> None:
    """Area-00 motion sensor (0004) receives anonymous WHERE=0 Dim 5 reply claimed as '04' and does not duplicate on *1*34*04##."""
    entry, handler = _make_gateway(hass, model="F454")
    assert entry.runtime_data is not None
    entry.runtime_data.platforms["binary_sensor"] = {}
    handler.claim_in_flight_dimension_where = lambda who, dim: "04" if (who == 1 and dim == 5) else None  # type: ignore[method-assign]

    added: list = []
    assert await binary_sensor_mod.async_setup_entry(hass, entry, added.extend) is True

    # 1. Discover motion sensor via 4-digit Area-00 spelling *1*34*0004##
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*0004##"))
    await hass.async_block_till_done()
    assert len(added) == 1
    sensor = added[0]
    sensor.hass = hass
    sensor.entity_id = "binary_sensor.motion_sensor_0004"
    sensor.async_write_ha_state = lambda: None

    # 2. Anonymous WHERE=0 PIR sensitivity reply (*#1*0*5*3## -> "very high") claimed as "04" routes cleanly!
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*5*3##"))
    await hass.async_block_till_done()
    assert sensor.extra_state_attributes.get("Sensitivity") == "very high"

    # 3. 2-digit spelling *1*34*04## routes to the same entity without creating a duplicate!
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*04##"))
    await hass.async_block_till_done()
    assert len(added) == 1


async def test_group3d_manual_delete_and_reload_prune_climate_and_cover_orphans(
    hass: HomeAssistant,
) -> None:
    """Deleting a climate or cover prunes companion sensors/numbers cleanly without breaking Dormant Skip."""
    entry, handler = _make_gateway(hass, model="F461")
    assert entry.runtime_data is not None
    ent_reg = er.async_get(hass)

    # 1. Manual UI deletion of MyHOMEClimate prunes both -temperature and -humidity companions immediately
    entry.runtime_data.platforms["sensor"] = {}
    entry.runtime_data.platforms["climate"] = {}
    clim_temp = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-3-temperature", config_entry=entry)
    clim_hum = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-3-humidity", config_entry=entry)
    clim = MyHOMEClimate(
        hass=hass,
        name="Climate Zone 3",
        device_id="3",
        who="4",
        where="3",
        heating=True,
        cooling=False,
        fan=False,
        standalone=False,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=handler,
    )
    clim.entity_id = "climate.climate_zone_3"
    await clim.async_removed_from_registry()
    assert ent_reg.async_get(clim_temp.entity_id) is None
    assert ent_reg.async_get(clim_hum.entity_id) is None

    # 2. Manual UI deletion of MyHOMEClimate preserves a YAML-owned zone temperature sensor, still prunes -humidity
    entry.runtime_data.platforms["sensor"] = {
        "zone2_temp": {
            "who": "4",
            "where": "2",
            "name": "Zone 2 YAML Temp",
            "device_class": "temperature",
            "manufacturer": "BTicino",
            "model": "Probe",
        },
    }
    yaml_temp = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-2-temperature", config_entry=entry)
    z2_hum = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-2-humidity", config_entry=entry)
    clim2 = MyHOMEClimate(
        hass=hass,
        name="Climate Zone 2",
        device_id="2",
        who="4",
        where="2",
        heating=True,
        cooling=False,
        fan=False,
        standalone=False,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=handler,
    )
    clim2.entity_id = "climate.climate_zone_2"
    await clim2.async_removed_from_registry()
    assert ent_reg.async_get(yaml_temp.entity_id) is not None
    assert ent_reg.async_get(z2_hum.entity_id) is None

    # 3. Reload cleanup when cover is absent for -min_position_delta number
    orphan_num = ent_reg.async_get_or_create("number", DOMAIN, f"{MAC}-2-31-min_position_delta", config_entry=entry)
    entry.runtime_data.platforms["cover"] = {}
    entry.runtime_data.platforms["number"] = {}
    added_nums: list = []
    assert await number_mod.async_setup_entry(hass, entry, added_nums.extend) is True
    assert ent_reg.async_get(orphan_num.entity_id) is None

    # 4. Immediate cleanup on MyHOMECover.async_removed_from_registry()
    cov_num = ent_reg.async_get_or_create("number", DOMAIN, f"{MAC}-2-32-min_position_delta", config_entry=entry)
    cov = MyHOMECover(
        hass=hass,
        name="Cover 32",
        entity_name=None,
        device_id="32",
        who="2",
        where="32",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
    )
    cov.entity_id = "cover.cover_32"
    await cov.async_removed_from_registry()
    assert ent_reg.async_get(cov_num.entity_id) is None

    # 5. Legacy "2-" prefixed cover device_id also removes -min_position_delta and empty device
    from homeassistant.helpers import device_registry as dr

    dev_reg = dr.async_get(hass)
    cov33_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-2-33")},
        name="Cover 33",
    )
    cov33_num = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{MAC}-2-33-min_position_delta",
        config_entry=entry,
        device_id=cov33_dev.id,
    )
    cov33 = MyHOMECover(
        hass=hass,
        name="Cover 33",
        entity_name=None,
        device_id="2-33",
        who="2",
        where="33",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
    )
    cov33.entity_id = "cover.cover_33"
    await cov33.async_removed_from_registry()
    assert ent_reg.async_get(cov33_num.entity_id) is None
    assert dev_reg.async_get(cov33_dev.id) is None


async def test_group3_audit_fixes_who22_who18_motion_and_climate_safeguards(
    hass: HomeAssistant,
) -> None:
    """Verify WHO=22 Area-4 speakers, WHO=18 #0 meters, hyphenated motion keys, and climate companion safeguards."""
    from custom_components.myhome.binary_sensor import _motion_spellings
    from custom_components.myhome.ignored import IgnoredAddresses, parse_ignored_address

    # 1. WHO=22 Area-4 speakers (3#4#1, 3#4#16) must not be misparsed as F422 #4#II routing
    assert parse_ignored_address("22/3#4#1") == (22, "3#4#1")
    assert parse_ignored_address("22/3#4#16") == (22, "3#4#16")
    ign22 = IgnoredAddresses(["22/3#4#1", "22/3#4#16"])
    assert ign22.is_ignored(22, "3#4#1") is True
    assert ign22.is_ignored(22, "3#4#16") is True
    assert ign22.is_ignored(22, "3", interface="01") is False

    # 2. WHO=18 F522/F523 meter 18/71#0 matches discovered address 71 symmetrically
    assert IgnoredAddresses(["18/71#0"]).is_ignored(18, "71") is True
    assert IgnoredAddresses(["18/71"]).is_ignored(18, "71#0") is True

    # 3. Hyphenated YAML motion sensor keys must not leak numeric suffix into Area-00 spellings
    assert _motion_spellings("hall-04") == ["hall-04"]
    assert _motion_spellings("1-04") == ["1-04", "04", "0004"]

    # 4. Climate manual delete: sibling climate preserves companions; non-temp YAML sensor does not orphan -temperature;
    #    -output-level companion is pruned when the last climate entity for the zone is deleted.
    entry, handler = _make_gateway(hass, model="F461")
    assert entry.runtime_data is not None
    ent_reg = er.async_get(hass)

    # 4a. Sibling climate on zone 5 (e.g. zero-padded legacy unique_id) keeps all companions intact
    ent_reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-05", config_entry=entry)
    z5_temp = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-5-temperature", config_entry=entry)
    z5_hum = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-5-humidity", config_entry=entry)
    z5_out = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-5#1-output-level", config_entry=entry)
    clim5 = MyHOMEClimate(
        hass=hass,
        name="Zone 5",
        device_id="5",
        who="4",
        where="5",
        heating=True,
        cooling=False,
        fan=False,
        standalone=False,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=handler,
    )
    clim5.entity_id = "climate.zone_5"
    await clim5.async_removed_from_registry()
    assert ent_reg.async_get(z5_temp.entity_id) is not None
    assert ent_reg.async_get(z5_hum.entity_id) is not None
    assert ent_reg.async_get(z5_out.entity_id) is not None

    # 4b. Non-temperature WHO=4 YAML sensor on zone 6 does not block -temperature or -output-level pruning
    entry.runtime_data.platforms["sensor"] = {
        "zone6_hum": {"who": "4", "where": "6", "device_class": "humidity", "name": "Zone 6 Hum"},
    }
    z6_temp = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-6-temperature", config_entry=entry)
    z6_out = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-6#1-output-level", config_entry=entry)
    clim6 = MyHOMEClimate(
        hass=hass,
        name="Zone 6",
        device_id="6",
        who="4",
        where="6",
        heating=True,
        cooling=False,
        fan=False,
        standalone=False,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=handler,
    )
    clim6.entity_id = "climate.zone_6"
    await clim6.async_removed_from_registry()
    assert ent_reg.async_get(z6_temp.entity_id) is None
    assert ent_reg.async_get(z6_out.entity_id) is None

    # 4c. Early-return guards in async_removed_from_registry: central, non-zone where, missing entry
    central = MyHOMEClimate(
        hass=hass,
        name="Central 0",
        device_id="#0",
        who="4",
        where="#0",
        heating=True,
        cooling=True,
        fan=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="3550",
        gateway=handler,
    )
    await central.async_removed_from_registry()

    bad_where = MyHOMEClimate(
        hass=hass,
        name="Zone bad",
        device_id="bad",
        who="4",
        where="bad",
        heating=True,
        cooling=False,
        fan=False,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=handler,
    )
    await bad_where.async_removed_from_registry()

    handler_no_entry = MyHOMEGatewayHandler(hass, entry)
    handler_no_entry.config_entry = None  # type: ignore[assignment]
    no_entry_clim = MyHOMEClimate(
        hass=hass,
        name="Zone 7",
        device_id="7",
        who="4",
        where="7",
        heating=True,
        cooling=False,
        fan=False,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=handler_no_entry,
    )
    await no_entry_clim.async_removed_from_registry()

    # 4d. Non-numeric restored tilt on an advanced Venetian cover is ignored cleanly
    cov_bad_tilt = MyHOMECover(
        hass=hass,
        name="Venetian 22",
        entity_name=None,
        device_id="22",
        who="2",
        where="22",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
    )
    cov_bad_tilt.async_get_last_extra_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    await cov_bad_tilt.async_restore_last_state(
        State("cover.venetian_22", "open", {"current_position": 50, "current_tilt_position": "not-a-number"})
    )
    assert cov_bad_tilt.current_cover_tilt_position is None


async def test_group3_audit_dim10_end_tilt_who22_motion_and_companion_pruning(
    hass: HomeAssistant,
) -> None:
    """Verify #1033 audit fixes: Dim 10 pos=0/100 tilt preservation, WHO 22 interface guard, motion hall-04/0004/peer spellings, and companion pruning."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.myhome.binary_sensor import (
        MyHOMEAuxiliary,
        MyHOMEDryContact,
        _motion_peer_spellings,
        classify_binary_sensor_registry_entry,
    )
    from custom_components.myhome.ignored import IgnoredAddresses
    from custom_components.myhome.light import MyHOMELight
    from custom_components.myhome.switch import MyHOMESwitch

    entry, handler = _make_gateway(hass, model="F461")
    assert entry.runtime_data is not None
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    # 1. A1 Path 1 (Dim 10 pos=0/100 AFTER restore preserves restored tilt 50 on advanced Venetian)
    cov_after = MyHOMECover(
        hass=hass,
        name="Venetian 23",
        entity_name=None,
        device_id="23",
        who="2",
        where="23",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
    )
    cov_after.async_get_last_extra_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    cov_after.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    await cov_after.async_restore_last_state(
        State("cover.venetian_23", "closed", {"current_position": 0, "current_tilt_position": 50})
    )
    assert cov_after.current_cover_tilt_position == 50
    cov_after.handle_event(OWNEvent.parse("*#2*23*10*10*0*001*0##"))
    assert cov_after.current_cover_position == 0
    assert cov_after.current_cover_tilt_position == 50

    # 2. A1 Path 2 (Dim 10 pos=0 BEFORE restore still lets async_restore_last_state restore saved tilt 50)
    cov_before = MyHOMECover(
        hass=hass,
        name="Venetian 24",
        entity_name=None,
        device_id="24",
        who="2",
        where="24",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
    )
    cov_before.async_get_last_extra_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    cov_before.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    cov_before.handle_event(OWNEvent.parse("*#2*24*10*10*0*001*0##"))
    assert cov_before.current_cover_tilt_position == 0
    await cov_before.async_restore_last_state(
        State("cover.venetian_24", "closed", {"current_position": 0, "current_tilt_position": 50})
    )
    assert cov_before.current_cover_tilt_position == 50

    # 3. A2 (Non-advanced Venetian receiving Dim 10 BEFORE restore still restores saved tilt 50)
    cov_timed = MyHOMECover(
        hass=hass,
        name="Venetian 25",
        entity_name=None,
        device_id="25",
        who="2",
        where="25",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=False,
        travel_time=20.0,
        slat_tilt=True,
        slat_time=2.0,
        allow_auto_advanced=False,
    )
    cov_timed.async_get_last_extra_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    cov_timed.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    cov_timed.handle_event(OWNEvent.parse("*#2*25*10*10*60*001*0##"))
    assert cov_timed._live_position_seen is True
    await cov_timed.async_restore_last_state(
        State("cover.venetian_25", "open", {"current_position": 60, "current_tilt_position": 50})
    )
    assert cov_timed.current_cover_tilt_position == 50

    # 4. A3 (WHO=22 with explicit interface never false-matches 22/3#4#1)
    ign22 = IgnoredAddresses(["22/3#4#1"])
    assert ign22.is_ignored(22, "3", interface="1") is False
    assert ign22.is_ignored(22, "3#4#1", interface="01") is False
    assert ign22.is_ignored(22, "3#4#1") is True

    # 5. A5 + A6 + B4 (classify_binary_sensor_registry_entry preserves hall-04; build_motion matches 0004 <-> 04; _motion_peer_spellings)
    hall_entry = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-hall-04-motion",
        config_entry=entry,
        original_device_class="motion",
    )
    assert classify_binary_sensor_registry_entry(hall_entry, MAC, MAC) == ("1", "hall-04")
    assert _motion_peer_spellings(f"{MAC}-0004-motion") == [
        f"{MAC}-04-motion",
        f"{MAC}-1-0004-motion",
        f"{MAC}-1-04-motion",
    ]
    assert _motion_peer_spellings(f"{MAC}-1-04-motion") == [
        f"{MAC}-1-0004-motion",
        f"{MAC}-04-motion",
        f"{MAC}-0004-motion",
    ]
    assert _motion_peer_spellings(f"{MAC}-hall-04-motion") == []
    assert _motion_peer_spellings("badid") == []
    assert _motion_peer_spellings("a-b-1-04-motion") == []

    # Registry restore of {MAC}-0004-motion picks up YAML config keyed as "04"
    ent_reg.async_remove(hall_entry.entity_id)
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-0004-motion",
        config_entry=entry,
        original_device_class="motion",
    )
    entry.runtime_data.platforms["binary_sensor"] = {
        "04": {"who": "1", "where": "04", "name": "Hallway PIR", "device_class": "motion"}
    }
    restored_motion: list = []
    assert await binary_sensor_mod.async_setup_entry(hass, entry, restored_motion.extend) is True
    assert len(restored_motion) == 1
    assert restored_motion[0]._device_name == "Hallway PIR"

    # 6. B1 (Manual cover delete prunes -min_position_delta, -calibrate, -disable, -enable AND empty device)
    cov_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-2-34")},
        name="Cover 34",
    )
    c_num = ent_reg.async_get_or_create("number", DOMAIN, f"{MAC}-2-34-min_position_delta", config_entry=entry, device_id=cov_dev.id)
    c_cal = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-34-calibrate", config_entry=entry, device_id=cov_dev.id)
    c_dis = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-34-disable", config_entry=entry, device_id=cov_dev.id)
    c_en = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-34-enable", config_entry=entry, device_id=cov_dev.id)
    cov34 = MyHOMECover(
        hass=hass,
        name="Cover 34",
        entity_name=None,
        device_id="34",
        who="2",
        where="34",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
    )
    cov34.entity_id = "cover.cover_34"
    await cov34.async_removed_from_registry()
    assert ent_reg.async_get(c_num.entity_id) is None
    assert ent_reg.async_get(c_cal.entity_id) is None
    assert ent_reg.async_get(c_dis.entity_id) is None
    assert ent_reg.async_get(c_en.entity_id) is None
    assert dev_reg.async_get(cov_dev.id) is None

    # 7. B2 (Manual light, switch, dry contact, and auxiliary delete prunes companions + empty devices)
    lt_dev = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-1-41")}, name="Light 41")
    lt_dis = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-41-disable", config_entry=entry, device_id=lt_dev.id)
    lt_en = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-41-enable", config_entry=entry, device_id=lt_dev.id)
    lt = MyHOMELight(
        hass=hass, name="Light 41", entity_name=None, icon=None, icon_on=None,
        device_id="41", who="1", where="41", interface=None, dimmable=False,
        manufacturer="BTicino", model="Relay", gateway=handler,
    )
    lt.entity_id = "light.light_41"
    await lt.async_removed_from_registry()
    assert ent_reg.async_get(lt_dis.entity_id) is None
    assert ent_reg.async_get(lt_en.entity_id) is None
    assert dev_reg.async_get(lt_dev.id) is None

    sw_dev = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-1-42")}, name="Switch 42")
    sw_dis = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-42-disable", config_entry=entry, device_id=sw_dev.id)
    sw = MyHOMESwitch(
        hass=hass, name="Switch 42", entity_name=None, icon=None, icon_on=None,
        device_id="42", who="1", where="42", interface=None, device_class="switch",
        manufacturer="BTicino", model="F411", gateway=handler,
    )
    sw.entity_id = "switch.switch_42"
    await sw.async_removed_from_registry()
    assert ent_reg.async_get(sw_dis.entity_id) is None
    assert dev_reg.async_get(sw_dev.id) is None

    dc_dev = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-25-31")}, name="Contact 31")
    dc_reg = ent_reg.async_get_or_create("binary_sensor", DOMAIN, f"{MAC}-25-31-opening", config_entry=entry, device_id=dc_dev.id)
    dc_inv = ent_reg.async_get_or_create("switch", DOMAIN, f"{MAC}-25-31-invert", config_entry=entry, device_id=dc_dev.id)
    dc = MyHOMEDryContact(
        hass=hass, device_id="31", who="25", where="31", name="Contact 31",
        entity_name=None, inverted=False, device_class="opening",
        manufacturer="BTicino", model="F428", gateway=handler,
    )
    dc.entity_id = dc_reg.entity_id
    dc.registry_entry = dc_reg
    ent_reg.async_remove(dc_reg.entity_id)
    await dc.async_removed_from_registry()
    assert ent_reg.async_get(dc_inv.entity_id) is None
    assert dev_reg.async_get(dc_dev.id) is None

    aux_dev = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-9-1")}, name="Aux 1")
    aux_reg = ent_reg.async_get_or_create("binary_sensor", DOMAIN, f"{MAC}-9-1-opening", config_entry=entry, device_id=aux_dev.id)
    aux_inv = ent_reg.async_get_or_create("switch", DOMAIN, f"{MAC}-9-1-invert", config_entry=entry, device_id=aux_dev.id)
    aux = MyHOMEAuxiliary(
        hass=hass, device_id="1", who="9", where="1", name="Aux 1",
        entity_name=None, inverted=False, device_class="opening",
        manufacturer="BTicino", model="Aux", gateway=handler,
    )
    aux.entity_id = aux_reg.entity_id
    aux.registry_entry = aux_reg
    ent_reg.async_remove(aux_reg.entity_id)
    await aux.async_removed_from_registry()
    assert ent_reg.async_get(aux_inv.entity_id) is None
    assert dev_reg.async_get(aux_dev.id) is None

    # 8. B3 (4-zone central unit #0#1 manual delete prunes -output-level sensor & empty device)
    cu_dev = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-4-#0#1")}, name="Central Unit 01")
    cu_reg = ent_reg.async_get_or_create("climate", DOMAIN, f"{MAC}-4-#0#1", config_entry=entry, device_id=cu_dev.id)
    cu_out = ent_reg.async_get_or_create("sensor", DOMAIN, f"{MAC}-4-1#1-output-level", config_entry=entry, device_id=cu_dev.id)
    cu = MyHOMEClimate(
        hass=hass, name="Central Unit 01", device_id="#0#1", who="4", where="#0#1",
        heating=True, cooling=True, fan=False, standalone=False, central=True,
        manufacturer="BTicino", model="4695", gateway=handler,
    )
    cu.entity_id = cu_reg.entity_id
    cu.registry_entry = cu_reg
    ent_reg.async_remove(cu_reg.entity_id)
    await cu.async_removed_from_registry()
    assert ent_reg.async_get(cu_out.entity_id) is None
    assert dev_reg.async_get(cu_dev.id) is None

    # 9. Early-return guards in prune_companions_for_removed_entity (no config_entry, missing unique_id)
    from types import SimpleNamespace

    from custom_components.myhome.discovery import prune_companions_for_removed_entity

    prune_companions_for_removed_entity(SimpleNamespace(hass=None, _hass=None, _gateway_handler=None))
    prune_companions_for_removed_entity(
        SimpleNamespace(
            hass=hass,
            _hass=hass,
            _gateway_handler=handler,
            registry_entry=None,
            _platform="sensor",
            _who="18",
            _device_id="51",
            unique_id=None,
        )
    )
    prune_companions_for_removed_entity(
        SimpleNamespace(
            hass=hass,
            _hass=hass,
            _gateway_handler=handler,
            registry_entry=None,
            _platform="binary_sensor",
            _who="25",
            _device_id="99",
            unique_id=f"{MAC}-25-99-opening",
        )
    )


async def test_group3_audit_pr1033_deep_fixes(hass: HomeAssistant) -> None:
    """Verify deep PR#1033 audit fixes: button ignore/orphan prune, impulse cover delete, #0#N companions, Area-00 motion wire spelling, and tilt edge cases."""
    from homeassistant.components.cover import CoverDeviceClass
    from homeassistant.core import State
    from homeassistant.helpers import device_registry as dr

    from custom_components.myhome import button as button_mod
    from custom_components.myhome.const import (
        CONF_ADVANCED_COVERS,
        CONF_COVER_MIN_POSITION_DELTAS,
        CONF_IGNORED_ADDRESSES,
    )
    from custom_components.myhome.cover import MyHOMEImpulseCover
    from custom_components.myhome.discovery import (
        _has_unified_four_zone_central,
        prune_entity,
    )

    # 1. Button platform respects IgnoredAddresses and prunes orphaned -disable/-enable/-calibrate buttons at startup
    entry, handler = _make_gateway(
        hass,
        model="F461",
        options={
            CONF_IGNORED_ADDRESSES: ["1/55", "2/56", "2/88"],
            CONF_ADVANCED_COVERS: {"34": True, "99": True},
            CONF_COVER_MIN_POSITION_DELTAS: {"2-34": 5},
        },
    )
    assert entry.runtime_data is not None
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    orphan_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-2-88")},
        name="Ignored Cover 88",
    )
    orphan_cal = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-2-88-calibrate", config_entry=entry, device_id=orphan_dev.id
    )
    orphan_dis = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-1-55-disable", config_entry=entry
    )
    unignored_btn = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-1-77-disable", config_entry=entry
    )
    foreign_btn = ent_reg.async_get_or_create(
        "button", DOMAIN, "ff:ff:ff:ff:ff:ff-1-99-disable", config_entry=entry
    )
    ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-2-56", config_entry=entry)

    entry.runtime_data.platforms["button"] = {
        "55": {"who": "1", "where": "55", "name": "Ignored Light"},
    }
    entry.runtime_data.platforms["cover"] = {
        "gate": {"who": "1", "where": "45", "name": "Impulse Gate"},
        "56": {"who": "2", "where": "56", "name": "Ignored Cover"},
    }
    added_btns: list = []
    assert await button_mod.async_setup_entry(hass, entry, added_btns.extend) is True
    assert not any(getattr(b, "unique_id", "").startswith(f"{MAC}-1-55") for b in added_btns)
    assert not any(getattr(b, "unique_id", "").startswith(f"{MAC}-2-56") for b in added_btns)
    assert ent_reg.async_get(orphan_cal.entity_id) is None
    assert ent_reg.async_get(orphan_dis.entity_id) is None
    assert dev_reg.async_get(orphan_dev.id) is None
    assert ent_reg.async_get(unignored_btn.entity_id) is not None
    assert ent_reg.async_get(foreign_btn.entity_id) is not None

    # 2. MyHOMEImpulseCover manual delete prunes companion WHO=14 lock/unlock buttons + empty device
    imp_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-45")},
        name="Impulse Gate",
    )
    imp_dis = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-1-45-disable", config_entry=entry, device_id=imp_dev.id
    )
    imp_cov = MyHOMEImpulseCover(
        hass=hass,
        name="Impulse Gate",
        entity_name=None,
        device_id="45",
        who="1",
        where="45",
        interface=None,
        device_class=CoverDeviceClass.GATE,
        travel_time=15.0,
        pulse_duration=0.5,
        min_cycle_time=1.0,
        pin_code=None,
        state_sensor=None,
        manufacturer="BTicino",
        model="Relay",
        gateway=handler,
    )
    imp_cov.entity_id = "cover.impulse_gate"
    await imp_cov.async_removed_from_registry()
    assert ent_reg.async_get(imp_dis.entity_id) is None
    assert dev_reg.async_get(imp_dev.id) is None

    # 3. MyHOMECover manual delete clears CONF_ADVANCED_COVERS / CONF_COVER_MIN_POSITION_DELTAS for both "34" and "2-34"
    cov34 = MyHOMECover(
        hass=hass,
        name="Blind 34",
        entity_name=None,
        device_id="2-34",
        who="2",
        where="34",
        interface=None,
        advanced=True,
        slat_time=2.0,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
    )
    cov34.entity_id = "cover.blind_34"
    await cov34.async_removed_from_registry()
    assert "34" not in (entry.options.get(CONF_ADVANCED_COVERS) or {})
    assert CONF_COVER_MIN_POSITION_DELTAS not in entry.options

    # 4. Dim 10 tilt restore edge cases: missing tilt, invalid tilt_level, double offline restart, external jump _ran_since_start
    cov_edge = MyHOMECover(
        hass=hass,
        name="Venetian Edge",
        entity_name=None,
        device_id="35",
        who="2",
        where="35",
        interface=None,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
    )
    cov_edge._async_last_restore_record = AsyncMock(return_value={})  # type: ignore[method-assign]
    await cov_edge.async_restore_last_state(State("cover.venetian_edge", "open", {}))
    assert cov_edge.current_cover_tilt_position is None

    cov_edge._async_last_restore_record = AsyncMock(  # type: ignore[method-assign]
        return_value={"tilt": 40, "tilt_level": "not-a-number"}
    )
    await cov_edge.async_restore_last_state(State("cover.venetian_edge", STATE_UNAVAILABLE, {}))
    assert cov_edge.current_cover_tilt_position == 40
    assert cov_edge._restored_tilt_level is None

    # Double offline restart preserves tilt_level from _restored_tilt_level when current_cover_position is still None
    cov_double = MyHOMECover(
        hass=hass,
        name="Venetian Double",
        entity_name=None,
        device_id="36",
        who="2",
        where="36",
        interface=None,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
    )
    cov_double._async_last_restore_record = AsyncMock(  # type: ignore[method-assign]
        return_value={"tilt": 55, "tilt_level": 70}
    )
    await cov_double.async_restore_last_state(State("cover.venetian_double", STATE_UNAVAILABLE, {}))
    assert cov_double.current_cover_position is None
    assert cov_double._restored_tilt_level == 70
    extra = cov_double.extra_restore_state_data
    assert extra is not None
    assert extra.as_dict()["tilt"] == 55
    assert extra.as_dict()["tilt_level"] == 70

    # External Dim 10 jump marks _ran_since_start = True and clears _tilt_assumed_from_end
    cov_double._attr_current_cover_position = 70
    cov_double._tilt_assumed_from_end = True
    cov_double.handle_event(OWNEvent.parse("*#2*36*10*10*30*000*0##"))
    assert cov_double._ran_since_start is True
    assert cov_double._tilt_assumed_from_end is False

    # 5. Area-00 motion sensor canonical wire spelling ("04", not "0004") + "1-" YAML key known_keys
    assert binary_sensor_mod.binary_sensor_canonical_where("1", "0004") == "04"
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1-0004-motion",
        config_entry=entry,
        original_device_class="motion",
    )
    entry.runtime_data.platforms["binary_sensor"] = {
        "1-04": {"who": "1", "where": "04", "name": "Hallway Motion", "device_class": "motion"}
    }
    added_bs: list = []
    assert await binary_sensor_mod.async_setup_entry(hass, entry, added_bs.extend) is True
    assert len(added_bs) == 1
    assert added_bs[0]._where == "04"
    assert added_bs[0].unique_id == f"{MAC}-1-0004-motion"

    # 6. Unified #0#1 central delete prunes -temperature, -humidity, -output-level & device; prune_entity on climate hits _prune_climate_companions
    cu_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#1")},
        name="Central Unit 01",
    )
    cu_reg = ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-#0#1", config_entry=entry, device_id=cu_dev.id
    )
    cu_temp = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{MAC}-4-1-temperature", config_entry=entry, device_id=cu_dev.id
    )
    cu_hum = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{MAC}-4-1-humidity", config_entry=entry, device_id=cu_dev.id
    )
    cu_out = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{MAC}-4-1#1-output-level", config_entry=entry, device_id=cu_dev.id
    )
    cu_live = MyHOMEClimate(
        hass=hass,
        name="Central Unit 01",
        device_id="#0#1",
        who="4",
        where="#0#1",
        heating=True,
        cooling=True,
        fan=False,
        standalone=False,
        central=True,
        unified_master=True,
        manufacturer="BTicino",
        model="4695",
        gateway=handler,
    )
    cu_live.entity_id = cu_reg.entity_id
    cu_live.registry_entry = cu_reg
    entry.runtime_data.entities.setdefault("climate", {})["#0#1"] = cu_live
    assert not _has_unified_four_zone_central(
        ent_reg,
        entry.entry_id,
        entry,
        entry.runtime_data,
        "1",
        None,
        {MAC},
        exclude_entity_id=cu_reg.entity_id,
    )
    prune_entity(hass, ent_reg, cu_reg, entry.entry_id)
    assert ent_reg.async_get(cu_temp.entity_id) is None
    assert ent_reg.async_get(cu_hum.entity_id) is None
    assert ent_reg.async_get(cu_out.entity_id) is None
    assert dev_reg.async_get(cu_dev.id) is None


async def test_pr1033_review_m1_m4_m5_m6_m7_m8_m9_m10_real_registry_and_regressions(
    hass: HomeAssistant,
) -> None:
    """Cover review #6102324813 findings M1, M4-M10, M11 real HA registry removal, and nits."""
    from types import SimpleNamespace

    from homeassistant.helpers import device_registry as dr

    from custom_components.myhome.const import (
        CONF_ADVANCED_COVERS,
        CONF_IGNORED_ADDRESSES,
        CONF_INVERTED_BINARY_SENSORS,
        CONF_STANDALONE_ZONES,
    )
    from custom_components.myhome.cover import _is_stored_advanced_cover
    from custom_components.myhome.discovery import (
        Address,
        PlatformDiscovery,
        install_removed_entity_companion_pruner,
        prune_companions_for_removed_entity,
        prune_entity,
    )
    from custom_components.myhome.ignored import (
        parse_ignored_address,
        validate_ignored_addresses,
    )

    # ── M4 + ignored.py dedupe nit ───────────────────────────────────────────
    assert parse_ignored_address("1/74#4#20#4#01") is None
    assert parse_ignored_address("1/74#4#01#4#01") is None
    assert validate_ignored_addresses("1/74#4#20#4#01") == ([], False)
    assert validate_ignored_addresses("18/71#0, 18/71") == (["18/71"], True)
    assert validate_ignored_addresses("18/71#0") == (["18/71#0"], True)

    # ── M5: symmetric #4#01 <-> #4#1 in _motion_peer_spellings ───────────────
    peers_short = binary_sensor_mod._motion_peer_spellings(f"{MAC}-0004#4#1-motion")
    peers_padded = binary_sensor_mod._motion_peer_spellings(f"{MAC}-04#4#01-motion")
    assert f"{MAC}-04#4#01-motion" in peers_short
    assert f"{MAC}-04#4#1-motion" in peers_padded
    assert f"{MAC}-0004#4#1-motion" in peers_padded
    assert "04#4#99" in binary_sensor_mod._motion_spellings("04#4#99")

    # ── M6 + binary_sensor nits (uppercase/compact MAC, outbound *#1*04*5##, routed label) ──
    assert binary_sensor_mod._strip_mac_prefix("unmatched-uid", "", MAC) == "unmatched-uid"
    upper_entry = SimpleNamespace(
        unique_id=f"{MAC.upper()}-1-04-motion",
        original_device_class="motion",
    )
    compact_entry = SimpleNamespace(
        unique_id=f"{MAC.replace(':', '')}-1-04-motion",
        original_device_class="motion",
    )
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(upper_entry, MAC, MAC) == ("1", "04")
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(compact_entry, MAC, MAC) == ("1", "04")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.99",
            CONF_PORT: 20000,
            CONF_PASSWORD: "secret",
            CONF_MAC: MAC,
            CONF_NAME: "F461",
        },
        options={
            CONF_STANDALONE_ZONES: ["2"],
            CONF_ADVANCED_COVERS: {"2-21": True},
            CONF_INVERTED_BINARY_SENSORS: {"25-31": True, "25-301": True, "25-39": True},
            CONF_IGNORED_ADDRESSES: ["25/32"],
        },
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    handler.send = AsyncMock()
    handler.send_status_request = AsyncMock()
    entry.runtime_data = MyHOMERuntimeData(gateway=handler)

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    # Outbound wire poll on motion sensor 0004 sends canonical *#1*04*5## (not *#1*0004*5##)
    motion_0004 = binary_sensor_mod.MyHOMEMotionSensor(
        hass=hass,
        name="Motion 04",
        entity_name=None,
        device_id="0004",
        who="1",
        where="0004",
        inverted=False,
        device_class="motion",
        manufacturer="BTicino",
        model="Motion Sensor",
        gateway=handler,
    )
    motion_0004.entity_id = "binary_sensor.motion_04"
    await motion_0004.async_added_to_hass()
    polled = [str(call.args[0]) for call in handler.send_status_request.call_args_list]
    assert "*#1*04*5##" in polled
    assert "*#1*04*7##" in polled
    assert "*#1*0004*5##" not in polled
    assert "*#1*0004*7##" not in polled

    # Routed legacy {MAC}-0004#4#01-motion without YAML uses canonical default_label "04I01"
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-0004#4#01-motion",
        config_entry=entry,
        original_device_class="motion",
    )
    added_routed: list = []
    assert await binary_sensor_mod.async_setup_entry(hass, entry, added_routed.extend) is True
    routed_ent = next(e for e in added_routed if e.unique_id == f"{MAC}-0004#4#01-motion")
    assert routed_ent._device_name == "Motion Sensor 04I01"

    # Dry contact manual deletion drops only that sensor's CONF_INVERTED_BINARY_SENSORS keys (25-31 & 25-301)
    contact_ent = binary_sensor_mod.MyHOMEDryContact(
        hass=hass,
        name="Contact 31",
        entity_name=None,
        device_id="31",
        who="25",
        where="31",
        inverted=True,
        device_class="opening",
        manufacturer="BTicino",
        model="Dry Contact",
        gateway=handler,
    )
    contact_ent.hass = hass
    await contact_ent.async_removed_from_registry()
    assert entry.options[CONF_INVERTED_BINARY_SENSORS] == {"25-39": True}
    # Removing the last remaining inverted sensor drops CONF_INVERTED_BINARY_SENSORS entirely
    contact_39 = binary_sensor_mod.MyHOMEDryContact(
        hass=hass,
        name="Contact 39",
        entity_name=None,
        device_id="39",
        who="25",
        where="39",
        inverted=True,
        device_class="opening",
        manufacturer="BTicino",
        model="Dry Contact",
        gateway=handler,
    )
    contact_39.hass = hass
    await contact_39.async_removed_from_registry()
    assert CONF_INVERTED_BINARY_SENSORS not in entry.options

    # ── M1: prune_entity() on non-unified #0#2 central keeps separate Zone 2 companions & device ──
    z2_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-2")},
        name="Zone 2",
    )
    cu2_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#2")},
        name="Central Unit #0#2",
    )
    cu2_reg = ent_reg.async_get_or_create(
        "climate", DOMAIN, f"{MAC}-4-#0#2", config_entry=entry, device_id=cu2_dev.id
    )
    z2_temp = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{MAC}-4-2-temperature", config_entry=entry, device_id=z2_dev.id
    )
    z2_hum = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{MAC}-4-2-humidity", config_entry=entry, device_id=z2_dev.id
    )
    z2_out = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{MAC}-4-2#1-output-level", config_entry=entry, device_id=z2_dev.id
    )
    prune_entity(hass, ent_reg, cu2_reg, entry.entry_id)
    assert ent_reg.async_get(cu2_reg.entity_id) is None
    assert dev_reg.async_get(cu2_dev.id) is None
    # Separate Zone 2 companions and device stay completely intact (#995 Dormant Skip safe)
    assert ent_reg.async_get(z2_temp.entity_id) is not None
    assert ent_reg.async_get(z2_hum.entity_id) is not None
    assert ent_reg.async_get(z2_out.entity_id) is not None
    assert dev_reg.async_get(z2_dev.id) is not None

    # ── M7: Symbolic hyphenated registry key pruned when configured bus where is ignored ──
    gate_reg = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-gate-31-opening",
        config_entry=entry,
        original_device_class="opening",
    )
    entry.runtime_data.platforms["binary_sensor"] = {
        "gate-31": {"who": 25, "where": "32", "name": "Gate"}
    }
    disc = PlatformDiscovery(
        hass,
        entry,
        lambda _ents: None,
        platform="binary_sensor",
        who="25",
        event_type=object,
        build=lambda ctx: None,  # type: ignore[arg-type,return-value]
        registry_address=lambda e: Address("gate-31") if e.entity_id == gate_reg.entity_id else None,
    )
    assert disc.restore() == []
    assert ent_reg.async_get(gate_reg.entity_id) is None

    # ── M9: Legacy "2-21" option key & uppercase MAC cover keeps -min_position_delta in number.py ──
    assert _is_stored_advanced_cover(entry, "21") is True
    assert _is_stored_advanced_cover(entry, "2-21") is True
    cov_upper_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-2-21")},
        name="Cover 21",
    )
    ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{MAC.upper()}-2-21", config_entry=entry, device_id=cov_upper_dev.id
    )
    delta_reg = ent_reg.async_get_or_create(
        "number", DOMAIN, f"{MAC}-2-21-min_position_delta", config_entry=entry, device_id=cov_upper_dev.id
    )
    added_nums: list = []
    assert await number_mod.async_setup_entry(hass, entry, added_nums.extend) is True
    assert any(getattr(n, "unique_id", None) == f"{MAC}-2-21-min_position_delta" for n in added_nums)
    assert ent_reg.async_get(delta_reg.entity_id) is not None

    # ── M10: Non-actuator WHO=1 entity never touches WHO=1 light actuator lock/unlock buttons ──
    light_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-04")},
        name="Light 04",
    )
    btn_dis_04 = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-1-04-disable", config_entry=entry, device_id=light_dev.id
    )
    btn_en_04 = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{MAC}-1-04-enable", config_entry=entry, device_id=light_dev.id
    )
    fake_motion = SimpleNamespace(
        hass=hass,
        _gateway_handler=handler,
        registry_entry=None,
        _platform="binary_sensor",
        _who="1",
        _device_id="04",
        unique_id=f"{MAC}-1-04-motion",
        entity_id="binary_sensor.motion_04",
    )
    prune_companions_for_removed_entity(fake_motion)
    assert ent_reg.async_get(btn_dis_04.entity_id) is not None
    assert ent_reg.async_get(btn_en_04.entity_id) is not None

    # ── M8 + M11: Real HA ent_reg.async_remove() on DISABLED & ENABLED entities + dev_reg.async_remove_device() ──
    from homeassistant.config_entries import ConfigEntryState

    entry.mock_state(hass, ConfigEntryState.LOADED)
    unsub = install_removed_entity_companion_pruner(hass, entry)
    try:
        # 1. Disabled light deletion prunes its -disable/-enable buttons and now-empty device
        dis_light_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{MAC}-1-77")},
            name="Disabled Light 77",
        )
        dis_light_reg = ent_reg.async_get_or_create(
            "light",
            DOMAIN,
            f"{MAC}-1-77",
            config_entry=entry,
            device_id=dis_light_dev.id,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        dis_light_dis = ent_reg.async_get_or_create(
            "button", DOMAIN, f"{MAC}-1-77-disable", config_entry=entry, device_id=dis_light_dev.id
        )
        dis_light_en = ent_reg.async_get_or_create(
            "button", DOMAIN, f"{MAC}-1-77-enable", config_entry=entry, device_id=dis_light_dev.id
        )
        await hass.async_block_till_done()

        # Rename disabled light first to verify "update" tracking before "remove"
        ent_reg.async_update_entity(dis_light_reg.entity_id, new_entity_id="light.renamed_disabled_77")
        await hass.async_block_till_done()
        ent_reg.async_remove("light.renamed_disabled_77")
        await hass.async_block_till_done()

        assert ent_reg.async_get(dis_light_dis.entity_id) is None
        assert ent_reg.async_get(dis_light_en.entity_id) is None
        assert dev_reg.async_get(dis_light_dev.id) is None

        # 2. Deleting a -invert companion switch does NOT touch its parent binary_sensor
        bs_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{MAC}-25-35")},
            name="Contact 35",
        )
        bs_reg = ent_reg.async_get_or_create(
            "binary_sensor", DOMAIN, f"{MAC}-25-35-opening", config_entry=entry, device_id=bs_dev.id
        )
        bs_inv = ent_reg.async_get_or_create(
            "switch", DOMAIN, f"{MAC}-25-35-invert", config_entry=entry, device_id=bs_dev.id
        )
        await hass.async_block_till_done()
        ent_reg.async_remove(bs_inv.entity_id)
        await hass.async_block_till_done()
        assert ent_reg.async_get(bs_reg.entity_id) is not None

        # 3. Deleting a disabled cover prunes -disable/-enable/-calibrate/-min_position_delta and device
        dis_cov_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{MAC}-2-88")},
            name="Disabled Cover 88",
        )
        dis_cov_reg = ent_reg.async_get_or_create(
            "cover",
            DOMAIN,
            f"{MAC}-2-88",
            config_entry=entry,
            device_id=dis_cov_dev.id,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        dis_cov_dis = ent_reg.async_get_or_create(
            "button", DOMAIN, f"{MAC}-2-88-disable", config_entry=entry, device_id=dis_cov_dev.id
        )
        dis_cov_cal = ent_reg.async_get_or_create(
            "button", DOMAIN, f"{MAC}-2-88-calibrate", config_entry=entry, device_id=dis_cov_dev.id
        )
        dis_cov_num = ent_reg.async_get_or_create(
            "number", DOMAIN, f"{MAC}-2-88-min_position_delta", config_entry=entry, device_id=dis_cov_dev.id
        )
        await hass.async_block_till_done()
        ent_reg.async_remove(dis_cov_reg.entity_id)
        await hass.async_block_till_done()
        assert ent_reg.async_get(dis_cov_dis.entity_id) is None
        assert ent_reg.async_get(dis_cov_cal.entity_id) is None
        assert ent_reg.async_get(dis_cov_num.entity_id) is None
        assert dev_reg.async_get(dis_cov_dev.id) is None

        # 4. Real dev_reg.async_remove_device() cleans up device + all entities cleanly
        rem_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{MAC}-1-78")},
            name="Light 78",
        )
        rem_light = ent_reg.async_get_or_create(
            "light", DOMAIN, f"{MAC}-1-78", config_entry=entry, device_id=rem_dev.id
        )
        rem_btn = ent_reg.async_get_or_create(
            "button", DOMAIN, f"{MAC}-1-78-disable", config_entry=entry, device_id=rem_dev.id
        )
        await hass.async_block_till_done()
        dev_reg.async_remove_device(rem_dev.id)
        await hass.async_block_till_done()
        assert ent_reg.async_get(rem_light.entity_id) is None
        assert ent_reg.async_get(rem_btn.entity_id) is None
        assert dev_reg.async_get(rem_dev.id) is None

        # 5. Real HA EntityPlatform enabled cover + install_removed_entity_companion_pruner on the SAME ConfigEntry
        from datetime import timedelta

        from homeassistant.helpers.entity_platform import EntityPlatform

        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_ADVANCED_COVERS: {"2-91": True}},
        )
        ep = EntityPlatform(
            hass=hass,
            logger=binary_sensor_mod.LOGGER,
            domain="cover",
            platform_name=DOMAIN,
            platform=None,
            scan_interval=timedelta(seconds=30),
            entity_namespace=None,
        )
        ep.config_entry = entry
        cov_ep = MyHOMECover(
            hass=hass,
            name="Cover 91",
            entity_name=None,
            device_id="91",
            who="2",
            where="91",
            interface=None,
            device_class=None,
            manufacturer="BTicino",
            model="F401",
            gateway=handler,
            advanced=True,
        )
        await ep.async_add_entities([cov_ep])
        await hass.async_block_till_done()
        assert cov_ep.registry_entry is not None
        cov_ep_dev_id = cov_ep.registry_entry.device_id
        cov_ep_btn = ent_reg.async_get_or_create(
            "button",
            DOMAIN,
            f"{MAC}-2-91-disable",
            config_entry=entry,
            device_id=cov_ep_dev_id,
        )
        cov_ep_num = ent_reg.async_get_or_create(
            "number",
            DOMAIN,
            f"{MAC}-2-91-min_position_delta",
            config_entry=entry,
            device_id=cov_ep_dev_id,
        )
        await hass.async_block_till_done()
        ent_reg.async_remove(cov_ep.entity_id)
        await hass.async_block_till_done()
        assert ent_reg.async_get(cov_ep.entity_id) is None
        assert ent_reg.async_get(cov_ep_btn.entity_id) is None
        assert ent_reg.async_get(cov_ep_num.entity_id) is None
        if cov_ep_dev_id is not None:
            assert dev_reg.async_get(cov_ep_dev_id) is None
        assert CONF_ADVANCED_COVERS not in entry.options

        # 6. Listener defensive guards: malformed event, unknown action, deleted_entities fallback, and unloaded entry
        hass.bus.async_fire(er.EVENT_ENTITY_REGISTRY_UPDATED, {"action": "remove"})
        hass.bus.async_fire(er.EVENT_ENTITY_REGISTRY_UPDATED, {"action": "noop", "entity_id": "light.x"})
        # deleted_entities fallback when an entry was removed without being in `tracked`
        fb_light = ent_reg.async_get_or_create("light", DOMAIN, f"{MAC}-1-79", config_entry=entry)
        fb_btn = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-79-disable", config_entry=entry)
        ent_reg.async_remove(fb_light.entity_id)
        # Re-create companion and replay a remove event with `tracked` empty so deleted_entities fallback runs
        fb_btn2 = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-79-disable", config_entry=entry)
        hass.bus.async_fire(
            er.EVENT_ENTITY_REGISTRY_UPDATED, {"action": "remove", "entity_id": fb_light.entity_id}
        )
        await hass.async_block_till_done()
        assert ent_reg.async_get(fb_btn.entity_id) is None
        assert ent_reg.async_get(fb_btn2.entity_id) is None

        # Unloaded entry (runtime_data is None) skips companion pruning cleanly
        unloaded_light = ent_reg.async_get_or_create("light", DOMAIN, f"{MAC}-1-80", config_entry=entry)
        unloaded_btn = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-80-disable", config_entry=entry)
        await hass.async_block_till_done()
        saved_runtime = entry.runtime_data
        entry.runtime_data = None
        try:
            ent_reg.async_remove(unloaded_light.entity_id)
            await hass.async_block_till_done()
            assert ent_reg.async_get(unloaded_btn.entity_id) is not None
        finally:
            entry.runtime_data = saved_runtime
    finally:
        unsub()


async def test_pr1033_review_6113356154_major_and_minor_regressions(
    hass: HomeAssistant,
) -> None:
    """Cover PR #1033 review #6113356154 Major findings #2-#5 and Minor items A, D, E."""
    from types import SimpleNamespace

    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import issue_registry as ir

    from custom_components.myhome import button as button_mod
    from custom_components.myhome import switch as switch_mod
    from custom_components.myhome.const import (
        CONF_ADVANCED_COVERS,
        CONF_COVER_MIN_POSITION_DELTAS,
        CONF_COVER_TRAVEL_TIMES,
        CONF_IGNORED_ADDRESSES,
        CONF_INVERTED_BINARY_SENSORS,
    )
    from custom_components.myhome.cover import (
        _is_stored_advanced_cover,
        cleanup_removed_cover_state,
        resolve_cover_min_position_delta,
    )
    from custom_components.myhome.device_health import Fault, FaultKind, fault_issue_id
    from custom_components.myhome.discovery import (
        Address,
        PlatformDiscovery,
        config_for,
        install_removed_entity_companion_pruner,
        prune_entity,
    )
    from custom_components.myhome.ignored import (
        parse_ignored_addresses,
        validate_ignored_addresses,
    )
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        ISSUE_COVER_LEGACY_CUTOFF,
        async_create_cover_cutoff_issue,
        async_sync_legacy_cover_cutoff_issues,
    )

    compact_mac = MAC.replace(":", "")

    # ── Minor E: ignored.py _dedupe_canonical_pairs prefers canonical spellings & handles WHO=25 ──
    assert validate_ignored_addresses("25/301, 25/31") == (["25/31"], True)
    assert validate_ignored_addresses("25/301#4#1, 25/31#4#01") == (["25/31#4#01"], True)
    assert parse_ignored_addresses("1/0004, 1/04") == ["1/04"]
    assert parse_ignored_addresses("1/074, 1/74") == ["1/74"]
    assert parse_ignored_addresses("1/0004#4#1, 1/04#4#01") == ["1/04#4#01"]

    # ── Major 3: classify_binary_sensor_registry_entry avoids -9-/-25- hijack & rejects foreign MACs ──
    pir_9 = SimpleNamespace(unique_id=f"{MAC}-pir-9-motion", original_device_class="motion")
    pir_25 = SimpleNamespace(unique_id=f"{MAC}-pir-25-motion", original_device_class="motion")
    zone_9_door = SimpleNamespace(unique_id=f"{MAC}-zone-9-door-door", original_device_class="door")
    foreign_colon = SimpleNamespace(unique_id="ff:ff:ff:ff:ff:ff-1-04-motion", original_device_class="motion")
    foreign_hyphen = SimpleNamespace(unique_id="ff-ff-ff-ff-ff-ff-25-31-opening", original_device_class="opening")
    foreign_compact = SimpleNamespace(unique_id="ffffffffffff-1-04-motion", original_device_class="motion")
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(pir_9, MAC, MAC) == ("1", "pir-9")
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(pir_25, MAC, MAC) == ("1", "pir-25")
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(zone_9_door, MAC, MAC) == ("25", "zone-9-door")
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(foreign_colon, MAC, MAC) is None
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(foreign_hyphen, MAC, MAC) is None
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(foreign_compact, MAC, MAC) is None
    # Non-WHO symbolic hyphenated keys stay unsplit in _spellings
    assert binary_sensor_mod._spellings("zone-9-siren") == ["zone-9-siren"]

    # ── Major 4: symbolic hyphenated keys (no false delete, routed symbolic, {who}-{symbolic}) ──
    # 1. config_for never strips symbolic prefix "gate-" from "gate-31" into "31"
    configured_no_collision = {
        "31": {"who": 25, "where": "31", "name": "Other 31"},
        "25-31": {"who": 25, "where": "31", "name": "Other 31"},
        "32": {"who": 25, "where": "32", "name": "Gate 32"},
        "25-32": {"who": 25, "where": "32", "name": "Gate 32"},
    }
    assert config_for(configured_no_collision, Address("gate-31")) == {}
    assert config_for(configured_no_collision, Address("25-31"))["name"] == "Other 31"
    assert config_for({"13#4#03": {"where": "13", "bus_interface": "03"}}, Address("1-13", "3"))["where"] == "13"

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.101",
            CONF_PORT: 20000,
            CONF_PASSWORD: "secret",
            CONF_MAC: MAC,
            CONF_NAME: "F461-R611",
        },
        options={
            CONF_IGNORED_ADDRESSES: ["25/31", "25/32#4#01", "1/04", "9/2", "2/66"],
            CONF_ADVANCED_COVERS: {"0004": True, "2-44": True, "21": True},
            CONF_COVER_MIN_POSITION_DELTAS: {"2-34": 4, "0004": 3, "44": 2},
            CONF_COVER_TRAVEL_TIMES: {"44": {"down": 61.0, "up": 61.0, "source": "calibrated"}},
            CONF_INVERTED_BINARY_SENSORS: {"25-31": True, "25-301": True, "9-1": True, "25-39": True},
        },
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    handler.send = AsyncMock()
    handler.send_status_request = AsyncMock()
    entry.runtime_data = MyHOMERuntimeData(gateway=handler)

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    iss_reg = ir.async_get(hass)

    # 4a. False deletion guard: gate-31 (unrelated to 25/31) must survive when 25/31 is ignored;
    #     also verify exact key "gate-31" beats "25-gate-31" when both exist, and who-prefixed fallback works.
    gate31_safe = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-gate-31-opening", config_entry=entry, original_device_class="opening"
    )
    solo_prefixed = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-solo-opening", config_entry=entry, original_device_class="opening"
    )
    entry.runtime_data.platforms["binary_sensor"] = {
        **configured_no_collision,
        "25-solo": {"who": 25, "where": "31", "name": "Ignored Solo"},
    }
    disc_bs25 = PlatformDiscovery(
        hass,
        entry,
        lambda _e: None,
        platform="binary_sensor",
        who="25",
        event_type=object,
        build=lambda ctx: SimpleNamespace(
            unique_id=ctx.registry_entry.unique_id,
            async_on_remove=lambda _cb: None,
            handle_event=lambda _m: None,
        ),  # type: ignore[arg-type,return-value]
        registry_address=lambda e: (
            Address("gate-31")
            if e.entity_id == gate31_safe.entity_id
            else Address("solo")
            if e.entity_id == solo_prefixed.entity_id
            else None
        ),
    )
    restored_safe = disc_bs25.restore()
    assert len(restored_safe) == 1
    assert ent_reg.async_get(gate31_safe.entity_id) is not None
    assert ent_reg.async_get(solo_prefixed.entity_id) is None
    ent_reg.async_remove(gate31_safe.entity_id)

    # 4b. Routed symbolic key + {who}-{symbolic} keys (1-hall, 25-gate, 9-siren, 25-gate-31, 25-gate-31#4#01)
    #     are matched by PlatformDiscovery.restore() and pruned when their configured bus WHERE is ignored,
    #     while #408 local-bus entry never leaks onto a routed F422 address.
    routed_sym = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-gate-31#4#01-opening", config_entry=entry, original_device_class="opening"
    )
    routed_local_iso = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-local-gate#4#01-opening", config_entry=entry, original_device_class="opening"
    )
    who_sym_25 = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-25-gate-31-opening", config_entry=entry, original_device_class="opening"
    )
    who_sym_25_routed = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-25-gate-31#4#01-opening", config_entry=entry, original_device_class="opening"
    )
    who_sym_1 = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-1-hall-motion", config_entry=entry, original_device_class="motion"
    )
    who_sym_9 = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-9-siren", config_entry=entry
    )
    # Also test switch.py symmetry for routed symbolic key & 9-siren (non-ignored 25/35#4#01 & 9/3)
    routed_sym_keep = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-porch-35#4#01-opening", config_entry=entry, original_device_class="opening"
    )
    siren_keep = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{MAC}-9-bell", config_entry=entry
    )
    entry.runtime_data.platforms["binary_sensor"] = {
        "gate-31": {"who": 25, "where": "32#4#01", "name": "Routed Gate"},
        "local-gate": {"who": 25, "where": "31", "name": "Local Gate"},
        "25-gate-31": {"who": 25, "where": "31", "name": "Prefixed Gate"},
        "25-gate-31#4#01": {"who": 25, "where": "32#4#01", "name": "Prefixed Routed Gate"},
        "1-hall": {"who": 1, "where": "04", "name": "Hall PIR", "device_class": "motion"},
        "9-siren": {"who": 9, "where": "2", "name": "Siren Aux"},
        "porch-35": {"who": 25, "where": "35#4#01", "name": "Porch Contact"},
        "9-bell": {"who": 9, "where": "3", "name": "Bell Aux"},
    }
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(
        who_sym_25, MAC, MAC, configured=entry.runtime_data.platforms["binary_sensor"]
    ) == ("25", "25-gate-31")
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(
        who_sym_1, MAC, MAC, configured=entry.runtime_data.platforms["binary_sensor"]
    ) == ("1", "1-hall")
    assert binary_sensor_mod.classify_binary_sensor_registry_entry(
        who_sym_9, MAC, MAC, configured=entry.runtime_data.platforms["binary_sensor"]
    ) == ("9", "9-siren")

    added_bs: list = []
    assert await binary_sensor_mod.async_setup_entry(hass, entry, added_bs.extend) is True
    assert ent_reg.async_get(routed_sym.entity_id) is None
    assert ent_reg.async_get(who_sym_25.entity_id) is None
    assert ent_reg.async_get(who_sym_25_routed.entity_id) is None
    assert ent_reg.async_get(who_sym_1.entity_id) is None
    assert ent_reg.async_get(who_sym_9.entity_id) is None
    # #408: local-gate (interface=None) did NOT falsely match routed local-gate#4#01
    assert ent_reg.async_get(routed_local_iso.entity_id) is not None
    assert ent_reg.async_get(routed_sym_keep.entity_id) is not None
    assert ent_reg.async_get(siren_keep.entity_id) is not None

    # switch.py symmetry for routed symbolic contact & 9-bell
    entry.runtime_data.platforms.setdefault("switch", {})
    added_sw: list = []
    assert await switch_mod.async_setup_entry(hass, entry, added_sw.extend) is True
    assert any(getattr(s, "_where", "") == "35#4#01" and getattr(s, "_who", "") == "25" for s in added_sw)
    assert any(getattr(s, "_who", "") == "9" and getattr(s, "_where", "") == "3" for s in added_sw)
    ent_reg.async_remove(routed_local_iso.entity_id)
    ent_reg.async_remove(routed_sym_keep.entity_id)
    ent_reg.async_remove(siren_keep.entity_id)

    # ── Minor A: cover option-key symmetries, number.py WHO-less/0004/compact MAC, button.py parse_unique_id ──
    assert _is_stored_advanced_cover(entry, "04") is True
    assert _is_stored_advanced_cover(entry, "0004") is True
    assert resolve_cover_min_position_delta(entry, "34") == 4
    assert resolve_cover_min_position_delta(entry, "2-34") == 4
    assert resolve_cover_min_position_delta(entry, "04") == 3
    assert resolve_cover_min_position_delta(entry, "0004") == 3

    # WHO-less cover {MAC}-21, legacy 0004 cover + YAML 04 dedupe, compact-MAC orphan pruning, foreign-MAC keep
    cov_wholess = ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-21", config_entry=entry)
    cov_0004 = ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-2-0004", config_entry=entry)
    orphan_compact_num = ent_reg.async_get_or_create(
        "number", DOMAIN, f"{compact_mac}-2-99-min_position_delta", config_entry=entry
    )
    foreign_num = ent_reg.async_get_or_create(
        "number", DOMAIN, "ff:ff:ff:ff:ff:ff-2-99-min_position_delta", config_entry=entry
    )
    entry.runtime_data.platforms["cover"] = {"04": {"who": "2", "where": "04", "name": "Cover 04"}}
    added_nums: list = []
    assert await number_mod.async_setup_entry(hass, entry, added_nums.extend) is True
    num_uids = [getattr(n, "unique_id", None) for n in added_nums]
    assert f"{MAC}-2-21-min_position_delta" in num_uids
    assert f"{MAC}-2-0004-min_position_delta" in num_uids
    assert f"{MAC}-2-04-min_position_delta" not in num_uids  # deduped across 0004 <-> 04
    assert ent_reg.async_get(orphan_compact_num.entity_id) is None
    assert ent_reg.async_get(foreign_num.entity_id) is not None
    ent_reg.async_remove(cov_wholess.entity_id)
    ent_reg.async_remove(cov_0004.entity_id)
    ent_reg.async_remove(foreign_num.entity_id)
    entry.runtime_data.platforms["cover"] = {}

    # button.py: uppercase & compact MACs handled symmetrically in creation and ignored startup pruning
    entry.runtime_data.platforms.setdefault("button", {})
    upper_light = ent_reg.async_get_or_create("light", DOMAIN, f"{MAC.upper()}-1-55", config_entry=entry)
    compact_ign_btn = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{compact_mac}-2-66-disable", config_entry=entry
    )
    upper_ign_cal = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{MAC.upper()}-2-66-calibrate", config_entry=entry
    )
    foreign_ign_btn = ent_reg.async_get_or_create(
        "button", DOMAIN, "ff:ff:ff:ff:ff:ff-2-66-disable", config_entry=entry
    )
    added_btns: list = []
    assert await button_mod.async_setup_entry(hass, entry, added_btns.extend) is True
    assert any(getattr(b, "unique_id", None) == f"{MAC}-1-55-disable" for b in added_btns)
    assert ent_reg.async_get(compact_ign_btn.entity_id) is None
    assert ent_reg.async_get(upper_ign_cal.entity_id) is None
    assert ent_reg.async_get(foreign_ign_btn.entity_id) is not None
    ent_reg.async_remove(upper_light.entity_id)
    ent_reg.async_remove(foreign_ign_btn.entity_id)

    # ── Major 5 (#1): pruning duplicate cover preserves surviving sibling's -min_position_delta & options ──
    sib_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-2-21")}, name="Cover 21"
    )
    canon_cov = ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-2-21", config_entry=entry, device_id=sib_dev.id)
    dup_cov = ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC.upper()}-2-21", config_entry=entry, device_id=sib_dev.id)
    sib_dis = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-21-disable", config_entry=entry, device_id=sib_dev.id)
    sib_num = ent_reg.async_get_or_create("number", DOMAIN, f"{MAC}-2-21-min_position_delta", config_entry=entry, device_id=sib_dev.id)
    prune_entity(hass, ent_reg, dup_cov, entry.entry_id)
    assert ent_reg.async_get(canon_cov.entity_id) is not None
    assert ent_reg.async_get(sib_dis.entity_id) is not None
    assert ent_reg.async_get(sib_num.entity_id) is not None
    assert dev_reg.async_get(sib_dev.id) is not None

    # ── Minor D: _kept_by_sibling_actuator runtime.platforms fallback limited to SETUP_IN_PROGRESS ──
    entry.runtime_data.platforms["switch"] = {"1-56": {"who": "1", "where": "56", "name": "Relay 56"}}
    l56_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-1-56")}, name="Actuator 56"
    )
    l56_a = ent_reg.async_get_or_create("light", DOMAIN, f"{MAC}-1-56", config_entry=entry, device_id=l56_dev.id)
    l56_btn = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-56-disable", config_entry=entry, device_id=l56_dev.id)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    prune_entity(hass, ent_reg, l56_a, entry.entry_id)
    assert ent_reg.async_get(l56_btn.entity_id) is not None  # kept during SETUP_IN_PROGRESS
    # Once LOADED, stale YAML entry must NOT block pruning when light is deleted
    l56_b = ent_reg.async_get_or_create("light", DOMAIN, f"{MAC}-1-56", config_entry=entry, device_id=l56_dev.id)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    prune_entity(hass, ent_reg, l56_b, entry.entry_id)
    assert ent_reg.async_get(l56_btn.entity_id) is None
    entry.runtime_data.platforms["switch"] = {}

    # ── Major 2 + Major 5 (#2) + Minor D (LOADED guard & deviceless binary_sensor) ──
    unsub = install_removed_entity_companion_pruner(hass, entry)
    try:
        # Major 2 (#1): deleting a DISABLED cover cleans CONF_ADVANCED_COVERS, CONF_COVER_MIN_POSITION_DELTAS,
        # CONF_COVER_TRAVEL_TIMES, cover cutoff & legacy cutoff repair issues, and fault issues
        cov44_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{MAC}-2-44")}, name="Disabled Cover 44"
        )
        cov44_reg = ent_reg.async_get_or_create(
            "cover",
            DOMAIN,
            f"{MAC}-2-44",
            config_entry=entry,
            device_id=cov44_dev.id,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        cov44_num = ent_reg.async_get_or_create(
            "number", DOMAIN, f"{MAC}-2-44-min_position_delta", config_entry=entry, device_id=cov44_dev.id
        )
        async_create_cover_cutoff_issue(
            hass, entry.entry_id, "44", cov44_reg.entity_id, "Disabled Cover 44", limit_seconds=60.0, elapsed_seconds=61.0
        )
        async_sync_legacy_cover_cutoff_issues(
            hass,
            entry.entry_id,
            [{"device_id": "44", "entity_id": cov44_reg.entity_id, "name": "Disabled Cover 44", "down": 61.0, "up": 61.0}],
        )
        assert iss_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_44") is not None
        assert iss_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_44") is not None
        await hass.async_block_till_done()

        ent_reg.async_remove(cov44_reg.entity_id)
        await hass.async_block_till_done()
        assert ent_reg.async_get(cov44_num.entity_id) is None
        assert dev_reg.async_get(cov44_dev.id) is None
        assert "2-44" not in entry.options.get(CONF_ADVANCED_COVERS, {})
        assert "44" not in entry.options.get(CONF_COVER_MIN_POSITION_DELTAS, {})
        assert CONF_COVER_TRAVEL_TIMES not in entry.options
        assert iss_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_44") is None
        assert iss_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_44") is None

        # Cleanup cutoff issue under unprefixed dev_str & canonical 04 when deleting 0004
        async_create_cover_cutoff_issue(
            hass, entry.entry_id, "04", "cover.c04", "Cover 04", limit_seconds=60.0, elapsed_seconds=61.0
        )
        cleanup_removed_cover_state(hass, entry, "2-0004")
        assert iss_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_04") is None
        assert "0004" not in entry.options.get(CONF_ADVANCED_COVERS, {})
        assert "0004" not in entry.options.get(CONF_COVER_MIN_POSITION_DELTAS, {})

        # Major 2 (#2) + Minor D (deviceless binary_sensor): deleting disabled dry contact & aux cleans
        # CONF_INVERTED_BINARY_SENSORS and deviceless -invert switch (both {uid}-invert & {mac}-{who}-{dev}-invert)
        dis_contact = ent_reg.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"{MAC}-25-31-opening",
            config_entry=entry,
            original_device_class="opening",
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        deviceless_inv_exact = ent_reg.async_get_or_create(
            "switch", DOMAIN, f"{MAC}-25-31-opening-invert", config_entry=entry
        )
        deviceless_inv_std = ent_reg.async_get_or_create(
            "switch", DOMAIN, f"{MAC}-25-31-invert", config_entry=entry
        )
        dis_aux = ent_reg.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"{MAC}-9-1",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        dis_aux_inv = ent_reg.async_get_or_create(
            "switch", DOMAIN, f"{MAC}-9-1-invert", config_entry=entry
        )
        await hass.async_block_till_done()
        ent_reg.async_remove(dis_contact.entity_id)
        ent_reg.async_remove(dis_aux.entity_id)
        await hass.async_block_till_done()
        assert ent_reg.async_get(deviceless_inv_exact.entity_id) is None
        assert ent_reg.async_get(deviceless_inv_std.entity_id) is None
        assert ent_reg.async_get(dis_aux_inv.entity_id) is None
        assert entry.options.get(CONF_INVERTED_BINARY_SENSORS) == {"25-39": True}

        # Major 2 (#3): disable-then-delete & disabled-after-restart clear device_fault issues across domains
        health = handler.device_health
        # a) Light faulted, registered owner, disabled then deleted -> clears fault
        f_light = ent_reg.async_get_or_create(
            "light", DOMAIN, f"{MAC}-1-74", config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER
        )
        health.report(Fault(1, "74", FaultKind.UNMAPPED_STATUS, "99"), device="Light 74")
        health.name_address(1, "74", "Light 74", owner=f"{MAC}-1-74")
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.UNMAPPED_STATUS, 1, "74")) is not None
        # b) Climate zone & central unit (#0 configured as 0) disabled then deleted -> clears faults
        f_zone = ent_reg.async_get_or_create(
            "climate", DOMAIN, f"{MAC}-4-7", config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER
        )
        health.report(Fault(4, "7", FaultKind.UNRESPONSIVE), device="Zone 7")
        f_cu = ent_reg.async_get_or_create(
            "climate", DOMAIN, f"{MAC}-4-0", config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER
        )
        health.report(Fault(4, "#0", FaultKind.CENTRAL_BATTERY_FAULT, "31"), device="Central")
        # c) Non-companion domain (sensor) owning a faulted address -> forget_owner clears it on disabled delete
        f_sens = ent_reg.async_get_or_create(
            "sensor", DOMAIN, f"{MAC}-1-75-illuminance", config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER
        )
        health.report(Fault(1, "75", FaultKind.UNMAPPED_STATUS, "99"), device="Sensor 75")
        health.name_address(1, "75", "Sensor 75", owner=f"{MAC}-1-75-illuminance")
        await hass.async_block_till_done()

        ent_reg.async_remove(f_light.entity_id)
        ent_reg.async_remove(f_zone.entity_id)
        ent_reg.async_remove(f_cu.entity_id)
        ent_reg.async_remove(f_sens.entity_id)
        await hass.async_block_till_done()
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.UNMAPPED_STATUS, 1, "74")) is None
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.UNRESPONSIVE, 4, "7")) is None
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.CENTRAL_BATTERY_FAULT, 4, "#0")) is None
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.UNMAPPED_STATUS, 1, "75")) is None

        # Major 5 (#2): cross-integration deleted_entities scan must NOT delete active MyHOME companions
        old_blind = ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC.upper()}-2-22", config_entry=entry)
        ent_reg.async_update_entity(old_blind.entity_id, new_entity_id="cover.recycled_blind")
        await hass.async_block_till_done()
        # First delete old uppercase-MAC cover.recycled_blind (creates historical MyHOME DeletedRegistryEntry)
        ent_reg.async_remove("cover.recycled_blind")
        await hass.async_block_till_done()
        # Active canonical MyHOME cover + companion live under cover.myhome_blind_22 while another integration
        # reuses cover.recycled_blind
        active_cov = ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-2-22", config_entry=entry, suggested_object_id="myhome_blind_22")
        active_num = ent_reg.async_get_or_create("number", DOMAIN, f"{MAC}-2-22-min_position_delta", config_entry=entry)
        other_entry = MockConfigEntry(domain="other_integration", data={}, unique_id="other-1")
        other_entry.add_to_hass(hass)
        other_blind = ent_reg.async_get_or_create(
            "cover", "other_integration", "other-blind-1", config_entry=other_entry, suggested_object_id="recycled_blind"
        )
        assert other_blind.entity_id == "cover.recycled_blind"
        await hass.async_block_till_done()
        # Deleting the OTHER integration's cover.recycled_blind must NOT match MyHOME's stale DeletedRegistryEntry
        ent_reg.async_remove("cover.recycled_blind")
        await hass.async_block_till_done()
        assert ent_reg.async_get(active_cov.entity_id) is not None
        assert ent_reg.async_get(active_num.entity_id) is not None

        # Minor D: FAILED_UNLOAD state blocks _on_entity_registry_updated from pruning or updating entry
        fu_light = ent_reg.async_get_or_create("light", DOMAIN, f"{MAC}-1-81", config_entry=entry)
        fu_btn = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-1-81-disable", config_entry=entry)
        await hass.async_block_till_done()
        entry.mock_state(hass, ConfigEntryState.FAILED_UNLOAD)
        ent_reg.async_remove(fu_light.entity_id)
        await hass.async_block_till_done()
        assert ent_reg.async_get(fu_btn.entity_id) is not None

        # Extra defensive & edge-case coverage across helpers:
        # - cleanup helpers no-op on missing entry/hass
        cleanup_removed_cover_state(hass, None, "21")
        binary_sensor_mod.cleanup_removed_binary_sensor_options(hass, None, "25", "31")
        # - _routed_symbolic_config: unrouted, WHO-stripped symbolic fallback, wrong-WHO skip
        from custom_components.myhome.discovery import (
            _cleanup_removed_entity_state,
            _climate_health_where,
            _routed_symbolic_config,
        )

        assert _routed_symbolic_config({"gate": {"who": 25, "where": "32"}}, Address("gate"), "25") == {}
        assert (
            _routed_symbolic_config(
                {"gate-31": {"who": 25, "where": "32#4#01"}}, Address("25-gate-31", "01"), "25"
            )["where"]
            == "32#4#01"
        )
        assert (
            _routed_symbolic_config(
                {"gate-31": {"who": 1, "where": "04#4#01"}}, Address("gate-31", "01"), "25"
            )
            == {}
        )
        # - _climate_health_where on empty/non-WHO4 and 4-zone central #0#1
        assert _climate_health_where("", {MAC}) == ""
        assert _climate_health_where(f"{MAC}-4-#0#1", {MAC}) == "#0#1"
        # - _cleanup_removed_entity_state on missing entry & disabled routed WHO=1 motion sensor
        _cleanup_removed_entity_state(
            hass,
            ent_reg,
            SimpleNamespace(domain="light", unique_id=f"{MAC}-1-90", entity_id="light.x"),
            "nonexistent-entry-id",
            kept_by_sibling=False,
            has_sibling_bs=False,
        )
        entry.mock_state(hass, ConfigEntryState.LOADED)
        entry.runtime_data.platforms["binary_sensor"] = {
            "hall-04": {"who": 1, "where": "04#4#01", "name": "Routed Hall PIR", "device_class": "motion"}
        }
        f_pir = ent_reg.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"{MAC}-hall-04#4#01-motion",
            config_entry=entry,
            original_device_class="motion",
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        health.report(Fault(1, "04#4#01", FaultKind.UNMAPPED_STATUS, "99"), device="Routed Hall PIR")
        await hass.async_block_till_done()
        ent_reg.async_remove(f_pir.entity_id)
        await hass.async_block_till_done()
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.UNMAPPED_STATUS, 1, "04#4#01")) is None
        # - button.py _registered_id with WHO-less cover & non-DOMAIN entry on same config_entry
        wholess_reg = ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-29", config_entry=entry)
        other_plat_reg = ent_reg.async_get_or_create("button", "other_platform", "other-uid", config_entry=entry)
        assert await button_mod.async_setup_entry(hass, entry, lambda _e: None) is True
        ent_reg.async_remove(wholess_reg.entity_id)
        ent_reg.async_remove(other_plat_reg.entity_id)

        # - Disabled WHO=1 impulse cover and disabled WHO=4 thermo switch clear exact WHO health faults
        imp_cov = ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{MAC}-1-12", config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER
        )
        thermo_sw = ent_reg.async_get_or_create(
            "switch", DOMAIN, f"{MAC}-4-1#1", config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER
        )
        health.report(Fault(1, "12", FaultKind.UNMAPPED_STATUS, "99"), device="Impulse Gate")
        health.report(Fault(4, "1#1", FaultKind.UNMAPPED_STATUS, "99"), device="Thermo Valve")
        await hass.async_block_till_done()
        ent_reg.async_remove(imp_cov.entity_id)
        ent_reg.async_remove(thermo_sw.entity_id)
        await hass.async_block_till_done()
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.UNMAPPED_STATUS, 1, "12")) is None
        assert iss_reg.async_get_issue(DOMAIN, fault_issue_id(entry.entry_id, FaultKind.UNMAPPED_STATUS, 4, "1#1")) is None

        # - prune_companions_for_removed_entity fallback stub preserves original_device_class for unprefixed binary_sensor
        from homeassistant.components.binary_sensor import BinarySensorDeviceClass

        from custom_components.myhome.discovery import prune_companions_for_removed_entity

        unpref_inv = ent_reg.async_get_or_create("switch", DOMAIN, f"{MAC}-25-31-invert", config_entry=entry)
        unpref_bs_stub = SimpleNamespace(
            hass=hass,
            _platform="binary_sensor",
            unique_id=f"{MAC}-31-opening",
            entity_id="binary_sensor.unprefixed_31",
            registry_entry=None,
            _attr_device_class=BinarySensorDeviceClass.OPENING,
            _gateway_handler=SimpleNamespace(config_entry=entry, mac=MAC),
        )
        prune_companions_for_removed_entity(unpref_bs_stub)
        assert ent_reg.async_get(unpref_inv.entity_id) is None
    finally:
        unsub()


async def test_binary_sensor_routed_symbolic_known_keys_and_wrong_who_cfg_isolation(
    hass: HomeAssistant,
) -> None:
    """Restored F422-routed symbolic binary sensors register bus WHERE in known_keys and never steal wrong-WHO cfg."""
    from types import SimpleNamespace

    from homeassistant.components.binary_sensor import BinarySensorDeviceClass
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from OWNd.message import OWNDryContactEvent

    ent_reg = er.async_get(hass)
    entry, gw = _make_gateway(hass)
    entry.runtime_data.platforms["binary_sensor"] = {
        "gate-31": {"who": 25, "where": "32#4#01", "name": "Routed Gate", "device_class": "opening"},
        "hall-04": {"who": 1, "where": "04#4#01", "name": "Routed Hall PIR", "device_class": "motion"},
        "0004": {"who": 25, "where": "0004", "name": "Contact 0004", "device_class": "opening"},
        "1-04": {"who": 1, "where": "04", "name": "Motion 04", "device_class": "motion"},
    }
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-25-gate-31#4#01-opening",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.OPENING,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-hall-04#4#01-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-1-0004-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )

    added: list[object] = []
    await binary_sensor_mod.async_setup_entry(hass, entry, added.extend)

    # Wrong-WHO isolation: restored {MAC}-1-0004-motion picks "1-04" ("Motion 04"), NOT "0004" ("Contact 0004")
    mot_04 = next(e for e in added if e.unique_id == f"{MAC}-1-0004-motion")
    assert mot_04._device_name == "Motion 04"

    # Routed symbolic known_keys: live bus frames on 32#4#01 and 04#4#01 must NOT spawn duplicate entities
    initial_count = len(added)
    dc_evt = OWNDryContactEvent.parse("*25*21*32#4#01##")
    mot_evt = SimpleNamespace(
        who=1,
        where="04#4#01",
        interface="01",
        motion=True,
        message_type="motion",
        _state=1,
    )
    async_dispatcher_send(hass, f"myhome_message_{MAC}", dc_evt)
    async_dispatcher_send(hass, f"myhome_message_{MAC}", mot_evt)
    await hass.async_block_till_done()
    assert len(added) == initial_count

