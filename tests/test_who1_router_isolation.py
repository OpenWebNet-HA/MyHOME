"""End-to-end WHO 1 router namespace isolation tests (light, switch, binary_sensor, sensor).

Verifies that ``sensor.py`` (``discovery_for["1"]``, ``light_lux:``) and
``binary_sensor.py`` (``ctx_discovery["1"]``, ``light_motion:``) never publish or
subscribe onto raw WHO 1 lighting/switch keys, preventing:
- 2x motion/PIR/timeout deliveries on ``MyHOMEMotionSensor``
- Spurious wakeups of ``MyHOMELight`` / ``MyHOMESwitch`` on shared addresses
- Foreign ``where_param`` motion spoofing (``*1*34*31#1##``)
- Foreign ``where_param`` / out-of-range F422 illuminance poisoning (``*#1*31#1*6*0999##``)
- Empty status requests (``*#1*31*6##``) wiping live lux or spawning phantom sensors
- Unguarded ``#6`` dimension writes (``*#1*31*#6*0150##``) poisoning or creating illuminance sensors
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import CONF_DEVICE_CLASS, CONF_MAC, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import binary_sensor, light, sensor, switch
from custom_components.myhome.binary_sensor import MyHOMEMotionSensor
from custom_components.myhome.const import (
    CONF_DEVICE_MODEL,
    CONF_MANUFACTURER,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.light import MyHOMELight
from custom_components.myhome.sensor import MyHOMEIlluminanceSensor
from custom_components.myhome.switch import MyHOMESwitch

MAC = "00:03:50:11:22:33"


def _make_gateway() -> MagicMock:
    gw = MagicMock()
    gw.mac = MAC
    gw.log_id = "[F461]"
    gw.gateway_model = "F461"
    gw.availability_signal = f"myhome_avail_{MAC}"
    gw.available = True
    gw.is_connected = True
    gw.device_registry_id = None
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    gw.wait_for_initial_discovery = AsyncMock()
    gw.ignored_addresses = MagicMock()
    gw.ignored_addresses.is_ignored = MagicMock(return_value=False)
    gw.ignored_addresses.is_who4_zone_blocked = MagicMock(return_value=False)
    gw.is_primary = True
    gw.role = "primary"
    gw.is_standby = False
    gw.claim_in_flight_dimension_where = MagicMock(return_value=None)
    return gw


def _bind_live(hass: HomeAssistant, entity: Any, entity_id: str) -> MagicMock:
    entity.hass = hass
    entity.entity_id = entity_id
    entity.platform = MagicMock()
    write_spy = MagicMock()
    entity.async_write_ha_state = write_spy
    entity.async_schedule_update_ha_state = write_spy
    return write_spy


def _wrap_router_handler(router: Any, entity: Any) -> list[Any]:
    """Count exact router deliveries to ``entity.handle_event``."""
    seen: list[Any] = []
    orig = entity.handle_event

    def _counted(msg: Any) -> Any:
        seen.append(msg)
        return orig(msg)

    for handlers in router._handlers.values():
        for i, h in enumerate(handlers):
            if h == orig:
                handlers[i] = _counted
    return seen


async def test_who1_shared_address_motion_lux_light_switch_full_isolation(
    hass: HomeAssistant,
) -> None:
    """Motion, PIR, illuminance, light, and switch on shared WHO 1 addresses stay strictly isolated."""
    gw = _make_gateway()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    entry.runtime_data = MyHOMERuntimeData(
        gateway=gw,
        platforms={
            "light": {
                "light_31": {
                    CONF_WHO: "1",
                    CONF_WHERE: "31",
                    CONF_NAME: "Hall Light 31",
                    CONF_MANUFACTURER: "BTicino",
                    CONF_DEVICE_MODEL: "F411",
                }
            },
            "switch": {
                "switch_33": {
                    CONF_WHO: "1",
                    CONF_WHERE: "33",
                    CONF_NAME: "Hall Switch 33",
                    CONF_MANUFACTURER: "BTicino",
                    CONF_DEVICE_MODEL: "F411",
                }
            },
            "binary_sensor": {
                "motion_31": {
                    CONF_WHO: "1",
                    CONF_WHERE: "31",
                    CONF_NAME: "Motion 31",
                    CONF_DEVICE_CLASS: "motion",
                    CONF_MANUFACTURER: "BTicino",
                    CONF_DEVICE_MODEL: "048834",
                },
                "motion_33": {
                    CONF_WHO: "1",
                    CONF_WHERE: "33",
                    CONF_NAME: "Motion 33",
                    CONF_DEVICE_CLASS: "motion",
                    CONF_MANUFACTURER: "BTicino",
                    CONF_DEVICE_MODEL: "048834",
                },
            },
            "sensor": {
                "lux_31": {
                    CONF_WHO: "1",
                    CONF_WHERE: "31",
                    CONF_NAME: "Lux 31",
                    CONF_DEVICE_CLASS: "illuminance",
                    CONF_MANUFACTURER: "BTicino",
                    CONF_DEVICE_MODEL: "Light Sensor",
                },
                "lux_31_i01": {
                    CONF_WHO: "1",
                    CONF_WHERE: "31#4#01",
                    CONF_NAME: "Lux 31 Bus 01",
                    CONF_DEVICE_CLASS: "illuminance",
                    CONF_MANUFACTURER: "BTicino",
                    CONF_DEVICE_MODEL: "Light Sensor",
                },
            },
        },
    )

    lights_added: list[Any] = []
    switches_added: list[Any] = []
    bs_added: list[Any] = []
    sensors_added: list[Any] = []

    await light.async_setup_entry(hass, entry, lights_added.extend)
    await switch.async_setup_entry(hass, entry, switches_added.extend)
    await binary_sensor.async_setup_entry(hass, entry, bs_added.extend)
    await sensor.async_setup_entry(hass, entry, sensors_added.extend)

    lt31 = next(e for e in lights_added if isinstance(e, MyHOMELight) and e._where == "31")
    sw33 = next(e for e in switches_added if isinstance(e, MyHOMESwitch) and e._where == "33")
    m31 = next(e for e in bs_added if isinstance(e, MyHOMEMotionSensor) and e._where == "31")
    m33 = next(e for e in bs_added if isinstance(e, MyHOMEMotionSensor) and e._where == "33")
    lux31 = next(e for e in sensors_added if isinstance(e, MyHOMEIlluminanceSensor) and e._where == "31")
    lux31_i01 = next(
        e for e in sensors_added if isinstance(e, MyHOMEIlluminanceSensor) and e._where == "31#4#01"
    )

    _bind_live(hass, lt31, "light.hall_light_31")
    sw33_writes = _bind_live(hass, sw33, "switch.hall_switch_33")
    m31_writes = _bind_live(hass, m31, "binary_sensor.motion_31")
    m33_writes = _bind_live(hass, m33, "binary_sensor.motion_33")
    lux31_writes = _bind_live(hass, lux31, "sensor.lux_31")
    lux31_i01_writes = _bind_live(hass, lux31_i01, "sensor.lux_31_i01")

    router = entry.runtime_data.router
    assert router.subscribers("1", "31") == 1  # light only
    assert router.subscribers("1", "light_motion:31") == 1
    assert router.subscribers("1", "light_lux:31") == 1
    assert router.subscribers("1", "light_lux:31#4#01") == 1
    assert router.subscribers("1", "33") == 1  # switch only
    assert router.subscribers("1", "light_motion:33") == 1

    lt31_seen = _wrap_router_handler(router, lt31)
    sw33_seen = _wrap_router_handler(router, sw33)
    m31_seen = _wrap_router_handler(router, m31)
    m33_seen = _wrap_router_handler(router, m33)
    lux31_seen = _wrap_router_handler(router, lux31)

    # 1. Motion / PIR / timeout frames deliver strictly 1x to MyHOMEMotionSensor and 0x to light/switch/lux.
    for frame in ("*1*34*31##", "*1*39*31##", "*#1*31*5*2##", "*#1*31*7*00*01*00##"):
        m31_seen.clear()
        m31_writes.reset_mock()
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(frame))
        assert len(m31_seen) == 1, frame
        assert m31_writes.call_count == 1, frame
    assert lt31_seen == []
    assert lux31_seen == []

    # Shared switch + motion on 33: motion frame delivers 1x to m33 and 0x to sw33.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*33##"))
    assert len(m33_seen) == 1
    assert m33.is_on is True
    assert m33_writes.call_count == 1
    assert sw33_seen == []
    assert sw33_writes.call_count == 0

    # Regular ON/OFF reaches light 31 and switch 33 1x, and never touches motion/lux.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*1*31##"))
    assert len(lt31_seen) == 1
    assert lt31.is_on is True
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*1*33##"))
    assert len(sw33_seen) == 1
    assert sw33.is_on is True
    assert len(m33_seen) == 1

    # 2. Foreign where_param / invalid F422 interface motion frames never spoof m31.
    assert m31.is_on is False
    m31_seen.clear()
    for bad_motion in ("*1*34*31#1##", "*1*34*31#4#99##"):
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(bad_motion))
    assert m31.is_on is False
    assert m31_seen == []

    # 3. Illuminance updates deliver 1x strictly to matching bus; 0 lux is accepted; bad frames rejected.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*31*6*0150##"))
    assert lux31.native_value == 150
    assert len(lux31_seen) == 1
    assert lux31_writes.call_count == 1
    assert lux31_i01.native_value is None

    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*31#4#01*6*0250##"))
    assert lux31_i01.native_value == 250
    assert lux31_i01_writes.call_count == 1
    assert lux31.native_value == 150

    # Foreign where_param, out-of-range F422, empty status request (*#1*31*6##), and #6 write must not poison/wipe.
    with patch.object(router, "publish", wraps=router.publish) as pub_spy:
        for bad_lux in (
            "*#1*31#1*6*0999##",
            "*#1*31#4#99*6*0888##",
            "*#1*31*6##",
            "*#1*31*#6*0777##",
        ):
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(bad_lux))
    lux_publishes = [
        k for call in pub_spy.call_args_list for k in call.args[1] if str(k).startswith("light_lux:")
    ]
    assert lux_publishes == []
    assert lux31.native_value == 150
    assert len(lux31_seen) == 1

    # Direct handle_event calls on MyHOMEIlluminanceSensor also reject empty status requests and #6 writes.
    assert lux31.handle_event(OWNEvent.parse("*#1*31*6##")) is True
    assert lux31.handle_event(OWNEvent.parse("*#1*31*#6*0777##")) is True
    assert lux31.native_value == 150

    # Zero lux (pitch dark) IS a valid numeric reading.
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*31*6*0000##"))
    assert lux31.native_value == 0

    # 4. Anonymous WHERE=0 PIR reply routes through light_motion: to m31 only (never to lt31).
    gw.claim_in_flight_dimension_where.return_value = "31"
    lt31_before = len(lt31_seen)
    m31_seen.clear()
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*5*3##"))
    assert len(m31_seen) == 1
    assert len(lt31_seen) == lt31_before


async def test_who1_illuminance_and_motion_discovery_guards_and_rename_reattach(
    hass: HomeAssistant,
) -> None:
    """Empty/write dim 6 frames never discover phantom lux sensors; discovered lux & motion survive rename (#1062)."""
    gw = _make_gateway()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    entry.runtime_data = MyHOMERuntimeData(
        gateway=gw, platforms={"sensor": {}, "binary_sensor": {}}
    )

    sensors_added: list[Any] = []
    bs_added: list[Any] = []
    await sensor.async_setup_entry(hass, entry, sensors_added.extend)
    sensors_added[:] = [
        e for e in sensors_added if not isinstance(e, sensor.MyHOMEGatewayDiagnosticSensor)
    ]
    await binary_sensor.async_setup_entry(hass, entry, bs_added.extend)

    # Empty status request, #6 write, foreign where_param, and invalid F422 never spawn phantom illuminance sensors.
    for bad in ("*#1*45*6##", "*#1*45*#6*0150##", "*#1*45#1*6*0999##", "*#1*45#4#99*6*0150##"):
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(bad))
    assert sensors_added == []

    # Valid 4-digit APL illuminance (A=00, PL=15) discovers and subscribes strictly on light_lux:0015
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0015*6*24125##"))
    assert len(sensors_added) == 1
    lux = sensors_added[0]
    assert isinstance(lux, MyHOMEIlluminanceSensor)
    assert lux.native_value == 24125

    router = entry.runtime_data.router
    assert router.subscribers("1", "0015") == 0
    assert router.subscribers("1", "light_lux:0015") == 1

    # Rename lifecycle (#1062) detaches and re-attaches light_lux:0015 cleanly.
    _bind_live(hass, lux, "sensor.illuminance_0015")
    await lux.async_added_to_hass()
    lux._call_on_remove_callbacks()
    assert router.subscribers("1", "light_lux:0015") == 0
    lux.entity_id = "sensor.hallway_lux_renamed"
    await lux.async_added_to_hass()
    assert router.subscribers("1", "light_lux:0015") == 1
    assert router.subscribers("1", "0015") == 0
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0015*6*0320##"))
    assert lux.native_value == 320

    # Valid motion discovers and subscribes strictly on light_motion:, and survives rename (#1062).
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*52##"))
    assert len(bs_added) == 1
    motion = bs_added[0]
    assert isinstance(motion, MyHOMEMotionSensor)
    assert motion.is_on is True
    assert router.subscribers("1", "52") == 0
    assert router.subscribers("1", "light_motion:52") == 1

    _bind_live(hass, motion, "binary_sensor.motion_52")
    await motion.async_added_to_hass()
    motion._call_on_remove_callbacks()
    assert router.subscribers("1", "light_motion:52") == 0
    motion.entity_id = "binary_sensor.hallway_motion_renamed"
    await motion.async_added_to_hass()
    assert router.subscribers("1", "light_motion:52") == 1
    assert router.subscribers("1", "52") == 0
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*39*52##"))
    assert motion.is_on is False
