"""SSDP discovery, reconfigure, reauth, connection test, and authentication steps for MyHome config flow (#732)."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import time
import typing
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    SOURCE_IGNORE,
    SOURCE_REAUTH,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_ID,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later
from homeassistant.util.hass_dict import HassKey
from OWNd.connection import OWNCommandSession
from OWNd.message import OWNGatewayCommand, OWNGatewayDiagnosticCommand, OWNSignaling
from voluptuous import All, Coerce, Range, Required

from .const import (
    CONF_BAUDRATE,
    CONF_CLEAR_PASSWORD,
    CONF_DEVICE_TYPE,
    CONF_FIRMWARE,
    CONF_MANUFACTURER,
    CONF_MANUFACTURER_URL,
    CONF_OWN_PASSWORD,
    CONF_SERIAL_PORT,
    CONF_SSDP_LOCATION,
    CONF_SSDP_ST,
    CONF_UDN,
    CONF_WORKER_COUNT,
    DEFAULT_BAUDRATE,
    DOMAIN,
    LOGGER,
)
from .data import MyHOMEConfigEntry
from .gateway import (
    KNOWN_GATEWAY_MODELS,
    _profile_for_model,
    _resolve_model_key,
    async_delete_unsupported_gateway_issue,
    command_session_default,
    gateway_remote_blocked_whos,
)
from .identity import (
    UNTRUSTED_MODEL_LABELS,
    CodeReading,
    GatewayIdentityEvidence,
    read_who13,
    read_who1013,
    resolve_gateway_identity,
    select_inband_reading,
)
from .typing_compat import flow_schema

if TYPE_CHECKING:
    from OWNd.connection import OWNGateway

TEST_CONNECTION_ABORT_REASONS = frozenset(
    {
        "cannot_connect",
        "connection_closed",
        "connection_error",
        "connection_refused",
        "negotiation_error",
        "negotiation_failed",
        "negotiation_refused",
        "negotiation_timeout",
    }
)
TEST_CONNECTION_RETRY_DELAY: float = 1.5
IDENTIFY_TIMEOUT: float = 15.0
# Models a physical unit answered *#13**12## with its real MAC (F461 2.0.11,
# MyHomeServer1 3.87.13, both 2026-10-24). Real H4684 020054 and MH200 020102
# daemons crash on the request, and the absence of a crash on an emulated daemon
# is no proof of safety, so an unknown or unlisted model is never asked.
MAC_REQUEST_SAFE_MODELS: frozenset[str] = frozenset({"F461", "MYHOMESERVER1"})
# A reported MAC that names no interface: the all-zero factory value (also the
# "Custom (IP Gateway)" sentinel of the first form) and the broadcast address.
UNUSABLE_MACS: frozenset[str] = frozenset({"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"})
_PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)



class _RecordAtDebug(logging.Filter):
    """Lower every record of the identification probe to DEBUG.

    The probe is best effort and its refusals are expected: a gateway with an open
    monitor session (`*99*1##`) and a password-protected command session (`*99*0##`)
    answers it with `password_required`, which OWNd would otherwise log at WARNING and
    ERROR in the middle of a successful setup.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.levelno = logging.DEBUG
        record.levelname = logging.getLevelName(logging.DEBUG)
        return True


# A registered child logger, so logging.getLogger(PROBE_LOGGER.name) is this object.
PROBE_LOGGER: logging.Logger = LOGGER.getChild("identify")
PROBE_LOGGER.addFilter(_RecordAtDebug())


class GatewayIdentity(typing.NamedTuple):
    """What ``identify_gateway`` learned: MAC, model codes, password gate, and WHO=13 firmware."""

    mac: str | None
    who13_code: str | None
    who1013_code: str | None
    password_required: bool = False
    firmware: str | None = None


def mac_request_is_safe(who13_code: str | None, who1013_code: str | None = None) -> bool:
    """Whether every model the reported codes can name is known to answer *#13**12##.

    The WHO=1013 code decides when present (it is only asked on the shared code 200);
    otherwise the WHO=13 device type does.
    """
    if who1013_code:
        models = read_who1013(who1013_code).models
    elif who13_code and not read_who13(who13_code).shared:
        models = read_who13(who13_code).models
    else:
        return False
    normalised = {m.strip().upper().replace(" ", "").replace("-", "").replace("_", "") for m in models}
    return bool(normalised) and normalised <= MAC_REQUEST_SAFE_MODELS


def validated_reported_mac(mac: typing.Any) -> str | None:
    """The MAC a gateway reported, normalised, or ``None`` when it cannot name the gateway.

    OWNd formats any six integers of ``*#13**12*a*b*c*d*e*f##`` without range checks,
    so an octet above 255 yields a 13-digit string, and a factory configuration answers
    six zeros; neither may replace the MAC the user typed.
    """
    if not mac:
        return None
    try:
        formatted = dr.format_mac(str(MACAddress(str(mac))))
    except ValueError:
        return None
    return None if formatted in UNUSABLE_MACS else formatted


def _inband_reading(who13_code: str | None, who1013_code: str | None) -> CodeReading:
    """The code reading the resolver labelled the gateway from."""
    who13 = read_who13(who13_code) if who13_code is not None else None
    who1013 = read_who1013(who1013_code) if who1013_code is not None else None
    return select_inband_reading(who13, who1013) or read_who13(who13_code or "")


async def identify_gateway(gateway: typing.Any) -> GatewayIdentity:
    """Ask an authenticated gateway who it is: ``(mac, who13_code, who1013_code, password_required, firmware)``.

    A command session refused with ``password_required`` yields ``password_required=True``
    and nothing else: the gateway protects ``*99*0##`` although its monitor session was
    open, and the runtime command workers will need that password anyway.

    The order follows the runtime identification (#420): ``*#13**15##`` and ``*#13**16##``
    first, which every gateway answers locally with zero SCS bus frames; ``*#1013**1##``
    only when that answer is the shared code ``200`` (F454 / F461 / MyHomeServer1 class),
    keeping older gateways away from a diagnostic frame they may not support; ``*#13**12##``
    (MAC) only from a model known to answer it (``MAC_REQUEST_SAFE_MODELS``): it crashes a
    daemon on the H4684 and the MH200 in the firmware oracle. Best effort: any failure or
    silence yields ``None``.
    """
    mac: str | None = None
    code13: str | None = None
    code1013: str | None = None
    firmware: str | None = None
    session = OWNCommandSession(gateway=gateway, logger=PROBE_LOGGER)

    async def _ask(request: typing.Any) -> list[typing.Any]:
        replies = await session.send(request, is_status_request=True)
        return replies if isinstance(replies, list) else []

    try:
        async with asyncio.timeout(IDENTIFY_TIMEOUT):
            res = await session.connect()
            if not (isinstance(res, dict) and res.get("Success")):
                refused = isinstance(res, dict) and res.get("Message") == "password_required"
                return GatewayIdentity(None, None, None, password_required=bool(refused))
            for reply in await _ask(OWNGatewayCommand.request_device_type()):
                value = getattr(reply, "device_type_code", None)
                if getattr(reply, "who", None) == 13 and value:
                    code13 = code13 or str(value)
            for reply in await _ask(OWNGatewayCommand.request_firmware_version()):
                fw_val = getattr(reply, "firmware_version", None)
                if getattr(reply, "who", None) == 13 and fw_val:
                    firmware = firmware or str(fw_val)
            # A shared code (WHO13_SHARED_DEVICE_TYPES) names no model: ask WHO=1013 (#420)
            if code13 and read_who13(code13).shared:
                for reply in await _ask(OWNGatewayDiagnosticCommand.request_diagnostic_object_model()):
                    dim_val = getattr(reply, "dimension_value", None)
                    if (
                        getattr(reply, "who", None) == 1013
                        and getattr(reply, "where", None) in (None, "")
                        and (not isinstance(dim_val, (list, tuple)) or len(dim_val) in (1, 4))
                        and getattr(reply, "object_model", None)
                    ):
                        code1013 = code1013 or str(reply.object_model)
            if mac_request_is_safe(code13, code1013):
                for reply in await _ask(OWNGatewayCommand.request_mac_address()):
                    mac = mac or getattr(reply, "mac_address", None)
            else:
                LOGGER.debug(
                    "Gateway %s reports WHO=13 device type %s / WHO=1013 model %s; not asking its MAC "
                    "(*#13**12##), which is only known to be answered by %s",
                    getattr(gateway, "address", None),
                    code13,
                    code1013,
                    ", ".join(sorted(MAC_REQUEST_SAFE_MODELS)),
                )
    except Exception as err:  # pylint: disable=broad-except
        LOGGER.debug("Gateway %s identification failed: %r", getattr(gateway, "address", None), err)
    finally:
        with contextlib.suppress(Exception):
            await session.close()
    return GatewayIdentity(mac, code13, code1013, firmware=firmware)


class MACAddress:
    """Validate and format a 12-hex-digit MAC address."""

    def __init__(self, mac: str):
        mac = re.sub("[.:-]", "", mac).upper()
        mac = "".join(mac.split())
        if len(mac) != 12 or not mac.isalnum() or re.search("[G-Z]", mac) is not None:
            raise ValueError("Invalid MAC address")
        self.mac = mac

    def __repr__(self) -> str:
        return ":".join(["%s" % (self.mac[i : i + 2]) for i in range(0, 12, 2)])

    def __str__(self) -> str:
        return ":".join(["%s" % (self.mac[i : i + 2]) for i in range(0, 12, 2)])


def _no_stored_firmware(value: typing.Any) -> bool:
    """Whether an entry holds no firmware: missing, empty, or a placeholder of an older version.

    The same placeholders as ``websocket.py`` (``none``, ``null``, ``unknown``).
    """
    return not isinstance(value, str) or value.strip().lower() in ("", "none", "null", "unknown")


class _PendingSsdpRetryReload:
    """State for a coalesced SSDP SETUP_RETRY reload."""

    __slots__ = (
        "host",
        "scheduled_at",
        "started",
        "unsub_state",
        "unsub_timer",
        "unsub_stop",
    )

    def __init__(self, host: str | None, scheduled_at: float) -> None:
        self.host = host
        self.scheduled_at = scheduled_at
        self.started = False
        self.unsub_state: CALLBACK_TYPE | None = None
        self.unsub_timer: CALLBACK_TYPE | None = None
        self.unsub_stop: CALLBACK_TYPE | None = None


_DATA_SSDP_RETRY_RELOADS: HassKey[dict[str, _PendingSsdpRetryReload]] = HassKey(
    f"{DOMAIN}_ssdp_retry_reloads"
)
# Coalesce multi-packet SSDP bursts arriving while an entry is in SETUP_RETRY — including
# when a fast failure (e.g. ConnectionRefusedError during gateway reboot) returns the entry
# to SETUP_RETRY before sibling packets finish, while bounding queued-but-unstarted reloads
# so an async task failure can never wedge later SSDP IP updates (#1089).
_SSDP_RETRY_BURST_COALESCE_S: float = 2.0
# Protect low-socket bare-metal gateways (e.g. MH201 26-refusal MCU watchdog) from repeated
# unchanged-host SETUP_RETRY reload loops and spoofed-SSDP old-host probe floods.
_SSDP_SAME_HOST_RETRY_COOLDOWN_S: float = 30.0
_SSDP_OLD_HOST_PROBE_COOLDOWN_S: float = 30.0
# Exceeds HMAC gateways' 60 s IP-ban reset timer (>= 61 s on MH202) so spoofed SSDP
# traffic cannot keep refreshing an active ban via repeated old_host TCP probes.
_SSDP_OLD_HOST_BAN_COOLDOWN_S: float = 65.0
_SSDP_RECENT_RX_WINDOW_S: float = 10.0
_SSDP_PROBE_TIMEOUT_S: float = 2.5
_SSDP_CLOSE_TIMEOUT_S: float = 1.0
_SSDP_CANDIDATE_TTL_S: float = 120.0
_SSDP_IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
_SSDP_IPV6_6TO4_NETWORK = ipaddress.IPv6Network("2002::/16")


class _SsdpHostGuardState:
    """Per-entry SSDP host-verification cooldown, M16 retry throttle, and deferred recovery."""

    __slots__ = (
        "last_old_probe_host",
        "old_probe_cooldown_until",
        "last_same_host_retry_at",
        "last_same_host_retry_host",
        "candidate_host",
        "candidate_location",
        "candidate_udn",
        "candidate_expires_at",
        "recovery_task",
        "handler_ref",
        "unsub_state",
        "unsub_stop",
    )

    def __init__(self) -> None:
        self.last_old_probe_host: str | None = None
        self.old_probe_cooldown_until: float = 0.0
        self.last_same_host_retry_at: float = 0.0
        self.last_same_host_retry_host: str | None = None
        self.candidate_host: str | None = None
        self.candidate_location: str | None = None
        self.candidate_udn: str | None = None
        self.candidate_expires_at: float = 0.0
        self.recovery_task: asyncio.Task[None] | None = None
        self.handler_ref: typing.Any = None
        self.unsub_state: CALLBACK_TYPE | None = None
        self.unsub_stop: CALLBACK_TYPE | None = None


_DATA_SSDP_HOST_GUARDS: HassKey[dict[str, _SsdpHostGuardState]] = HassKey(
    f"{DOMAIN}_ssdp_host_guards"
)


def _ssdp_host_guards(hass: HomeAssistant) -> dict[str, _SsdpHostGuardState]:
    """Return the per-hass map of SSDP host-verification and retry-cooldown guards."""
    return hass.data.setdefault(_DATA_SSDP_HOST_GUARDS, {})


def _clear_ssdp_candidate(guard: _SsdpHostGuardState) -> None:
    """Clear any stashed deferred SSDP candidate and detach its disconnect hook."""
    guard.candidate_host = None
    guard.candidate_location = None
    guard.candidate_udn = None
    guard.candidate_expires_at = 0.0
    handler = guard.handler_ref
    if handler is not None:
        guard.handler_ref = None
        if getattr(handler, "_on_ssdp_host_recovery_disconnect", None) is not None:
            handler._on_ssdp_host_recovery_disconnect = None


def _cancel_ssdp_recovery_task(guard: _SsdpHostGuardState) -> None:
    """Cancel any in-flight deferred SSDP disconnect-recovery task."""
    if guard.recovery_task is not None and not guard.recovery_task.done():
        guard.recovery_task.cancel()
    guard.recovery_task = None


def _clear_ssdp_host_guard(hass: HomeAssistant, entry_id: str) -> None:
    """Remove per-entry SSDP host-guard state and release listeners/tasks cleanly."""
    guards = hass.data.get(_DATA_SSDP_HOST_GUARDS)
    if guards is None:
        return
    guard = guards.pop(entry_id, None)
    if guard is None:
        return
    _clear_ssdp_candidate(guard)
    _cancel_ssdp_recovery_task(guard)
    for attr in ("unsub_state", "unsub_stop"):
        unsub: CALLBACK_TYPE | None = getattr(guard, attr)
        if unsub is not None:
            setattr(guard, attr, None)
            unsub()


def _get_or_create_ssdp_host_guard(
    hass: HomeAssistant, entry_id: str
) -> _SsdpHostGuardState:
    """Return or initialize the lifecycle-managed SSDP guard state for ``entry_id``."""
    guards = _ssdp_host_guards(hass)
    existing = guards.get(entry_id)
    if existing is not None:
        return existing
    guard = _SsdpHostGuardState()

    @callback
    def _clear_if_current() -> None:
        if guards.get(entry_id) is guard:
            _clear_ssdp_host_guard(hass, entry_id)

    @callback
    def _clear_if_still_not_loaded() -> None:
        current = hass.config_entries.async_get_entry(entry_id)
        if current is None or current.state is ConfigEntryState.NOT_LOADED:
            _clear_if_current()

    @callback
    def _on_entry_changed(
        change_type: ConfigEntryChange, changed_entry: MyHOMEConfigEntry
    ) -> None:
        if changed_entry.entry_id != entry_id:
            return
        if (
            change_type is ConfigEntryChange.REMOVED
            or changed_entry.disabled_by is not None
        ):
            _clear_if_current()
        elif changed_entry.state is ConfigEntryState.LOADED:
            guard.last_same_host_retry_at = 0.0
            guard.last_same_host_retry_host = None
            _clear_ssdp_candidate(guard)
            _cancel_ssdp_recovery_task(guard)
        elif changed_entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
            _clear_ssdp_candidate(guard)
            _cancel_ssdp_recovery_task(guard)
        elif changed_entry.state is ConfigEntryState.NOT_LOADED:
            _clear_ssdp_candidate(guard)
            hass.loop.call_soon(_clear_if_still_not_loaded)

    @callback
    def _on_stop(_event: typing.Any) -> None:
        guard.unsub_stop = None
        _clear_if_current()

    guard.unsub_state = async_dispatcher_connect(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_entry_changed
    )
    guard.unsub_stop = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)
    guards[entry_id] = guard
    return guard


def _normalize_ip_literal(host: str | None) -> str | None:
    """Parse an IP literal (stripping any IPv6 zone suffix) into canonical form."""
    if not isinstance(host, str) or not host.strip():
        return None
    try:
        return str(ipaddress.ip_address(host.strip().split("%", 1)[0]))
    except ValueError:
        return None


def _is_valid_ssdp_lan_ip(host: str | None) -> bool:
    """Return True only for private or link-local non-loopback/unspecified/multicast/reserved IPs."""
    if not isinstance(host, str) or not host.strip():
        return False
    try:
        ip = ipaddress.ip_address(host.strip().split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        isinstance(ip, ipaddress.IPv4Address) and ip in _SSDP_IPV4_THIS_NETWORK
    ) or (
        isinstance(ip, ipaddress.IPv6Address) and ip in _SSDP_IPV6_6TO4_NETWORK
    ):
        return False
    return (ip.is_private or ip.is_link_local) and not (
        ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved
    )


def _ssdp_location_matches_host(ssdp_location: typing.Any, address: str | None) -> bool:
    """Verify ``ssdp_location`` hostname agrees with the SSDP sender ``address`` when both exist."""
    if not isinstance(ssdp_location, str) or not ssdp_location.strip():
        return True
    try:
        loc_host = urlsplit(ssdp_location).hostname
    except ValueError:
        return False
    if not loc_host or not address:
        return False
    norm_loc = _normalize_ip_literal(loc_host)
    norm_addr = _normalize_ip_literal(address)
    if norm_loc is not None and norm_addr is not None:
        return norm_loc == norm_addr
    return loc_host.strip().lower() == address.strip().lower()


def _ssdp_udn_matches(stored_udn: typing.Any, announced_udn: typing.Any) -> bool:
    """Require announced UDN equality whenever the entry already stores a non-empty UDN."""
    if not isinstance(stored_udn, str) or not stored_udn.strip():
        return True
    return (
        isinstance(announced_udn, str)
        and announced_udn.strip().lower() == stored_udn.strip().lower()
    )


def _ssdp_model_compatible(stored_model: typing.Any, announced_model: typing.Any) -> bool:
    """Require announced UPnP model to belong to the same canonical gateway family."""
    if (
        not isinstance(stored_model, str)
        or stored_model.strip().lower() in UNTRUSTED_MODEL_LABELS
    ):
        return True
    stored_key = _resolve_model_key(stored_model)
    if stored_key not in KNOWN_GATEWAY_MODELS:
        return True
    if not isinstance(announced_model, str) or not announced_model.strip():
        return False
    announced_key = _resolve_model_key(announced_model)
    return bool(announced_key) and announced_key == stored_key


async def _async_probe_ssdp_tcp(
    host: str, port: int
) -> typing.Literal["ack", "nack", "eof_zero", "dead"]:
    """Run a single-attempt unauthenticated OpenWebNet banner check on ``host:port``.

    Never transmits ``*99*0##`` or any password/HMAC bytes, preventing OPEN-nonce
    downgrade exposure and avoiding ``OWNd``'s multi-attempt retry loop.

    Returns:
    - ``"ack"``: gateway answered ``*#*1##``.
    - ``"nack"``: gateway answered ``*#*0##`` (e.g. Gen 2/3 ``MaxClient``).
    - ``"eof_zero"``: TCP ``accept()`` followed by 0-byte clean FIN (60 s HMAC IP ban
      or saturated ``MH201`` / Gen 1 ``MaxClient``); non-empty partial EOF returns ``"dead"``.
    - ``"dead"``: unreachable, timeout, limit overrun, non-empty partial EOF, or non-OWN banner.
    """
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(_SSDP_PROBE_TIMEOUT_S):
            reader, writer = await asyncio.open_connection(host, port)
            banner = await reader.readuntil(b"##")
    except asyncio.IncompleteReadError as err:
        return "eof_zero" if not err.partial else "dead"
    except (
        OSError,
        TimeoutError,
        asyncio.LimitOverrunError,
    ):
        return "dead"
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                async with asyncio.timeout(_SSDP_CLOSE_TIMEOUT_S):
                    await writer.wait_closed()
    signaling = OWNSignaling(banner.decode("ascii", errors="ignore").strip())
    if signaling.is_ack():
        return "ack"
    if signaling.is_nack():
        return "nack"
    return "dead"


async def _async_probe_ssdp_openwebnet_greeting(host: str, port: int) -> bool:
    """Verify ``new_host`` answers a single unauthenticated OpenWebNet ``*#*1##`` greeting."""
    return await _async_probe_ssdp_tcp(host, port) == "ack"


async def _async_probe_ssdp_old_host_alive(
    host: str, port: int, *, guard: _SsdpHostGuardState | None = None
) -> bool:
    """Check whether ``old_host`` still listens (``*#*1##``, ``*#*0##``, or 0-byte FIN)."""
    if guard is not None:
        guard.last_old_probe_host = host
        guard.old_probe_cooldown_until = (
            time.monotonic() + _SSDP_OLD_HOST_PROBE_COOLDOWN_S
        )
    status = await _async_probe_ssdp_tcp(host, port)
    if guard is not None and status == "eof_zero":
        guard.old_probe_cooldown_until = (
            time.monotonic() + _SSDP_OLD_HOST_BAN_COOLDOWN_S
        )
    return status != "dead"


def _stash_ssdp_host_candidate(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    handler: typing.Any,
    new_host: str,
    new_location: str | None,
    new_udn: str | None,
) -> None:
    """Stash a validated SSDP host candidate to recover if ``old_host`` later disconnects."""
    guard = _get_or_create_ssdp_host_guard(hass, entry.entry_id)
    _clear_ssdp_candidate(guard)
    guard.candidate_host = new_host
    guard.candidate_location = new_location
    guard.candidate_udn = new_udn
    guard.candidate_expires_at = time.monotonic() + _SSDP_CANDIDATE_TTL_S
    guard.handler_ref = handler

    async def _async_recover_on_disconnect() -> None:
        def _can_recover(current: MyHOMEConfigEntry | None) -> bool:
            if (
                current is None
                or current.state
                not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
                or current.disabled_by is not None
                or any(current.async_get_active_flows(hass, {SOURCE_REAUTH}))
                or getattr(handler, "is_connected", False)
                or getattr(handler, "_auth_refused", False)
                or current.data.get(CONF_HOST) == new_host
            ):
                return False
            current_handler = getattr(
                getattr(current, "runtime_data", None), "gateway", None
            )
            return not (
                current_handler is not None
                and (
                    current_handler is not handler
                    or getattr(current_handler, "is_connected", False)
                    or getattr(current_handler, "_auth_refused", False)
                )
            )

        try:
            current = hass.config_entries.async_get_entry(entry.entry_id)
            if not _can_recover(current) or current is None:
                return
            port = int(current.data.get(CONF_PORT, 20000))
            old_host = str(current.data.get(CONF_HOST) or "")
            if old_host and await _async_probe_ssdp_old_host_alive(
                old_host, port, guard=guard
            ):
                LOGGER.warning(
                    "Refusing deferred SSDP host switch for %s to %s: existing gateway at %s is still reachable",
                    current.unique_id,
                    new_host,
                    old_host,
                )
                return
            if not await _async_probe_ssdp_openwebnet_greeting(new_host, port):
                return
            # Re-verify full entry/reauth/connection/host/handler state after awaiting probes.
            current = hass.config_entries.async_get_entry(entry.entry_id)
            if (
                not _can_recover(current)
                or current is None
                or str(current.data.get(CONF_HOST) or "") != old_host
            ):
                return
            new_data: dict[str, typing.Any] = {**current.data, CONF_HOST: new_host}
            if new_location:
                new_data[CONF_SSDP_LOCATION] = new_location
            if new_udn and not current.data.get(CONF_UDN):
                new_data[CONF_UDN] = new_udn
            LOGGER.info(
                "Gateway %s disconnected from %s; switching to verified SSDP address %s",
                current.unique_id,
                current.data.get(CONF_HOST),
                new_host,
            )
            hass.config_entries.async_update_entry(current, data=new_data)
            hass.config_entries.async_schedule_reload(current.entry_id)
        finally:
            if guard.recovery_task is asyncio.current_task():
                guard.recovery_task = None

    @callback
    def _on_disconnect() -> None:
        if (
            guard.candidate_host != new_host
            or time.monotonic() > guard.candidate_expires_at
        ):
            _clear_ssdp_candidate(guard)
            return
        _clear_ssdp_candidate(guard)
        if guard.recovery_task is None or guard.recovery_task.done():
            guard.recovery_task = hass.async_create_task(
                _async_recover_on_disconnect(),
                name=f"myhome_ssdp_disconnect_recover_{entry.entry_id}",
            )

    handler._on_ssdp_host_recovery_disconnect = _on_disconnect


async def _async_verify_ssdp_host_change(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    handler: typing.Any,
    *,
    new_host: str,
    new_location: str | None,
    new_udn: str | None,
) -> bool:
    """Verify an SSDP ``CONF_HOST`` change without leaking passwords or overloading MH201."""
    if handler is not None and getattr(handler, "_auth_refused", False):
        LOGGER.warning(
            "Refusing SSDP host update for %s to %s while existing gateway refused authentication",
            entry.unique_id,
            new_host,
        )
        return False

    port = int(entry.data.get(CONF_PORT, 20000))
    old_host = str(entry.data.get(CONF_HOST) or "")

    now = time.monotonic()
    guard = _get_or_create_ssdp_host_guard(hass, entry.entry_id)

    if handler is not None and getattr(handler, "is_connected", False):
        last_rx = float(getattr(handler, "_last_event_frame_at", 0.0) or 0.0)
        if last_rx > 0.0 and (now - last_rx) < _SSDP_RECENT_RX_WINDOW_S:
            _stash_ssdp_host_candidate(
                hass, entry, handler, new_host, new_location, new_udn
            )
            LOGGER.debug(
                "Deferring SSDP host update for %s to %s: active gateway received traffic %.1fs ago",
                entry.unique_id,
                new_host,
                now - last_rx,
            )
            return False

    if old_host:
        if (
            guard.last_old_probe_host == old_host
            and now < guard.old_probe_cooldown_until
        ):
            LOGGER.debug(
                "Refusing SSDP host update for %s to %s: old-host probe cooldown active",
                entry.unique_id,
                new_host,
            )
            return False
        if await _async_probe_ssdp_old_host_alive(old_host, port, guard=guard):
            LOGGER.warning(
                "Refusing SSDP host update for %s to %s: existing gateway at %s is still reachable",
                entry.unique_id,
                new_host,
                old_host,
            )
            return False
        if handler is not None and getattr(handler, "_auth_refused", False):
            LOGGER.warning(
                "Refusing SSDP host update for %s to %s while existing gateway refused authentication",
                entry.unique_id,
                new_host,
            )
            return False

    verified_new = await _async_probe_ssdp_openwebnet_greeting(new_host, port)
    if handler is not None and getattr(handler, "_auth_refused", False):
        return False
    return verified_new


def _ssdp_retry_reloads(hass: HomeAssistant) -> dict[str, _PendingSsdpRetryReload]:
    """Return the per-hass map of entry IDs with a queued or recent SSDP SETUP_RETRY reload."""
    return hass.data.setdefault(_DATA_SSDP_RETRY_RELOADS, {})


def _clear_pending_ssdp_retry_reload(hass: HomeAssistant, entry_id: str) -> None:
    """Clear a queued SSDP SETUP_RETRY reload record and release its listeners and timer."""
    pending = hass.data.get(_DATA_SSDP_RETRY_RELOADS)
    if pending is None:
        return
    record = pending.pop(entry_id, None)
    if record is None:
        return
    for attr in ("unsub_state", "unsub_timer", "unsub_stop"):
        unsub: CALLBACK_TYPE | None = getattr(record, attr)
        if unsub is not None:
            setattr(record, attr, None)
            unsub()


def _mark_pending_ssdp_retry_reload(
    hass: HomeAssistant, entry_id: str, host: str | None
) -> _PendingSsdpRetryReload:
    """Record a queued SETUP_RETRY reload with state-change and bounded-TTL cleanup."""
    _clear_pending_ssdp_retry_reload(hass, entry_id)
    pending = _ssdp_retry_reloads(hass)
    record = _PendingSsdpRetryReload(host=host, scheduled_at=time.monotonic())

    @callback
    def _clear_if_current() -> None:
        if pending.get(entry_id) is record:
            _clear_pending_ssdp_retry_reload(hass, entry_id)

    @callback
    def _clear_if_still_not_loaded() -> None:
        current = hass.config_entries.async_get_entry(entry_id)
        if current is None or current.state is ConfigEntryState.NOT_LOADED:
            _clear_if_current()

    @callback
    def _on_config_entry_changed(
        change_type: ConfigEntryChange, changed_entry: MyHOMEConfigEntry
    ) -> None:
        if changed_entry.entry_id != entry_id:
            return
        if (
            change_type is ConfigEntryChange.REMOVED
            or changed_entry.disabled_by is not None
        ):
            _clear_if_current()
        elif changed_entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
            # Reload has begun: keep the record across a fast SETUP_RETRY return only
            # until the burst expiry timer or a terminal state clears it.
            record.started = True
        elif changed_entry.state is ConfigEntryState.NOT_LOADED:
            # async_reload() transitions NOT_LOADED -> SETUP_IN_PROGRESS synchronously
            # before the next loop turn; standalone async_unload() stays NOT_LOADED.
            hass.loop.call_soon(_clear_if_still_not_loaded)
        elif changed_entry.state is not ConfigEntryState.SETUP_RETRY:
            _clear_if_current()

    @callback
    def _on_expiry(_now: typing.Any) -> None:
        record.unsub_timer = None
        _clear_if_current()

    @callback
    def _on_stop(_event: typing.Any) -> None:
        record.unsub_stop = None
        _clear_if_current()

    record.unsub_state = async_dispatcher_connect(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_config_entry_changed
    )
    record.unsub_timer = async_call_later(
        hass,
        _SSDP_RETRY_BURST_COALESCE_S,
        HassJob(
            _on_expiry,
            f"myhome_ssdp_retry_coalesce_{entry_id}",
            cancel_on_shutdown=True,
        ),
    )
    record.unsub_stop = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)
    pending[entry_id] = record
    return record


class ConfigFlowDiscoveryMixin:
    """SSDP discovery, reconfigure, reauth, connection test, port, and password steps."""

    hass: typing.Any
    gateway_handler: typing.Any
    discovered_gateways: dict[str, dict[str, typing.Any]] | None
    _existing_entry: typing.Any
    _auth_refused_session: str | None = None
    _password_step_submitted: bool = False
    _pending_entry: tuple[str, dict[str, typing.Any], dict[str, typing.Any]] | None
    _custom_address: str
    _custom_port: int

    async def async_step_ssdp(self, discovery_info):  # type: ignore
        """Handle a discovered OpenWebNet gateway.

        This flow is triggered by the SSDP component. It will check if the
        gateway is already configured and if not, it will ask for the connection port
        if it has not been discovered on its own, and test the connection.
        """
        from . import config_flow as _cf

        _discovery_info = dict(discovery_info.upnp)
        _discovery_info["ssdp_st"] = discovery_info.ssdp_st
        _discovery_info["ssdp_location"] = discovery_info.ssdp_location
        ssdp_headers = getattr(discovery_info, "ssdp_headers", None) or {}
        address = ssdp_headers.get("_host")
        if not address and isinstance(discovery_info.ssdp_location, str):
            try:
                address = urlsplit(discovery_info.ssdp_location).hostname
            except ValueError:
                address = None
                # Avoid forwarding an unparseable location into OWNd's urlparse() fallback.
                _discovery_info["ssdp_location"] = None
        _discovery_info["address"] = address
        _discovery_info["port"] = 20000

        gateway = await _cf.OWNGateway.build_from_discovery_info(_discovery_info)
        if gateway is None:
            return self.async_abort(reason="unknown")  # type: ignore[attr-defined]
        if not gateway.unique_id or not gateway.serial:
            return self.async_abort(reason="no_serial")  # type: ignore[attr-defined]
        await self.async_set_unique_id(dr.format_mac(gateway.unique_id))  # type: ignore[attr-defined]
        # An already configured or ignored gateway is announced again every few minutes, and
        # Home Assistant's search finds it again every ten: DEBUG for those, INFO for a new one.
        LOGGER.debug("SSDP announcement of gateway %s at %s", gateway.unique_id, gateway.address)
        # An entry waiting for its password (reauth flow open, or the loaded gateway refused
        # the stored one) is not reloaded: the reload would present the refused password
        # again. The metadata is still stored; the reauth's own reload applies it.
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, self.unique_id)  # type: ignore[attr-defined]
        updates = self._ssdp_entry_updates(gateway, raw_ssdp_location=discovery_info.ssdp_location)
        if entry is not None:
            if entry.disabled_by is not None:
                return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
            entry_id = entry.entry_id
            expected_old_host = entry.data.get(CONF_HOST)
            initial_state = entry.state
            handler = getattr(getattr(entry, "runtime_data", None), "gateway", None)
            had_reauth_flow = any(
                entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})
            )
            waits_for_password = had_reauth_flow or bool(
                getattr(handler, "_auth_refused", False)
            )
            if updates and CONF_HOST in updates:
                verified = await _async_verify_ssdp_host_change(
                    self.hass,
                    entry,
                    handler,
                    new_host=str(updates[CONF_HOST]),
                    new_location=updates.get(CONF_SSDP_LOCATION),
                    new_udn=updates.get(CONF_UDN),
                )
                if not verified:
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                # Re-fetch entry and re-check state after awaiting network probes to close
                # TOCTOU windows (manual reconfigure, disable/remove, setup transitions, or auth/reauth changes).
                entry = self.hass.config_entries.async_get_entry(entry_id)
                if (
                    entry is None
                    or entry.disabled_by is not None
                    or entry.data.get(CONF_HOST) != expected_old_host
                    or entry.state is ConfigEntryState.SETUP_IN_PROGRESS
                    or (
                        initial_state is not ConfigEntryState.NOT_LOADED
                        and entry.state is ConfigEntryState.NOT_LOADED
                    )
                    or (
                        initial_state is ConfigEntryState.SETUP_RETRY
                        and entry.state is ConfigEntryState.LOADED
                    )
                ):
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                handler = getattr(getattr(entry, "runtime_data", None), "gateway", None)
                if getattr(handler, "_auth_refused", False):
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                has_reauth_now = any(
                    entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})
                )
                if has_reauth_now != had_reauth_flow:
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                waits_for_password = has_reauth_now
                LOGGER.info(
                    "Gateway %s is announced at %s (stored: %s); the entry follows the new address",
                    gateway.unique_id,
                    updates[CONF_HOST],
                    entry.data.get(CONF_HOST),
                )
            if waits_for_password:
                if updates:
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, **updates}
                    )
                return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
            if (
                entry.state is ConfigEntryState.SETUP_RETRY
                and entry.source != SOURCE_IGNORE
            ):
                data = entry.data
                is_ssdp_managed = bool(data.get(CONF_SSDP_LOCATION) or data.get(CONF_UDN))
                if not is_ssdp_managed:
                    # Manual Custom (IP Gateway) entries are never updated or reloaded from SSDP.
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                if (
                    not _is_valid_ssdp_lan_ip(gateway.address)
                    or not _ssdp_location_matches_host(
                        discovery_info.ssdp_location, gateway.address
                    )
                    or not _ssdp_udn_matches(data.get(CONF_UDN), gateway.udn)
                    or not _ssdp_model_compatible(
                        data.get(CONF_NAME), gateway.model_name
                    )
                ):
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                # FlowDispatcher flushes all matching SSDP packets of a cold-start burst
                # concurrently while the entry is still in SETUP_RETRY; coalesce them into
                # a single scheduled reload so low-socket gateways (e.g. MH201) are not hit
                # by N back-to-back setup/unload cycles (#1089).
                pending = _ssdp_retry_reloads(self.hass)
                target_host = (
                    updates[CONF_HOST]
                    if updates and CONF_HOST in updates
                    else data.get(CONF_HOST)
                )
                existing = pending.get(entry.entry_id)
                should_coalesce = False
                if existing is not None:
                    within_window = (
                        time.monotonic() - existing.scheduled_at
                    ) < _SSDP_RETRY_BURST_COALESCE_S
                    if within_window and (
                        not existing.started or target_host == existing.host
                    ):
                        # Within the burst window: either the reload task has not entered
                        # async_setup yet (data updates are picked up by it), or it just
                        # returned to SETUP_RETRY for this exact host.
                        should_coalesce = True
                        if not existing.started:
                            existing.host = target_host
                if should_coalesce:
                    if updates:
                        self.hass.config_entries.async_update_entry(
                            entry, data={**entry.data, **updates}
                        )
                    LOGGER.debug(
                        "Coalescing duplicate SSDP reload for entry %s already reloading from SETUP_RETRY",
                        entry.entry_id,
                    )
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                updated = bool(
                    updates
                    and self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, **updates}
                    )
                )
                guard = _get_or_create_ssdp_host_guard(self.hass, entry.entry_id)
                now = time.monotonic()
                if not updated and (
                    guard.last_same_host_retry_host == target_host
                    and guard.last_same_host_retry_at > 0.0
                    and (now - guard.last_same_host_retry_at)
                    < _SSDP_SAME_HOST_RETRY_COOLDOWN_S
                ):
                    LOGGER.debug(
                        "Throttling unchanged-host SSDP SETUP_RETRY reload for entry %s at %s",
                        entry.entry_id,
                        target_host,
                    )
                    return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
                guard.last_same_host_retry_at = now
                guard.last_same_host_retry_host = (
                    str(target_host) if target_host else None
                )
                _mark_pending_ssdp_retry_reload(
                    self.hass, entry.entry_id, entry.data.get(CONF_HOST)
                )
                try:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                except Exception:
                    _clear_pending_ssdp_retry_reload(self.hass, entry.entry_id)
                    raise
                return self.async_abort(reason="already_configured")  # type: ignore[attr-defined]
        self._abort_if_unique_id_configured(updates=updates)  # type: ignore[attr-defined]
        if not gateway.address:
            return self.async_abort(reason="unknown")  # type: ignore[attr-defined]
        LOGGER.info("Found gateway: %s", gateway.address)

        self.gateway_handler = gateway
        self.context.update(  # type: ignore[attr-defined]
            {
                CONF_HOST: gateway.address,
                CONF_NAME: gateway.model_name,
                CONF_MAC: gateway.serial,
                "title_placeholders": {
                    CONF_HOST: str(gateway.address or ""),
                    CONF_NAME: str(gateway.model_name or ""),
                    CONF_MAC: str(gateway.serial or ""),
                },
            }
        )

        return await self.async_step_discovery_confirm()  # type: ignore

    def _ssdp_entry_updates(
        self,
        gateway: OWNGateway,
        *,
        raw_ssdp_location: typing.Any = None,
    ) -> dict[str, typing.Any] | None:
        """What an SSDP announcement may write to the existing entry of ``gateway`` (#947).

        Only a new address changes a configured entry (updating ``host`` and keeping
        ``ssdp_location`` in sync), and that change reloads it. Home Assistant reloads a
        loaded entry whose data a discovery step changed, so every other field is written
        at most once, while the entry has no value for it:

        - the firmware: the announcement carries the UPnP ``modelNumber``, while a running
          entry stores the firmware the gateway reports over WHO=13 dimension 16
          (``identity.py``). Where the two differ, writing the announced value back made them
          alternate, and every announcement reloaded the entry;
        - the friendly name and the UDN: nothing reads their value (the UDN only counts as
          present or absent, ``identification_source``), so a gateway that announces more
          than one of them must not reload the entry either.

        A value the announcement does not carry (an empty ``<friendlyName/>`` or ``<UDN/>``)
        is never written over a stored one. The port is not announced and stays as configured.

        Not written at all: an ignored gateway, a gateway that was added by hand (Custom
        (IP Gateway): no SSDP location and no UDN in its entry), or an announcement that
        fails zero-I/O identity validation (mismatched stored UDN or gateway model family).
        """
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, self.unique_id)  # type: ignore[attr-defined]
        if entry is None or entry.source == SOURCE_IGNORE:
            return None
        data = entry.data
        if not data.get(CONF_SSDP_LOCATION) and not data.get(CONF_UDN):
            return None
        if not _ssdp_udn_matches(data.get(CONF_UDN), gateway.udn):
            LOGGER.debug(
                "Ignoring SSDP update for %s: announced UDN %s does not match stored UDN",
                gateway.unique_id,
                gateway.udn,
            )
            return None
        if not _ssdp_model_compatible(data.get(CONF_NAME), gateway.model_name):
            LOGGER.debug(
                "Ignoring SSDP update for %s: announced model %s does not match stored model %s",
                gateway.unique_id,
                gateway.model_name,
                data.get(CONF_NAME),
            )
            return None
        updates: dict[str, typing.Any] = {}
        location_to_check = (
            raw_ssdp_location if raw_ssdp_location is not None else gateway.ssdp_location
        )
        if gateway.address and gateway.address != data.get(CONF_HOST):
            if not _is_valid_ssdp_lan_ip(gateway.address) or not _ssdp_location_matches_host(
                location_to_check, gateway.address
            ):
                LOGGER.warning(
                    "Ignoring SSDP host update for %s to %s (invalid LAN IP or location mismatch)",
                    gateway.unique_id,
                    gateway.address,
                )
                return None
            updates[CONF_HOST] = gateway.address
            if gateway.ssdp_location:
                updates[CONF_SSDP_LOCATION] = gateway.ssdp_location
        if gateway.friendly_name and not data.get(CONF_FRIENDLY_NAME):
            updates[CONF_FRIENDLY_NAME] = gateway.friendly_name
        if gateway.udn and not data.get(CONF_UDN):
            updates[CONF_UDN] = gateway.udn
        if not _no_stored_firmware(gateway.firmware) and _no_stored_firmware(data.get(CONF_FIRMWARE)):
            updates[CONF_FIRMWARE] = gateway.firmware
        return updates

    async def async_step_discovery_confirm(self, user_input=None):  # type: ignore
        """Handle user confirmation of discovered gateway."""
        if user_input is not None:
            if self.gateway_handler.port is None:
                return await self.async_step_port()  # type: ignore
            return await self.async_step_test_connection()

        self._set_confirm_only()  # type: ignore[attr-defined]
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="discovery_confirm",
            description_placeholders={
                CONF_HOST: self.gateway_handler.address,
                CONF_NAME: self.gateway_handler.model_name or "MyHOME Gateway",
            },
        )

    def _resolve_reconfigure_entry(self) -> MyHOMEConfigEntry | None:
        """Return the config entry targeted by the active reconfigure flow."""
        try:
            raw: typing.Any = (
                self._get_reconfigure_entry()
                if hasattr(self, "_get_reconfigure_entry")
                else self.hass.config_entries.async_get_entry(
                    self.context.get("entry_id")  # type: ignore[attr-defined]
                )
            )
            entry: MyHOMEConfigEntry | None = raw
            return entry
        except Exception:
            return None

    async def async_step_reconfigure(
        self, user_input: dict[str, typing.Any] | None = None
    ) -> typing.Any:
        """Handle reconfiguration of the gateway connection."""
        errors = {}
        entry = self._resolve_reconfigure_entry()

        if entry is None:
            return self.async_abort(reason="unknown")  # type: ignore[attr-defined]

        if CONF_SERIAL_PORT in entry.data:
            return await self.async_step_reconfigure_serial(user_input)

        has_stored_password = bool(entry.data.get(CONF_PASSWORD))

        if user_input is not None:
            address = str(user_input.get(CONF_HOST, "")).strip()
            try:
                address = str(ipaddress.IPv4Address(address))
            except ipaddress.AddressValueError:
                errors[CONF_HOST] = "invalid_ip"

            port = user_input.get(CONF_PORT, 20000)
            try:
                port = int(port)
                if not (1 <= port <= 65535):
                    errors[CONF_PORT] = "invalid_port"
            except (ValueError, TypeError):
                errors[CONF_PORT] = "invalid_port"

            submitted_password = user_input.get(CONF_PASSWORD)
            clear_password = bool(user_input.get(CONF_CLEAR_PASSWORD, False))
            if clear_password and submitted_password:
                errors[CONF_PASSWORD] = "password_and_clear_conflict"

            if not errors:
                new_data = {**entry.data}
                new_data[CONF_HOST] = address
                new_data[CONF_PORT] = port
                if clear_password:
                    new_data[CONF_PASSWORD] = None
                elif submitted_password:
                    new_data[CONF_PASSWORD] = submitted_password
                if not gateway_remote_blocked_whos(
                    new_data.get(CONF_NAME),
                    new_data.get(CONF_HOST),
                    new_data.get(CONF_FIRMWARE),
                ):
                    async_delete_unsupported_gateway_issue(self.hass, entry.entry_id)
                return self.async_update_reload_and_abort(  # type: ignore[attr-defined]
                    entry,
                    data=new_data,
                    reason="reconfigure_successful",
                )

        submitted = user_input if (errors and user_input is not None) else None
        schema_dict: dict[typing.Any, typing.Any] = {
            Required(
                CONF_HOST,
                default=(
                    submitted.get(CONF_HOST, "")
                    if submitted is not None
                    else entry.data.get(CONF_HOST, "")
                ),
            ): str,
            Required(
                CONF_PORT,
                default=(
                    submitted.get(CONF_PORT, 20000)
                    if submitted is not None
                    else entry.data.get(CONF_PORT, 20000)
                ),
            ): All(Coerce(int), Range(min=1, max=65535)),
            vol.Optional(CONF_PASSWORD): vol.Maybe(_PASSWORD_SELECTOR),
        }
        if has_stored_password:
            schema_dict[
                vol.Optional(
                    CONF_CLEAR_PASSWORD,
                    description={
                        "suggested_value": (
                            bool(submitted.get(CONF_CLEAR_PASSWORD, False))
                            if submitted is not None
                            else False
                        )
                    },
                    default=False,
                )
            ] = selector.BooleanSelector()
        schema = flow_schema(schema_dict)

        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                CONF_NAME: entry.data.get(CONF_NAME, "Gateway"),
            },
        )

    async def async_step_reconfigure_serial(
        self,
        user_input: dict[str, typing.Any] | None = None,
    ) -> typing.Any:
        """Handle reconfiguration of a USB / Serial OpenZigBee gateway."""
        from . import (  # frenck-ignore: FRENCK-STY-04 - circular import with config_flow
            config_flow as _cf,
        )

        entry = self._resolve_reconfigure_entry()
        if entry is None:
            return self.async_abort(reason="unknown")  # type: ignore[attr-defined]

        errors: dict[str, str] = {}
        current_port = str(entry.data.get(CONF_SERIAL_PORT, "")).strip()

        if user_input is not None:
            raw_port = str(user_input.get(CONF_SERIAL_PORT, "")).strip()
            if not raw_port:
                errors[CONF_SERIAL_PORT] = "cannot_connect"
            else:
                new_port = await _cf._async_resolve_serial_by_id(self.hass, raw_port)
                same_port = await _cf._async_ports_match(
                    self.hass, current_port, new_port
                )
                if same_port and entry.state is ConfigEntryState.LOADED:
                    return self.async_update_reload_and_abort(  # type: ignore[attr-defined]
                        entry,
                        data={**entry.data, CONF_SERIAL_PORT: new_port},
                        reason="reconfigure_successful",
                    )

                baudrate = int(entry.data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE))
                eui64, firmware, err_key = await _cf._async_probe_zigbee_serial(
                    self.hass, new_port, baudrate
                )
                if err_key is not None or eui64 is None:
                    errors[CONF_SERIAL_PORT] = err_key or "cannot_connect"
                elif entry.unique_id and eui64 != str(entry.unique_id).lower():
                    errors[CONF_SERIAL_PORT] = "different_device"
                else:
                    new_data = {**entry.data, CONF_SERIAL_PORT: new_port}
                    if firmware:
                        new_data[CONF_FIRMWARE] = firmware
                    return self.async_update_reload_and_abort(  # type: ignore[attr-defined]
                        entry,
                        data=new_data,
                        reason="reconfigure_successful",
                    )

        port_options = await _cf._async_list_serial_options(self.hass)
        if current_port and not any(opt["value"] == current_port for opt in port_options):
            port_options.insert(
                0, selector.SelectOptionDict(value=current_port, label=current_port)
            )
        suggested_port = (
            str(user_input.get(CONF_SERIAL_PORT, "")).strip()
            if user_input is not None
            else current_port
        )
        schema = flow_schema(
            {
                Required(
                    CONF_SERIAL_PORT,
                    description={"suggested_value": suggested_port},
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=port_options,
                        custom_value=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="reconfigure_serial",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "name": entry.data.get(CONF_NAME, "Gateway"),
            },
        )

    async def async_step_reauth(
        self, config: dict[str, typing.Any] | None = None
    ) -> typing.Any:
        """Perform reauth upon an authentication error."""
        from . import config_flow as _cf

        entry = self.hass.config_entries.async_get_entry(
            self.context.get("entry_id")  # type: ignore[attr-defined]
        )
        if entry is None and config and CONF_MAC in config:
            entry = self.hass.config_entries.async_entry_for_domain_unique_id(
                DOMAIN, config[CONF_MAC]
            )
        self._existing_entry = entry
        self._auth_refused_session = getattr(
            getattr(getattr(entry, "runtime_data", None), "gateway", None),
            "_auth_refused_session",
            None,
        )

        mac = entry.unique_id if entry else (config.get(CONF_MAC) if config else None)
        if mac:
            await self.async_set_unique_id(mac)  # type: ignore[attr-defined]

        if self._existing_entry:
            tmp_handler = _cf.MyHOMEGatewayHandler(
                hass=self.hass, config_entry=self._existing_entry
            )
            if tmp_handler.zigbee_inventory is not None:
                tmp_handler.zigbee_inventory.cancel()
            self.gateway_handler = tmp_handler.gateway
        elif config:
            self.gateway_handler = _cf.OWNGateway(config)

        model_val = getattr(self.gateway_handler, "model_name", None) or getattr(
            self.gateway_handler, "model", "Gateway"
        )
        self.context.update(  # type: ignore[attr-defined]
            {
                CONF_HOST: self.gateway_handler.host,
                CONF_NAME: model_val,
                CONF_MAC: self.gateway_handler.serial,
                "title_placeholders": {
                    CONF_HOST: self.gateway_handler.host,
                    CONF_NAME: model_val,
                    CONF_MAC: self.gateway_handler.serial,
                },
            }
        )

        return await self.async_step_password(
            errors={CONF_OWN_PASSWORD: "password_error"}
        )  # type: ignore

    async def async_step_test_connection(  # pylint: disable=unused-argument
        self, user_input: typing.Any = None, errors: typing.Any = None
    ) -> typing.Any:
        """Testing connection to the OWN Gateway."""
        from . import config_flow as _cf

        if errors is None:
            errors = {}

        password_submitted = self._password_step_submitted
        self._password_step_submitted = False

        gateway = self.gateway_handler
        assert gateway is not None

        if self._existing_entry:
            # SSDP may have updated CONF_HOST with reload_on_update=False while the
            # reauth prompt was open; test against the latest address, not the snapshot.
            current_entry = (
                self.hass.config_entries.async_get_entry(self._existing_entry.entry_id)
                or self._existing_entry
            )
            self._existing_entry = current_entry
            latest_host = current_entry.data.get(CONF_HOST)
            if latest_host and latest_host != gateway.address:
                gateway.address = latest_host

        self._update_flow_context(gateway)

        monitor_open_no_challenge = False

        async def _run_test_connection() -> dict[str, typing.Any]:
            nonlocal monitor_open_no_challenge
            monitor_open_no_challenge = False
            try:
                session = _cf.OWNSession(gateway=gateway, logger=LOGGER)
                saw_frames: list[str] = []
                orig_read_frame = getattr(session, "_read_frame", None)
                if isinstance(session, _cf.OWNSession) and callable(orig_read_frame):

                    async def _tracked_read_frame(timeout: float | None = None) -> str:
                        frame = str(await orig_read_frame(timeout))
                        saw_frames.append(frame)
                        return frame

                    setattr(session, "_read_frame", _tracked_read_frame)
                res: typing.Any = await session.test_connection()
                if isinstance(res, dict):
                    if res.get("Success") and saw_frames:
                        monitor_open_no_challenge = not any(
                            OWNSignaling(f).is_sha() or OWNSignaling(f).is_nonce()
                            for f in saw_frames
                        )
                    return res
                return {"Success": False, "Message": "cannot_connect"}
            except (OSError, TimeoutError, ConnectionError) as exc:
                LOGGER.warning(
                    "Gateway %s (%s:%s) test connection encountered a communication error: %s",
                    gateway.model_name,
                    gateway.address,
                    gateway.port,
                    exc,
                )
                return {"Success": False, "Message": "connection_error"}
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.exception(
                    "Gateway %s (%s:%s) test connection encountered an unexpected error: %s",
                    gateway.model_name,
                    gateway.address,
                    gateway.port,
                    exc,
                )
                return {"Success": False, "Message": "cannot_connect"}

        test_result = await _run_test_connection()

        if (
            not test_result.get("Success")
            and test_result.get("Message") == "connection_closed"
        ):
            LOGGER.warning(
                "Gateway %s (%s:%s) test connection closed by gateway; retrying once after %ss pause",
                gateway.model_name,
                gateway.address,
                gateway.port,
                _cf.TEST_CONNECTION_RETRY_DELAY,
            )
            await _cf.asyncio.sleep(_cf.TEST_CONNECTION_RETRY_DELAY)
            test_result = await _run_test_connection()

        if test_result.get("Success") and self._existing_entry:
            refused_session = (
                getattr(
                    getattr(getattr(self._existing_entry, "runtime_data", None), "gateway", None),
                    "_auth_refused_session",
                    None,
                )
                or self._auth_refused_session
            )
            if refused_session == "command" or monitor_open_no_challenge:
                # Split authentication: monitor session (*99*1##) can be open while
                # the command session (*99*0##) requires the password. Verify the
                # command session with test_connection() (not connect(), which
                # retries 4 x 60 s on HMAC lockout and hides password_retry behind
                # cannot_connect), with the same single retry on connection_closed
                # used above for single-slot gateways (e.g. MH201).
                async def _run_cmd_test() -> typing.Any:
                    cmd_session = OWNCommandSession(gateway=gateway, logger=LOGGER)
                    try:
                        return await cmd_session.test_connection()
                    except Exception:  # pylint: disable=broad-except
                        return {"Success": False, "Message": "cannot_connect"}
                    finally:
                        try:
                            await cmd_session.close()
                        except Exception:  # pylint: disable=broad-except
                            pass

                cmd_res: typing.Any = await _run_cmd_test()
                if (
                    isinstance(cmd_res, dict)
                    and not cmd_res.get("Success")
                    and cmd_res.get("Message") == "connection_closed"
                ):
                    LOGGER.warning(
                        "Gateway %s (%s:%s) command test connection closed by gateway; "
                        "retrying once after %ss pause",
                        gateway.model_name,
                        gateway.address,
                        gateway.port,
                        _cf.TEST_CONNECTION_RETRY_DELAY,
                    )
                    await _cf.asyncio.sleep(_cf.TEST_CONNECTION_RETRY_DELAY)
                    cmd_res = await _run_cmd_test()
                if not isinstance(cmd_res, dict) or not cmd_res.get("Success"):
                    test_result = (
                        cmd_res
                        if isinstance(cmd_res, dict)
                        else {"Success": False, "Message": "cannot_connect"}
                    )

        if test_result.get("Success"):
            if self._existing_entry:
                new_data = dict(self._existing_entry.data)
                new_data[CONF_PASSWORD] = gateway.password
                return self.async_update_reload_and_abort(  # type: ignore[attr-defined]
                    self._existing_entry,
                    data=new_data,
                    reason="reauth_successful",
                )

            model_source: str | None = None
            if getattr(self, "_identify_after_auth", False):
                model_source = await self._async_apply_gateway_identity(gateway)
                if model_source is None and not getattr(self, "_command_password_asked", False):
                    # Split authentication: the monitor session is open, the command
                    # session is password-protected. Ask once (the command workers need
                    # it); a second refusal, e.g. after a blank password, is not asked again.
                    self._command_password_asked = True
                    LOGGER.debug(
                        "Gateway %s (%s:%s) accepts the monitor session without a password "
                        "but protects the command session; asking for it",
                        gateway.model_name,
                        gateway.address,
                        gateway.port,
                    )
                    return await self.async_step_password()  # type: ignore
                self._identify_after_auth = False
                # The MAC and model may have changed: the flow title must say so
                self._update_flow_context(gateway)
                # The manual step left the unique_id to this point: the MAC the gateway
                # reports, or the typed one, decides whether this gateway already exists.
                await self.async_set_unique_id(dr.format_mac(gateway.serial), raise_on_progress=False)  # type: ignore[attr-defined]
                self._abort_if_unique_id_configured()  # type: ignore[attr-defined]

            _new_entry_data = {
                CONF_ID: dr.format_mac(gateway.serial),
                CONF_HOST: gateway.address,
                CONF_PORT: gateway.port,
                CONF_PASSWORD: gateway.password,
                CONF_SSDP_LOCATION: gateway.ssdp_location,
                CONF_SSDP_ST: gateway.ssdp_st,
                CONF_DEVICE_TYPE: gateway.device_type,
                CONF_FRIENDLY_NAME: gateway.friendly_name,
                CONF_MANUFACTURER: gateway.manufacturer,
                CONF_MANUFACTURER_URL: gateway.manufacturer_url,
                CONF_NAME: gateway.model_name,
                CONF_FIRMWARE: (
                    None
                    if _no_stored_firmware(gateway.model_number)
                    else str(gateway.model_number).strip()
                ),
                CONF_MAC: dr.format_mac(gateway.serial),
                CONF_UDN: gateway.udn,
            }
            if model_source:
                _new_entry_data["model_source"] = model_source
            _new_entry_options = {
                CONF_WORKER_COUNT: command_session_default(gateway.model_name),
            }

            blocked_whos = gateway_remote_blocked_whos(
                gateway.model_name,
                gateway.address,
                (
                    None
                    if _no_stored_firmware(gateway.firmware)
                    else str(gateway.firmware).strip()
                ),
                profile=getattr(gateway, "profile", None),
            )
            if blocked_whos:
                LOGGER.warning(
                    "Recognized %s at %s:%s, which blocks remote LAN OpenWebNet subsystems (%s); "
                    "showing unsupported-gateway warning in config flow",
                    gateway.model_name,
                    gateway.address,
                    gateway.port,
                    ", ".join(str(w) for w in blocked_whos),
                )
                self._pending_entry = (
                    f"{gateway.model_name} Gateway",
                    _new_entry_data,
                    _new_entry_options,
                )
                return await self.async_step_unsupported_gateway()

            if self._bus_primaries():  # type: ignore[attr-defined]
                self._pending_entry = (
                    f"{gateway.model_name} Gateway",
                    _new_entry_data,
                    _new_entry_options,
                )
                return await self.async_step_bus_topology()  # type: ignore[attr-defined]

            return self.async_create_entry(  # type: ignore[attr-defined]
                title=f"{gateway.model_name} Gateway",
                data=_new_entry_data,
                options=_new_entry_options,
            )
        else:
            msg = test_result.get("Message")
            # password_required is the normal first answer of a password-protected gateway.
            (LOGGER.debug if msg == "password_required" else LOGGER.warning)(
                "Gateway %s (%s:%s) test connection failed: %s",
                gateway.model_name,
                gateway.address,
                gateway.port,
                msg,
            )
            if msg == "password_required":
                if password_submitted:
                    errors[CONF_OWN_PASSWORD] = "password_required"
                    return await self.async_step_password(errors=errors)  # type: ignore[no-untyped-call]
                return await self.async_step_password()  # type: ignore
            elif msg in ("password_error", "password_retry"):
                errors[CONF_OWN_PASSWORD] = msg
                return await self.async_step_password(errors=errors)  # type: ignore
            else:
                abort_reason = (
                    msg
                    if msg in _cf.TEST_CONNECTION_ABORT_REASONS
                    else "cannot_connect"
                )
                return self.async_abort(reason=abort_reason)  # type: ignore[attr-defined]

    def _update_flow_context(self, gateway: typing.Any) -> None:
        """Keep the flow context and its title placeholders in step with the gateway's MAC and model."""
        self.context.update(  # type: ignore[attr-defined]
            {
                CONF_HOST: gateway.host,
                CONF_NAME: gateway.model_name,
                CONF_MAC: gateway.serial,
                "title_placeholders": {
                    CONF_HOST: str(gateway.host or ""),
                    CONF_NAME: str(gateway.model_name or ""),
                    CONF_MAC: str(gateway.serial or ""),
                },
            }
        )

    async def _async_apply_gateway_identity(self, gateway: typing.Any) -> str | None:
        """Correct the MAC and model typed in the manual step from what the gateway reports.

        The caller sets the unique_id from the final MAC afterwards. The model follows
        ``resolve_gateway_identity``, the same verdict the runtime reaches: a brand
        variant of the reported model is kept, an uncertain WHO=13 code may label a
        ``Generic`` entry but never overrides a chosen model, a certain code corrects
        it. Returns the source the model rests on, for the entry's ``model_source``, or
        ``None`` when the command session wants a password the monitor session did not.
        """
        from . import config_flow as _cf

        mac, code13, code, password_required, firmware = GatewayIdentity(*await _cf.identify_gateway(gateway))
        if password_required and not gateway.password:
            return None
        if isinstance(firmware, str) and not _no_stored_firmware(firmware):
            gateway.firmware = firmware.strip()
            gateway.profile = _profile_for_model(gateway.model_name, gateway.firmware)
        # A refusal after a password was given is a refusal, not a question: nothing reported
        reported_mac = validated_reported_mac(mac)
        if mac and not reported_mac:
            LOGGER.debug(
                "Gateway at %s reports the MAC %r, which names no interface; keeping the entered %s",
                gateway.address,
                mac,
                gateway.serial,
            )
        if reported_mac and reported_mac != dr.format_mac(str(gateway.serial)):
            LOGGER.info(
                "Gateway at %s reports MAC %s; using it instead of the entered %s",
                gateway.address,
                reported_mac,
                gateway.serial,
            )
            gateway.serial = reported_mac
        configured = str(gateway.model_name or "").strip()
        resolution = resolve_gateway_identity(
            GatewayIdentityEvidence(
                manual=None if configured.lower() in UNTRUSTED_MODEL_LABELS else configured,
                who13_code=code13,
                who1013_code=code,
            )
        )
        model = resolution.model
        if model and model != configured:
            reading = resolution.corrected_reading or _inband_reading(code13, code)
            LOGGER.info(
                "Gateway at %s reports %s; using it instead of the selected model %s",
                gateway.address,
                reading.describe(),
                configured,
            )
            gateway.model_name = gateway.model = model
            # The same helper as the runtime, so SSDP spellings and firmware gates map the same way.
            gateway.profile = _profile_for_model(model, gateway.firmware)
            gateway._log_id = f"[{model} gateway - {gateway.host}]"  # pylint: disable=protected-access
        return resolution.source

    async def async_step_unsupported_gateway(
        self, user_input: dict[str, typing.Any] | None = None
    ) -> typing.Any:
        """Warn when the recognized gateway blocks remote LAN OpenWebNet traffic (e.g. F460)."""
        assert self._pending_entry is not None
        _title, data, _options = self._pending_entry
        model = str(data.get(CONF_NAME) or "Gateway")
        host = str(data.get(CONF_HOST) or "")
        raw_firmware = data.get(CONF_FIRMWARE)
        if _no_stored_firmware(raw_firmware):
            raw_firmware = getattr(self.gateway_handler, "firmware", None)
        firmware = "" if _no_stored_firmware(raw_firmware) else str(raw_firmware).strip()
        blocked_whos = gateway_remote_blocked_whos(
            model,
            host,
            firmware or None,
            profile=getattr(self.gateway_handler, "profile", None),
        )
        return self.async_show_menu(  # type: ignore[attr-defined]
            step_id="unsupported_gateway",
            menu_options=[
                "cancel_unsupported_gateway",
                "confirm_unsupported_gateway",
            ],
            description_placeholders={
                "host": host,
                "name": model,
                "firmware_info": f" (firmware {firmware})" if firmware else "",
                "blocked_whos": ", ".join(str(w) for w in blocked_whos),
            },
        )

    async def async_step_cancel_unsupported_gateway(
        self, user_input: dict[str, typing.Any] | None = None
    ) -> typing.Any:
        """Abort setup when the user cancels after the unsupported-gateway warning."""
        assert self._pending_entry is not None
        _title, data, _options = self._pending_entry
        model = str(data.get(CONF_NAME) or "Gateway")
        self._pending_entry = None
        return self.async_abort(  # type: ignore[attr-defined]
            reason="unsupported_gateway",
            description_placeholders={"name": model},
        )

    async def async_step_confirm_unsupported_gateway(
        self, user_input: dict[str, typing.Any] | None = None
    ) -> typing.Any:
        """Continue setup after the user explicitly acknowledges the unsupported-gateway warning."""
        assert self._pending_entry is not None
        title, data, options = self._pending_entry
        if self._bus_primaries():  # type: ignore[attr-defined]
            return await self.async_step_bus_topology()  # type: ignore[attr-defined]
        self._pending_entry = None
        return self.async_create_entry(  # type: ignore[attr-defined]
            title=title,
            data=data,
            options=options,
        )

    async def async_step_port(self, user_input=None, errors=None):  # type: ignore
        """Port information for the gateway is missing."""
        if errors is None:
            errors = {}

        if user_input is not None:
            if 1 <= int(user_input[CONF_PORT]) <= 65535:
                self.gateway_handler.port = int(user_input[CONF_PORT])
                return await self.async_step_test_connection()
            errors["port"] = "invalid_port"

        suggested_port = (
            user_input.get(CONF_PORT, 20000)
            if errors and user_input is not None
            else 20000
        )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="port",
            data_schema=flow_schema(
                {
                    Required(
                        CONF_PORT, description={"suggested_value": suggested_port}
                    ): int,
                }
            ),
            description_placeholders={
                CONF_HOST: self.context[CONF_HOST],  # type: ignore[attr-defined]
                CONF_NAME: self.context[CONF_NAME],  # type: ignore[attr-defined]
                CONF_MAC: self.context[CONF_MAC],  # type: ignore[attr-defined]
            },
            errors=errors,
        )

    async def async_step_password(self, user_input=None, errors=None):  # type: ignore
        """Password is required to connect the gateway."""
        if errors is None:
            errors = {}

        if user_input is not None:
            self.gateway_handler.password = str(user_input.get(CONF_OWN_PASSWORD) or "")
            self._password_step_submitted = True
            return await self.async_step_test_connection()

        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="password",
            data_schema=flow_schema(
                {
                    vol.Optional(CONF_OWN_PASSWORD): vol.Maybe(_PASSWORD_SELECTOR),
                }
            ),
            description_placeholders={
                CONF_HOST: self.context[CONF_HOST],  # type: ignore[attr-defined]
                CONF_NAME: self.context[CONF_NAME],  # type: ignore[attr-defined]
                CONF_MAC: self.context[CONF_MAC],  # type: ignore[attr-defined]
            },
            errors=errors,
        )
