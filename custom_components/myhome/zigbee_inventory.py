"""Cached OpenZigBee product inventory, event-stream enrichment, and missing-echo watchdog."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict

from homeassistant.const import CONF_MAC
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from OWNd.message import (
    OWNAutomationCommand,
    OWNCommand,
    OWNGatewayCommand,
    OWNGatewayEvent,
    OWNLightingCommand,
)

from .const import (
    CONF_DEVICE_MODEL,
    CONF_DIMMABLE,
    CONF_EXPLICIT_KINEMATICS,
    CONF_LOCK_FEATURES,
    CONF_MANUFACTURER,
    CONF_WHERE,
    DOMAIN,
    LOGGER,
)
from .discovery import prune_entity
from .where_grammar import effective_message_where, parse_zigbee_where

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

__all__ = [
    "CONTROL_TIMEOUT",
    "DIAGNOSTIC_PROBE_FRAMES",
    "DIAGNOSTIC_PROBE_TIMEOUT",
    "PRODUCT_INFO_TIMEOUT",
    "SCAN_PRODUCT_COUNT_TIMEOUT",
    "STORAGE_KEY_PREFIX",
    "STORAGE_VERSION",
    "SUPERVISOR_MIN_INTERVAL_S",
    "UNIT_POLL_TIMEOUT",
    "ZIGBEE_DIMMER_DEV_IDS",
    "ZIGBEE_ECHO_WATCHDOG_S",
    "ZIGBEE_NON_ACTUATOR_DEV_IDS",
    "ZIGBEE_WHO1_ACTUATOR_DEV_IDS",
    "ZIGBEE_WHO2_ACTUATOR_DEV_IDS",
    "ZigbeeInventoryData",
    "ZigbeeInventoryManager",
    "ZigbeeProductRecord",
    "ZigbeeUnitRecord",
    "dev_id_to_who",
    "zigbee_frame_proves_reachability",
    "zigbee_inventory_store",
    "zigbee_inventory_store_key",
]

STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = f"{DOMAIN}.zigbee_inventory"

SCAN_PRODUCT_COUNT_TIMEOUT = 15.0
PRODUCT_INFO_TIMEOUT = 35.0
UNIT_POLL_TIMEOUT = 6.0
CONTROL_TIMEOUT = 10.0
DIAGNOSTIC_PROBE_TIMEOUT = 5.0
ZIGBEE_ECHO_WATCHDOG_S = 4.5
SUPERVISOR_MIN_INTERVAL_S = 1.0
_SUPERVISOR_DEBOUNCE_S = 0.2
_SUPERVISOR_MAX_ATTEMPTS = 3
_SUPERVISOR_RETRY_DELAY_S = 0.5
_TIER_OTHERS = 3
_SAVE_DELAY = 1.0
_CURRENT_OP_EPOCH: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "zigbee_inventory_op_epoch", default=None
)

DIAGNOSTIC_PROBE_FRAMES: tuple[str, ...] = (
    "*#13**16##",
    "*#13**17##",
    "*#13**26##",
    "*#13**71##",
    "*#13**73#0##",
)

# OpenZigBee DEV_ID actuator mapping per openwebnet4j OpenDeviceType (EPL-2.0) and
# Encyclopedia Machine KB ownkb:claim:c001851, c001890, c001954. Controls/sensors stay who=None.
ZIGBEE_WHO1_ACTUATOR_DEV_IDS: frozenset[int] = frozenset(
    {256, 258, 259, 261, 263, 264, 265, 269, 275}
)
ZIGBEE_DIMMER_DEV_IDS: frozenset[int] = frozenset({258, 263, 265})
ZIGBEE_WHO2_ACTUATOR_DEV_IDS: frozenset[int] = frozenset({513, 515})
# Confirmed non-actuator controls, sensors, interfaces, and video switches from the
# OpenZigBee v4.0 Device-ID registry (ownkb:claim:c001890). Unknown future DEV_IDs are
# intentionally excluded so newer lighting/shutter actuators are never pruned or blocked.
ZIGBEE_NON_ACTUATOR_DEV_IDS: frozenset[int] = frozenset(
    {
        2,
        257,
        260,
        262,
        266,
        267,
        268,
        270,
        271,
        272,
        273,
        274,
        512,
        514,
        1024,
        1025,
        1029,
        1030,
        1536,
    }
)


def dev_id_to_who(dev_id: int | None) -> int | None:
    """Map an OpenZigBee ``DEV_ID`` to its actuator WHO (1 or 2), or ``None`` for controls."""
    if dev_id in ZIGBEE_WHO1_ACTUATOR_DEV_IDS:
        return 1
    if dev_id in ZIGBEE_WHO2_ACTUATOR_DEV_IDS:
        return 2
    return None


def zigbee_frame_proves_reachability(message: Any) -> str | None:
    """Return ZigBee node ``<ADDR>`` iff ``message`` proves live RF reachability.

    Excludes client-originated commands/requests, ``WHO 13 WHAT 34`` leave
    events, ``WHAT 61`` identify frames, unreachable ``DIM 66`` replies, and
    ``WHO 13`` local gateway database lookups such as ``DIM 73``
    (``*#13*<ADDR>00#9*73#<IDX>*<VAL>##``, Encyclopedia ``ownkb:chunk:r000351``).
    """
    if (
        getattr(message, "is_zigbee", False) is not True
        or getattr(message, "is_zigbee_product_unreachable", False) is True
        or isinstance(message, OWNCommand)
        or getattr(message, "is_request", False) is True
        or getattr(message, "is_command", False) is True
    ):
        return None
    addr = getattr(message, "zigbee_device_id", None)
    if not (isinstance(addr, str) and addr):
        parsed = parse_zigbee_where(
            effective_message_where(message, address_family="zigbee"),
            address_family="zigbee",
        )
        addr = parsed[0] if parsed is not None else None
    if not (isinstance(addr, str) and addr):
        return None
    if getattr(message, "who", None) == 13:
        if getattr(message, "is_zigbee_leave", False) is True:
            return None
        dim = getattr(message, "dimension", None)
        if dim is not None:
            return addr if dim in (16, 17, 26, 66, 72) else None
        return addr if getattr(message, "what", None) in (31, 32, 33, 66, 67) else None
    return addr


class ZigbeeUnitRecord(TypedDict):
    """Persisted OpenZigBee endpoint unit record."""

    unit: str
    where: str
    who: int | None
    dev_id: int
    model: str


class ZigbeeProductRecord(TypedDict):
    """Persisted OpenZigBee physical product node record."""

    addr: str
    index: int | None
    reachable: bool
    last_seen: str | None
    units: dict[str, ZigbeeUnitRecord]


class ZigbeeInventoryData(TypedDict):
    """Persisted OpenZigBee inventory file schema."""

    eui64: str
    firmware: str | None
    last_scan_at: str | None
    product_count: int
    products: dict[str, ZigbeeProductRecord]


@dataclass(frozen=True)
class _TierSendOutcome:
    """Result of a single lowest-tier command dispatch."""

    written_ok: bool
    timed_out: bool
    nacked: bool
    busy: bool
    responses: list[Any]
    not_written: bool = False


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    """Parse ``value`` as a non-negative integer, returning ``default`` on invalid data."""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return default
    return parsed if parsed >= 0 else default


def _safe_optional_index(value: Any) -> int | None:
    """Parse ``value`` as an optional 0-based product index, or ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed >= 0 else None


def zigbee_inventory_store_key(eui64: str) -> str:
    """Return the NTFS-safe ``.storage`` key for a ZigBee gateway EUI-64."""
    cleaned = str(eui64).lower().replace(":", "").replace("-", "").strip()
    return f"{STORAGE_KEY_PREFIX}.{cleaned}"


def zigbee_inventory_store(
    hass: HomeAssistant, eui64: str
) -> Store[ZigbeeInventoryData]:
    """Return the Home Assistant ``Store`` backing a ZigBee gateway's inventory."""
    return Store(hass, STORAGE_VERSION, zigbee_inventory_store_key(eui64))


class ZigbeeInventoryManager:
    """Manages cached OpenZigBee device inventory, live DIM 66 enrichment, and echo watchdogs."""

    def __init__(
        self,
        handler: MyHOMEGatewayHandler,
        *,
        store: Store[ZigbeeInventoryData] | None = None,
    ) -> None:
        """Initialize the ZigBee inventory manager for ``handler``."""
        self.handler = handler
        raw_eui = (
            handler.mac
            or str(getattr(handler.config_entry, "data", {}).get(CONF_MAC, ""))
        )
        self._eui64 = str(raw_eui).lower()
        self._store: Store[ZigbeeInventoryData] = (
            store
            if store is not None
            else zigbee_inventory_store(handler.hass, self._eui64)
        )
        self._data: ZigbeeInventoryData = {
            "eui64": self._eui64,
            "firmware": handler.firmware,
            "last_scan_at": None,
            "product_count": 0,
            "products": {},
        }
        self._scan_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[None] | None = None
        self._unsub_bus: Callable[[], None] | None = None
        self._echo_timers: dict[str, CALLBACK_TYPE] = {}
        self._supervisor_timer: CALLBACK_TYPE | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._enriching_addrs: set[str] = set()
        self._pending_join_addrs: list[str] = []
        self._pending_enrich_addrs: dict[str, int] = {}
        self._pending_unit_polls: list[tuple[int, str]] = []
        self._drain_polls_active = False
        self._last_rx_monotonic: dict[str, float] = {}
        self._unit_rx_seq: dict[str, int] = {}
        self._last_supervisor_at: float | None = None
        self._op_epoch: int = 0
        self._active_scan_epoch: int | None = None
        self._scan_run_seq: int = 0
        self._active_scan_id: int | None = None
        self._forgotten_at_epoch: dict[str, int] = {}
        self._enrich_epochs: dict[str, int] = {}
        self._pending_supervisor_restore: bool = False
        self._ensure_subscribed()

    def _scan_aborted(self, started_connected: bool) -> bool:
        """Return True when the inventory was cancelled or a live link disconnected."""
        if (
            self._unsub_bus is None
            or getattr(self.handler, "_terminate_listener", False) is True
        ):
            return True
        return started_connected and getattr(self.handler, "is_connected", True) is False

    def _watchdog_aborted(self) -> bool:
        """Return True when the gateway link is down or the listener is shutting down."""
        return (
            self._unsub_bus is None
            or getattr(self.handler, "_terminate_listener", False) is True
            or getattr(self.handler, "is_connected", True) is False
        )

    @property
    def _task_prefix(self) -> str:
        """Return an EUI-64-free prefix for asyncio background task names."""
        entry_id = getattr(getattr(self.handler, "config_entry", None), "entry_id", None)
        if isinstance(entry_id, str) and entry_id:
            return f"myhome_{entry_id}_zigbee"
        return "myhome_serial_zigbee"

    def _is_stale_for_forgotten(self, addr: str, op_epoch: int | None) -> bool:
        """Return True when ``addr`` was forgotten and ``op_epoch`` does not postdate deletion."""
        forgotten_ep = self._forgotten_at_epoch.get(addr)
        if forgotten_ep is None:
            return False
        if op_epoch is None or op_epoch <= forgotten_ep:
            return True
        self._forgotten_at_epoch.pop(addr, None)
        return False

    def note_rf_broadcast_sent(self, when: float | None = None) -> None:
        """Record completion of an RF broadcast (``*13*65*##`` or ``*13*66*##``) on the PAN."""
        self._last_supervisor_at = time.monotonic() if when is None else when

    async def _pace_rf_broadcast(
        self, *, already_paced_since: float | None = None
    ) -> None:
        """Enforce ZigBee v4.0 §3.3 ``<= 1/s`` pacing across ``*13*65*##`` and ``*13*66*##``."""
        if self._last_supervisor_at is None:
            return
        if (
            already_paced_since is not None
            and self._last_supervisor_at == already_paced_since
        ):
            return
        remaining = SUPERVISOR_MIN_INTERVAL_S - (
            time.monotonic() - self._last_supervisor_at
        )
        if remaining > 0:
            await asyncio.sleep(remaining)

    def _ensure_subscribed(self) -> None:
        """Subscribe once to ``myhome_message_{mac}`` when a Home Assistant instance is attached."""
        if self._unsub_bus is not None:
            return
        hass = getattr(self.handler, "hass", None)
        if not isinstance(hass, HomeAssistant):
            return
        self._unsub_bus = async_dispatcher_connect(
            hass,
            f"myhome_message_{self.handler.mac}",
            self._on_bus_message,
        )

    def _spawn_bg_task(
        self, coro: Coroutine[Any, Any, None], *, name: str
    ) -> asyncio.Task[None] | None:
        """Spawn and track a background task on ``handler.hass``."""
        hass = getattr(self.handler, "hass", None)
        if not isinstance(hass, HomeAssistant):
            coro.close()
            return None
        task: asyncio.Task[None] = hass.async_create_background_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    @property
    def data(self) -> ZigbeeInventoryData:
        """Return the current in-memory inventory data."""
        return self._data

    @property
    def products(self) -> dict[str, ZigbeeProductRecord]:
        """Return cached product records keyed by node address."""
        return self._data["products"]

    async def async_load(self) -> ZigbeeInventoryData:
        """Hydrate cached ZigBee inventory from ``.storage`` with zero RF traffic."""
        self._ensure_subscribed()
        loaded: Any = await self._store.async_load()
        if isinstance(loaded, dict):
            raw_products = loaded.get("products")
            products: dict[str, ZigbeeProductRecord] = {}
            if isinstance(raw_products, dict):
                for addr, rec in raw_products.items():
                    if not isinstance(rec, dict):
                        continue
                    raw_units = rec.get("units")
                    units: dict[str, ZigbeeUnitRecord] = {}
                    if isinstance(raw_units, dict):
                        for unit_key, unit_val in raw_units.items():
                            if isinstance(unit_val, dict) and isinstance(
                                unit_val.get("where"), str
                            ):
                                raw_who = unit_val.get("who")
                                units[str(unit_key)] = {
                                    "unit": str(unit_val.get("unit") or unit_key),
                                    "where": unit_val["where"],
                                    "who": (
                                        int(raw_who)
                                        if raw_who in (1, 2)
                                        and not isinstance(raw_who, bool)
                                        else None
                                    ),
                                    "dev_id": _safe_nonneg_int(unit_val.get("dev_id"), 0),
                                    "model": str(unit_val.get("model") or ""),
                                }
                    products[str(addr)] = {
                        "addr": str(rec.get("addr") or addr),
                        "index": _safe_optional_index(rec.get("index")),
                        "reachable": bool(rec.get("reachable", True)),
                        "last_seen": (
                            str(rec["last_seen"])
                            if rec.get("last_seen") is not None
                            else None
                        ),
                        "units": units,
                    }
            self._data = {
                "eui64": str(loaded.get("eui64") or self._eui64),
                "firmware": (
                    str(loaded["firmware"])
                    if loaded.get("firmware") is not None
                    else self.handler.firmware
                ),
                "last_scan_at": (
                    str(loaded["last_scan_at"])
                    if loaded.get("last_scan_at") is not None
                    else None
                ),
                "product_count": _safe_nonneg_int(loaded.get("product_count"), 0),
                "products": products,
            }
        return self._data

    def _schedule_save(self) -> None:
        self._store.async_delay_save(lambda: self._data, _SAVE_DELAY)

    def _notify_availability(self) -> None:
        hass = getattr(self.handler, "hass", None)
        if not isinstance(hass, HomeAssistant):
            return
        sig = getattr(
            self.handler,
            "availability_signal",
            f"myhome_{self.handler.mac}_availability",
        )
        if isinstance(sig, str) and sig:
            async_dispatcher_send(hass, sig)

    def _cancel_echo_watchdog(self, target: str) -> None:
        timer = self._echo_timers.pop(target, None)
        if timer is not None:
            timer()
            return
        for key in [
            k
            for k in self._echo_timers
            if (parsed := parse_zigbee_where(k, address_family="zigbee")) is not None
            and parsed[0] == target
        ]:
            sub_timer = self._echo_timers.pop(key, None)
            if sub_timer is not None:
                sub_timer()

    def get_unit_record(self, where: str) -> ZigbeeUnitRecord | None:
        """Return the cached unit record for ZigBee ``where``, or ``None``."""
        parsed = parse_zigbee_where(where, address_family="zigbee")
        if parsed is None:
            return None
        product = self._data["products"].get(parsed[0])
        if product is None:
            return None
        return product["units"].get(parsed[1])

    def is_dimmer_where(self, where: str) -> bool:
        """Return True when ``where`` is known in inventory as a ZigBee dimmer actuator."""
        rec = self.get_unit_record(where)
        return rec is not None and rec.get("dev_id") in ZIGBEE_DIMMER_DEV_IDS

    def is_non_actuator_where(self, where: str) -> bool:
        """Return True when ``where`` is known in inventory as a confirmed non-actuator."""
        rec = self.get_unit_record(where)
        return rec is not None and rec.get("dev_id") in ZIGBEE_NON_ACTUATOR_DEV_IDS

    def get_node_model(self, addr: str) -> str | None:
        """Return the cached human-readable model label for ZigBee node ``addr``."""
        product = self._data["products"].get(str(addr))
        if not product:
            return None
        for unit_rec in product["units"].values():
            model = unit_rec.get("model")
            if model:
                return model
        return None

    def is_reachable(self, addr: str) -> bool:
        """Return whether node ``addr`` is currently marked reachable."""
        product = self._data["products"].get(str(addr))
        return bool(product.get("reachable", False)) if product else False

    def mark_reachable(self, addr: str, *, source_message: Any = None) -> None:
        """Mark node ``addr`` reachable upon receiving a live RF frame."""
        addr_str = str(addr)
        now_mono = time.monotonic()
        product = self._data["products"].get(addr_str)
        unit_where = (
            self._extract_unicast_unit_where(source_message)
            if source_message is not None
            else None
        )
        if unit_where is not None:
            self._last_rx_monotonic[unit_where] = now_mono
            self._unit_rx_seq[unit_where] = self._unit_rx_seq.get(unit_where, 0) + 1
            self._cancel_echo_watchdog(unit_where)
        elif source_message is None:
            target_wheres: set[str] = {
                k
                for k in (
                    *self._echo_timers,
                    *self._unit_rx_seq,
                    *self._last_rx_monotonic,
                )
                if (parsed := parse_zigbee_where(k, address_family="zigbee")) is not None
                and parsed[0] == addr_str
            }
            if product is not None:
                for unit_rec in product["units"].values():
                    if unit_rec["unit"] != "00" and unit_rec["where"]:
                        target_wheres.add(unit_rec["where"])
            for w_key in target_wheres:
                self._last_rx_monotonic[w_key] = now_mono
                self._unit_rx_seq[w_key] = self._unit_rx_seq.get(w_key, 0) + 1
            self._cancel_echo_watchdog(addr_str)
        if product is None:
            return
        was_reachable = bool(product.get("reachable"))
        product["reachable"] = True
        product["last_seen"] = dt_util.utcnow().isoformat()
        if not was_reachable:
            self._schedule_save()
            self._notify_availability()
            is_join = source_message is not None and (
                getattr(source_message, "is_zigbee_join", False) is True
                or (
                    getattr(source_message, "who", None) == 13
                    and getattr(source_message, "what", None) in (33, "33")
                )
            )
            if source_message is not None and not is_join:
                self._request_supervisor_restore()
                source_where = (
                    effective_message_where(source_message, address_family="zigbee")
                    if getattr(source_message, "who", None) == 1
                    and getattr(source_message, "is_on", None) is not None
                    and not getattr(source_message, "is_toggle", False)
                    else None
                )
                for unit_rec in product["units"].values():
                    who = unit_rec.get("who")
                    if (
                        unit_rec["unit"] != "00"
                        and who in (1, 2)
                        and unit_rec["where"] != source_where
                    ):
                        self._enqueue_unit_poll(who, unit_rec["where"])

    def mark_unreachable(self, addr: str) -> None:
        """Mark node ``addr`` unreachable and notify subscribed entities."""
        addr_str = str(addr)
        self._cancel_echo_watchdog(addr_str)
        product = self._data["products"].get(addr_str)
        if product is None:
            return
        was_reachable = bool(product.get("reachable"))
        product["reachable"] = False
        if was_reachable:
            self._schedule_save()
            self._notify_availability()

    def reachable_light_wheres(self) -> list[str]:
        """Return sorted unicast WHO=1 WHERE addresses for reachable ZigBee nodes."""
        wheres: list[str] = []
        for product in self._data["products"].values():
            if not product.get("reachable"):
                continue
            for unit_rec in product["units"].values():
                if unit_rec["unit"] != "00" and unit_rec.get("who") == 1:
                    wheres.append(unit_rec["where"])
        return sorted(wheres)

    def seed_configured_platforms(
        self, configured_platforms: dict[str, dict[str, dict[str, Any]]]
    ) -> None:
        """Seed or enrich WHO 1/2 actuator units into ``configured_platforms``."""
        for product in self._data["products"].values():
            for unit_rec in product["units"].values():
                if unit_rec["unit"] == "00":
                    continue
                who = unit_rec.get("who")
                where = unit_rec["where"]
                if who == 1:
                    platform = "light"
                elif who == 2:
                    platform = "cover"
                else:
                    continue
                plat_dict = configured_platforms.setdefault(platform, {})
                is_dimmer = (
                    platform == "light"
                    and unit_rec.get("dev_id") in ZIGBEE_DIMMER_DEV_IDS
                )
                existing_key = (
                    where
                    if where in plat_dict
                    else (f"{who}-{where}" if f"{who}-{where}" in plat_dict else None)
                )
                if existing_key is not None:
                    existing = plat_dict[existing_key]
                    if not existing.get(CONF_DEVICE_MODEL) and unit_rec.get("model"):
                        existing[CONF_DEVICE_MODEL] = unit_rec["model"]
                    if not existing.get(CONF_MANUFACTURER):
                        existing[CONF_MANUFACTURER] = "Legrand / BTicino"
                    if is_dimmer and not existing.get(CONF_LOCK_FEATURES):
                        existing[CONF_DIMMABLE] = True
                    continue
                cfg: dict[str, Any] = {
                    CONF_WHERE: where,
                    CONF_DEVICE_MODEL: unit_rec.get("model") or None,
                    CONF_MANUFACTURER: "Legrand / BTicino",
                }
                if is_dimmer:
                    cfg[CONF_DIMMABLE] = True
                if platform == "cover":
                    cfg[CONF_EXPLICIT_KINEMATICS] = False
                plat_dict[where] = cfg

    def as_diagnostics(self) -> dict[str, Any]:
        """Return a redacted diagnostic summary of the ZigBee inventory."""
        products_summary: dict[str, dict[str, Any]] = {}
        reachable_count = 0
        unreachable_count = 0
        for addr, product in sorted(self._data["products"].items()):
            reachable = bool(product.get("reachable"))
            if reachable:
                reachable_count += 1
            else:
                unreachable_count += 1
            first_unit = next(iter(product["units"].values()), None)
            products_summary[addr] = {
                "index": product["index"],
                "reachable": reachable,
                "last_seen": product["last_seen"],
                "unit_count": len(product["units"]),
                "dev_id": first_unit["dev_id"] if first_unit else None,
                "model": first_unit["model"] if first_unit else None,
            }
        return {
            "eui64": "**REDACTED**",
            "product_count": self._data["product_count"],
            "reachable_count": reachable_count,
            "unreachable_count": unreachable_count,
            "last_scan_at": self._data["last_scan_at"],
            "products": products_summary,
        }

    def get_summary(self) -> dict[str, Any]:
        """Return a redacted diagnostic summary of the ZigBee inventory."""
        return self.as_diagnostics()

    def schedule_background_refresh(self) -> asyncio.Task[None] | None:
        """Spawn a lowest-tier background scan if one is not already active."""
        self._ensure_subscribed()
        if self._refresh_task is not None and not self._refresh_task.done():
            return self._refresh_task
        hass = getattr(self.handler, "hass", None)
        if hass is None or not hasattr(hass, "async_create_background_task"):
            return None
        self._refresh_task = hass.async_create_background_task(
            self.async_run_scan(include_diagnostic_probes=False),
            name=f"{self._task_prefix}_refresh",
        )
        return self._refresh_task

    def cancel(self) -> None:
        """Cancel any active ZigBee scan, timers, tasks, and bus subscription."""
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None
        if self._unsub_bus is not None:
            self._unsub_bus()
            self._unsub_bus = None
        for unsub_timer in list(self._echo_timers.values()):
            unsub_timer()
        self._echo_timers.clear()
        if self._supervisor_timer is not None:
            self._supervisor_timer()
            self._supervisor_timer = None
        for task in tuple(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        self._enriching_addrs.clear()
        self._pending_join_addrs.clear()
        self._pending_enrich_addrs.clear()
        self._pending_unit_polls.clear()
        self._forgotten_at_epoch.clear()
        self._enrich_epochs.clear()
        self._active_scan_epoch = None
        self._active_scan_id = None
        self._pending_supervisor_restore = False

    async def _send_lowest_tier(
        self, cmd: OWNCommand, *, timeout: float = PRODUCT_INFO_TIMEOUT
    ) -> _TierSendOutcome:
        """Yield while Tier-0 commands are queued, then enqueue ``cmd`` at ``_TIER_OTHERS``."""
        send_buffer = self.handler.send_buffer
        has_tier0 = getattr(send_buffer, "has_tier0_commands", None)
        while callable(has_tier0) and has_tier0():
            await asyncio.sleep(0.1)

        ctx_epoch = _CURRENT_OP_EPOCH.get()
        eff_epoch = self._op_epoch if ctx_epoch is None else ctx_epoch
        loop = asyncio.get_running_loop()
        written: asyncio.Future[float] = loop.create_future()
        envelope: dict[str, Any] = {
            "message": cmd,
            "is_status_request": True,
            "tier_override": _TIER_OTHERS,
            "timeout": timeout,
            "written": written,
            "op_epoch": eff_epoch,
        }
        if getattr(cmd, "who", None) == 13 and getattr(cmd, "dimension", None) == 66:
            envelope["zigbee_owned_dim66"] = True
        await send_buffer.put(envelope)

        try:
            done, _ = await asyncio.wait({written}, timeout=timeout + 15.0)
        except BaseException:
            if not written.done():
                written.cancel()
            raise
        if not done and not written.done():
            written.cancel()

        timed_out = getattr(written, "_command_timeout", False) is True or not done
        nacked = getattr(written, "_gateway_nack", False) is True
        busy = getattr(written, "_gateway_busy", False) is True
        not_written = getattr(written, "_not_written", False) is True
        collected = getattr(written, "_collected_responses", None)
        responses = list(collected) if isinstance(collected, list) else []
        written_ok = written in done and not written.cancelled()
        return _TierSendOutcome(
            written_ok=written_ok,
            timed_out=timed_out,
            nacked=nacked,
            busy=busy,
            responses=responses,
            not_written=not_written,
        )

    def _mark_index_unreachable(self, index: int) -> None:
        for addr, product in list(self._data["products"].items()):
            prod_idx = product.get("index")
            if (
                isinstance(prod_idx, int)
                and not isinstance(prod_idx, bool)
                and prod_idx == index
            ):
                self.mark_unreachable(addr)

    def _update_device_registry_model(self, addr: str, model: str) -> None:
        entry = getattr(self.handler, "config_entry", None)
        entry_id = getattr(entry, "entry_id", None)
        if not isinstance(entry_id, str) or not entry_id:
            return
        dev_reg = dr.async_get(self.handler.hass)
        target_ident = (DOMAIN, f"{self.handler.mac}-zigbee-{addr}")
        for dev in dr.async_entries_for_config_entry(dev_reg, entry_id):
            if target_ident in dev.identifiers and (
                dev.model != model or dev.manufacturer != "Legrand / BTicino"
            ):
                dev_reg.async_update_device(
                    dev.id,
                    model=model,
                    manufacturer="Legrand / BTicino",
                )

    def _prune_non_actuator_entities(self, zb_where: str) -> None:
        """Remove stale auto-discovered light/cover entities once DIM 66 identifies a control."""
        entry = getattr(self.handler, "config_entry", None)
        entry_id = getattr(entry, "entry_id", None)
        hass = getattr(self.handler, "hass", None)
        if not isinstance(hass, HomeAssistant) or not isinstance(entry_id, str) or not entry_id:
            return

        runtime = getattr(entry, "runtime_data", None)
        platforms = getattr(runtime, "platforms", None)
        ent_reg = er.async_get(hass)
        for domain, who_str in (("light", "1"), ("cover", "2")):
            dom_platforms = platforms.get(domain) if isinstance(platforms, dict) else None
            if isinstance(dom_platforms, dict) and (
                zb_where in dom_platforms or f"{who_str}-{zb_where}" in dom_platforms
            ):
                continue
            uid = f"{self.handler.mac}-{who_str}-{zb_where}"
            if (
                (entity_id := ent_reg.async_get_entity_id(domain, DOMAIN, uid)) is not None
                and (reg_entry := ent_reg.async_get(entity_id)) is not None
            ):
                prune_entity(hass, ent_reg, reg_entry, entry_id)

    async def _restore_supervisor(
        self, *, already_paced_since: float | None = None
    ) -> None:
        """Restore OpenZigBee supervisor mode (``*13*66*##``, KB ``c001825``) with bounded retry."""
        self._pending_supervisor_restore = False
        for attempt in range(_SUPERVISOR_MAX_ATTEMPTS):
            if not getattr(self.handler, "is_connected", False):
                return
            await self._pace_rf_broadcast(
                already_paced_since=already_paced_since if attempt == 0 else None
            )
            if not getattr(self.handler, "is_connected", False):
                return
            try:
                outcome = await self._send_lowest_tier(
                    OWNGatewayCommand.enable_supervisor(), timeout=CONTROL_TIMEOUT
                )
            except Exception as err:  # noqa: BLE001 - best-effort supervisor restore in finally
                LOGGER.debug(
                    "%s Failed to restore ZigBee supervisor mode: %s",
                    self.handler.log_id,
                    err,
                )
                return
            if not outcome.not_written:
                self.note_rf_broadcast_sent()
            if (
                outcome.written_ok
                and not outcome.busy
                and not outcome.nacked
                and not outcome.timed_out
            ):
                return
            if attempt + 1 < _SUPERVISOR_MAX_ATTEMPTS:
                retry_delay = max(
                    SUPERVISOR_MIN_INTERVAL_S,
                    _SUPERVISOR_RETRY_DELAY_S * (attempt + 1),
                )
                await asyncio.sleep(retry_delay)

    def _schedule_supervisor_restore(self) -> None:
        """Schedule a debounced, rate-limited (<= 1/s) ``*13*66*##`` Supervisor restore."""
        if self._supervisor_timer is not None:
            return
        hass = getattr(self.handler, "hass", None)
        if not isinstance(hass, HomeAssistant):
            return
        scheduled_since = self._last_supervisor_at
        delay = (
            _SUPERVISOR_DEBOUNCE_S
            if scheduled_since is None
            else max(
                _SUPERVISOR_DEBOUNCE_S,
                SUPERVISOR_MIN_INTERVAL_S - (time.monotonic() - scheduled_since),
            )
        )

        @callback
        def _fire(_now: Any) -> None:
            self._supervisor_timer = None
            self._spawn_bg_task(
                self._restore_supervisor(already_paced_since=scheduled_since),
                name=f"{self._task_prefix}_supervisor",
            )

        self._supervisor_timer = async_call_later(
            hass, delay, HassJob(_fire, cancel_on_shutdown=True)
        )

    def _request_supervisor_restore(self) -> None:
        """Schedule ``*13*66*##`` now, or defer to post-scan drain if a scan holds ``_scan_lock``."""
        if self._scan_lock.locked():
            self._pending_supervisor_restore = True
        else:
            self._schedule_supervisor_restore()

    @staticmethod
    def _extract_zigbee_addr(message: Any) -> str | None:
        addr = getattr(message, "zigbee_device_id", None)
        if isinstance(addr, str) and addr:
            return addr
        parsed = parse_zigbee_where(
            effective_message_where(message, address_family="zigbee"),
            address_family="zigbee",
        )
        return parsed[0] if parsed is not None else None

    @staticmethod
    def _extract_unicast_unit_where(message: Any) -> str | None:
        parsed = parse_zigbee_where(
            effective_message_where(message, address_family="zigbee"),
            address_family="zigbee",
        )
        if parsed is None:
            return None
        addr, unit = parsed
        if addr == "0" or unit == "00":
            return None
        return f"{addr}{unit}#9"

    def _enqueue_unit_poll(self, who: int, zb_where: str) -> None:
        pair = (who, zb_where)
        if pair not in self._pending_unit_polls:
            self._pending_unit_polls.append(pair)
        if not self._scan_lock.locked() and not self._drain_polls_active:
            self._spawn_bg_task(
                self._drain_pending_unit_polls(),
                name=f"{self._task_prefix}_unit_polls",
            )

    async def _drain_unit_polls_inner(
        self, started_connected: bool, *, abort_on_scan_lock: bool
    ) -> None:
        if self._drain_polls_active or (
            abort_on_scan_lock and self._scan_lock.locked()
        ):
            return
        self._drain_polls_active = True
        timed_out_addrs: list[str] = []
        alive_addrs: set[str] = set()
        try:
            while self._pending_unit_polls:
                if self._scan_aborted(started_connected) or (
                    abort_on_scan_lock and self._scan_lock.locked()
                ):
                    break
                who, where = self._pending_unit_polls.pop(0)
                parsed = parse_zigbee_where(where, address_family="zigbee")
                if parsed is not None and not self.is_reachable(parsed[0]):
                    continue
                unit_cmd: OWNCommand = (
                    OWNLightingCommand.status(where)
                    if who == 1
                    else OWNAutomationCommand.status(where)
                )
                outcome = await self._send_lowest_tier(
                    unit_cmd, timeout=UNIT_POLL_TIMEOUT
                )
                if (
                    outcome.busy
                    and not self._scan_aborted(started_connected)
                    and not (abort_on_scan_lock and self._scan_lock.locked())
                ):
                    await asyncio.sleep(_SUPERVISOR_RETRY_DELAY_S)
                    outcome = await self._send_lowest_tier(
                        unit_cmd, timeout=UNIT_POLL_TIMEOUT
                    )
                if parsed is not None:
                    if outcome.timed_out:
                        if parsed[0] not in timed_out_addrs:
                            timed_out_addrs.append(parsed[0])
                    else:
                        alive_addrs.add(parsed[0])
            if not self._scan_aborted(started_connected) and not (
                abort_on_scan_lock and self._scan_lock.locked()
            ):
                for addr in timed_out_addrs:
                    if addr not in alive_addrs:
                        self.mark_unreachable(addr)
        finally:
            self._drain_polls_active = False

    async def _drain_pending_unit_polls(self) -> None:
        """Poll queued WHO 1/2 actuator endpoints to trigger discovery and sync state."""
        started_connected = bool(getattr(self.handler, "is_connected", True))
        await self._drain_unit_polls_inner(started_connected, abort_on_scan_lock=True)

    def _ingest_dim66_event(
        self,
        ev: OWNGatewayEvent,
        *,
        fallback_index: int | None = None,
        now_iso: str | None = None,
        op_epoch: int | None = None,
    ) -> bool:
        """Ingest one online or offline Dimension 66 ``OWNGatewayEvent``."""
        if getattr(ev, "dimension", None) != 66:
            return False
        cur_scan_id = self._active_scan_id
        prev_scan_tag = getattr(ev, "_zigbee_ingested_scan", None)
        if (
            cur_scan_id is not None
            and isinstance(prev_scan_tag, tuple)
            and len(prev_scan_tag) == 2
            and prev_scan_tag[0] == cur_scan_id
            and isinstance(prev_scan_tag[1], bool)
        ):
            if prev_scan_tag[1] and fallback_index is not None:
                addr_done = self._extract_zigbee_addr(ev)
                if (
                    addr_done is not None
                    and (prod_done := self._data["products"].get(addr_done)) is not None
                    and prod_done.get("index") is None
                ):
                    prod_done["index"] = fallback_index
            return prev_scan_tag[1]

        ev_epoch = getattr(ev, "_op_epoch", None)
        if op_epoch is not None:
            effective_epoch: int | None = op_epoch
        elif isinstance(ev_epoch, int) and not isinstance(ev_epoch, bool):
            effective_epoch = ev_epoch
        else:
            effective_epoch = self._active_scan_epoch

        ev_idx = getattr(ev, "zigbee_product_index", None)
        dim_vals = getattr(ev, "dimension_value", None)
        if (
            not (isinstance(ev_idx, int) and not isinstance(ev_idx, bool))
            and getattr(ev, "zigbee_device_type_code", None) is None
            and isinstance(dim_vals, (list, tuple))
            and dim_vals
            and str(dim_vals[0]).isascii()
            and str(dim_vals[0]).isdigit()
        ):
            ev_idx = int(str(dim_vals[0]))
        index = (
            ev_idx
            if isinstance(ev_idx, int) and not isinstance(ev_idx, bool)
            else fallback_index
        )
        is_spec_empty_offline = (
            not effective_message_where(ev, address_family="zigbee")
            and isinstance(dim_vals, (list, tuple))
            and len(dim_vals) >= 2
            and str(dim_vals[-1]) == ""
        )
        if getattr(ev, "is_zigbee_product_unreachable", False) or is_spec_empty_offline:
            addr = self._extract_zigbee_addr(ev)
            if isinstance(addr, str) and addr:
                if self._is_stale_for_forgotten(addr, effective_epoch):
                    return False
                existing = self._data["products"].get(addr)
                if existing is None:
                    self._data["products"][addr] = {
                        "addr": addr,
                        "index": index,
                        "reachable": False,
                        "last_seen": None,
                        "units": {},
                    }
                    self._schedule_save()
                else:
                    if index is not None:
                        existing["index"] = index
                    self.mark_unreachable(addr)
            elif index is not None:
                self._mark_index_unreachable(index)
            if cur_scan_id is not None:
                with contextlib.suppress(AttributeError, TypeError):
                    setattr(ev, "_zigbee_ingested_scan", (cur_scan_id, False))
            return False

        addr = getattr(ev, "zigbee_device_id", None)
        unit = getattr(ev, "zigbee_unit", None)
        zb_where = getattr(ev, "zigbee_where", None)
        if not (
            isinstance(addr, str)
            and addr
            and isinstance(unit, str)
            and unit
            and isinstance(zb_where, str)
            and zb_where
        ):
            eff = effective_message_where(ev, address_family="zigbee")
            parsed_zb = parse_zigbee_where(eff, address_family="zigbee")
            if parsed_zb is None:
                return False
            addr, unit = parsed_zb
            zb_where = f"{addr}{unit}#9"
        if self._is_stale_for_forgotten(addr, effective_epoch):
            return False
        dev_id = getattr(ev, "zigbee_device_type_code", None)
        if not isinstance(dev_id, int) or isinstance(dev_id, bool):
            return False

        existing_product = self._data["products"].get(addr)
        idx_val: int | None = (
            index
            if index is not None
            else (existing_product.get("index") if existing_product is not None else None)
        )
        ts = now_iso or dt_util.utcnow().isoformat()
        model = getattr(ev, "zigbee_device_type", None) or f"Unknown ({dev_id})"
        who = dev_id_to_who(dev_id)
        was_new_product = existing_product is None
        product = self._data["products"].setdefault(
            addr,
            {
                "addr": addr,
                "index": idx_val,
                "reachable": True,
                "last_seen": ts,
                "units": {},
            },
        )
        was_reachable = bool(product.get("reachable", False)) and not was_new_product
        prev_unit = product["units"].get(unit)
        new_unit: ZigbeeUnitRecord = {
            "unit": unit,
            "where": zb_where,
            "who": who,
            "dev_id": dev_id,
            "model": model,
        }
        product["index"] = idx_val
        product["reachable"] = True
        product["last_seen"] = ts
        product["units"][unit] = new_unit

        runtime = getattr(getattr(self.handler, "config_entry", None), "runtime_data", None)
        platforms = getattr(runtime, "platforms", None)
        if isinstance(platforms, dict):
            self.seed_configured_platforms(platforms)
            hass = getattr(self.handler, "hass", None)
            if unit != "00" and who in (1, 2) and isinstance(hass, HomeAssistant):
                async_dispatcher_send(
                    hass,
                    f"myhome_reconfigure_{self.handler.mac}",
                    "light" if who == 1 else "cover",
                )

        self._update_device_registry_model(addr, model)
        if dev_id in ZIGBEE_NON_ACTUATOR_DEV_IDS:
            self._prune_non_actuator_entities(zb_where)

        if prev_unit != new_unit or not was_reachable:
            self._schedule_save()
            self._notify_availability()
        if prev_unit is None and unit != "00" and who in (1, 2):
            self._enqueue_unit_poll(who, zb_where)
        if cur_scan_id is not None:
            with contextlib.suppress(AttributeError, TypeError):
                setattr(ev, "_zigbee_ingested_scan", (cur_scan_id, True))
        return True

    def _ingest_dim66_frames(
        self,
        index: int | None,
        responses: list[Any],
        now_iso: str,
        *,
        op_epoch: int | None = None,
    ) -> bool:
        """Process collected Dimension 66 frames for product ``index``."""
        updated = False
        for ev in responses:
            if not isinstance(ev, OWNGatewayEvent) or getattr(ev, "dimension", None) != 66:
                continue
            if self._ingest_dim66_event(
                ev, fallback_index=index, now_iso=now_iso, op_epoch=op_epoch
            ):
                updated = True
        return updated

    def _schedule_passive_enrich(self, addr: str, index: int | None) -> None:
        """Passively query ``*#13**66*<index>##`` for an online unenriched or newly seen node."""
        if addr in self._enriching_addrs or getattr(self.handler, "is_connected", True) is False:
            return
        resolved_index: int | None = (
            index if isinstance(index, int) and not isinstance(index, bool) else None
        )
        if self._scan_lock.locked():
            if resolved_index is not None:
                self._pending_enrich_addrs[addr] = resolved_index
            elif addr not in self._pending_join_addrs:
                self._pending_join_addrs.append(addr)
            return
        self._enriching_addrs.add(addr)
        self._enrich_epochs[addr] = self._op_epoch
        if resolved_index is None:
            if (
                self._spawn_bg_task(
                    self._async_discover_joined_node(addr),
                    name=f"{self._task_prefix}_join_{addr}",
                )
                is None
            ):
                self._enriching_addrs.discard(addr)
                self._enrich_epochs.pop(addr, None)
            return
        if (
            self._spawn_bg_task(
                self._async_passive_enrich(addr, resolved_index),
                name=f"{self._task_prefix}_enrich_{addr}",
            )
            is None
        ):
            self._enriching_addrs.discard(addr)
            self._enrich_epochs.pop(addr, None)

    async def _async_passive_enrich(
        self, addr: str, index: int, *, op_epoch: int | None = None
    ) -> None:
        eff_epoch = self._enrich_epochs.pop(addr, None) if op_epoch is None else op_epoch
        tok = _CURRENT_OP_EPOCH.set(eff_epoch)
        try:
            now_iso = dt_util.utcnow().isoformat()
            outcome = await self._send_lowest_tier(
                OWNGatewayCommand.get_product_info(index),
                timeout=PRODUCT_INFO_TIMEOUT,
            )
            if outcome.responses:
                self._ingest_dim66_frames(
                    index, outcome.responses, now_iso, op_epoch=eff_epoch
                )
        finally:
            _CURRENT_OP_EPOCH.reset(tok)
            self._enriching_addrs.discard(addr)

    async def _async_discover_joined_node(
        self, addr: str, *, op_epoch: int | None = None
    ) -> None:
        """Query ``*#13**67##`` and tail ``DIM 66`` indices for a brand-new ``WHAT 33`` node."""
        eff_epoch = self._enrich_epochs.pop(addr, None) if op_epoch is None else op_epoch
        tok = _CURRENT_OP_EPOCH.set(eff_epoch)
        try:
            async with self._scan_lock:
                if self._is_stale_for_forgotten(addr, eff_epoch):
                    return
                existing = self._data["products"].get(addr)
                if existing is not None and existing["units"]:
                    return
                now_iso = dt_util.utcnow().isoformat()
                known_idx = existing.get("index") if existing is not None else None
                if (
                    existing is not None
                    and isinstance(known_idx, int)
                    and not isinstance(known_idx, bool)
                ):
                    info_outcome = await self._send_lowest_tier(
                        OWNGatewayCommand.get_product_info(known_idx),
                        timeout=PRODUCT_INFO_TIMEOUT,
                    )
                    resp_addrs: set[str] = set()
                    if info_outcome.responses:
                        self._ingest_dim66_frames(
                            known_idx, info_outcome.responses, now_iso, op_epoch=eff_epoch
                        )
                        for ev in info_outcome.responses:
                            if (
                                isinstance(ev, OWNGatewayEvent)
                                and getattr(ev, "dimension", None) == 66
                            ):
                                resp_addr = self._extract_zigbee_addr(ev)
                                if resp_addr:
                                    resp_addrs.add(resp_addr)
                    if resp_addrs and addr not in resp_addrs:
                        existing["index"] = None
                    else:
                        return

                old_count = _safe_nonneg_int(self._data.get("product_count"), 0)
                count_outcome = await self._send_lowest_tier(
                    OWNGatewayCommand.request_product_count(),
                    timeout=CONTROL_TIMEOUT,
                )
                new_count: int | None = None
                for item in count_outcome.responses:
                    cnt = getattr(item, "network_product_count", None)
                    if isinstance(cnt, int) and not isinstance(cnt, bool):
                        new_count = cnt
                        break
                if new_count is None or new_count <= 0:
                    return
                self._data["product_count"] = new_count
                tail_indices = (
                    list(range(old_count, new_count))
                    if 0 <= old_count < new_count
                    else list(range(new_count))
                )
                fallback_indices = [
                    idx for idx in range(new_count) if idx not in tail_indices
                ]
                for idx in [*tail_indices, *fallback_indices]:
                    if self._is_stale_for_forgotten(addr, eff_epoch):
                        return
                    if addr in self._data["products"] and self._data["products"][addr]["units"]:
                        break
                    info_outcome = await self._send_lowest_tier(
                        OWNGatewayCommand.get_product_info(idx),
                        timeout=PRODUCT_INFO_TIMEOUT,
                    )
                    if info_outcome.responses:
                        self._ingest_dim66_frames(
                            idx, info_outcome.responses, now_iso, op_epoch=eff_epoch
                        )
                    if addr in self._data["products"] and self._data["products"][addr]["units"]:
                        break
        finally:
            _CURRENT_OP_EPOCH.reset(tok)
            self._enriching_addrs.discard(addr)
            if not self._scan_lock.locked():
                self._drain_post_scan_queues()

    def _handle_zigbee_join(self, addr: str | None) -> None:
        """Handle ``WHO 13 WHAT 33`` join announcement (KB ``c001825``)."""
        self._request_supervisor_restore()
        if not addr:
            return
        self._forgotten_at_epoch.pop(addr, None)
        product = self._data["products"].get(addr)
        if product is not None:
            self.mark_reachable(addr)
            if not product["units"]:
                self._schedule_passive_enrich(addr, product["index"])
            else:
                for unit_rec in product["units"].values():
                    who = unit_rec.get("who")
                    if unit_rec["unit"] != "00" and who in (1, 2):
                        self._enqueue_unit_poll(who, unit_rec["where"])
            return
        self._schedule_passive_enrich(addr, None)

    @callback
    def _on_bus_message(self, message: Any) -> None:
        """Handle collected, NACKed, and event-stream ZigBee frames on ``myhome_message_{mac}``."""
        if isinstance(message, (OWNGatewayEvent, OWNGatewayCommand)):
            dim = getattr(message, "dimension", None)
            what = getattr(message, "what", None)
            if isinstance(message, OWNGatewayEvent):
                if dim == 66:
                    if getattr(message, "_zigbee_owned_dim66", False) is True:
                        return
                    self._ingest_dim66_event(message)
                    return
                if dim == 67:
                    count = getattr(message, "network_product_count", None)
                    if isinstance(count, int) and not isinstance(count, bool):
                        self._data["product_count"] = count
                    self._request_supervisor_restore()
                    return
            if dim is None:
                if what in (22, "22"):
                    self._request_supervisor_restore()
                    return
                if getattr(message, "is_zigbee_join", False) is True or what in (
                    33,
                    "33",
                ):
                    self._handle_zigbee_join(self._extract_zigbee_addr(message))
                    return
                if getattr(message, "is_zigbee_leave", False) is True or what in (
                    34,
                    "34",
                ):
                    addr = self._extract_zigbee_addr(message)
                    if addr:
                        self.mark_unreachable(addr)
                    return

        addr = zigbee_frame_proves_reachability(message)
        if addr:
            if not getattr(message, "_from_status_request", False) and not getattr(
                message, "is_status_reply", False
            ):
                self._forgotten_at_epoch.pop(addr, None)
            if addr in self._forgotten_at_epoch:
                return
            self.mark_reachable(addr, source_message=message)
            product = self._data["products"].get(addr)
            if product is None:
                self._schedule_passive_enrich(addr, None)
            elif not product["units"]:
                self._schedule_passive_enrich(addr, product["index"])

    def snapshot_rx_seq(self, message: Any) -> int | None:
        """Return the current inbound frame sequence for ``message``'s ZigBee unit."""
        zb_where = self._extract_unicast_unit_where(message)
        return self._unit_rx_seq.get(zb_where, 0) if zb_where is not None else None

    def note_unicast_command_sent(
        self,
        message: Any,
        written_at: float,
        *,
        rx_seq_before: int | None = None,
    ) -> None:
        """Arm the ``4.5 s`` missing-echo watchdog for unicast WHO 1/2 ZigBee commands."""
        self._ensure_subscribed()
        hass = getattr(self.handler, "hass", None)
        if not isinstance(hass, HomeAssistant):
            return
        who = getattr(message, "who", None)
        if who not in (1, 2):
            return
        if getattr(message, "is_status_request", False) or getattr(
            message, "is_dimension_request", False
        ):
            return
        zb_where = self._extract_unicast_unit_where(message)
        if zb_where is None:
            return
        parsed = parse_zigbee_where(zb_where, address_family="zigbee")
        assert parsed is not None
        addr, unit = parsed
        if rx_seq_before is not None:
            if self._unit_rx_seq.get(zb_where, 0) != rx_seq_before:
                return
        elif self._last_rx_monotonic.get(zb_where, 0.0) > written_at:
            return

        self._cancel_echo_watchdog(zb_where)
        armed_epoch = self._op_epoch

        @callback
        def _on_watchdog_expired(_now: Any) -> None:
            self._echo_timers.pop(zb_where, None)
            self._spawn_bg_task(
                self._verify_missing_echo(
                    addr, int(who), zb_where, op_epoch=armed_epoch
                ),
                name=f"{self._task_prefix}_watchdog_{unit}_{addr}",
            )

        self._echo_timers[zb_where] = async_call_later(
            hass,
            ZIGBEE_ECHO_WATCHDOG_S,
            HassJob(_on_watchdog_expired, cancel_on_shutdown=True),
        )

    async def _verify_missing_echo(
        self,
        addr: str,
        who: int,
        zb_where: str,
        *,
        op_epoch: int | None = None,
    ) -> None:
        """Probe ``DIM 66`` after a missing command echo; mark unreachable or resync unit."""
        eff_epoch = self._op_epoch if op_epoch is None else op_epoch
        if self._watchdog_aborted() or self._is_stale_for_forgotten(addr, eff_epoch):
            return
        tok = _CURRENT_OP_EPOCH.set(eff_epoch)
        try:
            product = self._data["products"].get(addr)
            if product is not None:
                now_iso = dt_util.utcnow().isoformat()
                prod_idx = product.get("index")
                resolved_prod_idx: int | None = (
                    prod_idx
                    if isinstance(prod_idx, int) and not isinstance(prod_idx, bool)
                    else None
                )
                need_direct_probe = resolved_prod_idx is None
                if resolved_prod_idx is not None:
                    info_outcome = await self._send_lowest_tier(
                        OWNGatewayCommand.get_product_info(resolved_prod_idx),
                        timeout=PRODUCT_INFO_TIMEOUT,
                    )
                    if self._watchdog_aborted() or self._is_stale_for_forgotten(
                        addr, eff_epoch
                    ):
                        return
                    if info_outcome.responses:
                        self._ingest_dim66_frames(
                            prod_idx,
                            info_outcome.responses,
                            now_iso,
                            op_epoch=eff_epoch,
                        )
                    if info_outcome.busy:
                        return
                    resp_addrs = {
                        resp_addr
                        for r in info_outcome.responses
                        if (resp_addr := self._extract_zigbee_addr(r)) is not None
                    }
                    if resp_addrs and addr not in resp_addrs:
                        if product.get("index") == prod_idx:
                            product["index"] = None
                        need_direct_probe = True
                    elif (
                        info_outcome.nacked
                        or info_outcome.timed_out
                        or not info_outcome.written_ok
                        or any(
                            getattr(r, "is_zigbee_product_unreachable", False)
                            and self._extract_zigbee_addr(r) == addr
                            for r in info_outcome.responses
                        )
                    ):
                        self.mark_unreachable(addr)
                        return

                if need_direct_probe:
                    direct_outcome = await self._send_lowest_tier(
                        OWNGatewayCommand(f"*#13*{addr}00#9*66##"),
                        timeout=PRODUCT_INFO_TIMEOUT,
                    )
                    if self._watchdog_aborted() or self._is_stale_for_forgotten(
                        addr, eff_epoch
                    ):
                        return
                    if direct_outcome.responses:
                        self._ingest_dim66_frames(
                            None,
                            direct_outcome.responses,
                            now_iso,
                            op_epoch=eff_epoch,
                        )
                    if direct_outcome.busy:
                        return
                    matching_live = any(
                        self._extract_zigbee_addr(r) == addr
                        and not getattr(r, "is_zigbee_product_unreachable", False)
                        for r in direct_outcome.responses
                    )
                    if (
                        direct_outcome.nacked
                        or direct_outcome.timed_out
                        or not direct_outcome.written_ok
                        or (direct_outcome.responses and not matching_live)
                    ):
                        self.mark_unreachable(addr)
                        return

            poll_cmd: OWNCommand = (
                OWNLightingCommand.status(zb_where)
                if who == 1
                else OWNAutomationCommand.status(zb_where)
            )
            poll_outcome = await self._send_lowest_tier(
                poll_cmd, timeout=UNIT_POLL_TIMEOUT
            )
            if self._watchdog_aborted() or self._is_stale_for_forgotten(
                addr, eff_epoch
            ):
                return
            if poll_outcome.timed_out or (
                poll_outcome.nacked and not poll_outcome.busy
            ):
                self.mark_unreachable(addr)
        finally:
            _CURRENT_OP_EPOCH.reset(tok)

    def _drain_post_scan_queues(self) -> None:
        """Drain ``WHAT 33`` joins, supervisor restore, and passive enrichments queued mid-scan."""
        if self._pending_supervisor_restore:
            self._pending_supervisor_restore = False
            self._schedule_supervisor_restore()
        pending_enrich = dict(self._pending_enrich_addrs)
        self._pending_enrich_addrs.clear()
        for addr in pending_enrich:
            product = self._data["products"].get(addr)
            if product is not None and not product["units"]:
                self._schedule_passive_enrich(addr, product["index"])

        pending_joins = list(self._pending_join_addrs)
        self._pending_join_addrs.clear()
        for addr in pending_joins:
            product = self._data["products"].get(addr)
            if product is not None:
                if not product["units"]:
                    self._schedule_passive_enrich(addr, product["index"])
                continue
            self._schedule_passive_enrich(addr, None)

    async def async_run_scan(
        self, *, include_diagnostic_probes: bool = False
    ) -> None:
        """Run a yield-aware ZigBee network scan and poll reachable actuator units."""
        self._ensure_subscribed()
        async with self._scan_lock:
            scan_epoch = self._op_epoch
            started_connected = bool(getattr(self.handler, "is_connected", True))
            self._scan_run_seq += 1
            self._active_scan_id = self._scan_run_seq
            self._active_scan_epoch = scan_epoch
            scan_tok = _CURRENT_OP_EPOCH.set(scan_epoch)
            count_event = asyncio.Event()
            product_count_box: list[int] = []

            @callback
            def _on_gateway_message(message: Any) -> None:
                count = getattr(message, "network_product_count", None)
                if (
                    isinstance(message, OWNGatewayEvent)
                    and getattr(message, "dimension", None) == 67
                    and isinstance(count, int)
                    and not isinstance(count, bool)
                ):
                    product_count_box.append(count)
                    count_event.set()

            unsub = async_dispatcher_connect(
                self.handler.hass,
                f"myhome_message_{self.handler.mac}",
                _on_gateway_message,
            )
            product_count: int | None = None
            supervisor_restored = False
            scan_cancelled = False
            try:
                await self._pace_rf_broadcast()
                scan_outcome = await self._send_lowest_tier(
                    OWNGatewayCommand.scan_network(),
                    timeout=CONTROL_TIMEOUT,
                )
                if not scan_outcome.not_written:
                    self.note_rf_broadcast_sent()
                if scan_outcome.written_ok:
                    try:
                        await asyncio.wait_for(
                            count_event.wait(), timeout=SCAN_PRODUCT_COUNT_TIMEOUT
                        )
                    except TimeoutError:
                        pass
                if product_count_box:
                    product_count = product_count_box[-1]
                elif scan_outcome.written_ok or scan_outcome.nacked:
                    count_outcome = await self._send_lowest_tier(
                        OWNGatewayCommand.request_product_count(),
                        timeout=CONTROL_TIMEOUT,
                    )
                    for item in count_outcome.responses:
                        item_count = getattr(item, "network_product_count", None)
                        if (
                            isinstance(item, OWNGatewayEvent)
                            and isinstance(item_count, int)
                            and not isinstance(item_count, bool)
                        ):
                            product_count = item_count
                            break
                    if product_count is None and product_count_box:
                        product_count = product_count_box[-1]

                await self._restore_supervisor()
                supervisor_restored = True

                if product_count is not None:
                    now_iso = dt_util.utcnow().isoformat()
                    self._data["product_count"] = product_count
                    self._data["last_scan_at"] = now_iso
                    self._data["firmware"] = self.handler.firmware
                    for p in range(product_count):
                        if self._scan_aborted(started_connected):
                            break
                        info_outcome = await self._send_lowest_tier(
                            OWNGatewayCommand.get_product_info(p),
                            timeout=PRODUCT_INFO_TIMEOUT,
                        )
                        has_live = (
                            self._ingest_dim66_frames(
                                p, info_outcome.responses, now_iso, op_epoch=scan_epoch
                            )
                            if info_outcome.responses
                            else False
                        )
                        if (
                            info_outcome.busy
                            and not has_live
                            and not self._scan_aborted(started_connected)
                        ):
                            await asyncio.sleep(_SUPERVISOR_RETRY_DELAY_S)
                            info_outcome = await self._send_lowest_tier(
                                OWNGatewayCommand.get_product_info(p),
                                timeout=PRODUCT_INFO_TIMEOUT,
                            )
                            if info_outcome.responses:
                                has_live = self._ingest_dim66_frames(
                                    p, info_outcome.responses, now_iso, op_epoch=scan_epoch
                                )
                        if info_outcome.busy and not has_live:
                            continue
                        if (
                            info_outcome.timed_out
                            or info_outcome.nacked
                            or not info_outcome.written_ok
                        ):
                            if not self._scan_aborted(started_connected):
                                self._mark_index_unreachable(p)
                            continue
                        if not has_live and not any(
                            prod.get("index") == p
                            and prod.get("reachable")
                            and isinstance((ls := prod.get("last_seen")), str)
                            and ls >= now_iso
                            for prod in self._data["products"].values()
                        ):
                            self._mark_index_unreachable(p)
                    if not self._scan_aborted(started_connected):
                        for cached_addr, cached_prod in list(
                            self._data["products"].items()
                        ):
                            c_idx = cached_prod.get("index")
                            if (
                                isinstance(c_idx, int)
                                and not isinstance(c_idx, bool)
                                and c_idx >= product_count
                            ):
                                self.mark_unreachable(cached_addr)
                        for f_addr, f_ep in list(self._forgotten_at_epoch.items()):
                            if f_ep < scan_epoch:
                                self._forgotten_at_epoch.pop(f_addr, None)
                    self._schedule_save()
            except asyncio.CancelledError:
                scan_cancelled = True
                raise
            finally:
                self._active_scan_epoch = None
                self._active_scan_id = None
                unsub()
                if (
                    not supervisor_restored
                    and not scan_cancelled
                    and self._unsub_bus is not None
                    and not getattr(self.handler, "_terminate_listener", False)
                ):
                    await self._restore_supervisor()

            try:
                if product_count is not None:
                    polled_wheres: set[str] = set()
                    for product in list(self._data["products"].values()):
                        if self._scan_aborted(started_connected):
                            break
                        if not product.get("reachable") or product["addr"] in self._forgotten_at_epoch:
                            continue
                        any_polled = False
                        all_timed_out = True
                        for unit_rec in list(product["units"].values()):
                            if self._scan_aborted(started_connected):
                                break
                            who = unit_rec.get("who")
                            where = unit_rec["where"]
                            if unit_rec["unit"] == "00":
                                continue
                            if who == 1:
                                unit_cmd: OWNCommand = OWNLightingCommand.status(where)
                            elif who == 2:
                                unit_cmd = OWNAutomationCommand.status(where)
                            else:
                                continue
                            poll_outcome = await self._send_lowest_tier(
                                unit_cmd, timeout=UNIT_POLL_TIMEOUT
                            )
                            if poll_outcome.busy and not self._scan_aborted(started_connected):
                                await asyncio.sleep(_SUPERVISOR_RETRY_DELAY_S)
                                poll_outcome = await self._send_lowest_tier(
                                    unit_cmd, timeout=UNIT_POLL_TIMEOUT
                                )
                            if poll_outcome.busy:
                                if (who, where) not in self._pending_unit_polls:
                                    self._pending_unit_polls.append((who, where))
                                all_timed_out = False
                                continue
                            any_polled = True
                            polled_wheres.add(where)
                            if not poll_outcome.timed_out:
                                all_timed_out = False
                        if (
                            any_polled
                            and all_timed_out
                            and not self._scan_aborted(started_connected)
                        ):
                            self.mark_unreachable(product["addr"])
                    if self._pending_unit_polls:
                        self._pending_unit_polls = [
                            item
                            for item in self._pending_unit_polls
                            if item[1] not in polled_wheres
                        ]

                if include_diagnostic_probes:
                    for raw_probe in DIAGNOSTIC_PROBE_FRAMES:
                        if self._scan_aborted(started_connected):
                            break
                        probe_cmd = OWNCommand.parse(
                            raw_probe, gateway=self.handler.profile
                        )
                        if probe_cmd is None:  # pragma: no cover - static valid frames
                            continue
                        await self._send_lowest_tier(
                            probe_cmd,
                            timeout=DIAGNOSTIC_PROBE_TIMEOUT,
                        )

                if self._pending_unit_polls:
                    await self._drain_unit_polls_inner(
                        started_connected, abort_on_scan_lock=False
                    )
            finally:
                _CURRENT_OP_EPOCH.reset(scan_tok)

        if not self._scan_lock.locked():
            self._drain_post_scan_queues()

    async def async_forget_product(self, zb_addr: str) -> set[str]:
        """Remove cached ZigBee product ``zb_addr``, persist ``.storage``, and return its unit WHEREs."""
        addr_str = str(zb_addr)
        self._op_epoch += 1
        self._forgotten_at_epoch[addr_str] = self._op_epoch
        self._op_epoch += 1
        for task in tuple(self._bg_tasks):
            if not task.done() and task.get_name().endswith(f"_{addr_str}"):
                task.cancel()
        self._cancel_echo_watchdog(addr_str)
        self._enriching_addrs.discard(addr_str)
        self._enrich_epochs.pop(addr_str, None)
        self._pending_join_addrs = [a for a in self._pending_join_addrs if a != addr_str]
        self._pending_enrich_addrs.pop(addr_str, None)
        for rx_key in [
            k
            for k in (*self._last_rx_monotonic, *self._unit_rx_seq)
            if k == addr_str
            or (
                (parsed := parse_zigbee_where(k, address_family="zigbee")) is not None
                and parsed[0] == addr_str
            )
        ]:
            self._last_rx_monotonic.pop(rx_key, None)
            self._unit_rx_seq.pop(rx_key, None)
        product = self._data["products"].pop(addr_str, None)
        removed_wheres: set[str] = (
            {
                unit_rec["where"]
                for unit_rec in product["units"].values()
                if unit_rec["where"]
            }
            if product is not None
            else set()
        )
        self._pending_unit_polls = [
            item
            for item in self._pending_unit_polls
            if item[1] not in removed_wheres
            and (
                (parsed := parse_zigbee_where(item[1], address_family="zigbee")) is None
                or parsed[0] != addr_str
            )
        ]
        await self._store.async_save(self._data)
        return removed_wheres
