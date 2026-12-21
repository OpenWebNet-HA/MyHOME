"""Tests for MyHOME device triggers."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import probatio
import pytest
from homeassistant.components.device_automation import (
    DeviceAutomationType,
    async_get_device_automations,
)
from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_DOMAIN,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PLATFORM,
    CONF_PORT,
    CONF_TYPE,
)
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from OWNd.message import OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry
from voluptuous import Invalid

from custom_components.myhome.const import (
    CONF_CENTRALIZED_SHUTTER_CLOSE,
    CONF_CENTRALIZED_SHUTTER_OPEN,
    CONF_CENTRALIZED_SHUTTER_STOP,
    CONF_DIRECTION,
    CONF_LIGHT_HOLD,
    CONF_LIGHT_HOLD_RELEASE,
    CONF_LIGHT_HOLD_REPEAT,
    CONF_LONG_PRESS,
    CONF_LONG_PRESS_REPEAT,
    CONF_MIN_DURATION,
    CONF_ROTARY_CCW_FAST,
    CONF_ROTARY_CCW_SLOW,
    CONF_ROTARY_CW_FAST,
    CONF_ROTARY_CW_SLOW,
    CONF_SERIAL_PORT,
    CONF_SHORT_PRESS,
    CONF_SHORT_RELEASE,
    DOMAIN,
    EVENT_LIGHT_HOLD,
    LIGHT_HOLD_DIRECTION_ANY,
    LIGHT_HOLD_DIRECTION_DOWN,
    LIGHT_HOLD_DIRECTION_UP,
    LIGHT_HOLD_EVENT_RELEASE,
    LIGHT_HOLD_EVENT_REPEAT,
    LIGHT_HOLD_EVENT_START,
)
from custom_components.myhome.device_trigger import (
    CONF_ADDRESS,
    CONF_SUBTYPE,
    GATEWAY_TRIGGER_TYPES,
    LIGHT_HOLD_TRIGGER_TYPES,
    TRIGGER_SCHEMA,
    TRIGGER_SUBTYPES,
    TRIGGER_TYPES,
    _get_who1_hold_target_from_device,
    _is_zigbee_gateway_device,
    async_attach_trigger,
    async_get_trigger_capabilities,
    async_get_triggers,
)


@pytest.mark.asyncio
async def test_async_get_triggers_device_not_found(hass: HomeAssistant):
    """Test async_get_triggers returns empty list when device is not found."""
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "non_existent_device_id")
        assert triggers == []


@pytest.mark.asyncio
async def test_async_get_triggers_non_myhome_device(hass: HomeAssistant):
    """Test async_get_triggers returns empty list for devices not from myhome domain."""
    mock_device = MagicMock()
    mock_device.identifiers = {("other_domain", "12345")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "other_device_id")
        assert triggers == []


@pytest.mark.asyncio
async def test_async_get_triggers_success(hass: HomeAssistant):
    """Test async_get_triggers returns 36 triggers (4 types x 9 buttons)."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "myhome_device_id")

        assert len(triggers) == len(TRIGGER_TYPES) * len(TRIGGER_SUBTYPES) + len(GATEWAY_TRIGGER_TYPES)
        first_trigger = triggers[0]
        assert first_trigger[CONF_PLATFORM] == "device"
        assert first_trigger[CONF_DOMAIN] == DOMAIN
        assert first_trigger[CONF_DEVICE_ID] == "myhome_device_id"
        assert first_trigger[CONF_TYPE] in TRIGGER_TYPES
        assert first_trigger[CONF_SUBTYPE] in TRIGGER_SUBTYPES


@pytest.mark.asyncio
async def test_async_attach_trigger_and_dispatch(hass: HomeAssistant):
    """Test attaching a trigger and receiving matched/unmatched events."""
    config = {
        CONF_TYPE: CONF_SHORT_PRESS,
        CONF_SUBTYPE: "button_3",
    }
    action = AsyncMock()
    trigger_info = {"extra_info": 123}

    unsub = await async_attach_trigger(hass, config, action, trigger_info)
    assert callable(unsub)

    # Fire unmatched event (wrong button)
    hass.bus.async_fire("myhome_cen_event", {"event": CONF_SHORT_PRESS, "pushbutton": 2})
    await hass.async_block_till_done()
    action.assert_not_called()

    # Fire unmatched event (wrong event type)
    hass.bus.async_fire("myhome_cen_event", {"event": CONF_LONG_PRESS, "pushbutton": 3})
    await hass.async_block_till_done()
    action.assert_not_called()

    # Fire matched CEN event
    hass.bus.async_fire("myhome_cen_event", {"event": CONF_SHORT_PRESS, "pushbutton": 3})
    await hass.async_block_till_done()
    action.assert_called_once()
    call_arg = action.call_args[0][0]
    assert call_arg["trigger"]["platform"] == "device"
    assert call_arg["trigger"]["extra_info"] == 123
    assert call_arg["trigger"]["event"]["pushbutton"] == 3

    action.reset_mock()

    # Fire matched CEN+ event
    hass.bus.async_fire("myhome_cenplus_event", {"event": CONF_SHORT_PRESS, "pushbutton": 3})
    await hass.async_block_till_done()
    action.assert_called_once()

    # Unsubscribe
    unsub()
    action.reset_mock()

    # Fire event after unsubscribing -> should not be called
    hass.bus.async_fire("myhome_cen_event", {"event": CONF_SHORT_PRESS, "pushbutton": 3})
    await hass.async_block_till_done()
    action.assert_not_called()


@pytest.mark.asyncio
async def test_async_get_triggers_cen_device(hass: HomeAssistant):
    """Test async_get_triggers returns triggers with address for dedicated CEN device."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-15-5")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "cen_device_id")

        # WHO 15 has no rotary events and no separate repeat frame.
        assert {t[CONF_TYPE] for t in triggers} == TRIGGER_TYPES - CEN_UNSUPPORTED
        assert len(triggers) == (len(TRIGGER_TYPES) - len(CEN_UNSUPPORTED)) * len(TRIGGER_SUBTYPES)
        for trigger in triggers:
            assert trigger[CONF_ADDRESS] == 5
            assert trigger[CONF_DEVICE_ID] == "cen_device_id"


@pytest.mark.asyncio
async def test_async_get_triggers_cenplus_device(hass: HomeAssistant):
    """Test async_get_triggers returns triggers with address for dedicated CEN+ device."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-25-12")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "cenplus_device_id")

        # CEN+ sends no short-release frame, so short_release is not offered.
        assert {t[CONF_TYPE] for t in triggers} == TRIGGER_TYPES - {CONF_SHORT_RELEASE}
        assert len(triggers) == (len(TRIGGER_TYPES) - 1) * len(TRIGGER_SUBTYPES)
        for trigger in triggers:
            assert trigger[CONF_ADDRESS] == 12
            assert trigger[CONF_DEVICE_ID] == "cenplus_device_id"


@pytest.mark.asyncio
async def test_home_assistant_discovers_cenplus_device_triggers(hass: HomeAssistant):
    """Test CEN+ triggers are discoverable through Home Assistant's device UI path."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "00:03:50:00:00:01-25-1")},
        name="CEN+ Unit 1",
    )

    triggers = await async_get_device_automations(
        hass, DeviceAutomationType.TRIGGER, [device.id]
    )

    assert len(triggers[device.id]) == (len(TRIGGER_TYPES) - 1) * len(TRIGGER_SUBTYPES)


ROTARY_TYPES = {CONF_ROTARY_CW_SLOW, CONF_ROTARY_CW_FAST, CONF_ROTARY_CCW_SLOW, CONF_ROTARY_CCW_FAST}
CEN_UNSUPPORTED = ROTARY_TYPES | {CONF_LONG_PRESS_REPEAT}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "expected"),
    [
        ("cen_31", TRIGGER_TYPES - CEN_UNSUPPORTED),
        ("00:03:50:aa:bb:cc-cen-31", TRIGGER_TYPES - CEN_UNSUPPORTED),
        ("cenplus_2101", TRIGGER_TYPES - {CONF_SHORT_RELEASE}),
        ("00:03:50:aa:bb:cc-cenplus-2101", TRIGGER_TYPES - {CONF_SHORT_RELEASE}),
    ],
)
async def test_async_get_triggers_filters_by_legacy_identifier(
    hass: HomeAssistant, identifier: str, expected: set[str]
):
    """Older CEN/CEN+ identifier forms are filtered by family too."""
    mock_device = MagicMock()
    # A list, not a set: the foreign identifier must come first on every run.
    mock_device.identifiers = [("other_domain", "x"), (DOMAIN, identifier)]
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "legacy_device_id")

    assert {t[CONF_TYPE] for t in triggers} == expected


@pytest.mark.asyncio
async def test_async_get_triggers_gateway_with_foreign_identifier_gets_all_types(hass: HomeAssistant):
    """Identifiers of other integrations are skipped; a gateway keeps every trigger type."""
    mock_device = MagicMock()
    mock_device.identifiers = {("other_domain", "00:03:50:aa:bb:cc-15-5"), (DOMAIN, "00:03:50:aa:bb:cc")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "gateway_device_id")

    assert {t[CONF_TYPE] for t in triggers} == TRIGGER_TYPES | GATEWAY_TRIGGER_TYPES


@pytest.mark.asyncio
async def test_async_get_triggers_ignores_standard_entities(hass: HomeAssistant):
    """Test async_get_triggers rejects non-scenario entities like lights and covers."""
    mock_registry = MagicMock()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)

        # Test Light device (WHO=1)
        light_dev = MagicMock()
        light_dev.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-1-12")}
        mock_registry.async_get.return_value = light_dev
        assert await async_get_triggers(hass, "light_id") == []

        # Test Cover device (WHO=2)
        cover_dev = MagicMock()
        cover_dev.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-2-21")}
        mock_registry.async_get.return_value = cover_dev
        assert await async_get_triggers(hass, "cover_id") == []

        # Test Climate device (WHO=4)
        climate_dev = MagicMock()
        climate_dev.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-4-1")}
        mock_registry.async_get.return_value = climate_dev
        assert await async_get_triggers(hass, "climate_id") == []


@pytest.mark.asyncio
async def test_async_attach_trigger_with_address_isolation(hass: HomeAssistant):
    """Test that triggers with an address filter only fire when event object matches."""
    config = {
        CONF_TYPE: CONF_SHORT_PRESS,
        CONF_SUBTYPE: "button_1",
        CONF_ADDRESS: 5,
    }
    action = AsyncMock()
    trigger_info = {"name": "test_trigger"}

    unsub = await async_attach_trigger(hass, config, action, trigger_info)

    # 1. Fire CEN event from DIFFERENT object (e.g. object 9) -> should be ignored!
    hass.bus.async_fire(
        "myhome_cen_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 9,
        },
    )
    await hass.async_block_till_done()
    action.assert_not_called()

    # 2. Fire CEN event from MATCHING object (object 5) -> should fire!
    cen_context = Context()
    hass.bus.async_fire(
        "myhome_cen_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 5,
        },
        context=cen_context,
    )
    await hass.async_block_till_done()
    action.assert_called_once()
    assert action.call_args[0][1] == cen_context
    action.reset_mock()

    # 3. Fire CEN+ event from DIFFERENT object (object 2) -> should be ignored!
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 2,
        },
    )
    await hass.async_block_till_done()
    action.assert_not_called()

    # 4. Fire CEN+ event from MATCHING object (object 5) -> should fire!
    cenplus_context = Context()
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 5,
        },
        context=cenplus_context,
    )
    await hass.async_block_till_done()
    action.assert_called_once()
    assert action.call_args[0][1] == cenplus_context

    unsub()


@pytest.mark.asyncio
async def test_async_attach_trigger_cenplus_wire_address_tolerance(hass: HomeAssistant):
    """Test that CEN+ triggers match both physical wire WHERE (e.g. 21) and virtual object (1)."""
    # 1. Trigger configured with physical wire address 21 (as seen in trace & Living Now KW8011)
    config_wire = {
        CONF_TYPE: CONF_SHORT_PRESS,
        CONF_SUBTYPE: "button_1",
        CONF_ADDRESS: 21,
    }
    action_wire = AsyncMock()
    unsub_wire = await async_attach_trigger(hass, config_wire, action_wire, {"name": "wire_trigger"})

    # 2. Trigger configured with virtual object 1
    config_obj = {
        CONF_TYPE: CONF_SHORT_PRESS,
        CONF_SUBTYPE: "button_1",
        CONF_ADDRESS: 1,
    }
    action_obj = AsyncMock()
    unsub_obj = await async_attach_trigger(hass, config_obj, action_obj, {"name": "obj_trigger"})

    # Fire event representing *25*21#1*21## (Object 1, Button 1, Wire WHERE 21)
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 1,
            "where": "1",
        },
    )
    await hass.async_block_till_done()

    # Both wire address trigger (21) and object trigger (1) must fire!
    action_wire.assert_called_once()
    action_obj.assert_called_once()

    unsub_wire()
    unsub_obj()


@pytest.mark.asyncio
async def test_async_attach_trigger_resolves_address_from_device(hass: HomeAssistant):
    """Test that address is automatically resolved from device registry when not in config."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-15-7")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    config = {
        CONF_DEVICE_ID: "dev_cen_7",
        CONF_TYPE: CONF_SHORT_PRESS,
        CONF_SUBTYPE: "button_2",
    }
    action = AsyncMock()
    trigger_info = {}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        unsub = await async_attach_trigger(hass, config, action, trigger_info)

        # Mismatch address (object 3) -> rejected
        hass.bus.async_fire(
            "myhome_cen_event",
            {
                "event": CONF_SHORT_PRESS,
                "pushbutton": 2,
                "object": 3,
            },
        )
        await hass.async_block_till_done()
        action.assert_not_called()

        # Matching address (object 7) -> accepted
        hass.bus.async_fire(
            "myhome_cen_event",
            {
                "event": CONF_SHORT_PRESS,
                "pushbutton": 2,
                "object": 7,
            },
        )
        await hass.async_block_till_done()
        action.assert_called_once()

        unsub()


@pytest.mark.asyncio
async def test_async_attach_trigger_cenplus_rotary_and_press(hass: HomeAssistant):
    """Test rotary and press events on CEN+ scenario triggers."""
    config = {
        CONF_TYPE: CONF_ROTARY_CW_FAST,
        CONF_SUBTYPE: "button_0",
        CONF_ADDRESS: 14,
    }
    action = AsyncMock()
    unsub = await async_attach_trigger(hass, config, action, {})

    # Fire matching rotary event
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_ROTARY_CW_FAST,
            "pushbutton": 0,
            "object": 14,
        },
    )
    await hass.async_block_till_done()
    action.assert_called_once()
    action.reset_mock()

    # Fire opposite rotary direction (CCW) -> rejected
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_ROTARY_CCW_FAST,
            "pushbutton": 0,
            "object": 14,
        },
    )
    await hass.async_block_till_done()
    unsub()


@pytest.mark.asyncio
async def test_long_press_and_repeat_triggers_are_separate(hass: HomeAssistant):
    """A hold fires long_press once (WHAT 22) and long_press_repeat per WHAT 23."""
    assert CONF_LONG_PRESS_REPEAT in TRIGGER_TYPES
    on_press = AsyncMock()
    on_repeat = AsyncMock()
    unsub_press = await async_attach_trigger(
        hass, {CONF_TYPE: CONF_LONG_PRESS, CONF_SUBTYPE: "button_1", CONF_ADDRESS: 1}, on_press, {}
    )
    unsub_repeat = await async_attach_trigger(
        hass, {CONF_TYPE: CONF_LONG_PRESS_REPEAT, CONF_SUBTYPE: "button_1", CONF_ADDRESS: 1}, on_repeat, {}
    )

    for event in (CONF_LONG_PRESS, CONF_LONG_PRESS_REPEAT, CONF_LONG_PRESS_REPEAT):
        hass.bus.async_fire("myhome_cenplus_event", {"event": event, "pushbutton": 1, "object": 1})
    await hass.async_block_till_done()

    assert on_press.call_count == 1
    assert on_repeat.call_count == 2
    unsub_press()
    unsub_repeat()


def test_get_cen_info_from_device_branches():
    """Test _get_cen_info_from_device edge cases and identifier parsing."""
    from custom_components.myhome.device_trigger import _get_cen_info_from_device

    # 1. Non-integer suffix on CEN/CEN+ identifier with mixed domain
    dev1 = MagicMock()
    dev1.identifiers = [("other", "123"), (DOMAIN, "00:03:50:aa:bb:cc-15-notanint")]
    is_cen, addr = _get_cen_info_from_device(dev1)
    assert is_cen is True
    assert addr is None

    # 2. cen_ prefix valid int
    dev2 = MagicMock()
    dev2.identifiers = [(DOMAIN, "cen_42")]
    is_cen, addr = _get_cen_info_from_device(dev2)
    assert is_cen is True
    assert addr == 42

    # 3. cenplus_ prefix invalid int
    dev3 = MagicMock()
    dev3.identifiers = [(DOMAIN, "cenplus_invalid")]
    is_cen, addr = _get_cen_info_from_device(dev3)
    assert is_cen is True
    assert addr is None

    # 4. Standard non-button device (e.g. light WHO=1) with mixed domain
    dev4 = MagicMock()
    dev4.identifiers = [("other", "123"), (DOMAIN, "00:03:50:aa:bb:cc-1-21")]
    is_cen, addr = _get_cen_info_from_device(dev4)
    assert is_cen is False
    assert addr is None


def test_get_gateway_mac_from_device_branches():
    """Test all branches of _get_gateway_mac_from_device for 100% test coverage."""
    from custom_components.myhome.device_trigger import _get_gateway_mac_from_device

    # 1. MAC address in connections
    dev1 = MagicMock()
    dev1.connections = {(dr.CONNECTION_NETWORK_MAC, "00:03:50:11:22:33")}
    dev1.identifiers = set()
    assert _get_gateway_mac_from_device(dev1) == "00:03:50:11:22:33"

    # 2. Other connection type skipped, falls back to CEN identifier
    dev2 = MagicMock()
    dev2.connections = {("ip", "192.168.1.50")}
    dev2.identifiers = {(DOMAIN, "00:03:50:44:55:66-15-1")}
    assert _get_gateway_mac_from_device(dev2) == "00:03:50:44:55:66"

    # 3. Single-part gateway identifier
    dev3 = MagicMock()
    dev3.connections = set()
    dev3.identifiers = {(DOMAIN, "00:03:50:77:88:99")}
    assert _get_gateway_mac_from_device(dev3) == "00:03:50:77:88:99"

    # 4. Foreign domain identifier skipped
    dev4 = MagicMock()
    dev4.connections = set()
    dev4.identifiers = {("other_domain", "00:03:50:aa:bb:cc")}
    assert _get_gateway_mac_from_device(dev4) is None

    # 5. Multi-part non-CEN identifier (e.g. Light WHO=1) falls through to None
    dev5 = MagicMock()
    dev5.connections = set()
    dev5.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-1-12")}
    assert _get_gateway_mac_from_device(dev5) is None

    # 6. A child device has no connections to read; only its identifiers count
    child = MagicMock(spec=dr.ChildDeviceEntry)
    child.identifiers = {(DOMAIN, "00:03:50:dd:ee:ff")}
    assert _get_gateway_mac_from_device(child) == "00:03:50:dd:ee:ff"


@pytest.mark.asyncio
async def test_async_get_triggers_gateway_includes_centralized_shutter_triggers(hass: HomeAssistant):
    """Test that a gateway device returns centralized shutter triggers."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "gw_device_id")

        gw_triggers = [t for t in triggers if t[CONF_TYPE] in GATEWAY_TRIGGER_TYPES]
        assert len(gw_triggers) == 3
        types = {t[CONF_TYPE] for t in gw_triggers}
        assert types == {
            CONF_CENTRALIZED_SHUTTER_OPEN,
            CONF_CENTRALIZED_SHUTTER_CLOSE,
            CONF_CENTRALIZED_SHUTTER_STOP,
        }
        for t in gw_triggers:
            assert t[CONF_PLATFORM] == "device"
            assert t[CONF_DOMAIN] == DOMAIN
            assert t[CONF_DEVICE_ID] == "gw_device_id"


@pytest.mark.asyncio
async def test_async_attach_trigger_centralized_shutter(hass: HomeAssistant):
    """Test attaching and firing centralized shutter triggers via general automation events."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc")}
    mock_device.connections = {(dr.CONNECTION_NETWORK_MAC, "00:03:50:aa:bb:cc")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    action_open = AsyncMock()
    action_close = AsyncMock()
    action_stop = AsyncMock()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)

        unsub_open = await async_attach_trigger(
            hass,
            {
                CONF_DEVICE_ID: "gw_dev_id",
                CONF_TYPE: CONF_CENTRALIZED_SHUTTER_OPEN,
            },
            action_open,
            {"trigger_name": "open"},
        )
        unsub_close = await async_attach_trigger(
            hass,
            {
                CONF_DEVICE_ID: "gw_dev_id",
                CONF_TYPE: CONF_CENTRALIZED_SHUTTER_CLOSE,
            },
            action_close,
            {"trigger_name": "close"},
        )
        unsub_stop = await async_attach_trigger(
            hass,
            {
                CONF_DEVICE_ID: "gw_dev_id",
                CONF_TYPE: CONF_CENTRALIZED_SHUTTER_STOP,
            },
            action_stop,
            {"trigger_name": "stop"},
        )

        # 1. Fire open event with matching gateway MAC
        open_context = Context()
        hass.bus.async_fire(
            "myhome_general_automation_event",
            {
                "message": "*2*11#100#001#1*0##",
                "event": "open",
                "where": "0",
                "gateway_mac": "00:03:50:aa:bb:cc",
            },
            context=open_context,
        )
        await hass.async_block_till_done()
        action_open.assert_called_once()
        call_arg = action_open.call_args[0][0]
        assert call_arg["trigger"]["platform"] == "device"
        assert call_arg["trigger"]["trigger_name"] == "open"
        assert call_arg["trigger"]["event"]["event"] == "open"
        assert action_open.call_args[0][1] == open_context
        action_close.assert_not_called()
        action_stop.assert_not_called()
        action_open.reset_mock()

        # 2. Fire close event with DIFFERENT gateway MAC -> ignored
        hass.bus.async_fire(
            "myhome_general_automation_event",
            {
                "message": "*2*12#100#001#1*0##",
                "event": "close",
                "where": "0",
                "gateway_mac": "00:03:50:99:99:99",
            },
        )
        await hass.async_block_till_done()
        action_close.assert_not_called()

        # 3. Fire close event with MATCHING gateway MAC -> fired
        hass.bus.async_fire(
            "myhome_general_automation_event",
            {
                "message": "*2*12#100#001#1*0##",
                "event": "close",
                "where": "0",
                "gateway_mac": "00:03:50:aa:bb:cc",
            },
        )
        await hass.async_block_till_done()
        action_close.assert_called_once()
        action_close.reset_mock()

        # 4. Fire stop event with MATCHING gateway MAC -> fired
        hass.bus.async_fire(
            "myhome_general_automation_event",
            {
                "message": "*2*10#001#1*0##",
                "event": "stop",
                "where": "0",
                "gateway_mac": "00:03:50:aa:bb:cc",
            },
        )
        await hass.async_block_till_done()
        action_stop.assert_called_once()

        unsub_open()
        unsub_close()
        unsub_stop()


@pytest.mark.asyncio
async def test_centralized_shutter_trigger_in_automation_choose_condition(hass: HomeAssistant):
    """Test centralized shutter device triggers inside a real HA automation with choose/trigger.id (issue #445)."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "00:03:50:aa:bb:cc")},
    )

    events_received: list[str] = []

    async def record_service(call):
        events_received.append(call.data["result"])

    hass.services.async_register("test", "record", record_service)

    config = {
        "automation": [
            {
                "alias": "Pulsante Centralizzato Tapparelle",
                "triggers": [
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": "centralized_shutter_open",
                        "id": "open",
                    },
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": "centralized_shutter_close",
                        "id": "close",
                    },
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": "centralized_shutter_stop",
                        "id": "stop",
                    },
                ],
                "actions": [
                    {
                        "choose": [
                            {
                                "conditions": [
                                    {"condition": "trigger", "id": ["open"]}
                                ],
                                "sequence": [
                                    {"action": "test.record", "data": {"result": "matched_open"}}
                                ],
                            },
                            {
                                "conditions": [
                                    {"condition": "trigger", "id": ["close"]}
                                ],
                                "sequence": [
                                    {"action": "test.record", "data": {"result": "matched_close"}}
                                ],
                            },
                            {
                                "conditions": [
                                    {"condition": "trigger", "id": ["stop"]}
                                ],
                                "sequence": [
                                    {"action": "test.record", "data": {"result": "matched_stop"}}
                                ],
                            },
                        ],
                        "default": [
                            {"action": "test.record", "data": {"result": "default_fallback"}}
                        ],
                    }
                ],
            }
        ]
    }

    assert await async_setup_component(hass, "automation", config)
    await hass.async_block_till_done()

    # 1. Fire open event -> matches 'open'
    hass.bus.async_fire(
        "myhome_general_automation_event",
        {
            "message": "*2*11#100#001#1*0##",
            "event": "open",
            "where": "0",
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_open"]

    # 2. Fire close event -> matches 'close'
    hass.bus.async_fire(
        "myhome_general_automation_event",
        {
            "message": "*2*12#100#001#1*0##",
            "event": "close",
            "where": "0",
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_open", "matched_close"]

    # 3. Fire stop event -> matches 'stop'
    hass.bus.async_fire(
        "myhome_general_automation_event",
        {
            "message": "*2*10#001#1*0##",
            "event": "stop",
            "where": "0",
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_open", "matched_close", "matched_stop"]


@pytest.mark.asyncio
async def test_cen_scenario_trigger_in_automation_choose_condition(hass: HomeAssistant):
    """Test CEN scenario device triggers inside a real HA automation with choose/trigger.id."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "00:03:50:aa:bb:cc-15-5")},
    )

    events_received: list[str] = []

    async def record_service(call):
        events_received.append(call.data["result"])

    hass.services.async_register("test", "record_cen", record_service)

    config = {
        "automation": [
            {
                "alias": "CEN Scenario Button Automation",
                "triggers": [
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": CONF_SHORT_PRESS,
                        "subtype": "button_1",
                        "id": "btn1",
                    },
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": CONF_SHORT_PRESS,
                        "subtype": "button_2",
                        "id": "btn2",
                    },
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": CONF_SHORT_PRESS,
                        "subtype": "button_3",
                        "id": "btn3",
                    },
                ],
                "actions": [
                    {
                        "choose": [
                            {
                                "conditions": [
                                    {"condition": "trigger", "id": ["btn1"]}
                                ],
                                "sequence": [
                                    {"action": "test.record_cen", "data": {"result": "matched_btn1"}}
                                ],
                            },
                            {
                                "conditions": [
                                    {"condition": "trigger", "id": ["btn2"]}
                                ],
                                "sequence": [
                                    {"action": "test.record_cen", "data": {"result": "matched_btn2"}}
                                ],
                            },
                        ],
                        "default": [
                            {"action": "test.record_cen", "data": {"result": "default_fallback"}}
                        ],
                    }
                ],
            }
        ]
    }

    assert await async_setup_component(hass, "automation", config)
    await hass.async_block_till_done()

    # Fire CEN short press on button 1, object 5
    hass.bus.async_fire(
        "myhome_cen_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 5,
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_btn1"]

    # Fire CEN short press on button 2, object 5
    hass.bus.async_fire(
        "myhome_cen_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 2,
            "object": 5,
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_btn1", "matched_btn2"]

    # Button 3 has no trigger: nothing fires, so no default branch either
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 3,
            "object": 8,
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_btn1", "matched_btn2"]

    # Fire CEN short press on button 3, object 5 -> unhandled in choose, falls through to default
    hass.bus.async_fire(
        "myhome_cen_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 3,
            "object": 5,
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_btn1", "matched_btn2", "default_fallback"]


@pytest.mark.asyncio
async def test_cenplus_scenario_trigger_in_automation_choose_condition(hass: HomeAssistant):
    """Test CEN+ scenario device triggers inside a real HA automation with choose/trigger.id."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "00:03:50:aa:bb:cc-25-8")},
    )

    events_received: list[str] = []

    async def record_service(call):
        events_received.append(call.data["result"])

    hass.services.async_register("test", "record_cenplus", record_service)

    config = {
        "automation": [
            {
                "alias": "CEN+ Scenario Button Automation",
                "triggers": [
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": CONF_SHORT_PRESS,
                        "subtype": "button_1",
                        "id": "btn1",
                    },
                    {
                        "trigger": "device",
                        "domain": "myhome",
                        "device_id": dev.id,
                        "type": CONF_SHORT_PRESS,
                        "subtype": "button_2",
                        "id": "btn2",
                    },
                ],
                "actions": [
                    {
                        "choose": [
                            {
                                "conditions": [
                                    {"condition": "trigger", "id": ["btn1"]}
                                ],
                                "sequence": [
                                    {"action": "test.record_cenplus", "data": {"result": "matched_btn1"}}
                                ],
                            },
                            {
                                "conditions": [
                                    {"condition": "trigger", "id": ["btn2"]}
                                ],
                                "sequence": [
                                    {"action": "test.record_cenplus", "data": {"result": "matched_btn2"}}
                                ],
                            },
                        ],
                        "default": [
                            {"action": "test.record_cenplus", "data": {"result": "default_fallback"}}
                        ],
                    }
                ],
            }
        ]
    }

    assert await async_setup_component(hass, "automation", config)
    await hass.async_block_till_done()

    # Fire CEN+ short press on button 1, object 8
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 8,
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_btn1"]

    # Fire CEN+ short press on button 2, object 8
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 2,
            "object": 8,
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_btn1", "matched_btn2"]

    # Button 3 has no trigger: nothing fires, so no default branch either
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 3,
            "object": 8,
            "gateway_mac": "00:03:50:aa:bb:cc",
        },
    )
    await hass.async_block_till_done()
    assert events_received == ["matched_btn1", "matched_btn2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger_info", [{"trigger_data": None}, {"name": "legacy"}, {"trigger_data": {"id": "x"}}])
async def test_async_attach_trigger_tolerates_missing_trigger_data(hass: HomeAssistant, trigger_info):
    """A None, absent or populated trigger_data never stops the action from running (#445)."""
    action = AsyncMock()
    await async_attach_trigger(
        hass, {CONF_TYPE: CONF_SHORT_PRESS, CONF_SUBTYPE: "button_1", CONF_ADDRESS: 8}, action, trigger_info
    )
    context = Context()
    hass.bus.async_fire(
        "myhome_cenplus_event",
        {"event": CONF_SHORT_PRESS, "pushbutton": 1, "object": 8},
        context=context,
    )
    await hass.async_block_till_done()

    action.assert_called_once()
    trigger = action.call_args[0][0]["trigger"]
    assert trigger["platform"] == "device"
    assert action.call_args[0][1] == context
    if trigger_info.get("trigger_data"):
        assert trigger["id"] == "x"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "own_event", "other_event"),
    [
        ("00:03:50:aa:bb:cc-15-8", "myhome_cen_event", "myhome_cenplus_event"),
        ("00:03:50:aa:bb:cc-25-8", "myhome_cenplus_event", "myhome_cen_event"),
        ("cen_8", "myhome_cen_event", "myhome_cenplus_event"),
        ("cenplus_8", "myhome_cenplus_event", "myhome_cen_event"),
        ("00:03:50:aa:bb:cc-cen-8", "myhome_cen_event", "myhome_cenplus_event"),
        ("00:03:50:aa:bb:cc-cenplus-8", "myhome_cenplus_event", "myhome_cen_event"),
    ],
)
async def test_device_trigger_only_fires_on_own_family(
    hass: HomeAssistant, identifier: str, own_event: str, other_event: str
):
    """CEN and CEN+ objects are separate address spaces (#601)."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, identifier)}
    mock_device.connections = set()
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device
    action = AsyncMock()
    payload = {"event": CONF_SHORT_PRESS, "pushbutton": 1, "object": 8}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        unsub = await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: "dev", CONF_TYPE: CONF_SHORT_PRESS, CONF_SUBTYPE: "button_1"},
            action,
            {"name": "t"},
        )

    hass.bus.async_fire(other_event, payload)
    await hass.async_block_till_done()
    action.assert_not_called()

    hass.bus.async_fire(own_event, payload)
    await hass.async_block_till_done()
    action.assert_called_once()

    action.reset_mock()
    unsub()
    hass.bus.async_fire(own_event, payload)
    await hass.async_block_till_done()
    action.assert_not_called()


@pytest.mark.asyncio
async def test_bare_address_trigger_still_matches_both_families(hass: HomeAssistant):
    """Without a device there is no family to enforce, so both streams match."""
    action = AsyncMock()
    unsub = await async_attach_trigger(
        hass,
        {CONF_TYPE: CONF_SHORT_PRESS, CONF_SUBTYPE: "button_1", CONF_ADDRESS: 8},
        action,
        {"name": "t"},
    )
    payload = {"event": CONF_SHORT_PRESS, "pushbutton": 1, "object": 8}
    hass.bus.async_fire("myhome_cen_event", payload)
    hass.bus.async_fire("myhome_cenplus_event", payload)
    await hass.async_block_till_done()
    assert action.call_count == 2
    unsub()


@pytest.mark.asyncio
async def test_gateway_device_button_trigger_matches_both_families(hass: HomeAssistant):
    """A MAC-only gateway has no family: the button trigger keeps both streams."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc")}
    mock_device.connections = set()
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device
    action = AsyncMock()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        unsub = await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: "gw", CONF_TYPE: CONF_SHORT_PRESS, CONF_SUBTYPE: "button_1"},
            action,
            {"name": "t"},
        )
    payload = {"event": CONF_SHORT_PRESS, "pushbutton": 1, "object": 8}
    hass.bus.async_fire("myhome_cen_event", payload)
    hass.bus.async_fire("myhome_cenplus_event", payload)
    await hass.async_block_till_done()
    assert action.call_count == 2
    unsub()


@pytest.mark.asyncio
async def test_missing_device_fails_closed(hass: HomeAssistant, caplog: pytest.LogCaptureFixture):
    """If the device cannot be resolved the family is unknown: fire on neither (#601)."""
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = None
    action = AsyncMock()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        unsub = await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: "gone", CONF_TYPE: CONF_SHORT_PRESS, CONF_SUBTYPE: "button_1", CONF_ADDRESS: 8},
            action,
            {"name": "t"},
        )
    payload = {"event": CONF_SHORT_PRESS, "pushbutton": 1, "object": 8}
    hass.bus.async_fire("myhome_cen_event", payload)
    hass.bus.async_fire("myhome_cenplus_event", payload)
    await hass.async_block_till_done()
    action.assert_not_called()
    assert "device gone not found" in caplog.text
    unsub()


@pytest.mark.asyncio
async def test_family_filter_combines_with_gateway_mac_mismatch(hass: HomeAssistant):
    """A CEN+ device trigger ignores other gateways even on its own family (#601)."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-25-8")}
    mock_device.connections = set()
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device
    action = AsyncMock()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        unsub = await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: "dev", CONF_TYPE: CONF_SHORT_PRESS, CONF_SUBTYPE: "button_1"},
            action,
            {"name": "t"},
        )

    base = {"event": CONF_SHORT_PRESS, "pushbutton": 1, "object": 8}
    hass.bus.async_fire("myhome_cenplus_event", {**base, "gateway_mac": "00:03:50:11:11:11"})
    await hass.async_block_till_done()
    action.assert_not_called()

    hass.bus.async_fire("myhome_cenplus_event", {**base, "gateway_mac": "00:03:50:aa:bb:cc"})
    await hass.async_block_till_done()
    action.assert_called_once()
    unsub()


@pytest.mark.asyncio
async def test_centralized_shutter_stop_ignores_dimension_10_status(hass: HomeAssistant):
    """A WHO 2 dimension frame on a scope address is not a general stop (#367).

    A physical shutter reports DIMENSION 10 on its own point-to-point address, so a
    scope DIMENSION 10 frame is guarded defensively (3-digit priority as an F461 /
    MyHomeServer1 encodes it); the DIMENSION 11 level echo is what such a gateway
    really puts on the event session for a scope level write.
    """
    from custom_components.myhome.const import CONF_BROADCAST_RESYNC
    from custom_components.myhome.gateway import MyHOMEGatewayHandler

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.0.2.5", CONF_PORT: 20000, CONF_PASSWORD: "open", CONF_MAC: "00:03:50:00:03:67"},
        options={CONF_BROADCAST_RESYNC: False},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.myhome.gateway.OWNGateway"):
        handler = MyHOMEGatewayHandler(hass, entry, generate_events=False, broadcast_resync=False)
    handler.gateway.serial = "00:03:50:00:03:67"

    action_stop = AsyncMock()
    unsub = await async_attach_trigger(hass, {CONF_TYPE: CONF_CENTRALIZED_SHUTTER_STOP}, action_stop, {"trigger_name": "stop"})

    # Scope DIMENSION 10 frames (defensive guard) and the real DIMENSION 11 level echoes.
    await handler._process_message(OWNMessage.parse("*#2*0*10*10*50*001*0##"))
    await handler._process_message(OWNMessage.parse("*#2*#5*10*10*50*001*0##"))
    await handler._process_message(OWNMessage.parse("*#2*0*#11#001#1*50##"))
    await handler._process_message(OWNMessage.parse("*#2*#5*#11#001#1*50##"))
    await hass.async_block_till_done()
    action_stop.assert_not_called()

    # The general stop and the advanced general stop (issue_445 trace) still trigger.
    await handler._process_message(OWNMessage.parse("*2*0*0##"))
    await handler._process_message(OWNMessage.parse("*2*10#001#1*0##"))
    await hass.async_block_till_done()
    assert action_stop.await_count == 2
    assert [c.args[0]["trigger"]["event"]["message"] for c in action_stop.await_args_list] == ["*2*0*0##", "*2*10#001#1*0##"]
    unsub()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identifier",
    [
        "00:12:4b:00:01:02:03:04-zigbee-1001",
        "00-12-4B-00-01-02-03-04-zigbee-1001",
        "00:12:4b:00:01:02:03:04-1-#1#9",
        "00:12:4b:00:01:02:03:04-2-0#9",
        "00:03:50:aa:bb:cc-0-1",
        "00:03:50:aa:bb:cc-3-1",
        "00:03:50:aa:bb:cc-6-1",
        "00:03:50:aa:bb:cc-13-0",
        "00:03:50:aa:bb:cc-14-12",
        "00:03:50:aa:bb:cc-16-1",
        "00:03:50:aa:bb:cc-17-1",
        "00:03:50:aa:bb:cc-22-1",
        "00:03:50:aa:bb:cc-1001-1",
        "00:03:50:aa:bb:cc-1004-1",
        "00:03:50:aa:bb:cc-1013-1",
        "00-03-50-aa-bb-cc-16-1",
    ],
)
async def test_async_get_triggers_rejects_zigbee_end_devices_and_non_cen_whos(
    hass: HomeAssistant, identifier: str
):
    """ZigBee end-devices and all wired non-CEN WHOs must advertise zero device triggers."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, identifier)}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        assert await async_get_triggers(hass, "non_cen_device_id") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "connections"),
    [
        ("00:12:4b:00:01:02:03:04", {(dr.CONNECTION_ZIGBEE, "00:12:4b:00:01:02:03:04")}),
        ("00-12-4B-00-01-02-03-04", set()),
        ("00-12-4B-00-01-02-15-04", set()),
        ("00-12-4B-00-01-02-25-04", set()),
        ("00-12-4B-00-01-02-18-04", set()),
        ("00-03-50-aa-15-cc", set()),
        ("00-03-50-aa-18-cc", set()),
    ],
)
async def test_async_get_triggers_zigbee_and_hyphenated_gateways_keep_gateway_triggers(
    hass: HomeAssistant, identifier: str, connections: set[tuple[str, str]]
):
    """ZigBee gateways and hyphenated gateway IDs keep GATEWAY_TRIGGER_TYPES."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, identifier)}
    mock_device.connections = connections
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        triggers = await async_get_triggers(hass, "gw_id")

    assert GATEWAY_TRIGGER_TYPES <= {t[CONF_TYPE] for t in triggers}


def test_get_gateway_mac_from_device_zigbee_and_hyphenated():
    """_get_gateway_mac_from_device supports CONNECTION_ZIGBEE, EUI-64, and hyphenated IDs."""
    from custom_components.myhome.device_trigger import _get_gateway_mac_from_device

    eui64 = "00:12:4b:00:01:02:03:04"

    # 1. ZigBee connection normalized to lowercase colon EUI-64
    dev_zb_conn = MagicMock()
    dev_zb_conn.connections = {(dr.CONNECTION_ZIGBEE, "00-12-4B-00-01-02-03-04")}
    dev_zb_conn.identifiers = set()
    assert _get_gateway_mac_from_device(dev_zb_conn) == eui64

    # 2. ZigBee end-device identifiers (colon and hyphenated EUI-64)
    for ident in (
        "00:12:4B:00:01:02:03:04-zigbee-1001",
        "00-12-4B-00-01-02-03-04-zigbee-1001",
        "00124B0001020304-zigbee-1001",
    ):
        dev_zb = MagicMock()
        dev_zb.connections = set()
        dev_zb.identifiers = {(DOMAIN, ident)}
        assert _get_gateway_mac_from_device(dev_zb) == eui64

    # 3. Hyphenated 6-octet MAC on CEN device
    dev_cen_hyphen = MagicMock()
    dev_cen_hyphen.connections = set()
    dev_cen_hyphen.identifiers = {(DOMAIN, "00-03-50-44-55-66-15-1")}
    assert _get_gateway_mac_from_device(dev_cen_hyphen) == "00:03:50:44:55:66"

    # 4. Hyphenated 6-octet gateway whose 5th octet happens to be "15"
    dev_gw_15 = MagicMock()
    dev_gw_15.connections = set()
    dev_gw_15.identifiers = {(DOMAIN, "00-03-50-aa-15-cc")}
    assert _get_gateway_mac_from_device(dev_gw_15) == "00:03:50:aa:15:cc"

    # 5. Hyphenated 8-octet ZigBee gateway identifiers, including WHO-matching 7th octets
    from custom_components.myhome.device_trigger import (
        _get_cen_address_from_device,
        _get_cen_family_from_device,
        _get_cen_info_from_device,
    )

    for ident, expected_eui in (
        ("00-12-4B-00-01-02-03-04", eui64),
        ("00-12-4B-00-01-02-15-04", "00:12:4b:00:01:02:15:04"),
        ("00-12-4B-00-01-02-25-04", "00:12:4b:00:01:02:25:04"),
        ("00-12-4B-00-01-02-18-04", "00:12:4b:00:01:02:18:04"),
    ):
        dev_gw_eui = MagicMock()
        dev_gw_eui.connections = set()
        dev_gw_eui.identifiers = {(DOMAIN, ident)}
        assert _get_gateway_mac_from_device(dev_gw_eui) == expected_eui
        assert _get_cen_info_from_device(dev_gw_eui) == (True, None)
        assert _get_cen_address_from_device(dev_gw_eui) is None
        assert _get_cen_family_from_device(dev_gw_eui) is None

    # 6. Standard light identifier still returns None
    dev_light = MagicMock()
    dev_light.connections = set()
    dev_light.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-1-12")}
    assert _get_gateway_mac_from_device(dev_light) is None


@pytest.mark.asyncio
async def test_async_attach_trigger_zigbee_gateway_eui64_isolation(hass: HomeAssistant):
    """ZigBee gateway shutter triggers match normalized EUI-64 across formats and isolate other gateways."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00:12:4B:00:01:02:03:04")}
    mock_device.connections = {(dr.CONNECTION_ZIGBEE, "00-12-4B-00-01-02-03-04")}
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device
    action = AsyncMock()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        unsub = await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: "zb_gw_id", CONF_TYPE: CONF_CENTRALIZED_SHUTTER_OPEN},
            action,
            {"trigger_name": "zb_open"},
        )

    # Different ZigBee gateway EUI-64 -> ignored
    hass.bus.async_fire(
        "myhome_general_automation_event",
        {"event": "open", "where": "0#9", "gateway_mac": "00:12:4b:00:99:88:77:66"},
    )
    await hass.async_block_till_done()
    action.assert_not_called()

    # Same gateway EUI-64 in lowercase colon, hyphenated uppercase, compact, and absent -> all match
    for gw_mac in (
        "00:12:4b:00:01:02:03:04",
        "00-12-4B-00-01-02-03-04",
        "00124B0001020304",
        None,
    ):
        payload = {"event": "open", "where": "0#9"}
        if gw_mac is not None:
            payload["gateway_mac"] = gw_mac
        hass.bus.async_fire("myhome_general_automation_event", payload)
    await hass.async_block_till_done()
    assert action.await_count == 4
    unsub()


@pytest.mark.asyncio
async def test_async_attach_trigger_cen_normalizes_gateway_mac_spellings(hass: HomeAssistant):
    """CEN/CEN+ triggers match gateway_mac regardless of separator or case."""
    mock_device = MagicMock()
    mock_device.identifiers = {(DOMAIN, "00-03-50-AA-BB-CC-15-5")}
    mock_device.connections = set()
    mock_registry = MagicMock()
    mock_registry.async_get.return_value = mock_device
    action = AsyncMock()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("homeassistant.helpers.device_registry.async_get", lambda h: mock_registry)
        unsub = await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: "cen_hyphen", CONF_TYPE: CONF_SHORT_PRESS, CONF_SUBTYPE: "button_1"},
            action,
            {"name": "t"},
        )

    base = {"event": CONF_SHORT_PRESS, "pushbutton": 1, "object": 5}
    hass.bus.async_fire("myhome_cen_event", {**base, "gateway_mac": "00:03:50:11:22:33"})
    await hass.async_block_till_done()
    action.assert_not_called()

    hass.bus.async_fire("myhome_cen_event", {**base, "gateway_mac": "000350aabbcc"})
    hass.bus.async_fire("myhome_cen_event", {**base, "gateway_mac": "00:03:50:AA:BB:CC"})
    await hass.async_block_till_done()
    assert action.await_count == 2
    unsub()


@pytest.mark.asyncio
async def test_zigbee_gateway_general_shutter_frame_end_to_end(hass: HomeAssistant):
    """*2*1*0#9## on a Legrand 3578 ZigBee gateway triggers GATEWAY_TRIGGER_TYPES for that gateway only."""
    from custom_components.myhome.const import CONF_BROADCAST_RESYNC, CONF_SERIAL_PORT
    from custom_components.myhome.gateway import MyHOMEGatewayHandler

    eui64_a = "00:12:4b:00:01:02:03:04"
    eui64_b = "00:12:4b:00:99:88:77:66"

    entry_a = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SERIAL_PORT: "/dev/ttyUSB0", CONF_MAC: "00-12-4B-00-01-02-03-04"},
        options={CONF_BROADCAST_RESYNC: False},
        unique_id=eui64_a,
    )
    entry_a.add_to_hass(hass)
    entry_b = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SERIAL_PORT: "/dev/ttyUSB1", CONF_MAC: eui64_b},
        options={CONF_BROADCAST_RESYNC: False},
        unique_id=eui64_b,
    )
    entry_b.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    dev_a = dev_reg.async_get_or_create(
        config_entry_id=entry_a.entry_id,
        connections={(dr.CONNECTION_ZIGBEE, eui64_a)},
        identifiers={(DOMAIN, eui64_a)},
        name="Legrand 3578 A",
    )
    dev_b = dev_reg.async_get_or_create(
        config_entry_id=entry_b.entry_id,
        connections={(dr.CONNECTION_ZIGBEE, eui64_b)},
        identifiers={(DOMAIN, eui64_b)},
        name="Legrand 3578 B",
    )

    with patch("custom_components.myhome.gateway.OWNGateway"):
        handler_a = MyHOMEGatewayHandler(hass, entry_a, generate_events=False, broadcast_resync=False)
    handler_a.gateway.serial = "00-12-4B-00-01-02-03-04"

    action_a = AsyncMock()
    action_b = AsyncMock()
    unsub_a = await async_attach_trigger(
        hass,
        {CONF_DEVICE_ID: dev_a.id, CONF_TYPE: CONF_CENTRALIZED_SHUTTER_OPEN},
        action_a,
        {"trigger_name": "zb_a_open"},
    )
    unsub_b = await async_attach_trigger(
        hass,
        {CONF_DEVICE_ID: dev_b.id, CONF_TYPE: CONF_CENTRALIZED_SHUTTER_OPEN},
        action_b,
        {"trigger_name": "zb_b_open"},
    )

    await handler_a._process_message(OWNMessage.parse("*2*1*0#9##"))
    await hass.async_block_till_done()

    action_a.assert_called_once()
    assert action_a.call_args[0][0]["trigger"]["event"]["gateway_mac"] == eui64_a
    action_b.assert_not_called()

    unsub_a()
    unsub_b()


@pytest.mark.asyncio
async def test_hyphenated_6octet_child_2digit_where_not_classified_as_eui64(
    hass: HomeAssistant,
) -> None:
    """Child devices with 6-octet hyphenated MAC + 2-digit WHO + 2-digit WHERE never look like bare EUI-64."""
    from custom_components.myhome.device_trigger import (
        _get_cen_address_from_device,
        _get_cen_family_from_device,
        _get_cen_info_from_device,
        _get_gateway_mac_from_device,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: "00-03-50-44-55-66"})
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    gw_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, "00:03:50:44:55:66")},
        identifiers={(DOMAIN, "00-03-50-44-55-66")},
        name="Wired Gateway",
    )

    cen_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "00-03-50-44-55-66-15-51")},
        via_device_id=gw_dev.id,
        name="CEN 51",
    )
    assert _get_gateway_mac_from_device(cen_dev) == "00:03:50:44:55:66"
    assert _get_cen_info_from_device(cen_dev) == (True, 51)
    assert _get_cen_address_from_device(cen_dev) == "51"
    assert _get_cen_family_from_device(cen_dev) == "15"

    cenplus_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "00-03-50-44-55-66-25-21")},
        via_device_id=gw_dev.id,
        name="CEN+ 21",
    )
    assert _get_gateway_mac_from_device(cenplus_dev) == "00:03:50:44:55:66"
    assert _get_cen_info_from_device(cenplus_dev) == (True, 21)
    assert _get_cen_address_from_device(cenplus_dev) == "21"
    assert _get_cen_family_from_device(cenplus_dev) == "25"

    # Non-scenario WHO 18 & WHO 16 children with 2-digit WHERE must be rejected
    for ident in ("00-03-50-44-55-66-18-51", "00-03-50-44-55-66-16-11"):
        non_scen = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, ident)},
            via_device_id=gw_dev.id,
            name=ident,
        )
        assert _get_gateway_mac_from_device(non_scen) is None
        assert _get_cen_info_from_device(non_scen) == (False, None)
        assert _get_cen_address_from_device(non_scen) is None
        assert _get_cen_family_from_device(non_scen) is None
        assert await async_get_triggers(hass, non_scen.id) == []

    # Real CEN event with normalized colon gateway_mac fires on the hyphenated child device
    action = AsyncMock()
    unsub = await async_attach_trigger(
        hass,
        {
            CONF_DEVICE_ID: cen_dev.id,
            CONF_TYPE: CONF_SHORT_PRESS,
            CONF_SUBTYPE: "button_1",
        },
        action,
        {"trigger_name": "cen_51"},
    )
    hass.bus.async_fire(
        "myhome_cen_event",
        {
            "event": CONF_SHORT_PRESS,
            "pushbutton": 1,
            "object": 51,
            "gateway_mac": "00:03:50:44:55:66",
        },
    )
    await hass.async_block_till_done()
    action.assert_called_once()
    unsub()


def test_repeated_who_yaml_device_identifiers_and_legacy_3part_prefix() -> None:
    """Repeated-WHO YAML identifiers parse cleanly from the left without len(parts) == 3 regressions."""
    from custom_components.myhome.device_trigger import (
        _get_cen_address_from_device,
        _get_cen_family_from_device,
        _get_cen_info_from_device,
        _get_gateway_mac_from_device,
    )

    dev_light = MagicMock()
    dev_light.via_device_id = "gw_id"
    dev_light.connections = set()
    dev_light.identifiers = {(DOMAIN, "00:03:50:aa:bb:cc-1-1-0015")}
    assert _get_gateway_mac_from_device(dev_light) is None
    assert _get_cen_info_from_device(dev_light) == (False, None)
    assert _get_cen_address_from_device(dev_light) is None
    assert _get_cen_family_from_device(dev_light) is None

    for ident, expected_mac, expected_addr, expected_family in (
        ("00:03:50:aa:bb:cc-15-15-51", "00:03:50:aa:bb:cc", 51, "15"),
        ("00:03:50:aa:bb:cc-25-25-21", "00:03:50:aa:bb:cc", 21, "25"),
        ("00-03-50-44-55-66-15-15-51", "00:03:50:44:55:66", 51, "15"),
        ("legacygw-15-7", "legacygw", 7, "15"),
    ):
        dev = MagicMock()
        dev.via_device_id = "gw_id"
        dev.connections = set()
        dev.identifiers = {(DOMAIN, ident)}
        assert _get_gateway_mac_from_device(dev) == expected_mac
        assert _get_cen_info_from_device(dev) == (True, expected_addr)
        assert _get_cen_address_from_device(dev) == str(expected_addr)
        assert _get_cen_family_from_device(dev) == expected_family


# ---------------------------------------------------------------------------
# WHO=1 Wall-Control Hold Device Triggers (Issue #1103)
# ---------------------------------------------------------------------------

_SCS_MAC_A = "00:03:50:aa:bb:cc"
_SCS_MAC_B = "00:03:50:11:22:33"
_EUI64_MAC = "00:12:4b:00:01:02:03:04"


def _create_registered_device_with_entities(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    identifiers: set[tuple[str, str]],
    entities: tuple[tuple[str, str, str, er.RegistryEntryDisabler | None], ...],
    via_device_id: str | None = None,
    name: str = "Test Device",
) -> dr.DeviceEntry:
    """Register a device and attached entity-registry entries for WHO=1 trigger tests."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=identifiers,
        via_device_id=via_device_id,
        name=name,
    )
    for ent_domain, ent_platform, unique_id, disabled_by in entities:
        ent_reg.async_get_or_create(
            ent_domain,
            ent_platform,
            unique_id,
            config_entry=entry,
            device_id=device.id,
            disabled_by=disabled_by,
        )
    return device


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "entities", "expected_target"),
    [
        (
            f"{_SCS_MAC_A}-1-12",
            (("light", DOMAIN, "light-12", None),),
            (_SCS_MAC_A, "12"),
        ),
        (
            f"{_SCS_MAC_A}-1-25",
            (("switch", DOMAIN, "switch-25", None),),
            (_SCS_MAC_A, "25"),
        ),
        (
            f"{_SCS_MAC_A}-1-13",
            (
                ("light", DOMAIN, "light-13", None),
                ("binary_sensor", DOMAIN, "pir-13", None),
            ),
            (_SCS_MAC_A, "13"),
        ),
        (
            f"{_SCS_MAC_A}-1-14",
            (("light", DOMAIN, "light-14-disabled", er.RegistryEntryDisabler.USER),),
            (_SCS_MAC_A, "14"),
        ),
        (
            f"{_SCS_MAC_A}-1-15",
            (("switch", DOMAIN, "switch-15-disabled", er.RegistryEntryDisabler.INTEGRATION),),
            (_SCS_MAC_A, "15"),
        ),
        (
            f"{_SCS_MAC_A}-1-1-0015",
            (("light", DOMAIN, "light-legacy-0015", None),),
            (_SCS_MAC_A, "0015"),
        ),
        (
            f"{_SCS_MAC_A}-1-0004",
            (("light", DOMAIN, "light-0004", None),),
            (_SCS_MAC_A, "04"),
        ),
        (
            f"{_SCS_MAC_A}-1-12#4#01",
            (("light", DOMAIN, "light-f422-01", None),),
            (_SCS_MAC_A, "12#4#01"),
        ),
        (
            f"{_SCS_MAC_A}-1-12#4#1",
            (("light", DOMAIN, "light-f422-1", None),),
            (_SCS_MAC_A, "12#4#01"),
        ),
        (
            "00-03-50-44-55-66-1-12",
            (("light", DOMAIN, "light-hyphen-12", None),),
            ("00:03:50:44:55:66", "12"),
        ),
    ],
)
async def test_who1_light_and_switch_devices_expose_hold_triggers(
    hass: HomeAssistant,
    identifier: str,
    entities: tuple[tuple[str, str, str, er.RegistryEntryDisabler | None], ...],
    expected_target: tuple[str, str],
) -> None:
    """WHO=1 point light/switch devices (including co-hosted PIR, disabled, legacy, F422) advertise 3 hold triggers."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    gw_dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, _SCS_MAC_A)},
        name="Gateway",
    )
    device = _create_registered_device_with_entities(
        hass,
        entry,
        identifiers={("other_domain", "foreign-id"), (DOMAIN, identifier)},
        entities=entities,
        via_device_id=gw_dev.id,
    )

    assert _get_who1_hold_target_from_device(hass, device) == expected_target

    triggers = await async_get_triggers(hass, device.id)
    assert [t[CONF_TYPE] for t in triggers] == [
        CONF_LIGHT_HOLD,
        CONF_LIGHT_HOLD_REPEAT,
        CONF_LIGHT_HOLD_RELEASE,
    ]
    for trig in triggers:
        assert trig[CONF_PLATFORM] == "device"
        assert trig[CONF_DOMAIN] == DOMAIN
        assert trig[CONF_DEVICE_ID] == device.id

    ha_triggers = await async_get_device_automations(
        hass, DeviceAutomationType.TRIGGER, [device.id]
    )
    myhome_ha_types = {
        t[CONF_TYPE] for t in ha_triggers[device.id] if t[CONF_DOMAIN] == DOMAIN
    }
    assert myhome_ha_types == LIGHT_HOLD_TRIGGER_TYPES


@pytest.mark.asyncio
async def test_who1_equivalent_duplicate_identifiers_converge_to_single_target(
    hass: HomeAssistant,
) -> None:
    """Two WHO=1 identifiers that canonicalize to the same target remain valid."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    device = _create_registered_device_with_entities(
        hass,
        entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-04"), (DOMAIN, f"{_SCS_MAC_A}-1-0004")},
        entities=(("light", DOMAIN, "light-04-dup", None),),
    )

    assert _get_who1_hold_target_from_device(hass, device) == (_SCS_MAC_A, "04")
    triggers = await async_get_triggers(hass, device.id)
    assert {t[CONF_TYPE] for t in triggers} == LIGHT_HOLD_TRIGGER_TYPES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifiers", "entities"),
    [
        # Lighting group (#1)
        ({(DOMAIN, f"{_SCS_MAC_A}-1-#1")}, (("light", DOMAIN, "grp-1", None),)),
        # Broadcast / area / invalid APL
        ({(DOMAIN, f"{_SCS_MAC_A}-1-0")}, (("light", DOMAIN, "gen-0", None),)),
        ({(DOMAIN, f"{_SCS_MAC_A}-1-4")}, (("light", DOMAIN, "area-4", None),)),
        ({(DOMAIN, f"{_SCS_MAC_A}-1-0016")}, (("light", DOMAIN, "bad-0016", None),)),
        # Double-prefixed corrupted legacy identifier
        ({(DOMAIN, f"{_SCS_MAC_A}-1-1-1-0015")}, (("light", DOMAIN, "bad-double-1", None),)),
        # ZigBee #9 WHERE on SCS or EUI-64 MAC
        ({(DOMAIN, f"{_SCS_MAC_A}-1-32818401#9")}, (("light", DOMAIN, "zb-scs-9", None),)),
        ({(DOMAIN, f"{_EUI64_MAC}-1-32818401#9")}, (("light", DOMAIN, "zb-eui-9", None),)),
        # Unloaded EUI-64 identifier with plain point WHERE
        ({(DOMAIN, f"{_EUI64_MAC}-1-12")}, (("light", DOMAIN, "eui-12", None),)),
        # Standalone PIR binary_sensor
        ({(DOMAIN, f"{_SCS_MAC_A}-1-21")}, (("binary_sensor", DOMAIN, "pir-only", None),)),
        # Lux sensor only
        ({(DOMAIN, f"{_SCS_MAC_A}-1-22")}, (("sensor", DOMAIN, "lux-only", None),)),
        # Impulse cover on WHO=1 relay
        ({(DOMAIN, f"{_SCS_MAC_A}-1-23")}, (("cover", DOMAIN, "impulse-cover", None),)),
        # Foreign-platform light on the device
        ({(DOMAIN, f"{_SCS_MAC_A}-1-24")}, (("light", "other_domain", "foreign-light", None),)),
        # WHO=4 thermo switch and WHO=9 aux switch
        ({(DOMAIN, f"{_SCS_MAC_A}-4-7#1")}, (("switch", DOMAIN, "thermo-sw", None),)),
        ({(DOMAIN, f"{_SCS_MAC_A}-9-1")}, (("switch", DOMAIN, "aux-sw", None),)),
        # Ambiguous multi-point WHO=1 device
        (
            {(DOMAIN, f"{_SCS_MAC_A}-1-12"), (DOMAIN, f"{_SCS_MAC_A}-1-13")},
            (("light", DOMAIN, "multi-point", None),),
        ),
        # Mixed valid point + invalid group identifier
        (
            {(DOMAIN, f"{_SCS_MAC_A}-1-12"), (DOMAIN, f"{_SCS_MAC_A}-1-#1")},
            (("light", DOMAIN, "mixed-group", None),),
        ),
    ],
)
async def test_who1_hold_trigger_exclusions(
    hass: HomeAssistant,
    identifiers: set[tuple[str, str]],
    entities: tuple[tuple[str, str, str, er.RegistryEntryDisabler | None], ...],
) -> None:
    """Non-point, ZigBee, PIR/lux/impulse-cover, WHO=4/9, and ambiguous devices offer no hold triggers."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    device = _create_registered_device_with_entities(
        hass,
        entry,
        identifiers=identifiers,
        entities=entities,
    )

    assert _get_who1_hold_target_from_device(hass, device) is None
    assert await async_get_triggers(hass, device.id) == []


@pytest.mark.asyncio
async def test_who1_hold_target_rejects_gateway_root_none_and_empty_id(
    hass: HomeAssistant,
) -> None:
    """Gateway roots, None devices, and missing/empty device IDs never expose hold triggers."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    gw_dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, _SCS_MAC_A)},
        name="F454",
    )
    gw_triggers = await async_get_triggers(hass, gw_dev.id)
    assert LIGHT_HOLD_TRIGGER_TYPES.isdisjoint({t[CONF_TYPE] for t in gw_triggers})
    assert _get_who1_hold_target_from_device(hass, gw_dev) is None
    assert _get_who1_hold_target_from_device(hass, None) is None

    empty_id_dev = SimpleNamespace(
        id="",
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        connections=set(),
    )
    assert _get_who1_hold_target_from_device(hass, empty_id_dev) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_unloaded_l4686sdk_retains_hold_triggers_while_zigbee_composite_excludes(
    hass: HomeAssistant,
) -> None:
    """Unloaded serial L4686SDK keeps hold/CEN triggers; unloaded ZigBee serial & composite entries are excluded."""
    # 1. Unloaded serial L4686SDK gateway (no runtime_data): keeps hold triggers and CEN triggers
    l4686_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: _SCS_MAC_A,
            CONF_SERIAL_PORT: "/dev/ttyUSB0",
            CONF_NAME: "BTicino L4686SDK",
        },
    )
    l4686_entry.add_to_hass(hass)
    l4686_gw = dr.async_get(hass).async_get_or_create(
        config_entry_id=l4686_entry.entry_id,
        identifiers={(DOMAIN, _SCS_MAC_A)},
        name="L4686SDK",
    )
    assert _is_zigbee_gateway_device(hass, l4686_gw) is False
    l4686_gw_triggers = await async_get_triggers(hass, l4686_gw.id)
    assert TRIGGER_TYPES <= {t[CONF_TYPE] for t in l4686_gw_triggers}

    l4686_light = _create_registered_device_with_entities(
        hass,
        l4686_entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        entities=(("light", DOMAIN, "l4686-light-12", None),),
        via_device_id=l4686_gw.id,
    )
    assert _get_who1_hold_target_from_device(hass, l4686_light) == (_SCS_MAC_A, "12")
    assert {
        t[CONF_TYPE] for t in await async_get_triggers(hass, l4686_light.id)
    } == LIGHT_HOLD_TRIGGER_TYPES

    # 2. Unloaded serial 3578 ZigBee gateway (no runtime_data): excludes hold triggers
    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: _EUI64_MAC,
            CONF_SERIAL_PORT: "/dev/ttyUSB1",
            CONF_NAME: "BTicino 3578",
        },
    )
    zb_entry.add_to_hass(hass)
    zb_light = _create_registered_device_with_entities(
        hass,
        zb_entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        entities=(("light", DOMAIN, "zb-serial-light-12", None),),
    )
    assert _is_zigbee_gateway_device(hass, zb_light) is True
    assert await async_get_triggers(hass, zb_light.id) == []

    # 3. Composite device (other_domain primary + unloaded ZigBee myhome entry in config_entries)
    other_entry = MockConfigEntry(domain="other_domain", data={})
    other_entry.add_to_hass(hass)
    composite_dev = dr.DeviceEntry(
        id="composite-zb-dev",
        config_entry_id=other_entry.entry_id,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        composite_subentries={
            other_entry.entry_id: {None},
            zb_entry.entry_id: {None},
        },
    )
    assert composite_dev.is_composite_device is True
    assert _is_zigbee_gateway_device(hass, composite_dev) is True
    assert _get_who1_hold_target_from_device(hass, composite_dev) is None

    # 4. Synthetic stub composite device with config_entries tuple
    stub_composite = SimpleNamespace(
        id="stub-composite-zb",
        config_entry_id=None,
        config_entries=(other_entry.entry_id, zb_entry.entry_id),
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        connections=set(),
    )
    assert _is_zigbee_gateway_device(hass, stub_composite) is True  # type: ignore[arg-type]

    # 5. Gateway runtime object without boolean is_zigbee_address_family falls back to serial_port / model check
    unknown_rt_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: _EUI64_MAC, CONF_SERIAL_PORT: "/dev/ttyUSB2", CONF_NAME: "Legrand 088328"},
    )
    unknown_rt_entry.add_to_hass(hass)
    unknown_rt_entry.runtime_data = SimpleNamespace(
        gateway=SimpleNamespace(is_zigbee_address_family=None)
    )
    unknown_rt_dev = _create_registered_device_with_entities(
        hass,
        unknown_rt_entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-16")},
        entities=(("light", DOMAIN, "unknown-rt-zb-light", None),),
    )
    assert _is_zigbee_gateway_device(hass, unknown_rt_dev) is True
    assert await async_get_triggers(hass, unknown_rt_dev.id) == []


@pytest.mark.asyncio
async def test_async_get_trigger_capabilities_and_probatio_serialization(
    hass: HomeAssistant,
) -> None:
    """Hold trigger capabilities serialize cleanly via probatio.to_field_list; CEN/gateway return {}."""
    assert await async_get_trigger_capabilities(hass, {CONF_TYPE: CONF_SHORT_PRESS}) == {}
    assert (
        await async_get_trigger_capabilities(
            hass, {CONF_TYPE: CONF_CENTRALIZED_SHUTTER_OPEN}
        )
        == {}
    )
    assert await async_get_trigger_capabilities(hass, {}) == {}

    for trig_type in sorted(LIGHT_HOLD_TRIGGER_TYPES):
        caps = await async_get_trigger_capabilities(hass, {CONF_TYPE: trig_type})
        assert "extra_fields" in caps
        fields = probatio.to_field_list(
            caps["extra_fields"], custom_serializer=cv.custom_serializer
        )
        by_name = {f["name"]: f for f in fields}
        assert set(by_name) == {CONF_DIRECTION, CONF_MIN_DURATION}

        dir_field = by_name[CONF_DIRECTION]
        assert dir_field["optional"] is True
        assert dir_field["default"] == LIGHT_HOLD_DIRECTION_ANY
        assert dir_field["selector"]["select"]["options"] == [
            LIGHT_HOLD_DIRECTION_ANY,
            LIGHT_HOLD_DIRECTION_UP,
            LIGHT_HOLD_DIRECTION_DOWN,
        ]
        assert dir_field["selector"]["select"]["mode"] == "dropdown"
        assert dir_field["selector"]["select"]["translation_key"] == "light_hold_direction"

        dur_field = by_name[CONF_MIN_DURATION]
        assert dur_field["optional"] is True
        assert dur_field["default"] == 0.0
        assert dur_field["selector"]["number"] == {
            "min": 0.0,
            "max": 60.0,
            "step": 0.5,
            "unit_of_measurement": "s",
            "mode": "box",
        }


@pytest.mark.parametrize(
    ("extra", "expected_dir", "expected_dur"),
    [
        ({}, LIGHT_HOLD_DIRECTION_ANY, 0.0),
        ({CONF_DIRECTION: LIGHT_HOLD_DIRECTION_UP, CONF_MIN_DURATION: 2.5}, LIGHT_HOLD_DIRECTION_UP, 2.5),
        ({CONF_DIRECTION: LIGHT_HOLD_DIRECTION_DOWN, CONF_MIN_DURATION: "5"}, LIGHT_HOLD_DIRECTION_DOWN, 5.0),
        ({CONF_MIN_DURATION: 0}, LIGHT_HOLD_DIRECTION_ANY, 0.0),
        ({CONF_MIN_DURATION: 60.0}, LIGHT_HOLD_DIRECTION_ANY, 60.0),
    ],
)
def test_light_hold_trigger_schema_valid(
    extra: dict[str, object], expected_dir: str, expected_dur: float
) -> None:
    """TRIGGER_SCHEMA validates light_hold configs and fills defaults."""
    base = {
        CONF_PLATFORM: "device",
        CONF_DOMAIN: DOMAIN,
        CONF_DEVICE_ID: "dev-12",
        CONF_TYPE: CONF_LIGHT_HOLD,
        **extra,
    }
    validated = TRIGGER_SCHEMA(base)
    assert validated[CONF_DIRECTION] == expected_dir
    assert validated[CONF_MIN_DURATION] == expected_dur


@pytest.mark.parametrize(
    ("extra",),
    [
        ({CONF_MIN_DURATION: True},),
        ({CONF_MIN_DURATION: False},),
        ({CONF_MIN_DURATION: -0.5},),
        ({CONF_MIN_DURATION: 60.5},),
        ({CONF_MIN_DURATION: "not-a-number"},),
        ({CONF_DIRECTION: "sideways"},),
    ],
)
def test_light_hold_trigger_schema_rejects_invalid_values(
    extra: dict[str, object],
) -> None:
    """TRIGGER_SCHEMA rejects bool min_duration, out-of-range durations, and invalid directions."""
    base = {
        CONF_PLATFORM: "device",
        CONF_DOMAIN: DOMAIN,
        CONF_DEVICE_ID: "dev-12",
        CONF_TYPE: CONF_LIGHT_HOLD,
        **extra,
    }
    with pytest.raises(Invalid):
        TRIGGER_SCHEMA(base)


@pytest.mark.asyncio
async def test_who1_simultaneous_multi_threshold_automation_and_early_release(
    hass: HomeAssistant,
) -> None:
    """Simultaneous 2.5 s + 5.0 s light_hold triggers fire once each at threshold, inspect trigger.event.hold_duration, and ignore early release."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    device = _create_registered_device_with_entities(
        hass,
        entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        entities=(("light", DOMAIN, "living-light-12", None),),
        name="Living Light 12",
    )

    recorded: list[dict[str, object]] = []

    async def record_service(call) -> None:
        recorded.append(dict(call.data))

    hass.services.async_register("test", "record_hold", record_service)

    config = {
        "automation": [
            {
                "alias": "Multi-threshold wall hold",
                "mode": "queued",
                "triggers": [
                    {
                        "trigger": "device",
                        "domain": DOMAIN,
                        "device_id": device.id,
                        "type": CONF_LIGHT_HOLD,
                        "direction": LIGHT_HOLD_DIRECTION_ANY,
                        "min_duration": 2.5,
                        "id": "room_off",
                    },
                    {
                        "trigger": "device",
                        "domain": DOMAIN,
                        "device_id": device.id,
                        "type": CONF_LIGHT_HOLD,
                        "direction": LIGHT_HOLD_DIRECTION_ANY,
                        "min_duration": 5.0,
                        "id": "all_off",
                    },
                ],
                "actions": [
                    {
                        "action": "test.record_hold",
                        "data": {
                            "trigger_id": "{{ trigger.id }}",
                            "hold_duration": "{{ trigger.event.hold_duration }}",
                            "direction": "{{ trigger.event.direction }}",
                            "where": "{{ trigger.event.where }}",
                            "repeat_count": "{{ trigger.event.repeat_count }}",
                        },
                    }
                ],
            }
        ]
    }

    assert await async_setup_component(hass, "automation", config)
    await hass.async_block_till_done()

    def _fire(ev_name: str, duration: float, repeat_count: int) -> None:
        hass.bus.async_fire(
            EVENT_LIGHT_HOLD,
            {
                "event": ev_name,
                "direction": LIGHT_HOLD_DIRECTION_UP,
                "hold_duration": duration,
                "step_elapsed": round(duration - 0.5, 3),
                "repeat_count": repeat_count,
                "where": "12",
                "gateway_mac": _SCS_MAC_A,
                "entry_id": entry.entry_id,
            },
        )

    # 1. Early release (1.54 s) -> neither threshold fires
    _fire(LIGHT_HOLD_EVENT_START, 0.5, 1)
    _fire(LIGHT_HOLD_EVENT_REPEAT, 1.02, 2)
    _fire(LIGHT_HOLD_EVENT_REPEAT, 1.54, 3)
    _fire(LIGHT_HOLD_EVENT_RELEASE, 1.54, 3)
    await hass.async_block_till_done()
    assert recorded == []

    # 2. Full Trace-2 cadence (6.23 s) -> room_off fires ONCE at 2.59 s, all_off fires ONCE at 5.21 s
    _fire(LIGHT_HOLD_EVENT_START, 0.5, 1)
    for idx, dur in enumerate(
        (1.02, 1.54, 2.07, 2.59, 3.11, 3.63, 4.16, 4.68, 5.21, 5.72, 6.23),
        start=2,
    ):
        _fire(LIGHT_HOLD_EVENT_REPEAT, dur, idx)
    _fire(LIGHT_HOLD_EVENT_RELEASE, 6.23, 12)
    await hass.async_block_till_done()

    assert recorded == [
        {
            "trigger_id": "room_off",
            "hold_duration": 2.59,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "where": 12,
            "repeat_count": 5,
        },
        {
            "trigger_id": "all_off",
            "hold_duration": 5.21,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "where": 12,
            "repeat_count": 10,
        },
    ]

    # 3. Second session starts cleanly after hold_release reset
    recorded.clear()
    _fire(LIGHT_HOLD_EVENT_START, 0.5, 1)
    _fire(LIGHT_HOLD_EVENT_REPEAT, 2.60, 5)
    _fire(LIGHT_HOLD_EVENT_RELEASE, 2.60, 5)
    await hass.async_block_till_done()
    assert [r["trigger_id"] for r in recorded] == ["room_off"]
    assert recorded[0]["hold_duration"] == 2.6


@pytest.mark.asyncio
async def test_who1_light_hold_direction_reversal_latch_reset_and_reentrancy(
    hass: HomeAssistant,
) -> None:
    """Latch resets on hold_start/hold_release BEFORE direction check and sets fired before dispatching."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    device = _create_registered_device_with_entities(
        hass,
        entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-04")},
        entities=(("light", DOMAIN, "dimmer-04", None),),
    )

    received: list[dict[str, object]] = []
    reentered = False

    @callback
    def reentrant_action(variables: dict[str, object], _context: Context) -> None:
        nonlocal reentered
        received.append(dict(variables["trigger"]["event"]))  # type: ignore[index]
        if not reentered:
            reentered = True
            # Synchronously fire a nested hold_repeat in the same session: must NOT double-fire
            hass.bus.async_fire(
                EVENT_LIGHT_HOLD,
                {
                    "event": LIGHT_HOLD_EVENT_REPEAT,
                    "direction": LIGHT_HOLD_DIRECTION_UP,
                    "hold_duration": 1.0,
                    "where": "0004",
                    "gateway_mac": _SCS_MAC_A.upper(),
                },
            )

    unsub = await async_attach_trigger(
        hass,
        {
            CONF_DEVICE_ID: device.id,
            CONF_TYPE: CONF_LIGHT_HOLD,
            CONF_DIRECTION: LIGHT_HOLD_DIRECTION_UP,
            CONF_MIN_DURATION: 0.0,
        },
        reentrant_action,
        {"id": "up_hold"},
    )

    # 1. Start UP -> fires once (and nested synchronous hold_repeat does NOT double-fire)
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_START,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 0.5,
            "where": "0004",
            "gateway_mac": "00-03-50-AA-BB-CC",
        },
    )
    await hass.async_block_till_done()
    assert len(received) == 1
    assert received[0]["hold_duration"] == 0.5

    # 2. Additional UP repeat stays latched
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_REPEAT,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 1.5,
            "where": "04",
            "gateway_mac": _SCS_MAC_A,
        },
    )
    await hass.async_block_till_done()
    assert len(received) == 1

    # 3. Direction reversal: hold_start(DOWN) arrives WITHOUT prior hold_release ->
    #    resets latch BEFORE direction filtering, does not fire on DOWN, allows next UP to fire
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_START,
            "direction": LIGHT_HOLD_DIRECTION_DOWN,
            "hold_duration": 0.5,
            "where": "04",
            "gateway_mac": _SCS_MAC_A,
        },
    )
    await hass.async_block_till_done()
    assert len(received) == 1

    # Next UP event now fires because hold_start(DOWN) cleared the latch
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_REPEAT,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 1.0,
            "where": "04",
            "gateway_mac": _SCS_MAC_A,
        },
    )
    await hass.async_block_till_done()
    assert len(received) == 2

    # 4. hold_release(DOWN) also clears latch BEFORE direction check, then hold_start(UP) fires
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_RELEASE,
            "direction": LIGHT_HOLD_DIRECTION_DOWN,
            "hold_duration": 1.5,
            "where": "04",
            "gateway_mac": _SCS_MAC_A,
        },
    )
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_START,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 0.5,
            "where": "04",
            "gateway_mac": _SCS_MAC_A,
        },
    )
    await hass.async_block_till_done()
    assert len(received) == 3

    # 5. Unknown event name & malformed/NaN/bool durations & missing MAC are ignored cleanly
    for bad_payload in (
        {"event": "unknown_evt", "direction": "up", "hold_duration": 1.0, "where": "04", "gateway_mac": _SCS_MAC_A},
        {"event": LIGHT_HOLD_EVENT_START, "direction": "up", "hold_duration": True, "where": "04", "gateway_mac": _SCS_MAC_A},
        {"event": LIGHT_HOLD_EVENT_START, "direction": "up", "hold_duration": "1.0", "where": "04", "gateway_mac": _SCS_MAC_A},
        {"event": LIGHT_HOLD_EVENT_START, "direction": "up", "hold_duration": float("nan"), "where": "04", "gateway_mac": _SCS_MAC_A},
        {"event": LIGHT_HOLD_EVENT_START, "direction": "up", "hold_duration": 1.0, "where": "04"},
        {"event": LIGHT_HOLD_EVENT_START, "direction": "up", "hold_duration": 1.0, "where": "12", "gateway_mac": _SCS_MAC_A},
    ):
        hass.bus.async_fire(EVENT_LIGHT_HOLD, bad_payload)
    await hass.async_block_till_done()
    assert len(received) == 3

    unsub()
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_START,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 0.5,
            "where": "04",
            "gateway_mac": _SCS_MAC_A,
        },
    )
    await hass.async_block_till_done()
    assert len(received) == 3


@pytest.mark.asyncio
async def test_who1_light_hold_repeat_and_release_filtering(
    hass: HomeAssistant,
) -> None:
    """light_hold_repeat and light_hold_release filter strictly by event type, direction, and min_duration."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    device = _create_registered_device_with_entities(
        hass,
        entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12#4#01")},
        entities=(("switch", DOMAIN, "f422-switch-12", None),),
    )

    repeat_action = AsyncMock()
    release_action = AsyncMock()
    unsub_repeat = await async_attach_trigger(
        hass,
        {
            CONF_DEVICE_ID: device.id,
            CONF_TYPE: CONF_LIGHT_HOLD_REPEAT,
            CONF_DIRECTION: LIGHT_HOLD_DIRECTION_DOWN,
            CONF_MIN_DURATION: 1.5,
        },
        repeat_action,
        {"trigger_data": {"id": "rep"}},
    )
    unsub_release = await async_attach_trigger(
        hass,
        {
            CONF_DEVICE_ID: device.id,
            CONF_TYPE: CONF_LIGHT_HOLD_RELEASE,
            CONF_DIRECTION: LIGHT_HOLD_DIRECTION_UP,
            CONF_MIN_DURATION: 2.0,
        },
        release_action,
        {"trigger_data": {"id": "rel"}},
    )

    ctx_rep = Context()
    ctx_rel = Context()
    events = (
        (LIGHT_HOLD_EVENT_START, LIGHT_HOLD_DIRECTION_DOWN, 0.5, "12#4#1", None),
        (LIGHT_HOLD_EVENT_REPEAT, LIGHT_HOLD_DIRECTION_DOWN, 1.0, "12#4#1", None),
        (LIGHT_HOLD_EVENT_REPEAT, LIGHT_HOLD_DIRECTION_UP, 2.0, "12#4#1", None),
        (LIGHT_HOLD_EVENT_REPEAT, LIGHT_HOLD_DIRECTION_DOWN, 1.5, "12#4#1", ctx_rep),
        (LIGHT_HOLD_EVENT_REPEAT, LIGHT_HOLD_DIRECTION_DOWN, 2.0, "12#4#01", ctx_rep),
        (LIGHT_HOLD_EVENT_RELEASE, LIGHT_HOLD_DIRECTION_DOWN, 2.5, "12#4#01", None),
        (LIGHT_HOLD_EVENT_RELEASE, LIGHT_HOLD_DIRECTION_UP, 1.9, "12#4#01", None),
        (LIGHT_HOLD_EVENT_RELEASE, LIGHT_HOLD_DIRECTION_UP, 2.0, "12#4#01", ctx_rel),
    )
    for ev_name, direction, duration, where, ctx in events:
        hass.bus.async_fire(
            EVENT_LIGHT_HOLD,
            {
                "event": ev_name,
                "direction": direction,
                "hold_duration": duration,
                "where": where,
                "gateway_mac": _SCS_MAC_A,
            },
            context=ctx,
        )
    await hass.async_block_till_done()

    assert repeat_action.await_count == 2
    assert [
        c.args[0]["trigger"]["event"]["hold_duration"]
        for c in repeat_action.await_args_list
    ] == [1.5, 2.0]
    assert repeat_action.await_args_list[0].args[1] == ctx_rep

    assert release_action.await_count == 1
    assert release_action.await_args_list[0].args[0]["trigger"]["id"] == "rel"
    assert release_action.await_args_list[0].args[0]["trigger"]["event"]["hold_duration"] == 2.0
    assert release_action.await_args_list[0].args[1] == ctx_rel

    unsub_repeat()
    unsub_release()


@pytest.mark.asyncio
async def test_who1_light_hold_multi_gateway_and_warm_standby_isolation(
    hass: HomeAssistant,
) -> None:
    """Multi-gateway plants isolate identical WHERE points by gateway_mac, and standby failover routes to primary's MAC."""
    entry_primary = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry_other = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_B})
    entry_primary.add_to_hass(hass)
    entry_other.add_to_hass(hass)

    dev_primary = _create_registered_device_with_entities(
        hass,
        entry_primary,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        entities=(("light", DOMAIN, "primary-light-12", None),),
    )
    dev_other = _create_registered_device_with_entities(
        hass,
        entry_other,
        identifiers={(DOMAIN, f"{_SCS_MAC_B}-1-12")},
        entities=(("light", DOMAIN, "other-light-12", None),),
    )

    action_primary = AsyncMock()
    action_other = AsyncMock()
    unsub_primary = await async_attach_trigger(
        hass,
        {CONF_DEVICE_ID: dev_primary.id, CONF_TYPE: CONF_LIGHT_HOLD},
        action_primary,
        {"id": "primary"},
    )
    unsub_other = await async_attach_trigger(
        hass,
        {CONF_DEVICE_ID: dev_other.id, CONF_TYPE: CONF_LIGHT_HOLD},
        action_other,
        {"id": "other"},
    )

    # Event attributed to primary (e.g. direct or via warm-standby failover) -> only primary fires
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_START,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 0.5,
            "where": "12",
            "gateway_mac": _SCS_MAC_A,
            "entry_id": entry_primary.entry_id,
        },
    )
    await hass.async_block_till_done()
    action_primary.assert_called_once()
    action_other.assert_not_called()

    # Event from standby / second gateway MAC -> only other fires, primary unaffected
    action_primary.reset_mock()
    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_START,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 0.5,
            "where": "12",
            "gateway_mac": _SCS_MAC_B,
            "entry_id": entry_other.entry_id,
        },
    )
    await hass.async_block_till_done()
    action_primary.assert_not_called()
    action_other.assert_called_once()

    unsub_primary()
    unsub_other()


@pytest.mark.asyncio
async def test_who1_light_hold_deleted_or_invalid_device_fails_closed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Missing, deleted, or non-WHO=1 devices fail closed with a warning and noop unsubscribe."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: _SCS_MAC_A})
    entry.add_to_hass(hass)
    pir_dev = _create_registered_device_with_entities(
        hass,
        entry,
        identifiers={(DOMAIN, f"{_SCS_MAC_A}-1-12")},
        entities=(("binary_sensor", DOMAIN, "pir-fail-closed", None),),
    )

    action = AsyncMock()
    unsubs = [
        await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: "deleted-device-id", CONF_TYPE: CONF_LIGHT_HOLD},
            action,
            {"id": "deleted_hold"},
        ),
        await async_attach_trigger(
            hass,
            {CONF_DEVICE_ID: pir_dev.id, CONF_TYPE: CONF_LIGHT_HOLD_REPEAT},
            action,
            {"id": "pir_hold"},
        ),
        await async_attach_trigger(
            hass,
            {CONF_TYPE: CONF_LIGHT_HOLD_RELEASE},
            action,
            {"id": "no_dev_hold"},
        ),
    ]

    hass.bus.async_fire(
        EVENT_LIGHT_HOLD,
        {
            "event": LIGHT_HOLD_EVENT_START,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "hold_duration": 3.0,
            "where": "12",
            "gateway_mac": _SCS_MAC_A,
        },
    )
    await hass.async_block_till_done()
    action.assert_not_called()
    assert "deleted-device-id" in caplog.text
    assert pir_dev.id in caplog.text

    for unsub in unsubs:
        unsub()



