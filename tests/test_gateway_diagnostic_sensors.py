"""Tests for gateway-level diagnostic sensors (Connected since & Event connections, #1108)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    STATE_UNAVAILABLE,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from OWNd.message import OWNMessage
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.myhome.const import (
    CONF_BAUDRATE,
    CONF_BUS_TOPOLOGY,
    CONF_DELEGATED_WHOS,
    CONF_GATEWAY_ROLE,
    CONF_PRIMARY_GATEWAY,
    CONF_SERIAL_PORT,
    DEFAULT_BAUDRATE,
    DOMAIN,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.gateway import AVAILABILITY_GRACE, MyHOMEGatewayHandler

MAC_PRIMARY = "00:03:50:11:22:33"
MAC_STANDBY = "00:03:50:44:55:66"
MAC_SECONDARY = "00:03:50:77:88:99"
EUI64_SERIAL = "00:03:50:00:01:02:03:04"
SERIAL_PORT = "/dev/serial/by-id/usb-BTicino_3578-if00"


def _make_lan_entry(
    mac: str = MAC_PRIMARY,
    *,
    host: str = "192.168.1.10",
    name: str = "F454",
    options: dict | None = None,
) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"{name} Gateway",
        data={
            CONF_HOST: host,
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: mac,
            CONF_NAME: name,
        },
        options=options or {},
        unique_id=mac,
    )


async def _setup_lan_entry(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    listening_loop_side_effect=None,
) -> MyHOMEGatewayHandler:
    entry.add_to_hass(hass)
    loop_mock = (
        AsyncMock(side_effect=listening_loop_side_effect)
        if listening_loop_side_effect is not None
        else AsyncMock()
    )
    with (
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            new=AsyncMock(return_value={"Success": True, "Message": None}),
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", loop_mock),
        patch.object(MyHOMEGatewayHandler, "sending_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send_status_request", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry.runtime_data.gateway


async def _enable_and_reload_lan_entry(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    entity_id: str,
) -> MyHOMEGatewayHandler:
    """Enable a disabled-by-default entity and consume HA's debounced reload timer."""
    er.async_get(hass).async_update_entity(entity_id, disabled_by=None)
    with (
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            new=AsyncMock(return_value={"Success": True, "Message": None}),
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send_status_request", AsyncMock()),
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
        await hass.async_block_till_done()
    return entry.runtime_data.gateway


def _entity_id_for(hass: HomeAssistant, mac: str, key: str) -> str:
    reg = er.async_get(hass)
    eid = reg.async_get_entity_id("sensor", DOMAIN, f"{mac}-gateway-{key}")
    assert eid is not None, f"Missing sensor entity for {mac}-gateway-{key}"
    return eid


class _FakeSerialTransport:
    """Minimal AsyncSerialTransport double for 3578 serial gateway tests."""

    def __init__(
        self,
        *,
        port: str,
        baudrate: int,
        log_id: str,
        logger,
        gateway,
        on_state_change,
        raw_frame_callback,
        busy_retry: bool,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.log_id = log_id
        self.gateway = gateway
        self.on_state_change = on_state_change
        self.raw_frame_callback = raw_frame_callback
        self.busy_retry = busy_retry
        self.is_connected = False
        self.last_error = None
        self.firmware_version = "1.0.0"
        self._listeners: list = []

    async def connect(self) -> bool:
        self.is_connected = True
        return True

    async def disconnect(self) -> None:
        self.is_connected = False

    def register_listener(self, cb):
        self._listeners.append(cb)

        def _unsub() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unsub

    async def send(self, *args, **kwargs):
        return True

    def emit_message(self, msg) -> None:
        for cb in list(self._listeners):
            cb(msg)


@pytest.mark.asyncio
async def test_standalone_gateway_diagnostic_sensors_metadata_and_initial_connect(
    hass: HomeAssistant,
) -> None:
    """Standalone gateway gets Connected since (enabled) and Event connections (disabled) directly on the gateway device."""
    entry = _make_lan_entry(MAC_PRIMARY, name="F454")
    gw = await _setup_lan_entry(hass, entry)

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")
    count_eid = _entity_id_for(hass, MAC_PRIMARY, "event_connections")

    conn_reg = ent_reg.async_get(conn_eid)
    count_reg = ent_reg.async_get(count_eid)
    assert conn_reg is not None
    assert count_reg is not None

    # Directly attached to the gateway device (no extra child device created)
    assert conn_reg.device_id == gw.device_registry_id
    assert count_reg.device_id == gw.device_registry_id
    devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    assert len(devices) == 1
    assert devices[0].id == gw.device_registry_id

    # Entity metadata
    assert conn_reg.entity_category is EntityCategory.DIAGNOSTIC
    assert conn_reg.original_device_class == SensorDeviceClass.TIMESTAMP
    assert conn_reg.disabled_by is None
    assert conn_reg.has_entity_name is True

    assert count_reg.entity_category is EntityCategory.DIAGNOSTIC
    assert count_reg.original_device_class is None
    assert count_reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert count_reg.has_entity_name is True

    # Before event session connects: unavailable
    state_before = hass.states.get(conn_eid)
    assert state_before is not None
    assert state_before.state == STATE_UNAVAILABLE
    assert hass.states.get(count_eid) is None  # disabled by default

    # Initial connect records exact UTC timestamp and increments event_connections once
    t1 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    state_up = hass.states.get(conn_eid)
    assert state_up is not None
    parsed = dt_util.parse_datetime(state_up.state)
    assert parsed == t1
    assert parsed is not None and parsed.tzinfo == UTC
    assert gw.connected_since == t1
    assert gw.event_connections == 1

    # Duplicate on_state_change(True) must NOT overwrite connected_since or double-increment
    t_dup = t1 + timedelta(seconds=5)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t_dup):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert gw.connected_since == t1
    assert gw.event_connections == 1
    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t1

    # Enable event_connections sensor and reload to verify TOTAL_INCREASING state
    gw2 = await _enable_and_reload_lan_entry(hass, entry, count_eid)
    assert hass.states.get(count_eid).state == STATE_UNAVAILABLE

    t2 = datetime(2026, 6, 1, 10, 5, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t2):
        gw2._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    count_state = hass.states.get(count_eid)
    assert count_state is not None
    assert count_state.state == "1"
    assert count_state.attributes["state_class"] == SensorStateClass.TOTAL_INCREASING
    assert "device_class" not in count_state.attributes


@pytest.mark.asyncio
async def test_brief_disconnect_reconnect_updates_timestamp_without_flapping_availability(
    hass: HomeAssistant,
) -> None:
    """Brief (<60s) disconnect + reconnect updates Connected since & counter without firing availability_signal."""
    entry = _make_lan_entry(MAC_PRIMARY)
    await _setup_lan_entry(hass, entry)

    conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")
    count_eid = _entity_id_for(hass, MAC_PRIMARY, "event_connections")
    gw = await _enable_and_reload_lan_entry(hass, entry, count_eid)

    t1 = datetime(2026, 6, 1, 11, 0, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    avail_flaps: list[int] = []
    unsub = async_dispatcher_connect(
        hass, gw.availability_signal, lambda: avail_flaps.append(1)
    )
    try:
        # Disconnect and stay down 30s (< 60s grace)
        gw._on_event_connection_state_change(False)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
        await hass.async_block_till_done()

        assert gw.own_available is True
        assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t1
        assert hass.states.get(count_eid).state == "1"
        assert avail_flaps == []

        # Reconnect within grace window: diagnostic sensors update, bus entities do NOT flap
        t2 = t1 + timedelta(seconds=30)
        with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t2):
            gw._on_event_connection_state_change(True)
        await hass.async_block_till_done()

        assert gw.own_available is True
        assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t2
        assert hass.states.get(count_eid).state == "2"
        assert avail_flaps == []
    finally:
        unsub()


@pytest.mark.asyncio
async def test_inband_reconnect_updates_timestamp_and_counter_via_session_runner(
    hass: HomeAssistant,
) -> None:
    """OWNd in-band socket recycle (is_connected stays True) updates Connected since & Event connections."""
    entry = _make_lan_entry(MAC_PRIMARY)
    gw = await _setup_lan_entry(hass, entry)
    conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")

    t1 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 12, 1, 0, tzinfo=UTC)

    avail_flaps: list[int] = []
    unsub = async_dispatcher_connect(
        hass, gw.availability_signal, lambda: avail_flaps.append(1)
    )
    try:
        # Simulate EventSessionRunner._read_event_session: connect -> None (in-band reconnect) -> stop
        class _FakeEventSession:
            is_connected = True
            last_error = None
            _stream_reader = object()
            _stream_writer = MagicMock(is_closing=MagicMock(return_value=False))

            def __init__(self) -> None:
                self._calls = 0

            async def connect(self):
                return {"Success": True}

            async def get_next(self):
                self._calls += 1
                if self._calls == 1:
                    return None  # OWNd recycled the socket in-band without flipping is_connected
                gw._event_runner._terminate_listener = True
                return None

        session = _FakeEventSession()
        times = iter([t1, t2])
        with (
            patch(
                "custom_components.myhome.gateway.dt_util.utcnow",
                side_effect=lambda: next(times),
            ),
            patch.object(gw, "_request_gateway_identity", MagicMock()),
        ):
            await gw._event_runner._read_event_session(session)
        await hass.async_block_till_done()

        assert gw.event_connections == 2
        assert gw.connected_since == t2
        assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t2
        # Only the initial False->True availability transition fired availability_signal
        assert len(avail_flaps) == 1

        # In-band reconnect after shutdown (_terminate_listener=True) is ignored
        t3 = t2 + timedelta(seconds=10)
        with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t3):
            gw._on_event_inband_reconnect()
        assert gw.event_connections == 2
        assert gw.connected_since == t2
    finally:
        unsub()


@pytest.mark.asyncio
async def test_sustained_disconnect_turns_unavailable_and_recovers_with_new_timestamp(
    hass: HomeAssistant,
) -> None:
    """Outage past AVAILABILITY_GRACE turns both diagnostic sensors unavailable; recovery updates timestamp & counter."""
    entry = _make_lan_entry(MAC_PRIMARY)
    await _setup_lan_entry(hass, entry)

    conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")
    count_eid = _entity_id_for(hass, MAC_PRIMARY, "event_connections")
    gw = await _enable_and_reload_lan_entry(hass, entry, count_eid)

    t1 = datetime(2026, 6, 1, 13, 0, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t1
    assert hass.states.get(count_eid).state == "1"

    # Drop connection and advance past 60s grace
    gw._on_event_connection_state_change(False)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=AVAILABILITY_GRACE + 1)
    )
    await hass.async_block_till_done()

    assert gw.own_available is False
    assert hass.states.get(conn_eid).state == STATE_UNAVAILABLE
    assert hass.states.get(count_eid).state == STATE_UNAVAILABLE

    # Reconnect after outage: new timestamp and monotonically incremented counter
    t2 = datetime(2026, 6, 1, 13, 2, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t2):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert gw.own_available is True
    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t2
    assert hass.states.get(count_eid).state == "2"


@pytest.mark.asyncio
async def test_shared_bus_primary_down_with_warm_standby_up_is_not_masked(
    hass: HomeAssistant, tmp_path
) -> None:
    """Primary diagnostic sensor turns unavailable independently of warm standby masking; standby has its own sensor."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        f"{MAC_PRIMARY}:\n  light:\n    l1:\n      where: '12'\n      name: 'Hall Light'\n",
        encoding="utf-8",
    )
    primary_entry = _make_lan_entry(
        MAC_PRIMARY,
        host="192.168.1.10",
        name="F454",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            "file_path": str(yaml_file),
        },
    )
    standby_entry = _make_lan_entry(
        MAC_STANDBY,
        host="192.168.1.11",
        name="F459",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
        },
    )

    primary_gw = await _setup_lan_entry(hass, primary_entry)
    standby_gw = await _setup_lan_entry(hass, standby_entry)

    primary_conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")
    standby_conn_eid = _entity_id_for(hass, MAC_STANDBY, "connected_since")
    standby_count_eid = _entity_id_for(hass, MAC_STANDBY, "event_connections")

    # Warm standby has zero bus entities, yet owns both gateway diagnostic sensors on its own device
    ent_reg = er.async_get(hass)
    standby_entries = er.async_entries_for_config_entry(ent_reg, standby_entry.entry_id)
    assert {e.entity_id for e in standby_entries} == {standby_conn_eid, standby_count_eid}
    assert ent_reg.async_get(standby_conn_eid).device_id == standby_gw.device_registry_id
    assert ent_reg.async_get(standby_count_eid).disabled_by is er.RegistryEntryDisabler.INTEGRATION

    t1 = datetime(2026, 6, 1, 14, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 14, 0, 5, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        primary_gw._on_event_connection_state_change(True)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t2):
        standby_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert dt_util.parse_datetime(hass.states.get(primary_conn_eid).state) == t1
    assert dt_util.parse_datetime(hass.states.get(standby_conn_eid).state) == t2
    assert hass.states.get("light.hall_light").state != STATE_UNAVAILABLE

    # Primary drops past grace while warm standby remains connected
    primary_gw._on_event_connection_state_change(False)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=AVAILABILITY_GRACE + 1)
    )
    await hass.async_block_till_done()

    # Bus light stays available via standby failover, while Primary's diagnostic sensor turns unavailable
    assert primary_gw.available is True
    assert primary_gw.own_available is False
    assert hass.states.get("light.hall_light").state != STATE_UNAVAILABLE
    assert hass.states.get(primary_conn_eid).state == STATE_UNAVAILABLE
    # Standby's diagnostic sensor stays available with its own timestamp
    assert dt_util.parse_datetime(hass.states.get(standby_conn_eid).state) == t2

    # Primary failback restores Primary's diagnostic sensor with a new UTC timestamp
    t3 = datetime(2026, 6, 1, 14, 3, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t3):
        primary_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert dt_util.parse_datetime(hass.states.get(primary_conn_eid).state) == t3
    assert dt_util.parse_datetime(hass.states.get(standby_conn_eid).state) == t2

    # Standby drops past grace while Primary remains connected: only Standby's sensor goes unavailable
    standby_gw._on_event_connection_state_change(False)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=AVAILABILITY_GRACE + 1)
    )
    await hass.async_block_till_done()

    assert standby_gw.own_available is False
    assert hass.states.get(standby_conn_eid).state == STATE_UNAVAILABLE
    assert dt_util.parse_datetime(hass.states.get(primary_conn_eid).state) == t3


@pytest.mark.asyncio
async def test_shared_bus_secondary_gateway_has_own_diagnostic_sensors(
    hass: HomeAssistant,
) -> None:
    """Shared-bus secondary gateway exposes its own independent diagnostic sensors."""
    primary_entry = _make_lan_entry(
        MAC_PRIMARY,
        host="192.168.1.10",
        name="F454",
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    secondary_entry = _make_lan_entry(
        MAC_SECONDARY,
        host="192.168.1.12",
        name="MH202",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            CONF_DELEGATED_WHOS: [16],
        },
    )

    primary_gw = await _setup_lan_entry(hass, primary_entry)
    secondary_gw = await _setup_lan_entry(hass, secondary_entry)

    sec_conn_eid = _entity_id_for(hass, MAC_SECONDARY, "connected_since")
    pri_conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")

    t1 = datetime(2026, 6, 1, 15, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 15, 0, 10, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        primary_gw._on_event_connection_state_change(True)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t2):
        secondary_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert dt_util.parse_datetime(hass.states.get(pri_conn_eid).state) == t1
    assert dt_util.parse_datetime(hass.states.get(sec_conn_eid).state) == t2
    assert er.async_get(hass).async_get(sec_conn_eid).device_id == secondary_gw.device_registry_id


@pytest.mark.asyncio
async def test_runtime_auth_refusal_immediately_marks_diagnostic_sensors_unavailable(
    hass: HomeAssistant,
) -> None:
    """Runtime password refusal turns Connected since unavailable immediately (no 60s grace) and blocks late reconnects."""
    entry = _make_lan_entry(MAC_PRIMARY)
    gw = await _setup_lan_entry(hass, entry)
    conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")

    t1 = datetime(2026, 6, 1, 16, 0, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t1

    with patch.object(entry, "async_start_reauth"):
        gw._on_auth_refused("password_error", "event")
    await hass.async_block_till_done()

    assert gw.own_available is False
    assert hass.states.get(conn_eid).state == STATE_UNAVAILABLE

    # Late reconnect callbacks after auth refusal are ignored
    t2 = t1 + timedelta(seconds=5)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t2):
        gw._on_event_connection_state_change(True)
        gw._on_event_inband_reconnect()
    await hass.async_block_till_done()

    assert gw.own_available is False
    assert gw.event_connections == 1
    assert hass.states.get(conn_eid).state == STATE_UNAVAILABLE


@pytest.mark.asyncio
async def test_boot_time_config_entry_not_ready_leaves_sensor_unavailable(
    hass: HomeAssistant,
) -> None:
    """When boot-time setup raises ConfigEntryNotReady, an already-registered Connected since sensor is unavailable."""
    entry = _make_lan_entry(MAC_PRIMARY)
    gw = await _setup_lan_entry(hass, entry)
    conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")

    t1 = datetime(2026, 6, 1, 17, 0, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # Next startup attempt fails connectivity test -> ConfigEntryNotReady (SETUP_RETRY)
    with patch(
        "custom_components.myhome.gateway.OWNSession.test_connection",
        new=AsyncMock(side_effect=ConnectionError("refused")),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert hass.states.get(conn_eid).state == STATE_UNAVAILABLE


@pytest.mark.asyncio
async def test_serial_openzigbee_3578_gateway_diagnostic_sensors_lifecycle(
    hass: HomeAssistant,
) -> None:
    """USB/serial OpenZigBee 3578 gateway gets Connected since & Event connections through its full reconnect lifecycle."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="3578 Gateway",
        data={
            CONF_SERIAL_PORT: SERIAL_PORT,
            CONF_BAUDRATE: DEFAULT_BAUDRATE,
            CONF_MAC: EUI64_SERIAL,
            CONF_NAME: "3578",
        },
        unique_id=EUI64_SERIAL,
    )
    entry.add_to_hass(hass)

    transports: list[_FakeSerialTransport] = []

    def _make_transport(**kwargs):
        tr = _FakeSerialTransport(**kwargs)
        transports.append(tr)
        return tr

    with (
        patch(
            "custom_components.myhome.gateway_serial.AsyncSerialTransport",
            side_effect=_make_transport,
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send_status_request", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    gw: MyHOMEGatewayHandler = entry.runtime_data.gateway
    assert gw.is_serial_transport is True
    assert gw.serial_runtime is not None
    assert len(transports) == 1

    conn_eid = _entity_id_for(hass, EUI64_SERIAL, "connected_since")
    count_eid = _entity_id_for(hass, EUI64_SERIAL, "event_connections")
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(conn_eid).device_id == gw.device_registry_id
    assert ent_reg.async_get(count_eid).device_id == gw.device_registry_id
    assert ent_reg.async_get(count_eid).disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # Drive real SerialEventAdapter adopt + disconnect + reconnect
    t1 = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)
    adapter = gw.serial_runtime.create_event_session(
        on_state_change=gw._on_event_connection_state_change
    )
    res = await adapter.connect()
    assert res["Success"] is True
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        # Mirrors EventSessionRunner._read_event_session line 447 after preflight adopt
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t1
    assert gw.event_connections == 1

    # Simulate USB unplug -> transport callback False -> grace expires -> unavailable
    transports[0].is_connected = False
    transports[0].on_state_change(False)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=AVAILABILITY_GRACE + 1)
    )
    await hass.async_block_till_done()

    assert gw.own_available is False
    assert hass.states.get(conn_eid).state == STATE_UNAVAILABLE

    # Simulate USB reconnect -> transport callback True -> new UTC timestamp & count == 2
    t2 = datetime(2026, 6, 1, 18, 5, 0, tzinfo=UTC)
    transports[0].is_connected = True
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t2):
        transports[0].on_state_change(True)
    await hass.async_block_till_done()

    assert gw.own_available is True
    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t2
    assert gw.event_connections == 2

    await adapter.close()


@pytest.mark.asyncio
async def test_serial_stale_none_sentinel_after_reconnect_does_not_double_count(
    hass: HomeAssistant,
) -> None:
    """Stale None sentinel queued on serial disconnect must not trigger in-band reconnect double-count."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="3578 Gateway",
        data={
            CONF_SERIAL_PORT: SERIAL_PORT,
            CONF_BAUDRATE: DEFAULT_BAUDRATE,
            CONF_MAC: EUI64_SERIAL,
            CONF_NAME: "3578",
        },
        unique_id=EUI64_SERIAL,
    )
    entry.add_to_hass(hass)

    transports: list[_FakeSerialTransport] = []

    def _make_transport(**kwargs):
        tr = _FakeSerialTransport(**kwargs)
        transports.append(tr)
        return tr

    with (
        patch(
            "custom_components.myhome.gateway_serial.AsyncSerialTransport",
            side_effect=_make_transport,
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send_status_request", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    gw: MyHOMEGatewayHandler = entry.runtime_data.gateway
    assert gw.is_serial_transport is True
    assert gw.serial_runtime is not None
    transport = transports[0]
    conn_eid = _entity_id_for(hass, EUI64_SERIAL, "connected_since")

    t1 = datetime(2026, 6, 1, 18, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 18, 11, 0, tzinfo=UTC)
    t3 = datetime(2026, 6, 1, 18, 12, 0, tzinfo=UTC)
    now_box = [t1]

    frame1 = OWNMessage.parse("*1*1*700123401#9##", gateway=gw.profile)
    frame2 = OWNMessage.parse("*1*0*700123401#9##", gateway=gw.profile)
    processed: list[object] = []

    async def _fake_process_message(msg: object) -> None:
        processed.append(msg)
        if len(processed) == 1:
            # While frame1 is being processed, serial drops (enqueuing None sentinel)
            # and reconnects before the next get_next() iteration pops that stale None.
            assert gw.event_connections == 1
            assert gw.connected_since == t1
            transport.is_connected = False
            transport.on_state_change(False)
            now_box[0] = t2
            transport.is_connected = True
            transport.on_state_change(True)
            assert gw.event_connections == 2
            assert gw.connected_since == t2
            # Advance clock so any bogus in-band reconnect would overwrite connected_since with t3.
            now_box[0] = t3
            # Queue frame2 behind the stale None so the runner processes stale None first,
            # then stops cleanly on frame2.
            transport.emit_message(frame2)
        else:
            gw._event_runner._terminate_listener = True

    adapter = gw.serial_runtime.create_event_session(
        on_state_change=gw._on_event_connection_state_change
    )
    gw._event_runner._terminate_listener = False

    with (
        patch(
            "custom_components.myhome.gateway.dt_util.utcnow",
            side_effect=lambda: now_box[0],
        ),
        patch.object(gw, "_process_message", side_effect=_fake_process_message),
    ):
        task = asyncio.create_task(gw._event_runner._read_event_session(adapter))
        try:
            await asyncio.wait_for(gw._event_session_ready.wait(), timeout=5.0)
            transport.emit_message(frame1)
            await asyncio.wait_for(task, timeout=5.0)
        finally:
            if not task.done():
                gw._event_runner._terminate_listener = True
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await adapter.close()

    await hass.async_block_till_done()

    assert processed == [frame1, frame2]
    assert gw.event_connections == 2
    assert gw.connected_since == t2
    assert gw._event_trace_disconnects == 1
    assert dt_util.parse_datetime(hass.states.get(conn_eid).state) == t2


@pytest.mark.asyncio
async def test_initial_connect_before_platform_setup_reads_live_state(
    hass: HomeAssistant,
) -> None:
    """If listening_loop connects before sensor platform finishes setup, the entity reads live connected_since immediately."""
    t1 = datetime(2026, 6, 1, 19, 0, 0, tzinfo=UTC)
    entry = _make_lan_entry(MAC_PRIMARY)
    entry.add_to_hass(hass)

    async def _connect_immediately(self: MyHOMEGatewayHandler) -> None:
        with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
            self._on_event_connection_state_change(True)

    with (
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            new=AsyncMock(return_value={"Success": True, "Message": None}),
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", _connect_immediately),
        patch.object(MyHOMEGatewayHandler, "sending_loop", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send", AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "send_status_request", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    conn_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")
    state = hass.states.get(conn_eid)
    assert state is not None
    assert dt_util.parse_datetime(state.state) == t1


@pytest.mark.asyncio
async def test_entity_rename_unload_cleanup_and_direct_close_listener(
    hass: HomeAssistant,
) -> None:
    """Renaming the entity preserves live updates; close_listener updates state; unload removes dispatcher listeners."""
    entry = _make_lan_entry(MAC_PRIMARY)
    gw = await _setup_lan_entry(hass, entry)
    orig_eid = _entity_id_for(hass, MAC_PRIMARY, "connected_since")

    ent_reg = er.async_get(hass)
    new_eid = "sensor.my_gateway_uptime"
    ent_reg.async_update_entity(orig_eid, new_entity_id=new_eid)
    await hass.async_block_till_done()

    t1 = datetime(2026, 6, 1, 20, 0, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert hass.states.get(orig_eid) is None
    assert dt_util.parse_datetime(hass.states.get(new_eid).state) == t1

    # Direct close_listener() while entity is still attached marks it unavailable
    await gw.close_listener()
    await hass.async_block_till_done()
    assert hass.states.get(new_eid).state == STATE_UNAVAILABLE

    # Unload config entry cleans up connection_state_signal dispatcher listener with zero leaks
    signal = gw.connection_state_signal
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    dispatcher_map = hass.data.get("dispatcher", {})
    assert not dispatcher_map.get(signal)


@pytest.mark.asyncio
async def test_no_connectivity_binary_sensor_and_no_offline_repair_issue(
    hass: HomeAssistant,
) -> None:
    """Non-goals (#1108): no connectivity binary_sensor and no Repairs issue for standalone gateway offline status."""
    entry = _make_lan_entry(MAC_PRIMARY)
    gw = await _setup_lan_entry(hass, entry)

    ent_reg = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        assert not (
            reg_entry.domain == "binary_sensor"
            and reg_entry.original_device_class == BinarySensorDeviceClass.CONNECTIVITY
        )

    t1 = datetime(2026, 6, 1, 21, 0, 0, tzinfo=UTC)
    with patch("custom_components.myhome.gateway.dt_util.utcnow", return_value=t1):
        gw._on_event_connection_state_change(True)
    gw._on_event_connection_state_change(False)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=AVAILABILITY_GRACE + 1)
    )
    await hass.async_block_till_done()

    issue_reg = ir.async_get(hass)
    domain_issues = [k for k in issue_reg.issues if k[0] == DOMAIN]
    assert domain_issues == []
