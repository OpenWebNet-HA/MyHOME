"""Expose Home Assistant entities and system clock to the OpenWebNet SCS bus.

Hardware Verification & Caveats (BTicino F461 `2.0.11` live captures `2026-10-18` & `2026-10-20`):
- **Report Form vs. `#DIM` Write Form on `WHO=1`, `WHO=2`, `WHO=4`, `WHO=18`**:
  - On real BTicino gateways (`bt_luci` and `bt_termo`), incoming un-hashed dimension response
    frames (`*#1*WHERE*1*level*speed##`, `*#2*WHERE*10*state*pos*001*0##`, `*#4*WHERE*0*TTTT##`)
    on the TCP command session are NACKed or parsed as dimension reads, whereas `#DIM` write
    frames (`*#1*WHERE*#1*level*speed##`, `*#2*WHERE*#11#001*pos##`, `*#4*WHERE*#0*TTTT##`)
    are ACKed in ~83–126 ms and forwarded to the SCS bus.
  - Conversely, `WHO=18` (`bt_supervisione` / `coso` `libplug_energy_tr.so`) treats incoming
    un-hashed `*#18*WHERE*DIM*VAL##` frames on the command session as dimension READs or NACKs
    them rather than injecting meter reports (`supports_who18_response_injection=False` on all
    binary-verified gateways).
- **WHO=2 virtual covers**: Physical F461 gateways immediately broadcast command-translation
  bursts (`*2*1000#0*WHERE##` followed by `*2*1000#1/2*WHERE##`, and for `#11#001` level
  writes `*#2*WHERE*#11#001#1*pos##`) on the event monitor session before returning `ACK` or
  `NACK` on the TCP command session. `_pre_move_stop_guard` and `_tx_echo_guard` absorb all
  translation frames without self-oscillation.
- **WHO=13 clock**: Setting `periodic_send: 0` suppresses proactive `*#13**#22*...##` writes
  during `async_sync_all()` so NTP-synced gateways can use `WHO=13` in read-only query-reply mode.

Security Model for Custom Actions:
- Bidirectional `turn_on_action`, `turn_off_action`, `step_up_action`, and `step_down_action`
  entries are validated with Home Assistant's `cv.SCRIPT_SCHEMA` / `async_validate_actions_config`
  and executed via Home Assistant's `Script` helper, supporting service calls, conditions, and
  Jinja2 templates evaluated through Home Assistant's sandboxed `Template` engine. Because any
  device or client on the SCS bus / OpenWebNet TCP port can emit trigger frames, custom actions
  should only be configured on trusted physical and network installations.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_ATTRIBUTE,
    CONF_ENTITY_ID,
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    CoreState,
    Event,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.template import Template, TemplateStateFromEntityId
from homeassistant.util import dt as dt_util
from OWNd.message import (
    OWNAutomationCommand,
    OWNCommand,
    OWNEnergyCommand,
    OWNGatewayCommand,
    OWNHeatingCommand,
    OWNLightingCommand,
    OWNMessage,
)

from .const import (
    COARSE_PRESET_TO_PERCENT,
    CONF_BIDIRECTIONAL,
    CONF_BRIGHTNESS_STEP_PCT,
    CONF_COOLDOWN,
    CONF_DEFAULT,
    CONF_DIMENSION,
    CONF_EXPOSE,
    CONF_MIN_DELTA,
    CONF_ON_STATES,
    CONF_PERIODIC_SEND,
    CONF_RESPOND_TO_READ,
    CONF_STEP_DOWN_ACTION,
    CONF_STEP_UP_ACTION,
    CONF_TURN_OFF_ACTION,
    CONF_TURN_ON_ACTION,
    CONF_VALUE_TEMPLATE,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    LOGGER,
    SUBENTRY_TYPE_EXPOSE,
    area_of_where,
)
from .where_grammar import expose_message_where, is_probe, normalize_expose_where

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

EXPOSE_SUPPORTED_WHOS: tuple[int, ...] = (1, 2, 4, 13, 18)
EXPOSE_ENERGY_DIMENSIONS: tuple[int, ...] = (51, 52, 53, 54, 113)
EXPOSE_CLOCK_DIMENSIONS: tuple[int, ...] = (0, 1, 22)
DEFAULT_ON_STATES: tuple[str, ...] = ("on", "playing", "open", "unlocked")
DEFAULT_MEDIA_PLAYER_ON_STATES: tuple[str, ...] = (
    "on",
    "playing",
    "paused",
    "idle",
    "buffering",
)
TX_ECHO_GUARD_WINDOW_S: float = 1.5
CROSS_GATEWAY_RX_DEDUP_S: float = 0.5
# Unpopulated virtual SCS addresses receive no hardware link-layer ACK, so wall controls
# retransmit each unicast telegram once ~0.18..0.22 s later. Keep strictly below the
# ~0.395..0.55 s cadence of legitimate dimmer hold steps (H4890/MH201/F454/MH200N traces;
# on ACKed buses the actuator's status reply between steps also clears the tracker).
SAME_GATEWAY_TRANSLATION_RETRY_S: float = 0.35
# On an unacknowledged virtual WHO=1 address, holding UP on a two-button dimmer control
# (e.g. BTicino H4652/2 M=3 / M=9) repeats *1*1000#1*WHERE## every ~2.0..2.1 s instead of
# transitioning to WHAT 30. Treat consecutive point-to-point 1000#1 frames arriving within
# 1.6..3.0 s while the bound target is already on as step_up, keeping quick double-presses idempotent.
WHO1_TRANSLATION_HOLD_MIN_S: float = 1.6
WHO1_TRANSLATION_HOLD_REPEAT_S: float = 3.0
# OWNd profile flag gating each injected WHO, and the frames it covers. OWNd leaves a
# flag unset (None) when no capture or oracle verdict exists for that gateway family.
_INJECTION_FLAGS: dict[int, tuple[str, str]] = {
    4: ("supports_who4_command_injection", "WHO 4 #0 temperature writes"),
    18: ("supports_who18_response_injection", "WHO 18 dimension reports"),
}


def effective_expose_profile(gateway: Any, who: int) -> Any:
    """Return the active GatewayProfile for ``who``, accounting for shared-bus delegation."""
    target_gw: Any = gateway
    delegated_away = getattr(target_gw, "delegated_away_whos", None)
    if isinstance(delegated_away, (set, frozenset, list, tuple)) and who in delegated_away:
        get_sec = getattr(target_gw, "_get_secondary_for_who", None)
        sec = get_sec(who) if callable(get_sec) else None
        if sec is not None and getattr(sec, "is_connected", False) is True:
            target_gw = sec
    profile = getattr(target_gw, "profile", None)
    if profile is None:
        return None
    if isinstance(getattr(profile, "model_name", None), str) or any(
        isinstance(getattr(profile, attr, None), bool)
        for attr in (
            "supports_dimension_response_injection",
            "supports_who4_command_injection",
            "supports_who18_response_injection",
        )
    ):
        return profile
    return None


def injection_block_reason(
    profile: Any, who: int, where: str | None = None
) -> str | None:
    """Return why ``profile`` cannot inject expose frames for ``who``/``where``, or None when it can.

    Only WHO 4 and WHO 18 are gated. An unset (None) OWNd flag means the gateway
    family is unverified, and is treated as unsupported. On ``bt_termo`` gateways
    where ``supports_dimension_response_injection`` is not True, ``*#4*W*#0*TTTT##``
    only translates master-probe addresses ``1..99`` onto the SCS bus and rejects
    3-digit probe addresses ``>= 100``.
    """
    gate = _INJECTION_FLAGS.get(who)
    if gate is None:
        return None
    flag_name, frames = gate
    if profile is None:
        return f"the gateway profile is not known yet, so {frames} are unverified"
    if who == 4 and getattr(profile, "supports_dimension_response_injection", None) is True:
        return None
    flag = getattr(profile, flag_name, None)
    model = getattr(profile, "model_name", None) or type(profile).__name__
    if flag is True:
        if who == 4 and where and is_probe(where):
            return (
                f"gateway {model} only translates WHO 4 #0 temperature writes on "
                f"zone master probe addresses 1..99 (3-digit WHERE={where} is rejected by firmware)"
            )
        return None
    if flag is False:
        return f"gateway {model} does not accept {frames} ({flag_name}=False)"
    return f"gateway {model} is unverified for {frames} ({flag_name} is unset in OWNd)"


@dataclass
class _EchoGuardEntry:
    """Active loopback/translation echo guard entry for an outgoing frame."""

    seq: int
    target: tuple[int, str] | None
    expiry: float
    future: asyncio.Future[Any] | None = None
    seen_sources: set[str] = field(default_factory=set)

    def is_expired(self, now: float) -> bool:
        """Return True only when any attached write future is done and TTL has elapsed."""
        if self.future is not None and not self.future.done():
            return False
        return self.expiry <= now


def _where_matches_binding(
    who: int,
    binding_where: str,
    msg_where: str,
    *,
    allow_scope: bool,
) -> bool:
    """Return True if ``msg_where`` targets ``binding_where`` (exact or general/area scope)."""
    if binding_where == msg_where:
        return True
    if not allow_scope or who not in (1, 2) or not msg_where:
        return False
    b_base, b_iface = (
        binding_where.split("#4#", 1) if "#4#" in binding_where else (binding_where, "")
    )
    m_base, m_iface = (
        msg_where.split("#4#", 1) if "#4#" in msg_where else (msg_where, "")
    )
    if b_iface != m_iface:
        return False
    if m_base == "0":
        return True
    return bool(area_of_where(b_base) == m_base)


def _stringify_templates(val: Any) -> Any:
    """Convert any pre-compiled HA Template objects back to raw template strings."""
    if isinstance(val, Template):
        return val.template
    if isinstance(val, dict):
        return {
            _stringify_templates(k): _stringify_templates(v) for k, v in val.items()
        }
    if isinstance(val, list):
        return [_stringify_templates(x) for x in val]
    return val


def _coerce_action_list(raw: Any) -> list[dict[str, Any]] | None:
    """Validate and normalize an optional action sequence via Home Assistant's SCRIPT_SCHEMA."""
    if raw is None or raw == [] or raw == {}:
        return None
    if isinstance(raw, bool):
        raise ValueError("action must be a valid script action or sequence")
    try:
        validated = cv.SCRIPT_SCHEMA(_stringify_templates(raw))
    except vol.Invalid as err:
        raise ValueError(f"Invalid expose action config: {err}") from err
    return list(validated) if validated else None


def _iter_static_service_calls(
    actions: list[Any],
) -> Iterator[tuple[str, str]]:
    """Yield static (domain, service) pairs from a validated script action sequence."""
    for item in actions:
        if not isinstance(item, dict):
            continue
        act = item.get("action")
        if isinstance(act, str) and "." in act:
            domain, _, svc = act.partition(".")
            if domain and svc:
                yield (domain, svc)
        for seq_key in ("sequence", "then", "else", "choose", "default", "parallel"):
            sub = item.get(seq_key)
            if isinstance(sub, list):
                yield from _iter_static_service_calls(sub)
        rep = item.get("repeat")
        if isinstance(rep, dict) and isinstance(rep.get("sequence"), list):
            yield from _iter_static_service_calls(rep["sequence"])


def _coerce_on_states(raw: Any, *, entity_id: str | None = None) -> tuple[str, ...]:
    """Normalize ``on_states`` into a lowercase tuple of state strings."""
    fallback = (
        DEFAULT_MEDIA_PLAYER_ON_STATES
        if entity_id and entity_id.startswith("media_player.")
        else DEFAULT_ON_STATES
    )
    if not raw:
        return fallback
    if isinstance(raw, str):
        parts = [s.strip().lower() for s in raw.split(",") if s.strip()]
        return tuple(parts) if parts else fallback
    if isinstance(raw, (list, tuple, set, frozenset)):
        parts = [str(s).strip().lower() for s in raw if str(s).strip()]
        return tuple(parts) if parts else fallback
    return fallback


def _require_finite_float(val: Any, name: str) -> float:
    """Convert ``val`` to a finite float, rejecting booleans and NaN/inf."""
    if isinstance(val, bool):
        raise ValueError(f"{name} must be a finite number")
    try:
        fval = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite number")
    return fval


def _require_int(val: Any, name: str) -> int:
    """Convert ``val`` to an integer, rejecting booleans, non-finite values, and fractional floats."""
    if isinstance(val, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError(f"{name} must be an integer")
        return int(val)
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _parse_position_pct(val: Any) -> int | None:
    """Parse a finite shutter position percentage (clamped to 0..100), or return None."""
    if val is None or isinstance(val, bool):
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(fval):
        return None
    return min(max(round(fval), 0), 100)


def is_exposed_on_bus(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry | None,
    who: int | str,
    where: str | int | None,
) -> bool:
    """Return True if ``(who, where)`` is exposed on ``config_entry`` or any gateway on the same shared bus."""
    if config_entry is None:
        return False
    runtime = getattr(config_entry, "runtime_data", None)
    expose_mgr = getattr(runtime, "expose_manager", None)
    if isinstance(expose_mgr, ExposeManager) and expose_mgr.is_exposed(who, where):
        return True
    if hass is None:
        return False
    gw = getattr(runtime, "gateway", None)
    my_bus_group = getattr(gw, "bus_group", None)
    if not isinstance(my_bus_group, str) or not my_bus_group:
        return False
    from .const import DOMAIN

    for other_entry in hass.config_entries.async_entries(DOMAIN):
        if other_entry.entry_id == config_entry.entry_id:
            continue
        other_rt = getattr(other_entry, "runtime_data", None)
        other_gw = getattr(other_rt, "gateway", None)
        other_mgr = getattr(other_rt, "expose_manager", None)
        if (
            isinstance(other_mgr, ExposeManager)
            and getattr(other_gw, "bus_group", None) == my_bus_group
            and other_mgr.is_exposed(who, where)
        ):
            return True
    return False


@dataclass
class ExposeBinding:
    """Single entity or system attribute exposed onto the OpenWebNet bus."""

    who: int
    where: str
    entity_id: str | None = None
    attribute: str | None = None
    dimension: int | None = None
    value_template: str | None = None
    cooldown: float = 1.0
    min_delta: float | None = None
    periodic_send: float = 0.0
    respond_to_read: bool = True
    bidirectional: bool = True
    default: Any = None
    on_states: tuple[str, ...] = DEFAULT_ON_STATES
    turn_on_action: list[dict[str, Any]] | None = None
    turn_off_action: list[dict[str, Any]] | None = None
    step_up_action: list[dict[str, Any]] | None = None
    step_down_action: list[dict[str, Any]] | None = None
    brightness_step_pct: int = 10
    source: str = "yaml"
    subentry_id: str | None = None

    # Runtime telemetry & state
    last_sent_value: Any = field(default=None, init=False, repr=False)
    last_sent_at: float = field(default=0.0, init=False, repr=False)
    sent_count: int = field(default=0, init=False, repr=False)
    query_reply_count: int = field(default=0, init=False, repr=False)
    rx_action_count: int = field(default=0, init=False, repr=False)
    stream_expires_at: float = field(default=0.0, init=False, repr=False)

    @property
    def key(self) -> tuple[int, str, int | None]:
        """Return the unique address key for this binding."""
        return (self.who, self.where, self.dimension)

    @classmethod
    def from_dict(
        cls,
        cfg: dict[str, Any],
        *,
        source: str = "yaml",
        subentry_id: str | None = None,
    ) -> ExposeBinding:
        """Construct an :class:`ExposeBinding` from a validated config dictionary."""
        who = _require_int(cfg.get(CONF_WHO), "who")
        if who not in EXPOSE_SUPPORTED_WHOS:
            raise ValueError(f"Unsupported expose WHO={who}")
        where = normalize_expose_where(who, cfg.get(CONF_WHERE))
        if who != 13 and (not where or "*" in where):
            raise ValueError(f"Invalid expose WHERE={where!r}")
        raw_dim = cfg.get(CONF_DIMENSION)
        if raw_dim is not None and str(raw_dim).strip() != "":
            dimension: int | None = _require_int(raw_dim, "dimension")
        elif who == 4:
            dimension = 0
        elif who == 18:
            dimension = 113
        elif who == 13:
            dimension = 22
        else:
            dimension = None

        raw_periodic = cfg.get(CONF_PERIODIC_SEND)
        if raw_periodic is not None and str(raw_periodic).strip() != "":
            periodic_send = max(
                0.0, _require_finite_float(raw_periodic, "periodic_send")
            )
        elif who == 4:
            periodic_send = 900.0
        elif who == 13:
            periodic_send = 86400.0
        else:
            periodic_send = 0.0

        raw_bidir = cfg.get(CONF_BIDIRECTIONAL)
        if raw_bidir is not None:
            bidirectional = bool(raw_bidir)
        else:
            bidirectional = who in (1, 2)

        raw_cooldown = cfg.get(CONF_COOLDOWN)
        cooldown = (
            max(0.0, _require_finite_float(raw_cooldown, "cooldown"))
            if raw_cooldown is not None
            else 1.0
        )

        raw_min_delta = cfg.get(CONF_MIN_DELTA)
        min_delta = (
            max(0.0, _require_finite_float(raw_min_delta, "min_delta"))
            if raw_min_delta is not None and str(raw_min_delta).strip() != ""
            else None
        )

        raw_step = cfg.get(CONF_BRIGHTNESS_STEP_PCT)
        brightness_step_pct = (
            min(max(_require_int(raw_step, "brightness_step_pct"), 1), 100)
            if raw_step is not None
            else 10
        )

        default_val = cfg.get(CONF_DEFAULT)
        if isinstance(default_val, float) and not math.isfinite(default_val):
            raise ValueError("default must be finite")

        entity_id = str(cfg.get(CONF_ENTITY_ID) or "").strip() or None
        attribute = str(cfg.get(CONF_ATTRIBUTE) or "").strip() or None
        value_template = str(cfg.get(CONF_VALUE_TEMPLATE) or "").strip() or None

        return cls(
            who=who,
            where=where,
            entity_id=entity_id,
            attribute=attribute,
            dimension=dimension,
            value_template=value_template,
            cooldown=cooldown,
            min_delta=min_delta,
            periodic_send=periodic_send,
            respond_to_read=bool(cfg.get(CONF_RESPOND_TO_READ, True)),
            bidirectional=bidirectional,
            default=default_val,
            on_states=_coerce_on_states(cfg.get(CONF_ON_STATES), entity_id=entity_id),
            turn_on_action=_coerce_action_list(cfg.get(CONF_TURN_ON_ACTION)),
            turn_off_action=_coerce_action_list(cfg.get(CONF_TURN_OFF_ACTION)),
            step_up_action=_coerce_action_list(cfg.get(CONF_STEP_UP_ACTION)),
            step_down_action=_coerce_action_list(cfg.get(CONF_STEP_DOWN_ACTION)),
            brightness_step_pct=brightness_step_pct,
            source=source,
            subentry_id=subentry_id,
        )

    def _anonymized_entity_id(self) -> str | None:
        """Return a domain-preserving anonymized entity_id for diagnostics."""
        if not self.entity_id:
            return None
        domain = self.entity_id.partition(".")[0]
        suffix = f"who{self.who}_{self.where}" if self.where else f"who{self.who}"
        return f"{domain}.exposed_{suffix}"

    def as_diagnostics_dict(self, hass: HomeAssistant | None = None) -> dict[str, Any]:
        """Serialize binding configuration and runtime telemetry for diagnostics."""
        cur_state: str | None = None
        if hass is not None and self.entity_id:
            st = hass.states.get(self.entity_id)
            if st is not None:
                cur_state = st.state
        return {
            "who": self.who,
            "where": self.where,
            "dimension": self.dimension,
            "entity_id": self._anonymized_entity_id(),
            "attribute": self.attribute,
            "current_ha_state": cur_state,
            "cooldown": self.cooldown,
            "min_delta": self.min_delta,
            "periodic_send": self.periodic_send,
            "respond_to_read": self.respond_to_read,
            "bidirectional": self.bidirectional,
            "on_states": list(self.on_states),
            "brightness_step_pct": self.brightness_step_pct,
            "has_custom_actions": any(
                (
                    self.turn_on_action,
                    self.turn_off_action,
                    self.step_up_action,
                    self.step_down_action,
                )
            ),
            "source": self.source,
            "subentry_id": REDACTED if self.subentry_id else None,
            "last_sent_value": self.last_sent_value,
            "last_sent_at": self.last_sent_at,
            "sent_count": self.sent_count,
            "query_reply_count": self.query_reply_count,
            "rx_action_count": self.rx_action_count,
        }


class ExposeManager:
    """Manages state listeners, bus queries, and frame injection for exposed entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        gateway: MyHOMEGatewayHandler | None = None,
        yaml_configs: list[dict[str, Any]] | None = None,
    ) -> None:
        """Initialize the ExposeManager."""
        self.hass = hass
        self.config_entry = config_entry
        runtime = getattr(config_entry, "runtime_data", None)
        if gateway is None and runtime is not None:
            gateway = getattr(runtime, "gateway", None)
        self.gateway: MyHOMEGatewayHandler = gateway  # type: ignore[assignment]
        if yaml_configs is None:
            if runtime is not None and getattr(runtime, "expose", None):
                yaml_configs = list(runtime.expose)
            elif getattr(config_entry, "data", None) and config_entry.data.get(CONF_EXPOSE):
                yaml_configs = list(config_entry.data[CONF_EXPOSE])
            else:
                yaml_configs = []
        self.bindings: list[ExposeBinding] = []
        self._unsub_state: list[CALLBACK_TYPE] = []
        self._unsub_dispatcher: CALLBACK_TYPE | None = None
        self._unsub_secondary_dispatchers: list[CALLBACK_TYPE] = []
        self._subscribed_secondary_macs: set[str] = set()
        self._unsub_periodic: list[CALLBACK_TYPE] = []
        self._cooldown_timers: dict[tuple[int, str, int | None], CALLBACK_TYPE] = {}
        self._stream_timers: dict[tuple[int, str, int | None], CALLBACK_TYPE] = {}
        self._echo_seq: int = 0
        self._tx_echo_guard: dict[str, _EchoGuardEntry] = {}
        self._pre_move_stop_guard: dict[tuple[int, str], _EchoGuardEntry] = {}
        self._last_rx_by_frame: dict[str, tuple[str, float]] = {}
        self._last_translation_rx_by_target: dict[
            tuple[str, int, str], tuple[str, float]
        ] = {}
        self._last_who1_on_translation_at: dict[
            tuple[int, str, int | None], float
        ] = {}
        self._action_scripts: dict[
            tuple[tuple[int, str, int | None], str], Script
        ] = {}
        self._unsub_ha_started: CALLBACK_TYPE | None = None
        self._warned_blocked: set[tuple[tuple[int, str, int | None], str]] = set()
        self._started = False

        self._load_bindings(yaml_configs)

    @property
    def _cooldown_unsubs(self) -> dict[tuple[int, str, int | None], CALLBACK_TYPE]:
        """Return active cooldown timer unsub callbacks."""
        return self._cooldown_timers

    def _load_bindings(self, yaml_configs: list[dict[str, Any]]) -> None:
        """Load bindings from YAML and ConfigSubentries, deduplicating by (who, where, dimension)."""
        seen: dict[tuple[int, str, int | None], ExposeBinding] = {}
        for cfg in yaml_configs:
            try:
                binding = ExposeBinding.from_dict(cfg, source="yaml")
                seen[binding.key] = binding
            except (KeyError, TypeError, ValueError) as err:
                LOGGER.warning("Skipping invalid YAML expose binding %s: %s", cfg, err)

        subentries = getattr(self.config_entry, "subentries", None) or {}
        for sub_id, subentry in subentries.items():
            if getattr(subentry, "subentry_type", None) != SUBENTRY_TYPE_EXPOSE:
                continue
            data = dict(getattr(subentry, "data", None) or {})
            try:
                binding = ExposeBinding.from_dict(
                    data, source="subentry", subentry_id=str(sub_id)
                )
                seen[binding.key] = binding
            except (KeyError, TypeError, ValueError) as err:
                LOGGER.warning(
                    "Skipping invalid subentry expose binding %s: %s", sub_id, err
                )

        self.bindings = list(seen.values())

    @property
    def exposed_addresses(self) -> set[tuple[int, str]]:
        """Return the set of ``(who, where)`` pairs managed as virtual exposed devices."""
        return {
            (b.who, b.where)
            for b in self.bindings
            if b.who in (1, 2, 4, 18) and b.where
        }

    def is_exposed(self, who: int | str, where: str | int | None) -> bool:
        """Return True if ``(who, where)`` is an exposed virtual device on this gateway."""
        try:
            who_int = int(who)
        except (TypeError, ValueError):
            return False
        norm = normalize_expose_where(who_int, where)
        if not norm:
            return False
        return (who_int, norm) in self.exposed_addresses

    def subscribe_secondary_gateways(self) -> None:
        """Subscribe to any shared-bus secondary gateways linked to this primary gateway."""
        if not self._started:
            return
        from .const import DOMAIN

        for other_entry in self.hass.config_entries.async_entries(DOMAIN):
            if other_entry.entry_id == self.config_entry.entry_id:
                continue
            other_rt = getattr(other_entry, "runtime_data", None)
            other_gw = getattr(other_rt, "gateway", None)
            sec_mac = str(getattr(other_gw, "mac", "") or "")
            if (
                other_gw is not None
                and getattr(other_gw, "primary_gateway_mac", None) == self.gateway.mac
                and sec_mac
                and sec_mac not in self._subscribed_secondary_macs
            ):
                self._subscribed_secondary_macs.add(sec_mac)
                self._unsub_secondary_dispatchers.append(
                    async_dispatcher_connect(
                        self.hass,
                        f"myhome_message_{sec_mac}",
                        self._make_secondary_bus_listener(sec_mac),
                    )
                )

    def _make_secondary_bus_listener(self, sec_mac: str) -> Any:
        """Create a secondary-gateway bus listener bound to ``sec_mac``."""

        async def _on_secondary_msg(message: OWNMessage) -> None:
            await self._async_handle_secondary_bus_message(
                message, source_mac=sec_mac
            )

        return _on_secondary_msg

    async def async_start(self) -> None:
        """Subscribe to Home Assistant state changes, bus frames, and periodic timers."""
        pri_mac = getattr(self.gateway, "primary_gateway_mac", None)
        if pri_mac:
            from .const import DOMAIN

            for other_entry in self.hass.config_entries.async_entries(DOMAIN):
                if other_entry.entry_id == self.config_entry.entry_id:
                    continue
                other_rt = getattr(other_entry, "runtime_data", None)
                other_gw = getattr(other_rt, "gateway", None)
                other_mgr = getattr(other_rt, "expose_manager", None)
                if (
                    other_mgr is not None
                    and getattr(other_gw, "mac", None) == pri_mac
                ):
                    other_mgr.subscribe_secondary_gateways()

        if self._started or not self.bindings:
            return
        self._started = True

        # 1. Subscribe to Gateway bus frames (and any shared-bus secondary gateways)
        self._unsub_dispatcher = async_dispatcher_connect(
            self.hass,
            f"myhome_message_{self.gateway.mac}",
            self._async_handle_bus_message,
        )
        self.subscribe_secondary_gateways()

        # 2. Group bindings by entity_id and subscribe to state changes
        by_entity: dict[str, list[ExposeBinding]] = {}
        for binding in self.bindings:
            if binding.entity_id:
                by_entity.setdefault(binding.entity_id, []).append(binding)

        for entity_id, entity_bindings in by_entity.items():
            unsub = async_track_state_change_event(
                self.hass,
                [entity_id],
                self._make_state_listener(entity_bindings),
            )
            self._unsub_state.append(unsub)

        # 3. Start periodic_send timers
        for binding in self.bindings:
            if binding.periodic_send > 0:
                unsub_timer = async_track_time_interval(
                    self.hass,
                    self._make_periodic_callback(binding),
                    dt.timedelta(seconds=binding.periodic_send),
                )
                self._unsub_periodic.append(unsub_timer)

        # 4. Validate and pre-compile custom action Script runners
        await self._async_prepare_action_scripts()

    async def _async_prepare_action_scripts(self) -> None:
        """Validate custom action configs and create Home Assistant Script helpers."""
        for binding in self.bindings:
            for slot_name in (
                "turn_on_action",
                "turn_off_action",
                "step_up_action",
                "step_down_action",
            ):
                raw_actions = getattr(binding, slot_name, None)
                if not raw_actions:
                    continue
                try:
                    schema_validated = cv.SCRIPT_SCHEMA(
                        _stringify_templates(raw_actions)
                    )
                    validated = await async_validate_actions_config(
                        self.hass, schema_validated
                    )
                    self._action_scripts[(binding.key, slot_name)] = Script(
                        self.hass,
                        validated,
                        f"MyHOME Expose WHO={binding.who} WHERE={binding.where} {slot_name}",
                        DOMAIN,
                        running_description=f"MyHOME expose {slot_name} action",
                        logger=LOGGER,
                    )
                except (vol.Invalid, HomeAssistantError, ValueError) as err:
                    LOGGER.error(
                        "Invalid expose %s for WHO=%s WHERE=%s: %s",
                        slot_name,
                        binding.who,
                        binding.where,
                        err,
                    )
                    setattr(binding, slot_name, [])

        if self.hass.state is CoreState.running:
            self._warn_unknown_action_services()
        elif self._unsub_ha_started is None:

            @callback
            def _on_ha_started(_event: Event) -> None:
                self._unsub_ha_started = None
                self._warn_unknown_action_services()

            self._unsub_ha_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, _on_ha_started
            )

    @callback
    def _warn_unknown_action_services(self) -> None:
        """Warn if any configured expose custom action references an unknown service."""
        for binding in self.bindings:
            for slot_name in (
                "turn_on_action",
                "turn_off_action",
                "step_up_action",
                "step_down_action",
            ):
                actions = getattr(binding, slot_name, None)
                if not actions:
                    continue
                for domain, service_name in _iter_static_service_calls(actions):
                    if not self.hass.services.has_service(domain, service_name):
                        LOGGER.warning(
                            "Expose %s for WHO=%s WHERE=%s references unknown service %s.%s",
                            slot_name,
                            binding.who,
                            binding.where,
                            domain,
                            service_name,
                        )

    async def async_stop(self) -> None:
        """Cancel all listeners and pending cooldown/streaming timers."""
        self._started = False
        if self._unsub_ha_started is not None:
            self._unsub_ha_started()
            self._unsub_ha_started = None
        for script in list(self._action_scripts.values()):
            await script.async_unload()
        self._action_scripts.clear()
        if self._unsub_dispatcher is not None:
            self._unsub_dispatcher()
            self._unsub_dispatcher = None
        for unsub in self._unsub_secondary_dispatchers:
            unsub()
        self._unsub_secondary_dispatchers.clear()
        self._subscribed_secondary_macs.clear()
        for unsub in self._unsub_state:
            unsub()
        self._unsub_state.clear()
        for unsub in self._unsub_periodic:
            unsub()
        self._unsub_periodic.clear()
        for cancel in self._cooldown_timers.values():
            cancel()
        self._cooldown_timers.clear()
        for cancel in self._stream_timers.values():
            cancel()
        self._stream_timers.clear()
        self._tx_echo_guard.clear()
        self._pre_move_stop_guard.clear()
        self._last_rx_by_frame.clear()
        self._last_translation_rx_by_target.clear()
        self._last_who1_on_translation_at.clear()
        self._warned_blocked.clear()

    async def async_sync_all(self) -> None:
        """Send an initial state/clock sync for all configured bindings."""
        self._warn_blocked_bindings()
        for binding in self.bindings:
            if binding.who == 13 and binding.periodic_send <= 0:
                continue
            await self._async_send_binding_state(
                binding, high_priority=False, force=True, is_reply=False
            )

    def _make_state_listener(
        self, entity_bindings: list[ExposeBinding]
    ) -> Any:
        """Create a state-change callback for a list of bindings sharing an entity_id."""

        @callback
        def _on_state_change(event: Event) -> None:
            new_state: State | None = event.data.get("new_state")
            if new_state is None:
                return
            for binding in entity_bindings:
                self._schedule_binding_send(binding)

        return _on_state_change

    def _make_periodic_callback(self, binding: ExposeBinding) -> Any:
        """Create a periodic timer callback for a binding."""

        async def _on_periodic(_now: dt.datetime) -> None:
            await self._async_send_binding_state(
                binding, high_priority=False, force=True, is_reply=False
            )

        return _on_periodic

    def _cancel_cooldown_timer(self, key: tuple[int, str, int | None]) -> None:
        """Cancel any pending trailing-edge cooldown timer for ``key``."""
        cancel = self._cooldown_timers.pop(key, None)
        if cancel is not None:
            cancel()

    @callback
    def _schedule_binding_send(self, binding: ExposeBinding) -> None:
        """Send immediately if outside cooldown window, or schedule trailing-edge send."""
        now = time.monotonic()
        key = binding.key
        elapsed = now - binding.last_sent_at
        effective_cooldown = binding.cooldown
        if (
            binding.who == 18
            and binding.dimension == 113
            and binding.stream_expires_at > now
        ):
            effective_cooldown = min(effective_cooldown, 2.0)

        if effective_cooldown <= 0 or binding.last_sent_at == 0.0 or elapsed >= effective_cooldown:
            self._cancel_cooldown_timer(key)
            self.hass.async_create_task(
                self._async_send_binding_state(
                    binding, high_priority=False, force=False, is_reply=False
                )
            )
            return

        # Inside cooldown window: ensure a single trailing-edge timer is armed
        if key in self._cooldown_timers:
            return
        delay = max(0.01, effective_cooldown - elapsed)

        @callback
        def _fire_trailing(_now: Any) -> None:
            self._cooldown_timers.pop(key, None)
            self.hass.async_create_task(
                self._async_send_binding_state(
                    binding, high_priority=False, force=False, is_reply=False
                )
            )

        self._cooldown_timers[key] = async_call_later(self.hass, delay, _fire_trailing)

    def _record_echo_guard(
        self, frame: OWNMessage | str, *, is_confirmation: bool = False
    ) -> list[_EchoGuardEntry]:
        """Record an outgoing frame (and its Command Translation / pre-move equivalents) in the loopback guard."""
        now = time.monotonic()
        expiry = now + TX_ECHO_GUARD_WINDOW_S
        expired_keys = [
            frame_k
            for frame_k, entry in self._tx_echo_guard.items()
            if entry.is_expired(now)
        ]
        for frame_k in expired_keys:
            self._tx_echo_guard.pop(frame_k, None)
        expired_stop_keys = [
            stop_k
            for stop_k, entry in self._pre_move_stop_guard.items()
            if entry.is_expired(now)
        ]
        for stop_k in expired_stop_keys:
            self._pre_move_stop_guard.pop(stop_k, None)

        self._echo_seq += 1
        seq = self._echo_seq
        entries: list[_EchoGuardEntry] = []
        target: tuple[int, str] | None = None

        if isinstance(frame, OWNMessage):
            who = getattr(frame, "who", None)
            what = getattr(frame, "_what", getattr(frame, "what", None))
            msg_where = expose_message_where(frame)
            if isinstance(who, int) and msg_where:
                target = (who, msg_where)
            if is_confirmation and target is not None:
                # An incoming external bus command superseded any earlier completed TX for this target
                done_keys = [
                    frame_k
                    for frame_k, entry in self._tx_echo_guard.items()
                    if entry.target == target
                    and (entry.future is None or entry.future.done())
                ]
                for frame_k in done_keys:
                    self._tx_echo_guard.pop(frame_k, None)
            if who in (1, 2) and isinstance(what, int) and what != 1000 and msg_where:
                trans_entry = _EchoGuardEntry(seq=seq, target=target, expiry=expiry)
                self._tx_echo_guard[f"*{who}*1000#{what}*{msg_where}##"] = trans_entry
                entries.append(trans_entry)
                if who == 2 and what in (1, 2):
                    # 10 gateways (F453, F453AV, F454, F459, F460, F461, H4684,
                    # MH200, MH200N, MyHomeServer1; MH202 emits 1 frame) emit a
                    # one-shot pre-move STOP (*2*1000#0*W##) before a WHO=2 UP/DOWN move frame.
                    stop_entry = _EchoGuardEntry(seq=seq, target=target, expiry=expiry)
                    self._pre_move_stop_guard[(2, msg_where)] = stop_entry
                    entries.append(stop_entry)
            if (
                who == 2
                and bool(getattr(frame, "is_dimension_writing", False))
                and getattr(frame, "dimension", None) == 11
                and msg_where
            ):
                vals = getattr(frame, "dimension_value", None) or []
                if vals:
                    # 6 gateways (F454, F459, F460, F461, MH202, MyHomeServer1)
                    # translate *#2*W*#11#001*LEVEL## into *#2*W*#11#001#1*LEVEL## on the monitor session.
                    lvl_entry = _EchoGuardEntry(seq=seq, target=target, expiry=expiry)
                    self._tx_echo_guard[f"*#2*{msg_where}*#11#001#1*{vals[0]}##"] = (
                        lvl_entry
                    )
                    entries.append(lvl_entry)

        raw_entry = _EchoGuardEntry(seq=seq, target=target, expiry=expiry)
        self._tx_echo_guard[str(frame)] = raw_entry
        entries.append(raw_entry)
        return entries

    def _attach_echo_guard_future(
        self, entries: list[_EchoGuardEntry], fut: asyncio.Future[Any]
    ) -> None:
        """Bind a send-queue delivery future so echo guards stay alive while queued and expire when cancelled."""
        for entry in entries:
            entry.future = fut

        def _on_written_done(done_fut: asyncio.Future[Any]) -> None:
            if done_fut.cancelled():
                for frame_k, entry in list(self._tx_echo_guard.items()):
                    if entry in entries:
                        self._tx_echo_guard.pop(frame_k, None)
                for stop_k, entry in list(self._pre_move_stop_guard.items()):
                    if entry in entries:
                        self._pre_move_stop_guard.pop(stop_k, None)
                return
            refreshed = time.monotonic() + TX_ECHO_GUARD_WINDOW_S
            for entry in entries:
                entry.expiry = max(entry.expiry, refreshed)

        if fut.done():
            _on_written_done(fut)
        else:
            fut.add_done_callback(_on_written_done)

    def _is_echo_guarded(
        self, message: OWNMessage, *, source_mac: str | None = None
    ) -> bool:
        """Return True if ``message`` is a loopback or translation echo of a frame sent by ExposeManager."""
        now = time.monotonic()
        src = source_mac or str(getattr(self.gateway, "mac", "") or "primary")
        raw_frame = str(message)
        who = getattr(message, "who", None)
        eff_what = getattr(message, "effective_what", None)
        msg_where = expose_message_where(message)

        if who == 2 and msg_where:
            stop_entry = self._pre_move_stop_guard.get((2, msg_where))
            if stop_entry is not None:
                if stop_entry.is_expired(now):
                    self._pre_move_stop_guard.pop((2, msg_where), None)
                elif eff_what == 0 and src not in stop_entry.seen_sources:
                    # Consume the one-shot pre-move STOP echo for this gateway source
                    if stop_entry.future is None or stop_entry.future.done():
                        stop_entry.seen_sources.add(src)
                        if not self._subscribed_secondary_macs:
                            self._pre_move_stop_guard.pop((2, msg_where), None)
                    return True
                elif eff_what in (1, 2) and (
                    stop_entry.future is None or stop_entry.future.done()
                ):
                    # Move echo arrived; pre-move STOP window is over
                    self._pre_move_stop_guard.pop((2, msg_where), None)

        entry = self._tx_echo_guard.get(raw_frame)
        if entry is None:
            return False
        if entry.is_expired(now):
            self._tx_echo_guard.pop(raw_frame, None)
            return False
        if src in entry.seen_sources:
            return False
        if entry.future is not None and not entry.future.done():
            return True

        is_translation = bool(getattr(message, "is_translation", False)) or (
            who == 2
            and bool(getattr(message, "is_dimension_writing", False))
            and getattr(message, "dimension", None) == 11
            and (getattr(message, "_dimension_param", None) or []) == ["001", "1"]
        )
        # Mark this echo (and any older completed entries for the same target) consumed for src.
        # A translation echo (*WHO*1000#WHAT*W##) may precede a raw loopback echo (*WHO*WHAT*W##),
        # so keep the sibling raw entry alive until the raw echo arrives or is superseded.
        for frame_k, candidate in list(self._tx_echo_guard.items()):
            if (
                candidate is entry
                or (not is_translation and candidate.seq == entry.seq)
                or (
                    entry.target is not None
                    and candidate.target == entry.target
                    and candidate.seq < entry.seq
                    and (candidate.future is None or candidate.future.done())
                )
            ):
                candidate.seen_sources.add(src)
                if not self._subscribed_secondary_macs:
                    self._tx_echo_guard.pop(frame_k, None)
        return True

    async def _async_dispatch_frames(
        self,
        frames: list[OWNCommand],
        *,
        high_priority: bool,
        is_confirmation: bool = False,
    ) -> None:
        """Record frames in the echo guard and queue them on the gateway."""
        for frame in frames:
            entries = self._record_echo_guard(frame, is_confirmation=is_confirmation)
            if high_priority:
                fut = await self.gateway.send(frame)
            else:
                fut = await self.gateway.send_status_request(frame)
            if isinstance(fut, asyncio.Future):
                self._attach_echo_guard_future(entries, fut)

    def _effective_profile(self, who: int) -> Any:
        """Return the active GatewayProfile for ``who``, accounting for shared-bus delegation."""
        return effective_expose_profile(self.gateway, who)

    def _injection_block_reason(
        self, who: int, where: str | None = None
    ) -> str | None:
        """Return why the gateway carrying ``who`` cannot take expose frames, or None when it can."""
        return injection_block_reason(self._effective_profile(who), who, where)

    @callback
    def _warn_blocked_bindings(self) -> None:
        """Warn once per binding and reason when its gateway cannot take its frames."""
        for binding in self.bindings:
            reason = self._injection_block_reason(binding.who, binding.where)
            if reason is None or (binding.key, reason) in self._warned_blocked:
                continue
            self._warned_blocked.add((binding.key, reason))
            LOGGER.warning(
                "Expose WHO=%s WHERE=%s dimension=%s (%s) is disabled: %s. Nothing is sent for this binding.",
                binding.who,
                binding.where,
                binding.dimension,
                binding.entity_id,
                reason,
            )

    def _resolve_raw_value(
        self, binding: ExposeBinding
    ) -> tuple[Any, State | None]:
        """Resolve the raw value (and HA State object) for a binding."""
        if binding.who == 13:
            return dt_util.now(), None

        state = (
            self.hass.states.get(binding.entity_id)
            if binding.entity_id
            else None
        )
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            if binding.default is not None:
                raw: Any = binding.default
            else:
                return None, state
        elif binding.attribute:
            raw = state.attributes.get(binding.attribute)
            if raw is None:
                if binding.default is not None:
                    raw = binding.default
                elif (
                    binding.who == 1
                    and binding.attribute == "brightness"
                    and state.state.strip().lower() not in binding.on_states
                ):
                    raw = 0
                elif (
                    binding.who == 2
                    and binding.attribute == "current_position"
                    and state.state.strip().lower() in ("closed", "open")
                ):
                    raw = 0 if state.state.strip().lower() == "closed" else 100
                else:
                    return None, state
        else:
            raw = state.state

        if binding.value_template:
            try:
                tpl = Template(binding.value_template, self.hass)
                raw = tpl.async_render(
                    {
                        "value": raw,
                        "state": state,
                        "entity_id": binding.entity_id,
                    },
                    parse_result=False,
                )
            except Exception as err:
                LOGGER.warning(
                    "Failed rendering expose value_template for %s: %s",
                    binding.entity_id,
                    err,
                )
                return None, state

        return raw, state

    def _build_frames(
        self,
        binding: ExposeBinding,
        *,
        force: bool,
        is_reply: bool,
        query_dimension: int | None = None,
    ) -> tuple[list[OWNCommand], Any]:
        """Build OpenWebNet frame(s) and normalized value for ``binding``."""
        raw, state = self._resolve_raw_value(binding)
        if raw is None:
            return [], None

        if binding.who == 1:
            if isinstance(raw, bool):
                is_on = raw
            else:
                raw_str = str(raw).strip().lower()
                is_on = raw_str in binding.on_states or raw_str in ("true", "1")

            frames: list[OWNCommand] = []
            # Check if brightness reporting is requested or queried
            brightness_pct: int | None = None
            if binding.attribute == "brightness" or binding.dimension == 1 or query_dimension == 1:
                try:
                    from_ha_brightness = (
                        state is not None
                        and state.attributes.get("brightness") is not None
                        and (binding.attribute in (None, "brightness"))
                    )
                    if binding.attribute == "brightness":
                        b_cand: Any = raw
                    elif (
                        state is not None
                        and state.attributes.get("brightness") is not None
                    ):
                        b_cand = state.attributes.get("brightness")
                    else:
                        b_cand = 100 if is_on else 0
                    if isinstance(b_cand, bool):
                        raise ValueError("boolean brightness")
                    b_raw = float(b_cand)
                    if not math.isfinite(b_raw):
                        raise ValueError("non-finite brightness")
                    if from_ha_brightness and not binding.value_template:
                        brightness_pct = round(min(max(b_raw, 0.0), 255.0) * 100.0 / 255.0)
                    else:
                        brightness_pct = round(min(max(b_raw, 0.0), 100.0))
                    is_on = brightness_pct > 0
                except (TypeError, ValueError, OverflowError):
                    brightness_pct = 100 if is_on else 0

            who1_val_key: tuple[bool, int | None] = (is_on, brightness_pct)
            if not force and binding.last_sent_value == who1_val_key:
                return [], None

            profile = self._effective_profile(1)
            supports_dim_resp = bool(
                getattr(profile, "supports_dimension_response_injection", False)
            )
            if query_dimension == 1 and brightness_pct is not None:
                frames.append(
                    OWNLightingCommand.report_brightness(binding.where, brightness_pct)
                    if supports_dim_resp
                    else OWNLightingCommand.set_brightness(
                        binding.where, brightness_pct
                    )
                )
            else:
                frames.append(
                    OWNLightingCommand.switch_on(binding.where)
                    if is_on
                    else OWNLightingCommand.switch_off(binding.where)
                )
                if brightness_pct is not None and (
                    binding.attribute == "brightness" or binding.dimension == 1
                ):
                    if supports_dim_resp:
                        frames.append(
                            OWNLightingCommand.report_brightness(
                                binding.where, brightness_pct
                            )
                        )
                    elif brightness_pct > 0:
                        frames.append(
                            OWNLightingCommand.set_brightness(
                                binding.where, brightness_pct
                            )
                        )
            return frames, who1_val_key

        if binding.who == 2:
            raw_str = str(raw).strip().lower()
            pos_pct: int | None = None
            if state is not None and "current_position" in state.attributes:
                pos_pct = _parse_position_pct(state.attributes["current_position"])
            elif not isinstance(raw, bool):
                pos_pct = _parse_position_pct(raw)

            if raw_str in ("opening", "up"):
                shutter_cmd = OWNAutomationCommand.raise_shutter(binding.where)
                state_code = 11
            elif raw_str in ("closing", "down"):
                shutter_cmd = OWNAutomationCommand.lower_shutter(binding.where)
                state_code = 12
            else:
                shutter_cmd = OWNAutomationCommand.stop_shutter(binding.where)
                state_code = 10

            reports_pos = (
                binding.attribute == "current_position"
                or binding.dimension in (10, 11)
                or query_dimension in (10, 11)
            )
            who2_val_key: tuple[str, int | None] = (
                str(shutter_cmd),
                pos_pct if reports_pos else None,
            )
            if not force and binding.last_sent_value == who2_val_key:
                return [], None

            profile = self._effective_profile(2)
            supports_dim_resp = bool(
                getattr(profile, "supports_dimension_response_injection", False)
            )
            if query_dimension in (10, 11) and pos_pct is not None:
                return [
                    OWNAutomationCommand.report_shutter_level(
                        binding.where, pos_pct, state=state_code
                    )
                    if supports_dim_resp
                    else OWNAutomationCommand.set_shutter_level(binding.where, pos_pct)
                ], who2_val_key

            frames = [shutter_cmd]
            if pos_pct is not None and (
                binding.attribute == "current_position" or binding.dimension in (10, 11)
            ):
                frames.append(
                    OWNAutomationCommand.report_shutter_level(
                        binding.where, pos_pct, state=state_code
                    )
                    if supports_dim_resp
                    else OWNAutomationCommand.set_shutter_level(binding.where, pos_pct)
                )
            return frames, who2_val_key

        if binding.who == 4:
            if self._injection_block_reason(4, binding.where) is not None:
                return [], None
            supports_dim_resp = (
                getattr(
                    self._effective_profile(4),
                    "supports_dimension_response_injection",
                    None,
                )
                is True
            )
            if isinstance(raw, bool):
                return [], None
            try:
                fval = float(raw)
            except (TypeError, ValueError, OverflowError):
                return [], None
            if not math.isfinite(fval) or not -99.9 <= fval <= 99.9:
                return [], None
            temp_c = round(fval, 1)

            if not force and binding.last_sent_value is not None:
                if binding.min_delta is not None:
                    if abs(temp_c - float(binding.last_sent_value)) < binding.min_delta:
                        return [], None
                elif temp_c == binding.last_sent_value:
                    return [], None

            if supports_dim_resp:
                return [OWNHeatingCommand.report_temperature(binding.where, temp_c)], temp_c
            return [OWNHeatingCommand.write_temperature(binding.where, temp_c)], temp_c

        if binding.who == 18:
            if self._injection_block_reason(18) is not None:
                return [], None
            if isinstance(raw, bool):
                return [], None
            try:
                val = float(raw)
            except (TypeError, ValueError, OverflowError):
                return [], None
            if not math.isfinite(val) or val < 0.0:
                return [], None

            dim = binding.dimension if binding.dimension is not None else 113
            if state is not None and not binding.value_template:
                unit = str(state.attributes.get("unit_of_measurement") or "").strip()
                if dim == 113 and unit.lower() == "kw":
                    val *= 1000.0
                elif dim in (51, 52, 53, 54) and unit.lower() == "kwh":
                    val *= 1000.0
            if not math.isfinite(val):
                return [], None

            rounded = round(val)
            if not force and binding.last_sent_value is not None:
                if binding.min_delta is not None:
                    if abs(val - float(binding.last_sent_value)) < binding.min_delta:
                        return [], None
                elif rounded == round(float(binding.last_sent_value)):
                    return [], None

            cmd: OWNCommand
            if dim == 113:
                cmd = OWNEnergyCommand.report_active_power(binding.where, rounded)
            elif dim == 51:
                cmd = OWNEnergyCommand.report_total_energy(binding.where, rounded)
            elif dim == 52:
                cmd = OWNEnergyCommand.report_current_month_energy(binding.where, rounded)
            elif dim == 53:
                cmd = OWNEnergyCommand.report_partial_month_energy(binding.where, rounded)
            elif dim == 54:
                cmd = OWNEnergyCommand.report_partial_day_energy(binding.where, rounded)
            else:
                return [], None
            return [cmd], val

        if binding.who == 13:
            now_dt = raw if isinstance(raw, dt.datetime) else dt_util.now()
            tz_name = str(self.hass.config.time_zone or "UTC")
            dim = query_dimension if query_dimension is not None else (binding.dimension if binding.dimension is not None else 22)
            try:
                if is_reply:
                    if dim == 0:
                        cmd = OWNGatewayCommand.report_time(now_dt, tz_name)
                    elif dim == 1:
                        cmd = OWNGatewayCommand.report_date(now_dt, tz_name)
                    else:
                        cmd = OWNGatewayCommand.report_datetime(now_dt, tz_name)
                else:
                    if dim == 0:
                        cmd = OWNGatewayCommand.set_time(now_dt, tz_name)
                    elif dim == 1:
                        cmd = OWNGatewayCommand.set_date(now_dt, tz_name)
                    else:
                        cmd = OWNGatewayCommand.set_datetime(now_dt, tz_name)
            except ValueError:
                return [], None
            return [cmd], now_dt.isoformat()

        return [], None

    async def _async_send_binding_state(
        self,
        binding: ExposeBinding,
        *,
        high_priority: bool,
        force: bool,
        is_reply: bool,
        query_dimension: int | None = None,
    ) -> None:
        """Build and send OpenWebNet frame(s) for ``binding``."""
        frames, sent_val = self._build_frames(
            binding,
            force=force,
            is_reply=is_reply,
            query_dimension=query_dimension,
        )
        if not frames:
            return
        binding.last_sent_value = sent_val
        binding.last_sent_at = time.monotonic()
        binding.sent_count += len(frames)
        if is_reply:
            binding.query_reply_count += 1
        await self._async_dispatch_frames(
            frames, high_priority=high_priority, is_confirmation=is_reply
        )

    async def _async_call_service(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any],
        *,
        binding: ExposeBinding | None = None,
    ) -> None:
        """Invoke a Home Assistant service, containing runtime errors per binding."""
        try:
            await self.hass.services.async_call(
                domain, service, service_data, blocking=False
            )
        except (HomeAssistantError, vol.Invalid) as err:
            LOGGER.error(
                "Expose service call %s.%s failed for WHO=%s WHERE=%s: %s",
                domain,
                service,
                binding.who if binding is not None else "?",
                binding.where if binding is not None else "?",
                err,
            )

    async def _async_run_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        binding: ExposeBinding | None = None,
        slot: str = "custom_action",
    ) -> None:
        """Execute a Home Assistant action sequence via Home Assistant's Script helper."""
        if not actions:
            return

        script: Script | None = None
        ephemeral = False
        if binding is not None:
            script = self._action_scripts.get((binding.key, slot))

        if script is None:
            try:
                schema_validated = cv.SCRIPT_SCHEMA(
                    _stringify_templates(actions)
                )
                validated = await async_validate_actions_config(
                    self.hass, schema_validated
                )
                script = Script(
                    self.hass,
                    validated,
                    (
                        f"MyHOME Expose WHO={binding.who} WHERE={binding.where} {slot}"
                        if binding is not None
                        else f"MyHOME Expose {slot}"
                    ),
                    DOMAIN,
                    running_description=f"MyHOME expose {slot} action",
                    logger=LOGGER,
                )
                if binding is not None and self._started:
                    self._action_scripts[(binding.key, slot)] = script
                else:
                    ephemeral = True
            except (vol.Invalid, HomeAssistantError, ValueError) as err:
                LOGGER.error(
                    "Invalid expose %s for WHO=%s WHERE=%s: %s",
                    slot,
                    binding.who if binding is not None else "?",
                    binding.where if binding is not None else "?",
                    err,
                )
                return

        run_vars: dict[str, Any] = {}
        if binding is not None:
            run_vars["who"] = binding.who
            run_vars["where"] = binding.where
            if binding.entity_id:
                run_vars["entity_id"] = binding.entity_id
                run_vars["this"] = TemplateStateFromEntityId(
                    self.hass, binding.entity_id
                )

        try:
            await script.async_run(run_variables=run_vars, context=Context())
        except (HomeAssistantError, vol.Invalid) as err:
            LOGGER.error(
                "Expose %s failed for WHO=%s WHERE=%s: %s",
                slot,
                binding.who if binding is not None else "?",
                binding.where if binding is not None else "?",
                err,
            )
        finally:
            if ephemeral:
                await script.async_unload()

    async def _async_execute_who1_on(self, binding: ExposeBinding) -> None:
        """Execute HA turn-on or custom action for a WHO=1 virtual actuator."""
        binding.rx_action_count += 1
        if binding.turn_on_action:
            await self._async_run_actions(
                binding.turn_on_action, binding=binding, slot="turn_on_action"
            )
            return
        if not binding.entity_id:
            return
        domain = binding.entity_id.split(".", 1)[0]
        state = self.hass.states.get(binding.entity_id)
        if domain == "media_player" and state is not None and state.state == "paused":
            await self._async_call_service(
                "media_player",
                "media_play",
                {"entity_id": binding.entity_id},
                binding=binding,
            )
            return
        target_domain = (
            domain
            if self.hass.services.has_service(domain, "turn_on")
            else "homeassistant"
        )
        await self._async_call_service(
            target_domain,
            "turn_on",
            {"entity_id": binding.entity_id},
            binding=binding,
        )

    async def _async_execute_who1_off(self, binding: ExposeBinding) -> None:
        """Execute HA turn-off or custom action for a WHO=1 virtual actuator."""
        binding.rx_action_count += 1
        if binding.turn_off_action:
            await self._async_run_actions(
                binding.turn_off_action, binding=binding, slot="turn_off_action"
            )
            return
        if not binding.entity_id:
            return
        domain = binding.entity_id.split(".", 1)[0]
        target_domain = (
            domain
            if self.hass.services.has_service(domain, "turn_off")
            else "homeassistant"
        )
        await self._async_call_service(
            target_domain,
            "turn_off",
            {"entity_id": binding.entity_id},
            binding=binding,
        )

    async def _async_execute_who1_step(
        self, binding: ExposeBinding, *, up: bool
    ) -> None:
        """Execute HA step-up/step-down or custom action for a WHO=1 virtual dimmer."""
        binding.rx_action_count += 1
        custom = binding.step_up_action if up else binding.step_down_action
        if custom:
            slot = "step_up_action" if up else "step_down_action"
            await self._async_run_actions(custom, binding=binding, slot=slot)
            return
        if not binding.entity_id:
            return
        domain = binding.entity_id.split(".", 1)[0]
        if domain == "light":
            delta = (
                binding.brightness_step_pct if up else -binding.brightness_step_pct
            )
            await self._async_call_service(
                "light",
                "turn_on",
                {
                    "entity_id": binding.entity_id,
                    "brightness_step_pct": delta,
                },
                binding=binding,
            )
        elif domain == "media_player":
            await self._async_call_service(
                "media_player",
                "volume_up" if up else "volume_down",
                {"entity_id": binding.entity_id},
                binding=binding,
            )
        elif domain == "cover":
            await self._async_call_service(
                "cover",
                "open_cover" if up else "close_cover",
                {"entity_id": binding.entity_id},
                binding=binding,
            )

    def _who1_binding_supports_step_up(self, binding: ExposeBinding) -> bool:
        """Return True when a WHO=1 binding can step up on repeated 1000#1 hold frames."""
        if binding.step_up_action:
            return True
        if not binding.entity_id:
            return False
        state = self.hass.states.get(binding.entity_id)
        if state is None:
            return False
        domain = binding.entity_id.split(".", 1)[0]
        if domain in ("media_player", "cover"):
            return True
        if domain == "light":
            modes = state.attributes.get("supported_color_modes")
            if (
                isinstance(modes, (list, tuple, set, frozenset))
                and modes
                and set(modes) <= {"onoff"}
            ):
                return False
            return True
        return False

    def _who1_binding_is_on_for_hold_step(self, binding: ExposeBinding) -> bool:
        """Return True when the bound entity is already in an active/on state (or action-only)."""
        if not binding.entity_id:
            return bool(binding.step_up_action)
        state = self.hass.states.get(binding.entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        norm_state = state.state.strip().lower()
        if norm_state in binding.on_states:
            return True
        return binding.entity_id.startswith("cover.") and norm_state == "opening"

    async def _async_handle_secondary_bus_message(
        self, message: OWNMessage, *, source_mac: str | None = None
    ) -> None:
        """Handle bus frames from a shared-bus secondary gateway for delegated WHOs."""
        who = getattr(message, "who", None)
        delegated_away = getattr(self.gateway, "delegated_away_whos", None)
        if isinstance(delegated_away, (set, frozenset, list, tuple)) and who in delegated_away:
            await self._async_handle_bus_message(message, source_mac=source_mac)

    async def _async_handle_bus_message(
        self, message: OWNMessage, *, source_mac: str | None = None
    ) -> None:
        """Handle incoming bus frames for query replies and bidirectional actuator control."""
        src = source_mac or str(getattr(self.gateway, "mac", None) or "primary")
        if self._is_echo_guarded(message, source_mac=src):
            return

        now = time.monotonic()
        raw_frame = str(message)
        prev_rx = self._last_rx_by_frame.get(raw_frame)
        if (
            prev_rx is not None
            and prev_rx[0] != src
            and (now - prev_rx[1]) < CROSS_GATEWAY_RX_DEDUP_S
        ):
            return

        who = getattr(message, "who", None)
        is_translation = bool(getattr(message, "is_translation", False))
        msg_where = (
            expose_message_where(message) if who in EXPOSE_SUPPORTED_WHOS else ""
        )
        if who in EXPOSE_SUPPORTED_WHOS:
            rx_target_key = (src, who, msg_where)
            if is_translation:
                prev_trans = self._last_translation_rx_by_target.get(rx_target_key)
                if (
                    prev_trans is not None
                    and prev_trans[0] == raw_frame
                    and (now - prev_trans[1]) < SAME_GATEWAY_TRANSLATION_RETRY_S
                ):
                    return
                self._last_translation_rx_by_target[rx_target_key] = (raw_frame, now)
                if len(self._last_translation_rx_by_target) > 64:
                    self._last_translation_rx_by_target = {
                        k: v
                        for k, v in self._last_translation_rx_by_target.items()
                        if (now - v[1]) < 5.0
                    }
            else:
                self._last_translation_rx_by_target.pop(rx_target_key, None)

        self._last_rx_by_frame[raw_frame] = (src, now)
        if len(self._last_rx_by_frame) > 64:
            self._last_rx_by_frame = {
                k: v for k, v in self._last_rx_by_frame.items() if (now - v[1]) < 2.0
            }

        if who not in EXPOSE_SUPPORTED_WHOS:
            return
        is_status_req = bool(getattr(message, "is_status_request", False))
        is_dim_req = bool(getattr(message, "is_dimension_request", False))
        is_dim_write = bool(getattr(message, "is_dimension_writing", False))
        dim = getattr(message, "dimension", None)
        eff_what = getattr(message, "effective_what", None)
        allow_scope = (
            not is_status_req
            and not is_dim_req
            and not is_dim_write
            and (
                (who == 1 and eff_what in (0, 1))
                or (who == 2 and eff_what in (0, 1, 2))
            )
        )

        for binding in self.bindings:
            if binding.who != who:
                continue

            # ── 1. WHO=13 Clock Queries (*#13**0##, *#13**1##, *#13**22##) ────
            if who == 13:
                if (
                    binding.respond_to_read
                    and is_dim_req
                    and dim in EXPOSE_CLOCK_DIMENSIONS
                    and (binding.dimension == dim or binding.dimension == 22)
                ):
                    await self._async_send_binding_state(
                        binding,
                        high_priority=True,
                        force=True,
                        is_reply=True,
                        query_dimension=dim,
                    )
                continue

            if not _where_matches_binding(
                who, binding.where, msg_where, allow_scope=allow_scope
            ):
                continue

            # ── 2. Status & Dimension Read Queries (*#WHO*WHERE...##) ─────────
            if is_status_req or is_dim_req:
                if not binding.respond_to_read:
                    continue
                if who == 1 and (is_status_req or dim == 1):
                    await self._async_send_binding_state(
                        binding,
                        high_priority=True,
                        force=True,
                        is_reply=True,
                        query_dimension=dim,
                    )
                elif who == 2 and (is_status_req or dim in (10, 11)):
                    await self._async_send_binding_state(
                        binding,
                        high_priority=True,
                        force=True,
                        is_reply=True,
                        query_dimension=dim,
                    )
                elif who == 4 and (is_status_req or dim == 0):
                    await self._async_send_binding_state(
                        binding,
                        high_priority=True,
                        force=True,
                        is_reply=True,
                        query_dimension=0,
                    )
                elif who == 18 and is_dim_req and dim == binding.dimension:
                    await self._async_send_binding_state(
                        binding,
                        high_priority=True,
                        force=True,
                        is_reply=True,
                        query_dimension=dim,
                    )
                elif (
                    who == 18
                    and is_dim_req
                    and dim == 1200
                    and binding.dimension == 113
                    and self._injection_block_reason(18) is None
                ):
                    now_m = time.monotonic()
                    remaining = (
                        max(1, min(255, round((binding.stream_expires_at - now_m) / 60.0)))
                        if binding.stream_expires_at > now_m
                        else 0
                    )
                    reply = OWNEnergyCommand.report_streaming_state(
                        binding.where, duration=remaining
                    )
                    binding.sent_count += 1
                    binding.query_reply_count += 1
                    await self._async_dispatch_frames(
                        [reply], high_priority=True, is_confirmation=True
                    )
                continue

            # ── 3. WHO=18 Dimension 1200 Streaming Handshake ──────────────────
            if who == 18 and is_dim_write and dim == 1200:
                if not binding.respond_to_read or self._injection_block_reason(18) is not None:
                    continue
                if binding.dimension == 113:
                    duration = getattr(message, "stream_duration", None)
                    if duration is None:
                        vals = getattr(message, "dimension_value", [])
                        duration = int(vals[0]) if vals and str(vals[0]).isdigit() else 0
                    duration = min(max(int(duration), 0), 255)
                    dim_params = getattr(message, "_dimension_param", None) or []
                    energy_type = (
                        int(dim_params[0])
                        if dim_params and str(dim_params[0]).isdigit()
                        else 1
                    )
                    if not 1 <= energy_type <= 4:
                        continue
                    confirm: OWNCommand = OWNEnergyCommand.report_streaming_state(
                        binding.where, duration=duration, energy_type=energy_type
                    )
                    await self._async_dispatch_frames(
                        [confirm], high_priority=True, is_confirmation=True
                    )
                    old_stream_cancel = self._stream_timers.pop(binding.key, None)
                    if old_stream_cancel is not None:
                        old_stream_cancel()
                    if duration > 0:
                        binding.stream_expires_at = time.monotonic() + duration * 60.0
                        await self._async_send_binding_state(
                            binding,
                            high_priority=True,
                            force=True,
                            is_reply=True,
                        )
                        b_ref = binding
                        et_ref = energy_type

                        @callback
                        def _on_stream_expired(_now: Any) -> None:
                            self._stream_timers.pop(b_ref.key, None)
                            b_ref.stream_expires_at = 0.0
                            end_frame = OWNEnergyCommand.report_streaming_state(
                                b_ref.where, duration=0, energy_type=et_ref
                            )
                            self.hass.async_create_task(
                                self._async_dispatch_frames(
                                    [end_frame],
                                    high_priority=False,
                                    is_confirmation=True,
                                )
                            )

                        self._stream_timers[binding.key] = async_call_later(
                            self.hass, duration * 60.0, _on_stream_expired
                        )
                    else:
                        binding.stream_expires_at = 0.0
                continue

            # ── 4. Bidirectional Virtual Actuator Commands (WHO=1 & WHO=2) ───
            if not binding.bidirectional:
                continue

            if who == 1:
                if is_dim_write and dim in (1, 4):
                    self._last_who1_on_translation_at.pop(binding.key, None)
                    vals = getattr(message, "dimension_value", [])
                    if vals and str(vals[0]).isdigit() and 0 <= int(vals[0]) <= 200:
                        self._cancel_cooldown_timer(binding.key)
                        raw_lvl = int(vals[0])
                        pct = raw_lvl - 100 if raw_lvl >= 100 else raw_lvl
                        profile = self._effective_profile(1)
                        supports_dim_resp = bool(
                            getattr(
                                profile,
                                "supports_dimension_response_injection",
                                False,
                            )
                        )
                        if supports_dim_resp:
                            confirm_frames: list[OWNCommand] = [
                                OWNLightingCommand.switch_on(binding.where)
                                if pct > 0
                                else OWNLightingCommand.switch_off(binding.where),
                                OWNLightingCommand.report_brightness(
                                    binding.where, pct
                                ),
                            ]
                        elif pct > 0:
                            confirm_frames = [
                                OWNLightingCommand.switch_on(binding.where),
                                OWNLightingCommand.set_brightness(binding.where, pct),
                            ]
                        else:
                            confirm_frames = [
                                OWNLightingCommand.switch_off(binding.where),
                            ]
                        binding.last_sent_value = (pct > 0, pct)
                        binding.last_sent_at = time.monotonic()
                        binding.sent_count += len(confirm_frames)
                        await self._async_dispatch_frames(
                            confirm_frames, high_priority=True, is_confirmation=True
                        )
                        if binding.entity_id and binding.entity_id.startswith("light."):
                            binding.rx_action_count += 1
                            await self._async_call_service(
                                "light",
                                "turn_on" if pct > 0 else "turn_off",
                                (
                                    {"entity_id": binding.entity_id, "brightness_pct": pct}
                                    if pct > 0
                                    else {"entity_id": binding.entity_id}
                                ),
                                binding=binding,
                            )
                    continue

                if eff_what == 1:
                    is_p2p_hold_candidate = (
                        is_translation
                        and _where_matches_binding(
                            1, binding.where, msg_where, allow_scope=False
                        )
                        and self._who1_binding_supports_step_up(binding)
                    )
                    if is_p2p_hold_candidate:
                        prev_on_at = self._last_who1_on_translation_at.get(binding.key)
                        self._last_who1_on_translation_at[binding.key] = now
                        if (
                            prev_on_at is not None
                            and WHO1_TRANSLATION_HOLD_MIN_S
                            <= (now - prev_on_at)
                            <= WHO1_TRANSLATION_HOLD_REPEAT_S
                            and self._who1_binding_is_on_for_hold_step(binding)
                        ):
                            await self._async_execute_who1_step(binding, up=True)
                            continue
                    else:
                        self._last_who1_on_translation_at.pop(binding.key, None)

                    self._cancel_cooldown_timer(binding.key)
                    confirm = OWNLightingCommand.switch_on(binding.where)
                    binding.last_sent_value = (True, None)
                    binding.last_sent_at = time.monotonic()
                    binding.sent_count += 1
                    await self._async_dispatch_frames(
                        [confirm], high_priority=True, is_confirmation=True
                    )
                    await self._async_execute_who1_on(binding)
                elif eff_what == 0:
                    self._last_who1_on_translation_at.pop(binding.key, None)
                    self._cancel_cooldown_timer(binding.key)
                    confirm = OWNLightingCommand.switch_off(binding.where)
                    binding.last_sent_value = (
                        False,
                        0
                        if (binding.attribute == "brightness" or binding.dimension == 1)
                        else None,
                    )
                    binding.last_sent_at = time.monotonic()
                    binding.sent_count += 1
                    await self._async_dispatch_frames(
                        [confirm], high_priority=True, is_confirmation=True
                    )
                    await self._async_execute_who1_off(binding)
                elif eff_what == 30:
                    self._last_who1_on_translation_at.pop(binding.key, None)
                    await self._async_execute_who1_step(binding, up=True)
                elif eff_what == 31:
                    self._last_who1_on_translation_at.pop(binding.key, None)
                    await self._async_execute_who1_step(binding, up=False)
                elif isinstance(eff_what, int) and 2 <= eff_what <= 10:
                    self._last_who1_on_translation_at.pop(binding.key, None)
                    self._cancel_cooldown_timer(binding.key)
                    pct = COARSE_PRESET_TO_PERCENT[eff_what]
                    confirm = OWNLightingCommand.switch_on(binding.where)
                    binding.last_sent_value = (True, pct)
                    binding.last_sent_at = time.monotonic()
                    binding.sent_count += 1
                    await self._async_dispatch_frames(
                        [confirm], high_priority=True, is_confirmation=True
                    )
                    if binding.entity_id and binding.entity_id.startswith("light."):
                        binding.rx_action_count += 1
                        await self._async_call_service(
                            "light",
                            "turn_on",
                            {"entity_id": binding.entity_id, "brightness_pct": pct},
                            binding=binding,
                        )
                    else:
                        await self._async_execute_who1_on(binding)

            elif who == 2:
                reports_pos = (
                    binding.attribute == "current_position"
                    or binding.dimension in (10, 11)
                )
                if is_dim_write and dim in (10, 11):
                    vals = getattr(message, "dimension_value", [])
                    raw_pct_val = vals[1] if len(vals) >= 2 else (vals[0] if vals else None)
                    if (
                        raw_pct_val is not None
                        and str(raw_pct_val).isdigit()
                        and 0 <= int(raw_pct_val) <= 100
                    ):
                        self._cancel_cooldown_timer(binding.key)
                        pct = int(raw_pct_val)
                        profile = self._effective_profile(2)
                        supports_dim_resp = bool(
                            getattr(
                                profile,
                                "supports_dimension_response_injection",
                                False,
                            )
                        )
                        confirm = (
                            OWNAutomationCommand.report_shutter_level(
                                binding.where, pct, state=10
                            )
                            if supports_dim_resp
                            else OWNAutomationCommand.set_shutter_level(
                                binding.where, pct
                            )
                        )
                        stop_cmd = OWNAutomationCommand.stop_shutter(binding.where)
                        binding.last_sent_value = (
                            str(stop_cmd),
                            pct if reports_pos else None,
                        )
                        binding.last_sent_at = time.monotonic()
                        binding.sent_count += 1
                        await self._async_dispatch_frames(
                            [confirm], high_priority=True, is_confirmation=True
                        )
                        if binding.entity_id and binding.entity_id.startswith("cover."):
                            binding.rx_action_count += 1
                            await self._async_call_service(
                                "cover",
                                "set_cover_position",
                                {"entity_id": binding.entity_id, "position": pct},
                                binding=binding,
                            )
                    continue

                cur_state_obj = (
                    self.hass.states.get(binding.entity_id)
                    if binding.entity_id
                    else None
                )
                cur_pos: int | None = (
                    _parse_position_pct(cur_state_obj.attributes.get("current_position"))
                    if reports_pos and cur_state_obj is not None
                    else None
                )

                if eff_what == 1:
                    self._cancel_cooldown_timer(binding.key)
                    confirm = OWNAutomationCommand.raise_shutter(binding.where)
                    binding.last_sent_value = (str(confirm), cur_pos)
                    binding.last_sent_at = time.monotonic()
                    binding.sent_count += 1
                    await self._async_dispatch_frames(
                        [confirm], high_priority=True, is_confirmation=True
                    )
                    binding.rx_action_count += 1
                    if binding.turn_on_action:
                        await self._async_run_actions(
                            binding.turn_on_action,
                            binding=binding,
                            slot="turn_on_action",
                        )
                    elif binding.entity_id:
                        domain = binding.entity_id.split(".", 1)[0]
                        await self._async_call_service(
                            "cover" if domain == "cover" else "homeassistant",
                            "open_cover" if domain == "cover" else "turn_on",
                            {"entity_id": binding.entity_id},
                            binding=binding,
                        )
                elif eff_what == 2:
                    self._cancel_cooldown_timer(binding.key)
                    confirm = OWNAutomationCommand.lower_shutter(binding.where)
                    binding.last_sent_value = (str(confirm), cur_pos)
                    binding.last_sent_at = time.monotonic()
                    binding.sent_count += 1
                    await self._async_dispatch_frames(
                        [confirm], high_priority=True, is_confirmation=True
                    )
                    binding.rx_action_count += 1
                    if binding.turn_off_action:
                        await self._async_run_actions(
                            binding.turn_off_action,
                            binding=binding,
                            slot="turn_off_action",
                        )
                    elif binding.entity_id:
                        domain = binding.entity_id.split(".", 1)[0]
                        await self._async_call_service(
                            "cover" if domain == "cover" else "homeassistant",
                            "close_cover" if domain == "cover" else "turn_off",
                            {"entity_id": binding.entity_id},
                            binding=binding,
                        )
                elif eff_what == 0:
                    self._cancel_cooldown_timer(binding.key)
                    confirm = OWNAutomationCommand.stop_shutter(binding.where)
                    binding.last_sent_value = (str(confirm), cur_pos)
                    binding.last_sent_at = time.monotonic()
                    binding.sent_count += 1
                    await self._async_dispatch_frames(
                        [confirm], high_priority=True, is_confirmation=True
                    )
                    if binding.entity_id and binding.entity_id.startswith("cover."):
                        binding.rx_action_count += 1
                        await self._async_call_service(
                            "cover",
                            "stop_cover",
                            {"entity_id": binding.entity_id},
                            binding=binding,
                        )

    handle_bus_message = _async_handle_bus_message

    def as_diagnostics(self) -> list[dict[str, Any]]:
        """Return diagnostics list for all configured bindings."""
        return [b.as_diagnostics_dict(self.hass) for b in self.bindings]

