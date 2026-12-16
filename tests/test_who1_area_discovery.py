"""Tests for WHO=1 per-area lighting discovery follow-up across gateway generations."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNMessage

from custom_components.myhome.const import (
    ATTR_GATEWAY,
    CONF_BUS_TOPOLOGY,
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
    ) -> list[str]:
        assert busy_gw.initial_discovery_pending is False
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
        (False, CoreState.starting, ["2#4#01"], True, False),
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
