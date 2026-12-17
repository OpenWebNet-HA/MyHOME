"""Services for the MyHOME integration."""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import re
import sys
import time
from collections.abc import Callable, Coroutine, Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import OWNd.connection.command_session as _ownd_command_session
import OWNd.message as _ownd_message
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, CONF_MAC, ENTITY_MATCH_ALL
from homeassistant.core import (
    CALLBACK_TYPE,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import service as service_helper
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from . import gateway as gw_module
from .capability_probe import (
    IDENTITY_REQUESTS,
    _is_unknown_gateway_profile,
    async_probe_capabilities,
    sweep_log_id,
)
from .const import (
    ATTR_ACTION,
    ATTR_GATEWAY,
    ATTR_MESSAGE,
    ATTR_WHERE,
    DEFAULT_ANNOUNCE_TIMEOUT,
    DOMAIN,
    SERVICE_ANNOUNCE,
    SERVICE_BUS_RECORDING_STATUS,
    SERVICE_SEND_SCENARIO_PLUS_COMMAND,
    SERVICE_START_BUS_RECORDING,
    SERVICE_STOP_BUS_RECORDING,
    SERVICE_STOP_COVER_CALIBRATION,
    SERVICE_TURN_ON_TIMED,
)
from .const import (
    normalize_gateway_mac as normalize_gateway_mac,
)
from .cover_calibration import async_stop_cover_calibration
from .data import get_runtime_data
from .frame_safety import (
    _MH202_ALL_PROBES_CRASH_RE as _MH202_ALL_PROBES_CRASH_RE,
)
from .frame_safety import (
    _handler_model_key as _handler_model_key,
)
from .frame_safety import (
    _is_mh202_who4_crash_frame as _is_mh202_who4_crash_frame,
)
from .frame_safety import (
    evaluate_frame_safety,
    format_gateway_model,
    parse_sendable_frame,
    resolve_effective_target,
)
from .frame_safety import (
    gateway_crash_frame_reason as gateway_crash_frame_reason,
)
from .frame_safety import (
    is_valid_ascii_own_frame as is_valid_ascii_own_frame,
)
from .gateway_sessions import _all_sending_workers_done, _is_handler_stopping
from .lighting_discovery import observe_who1_scopes, who1_area_target
from .media_player_announce import AnnouncementRequest
from .sound_source import uses_who22_commands, who22_zones_enabled
from .topology import defined_callable
from .trace_recorder import (
    DEFAULT_DURATION_HOURS,
    DEFAULT_MAX_MEGABYTES,
    DEFAULT_REDACT,
    MAX_DURATION_HOURS,
    MAX_MAX_MEGABYTES,
    MIN_DURATION_HOURS,
    MIN_MAX_MEGABYTES,
    ensure_trace_recorder,
    scrub_bus_frame,
)
from .typing_compat import as_any
from .where_grammar import expose_message_where

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

_LOGGER = logging.getLogger(__name__)

SERVICE_SYNC_TIME = "sync_time"
SERVICE_SEND_MESSAGE = "send_message"
# WHO 4 dimension 22 (split control). Sent with a WHERE that carries no actuator
# token (a zone ``*#4*Z*22##``, the general ``*#4*0*22##``, the central unit
# ``*#4*#0*22##``) the frame kills the thermostat daemon of the Linux IP gateways
# (own-firmware-oracle ``thermo-dim22``, OWNd#136 / OWNd#151). The published split
# forms ``*#4*3#Z#N*22##`` and ``*#4*3#Z#N*#22*MOD*SP*VEL*SWING##`` crashed none of
# the thirteen emulated gateways. OWNd >= 2.0.0b12 tells the two apart
# (``is_who4_dimension_22_crash_form``); with an older OWNd no form is known to be
# safe, so every dimension 22 frame stays refused. Used by handle_send_message,
# the bus-monitor WebSocket, frame_safety, and thermo switch trigger validation.
_WHO4_DIMENSION_22 = re.compile(r"^\*#0*4\*[^*]*\*#?0*22(\*[^#]*)?##$", re.ASCII)
# None on OWNd < 2.0.0b12, where no sendable dimension 22 form is known.
_is_dimension_22_crash_form: Callable[[object], bool] | None = getattr(
    _ownd_message, "is_who4_dimension_22_crash_form", None
)
_ownd_destructive_frame_reason: Callable[[str], str | None] | None = getattr(
    _ownd_command_session, "destructive_frame_reason", None
)


def services_has_dimension_22_detector() -> bool:
    """True when the installed OWNd can tell the published split form from the crash forms."""
    return _is_dimension_22_crash_form is not None


def is_refused_dimension_22(frame: str) -> bool:
    """True when ``frame`` is a WHO 4 dimension 22 form that must not reach a gateway."""
    frame = str(frame).strip()
    if _is_dimension_22_crash_form is not None:
        return bool(_is_dimension_22_crash_form(frame))
    return _WHO4_DIMENSION_22.match(frame) is not None


def destructive_frame_reason(frame: str) -> str | None:
    """Return a refusal reason if OWNd classifies ``frame`` as destructive (WHO 18 dim 52, bare WHO 22, etc.)."""
    if _ownd_destructive_frame_reason is None:
        return None
    reason = _ownd_destructive_frame_reason(str(frame).strip())
    return str(reason) if reason is not None else None


SERVICE_SWEEP_BUS = "sweep_bus"

# The WHO 18 slots ``myhome.sweep_bus`` reads: meters ``51``..``59``, load-control actuators
# ``71#0``..``79#0``.
_DEFAULT_ENERGY_SWEEP_ADDRESSES: tuple[str, ...] = (
    *(f"5{n}" for n in range(1, 10)),
    *(f"7{n}#0" for n in range(1, 10)),
)
# WHERE families of a WHO 18 measurement: meter ``5N``, actuator ``7N#M``, extended meter ``91N``.
_ENERGY_METER_5N_RE = re.compile(r"5([1-9][0-9]{0,2})(?:#0)?", re.ASCII)
_ENERGY_ACTUATOR_7N_RE = re.compile(r"7([1-9][0-9]?)(?:#([0-3]))?", re.ASCII)
_ENERGY_EXTENDED_91N_RE = re.compile(r"91([1-9][0-9]{0,2})", re.ASCII)
# What follows ``{mac}-18-`` in the unique id of an energy sensor or a load-control binary sensor.
_ENERGY_UNIQUE_ID_RE = re.compile(
    r"([0-9#]+)-(?:power|total-energy|daily-energy|monthly-energy|load-control)", re.ASCII
)
# What it means that a gateway ended a WHO 18 read without a value depends on how long it took
# (seconds measured on the emulated firmware of an F453AV, F454, F461, F455 and MH201):
# - Below ``_WHO18_EMPTY_SLOT_MIN_WAIT_S``, nothing yet. An MH201 acknowledges every read at once,
#   and a Linux gateway (``bt_supervisione``) counts its 1 s wait in whole seconds of the clock, so
#   that it can end at any moment. The value still comes in on the event session: after 0.73 s at
#   the latest in the live captures (``tests/fixtures/traces``).
# - Above, that the address is empty, unless a device was heard from there. A Linux gateway takes up
#   to 1.8 s over an empty address, and up to 2.8 s for dimension 71.
# - From ``_SLOW_WHO18_UNANSWERED_THRESHOLD_S`` on, or after a command timeout, that the gateway is
#   as slow as an F455 (10 s), which needs minutes for all 18 slots.
_WHO18_EMPTY_SLOT_MIN_WAIT_S = 0.75
# Leave room for a brief reconnect on top of a Linux gateway's 2.8 s wait.
_SLOW_WHO18_UNANSWERED_THRESHOLD_S = 5.0
# The worker can spend 10 s reopening the socket before OWNd's 10 s command timeout starts.
_WHO18_QUERY_WAIT_TIMEOUT = 25.0
# Allow one dropped connection, but avoid repeated connection attempts on a full MH201.
_WHO18_TRANSPORT_FAILURE_LIMIT = 2

# Closed schemas: a misspelt key such as `gw_mac` (#189) raises instead of being
# dropped and the frame going to the default gateway.
SYNC_TIME_SCHEMA = vol.Schema({vol.Optional(ATTR_GATEWAY): cv.string})
# An empty `message` is refused here like a missing one (#805 review follow-up); a
# frame that does not parse is refused by the handler with a ServiceValidationError.
SEND_MESSAGE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_GATEWAY): cv.string,
        vol.Required(ATTR_MESSAGE): vol.All(cv.string, vol.Length(min=1)),
    }
)
SWEEP_BUS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_GATEWAY): cv.string,
        vol.Optional("force", default=False): cv.boolean,
        vol.Optional("probe_capabilities", default=False): cv.boolean,
    }
)
STOP_COVER_CALIBRATION_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_GATEWAY): cv.string,
    }
)
SEND_SCENARIO_PLUS_COMMAND_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_WHERE): vol.Any(cv.string, int, None),
        vol.Optional(ATTR_ACTION): vol.Any(cv.string, None),
        vol.Optional(ATTR_GATEWAY): vol.Any(cv.string, None),
    },
    extra=vol.PREVENT_EXTRA,
)
def _reject_bool_value(value: Any) -> Any:
    """Reject boolean values before numeric Voluptuous coercion."""
    if isinstance(value, bool):
        raise vol.Invalid("boolean value is not allowed for numeric field")
    return value


START_BUS_RECORDING_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_GATEWAY): cv.string,
        vol.Optional("duration_hours", default=DEFAULT_DURATION_HOURS): vol.All(
            _reject_bool_value,
            vol.Coerce(float),
            vol.Range(min=MIN_DURATION_HOURS, max=MAX_DURATION_HOURS),
        ),
        vol.Optional("max_megabytes", default=DEFAULT_MAX_MEGABYTES): vol.All(
            _reject_bool_value,
            vol.Coerce(int),
            vol.Range(min=MIN_MAX_MEGABYTES, max=MAX_MAX_MEGABYTES),
        ),
        vol.Optional("redact", default=DEFAULT_REDACT): cv.boolean,
    },
    extra=vol.PREVENT_EXTRA,
)
STOP_BUS_RECORDING_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_GATEWAY): cv.string,
    },
    extra=vol.PREVENT_EXTRA,
)
BUS_RECORDING_STATUS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_GATEWAY): cv.string,
    },
    extra=vol.PREVENT_EXTRA,
)
TURN_ON_TIMED_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional("duration"): vol.All(
            vol.Coerce(float), vol.Range(min=0.5, max=918000)
        ),
        vol.Optional("hours", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=255)
        ),
        vol.Optional("minutes", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=59)
        ),
        vol.Optional("seconds", default=0): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=59)
        ),
        vol.Optional("brightness"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=255)
        ),
        vol.Optional("brightness_pct"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=100)
        ),
    }
)
ANNOUNCE_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional("message"): cv.string,
        vol.Optional("tts_entity"): cv.entity_domain("tts"),
        vol.Optional("language"): cv.string,
        vol.Optional("tts_options"): dict,
        vol.Optional("media_content_id"): cv.string,
        vol.Optional("media_content_type", default="music"): cv.string,
        vol.Optional("pre_announce_url"): cv.string,
        vol.Optional("volume"): vol.All(
            _reject_bool_value,
            vol.Coerce(float),
            vol.Range(min=0.0, max=1.0),
        ),
        vol.Optional("restore", default=True): cv.boolean,
        vol.Optional("lead_in_ms"): vol.All(
            _reject_bool_value,
            vol.Coerce(int),
            vol.Range(min=0, max=2000),
        ),
        vol.Optional("timeout", default=DEFAULT_ANNOUNCE_TIMEOUT): vol.All(
            _reject_bool_value,
            vol.Coerce(float),
            vol.Range(min=5.0, max=300.0),
        ),
    },
    extra=vol.PREVENT_EXTRA,
)


@callback
def async_register_turn_on_timed_service(hass: HomeAssistant) -> None:
    """Register the cross-platform myhome.turn_on_timed service across light and switch."""
    if hass.services.has_service(DOMAIN, SERVICE_TURN_ON_TIMED):
        return

    def _turn_on_timed_entities() -> dict[str, Entity]:
        entities: dict[str, Entity] = {}
        for platform in entity_platform.async_get_platforms(hass, DOMAIN):
            if platform.domain in ("light", "switch"):
                entities.update(platform.entities)
        return entities

    async def handle_turn_on_timed(call: ServiceCall) -> None:
        """Dispatch myhome.turn_on_timed across MyHOME light and switch entities."""
        await service_helper.entity_service_call(
            hass,
            _turn_on_timed_entities,
            "async_turn_on_timed",
            call,
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_TURN_ON_TIMED,
        handle_turn_on_timed,
        schema=as_any(TURN_ON_TIMED_SCHEMA),
    )


def _redact_gateway_log_id(gateway: object) -> object:
    """Redact full 8-octet IEEE EUI-64 identifiers in log output."""
    norm = normalize_gateway_mac(gateway)
    if norm is not None and norm.count(":") == 7:
        return f"{norm[:8]}:xx:xx:xx:xx:xx"
    return gateway


def _loaded_gateways(hass: HomeAssistant) -> dict[str, MyHOMEGatewayHandler]:
    """Return {mac: gateway handler} for every config entry that is set up."""
    gateways: dict[str, MyHOMEGatewayHandler] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = get_runtime_data(entry)
        if runtime is not None:
            gateways[str(entry.data.get(CONF_MAC) or runtime.mac)] = runtime.gateway
    return gateways


def _get_gateway_handler(hass: HomeAssistant, gateway_identifier: str | None) -> MyHOMEGatewayHandler | None:
    """Retrieve the MyHOMEGatewayHandler for a given gateway MAC or default."""
    gateways = _loaded_gateways(hass)
    if not gateways:
        return None

    if gateway_identifier is None:
        for handler in gateways.values():
            if getattr(handler, "is_primary", True):
                return handler
        return next(iter(gateways.values()))

    if gateway_identifier in gateways:
        return gateways[gateway_identifier]

    mac = normalize_gateway_mac(gateway_identifier)
    if mac is not None:
        for known_mac, handler in gateways.items():
            if (normalize_gateway_mac(known_mac) or known_mac).lower() == mac.lower():
                return handler

    return None


def _no_gateway_error() -> ServiceValidationError:
    """The error of an action called while no MyHOME gateway is set up."""
    return ServiceValidationError(
        "No MyHOME gateway is set up",
        translation_domain=DOMAIN,
        translation_key="no_gateway_loaded",
    )


def _require_gateway_handler(hass: HomeAssistant, gateway: str | None) -> MyHOMEGatewayHandler:
    """Return the handler for ``gateway`` (or the default one), or raise so the caller is told.

    An action that finds no gateway sent nothing: it must not return success with only a
    log line (Home Assistant's action-exceptions rule; the pattern of
    ``myhome.send_scenario_plus_command``).
    """
    handler = _get_gateway_handler(hass, gateway)
    if handler is not None:
        return handler
    if gateway is None:
        raise _no_gateway_error()
    raise ServiceValidationError(
        f"Gateway '{gateway}' not found",
        translation_domain=DOMAIN,
        translation_key="gateway_not_found",
        translation_placeholders={"gateway": str(gateway)},
    )


def _normalize_energy_sweep_address(raw: object) -> str | None:
    """The WHERE a WHO 18 read of ``raw`` takes, or ``None`` when ``raw`` is no meter or actuator.

    The ranges are the ones the gateway firmware accepts (own-firmware-oracle
    ``who18_energy_management_backtrace.md``): ``5N`` with ``N`` 1..255, ``7N#M`` with ``N`` 1..63
    and ``M`` 0..3, ``91N`` with ``N`` 1..256. Entities keep an actuator as ``71``; the wire form
    is ``71#0``.
    """
    if not isinstance(raw, str):
        return None
    where = raw.strip()
    if (meter := _ENERGY_METER_5N_RE.fullmatch(where)) is not None:
        return f"5{meter[1]}" if int(meter[1]) <= 255 else None
    if (actuator := _ENERGY_ACTUATOR_7N_RE.fullmatch(where)) is not None:
        return f"7{actuator[1]}#{actuator[2] or 0}" if int(actuator[1]) <= 63 else None
    if (extended := _ENERGY_EXTENDED_91N_RE.fullmatch(where)) is not None:
        return f"91{extended[1]}" if int(extended[1]) <= 256 else None
    return None


def _energy_sweep_queries(addresses: Iterable[str], *, actuator_status: bool) -> list[str]:
    """The WHO 18 reads of a sweep over ``addresses``.

    DIM 51 = total active energy; DIM 113 = instantaneous active power (WHO 18 PDF &
    bt_supervisione / F455 / MH201 backtrace; ``*#18*W*1200##`` is a read-NACKed write-only
    subscription form, #1200). DIM 71 = F522/F523 load-control actuator status, on ``7N#M`` only.
    """
    wheres = tuple(addresses)
    queries = [
        query for where in wheres for query in (f"*#18*{where}*51##", f"*#18*{where}*113##")
    ]
    if actuator_status:
        queries.extend(f"*#18*{where}*71##" for where in wheres if where.startswith("7"))
    return queries


def _known_energy_sweep_addresses_found(
    hass: HomeAssistant, handler: MyHOMEGatewayHandler
) -> list[str]:
    """The WHO 18 meters and load-control actuators Home Assistant knows on the bus of ``handler``.

    Taken from its loaded entities and its enabled registry entries, and from those of its
    primary when it is a follower: what was found before WHO 18 was delegated keeps the
    primary's MAC.
    """
    macs = {
        mac
        for mac in (getattr(handler, "mac", None), getattr(handler, "primary_gateway_mac", None))
        if isinstance(mac, str) and mac
    }
    domains = ("sensor", "binary_sensor")
    wheres: list[object] = []
    for platform in entity_platform.async_get_platforms(hass, DOMAIN):
        if platform.domain not in domains:
            continue
        for entity in platform.entities.values():
            gateway = getattr(entity, "_gateway_handler", None)
            if str(getattr(entity, "_who", "")) == "18" and (
                gateway is handler or getattr(gateway, "mac", None) in macs
            ):
                wheres.append(getattr(entity, "_where", None))
    for entry in er.async_get(hass).entities.values():
        if entry.platform != DOMAIN or entry.domain not in domains or entry.disabled_by is not None:
            continue
        for mac in macs:
            # Anchored on the whole ``{mac}-18-``: a MAC that contains ``-18-`` or a WHO 1 / 2
            # device at WHERE 18 (``{mac}-1-18``) is not WHO 18.
            prefix = f"{mac}-18-"
            if entry.unique_id.startswith(prefix) and (
                match := _ENERGY_UNIQUE_ID_RE.fullmatch(entry.unique_id[len(prefix) :])
            ):
                wheres.append(match[1])
    known = {where for raw in wheres if (where := _normalize_energy_sweep_address(raw)) is not None}
    return sorted(known)


def _known_energy_sweep_addresses(
    hass: HomeAssistant, handler: MyHOMEGatewayHandler
) -> list[str]:
    """The known WHO 18 addresses, or ``["51"]``, the factory address of a first meter, without any."""
    return _known_energy_sweep_addresses_found(hass, handler) or ["51"]


class _PointQueryOutcome(NamedTuple):
    """What became of one WHO 18 read of a sweep."""

    responded: bool
    unanswered: bool
    timed_out: bool
    not_written: bool
    busy: bool
    elapsed_s: float

    @property
    def transport_failed(self) -> bool:
        """Whether delivery failed or ended without a result. A command timeout is an unanswered read."""
        return self.not_written or not (self.responded or self.unanswered or self.busy)

    @property
    def waited_in_vain(self) -> bool:
        """Whether the gateway gave a device enough time to answer, and none did."""
        return self.unanswered and self.elapsed_s >= _WHO18_EMPTY_SLOT_MIN_WAIT_S

    @property
    def gateway_is_slow(self) -> bool:
        """Whether an empty address holds this gateway so long that a scan is not worth it."""
        return self.unanswered and (
            self.timed_out or self.elapsed_s >= _SLOW_WHO18_UNANSWERED_THRESHOLD_S
        )


def _written_successfully(written: asyncio.Future[Any]) -> bool:
    """Whether the command worker resolved the delivery future normally."""
    return written.done() and not written.cancelled() and written.exception() is None


def _point_query_outcome(
    written: asyncio.Future[Any], *, expired: bool, elapsed_s: float
) -> _PointQueryOutcome:
    """Read what the command worker noted on the delivery future of a WHO 18 read.

    ``expired``: the sweep stopped waiting before the worker was done with the read.
    """

    def noted(mark: str) -> bool:
        return getattr(written, mark, False) is True

    collected = getattr(written, "_collected_responses", None)
    responded = isinstance(collected, list) and len(collected) > 0
    # The worker stamps _written_under after connecting, just before send(). Only a command
    # timeout confirms that the gateway itself took too long to answer.
    timed_out = noted("_command_timeout")
    not_written = noted("_not_written") or (expired and not timed_out)
    busy = noted("_gateway_busy")
    return _PointQueryOutcome(
        responded=responded,
        # An exposed address can NACK on an open session. The worker resolves
        # the future without either a reply list or an explicit NACK mark.
        unanswered=not (responded or not_written or busy or noted("_gateway_desync"))
        and (timed_out or noted("_empty_reply") or noted("_gateway_nack") or _written_successfully(written)),
        timed_out=timed_out,
        not_written=not_written,
        busy=busy,
        elapsed_s=elapsed_s,
    )


async def _send_point_query(
    handler: MyHOMEGatewayHandler, query: str
) -> _PointQueryOutcome | None:
    """Send one WHO 18 read of a sweep and wait until the gateway is done with it.

    Only one read of the sweep is in the send queue at a time, so that user commands and the
    polls of the entities get their turn in between. ``None``: a gateway double that tells
    nothing about the delivery.
    """
    outcome: _PointQueryOutcome | None = None
    msg = _ownd_message.OWNMessage.parse(query, gateway=getattr(handler, "profile", None))
    started = time.monotonic()
    written: object = (
        await handler.send_status_request(cast(_ownd_message.OWNCommand, msg))
        if msg is not None
        else None
    )
    if isinstance(written, asyncio.Future):
        expired = False
        try:
            async with asyncio.timeout(gw_module.PACED_WRITE_TIMEOUT) as limit:
                while (
                    not written.done()
                    and getattr(written, "_queued_in_pool", False) is True
                    and getattr(written, "_written_under", None) is None
                ):
                    # Still behind other frames, which is no time the gateway takes to answer.
                    started = time.monotonic()
                    await asyncio.wait({written}, timeout=0.05)
                limit.reschedule(asyncio.get_running_loop().time() + _WHO18_QUERY_WAIT_TIMEOUT)
                # The worker cancels ``written`` on a NACK or a timeout: a result here, no error.
                await asyncio.gather(written, return_exceptions=True)
        except TimeoutError:
            expired = True
        finally:
            # Nobody waits for it any more, also when the sweep is cancelled: not sent if still queued.
            written.cancel()
        if _written_successfully(written):
            # The worker returns the time just before send(), without the queue polling delay.
            written_at = written.result()
            if (
                isinstance(written_at, (int, float))
                and not isinstance(written_at, bool)
                and written_at >= started
            ):
                started = written_at
        outcome = _point_query_outcome(
            written, expired=expired, elapsed_s=time.monotonic() - started
        )
    await asyncio.sleep(0.05)
    return outcome


def _is_sweep_handler_stopping(handler: MyHOMEGatewayHandler) -> bool:
    """Whether nothing sent through ``handler`` is written any more.

    It is being unloaded, or its command workers stopped and no warm standby stands in.
    """
    entry = getattr(handler, "config_entry", None)
    state = getattr(entry, "state", None)
    if state is ConfigEntryState.UNLOAD_IN_PROGRESS or (
        state is ConfigEntryState.NOT_LOADED
        and getattr(getattr(entry, "runtime_data", None), "gateway", None) is not handler
    ):
        return True
    auth_refused = getattr(handler, "_auth_refused", False) is True
    if auth_refused or _all_sending_workers_done(handler):
        # A connected primary still routes to its own command pool.
        if not auth_refused and getattr(handler, "is_connected", False) is True:
            return True
        # A connected standby can route requests even during the startup grace period,
        # before failover_active is set.
        get_standby = defined_callable(handler, "_get_standby_gateway")
        standby = get_standby() if get_standby else None
        return not (
            standby is not None
            and standby is not handler
            and getattr(standby, "is_connected", False) is True
            and not _is_sweep_handler_stopping(standby)
        )
    return (
        getattr(handler, "_terminate_listener", False) is True
        or getattr(getattr(handler, "_command_pool", None), "_terminate_sender", False) is True
        or getattr(getattr(handler, "send_buffer", None), "_is_shutdown", False) is True
    )


def _standby_general_queries(
    handler: MyHOMEGatewayHandler, queries: Iterable[str]
) -> Iterator[str]:
    """Recheck the route between paced requests. A standby may cover only some WHOs."""
    for query in queries:
        if _is_sweep_handler_stopping(handler):
            return
        target, _ = resolve_effective_target(handler, _ownd_message.OWNCommand.parse(query))
        if not _is_handler_stopping(target):
            yield query


def _who18_sweep_target(handler: MyHOMEGatewayHandler) -> MyHOMEGatewayHandler | None:
    """Return the live sender, if any. An unsupported WHO falls back to the primary queue."""
    if _is_sweep_handler_stopping(handler):
        return None
    resolve = defined_callable(handler, "_who18_target")
    target: MyHOMEGatewayHandler = resolve() if resolve else handler
    return None if _is_handler_stopping(target) else target


def _transport_failure_streak(
    handler: MyHOMEGatewayHandler, failures: int, outcome: _PointQueryOutcome | None
) -> int | None:
    """Count consecutive transport failures, returning None to end this gateway's sweep."""
    # A command timeout identifies a slow gateway in the scan. The known and forced
    # reads still run because the gateway accepted the frame for transmission.
    if outcome is None or not outcome.transport_failed:
        return 0
    failures += 1
    if failures >= _WHO18_TRANSPORT_FAILURE_LIMIT:
        _LOGGER.info(
            "%s WHO 18 sweep stopped because the gateway could not be reached",
            sweep_log_id(handler),
        )
        return None
    return failures


async def _send_point_queries(handler: MyHOMEGatewayHandler, queries: Iterable[str]) -> int | None:
    """Return the failure streak to carry into the scan, or None to skip it."""
    failures = 0
    for query in queries:
        if _who18_sweep_target(handler) is None:
            return None
        outcome = await _send_point_query(handler, query)
        streak = _transport_failure_streak(handler, failures, outcome)
        if streak is None:
            return None
        failures = streak
    return failures


@contextlib.contextmanager
def _energy_addresses_heard(
    hass: HomeAssistant, handler: MyHOMEGatewayHandler
) -> Iterator[set[str | None]]:
    """Collect the WHO 18 addresses a device reports from, on either session of ``handler``.

    The end of a read on the command session does not tell whether a device answered it. An MH201
    never returns the value there, and the Linux gateways lose it when their wait ends early, an
    F453AV more often than not. It always comes in on the event session.
    """
    heard: set[str | None] = set()

    @callback
    def _note_sender(message: object) -> None:
        if isinstance(message, _ownd_message.OWNEnergyEvent):
            heard.add(_normalize_energy_sweep_address(expose_message_where(message)))

    stop_listening = async_dispatcher_connect(
        hass, f"myhome_message_{getattr(handler, 'mac', None)}", _note_sender
    )
    try:
        yield heard
    finally:
        stop_listening()


async def _scan_unconfirmed_energy_slots(
    handler: MyHOMEGatewayHandler,
    slots: Sequence[str],
    heard: set[str | None],
    *,
    actuator_status: bool,
    failures: int,
) -> None:
    """Look for WHO 18 devices on ``slots``, the addresses Home Assistant knows nothing about.

    The last read of a slot is left out when its other reads show that no device is there. All the
    slots that remain are left out once the gateway turns out to be as slow as an F455.
    """
    for where in slots:
        # Ask for power first to find meters that never report a total (#863).
        # An F523 may answer only its status (71), so try that before pruning the total.
        dimensions: tuple[int, ...] = (
            (113, 71, 51) if where.startswith("7") and actuator_status else (113, 51)
        )
        empty = True
        for dimension in dimensions:
            if dimension == dimensions[-1] and empty and where not in heard:
                break
            if _who18_sweep_target(handler) is None:
                return
            query = f"*#18*{where}*{dimension}##"
            outcome = await _send_point_query(handler, query)
            if outcome is None:
                # Nothing to go by: ask for everything, in the order of a full scan.
                full_scan = _energy_sweep_queries(slots, actuator_status=actuator_status)
                await _send_point_queries(handler, (read for read in full_scan if read != query))
                return
            streak = _transport_failure_streak(handler, failures, outcome)
            if streak is None:
                return
            failures = streak
            if outcome.gateway_is_slow:
                _LOGGER.info(
                    "%s WHO 18 sweep stopped scanning unconfirmed slots after slow unanswered "
                    "read on %s (%.1fs); call myhome.sweep_bus with force: true to scan all 18 "
                    "slots",
                    sweep_log_id(handler),
                    where,
                    outcome.elapsed_s,
                )
                return
            empty = empty and outcome.waited_in_vain


@contextlib.contextmanager
def _watch_sweep_unload(handler: MyHOMEGatewayHandler, cancel: CALLBACK_TYPE) -> Iterator[None]:
    """Cancel the sweep only while it depends on this gateway."""
    entry = getattr(handler, "config_entry", None)
    running = True

    def _on_unload() -> None:
        if running:
            cancel()

    on_unload = getattr(entry, "async_on_unload", None)
    if callable(on_unload):
        on_unload(_on_unload)
    try:
        yield
    finally:
        running = False
        unload_list = getattr(entry, "_on_unload", None)
        if isinstance(unload_list, list):
            with contextlib.suppress(ValueError):
                unload_list.remove(_on_unload)


@contextlib.contextmanager
def _sweep_in_flight(handler: MyHOMEGatewayHandler) -> Iterator[CALLBACK_TYPE]:
    """Mark ``handler`` as being swept, and end the sweep when its config entry is unloaded.

    The unload cancels the running task, and that cancellation stays in here: the action was
    called from a script or a dashboard, which would otherwise be cancelled along with it.
    """
    task = asyncio.current_task()
    unloaded = absorbed = False

    def _cancel_sweep_on_unload() -> None:
        nonlocal unloaded
        if not unloaded and task is not None:
            unloaded = True
            task.cancel()

    handler._sweep_bus_in_flight = True
    try:
        with _watch_sweep_unload(handler, _cancel_sweep_on_unload):
            yield _cancel_sweep_on_unload
    except asyncio.QueueShutDown:
        # close_listener shuts the queue before the entry runs its unload callbacks.
        _LOGGER.info("%s bus sweep stopped because the send queue closed", sweep_log_id(handler))
    except asyncio.CancelledError:
        if not unloaded or task is None:
            raise
        absorbed = True
        if task.uncancel() > 0:
            raise
        _LOGGER.info("%s bus sweep stopped because the gateway was unloaded", sweep_log_id(handler))
    finally:
        if unloaded and not absorbed and task is not None:
            # Another exception may have replaced CancelledError during cleanup.
            task.uncancel()
        handler._sweep_bus_in_flight = False


def _handler_refuses_frame(handler: MyHOMEGatewayHandler, frame: str) -> bool:
    """Return whether the gateway firmware drops a general request (``*#4*0##`` on an F461)."""
    target = getattr(handler, "_refused_by_gateway", None)
    if not callable(target):
        return False
    try:
        return target(frame) is True
    except Exception:  # pragma: no cover - defensive against broken handler mocks
        return False


def _handler_supports_who(handler: MyHOMEGatewayHandler, who: int) -> bool:
    """Return whether the gateway handler profile supports TX queries for a WHO subsystem."""
    target = defined_callable(
        handler,
        "profile_supports_who_tx",
        "_profile_supports_who_tx",
        "profile_supports_who",
        "_profile_supports_who",
    )
    if target is not None:
        try:
            return bool(target(who))
        except Exception:  # pragma: no cover - defensive against broken handler mocks
            return True
    return True


def _is_zigbee_sync_unsupported(gw_handler: Any) -> bool:
    """Return True for OpenZigBee / 3578 gateways that lack WHO 13 clock dimensions."""
    if _handler_model_key(gw_handler) == "3578":
        return True
    if getattr(gw_handler, "is_zigbee_address_family", False) is True:
        return True
    profile = getattr(gw_handler, "profile", None) or getattr(
        getattr(gw_handler, "gateway", None), "profile", None
    )
    return getattr(profile, "address_family", None) == "zigbee"


def _build_time_sync_commands(
    time_zone: dt.tzinfo,
    *,
    tz_name: str | None = None,
) -> tuple[Any, Any, Any]:
    """Build the WHO 13 datetime, time, and date frames for ``time_zone``.

    The WHO 13 offset field (``0HH`` / ``1HH``) only carries whole hours, so
    OWNd >= 2.0.0b11 raises ``ValueError`` for zones such as Asia/Kolkata
    (+05:30) instead of sending a truncated offset.
    """
    from OWNd.message import OWNGatewayCommand

    now = dt_util.now(time_zone)
    try:
        return (
            OWNGatewayCommand.set_datetime(now, time_zone),
            OWNGatewayCommand.set_time(now, time_zone),
            OWNGatewayCommand.set_date(now),
        )
    except ValueError as err:
        tz_key = getattr(time_zone, "key", None)
        tz_label = tz_name or (
            tz_key if isinstance(tz_key, str) and tz_key else str(time_zone)
        )
        raise ServiceValidationError(
            f'Cannot synchronise the gateway clock for time zone "{tz_label}": {err}. '
            "OpenWebNet only carries whole-hour UTC offsets.",
            translation_domain=DOMAIN,
            translation_key="sync_time_unsupported_offset",
            translation_placeholders={"timezone": tz_label, "error": str(err)},
        ) from err


class _AdminServiceRegistrar:
    """Adapter registering admin-only domain actions via async_register_admin_service."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    def async_register(
        self,
        domain: str,
        service: str,
        service_func: Callable[[ServiceCall], Coroutine[Any, Any, ServiceResponse]],
        *,
        schema: Any,
        supports_response: SupportsResponse = SupportsResponse.NONE,
    ) -> None:
        async_register_admin_service(
            self._hass,
            domain,
            service,
            service_func,
            schema=schema,
            supports_response=supports_response,
        )


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register MyHOME domain services."""
    if hass.services.has_service(DOMAIN, SERVICE_SYNC_TIME):
        return

    async def handle_sync_time(call: ServiceCall) -> None:
        """Handle time synchronization service call."""
        gateway = call.data.get(ATTR_GATEWAY, None)
        tz = dt_util.get_default_time_zone()
        tz_name = str(hass.config.time_zone or tz)

        async def _send_time_sync(
            gw_handler: Any, cmd_dt: Any, cmd_t: Any, cmd_d: Any
        ) -> None:
            model_key = _handler_model_key(gw_handler)
            # L4686SDK (012001) has no internal RTC, NACKs combined DIM #22
            # (*#13**#22*...##), and ACKs separate empty-WHERE DIM #0 (time) and
            # DIM #1 (date) bus writes: oracle results/L4686SDK/012001/oracle/full/who13-clock.tsv:16-32.
            if model_key == "L4686SDK":
                await gw_handler.send(cmd_t)
                await gw_handler.send(cmd_d)
                return
            await gw_handler.send(cmd_dt)
            # MyHomeServer1 and 3488 are silent on WHO 13 DIM #0 (*#13**#0*...##) when NTP is
            # enabled while ACKing DIM #22 (*#13**#22*...##, which already writes date + time):
            # oracle results/{MyHomeServer1/028206,3488/030205}/oracle/full/who13-clock.tsv:16-32.
            # Bare-metal MH201 (030644) and F455 (010102) update their STM32 RTC and broadcast
            # both SCS date and time on DIM #22 alone (extra #0 only re-broadcasts SCS time).
            if model_key not in (
                "MYHOMESERVER1",
                "3488",
                "MH201",
                "F455",
            ):
                await gw_handler.send(cmd_t)

        if gateway is None:
            gateways = _loaded_gateways(hass)
            primaries = [
                gw_handler
                for gw_handler in gateways.values()
                if getattr(gw_handler, "is_follower", False) is not True
            ]
            if not primaries:
                raise _no_gateway_error()
            syncable = [
                gw_handler
                for gw_handler in primaries
                if not _is_zigbee_sync_unsupported(gw_handler)
            ]
            if not syncable:
                _LOGGER.debug(
                    "Skipping sync_time: OpenZigBee gateways do not support WHO 13 clock writes"
                )
                return
            cmd_datetime, cmd_time, cmd_date = _build_time_sync_commands(tz, tz_name=tz_name)
            # Once per bus: a secondary/standby shares its primary's bus
            for gw_handler in syncable:
                await _send_time_sync(gw_handler, cmd_datetime, cmd_time, cmd_date)
            return

        handler = _require_gateway_handler(hass, gateway)
        if _is_zigbee_sync_unsupported(handler):
            _LOGGER.debug(
                "Skipping sync_time on OpenZigBee gateway %s (WHO 13 clock writes unsupported)",
                _redact_gateway_log_id(gateway),
            )
            return
        cmd_datetime, cmd_time, cmd_date = _build_time_sync_commands(tz, tz_name=tz_name)
        await _send_time_sync(handler, cmd_datetime, cmd_time, cmd_date)

    async def handle_send_message(call: ServiceCall) -> None:
        """Handle sending an arbitrary OpenWebNet message."""
        gateway = call.data.get(ATTR_GATEWAY, None)
        message: str = call.data[ATTR_MESSAGE]  # required by SEND_MESSAGE_SCHEMA

        _LOGGER.debug(
            "Handling message `%s` to be sent to `%s`",
            scrub_bus_frame(message),
            _redact_gateway_log_id(gateway),
        )
        handler = _require_gateway_handler(hass, gateway)

        def _invalid_frame() -> ServiceValidationError:
            _LOGGER.error("Could not parse message `%s`, not sending it.", message)
            return ServiceValidationError(
                f"`{message}` is not a valid OpenWebNet frame; nothing was sent",
                translation_domain=DOMAIN,
                translation_key="send_message_invalid_frame",
                translation_placeholders={"message": message},
            )

        verdict = evaluate_frame_safety(handler, message)
        if verdict.blocked and verdict.severity == "crash":
            if verdict.rule_id == "who4_dim22_no_actuator":
                _LOGGER.error(
                    "%s Refusing to send `%s`: every WHO 4 dimension 22 spelling other than the "
                    "published split forms *#4*3#Z#N*22## and *#4*3#Z#N*#22*MOD*SP*VEL*SWING## "
                    "kills the thermostat daemon of F461 / F454 / MH200N-class gateways (a live "
                    "F461 2.0.11 rebooted about three minutes later, "
                    "tests/fixtures/traces/f461_live_2026-10-15)%s.",
                    handler.log_id,
                    message,
                    ""
                    if services_has_dimension_22_detector()
                    else "; the installed OWNd (< 2.0.0b12) cannot tell the split forms apart, "
                    "so every dimension 22 frame is refused",
                )
                raise ServiceValidationError(
                    f'Refusing to send "{message}": WHO 4 dimension 22 frames are blocked as a '
                    "precaution unless they are one of the published split forms this installation "
                    "can recognise; nothing was sent",
                    translation_domain=DOMAIN,
                    translation_key="send_message_refused_frame",
                    translation_placeholders={"message": message},
                )
            _LOGGER.error(
                "%s Refusing to send crash frame `%s` on %s (%s, %s): %s",
                handler.log_id,
                message,
                format_gateway_model(verdict.target_model) or "gateway",
                verdict.rule_id,
                verdict.oracle_ref or "oracle",
                verdict.reason,
            )
            raise ServiceValidationError(
                f'Refusing to send "{message}": {verdict.reason}; nothing was sent',
                translation_domain=DOMAIN,
                translation_key="send_message_refused_frame",
                translation_placeholders={"message": message},
            )

        # A frame is made of 0-9, * and # only, starts with * and ends with ##
        # (OpenWebNet introduction, "Syntax of an OPEN message"); checked as typed, nothing
        # stripped.
        if verdict.blocked or not is_valid_ascii_own_frame(message):
            raise _invalid_frame()
        own_message = parse_sendable_frame(
            message, gateway=getattr(handler, "profile", None)
        )
        if own_message is None:  # pragma: no cover - validated by evaluate_frame_safety
            raise _invalid_frame()
        if verdict.severity == "warning" and verdict.reason:
            _LOGGER.warning(
                "%s Caution sending `%s` on %s (%s): %s",
                handler.log_id,
                message,
                format_gateway_model(verdict.target_model) or "gateway",
                verdict.rule_id,
                verdict.reason,
            )
        _LOGGER.debug(
            "%s Sending valid OpenWebNet Message: `%s`",
            handler.log_id,
            scrub_bus_frame(str(own_message)),
        )
        if own_message.is_status_request or own_message.is_dimension_request:
            # A status or dimension request goes out as one: a NACK then means
            # "no such device" (DEBUG, not retried) instead of a failed command
            # logged as ERROR and sent twice (#777: *#1*52*5## on an F454).
            await handler.send_status_request(own_message)
        else:
            await handler.send(own_message)

    async def handle_sweep_bus(call: ServiceCall) -> None:
        """Trigger an active status query sweep across bus subsystems to populate the bus monitor."""
        gateway = call.data.get(ATTR_GATEWAY, None)
        gateways = _loaded_gateways(hass)
        target_gateways: dict[str, MyHOMEGatewayHandler] = {}
        if gateway is not None:
            mac = normalize_gateway_mac(gateway)
            handler = _get_gateway_handler(hass, mac) if mac else None
            if handler is not None and mac is not None:
                target_gateways[mac] = handler
            else:
                _LOGGER.error(
                    "Gateway `%s` not found for sweep_bus",
                    _redact_gateway_log_id(gateway),
                )
                return
        else:
            target_gateways = {mac: hw for mac, hw in gateways.items() if not hw.is_follower}

        if not target_gateways:
            _LOGGER.warning("No active MyHOME gateways found to sweep.")
            return

        force = bool(call.data.get("force", False))

        async def _sweep_gateway(_gw_mac: str, handler: MyHOMEGatewayHandler) -> None:
            if getattr(handler, "_sweep_bus_in_flight", False) is True:
                _LOGGER.info(
                    "%s Bus sweep already running on this gateway; not starting a second one",
                    sweep_log_id(handler),
                )
                return
            if _is_sweep_handler_stopping(handler):
                _LOGGER.debug(
                    "%s No bus sweep: the gateway is unloading or has no active sender",
                    sweep_log_id(handler),
                )
                return
            _LOGGER.info(
                "Executing diagnostic bus sweep on gateway %s (force=%s)",
                sweep_log_id(handler),
                force,
            )
            zigbee_inv = getattr(handler, "zigbee_inventory", None)
            if (
                getattr(handler, "is_zigbee_address_family", False) is True
                and zigbee_inv is not None
            ):
                async def _run_zigbee_sweep(
                    gw_handler: MyHOMEGatewayHandler, inv: Any
                ) -> None:
                    begin_sweep = getattr(gw_handler, "_begin_sweep", None)
                    end_sweep = getattr(gw_handler, "_end_sweep", None)
                    epoch = begin_sweep() if callable(begin_sweep) else None
                    try:
                        await inv.async_run_scan(include_diagnostic_probes=True)
                    finally:
                        if callable(end_sweep):
                            end_sweep(epoch)

                sweep_task = hass.async_create_task(
                    _run_zigbee_sweep(handler, zigbee_inv),
                    name=f"myhome_{_redact_gateway_log_id(_gw_mac)}_sweep_bus",
                    eager_start=True,
                )
                if not sweep_task.done():
                    bg_tasks = getattr(zigbee_inv, "_bg_tasks", None)
                    if isinstance(bg_tasks, set):
                        bg_tasks.add(sweep_task)
                        sweep_task.add_done_callback(bg_tasks.discard)
                    cfg_entry = getattr(handler, "config_entry", None)
                    on_unload = getattr(cfg_entry, "async_on_unload", None)
                    if callable(on_unload):
                        task_ref: list[asyncio.Task[None] | None] = [sweep_task]

                        def _cancel_sweep_on_unload() -> None:
                            active = task_ref[0]
                            if active is not None and not active.done():
                                active.cancel()

                        def _cleanup_sweep_unload(_done: asyncio.Task[None]) -> None:
                            task_ref[0] = None
                            unload_list = getattr(cfg_entry, "_on_unload", None)
                            if isinstance(unload_list, list):
                                with contextlib.suppress(ValueError):
                                    unload_list.remove(_cancel_sweep_on_unload)

                        on_unload(_cancel_sweep_on_unload)
                        sweep_task.add_done_callback(_cleanup_sweep_unload)
                return
            # Decide before the identity reads can change an unidentified model.
            unknown_profile = _is_unknown_gateway_profile(handler)
            probe = unknown_profile or call.data.get("probe_capabilities") is True
            gateway_queries = list(IDENTITY_REQUESTS)
            # L4686SDK (3559 / 088230, 012001) ignores the '#' write flag on *#13**0## and
            # broadcasts 00:00:00 onto the SCS bus (own-firmware-oracle who13-clock-readback.tsv).
            # Omit *#13**0## for L4686SDK and unidentified gateways even when force=True.
            if not unknown_profile and _handler_model_key(handler) not in ("", "L4686SDK"):
                gateway_queries.insert(2, "*#13**0##")  # Gateway real-time clock
            general_queries: tuple[tuple[int, str], ...] = (
                (1, "*#1*0##"),
                (2, "*#2*0##"),
                (4, "*#4*0##"),
                (5, "*#5*0##"),
                (16, "*#16*0*5##"),
            )
            if who22_zones_enabled(handler) or (force and uses_who22_commands(handler)):
                general_queries = (
                    *general_queries,
                    (22, "*#22*5#3#0#0*12##"),
                    (22, "*#22*5#3#0#0*1##"),
                )

            def _general_sent(who: int, query: str) -> bool:
                # Same gates as the startup sweep (_discovery_frames): the profile's WHOs, and not a
                # request the firmware drops (*#4*0##, *#16*0*5## on most models), which would only
                # cost a NACK and a BUS_QUIET_PERIOD wait in send_paced. force sends everything.
                if force:
                    return True
                return _handler_supports_who(handler, who) and not _handler_refuses_frame(handler, query)

            def _who18_queries(
                target: MyHOMEGatewayHandler, *, actuator_status: bool
            ) -> tuple[list[str], list[str]]:
                # The reads that are sent in any case, and the addresses to scan after them.
                # Called only where WHO 18 is swept, so the limit is logged only when it applies.
                unconfirmed: list[str] = []
                if force:
                    addresses = list(_DEFAULT_ENERGY_SWEEP_ADDRESSES)
                    addresses.extend(
                        where for where in _known_energy_sweep_addresses_found(hass, handler)
                        if where not in _DEFAULT_ENERGY_SWEEP_ADDRESSES
                    )
                elif getattr(handler, "slow_energy_scan", False) is True:
                    addresses = _known_energy_sweep_addresses(hass, handler)
                    _LOGGER.info(
                        "%s WHO 18 sweep limited to the known or default address(es) %s: %s "
                        "takes 10 s to give up on each WHO 18 read that nothing answers (call "
                        "myhome.sweep_bus with force: true to scan all 18 slots)",
                        sweep_log_id(handler),
                        ", ".join(addresses),
                        _handler_model_key(target) or "this gateway",
                    )
                else:
                    addresses = _known_energy_sweep_addresses_found(hass, handler)
                    unconfirmed = [
                        where for where in _DEFAULT_ENERGY_SWEEP_ADDRESSES if where not in addresses
                    ]
                return (
                    _energy_sweep_queries(addresses, actuator_status=actuator_status),
                    unconfirmed,
                )

            if getattr(handler, "is_follower", False) is True:
                delegated: set[int] = getattr(handler, "delegated_whos", set())
                general = [
                    q for who, q in general_queries
                    if who in delegated and _general_sent(who, q)
                ]
                sweep_energy = 18 in delegated
            else:
                delegated_away: object = getattr(handler, "delegated_away_whos", set())
                if not isinstance(delegated_away, (set, frozenset, list, tuple)):
                    delegated_away = set()
                general = [
                    q for who, q in general_queries
                    if who not in delegated_away and _general_sent(who, q)
                ]
                sweep_energy = 18 not in delegated_away

            with (
                _sweep_in_flight(handler) as cancel_sweep,
                _energy_addresses_heard(hass, handler) as heard,
            ):
                cancel_followup = defined_callable(handler, "_cancel_who1_area_followup")
                if cancel_followup is not None:
                    cancel_followup()
                last_written: object = None
                last_msg: object = None
                for query in gateway_queries:
                    # WHO 13 and 1013 never fail over. Do not fill an abandoned queue.
                    if _is_handler_stopping(handler):
                        break
                    last_written, last_msg = await _send_query(handler, query)
                # A general request is answered by every device on the bus over seconds;
                # the next request has to wait for the last reply or it truncates it (#578).
                who1_sweep = defined_callable(handler, "async_sweep_who1_areas")
                # A forced, targeted scan may follow a lighting delegation, but only
                # when a live secondary will actually transmit the general request.
                if (
                    gateway is not None and force and "*#1*0##" not in general
                    and handler.is_primary is True
                ):
                    lighting_target = who1_area_target(handler, force=True)
                    if lighting_target is not None and lighting_target.is_secondary:
                        general.insert(0, "*#1*0##")
                who1_observed: set[str] = set()
                unsub_who1: CALLBACK_TYPE | None = (
                    observe_who1_scopes(handler, who1_observed)
                    if "*#1*0##" in general and who1_sweep is not None
                    else None
                )
                try:
                    delivered_general: object = await handler.send_paced(
                        _standby_general_queries(handler, general)
                        if general and _is_handler_stopping(handler)
                        else general
                    )
                finally:
                    if unsub_who1 is not None:
                        unsub_who1()
                # Probe before a potentially long energy scan. Its WHO 18 replies also
                # count as evidence that a device is present when pruning that scan.
                if probe:
                    wait_for_write = getattr(handler, "_wait_for_write", None)
                    if (
                        not general
                        and isinstance(last_written, asyncio.Future)
                        and callable(wait_for_write)
                        and not _is_handler_stopping(handler)
                    ):
                        # send_paced() had nothing to wait for: the gateway queries are still queued.
                        await wait_for_write(last_written, last_msg)
                    await async_probe_capabilities(handler)
                    if _is_sweep_handler_stopping(handler):
                        # No worker is left to send the energy queries either.
                        _LOGGER.info(
                            "%s bus sweep stopped because the gateway connection was closed",
                            sweep_log_id(handler),
                        )
                        return
                # WHO 1 may still route to a healthy standby after the primary stopped.
                if (
                    "*#1*0##" in general
                    and who1_sweep is not None
                    and isinstance(delivered_general, list)
                    and ("*#1*0##" in delivered_general or bool(who1_observed))
                    and (area_target := who1_area_target(handler, force=force)) is not None
                ):
                    with (
                        _watch_sweep_unload(area_target, cancel_sweep)
                        if area_target is not handler
                        else contextlib.nullcontext()
                    ):
                        await who1_sweep(observed_scopes=who1_observed, force=force)
                # Identity and probe replies can reveal the model and new energy devices.
                if not sweep_energy:
                    return
                target = _who18_sweep_target(handler)
                if target is None or (not force and not _handler_supports_who(target, 18)):
                    return
                # Gen 1A F453 rejects DIM 71. Only a forced scan attempts it there.
                include_actuator_dim71 = force or (
                    getattr(handler, "live_supports_who18_actuator_commands", True) is not False
                )
                point_queries, unconfirmed_slots = _who18_queries(
                    target, actuator_status=include_actuator_dim71
                )
                failures = await _send_point_queries(handler, point_queries)
                if failures is not None:
                    await _scan_unconfirmed_energy_slots(
                        handler, unconfirmed_slots, heard,
                        actuator_status=include_actuator_dim71, failures=failures,
                    )

        # Let the other buses finish before surfacing a gateway error to the caller.
        results = await asyncio.gather(
            *(_sweep_gateway(mac, gw) for mac, gw in target_gateways.items()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _send_query(handler: MyHOMEGatewayHandler, query: str) -> tuple[object, object]:
        """Queue one single-reply query of the sweep, paced like any command burst.

        Returns its delivery future and the request, for ``_wait_for_write``.
        """
        from OWNd.message import OWNCommand, OWNMessage

        written: object = None
        msg = OWNMessage.parse(query, gateway=getattr(handler, "profile", None))
        if msg is not None:
            written = await handler.send_status_request(cast(OWNCommand, msg))
        await asyncio.sleep(0.05)
        return written, msg

    async def handle_stop_cover_calibration(call: ServiceCall) -> None:
        """Handle stopping active and queued cover calibrations."""
        stop_fn: Callable[..., Coroutine[Any, Any, bool]] = getattr(
            sys.modules.get(f"{__package__}.cover"),
            "async_stop_cover_calibration",
            async_stop_cover_calibration,
        )
        gateway = call.data.get(ATTR_GATEWAY, None)
        await stop_fn(hass, gateway_mac=gateway)

    async def handle_send_scenario_plus_command(call: ServiceCall) -> None:
        """Handle sending a scenario plus command."""
        gateway = call.data.get(ATTR_GATEWAY, None)
        if gateway is not None:
            gateway = normalize_gateway_mac(gateway) or str(gateway)
        handler = _get_gateway_handler(hass, gateway)
        if handler is None:
            if gateway is not None:
                raise ServiceValidationError(
                    f"Gateway '{gateway}' not found for scenario plus command",
                    translation_domain=DOMAIN,
                    translation_key="scenario_plus_gateway_not_found",
                    translation_placeholders={"gateway": str(gateway)},
                )
            raise ServiceValidationError(
                "No active MyHOME gateways found",
                translation_domain=DOMAIN,
                translation_key="scenario_plus_no_gateway",
            )

        where_raw = call.data.get(ATTR_WHERE)
        if where_raw is None or not str(where_raw).strip():
            raise ServiceValidationError(
                "No where/object specified for scenario plus command",
                translation_domain=DOMAIN,
                translation_key="scenario_plus_missing_where",
            )
        where = str(where_raw).strip()

        action = str(call.data.get(ATTR_ACTION) or "").lower().strip()
        allowed_actions = ("on", "off", "increase", "decrease", "stop")
        if action not in allowed_actions:
            raise ServiceValidationError(
                f"Unknown scenario plus action '{action}'",
                translation_domain=DOMAIN,
                translation_key="scenario_plus_unknown_action",
                translation_placeholders={"action": action},
            )

        from OWNd.message import OWNScenarioPlusCommand

        cmd: Any = None
        try:
            if action == "on":
                cmd = OWNScenarioPlusCommand.turn_on(where)
            elif action == "off":
                cmd = OWNScenarioPlusCommand.turn_off(where)
            elif action == "increase":
                cmd = OWNScenarioPlusCommand.increase(where)
            elif action == "decrease":
                cmd = OWNScenarioPlusCommand.decrease(where)
            elif action == "stop":
                cmd = OWNScenarioPlusCommand.stop(where)
        except ValueError:
            cmd = None

        # Command objects mocked in tests may not define `is_valid`; default to
        # True only when the attribute is absent.
        if cmd is None or not getattr(cmd, "is_valid", True):
            raise ServiceValidationError(
                f"Could not build scenario plus command for where '{where}' and action '{action}'",
                translation_domain=DOMAIN,
                translation_key="scenario_plus_command_invalid",
                translation_placeholders={"where": where, "action": action},
            )

        await handler.send(cmd)

    async def handle_start_bus_recording(call: ServiceCall) -> ServiceResponse:
        """Start lossless OpenWebNet bus trace recording."""
        gateway = call.data.get(ATTR_GATEWAY, None)
        handler = _require_gateway_handler(hass, gateway)
        recorder = ensure_trace_recorder(handler, hass)
        status = await recorder.async_start(
            duration_hours=float(call.data.get("duration_hours", DEFAULT_DURATION_HOURS)),
            max_megabytes=int(call.data.get("max_megabytes", DEFAULT_MAX_MEGABYTES)),
            redact=bool(call.data.get("redact", DEFAULT_REDACT)),
        )
        if not status.get("active") and status.get("stop_reason") == "io_error":
            raise HomeAssistantError(
                "Failed to start bus trace recording due to a disk I/O error",
                translation_domain=DOMAIN,
                translation_key="bus_recording_io_error",
            )
        return status if call.return_response else None

    async def handle_stop_bus_recording(call: ServiceCall) -> ServiceResponse:
        """Stop active lossless OpenWebNet bus trace recording."""
        gateway = call.data.get(ATTR_GATEWAY, None)
        if gateway is None:
            gateways = _loaded_gateways(hass)
            if not gateways:
                raise _no_gateway_error()
            primary = _require_gateway_handler(hass, None)
            primary_status: dict[str, Any] | None = None
            first_active_status: dict[str, Any] | None = None
            primary_was_recording = False
            for gw_handler in gateways.values():
                recorder = ensure_trace_recorder(gw_handler, hass)
                was_recording = recorder.is_recording
                if was_recording:
                    st = await recorder.async_stop(reason="stopped")
                    if gw_handler is primary:
                        primary_was_recording = True
                        primary_status = st
                    elif first_active_status is None:
                        first_active_status = st
            if primary_was_recording and primary_status is not None:
                chosen_status = primary_status
            elif first_active_status is not None:
                chosen_status = first_active_status
            else:
                chosen_status = await ensure_trace_recorder(primary, hass).async_stop(
                    reason="stopped"
                )
            return chosen_status if call.return_response else None

        handler = _require_gateway_handler(hass, gateway)
        recorder = ensure_trace_recorder(handler, hass)
        status = await recorder.async_stop(reason="stopped")
        return status if call.return_response else None

    async def handle_bus_recording_status(call: ServiceCall) -> ServiceResponse:
        """Return runtime status of the lossless OpenWebNet bus trace recorder."""
        gateway = call.data.get(ATTR_GATEWAY, None)
        handler = _require_gateway_handler(hass, gateway)
        recorder = ensure_trace_recorder(handler, hass)
        return recorder.status()

    service_helper.async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SYNC_TIME,
        handle_sync_time,
        schema=as_any(SYNC_TIME_SCHEMA),
    )
    service_helper.async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SEND_MESSAGE,
        handle_send_message,
        schema=as_any(SEND_MESSAGE_SCHEMA),
    )
    service_helper.async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SWEEP_BUS,
        handle_sweep_bus,
        schema=as_any(SWEEP_BUS_SCHEMA),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_COVER_CALIBRATION,
        handle_stop_cover_calibration,
        schema=as_any(STOP_COVER_CALIBRATION_SCHEMA),
    )
    service_helper.async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SEND_SCENARIO_PLUS_COMMAND,
        handle_send_scenario_plus_command,
        schema=as_any(SEND_SCENARIO_PLUS_COMMAND_SCHEMA),
    )
    admin_services = _AdminServiceRegistrar(hass)
    admin_services.async_register(
        DOMAIN,
        SERVICE_START_BUS_RECORDING,
        handle_start_bus_recording,
        schema=as_any(START_BUS_RECORDING_SCHEMA),
        supports_response=SupportsResponse.OPTIONAL,
    )
    admin_services.async_register(
        DOMAIN,
        SERVICE_STOP_BUS_RECORDING,
        handle_stop_bus_recording,
        schema=as_any(STOP_BUS_RECORDING_SCHEMA),
        supports_response=SupportsResponse.OPTIONAL,
    )
    admin_services.async_register(
        DOMAIN,
        SERVICE_BUS_RECORDING_STATUS,
        handle_bus_recording_status,
        schema=as_any(BUS_RECORDING_STATUS_SCHEMA),
        supports_response=SupportsResponse.ONLY,
    )
    async def handle_announce(call: ServiceCall) -> None:
        """Play a synchronized announcement across one or more MyHOME audio zones."""
        raw_message = call.data.get("message")
        message = (
            raw_message.strip()
            if isinstance(raw_message, str) and raw_message.strip()
            else None
        )
        raw_media = call.data.get("media_content_id")
        media_id = (
            raw_media.strip()
            if isinstance(raw_media, str) and raw_media.strip()
            else None
        )
        if (message is None) == (media_id is None):
            raise ServiceValidationError(
                "Specify either 'message' or 'media_content_id', not both or neither",
                translation_domain=DOMAIN,
                translation_key="announce_invalid_source",
            )

        zones_by_id: dict[str, Any] = {}
        zone_to_entry: dict[str, tuple[Any, Any]] = {}
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state is not ConfigEntryState.LOADED:
                continue
            runtime = get_runtime_data(entry)
            if runtime is None:
                continue
            coord = runtime.announcement_coordinator
            if coord is not None and coord._is_stopped() is True:
                continue
            for eid, zone in runtime.media_players.items():
                zones_by_id[eid] = zone
                zone_to_entry[eid] = (entry, runtime)

        raw_ent_ids = call.data.get(ATTR_ENTITY_ID)
        if isinstance(raw_ent_ids, str):
            explicit_order = [] if raw_ent_ids == ENTITY_MATCH_ALL else [raw_ent_ids]
        elif isinstance(raw_ent_ids, (list, tuple)):
            explicit_order = [
                eid
                for eid in raw_ent_ids
                if isinstance(eid, str) and eid != ENTITY_MATCH_ALL
            ]
        else:
            explicit_order = []
        explicit_ids = set(explicit_order)
        ordered_ids = list(dict.fromkeys([*explicit_order, *sorted(zones_by_id)]))
        all_myhome_zones = [zones_by_id[eid] for eid in ordered_ids if eid in zones_by_id]

        extracted_zones = await service_helper.async_extract_entities(all_myhome_zones, call)
        by_entry: dict[str, tuple[Any, Any, list[str]]] = {}
        for zone in extracted_zones:
            entry, runtime = zone_to_entry[zone.entity_id]
            bucket = by_entry.setdefault(entry.entry_id, (entry, runtime, []))
            bucket[2].append(zone.entity_id)

        jobs: list[tuple[Any, AnnouncementRequest]] = []
        unconfigured_entries: list[Any] = []
        incompatible_entries: list[Any] = []
        raw_pre = call.data.get("pre_announce_url")
        pre_url = (
            raw_pre.strip() if isinstance(raw_pre, str) and raw_pre.strip() else None
        )
        raw_lang = call.data.get("language")
        language = (
            raw_lang.strip() if isinstance(raw_lang, str) and raw_lang.strip() else None
        )
        raw_media_type = call.data.get("media_content_type")
        media_content_type = (
            raw_media_type.strip()
            if isinstance(raw_media_type, str) and raw_media_type.strip()
            else "music"
        )
        raw_opts = call.data.get("tts_options")
        tts_opts = dict(raw_opts) if isinstance(raw_opts, dict) else None

        raw_lead = call.data.get("lead_in_ms")
        lead_in_ms = int(raw_lead) if raw_lead is not None else None

        for entry, runtime, matched in by_entry.values():
            coord = runtime.announcement_coordinator
            pool = runtime.decoder_pool
            if coord is None or pool is None or not pool.is_configured:
                if any(eid in explicit_ids for eid in matched):
                    raise ServiceValidationError(
                        f"{entry.title}: no streaming decoders configured for announcements",
                        translation_domain=DOMAIN,
                        translation_key="announce_no_decoders",
                        translation_placeholders={"entry_title": entry.title},
                    )
                unconfigured_entries.append(entry)
                continue
            first_zone = runtime.media_players.get(matched[0])
            compat_check = getattr(first_zone, "_has_announce_compatible_decoder", None)
            if callable(compat_check) and compat_check(pool) is False:
                if any(eid in explicit_ids for eid in matched):
                    raise ServiceValidationError(
                        f"No stream-compatible decoders are available on gateway {entry.title} for announcement.",
                        translation_domain=DOMAIN,
                        translation_key="announce_no_compatible_decoders",
                        translation_placeholders={"gateway": entry.title},
                    )
                incompatible_entries.append(entry)
                continue
            jobs.append(
                (
                    coord,
                    AnnouncementRequest(
                        target_zones=tuple(matched),
                        message=message,
                        tts_entity=call.data.get("tts_entity"),
                        language=language,
                        tts_options=tts_opts,
                        media_content_id=media_id,
                        media_content_type=media_content_type,
                        pre_announce_url=pre_url,
                        volume=call.data.get("volume"),
                        restore=bool(call.data.get("restore", True)),
                        lead_in_ms=lead_in_ms,
                        timeout=float(
                            call.data.get("timeout", DEFAULT_ANNOUNCE_TIMEOUT)
                        ),
                    ),
                )
            )

        if not jobs:
            if incompatible_entries:
                first_entry = incompatible_entries[0]
                raise ServiceValidationError(
                    f"No stream-compatible decoders are available on gateway {first_entry.title} for announcement.",
                    translation_domain=DOMAIN,
                    translation_key="announce_no_compatible_decoders",
                    translation_placeholders={"gateway": first_entry.title},
                )
            if unconfigured_entries:
                first_entry = unconfigured_entries[0]
                raise ServiceValidationError(
                    f"{first_entry.title}: no streaming decoders configured for announcements",
                    translation_domain=DOMAIN,
                    translation_key="announce_no_decoders",
                    translation_placeholders={"entry_title": first_entry.title},
                )
            raise ServiceValidationError(
                "No valid MyHOME audio zones targeted for announcement",
                translation_domain=DOMAIN,
                translation_key="announce_no_target_zones",
            )

        if len(jobs) == 1:
            coord, req = jobs[0]
            await coord.async_announce(req)
            return

        tasks = [
            hass.async_create_task(
                coord.async_announce(req),
                name="myhome_announce_gateway",
            )
            for coord, req in jobs
        ]
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for result in results:
            if isinstance(result, BaseException):
                raise result

    hass.services.async_register(
        DOMAIN,
        SERVICE_ANNOUNCE,
        handle_announce,
        schema=as_any(ANNOUNCE_SCHEMA),
    )
    async_register_turn_on_timed_service(hass)
