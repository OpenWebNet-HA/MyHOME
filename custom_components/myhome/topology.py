"""Shared-bus topology of the configured gateways (#453).

Read straight from the config entries, not from loaded handlers, so the answers
do not depend on the order in which the gateways were set up.
"""
from __future__ import annotations

import collections
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.core import HomeAssistant, callback

from .const import (
    CONF_BUS_TOPOLOGY,
    CONF_DELEGATED_WHOS,
    CONF_FIRMWARE,
    CONF_GATEWAY_ROLE,
    CONF_PRIMARY_GATEWAY,
    CONF_SERIAL_PORT,
    DOMAIN,
    LOGGER,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    SHARED_BUS_EVIDENCE_COUNT,
    SHARED_BUS_EVIDENCE_WINDOW_S,
    SHARED_BUS_TX_ECHO_S,
    TOPOLOGY_SHARED,
    TOPOLOGY_STANDALONE,
    normalize_gateway_mac,
)

if TYPE_CHECKING:
    from OWNd.message import OWNCommand

    from .actuator_lock import ActuatorLockManager
    from .device_health import DeviceHealth
    from .gateway import MyHOMEGatewayHandler

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecommendedTopology:
    """Optimal shared-bus configuration inferred from hardware capabilities."""

    primary_mac: str
    secondary_mac: str
    role: str  # ROLE_SECONDARY or ROLE_STANDBY
    delegated_whos: set[int]
    rationale: str
    capability_delta: set[int] = field(default_factory=set)
    audio_coupled: bool = False


def entry_model(entry: Any) -> str | None:
    """The configured model name of a gateway entry."""
    for source in (getattr(entry, "data", None), getattr(entry, "options", None)):
        if isinstance(source, Mapping) and source.get(CONF_NAME):
            return str(source[CONF_NAME])
    title = getattr(entry, "title", "") or ""
    return title.split(" Gateway")[0].strip() if " Gateway" in title else (title or None)


def entry_firmware(entry: Any) -> str | None:
    """The configured firmware version of a gateway entry."""
    for source in (getattr(entry, "data", None), getattr(entry, "options", None)):
        if isinstance(source, Mapping) and source.get(CONF_FIRMWARE):
            return str(source[CONF_FIRMWARE])
    return None


def gateway_tier(model: str | None) -> int:
    """Return performance tier for a gateway model (1 = Linux fast, 2 = Modern scenario/Touch, 3 = Legacy).

    ``F460`` is intentionally kept in Tier 3 (not Tier 1): although it ships the same
    AArch64 binary as ``F461``, stock ``fw 2.0.12`` ``cfg/openserver`` sets
    ``BlockWho=0,1,2,9,4,14,15,18,22,29`` for all non-loopback LAN TCP clients, so it
    must never win Primary election over a working gateway on a shared bus.
    """
    from .gateway import _resolve_model_key

    key = _resolve_model_key(model)
    if key in ("F454", "F455", "F459", "F461", "MYHOMESERVER1"):
        return 1
    if key in ("3488", "MH201", "MH202", "H4890"):
        return 2
    return 3


#: Door entry (WHO 6) and video door entry / intercom (WHO 8): the subsystems whose support
#: depends on the gateway's firmware routing them to ``bt_vct``.
DOOR_ENTRY_WHOS: tuple[int, ...] = (6, 8)
#: Dedicated A/V gateways that route WHO 6 and relay WHO 8 calls on monitor sessions: ``F453AV``
#: ``030014`` ``stack_open.xml:104-113`` routes ``<chi>6.7</chi>`` to ``bt_vct`` (inbound WHO 8
#: commands are NACKed by ``openserver``, while monitor WHO 8 call notifications are emitted) and
#: ``bt_audiovideo``; ``F452`` / ``F452V`` are listed by product line.
DOOR_ENTRY_AV_MODELS: frozenset[str] = frozenset({"F452", "F452V", "F453AV"})
#: A/V gateways that route WHO 8 but not WHO 6: the F454 ``020051`` ``stack_open.xml`` gives
#: ``bt_vct`` ``<chi>8</chi>`` and no program ``6``; the F459 ``020105`` ships the same
#: ``bt_vct`` routing; and the 3488 HOMETOUCH ``030205`` ``bt_vct`` routes WHO 8 monitor events
#: only (``HlsNeeded=8`` NACKs inbound ``*8*...##`` command TX, matching ``F453AV``;
#: ``own-firmware-oracle/findings/3488/README.md``). They hear doorbells but NACK ``*6*10*WHERE##``.
DOOR_ENTRY_WHO8_ONLY_MODELS: frozenset[str] = frozenset({"3488", "F454", "F459"})
#: Single-bus legacy ``bt_vct`` gateways that route ``<chi>6.7</chi>`` (bidirectional WHO 6)
#: and emit WHO 8 incoming calls (``*8*1#...##``, ``*8*9#...##``) on the event session when
#: the door-entry riser reaches their bus (e.g. through an ``F422``). Binary-verified across
#: all five firmware images: ``H4684`` ``020054`` (Gen 1a), ``MH200`` ``020102`` (Gen 1a),
#: ``F453`` ``010100`` (Gen 1b), ``MH200N`` ``010108`` (Gen 1b), and ``MH202`` ``010024``
#: (Gen 1b). Captures: ``mh202_sound_intercom_ducking`` (MH202), ``issue_667`` (MH200), and
#: ``issue_466`` (H/L4684).
DOOR_ENTRY_MH_BRIDGE_AV_MODELS: frozenset[str] = frozenset(
    {"F453", "H4684", "MH200", "MH200N", "MH202"}
)
#: Gateways that accept WHO 6 without WHO 8: bare-metal ``L4686SDK`` ``012001`` (binary-verified
#: native WHO 6 TX/RX, zero WHO 8; note ``WHAT 10/11/12`` returns a synchronous NACK followed by
#: async bus-completion ACK at ``0xCEB4``/``0xD56E``) and ``H4890`` (unmeasured firmware, kept
#: permissive so locks raise no false warning).
DOOR_ENTRY_WHO6_ONLY_MODELS: frozenset[str] = frozenset({"H4890", "L4686SDK"})
#: Gateways that cannot delegate WHO 6 or WHO 8: ``F450`` ``020010``, ``F460`` ``020012``,
#: ``F461`` ``020011``, ``MyHomeServer1`` ``028206``, and bare-metal ``MH201`` ``030644``
#: have zero WHO 6 / WHO 8 handlers; bare-metal ``F455`` ``010102`` omits WHO 8 and its
#: WHO 6 TX handler (``0x08021ca0``) returns ``r4=0xFF`` (NACK) on ``WHAT 10/11/12`` even
#: after queuing the SCS frame.
DOOR_ENTRY_UNSUPPORTED_MODELS: frozenset[str] = frozenset(
    {"F450", "F455", "F460", "F461", "MH201", "MYHOMESERVER1"}
)
#: Subsystems eligible for shared-bus delegation.
DELEGATABLE_WHOS: tuple[int, ...] = (1, 2, 4, 5, 6, 8, 9, 14, 15, 16, 18, 22, 25)


def defined_callable(obj: Any, *attrs: str) -> Callable[..., Any] | None:
    """Return the first callable attribute explicitly defined on ``obj`` or its class.

    Unlike bare ``getattr()``, this skips attributes synthesized on demand via
    dynamic ``__getattr__`` proxies, keeping directional TX/RX fallback checks
    symmetric across real handlers, profiles, and test doubles.
    """
    if obj is None:
        return None
    obj_dict = getattr(obj, "__dict__", ())
    obj_type = type(obj)
    for attr in attrs:
        if hasattr(obj_type, attr) or attr in obj_dict:
            cand: object = getattr(obj, attr, None)
            if callable(cand):
                return cand
    return None


def effective_peer_profile(peer: Any) -> Any:
    """Return ``peer``'s effective OWNd profile without mutating ``peer.gateway.profile``."""
    fn = defined_callable(peer, "_effective_profile")
    if fn is not None:
        return fn()
    return getattr(getattr(peer, "gateway", None), "profile", None)


def _profile_and_model(model: str | None, firmware: str | None = None) -> tuple[Any, str]:
    """Return ``(profile, canonical_model_name)`` for ``model``."""
    import OWNd.profiles as _ownd_profiles

    from .gateway import _ZONE_REQUEST_MODELS, _profile_for_model, _resolve_model_key

    raw = model or ""
    profile = _profile_for_model(raw, firmware, lookup=_ownd_profiles.get_gateway_profile)
    if isinstance(profile, _ownd_profiles.GenericGatewayProfile) and raw:
        resolved = _resolve_model_key(raw, profile=profile)
        if resolved in _ZONE_REQUEST_MODELS:
            profile = _profile_for_model(
                resolved, firmware, lookup=_ownd_profiles.get_gateway_profile
            )
            model_name = str(getattr(profile, "model_name", "") or "").upper()
            if isinstance(profile, _ownd_profiles.GenericGatewayProfile):
                model_name = resolved
            return profile, model_name
    model_name = str(getattr(profile, "model_name", "") or "").upper()
    return profile, model_name


def gateway_supported_whos(model: str | None, firmware: str | None = None) -> set[int]:
    """Retrieve intrinsic supported WHO set from OWNd profile for topology inference.

    Uses ``supports_who_tx(w, remote=True)`` when provided by OWNd so non-loopback
    ``BlockWho`` subsystems (e.g. ``F460`` ``fw 2.0.12``) and RX-only command
    subsystems (e.g. ``MH201`` WHO 15, ``H4684`` WHO 9) are excluded from Primary
    coverage and delegated to capable peers, while ``DOOR_ENTRY_AV_MODELS`` /
    ``DOOR_ENTRY_WHO8_ONLY_MODELS`` still advertise WHO 8 for RX doorbell delegation.
    """
    whos: set[int] = set()
    norm = (model or "").strip().upper()
    model_name = ""
    try:
        profile, model_name = _profile_and_model(model, firmware)
        supports_tx = defined_callable(profile, "supports_who_tx")
        supports = defined_callable(profile, "supports_who")
        for w in getattr(profile, "supported_who", None) or ():
            who_int = int(w)
            if supports_tx is not None:
                try:
                    ok = bool(supports_tx(who_int, remote=True))
                except TypeError:
                    ok = bool(supports_tx(who_int))
            elif supports is not None:
                ok = bool(supports(who_int))
            else:
                ok = True
            if ok:
                whos.add(who_int)
        if model_name in DOOR_ENTRY_AV_MODELS:
            whos |= {6, 8}
        elif model_name in DOOR_ENTRY_WHO8_ONLY_MODELS:
            whos = (whos - {6}) | {8}
        elif model_name in DOOR_ENTRY_MH_BRIDGE_AV_MODELS or model_name in DOOR_ENTRY_WHO6_ONLY_MODELS:
            whos -= {6, 8}
    except ImportError:
        # A missing OWNd or gateway symbol is an installation defect, not a
        # profile without WHOs: an empty set here hides it behind unrelated
        # failures (every gateway "supports nothing").
        raise
    except Exception as err:  # noqa: BLE001 - a profile lookup error degrades to "no WHOs"
        LOGGER.debug("No WHO set from the OWNd profile for %r: %s", model, err)
        model_name = ""
    # Model-specific hardware capability constraints:
    # MyHomeServer1 omits WHO 16 (bt_difson), burglar alarm (WHO 5), and door entry (WHO 6/8);
    # WHO 22 (bt_multi) is supported (cfg/openserver:32-38 client_06=bt_multi, live who22_myhomeserver1_f500_h4562).
    if model_name == "MYHOMESERVER1" or "MYHOMESERVER1" in norm:
        whos -= {5, 6, 8, 16}
    if model_name in DOOR_ENTRY_UNSUPPORTED_MODELS or any(k in norm for k in DOOR_ENTRY_UNSUPPORTED_MODELS):
        whos -= {6, 8}
    return {w for w in whos if w in DELEGATABLE_WHOS}


def gateway_delegatable_whos(model: str | None, firmware: str | None = None) -> set[int]:
    """Subsystems ``model`` can accept when explicitly delegated on a shared bus.

    Includes :func:`gateway_supported_whos` plus the door-entry WHOs that ``MH``
    gateways route to ``bt_vct`` when the door-entry riser reaches their bus,
    WHO 6 / 8 for un-identified ``Generic`` gateways (their other subsystems still
    come from the conservative profile), and WHO 14 (actuator lock) for models that
    accept outbound WHO 14 commands (omitted on ``F450`` / ``F455`` / ``L4686SDK``).
    """
    whos = set(gateway_supported_whos(model, firmware))
    norm = (model or "").strip().upper()
    profile_ok = False
    profile: Any = None
    try:
        import OWNd.profiles as _ownd_profiles

        profile, model_name = _profile_and_model(model, firmware)
        is_generic = isinstance(profile, _ownd_profiles.GenericGatewayProfile)
        profile_ok = True
    except Exception:
        model_name, is_generic = "", False
    if model_name in DOOR_ENTRY_MH_BRIDGE_AV_MODELS:
        whos |= {6, 8}
    elif model_name in DOOR_ENTRY_WHO6_ONLY_MODELS:
        whos.add(6)
    elif (
        is_generic
        and model_name not in DOOR_ENTRY_UNSUPPORTED_MODELS | DOOR_ENTRY_WHO8_ONLY_MODELS
        and not any(k in norm for k in DOOR_ENTRY_UNSUPPORTED_MODELS)
    ):
        whos |= set(DOOR_ENTRY_WHOS)
    if profile_ok:
        from .gateway import WHO14_COMMANDS_REFUSED, _resolve_model_key

        resolved_key = model_name or _resolve_model_key(model, profile=profile)
        if (
            getattr(profile, "address_family", None) != "zigbee"
            and resolved_key != "3578"
            and resolved_key not in WHO14_COMMANDS_REFUSED
            and not any(k in norm for k in WHO14_COMMANDS_REFUSED)
            and (({1, 2} & whos) or is_generic)
        ):
            whos.add(14)
    return whos


def peer_handles_who(peer: Any, who: int) -> bool:
    """Whether a delegated or standby peer can receive/handle ``who`` (RX/general).

    Door-entry WHOs need the peer's firmware to route them (an F454 takes WHO 8
    but NACKs WHO 6); WHO 14 requires the peer itself to accept outbound lock
    commands (F450 / F455 reject them before the bus) and not block WHO 14 over
    remote TCP (e.g. F460 ``BlockWho``); remote ``BlockWho`` gateways (``F460``
    over LAN) cannot observe blocked subsystems on monitor sessions either.
    """
    if who == 14:
        if getattr(peer, "is_zigbee_address_family", False) is True:
            return False
        peer_dict = getattr(peer, "__dict__", ())
        peer_type = type(peer)
        eff_fn = (
            getattr(peer, "_effective_profile", None)
            if (hasattr(peer_type, "_effective_profile") or "_effective_profile" in peer_dict)
            else None
        )
        if callable(eff_fn):
            profile = eff_fn()
        elif hasattr(peer_type, "gateway") or "gateway" in peer_dict:
            profile = getattr(getattr(peer, "gateway", None), "profile", None)
        elif hasattr(peer_type, "profile") or "profile" in peer_dict:
            profile = getattr(peer, "profile", None)
        else:
            profile = None
        if getattr(profile, "address_family", None) == "zigbee":
            return False
        remote_blocked = getattr(profile, "remote_blocked_who", ()) or ()
        if isinstance(remote_blocked, (tuple, list, set, frozenset)) and 14 in remote_blocked:
            remote_fn = (
                getattr(peer, "_is_remote_tcp", None)
                if (hasattr(peer_type, "_is_remote_tcp") or "_is_remote_tcp" in peer_dict)
                else None
            )
            if callable(remote_fn):
                if bool(remote_fn()):
                    return False
            else:
                for attr in ("_profile_supports_who", "profile_supports_who"):
                    if hasattr(peer_type, attr) or attr in peer_dict:
                        fn = getattr(peer, attr, None)
                        if callable(fn):
                            if not bool(fn(14)):
                                return False
                            break
        own_who14 = getattr(peer, "_own_supports_who14_commands", None)
        if own_who14 is not None:
            return bool(own_who14)
        sup = getattr(peer, "supports_who14_commands", None)
        return True if sup is None else bool(sup)
    if who not in DOOR_ENTRY_WHOS:
        profile = effective_peer_profile(peer)
        remote_blocked = getattr(profile, "remote_blocked_who", ()) or ()
        if isinstance(remote_blocked, (tuple, list, set, frozenset)) and who in remote_blocked:
            fn = defined_callable(peer, "_profile_supports_who", "profile_supports_who")
            return bool(fn(who)) if fn is not None else True
        return True
    fn = defined_callable(peer, "_profile_supports_who", "profile_supports_who")
    return bool(fn(who)) if fn is not None else True


def peer_handles_who_tx(peer: Any, who: int) -> bool:
    """Whether a delegated or standby peer can transmit standard commands for ``who``.

    Rejects RX-only subsystems (e.g. WHO 8 on ``HlsNeeded=8`` gateways such as
    ``3488``/``F453AV``, WHO 9 on ``H4684``, WHO 15 on ``MH201``), non-loopback
    ``BlockWho`` subsystems on ``F460``, and peers that cannot handle WHO 14.
    """
    if who == 14:
        return peer_handles_who(peer, 14)
    fn_tx = defined_callable(peer, "_profile_supports_who_tx", "profile_supports_who_tx")
    if fn_tx is not None:
        if who in DOOR_ENTRY_WHOS:
            return bool(fn_tx(who))
        profile = effective_peer_profile(peer)
        rx_only = getattr(profile, "rx_only_who", ()) or ()
        remote_blocked = getattr(profile, "remote_blocked_who", ()) or ()
        if (
            (isinstance(rx_only, (tuple, list, set, frozenset)) and who in rx_only)
            or (isinstance(remote_blocked, (tuple, list, set, frozenset)) and who in remote_blocked)
        ):
            return bool(fn_tx(who))
        return True
    return peer_handles_who(peer, who)


def _follower_delegation(pri_whos: set[int], sec_whos: set[int]) -> tuple[str, set[int], bool]:
    """Role, delegated WHOs and audio coupling of a follower next to a primary.

    The follower takes the subsystems the primary lacks; when that includes
    sound (WHO 16 or 22) it takes both, so audio stays on one gateway. When
    the primary already owns WHO 16 and the follower supports only WHO 22
    (not WHO 16), audio stays on the primary instead of splitting WHO 16 and
    WHO 22 across two gateways. With nothing to delegate it is a warm standby.
    """
    delta = sec_whos - pri_whos
    if 22 in delta and 16 in pri_whos and 16 not in sec_whos:
        delta.discard(22)
    audio_coupled = False
    if (22 in delta or 16 in delta) and (16 in sec_whos or 22 in sec_whos):
        for audio_who in (16, 22):
            if audio_who in sec_whos and audio_who not in delta:
                delta.add(audio_who)
                audio_coupled = True
    return (ROLE_STANDBY, set(), False) if not delta else (ROLE_SECONDARY, delta, audio_coupled)


def recommend_follower(primary: Any, follower: Any) -> tuple[str, set[int]]:
    """Role and delegated WHOs for ``follower`` joining the bus of an existing ``primary``.

    Unlike :func:`infer_shared_bus_topology` the primary is fixed: a gateway
    added next to one that already owns the bus's devices joins as its follower.
    """
    role, delegated, _ = _follower_delegation(
        gateway_supported_whos(entry_model(primary), entry_firmware(primary)),
        gateway_supported_whos(entry_model(follower), entry_firmware(follower)),
    )
    return role, delegated


def infer_shared_bus_topology(entry_a: Any, entry_b: Any) -> RecommendedTopology:
    """Infer optimal primary/secondary role and delegated WHOs for a gateway pair on a shared bus."""
    mac_a, mac_b = entry_mac(entry_a) or "", entry_mac(entry_b) or ""
    model_a, model_b = entry_model(entry_a), entry_model(entry_b)
    tier_a, tier_b = gateway_tier(model_a), gateway_tier(model_b)
    whos_a = gateway_supported_whos(model_a, entry_firmware(entry_a))
    whos_b = gateway_supported_whos(model_b, entry_firmware(entry_b))

    # Determine Primary vs Follower:
    # 1. Higher tier wins (lower tier number)
    # 2. More supported WHOs wins
    # 3. Deterministic fallback by MAC sort
    if tier_a < tier_b:
        pri_mac, sec_mac, pri_whos, sec_whos = mac_a, mac_b, whos_a, whos_b
        pri_model, sec_model = model_a or "Gateway A", model_b or "Gateway B"
        selection_reason = f"Tier {tier_a} < Tier {tier_b}"
    elif tier_b < tier_a:
        pri_mac, sec_mac, pri_whos, sec_whos = mac_b, mac_a, whos_b, whos_a
        pri_model, sec_model = model_b or "Gateway B", model_a or "Gateway A"
        selection_reason = f"Tier {tier_b} < Tier {tier_a}"
    elif len(whos_a) > len(whos_b):
        pri_mac, sec_mac, pri_whos, sec_whos = mac_a, mac_b, whos_a, whos_b
        pri_model, sec_model = model_a or "Gateway A", model_b or "Gateway B"
        selection_reason = f"WHO count {len(whos_a)} > {len(whos_b)}"
    elif len(whos_b) > len(whos_a):
        pri_mac, sec_mac, pri_whos, sec_whos = mac_b, mac_a, whos_b, whos_a
        pri_model, sec_model = model_b or "Gateway B", model_a or "Gateway A"
        selection_reason = f"WHO count {len(whos_b)} > {len(whos_a)}"
    elif mac_a <= mac_b:
        pri_mac, sec_mac, pri_whos, sec_whos = mac_a, mac_b, whos_a, whos_b
        pri_model, sec_model = model_a or "Gateway A", model_b or "Gateway B"
        selection_reason = "Equal tier and WHO count; deterministic MAC sort"
    else:
        pri_mac, sec_mac, pri_whos, sec_whos = mac_b, mac_a, whos_b, whos_a
        pri_model, sec_model = model_b or "Gateway B", model_a or "Gateway A"
        selection_reason = "Equal tier and WHO count; deterministic MAC sort"

    # Capability delta: subsystems supported by the follower that the primary lacks
    raw_delta = sec_whos - pri_whos
    role, delegated, audio_coupled = _follower_delegation(pri_whos, sec_whos)

    if not delegated:
        rationale = (
            f"{pri_model} (Tier {gateway_tier(pri_model)}) selected as Primary ({selection_reason}). "
            f"{sec_model} (Tier {gateway_tier(sec_model)}) capabilities are fully covered by Primary; configured as Warm Standby for failover."
        )
    else:
        subsystems_str = ", ".join(f"WHO {w}" for w in sorted(delegated))
        coupling_note = " (Audio coupled)" if audio_coupled else ""
        rationale = (
            f"{pri_model} (Tier {gateway_tier(pri_model)}) selected as Primary ({selection_reason}). "
            f"{sec_model} (Tier {gateway_tier(sec_model)}) delegated unique subsystems: {subsystems_str}{coupling_note}."
        )

    _LOGGER.debug(
        "Evaluating shared bus topology between %s (Tier %d, WHOs %s) and %s (Tier %d, WHOs %s). "
        "Primary selection: %s (%s). Secondary capability delta: %s (audio coupled: %s)",
        pri_model, gateway_tier(pri_model), sorted(pri_whos),
        sec_model, gateway_tier(sec_model), sorted(sec_whos),
        pri_model, selection_reason, sorted(delegated), audio_coupled,
    )
    _LOGGER.info(
        "Inferred shared bus topology: Primary=%s (%s, Tier %d), Follower=%s (%s, Tier %d, role=%s, delegated=%s). %s",
        pri_model, pri_mac, gateway_tier(pri_model),
        sec_model, sec_mac, gateway_tier(sec_model), role, sorted(delegated), rationale,
    )
    return RecommendedTopology(
        primary_mac=pri_mac, secondary_mac=sec_mac, role=role, delegated_whos=delegated,
        rationale=rationale, capability_delta=raw_delta, audio_coupled=audio_coupled,
    )


def _setting(entry: Any, key: str) -> Any:
    """An entry setting, options first, then data."""
    for source in (getattr(entry, "options", None), getattr(entry, "data", None)):
        if isinstance(source, Mapping) and key in source:
            return source[key]
    return None


def entry_mac(entry: Any) -> str | None:
    """The normalised MAC or EUI-64 of a gateway entry."""
    data = getattr(entry, "data", None)
    raw = (data.get(CONF_MAC) if isinstance(data, Mapping) else None) or getattr(entry, "unique_id", None)
    return (normalize_gateway_mac(str(raw)) or str(raw)) if raw else None


def _is_serial_entry(entry: Any) -> bool:
    """Return True if ``entry`` represents a standalone USB/serial gateway."""
    data = getattr(entry, "data", None)
    return isinstance(data, Mapping) and CONF_SERIAL_PORT in data


def entry_topology(entry: Any) -> str:
    if _is_serial_entry(entry):
        return TOPOLOGY_STANDALONE
    return str(_setting(entry, CONF_BUS_TOPOLOGY) or TOPOLOGY_STANDALONE)


def entry_role(entry: Any) -> str:
    if _is_serial_entry(entry):
        return ROLE_PRIMARY
    return str(_setting(entry, CONF_GATEWAY_ROLE) or ROLE_PRIMARY)


def entry_is_follower(entry: Any) -> bool:
    """Secondary or standby on a shared bus."""
    if _is_serial_entry(entry):
        return False
    return entry_topology(entry) == TOPOLOGY_SHARED and entry_role(entry) in (ROLE_SECONDARY, ROLE_STANDBY)


def entry_primary_mac(entry: Any) -> str | None:
    """The primary a secondary/standby entry points at."""
    if not entry_is_follower(entry):
        return None
    raw = _setting(entry, CONF_PRIMARY_GATEWAY)
    return (normalize_gateway_mac(str(raw)) or str(raw)) if raw else None


def entry_delegated_whos(entry: Any) -> set[int]:
    """WHOs delegated to a secondary entry (never to a standby)."""
    if entry_topology(entry) != TOPOLOGY_SHARED or entry_role(entry) != ROLE_SECONDARY:
        return set()
    whos: set[int] = set()
    for item in _setting(entry, CONF_DELEGATED_WHOS) or []:
        try:
            whos.add(int(item))
        except (ValueError, TypeError):
            pass
    return whos


def dependents(hass: HomeAssistant, mac: str) -> list[Any]:
    """The secondary/standby entries that point at ``mac`` as their primary."""
    norm_mac = normalize_gateway_mac(mac) or mac
    return [e for e in hass.config_entries.async_entries(DOMAIN) if entry_primary_mac(e) == norm_mac]


def delegated_away_whos(hass: HomeAssistant, mac: str) -> set[int]:
    """WHOs a primary leaves to its secondaries."""
    whos: set[int] = set()
    for entry in dependents(hass, mac):
        whos |= entry_delegated_whos(entry)
    return whos


def topology_signature(entry: Any) -> tuple[Any, ...]:
    """What a reload has to pick up when it changes."""
    return (
        entry_topology(entry), entry_role(entry),
        entry_primary_mac(entry), tuple(sorted(entry_delegated_whos(entry))),
    )


def validate_shared_bus_topology(
    hass: HomeAssistant,
    entry: Any,
    user_input: Mapping[str, Any],
    *,
    model_override: str | None = None,
    target_primary_options: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Validate shared-bus topology options before saving or applying repairs.

    Ensures that:
    - Follower roles (secondary/standby) are only configured on shared topology.
    - Follower gateways specify an existing, non-self, non-circular shared primary.
    - At most one warm standby gateway is assigned to a primary.
    - Delegated WHOs are supported by the gateway hardware profile (or model_override).
    - Delegated WHOs do not overlap with other secondaries on the same bus.
    - Gateways with configured dependents cannot be demoted away from shared primary.
    - target_primary_options allows evaluating follower validity against a proposed primary.
    """
    errors: dict[str, str] = {}
    in_topo = user_input.get(CONF_BUS_TOPOLOGY, _setting(entry, CONF_BUS_TOPOLOGY))
    in_role = user_input.get(CONF_GATEWAY_ROLE, _setting(entry, CONF_GATEWAY_ROLE))
    in_pri = user_input.get(CONF_PRIMARY_GATEWAY, _setting(entry, CONF_PRIMARY_GATEWAY))
    my_mac = entry_mac(entry)
    shared = in_topo == TOPOLOGY_SHARED
    follower = shared and in_role in (ROLE_SECONDARY, ROLE_STANDBY)

    if not shared and user_input.get(CONF_GATEWAY_ROLE) in (ROLE_SECONDARY, ROLE_STANDBY):
        errors[CONF_GATEWAY_ROLE] = "secondary_requires_shared_topology"
        return errors

    norm_pri = (normalize_gateway_mac(str(in_pri)) or str(in_pri)) if in_pri else None

    if follower:
        target = entry_for_mac(hass, norm_pri) if norm_pri and norm_pri != my_mac else None
        if not norm_pri:
            errors[CONF_PRIMARY_GATEWAY] = "primary_gateway_required"
        elif norm_pri == my_mac:
            errors[CONF_PRIMARY_GATEWAY] = "invalid_primary_gateway"
        elif target is None:
            errors[CONF_PRIMARY_GATEWAY] = "primary_gateway_not_found"
        else:
            is_target_override = bool(target_primary_options and norm_pri == entry_mac(target))
            target_topo = (
                target_primary_options.get(CONF_BUS_TOPOLOGY)
                if is_target_override and target_primary_options
                else entry_topology(target)
            )
            target_role = (
                target_primary_options.get(CONF_GATEWAY_ROLE)
                if is_target_override and target_primary_options
                else entry_role(target)
            )
            raw_target_pri = (
                target_primary_options.get(CONF_PRIMARY_GATEWAY)
                if is_target_override and target_primary_options
                else None
            )
            target_pri_mac = (
                normalize_gateway_mac(str(raw_target_pri)) or str(raw_target_pri)
                if raw_target_pri
                else entry_primary_mac(target)
            )
            if target_topo == TOPOLOGY_SHARED and target_role in (ROLE_SECONDARY, ROLE_STANDBY) and target_pri_mac == my_mac:
                errors[CONF_PRIMARY_GATEWAY] = "circular_gateway_reference"
            elif target_topo != TOPOLOGY_SHARED or target_role != ROLE_PRIMARY:
                errors[CONF_PRIMARY_GATEWAY] = "primary_gateway_not_shared_primary"

        if norm_pri and in_role == ROLE_STANDBY and CONF_PRIMARY_GATEWAY not in errors:
            for other in dependents(hass, norm_pri):
                if getattr(entry, "entry_id", None) != other.entry_id and entry_role(other) == ROLE_STANDBY:
                    errors[CONF_GATEWAY_ROLE] = "multiple_standbys"
                    break

        if in_role == ROLE_SECONDARY and CONF_PRIMARY_GATEWAY not in errors:
            delegated: list[int] = []
            for w in (user_input.get(CONF_DELEGATED_WHOS) or []):
                try:
                    delegated.append(int(w))
                except (ValueError, TypeError):
                    pass
            model = model_override or entry_model(entry)
            if model:
                supported = gateway_delegatable_whos(model, entry_firmware(entry))
                for w in delegated:
                    if w not in supported:
                        errors[CONF_DELEGATED_WHOS] = "who_not_supported_by_gateway"
                        break
            if norm_pri and CONF_DELEGATED_WHOS not in errors:
                for other in dependents(hass, norm_pri):
                    if (
                        getattr(entry, "entry_id", None) != other.entry_id
                        and entry_role(other) == ROLE_SECONDARY
                        and (set(delegated) & entry_delegated_whos(other))
                    ):
                        errors[CONF_DELEGATED_WHOS] = "overlapping_delegated_whos"
                        break

    if not (shared and in_role == ROLE_PRIMARY) and my_mac and dependents(hass, my_mac):
        errors[CONF_GATEWAY_ROLE] = "gateway_has_dependents"
    return errors


@callback
def async_check_primary_links(hass: HomeAssistant, *, removed: str | None = None) -> None:
    """Raise a repair issue for each secondary/standby left without a shared primary.

    Such a gateway keeps suppressing discovery for a primary that is gone, so the
    user has to reconfigure it. ``removed`` is an entry being deleted right now.
    """
    from .repairs import async_create_primary_missing_issue, async_delete_primary_missing_issue

    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == removed:
            continue
        primary = entry_primary_mac(entry)
        target = entry_for_mac(hass, primary, exclude=removed) if primary else None
        if not entry_is_follower(entry) or (
            target is not None and entry_topology(target) == TOPOLOGY_SHARED and entry_role(target) == ROLE_PRIMARY
        ):
            async_delete_primary_missing_issue(hass, entry.entry_id)
        else:
            async_create_primary_missing_issue(hass, entry.entry_id, entry.title, primary or "-")


def entry_for_mac(hass: HomeAssistant, mac: str, *, exclude: str | None = None) -> Any | None:
    """The config entry of the gateway with ``mac`` (ignoring entry id ``exclude``)."""
    norm_mac = normalize_gateway_mac(mac) or mac
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id != exclude and entry_mac(entry) == norm_mac:
            return entry
    return None


def peer_unique_id(unique_id: str, own_mac: str, peer_mac: str) -> str | None:
    """``unique_id`` rewritten onto ``peer_mac`` (entity unique ids start with the gateway MAC)."""
    if unique_id.startswith(own_mac):
        return f"{peer_mac}{unique_id[len(own_mac):]}"
    clean_own = own_mac.replace(":", "").lower()
    if unique_id.lower().startswith(clean_own):
        return f"{peer_mac.replace(':', '').lower()}{unique_id[len(clean_own):]}"
    return None


class GatewayTopologyMixin:
    """Shared-bus topology, failover, and subsystem delegation methods for MyHOMEGatewayHandler (#732)."""

    hass: HomeAssistant
    config_entry: Any
    is_connected: bool
    _available: bool
    _failover_active: bool
    _setup_at: float
    device_health: DeviceHealth
    _actuator_locks: ActuatorLockManager

    if TYPE_CHECKING:
        @property
        def mac(self) -> str: ...
        @property
        def name(self) -> str: ...
        @property
        def log_id(self) -> str: ...
        def _profile_supports_who(self, who: int) -> bool: ...
        def _profile_supports_who_tx(self, who: int) -> bool: ...
        def _natively_hears_who(self, who: int) -> bool: ...

    @property
    def available(self) -> bool:
        """Return the grace-filtered gateway availability."""
        if self._available:
            return True
        standby = self._get_standby_gateway()
        return bool(standby is not None and standby.available)

    @property
    def own_available(self) -> bool:
        """Return this gateway's own grace-filtered availability (never standby-masked)."""
        return bool(self._available)

    def _who14_secondary(
        self,
        *,
        connected_only: bool = False,
        available_only: bool = False,
    ) -> MyHOMEGatewayHandler | None:
        """Return the capable secondary gateway responsible for WHO=14 lock commands, if delegated.

        Never returns a secondary that refuses outbound WHO 14 commands (``F450`` / ``F455``).

        Precedence:
        1. Explicit WHO 14 delegation (``14 in delegated_away_whos``) when the target accepts WHO 14.
        2. Implicit WHO 14 delegation when WHO 1 and WHO 2 are both delegated away (or the
           primary supports neither) — picking a WHO 14-capable secondary for WHO 1 or WHO 2.
        3. Refusing primary (``_own_supports_who14_commands is False``, e.g. ``F455`` / ``F450``):
           any WHO 14-capable shared-bus secondary on the same bus that supports WHO 1 or WHO 2,
           preferring a secondary delegating WHO 1 or WHO 2 (partial ``[1]``/``[2]`` delegation)
           and falling back to any other capable secondary (e.g. ``recommend_follower`` ``{22}``).
        """
        if self.is_follower:
            return None

        def _capable_who14(peer: Any) -> bool:
            if peer is None or peer is self or not peer_handles_who_tx(peer, 14):
                return False
            return bool(peer._profile_supports_who_tx(1) or peer._profile_supports_who_tx(2))

        def _ready(peer: Any) -> bool:
            if connected_only and not peer.is_connected:
                return False
            if available_only and not peer.available:
                return False
            return True

        if 14 in self.delegated_away_whos:
            sec = self._get_secondary_for_who(14)
            if _capable_who14(sec):
                assert sec is not None
                return sec if _ready(sec) else None

        if (
            not (self._profile_supports_who_tx(1) or self._profile_supports_who_tx(2))
            or {1, 2}.issubset(self.delegated_away_whos)
        ):
            for cand_who in (1, 2):
                if cand_who not in self.delegated_away_whos:
                    continue
                sec_lock = self._get_secondary_for_who(cand_who)
                if (
                    sec_lock is not None
                    and _capable_who14(sec_lock)
                    and _ready(sec_lock)
                    and peer_handles_who_tx(sec_lock, cand_who)
                ):
                    return sec_lock
            if getattr(self, "_own_supports_who14_commands", True) is not False:
                return None

        if (
            getattr(self, "_own_supports_who14_commands", True) is False
            and getattr(self, "hass", None) is not None
        ):
            for cand_who in (1, 2):
                if cand_who not in self.delegated_away_whos:
                    continue
                sec_lock = self._get_secondary_for_who(cand_who)
                if (
                    sec_lock is not None
                    and _capable_who14(sec_lock)
                    and _ready(sec_lock)
                    and peer_handles_who_tx(sec_lock, cand_who)
                ):
                    return sec_lock
            for dep in dependents(self.hass, self.mac):
                if entry_role(dep) != ROLE_SECONDARY:
                    continue
                gw: MyHOMEGatewayHandler | None = getattr(
                    getattr(dep, "runtime_data", None), "gateway", None
                )
                if gw is not None and _capable_who14(gw) and _ready(gw):
                    return gw
        return None

    def _has_pending_who14_secondary(self) -> bool:
        """Return True when an unloaded, enabled shared-bus secondary can supply outbound WHO=14."""
        if self.is_follower or getattr(self, "hass", None) is None:
            return False
        from .gateway import WHO14_COMMANDS_REFUSED, _resolve_model_key

        own_supports = getattr(self, "_own_supports_who14_commands", True) is not False
        delegated = self.delegated_away_whos
        for dep in dependents(self.hass, self.mac):
            if entry_role(dep) != ROLE_SECONDARY:
                continue
            if getattr(dep, "disabled_by", None) is not None:
                continue
            if getattr(dep, "state", None) is ConfigEntryState.SETUP_ERROR:
                continue
            if getattr(getattr(dep, "runtime_data", None), "gateway", None) is not None:
                continue
            dep_model = entry_model(dep)
            if _resolve_model_key(dep_model) in WHO14_COMMANDS_REFUSED:
                continue
            dep_profile, _ = _profile_and_model(dep_model, entry_firmware(dep))
            if getattr(dep_profile, "address_family", None) == "zigbee":
                continue
            supports_fn = getattr(dep_profile, "supports_who", None)
            if callable(supports_fn) and not (supports_fn(1) or supports_fn(2)):
                continue
            dep_whos = entry_delegated_whos(dep)
            if 14 in dep_whos:
                return True
            if (
                not (self._profile_supports_who(1) or self._profile_supports_who(2))
                or {1, 2}.issubset(delegated)
            ) and (1 in dep_whos or 2 in dep_whos):
                return True
            if not own_supports:
                return True
        return False

    def is_who_available(self, who: str | int) -> bool:
        """Return True if this gateway (or its delegated/standby peer) can currently handle the given WHO."""
        who_int = int(who)
        if who_int == 14:
            if getattr(self, "is_zigbee_address_family", False) is True:
                return False
            if self._who14_secondary(available_only=True) is not None:
                return True
            if self._available and peer_handles_who(self, 14):
                return True
            standby = self._get_standby_gateway()
            return bool(
                not self._available
                and standby is not None
                and standby.available
                and (standby._profile_supports_who(1) or standby._profile_supports_who(2))
                and peer_handles_who(standby, 14)
            )
        if who_int in DOOR_ENTRY_WHOS and who_int in self.delegated_away_whos:
            sec = self._get_secondary_for_who(who_int)
            if sec is not None and sec.available and peer_handles_who(sec, who_int):
                return True
            if self._available:
                return self._profile_supports_who(who_int)
        elif self._available:
            return True
        standby = self._get_standby_gateway()
        if standby is not None and standby.available:
            if who_int == 8:
                return standby._profile_supports_who(8)
            tx_check = defined_callable(
                standby, "_profile_supports_who_tx", "_profile_supports_who"
            )
            if tx_check is not None:
                return bool(tx_check(who_int))
            return True
        return False

    @property
    def availability_signal(self) -> str:
        """Return the dispatcher signal for availability changes."""
        return f"{DOMAIN}_{self.mac}_availability"

    @property
    def connection_state_signal(self) -> str:
        """Return the dispatcher signal for this gateway's own connection state changes."""
        return f"{DOMAIN}_{self.mac}_connection_state"

    @property
    def bus_topology(self) -> str:
        """Bus topology for this gateway: 'standalone' or 'shared'."""
        return entry_topology(self.config_entry)

    @property
    def gateway_role(self) -> str:
        """Role of this gateway: 'primary', 'secondary' or 'standby'."""
        return entry_role(self.config_entry)

    @property
    def is_follower(self) -> bool:
        """Return True if this gateway is a secondary or standby gateway on a shared bus."""
        return entry_is_follower(getattr(self, "config_entry", None))

    @property
    def is_standby(self) -> bool:
        """Return True if this gateway is configured as a warm standby failover."""
        return self.bus_topology == TOPOLOGY_SHARED and self.gateway_role == ROLE_STANDBY

    @property
    def is_secondary(self) -> bool:
        """Return True if this gateway is configured as a secondary gateway."""
        return self.bus_topology == TOPOLOGY_SHARED and self.gateway_role == ROLE_SECONDARY

    @property
    def is_primary(self) -> bool:
        """Return True if this gateway acts as primary (or standalone) on its bus."""
        return not self.is_follower

    @property
    def failover_active(self) -> bool:
        """Return True if failover to standby is currently active."""
        return self._failover_active

    @property
    def primary_gateway_mac(self) -> str | None:
        """The primary gateway MAC if this gateway is secondary."""
        return entry_primary_mac(self.config_entry)

    @property
    def delegated_whos(self) -> set[int]:
        """Subsystems (WHOs) this secondary gateway discovers for the bus."""
        return entry_delegated_whos(self.config_entry)

    @property
    def delegated_away_whos(self) -> set[int]:
        """Subsystems this primary leaves to its secondaries: no sweep, no new entities."""
        if self.is_follower or not getattr(self, "hass", None):
            return set()
        return delegated_away_whos(self.hass, self.mac)

    @property
    def bus_group(self) -> str:
        """The configured bus this gateway belongs to (the primary's MAC)."""
        return self.primary_gateway_mac or self.mac

    def _get_standby_gateway(self) -> MyHOMEGatewayHandler | None:
        """Find the standby gateway configured for this primary gateway."""
        if not getattr(self, "hass", None):
            return None
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            gw: MyHOMEGatewayHandler | None = getattr(getattr(entry, "runtime_data", None), "gateway", None)
            if gw is not None and gw.bus_topology == TOPOLOGY_SHARED and gw.gateway_role == ROLE_STANDBY and gw.primary_gateway_mac == self.mac:
                return gw
        return None

    def _get_secondary_for_who(self, who: int) -> MyHOMEGatewayHandler | None:
        """Find the connected secondary gateway handling a delegated WHO subsystem."""
        if not getattr(self, "hass", None):
            return None
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            gw: MyHOMEGatewayHandler | None = getattr(getattr(entry, "runtime_data", None), "gateway", None)
            if gw is not None and gw.bus_topology == TOPOLOGY_SHARED and gw.gateway_role == ROLE_SECONDARY and gw.primary_gateway_mac == self.mac and who in gw.delegated_whos:
                return gw
        return None

    def _get_primary_gateway(self) -> MyHOMEGatewayHandler | None:
        """Find the configured primary gateway for this secondary/standby gateway."""
        if not getattr(self, "hass", None) or not self.primary_gateway_mac:
            return None
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            gw: MyHOMEGatewayHandler | None = getattr(getattr(entry, "runtime_data", None), "gateway", None)
            if gw is not None and gw.mac == self.primary_gateway_mac:
                return gw
        return None

    def _record_failover_active(self, standby: MyHOMEGatewayHandler) -> None:
        """Record that failover to standby is currently active and raise repair issue."""
        if self._failover_active:
            return
        self._failover_active = True
        LOGGER.warning("%s Primary gateway offline; warm standby %s now carries its traffic.", self.log_id, standby.log_id)
        from .repairs import async_create_failover_issue

        async_create_failover_issue(self.hass, self.mac, standby.mac, self.name, standby.name)
        if not getattr(self, "_failover_locks_resynced", False):
            setattr(self, "_failover_locks_resynced", True)
            resync_fn = getattr(standby, "_schedule_actuator_lock_resync", None)
            if callable(resync_fn):
                resync_fn(startup=False)

    def _clear_failover(self) -> None:
        """Forget an active failover and resolve its repair issue."""
        setattr(self, "_failover_locks_resynced", False)
        if not self._failover_active:
            return
        self._failover_active = False
        from .repairs import async_delete_failover_issue

        async_delete_failover_issue(self.hass, self.mac)

    def health_owner(self) -> DeviceHealth | None:
        """The tracker that files device faults seen by this gateway."""
        if self.is_standby:
            primary_gw = self._get_primary_gateway()
            if primary_gw is None or primary_gw.is_connected or primary_gw._get_standby_gateway() is not self:
                return None
            return primary_gw.device_health
        return self.device_health

    def actuator_lock_owner(self) -> ActuatorLockManager | None:
        """The tracker that owns WHO=14 actuator lock state for this gateway's bus."""
        if self.is_standby:
            primary_gw = self._get_primary_gateway()
            if primary_gw is None or primary_gw.is_connected or primary_gw._get_standby_gateway() is not self:
                return None
            return getattr(primary_gw, "_actuator_locks", None)
        if self.is_secondary:
            primary_gw = self._get_primary_gateway()
            if primary_gw is not None:
                return getattr(primary_gw, "_actuator_locks", None)
        return getattr(self, "_actuator_locks", None)

    @property
    def ignored_addresses(self) -> Any:
        """Addresses configured to be ignored on this gateway."""
        from .ignored import IgnoredAddresses

        return IgnoredAddresses.from_config_entry(self.config_entry)

    def _bridge_to_primary(self, message: Any) -> None:
        """Hand a bus frame to the primary's entities on warm-standby failover, or door-entry frames the primary does not hear."""
        from . import gateway as _gw

        raw_who = getattr(message, "who", getattr(message, "_who", None))
        who_int = int(raw_who) if raw_who is not None and str(raw_who).isdigit() else None
        if who_int in (13, 1013):
            return
        if self.is_standby:
            primary_gw = self._get_primary_gateway()
            if primary_gw is None or primary_gw.is_connected or primary_gw._get_standby_gateway() is not self:
                return
            primary_gw._evaluate_failover()
            if who_int in DOOR_ENTRY_WHOS and who_int in primary_gw.delegated_away_whos:
                # A secondary that routes it bridges this door-entry frame itself.
                sec = primary_gw._get_secondary_for_who(who_int)
                if sec is not None and sec.is_connected and peer_handles_who(sec, who_int):
                    return
            _gw.async_dispatcher_send(self.hass, f"myhome_message_{primary_gw.mac}", message)
            return
        if (
            self.is_secondary
            and who_int in DOOR_ENTRY_WHOS
            and who_int in self.delegated_whos
            and peer_handles_who(self, who_int)
        ):
            primary_gw = self._get_primary_gateway()
            if primary_gw is not None and not (
                primary_gw.is_connected and primary_gw._natively_hears_who(who_int)
            ):
                _gw.async_dispatcher_send(self.hass, f"myhome_message_{primary_gw.mac}", message)

    def _outage_confirmed(self) -> bool:
        """Down past the reconnect grace, or not up yet a grace period after setup."""
        from . import gateway as _gw

        return not self.is_connected and not self._available and _gw.time.monotonic() - self._setup_at >= _gw.AVAILABILITY_GRACE

    @callback
    def _evaluate_failover(self) -> None:
        """Raise or clear the failover issue from the primary's and standby's state."""
        standby = self._get_standby_gateway()
        if standby is not None and standby._available and self._outage_confirmed():
            self._record_failover_active(standby)
        else:
            self._clear_failover()

    @callback
    def _notify_availability(self) -> None:
        """Notify all entities bound to this gateway, and any primary backed by this standby or secondary."""
        from . import gateway as _gw

        _gw.async_dispatcher_send(self.hass, self.availability_signal)
        if self.is_standby:
            primary = self._get_primary_gateway()
            if primary is not None and not primary._available:
                primary._evaluate_failover()
                _gw.async_dispatcher_send(self.hass, primary.availability_signal)
        elif self.is_secondary and (
            self.delegated_whos
            or getattr(self, "_own_supports_who14_commands", True) is True
        ):
            primary = self._get_primary_gateway()
            if primary is not None:
                _gw.async_dispatcher_send(self.hass, primary.availability_signal)

    def _record_tx(self, written_at: float, message: Any) -> None:
        """Remember a written frame for shared-bus detection."""
        if (
            not getattr(self, "hass", None)
            or getattr(self, "is_serial_transport", False) is True
            or getattr(self, "is_zigbee_address_family", False) is True
        ):
            return
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        recent_tx = domain_data.setdefault("_recent_tx", collections.deque(maxlen=50))
        recent_tx.append((written_at, self.mac, self.bus_group, str(message).strip()))

    def _correlate_shared_bus_traffic(self, message: Any) -> None:
        """Correlate bus traffic with other gateways to detect unconfigured shared buses."""
        from . import gateway as _gw

        if (
            not getattr(self, "hass", None)
            or getattr(self, "is_serial_transport", False) is True
            or getattr(self, "is_zigbee_address_family", False) is True
            or getattr(message, "is_zigbee", False) is True
            or getattr(message, "who", None) in (13, 1013)
        ):
            return
        if getattr(message, "is_general", False) or getattr(message, "is_area", False) or getattr(message, "is_group", False):
            return
        where = getattr(message, "where", None)
        if where is not None:
            where_str = str(where).strip()
            if where_str in ("0", "#0") or where_str.startswith("#"):
                return
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        now = _gw.time.monotonic()
        raw_msg = str(message).strip()
        if raw_msg.endswith("*0##") or raw_msg.endswith("*#0##") or "*0*0##" in raw_msg:
            return
        group = self.bus_group
        recent_tx = domain_data.get("_recent_tx") or ()
        if any(tx_mac == self.mac and tx_frame == raw_msg and now - tx_time <= SHARED_BUS_TX_ECHO_S for tx_time, tx_mac, _tx_group, tx_frame in recent_tx):
            return
        for tx_time, tx_mac, tx_group, tx_frame in recent_tx:
            if tx_group != group and tx_frame == raw_msg and now - tx_time <= SHARED_BUS_TX_ECHO_S:
                self._record_shared_bus_evidence(tx_mac, now)
                return

    def _record_shared_bus_evidence(self, other_mac: str, now: float) -> None:
        """Count one correlated TX->RX echo; raise the repair issue on three echoes in the window."""
        raw_self = str(self.mac)
        raw_other = str(other_mac)
        my_mac = normalize_gateway_mac(raw_self) or raw_self
        other_mac = normalize_gateway_mac(raw_other) or raw_other
        if not other_mac or other_mac == my_mac:
            return
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        evidence_map = domain_data.setdefault("_shared_bus_evidence", {})
        pair_key = tuple(sorted([my_mac, other_mac]))
        seen = evidence_map.setdefault(pair_key, collections.deque(maxlen=SHARED_BUS_EVIDENCE_COUNT))
        seen.append(now)
        if len(seen) == SHARED_BUS_EVIDENCE_COUNT and seen[-1] - seen[0] <= SHARED_BUS_EVIDENCE_WINDOW_S:
            seen.clear()
            from .repairs import async_create_shared_bus_issue

            async_create_shared_bus_issue(self.hass, pair_key[0], pair_key[1])

    def _peek_delegated_target_with_who(
        self, message: OWNCommand
    ) -> tuple[MyHOMEGatewayHandler | None, int | None]:
        """Return ``(secondary_handler, matched_who)`` for TX without logging or side effects."""
        msg_who = getattr(message, "who", getattr(message, "_who", None))
        if msg_who in (13, 1013) or msg_who is None:
            return None, None
        who_int = int(msg_who)
        if who_int == 14:
            sec_lock = self._who14_secondary(connected_only=True)
            if sec_lock is not None:
                return sec_lock, 14
            if getattr(self, "_own_supports_who14_commands", True) is False:
                sec_grace = self._who14_secondary(available_only=True)
                if sec_grace is not None:
                    return sec_grace, 14
            return None, None
        if who_int not in self.delegated_away_whos:
            return None, None
        sec = self._get_secondary_for_who(who_int)
        if sec is None or not sec.is_connected or not peer_handles_who_tx(sec, who_int):
            return None, None
        return sec, who_int

    def _peek_delegated_target(self, message: OWNCommand) -> MyHOMEGatewayHandler | None:
        """Return the delegated secondary gateway without logging or side effects."""
        target, _ = GatewayTopologyMixin._peek_delegated_target_with_who(self, message)
        return target

    def _delegated_target(self, message: OWNCommand) -> MyHOMEGatewayHandler | None:
        """The connected secondary gateway that owns the delegated WHO subsystem for TX."""
        target, matched_who = GatewayTopologyMixin._peek_delegated_target_with_who(self, message)
        if target is None or matched_who is None:
            return None
        msg_who = int(getattr(message, "who", getattr(message, "_who", matched_who)))
        if msg_who == 14:
            if target.is_connected:
                LOGGER.debug(
                    "%s Subsystem WHO=14 routed through secondary gateway %s.",
                    self.log_id,
                    target.log_id,
                )
            else:
                LOGGER.debug(
                    "%s Subsystem WHO=14 queued on reconnecting secondary gateway %s (primary refuses WHO=14).",
                    self.log_id,
                    target.log_id,
                )
        else:
            LOGGER.debug(
                "%s Subsystem WHO=%s is delegated; sending `%s` through secondary gateway %s.",
                self.log_id,
                matched_who,
                message,
                target.log_id,
            )
        return target

    def _peek_failover_target(self, message: OWNCommand) -> MyHOMEGatewayHandler | None:
        """Return the warm standby target without mutating failover/repair state or logging."""
        msg_who = getattr(message, "who", getattr(message, "_who", None))
        if msg_who in (13, 1013) or self.is_connected:
            return None
        standby = self._get_standby_gateway()
        if standby is None or not standby.is_connected:
            return None
        if msg_who is not None:
            who_int = int(msg_who)
            tx_check = defined_callable(
                standby, "_profile_supports_who_tx", "_profile_supports_who"
            )
            if tx_check is not None:
                supports = (
                    (bool(tx_check(1)) or bool(tx_check(2))) and peer_handles_who_tx(standby, 14)
                    if who_int == 14
                    else bool(tx_check(who_int))
                )
                if not supports:
                    return None
        return standby

    def _failover_target(self, message: OWNCommand) -> MyHOMEGatewayHandler | None:
        """The connected warm standby to send through while this primary is disconnected."""
        standby = GatewayTopologyMixin._peek_failover_target(self, message)
        if standby is None:
            return None
        LOGGER.debug(
            "%s Primary gateway is disconnected; sending `%s` through standby gateway %s.",
            self.log_id,
            message,
            standby.log_id,
        )
        self._evaluate_failover()
        return standby
