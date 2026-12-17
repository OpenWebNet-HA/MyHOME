"""Tests for WHO=1 per-area lighting discovery follow-up across gateway generations."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.dispatcher import DATA_DISPATCHER, async_dispatcher_send
from OWNd.message import OWNMessage

from custom_components.myhome.const import (
    ATTR_GATEWAY,
    CONF_BUS_TOPOLOGY,
    CONF_DELEGATED_WHOS,
    CONF_GATEWAY_ROLE,
    CONF_PRIMARY_GATEWAY,
    DOMAIN,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.lighting_discovery import (
    WHO1_ALL_AREAS,
    WHO1_EMPTY_AREA_SLOW_THRESHOLD_S,
    WHO1_GEN_A_AREAS,
    Who1AreaPlan,
    async_sweep_who1_areas,
    build_who1_area_plan,
    who1_area_target,
    who1_point_scope,
)
from custom_components.myhome.services import SERVICE_SWEEP_BUS, async_setup_services

MAC = "00:03:50:ca:33:85"


def _make_handler(
    hass: HomeAssistant,
    model: str = "MyHomeServer1",
    *,
    host: str = "192.0.2.100",
    mac: str = MAC,
) -> MyHOMEGatewayHandler:
    entry = MagicMock(spec=ConfigEntry)
    entry.state = ConfigEntryState.LOADED
    entry.entry_id = f"entry-{model}-{mac}"
    entry.data = {
        CONF_MAC: mac,
        CONF_NAME: model,
        CONF_HOST: host,
        CONF_PORT: 20000,
        CONF_PASSWORD: "12345",
    }
    entry.options = {}
    entry.runtime_data = None
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    handler.is_connected = True
    return handler


def _resolved_future(
    *,
    wire_elapsed_s: float = 0.2,
    replies: list[Any] | None = None,
    result_value: object = None,
) -> asyncio.Future[Any]:
    fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    if replies is not None:
        setattr(fut, "_collected_responses", replies)
    val = time.monotonic() - wire_elapsed_s if result_value is None else result_value
    fut.set_result(val)
    return fut


def _cancelled_future(**flags: Any) -> asyncio.Future[float]:
    fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    for name, value in flags.items():
        setattr(fut, name, value)
    fut.cancel()
    return fut


# ------------------------------------------------------------------ scope parsing


@pytest.mark.parametrize(
    ("frame", "expected"),
    [
        ("*1*0*01##", "00"),
        ("*1*10*06##", "00"),
        ("*1*1*0009##", "00"),
        ("*1*0*0010##", "00"),
        ("*1*1*10##", "1"),
        ("*1*0*21##", "2"),
        ("*1*1*99##", "9"),
        ("*1*0*1000##", "100"),
        ("*1*1*1001##", "100"),
        ("*1*0*09#4#01##", "00#4#01"),
        ("*1*1*21#4#01##", "2#4#01"),
        ("*#1*06*1*150*0##", "00"),
        ("*1*0*0##", None),
        ("*1*0*00##", None),
        ("*1*0*1##", None),
        ("*1*0*100##", None),
        ("*1*0*#2##", None),
        ("*#1*00##", None),
        ("*#1*06*1##", None),
        ("*2*0*11##", None),
    ],
)
def test_who1_point_scope_real_frames(frame: str, expected: str | None) -> None:
    """Real OWNd lighting frames map to canonical area scopes; broadcasts/requests return None."""
    msg = OWNMessage.parse(frame)
    assert msg is not None
    assert who1_point_scope(msg) == expected


def test_who1_point_scope_edge_objects() -> None:
    """Reject ZigBee, missing/group/malformed WHERE, invalid F422 interface, and foreign params."""
    assert who1_point_scope(SimpleNamespace(who=1, where="06", is_zigbee=True)) is None
    assert who1_point_scope(SimpleNamespace(who=1, where=None)) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="   ")) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="#3")) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="06", where_param=["9"])) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="09#4#1")) == "00#4#01"
    assert who1_point_scope(SimpleNamespace(who=1, where="09#4#99")) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="09#4#ab")) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="1234#9")) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="0000")) is None


# ------------------------------------------------------------------ plan builder


@pytest.mark.parametrize(
    "model_key",
    [
        "MYHOMESERVER1",
        "F461",
        "3488",
        "F460",
        "F454",
        "F459",
        "MH202",
        "F453",
        "F453AV",
        "MH200N",
        "F455",
        "MH201",
        "L4686SDK",
        "",
    ],
)
def test_build_who1_area_plan_standard_models(model_key: str) -> None:
    """Standard models order populated main, populated F422 subbus, then unseen main areas."""
    plan = build_who1_area_plan(
        model_key,
        observed_scopes=["2", "00", "2#4#02", "bad", "00#4#99"],
        known_scopes=["6", "00#4#1", "0"],
    )
    assert plan == Who1AreaPlan(
        populated_main=("00", "2", "6"),
        populated_subbus=("00#4#01", "2#4#02"),
        unseen_main=("1", "3", "4", "5", "7", "8", "9", "100"),
    )


def test_build_who1_area_plan_gen_a_h4684_and_mh200() -> None:
    """H4684 omits 00/100 and #4#II; MH200 omits 00/100 but keeps 1..9#4#II; force overrides."""
    h4684 = build_who1_area_plan(
        "H4684",
        observed_scopes=["00", "2", "2#4#01", "100"],
        known_scopes=["00#4#01", "5"],
    )
    assert h4684 == Who1AreaPlan(
        populated_main=("2", "5"),
        populated_subbus=(),
        unseen_main=("1", "3", "4", "6", "7", "8", "9"),
    )

    mh200 = build_who1_area_plan(
        "MH200",
        observed_scopes=["00", "2", "2#4#01", "100"],
        known_scopes=["00#4#01", "5"],
    )
    assert mh200 == Who1AreaPlan(
        populated_main=("2", "5"),
        populated_subbus=("2#4#01",),
        unseen_main=("1", "3", "4", "6", "7", "8", "9"),
    )

    forced = build_who1_area_plan(
        "H4684",
        observed_scopes=["00", "2", "2#4#01", "100"],
        known_scopes=["00#4#01"],
        force=True,
    )
    assert forced.populated_main == ("00", "2", "100")
    assert forced.populated_subbus == ("00#4#01", "2#4#01")
    assert set(forced.populated_main) | set(forced.unseen_main) == set(WHO1_ALL_AREAS)


# ------------------------------------------------------------------ sweep behaviour


async def test_mhs1_bus2_recovers_dropped_dimmer_and_scans_fast_unseen(
    hass: HomeAssistant,
) -> None:
    """MyHomeServer1 queries populated 00 first, recovers 06, and completes fast unseen areas."""
    handler = _make_handler(hass, "MyHomeServer1")
    handler.is_connected = True
    sent: list[str] = []

    async def fake_send_status(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        sent.append(raw)
        if raw == "*#1*00##":
            reply = OWNMessage.parse("*1*10*06##")
            assert reply is not None
            return _resolved_future(wire_elapsed_s=0.42, replies=[reply])
        if raw in ("*#1*1##", "*#1*2##", "*#1*3##", "*#1*4##", "*#1*5##", "*#1*6##"):
            area = raw.split("*")[2].rstrip("#")
            reply = OWNMessage.parse(f"*1*0*{area}1##")
            assert reply is not None
            return _resolved_future(wire_elapsed_s=0.9, replies=[reply])
        return _resolved_future(wire_elapsed_s=1.01, replies=[])

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        queried = await handler.async_sweep_who1_areas(
            observed_scopes={"00", "1", "2", "3", "4", "5", "6"}
        )

    assert queried == list(WHO1_ALL_AREAS)
    assert sent[0] == "*#1*00##"
    assert sent == [f"*#1*{area}##" for area in WHO1_ALL_AREAS]


async def test_mh202_fast_empty_nack_continues_all_areas(hass: HomeAssistant) -> None:
    """MH202 fast empty-area NACK (~0.51 s) is a clean empty result, not a transport failure."""
    handler = _make_handler(hass, "MH202")
    handler.is_connected = True

    async def fake_send_status(cmd: Any) -> asyncio.Future[float]:
        if str(cmd) == "*#1*00##":
            reply = OWNMessage.parse("*1*0*06##")
            assert reply is not None
            return _resolved_future(wire_elapsed_s=1.1, replies=[reply])
        return _cancelled_future(_gateway_nack=True)

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        queried = await async_sweep_who1_areas(handler, observed_scopes={"00"})

    assert queried == list(WHO1_ALL_AREAS)


async def test_f455_slow_empty_breaker_and_force_override(hass: HomeAssistant) -> None:
    """F455 probes populated main + subbus fast, stops unseen after first 10 s empty timeout."""
    handler = _make_handler(hass, "F455")
    handler.is_connected = True

    async def fake_send_status(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        if raw == "*#1*00##":
            return _resolved_future(wire_elapsed_s=1.56, replies=[OWNMessage.parse("*1*0*06##")])
        if raw == "*#1*00#4#01##":
            return _resolved_future(
                wire_elapsed_s=1.23,
                replies=[OWNMessage.parse("*1*0*09#4#01##")],
            )
        return _cancelled_future(_command_timeout=True)

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
        patch.object(handler, "_known_light_areas", return_value=["00", "00#4#01"]),
    ):
        queried = await async_sweep_who1_areas(handler, observed_scopes={"00"})
        forced = await async_sweep_who1_areas(handler, observed_scopes={"00"}, force=True)

    assert queried == ["00", "00#4#01", "1"]
    assert forced == ["00", "00#4#01", "1", "2", "3", "4", "5", "6", "7", "8", "9", "100"]


async def test_gen_a_slow_empty_ack_trips_breaker(hass: HomeAssistant) -> None:
    """Gen A H4684 ~6 s empty ACK trips the slow-empty breaker on the first unseen area."""
    handler = _make_handler(hass, "H4684")
    handler.is_connected = True

    async def fake_send_status(cmd: Any) -> asyncio.Future[float]:
        if str(cmd) == "*#1*2##":
            return _resolved_future(wire_elapsed_s=1.2, replies=[OWNMessage.parse("*1*1*21##")])
        return _resolved_future(wire_elapsed_s=WHO1_EMPTY_AREA_SLOW_THRESHOLD_S + 1.0, replies=[])

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        queried = await async_sweep_who1_areas(handler, observed_scopes={"2", "00"})

    assert queried == ["2", "1"]


async def test_slow_empty_in_populated_area_skips_unseen_areas(hass: HomeAssistant) -> None:
    """If a populated area already proved slow-empty, unseen areas are skipped without another wait."""
    handler = _make_handler(hass, "F455")
    handler.is_connected = True

    async def fake_send_status(cmd: Any) -> asyncio.Future[float]:
        if str(cmd) == "*#1*2##":
            return _resolved_future(wire_elapsed_s=1.1, replies=[OWNMessage.parse("*1*0*21##")])
        return _cancelled_future(_command_timeout=True)

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
        patch.object(handler, "_known_light_areas", return_value=["00", "2"]),
    ):
        queried = await async_sweep_who1_areas(handler)

    # Both known populated areas are still probed, then unseen areas are skipped immediately.
    assert queried == ["00", "2"]


async def test_mh201_event_session_replies_count_during_bus_quiet(hass: HomeAssistant) -> None:
    """MH201/L4686SDK 3 ms ACK + event-session replies arriving during bus quiet count as answered."""
    handler = _make_handler(hass, "MH201")
    handler.is_connected = True
    current_scope: list[str] = []

    async def fake_send_status(cmd: Any) -> asyncio.Future[float]:
        current_scope.clear()
        current_scope.append(str(cmd))
        return _resolved_future(wire_elapsed_s=0.003, replies=None)

    async def fake_wait_quiet(_since: float) -> None:
        if current_scope == ["*#1*00##"]:
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*1*1*06##"))
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNMessage.parse("*1*0*0##"))

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", side_effect=fake_wait_quiet),
    ):
        queried = await async_sweep_who1_areas(handler, observed_scopes={"00"})

    assert queried == list(WHO1_ALL_AREAS)


async def test_busy_nack_and_transient_failure_recovery_and_transport_breaker(
    hass: HomeAssistant,
) -> None:
    """Busy NACK and one transient transport failure continue; 2 consecutive failures abort."""
    handler = _make_handler(hass, "F461")
    handler.is_connected = True
    outcomes = iter(
        [
            _cancelled_future(_gateway_nack=True, _gateway_busy=True),  # busy -> not failure
            _cancelled_future(_not_written=True),  # failure #1
            _resolved_future(wire_elapsed_s=0.5, result_value="non_numeric"),  # resets counter
            _cancelled_future(_gateway_desync=True),  # failure #1
            _cancelled_future(),  # failure #2 -> abort!
        ]
    )

    async def fake_send_status(_cmd: Any) -> asyncio.Future[Any]:
        return next(outcomes)

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        queried = await async_sweep_who1_areas(handler)

    assert queried == ["00", "1", "2", "3", "4"]


async def test_exception_future_counts_as_transport_failure(hass: HomeAssistant) -> None:
    """Futures resolved with an exception count as transport failures and trip the breaker."""
    handler = _make_handler(hass, "F461")

    async def fake_send_status(_cmd: Any) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_exception(OSError("broken pipe"))
        return fut

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        queried = await async_sweep_who1_areas(handler)

    assert queried == ["00", "1"]


async def test_non_future_written_and_queue_shutdown(hass: HomeAssistant) -> None:
    """Non-Future mocks run cleanly and QueueShutDown aborts without propagating."""
    handler = _make_handler(hass, "F461")
    calls = 0

    async def fake_send_status(_cmd: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.QueueShutDown

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        queried = await async_sweep_who1_areas(handler)

    assert queried == ["00", "1"]
    assert not handler._resync_manager._own_sweeps
    assert not handler._resync_manager._reply_guard


async def test_early_guards_zigbee_f450_stopping_and_mid_disconnect(
    hass: HomeAssistant,
) -> None:
    """ZigBee, non-WHO-1 F450, stopping handlers, and mid-sweep disconnects exit cleanly."""
    zb = _make_handler(hass, "3578", mac="00:03:50:aa:bb:78")
    assert await async_sweep_who1_areas(zb) == []

    f450 = _make_handler(hass, "F450", mac="00:03:50:aa:bb:50")
    assert await async_sweep_who1_areas(f450) == []

    stopping = _make_handler(hass, "F461", mac="00:03:50:aa:bb:61")
    stopping._terminate_listener = True
    assert await async_sweep_who1_areas(stopping) == []

    dead_workers = _make_handler(hass, "F461", mac="00:03:50:aa:bb:62")
    done_worker: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await done_worker
    dead_workers.sending_workers = [done_worker]
    assert await async_sweep_who1_areas(dead_workers) == []

    disconnecting = _make_handler(hass, "F461", mac="00:03:50:aa:bb:63")
    disconnecting.is_connected = True

    async def drop_after_first(_cmd: Any) -> asyncio.Future[float]:
        disconnecting.is_connected = False
        return _resolved_future(wire_elapsed_s=0.1)

    with (
        patch.object(disconnecting, "send_status_request", side_effect=drop_after_first),
        patch.object(disconnecting, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        queried = await async_sweep_who1_areas(disconnecting)

    assert queried == ["00"]


async def test_resync_echo_guard_suppresses_f461_area_echo_loop(hass: HomeAssistant) -> None:
    """An F461/F455 *1*0*00## echo during our area probe does not arm a duplicate resync."""
    handler = _make_handler(hass, "F461")
    handler.is_connected = True
    pending: asyncio.Future[float] = asyncio.get_running_loop().create_future()

    async def fake_send_status(_cmd: Any) -> asyncio.Future[float]:
        return pending

    async def wait_and_echo(_written: Any, _cmd: Any) -> None:
        # While *#1*00## is still in flight, gateway emits *1*0*00## between point statuses.
        echo = OWNMessage.parse("*1*0*00##")
        assert echo is not None
        handler._resync_manager.schedule_resync(echo)
        pending.set_result(time.monotonic() - 0.5)

    with (
        patch.object(handler, "send_status_request", side_effect=fake_send_status),
        patch.object(handler, "_wait_for_write", side_effect=wait_and_echo),
        patch.object(handler, "_wait_for_bus_quiet", new=AsyncMock()),
    ):
        # Limit to a single scope via H4684-like break or stopping after first
        async def stop_quiet(_since: float) -> None:
            handler.is_connected = False

        with patch.object(handler, "_wait_for_bus_quiet", side_effect=stop_quiet):
            queried = await async_sweep_who1_areas(handler, observed_scopes={"00"})

    assert queried == ["00"]
    assert handler._resync_manager.resync_timers == {}


# ------------------------------------------------------------------ initial_discovery & lifecycle


async def test_initial_discovery_schedules_background_followup_and_skips_empty_plant(
    hass: HomeAssistant,
) -> None:
    """initial_discovery schedules background WHO=1 follow-up only when lights exist."""
    # 1. Empty bus & no known lights -> zero background task scheduled.
    empty_gw = _make_handler(hass, "MyHomeServer1", mac="00:03:50:11:11:01")
    with (
        patch.object(empty_gw, "send_paced", new=AsyncMock(return_value=["*#1*0##"])),
        patch.object(empty_gw, "_known_light_areas", return_value=[]),
    ):
        await empty_gw.initial_discovery()
    assert empty_gw._who1_area_followup_task is None
    assert empty_gw.initial_discovery_pending is False

    # 2. Populated bus (even if *#1*0## timed out after partial replies) -> schedules follow-up.
    busy_gw = _make_handler(hass, "MyHomeServer1", mac="00:03:50:11:11:02")
    started = asyncio.Event()
    observed_arg: list[frozenset[str]] = []

    async def fake_send_paced(_frames: Any) -> list[str]:
        async_dispatcher_send(
            hass,
            f"myhome_message_{busy_gw.mac}",
            OWNMessage.parse("*1*0*21##"),
        )
        return []  # simulates *#1*0## timing out after emitting partial replies

    async def fake_sweep(
        _handler: Any,
        *,
        observed_scopes: Any = (),
        force: bool = False,
        restart_subbus: tuple[str, ...] | None = None,
    ) -> list[str]:
        assert busy_gw.initial_discovery_pending is False
        assert restart_subbus is None
        assert force is False
        observed_arg.append(frozenset(observed_scopes))
        started.set()
        return ["2"]

    with (
        patch.object(busy_gw, "send_paced", side_effect=fake_send_paced),
        patch("custom_components.myhome.gateway.async_sweep_who1_areas", side_effect=fake_sweep),
    ):
        await busy_gw.initial_discovery()
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert busy_gw._who1_area_followup_task is not None
        await busy_gw._who1_area_followup_task

    assert observed_arg == [frozenset({"2"})]


async def test_initial_discovery_followup_cancelled_on_disconnect_and_close_and_mock_hass(
    hass: HomeAssistant,
) -> None:
    """Background WHO=1 follow-up cancels on disconnect, close_listener, and non-Task doubles."""
    gw = _make_handler(hass, "MyHomeServer1", mac="00:03:50:11:11:03")
    gw.is_connected = True
    blocker = asyncio.Event()

    async def blocking_sweep(*_args: Any, **_kwargs: Any) -> list[str]:
        await blocker.wait()
        return []

    with (
        patch.object(gw, "send_paced", new=AsyncMock(return_value=["*#1*0##"])),
        patch.object(gw, "_known_light_areas", return_value=["00#4#01"]),
        patch("custom_components.myhome.gateway.async_sweep_who1_areas", side_effect=blocking_sweep),
    ):
        await gw.initial_discovery()
        task1 = gw._who1_area_followup_task
        assert task1 is not None and not task1.done()

        # Disconnect cancels the running follow-up.
        gw._on_event_connection_state_change(False)
        await asyncio.sleep(0)
        assert task1.cancelled()
        assert gw._who1_area_followup_task is None

        # Schedule again and cancel via close_listener().
        gw.is_connected = True
        await gw.initial_discovery()
        task2 = gw._who1_area_followup_task
        assert task2 is not None and not task2.done()
        await gw.close_listener()
        await asyncio.sleep(0)
        assert task2.cancelled()
        assert gw._who1_area_followup_task is None

    # Non-Task hass double closes coroutine cleanly without leaking a task.
    gw2 = _make_handler(hass, "F461", mac="00:03:50:11:11:04")
    with (
        patch.object(gw2, "_known_light_areas", return_value=["00#4#01"]),
        patch.object(hass, "async_create_background_task", return_value=None),
    ):
        gw2._schedule_who1_area_followup({"00"})
    assert gw2._who1_area_followup_task is None


# ------------------------------------------------------------------ myhome.sweep_bus integration


async def test_sweep_bus_runs_who1_area_followup_after_general_sweep(
    hass: HomeAssistant,
    attach_gateway,
) -> None:
    """myhome.sweep_bus triggers per-area WHO=1 sweep after send_paced delivers *#1*0##."""
    await async_setup_services(hass)
    handler = _make_handler(hass, "MyHomeServer1", mac="00:03:50:11:11:05")
    handler.is_connected = True
    attach_gateway(handler.mac, handler)

    async def fake_send_paced(frames: list[str]) -> list[str]:
        async_dispatcher_send(
            hass,
            f"myhome_message_{handler.mac}",
            OWNMessage.parse("*1*0*06##"),
        )
        return list(frames)

    sweep_mock = AsyncMock(return_value=list(WHO1_ALL_AREAS))
    with (
        patch.object(handler, "send_status_request", new=AsyncMock()),
        patch.object(handler, "send_paced", side_effect=fake_send_paced),
        patch.object(handler, "async_sweep_who1_areas", side_effect=sweep_mock),
    ):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SWEEP_BUS,
            {ATTR_GATEWAY: handler.mac, "force": False},
            blocking=True,
        )

    sweep_mock.assert_awaited_once_with(observed_scopes={"00"}, force=False)


async def test_f450_initial_discovery_skips_who1_observer(hass: HomeAssistant) -> None:
    """F450 omits *#1*0## from _discovery_frames and never schedules WHO=1 follow-up."""
    f450 = _make_handler(hass, "F450", mac="00:03:50:11:11:06")
    with patch.object(f450, "send_paced", new=AsyncMock(return_value=["*#4*0#0*20##"])):
        await f450.initial_discovery()
    assert f450._who1_area_followup_task is None


def test_gen_a_areas_constant_matches_expected() -> None:
    """Gen A area tuple covers areas 1..9 only (no 00 or 100)."""
    assert WHO1_GEN_A_AREAS == ("1", "2", "3", "4", "5", "6", "7", "8", "9")


def test_zero_interface_is_not_a_lighting_subbus() -> None:
    """Reject zero in both OWNd's split WHERE and an embedded F422 route."""
    assert who1_point_scope(SimpleNamespace(who=1, where="06", interface="00")) is None
    assert who1_point_scope(SimpleNamespace(who=1, where="06#4#0")) is None
    plan = build_who1_area_plan("F461", observed_scopes=["1#4#00"], known_scopes=["2#4#15"])
    assert plan.populated_subbus == ("2#4#15",)


@pytest.mark.parametrize(
    ("setup_running", "state", "known", "reply", "expected"),
    [
        (False, CoreState.running, ["2"], True, False),
        (False, CoreState.starting, ["2#4#01"], True, True),
        (None, CoreState.starting, ["2"], True, False),
        (False, CoreState.starting, [], True, True),
        (True, CoreState.running, ["2"], True, True),
        (None, CoreState.running, ["2"], False, False),
        (True, CoreState.running, ["2#4#01"], False, True),
    ],
)
async def test_setup_snapshot_and_preexisting_lights(
    hass: HomeAssistant, setup_running: bool | None, state: CoreState,
    known: list[str], reply: bool, expected: bool,
) -> None:
    """HA can finish starting and register lights during the general sweep."""
    gw = _make_handler(hass)
    gw._setup_while_running = setup_running
    areas = list(known)

    async def general(frames: list[str]) -> list[str]:
        hass.set_state(CoreState.running)
        if reply:
            areas.append("2")
            async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*21##"))
        return frames

    hass.set_state(state)
    with (
        patch.object(gw, "_known_light_areas", return_value=areas),
        patch.object(gw, "send_paced", side_effect=general),
        patch("custom_components.myhome.gateway.async_sweep_who1_areas") as sweep,
    ):
        await gw.initial_discovery()
        if gw._who1_area_followup_task is not None:
            await gw._who1_area_followup_task
        assert sweep.await_count == int(expected)
    assert gw._sweep_idle.is_set()


@pytest.mark.parametrize("reason", ["disconnected", "flag", "reconnected", "shutdown"])
async def test_interrupted_general_sweep_skips_startup_followup(
    hass: HomeAssistant, reason: str,
) -> None:
    """Neither an offline transmitter nor a new session inherits a partial startup sweep."""
    gw = _make_handler(hass)
    gw.event_connections = 1

    async def interrupted(frames: list[str]) -> list[str]:
        async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*21##"))
        if reason == "disconnected":
            gw.is_connected = False
        elif reason == "flag":
            gw._startup_sweep_disconnected = True
        elif reason == "reconnected":
            gw.event_connections += 1
        else:
            gw._terminate_sender = True
        return frames

    with patch.object(gw, "send_paced", side_effect=interrupted):
        await gw.initial_discovery()
    assert gw._who1_area_followup_task is None
    assert not gw._startup_sweep_disconnected
    assert gw._sweep_idle.is_set()


async def test_zone_requests_wait_for_startup_areas(hass: HomeAssistant) -> None:
    """A queued WHO 4 zone cannot start while WHO 1 is waiting for bus quiet."""
    gw = _make_handler(hass)
    started, release = asyncio.Event(), asyncio.Event()

    async def general(frames: list[str]) -> list[str]:
        if "*#1*0##" in frames:
            async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*21##"))
        return frames

    async def quiet(_since: float) -> None:
        assert gw._active_sweeps == 1
        started.set()
        await release.wait()

    with (
        patch.object(gw, "send_paced", side_effect=general) as paced,
        patch.object(gw, "send_status_request", return_value=_resolved_future()),
        patch.object(gw, "_wait_for_bus_quiet", side_effect=quiet),
    ):
        gw.request_zone_dimension("47", 0)
        await gw.initial_discovery()
        assert gw._initial_discovery_done.is_set() and not gw._sweep_idle.is_set()
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0)
        assert paced.await_count == 1
        release.set()
        assert gw._zone_request_task is not None
        await asyncio.wait_for(gw._zone_request_task, 2)
        assert paced.await_count == 2
    assert gw._who1_area_followup_epoch is None and gw._sweep_idle.is_set()


async def test_pre_tick_cancel_and_replacement_release_only_their_epoch(hass: HomeAssistant) -> None:
    """An old done callback cannot release a replacement's sweep reservation."""
    gw = _make_handler(hass)
    blocker = asyncio.Event()
    gw._schedule_who1_area_followup({"1"})
    first = gw._who1_area_followup_task
    assert first is not None and gw.sweep_active
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert gw._sweep_idle.is_set()

    async def wait(*args: Any, **kwargs: Any) -> None:
        await blocker.wait()

    with patch("custom_components.myhome.gateway.async_sweep_who1_areas", side_effect=wait):
        gw._schedule_who1_area_followup({"2"})
        old = gw._who1_area_followup_task
        assert old is not None
        await asyncio.sleep(0)
        gw._schedule_who1_area_followup({"3"})
        await asyncio.gather(old, return_exceptions=True)
        assert gw._active_sweeps == 1 and not gw._sweep_idle.is_set()
        await gw.close_listener()
        assert gw._who1_area_followup_epoch is None and gw._sweep_idle.is_set()


async def test_standby_model_quiet_and_shared_bus_echo_guards(
    hass: HomeAssistant, attach_gateway,
) -> None:
    """Failover uses the standby's firmware and every listener on this bus guards echoes."""
    primary = _make_handler(hass)
    primary.is_connected = False
    standby = _make_handler(hass, "H4684", mac="00:03:50:11:12:01")
    peer = _make_handler(hass, "F461", mac="00:03:50:11:12:02")
    other = _make_handler(hass, "F461", mac="00:03:50:11:12:03")
    for gw, role in ((standby, ROLE_STANDBY), (peer, ROLE_SECONDARY)):
        gw.config_entry.options = {
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: role,
            CONF_PRIMARY_GATEWAY: primary.mac,
        }
    for gw in (primary, standby, peer, other):
        attach_gateway(gw.mac, gw)

    async def echo(_written: Any, cmd: Any) -> None:
        assert str(cmd) == "*#1*2##"
        for listener in (primary, standby, peer):
            assert "2" in listener._resync_manager._own_sweeps
            listener._resync_manager.schedule_resync(OWNMessage.parse("*1*0*2##"))
            assert not listener._resync_timers
        assert not other._resync_manager._own_sweeps

    async def drop(_since: float) -> None:
        standby.is_connected = False

    with (
        patch.object(primary, "_evaluate_failover"),
        patch.object(primary, "_wait_for_write", side_effect=echo),
        patch.object(primary, "_wait_for_bus_quiet") as primary_quiet,
        patch.object(standby, "send_status_request", return_value=_resolved_future()),
        patch.object(standby, "_wait_for_bus_quiet", side_effect=drop) as standby_quiet,
    ):
        assert await async_sweep_who1_areas(primary, observed_scopes={"00", "2", "2#4#01"}) == ["2"]
        primary_quiet.assert_not_awaited()
        standby_quiet.assert_awaited_once()
        assert await async_sweep_who1_areas(primary, force=True) == []


async def test_target_change_rechecks_firmware_and_transport(hass: HomeAssistant) -> None:
    """A weaker replacement cannot receive routed or unsupported queries from the old plan."""
    gw = _make_handler(hass)
    legacy = _make_handler(hass, "H4684")
    unsupported = _make_handler(hass, "F450")
    zigbee = _make_handler(hass, "3578")
    target = gw

    async def switch(_since: float) -> None:
        nonlocal target
        target = legacy if target is gw else unsupported

    with (
        patch.object(gw, "_peek_failover_target", side_effect=lambda cmd: target),
        patch.object(gw, "send_status_request", return_value=_resolved_future()),
        patch.object(gw, "_wait_for_bus_quiet", side_effect=switch),
        patch.object(legacy, "_wait_for_bus_quiet", side_effect=switch),
    ):
        assert await async_sweep_who1_areas(gw, observed_scopes={"2", "100", "3#4#01"}) == ["2", "1"]
        target = zigbee
        assert await async_sweep_who1_areas(gw, force=True) == []
        target = legacy
        legacy._auth_refused = True
        assert await async_sweep_who1_areas(gw, force=True) == []


@pytest.mark.parametrize("reason", ["delivered", "answered", "offline", "stopping", "lost"])
async def test_manual_sweep_delivery_and_poll_serialization(
    hass: HomeAssistant, attach_gateway, reason: str,
) -> None:
    """An explicit sweep accepts a zero-reply delivery and holds new polls until areas finish."""
    await async_setup_services(hass)
    gw = _make_handler(hass)
    gw._initial_discovery_done.set()
    gw._setup_while_running = False
    attach_gateway(gw.mac, gw)
    polls: list[asyncio.Task[None]] = []

    async def general(frames: list[str]) -> list[str]:
        if reason == "answered":
            epoch = gw._begin_sweep()
            polls.append(hass.async_create_task(gw.wait_for_initial_discovery()))
            await asyncio.sleep(0)
            gw._end_sweep(epoch)
            async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*21##"))
        if reason == "offline":
            gw.is_connected = False
        if reason == "stopping":
            gw._terminate_listener = True
        return [] if reason in ("answered", "lost") else frames

    async def quiet(_since: float) -> None:
        if not polls:
            polls.append(hass.async_create_task(gw.wait_for_initial_discovery()))
        await asyncio.sleep(0)
        assert gw.sweep_active and not polls[0].done()

    with (
        patch.object(gw, "profile_supports_who_tx", side_effect=lambda who: who == 1),
        patch.object(gw, "_known_light_areas", return_value=["2"]),
        patch.object(gw, "send_paced", side_effect=general),
        patch.object(gw, "send_status_request", return_value=_resolved_future()),
        patch.object(gw, "_wait_for_bus_quiet", side_effect=quiet) as wait,
    ):
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: gw.mac}, blocking=True,
        )
        expected = len(WHO1_ALL_AREAS) if reason in ("delivered", "answered") else 0
        assert wait.await_count == expected
    assert gw._sweep_idle.is_set()
    await asyncio.gather(*polls)


@pytest.mark.parametrize("refused", [True, False])
async def test_stopped_primary_sweeps_via_standby(
    hass: HomeAssistant, attach_gateway, refused: bool,
) -> None:
    """Only the transmitting worker must survive, even after capability checks."""
    await async_setup_services(hass)
    primary = _make_handler(hass)
    standby = _make_handler(hass, "F461", mac="00:03:50:11:12:04")
    standby.config_entry.options = {
        CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
        CONF_GATEWAY_ROLE: ROLE_STANDBY,
        CONF_PRIMARY_GATEWAY: primary.mac,
    }
    for gw in (primary, standby):
        attach_gateway(gw.mac, gw)
    primary.is_connected = False
    if refused:
        primary._on_auth_refused("password_error", "command")
    else:
        worker = asyncio.create_task(asyncio.sleep(0))
        await worker
        primary.sending_workers = [worker]
    with (
        patch.object(primary, "_evaluate_failover"),
        patch.object(primary, "profile_supports_who_tx", side_effect=lambda who: who == 1),
        patch("asyncio.sleep", new=AsyncMock()),
        patch.object(primary, "_wait_for_bus_quiet"),
        patch.object(primary._command_pool, "send_status_request") as local,
        patch.object(standby, "send_status_request", return_value=_resolved_future()) as send,
        patch.object(standby, "_wait_for_bus_quiet"),
        patch("custom_components.myhome.services.async_probe_capabilities") as probe,
    ):
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS,
            {ATTR_GATEWAY: primary.mac, "probe_capabilities": refused}, blocking=True,
        )
        assert probe.await_count == int(refused)
        local.assert_not_awaited()
        sent = [str(call.args[0]) for call in send.await_args_list]
        lighting = ["*#1*0##", *(f"*#1*{area}##" for area in WHO1_ALL_AREAS)]
        assert sent[:len(lighting)] == lighting
        # The live standby can also serve the subsequent power-first energy scan.
        assert sent[len(lighting)] == "*#18*51*113##"
        assert all(frame.startswith("*#18*") for frame in sent[len(lighting):])
    for state in (ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.NOT_LOADED):
        primary.config_entry.state = state
        assert who1_area_target(primary, force=True) is None


@pytest.mark.parametrize(("model", "defer_actuators"), [("F455", False), ("F453", True)])
async def test_area_followup_waits_for_deferred_who4_reads(
    hass: HomeAssistant, model: str, defer_actuators: bool,
) -> None:
    """Drain central-only and central-plus-actuator discovery before probing lighting areas."""
    gw = _make_handler(hass, model)
    central, actuators = "*#4*#0##", "*#4*0#0*20##"
    pending = {frame: asyncio.Event() for frame in (central, actuators)}
    release = {frame: asyncio.Event() for frame in pending}
    areas: list[str] = []

    async def send(cmd: Any) -> asyncio.Future[float]:
        frame = str(cmd)
        if frame == "*#1*0##":
            async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*21##"))
        elif frame.startswith("*#1*"):
            areas.append(frame)
        elif asyncio.current_task() is gw._deferred_actuator_sweep_task:
            pending[frame].set()
            await release[frame].wait()
        return _resolved_future()

    # Climate can reserve WHO 4 before waiting on the same initial discovery barrier.
    release_climate = gw.reserve_who4_discovery()
    with patch.object(gw, "send_status_request", side_effect=send), patch.object(gw, "_wait_for_bus_quiet"):
        await gw.initial_discovery()
        deferred = gw._deferred_actuator_sweep_task
        followup = gw._who1_area_followup_task
        assert deferred is not None and followup is not None
        poll = asyncio.create_task(gw.wait_for_initial_discovery())
        try:
            async with asyncio.timeout(2):
                await pending[central].wait()
                await asyncio.sleep(0)
                assert gw._initial_discovery_done.is_set() and gw.sweep_active
                assert gw._actuator_sweep_done.is_set() is not defer_actuators
                assert gw.central_discovery_pending and not areas and not poll.done()
                release[central].set()
                if defer_actuators:
                    await pending[actuators].wait()
                    assert not gw.central_discovery_pending and not areas and not poll.done()
                release[actuators].set()
                await asyncio.gather(deferred, followup, poll)
                assert areas[0] == "*#1*2##"
                assert pending[actuators].is_set() is defer_actuators
                assert gw.central_status_just_asked and gw._actuator_sweep_done.is_set()
                assert gw._sweep_idle.is_set()
        finally:
            release_climate()
            for event in release.values():
                event.set()
            await asyncio.gather(deferred, followup, poll, return_exceptions=True)


@pytest.mark.parametrize("stage", ["locks", "general"])
async def test_startup_error_releases_discovery_waiters(hass: HomeAssistant, stage: str) -> None:
    """Clean up after a failure before or after registering the lighting observer."""
    gw = _make_handler(hass)
    lock_error = OSError("locks failed") if stage == "locks" else None
    with (
        patch.object(gw, "_run_startup_lock_reapply", side_effect=lock_error),
        patch.object(gw, "_discovery_frames", return_value=["*#1*0##"]) as frames,
        patch.object(gw, "send_paced", side_effect=OSError("general failed")),
        patch("custom_components.myhome.gateway.observe_who1_scopes") as observe,
        pytest.raises(OSError, match=f"{stage} failed"),
    ):
        await gw.initial_discovery()
    assert frames.call_count == observe.call_count == observe.return_value.call_count == int(stage == "general")
    assert not gw.initial_discovery_pending and gw._actuator_sweep_done.is_set()
    assert gw._central_discovery_done.is_set() and gw._who1_area_followup_task is None


@pytest.mark.parametrize("cancel", [True, False])
async def test_followup_waits_for_deferred_actuators(hass: HomeAssistant, cancel: bool) -> None:
    """The deferred WHO 4 task can finish while WHO 1 holds the poll reservation."""
    gw = _make_handler(hass, "F455")
    release = asyncio.Event()
    gw._actuator_sweep_done = asyncio.Event()

    async def actuators() -> None:
        await release.wait()
        gw._actuator_sweep_done.set()

    deferred = gw._deferred_actuator_sweep_task = asyncio.create_task(actuators())
    with patch("custom_components.myhome.gateway.async_sweep_who1_areas") as sweep:
        gw._schedule_who1_area_followup({"2"})
        task = gw._who1_area_followup_task
        assert task is not None
        try:
            await asyncio.sleep(0)
            sweep.assert_not_awaited()
            assert gw.sweep_active
            if cancel:
                gw._cancel_who1_area_followup()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert not deferred.done()
        finally:
            release.set()
            await deferred
        if not cancel:
            await asyncio.wait_for(task, 1)
        assert sweep.await_count == int(not cancel)
        assert gw._sweep_idle.is_set()


@pytest.mark.parametrize("reason", ["accepted", "duplicate", "stopping"])
async def test_manual_sweep_cancels_before_identity_queries(
    hass: HomeAssistant, attach_gateway, reason: str,
) -> None:
    """Only an accepted sweep may disarm the startup follow-up before its first identity read."""
    await async_setup_services(hass)
    gw = _make_handler(hass)
    attach_gateway(gw.mac, gw)
    entered = asyncio.Event()
    active: list[bool] = []

    async def wait(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    async def query(_cmd: Any) -> asyncio.Future[float]:
        active.append(gw._who1_area_followup_task is not None)
        return _resolved_future()

    with (
        patch("custom_components.myhome.gateway.async_sweep_who1_areas", side_effect=wait),
        patch.object(gw, "profile_supports_who_tx", return_value=False),
        patch.object(gw, "send_status_request", side_effect=query),
        patch.object(gw, "send_paced", return_value=[]),
    ):
        gw._schedule_who1_area_followup({"2"})
        task = gw._who1_area_followup_task
        assert task is not None
        await asyncio.wait_for(entered.wait(), 1)
        gw._sweep_bus_in_flight = reason == "duplicate"
        gw._terminate_listener = reason == "stopping"
        try:
            await hass.services.async_call(
                DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: gw.mac}, blocking=True,
            )
            if reason == "accepted":
                assert active and not any(active)
                assert task.cancelled()
            else:
                assert not active
                assert gw._who1_area_followup_task is task
                assert not task.done() and not task.cancelling()
                assert gw.sweep_active
        finally:
            gw._cancel_who1_area_followup()
            await asyncio.gather(task, return_exceptions=True)


async def test_cancel_withdraws_queued_area_request(hass: HomeAssistant) -> None:
    """Cancelling during the real write wait withdraws the frame before a worker takes it."""
    gw = _make_handler(hass)
    gw._schedule_who1_area_followup({"2"})
    task = gw._who1_area_followup_task
    assert task is not None
    await asyncio.sleep(0)
    gw._cancel_who1_area_followup()
    with pytest.raises(asyncio.CancelledError):
        await task
    item = gw.send_buffer.get_nowait()
    gw.send_buffer.task_done()
    assert str(item["message"]) == "*#1*2##"
    assert item["written"].cancelled()
    assert not gw._resync_manager._own_sweeps
    assert not gw._resync_manager._reply_guard
    assert gw._sweep_idle.is_set()


async def test_immediate_area_echo_during_enqueue(hass: HomeAssistant) -> None:
    """A fast sender can report an echo before handing back an already completed write."""
    gw = _make_handler(hass, "MH201")

    async def send(cmd: Any) -> asyncio.Future[float]:
        assert str(cmd) == "*#1*2##"
        gw._resync_manager.schedule_resync(OWNMessage.parse("*1*0*2##"))
        gw.is_connected = False
        return _resolved_future()

    with patch.object(gw, "send_status_request", side_effect=send):
        assert await async_sweep_who1_areas(gw, observed_scopes={"2"}) == ["2"]
    await asyncio.sleep(0)
    try:
        assert not gw._resync_timers
        assert "2" in gw._resync_manager._reply_guard
    finally:
        gw._resync_manager.cancel_all()


async def test_cancel_during_enqueue_releases_echo_guard(hass: HomeAssistant) -> None:
    """A cancelled enqueue must not hide a later physical area command."""
    gw = _make_handler(hass)
    entered = asyncio.Event()

    async def blocked(_cmd: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    with patch.object(gw, "send_status_request", side_effect=blocked):
        gw._schedule_who1_area_followup({"2"})
        task = gw._who1_area_followup_task
        assert task is not None
        await asyncio.wait_for(entered.wait(), 1)
        assert "2" in gw._resync_manager._own_sweeps
        gw._cancel_who1_area_followup()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not gw._resync_manager._own_sweeps
        assert not gw._resync_manager._reply_guard


@pytest.mark.parametrize(
    ("known", "expected"),
    [
        (["2", "00"], []),
        (["2", "00#4#02", "1#4#01"], ["*#1*1#4#01##", "*#1*00#4#02##"]),
        (["2#4#01"], ["*#1*2#4#01##"]),
    ],
)
async def test_restart_probes_only_known_subbus_areas(
    hass: HomeAssistant, known: list[str], expected: list[str],
) -> None:
    """A general status request reaches the main bus alone on an established plant."""
    hass.set_state(CoreState.starting)
    gw = _make_handler(hass)

    async def general(frames: list[str]) -> list[str]:
        known.extend(["3", "4#4#05"])
        return frames

    with (
        patch.object(gw, "_known_light_areas", return_value=known),
        patch.object(gw, "send_paced", side_effect=general),
        patch.object(gw, "send_status_request", return_value=_resolved_future()) as send,
        patch.object(gw, "_wait_for_bus_quiet"),
    ):
        await gw.initial_discovery()
        if gw._who1_area_followup_task:
            await gw._who1_area_followup_task
        assert [str(call.args[0]) for call in send.await_args_list] == expected
    assert gw._sweep_idle.is_set()


@pytest.mark.parametrize("drop", [False, True])
async def test_startup_first_connection_then_reconnect(hass: HomeAssistant, drop: bool) -> None:
    """Lock resync can consume the disconnect flag before discovery checks the session."""
    gw = _make_handler(hass)
    gw.is_connected = False

    async def general(frames: list[str]) -> list[str]:
        gw._on_event_connection_state_change(True)
        async_dispatcher_send(hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*21##"))
        if drop:
            gw._on_event_connection_state_change(False)
            gw._on_event_connection_state_change(True)
        assert not gw._startup_sweep_disconnected
        return frames

    with (
        patch.object(gw, "_schedule_actuator_lock_resync"),
        patch.object(gw, "send_paced", side_effect=general),
        patch("custom_components.myhome.gateway.async_sweep_who1_areas") as sweep,
    ):
        await gw.initial_discovery()
        if gw._who1_area_followup_task:
            await gw._who1_area_followup_task
        assert gw.event_connections == 1 + int(drop)
        assert sweep.await_count == int(not drop)
    assert gw._sweep_idle.is_set()


@pytest.mark.parametrize("reason", ["inband", "reconnect", "refused"])
async def test_session_change_cancels_active_followup(hass: HomeAssistant, reason: str) -> None:
    """A new event session or auth refusal invalidates an ongoing area sweep."""
    gw = _make_handler(hass)
    started = asyncio.Event()

    async def quiet(_since: float) -> None:
        started.set()
        await asyncio.Event().wait()

    with (
        patch.object(gw, "send_status_request", return_value=_resolved_future()),
        patch.object(gw, "_wait_for_bus_quiet", side_effect=quiet),
    ):
        gw._schedule_who1_area_followup({"2"})
        task = gw._who1_area_followup_task
        assert task is not None
        await asyncio.wait_for(started.wait(), 1)
        try:
            if reason == "refused":
                gw._on_auth_refused("password_error", "command")
            elif reason == "reconnect":
                gw._initial_discovery_done.set()
                gw.is_connected = False
                with patch.object(gw, "_schedule_actuator_lock_resync"):
                    gw._on_event_connection_state_change(True)
            else:
                gw._on_event_inband_reconnect()
            assert gw._who1_area_followup_task is None
            assert gw._sweep_idle.is_set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            gw._cancel_who1_area_followup()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("role", ["direct", "primary", "standby"])
@pytest.mark.parametrize("state", [ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.NOT_LOADED])
async def test_area_entry_changes_during_sweep(
    hass: HomeAssistant, role: str, state: ConfigEntryState,
) -> None:
    """Stop after the first write if either end of the route unloads or detaches."""
    primary = _make_handler(hass)
    target = primary if role == "direct" else _make_handler(hass, mac="00:03:50:11:12:07")
    leaving = target if role == "standby" else primary

    async def unload(_cmd: Any) -> asyncio.Future[float]:
        leaving.config_entry.state = state
        return _resolved_future()

    with (
        patch.object(primary, "_peek_failover_target", return_value=target),
        patch.object(primary, "send_status_request", side_effect=unload),
        patch.object(target, "_wait_for_bus_quiet") as quiet,
    ):
        assert await async_sweep_who1_areas(primary) == ["00"]
        quiet.assert_not_awaited()
        if state is ConfigEntryState.NOT_LOADED:
            leaving.config_entry.runtime_data = SimpleNamespace(gateway=leaving)
            assert who1_area_target(primary) is target


@pytest.mark.parametrize("latency_ms", [6500.0, 5000, 510, 15, True, None])
async def test_area_nack_latency(hass: HomeAssistant, latency_ms: object) -> None:
    """Only slow, empty NACKs close the unseen-area circuit breaker."""
    gw = _make_handler(hass, "MH202")
    written = _cancelled_future(_gateway_nack=True, _cmd_latency_ms=latency_ms)
    with (
        patch.object(gw, "send_status_request", return_value=written),
        patch.object(gw, "_wait_for_bus_quiet"),
    ):
        queried = await async_sweep_who1_areas(gw)
    assert queried == (["00"] if latency_ms in (6500, 5000) else list(WHO1_ALL_AREAS))


@pytest.mark.parametrize("reason", ["unload", "standby", "secondary", "caller", "queue"])
async def test_area_service_cancellation(hass: HomeAssistant, attach_gateway, reason: str) -> None:
    """Unloading one gateway interrupts its quiet wait without cancelling the caller."""
    await async_setup_services(hass)
    gw = _make_handler(hass)
    gw.config_entry = entry = attach_gateway(gw.mac, gw)
    target = gw
    if reason in ("standby", "secondary"):
        target = _make_handler(hass, mac="00:03:50:11:12:07")
        target.config_entry = attach_gateway(target.mac, target)
        hass.config_entries.async_update_entry(target.config_entry, options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY if reason == "standby" else ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: gw.mac,
            CONF_DELEGATED_WHOS: [1] if reason == "secondary" else [],
        })
        gw.is_connected = reason == "secondary"
        assert who1_area_target(gw) is target
    sibling = _make_handler(hass, mac="00:03:50:11:12:08")
    attach_gateway(sibling.mac, sibling)
    waiting = asyncio.Event()
    pending = asyncio.get_running_loop().create_future()

    async def quiet(_since: float) -> None:
        waiting.set()
        await pending

    with (
        patch("custom_components.myhome.services.asyncio.sleep", new=AsyncMock()),
        patch.object(gw, "send_paced", return_value=["*#1*0##"]),
        patch.object(gw, "send_status_request", return_value=_resolved_future()) as send,
        patch.object(target, "_wait_for_bus_quiet", side_effect=quiet),
        patch.object(sibling, "send_status_request"),
        patch.object(sibling, "send_paced", return_value=[]) as other,
    ):
        data = {ATTR_GATEWAY: gw.mac, "force": True} if reason == "secondary" else {}
        service = asyncio.create_task(
            hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, data, blocking=True)
        )
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            if reason == "caller":
                service.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await service
            else:
                if reason in ("unload", "standby", "secondary"):
                    await target.config_entry._async_process_on_unload(hass)
                else:
                    pending.set_exception(asyncio.QueueShutDown())
                    gw.send_buffer.shutdown()
                await asyncio.wait_for(asyncio.shield(service), 1)
            # Independent gateways start concurrently, even if the caller later cancels.
            assert other.await_count == int(reason != "secondary")
            assert not any(str(c.args[0]).startswith("*#18*") for c in send.await_args_list)
            assert not entry._on_unload and not target.config_entry._on_unload
            assert gw._sweep_idle.is_set() and target._who1_area_sweep_task is None
            assert pending.cancelled() or reason == "queue"
        finally:
            service.cancel()
            await asyncio.gather(service, return_exceptions=True)


async def test_area_service_single_flight(hass: HomeAssistant, attach_gateway) -> None:
    """Reject duplicate service and direct area calls while the first sweep waits for replies."""
    await async_setup_services(hass)
    gw = _make_handler(hass)
    gw.config_entry = attach_gateway(gw.mac, gw)
    waiting, release = asyncio.Event(), asyncio.Event()
    active = peak = 0

    async def quiet(_since: float) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        waiting.set()
        await release.wait()
        active -= 1

    async def sweep() -> None:
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)

    with (
        patch("custom_components.myhome.services.asyncio.sleep", new=AsyncMock()),
        patch.object(gw, "profile_supports_who_tx", side_effect=lambda who: who == 1),
        patch.object(gw, "send_paced", return_value=["*#1*0##"]),
        patch.object(gw, "send_status_request", return_value=_resolved_future()),
        patch.object(gw, "_wait_for_write"),
        patch.object(gw, "_wait_for_bus_quiet", side_effect=quiet),
    ):
        first = asyncio.create_task(sweep())
        try:
            async with asyncio.timeout(2):
                await waiting.wait()
                owner = gw._who1_area_sweep_task
                assert owner is not None
                await sweep()
                # A direct call bypasses the service guard but must respect the area claim.
                assert await gw.async_sweep_who1_areas() == []
                assert gw._who1_area_sweep_task is owner
                assert not first.done()
        finally:
            release.set()
            await first
    assert peak == 1
    assert gw._sweep_idle.is_set() and not gw.config_entry._on_unload


@pytest.mark.parametrize("model", ["MH201", "L4686SDK"])
@pytest.mark.parametrize("mode", ["areas", "switch", "service", "reroute", "startup"])
async def test_area_secondary_replies(
    hass: HomeAssistant, attach_gateway, model: str, mode: str,
) -> None:
    """Only the delegated secondary dispatches the WHO=1 point reply."""
    await async_setup_services(hass)
    primary = _make_handler(hass)
    secondary = _make_handler(hass, model, mac="00:03:50:11:12:09")
    attach_gateway(primary.mac, primary)
    entry = attach_gateway(secondary.mac, secondary)
    secondary.config_entry = entry
    options = {
        CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
        CONF_GATEWAY_ROLE: ROLE_SECONDARY,
        CONF_PRIMARY_GATEWAY: primary.mac,
        CONF_DELEGATED_WHOS: [1],
    }

    def delegate() -> None:
        hass.config_entries.async_update_entry(entry, options=options)
        assert who1_area_target(primary) is secondary

    if mode not in ("switch", "reroute"):
        delegate()

    def check_cleanup() -> None:
        for gw in (primary, secondary):
            assert f"myhome_message_{gw.mac}" not in hass.data[DATA_DISPATCHER]

    def reply() -> None:
        msg = OWNMessage.parse("*1*1*21##")
        secondary._bridge_to_primary(msg)
        async_dispatcher_send(hass, f"myhome_message_{secondary.mac}", msg)

    async def quiet(_since: float) -> None:
        reply()

    async def send(cmd: Any) -> asyncio.Future[float]:
        return _resolved_future(wire_elapsed_s=0.1 if str(cmd) == "*#1*1##" else 6)

    if mode in ("areas", "switch"):
        with (
            patch.object(primary._command_pool, "send_status_request", return_value=_resolved_future()),
            patch.object(primary, "_wait_for_bus_quiet", side_effect=lambda _: delegate()),
            patch.object(secondary, "send_status_request", side_effect=send),
            patch.object(secondary, "_wait_for_bus_quiet", side_effect=quiet),
        ):
            # A missed reply for area 2 would stop the sweep before unseen area 00.
            assert await async_sweep_who1_areas(primary, observed_scopes={"1", "2"}) == [
                "1", "2", "00",
            ]
        check_cleanup()
        return

    async def identity(_cmd: Any) -> None:
        if not secondary.is_secondary:
            delegate()

    async def general(frames: list[str]) -> list[str]:
        assert "*#1*0##" in frames
        reply()
        return []

    if mode == "startup":
        with (
            patch.object(primary, "_discovery_frames", return_value=["*#1*0##"]),
            patch.object(primary, "send_paced", side_effect=general),
            patch.object(primary, "_schedule_who1_area_followup") as schedule,
        ):
            await primary.initial_discovery()
            schedule.assert_called_once_with({"2"}, restart_subbus=None)
        check_cleanup()
        return

    with (
        patch("custom_components.myhome.services.asyncio.sleep", new=AsyncMock()),
        patch.object(primary, "send_status_request", side_effect=identity),
        patch.object(primary, "send_paced", side_effect=general),
        patch.object(primary, "async_sweep_who1_areas") as areas,
    ):
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: primary.mac, "force": True}, blocking=True,
        )
        areas.assert_awaited_once_with(observed_scopes={"2"}, force=True)
    check_cleanup()


async def test_area_service_queue_closes_before_unload(hass: HomeAssistant, attach_gateway) -> None:
    """A closed queue escaping the area call skips further reads on that gateway."""
    await async_setup_services(hass)
    gw = _make_handler(hass)
    gw.config_entry = attach_gateway(gw.mac, gw)
    with (
        patch("custom_components.myhome.services.asyncio.sleep", new=AsyncMock()),
        patch.object(gw, "send_paced", return_value=["*#1*0##"]),
        patch.object(gw, "send_status_request") as send,
        patch.object(gw, "async_sweep_who1_areas", side_effect=asyncio.QueueShutDown) as sweep,
    ):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    sweep.assert_awaited_once()
    assert not any(str(c.args[0]).startswith("*#18*") for c in send.await_args_list)
    assert not gw.config_entry._on_unload


async def test_area_manual_replaces_active_startup(hass: HomeAssistant) -> None:
    """The cancelled owner cannot clear its replacement's claim on a shared transmitter."""
    gw = _make_handler(hass)
    peer = _make_handler(hass, mac="00:03:50:11:12:10")
    waiting = asyncio.Event()

    async def quiet(_since: float) -> None:
        if asyncio.current_task() is gw._who1_area_followup_task:
            waiting.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)
        assert await async_sweep_who1_areas(peer) == []
        gw.is_connected = False

    with (
        patch.object(peer, "_peek_failover_target", return_value=gw),
        patch.object(gw, "send_status_request", return_value=_resolved_future()),
        patch.object(gw, "_wait_for_write"),
        patch.object(gw, "_wait_for_bus_quiet", side_effect=quiet),
    ):
        gw._schedule_who1_area_followup({"2"})
        startup = gw._who1_area_followup_task
        assert startup is not None
        await asyncio.wait_for(waiting.wait(), 1)
        assert await gw.async_sweep_who1_areas() == ["00"]
        assert startup.cancelled()
    assert gw._who1_area_sweep_task is None and peer._who1_area_sweep_task is None
    assert gw._sweep_idle.is_set() and peer._sweep_idle.is_set()
