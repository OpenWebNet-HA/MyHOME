"""Typed per-entry runtime state (Integration Quality Scale rule ``runtime-data``).

Everything a config entry needs at runtime lives on ``entry.runtime_data`` as a
:class:`MyHOMERuntimeData`; platforms, services, the WebSocket API and diagnostics
read it from there. ``hass.data[DOMAIN]`` only holds integration-wide singletons
(OWNd version, frontend registration flags, customize.yaml names).
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry

from .router import FrameRouter

if TYPE_CHECKING:
    from .bus_monitor import BusMonitor
    from .cover_calibration import CoverCalibrationHub
    from .decoder_pool import DecoderPool
    from .expose import ExposeManager
    from .gateway import MyHOMEGatewayHandler
    from .media_player_announce import AnnouncementCoordinator
    from .media_player_routing import PendingWho22Echo
    from .trace_recorder import BusTraceRecorder


@dataclass
class MyHOMERuntimeData:
    """Runtime state of one gateway config entry."""

    gateway: MyHOMEGatewayHandler
    # Device configurations per platform: {platform: {device_id: {...}}}, filled from
    # myhome.yaml at setup and by bus discovery while running.
    platforms: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    # Entity objects per platform, registered by the entities themselves.
    entities: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Shared multi-room audio decoder pool (media_player), rebuilt on options update.
    decoder_pool: DecoderPool | None = None
    # Per-gateway native audio announcement coordinator (MEDIA_ANNOUNCE / myhome.announce).
    announcement_coordinator: AnnouncementCoordinator | None = None
    # When each routing frame of a group was last sent (frame -> monotonic seconds), so
    # calls that arrive one after another (Music Assistant joins rooms one by one) do not
    # repeat frames a slow gateway is still working through. Cleared when a group stops.
    routing_recent: dict[str, float] = field(default_factory=dict)
    # In-flight WHO=22 all-sources disconnect (*22*0#4#<env>*6##) self-echo queues
    # keyed by output environment digit ("1".."9"). Isolated from routing_recent so
    # clearing routing_recent never wipes live self-echo tracking.
    who22_disconnect_echoes: dict[str, deque[PendingWho22Echo]] = field(
        default_factory=dict
    )
    # Media player entity instances registered by entity_id
    media_players: dict[str, Any] = field(default_factory=dict)
    # Declared tuner sound-source entities keyed by bus WHERE ("101".."109")
    sound_sources: dict[str, Any] = field(default_factory=dict)
    # In-memory callbacks notifying companion tuner frequency entities (WHERE -> [cb(khz)])
    tuner_frequency_callbacks: dict[str, list[Callable[[int], None]]] = field(default_factory=dict)
    # Delivers bus frames to the entities owning their addresses (see router.py).
    router: FrameRouter = field(default_factory=FrameRouter)
    # Cover calibration state and serialization per gateway
    calibration_hub: CoverCalibrationHub | None = None
    # Declarative expose bindings loaded from myhome.yaml
    expose: list[dict[str, Any]] = field(default_factory=list)
    # Runtime expose manager handling HA <-> SCS bus virtual device bindings
    expose_manager: ExposeManager | None = None

    @property
    def mac(self) -> str:
        """Gateway MAC address, the key used throughout the integration."""
        return self.gateway.mac

    @property
    def bus_monitor(self) -> BusMonitor | None:
        """The gateway's bus monitor, if the handler exposes one."""
        return getattr(self.gateway, "bus_monitor", None)

    @property
    def trace_recorder(self) -> BusTraceRecorder | None:
        """The gateway's lossless bus trace recorder, if the handler exposes one."""
        return getattr(self.gateway, "trace_recorder", None)

    @property
    def is_primary(self) -> bool:
        """Whether this gateway acts as primary (or standalone) on its bus."""
        return getattr(self.gateway, "is_primary", True) is True

    @property
    def is_follower(self) -> bool:
        """Whether this gateway is a secondary gateway sharing a bus."""
        return getattr(self.gateway, "is_follower", False) is True

    @property
    def is_standby(self) -> bool:
        """Whether this gateway is a warm standby gateway sharing a bus."""
        return getattr(self.gateway, "is_standby", False) is True

    @property
    def primary_gateway_mac(self) -> str | None:
        """The MAC of the primary gateway if this is a secondary gateway."""
        val = getattr(self.gateway, "primary_gateway_mac", None)
        return str(val) if isinstance(val, str) else None

    @property
    def delegated_whos(self) -> set[int]:
        """Subsystems (WHOs) explicitly managed by this gateway."""
        val: object = getattr(self.gateway, "delegated_whos", set())
        return set(val) if isinstance(val, (set, list, tuple)) else set()

    @property
    def delegated_away_whos(self) -> set[int]:
        """Subsystems (WHOs) this primary leaves to its secondaries."""
        val: object = getattr(self.gateway, "delegated_away_whos", set())
        return set(val) if isinstance(val, (set, list, tuple)) else set()


MyHOMEConfigEntry = ConfigEntry[MyHOMERuntimeData]


def get_runtime_data(entry: ConfigEntry) -> MyHOMERuntimeData | None:
    """Return the entry's runtime data, or ``None`` when the entry is not set up."""
    data = getattr(entry, "runtime_data", None)
    return data if isinstance(data, MyHOMERuntimeData) else None
