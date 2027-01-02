"""Support for MyHome covers."""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import time
from collections.abc import Callable, Coroutine, Iterable, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.cover import (
    DOMAIN as PLATFORM,
)
from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
    CoverEntityStateAttribute,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_MAC,
    CONF_NAME,
    STATE_CLOSED,
    STATE_CLOSING,
    STATE_OFF,
    STATE_ON,
    STATE_OPEN,
    STATE_OPENING,
    STATE_UNAVAILABLE,
)
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import service as service_helper
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData
from homeassistant.util import dt as dt_util
from OWNd.message import (
    OWNAutomationCommand,
    OWNAutomationEvent,
    OWNLightingCommand,
    OWNMessage,
)

from .access_policy import (
    AccessConfig,
    AccessController,
    AccessExecutionAborted,
    Effect,
    Intent,
    PulseOutcome,
)
from .actuator_lock import (
    actuator_locks_of,
    apply_actuator_lock_state,
    is_who1_status_poll_reply,
    split_point_key,
    who1_bus_gateways,
)
from .const import (
    BUS_ROUTING,
    CALIBRATION_MAX_MOTOR_PULSE,
    CALIBRATION_MAX_RUN,
    CALIBRATION_MIN_MOTOR_PULSE,
    CALIBRATION_MIN_RUN,
    CALIBRATION_RUN_TIMEOUT,
    CALIBRATION_SETTLE,
    CONF_ACCESS,
    CONF_ADVANCED_COVERS,
    CONF_ADVANCED_SHUTTER,
    CONF_CLOSED_TILT_POSITIONS,
    CONF_COVER_MIN_POSITION_DELTAS,
    CONF_COVER_TRAVEL_TIMES,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_ENTITY_NAME,
    CONF_EXPLICIT_KINEMATICS,
    CONF_EXPLICIT_TRAVEL_TIME,
    CONF_MANUFACTURER,
    CONF_MEMBERS,
    CONF_MIN_CYCLE_TIME,
    CONF_MIN_MOTOR_PULSE,
    CONF_MIN_POSITION_DELTA,
    CONF_OPEN_TILT_POSITION,
    CONF_PIN_CODE,
    CONF_PULSE_DURATION,
    CONF_SLAT_TILT,
    CONF_SLAT_TIME,
    CONF_STATE_SENSOR,
    CONF_STOP_BEFORE_MOVE,
    CONF_STRATEGY,
    CONF_TILT_END_ANGLE,
    CONF_TILT_START_ANGLE,
    CONF_TRAVEL_TIME,
    CONF_WHO,
    DEFAULT_MIN_CYCLE_TIME,
    DEFAULT_MIN_MOTOR_PULSE,
    DEFAULT_PULSE_DURATION,
    DEFAULT_SLAT_TIME,
    DEFAULT_TRAVEL_TIME,
    DOMAIN,
    EVENT_COVER_CALIBRATION,
    EXPLICIT_COVER_KINEMATICS_KEYS,
    LOGGER,
    MAX_MIN_POSITION_DELTA,
    MAX_SLAT_TIME,
    MIN_MIN_POSITION_DELTA,
    MIN_SLAT_TIME,
    SERVICE_ACKNOWLEDGE_COVER_FAULT,
    SERVICE_CALIBRATE_COVER,
    SERVICE_CANCEL_COVER_REQUEST,
    SERVICE_RESET_COVER_TRAVEL_TIME,
    SERVICE_SET_COVER_TRAVEL_TIME,
    SIGNAL_COVER_MIN_POSITION_DELTA,
)
from .cover_calibration import (
    CalibrationCutoff,
    CalibrationInterrupted,
    CoverCalibrationHub,
    _actuator_cutoff,
    _calibration_lock,
    _gateway_key,
    _normalize_mac,
    _record_calibration_frame,
    _stored_calibration,
    async_stop_cover_calibration,
    get_calibration_hub,
    get_last_calibration_trace,
)
from .cover_geometry import model_name, motion_from_settings
from .cover_motion import (
    DEFAULT_TILT_GEOMETRY,
    DIM10_REST_TOLERANCE,
    ECHO_WINDOW,
    END_SETTLE_MARGIN,
    END_STOP_TOLERANCE,
    M0_RELAY_HOLD_WINDOW,
    MOTOR_START_DELAY,
    MOTOR_STOP_DELAY,
    PRE_MOVE_STOP_SETTLE_DELAY,
    TILT_ELAPSED_EPSILON,
    WRITE_TIMEOUT,
    ZIGBEE_ECHO_WINDOW,
    CoverMotionModel,
    MotionPosition,
    TiltGeometry,
    accumulate_drift_bound,
    close_tilt_target,
    compute_bounded_settle_travel,
    compute_freeze_position,
    compute_interpolated_position,
    compute_run_duration,
    is_in_echo_window,
    pulse_below_minimum,
    resolve_tilt_geometry,
    slat_min_step_pulse,
    tilt_semantic_opening,
    travel_for,
    validate_slat_pulse_budget,
)
from .cover_motion import (
    MIN_POSITION_DELTA as MIN_POSITION_DELTA,
)
from .cover_motion import (
    SEGMENT_STOP_DRIFT as SEGMENT_STOP_DRIFT,
)
from .cover_motion import (
    SEGMENT_TRAVEL_DRIFT_FACTOR as SEGMENT_TRAVEL_DRIFT_FACTOR,
)
from .cover_motion_runtime import CoverMotionTracker
from .cover_profiles import (
    DATA_KEY,
    ProfileError,
    bind_cover,
    cover_device_id_for_unique_id,
    get_store,
    has_complete_panel_timing,
    write_native_timing,
)
from .cover_settings import resolve
from .cover_strategies import (
    CoverKinematicsStrategy,
    NativePositionStrategy,
    SimpleUpDownStopStrategy,
    VenetianTiltStrategy,
    clamp_slat_time,
    resolve_cover_strategy,
)
from .cover_translation import CoverTranslationRelay, event_age
from .data import MyHOMEConfigEntry, get_runtime_data
from .discovery import (
    Address,
    DeviceContext,
    PlatformDiscovery,
    _routed_symbolic_config,
    config_for,
    default_known_keys,
    parse_unique_id,
    prune_companions_for_removed_entity,
)
from .frame_safety import resolve_effective_target
from .gateway import (
    FrameScheduler,
    MyHOMEGatewayHandler,
    gateway_emits_cover_pre_move_stop,
    gateway_forwards_all_dim10_levels,
)
from .ignored import IgnoredAddresses
from .myhome_device import MyHOMEEntity, extra_where_attributes, gateway_address_family
from .panel import panel_calibration_url, panel_cover_calibration_url
from .repairs import (
    async_create_cover_cutoff_issue,
    async_delete_cover_cutoff_issue,
    async_sync_legacy_cover_cutoff_issues,
    resolve_cover_label,
)
from .typing_compat import (
    COVER_SERVICE_ARG_POSITION,
    COVER_SERVICE_ARG_TILT_POSITION,
    as_any,
)
from .where_grammar import (
    ZIGBEE_BROADCAST_WHERE_RE,
    automation_dim10_info,
    canonical_point_spelling,
    effective_message_where,
    expose_message_where,
    is_zigbee_where,
    normalize_where,
    parse_zigbee_group_where,
)

if TYPE_CHECKING:
    from .cover_scope import CoverFamily, CoverScope, MyHOMEScopeCover

PARALLEL_UPDATES = 0

# Cadence of the cosmetic state-republish ticker while a timed curtain run is in
# progress, so the UI slider animates instead of jumping from start to end value.
LIVE_POSITION_REFRESH_INTERVAL = timedelta(seconds=1)

# Delivery of the OFF that ends a software pulse (any `pulse_duration` other than 0.5 s).
OFF_ATTEMPTS = 3
OFF_RETRY_DELAY = 1.0
OFF_SETTLE_DELAY = 0.2

# Grace window after a bare `*#*1##` (`_empty_reply`) status probe before concluding
# no late event-session status frame followed.
_EMPTY_PROBE_GRACE_S = 0.25

# Failsafe ceiling for an interactive guided manual timing run (covers M=2 300 s + margin).
MANUAL_TIMING_RUN_TIMEOUT = CALIBRATION_MAX_RUN + 30.0

# Longest an impulse-cover frame may wait for its write confirmation, the bound a
# door-entry unlock has (lock.LOCK_WRITE_TIMEOUT, MyHOME#835): a pulse written long after
# the request would move the gate when nobody is watching any more, so it is withdrawn.
IMPULSE_WRITE_TIMEOUT = 15.0
# An ON frame of the cover's own relay is the cover's pulse for as long as that relay can
# still be closed: the hardware pulse lasts 0.5 s and its status has always been ignored
# for 1.0 s; a software pulse lasts `pulse_duration` (up to 2.0 s), and the light read-back
# of `gateway_confirm` asks for the relay's status 1.5 s after the acknowledgement.
IMPULSE_ECHO_MIN = 1.0
IMPULSE_ECHO_MARGIN = 0.5

_clamp_slat_time = clamp_slat_time

# Minimum elapsed seconds before an uncalibrated / M=0-capped actuator's per-actuator
# stop (*2*0*WHERE##) after a scope move counts as a genuine ~60 s M=0 relay cutoff.
_SCOPE_END_STOP_M0_MIN_ELAPSED: float = 55.0


class _MoveSuperseded(Exception):
    """An in-flight pre-move stop or echo-window wait ended without starting motion."""

# Known standard timed relay actuators that do not implement OpenWebNet Dimension 10 position reporting
# (Encyclopedia OWN-DEV-0022/0023/0098/0141/0153: F411 family and flush-mounted 4671/2 / AM5851/2 relays).
_STANDARD_TIMED_SHUTTER_MODELS = (
    "F411",
    "BT-F411",
    "003842",
    "003843",
    "003844",
    "003848",
    "H4671/2",
    "L4671/2",
    "N4671/2",
    "NT4671/2",
    "HC4671/2",
    "HS4671/2",
    "HD4671/2",
    "AM5851/2",
)


def _motion_fingerprint(model: CoverMotionModel) -> dict[str, float]:
    """The motion model a stored position was estimated with, as kept across restarts."""
    return {key: round(float(value), 6) for key, value in dataclasses.asdict(model).items()}


def _is_standard_timed_shutter_model(model: str | None) -> bool:
    """Return True if ``model`` identifies a standard timed relay actuator without Dimension 10."""
    if not isinstance(model, str):
        return False
    normalized = model.strip().upper()
    return bool(normalized) and normalized.startswith(_STANDARD_TIMED_SHUTTER_MODELS)


_TIMED_TRAVEL_ATTR_KEYS: tuple[str, ...] = (
    "cover_motion_model",
    "opening_time",
    "closing_time",
    "travel_time",
    "travel_time_down",
    "travel_time_up",
    "min_motor_pulse",
    "calibration_source",
    "calibrated_at",
    "motion_started_at",
    "last_run_seconds",
    "last_run_direction",
    "last_run_ended_at",
    "copied_from",
)


def _ordered_cover_option_keys(device_id: str) -> tuple[str, ...]:
    """Return ordered option-storage keys for a cover ``device_id`` (exact, unprefixed, prefixed, canonical/legacy 000X)."""
    raw = str(device_id)
    dev_str = raw[2:] if raw.startswith("2-") else raw
    candidates: list[str] = [raw, dev_str, f"2-{dev_str}"]
    if (canonical := _canonical_from_zero_padded(dev_str)) is not None:
        candidates.extend((canonical, f"2-{canonical}"))
    if (legacy := _legacy_zero_padded_key(dev_str)) is not None:
        candidates.extend((legacy, f"2-{legacy}"))
    return tuple(dict.fromkeys(candidates))


def _is_stored_advanced_cover(config_entry: Any, device_id: str) -> bool:
    """Return True when this cover was previously auto-detected as Dimension 10 native."""
    options = getattr(config_entry, "options", None) or {}
    stored = options.get(CONF_ADVANCED_COVERS)
    if not isinstance(stored, Mapping):
        return False
    return any(stored.get(k) is True for k in _ordered_cover_option_keys(device_id))


def _normalize_bus_interface(raw: Any) -> str | None:
    """Normalize an optional F422 interface identifier (e.g. ``'1'`` -> ``'01'``)."""
    if not isinstance(raw, (str, int)) or isinstance(raw, bool):
        return None
    text = str(raw)
    if not text:
        return None
    return text.zfill(2) if text.isdigit() else text


def _message_has_calibrated_dim10(message: Any) -> bool:
    """Return True if ``message`` carries a calibrated point-to-point WHO=2 Dimension 10 level (0..100)."""
    if message is None or getattr(message, "is_translation", False) is True:
        return False
    if (
        getattr(message, "_family", None) == "REQUEST"
        or getattr(message, "_message_type", None) == "STATUS_REQUEST"
    ):
        return False
    if (
        getattr(message, "is_general", False) is True
        or getattr(message, "is_area", False) is True
        or getattr(message, "is_group", False) is True
    ):
        return False
    if (
        str(getattr(message, "who", None)) != "2"
        or getattr(message, "dimension", None) != 10
        or ZIGBEE_BROADCAST_WHERE_RE.fullmatch(effective_message_where(message) or "")
        or getattr(message, "is_position_unknown", False) is True
    ):
        return False
    position = getattr(message, "current_position", None)
    return (
        isinstance(position, int)
        and not isinstance(position, bool)
        and 0 <= position <= 100
    )


def _has_explicit_travel_time(cfg: Mapping[str, Any]) -> bool:
    """Return True when ``travel_time`` was explicitly configured in YAML."""
    return CONF_TRAVEL_TIME in cfg and bool(cfg.get(CONF_EXPLICIT_TRAVEL_TIME, True))


def _can_auto_promote_advanced(
    cfg: Mapping[str, Any],
    calibration: Mapping[str, Any] | None,
    scope: Any,
) -> bool:
    """Return True when a cover has no explicit kinematics config or stored calibration."""
    if scope is not None:
        return False
    has_explicit_kinematics = (
        bool(cfg[CONF_EXPLICIT_KINEMATICS])
        if CONF_EXPLICIT_KINEMATICS in cfg
        else any(key in cfg for key in EXPLICIT_COVER_KINEMATICS_KEYS)
    )
    if has_explicit_kinematics:
        return False
    if _is_standard_timed_shutter_model(cfg.get(CONF_DEVICE_MODEL)):
        return False
    if calibration and (
        (calibration.get("down") and calibration.get("up"))
        or calibration.get("min_motor_pulse") is not None
    ):
        return False
    return True


def _panel_session_holds_bus(session: Any) -> bool:
    """Return True while a panel calibration session is active, saving, or awaiting stop confirmation."""
    if session is None:
        return False
    reservation = getattr(session, "reservation", None)
    return bool(
        getattr(session, "active", True)
        or getattr(session, "writing", None) is not None
        or getattr(session, "phase", None) == "saving"
        or getattr(reservation, "pending", False)
    )


def _release_idle_panel_session(session: Any) -> None:
    """Close an interrupted-at-rest panel session so it releases its cover and store."""
    if (
        session is None
        or _panel_session_holds_bus(session)
        or getattr(session, "closed", False)
        or getattr(session, "phase", None) != "interrupted"
    ):
        return
    close = getattr(session, "close", None)
    if callable(close):
        close("cancelled", send_stop=False)


def _has_panel_cover_settings(store: Any, unique_id: str | None) -> bool:
    """An assigned profile or local positioning settings keep the timed model authoritative."""
    record = store.data["covers"].get(unique_id, {})
    return bool(store.profile(unique_id) or record.get("overrides")
                or record.get("travel_cm") is not None or record.get("slats") is not None)

def resolve_cover_min_position_delta(
    config_entry: Any,
    device_id: str,
    cfg: Mapping[str, Any] | None = None,
) -> int:
    """Resolve the minimum position step (%) for a native cover (UI option > YAML > default)."""
    options = getattr(config_entry, "options", None) or {}
    stored = options.get(CONF_COVER_MIN_POSITION_DELTAS)
    if isinstance(stored, Mapping):
        for key in _ordered_cover_option_keys(device_id):
            raw = stored.get(key)
            if (
                isinstance(raw, int)
                and not isinstance(raw, bool)
                and MIN_MIN_POSITION_DELTA <= raw <= MAX_MIN_POSITION_DELTA
            ):
                return raw
    if isinstance(cfg, Mapping) and CONF_MIN_POSITION_DELTA in cfg:
        try:
            return max(
                MIN_MIN_POSITION_DELTA,
                min(MAX_MIN_POSITION_DELTA, int(cfg[CONF_MIN_POSITION_DELTA])),
            )
        except (TypeError, ValueError):
            pass
    return MIN_POSITION_DELTA


def is_native_point_cover(
    hass: HomeAssistant | None,
    config_entry: MyHOMEConfigEntry | None,
    gateway_mac: str,
    device_id: str,
    entity_id: str | None = None,
) -> bool:
    """Return True when ``device_id`` is a point-to-point WHO=2 native cover."""
    from .cover_scope import CoverScope

    address = Address.from_device_id(device_id)
    if CoverScope.of(address.where, address.interface) is not None:
        return False
    if hass is not None:
        if entity_id is None:
            ent_reg = er.async_get(hass)
            raw_entry_mac = (
                config_entry.data.get(CONF_MAC) if config_entry is not None else None
            )
            entry_mac = str(raw_entry_mac) if raw_entry_mac else ""
            for mac in dict.fromkeys(m for m in (gateway_mac, entry_mac) if m):
                entity_id = ent_reg.async_get_entity_id(
                    "cover", DOMAIN, f"{mac}-2-{device_id}"
                ) or ent_reg.async_get_entity_id(
                    "cover", DOMAIN, f"{mac}-{device_id}"
                )
                if entity_id is not None:
                    break
        if entity_id and (state := hass.states.get(entity_id)) is not None:
            if (
                "min_position_delta" in state.attributes
                and "travel_time" not in state.attributes
            ):
                return True
    runtime = get_runtime_data(config_entry) if config_entry is not None else None
    cover_platforms = runtime.platforms.get("cover", {}) if runtime is not None else {}
    cfg = config_for(
        cover_platforms, address, device_id, f"2-{address.key}", f"2-{address.clean_key}"
    )
    if cfg.get(CONF_STRATEGY) == "native":
        return True
    if cfg.get(CONF_STRATEGY) in ("timed", "simple", "venetian"):
        return False
    if bool(cfg.get(CONF_ADVANCED_SHUTTER, cfg.get("advanced_shutter", False))):
        return True
    if _is_stored_advanced_cover(config_entry, device_id):
        return _can_auto_promote_advanced(
            cfg, _stored_calibration(config_entry, device_id), None
        )
    return False


def is_explicit_simple_cover(
    config_entry: MyHOMEConfigEntry | None,
    device_id: str,
) -> bool:
    """Return True when ``device_id`` is configured with explicit ``strategy: simple``."""
    runtime = get_runtime_data(config_entry) if config_entry is not None else None
    if runtime is None:
        return False
    raw_covers = runtime.entities.get(PLATFORM)
    if isinstance(raw_covers, Mapping):
        for key in _ordered_cover_option_keys(device_id):
            live = raw_covers.get(key)
            if live is not None:
                return getattr(live, "_strategy_name", None) == "simple"
    cover_platforms = runtime.platforms.get(PLATFORM, {})
    address = Address.from_device_id(device_id)
    cfg = config_for(
        cover_platforms, address, *_ordered_cover_option_keys(device_id)
    )
    if not cfg:
        cfg = _routed_symbolic_config(cover_platforms, address, "2")
    return cfg.get(CONF_STRATEGY) == "simple"


def _legacy_zero_padded_key(device_id: str) -> str | None:
    """Return the legacy 4-digit ``00XX`` key for canonical ``01``..``09`` covers, if any."""
    base, sep, rest = str(device_id).partition("#")
    if rest != "9" and len(base) == 2 and base[0] == "0" and base[1] != "0":
        return f"00{base}{sep}{rest}"
    return None


def _canonical_from_zero_padded(device_id: str) -> str | None:
    """Return canonical ``0X`` key when ``device_id`` is a legacy 4-digit ``000X`` cover key."""
    base, sep, rest = str(device_id).partition("#")
    if rest != "9" and len(base) == 4 and base.startswith("00") and base[2] == "0" and base[3] != "0":
        return f"{base[2:]}{sep}{rest}"
    return None


def cleanup_removed_cover_state(
    hass: HomeAssistant | None,
    entry: ConfigEntry | None,
    device_id: str,
) -> None:
    """Idempotently drop persisted per-cover options and calibration repair issues on deletion."""
    if (
        entry is None
        or not isinstance(getattr(entry, "entry_id", None), str)
        or hass is None
        or not hasattr(hass, "config_entries")
    ):
        return
    key = str(device_id)
    dev_str = key[2:] if key.startswith("2-") else key
    keys_to_drop = set(_ordered_cover_option_keys(key))
    options = dict(getattr(entry, "options", None) or {})
    changed = False
    for option_key in (
        CONF_ADVANCED_COVERS,
        CONF_COVER_MIN_POSITION_DELTAS,
        CONF_COVER_TRAVEL_TIMES,
    ):
        stored = options.get(option_key)
        if isinstance(stored, Mapping) and any(k in stored for k in keys_to_drop):
            updated = {k: v for k, v in stored.items() if k not in keys_to_drop}
            if updated:
                options[option_key] = updated
            else:
                options.pop(option_key, None)
            changed = True
    if changed and (
        not callable(getattr(hass.config_entries, "async_get_entry", None))
        or hass.config_entries.async_get_entry(entry.entry_id) is not None
    ):
        hass.config_entries.async_update_entry(entry, options=options)
    issue_keys = dict.fromkeys(
        k
        for k in (
            key,
            dev_str,
            _canonical_from_zero_padded(dev_str),
            _legacy_zero_padded_key(dev_str),
        )
        if k
    )
    for issue_key in issue_keys:
        async_delete_cover_cutoff_issue(hass, entry.entry_id, issue_key)
    async_sync_cover_calibration_issues(hass, entry)


def _add_active_unique_id(
    active_unique_ids: dict[str, set[str]],
    dev_id: str,
    unique_id: str,
) -> None:
    """Index ``unique_id`` under ``dev_id`` and its canonical ``0X`` alias if zero-padded."""
    active_unique_ids.setdefault(dev_id, set()).add(unique_id)
    if (canonical := _canonical_from_zero_padded(dev_id)) is not None:
        active_unique_ids.setdefault(canonical, set()).add(unique_id)


def _cover_candidate_unique_ids(
    store: Any,
    dev_key: str,
    raw_dev_id: str,
    live_cov: Any,
    active_unique_ids: Mapping[str, set[str]],
) -> set[str]:
    """Return all panel-store unique_id keys that can identify ``dev_key``."""
    candidates: set[str] = set(active_unique_ids.get(dev_key, ()))
    live_uid = getattr(live_cov, "unique_id", None) if live_cov is not None else None
    if isinstance(live_uid, str) and live_uid:
        candidates.add(live_uid)
    for key in (dev_key, raw_dev_id, _legacy_zero_padded_key(dev_key)):
        if key:
            native_uid = store.native_identity(key)
            if native_uid:
                candidates.add(native_uid)
    return candidates


def async_sync_cover_calibration_issues(
    hass: HomeAssistant | None, config_entry: ConfigEntry | None
) -> None:
    """Sync fixable legacy-cutoff repair issues for stored cover travel times."""
    from .cover_scope import CoverScope

    if (
        hass is None
        or config_entry is None
        or not isinstance(getattr(config_entry, "entry_id", None), str)
    ):
        return
    options = getattr(config_entry, "options", None)
    stored = options.get(CONF_COVER_TRAVEL_TIMES) if isinstance(options, Mapping) else None
    store = hass.data.get(DATA_KEY, {}).get(config_entry.entry_id)
    if store is not None and store.loaded:
        stored = store.data["native_fallbacks"]
    if not isinstance(stored, Mapping):
        stored = {}

    ignored = IgnoredAddresses.from_config_entry(config_entry)
    runtime = get_runtime_data(config_entry)
    live_covers: dict[str, Any] = {}
    if runtime is not None:
        raw_covers = runtime.entities.get(PLATFORM)
        if isinstance(raw_covers, Mapping):
            for dev_key, cov in raw_covers.items():
                if str(getattr(cov, "_who", "2")) == "2":
                    live_covers[str(dev_key)] = cov

    entry_data = getattr(config_entry, "data", None)
    entry_mac = str(entry_data.get(CONF_MAC, "")) if isinstance(entry_data, Mapping) else ""
    gw_mac = runtime.mac if runtime is not None else entry_mac

    # Build map of active (non-deleted, non-disabled) WHO=2 covers -> (entity_id, live_name)
    active_covers: dict[str, tuple[str | None, str]] = {}
    active_unique_ids: dict[str, set[str]] = {}
    disabled_cover_ids: set[str] = set()
    ent_reg: er.EntityRegistry | None = None
    registered_any = False
    try:
        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
        for reg_entry in er.async_entries_for_config_entry(ent_reg, config_entry.entry_id):
            if reg_entry.domain != PLATFORM or not reg_entry.unique_id:
                continue
            registered_any = True
            who, dev_id = parse_unique_id(reg_entry.unique_id, gw_mac, entry_mac)
            entry_who = who if who is not None else "2"
            if entry_who != "2" or not dev_id:
                continue
            if reg_entry.disabled_by is not None:
                disabled_cover_ids.add(dev_id)
                continue
            live_cov = live_covers.get(dev_id)
            dev_entry = dev_reg.async_get(reg_entry.device_id) if reg_entry.device_id else None
            compat_name = getattr(reg_entry, "compat_name", None)
            cover_name = (
                reg_entry.name
                or (compat_name if isinstance(compat_name, str) and compat_name else None)
                or ((dev_entry.name_by_user or dev_entry.name) if dev_entry is not None else None)
                or (getattr(live_cov, "_display_name", None) if live_cov is not None else None)
                or reg_entry.original_name
                or f"Cover {Address.from_device_id(dev_id).suffix}"
            )
            active_covers[dev_id] = (reg_entry.entity_id, str(cover_name))
            _add_active_unique_id(active_unique_ids, dev_id, reg_entry.unique_id)
    except Exception as err:  # pragma: no cover - defensive for minimal test harnesses
        LOGGER.debug("Could not enumerate cover registry for cutoff issue sync: %s", err)

    for dev_id, live_cov in live_covers.items():
        if dev_id in active_covers or dev_id in disabled_cover_ids:
            continue
        cov_reg = getattr(live_cov, "registry_entry", None)
        if cov_reg is not None and getattr(cov_reg, "disabled_by", None) is not None:
            continue
        cov_eid = getattr(live_cov, "entity_id", None)
        if registered_any and ent_reg is not None and cov_eid and ent_reg.async_get(cov_eid) is None:
            continue
        cover_name = (
            getattr(live_cov, "_display_name", None)
            or f"Cover {Address.from_device_id(dev_id).suffix}"
        )
        active_covers[dev_id] = (cov_eid, str(cover_name))
        cov_uid = getattr(live_cov, "unique_id", None)
        if isinstance(cov_uid, str) and cov_uid:
            _add_active_unique_id(active_unique_ids, dev_id, cov_uid)

    flagged: list[dict[str, Any]] = []
    seen_dev_keys: set[str] = set()
    for raw_dev_id, record in stored.items():
        if not isinstance(record, Mapping):
            continue
        if record.get("source") not in (None, "measured"):
            continue
        raw_down = record.get("down")
        raw_up = record.get("up")
        down_val = (
            float(raw_down)
            if isinstance(raw_down, (int, float)) and not isinstance(raw_down, bool)
            else None
        )
        up_val = (
            float(raw_up)
            if isinstance(raw_up, (int, float)) and not isinstance(raw_up, bool)
            else None
        )
        if down_val is None and up_val is None:
            continue
        down_cutoff = _actuator_cutoff(down_val) if down_val is not None else None
        up_cutoff = _actuator_cutoff(up_val) if up_val is not None else None
        if down_cutoff is None and up_cutoff is None:
            continue

        dev_key = str(raw_dev_id)
        if (canonical := _canonical_from_zero_padded(dev_key)) is not None:
            if canonical in stored:
                continue
            if dev_key not in active_covers and canonical in active_covers:
                dev_key = canonical
        if dev_key not in active_covers or dev_key in seen_dev_keys:
            continue

        addr = Address.from_device_id(dev_key)
        if CoverScope.of(addr.where, addr.interface) is not None:
            continue
        if ignored.is_ignored(2, addr.where, addr.interface):
            continue

        entity_id, cover_name = active_covers[dev_key]
        live_cov = live_covers.get(dev_key)
        if (
            getattr(live_cov, "_advanced", False)
            or (live_cov is not None and getattr(live_cov, "_strategy_name", None) == "simple")
            or _is_stored_advanced_cover(config_entry, dev_key)
            or is_explicit_simple_cover(config_entry, dev_key)
            or is_native_point_cover(
                hass, config_entry, gw_mac, dev_key, entity_id=entity_id
            )
            or (
                store is not None
                and store.loaded
                and any(
                    has_complete_panel_timing(store, uid)
                    for uid in _cover_candidate_unique_ids(
                        store, dev_key, str(raw_dev_id), live_cov, active_unique_ids
                    )
                )
            )
        ):
            continue

        seen_dev_keys.add(dev_key)
        flagged.append(
            {
                "device_id": dev_key,
                "entity_id": entity_id,
                "name": cover_name,
                "down": down_val,
                "up": up_val,
            }
        )

    async_sync_legacy_cover_cutoff_issues(hass, config_entry.entry_id, flagged)
    if store is not None and store.loaded:
        for uid in set(store.data["assignments"]) | set(store.data["covers"]):
            if not has_complete_panel_timing(store, uid):
                continue
            panel_dev_id = cover_device_id_for_unique_id(
                hass, config_entry.entry_id, uid, store.covers.get(uid)
            )
            if panel_dev_id:
                async_delete_cover_cutoff_issue(
                    hass, config_entry.entry_id, panel_dev_id
                )


class _AdminPlatformEntityServiceRegistrar:
    """Register admin-only platform entity services across HA 2026.8 and HA >= 2026.9."""

    def __init__(self, platform: entity_platform.EntityPlatform) -> None:
        self._platform = platform

    def async_register_platform_entity_service(
        self,
        hass: HomeAssistant,
        service_domain: str,
        service_name: str,
        *,
        entity_domain: str,
        schema: Any,
        func: str,
    ) -> None:
        """Register an entity service requiring an administrator user (or system context)."""
        if hass.services.has_service(service_domain, service_name):
            return
        if (
            "admin_only"
            in inspect.signature(
                service_helper.async_register_platform_entity_service
            ).parameters
        ):
            service_helper.async_register_platform_entity_service(
                hass,
                service_domain,
                service_name,
                admin_only=True,
                entity_domain=entity_domain,
                schema=schema,
                func=func,
            )
            return

        async def _handle_admin_entity_service(call: ServiceCall) -> None:
            await service_helper.entity_service_call(
                hass,
                self._platform.domain_platform_entities,
                func,
                call,
            )

        service_helper.async_register_admin_service(
            hass,
            service_domain,
            service_name,
            _handle_admin_entity_service,
            schema=as_any(cv.make_entity_service_schema(schema)),
        )


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Set up the covers of a gateway: WHO=2 shutters and WHO=1 impulse covers."""
    from .cover_scope import CoverFamily, CoverScope, MyHOMEScopeCover

    runtime = config_entry.runtime_data
    runtime.entities.setdefault(PLATFORM, {})
    mac = config_entry.data[CONF_MAC]
    gateway = runtime.gateway
    # Read migrated timings before discovery can select a native strategy. bind_cover
    # runs after construction, which is too late for a first Dimension 10 report.
    profile_store = get_store(hass, config_entry.entry_id)
    async with profile_store.lock:
        await profile_store.load()
    if runtime.calibration_hub is None:
        runtime.calibration_hub = get_calibration_hub(runtime.gateway)
    family = CoverFamily()

    def cover_registry_address(target_who: str) -> Callable[[er.RegistryEntry], Address | None]:
        def address_of(entry: er.RegistryEntry) -> Address | None:
            who, device_id = parse_unique_id(entry.unique_id or "", gateway.mac, mac)
            entry_who = who if who is not None else "2"
            if entry_who != target_who:
                return None
            return Address.from_device_id(device_id)

        return address_of

    is_zb_gw = gateway_address_family(gateway) == "zigbee"

    def ghost_shutter(_entry: er.RegistryEntry, ctx: DeviceContext) -> bool:
        if not is_zb_gw or ctx.cfg:
            return False
        inv = getattr(gateway, "zigbee_inventory", None)
        fn = getattr(inv, "is_non_actuator_where", None)
        return callable(fn) and fn(ctx.address.where) is True

    def accept_shutter(ctx: DeviceContext) -> bool:
        if ctx.source == "yaml" or ctx.cfg:
            return str(ctx.cfg.get(CONF_WHO, "2")) == "2"
        if is_zb_gw:
            inv = getattr(gateway, "zigbee_inventory", None)
            fn = getattr(inv, "is_non_actuator_where", None)
            if callable(fn) and fn(ctx.address.where) is True:
                return False
        return True

    def accept_impulse(ctx: DeviceContext) -> bool:
        return ctx.source != "bus" and str(ctx.cfg.get(CONF_WHO, "2")) == "1"

    configured_impulse_keys: set[str] = set()
    for dev_id, cfg in runtime.platforms.get(PLATFORM, {}).items():
        if not isinstance(cfg, Mapping) or str(cfg.get(CONF_WHO, "2")) != "1":
            continue
        addr = Address.from_config(str(dev_id), dict(cfg))
        configured_impulse_keys.update({addr.key, addr.clean_key})

    def stale_impulse_registry_entry(_entry: er.RegistryEntry, ctx: DeviceContext) -> bool:
        """Prune removed YAML-only WHO=1 impulse cover entries so they never stay unavailable or block lights."""
        return ctx.address.key not in configured_impulse_keys and ctx.address.clean_key not in configured_impulse_keys

    def build(ctx: DeviceContext) -> MyHOMECover:
        cfg = ctx.cfg
        kwargs: dict[str, Any] = {}
        stored_cal = profile_store.data["native_fallbacks"].get(ctx.key)
        # Apply travel_time_source and stored calibration identically across first-start
        # YAML creation (ctx.source == "yaml") and registry restoration (ctx.source == "registry").
        # Partial stored records (slat_time / min_motor_pulse only) keep the YAML travel time
        # and travel_time_source until full travel times are measured or set explicitly.
        kwargs["travel_time_source"] = "yaml" if _has_explicit_travel_time(cfg) else "default"
        kwargs["calibration"] = stored_cal
        # cover_schema folds a yaml `device_class:` into CONF_DEVICE_CLASS; the raw
        # key is kept as a fallback for callers that bypass the schema, as build_impulse does.
        raw_dev_class = cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class")
        try:
            # The device schema defaults an absent class to "switch": not a cover class, so unset.
            device_class = CoverDeviceClass(str(raw_dev_class)) if raw_dev_class else None
        except ValueError:
            device_class = None
        cls: type[MyHOMECover] = MyHOMECover
        if (scope := CoverScope.of(ctx.address.where, ctx.address.interface, cfg.get(CONF_MEMBERS) or ())) is not None:
            cls = MyHOMEScopeCover
            kwargs["scope"] = scope
        allow_auto_advanced = _can_auto_promote_advanced(cfg, stored_cal, scope)
        unique_id = profile_store.native_identity(ctx.key)
        if unique_id is not None and _has_panel_cover_settings(profile_store, unique_id):
            allow_auto_advanced = False
        configured_advanced = bool(cfg.get(CONF_ADVANCED_SHUTTER, cfg.get("advanced_shutter", False)))
        stored_advanced = allow_auto_advanced and _is_stored_advanced_cover(config_entry, ctx.key)
        detected_on_build = allow_auto_advanced and _message_has_calibrated_dim10(ctx.message)
        default_mfg = (
            "Legrand / BTicino"
            if gateway_address_family(runtime.gateway) == "zigbee"
            else "BTicino"
        )
        cover = cls(
            hass=hass,
            name=cfg.get(CONF_NAME) or f"Cover {ctx.suffix}",
            entity_name=cfg.get(CONF_ENTITY_NAME),  # type: ignore
            device_id=ctx.key,
            who=ctx.who,
            where=ctx.address.where,
            interface=ctx.address.interface,  # type: ignore
            advanced=configured_advanced or stored_advanced or detected_on_build,
            allow_auto_advanced=allow_auto_advanced,
            slat_tilt=bool(cfg.get(CONF_SLAT_TILT, False)),
            slat_time=_clamp_slat_time(cfg.get(CONF_SLAT_TIME)),
            strategy_name=cfg.get(CONF_STRATEGY),
            manufacturer=cfg.get(CONF_MANUFACTURER) or default_mfg,
            model=cfg.get(CONF_DEVICE_MODEL) or "Shutter / Cover",
            gateway=runtime.gateway,
            travel_time=int(cfg.get(CONF_TRAVEL_TIME, DEFAULT_TRAVEL_TIME)),
            min_motor_pulse=float(cfg.get(CONF_MIN_MOTOR_PULSE, DEFAULT_MIN_MOTOR_PULSE)),
            min_position_delta=resolve_cover_min_position_delta(config_entry, ctx.key, cfg),
            device_class=device_class,
            stop_before_move=cfg.get(CONF_STOP_BEFORE_MOVE),
            open_tilt_position=cfg.get(CONF_OPEN_TILT_POSITION),
            closed_tilt_positions=cfg.get(CONF_CLOSED_TILT_POSITIONS),
            tilt_start_angle=cfg.get(CONF_TILT_START_ANGLE),
            tilt_end_angle=cfg.get(CONF_TILT_END_ANGLE),
            **kwargs,
        )
        if detected_on_build and not stored_advanced:
            cover._persist_advanced_cover()
        family.add(cover)
        return cover

    def build_impulse(ctx: DeviceContext) -> MyHOMEImpulseCover:
        cfg = ctx.cfg
        raw_dev_class = cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class")
        try:
            device_class = CoverDeviceClass(str(raw_dev_class)) if raw_dev_class else CoverDeviceClass.GATE
        except ValueError:
            device_class = CoverDeviceClass.GATE
        return MyHOMEImpulseCover(
            hass=hass,
            name=cfg.get(CONF_NAME) or f"Gate {ctx.suffix}",
            entity_name=cfg.get(CONF_ENTITY_NAME),
            device_id=ctx.key,
            who=ctx.who,
            where=ctx.address.where,
            interface=ctx.address.interface,
            device_class=device_class,
            travel_time=float(cfg.get(CONF_TRAVEL_TIME, DEFAULT_TRAVEL_TIME)),
            pulse_duration=float(cfg.get(CONF_PULSE_DURATION, cfg.get("pulse_duration", DEFAULT_PULSE_DURATION))),
            min_cycle_time=float(cfg.get(CONF_MIN_CYCLE_TIME, cfg.get("min_cycle_time", DEFAULT_MIN_CYCLE_TIME))),
            pin_code=str(cfg[CONF_PIN_CODE]) if CONF_PIN_CODE in cfg else (str(cfg["pin_code"]) if "pin_code" in cfg else None),
            state_sensor=str(cfg[CONF_STATE_SENSOR]) if CONF_STATE_SENSOR in cfg else (str(cfg["state_sensor"]) if "state_sensor" in cfg else None),
            manufacturer=cfg.get(CONF_MANUFACTURER)
            or ("Legrand / BTicino" if is_zb_gw else "BTicino"),
            model=cfg.get(CONF_DEVICE_MODEL) or "Impulse Cover",
            gateway=runtime.gateway,
            access_config=cfg.get(CONF_ACCESS),
        )

    @callback
    def relay_general(message) -> None:  # type: ignore
        """A general command (WHERE=0 or ZigBee 0#9 / 0#<UNIT>#9) moves matching covers."""
        interface = getattr(message, "interface", None)
        eff_where = (
            effective_message_where(
                message, address_family="zigbee" if is_zb_gw else None
            )
            or ""
        )
        zb_bcast = ZIGBEE_BROADCAST_WHERE_RE.fullmatch(eff_where)
        if zb_bcast is not None and (zb_bcast.group(1) or "00") != "00":
            keys = [eff_where, *family.keys_moved_by(eff_where, None)]
            runtime.router.publish("2", keys, message)
        elif interface:
            keys = [f"0{BUS_ROUTING}{interface}", *family.keys_moved_by("0", interface)]
            runtime.router.publish("2", keys, message)
        else:
            runtime.router.publish("2", ("general",), message)

    @callback
    def relay_scope(message, address: Address) -> None:  # type: ignore
        """An area or group command moves the covers in it, and is the scope cover's own frame."""
        runtime.router.publish("2", [address.key, *family.keys_moved_by(address.where, address.interface)], message)

    shutters = PlatformDiscovery(
        hass, config_entry, async_add_entities,
        platform=PLATFORM, who="2", event_type=OWNAutomationEvent, build=build, announce=True,
        registry_address=cover_registry_address("2"), reject_registry_entry=ghost_shutter, accept=accept_shutter,
        on_general=relay_general, on_scope=relay_scope,
        known_keys=lambda ctx: [*default_known_keys(ctx), "general"],
        route_translations=True,
    )
    shutters.start()
    # A direction translation no status followed stands for the shutter's movement.
    translations = CoverTranslationRelay(hass, shutters.relay, group_members=family.group_members)
    config_entry.async_on_unload(
        async_dispatcher_connect(hass, f"myhome_message_{shutters.mac}", translations.handle_message)
    )
    config_entry.async_on_unload(translations.close)

    PlatformDiscovery(
        hass, config_entry, async_add_entities,
        platform=PLATFORM, who="1", event_type=None, build=build_impulse, announce=True,
        registry_address=cover_registry_address("1"), accept=accept_impulse,
        reject_registry_entry=stale_impulse_registry_entry,
    ).start(listen=False)

    SCHEMA_SET_COVER_TRAVEL_TIME = {
        vol.Optional("travel_time"): vol.Coerce(float),
        vol.Optional("travel_time_down"): vol.Coerce(float),
        vol.Optional("travel_time_up"): vol.Coerce(float),
        vol.Optional("min_motor_pulse"): vol.Coerce(float),
        vol.Optional(CONF_SLAT_TIME): vol.All(vol.Coerce(float), vol.Range(min=MIN_SLAT_TIME, max=MAX_SLAT_TIME)),
        vol.Optional("copied_from"): cv.string,
    }

    platform = entity_platform.current_platform.get()
    if platform is not None:
        admin_entity_services = _AdminPlatformEntityServiceRegistrar(platform)
        admin_entity_services.async_register_platform_entity_service(
            hass,
            DOMAIN,
            SERVICE_CALIBRATE_COVER,
            entity_domain=PLATFORM,
            schema=as_any({}),
            func="async_calibrate",
        )
        admin_entity_services.async_register_platform_entity_service(
            hass,
            DOMAIN,
            SERVICE_SET_COVER_TRAVEL_TIME,
            entity_domain=PLATFORM,
            schema=as_any(SCHEMA_SET_COVER_TRAVEL_TIME),
            func="async_set_travel_time",
        )
        admin_entity_services.async_register_platform_entity_service(
            hass,
            DOMAIN,
            SERVICE_RESET_COVER_TRAVEL_TIME,
            entity_domain=PLATFORM,
            schema=as_any({}),
            func="async_reset_travel_time",
        )
        platform.async_register_entity_service(
            SERVICE_CANCEL_COVER_REQUEST,
            {},
            "async_cancel_request",
        )
        platform.async_register_entity_service(
            SERVICE_ACKNOWLEDGE_COVER_FAULT,
            {},
            "async_acknowledge_fault",
        )

    async_sync_cover_calibration_issues(hass, config_entry)


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:  # pylint: disable=unused-argument
    """Unload cover platform."""
    runtime = getattr(config_entry, "runtime_data", None)
    if runtime is not None:
        if hasattr(runtime, "entities") and isinstance(runtime.entities, dict):
            runtime.entities.pop(PLATFORM, None)
        if runtime.calibration_hub is not None:
            runtime.calibration_hub.cleanup()
            runtime.calibration_hub = None
    return True


@dataclasses.dataclass(slots=True)
class _UnconfirmedTiltEnd:
    """Inputs for interpolation if the STOP level proves the motor actually ran."""

    height: int
    initial_tilt: int | None
    elapsed: float


@dataclasses.dataclass(slots=True)
class _TiltPulse:
    """One direction command and its gateway's optional pre-move STOP sequence."""

    pre_check: Callable[[], bool]
    emits_pre_move_stop: bool
    prior_direction: str | None = None
    committed_prior_direction: str | None = None
    prior_owner: _TiltPulse | None = None
    protection_generation: int | None = None
    stop_level: OWNMessage | None = None
    committed: bool = False
    committed_at: float = 0.0
    echo_window: float = ECHO_WINDOW
    preamble: bool = False
    # Plain pre-move STOPs already relayed for this command: on the cover's own point (True)
    # and on the scope it was sent to (False).
    pre_move_stops: set[bool] = dataclasses.field(default_factory=set)
    confirmed: bool = False
    # The halves of this command's own moving pair already relayed: Dimension 10 and plain status.
    moving_dim10_seen: bool = False
    moving_plain_seen: bool = False
    # The scope cover whose frame carries this command, for the scope and its followers.
    scope: MyHOMECover | None = None
    snapshot: OWNMessage | None = None
    rejection: OWNMessage | None = None
    owner: _TiltPulse | None = None
    armed: bool = True
    guarded: bool = False
    dispatched: bool = False
    forwards_all_dim10: bool = False
    # The written predecessor whose frames can still be relayed: the capabilities of the gateway
    # that wrote it, the end of its echo window and how much of its sequence was relayed
    # (_claim_prior_pre_move). It outlives any number of replacements (_prior_handover).
    prior_forwards_all_dim10: bool = False
    prior_emits_pre_move_stop: bool = False
    handover_until: float = 0.0
    prior_dim10_seen: bool = False
    prior_plain_seen: bool = False
    prior_scope_plain_seen: bool = False
    # Its plain status alone came before it was replaced: only a Dimension 10 can still follow,
    # with or without that status repeated.
    prior_plain_first: bool = False
    prior_preamble: bool = False
    prior_pre_move_level: bool = False
    prior_pre_move_stops: set[bool] = dataclasses.field(default_factory=set)
    prior_confirmed: bool = False
    prior_scope: MyHOMECover | None = None
    # The gateway a protective STOP was handed to, and whether it already moved to another one.
    stop_route: Any = None
    stop_retried: bool = False

    def protective_direction(self) -> str | None:
        """Return the committed motor direction still owed a STOP if this pulse never commits."""
        if self.prior_direction is not None and (
            self.prior_owner is None or self.prior_owner.committed
        ):
            return self.prior_direction
        return self.committed_prior_direction

    def adopt_prior_owner(self) -> None:
        """Once the scope command queued ahead is written, it is the predecessor still relayed."""
        if self.prior_owner is None or not self.prior_owner.committed:
            return
        owner, self.prior_owner = self.prior_owner, None
        self.committed_prior_direction = self.prior_direction
        self.prior_scope = owner.scope
        self.prior_emits_pre_move_stop = owner.emits_pre_move_stop
        self.prior_forwards_all_dim10 = owner.forwards_all_dim10
        self.handover_until = owner.echo_until
        self.prior_preamble = self.prior_pre_move_level = self.prior_confirmed = False
        self.prior_dim10_seen = self.prior_plain_seen = False
        self.prior_scope_plain_seen = self.prior_plain_first = False
        self.prior_pre_move_stops = set()

    @property
    def echo_until(self) -> float:
        """End of the window, counted from the write, in which this command's own frames arrive."""
        return (self.owner or self).committed_at + self.echo_window

    def commit(self, at: float) -> None:
        """The direction frame left for the bus at ``at``."""
        self.committed = True
        self.committed_at = at

    @property
    def is_committed(self) -> bool:
        """Follow the leader's commitment when this pulse shadows a scope command."""
        return self.owner.committed if self.owner is not None else self.committed

    @property
    def is_guarded(self) -> bool:
        """Whether the owning send() path commits this pulse through a worker guard."""
        return self.owner.guarded if self.owner is not None else self.guarded

    @property
    def is_dispatched(self) -> bool:
        """Whether the owning send() call has returned (queued or written)."""
        return self.owner.dispatched if self.owner is not None else self.dispatched

    @property
    def is_sent(self) -> bool:
        """Whether the owning direction command has committed or left without a guard."""
        return self.is_committed or (self.is_dispatched and not self.is_guarded)

    @property
    def is_armed(self) -> bool:
        """Whether the owning direction command is still armed to transmit."""
        return self.owner.armed if self.owner is not None else self.armed

    def __call__(self) -> bool:
        """Commit only at the worker's final check, after reconnect and lock waits."""
        if not self.pre_check():
            return False
        self.commit(time.monotonic())
        return True


class MyHOMECover(MyHOMEEntity, CoverEntity):
    # Full open / close runs on timed point covers settle on the travel timer;
    # a scope cover follows its members and has its own memberless run timeout.
    _settles_open_close = True
    _attr_device_class = CoverDeviceClass.SHUTTER
    _provisional_write_ts: float | None = None
    _move_confirmed: bool = False
    _actuation_unconfirmed: bool = False
    _following_scope: bool = False
    _expected_run_duration: float | None = None
    _scope_run_started_at: float | None = None
    _scope_run_active_until: float | None = None
    _scope_run_opening: bool | None = None
    _unconfirmed_move_unsub: CALLBACK_TYPE | None = None
    _unconfirmed_move_task: asyncio.Task[None] | None = None
    _manual_timing_failsafe_unsub: CALLBACK_TYPE | None = None
    _manual_timing_owner: object | None = None
    _echo_stop_position: int | None = None
    _echo_awaiting_run_level: bool = False
    _stop_pair_until: float | None = None
    _stop_pair_translation_seen: bool = False
    # True while this entity is removed/unloading; reset on re-add (unlike _has_been_removed,
    # which stays True across HA entity_id renames #1062 to skip redundant startup polls).
    _unloading: bool = False

    def __init__(  # type: ignore
        self,
        hass,
        name: str,
        entity_name: str,
        device_id: str,
        who: str,
        where: str,
        interface: str,
        advanced: bool,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
        travel_time: int = DEFAULT_TRAVEL_TIME,
        travel_time_source: str = "default",
        calibration: dict | None = None,  # type: ignore
        min_motor_pulse: float = DEFAULT_MIN_MOTOR_PULSE,
        min_position_delta: int = MIN_POSITION_DELTA,
        slat_tilt: bool = False,
        slat_time: float = DEFAULT_SLAT_TIME,
        strategy_name: str | None = None,
        device_class: CoverDeviceClass | None = None,
        allow_auto_advanced: bool = False,
        stop_before_move: bool | None = None,
        open_tilt_position: int | None = None,
        closed_tilt_positions: Iterable[int] | None = None,
        tilt_start_angle: int | None = None,
        tilt_end_angle: int | None = None,
    ):
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=device_id,
            who=who,
            where=where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            entity_name=entity_name,
        )
        if not self._is_zigbee and is_zigbee_where(
            self._where, address_family=gateway_address_family(gateway)
        ):
            self._is_zigbee = True

        self._interface = interface
        pt_canon, iface_canon = split_point_key(self._where, self._interface)
        self._full_where = (
            f"{pt_canon}#4#{iface_canon}"
            if pt_canon and iface_canon is not None
            else pt_canon
            if pt_canon
            else f"{self._where}#4#{self._interface}"
            if self._interface is not None
            else self._where
        )
        # A configured class (myhome.yaml `class:`) wins; slat tilt only picks BLIND without one (#39).
        self._configured_device_class = device_class
        if device_class is not None:
            self._attr_device_class = device_class
        #: Set on a MyHOMEScopeCover; ``None`` for a point-to-point cover.
        self.scope: CoverScope | None = None
        self._family: CoverFamily | None = None
        self._advanced = advanced
        self._stop_before_move: bool | None = stop_before_move if isinstance(stop_before_move, bool) else None
        self._learned_stop_before_move: bool = False
        self._relay_hold_until: float | None = None
        self._relay_hold_opening: bool | None = None
        self._relay_hold_cleared: bool = False
        self._last_stop_generation: int = 0
        self._slat_tilt = bool(slat_tilt)
        raw_slat_time = _clamp_slat_time(slat_time)
        self._is_tilting: bool = False
        self._tilt_start_time: float | None = None
        # None: the running pulse started from an unknown angle, known again at a slat stop.
        self._tilt_initial_position: int | None = 0
        self._tilt_target_position: int = 0
        self._tilt_duration: float = 0.0
        self._tilt_direction: str | None = None
        self._tilt_semantic_opening: bool | None = None
        self._in_tilt_auto_stop: bool = False
        self._tilt_followup_task: asyncio.Task[None] | None = None
        self._unloading: bool = False
        self._attr_current_cover_tilt_position: int | None = None
        # Tilt requests run one at a time; a newer target replaces one still waiting.
        self._tilt_lock = asyncio.Lock()
        self._tilt_request_seq = 0
        # Delivery futures of the running pulse's direction frame and of its
        # stop while that still waits in the send queue.
        self._tilt_pulse: _TiltPulse | None = None
        self._carried_prior_pulse: _TiltPulse | None = None
        self._protective_tilt: _TiltPulse | None = None
        # A protective STOP that no gateway delivered: still owed until the motor is taken over.
        self._undelivered_protection: _TiltPulse | None = None
        self._protective_stop_tasks: set[asyncio.Task[None]] = set()
        self._pulse_written: Any = None
        self._pulse_stop_written: asyncio.Future[Any] | None = None
        self._last_stop_written: Any = None
        self._pulse_stop_inflight_gen: int | None = None
        self._last_pulse_stop_failed: bool = False
        self._move_written: asyncio.Future[Any] | None = None
        self._pre_move_stop_gen: int | None = None
        # The scope cover whose pulse moves this blind's slats (see _follow_pulse).
        self._tilt_follows: MyHOMECover | None = None
        # When the last slat pulse ended (monotonic) and which way it turned: the level
        # an advanced actuator reports right after it is that pulse's own (#870).
        self._pulse_ended_at: float | None = None
        self._pulse_ended_direction: str | None = None
        self._unconfirmed_tilt_end: _UnconfirmedTiltEnd | None = None
        # True when _pulse_ended_at settled an unstopped running pulse ahead of a new
        # direction frame: cleared with _pulse_ended_at if that frame never reaches the bus.
        self._pulse_ended_unstopped: bool = False
        # Direction-aware travel times. `_travel_time` stays the closing (down) time
        # for compatibility; a stored calibration overrides yaml / default values.
        base_travel = float(travel_time) if travel_time else float(DEFAULT_TRAVEL_TIME)
        self._travel_time: float = travel_time if travel_time else DEFAULT_TRAVEL_TIME
        down = base_travel
        up = base_travel
        raw_min_pulse = float(min_motor_pulse)
        self._calibration_source = travel_time_source
        self._calibrated_at: str | None = None
        self._copied_from: str | None = None
        if calibration:
            if calibration.get("slat_time") is not None:
                raw_slat_time = _clamp_slat_time(calibration["slat_time"], raw_slat_time)
            if calibration.get("down") and calibration.get("up"):
                down = float(calibration["down"])
                up = float(calibration["up"])
                self._travel_time = int(round(down))
                self._calibration_source = str(calibration.get("source") or "measured")
                self._calibrated_at = calibration.get("measured_at")
                self._copied_from = calibration.get("copied_from") or None
            if calibration.get("min_motor_pulse") is not None:
                raw_min_pulse = float(calibration["min_motor_pulse"])
        self._default_travel_time = base_travel
        self._default_travel_source = travel_time_source
        self._motion = CoverMotionTracker()
        self._profile_store: Any = None
        self._effective_cover_settings = resolve(profile=None, native=calibration, overrides={},
                                                 default=base_travel, default_source=travel_time_source)
        self._pending_profile: tuple[dict[str, Any] | None] | None = None
        self._calibration: Any = None
        self._active_cover_profile: dict[str, Any] | None = None
        self._calibrating = False
        self._calibration_interrupted: str | None = None
        self._stopped_event: asyncio.Event = asyncio.Event()
        self._last_stop_at: float | None = None
        self._live_position_seen: bool = False
        self._tilt_assumed_from_end: bool = False
        self._restored_tilt_level: int | None = None
        # The actuator's own stopped Dimension 10 level that goes with the motion model's
        # resting position (None: a run has started since), and the one before a command
        # that has not moved the motor yet. A level that differs at rest is a movement
        # Home Assistant did not see (#1178).
        self._last_dim10_level: int | None = None
        self._pre_run_dim10_level: int | None = None
        # The level before a slat pulse that has ended and the range its own stop can report,
        # until a level comes: the actuator counts the pulse as travel.
        self._pulse_levels: tuple[int, float, float] | None = None
        # When a plain *2*0*WHERE## ended a closing run whose level may still follow.
        self._closing_stopped_at: float | None = None
        # A plain stop taken for the limit stop: until when its level may still follow, and
        # where the model had the cover, should that level tell that it was none.
        self._limit_stop: tuple[float, MotionPosition] | None = None
        # The event session a curtain run started on, until a stop is seen: one made in a gap
        # reached nobody. Then whether there was a gap, until a level comes (#1178).
        self._run_session: tuple[Any, Any] | None = None
        self._run_had_gap: bool = False
        # Set once a real curtain run or slat pulse finishes (never by a static
        # *2*0*WHERE## poll reply while idle, nor by an aborted write).
        self._ran_since_start: bool = False
        self._last_run: dict[str, Any] = {}  # the last completed run as measured, see _freeze_position
        self._motion_started_at: str | None = None

        effective_travel_time = (
            down
            if (calibration and calibration.get("down") and calibration.get("up"))
            else travel_time
        )
        self._strategy_name = strategy_name
        self._strategy: CoverKinematicsStrategy = resolve_cover_strategy(
            strategy_name=strategy_name,
            advanced=self._advanced,
            travel_time=effective_travel_time,
            travel_time_up=up,
            travel_time_down=down,
            slat_tilt=self._slat_tilt,
            slat_time=raw_slat_time,
            min_motor_pulse=raw_min_pulse,
            min_position_delta=min_position_delta,
        )
        # The resolved strategy decides; the entity's code paths follow it, so an
        # explicit strategy next to a contradicting flag cannot mix the two.
        self._advanced = isinstance(self._strategy, NativePositionStrategy)
        self._min_position_delta = int(min_position_delta)
        self._allow_auto_advanced = bool(allow_auto_advanced) and not self._advanced
        self._dim10_seen: bool = False
        self._warned_missing_dim10: bool = False
        if self._advanced and _is_standard_timed_shutter_model(model):
            self._warned_missing_dim10 = True
            LOGGER.warning(
                "%s Cover %s (%s) is configured with advanced: true / strategy: native, "
                "but %s is a standard timed actuator that does not report position (Dimension 10); "
                "remove advanced: true from myhome.yaml",
                gateway.log_id,
                self._full_where,
                name,
                model.strip(),
            )
        if isinstance(self._strategy, VenetianTiltStrategy):
            self._slat_tilt = True
        elif isinstance(self._strategy, SimpleUpDownStopStrategy):
            self._slat_tilt = False

        raw_closed_positions = (
            list(closed_tilt_positions) if closed_tilt_positions is not None else None
        )
        self._has_explicit_tilt_geometry = any(
            value is not None
            for value in (
                open_tilt_position,
                raw_closed_positions,
                tilt_start_angle,
                tilt_end_angle,
            )
        )
        if self._has_explicit_tilt_geometry and not self._slat_tilt:
            raise ValueError("tilt geometry requires slat_tilt")
        self._tilt_geometry: TiltGeometry = (
            resolve_tilt_geometry(
                open_tilt_position=open_tilt_position,
                closed_tilt_positions=raw_closed_positions,
                tilt_start_angle=tilt_start_angle,
                tilt_end_angle=tilt_end_angle,
            )
            if self._has_explicit_tilt_geometry
            else DEFAULT_TILT_GEOMETRY
        )
        if self._slat_tilt:
            try:
                validate_slat_pulse_budget(
                    self._slat_time, self._min_motor_pulse, self._tilt_geometry
                )
            except ValueError as err:
                LOGGER.warning(
                    "%s Cover %s (%s) has a slat pulse configuration that cannot complete "
                    "open/close tilt moves (%s); update slat_time or min_motor_pulse via "
                    "myhome.set_cover_travel_time",
                    gateway.log_id,
                    self._full_where,
                    name,
                    err,
                )

        self._attr_supported_features = self._strategy.supported_features
        self._attr_assumed_state = self._strategy.assumed_state
        self._gateway_handler = gateway

        self._attr_extra_state_attributes = extra_where_attributes(
            where,
            self._interface,
            gateway,
        )
        if self._slat_tilt:
            self._enable_slat_tilt()
        if not self._advanced:
            self._refresh_travel_attributes()
        elif isinstance(self._strategy, NativePositionStrategy):
            self._attr_extra_state_attributes["min_position_delta"] = self._strategy.min_position_delta

        # Unknown until a restored state, an actuator report or a full run to an end
        # stop says otherwise: a timed actuator (F411/2) cannot report its position.
        self._attr_current_cover_position = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._attr_is_closed = None

        self._move_start_time: float | None = None
        # Anchor of the current run (motor start), untouched by the set_position
        # re-anchor: the last completed run is measured from it (stopwatch).
        self._run_started_at: float | None = None
        self._start_position: int | None = None
        # Bounded position drift (seconds) accumulated since the last confirmed end
        # stop, calibration, or bus report; None means unbounded (full travel).
        self._position_drift_bound: float | None = None
        # is_closed before the last direction command: restored when its frame
        # never reaches the bus and there is no position to derive it from.
        self._is_closed_before_move: bool | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._wall_settle_unsub: CALLBACK_TYPE | None = None
        self._live_refresh_unsub: CALLBACK_TYPE | None = None
        self._min_delta_unsub: CALLBACK_TYPE | None = None
        self._live_refresh_last_published: int | None = None
        self._timer_settle_enabled: bool = True
        self._travel_recomputed: asyncio.Event = asyncio.Event()
        # True while a run HA commanded to an end stop from an unknown position
        # settles on its timer: an actuator stop before the travel time does not
        # end it (review of #795: the F411/2's own timer is often shorter than
        # the configured travel time, and only the end stop can anchor the position).
        self._end_run_from_unknown = False
        # True while a full run to an end stop (an own open / close, a scope run that
        # moves this cover, or a wall run) settles on its timer: the actuator's own
        # stop status up to END_STOP_TOLERANCE before the travel time is then the end
        # stop, not a mid-run stop (report 20 of the live F461: 5.76 s / 5.74 s runs
        # on a 5.82 s travel ended "open 1 %" / "open 98 %" on a shutter at its limit).
        self._full_run_to_end = False

        # Echo model state (see ECHO_WINDOW): which command of ours is in
        # flight, until when relayed frames count as its echo, when the motor
        # was observed to start, and a generation counter so a stale auto-stop
        # timer never acts on a later run.
        self._pending_cmd: str | None = None
        self._echo_until: float | None = None
        self._motor_started: asyncio.Event = asyncio.Event()
        self._tilt_timing_changed = asyncio.Event()
        self._stop_translation_seen: bool = False
        self._echo_stop_at: float | None = None
        self._echo_stop_position: int | None = None
        self._echo_stop_unsub: CALLBACK_TYPE | None = None
        self._stop_pair_until: float | None = None
        self._stop_pair_seen: set[str] = set()
        self._stop_pair_translation_seen: bool = False
        self._run_generation: int = 0
        self._run_start_position: int | None = None
        self._run_start_tilt: int | None = None
        self._run_lead: float = 0.0
        # Lead still ahead of the segment timed from _move_start_time (0 once an
        # auto-stop re-anchors the run on its target).
        self._move_lead: float = 0.0
        self._pending_stop_context: dict[str, Any] | None = None
        self._auto_stop_duration: float | None = None
        self._timed_target_position: int | None = None
        self._pending_timed_target: int | None = None
        self._provisional_write_ts = None
        self._move_confirmed = False
        self._probing_p2p_direction: str | None = None
        self._restored_in_add: bool = False
        self._actuation_unconfirmed = False
        self._following_scope = False
        self._expected_run_duration = None
        self._scope_run_started_at: float | None = None
        self._scope_run_active_until = None
        self._scope_run_opening = None
        self._unconfirmed_move_unsub = None
        self._unconfirmed_move_task = None
        self._refresh_device_info()

    @property
    def _supports_panel_calibration_link(self) -> bool:
        """Return True when this cover is a timed WHO=2 cover with a Calibration tab view."""
        from .cover_scope import CoverScope  # noqa: PLC0415

        return (
            not self._advanced
            and self.scope is None
            and CoverScope.of(self._where, self._interface) is None
            and self._strategy_name != "simple"
        )

    def _resolve_cover_entity_id(self) -> str | None:
        """Return this cover's entity_id from live state or the entity registry."""
        if isinstance(self.entity_id, str) and self.entity_id:
            return self.entity_id
        target_hass = self.hass or self._hass
        if (
            target_hass is not None
            and isinstance(getattr(target_hass, "data", None), Mapping)
            and er.DATA_REGISTRY in target_hass.data
            and self.unique_id
        ):
            resolved = er.async_get(target_hass).async_get_entity_id(
                "cover", DOMAIN, self.unique_id
            )
            if isinstance(resolved, str) and resolved:
                return resolved
        return None

    def _is_registry_disabled(self) -> bool:
        """Return True when this cover is disabled in the HA entity registry."""
        reg_entry = getattr(self, "registry_entry", None)
        if reg_entry is not None:
            return bool(reg_entry.disabled)
        target_hass = self.hass or self._hass
        if (
            target_hass is not None
            and isinstance(getattr(target_hass, "data", None), Mapping)
            and er.DATA_REGISTRY in target_hass.data
            and self.unique_id
        ):
            ent_reg = er.async_get(target_hass)
            eid = (
                self.entity_id
                if isinstance(self.entity_id, str) and self.entity_id
                else ent_reg.async_get_entity_id("cover", DOMAIN, self.unique_id)
            )
            if isinstance(eid, str) and eid and (reg := ent_reg.async_get(eid)) is not None:
                return bool(reg.disabled)
        return False

    def _shared_zigbee_timed_entity_ids(self, entry: Any) -> list[str]:
        """Return enabled timed cover entity_ids sharing this ZigBee product device."""
        runtime = get_runtime_data(entry) if entry is not None else None
        live_covers: list[MyHOMECover] = [self]
        if runtime is not None:
            for other in runtime.entities.get(PLATFORM, {}).values():
                if (
                    isinstance(other, MyHOMECover)
                    and other is not self
                    and other._zb_addr == self._zb_addr
                ):
                    live_covers.append(other)
        timed_ids: list[str] = []
        seen_uids: set[str] = set()
        for cov in live_covers:
            if cov.unique_id:
                seen_uids.add(cov.unique_id)
            if (
                not cov._is_registry_disabled()
                and cov._supports_panel_calibration_link
                and (cid := cov._resolve_cover_entity_id())
                and cid not in timed_ids
            ):
                timed_ids.append(cid)
        target_hass = self.hass or self._hass
        dev_entry = getattr(self, "device_entry", None)
        dev_id = getattr(dev_entry, "id", None)
        entry_id = getattr(entry, "entry_id", None)
        if (
            (not isinstance(dev_id, str) or not dev_id)
            and target_hass is not None
            and isinstance(entry_id, str)
            and entry_id
            and isinstance(getattr(target_hass, "data", None), Mapping)
            and dr.DATA_REGISTRY in target_hass.data
        ):
            target_ident = (DOMAIN, f"{self._gateway_handler.mac}-zigbee-{self._zb_addr}")
            for reg_dev in dr.async_entries_for_config_entry(
                dr.async_get(target_hass), entry_id
            ):
                if target_ident in reg_dev.identifiers:
                    dev_id = reg_dev.id
                    break
        if (
            target_hass is not None
            and isinstance(dev_id, str)
            and dev_id
            and isinstance(getattr(target_hass, "data", None), Mapping)
            and er.DATA_REGISTRY in target_hass.data
        ):
            mac = str(getattr(self._gateway_handler, "mac", "") or "")
            entry_data = getattr(entry, "data", None)
            entry_mac = (
                str(entry_data.get(CONF_MAC, "") or "")
                if isinstance(entry_data, Mapping)
                else ""
            )
            for reg in er.async_entries_for_device(
                er.async_get(target_hass), dev_id, include_disabled_entities=False
            ):
                if (
                    reg.domain == "cover"
                    and reg.platform == DOMAIN
                    and reg.unique_id not in seen_uids
                    and reg.entity_id not in timed_ids
                ):
                    who, dev_key = parse_unique_id(reg.unique_id, mac, entry_mac)
                    entry_who = who if who is not None else "2"
                    if (
                        entry_who == "2"
                        and dev_key
                        and not is_explicit_simple_cover(entry, dev_key)
                        and not _is_stored_advanced_cover(entry, dev_key)
                    ):
                        timed_ids.append(reg.entity_id)
        return timed_ids

    def _panel_calibration_url(self) -> str | None:
        """Return the homeassistant:// deep-link to this cover's Calibration view, or None."""
        entry = getattr(self._gateway_handler, "config_entry", None)
        entry_id = getattr(entry, "entry_id", None)
        if not isinstance(entry_id, str) or not entry_id:
            return None
        if self._zb_addr is not None:
            timed_ids = self._shared_zigbee_timed_entity_ids(entry)
            if len(timed_ids) > 1:
                return panel_calibration_url(entry_id)
            if len(timed_ids) == 1:
                return panel_cover_calibration_url(entry_id, timed_ids[0])
            return None
        if not self._supports_panel_calibration_link:
            return None
        entity_id = self._resolve_cover_entity_id()
        if entity_id is None:
            return None
        return panel_cover_calibration_url(entry_id, entity_id)

    def _refresh_device_info(self) -> None:
        """Rebuild ``_attr_device_info`` with the panel Calibration deep-link when eligible."""
        if self._zb_addr is not None:
            identifiers = {(DOMAIN, f"{self._gateway_handler.mac}-zigbee-{self._zb_addr}")}
        else:
            clean_dev_id = str(self._device_id)
            if clean_dev_id.startswith(f"{self._who}-"):
                clean_dev_id = clean_dev_id[len(f"{self._who}-") :]
            identifiers = {(DOMAIN, f"{self._gateway_handler.mac}-{self._who}-{clean_dev_id}")}
        via_id = self._gateway_handler.device_registry_id
        if self._zb_addr is not None and self._is_registry_disabled():
            # HA Core runs dev_reg.async_get_or_create(**entity.device_info) before
            # aborting disabled entities (skipping async_added_to_hass). Omit
            # configuration_url so a disabled ZigBee sibling never overwrites or
            # wipes an enabled sibling's deep-link.
            if via_id:
                self._attr_device_info = DeviceInfo(
                    identifiers=identifiers,
                    name=self._device_name,
                    manufacturer=self._manufacturer,
                    model=self._model,
                    via_device_id=via_id,
                )
            else:
                self._attr_device_info = DeviceInfo(
                    identifiers=identifiers,
                    name=self._device_name,
                    manufacturer=self._manufacturer,
                    model=self._model,
                )
            return
        config_url = self._panel_calibration_url()
        if not self._supports_panel_calibration_link or config_url is not None:
            if via_id:
                self._attr_device_info = DeviceInfo(
                    identifiers=identifiers,
                    name=self._device_name,
                    manufacturer=self._manufacturer,
                    model=self._model,
                    via_device_id=via_id,
                    configuration_url=config_url,
                )
            else:
                self._attr_device_info = DeviceInfo(
                    identifiers=identifiers,
                    name=self._device_name,
                    manufacturer=self._manufacturer,
                    model=self._model,
                    configuration_url=config_url,
                )

    def _sync_device_configuration_url(self) -> None:
        """Sync both ``_attr_device_info`` and the device registry's ``configuration_url``."""
        self._refresh_device_info()
        target_hass = self.hass or self._hass
        dev_entry = getattr(self, "device_entry", None)
        dev_id = getattr(dev_entry, "id", None)
        if (
            target_hass is None
            or not isinstance(dev_id, str)
            or not dev_id
            or not isinstance(getattr(target_hass, "data", None), Mapping)
            or dr.DATA_REGISTRY not in target_hass.data
        ):
            return
        target_url = self._panel_calibration_url()
        if self._supports_panel_calibration_link and target_url is None:
            return
        dev_reg = dr.async_get(target_hass)
        live_dev = dev_reg.async_get(dev_id)
        if not isinstance(live_dev, dr.DeviceEntry) or live_dev.configuration_url == target_url:
            return
        updated = dev_reg.async_update_device(dev_id, configuration_url=target_url)
        if updated is not None:
            self.device_entry = updated

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return cover state attributes, including WHO=14 lock state when known."""
        attrs = dict(getattr(self, "_attr_extra_state_attributes", None) or {})
        if self._actuator_locked is not None:
            attrs["actuator_locked"] = self._actuator_locked
        if self._actuation_unconfirmed:
            attrs["actuation_unconfirmed"] = True
        return attrs

    def _is_scope_excluded(self) -> bool:
        """Return True when this cover is locked or failed unconfirmed actuation."""
        return self.actuator_locked is True or self._actuation_unconfirmed

    def _has_lock_tracking(self) -> bool:
        """Return True when connected to a gateway with WHO=14 tracking or known lock state."""
        return actuator_locks_of(self._gateway_handler) is not None or self._is_scope_excluded()

    @callback
    def handle_actuator_lock(self, locked: bool) -> None:
        """Apply WHO=14 / Dimension 10 lock state, halting any active timed run or tilt."""
        lock_state = bool(locked)
        already_same = self._actuator_locked is lock_state
        was_unconfirmed = self._actuation_unconfirmed
        self._actuation_unconfirmed = False
        self._clear_scope_run_window()
        if not already_same:
            apply_actuator_lock_state(self, lock_state)
        if lock_state:
            if self._unconfirmed_tilt_end is not None:
                self._clear_pulse_end()
            self._clear_relay_hold()
            if self._calibration is not None:
                # The panel's measurement ends with its Stop (as every interruption); the unlock restarts nothing.
                self._calibration.interrupt("actuator_locked")
            self._cancel_tilt_followup(invalidate=True)
            calibrating_interrupted = False
            if self._calibrating:
                self._interrupt_calibration("actuator locked (WHO=14)")
                calibrating_interrupted = True
            if self._is_tilting:
                self._cancel_stop_task()
                self._run_generation += 1
                now_lock = time.monotonic()
                if self._tilt_start_time is None and self._tilt_follows is not None:
                    self._tilt_start_time = self._tilt_follows._tilt_start_time
                pulse_moved = self._move_confirmed or self._tilt_follows is not None
                if (
                    pulse_moved
                    and self._tilt_start_time is not None
                    and now_lock > self._tilt_start_time
                ):
                    self._apply_tilt_stop(now_lock)
                else:
                    self._withdraw_tilt()
                self._publish_state()
                return
            if self._attr_is_opening or self._attr_is_closing:
                self._cancel_stop_task()
                self._end_echo_window()
                self._run_generation += 1
                if self._advanced:
                    self._stop_live_refresh()
                    self._move_start_time = None
                    self._run_started_at = None
                    self._motion_started_at = None
                    self._attr_is_opening = False
                    self._attr_is_closing = False
                    self._following_scope = False
                    self._refresh_travel_attributes()
                elif self._move_confirmed:
                    self._freeze_position(time.monotonic())
                else:
                    self._abort_motion(stop_motion_at=time.monotonic())
                    return
                self._publish_state()
                return
            if already_same and not was_unconfirmed and not calibrating_interrupted:
                return
            self._publish_state()
            return
        if already_same and not was_unconfirmed:
            return
        self._publish_state()

    def _run_may_finish_in_echo_window(self) -> bool:
        """Return True when the active run could physically reach its target within the echo window."""
        if self._expected_run_duration is not None:
            return self._expected_run_duration <= self._echo_window
        if self._advanced or self._strategy.assumed_state:
            return False
        opening = (
            self._pending_cmd == "open"
            if self._pending_cmd in ("open", "close")
            else bool(self._attr_is_opening)
        )
        if (
            self._follows_motion_model()
            and (model := self._motion.model) is not None
            and (position := self._motion.sample(time.monotonic())) is not None
        ):
            # Its slats may still have to close although the curtain is down.
            end = MotionPosition.at_height(1 if opening else 0)
            return model.duration(position, end, opening=opening) <= self._echo_window
        if self._start_position is not None:
            rem = self._strategy.remaining_travel_for(
                self._start_position, opening, entity=self
            )
            return rem is not None and rem <= self._echo_window
        travel = self._travel_for(opening)
        return 0 < travel <= self._echo_window

    def _clear_scope_run_window(self) -> None:
        """Disarm any open post-scope end-stop self-healing window."""
        self._scope_run_started_at = None
        self._scope_run_active_until = None
        self._scope_run_opening = None

    def _note_scope_run_for_unconfirmed(self, now: float, opening: bool) -> None:
        """Arm a window in which a delayed per-actuator end-stop (*2*0*W##) self-heals scope exclusion."""
        if not self._is_scope_excluded():
            return
        travel = self._travel_for(opening) if not self._advanced else 0.0
        self._scope_run_started_at = now
        self._scope_run_opening = bool(opening)
        self._scope_run_active_until = now + max(M0_RELAY_HOLD_WINDOW, travel + END_SETTLE_MARGIN)

    @callback
    def async_apply_cover_profile(self, profile: dict[str, Any] | None) -> None:
        """Apply only when stopped, preserving the timing of an in-flight movement."""
        if self._attr_is_opening or self._attr_is_closing or self._move_start_time is not None:
            self._pending_profile = (profile,)
            self._attr_extra_state_attributes["cover_profile_pending"] = True
            return
        self._pending_profile = None
        previous_timing = (self._travel_time_up, self._travel_time_down, self._slat_time, self._motion.model)
        self._active_cover_profile = profile
        baseline = self.native_cover_fallback()
        self._apply_native_motor_settings(baseline)
        if not baseline or "down" not in baseline:
            baseline = None
        self._effective_cover_settings = self.resolve_cover_settings(profile)
        if any(item["origin"] in ("profile", "override", "native_fallback")
               for item in self._effective_cover_settings.values()):
            self._promote_to_timed_strategy()
        self._motion.configure(motion_from_settings(self._effective_cover_settings))
        if self._follows_motion_model() and self._motion.position is None:
            # A linear estimate is no height of this model: unknown everywhere, not only there.
            self._attr_current_cover_position = self._start_position = None
            self._attr_is_closed = None
            self._forget_dim10_level()
        self._travel_time_up = self._effective_cover_settings["opening"]["value"]
        self._travel_time_down = self._effective_cover_settings["closing"]["value"]
        self._travel_time = self._travel_time_down
        if previous_timing != (self._travel_time_up, self._travel_time_down, self._slat_time, self._motion.model):
            self._position_drift_bound = None
        self._calibration_source = "panel_profile" if profile else (baseline or {}).get("source", "measured" if baseline else self._default_travel_source)
        has_overrides = any(item["origin"] == "override" for item in self._effective_cover_settings.values())
        if has_overrides:
            self._calibration_source = "panel_override"
        self._calibrated_at = None if profile or has_overrides else (baseline or {}).get("measured_at")
        self._copied_from = None if profile or has_overrides else (baseline or {}).get("copied_from")
        self._refresh_travel_attributes()
        self._attr_extra_state_attributes["cover_profile"] = profile["name"] if profile else None
        self._attr_extra_state_attributes["cover_profile_pending"] = False

    def _apply_native_motor_settings(self, baseline: dict[str, Any] | None) -> None:
        """Restore auxiliary motor settings even on a position-reporting blind."""
        if baseline and "min_motor_pulse" in baseline:
            self._min_motor_pulse = float(baseline["min_motor_pulse"])
        if baseline and "slat_time" in baseline:
            self._slat_time = _clamp_slat_time(baseline["slat_time"])
            if self._slat_tilt:
                self._attr_extra_state_attributes["slat_time"] = self._slat_time

    def native_cover_fallback(self) -> dict[str, Any] | None:
        """After binding, only the migrated store is authoritative."""
        if self._profile_store is not None:
            stored: dict[str, Any] | None = self._profile_store.data["native_fallbacks"].get(str(self._device_id))
            return stored
        entry = getattr(self._gateway_handler, "config_entry", None)
        return _stored_calibration(entry, str(self._device_id)) if entry else None

    def resolve_cover_settings(self, profile: dict[str, Any] | None) -> dict[str, Any]:
        record = (self._profile_store.data["covers"].get(self.unique_id, {})
                  if self._profile_store is not None else {})
        return resolve(profile=profile, native=self.native_cover_fallback(), overrides=record.get("overrides", {}),
                       default=self._default_travel_time, default_source=self._default_travel_source,
                       travel_cm=record.get("travel_cm"))

    def _apply_pending_cover_profile(self) -> None:
        if self._pending_profile is not None:
            self.async_apply_cover_profile(self._pending_profile[0])

    def native_calibration_busy(self) -> bool:
        """Whether a native or Repairs calibration owns, is queued, or is batch-running on this gateway."""
        hub = getattr(self, "calibration_hub", None)
        if hub is not None and (
            hub.active_cover is not None
            or bool(hub.queued_covers)
            or hub.is_batch_running
            or hub.has_manual_timing()
        ):
            return True
        return self._manual_timing_owner is not None

    def _panel_profile_store(self) -> Any:
        """Return the active gateway cover profile store, if any."""
        entry = getattr(self._gateway_handler, "config_entry", None)
        entry_id = getattr(entry, "entry_id", None)
        hass = self.hass or self._hass
        store = hass.data.get(DATA_KEY, {}).get(entry_id) if hass and entry_id else None
        return store if store is not None else self._profile_store

    def is_panel_calibration_busy(self) -> bool:
        """Return True if a MyHOME panel calibration session holds this cover or its gateway."""
        if _panel_session_holds_bus(self._calibration):
            return True
        store = self._panel_profile_store()
        return store is not None and _panel_session_holds_bus(store.calibration)

    def release_interrupted_panel_session(self, *, store: Any = None) -> None:
        """Close any interrupted-at-rest panel session attached to this cover or its gateway."""
        _release_idle_panel_session(self._calibration)
        profile_store = store if store is not None else self._panel_profile_store()
        if profile_store is not None:
            _release_idle_panel_session(getattr(profile_store, "calibration", None))

    def is_panel_timing_managed(self, *, lock_held: bool = False) -> bool:
        """Return True if the MyHOME panel currently owns this cover's travel timing."""
        store = self._panel_profile_store()
        return bool(
            self._active_cover_profile is not None
            or self._pending_profile is not None
            or self.is_panel_calibration_busy()
            or (
                store is not None
                and (
                    (store.lock.locked() and not lock_held)
                    or store.profile(self.unique_id) is not None
                    or store.data["covers"].get(self.unique_id, {}).get("overrides")
                )
            )
        )

    def _check_panel_timing_owner(self, *, lock_held: bool = False) -> None:
        """Native timing writes must not replace an assigned profile or its session."""
        if self.is_panel_timing_managed(lock_held=lock_held):
            raise ServiceValidationError(
                "Travel times are managed by the MyHOME panel. Finish its measurement "
                "and remove the assigned travel profile before using native timing services.",
                translation_domain=DOMAIN,
                translation_key="panel_timing_managed",
            )

    @callback
    def _handle_availability_update(self) -> None:
        if not self._advanced and not self.available:
            self._position_drift_bound = None
        super()._handle_availability_update()
        if self._calibration and not self.available:
            self._calibration.interrupt("cover_unavailable")
    def _scope_end_stop_min_elapsed(self, opening: bool) -> float:
        """Return minimum elapsed seconds for a per-actuator stop to prove end-of-travel / M=0 cutoff."""
        travel = self._travel_for(opening) if not self._advanced else 0.0
        if travel > 0:
            return max(
                self._echo_window,
                min(float(travel) - END_STOP_TOLERANCE, _SCOPE_END_STOP_M0_MIN_ELAPSED),
            )
        return _SCOPE_END_STOP_M0_MIN_ELAPSED

    def _reconcile_position_from_scope_end_stop(
        self, now: float, started_at: float, opening: bool
    ) -> None:
        """Reconcile a timed or simple cover's state after a delayed end-stop proved it ran with a scope move."""
        if self._advanced:
            return
        is_opening = bool(opening)
        travel = self._travel_for(is_opening)
        if not self._strategy.assumed_state and travel <= 0:
            return
        elapsed = max(0.0, now - started_at)
        self._last_stop_at = now
        self._ran_since_start = True
        self._forget_dim10_level()
        self._run_generation += 1
        self._last_run = {
            "seconds": round(elapsed, 2),
            "direction": "open" if is_opening else "close",
            "ended_at": dt_util.utcnow().isoformat(timespec="milliseconds"),
        }
        if self._strategy.assumed_state:
            self._attr_is_closed = not is_opening
            self._strategy.on_run_ended(self, "stop", None, now)
            self._refresh_travel_attributes()
            return
        end_stop = elapsed + END_STOP_TOLERANCE >= travel
        if end_stop:
            end_pos = 100 if is_opening else 0
            if self._motion.model is not None:
                self._confirm_dim10_level(end_pos)
            self._attr_current_cover_position = end_pos
            self._start_position = end_pos
            self._attr_is_closed = self._closed_for_current_position()
            self._position_drift_bound = 0.0
            if self._slat_tilt and not self._is_tilting:
                self._turn_slats_for_run(
                    max(now, started_at + self._slat_time), started_at, is_opening, not is_opening
                )
            self._strategy.on_run_ended(self, "end_stop", end_pos, now)
            self._strategy.on_position_confirmed(self, end_pos, "end_stop")
        else:
            if self._motion.model is not None:
                self._motion.anchor = None
                self._motion.pending = None
                self._motion.prepare(is_opening)
                self._motion.start(started_at)
                self._motion.stop(started_at + elapsed)
                motion_pos = self._motion.position
                new_pos: int | None = (
                    round(motion_pos.height * 100) if motion_pos is not None else None
                )
            else:
                base = self._attr_current_cover_position
                if base is not None:
                    lead = self._slat_lead_time(is_opening, not is_opening)
                    new_pos = self._strategy.position_after(
                        base,
                        elapsed,
                        "open" if is_opening else "close",
                        entity=self,
                        lead=lead,
                    )
                else:
                    new_pos = None
            self._attr_current_cover_position = new_pos
            self._start_position = new_pos
            if new_pos is not None:
                self._attr_is_closed = self._closed_for_current_position()
                self._accumulate_position_drift(elapsed, is_opening)
            else:
                self._attr_is_closed = None
                self._position_drift_bound = None
            if self._slat_tilt and not self._is_tilting:
                self._turn_slats_for_run(now, started_at, is_opening, not is_opening)
            self._strategy.on_run_ended(self, "stop", new_pos, now)
        self._refresh_travel_attributes()

    @property
    def _settles_on_timer(self) -> bool:
        """Whether full open/close runs settle on ``travel_time + END_SETTLE_MARGIN``.

        Calibration runs and interactive measurement sessions lower this flag so
        the cover waits for the real stop frame instead of settling early on its
        stored travel timer.
        """
        return self._timer_settle_enabled and not (
            self._calibration is not None and self._calibration.active
        )

    @_settles_on_timer.setter
    def _settles_on_timer(self, value: bool) -> None:
        enabled = bool(value)
        self._timer_settle_enabled = enabled
        if not enabled:
            self._cancel_wall_settle()
            self._travel_recomputed.set()

    @property
    def is_calibrating(self) -> bool:
        """Return True if auto-calibration, a guided manual timing session or the panel's measurement owns this cover."""
        return bool(self._calibrating or self._manual_timing_owner is not None or self._panel_calibrating())

    def _panel_calibrating(self) -> bool:
        """The MyHOME panel's calibration session measures this cover (until it ends: interrupted, cancelled, saved)."""
        return self._calibration is not None and bool(self._calibration.active)

    def _cancel_manual_timing_failsafe(self) -> None:
        """Cancel any pending manual-timing failsafe timer."""
        if self._manual_timing_failsafe_unsub is not None:
            self._manual_timing_failsafe_unsub()
            self._manual_timing_failsafe_unsub = None

    def begin_manual_timing(self, owner: Any = None) -> bool:
        """Disable early travel-timer settling during a guided manual timing run."""
        token = owner if owner is not None else self
        if self._manual_timing_owner is not None and self._manual_timing_owner is not token:
            return False
        hub = getattr(self, "calibration_hub", None)
        if (
            self._calibrating
            or self.is_panel_calibration_busy()
            or (
                hub is not None
                and (
                    hub.is_calibrating
                    or hub.active_cover is not None
                    or bool(hub.queued_covers)
                    or hub.is_batch_running
                    or hub.has_manual_timing(exclude_cover=self)
                )
            )
        ):
            return False
        self.release_interrupted_panel_session()
        self._cancel_manual_timing_failsafe()
        self._cancel_tilt_followup(invalidate=True)
        self._manual_timing_owner = token
        if hub is not None:
            hub.begin_manual_timing(self, token)
        self._settles_on_timer = False
        target_hass = self.hass or self._hass
        if target_hass is not None and hasattr(target_hass, "loop"):

            @callback
            def _restore_on_timeout(_now: datetime) -> None:
                if self._manual_timing_owner is not token:
                    return
                self._manual_timing_failsafe_unsub = None
                self._manual_timing_owner = None
                if hub is not None:
                    hub.end_manual_timing(self, token)
                self._settles_on_timer = True
                self._recompute_active_settle()
                if bool(self._attr_is_opening or self._attr_is_closing):
                    target_hass.async_create_task(self.async_stop_cover())

            self._manual_timing_failsafe_unsub = async_call_later(
                target_hass,
                MANUAL_TIMING_RUN_TIMEOUT,
                HassJob(
                    _restore_on_timeout,
                    f"myhome cover manual timing failsafe {self._full_where}",
                    cancel_on_shutdown=True,
                ),
            )
        return True

    def end_manual_timing(self, owner: object | None = None) -> None:
        """Restore normal travel-timer settling after a guided manual timing run."""
        if owner is not None:
            if self._manual_timing_owner is not owner:
                return
        self._cancel_manual_timing_failsafe()
        self._manual_timing_owner = None
        hub = getattr(self, "calibration_hub", None)
        if hub is not None:
            hub.end_manual_timing(self, owner)
        self._settles_on_timer = True
        self._recompute_active_settle()

    @property
    def strategy(self) -> CoverKinematicsStrategy:
        """Return the active cover kinematics strategy."""
        return self._strategy

    @property
    def _travel_time_down(self) -> float:
        """Closing travel time in seconds, owned by the active strategy."""
        return self._strategy.travel_time_down

    @_travel_time_down.setter
    def _travel_time_down(self, value: float) -> None:
        self._strategy.travel_time_down = float(value)

    @property
    def _travel_time_up(self) -> float:
        """Opening travel time in seconds, owned by the active strategy."""
        return self._strategy.travel_time_up

    @_travel_time_up.setter
    def _travel_time_up(self, value: float) -> None:
        self._strategy.travel_time_up = float(value)

    @property
    def _min_motor_pulse(self) -> float:
        """Minimum motor pulse floor in seconds, owned by the active strategy."""
        return self._strategy.min_motor_pulse

    @_min_motor_pulse.setter
    def _min_motor_pulse(self, value: float) -> None:
        self._strategy.min_motor_pulse = float(value)

    @property
    def _slat_time(self) -> float:
        """Slat rotation time in seconds, owned by the active strategy."""
        return self._strategy.slat_time

    @_slat_time.setter
    def _slat_time(self, value: float) -> None:
        self._strategy.slat_time = float(value)

    @property
    def calibration_hub(self) -> CoverCalibrationHub:
        """Return the CoverCalibrationHub for this cover's gateway."""
        return get_calibration_hub(self._gateway_handler)

    # ── Travel-time helpers ──────────────────────────────────────────────

    def _travel_for(self, opening: bool) -> float:
        """Full-travel seconds for the given direction (motors are often slower going up)."""
        return self._strategy.travel_for_direction(opening)

    def _settle_travel_for(self, opening: bool) -> float:
        """Motor seconds from the run's start to its end stop, for the end-of-run settle.

        With a motion model and a known start, the model's remaining time; otherwise
        (an unknown model start or a run not yet anchored) the full travel time.
        Linear covers use the upstream drift-bounded settle calculation.
        """
        motion = self._motion
        if (motion.model is not None and motion.position is not None
                and motion.anchor is not None and motion.opening == opening):
            return motion.remaining(MotionPosition.at_height(1 if opening else 0))
        if motion.model is not None:
            return self._travel_for(opening)
        return self._full_run_settle_travel(opening)

    def _curtain_travel_for(self, opening: bool) -> float:
        """Curtain-only travel seconds for the given direction (end-to-end travel minus slat rotation)."""
        return self._strategy.curtain_travel_for(opening)

    def _accumulate_position_drift(self, segment_seconds: float, opening: bool) -> None:
        """Widen the position-drift bound after an unconfirmed timed movement segment."""
        if self._advanced or self._strategy.assumed_state:
            return
        max_travel = max(self._travel_for(opening), self._travel_for(not opening))
        self._position_drift_bound = accumulate_drift_bound(
            self._position_drift_bound,
            segment_seconds,
            max_travel,
        )

    def _full_run_settle_travel(self, opening: bool) -> float:
        """Return full-run settle seconds (before ``END_SETTLE_MARGIN``) for the active run (#973)."""
        full_travel = self._travel_for(opening)
        start_pos = (
            self._run_start_position
            if self._run_start_position is not None
            else self._start_position
        )
        if start_pos is None or self._position_drift_bound is None:
            return full_travel
        nominal_remaining = self._strategy.remaining_travel_for(
            start_pos, opening, entity=self
        )
        if nominal_remaining is None:
            return full_travel
        return compute_bounded_settle_travel(
            start_pos,
            opening,
            full_travel,
            nominal_remaining,
            self._position_drift_bound,
        )

    def _refresh_travel_attributes(self) -> None:
        attrs = self._attr_extra_state_attributes
        if not self._advanced:
            attrs["cover_motion_model"] = model_name(self._effective_cover_settings)
            attrs["opening_time"] = self._travel_time_up
            attrs["closing_time"] = self._travel_time_down
            # Through the strategy: a simple cover has no travel time to show.
            down = self._strategy.travel_for_direction(False)
            attrs["travel_time"] = int(round(down))
            attrs["travel_time_down"] = round(down, 2)
            attrs["travel_time_up"] = round(self._strategy.travel_for_direction(True), 2)
            attrs["min_motor_pulse"] = round(self._min_motor_pulse, 2)
            attrs["calibration_source"] = self._calibration_source
            attrs["calibrated_at"] = self._calibrated_at
            attrs["copied_from"] = self._copied_from
        elif self._slat_tilt:
            attrs["min_motor_pulse"] = round(self._min_motor_pulse, 2)
        # The motor-start anchor of the current run (wall clock) and the last
        # completed run as the backend measured it, motor start to stop write /
        # actuator stop: the card's stopwatch anchors on the former and saves the
        # latter, so the number never includes the queue wait or the
        # click-to-stop-frame delay.
        attrs["motion_started_at"] = self._motion_started_at
        attrs["last_run_seconds"] = self._last_run.get("seconds")
        attrs["last_run_direction"] = self._last_run.get("direction")
        attrs["last_run_ended_at"] = self._last_run.get("ended_at")

    # ── Echo model & relay-hold helpers ──────────────────────────────────

    def _arm_relay_hold(self, at: float, *, opening: bool | None = None) -> None:
        """Record until when a timed actuator's factory M=0 relay timer may stay energized (#959)."""
        if self._advanced:
            return
        # 65.0 s covers factory M=0 STOP_TIME=60 s + 1.38-1.5 s drift + 3.5 s margin (cover_motion.py).
        window = M0_RELAY_HOLD_WINDOW
        if opening is not None:
            travel = self._travel_for(opening)
            if travel + END_SETTLE_MARGIN > window:
                window = travel + END_SETTLE_MARGIN
        deadline = at + window
        if self._relay_hold_until is None or deadline > self._relay_hold_until:
            self._relay_hold_until = deadline
        if opening is not None:
            self._relay_hold_opening = opening
        self._relay_hold_cleared = False

    def _clear_relay_hold(self) -> None:
        """Clear the relay-hold window once a non-translation stop proves the relay opened."""
        if self._relay_hold_until is not None:
            self._relay_hold_cleared = True
        self._relay_hold_until = None
        self._relay_hold_opening = None

    def _actuator_relay_may_be_energized(self, now: float) -> bool:
        """Return True when a timed actuator's motor relay may currently be energized."""
        if self._attr_is_opening or self._attr_is_closing:
            return True
        if self._relay_hold_until is not None:
            if now < self._relay_hold_until:
                return True
            self._clear_relay_hold()
        return False

    def _omits_bus_pre_move_stop(self) -> bool:
        """Return True when the gateway omits synthetic SCS pre-move STOP frames (#959)."""
        if self._advanced or self._calibrating:
            return False
        if self._stop_before_move is True:
            return True
        if self._stop_before_move is False:
            return False
        return self._gateway_emits_pre_move_stop() is False or self._learned_stop_before_move

    def _opposite_relay_energized_for_scope(self, now: float, *, incoming_opening: bool) -> bool:
        """True when an un-pre-stopped scope move hits an opposite-energized relay (#959, #977)."""
        if not self._omits_bus_pre_move_stop():
            return False
        if self._is_tilting:
            pulse_moved = self._move_confirmed or self._tilt_follows is not None
            if pulse_moved and self._tilt_start_time is not None and now > self._tilt_start_time:
                return self._tilt_direction == ("close" if incoming_opening else "open")
        elif (self._attr_is_opening or self._attr_is_closing) and (
            self._move_confirmed or not self._has_lock_tracking()
        ):
            return bool(self._attr_is_closing) if incoming_opening else bool(self._attr_is_opening)
        if self._relay_hold_until is not None and now < self._relay_hold_until:
            return self._relay_hold_opening is (not incoming_opening)
        return False

    def _apply_scope_interlock_stop(self, now: float) -> None:
        """Settle an opposite-direction scope broadcast that tripped the actuator interlock to STOP."""
        was_tilting = self._is_tilting
        self._is_tilting = False
        self._cancel_stop_task()
        self._cancel_tilt_followup(invalidate=True)
        self._cancel_unconfirmed_move_timer()
        self._end_echo_window()
        self._end_run_from_unknown = False
        self._run_generation += 1
        self._last_stop_at = now
        self._stopped_event.set()
        if was_tilting:
            self._apply_tilt_stop(now, record_end=False)
        else:
            self._freeze_position(now)
        self._attr_is_opening = False
        self._attr_is_closing = False
        if self._attr_current_cover_position is not None:
            self._attr_is_closed = self._closed_for_current_position()
        self._relay_hold_until = now + PRE_MOVE_STOP_SETTLE_DELAY
        self._relay_hold_opening = None

    def _gateway_emits_pre_move_stop(self) -> bool | None:
        """Return whether the gateway serving this cover injects an SCS pre-move STOP."""
        emits = getattr(self._gateway_handler, "emits_cover_pre_move_stop", None)
        if isinstance(emits, bool):
            return emits
        model = getattr(self._gateway_handler, "model", None)
        if isinstance(model, str):
            return gateway_emits_cover_pre_move_stop(model)
        return None

    def _gateway_forwards_all_dim10(self) -> bool:
        """Return whether the gateway serving this cover forwards moving DIM 10 levels 101..254."""
        forwards = getattr(self._gateway_handler, "forwards_all_dim10_levels", None)
        if isinstance(forwards, bool):
            return forwards
        model = getattr(self._gateway_handler, "model", None)
        return isinstance(model, str) and gateway_forwards_all_dim10_levels(model)

    def _cancel_echo_stop_timer(self) -> None:
        """Cancel any pending ECHO_WINDOW terminal-stop fallback timer."""
        if self._echo_stop_unsub is not None:
            self._echo_stop_unsub()
            self._echo_stop_unsub = None

    def _cancel_unconfirmed_move_unsub(self) -> None:
        """Cancel any pending ECHO_WINDOW unconfirmed-move callback."""
        if self._unconfirmed_move_unsub is not None:
            self._unconfirmed_move_unsub()
            self._unconfirmed_move_unsub = None

    def _cancel_unconfirmed_move_timer(self) -> None:
        """Cancel any pending unconfirmed-move callback and active probe task."""
        self._cancel_unconfirmed_move_unsub()
        task = self._unconfirmed_move_task
        if task is not None:
            self._unconfirmed_move_task = None
            loop = task.get_loop()
            current = asyncio.current_task(loop) if loop.is_running() else None
            if task is not current and not task.done():
                task.cancel()

    @staticmethod
    def _stop_frame_kind(message: OWNMessage) -> str:
        """Classify a stationary WHO=2 status frame as ``'dim10'`` or ``'plain'``."""
        dimension = getattr(message, "dimension", getattr(message, "_dimension", None))
        if (
            dimension in (10, "10")
            or getattr(message, "current_position", None) is not None
            or getattr(message, "is_position_unknown", False) is True
        ):
            return "dim10"
        return "plain"

    def _arm_stop_pair(self, now: float, seen: Iterable[str] = ()) -> None:
        """Arm the paired-stop companion window for ``*2*0*`` <-> ``Dim 10``."""
        self._stop_pair_until = now + self._echo_window
        self._stop_pair_seen = set(seen)
        self._stop_pair_translation_seen = False

    def _clear_stop_pair(self) -> None:
        """Clear any armed paired-stop companion window."""
        self._stop_pair_until = None
        self._stop_pair_seen = set()
        self._stop_pair_translation_seen = False

    def _consume_stop_pair_translation(self, now: float) -> bool:
        """Consume a single pre-status ``*2*1000#0*`` stop translation for an armed stop pair."""
        until = self._stop_pair_until
        if (
            until is not None
            and now <= until
            and not self._stop_pair_seen
            and not self._stop_pair_translation_seen
        ):
            self._stop_pair_translation_seen = True
            return True
        return False

    def _consume_stop_pair_companion(
        self, message: OWNMessage, now: float, *, own_point: bool
    ) -> bool:
        """Consume the companion frame of a paired ``*2*0*`` <-> ``Dim 10`` stop echo."""
        until = self._stop_pair_until
        if until is None or not own_point or self._advanced or self.scope is not None:
            return False
        kind = self._stop_frame_kind(message)
        if now <= until and kind not in self._stop_pair_seen:
            self._stop_pair_seen.add(kind)
            if len(self._stop_pair_seen) >= 2:
                self._clear_stop_pair()
            return True
        self._clear_stop_pair()
        return False

    @property
    def _echo_window(self) -> float:
        """Return the command-echo correlation window (4.0 s on ZigBee, ECHO_WINDOW on SCS)."""
        return ZIGBEE_ECHO_WINDOW if getattr(self, "_is_zigbee", False) else ECHO_WINDOW

    def _begin_command(self, cmd: str, *, clear_protective: bool = True) -> None:
        """Open an echo window for a command we are about to queue.

        Until the write time is known the window is bounded from enqueue by the
        worst queue wait plus the echo window: a frame that is never written
        (queue flushed on shutdown, refused connection) must not leave the
        window open, or every later stop frame would be taken for an echo.
        """
        self._cancel_echo_stop_timer()
        self._cancel_unconfirmed_move_unsub()
        self._clear_stop_pair()
        if self._unconfirmed_tilt_end is not None:
            self._clear_pulse_end()
        prot = self._owed_protection() if not clear_protective else None
        if clear_protective:
            self._clear_protection()
        self._carried_prior_pulse = None
        self._last_stop_written = None
        self._last_pulse_stop_failed = False
        self._run_generation += 1
        if prot is not None:
            prot.protection_generation = self._run_generation
        self._pending_cmd = cmd
        self._closing_stopped_at = self._limit_stop = None
        if cmd != "stop":
            self._pulse_levels = None
            if self._motion.anchor is not None:
                self._pre_run_dim10_level = None  # an earlier run already left that level
            elif self._last_dim10_level is not None:
                self._pre_run_dim10_level = self._last_dim10_level
            self._last_dim10_level = None
        self._echo_until = time.monotonic() + WRITE_TIMEOUT + self._echo_window
        self._motor_started = asyncio.Event()
        self._stop_translation_seen = False
        self._echo_stop_at = None
        self._echo_stop_position = None
        self._echo_awaiting_run_level = False

    def _track_write(self, written) -> None:  # type: ignore
        """Anchor the echo window (and the clock) on the real write time."""
        if not isinstance(written, asyncio.Future):
            # No delivery information (legacy gateway object): bound the window
            # from enqueue so an external frame can never be mistaken for an
            # echo indefinitely.
            now = time.monotonic()
            self._echo_until = now + self._echo_window
            if self._is_tilting and self._tilt_pulse is not None:
                self._tilt_pulse.commit(now)
            if (
                self._pending_cmd in ("open", "close")
                and not self._is_tilting
                and not self._is_scope_excluded()
            ):
                self._arm_relay_hold(now, opening=self._pending_cmd == "open")
            return
        if self._pending_cmd in ("open", "close") and not self._is_tilting:
            self._move_written = written
        generation = self._run_generation

        @callback
        def _on_written(fut: asyncio.Future) -> None:  # type: ignore
            if generation != self._run_generation:
                _consume_write_exception(fut)
                return
            if fut.cancelled() or fut.exception() is not None:
                # The frame never reached the bus: abort motion if this was an open/close
                # command so the entity does not stay stuck in an opening/closing state.
                # Keep an active _stop_task alive so _await_motion_anchor() can surface
                # the delivery failure instead of swallowing it as a task cancellation.
                # A slat pulse's own auto-stop task settles a failed pulse.
                if self._pending_cmd in ("open", "close") and not self._is_tilting:
                    has_stop_task = self._stop_task is not None and not self._stop_task.done()
                    self._abort_motion(cancel_stop_task=not has_stop_task)
                else:
                    self._end_echo_window()
                    if self._is_unconfirmed_lock_tracked_p2p_run():
                        self._arm_unconfirmed_move_timer(
                            self._provisional_write_ts
                            if self._provisional_write_ts is not None
                            else time.monotonic()
                        )
                    else:
                        self._recompute_active_settle()
                return
            write_ts = fut.result()
            self._echo_until = write_ts + self._echo_window
            if self._echo_stop_at is not None:
                self._arm_echo_stop_timer(write_ts)
            if self._is_tilting:
                # A legacy sender may only report delivery, without a guard.
                if self._tilt_pulse is not None:
                    self._tilt_pulse.commit(write_ts)
                return
            if self._pending_cmd in ("open", "close") and not self._motor_started.is_set():
                if self.scope is not None or self._following_scope:
                    self._move_confirmed = True
                    self._anchor_run(write_ts)
                elif not self._has_lock_tracking():
                    self._provisional_write_ts = write_ts
                    delay = MOTOR_START_DELAY if self._motion.model is not None and self._motion.position is None else 0
                    self._anchor_run(write_ts + delay)
                else:
                    self._provisional_write_ts = write_ts
                    if self._stop_task is None or self._stop_task.done():
                        self._arm_unconfirmed_move_timer(write_ts)
            elif self._pending_cmd == "stop":
                if self._relay_hold_until is not None:
                    self._relay_hold_until = min(
                        self._relay_hold_until, write_ts + PRE_MOVE_STOP_SETTLE_DELAY
                    )
                    self._relay_hold_opening = None
                if not self._motor_started.is_set():
                    # Motion stops within ~0.04-0.12 s of the write on measured
                    # gateways (MyHOMEServer1 34-47 ms, F461 64-120 ms; #302, #705).
                    # Freeze provisionally at write_ts (+ MOTOR_STOP_DELAY) while
                    # _handle_echo re-anchors to the stop status arrival if relayed.
                    if (
                        (self._attr_is_opening or self._attr_is_closing)
                        and not self._move_confirmed
                        and self._has_lock_tracking()
                    ):
                        self._settle_unconfirmed_stop(write_ts + MOTOR_STOP_DELAY)
                    else:
                        self._freeze_position(write_ts + MOTOR_STOP_DELAY)
                        self._motor_started.set()
            # The estimate changed (clock started, or frozen): show it. Not every
            # gateway relays the stop status that would otherwise repaint it.
            self._publish_state()

        written.add_done_callback(_on_written)

    def _in_echo_window(self, now: float) -> bool:
        if is_in_echo_window(self._echo_until, now):
            return True
        if self._echo_until is not None:
            self._end_echo_window()
        return False

    def _end_echo_window(self) -> None:
        self._cancel_echo_stop_timer()
        self._cancel_unconfirmed_move_unsub()
        self._pending_cmd = None
        self._echo_until = None
        self._pending_stop_context = None
        self._stop_translation_seen = False
        self._echo_stop_at = None
        self._echo_stop_position = None
        self._echo_awaiting_run_level = False

    def _tracks_own_live_refresh(self) -> bool:
        """Whether this entity runs its own 1 s position-refresh ticker during a timed run."""
        return True

    def _start_live_refresh(self) -> None:
        """Start a cosmetic ~1 s state-republish ticker while a timed curtain run is active.

        ``current_cover_position`` already computes an interpolated value on demand
        (``TimedCurtainStrategy.current_position``); nothing previously asked Home
        Assistant to re-read it while a run was active, so the UI slider stayed at
        its pre-run value until the run settled or stopped. This ticker only
        republishes entity state when the rounded percentage changes; it never
        modifies the position estimate, settle timers, echo window, or calibration.

        Skipped for: advanced (``Dimension 10``) covers, whose hardware reports level
        only at motor start and motor stop with no local travel-time interpolation;
        assumed-state (simple) covers, which expose no numeric position; scope covers
        with known members, which repaint from their members' own state changes; a
        run from an unknown start position, where ``current_cover_position`` stays
        ``None`` until an end stop; slat-tilt pulses; and active calibration runs.
        """
        self._stop_live_refresh()
        if (
            self.hass is None
            or not self._tracks_own_live_refresh()
            or self._advanced
            or self._strategy.assumed_state
            or self._start_position is None
            or self._is_tilting
            or self._calibrating
        ):
            return
        self._live_refresh_last_published = self.current_cover_position

        @callback
        def _tick(_now: datetime) -> None:
            if (
                not (self.is_opening or self.is_closing)
                or not self._tracks_own_live_refresh()
                or self._is_tilting
                or self._calibrating
            ):
                self._stop_live_refresh()
                return
            if self.hass is None or self.platform is None or not self.entity_id:
                return
            current = self.current_cover_position
            if current is None or current == self._live_refresh_last_published:
                return
            self._live_refresh_last_published = current
            self._publish_state()

        self._live_refresh_unsub = async_track_time_interval(
            self.hass,
            _tick,
            LIVE_POSITION_REFRESH_INTERVAL,
            name=f"myhome cover live refresh {self._full_where}",
            cancel_on_shutdown=True,
        )

    def _stop_live_refresh(self) -> None:
        """Cancel the ticker started by ``_start_live_refresh``, if any."""
        if self._live_refresh_unsub is not None:
            self._live_refresh_unsub()
            self._live_refresh_unsub = None
        self._live_refresh_last_published = None

    def _anchor_run(self, at: float) -> None:
        """Anchor the running estimate and the run measurement on the motor start."""
        self._pulse_levels = None
        self._last_dim10_level = None
        self._closing_stopped_at = self._limit_stop = None
        self._run_session, self._run_had_gap = self._who2_event_session(), False
        if self._motion.model is not None:
            self._motion.start(at)
        self._move_start_time = at
        self._run_started_at = at
        if self._run_start_position is None:
            self._run_start_position = self._start_position
        is_opening = bool(self._attr_is_opening)
        is_closing = bool(self._attr_is_closing)
        if self._slat_tilt and self._run_start_tilt is None:
            self._run_start_tilt = (
                self._attr_current_cover_tilt_position
                if self._attr_current_cover_tilt_position is not None
                else (0 if is_opening else 100)
            )
        # The strategy owns the lead of every run, with or without slat tilt.
        self._run_lead = self._move_lead = self._slat_lead_time(is_opening, is_closing)
        if is_opening or is_closing:
            self._arm_relay_hold(at, opening=is_opening)
            self._strategy.on_run_started(self, "open" if is_opening else "close", self._run_start_position, at)
            self._start_live_refresh()
        started = dt_util.utcnow() - timedelta(seconds=max(0.0, time.monotonic() - at))
        self._motion_started_at = started.isoformat(timespec="milliseconds")
        self._refresh_travel_attributes()

    def _slat_lead_time(self, is_opening: bool, is_closing: bool) -> float:
        """Seconds a curtain run spends turning the slats before the curtain moves."""
        if self._is_tilting or not (is_opening or is_closing):
            return 0.0
        return self._strategy.lead_time_for(is_opening, entity=self)

    def _turn_slats_for_run(
        self, at: float, run_started_at: float | None, was_opening: bool, was_closing: bool
    ) -> None:
        """Turn the slats for a curtain run that ended at ``at``."""
        if not self._slat_tilt or not (was_opening or was_closing):
            return
        run_duration = max(0.0, at - run_started_at) if run_started_at is not None else (self._slat_time + 1.0)
        direction = "open" if was_opening else "close"
        self._attr_current_cover_tilt_position = self._strategy.turn_slats_after(
            self._attr_current_cover_tilt_position, run_duration, direction
        )
        self._tilt_assumed_from_end = False
        self._restored_tilt_level = None

    @staticmethod
    def _is_unwritten_move(move_written: asyncio.Future[Any] | None) -> bool:
        """Return True when a queued move was cancelled unwritten by stop cancel-coalescing (#1014)."""
        return (
            isinstance(move_written, asyncio.Future)
            and move_written.cancelled()
            and getattr(move_written, "_not_written", False) is True
        )

    def _freeze_position(self, at: float, *, end_stop_tolerance: float = 0.0) -> None:
        """Turn the running estimate into a fixed position as of ``at`` (a stop ended the run).

        ``end_stop_tolerance``: seconds before the travel time within which the stop is
        still the end stop (the actuator's own limit stop on a full run, see
        END_STOP_TOLERANCE); 0 for a stop HA or a keypad commanded.
        """
        self._pre_run_dim10_level = None
        self._stop_live_refresh()
        if self._calibration is not None:
            # The panel is measuring these timings; they cannot confirm its drift.
            self._position_drift_bound = None
        is_opening = bool(self._attr_is_opening)
        is_closing = bool(self._attr_is_closing)
        run_started_at = self._run_started_at
        move_written = self._move_written
        self._move_written = None
        # A queued move cancelled unwritten by implicit WHO 2 stop cancel-coalescing
        # (#1014) never moved the motor: neither turn slats nor flip assumed-state is_closed.
        unwritten_move = (
            (is_opening or is_closing)
            and run_started_at is None
            and self._move_start_time is None
            and self._is_unwritten_move(move_written)
        )
        if (
            not unwritten_move
            and (is_opening or is_closing)
            and (run_started_at is not None or self._strategy.assumed_state)
        ):
            self._ran_since_start = True
        lead = self._move_lead if self._move_start_time is not None else 0.0
        if self._run_started_at is not None:
            self._last_run = {
                "seconds": round(max(0.0, at - self._run_started_at), 2),
                "direction": "open" if is_opening else "close" if is_closing else None,
                "ended_at": dt_util.utcnow().isoformat(timespec="milliseconds"),
            }
            self._run_started_at = None
            self._motion_started_at = None
            self._refresh_travel_attributes()
        end_stop = (
            not self._advanced
            and not self._strategy.assumed_state
            and run_started_at is not None
            and (is_opening or is_closing)
            and (travel := self._travel_for(is_opening)) > 0
            and at + end_stop_tolerance >= run_started_at + self._remaining_run(is_opening, travel)
        )
        curtain_at = max(self._move_start_time, at - lead) if self._move_start_time is not None else at
        # None: the run started at an unknown position, which only an end stop resolves.
        start_position = self._start_position
        if self._strategy.assumed_state:
            frozen: int | None = None
        elif end_stop:
            frozen = 100 if is_opening else 0
        elif self._move_start_time is not None and (is_opening or is_closing):
            if start_position is None:
                # A run from an unknown position that did not reach an end stop.
                frozen = None
            else:
                # None: the strategy does not know the position (yet).
                frozen = self._strategy.position_after(
                    start_position,
                    max(0.0, at - self._move_start_time),
                    "open" if is_opening else "close",
                    entity=self,
                    lead=lead,
                )
        elif start_position is None:
            frozen = self._attr_current_cover_position
        else:
            frozen = compute_freeze_position(
                start_position,
                self._move_start_time,
                curtain_at,
                self._curtain_travel_for(is_opening),
                is_opening,
                is_closing,
                self._attr_current_cover_position,
            )
        if self._motion.model is not None:
            if end_stop:
                self._motion.confirm(100 if is_opening else 0)
            else:
                self._motion.stop(at)
            position = self._motion.position
            frozen = round(position.height * 100) if position else None
        self._attr_current_cover_position = frozen
        if self._move_start_time is not None:
            if frozen is not None:
                self._start_position = frozen
            self._move_start_time = None
        if not unwritten_move:
            self._turn_slats_for_run(at, run_started_at, is_opening, is_closing)
        if run_started_at is not None and (is_opening or is_closing):
            self._strategy.on_run_ended(self, "end_stop" if end_stop else "stop", frozen, at)
            if end_stop and frozen is not None:
                self._strategy.on_position_confirmed(self, frozen, "end_stop")
                if not self._calibrating and self._calibration is None:
                    self._position_drift_bound = 0.0
            elif frozen is None:
                self._position_drift_bound = None
            else:
                self._accumulate_position_drift(max(0.0, at - run_started_at), is_opening)
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._run_start_position = None
        self._run_start_tilt = None
        self._run_lead = self._move_lead = 0.0
        self._auto_stop_duration = None
        self._expected_run_duration = None
        self._timed_target_position = None
        self._full_run_to_end = False
        self._provisional_write_ts = None
        self._move_confirmed = False
        self._probing_p2p_direction = None
        self._following_scope = False
        if self._attr_current_cover_position is not None:
            self._attr_is_closed = self._closed_for_current_position()
        elif unwritten_move:
            self._attr_is_closed = self._is_closed_before_move
        elif self._strategy.assumed_state and (is_opening or is_closing):
            # No position to derive it from: an assumed-state cover is closed after
            # a closing run and open after an opening one, as HA's optimistic covers.
            self._attr_is_closed = is_closing
        elif not self._advanced and (is_opening or is_closing):
            # A positioned cover whose position is still unknown: so is its state.
            self._attr_is_closed = None
        self._apply_pending_cover_profile()

    def _remaining_run(self, opening: bool, travel: float) -> float:
        """Motor seconds of the running full run: a motion model knows them from any height."""
        model, position = self._motion.model, self._motion.position
        if model is None or position is None or self._motion.anchor is None:
            return travel
        return model.duration(position, MotionPosition.at_height(1 if opening else 0), opening=opening)

    def _settle_unconfirmed_stop(self, stop_at: float | None = None) -> None:
        """Clear unconfirmed optimistic motion on stop without drifting position or slats."""
        self._stop_live_refresh()
        self._move_written = None
        self._run_start_position = None
        self._run_start_tilt = None
        self._run_lead = self._move_lead = 0.0
        self._pending_stop_context = None
        self._auto_stop_duration = None
        self._expected_run_duration = None
        self._timed_target_position = None
        self._end_run_from_unknown = False
        self._full_run_to_end = False
        self._provisional_write_ts = None
        self._move_confirmed = False
        self._probing_p2p_direction = None
        self._following_scope = False
        self._move_start_time = None
        self._run_started_at = None
        self._motion_started_at = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        if self._attr_current_cover_position is not None:
            self._start_position = self._attr_current_cover_position
            self._attr_is_closed = self._closed_for_current_position()
        else:
            self._start_position = None
            self._attr_is_closed = self._is_closed_before_move
        self._stop_motion_model(stop_at if stop_at is not None else time.monotonic())
        self._motion.abort()
        self._return_to_pre_run_level()
        self._refresh_travel_attributes()
        self._motor_started.set()

    def _abort_motion(
        self, *, cancel_stop_task: bool = True, stop_motion_at: float | None = None
    ) -> None:
        """Abort motion state when a command frame failed to reach the bus.

        ``stop_motion_at``: when the bus proved the motor stopped or locked. An earlier run
        that the command was to replace then ended at that time; without that proof it
        goes on until its own stop (#1178).
        """
        # Nothing pends on the model once a run is confirmed; before that, an anchor without
        # a pending direction is the aborted command's own, set at its write.
        earlier_run = (
            self._motion.anchor
            if stop_motion_at is None and (self._motion.pending is not None or self._move_confirmed)
            else None
        )
        self._clear_protection()
        self._stop_live_refresh()
        if cancel_stop_task:
            self._cancel_stop_task()
        self._cancel_unconfirmed_move_timer()
        self._end_echo_window()
        self._clear_stop_pair()
        if self._run_started_at is not None:
            self._strategy.on_run_ended(self, "abort", self._attr_current_cover_position, time.monotonic())
        self._move_written = None
        self._run_start_position = None
        self._run_start_tilt = None
        self._run_lead = self._move_lead = 0.0
        self._pending_stop_context = None
        self._auto_stop_duration = None
        self._expected_run_duration = None
        self._timed_target_position = None
        self._end_run_from_unknown = False
        self._full_run_to_end = False
        self._provisional_write_ts = None
        self._move_confirmed = False
        self._probing_p2p_direction = None
        self._following_scope = False
        self._move_start_time = None
        self._run_started_at = None
        self._motion_started_at = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._is_tilting = False
        if self._attr_current_cover_position is not None:
            self._start_position = self._attr_current_cover_position
            self._attr_is_closed = self._closed_for_current_position()
        else:
            # No position to derive the state from (unknown, or an assumed-state
            # cover): nothing moved, so the state is what it was before the command.
            self._start_position = None
            self._position_drift_bound = None
            self._attr_is_closed = self._is_closed_before_move
        if earlier_run is not None:
            self._resume_earlier_run(earlier_run)
        else:
            self._stop_motion_model(
                stop_motion_at if stop_motion_at is not None else time.monotonic()
            )
            self._motion.abort()
            self._return_to_pre_run_level()
        self._apply_pending_cover_profile()
        self._refresh_travel_attributes()
        self._publish_state()

    def _abort_write(self, is_tilting: bool) -> None:
        """Undo the local state of a direction command that never reached the bus."""
        if is_tilting:
            self._abort_tilt()
        elif not self._advanced:
            self._abort_motion()

    def _arm_echo_stop_timer(self, now: float) -> None:
        """Ensure ECHO_WINDOW expiry settles a terminal stop even without an active _stop_task."""
        self._cancel_echo_stop_timer()
        if self.hass is None or (self._stop_task is not None and not self._stop_task.done()):
            return
        generation = self._run_generation
        delay = max(
            0.0,
            (self._echo_until - now) if self._echo_until is not None else self._echo_window,
        )

        @callback
        def _on_echo_stop_expired(_now: Any) -> None:
            self._echo_stop_unsub = None
            if (
                generation == self._run_generation
                and not self._motor_started.is_set()
                and self._echo_stop_at is not None
            ):
                self._apply_echo_window_stop()

        self._echo_stop_unsub = async_call_later(
            self.hass,
            delay,
            HassJob(_on_echo_stop_expired, f"myhome cover echo stop {self._full_where}", cancel_on_shutdown=True),
        )

    def _apply_echo_window_stop(self) -> None:
        """Settle an unfollowed *2*0*WHERE## inside ECHO_WINDOW as a terminal stop (#959)."""
        stop_at = self._echo_stop_at if self._echo_stop_at is not None else time.monotonic()
        stop_pos = self._echo_stop_position
        pending_cmd = self._pending_cmd
        at_target_limit = (pending_cmd == "open" and stop_pos == 100) or (
            pending_cmd == "close" and stop_pos == 0
        )
        if self._gateway_emits_pre_move_stop() is None and not at_target_limit:
            self._learned_stop_before_move = True
        follows_model = self._follows_motion_model()
        known = self.current_cover_position if follows_model else self._attr_current_cover_position
        if stop_pos is not None and known is None and not self._strategy.assumed_state:
            if follows_model:
                self._motion.confirm(stop_pos)
            self._attr_current_cover_position = stop_pos
            self._start_position = stop_pos
            self._attr_is_closed = stop_pos == 0
            if self._level_resets_drift(stop_pos):
                self._position_drift_bound = 0.0
            if stop_pos in (0, 100):
                self._strategy.on_position_confirmed(self, stop_pos, "end_stop")
        self._clear_relay_hold()
        self._run_generation += 1
        self._last_stop_at = stop_at
        self._stopped_event.set()
        LOGGER.debug(
            "%s Stop frame for %s inside echo window was not followed by motor start; cover stopped.",
            self._gateway_handler.log_id,
            self._full_where,
        )
        self._abort_motion(stop_motion_at=stop_at)
        if stop_pos is not None:
            self._settle_rest_level(stop_pos)

    def _is_unconfirmed_lock_tracked_p2p_run(self) -> bool:
        """Return True while a timed P2P run on a lock-tracking gateway is still unconfirmed."""
        return (
            not self._advanced
            and bool(self._attr_is_opening or self._attr_is_closing)
            and not self._is_tilting
            and not self._move_confirmed
            and self._has_lock_tracking()
            and self.scope is None
            and not self._following_scope
        )

    def _arm_unconfirmed_move_timer(self, write_ts: float) -> None:
        """Arm an ECHO_WINDOW expiry probe when no settle/auto-stop task is active."""
        self._cancel_unconfirmed_move_timer()
        if self.hass is None or self._calibrating:
            return
        generation = self._run_generation
        motor_started = self._motor_started
        delay = max(0.0, (write_ts + self._echo_window) - time.monotonic())

        async def _probe_unconfirmed() -> None:
            try:
                await self._verify_unconfirmed_p2p_move(generation, motor_started, write_ts)
            except (asyncio.CancelledError, _MoveSuperseded):
                pass
            else:
                if generation == self._run_generation:
                    self._recompute_active_settle()
            finally:
                if self._unconfirmed_move_task is asyncio.current_task():
                    self._unconfirmed_move_task = None

        @callback
        def _on_expired(_now: Any) -> None:
            self._unconfirmed_move_unsub = None
            if (
                generation != self._run_generation
                or motor_started.is_set()
                or self.hass is None
            ):
                return
            if self._echo_stop_at is not None:
                self._apply_echo_window_stop()
                return
            task = self.hass.async_create_background_task(
                _probe_unconfirmed(),
                name=f"myhome cover unconfirmed probe {self._full_where}",
            )
            if not task.done():
                self._unconfirmed_move_task = task

        self._unconfirmed_move_unsub = async_call_later(
            self.hass,
            delay,
            HassJob(
                _on_expired,
                f"myhome cover unconfirmed move {self._full_where}",
                cancel_on_shutdown=True,
            ),
        )

    async def _verify_unconfirmed_p2p_move(
        self,
        generation: int,
        motor_started: asyncio.Event,
        write_ts: float | None,
    ) -> float:
        """Probe ``*#2*WHERE##`` when ``ECHO_WINDOW`` expires without a P2P motor-start echo."""
        if self.actuator_locked is True:
            self._abort_motion(stop_motion_at=time.monotonic())
            raise _MoveSuperseded
        if self._pending_cmd in ("open", "close"):
            self._probing_p2p_direction = self._pending_cmd
        elif self._attr_is_opening:
            self._probing_p2p_direction = "open"
        elif self._attr_is_closing:
            self._probing_p2p_direction = "close"
        try:
            send_status_req = getattr(self._gateway_handler, "send_status_request", None)
            res = (
                send_status_req(OWNAutomationCommand.status(self._full_where))
                if callable(send_status_req)
                else None
            )
            probe = await res if inspect.isawaitable(res) else res
            if not isinstance(probe, asyncio.Future):
                self._move_confirmed = True
                if self._probing_p2p_direction in ("open", "close"):
                    self._attr_is_opening = self._probing_p2p_direction == "open"
                    self._attr_is_closing = self._probing_p2p_direction == "close"
                    self._attr_is_closed = False
                anchor_ts = (write_ts + MOTOR_START_DELAY) if write_ts is not None else time.monotonic()
                self._anchor_run(anchor_ts)
                self._publish_state()
                return anchor_ts

            await asyncio.wait({probe}, timeout=WRITE_TIMEOUT)
            await asyncio.sleep(0)
            if (
                getattr(probe, "_empty_reply", False) is True
                and not motor_started.is_set()
                and generation == self._run_generation
            ):
                await asyncio.sleep(_EMPTY_PROBE_GRACE_S)
            if generation != self._run_generation:
                if not self._move_confirmed:
                    raise _MoveSuperseded
                return self._move_start_time if self._move_start_time is not None else time.monotonic()
            if not motor_started.is_set():
                if not self._run_may_finish_in_echo_window():
                    self._actuation_unconfirmed = True
                self._clear_relay_hold()
                self._abort_motion(stop_motion_at=time.monotonic())
                raise _MoveSuperseded
            self._move_confirmed = True
            return self._move_start_time if self._move_start_time is not None else time.monotonic()
        finally:
            if generation == self._run_generation:
                self._probing_p2p_direction = None

    async def _await_motion_anchor(self, written) -> float:  # type: ignore
        """Wait for our frame to be written and for the motor-start echo.

        Returns the monotonic time motion is anchored on: the direction echo
        if the gateway relayed one inside the window, else the write time.
        Raises HomeAssistantError if the frame was cancelled, failed, or timed out.
        """
        generation = self._run_generation
        motor_started = self._motor_started
        write_ts: float | None = None
        if isinstance(written, asyncio.Future):
            # asyncio.wait() only raises CancelledError when *this* task is cancelled
            # (never when `written` itself is cancelled by drop_superseded / NACK / shutdown),
            # and never cancels `written` on timeout.
            done, _ = await asyncio.wait({written}, timeout=WRITE_TIMEOUT)
            if not done:
                if generation == self._run_generation:
                    self._abort_motion()
                raise HomeAssistantError(
                    f"{self._display_name}: direction command was not delivered to the bus within {WRITE_TIMEOUT:.0f} s",
                    translation_domain=DOMAIN,
                    translation_key="command_delivery_timeout",
                    translation_placeholders={"name": self._display_name, "timeout": f"{WRITE_TIMEOUT:.0f}"},
                )
            if written.cancelled():
                if generation == self._run_generation:
                    self._abort_motion()
                raise HomeAssistantError(
                    f"{self._display_name}: direction command delivery was cancelled before reaching the bus",
                    translation_domain=DOMAIN,
                    translation_key="command_delivery_cancelled",
                    translation_placeholders={"name": self._display_name},
                )
            try:
                write_ts = written.result()
            except Exception as err:
                if generation == self._run_generation:
                    self._abort_motion()
                raise HomeAssistantError(
                    f"{self._display_name}: direction command delivery failed: {err}",
                    translation_domain=DOMAIN,
                    translation_key="command_delivery_failed",
                    translation_placeholders={"name": self._display_name, "error": str(err)},
                ) from err
        if generation != self._run_generation:
            return self._move_start_time if self._move_start_time is not None else time.monotonic()
        # The window ends _echo_window after the write; computed here from the write
        # time itself, as this task may run before the future's callbacks did.
        deadline = (write_ts if write_ts is not None else time.monotonic()) + self._echo_window
        remaining = deadline - time.monotonic()
        if remaining > 0 and not motor_started.is_set():
            try:
                await asyncio.wait_for(motor_started.wait(), remaining)
            except TimeoutError:
                pass
        if generation != self._run_generation:
            return self._move_start_time if self._move_start_time is not None else time.monotonic()
        if not motor_started.is_set() and self._echo_stop_at is not None:
            self._apply_echo_window_stop()
            raise _MoveSuperseded
        if not motor_started.is_set() and self.scope is None and not self._following_scope:
            return await self._verify_unconfirmed_p2p_move(generation, motor_started, write_ts)
        if not motor_started.is_set() and write_ts is not None and self._move_start_time == write_ts:
            # No direction status relayed (not every gateway does): the motor
            # started a measured MOTOR_START_DELAY after the write, not at it.
            self._anchor_run(write_ts + MOTOR_START_DELAY)
        if self._move_start_time is None:
            self._anchor_run(time.monotonic())
        return self._move_start_time  # type: ignore

    def _cancel_wall_settle(self) -> None:
        """Cancel any scheduled external/wall end-of-run settle callback."""
        if self._wall_settle_unsub is not None:
            self._wall_settle_unsub()
            self._wall_settle_unsub = None

    def _cancel_stop_task(self) -> None:
        """Cancel any running scheduled auto-stop task or wall settle timer."""
        # A cancelled settle can no longer anchor a run from unknown: the next
        # stop status must end the run normally (a reversal or an HA stop).
        self._end_run_from_unknown = False
        self._timed_target_position = None
        self._cancel_wall_settle()
        self._cancel_unconfirmed_move_timer()
        if self._stop_task is not None:
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if self._stop_task is not current and not self._stop_task.done():
                self._stop_task.cancel()
            self._stop_task = None

    @property
    def current_cover_position(self) -> int | None:
        """Return current cover position (interpolated if moving)."""
        if not self._advanced and self._motion.model is not None:
            position = self._motion.sample(time.monotonic())
            return round(position.height * 100) if position else None
        return self._strategy.current_position(self, time.monotonic())

    def _enable_slat_tilt(self) -> None:
        """Enable Venetian blind slat / louvre tilt capabilities."""
        self._slat_tilt = True
        # The strategy decides: built-in timed becomes Venetian, others stay.
        self._strategy = self._strategy.with_slat_tilt()
        if getattr(self, "_configured_device_class", None) is None:
            self._attr_device_class = CoverDeviceClass.BLIND
        current_features = self._attr_supported_features or CoverEntityFeature(0)
        self._attr_supported_features = (
            current_features
            | CoverEntityFeature.SET_TILT_POSITION
            | CoverEntityFeature.OPEN_TILT
            | CoverEntityFeature.CLOSE_TILT
            | CoverEntityFeature.STOP_TILT
        )
        if getattr(self, "_attr_extra_state_attributes", None) is not None:
            self._attr_extra_state_attributes["slat_tilt"] = True
            self._attr_extra_state_attributes["slat_time"] = self._slat_time
            self._attr_extra_state_attributes["min_motor_pulse"] = round(self._min_motor_pulse, 2)

    def _invalidate_scope_tilt_followups(self) -> None:
        """Invalidate any pending two-step homing follow-up on scopes containing this cover."""
        if self.scope is not None or self._family is None:
            return
        for cover in self._family._covers:
            if (
                cover is not self
                and cover.scope is not None
                and cover.scope.contains(self)
                and (
                    cover._is_tilting
                    or cover._tilt_followup_task is not None
                    or cover._pulse_stop_written is not None
                    or cover._pulse_stop_inflight_gen is not None
                )
            ):
                cover._cancel_tilt_followup(invalidate=True)

    def _cancel_tilt_followup(
        self, *, invalidate: bool = False, propagate_scope: bool = True
    ) -> None:
        """Cancel any pending two-step unknown-tilt homing follow-up task."""
        if invalidate:
            self._tilt_request_seq += 1
            if propagate_scope:
                self._invalidate_scope_tilt_followups()
        task = self._tilt_followup_task
        if task is not None:
            self._tilt_followup_task = None
            loop = task.get_loop()
            current = asyncio.current_task(loop) if loop.is_running() else None
            if task is not current and not task.done():
                task.cancel()

    def _resolved_tilt_geometry(self) -> TiltGeometry:
        """Return the active resolved HA 2026.12 slat tilt geometry."""
        return self._tilt_geometry

    def _apply_tilt_moving_state(self) -> None:
        """Apply HA semantic opening/closing state for an active slat pulse."""
        opening = (
            self._tilt_semantic_opening
            if self._tilt_semantic_opening is not None
            else self._tilt_direction == "open"
        )
        self._attr_is_opening = opening
        self._attr_is_closing = not opening

    @property
    def open_tilt_position(self) -> int | None:
        """Return configured open tilt position override, or None for HA default."""
        return self._resolved_tilt_geometry().raw_open_position

    @property
    def closed_tilt_positions(self) -> list[int] | None:
        """Return configured closed tilt positions override, or None for HA default."""
        raw = self._resolved_tilt_geometry().raw_closed_positions
        return list(raw) if raw is not None else None

    @property
    def tilt_start_angle(self) -> int | None:
        """Return configured slat angle at tilt 0%, or None if unset."""
        return self._resolved_tilt_geometry().start_angle

    @property
    def tilt_end_angle(self) -> int | None:
        """Return configured slat angle at tilt 100%, or None if unset."""
        return self._resolved_tilt_geometry().end_angle

    @property
    def current_cover_tilt_position(self) -> int | None:
        """Return the current tilt position of the cover."""
        return self._attr_current_cover_tilt_position

    @property
    def is_opening(self) -> bool:
        """Return if the cover is opening."""
        return self._attr_is_opening  # type: ignore

    @property
    def is_closing(self) -> bool:
        """Return if the cover is closing."""
        return self._attr_is_closing  # type: ignore

    def _closed_for_current_position(self) -> bool | None:
        """Return closed state aligned with ``_motion_is_closed()`` for nonlinear timed covers."""
        if self._motion.model is not None and not self._advanced:
            return self._motion_is_closed(self._motion.position)
        return self._attr_current_cover_position == 0

    def _motion_is_closed(self, position: MotionPosition | None) -> bool | None:
        """Return closed state for a nonlinear ``MotionPosition``.

        Venetian blinds (``slat_tilt: true``) tie ``is_closed`` strictly to curtain
        height (``current_cover_position == 0``) because slat angle has independent
        tilt controls; non-``slat_tilt`` roller shutters with ventilation slots keep
        ``MotionPosition(0, 0)`` so Home Assistant keeps the Close button enabled
        while the slots remain open on the sill.
        """
        if position is None:
            return None
        if self._slat_tilt:
            return round(position.height * 100) == 0
        return position == MotionPosition(0, 0)

    @property
    def is_closed(self) -> bool | None:
        """Return if the cover is closed (None while that is unknown)."""
        if self._motion.model is not None and not self._advanced:
            return self._motion_is_closed(self._motion.sample(time.monotonic()))
        if self.current_cover_position is not None:
            return self.current_cover_position == 0
        return self._attr_is_closed

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        self._unloading = False
        target_hass = self.hass or self._hass
        if target_hass is not None:
            await bind_cover(target_hass, self)
        self._restored_in_add = False
        await super().async_added_to_hass()
        entry = getattr(self._gateway_handler, "config_entry", None)
        runtime = get_runtime_data(entry) if entry is not None else None
        if runtime is not None:
            runtime.entities.setdefault(PLATFORM, {})[str(self._device_id)] = self
        self._sync_device_configuration_url()
        if not self._has_been_removed and self._advanced and not self._restored_in_add:
            record = await self._async_last_restore_record()
            self._restore_last_run(record)
            self._restore_strategy_state(record)
        if (
            not self._advanced
            and (self._attr_is_opening or self._attr_is_closing)
            and not self._is_tilting
            and self._stop_task is None
        ):
            self._arm_wall_settle(bool(self._attr_is_opening))
        if self._family is not None:
            self._family.membership_changed()
        if (target_hass := (self.hass or self._hass)) is not None and self._min_delta_unsub is None:
            self._min_delta_unsub = async_dispatcher_connect(
                target_hass,
                SIGNAL_COVER_MIN_POSITION_DELTA.format(self._gateway_handler.mac),
                self._handle_min_position_delta_update,
            )

    @callback
    def _handle_min_position_delta_update(self, device_id: str, delta: int) -> None:
        """Apply an updated minimum position step (%) from the companion number entity."""
        if device_id != str(self._device_id):
            return
        clamped = max(MIN_MIN_POSITION_DELTA, min(MAX_MIN_POSITION_DELTA, int(delta)))
        self._min_position_delta = clamped
        if isinstance(self._strategy, NativePositionStrategy):
            self._strategy.min_position_delta = clamped
            self._attr_extra_state_attributes["min_position_delta"] = clamped
            self._publish_state()

    def _restore_tilt_from_state(
        self,
        last_state: Any,
        record: Mapping[str, Any],
        *,
        saved_unavailable: bool,
        missed_travel: int = 0,
    ) -> None:
        """Restore saved slat tilt unless live motion already moved the slats since startup.

        ``missed_travel``: how far, and which way, the startup sweep found a cover with a
        motion model moved. Its height is on another scale than the level (#1178).
        """
        if not (
            self._slat_tilt
            and not self._ran_since_start
            and (self._attr_current_cover_tilt_position is None or self._tilt_assumed_from_end)
        ):
            return
        last_tilt = last_state.attributes.get(
            CoverEntityStateAttribute.CURRENT_TILT_POSITION
        )
        if last_tilt is None and saved_unavailable:
            last_tilt = record.get("tilt")
        if last_tilt is None:
            return
        try:
            restored_tilt = max(0, min(100, int(round(float(last_tilt)))))
        except (ValueError, TypeError, OverflowError):
            return
        restored_level: int | None = None
        compare_level = (
            self._advanced or self._live_position_seen
        ) and not self._follows_motion_model()
        if compare_level:
            raw_level = (
                None
                if saved_unavailable
                else last_state.attributes.get(
                    CoverEntityStateAttribute.CURRENT_POSITION
                )
            )
            if raw_level is None:
                if self._advanced:
                    raw_level = record.get("tilt_level")
                    if raw_level is None:
                        raw_level = record.get("position")
                else:
                    raw_level = record.get("position")
            if raw_level is not None:
                try:
                    restored_level = max(0, min(100, int(round(float(raw_level)))))
                except (ValueError, TypeError, OverflowError):
                    pass
        self._attr_current_cover_tilt_position = restored_tilt
        self._tilt_assumed_from_end = False
        if missed_travel:
            self._turn_slats_for_run(time.monotonic(), None, missed_travel > 0, missed_travel < 0)
        if compare_level and restored_level is not None:
            if self._attr_current_cover_position is None:
                self._restored_tilt_level = restored_level
            elif self._attr_current_cover_position != restored_level:
                # A stopped Dim 10 frame arrived before restore and already shows a
                # different height than before restart: slats moved with the curtain.
                self._turn_slats_for_run(
                    time.monotonic(),
                    None,
                    self._attr_current_cover_position > restored_level,
                    self._attr_current_cover_position < restored_level,
                )

    async def async_restore_last_state(self, last_state: Any) -> None:
        """Restore cover position and closure state."""
        self._restored_in_add = True
        record = await self._async_last_restore_record()
        await self._async_restore_actuator_lock(last_state, record)
        if self._advanced:
            saved_unavailable = last_state.state == STATE_UNAVAILABLE
            self._restore_tilt_from_state(
                last_state, record, saved_unavailable=saved_unavailable
            )
            self._restore_last_run(record)
            self._restore_strategy_state(record)
            return
        # Home Assistant keeps a state's attributes only while the entity is available
        # (Entity.__async_calculate_state), so a state saved while the gateway was
        # unreachable (the 15-minute dump, an entry reload, a stop) is "unavailable"
        # with no position. What the entity knew then is in its own restore record.
        saved_unavailable = last_state.state == STATE_UNAVAILABLE
        moving_on_add = bool(
            self._attr_is_opening
            or self._attr_is_closing
            or self._motion.anchor is not None
        )
        # Set by every real run-completion path (bus stops, write-settled stops,
        # timer settles, and delivered slat pulses) rather than _last_stop_at, which
        # misses write-settled/timer stops and is also set by static *2*0*WHERE##
        # status polls received while idle before restore finishes.
        ran_since_start = self._ran_since_start
        missed_travel = 0
        if (model := self._motion.model) is not None:
            # Only the model state saved with the same motion model gives both the
            # curtain height and the slat phase; anything else is unknown, never
            # open. It stays an estimate (the cover may have moved while Home
            # Assistant was offline) until the next full run re-anchors it.
            if not ran_since_start and self._motion.anchor is None:
                self._motion.configure(model)
                position = await self._async_restored_motion(model)
                # A real run can start or even end while the restore cache is being read. The
                # generation does not tell: a plain poll reply at rest raises it as well.
                if not (
                    self._ran_since_start
                    or self._motion.anchor is not None
                    or self._attr_is_opening
                    or self._attr_is_closing
                    or self._is_tilting
                ):
                    live_level = self._last_dim10_level
                    self._motion.position = position
                    self._last_dim10_level = self._restored_dim10_level(record, position)
                    if live_level is not None:
                        # The startup sweep was faster: compare its level with the saved one.
                        if self._keeps_model_position(live_level, time.monotonic()):
                            self._note_dim10_level(live_level)
                        else:
                            if (saved_level := self._last_dim10_level) is not None:
                                missed_travel = live_level - saved_level
                                if abs(missed_travel) <= DIM10_REST_TOLERANCE:
                                    missed_travel = 0
                            elif position is not None:
                                missed_travel = live_level - round(position.height * 100)
                            self._confirm_dim10_level(live_level)
                        position = self._motion.position
                    self._attr_current_cover_position = self._start_position = (
                        round(position.height * 100) if position is not None else None
                    )
                    self._attr_is_closed = self._motion_is_closed(position)
            # Re-read live flags in case a bus frame arrived during the await above.
            ran_since_start = self._ran_since_start
            moving_on_add = bool(
                self._attr_is_opening
                or self._attr_is_closing
                or self._motion.anchor is not None
            )
        elif self._strategy.assumed_state:
            if not moving_on_add and not ran_since_start:
                if last_state.state == STATE_CLOSED:
                    self._attr_is_closed = True
                elif last_state.state == STATE_OPEN:
                    self._attr_is_closed = False
                elif (
                    saved_unavailable
                    and self.is_closed is None
                    and isinstance(record.get("is_closed"), bool)
                ):
                    self._attr_is_closed = record["is_closed"]
        elif not self._advanced and not ran_since_start:
            if not self._live_position_seen and (not moving_on_add or self._start_position is None):
                restored = False
                last_pos = last_state.attributes.get(
                    CoverEntityStateAttribute.CURRENT_POSITION
                )
                # The record fills what is unknown, never what a run since startup set.
                if last_pos is None and saved_unavailable and self._attr_current_cover_position is None:
                    last_pos = record.get("position")
                if last_pos is not None:
                    try:
                        self._attr_current_cover_position = max(0, min(100, int(round(float(last_pos)))))
                        self._start_position = self._attr_current_cover_position
                        self._attr_is_closed = False if moving_on_add else (self._attr_current_cover_position == 0)
                        restored = True
                    except (ValueError, TypeError, OverflowError):
                        restored = False
                if not restored:
                    was_closed: bool | None = None
                    if last_state.state == STATE_CLOSED:
                        was_closed = True
                    elif last_state.state == STATE_OPEN:
                        was_closed = False
                    elif (
                        saved_unavailable
                        and self.is_closed is None
                        and isinstance(record.get("is_closed"), bool)
                    ):
                        was_closed = record["is_closed"]
                    if was_closed is True:
                        self._attr_current_cover_position = 0
                        self._start_position = 0
                        self._attr_is_closed = False if moving_on_add else True
                    elif was_closed is False and not moving_on_add:
                        # "open" says nothing about the height: open, position unknown
                        # until an end stop (review of #795). "closed" is a height.
                        self._attr_current_cover_position = None
                        self._start_position = None
                        self._attr_is_closed = False
                if moving_on_add:
                    self._run_start_position = self._start_position

        self._restore_tilt_from_state(
            last_state, record, saved_unavailable=saved_unavailable, missed_travel=missed_travel
        )
        if (
            not self._advanced
            and not ran_since_start
            and not moving_on_add
            and self.actuator_locked is not True
        ):
            if last_state.state in (STATE_OPENING, STATE_CLOSING):
                self._arm_relay_hold(time.monotonic(), opening=last_state.state == STATE_OPENING)
            elif "relay_hold_until" in record:
                raw_hold_until = record.get("relay_hold_until")
                if (
                    isinstance(raw_hold_until, str)
                    and (hold_dt := dt_util.parse_datetime(raw_hold_until)) is not None
                ):
                    remaining = (hold_dt - dt_util.utcnow()).total_seconds()
                    if remaining > 0.0:
                        max_hold = max(
                            M0_RELAY_HOLD_WINDOW,
                            self._travel_for(True) + END_SETTLE_MARGIN,
                            self._travel_for(False) + END_SETTLE_MARGIN,
                        )
                        deadline = time.monotonic() + min(remaining, max_hold)
                        if self._relay_hold_until is None or deadline > self._relay_hold_until:
                            self._relay_hold_until = deadline
                            raw_hold_dir = record.get("relay_hold_direction")
                            if raw_hold_dir in ("open", "close"):
                                self._relay_hold_opening = raw_hold_dir == "open"
            else:
                raw_ts = last_state.attributes.get("motion_started_at")
                raw_dir: Any = None
                if not raw_ts:
                    raw_ts = last_state.attributes.get("last_run_ended_at")
                    raw_dir = last_state.attributes.get("last_run_direction")
                if not raw_ts and saved_unavailable:
                    raw_ts = record.get("motion_started_at")
                    if raw_ts:
                        raw_dir = record.get("motion_direction")
                    elif isinstance(last_run := record.get("last_run"), Mapping):
                        raw_ts = last_run.get("ended_at")
                        raw_dir = last_run.get("direction")
                if isinstance(raw_ts, str) and (parsed_dt := dt_util.parse_datetime(raw_ts)) is not None:
                    age = (dt_util.utcnow() - parsed_dt).total_seconds()
                    if 0.0 <= age < M0_RELAY_HOLD_WINDOW:
                        deadline = time.monotonic() + (M0_RELAY_HOLD_WINDOW - age)
                        if self._relay_hold_until is None or deadline > self._relay_hold_until:
                            self._relay_hold_until = deadline
                            if raw_dir in ("open", "close"):
                                self._relay_hold_opening = raw_dir == "open"
        self._restore_last_run(record)
        self._restore_strategy_state(record)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """What a restart must not lose: the strategy's model state and the entity's own.

        The position, the slat angle and the closed state are also state attributes,
        but Home Assistant drops those from a state written while the entity is
        unavailable; the last measured run is never read back from them. This record
        is stored whatever the availability. ``None`` while there is nothing to keep.
        """
        data: dict[str, Any] = {}
        state = self._strategy.export_state()
        if state is not None:
            data["strategy"] = self._strategy.name
            data["state"] = state
        if not self._advanced:
            # An advanced cover reads its position from the actuator after a restart.
            # While moving without a position (a run from unknown, or a simple cover),
            # is_closed is transiently False and must not be stored as "open".
            if (position := self.current_cover_position) is not None:
                data["position"] = position
                data["is_closed"] = position == 0
            elif not (self.is_opening or self.is_closing) and (is_closed := self.is_closed) is not None:
                data["is_closed"] = is_closed
            if self._motion_started_at:
                data["motion_started_at"] = self._motion_started_at
                if self.is_opening or self.is_closing:
                    data["motion_direction"] = "open" if self.is_opening else "close"
            hold_remaining = (
                self._relay_hold_until - time.monotonic()
                if self._relay_hold_until is not None
                else 0.0
            )
            if hold_remaining > 0.0:
                hold_until = dt_util.utcnow() + timedelta(seconds=hold_remaining)
                data["relay_hold_until"] = hold_until.isoformat(timespec="milliseconds")
                if self._relay_hold_opening is not None:
                    data["relay_hold_direction"] = "open" if self._relay_hold_opening else "close"
            elif self._relay_hold_cleared and (self._last_run or self._motion_started_at):
                data["relay_hold_until"] = None
        if self._slat_tilt and (tilt := self.current_cover_tilt_position) is not None:
            # WHO=2 Dimension 10 reports curtain height only, never slat angle; persist
            # slat tilt for both timed and advanced (Dim 10) Venetian blinds.
            data["tilt"] = tilt
            if self._advanced:
                level = (
                    self.current_cover_position
                    if self.current_cover_position is not None
                    else self._restored_tilt_level
                )
                if level is not None:
                    data["tilt_level"] = level
        motion_position, model = self._motion.position, self._motion.model
        if (model is not None and motion_position is not None and self._motion.anchor is None
                and not self._attr_is_opening and not self._attr_is_closing):
            data["motion"] = {"height": motion_position.height, "slats": motion_position.slats, "model": _motion_fingerprint(model)}
            if self._last_dim10_level is not None:
                data["last_dim10_level"] = self._last_dim10_level
        if self._last_run:
            data["last_run"] = dict(self._last_run)
        if self._actuator_locked is not None and self.scope is None:
            data["actuator_locked"] = self._actuator_locked
        return RestoredExtraData(data) if data else None

    async def _async_restored_motion(self, model: CoverMotionModel) -> MotionPosition | None:
        """The saved model position, only if it was estimated with the active motion model."""
        try:
            extra = await self.async_get_last_extra_data()
        except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):  # not registered with the restore cache
            return None
        motion = extra.as_dict().get("motion") if extra is not None else None
        if not isinstance(motion, dict) or motion.get("model") != _motion_fingerprint(model):
            return None
        try:
            return MotionPosition(motion["height"], motion["slats"])
        except (KeyError, ValueError):
            return None

    @staticmethod
    def _restored_dim10_level(
        record: Mapping[str, Any], position: MotionPosition | None
    ) -> int | None:
        """The actuator level saved with a restored model position.

        A record without one (before v2.1.2) tells it at an end, where both scales agree.
        """
        if position is None:
            return None
        level = record.get("last_dim10_level")
        if type(level) is int and 0 <= level <= 100:
            return level
        if position in (MotionPosition(0, 0), MotionPosition(1, 1)):
            return round(position.height * 100)
        return None

    async def _async_last_restore_record(self) -> dict[str, Any]:
        """The record ``extra_restore_state_data`` stored before the restart (empty if none)."""
        try:
            extra = await self.async_get_last_extra_data()
        except Exception:  # pylint: disable=broad-except  # not registered with the restore cache
            return {}
        return extra.as_dict() if extra is not None else {}

    def _restore_last_run(self, record: Mapping[str, Any]) -> None:
        """Show the last measured run again (``last_run_*`` attributes) after a restart."""
        last_run = record.get("last_run")
        if not isinstance(last_run, Mapping) or self._last_run:
            return
        restored = {key: last_run.get(key) for key in ("seconds", "direction", "ended_at")}
        if not any(value is not None for value in restored.values()):
            return
        self._last_run = restored
        self._refresh_travel_attributes()

    def _restore_strategy_state(self, record: Mapping[str, Any]) -> None:
        """Hand the strategy the state it exported before the restart (same strategy only)."""
        if record.get("strategy") == self._strategy.name and isinstance(record.get("state"), dict):
            self._strategy.restore_state(record["state"])

    async def async_will_remove_from_hass(self) -> None:
        """Run when entity will be removed from hass."""
        self._clear_protection()
        self._unloading = True
        self._run_generation += 1  # a run in flight must not act on a removed entity
        self._cancel_echo_stop_timer()
        self._cancel_unconfirmed_move_timer()
        self._clear_stop_pair()
        self._cancel_manual_timing_failsafe()
        self._manual_timing_owner = None
        hub = getattr(self, "calibration_hub", None)
        if hub is not None:
            hub.end_manual_timing(self)
        self._settles_on_timer = True
        self._stop_live_refresh()
        self._cancel_stop_task()
        self._cancel_tilt_followup(invalidate=True)
        self._pending_stop_context = None
        if self._protective_stop_tasks:
            for task in self._protective_stop_tasks:
                task.cancel()
            await asyncio.gather(*self._protective_stop_tasks, return_exceptions=True)
        if self._calibration:
            self._calibration.close("cover_unavailable")

        if self._min_delta_unsub is not None:
            self._min_delta_unsub()
            self._min_delta_unsub = None
        entry = getattr(self._gateway_handler, "config_entry", None)
        runtime = get_runtime_data(entry) if entry is not None else None
        if runtime is not None:
            cover_entities = runtime.entities.get(PLATFORM)
            if isinstance(cover_entities, dict) and cover_entities.get(str(self._device_id)) is self:
                cover_entities.pop(str(self._device_id), None)
        await super().async_will_remove_from_hass()

    async def async_removed_from_registry(self) -> None:
        """Drop device fault issues and persisted per-cover options on deletion."""
        await super().async_removed_from_registry()
        entry = getattr(self._gateway_handler, "config_entry", None)
        hass = self.hass or self._hass
        if (
            entry is None
            or not isinstance(getattr(entry, "entry_id", None), str)
            or hass is None
            or not hasattr(hass, "config_entries")
        ):
            return
        key = str(self._device_id)
        runtime = get_runtime_data(entry)
        if runtime is not None:
            cover_entities = runtime.entities.get(PLATFORM)
            if isinstance(cover_entities, dict) and cover_entities.get(key) is self:
                cover_entities.pop(key, None)
        cleanup_removed_cover_state(hass, entry, key)
        prune_companions_for_removed_entity(self)


    # ── Calibration ──────────────────────────────────────────────────────

    def _interrupt_calibration(self, reason: str) -> None:
        if self._calibrating and not self._calibration_interrupted:
            self._calibration_interrupted = reason
            self._settles_on_timer = True
            self._position_drift_bound = None
            self._motor_started.set()
            self._stopped_event.set()

    def _fire_calibration_event(self, phase: str, **data) -> None:  # type: ignore
        extra = dict(data)
        run_direction = extra.pop("direction", None)
        _record_calibration_frame(
            self._gateway_handler,
            direction="event",
            raw=f"phase:{phase}",
            phase=phase,
            entity_id=self.entity_id,
            where=self._full_where,
            movement_direction=run_direction,
            **extra,
        )
        bus = getattr(getattr(self, "hass", None), "bus", None)
        if bus is None:
            return
        payload = {"entity_id": self.entity_id, "where": self._full_where, "name": self._display_name, "phase": phase, **data}
        try:
            bus.async_fire(EVENT_COVER_CALIBRATION, payload)
        except Exception as err:  # pragma: no cover - defensive
            LOGGER.debug("Could not fire calibration event: %s", err)

    async def _calibration_run(self, direction: str) -> float:
        """Drive one full run and return its measured duration (motor start -> actuator stop)."""
        if self._calibration_interrupted:
            raise CalibrationInterrupted(self._display_name, self._calibration_interrupted)
        self._settles_on_timer = False
        try:
            self._stopped_event = asyncio.Event()
            self._fire_calibration_event("run", direction=direction)
            written = await self._async_move(direction)
            try:
                anchor = await self._await_motion_anchor(written)
            except _MoveSuperseded as err:
                raise HomeAssistantError(
                    f"{self._display_name}: actuator did not start moving (possibly locked via WHO=14)",
                    translation_domain=DOMAIN,
                    translation_key="calibration_actuator_not_moving",
                    translation_placeholders={"name": self._display_name},
                ) from err
            except HomeAssistantError:
                if self._calibration_interrupted:
                    raise CalibrationInterrupted(self._display_name, self._calibration_interrupted) from None
                raise
            if self._calibration_interrupted:
                raise CalibrationInterrupted(self._display_name, self._calibration_interrupted)
            deadline = time.monotonic() + CALIBRATION_RUN_TIMEOUT
            while True:
                remaining = max(0.01, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(self._stopped_event.wait(), remaining)
                except TimeoutError as err:
                    # Restore timer settling and send STOP so the physical actuator
                    # relay is de-energized and the entity does not remain permanently
                    # stuck in opening/closing after calibration times out.
                    self._settles_on_timer = True
                    prev_gen = self._run_generation
                    try:
                        written_stop = await self._async_stop()
                    except Exception as stop_err:
                        LOGGER.warning(
                            "%s Could not send stop after calibration timeout for %s: %s",
                            self._gateway_handler.log_id,
                            self._full_where,
                            stop_err,
                        )
                        if (
                            self._run_generation in (prev_gen, self._last_stop_generation)
                            and (self._attr_is_opening or self._attr_is_closing)
                        ):
                            self._abort_motion()
                    else:
                        if isinstance(written_stop, asyncio.Future):
                            stop_gen = self._last_stop_generation

                            @callback
                            def _clear_on_failed_stop(fut: asyncio.Future[Any]) -> None:
                                failed = fut.cancelled() or fut.exception() is not None
                                if (
                                    stop_gen == self._run_generation
                                    and failed
                                    and (self._attr_is_opening or self._attr_is_closing)
                                ):
                                    self._abort_motion()

                            if written_stop.done():
                                _clear_on_failed_stop(written_stop)
                            else:
                                written_stop.add_done_callback(_clear_on_failed_stop)
                    raise HomeAssistantError(
                        f"{self._display_name}: no stop status from the actuator within {CALIBRATION_RUN_TIMEOUT:.0f} s "
                        "- it may not report status; set travel_time manually",
                        translation_domain=DOMAIN,
                        translation_key="calibration_no_stop_status",
                        translation_placeholders={"name": self._display_name, "timeout": f"{CALIBRATION_RUN_TIMEOUT:.0f}"},
                    ) from err
                if self._calibration_interrupted:
                    raise CalibrationInterrupted(self._display_name, self._calibration_interrupted)
                stop_at = self._last_stop_at if self._last_stop_at is not None else time.monotonic()
                elapsed = max(0.0, stop_at - anchor)
                # If a stop frame arrives less than 0.15s after anchor (e.g. trailing relay echo on MH200),
                # ignore it and keep waiting for the real actuator limit stop.
                if elapsed < 0.15:
                    LOGGER.debug(
                        "%s Ignoring premature stop echo for %s during calibration (%.2f s < 0.15 s); continuing run.",
                        self._gateway_handler.log_id, self._full_where, elapsed,
                    )
                    self._stopped_event.clear()
                    continue
                if (limit := _actuator_cutoff(elapsed)) is not None:
                    # The actuator stopped itself at its run-time limit, not at the end
                    # stop: storing this would make a 14 s shutter a 61 s one (#319), or
                    # an 86 s shutter on an F411 at M=1 a 121 s one (#837).
                    # Fail now rather than after three such runs.
                    raise CalibrationCutoff(self._display_name, direction, elapsed, limit)
                return elapsed
        finally:
            self._settles_on_timer = True

    def _is_promoted_native(self) -> bool:
        """Return True when this cover uses native Dimension 10/11 positioning."""
        return self._advanced

    def _cover_not_calibratable_error(self) -> HomeAssistantError:
        """Build the error raised when calibration is called on a scope or explicit simple cover."""
        return HomeAssistantError(
            f"{self._display_name}: travel-time calibration does not apply to group, area, general, or explicit simple covers.",
            translation_domain=DOMAIN,
            translation_key="cover_not_calibratable",
            translation_placeholders={"name": self._display_name},
        )

    def _cover_reports_position_error(self) -> HomeAssistantError:
        """Build the error raised when travel-time calibration is called on a native cover."""
        return HomeAssistantError(
            f"{self._display_name} reports its position (Dimension 10 / advanced: true); travel-time calibration does not apply to it — if this is a standard timed actuator (e.g. F411) that does not support Dimension 10, set advanced: false or remove advanced: true in myhome.yaml",
            translation_domain=DOMAIN,
            translation_key="cover_reports_position",
            translation_placeholders={"name": self._display_name},
        )

    async def async_calibrate(self) -> dict:  # type: ignore
        """Measure this cover's travel times on the bus and store them.

        Sequence: open to the end stop (position becomes known), close and time
        the run, open and time the run. Serialized per gateway. The measured
        values are the actuator's run times, which equal the physical travel
        when the installer calibrated the actuator (the usual case).
        """
        self._check_panel_timing_owner()
        if self._advanced:
            raise self._cover_reports_position_error()
        if self.scope is not None or self._strategy_name == "simple":
            raise self._cover_not_calibratable_error()
        if self.actuator_locked is True:
            raise HomeAssistantError(
                f"{self._display_name}: cannot calibrate while actuator is locked (WHO=14)",
                translation_domain=DOMAIN,
                translation_key="calibration_actuator_locked",
                translation_placeholders={"name": self._display_name},
            )
        hub = self.calibration_hub
        if self.is_calibrating or hub.has_manual_timing():
            raise HomeAssistantError(
                f"{self._display_name} is already being calibrated",
                translation_domain=DOMAIN,
                translation_key="calibration_in_progress",
                translation_placeholders={"name": self._display_name},
            )

        lock = hub.lock
        self._calibration_interrupted = None

        if lock.locked():
            # Another cover of this gateway is running: tell the UI we are waiting, not moving.
            hub.queued_covers.add(self)
            self._fire_calibration_event("queued")

        try:
            async with lock:
                self._check_panel_timing_owner()
                hub.queued_covers.discard(self)
                if self._is_promoted_native():
                    self._calibration_interrupted = None
                    err = self._cover_reports_position_error()
                    self._fire_calibration_event("failed", error=str(err))
                    raise err
                if self._calibration_interrupted:
                    self._fire_calibration_event("failed", error=self._calibration_interrupted)  # type: ignore
                    raise CalibrationInterrupted(self._display_name, self._calibration_interrupted)
                if bool(getattr(self, "is_calibrating", False)) or hub.has_manual_timing():
                    err = HomeAssistantError(
                        f"{self._display_name} is already being calibrated",
                        translation_domain=DOMAIN,
                        translation_key="calibration_in_progress",
                        translation_placeholders={"name": self._display_name},
                    )
                    self._fire_calibration_event("failed", error=str(err))
                    raise err
                self.release_interrupted_panel_session()
                hub.active_cover = self
                self._calibrating = True
                self._position_drift_bound = None
                self._stop_live_refresh()
                self._cancel_stop_task()
                self._cancel_tilt_followup(invalidate=True)
                self._fire_calibration_event("start")
                try:
                    await self._calibration_run("open")          # reach the top: known position
                    await asyncio.sleep(CALIBRATION_SETTLE)
                    down = await self._calibration_run("close")
                    await asyncio.sleep(CALIBRATION_SETTLE)
                    up = await self._calibration_run("open")
                except HomeAssistantError as err:
                    extra = {"actuator_limit": err.limit} if isinstance(err, CalibrationCutoff) else {}
                    if isinstance(err, CalibrationCutoff):
                        entry = getattr(self._gateway_handler, "config_entry", None)
                        entry_id = getattr(entry, "entry_id", None)
                        target_hass = self.hass or self._hass
                        if isinstance(entry_id, str) and entry_id and target_hass is not None:
                            cover_name = resolve_cover_label(
                                target_hass, self.entity_id, self._display_name, cover=self
                            )
                            async_create_cover_cutoff_issue(
                                target_hass,
                                entry_id,
                                str(self._device_id),
                                self.entity_id,
                                cover_name,
                                err.limit,
                                err.seconds,
                            )
                    self._fire_calibration_event("failed", error=str(err), **extra)
                    raise
                finally:
                    self._calibrating = False
                    self._settles_on_timer = True
                    hub.active_cover = None
        finally:
            hub.queued_covers.discard(self)

        for label, value in (("down", down), ("up", up)):
            if not CALIBRATION_MIN_RUN <= value <= CALIBRATION_MAX_RUN:
                msg = f"{self._display_name}: implausible {label} run of {value:.1f} s; not stored"
                self._fire_calibration_event("failed", error=msg)
                placeholders = {"name": self._display_name, "seconds": f"{value:.1f}"}
                if label == "down":
                    raise HomeAssistantError(
                        msg,
                        translation_domain=DOMAIN,
                        translation_key="calibration_implausible_run_down",
                        translation_placeholders=placeholders,
                    )
                raise HomeAssistantError(
                    msg,
                    translation_domain=DOMAIN,
                    translation_key="calibration_implausible_run_up",
                    translation_placeholders=placeholders,
                )

        result: dict[str, Any] = {
            "down": round(down, 2),
            "up": round(up, 2),
            "source": "measured",
            "min_motor_pulse": self._min_motor_pulse,
            "measured_at": dt_util.utcnow().isoformat(timespec="seconds"),
        }
        if (stored := self._stored_record()) and stored.get(CONF_SLAT_TIME) is not None:
            result[CONF_SLAT_TIME] = stored[CONF_SLAT_TIME]
        await self._persist_calibration(result)
        self._apply_native_travel_times(result)
        # The sequence ends with the cover fully open.
        self._attr_current_cover_position = 100
        self._start_position = 100
        self._strategy.on_position_confirmed(self, 100, "calibration")
        self._position_drift_bound = 0.0
        if self._slat_tilt:
            self._attr_current_cover_tilt_position = 100
        self._attr_is_closed = False
        self._refresh_travel_attributes()
        if self.hass is not None:
            self.async_write_ha_state()
        self._fire_calibration_event("done", **result)
        LOGGER.info(
            "%s Cover %s calibrated: down %.1f s, up %.1f s.",
            self._gateway_handler.log_id, self._full_where, down, up,
        )
        return result

    @callback
    def confirm_open_end_stop(self) -> None:
        """Confirm the cover reached its 100% open end stop after guided calibration."""
        if self._strategy.assumed_state:
            return
        self._attr_is_closed = False
        self._attr_current_cover_position = 100
        self._start_position = 100
        self._strategy.on_position_confirmed(self, 100, "calibration")
        self._position_drift_bound = 0.0
        if self._slat_tilt:
            self._attr_current_cover_tilt_position = 100
        self._refresh_travel_attributes()
        if self.hass is not None:
            self.async_write_ha_state()

    def _promote_to_timed_strategy(self) -> None:
        """Let the strategy pick its successor once travel times are calibrated.

        The built-in simple strategy becomes timed (or Venetian); any other
        strategy, a custom one included, keeps itself and its parameters. An
        explicit ``strategy: simple`` stays simple, as it does after a restart.
        """
        if self._strategy_name == "simple":
            return
        promoted = self._strategy.promoted(slat_tilt=self._slat_tilt)
        if promoted is self._strategy:
            return
        self._strategy = promoted
        self._attr_assumed_state = False
        self._attr_supported_features = (
            (self._attr_supported_features or CoverEntityFeature(0))
            | CoverEntityFeature.SET_POSITION
        )
        if self._attr_current_cover_position is None:
            self._attr_current_cover_position = self._start_position
            if self._attr_current_cover_position is None:
                # The simple strategy's open / closed was optimistic (the last
                # direction); a timed cover without a position is unknown.
                self._attr_is_closed = None

    def _promote_to_native_strategy(self, reported_position: int | None = None) -> None:
        """Promote a discovered timed cover in-place to NativePositionStrategy on calibrated Dimension 10."""
        self._stop_live_refresh()
        self._cancel_wall_settle()
        timed_target: int | None = None
        if not self._is_tilting:
            timed_target = (
                self._timed_target_position
                if self._timed_target_position is not None
                else self._pending_timed_target
            )
            self._pending_timed_target = None
            self._cancel_stop_task()
            self._run_generation += 1
            self._end_echo_window()
            self._run_start_position = None
            self._run_start_tilt = None
            self._run_lead = self._move_lead = 0.0
        self._clear_relay_hold()
        self._auto_stop_duration = None
        self._full_run_to_end = False
        self._end_run_from_unknown = False
        self._move_start_time = None
        self._start_position = None
        self._position_drift_bound = None
        self._motion_started_at = None
        native = NativePositionStrategy(
            min_position_delta=self._min_position_delta,
            travel_time=self._travel_time,
            travel_time_up=self._travel_time_up,
            travel_time_down=self._travel_time_down,
            min_motor_pulse=self._min_motor_pulse,
            slat_time=self._slat_time,
        )
        self._strategy = native
        self._advanced = True
        self._allow_auto_advanced = False
        self._attr_assumed_state = False
        self._attr_supported_features = (
            (self._attr_supported_features or CoverEntityFeature(0))
            | CoverEntityFeature.SET_POSITION
        )
        for attr_key in _TIMED_TRAVEL_ATTR_KEYS:
            self._attr_extra_state_attributes.pop(attr_key, None)
        self._attr_extra_state_attributes["min_position_delta"] = native.min_position_delta
        self._persist_advanced_cover()
        if timed_target is not None and (target_hass := (self.hass or self._hass)) is not None:
            hand_off_gen = self._run_generation
            quantized = native.quantize_target(reported_position, timed_target)

            async def _handoff_timed_target() -> None:
                # Yield once so hass.async_create_task()'s eager_start=True does not
                # run this before handle_event() finishes (where a stationary Dim 10
                # frame calls _end_echo_window()) or before a synchronous user
                # takeover bumps _run_generation.
                await asyncio.sleep(0)
                if hand_off_gen != self._run_generation:
                    return
                arm_echo = False
                if reported_position is not None and quantized == reported_position:
                    command = OWNAutomationCommand.stop_shutter(self._full_where)
                elif quantized <= 0:
                    command = OWNAutomationCommand.lower_shutter(self._full_where)
                elif quantized >= 100:
                    command = OWNAutomationCommand.raise_shutter(self._full_where)
                else:
                    arm_echo = True
                    command = OWNAutomationCommand.set_shutter_level(
                        self._full_where,
                        quantized,
                        zigbee=self._is_zigbee,
                        gateway=getattr(
                            self._gateway_handler,
                            "profile",
                            getattr(self._gateway_handler, "gateway_profile", None),
                        ),
                    )
                    self._echo_until = time.monotonic() + self._echo_window

                def _is_send_buffer_shutdown() -> bool:
                    send_buffer = self._gateway_handler.send_buffer
                    return (
                        isinstance(send_buffer, FrameScheduler)
                        and send_buffer.is_shutdown
                    )

                try:
                    written = await self._gateway_handler.send(command, is_cancel=True)
                except Exception as err:
                    if arm_echo and hand_off_gen == self._run_generation:
                        self._end_echo_window()
                    if not _is_send_buffer_shutdown():
                        LOGGER.warning(
                            "%s Mid-move Dimension 10 promotion hand-off `%s` failed for cover %s: %s",
                            self._gateway_handler.log_id,
                            command,
                            self._full_where,
                            err,
                        )
                    return
                if isinstance(written, asyncio.Future):

                    @callback
                    def _on_handoff_written(fut: asyncio.Future[float]) -> None:
                        if hand_off_gen != self._run_generation:
                            return
                        if fut.cancelled() or fut.exception() is not None:
                            if arm_echo:
                                self._end_echo_window()
                            if not _is_send_buffer_shutdown():
                                LOGGER.warning(
                                    "%s Mid-move Dimension 10 promotion hand-off `%s` did not reach the bus for cover %s.",
                                    self._gateway_handler.log_id,
                                    command,
                                    self._full_where,
                                )

                    written.add_done_callback(_on_handoff_written)

            target_hass.async_create_task(_handoff_timed_target())
        LOGGER.debug(
            "%s Auto-promoted cover %s to native Dimension 10 positioning.",
            self._gateway_handler.log_id,
            self._full_where,
        )

    def _demote_to_simple_strategy(self) -> None:
        """Let the strategy pick its successor when the calibration is reset to no travel time.

        The built-in timed strategy becomes simple again; any other strategy keeps itself.
        """
        self._stop_live_refresh()
        self._cancel_wall_settle()
        if not self._is_tilting:
            self._cancel_stop_task()
        demoted = self._strategy.demoted()
        if demoted is self._strategy:
            return
        self._auto_stop_duration = None
        self._strategy = demoted
        self._attr_assumed_state = True
        self._attr_supported_features = (
            self._attr_supported_features or CoverEntityFeature(0)
        ) & ~CoverEntityFeature.SET_POSITION
        self._attr_current_cover_position = None
        self._start_position = None
        self._position_drift_bound = None

    def _end_run_on_reversal(self, now: float) -> None:
        """Tell the strategy the opposite direction on the bus ended the running run."""
        if self._run_started_at is not None:
            self._ran_since_start = True
        if not self._advanced and self._run_started_at is not None:
            self._accumulate_position_drift(
                max(0.0, now - self._run_started_at),
                bool(self._attr_is_opening),
            )
            self._strategy.on_run_ended(self, "reversal", self._start_position, now)

    async def async_stop_calibration(self) -> None:
        """Stop calibration on this cover's gateway."""
        gw_mac = getattr(self._gateway_handler, "mac", None)
        await async_stop_cover_calibration(self.hass or self._hass, gateway_mac=gw_mac)

    async def async_set_travel_time(
        self,
        travel_time: float | None = None,
        travel_time_down: float | None = None,
        travel_time_up: float | None = None,
        min_motor_pulse: float | None = None,
        slat_time: float | None = None,
        copied_from: str | None = None,
    ) -> dict:  # type: ignore
        """Set the physical travel times by hand, or copy them from another cover.

        ``copied_from`` records the entity the times were taken from; the source
        is then reported as ``copied`` instead of ``manual``.
        """
        self._check_panel_timing_owner()
        has_travel = travel_time is not None or travel_time_down is not None or travel_time_up is not None
        if slat_time is not None and not self._slat_tilt:
            raise ServiceValidationError(
                f"{self._display_name} does not have slat_tilt enabled; slat_time cannot be set",
                translation_domain=DOMAIN,
                translation_key="slat_tilt_not_enabled",
                translation_placeholders={"name": self._display_name},
            )
        has_slat_params = slat_time is not None or min_motor_pulse is not None
        # Advanced (Dimension 10) covers with slat_tilt still time slat pulses in HA,
        # so slat_time and/or min_motor_pulse may be adjusted; curtain travel_time* is
        # always rejected, as are all parameters on non-slat_tilt advanced covers.
        if self._advanced and (has_travel or not self._slat_tilt or not has_slat_params):
            raise ServiceValidationError(
                f"{self._display_name} reports its position (Dimension 10 / advanced: true); travel time cannot be set — if this is a standard timed actuator (e.g. F411) that does not support Dimension 10, set advanced: false or remove advanced: true in myhome.yaml",
                translation_domain=DOMAIN,
                translation_key="cover_reports_position",
                translation_placeholders={"name": self._display_name},
            )

        if not has_travel and min_motor_pulse is None and slat_time is None:
            raise ServiceValidationError(
                "At least travel_time, travel_time_down/up, min_motor_pulse, or slat_time must be specified",
                translation_domain=DOMAIN,
                translation_key="travel_time_missing",
            )

        pulse = self._min_motor_pulse
        slats = self._slat_time
        down: float | None = self._travel_time_down
        up: float | None = self._travel_time_up
        source, measured_at, copied = self._calibration_source, self._calibrated_at, self._copied_from
        if min_motor_pulse is not None:
            if not CALIBRATION_MIN_MOTOR_PULSE <= min_motor_pulse <= CALIBRATION_MAX_MOTOR_PULSE:
                raise ServiceValidationError(
                    f"min_motor_pulse must be between {CALIBRATION_MIN_MOTOR_PULSE:.1f}s and {CALIBRATION_MAX_MOTOR_PULSE:.1f}s",
                    translation_domain=DOMAIN,
                    translation_key="travel_time_out_of_range",
                    translation_placeholders={
                        "field": "min_motor_pulse",
                        "min": f"{CALIBRATION_MIN_MOTOR_PULSE:.1f}",
                        "max": f"{CALIBRATION_MAX_MOTOR_PULSE:.1f}",
                    },
                )
            pulse = round(float(min_motor_pulse), 2)

        if has_travel:
            down = travel_time_down if travel_time_down is not None else travel_time
            up = travel_time_up if travel_time_up is not None else (travel_time if travel_time is not None else down)

            if down is None:
                down = self._travel_time_down
            assert down is not None and up is not None

            for field, value in (("travel_time_down", down), ("travel_time_up", up)):
                if not CALIBRATION_MIN_RUN <= value <= CALIBRATION_MAX_RUN:
                    raise ServiceValidationError(
                        f"{field} must be between {CALIBRATION_MIN_RUN:.0f}s and {CALIBRATION_MAX_RUN:.0f}s",
                        translation_domain=DOMAIN,
                        translation_key="travel_time_out_of_range",
                        translation_placeholders={
                            "field": field, "min": f"{CALIBRATION_MIN_RUN:.0f}", "max": f"{CALIBRATION_MAX_RUN:.0f}",
                        },
                    )

            down, up = round(float(down), 2), round(float(up), 2)

        if slat_time is not None:
            if not MIN_SLAT_TIME <= slat_time <= MAX_SLAT_TIME:
                raise ServiceValidationError(
                    f"slat_time must be between {MIN_SLAT_TIME:.1f}s and {MAX_SLAT_TIME:.1f}s",
                    translation_domain=DOMAIN,
                    translation_key="travel_time_out_of_range",
                    translation_placeholders={
                        "field": "slat_time", "min": f"{MIN_SLAT_TIME:.1f}", "max": f"{MAX_SLAT_TIME:.1f}",
                    },
                )
            slats = round(float(slat_time), 2)

        if self._slat_tilt and (min_motor_pulse is not None or slat_time is not None):
            eff_slat_time = slats
            eff_min_pulse = pulse
            geom = self._resolved_tilt_geometry()
            min_span, step_pulse = slat_min_step_pulse(eff_slat_time, geom)
            if pulse_below_minimum(step_pulse, eff_min_pulse):
                raise ServiceValidationError(
                    f"{self._display_name}: slat_time ({eff_slat_time:.2f} s) over the smallest "
                    f"open/close tilt span ({min_span}%) gives a {step_pulse:.2f} s pulse, "
                    f"which is shorter than min_motor_pulse ({eff_min_pulse:.2f} s)",
                    translation_domain=DOMAIN,
                    translation_key="slat_time_below_min_motor_pulse",
                    translation_placeholders={
                        "name": self._display_name,
                        "pulse": f"{step_pulse:.2f}",
                        "span": str(min_span),
                        "slat_time": f"{eff_slat_time:.2f}",
                        "min_pulse": f"{eff_min_pulse:.2f}",
                    },
                )

        if has_travel:
            copied = str(copied_from) if copied_from else None
            source = "copied" if copied else "manual"
            measured_at = dt_util.utcnow().isoformat(timespec="seconds")

        result = {
            "down": down,
            "up": up,
            "min_motor_pulse": pulse,
            "measured_at": measured_at,
            "source": source,
        }
        if self._slat_tilt:
            result["slat_time"] = slats
        if copied:
            result["copied_from"] = copied
        if has_travel:
            await self._persist_calibration(result)
        else:
            # Slat time and/or min_motor_pulse only: keep the stored record's travel
            # times untouched (and do not turn the current defaults into a stored calibration).
            partial = dict(self._stored_record() or {})
            if min_motor_pulse is not None:
                partial["min_motor_pulse"] = pulse
            if slat_time is not None:
                partial["slat_time"] = slats
            await self._persist_calibration(partial)
        if has_travel:
            self._apply_native_travel_times(result)
        else:
            self._min_motor_pulse, self._slat_time = pulse, slats
            if min_motor_pulse is not None:
                self._allow_auto_advanced = False
            if self._slat_tilt:
                self._attr_extra_state_attributes["slat_time"] = slats
            self._refresh_travel_attributes()
        if not has_travel and not self._advanced and slat_time is not None:
            self._position_drift_bound = None
            self._recompute_active_settle()
        if self.hass is not None:
            self.async_write_ha_state()

        self._fire_calibration_event("done", **result)
        if not has_travel:
            LOGGER.info(
                "%s Cover %s motor start-up floor set: %.2f s (travel times untouched: down %.1f s, up %.1f s, source: %s).",
                self._gateway_handler.log_id, self._full_where, self._min_motor_pulse,
                self._travel_time_down, self._travel_time_up, self._calibration_source,
            )
        else:
            LOGGER.info(
                "%s Cover %s %s travel time set: down %.1f s, up %.1f s, min_pulse %.2f s.",
                self._gateway_handler.log_id, self._full_where, self._calibration_source,
                self._travel_time_down, self._travel_time_up, self._min_motor_pulse,
            )
        return result

    def _apply_native_travel_times(self, result: dict[str, Any]) -> None:
        """Apply a durable native timing edit and recompute a run already in progress.

        Native services deliberately edit the active travel timer. Profile
        assignments and geometry edits retain their deferred-until-stopped path.
        """
        self._promote_to_timed_strategy()
        self._allow_auto_advanced = False
        self._apply_native_motor_settings(result)
        self._effective_cover_settings = resolve(
            profile=None, native=self.native_cover_fallback() or result, overrides={}, default=self._default_travel_time,
            default_source=self._default_travel_source,
        )
        self._travel_time_down = float(result["down"])
        self._travel_time_up = float(result["up"])
        self._travel_time = int(round(self._travel_time_down))
        self._calibration_source = result["source"]
        self._calibrated_at = result.get("measured_at")
        self._copied_from = result.get("copied_from")
        self._position_drift_bound = None
        self._recompute_active_settle()
        self._refresh_travel_attributes()

    def _recompute_active_settle(self) -> None:
        """Recompute any in-flight end-of-run settle after a travel-time change."""
        if (
            (self._attr_is_opening or self._attr_is_closing)
            and not self._is_tilting
            and self._pending_cmd != "stop"
        ):
            if self._stop_task is None or self._stop_task.done():
                if not self._is_unconfirmed_lock_tracked_p2p_run():
                    self._arm_wall_settle(bool(self._attr_is_opening))
            else:
                self._travel_recomputed.set()

    async def async_reset_travel_time(self) -> None:
        """Reset travel times back to default or YAML configuration."""
        self._check_panel_timing_owner()
        if self._advanced and not self._slat_tilt:
            raise HomeAssistantError(
                f"{self._display_name} reports its position (Dimension 10 / advanced: true); calibration is not applicable — if this is a standard timed actuator (e.g. F411) that does not support Dimension 10, set advanced: false or remove advanced: true in myhome.yaml",
                translation_domain=DOMAIN,
                translation_key="cover_reports_position",
                translation_placeholders={"name": self._display_name},
            )

        await self._persist_calibration(None)

        cfg = self._device_config() or {}
        if self._advanced:
            # A position-reporting blind has no travel times, only the slat time and
            # motor start-up floor myhome.set_cover_travel_time may have stored.
            self._slat_time = _clamp_slat_time(cfg.get(CONF_SLAT_TIME))
            self._min_motor_pulse = float(cfg.get(CONF_MIN_MOTOR_PULSE, DEFAULT_MIN_MOTOR_PULSE))
            self._attr_extra_state_attributes["slat_time"] = self._slat_time
            self._attr_extra_state_attributes["min_motor_pulse"] = round(self._min_motor_pulse, 2)
            if self.hass is not None:
                self.async_write_ha_state()
            LOGGER.info(
                "%s Cover %s slat time reset to %.1f s (min_pulse %.2f s).",
                self._gateway_handler.log_id,
                self._full_where,
                self._slat_time,
                self._min_motor_pulse,
            )
            return
        if _has_explicit_travel_time(cfg):
            base_travel = float(cfg[CONF_TRAVEL_TIME])
            source = "yaml"
        else:
            base_travel = float(DEFAULT_TRAVEL_TIME)
            source = "default"
        if base_travel <= 0 or cfg.get(CONF_STRATEGY) == "simple":
            # Back to the uncalibrated relay the yaml describes.
            self._demote_to_simple_strategy()

        self._default_travel_time = base_travel
        self._default_travel_source = source
        self._effective_cover_settings = self.resolve_cover_settings(None)
        self._min_motor_pulse = float(cfg.get(CONF_MIN_MOTOR_PULSE, DEFAULT_MIN_MOTOR_PULSE))
        self._travel_time_down = base_travel
        self._travel_time_up = base_travel
        self._travel_time = int(round(base_travel))
        # The stored record (and any slat time set with the service) is gone too.
        self._slat_time = _clamp_slat_time(cfg.get(CONF_SLAT_TIME))
        self._position_drift_bound = None
        self._recompute_active_settle()
        self._calibration_source = source
        self._calibrated_at = None
        self._copied_from = None
        if self._slat_tilt:
            self._attr_extra_state_attributes["slat_time"] = self._slat_time

        self._refresh_travel_attributes()
        if self.hass is not None:
            self.async_write_ha_state()

        self._fire_calibration_event(
            "reset",
            down=self._travel_time_down,
            up=self._travel_time_up,
            min_motor_pulse=self._min_motor_pulse,
            source=source,
        )
        LOGGER.info(
            "%s Cover %s travel times reset to %s (%.1f s, min_pulse %.2f s).",
            self._gateway_handler.log_id, self._full_where, source, base_travel, self._min_motor_pulse,
        )

    def stored_record(self) -> dict[str, Any] | None:
        """Return the persisted calibration record of this cover, if any."""
        record: dict[str, Any] | None = self._stored_record()
        return record

    def _stored_record(self) -> dict | None:  # type: ignore
        """The persisted calibration record of this cover, if any."""
        return self.native_cover_fallback()

    async def _persist_calibration(self, result: dict[str, Any] | None) -> None:
        """Publish native timings only after the shared transaction is durable."""
        entry = getattr(self._gateway_handler, "config_entry", None)
        hass = self.hass or self._hass
        if entry is None or hass is None:
            self.release_interrupted_panel_session()
            return
        try:
            await write_native_timing(hass, entry, self, result)
        except (OSError, ProfileError) as err:
            raise HomeAssistantError(
                f"{self._display_name}: could not save cover travel times: {err}",
                translation_domain=DOMAIN,
                translation_key="cover_travel_time_save_failed",
                translation_placeholders={
                    "name": self._display_name,
                    "error": str(err),
                },
            ) from err
        if result is None or {"up", "down"} <= result.keys():
            async_delete_cover_cutoff_issue(hass, entry.entry_id, str(self._device_id))
        async_sync_cover_calibration_issues(hass, entry)

    def _persist_advanced_cover(self) -> None:
        """Record in config entry options that this cover natively reports Dimension 10."""
        entry = getattr(self._gateway_handler, "config_entry", None)
        hass = self.hass or self._hass
        if (
            entry is None
            or not isinstance(getattr(entry, "entry_id", None), str)
            or hass is None
            or not hasattr(hass, "config_entries")
        ):
            return
        try:
            options = dict(getattr(entry, "options", None) or {})
            stored = dict(options.get(CONF_ADVANCED_COVERS) or {})
            key = str(self._device_id)
            if stored.get(key) is True:
                return
            stored[key] = True
            options[CONF_ADVANCED_COVERS] = stored
            hass.config_entries.async_update_entry(entry, options=options)
            async_delete_cover_cutoff_issue(hass, entry.entry_id, key)
            async_sync_cover_calibration_issues(hass, entry)
        except Exception as err:  # pragma: no cover - defensive
            LOGGER.warning(
                "%s Could not persist advanced cover flag for %s: %s",
                self._gateway_handler.log_id,
                self._full_where,
                err,
            )

    async def async_update(self) -> None:
        """Update the entity.

        Called by ``homeassistant.update_entity`` and post-discovery startup polling
        via ``_async_poll_if_needed()``.
        """
        if self._advanced:
            await self._gateway_handler.send_status_request(
                OWNAutomationCommand.get_shutter_status(self._full_where)
            )
        else:
            await self._gateway_handler.send_status_request(
                OWNAutomationCommand.status(self._full_where)
            )

    async def async_open_cover(self, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        """Open the cover."""
        if self._calibration:
            self._calibration.interrupt("external_command")
        if self._settles_full_run(True):
            await self._async_run_to_end(True)
            return
        with suppress(_MoveSuperseded):
            await self._async_move("open")

    async def async_close_cover(self, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        """Close cover."""
        if self._calibration:
            self._calibration.interrupt("external_command")
        if self._settles_full_run(False):
            await self._async_run_to_end(False)
            return
        with suppress(_MoveSuperseded):
            await self._async_move("close")

    def _settles_full_run(self, opening: bool) -> bool:
        """True when a full open / close run settles on the travel timer.

        Timed covers receive no intermediate position frames, and the actuator's
        own stop status can come long after the curtain arrived (e.g. a 60 s
        factory cutoff or an F411 set to M=1 = 120 s on a 60-86 s shutter,
        #702 / #770), earlier on a run from ``unknown`` (#795), or not at all.
        """
        return (
            self._settles_open_close
            and self._settles_on_timer
            and not self._advanced
            and not self._strategy.assumed_state
            and self._travel_for(opening) > 0
        )

    def _begin_run(self, direction: str, is_tilting: bool = False) -> None:
        """Open the run of a direction frame about to be queued: this cover's own, or a scope
        frame that moves it (the gateway relays that frame to every member, so it is the
        member's motor-start echo too)."""
        self._stop_live_refresh()
        self._cancel_stop_task()
        self._clear_stop_pair()
        self._move_written = None
        self._provisional_write_ts = None
        self._move_confirmed = False
        self._probing_p2p_direction = None
        self._following_scope = False
        self._expected_run_duration = None
        self._clear_scope_run_window()
        self._end_run_from_unknown = False
        self._full_run_to_end = False
        if not is_tilting or self._tilt_follows is not None:
            # A curtain command, or a blind's own pulse, takes the motor over.
            self._end_pulse_for_takeover()
        self._is_tilting = is_tilting
        if is_tilting:
            # A slat pulse opens an echo window like any command (the gateway
            # relays a stop status before the direction status, which must not
            # end the pulse), but leaves the curtain's travel clock alone.
            self._begin_command(direction)
            if not self._is_scope_excluded():
                self._apply_tilt_moving_state()
        elif not self._advanced:
            self._end_curtain_for_takeover(time.monotonic())
            if self._motion.model is not None:
                self._motion.prepare(direction == "open")
            # None while the position is unknown: only an end stop anchors that run.
            self._start_position = self.current_cover_position
            self._run_start_position = self._start_position
            self._run_start_tilt = None
            self._run_lead = self._move_lead = 0.0
            self._pending_stop_context = None
            self._auto_stop_duration = None
            self._timed_target_position = self._pending_timed_target
            self._pending_timed_target = None
            # The clock starts when the frame is written (see _track_write),
            # not now: with a busy queue the motor is still idle for a while.
            self._move_start_time = None
            self._run_started_at = None
            self._motion_started_at = None  # the previous run's anchor is not this run's
            self._refresh_travel_attributes()
            self._is_closed_before_move = self._attr_is_closed
            self._probing_p2p_direction = direction
            if not self._is_scope_excluded():
                self._attr_is_opening = direction == "open"
                self._attr_is_closing = direction == "close"
                self._attr_is_closed = False
            self._begin_command(direction)
        else:
            self._run_generation += 1

    def _stops_before_move(self, is_tilting: bool) -> bool:
        """Return True when a curtain run of this cover must send a stop first (#959).

        Skipped for slat-tilt pulses, native covers, and calibration runs. Otherwise
        honours an explicit ``stop_before_move`` YAML flag, or automatically stops first
        when the gateway omits an SCS pre-move STOP (``MH201``, ``MH202``, or learned via
        an unfollowed stop inside ``ECHO_WINDOW``) and the actuator relay may be energized.
        """
        if is_tilting or not self._omits_bus_pre_move_stop():
            return False
        if self._stop_before_move is True:
            return True
        return self._actuator_relay_may_be_energized(time.monotonic())

    async def _async_send_stop_for_pre_move(self) -> tuple[Any, int]:
        """Queue a pre-move stop and return ``(written, stop_generation)``."""
        written = await self._async_stop()
        return written, self._last_stop_generation

    async def _async_stop_before_move(self) -> None:
        """Stop an energized timed actuator and let its relay settle before moving (#959)."""
        written, gen = await self._async_send_stop_for_pre_move()
        if gen != self._run_generation:
            raise _MoveSuperseded
        self._pre_move_stop_gen = gen
        try:
            delivered = True
            if isinstance(written, asyncio.Future):
                done, _ = await asyncio.wait({written}, timeout=WRITE_TIMEOUT)
                if gen != self._run_generation:
                    raise _MoveSuperseded
                delivered = bool(done) and not written.cancelled() and written.exception() is None
            if not delivered:
                return
            # 0.6 s matches native MH201 scenario STOP->MOVE spacing (0.587 s) & live L4671/2 settle (#959).
            await asyncio.sleep(PRE_MOVE_STOP_SETTLE_DELAY)
            if gen != self._run_generation:
                raise _MoveSuperseded
        finally:
            if self._pre_move_stop_gen == gen:
                self._pre_move_stop_gen = None

    async def _async_move(
        self,
        direction: str,
        is_tilting: bool = False,
        *,
        pre_stopped: bool = False,
        expected_run_duration: float | None = None,
        _gen_out: list[int] | None = None,
    ) -> asyncio.Future[Any] | None:
        """Queue a direction command and return its delivery future."""
        if not pre_stopped and self._stops_before_move(is_tilting):
            await self._async_stop_before_move()
        self._begin_run(direction, is_tilting)
        if expected_run_duration is not None:
            self._expected_run_duration = expected_run_duration
        move_gen = self._run_generation
        if _gen_out is not None:
            _gen_out.append(move_gen)
        if direction == "open":
            command = OWNAutomationCommand.raise_shutter(self._full_where)
        else:
            command = OWNAutomationCommand.lower_shutter(self._full_where)
        send = self._gateway_handler.send
        if is_tilting and self._tilt_pulse is not None and "guard" in inspect.signature(send).parameters:
            self._tilt_pulse.guarded = True
            written = await send(command, guard=self._tilt_pulse)
        else:
            # Legacy senders expose delivery only, without a commit callback.
            written = await send(command)
        if is_tilting and self._tilt_pulse is not None and self._run_generation == move_gen:
            self._tilt_pulse.dispatched = True
        if self._calibrating or self.calibration_hub.is_calibrating:
            _record_calibration_frame(self._gateway_handler, "tx", str(command), direction_action=direction, entity_id=self.entity_id)
        if self._run_generation != move_gen:
            return written
        if is_tilting or not self._advanced:
            self._track_write(written)
        if isinstance(written, asyncio.Future) and written.done():
            if written.cancelled():
                self._abort_write(is_tilting)
                raise HomeAssistantError(
                    f"{self._display_name}: direction command delivery was cancelled before reaching the bus",
                    translation_domain=DOMAIN,
                    translation_key="command_delivery_cancelled",
                    translation_placeholders={"name": self._display_name},
                )
            if (exc := written.exception()) is not None:
                self._abort_write(is_tilting)
                raise HomeAssistantError(
                    f"{self._display_name}: direction command delivery failed: {exc}",
                    translation_domain=DOMAIN,
                    translation_key="command_delivery_failed",
                    translation_placeholders={"name": self._display_name, "error": str(exc)},
                ) from exc
        if self.hass is not None:
            self.async_write_ha_state()
        return written

    async def _async_run_to_end(self, opening: bool, *, pre_stopped: bool = False) -> None:
        """Run a timed cover to its limit switch and settle the state on a timer.

        No stop frame is sent: the motor stops itself. The actuator's own stop
        status can come long after the curtain arrived (its timer, ~60 s seen on
        a MyHOMEServer1) or not at all on a gateway that does not relay it, so
        the entity would stay opening/closing. Once the travel time plus
        END_SETTLE_MARGIN has passed, publish the end position; the real stop
        status, if it comes, finds nothing left to change.
        """
        if not pre_stopped and self._stops_before_move(False):
            self._pending_timed_target = 100 if opening else 0
            try:
                await self._async_stop_before_move()
            except _MoveSuperseded:
                return
            finally:
                self._pending_timed_target = None
            pre_stopped = True
        gen_box: list[int] = []
        written = await self._async_move(
            "open" if opening else "close", pre_stopped=pre_stopped, _gen_out=gen_box
        )
        if self._is_promoted_native() or not gen_box or self._run_generation != gen_box[0]:
            return
        self._settle_run_to_end(opening, written)

    def _follow_scope_run_to_end(self, opening: bool, written: asyncio.Future[Any] | None) -> None:
        """A scope frame just queued is this cover's direction frame as well.

        ``_begin_run`` opened the run before the frame was queued, as ``_async_move`` does
        for an own command; the write is tracked and the run settles on the travel timer
        like an own open / close (#770, #795).
        """
        self._following_scope = True
        self._track_write(written)
        self._settle_run_to_end(opening, written)
        self._publish_state()

    def _finish_end_of_run_settle(self, opening: bool) -> None:
        """Publish the end position once ``travel_time + END_SETTLE_MARGIN`` has elapsed."""
        self._pre_run_dim10_level = None
        self._stop_live_refresh()
        self._ran_since_start = True
        self._attr_current_cover_position = 100 if opening else 0
        self._start_position = self._attr_current_cover_position
        if self._slat_tilt:
            self._attr_current_cover_tilt_position = 100 if opening else 0
        self._strategy.on_run_ended(self, "end_stop", self._start_position, time.monotonic())
        self._strategy.on_position_confirmed(self, self._start_position, "end_stop")
        self._position_drift_bound = 0.0
        if self._motion.model is not None:
            # The actuator's own clock may still run; at the end both scales agree.
            self._confirm_dim10_level(self._start_position)
        self._move_written = None
        self._move_start_time = None
        self._run_started_at = None
        self._motion_started_at = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._attr_is_closed = not opening
        self._run_start_position = None
        self._run_start_tilt = None
        self._run_lead = self._move_lead = 0.0
        self._pending_stop_context = None
        self._auto_stop_duration = None
        self._expected_run_duration = None
        self._timed_target_position = None
        self._end_run_from_unknown = False
        self._full_run_to_end = False
        self._provisional_write_ts = None
        self._move_confirmed = False
        self._probing_p2p_direction = None
        self._following_scope = False
        self._refresh_travel_attributes()
        self._apply_pending_cover_profile()
        self._publish_state()

    def _settle_run_to_end(self, opening: bool, written: asyncio.Future[Any] | None) -> None:
        """Settle the run just queued on the travel timer (see ``_async_run_to_end``)."""
        generation = self._run_generation
        # _begin_run anchored _start_position: None means the run starts unknown.
        self._end_run_from_unknown = self._start_position is None and not self._strategy.assumed_state
        self._full_run_to_end = True

        async def _settle() -> None:
            try:
                anchor = await self._await_motion_anchor(written)
                while True:
                    if (
                        generation != self._run_generation
                        or not self._settles_on_timer
                        or self._strategy.assumed_state
                        or self._travel_for(opening) <= 0
                    ):
                        self._end_run_from_unknown = False
                        return
                    self._travel_recomputed.clear()
                    delay = self._settle_travel_for(opening) + END_SETTLE_MARGIN - (time.monotonic() - anchor)
                    if delay <= 0:
                        break
                    sleep_task = asyncio.create_task(asyncio.sleep(delay))
                    recompute_task = asyncio.create_task(self._travel_recomputed.wait())
                    try:
                        await asyncio.wait(
                            {sleep_task, recompute_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for pending in (sleep_task, recompute_task):
                            if not pending.done():
                                pending.cancel()
                        await asyncio.gather(sleep_task, recompute_task, return_exceptions=True)
                    if self._travel_recomputed.is_set():
                        continue
                    if (
                        generation != self._run_generation
                        or not self._settles_on_timer
                        or self._strategy.assumed_state
                        or self._travel_for(opening) <= 0
                    ):
                        self._end_run_from_unknown = False
                        return
                    break
                self._finish_end_of_run_settle(opening)
            except HomeAssistantError as err:
                self._end_run_from_unknown = False
                LOGGER.error("%s End-of-run settle aborted for %s: %s", self._gateway_handler.log_id, self._full_where, err)
            except (asyncio.CancelledError, _MoveSuperseded):
                self._end_run_from_unknown = False
            finally:
                if self._stop_task is asyncio.current_task():
                    self._stop_task = None

        self._stop_task = asyncio.create_task(_settle())

    def _arm_wall_settle(self, opening: bool) -> None:
        """Settle an external (wall switch / scenario) full run on the travel timer."""
        self._cancel_wall_settle()
        self._full_run_to_end = False
        if self.hass is None or not self._settles_full_run(opening):
            return
        generation = self._run_generation
        elapsed = max(0.0, time.monotonic() - self._run_started_at) if self._run_started_at is not None else 0.0
        delay = max(0.0, self._settle_travel_for(opening) + END_SETTLE_MARGIN - elapsed)
        self._full_run_to_end = True

        @callback
        def _on_wall_settle(_now: Any) -> None:
            self._wall_settle_unsub = None
            if (
                generation != self._run_generation
                or not self._settles_on_timer
                or self._is_tilting
                or self._strategy.assumed_state
                or self._travel_for(opening) <= 0
                or not (self._attr_is_opening if opening else self._attr_is_closing)
            ):
                return
            self._finish_end_of_run_settle(opening)

        self._wall_settle_unsub = async_call_later(
            self.hass,
            delay,
            HassJob(_on_wall_settle, f"myhome cover wall settle {self._full_where}", cancel_on_shutdown=True),
        )

    def _check_position_target(self, target_position: float) -> None:
        """Refuse a partial target while a timed cover's position is unknown.

        0 % and 100 % are full runs to an end stop and always go through; any
        other target has no position to be timed from. A scope cover checks
        every member with this before it dispatches, so that a fan-out does
        not start some members and then refuse another.
        """
        if (
            self._advanced
            or self._strategy.assumed_state
            or self.current_cover_position is not None
            or not 0 < target_position < 100
        ):
            return
        raise ServiceValidationError(
            f"{self._display_name}: the position is unknown until the cover has run fully open or closed once",
            translation_domain=DOMAIN,
            translation_key="cover_position_unknown",
            translation_placeholders={"name": self._display_name},
        )

    async def _async_set_profile_position(self, target_position: float) -> None:
        """Move with the panel geometry, including its hidden slat phase."""
        target_motion = MotionPosition.at_height(float(target_position) / 100)
        current_motion = self._motion.sample(time.monotonic())
        if target_position in (0, 100) and current_motion != target_motion:
            # A full run, the same as open / close: no Stop frame, the limit switch
            # ends it and re-anchors the model, and it settles on the travel timer
            # (a scope cover's members settle, as on its own open / close).
            await (self.async_open_cover() if target_position == 100 else self.async_close_cover())
            return
        if current_motion is None:
            raise HomeAssistantError("Complete a full opening or closing run before setting an intermediate position",
                                     translation_domain=DOMAIN, translation_key="cover_position_unknown",
                                     translation_placeholders={"name": self._display_name})
        if current_motion == target_motion:
            if self._attr_is_opening or self._attr_is_closing:
                await self.async_stop_cover()
            return
        self._cancel_stop_task()

        target_int = int(round(target_position))
        if self._stops_before_move(False):
            self._pending_timed_target = target_int
            try:
                await self._async_stop_before_move()
            except _MoveSuperseded:
                return
            finally:
                self._pending_timed_target = None
            current_motion = self._motion.sample(time.monotonic())
            if current_motion is None:
                raise HomeAssistantError(
                    "Complete a full opening or closing run before setting an intermediate position",
                    translation_domain=DOMAIN,
                    translation_key="cover_position_unknown",
                    translation_placeholders={"name": self._display_name},
                )
            if current_motion == target_motion:
                return

        curr_pos = current_motion.height * 100
        diff = target_position - curr_pos  # never 0: 0 % and 100 % are full runs above

        gen_box: list[int] = []
        self._pending_timed_target = target_int
        try:
            written = await self._async_move(
                "open" if diff > 0 else "close",
                pre_stopped=True,
                _gen_out=gen_box,
            )
        finally:
            self._pending_timed_target = None
        if not gen_box or self._run_generation != gen_box[0]:
            return
        generation = gen_box[0]

        async def _auto_stop() -> None:
            try:
                anchor = await self._await_motion_anchor(written)
                if generation != self._run_generation:
                    return  # a newer command superseded this run
                duration = self._motion.remaining(target_motion)
                await asyncio.sleep(max(0.0, duration - (time.monotonic() - anchor)))
                if generation != self._run_generation:
                    return
                # By the model we are at the target now; the motor keeps
                # running until the stop frame is written, so re-anchor the
                # run here and let the stop's write time freeze the estimate
                # (target plus whatever the queue delay added).
                await self.async_stop_cover()
                if self.hass is not None:
                    self.async_write_ha_state()
            except HomeAssistantError as err:
                LOGGER.error("%s Auto-stop aborted for %s: %s", self._gateway_handler.log_id, self._full_where, err)
            except (asyncio.CancelledError, _MoveSuperseded):
                pass

        self._stop_task = asyncio.create_task(_auto_stop())  # frenck-ignore: FRENCK-STY-07 - tracked in self._stop_task and cancelled on stop/removal

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move the cover to a specific position."""
        if self._calibration:
            self._calibration.interrupt("external_command")
        if COVER_SERVICE_ARG_POSITION not in kwargs:
            return
        target_position = kwargs[COVER_SERVICE_ARG_POSITION]

        if self._strategy.assumed_state:
            if target_position >= 100:
                await self.async_open_cover()
            elif target_position <= 0:
                await self.async_close_cover()
            else:
                await self.async_stop_cover()
            return

        if self._advanced:
            was_tilting = self._is_tilting
            now = time.monotonic()
            current = self._attr_current_cover_position
            # A slat pulse is not a curtain run: the level is still the one it started from.
            moving = bool(self._attr_is_opening or self._attr_is_closing) and not was_tilting
            if current is not None and not moving and 0 < target_position < 100:
                if was_tilting and round(target_position) == current:
                    # The level the blind is at: no level frame to write, but the
                    # pulse's motor runs. Stop it here instead of leaving it without a stop.
                    await self.async_stop_cover()
                    return
                # A 1% level change is a run too short to move the motor while
                # the actuator still books it (#466, see MIN_POSITION_DELTA).
                # Not while it runs: it then reports the level it started from,
                # so the widening and the early return would compare against
                # a stale level and drop a retarget (40 -> 80, then 40). Also
                # skip the early return briefly after our own level write,
                # before the actuator's first moving status arrives (a pulse's
                # echo window is not that write's).
                target_position = self._strategy.quantize_target(current, target_position)
                if target_position == current and (was_tilting or not self._in_echo_window(now)):
                    # Nothing is written: a running pulse keeps its auto-stop, a
                    # finished one its claim on the stopped level.
                    return
            # The level command takes the motor over: a running slat pulse must
            # not stop it with its own auto-stop, and any pending promotion
            # hand-off is superseded.
            self._cancel_stop_task()
            self._end_pulse_for_takeover()
            self._run_generation += 1
            # 0% and 100% are full runs: they end on the motor's limit switch
            # and so put the actuator's own level back in step with the curtain,
            # also when it already reports that end. The MH201 rejects the
            # level command at 0% anyway.
            if target_position >= 100:
                await self.async_open_cover()
            elif target_position <= 0:
                await self.async_close_cover()
            else:
                self._echo_until = now + self._echo_window
                await self._gateway_handler.send(
                    OWNAutomationCommand.set_shutter_level(
                        self._full_where,
                        target_position,
                        zigbee=self._is_zigbee,
                        gateway=getattr(
                            self._gateway_handler,
                            "profile",
                            getattr(self._gateway_handler, "gateway_profile", None),
                        ),
                    )
                )
            return

        if self.is_calibrating:
            raise HomeAssistantError(
                f"{self.entity_id} is being calibrated; try again when it has finished",
                translation_domain=DOMAIN,
                translation_key="cover_busy_calibrating",
                translation_placeholders={"entity_id": str(self.entity_id)},
            )

        if self._motion.model is not None:
            await self._async_set_profile_position(target_position)
            return

        curr_pos = self.current_cover_position
        if curr_pos is None:
            # Nothing to time a partial run from: 0% and 100% are full runs that
            # anchor the position on the end stop, anything else waits for one.
            self._check_position_target(target_position)
            await self._async_run_to_end(target_position >= 100)
            return
        diff = target_position - curr_pos
        if diff == 0 and self._any_tilting():
            # Already at this level while a slat pulse runs: stop the pulse here.
            await self.async_stop_cover()
            return

        # 0% and 100% are full runs, like the open/close buttons: the motor stops
        # on its limit switch, which resets any drift in the estimate, also when
        # the estimate already says 0% or 100%.
        if target_position >= 100:
            await self._async_run_to_end(True)
            return
        if target_position <= 0:
            await self._async_run_to_end(False)
            return

        if diff == 0:
            if self.is_opening or self.is_closing:
                # Already there while a curtain run passes this level: stop it here.
                # Only cancelling the running auto-stop would leave the motor running.
                await self.async_stop_cover()
            else:
                self._cancel_stop_task()
            return

        self._cancel_stop_task()

        pre_stopped = False
        target_int = int(round(target_position))
        if self._stops_before_move(False):
            self._pending_timed_target = target_int
            try:
                await self._async_stop_before_move()
            except _MoveSuperseded:
                return
            finally:
                self._pending_timed_target = None
            pre_stopped = True
            if (post_pos := self.current_cover_position) is not None:
                curr_pos = post_pos
            diff = target_position - curr_pos
            if diff == 0:
                return

        self._end_pulse_for_takeover()
        self._end_curtain_for_takeover(time.monotonic())
        opening = diff > 0
        direction = "open" if opening else "close"
        travel_time = self._curtain_travel_for(opening)
        lead = self._slat_lead_time(opening, not opening)
        run_duration = self._strategy.duration_for(curr_pos, target_position, direction, entity=self)
        # Where the model puts the cover when the run ends: the target, or
        # further when min_motor_pulse stretched the run. A run that reaches an
        # end becomes a full run to that end.
        achieved_pos = self._strategy.position_after(
            curr_pos, run_duration, direction, entity=self, lead=lead
        )
        achieved_position = achieved_pos if (achieved_pos is not None and travel_time > 0) else target_position
        if achieved_position >= 100:
            await self._async_run_to_end(True, pre_stopped=pre_stopped)
            return
        if achieved_position <= 0:
            await self._async_run_to_end(False, pre_stopped=pre_stopped)
            return

        gen_box: list[int] = []
        self._pending_timed_target = target_int
        try:
            written = await self._async_move(
                direction,
                pre_stopped=True,
                expected_run_duration=run_duration,
                _gen_out=gen_box,
            )
        finally:
            self._pending_timed_target = None
        if self._is_promoted_native() or not gen_box or self._run_generation != gen_box[0]:
            return
        self._timed_target_position = target_int
        generation = gen_box[0]

        async def _auto_stop() -> None:
            try:
                anchor = await self._await_motion_anchor(written)
                if generation != self._run_generation:
                    return  # a newer command superseded this run
                await asyncio.sleep(max(0.0, run_duration - (time.monotonic() - anchor)))
                if generation != self._run_generation:
                    return
                # By the model we are at achieved_position now; the motor keeps
                # running until the stop frame is written, so re-anchor the
                # run here and let the stop's write time freeze the estimate
                # (that position plus whatever the queue delay added).
                self._auto_stop_duration = run_duration
                self._start_position = achieved_position
                self._attr_current_cover_position = achieved_position
                if self._slat_tilt:
                    self._attr_current_cover_tilt_position = 100 if opening else 0
                self._move_start_time = time.monotonic()
                self._move_lead = 0.0  # the lead was spent before the target
                self._timed_target_position = None
                await self.async_stop_cover()
                if self.hass is not None:
                    self.async_write_ha_state()
            except HomeAssistantError as err:
                LOGGER.error("%s Auto-stop aborted for %s: %s", self._gateway_handler.log_id, self._full_where, err)
            except (asyncio.CancelledError, _MoveSuperseded):
                pass

        self._stop_task = asyncio.create_task(_auto_stop())  # frenck-ignore: FRENCK-STY-07 - tracked in self._stop_task and cancelled on stop/removal

    def _should_anchor_confirmed_move(self) -> bool:
        """Return True when a newly confirmed run still needs its real motor-start anchor."""
        return self._move_start_time is None or (
            self._provisional_write_ts is not None
            and self._move_start_time == self._provisional_write_ts
        )

    def _confirmed_move_anchor(self, now: float) -> float:
        """Return the clamped motor-start anchor for a late or stop-window move confirmation."""
        if self._provisional_write_ts is None:
            return now
        return min(self._provisional_write_ts + MOTOR_START_DELAY, now)

    def _capture_stop_context(
        self,
        *,
        scope_where: str | None = None,
        probing_direction: str | None = None,
    ) -> dict[str, Any]:
        """Snapshot the active run state for stop-echo re-anchoring."""
        is_opening = bool(self._attr_is_opening)
        is_closing = bool(self._attr_is_closing)
        ctx: dict[str, Any] = {
            "run_start_position": self._run_start_position if self._run_start_position is not None else self._start_position,
            "run_started_at": self._run_started_at,
            "is_opening": is_opening,
            "is_closing": is_closing,
            "auto_stop_duration": self._auto_stop_duration,
            "lead": self._run_lead if self._run_started_at is not None else self._slat_lead_time(is_opening, is_closing),
            "run_start_tilt": self._run_start_tilt if self._run_start_tilt is not None else self._attr_current_cover_tilt_position,
        }
        if scope_where is not None:
            ctx["scope_where"] = scope_where
        if probing_direction in ("open", "close"):
            ctx["probing_direction"] = probing_direction
        return ctx

    def _begin_stop(
        self, *, scope_where: str | None = None, clear_protective: bool = True
    ) -> None:
        """Cancel any settle/auto-stop task and open the echo window for an outgoing stop."""
        if clear_protective:
            self._clear_protection()
        self._carried_prior_pulse = None
        self._last_stop_written = None
        self._last_pulse_stop_failed = False
        is_auto_stop, self._in_tilt_auto_stop = self._in_tilt_auto_stop, False
        if not is_auto_stop:
            self._cancel_tilt_followup(invalidate=True, propagate_scope=scope_where is None)
        self._cancel_stop_task()
        self._cancel_unconfirmed_move_timer()
        # HA asked for the stop: its status is never the end stop, whenever it arrives.
        self._full_run_to_end = False
        probing_direction = self._probing_p2p_direction
        self._probing_p2p_direction = None
        if scope_where is None:
            self._clear_scope_run_window()
        if self._is_tilting:
            if self._tilt_pulse is not None:
                self._tilt_pulse.armed = False
            # Rebase before queueing STOP. Its level can beat the write
            # callback, and repeating this snapshot does not prove movement.
            if (snapshot := self._unconfirmed_tilt_snapshot()) is not None:
                self._apply_unconfirmed_level(snapshot, pre_move=True)
            return
        if self._advanced:
            self._run_generation += 1
            return
        # The estimate keeps running until the stop frame is actually
        # written (_track_write freezes it then); if delivery never
        # happens the next status frame will correct us.
        self._pending_stop_context = self._capture_stop_context(
            scope_where=scope_where,
            probing_direction=probing_direction,
        )
        self._begin_command("stop", clear_protective=clear_protective)

    def _track_stop_write(self, written: Any) -> None:
        """Track a stop frame's delivery and freeze immediately when no Future is returned."""
        self._track_write(written)
        if not isinstance(written, asyncio.Future):
            if (
                (self._attr_is_opening or self._attr_is_closing)
                and not self._move_confirmed
                and self._has_lock_tracking()
            ):
                self._settle_unconfirmed_stop()
            else:
                self._freeze_position(time.monotonic() + MOTOR_STOP_DELAY)
                self._motor_started.set()

    def _follow_scope_stop(self, written: Any) -> None:
        """A scope stop frame just queued halts this member as well (#770)."""
        self._track_stop_write(written)
        self._publish_state()

    async def _async_stop(self, **kwargs: Any) -> Any:
        """Queue a stop command and return its delivery handle."""
        was_tilting = self._is_tilting
        at = kwargs.get("at")
        self._begin_stop()
        generation = self._run_generation
        self._last_stop_generation = generation
        queued_at = time.monotonic()
        cmd = OWNAutomationCommand.stop_shutter(self._full_where)
        if was_tilting:
            self._pulse_stop_inflight_gen = generation
        try:
            written = await self._gateway_handler.send(cmd)
            self._last_stop_written = written
            if self._calibrating or self.calibration_hub.is_calibrating:
                _record_calibration_frame(self._gateway_handler, "tx", str(cmd), action="stop", entity_id=self.entity_id)
            if not self._advanced and not was_tilting and generation == self._run_generation:
                self._track_stop_write(written)
            elif was_tilting:
                # A pulse started while this stop was being queued is not ours to settle,
                # though _settle_pulse_on_write still retrieves any late Future exception.
                if generation == self._run_generation and isinstance(written, asyncio.Future) and not written.done():
                    self._pulse_stop_written = written
                self._settle_pulse_on_write(written, generation, max(at, queued_at) if at is not None else queued_at)
        except (Exception, asyncio.CancelledError):
            if was_tilting:
                self._last_pulse_stop_failed = True
                if generation == self._run_generation and self._is_tilting:
                    self._apply_tilt_stop(record_end=False)
                    self._publish_state()
            raise
        finally:
            if was_tilting and self._pulse_stop_inflight_gen == generation:
                self._pulse_stop_inflight_gen = None
        if self.hass is not None:
            self.async_write_ha_state()
        return written

    async def async_stop_cover(self, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        """Stop the cover."""
        if self._calibration:
            self._calibration.interrupt("external_command")
        await self._async_stop(**kwargs)

    def _settle_pulse_on_write(self, written: Any, generation: int, not_before: float) -> None:
        """Settle the slat angle when the stop frame reaches the bus.

        The send queue is FIFO: behind other frames (a scope fan-out, a busy
        gateway) the stop is written late and the motor turns the slats until
        then, so the scheduled stop time would understate the angle.
        """

        def _settle(fut: asyncio.Future[Any] | None = None) -> None:
            if fut is not None and self._pulse_stop_written is fut:
                self._pulse_stop_written = None
            if generation != self._run_generation or not self._is_tilting:
                # A newer command, or a stop status, already ended the pulse. A write that
                # failed after that is read here, so it is not logged as never retrieved.
                if fut is not None and not fut.cancelled():
                    fut.exception()
                return
            stopped_at: float | None = None
            if fut is not None and not fut.cancelled() and fut.exception() is None:
                result = fut.result()
                stopped_at = float(result) if isinstance(result, (int, float)) else None
            elif fut is not None:
                LOGGER.error(
                    "%s Stop for the slat pulse of %s was not delivered; the motor may still run.",
                    self._gateway_handler.log_id, self._full_where,
                )
            # The stop cannot leave before it was queued (nor the auto-stop before it was due).
            stopped_at = max(stopped_at if stopped_at is not None else time.monotonic(), not_before)
            delivered = fut is None or (not fut.cancelled() and fut.exception() is None)
            if not delivered:
                self._last_pulse_stop_failed = True
            self._apply_tilt_stop(stopped_at, record_end=delivered, stop_delivered=delivered)
            self._publish_state()

        if isinstance(written, asyncio.Future) and not written.done():
            written.add_done_callback(_settle)
        else:
            _settle(written if isinstance(written, asyncio.Future) else None)

    async def async_stop_and_wait_written(
        self, timeout: float = WRITE_TIMEOUT
    ) -> bool:
        """Queue a stop command and wait up to ``timeout`` seconds for socket delivery."""
        written = await self._async_stop()
        if isinstance(written, asyncio.Future):
            done, _ = await asyncio.wait({written}, timeout=timeout)
            return (
                bool(done)
                and not written.cancelled()
                and written.exception() is None
            )
        return True

    def _interpolated_tilt(self, at: float) -> int | None:
        """The tilt angle ``at`` a moment of the running pulse (the last known angle if none runs).

        The slats turn at a full rotation per ``slat_time`` for as long as the
        motor runs: past the target too, when the stop reaches the bus late.
        """
        if self._tilt_start_time is None or self._slat_time <= 0:
            return self.current_cover_tilt_position
        direction = "open" if self._tilt_step() > 0 else "close"
        elapsed = max(0.0, at - self._tilt_start_time)
        return self._tilt_after(self._tilt_initial_position, elapsed, direction)

    def _tilt_after(self, initial: int | None, elapsed: float, direction: str) -> int | None:
        """Interpolate a live pulse or one confirmed by a late stopped level."""
        if initial is None and elapsed + TILT_ELAPSED_EPSILON < self._slat_time:
            # A pulse from an unknown angle: nothing to count it from until the
            # slats reach their stop (a full rotation); then the strategy
            # computes it from the far end, which is where a full rotation ends.
            return None
        return self._strategy.turn_slats_after(initial, elapsed, direction)

    def _tilt_step(self) -> int:
        """+1 while the running pulse opens the slats, -1 while it closes them."""
        return 1 if self._tilt_direction == "open" else -1

    def _carry_overshoot_into_curtain(self, at: float) -> None:
        """Motor time past a full slat rotation moves the curtain (timed covers).

        The slats turn first and the curtain follows, so a stop that reached the
        bus after the slats were fully turned leaves the curtain moved by the rest.
        """
        if self._advanced or self._tilt_start_time is None or self._attr_current_cover_position is None:
            return
        direction = "open" if self._tilt_step() > 0 else "close"
        elapsed = max(0.0, at - self._tilt_start_time)
        # A pulse from an unknown angle ran a full rotation from the far end.
        start_tilt = self._tilt_initial_position
        if start_tilt is None:
            start_tilt = 0 if direction == "open" else 100
        position = self._strategy.carry_overshoot_into_curtain(
            self._attr_current_cover_position,
            start_tilt,
            elapsed,
            direction,
        )
        if position != self._attr_current_cover_position:
            LOGGER.debug(
                "%s Slat pulse of %s ran past a full rotation: curtain %s -> %s.",
                self._gateway_handler.log_id, self._full_where, self._attr_current_cover_position, position,
            )
            self._attr_current_cover_position = self._start_position = position
            self._attr_is_closed = position == 0
        self._accumulate_position_drift(elapsed, direction == "open")

    def _clear_pulse_end(self) -> None:
        """Clear any pending claim on a post-pulse stopped level report."""
        self._pulse_ended_at = None
        self._pulse_ended_unstopped = False
        self._unconfirmed_tilt_end = None

    def _withdraw_tilt(self, *, cancel_followup: bool = True) -> None:
        """Withdraw an unstarted direction without abandoning a running predecessor."""
        pulse = self._tilt_pulse
        self._abort_tilt(cancel_followup=cancel_followup)
        if (
            pulse is not None
            and not pulse.is_committed
            and (fallback_dir := pulse.protective_direction()) is not None
        ):
            pulse.adopt_prior_owner()
            pulse.prior_direction = fallback_dir
            pulse.prior_owner = None
            self._queue_protective_stop(pulse)

    def _queue_protective_stop(self, pulse: _TiltPulse) -> None:
        """Send ``pulse``'s protective STOP in the background."""
        if self._unloading or self.hass is None:
            return
        task = self.hass.async_create_task(self._protect_tilt_stop(pulse))
        self._protective_stop_tasks.add(task)
        task.add_done_callback(self._protective_stop_tasks.discard)

    @staticmethod
    def _prior_handover(previous: _TiltPulse) -> dict[str, Any]:
        """What the bus already relayed of the direction still owed a STOP after ``previous``.

        That is ``previous`` itself once it was written; until then, the one it had replaced.
        """
        previous.adopt_prior_owner()
        if previous.is_committed:
            return {
                "prior_forwards_all_dim10": previous.forwards_all_dim10,
                "prior_emits_pre_move_stop": previous.emits_pre_move_stop,
                "handover_until": previous.echo_until,
                "prior_dim10_seen": previous.moving_dim10_seen,
                "prior_plain_seen": previous.moving_plain_seen and previous.moving_dim10_seen,
                "prior_plain_first": previous.moving_plain_seen and not previous.moving_dim10_seen,
                "prior_preamble": previous.preamble,
                "prior_pre_move_level": previous.snapshot is not None,
                "prior_pre_move_stops": set(previous.pre_move_stops),
                "prior_confirmed": previous.confirmed,
                "prior_scope": previous.scope,
            }
        return {
            "prior_forwards_all_dim10": previous.prior_forwards_all_dim10,
            "prior_emits_pre_move_stop": previous.prior_emits_pre_move_stop,
            "handover_until": previous.handover_until,
            "prior_dim10_seen": previous.prior_dim10_seen,
            "prior_plain_seen": previous.prior_plain_seen,
            "prior_scope_plain_seen": previous.prior_scope_plain_seen,
            "prior_plain_first": previous.prior_plain_first,
            "prior_preamble": previous.prior_preamble,
            "prior_pre_move_level": previous.prior_pre_move_level,
            "prior_pre_move_stops": set(previous.prior_pre_move_stops),
            "prior_confirmed": (
                previous.prior_confirmed
                or previous.prior_dim10_seen
                or previous.prior_plain_seen
                or previous.prior_scope_plain_seen
            ),
            "prior_scope": previous.prior_scope,
        }

    def _arm_fallback_protective_stop(
        self,
        generation: int,
        direction: str | None,
        pulse: _TiltPulse | None,
    ) -> None:
        """Queue a fallback point STOP when a scope STOP fails to halt this cover."""
        if self._run_generation != generation:
            return
        if self._is_tilting:
            self._apply_tilt_stop(record_end=False)
            self._publish_state()
        fallback_dir = (
            direction
            if (pulse is None or pulse.is_committed)
            else pulse.protective_direction()
        )
        if fallback_dir is None:
            return
        self._queue_protective_stop(
            _TiltPulse(
                pre_check=lambda: False,
                emits_pre_move_stop=self._gateway_emits_pre_move_stop() is True,
                prior_direction=fallback_dir,
                committed_prior_direction=fallback_dir,
                **(self._prior_handover(pulse) if pulse is not None else {}),
            )
        )

    def _rearm_undelivered_protection(self) -> None:
        """Retry a lost protective STOP once the scope STOP that covered for it is lost too.

        It is the same single retry as the one _protect_tilt_stop makes on another gateway.
        """
        pulse = self._undelivered_protection
        if (
            pulse is not None
            and not pulse.stop_retried
            and self._owed_protection() is pulse
            and self._usable_stop_route() is not None
        ):
            pulse.stop_retried = True
            self._queue_protective_stop(pulse)

    def _active_protection(self) -> _TiltPulse | None:
        """Only the generation that armed a protective STOP can claim motor frames."""
        pulse = self._protective_tilt
        return pulse if pulse is not None and pulse.protection_generation == self._run_generation else None

    def _owed_protection(self) -> _TiltPulse | None:
        """The protective STOP this motor still needs, whether queued or lost on its way."""
        pulse = self._protective_tilt or self._undelivered_protection
        return pulse if pulse is not None and pulse.protection_generation == self._run_generation else None

    def _clear_protection(self) -> None:
        """Drop the protective STOP: it was delivered, or something else drives the motor now."""
        self._protective_tilt = None
        self._undelivered_protection = None

    def _usable_stop_route(self) -> Any:
        """The gateway that would write this cover's STOP now, or None while it cannot."""
        route, _ = resolve_effective_target(
            self._gateway_handler, OWNAutomationCommand.stop_shutter(self._full_where)
        )
        if getattr(route, "is_connected", True) is False or any(
            getattr(owner, "_auth_refused", False) is True
            for owner in (route, getattr(route, "_command_pool", None))
        ):
            return None
        return route

    def _protect_tilt_stop(self, pulse: _TiltPulse) -> Coroutine[Any, Any, None]:
        """Arm protection synchronously, before a new command can overtake the task."""
        pulse.protection_generation = self._run_generation
        self._protective_tilt = pulse
        self._undelivered_protection = None

        def still_ours() -> bool:
            return self._active_protection() is pulse

        def finished(fut: asyncio.Future[Any] | None = None, *, failed: bool = False) -> None:
            if fut is not None:
                _consume_write_exception(fut)
                failed = fut.cancelled() or fut.exception() is not None
            if self._protective_tilt is not pulse:
                return
            lost = failed and still_ours()
            self._protective_tilt = None
            if not lost:
                return
            # Nothing else took the motor over. Another gateway may have replaced the one that
            # refused the frame (warm standby, delegation): use it once.
            self._undelivered_protection = pulse
            route = self._usable_stop_route()
            if not pulse.stop_retried and route is not None and route is not pulse.stop_route:
                pulse.stop_retried = True
                self._queue_protective_stop(pulse)

        async def queue_stop() -> None:
            if not still_ours():
                return
            failed = False
            try:
                send = self._gateway_handler.send
                command = OWNAutomationCommand.stop_shutter(self._full_where)
                pulse.stop_route, _ = resolve_effective_target(self._gateway_handler, command)
                if "guard" in inspect.signature(send).parameters:
                    written = await send(command, guard=still_ours)
                else:
                    written = await send(command)
                if isinstance(written, asyncio.Future):
                    written.add_done_callback(finished)
                    return
            except asyncio.CancelledError:
                finished()
                raise
            except Exception:  # noqa: BLE001
                LOGGER.exception("Failed to queue protective STOP for %s", self._full_where)
                failed = True
            finished(failed=failed)

        return queue_stop()

    def _abort_tilt(self, *, cancel_followup: bool = True) -> None:
        """Forget a tilt pulse that never reached the bus; the tilt angle stays as it was."""
        if cancel_followup:
            self._cancel_tilt_followup(invalidate=True)
        self._end_echo_window()
        self._clear_stop_pair()
        self._is_tilting = False
        self._return_to_pre_run_level()
        self._move_confirmed = False
        self._tilt_start_time = None
        self._tilt_direction = None
        self._tilt_semantic_opening = None
        self._tilt_follows = None
        self._pulse_written = None
        if self._tilt_pulse is not None:
            self._tilt_pulse.armed = False
        self._tilt_pulse = None
        self._carried_prior_pulse = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        if self._pulse_ended_unstopped:
            self._clear_pulse_end()
        if self.hass is not None:
            self.async_write_ha_state()

    def _pulse_direction_failed(self) -> bool:
        """Whether the running pulse's direction frame was cancelled or failed on its way to the bus."""
        written = (
            self._tilt_follows._pulse_written
            if self._tilt_follows is not None
            else self._pulse_written
        )
        return (
            isinstance(written, asyncio.Future)
            and written.done()
            and (written.cancelled() or written.exception() is not None)
        )

    def _apply_tilt_stop(
        self,
        at: float | None = None,
        *,
        record_end: bool = True,
        unstopped: bool = False,
        direction_failed: bool | None = None,
        stop_delivered: bool = False,
    ) -> None:
        """Interpolate and finalize tilt position when tilting stops.

        The pulse's end is recorded (for its own level report) only when a pulse was
        open and its direction frame was not cancelled or failed. ``record_end=False``
        is for an end that leaves no level of its own: a stop that was not delivered,
        or a motor that another command took over. ``unstopped=True`` marks a running
        pulse interrupted locally ahead of a new direction frame (wiped on abort).
        """
        failed = self._pulse_direction_failed() if direction_failed is None else direction_failed
        stopped_at = at if at is not None else time.monotonic()
        arm_pair = (
            record_end
            and not unstopped
            and not failed
            and self._tilt_direction is not None
            and not self._advanced
            and self.scope is None
        )
        pulse = self._tilt_pulse
        if pulse is not None:
            pulse.confirmed = self._move_confirmed
        if pulse is not None and (snapshot := self._unconfirmed_tilt_snapshot()) is not None:
            self._clear_pulse_end()
            # A fallback clock alone cannot prove rotation. Only a delivered
            # STOP can claim one level, regardless of which socket replied first.
            previous = getattr(snapshot, "current_position", None)
            clean_stop = (
                stop_delivered
                and not failed
                and pulse.rejection is None
                and self.actuator_locked is not True
                and pulse.is_committed
            )
            if (
                clean_stop
                and self._advanced
                and self._tilt_start_time is not None
                and previous is not None
                and 0 <= previous <= 100
            ):
                self._pulse_ended_at = stopped_at
                self._pulse_ended_direction = self._tilt_direction
                self._unconfirmed_tilt_end = _UnconfirmedTiltEnd(
                    previous, self._tilt_initial_position, max(0.0, stopped_at - self._tilt_start_time)
                )
            keep_followup = clean_stop and (
                self._unconfirmed_tilt_end is not None
                or self._attr_current_cover_tilt_position is not None
            )
            levels = self._own_pulse_levels(stopped_at)
            self._abort_tilt(cancel_followup=not keep_followup)
            self._await_pulse_level(levels)
            self._apply_unconfirmed_level(pulse.stop_level or snapshot, pre_move=True)
            if pulse.stop_level is not None:
                position = self._attr_current_cover_position
                if position is not None and previous is not None and position != previous:
                    self._apply_stopped_tilt_change(stopped_at, previous, position)
                self._clear_pulse_end()
            if (
                keep_followup
                and self._unconfirmed_tilt_end is None
                and self._attr_current_cover_tilt_position is None
            ):
                self._cancel_tilt_followup(invalidate=True)
            if arm_pair:
                self._arm_stop_pair(stopped_at)
            return
        if record_end and not failed and self._tilt_direction is not None:
            self._pulse_ended_at = stopped_at
            self._pulse_ended_direction = self._tilt_direction
            self._pulse_ended_unstopped = unstopped
        else:
            self._clear_pulse_end()
        # An undelivered STOP on an unknown-angle homing pulse cannot confirm the end stop.
        undelivered_unknown = not record_end and not unstopped and self._tilt_initial_position is None
        if self._tilt_start_time is not None and not undelivered_unknown:
            self._attr_current_cover_tilt_position = self._interpolated_tilt(stopped_at)
            self._carry_overshoot_into_curtain(stopped_at)
        if not failed and self._tilt_direction is not None and not undelivered_unknown:
            self._ran_since_start = True
            self._tilt_assumed_from_end = False
            self._restored_tilt_level = None
        if self._pre_run_dim10_level is None:
            # The level of the pulse this one replaced, reported at an end: it started there.
            self._pre_run_dim10_level = self._last_dim10_level
        self._pulse_levels = self._own_pulse_levels(stopped_at)
        self._pre_run_dim10_level = None
        if self._pulse_levels is not None:
            self._last_dim10_level = None
        # The pulse is over: a direction frame from now on is a keypad press, not its echo.
        self._end_echo_window()
        if arm_pair:
            self._arm_stop_pair(stopped_at)
        self._is_tilting = False
        self._move_confirmed = False
        self._tilt_start_time = None
        direction, self._tilt_direction = self._tilt_direction, None
        self._tilt_semantic_opening = None
        self._tilt_follows = None
        self._pulse_written = None
        if self._tilt_pulse is not None:
            self._tilt_pulse.armed = False
            if unstopped and self._tilt_pulse.is_committed:
                # What this blind saw of the written pulse outlives it (_follow_pulse).
                self._tilt_pulse.committed_prior_direction = direction
                self._carried_prior_pulse = self._tilt_pulse
            elif unstopped and self._tilt_pulse.committed_prior_direction is not None:
                self._carried_prior_pulse = self._tilt_pulse
            elif not unstopped:
                self._carried_prior_pulse = None
        elif not unstopped:
            self._carried_prior_pulse = None
        self._tilt_pulse = None
        self._attr_is_opening = False
        self._attr_is_closing = False

    def _apply_stopped_tilt_change(self, now: float, previous: int, position: int) -> None:
        """Resolve a changed stopped height identically on either side of the STOP callback."""
        opening = position > previous
        if self._level_change_is_own_pulse(now, previous, position):
            if (claim := self._unconfirmed_tilt_end) is not None:
                self._attr_current_cover_tilt_position = self._tilt_after(
                    claim.initial_tilt, claim.elapsed, "open" if opening else "close"
                )
                self._ran_since_start = True
                self._tilt_assumed_from_end = False
        else:
            self._cancel_tilt_followup(invalidate=True)
            self._turn_slats_for_run(now, None, opening, not opening)
            self._ran_since_start = True

    def _level_change_is_own_pulse(self, now: float, previous: int, position: int) -> bool:
        """Whether a level reported without motion frames is the one our own slat pulse left.

        An advanced actuator counts a slat pulse as travel and reports its stopped level
        with the pulse's stop, when the pulse is already settled here: on an F454
        2.0.51 + F401 the stopped level followed each of the ten pulse stops; it went
        0 -> 1 after four opening pulses and 1 -> 0 after four closing ones, and stayed
        0 after one opening and one closing pulse (steps 3 and 4;
        tests/fixtures/traces/discussion_770_f454_f401/README.md:57-68, trace 2). On a
        MyHomeServer1 2.87.13 + K4672M2S it followed each of three pulse stops by
        0.10-0.12 s: 0 -> 1, 1 -> 2 and 2 -> 1 (frames 18, 29 and 40 of
        tests/fixtures/traces/pr_991_myhomeserver1_k4672m2s); on the same gateway +
        F401 (tests/fixtures/traces/pr_991_myhomeserver1_f401) it followed each of
        three pulse stops by 0.07-0.12 s: 0 -> 1, unchanged 1, and 1 -> 0 (the
        75 -> 76 step of #868 was a description only). The slats are where the pulse left them, not a full
        rotation further. Inside the echo window of the pulse's stop, a level that
        moved the way the pulse turned is taken as its own; any other change is still
        an external move (#868), and turns the slats all the way only when no motion
        frame came with it: a keypad pulse that reports its moving level turns them in
        proportion to its motor time (frames 56-58 of the K4672M2S capture; frames
        75-78 of the F401 capture). The claim is
        for one stopped level (handle_event clears it).
        """
        ended, direction = self._pulse_ended_at, self._pulse_ended_direction
        if ended is None or direction is None or now - ended > self._echo_window:
            return False
        if (claim := self._unconfirmed_tilt_end) is not None:
            if previous != claim.height or abs(position - previous) != 1:
                return False
        return (position > previous) == (direction == "open")

    def _confirm_tilt_start(self, now: float) -> None:
        """Anchor once, even if the first direction status arrives after the echo window."""
        self._move_confirmed = True
        self._apply_tilt_moving_state()
        if not self._motor_started.is_set() and self._tilt_follows is None:
            self._tilt_start_time = now
            self._pulse_started()
        self._motor_started.set()
        self._tilt_timing_changed.set()

    def _pulse_started(self) -> None:
        """Hook: the running pulse's motor start (``_tilt_start_time``) is now known."""

    def _pulse_retargeted(self, target_tilt: int) -> None:  # pylint: disable=unused-argument
        """Hook: the running pulse was retargeted in the same physical direction."""

    def _follow_pulse(
        self,
        leader: MyHOMECover,
        direction: str,
        *,
        target_tilt: int | None = None,
        semantic_opening: bool | None = None,
    ) -> None:
        """Follow a scope cover's slat pulse: its frames turn this blind's slats.

        Without this, the scope's direction and stop frames reach the member as
        an ordinary curtain run and nudge its position estimate. The leader
        times the pulse (_pulse_started) and settles it (_apply_tilt_stop).
        """
        self._stop_live_refresh()
        self._cancel_stop_task()
        self._cancel_tilt_followup(invalidate=True, propagate_scope=False)
        # Preserve any committed/protected motor direction before tearing down the
        # member's own pulse so an uncommitted scope failure still sends protective STOP.
        carried = self._carried_prior_pulse
        self._carried_prior_pulse = None
        protection = self._owed_protection()
        prior_direction = protection.prior_direction if protection is not None else None
        committed_prior_direction = (
            protection.prior_direction if protection is not None else None
        )
        if carried is not None and committed_prior_direction is None:
            committed_prior_direction = carried.committed_prior_direction
            if prior_direction is None:
                prior_direction = carried.committed_prior_direction
        relayed_by = protection or carried
        # A pulse that follows a completed pulse keeps that pulse's claim on its stopped
        # level, as the blind's own next pulse does (_begin_run): the level may still come.
        # A running pulse ends here and keeps its claim too, as a reversed pulse does
        # (_async_start_tilt): a gateway that stops the actuator ahead of the leader's
        # direction frame makes it report that pulse's stopped level under this one.
        if self._is_tilting:
            previous = self._tilt_pulse or (
                self._tilt_follows._tilt_pulse if self._tilt_follows is not None else None
            )
            if previous is not None:
                if previous.is_committed:
                    prior_direction = self._tilt_direction
                    committed_prior_direction = self._tilt_direction
                else:
                    prior_direction = previous.prior_direction
                    committed_prior_direction = previous.committed_prior_direction
                relayed_by = previous
            self._run_generation += 1  # the pulse's queued stop must not settle anything now
            self._apply_tilt_stop(time.monotonic(), unstopped=True)
            self._carried_prior_pulse = None
        # None: this blind's angle is unknown; the leader's pulse anchors it only at a slat stop.
        self._tilt_initial_position = self.current_cover_tilt_position
        resolved_target = (
            target_tilt if target_tilt is not None else (100 if direction == "open" else 0)
        )
        self._tilt_target_position = resolved_target
        self._tilt_direction = direction
        if semantic_opening is not None and self._tilt_initial_position is None:
            self._tilt_semantic_opening = semantic_opening
        else:
            self._tilt_semantic_opening = tilt_semantic_opening(
                self._tilt_initial_position,
                resolved_target,
                self._resolved_tilt_geometry(),
            )
        self._tilt_start_time = None
        self._tilt_follows = leader
        # The scope owns the timer, while each follower tracks its own pre-move
        # snapshot, reversal handover, and pre-commit protective obligation.
        if isinstance(source := getattr(leader, "_tilt_pulse", None), _TiltPulse):
            if prior_direction is None:
                prior_direction, relayed_by = source.prior_direction, source
            handover = self._prior_handover(relayed_by or source)
            self._tilt_pulse = dataclasses.replace(
                source,
                pre_move_stops=set(),
                **handover,
                prior_direction=prior_direction,
                committed_prior_direction=committed_prior_direction,
                prior_owner=None,
                forwards_all_dim10=self._gateway_forwards_all_dim10(),
                owner=source,
            )
        self._move_confirmed = False
        self._is_tilting = True
        # The relayed stop status before the direction status belongs to the pulse.
        self._begin_command(direction)
        self._apply_tilt_moving_state()
        self._publish_state()

    async def _async_wait_pulse_stop_written(self, stop_written: Any = None) -> bool:
        """Let a slat pulse's queued stop reach the bus first.

        The queue is FIFO, so a new direction frame could not leave before that
        stop anyway; waiting settles the angle at the stop's real write, and the
        next pulse starts from there instead of from an estimate. Returns False
        when the queued stop timed out, was cancelled, or failed delivery.
        """
        pending = (
            stop_written
            if isinstance(stop_written, asyncio.Future)
            else self._pulse_stop_written
        )
        if pending is None or pending.done():
            return pending is None or (not pending.cancelled() and pending.exception() is None)
        done, _ = await asyncio.wait({pending}, timeout=WRITE_TIMEOUT)
        if not done or pending.cancelled():
            return False
        return pending.exception() is None  # _settle_pulse_on_write reports any delivery failure

    async def _async_wait_pulse_end(self) -> None:
        """Wait until the running slat pulse (and any two-step homing follow-up) finishes."""
        timeout = WRITE_TIMEOUT + MAX_SLAT_TIME + self._echo_window
        for _ in range(3):
            waited = False
            if (task := self._stop_task) is not None and not task.done():
                await asyncio.wait({task}, timeout=timeout)
                waited = True
            await self._async_wait_pulse_stop_written()
            if (followup := self._tilt_followup_task) is not None and not followup.done():
                await asyncio.wait({followup}, timeout=timeout + PRE_MOVE_STOP_SETTLE_DELAY)
                waited = True
            if not waited:
                break

    def _end_pulse_for_takeover(self) -> None:
        """A curtain or level command takes the motor over from a running slat pulse."""
        self._clear_protection()
        self._carried_prior_pulse = None
        self._cancel_tilt_followup(invalidate=True)
        if self._is_tilting:
            self._run_generation += 1  # the pulse's queued stop must not settle anything now
            self._apply_tilt_stop(time.monotonic(), record_end=False)
        # A curtain or level command ends any claim of an earlier pulse.
        self._clear_pulse_end()
        self._clear_stop_pair()

    def _end_curtain_for_takeover(self, now: float) -> None:
        """Settle an in-progress curtain run's position and slat angle when a new command takes over."""
        if (
            not self._advanced
            and not self._is_tilting
            and (self._attr_is_opening or self._attr_is_closing)
            and self._run_started_at is not None
        ):
            self._stop_live_refresh()
            self._ran_since_start = True
            self._start_position = self.current_cover_position if self.current_cover_position is not None else self._start_position
            self._attr_current_cover_position = self._start_position
            self._turn_slats_for_run(now, self._run_started_at, bool(self._attr_is_opening), bool(self._attr_is_closing))
            self._accumulate_position_drift(max(0.0, now - self._run_started_at), bool(self._attr_is_opening))
            self._strategy.on_run_ended(self, "takeover", self._start_position, now)
            self._move_start_time = None
            self._run_started_at = None

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Move the cover tilt to a specific position."""
        if self._calibration:
            self._calibration.interrupt("external_command")
        if COVER_SERVICE_ARG_TILT_POSITION not in kwargs:
            return
        target_tilt = max(
            0, min(100, int(round(float(kwargs[COVER_SERVICE_ARG_TILT_POSITION]))))
        )
        home_if_unknown = bool(kwargs.get("_home_if_unknown", False))
        resolve_close_target = bool(kwargs.get("_resolve_close_target", False))
        if self.is_calibrating:
            raise HomeAssistantError(
                f"{self.entity_id} is being calibrated; try again when it has finished",
                translation_domain=DOMAIN,
                translation_key="cover_busy_calibrating",
                translation_placeholders={"entity_id": str(self.entity_id)},
            )
        self._cancel_tilt_followup(invalidate=True)
        request = self._tilt_request_seq
        async with self._tilt_lock:
            await self._async_wait_pulse_stop_written()
            if request != self._tilt_request_seq:
                return  # a newer target arrived meanwhile and is sent instead
            if resolve_close_target:
                target_tilt = close_tilt_target(
                    self._live_tilt(time.monotonic()),
                    self._resolved_tilt_geometry(),
                )
            await self._async_start_tilt(
                target_tilt,
                home_if_unknown=home_if_unknown,
                request=request,
            )

    def _is_curtain_moving(self) -> bool:
        """Whether the curtain itself is running (not a slat pulse)."""
        return bool(self._attr_is_opening or self._attr_is_closing) and not self._is_tilting

    def _any_tilting(self) -> bool:
        """Whether this cover (or any member of a scope cover) is running a slat pulse."""
        return self._is_tilting

    def _live_tilt(self, now: float) -> int | None:
        """Return the live slat angle at ``now`` (interpolating any running pulse)."""
        return self._interpolated_tilt(now) if self._is_tilting else self.current_cover_tilt_position

    async def _async_start_tilt(
        self,
        target_tilt: int,
        *,
        home_if_unknown: bool = False,
        request: int | None = None,
    ) -> None:
        """Start, retarget or end the slat pulse that brings the slats to ``target_tilt``."""
        was_tilting = self._is_tilting
        if self._is_curtain_moving():
            # The slats already turned with the curtain run, and a pulse would
            # leave the curtain's travel estimate behind: stop the run first.
            raise HomeAssistantError(
                f"{self._display_name} is moving; stop it before tilting the slats",
                translation_domain=DOMAIN,
                translation_key="cover_busy_moving",
                translation_placeholders={"name": self._display_name},
            )
        geom = self._resolved_tilt_geometry()
        curr_tilt = self._live_tilt(time.monotonic())
        # None: the angle is unknown (a fresh blind, or a pulse from an unknown
        # angle still running). As with the curtain position, 0 % and 100 % run
        # a full rotation against the slat stop and anchor the angle there;
        # anything else has no angle to be timed from — except open_cover_tilt
        # on a mid-open geometry (e.g. 180° blind), which homes to closed first.
        start_tilt = curr_tilt
        followup_target: int | None = None
        if curr_tilt is None:
            if 0 < target_tilt < 100:
                if not home_if_unknown:
                    raise ServiceValidationError(
                        f"{self._display_name}: the slat angle is unknown until the slats have been tilted fully open or closed once",
                        translation_domain=DOMAIN,
                        translation_key="cover_tilt_position_unknown",
                        translation_placeholders={"name": self._display_name},
                    )
                home_end = geom.closed_positions[0]
                if self._strategy.tilt_pulse_duration_for(home_end, target_tilt) <= 0:
                    LOGGER.debug(
                        "%s Skipping two-step unknown-tilt open for %s (home=%s -> target=%s): "
                        "step pulse below min_motor_pulse (%.2f s).",
                        self._gateway_handler.log_id,
                        self._full_where,
                        home_end,
                        target_tilt,
                        self._strategy.min_pulse_for(),
                    )
                    return
                followup_target = target_tilt
                target_tilt = home_end
            curr_tilt = 100 - target_tilt  # the far end: a full rotation to the stop
        diff = target_tilt - curr_tilt
        run_duration = self._strategy.tilt_pulse_duration_for(curr_tilt, target_tilt)
        if run_duration <= 0:
            # Nothing to do, or a pulse too short for the motor to answer.
            if self._any_tilting():
                # Already there while the motor still runs: end the pulse here.
                await self.async_stop_cover()
            elif diff != 0:
                nominal = (abs(diff) / 100.0) * self._strategy.slat_time_for()
                LOGGER.debug(
                    "%s Skipping sub-threshold tilt move for %s (%s%% -> %s%%): "
                    "nominal %.3f s < min_motor_pulse %.2f s.",
                    self._gateway_handler.log_id,
                    self._full_where,
                    curr_tilt,
                    target_tilt,
                    nominal,
                    self._strategy.min_pulse_for(),
                )
            return
        # _async_move cancels the running auto-stop only once the new command is
        # on its way, so a failure cannot leave a running pulse without its stop.

        direction = "open" if diff > 0 else "close"
        semantic_opening = tilt_semantic_opening(start_tilt, target_tilt, geom)
        followup_request = request if request is not None else self._tilt_request_seq
        if (
            was_tilting
            and direction == self._tilt_direction
            and self._tilt_follows is None
            and self._pulse_written is not None
            and self._stop_task is not None
            and not self._stop_task.done()
        ):
            # Same direction while the motor still runs (a slider being dragged):
            # move the pulse's stop and send nothing.
            self._cancel_stop_task()
            self._tilt_target_position = target_tilt
            self._tilt_semantic_opening = semantic_opening
            if not self._is_scope_excluded():
                self._apply_tilt_moving_state()
            self._pulse_retargeted(target_tilt)
            self._tilt_duration = self._strategy.tilt_pulse_duration_for(
                self._tilt_initial_position if self._tilt_initial_position is not None else 100 - target_tilt,
                target_tilt,
                enforce_min_pulse=False,
            )
            self._start_pulse_auto_stop(
                self._pulse_written,
                self._run_generation,
                self._motor_started,
                followup_target=followup_target,
                followup_request=followup_request,
            )
            if self.hass is not None:
                self.async_write_ha_state()
            return

        # A re-tap revokes a queued protective STOP. Inherit its obligation
        # in case this next direction also fails before reaching the bus.
        protection = self._owed_protection()
        prior_direction = protection.prior_direction if protection is not None else None
        committed_prior_direction = (
            protection.prior_direction if protection is not None else None
        )
        prior_owner: _TiltPulse | None = None
        relayed_by = protection
        if was_tilting:
            # Until the replacement reaches the wire, we still owe the last
            # committed direction a STOP, even across several queued retaps.
            previous = self._tilt_pulse or (
                self._tilt_follows._tilt_pulse if self._tilt_follows is not None else None
            )
            if previous is not None:
                if previous.is_committed:
                    prior_direction = self._tilt_direction
                    committed_prior_direction = self._tilt_direction
                elif self._tilt_follows is not None and previous.owner is not None:
                    # A point command does not withdraw a queued scope command ahead of it
                    # in the FIFO; absorb that scope command's moving echo once it commits,
                    # while preserving any unconditional committed point direction owed.
                    prior_direction = self._tilt_direction
                    committed_prior_direction = previous.committed_prior_direction
                    prior_owner = previous.owner
                else:
                    prior_direction = previous.prior_direction
                    committed_prior_direction = previous.committed_prior_direction
                    prior_owner = previous.prior_owner
                relayed_by = previous
            # A new pulse while one runs (reversed, or this blind's own under a scope's):
            # the running one ends here, at the angle it reached. Its stopped level comes
            # when the gateway stops the actuator ahead of the new direction frame, while
            # the new pulse is open: it stays that pulse's own and must not end this one.
            self._apply_tilt_stop(time.monotonic(), unstopped=True)
            self._carried_prior_pulse = None
        handover = self._prior_handover(relayed_by) if relayed_by is not None else {}
        self._tilt_initial_position = start_tilt  # None: known again at the slat stop
        self._tilt_target_position = target_tilt
        self._tilt_duration = run_duration
        self._tilt_direction = direction
        self._tilt_semantic_opening = semantic_opening
        self._tilt_start_time = None

        gen_box: list[int] = []
        # The WHO 2 route can change between the preamble and its level.
        # Capture the transmitting gateway's capability at dispatch.
        pulse = self._tilt_pulse = _TiltPulse(
            pre_check=lambda: (
                bool(gen_box)
                and self._run_generation == gen_box[0]
                and self._is_tilting
                and self._tilt_pulse is pulse
                and pulse.armed
            ),
            emits_pre_move_stop=self._gateway_emits_pre_move_stop() is True,
            prior_direction=prior_direction,
            committed_prior_direction=committed_prior_direction,
            echo_window=self._echo_window,
            prior_owner=prior_owner,
            scope=self if self.scope is not None else None,
            forwards_all_dim10=self._gateway_forwards_all_dim10(),
            **handover,
        )
        try:
            written = await self._async_move(direction, is_tilting=True, _gen_out=gen_box)
        except (Exception, asyncio.CancelledError):
            if not gen_box or self._run_generation == gen_box[0]:
                self._abort_tilt()
                if was_tilting or prior_direction is not None:
                    await self._protect_tilt_stop(pulse)
            raise

        if not gen_box or self._run_generation != gen_box[0]:
            return

        # _tilt_start_time stays None (no slat travel counted) until the frame is
        # written: on a busy queue the motor is still idle for a while.
        self._pulse_written = written
        self._start_pulse_auto_stop(
            written,
            gen_box[0],
            self._motor_started,
            followup_target=followup_target,
            followup_request=followup_request,
        )
        if self.hass is not None:
            self.async_write_ha_state()

    def _followup_ready(self, expected_tilt: int, *, allow_unconfirmed: bool = False) -> bool:
        """Return True when tilt reached ``expected_tilt`` (or still awaits 1-point STOP)."""
        return self.current_cover_tilt_position == expected_tilt or (
            allow_unconfirmed and self._unconfirmed_tilt_end is not None
        )

    def _schedule_tilt_followup(
        self,
        target_tilt: int,
        expected_tilt: int,
        request: int,
        *,
        stop_written: Any = None,
    ) -> None:
        """Schedule Step 2 of two-step unknown-tilt homing after Step 1's stop settles."""
        self._cancel_tilt_followup()

        def _can_continue(*, allow_unconfirmed: bool = False) -> bool:
            return (
                request == self._tilt_request_seq
                and not self._unloading
                and not self.is_calibrating
                and not self._is_curtain_moving()
                and not self._is_scope_excluded()
                and self._followup_ready(expected_tilt, allow_unconfirmed=allow_unconfirmed)
            )

        async def _run_followup() -> None:
            try:
                if (
                    not await self._async_wait_pulse_stop_written(stop_written)
                    or self._last_pulse_stop_failed
                ):
                    return
                if not _can_continue(allow_unconfirmed=True):
                    return
                await asyncio.sleep(PRE_MOVE_STOP_SETTLE_DELAY)
                async with self._tilt_lock:
                    if not _can_continue():
                        return
                    await self._async_start_tilt(target_tilt, request=request)
            except HomeAssistantError as err:
                LOGGER.error(
                    "%s Two-step tilt open follow-up aborted for %s: %s",
                    self._gateway_handler.log_id,
                    self._full_where,
                    err,
                )
            except asyncio.CancelledError:
                pass
            finally:
                if self._tilt_followup_task is asyncio.current_task():
                    self._tilt_followup_task = None

        self._tilt_followup_task = asyncio.create_task(_run_followup())

    def _start_pulse_auto_stop(
        self,
        written: Any,
        generation: int,
        motor_started: asyncio.Event,
        *,
        followup_target: int | None = None,
        followup_request: int | None = None,
    ) -> None:
        """Stop the running pulse once it has turned the slats for ``_tilt_duration``."""
        home_end = self._tilt_target_position if followup_target is not None else None
        timing_changed = self._tilt_timing_changed = asyncio.Event()

        async def _auto_stop_tilt() -> None:
            try:
                write_ts: float | None = None
                if isinstance(written, asyncio.Future):
                    # asyncio.wait() only raises CancelledError when *this* task is cancelled
                    # (never when `written` itself is cancelled), so an intentional stop that
                    # both cancels _stop_task and drops the queued tilt frame exits silently.
                    done, _ = await asyncio.wait({written}, timeout=WRITE_TIMEOUT)
                    failure: Exception | None = None
                    if not done:
                        failure = TimeoutError(f"tilt command was not delivered within {WRITE_TIMEOUT:.0f} s")
                    elif written.cancelled():
                        failure = RuntimeError("tilt command was cancelled before reaching the bus")
                    else:
                        try:
                            write_ts = written.result()
                        except Exception as err:  # noqa: BLE001 - delivery failure
                            failure = err
                    if failure is not None:
                        if generation == self._run_generation:
                            pulse = self._tilt_pulse
                            self._abort_tilt()
                            if (
                                pulse is not None
                                and (fallback_dir := pulse.protective_direction()) is not None
                            ):
                                pulse.prior_direction = fallback_dir
                                pulse.prior_owner = None
                                await self._protect_tilt_stop(pulse)
                            elif pulse is not None and pulse.is_committed and not done:
                                # The transport may still complete after the timeout.
                                await self.async_stop_cover()
                        LOGGER.error(
                            "%s Tilt pulse for %s was not delivered: %s", self._gateway_handler.log_id, self._full_where, failure
                        )
                        return
                    write_ts = float(write_ts) if isinstance(write_ts, (int, float)) else None
                if generation != self._run_generation:
                    return
                if self._is_scope_excluded() and not motor_started.is_set():
                    deadline = (
                        write_ts if write_ts is not None else time.monotonic()
                    ) + self._echo_window
                    wait_locked = deadline - time.monotonic()
                    if wait_locked > 0:
                        try:
                            await asyncio.wait_for(motor_started.wait(), wait_locked)
                        except TimeoutError:
                            pass
                    if generation != self._run_generation:
                        return
                    if not motor_started.is_set():
                        self._abort_tilt()
                        return
                # The motor starts well after the write (MOTOR_START_DELAY), and a
                # pulse timed from the write would lose that much slat travel:
                # time it from the direction status (_handle_echo sets the start),
                # else from the write plus the measured delay. Wait for that status
                # no longer than the stop is due without it, or a gateway that never
                # relays it would stretch every short pulse to the echo window.
                if self._tilt_start_time is None or not motor_started.is_set():
                    self._tilt_start_time = (
                        write_ts + MOTOR_START_DELAY if write_ts is not None else time.monotonic()
                    )
                    self._pulse_started()
                # A pre-move snapshot can change the deadline while we wait.
                # A real start remains eligible throughout an extended budget.
                while not motor_started.is_set() and self._tilt_duration > 0:
                    wait = self._tilt_start_time + self._tilt_duration - time.monotonic()
                    if wait <= 0:
                        break
                    timing_changed.clear()
                    try:
                        await asyncio.wait_for(timing_changed.wait(), wait)
                    except TimeoutError:
                        break
                if generation != self._run_generation:
                    return
                anchor = self._tilt_start_time if self._tilt_start_time is not None else time.monotonic()
                remaining = max(0.0, self._tilt_duration - (time.monotonic() - anchor))
                if remaining > 0 and self._tilt_duration > 0:
                    await asyncio.sleep(remaining)
                if generation != self._run_generation:
                    return
                at = (self._tilt_start_time + self._tilt_duration) if self._tilt_start_time is not None else None
                self._in_tilt_auto_stop = True
                try:
                    await self.async_stop_cover(at=at)
                finally:
                    self._in_tilt_auto_stop = False
                stop_written = self._last_stop_written
                if (
                    followup_target is not None
                    and followup_request is not None
                    and followup_request == self._tilt_request_seq
                    and not self._last_pulse_stop_failed
                    and not self._unloading
                    and home_end is not None
                ):
                    self._schedule_tilt_followup(
                        followup_target,
                        home_end,
                        followup_request,
                        stop_written=stop_written,
                    )
                if self.hass is not None:
                    self.async_write_ha_state()
            except HomeAssistantError as err:
                LOGGER.error("%s Auto-stop tilt aborted for %s: %s", self._gateway_handler.log_id, self._full_where, err)
                if generation == self._run_generation and self._is_tilting:
                    self._apply_tilt_stop(record_end=False)
                    self._publish_state()
            except asyncio.CancelledError:
                pass

        self._stop_task = asyncio.create_task(_auto_stop_tilt())

    async def async_open_cover_tilt(self, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        """Open cover tilt."""
        open_pos = self._resolved_tilt_geometry().open_position
        if 0 < open_pos < 100:
            await self.async_set_cover_tilt_position(
                **{COVER_SERVICE_ARG_TILT_POSITION: open_pos, "_home_if_unknown": True}
            )
            return
        await self.async_set_cover_tilt_position(
            **{COVER_SERVICE_ARG_TILT_POSITION: open_pos}
        )

    async def async_close_cover_tilt(self, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        """Close cover tilt."""
        geom = self._resolved_tilt_geometry()
        if len(geom.closed_positions) == 1:
            await self.async_set_cover_tilt_position(
                **{COVER_SERVICE_ARG_TILT_POSITION: geom.closed_positions[0]}
            )
            return
        target = close_tilt_target(self._live_tilt(time.monotonic()), geom)
        await self.async_set_cover_tilt_position(
            **{COVER_SERVICE_ARG_TILT_POSITION: target, "_resolve_close_target": True}
        )

    async def async_toggle_tilt(self, **kwargs: Any) -> None:
        """Toggle cover tilt using resolved geometry (HA 2026.8-2026.12+ parity)."""
        if self.current_cover_tilt_position in self._resolved_tilt_geometry().closed_positions:
            await self.async_open_cover_tilt(**kwargs)
        else:
            await self.async_close_cover_tilt(**kwargs)

    async def async_stop_cover_tilt(self, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        """Stop cover tilt."""
        await self.async_stop_cover(**kwargs)

    @staticmethod
    def _format_where_and_scope(raw_where: Any, message: OWNMessage) -> tuple[str, bool]:
        """Format a frame's full WHERE string and whether it addresses a scope."""
        raw_iface = getattr(message, "interface", None)
        msg_where = (
            ""
            if raw_where is None or raw_where == ""
            else f"{raw_where}{BUS_ROUTING}{raw_iface}"
            if raw_iface
            else str(raw_where)
        )
        is_general = bool(
            getattr(message, "is_general", False)
            or getattr(message, "is_area", False)
            or getattr(message, "is_group", False)
            or str(raw_where) == "0"
            or ZIGBEE_BROADCAST_WHERE_RE.fullmatch(str(raw_where)) is not None
        )
        return msg_where, is_general

    def _is_matching_scope_message(self, message: OWNMessage, target: MyHOMECover) -> bool:
        """Return True when ``message`` addresses ``target``'s exact scope WHERE."""
        msg_where, _ = self._format_where_and_scope(
            effective_message_where(
                message, address_family="zigbee" if self._is_zigbee else None
            ),
            message,
        )
        return bool(msg_where) and msg_where == target._full_where

    def _is_own_point_message(self, message: OWNMessage) -> bool:
        """Return True when ``message`` addresses this cover's own point-to-point WHERE."""
        if (
            self.scope is not None
            or getattr(message, "is_general", False) is True
            or getattr(message, "is_area", False) is True
            or getattr(message, "is_group", False) is True
        ):
            return False
        raw_where = getattr(message, "where", None)
        addr_family = "zigbee" if self._is_zigbee else None
        eff_where = effective_message_where(
            message, address_family=addr_family
        ) or (
            str(raw_where)
            if isinstance(raw_where, (str, int)) and not isinstance(raw_where, bool) and str(raw_where)
            else None
        )
        if eff_where is None:
            return False
        raw_str = str(raw_where) if raw_where is not None else eff_where
        if not raw_str or raw_str == "0" or raw_str.startswith("#"):
            return False
        if ZIGBEE_BROADCAST_WHERE_RE.fullmatch(eff_where) is not None:
            return False
        own_where = str(self._where)
        if own_where.startswith(f"{self._who}-"):
            own_where = own_where[len(f"{self._who}-") :]
        if "#9" in eff_where or "#9" in own_where:
            return (
                eff_where == own_where
                and _normalize_bus_interface(getattr(message, "interface", None))
                == _normalize_bus_interface(self._interface)
            )
        msg_canon = canonical_point_spelling(normalize_where(raw_str) or raw_str)
        own_canon = canonical_point_spelling(normalize_where(own_where) or own_where)
        return (
            msg_canon == own_canon
            and _normalize_bus_interface(getattr(message, "interface", None))
            == _normalize_bus_interface(self._interface)
        )

    def _cover_poll_targets_self(self, sent: Any) -> bool:
        """Return True when a WHO=2 (or general WHO=1 ``*#1*0##`` / ``*#1*0#4#II##``) status query ``sent`` covers this cover."""
        sent_who = getattr(sent, "who", None)
        if sent_who == 1:
            if getattr(sent, "is_status_request", False) is not True:
                return False
            raw_where = expose_message_where(sent)
            if raw_where == "0":
                return True
            base, sep, sent_iface_raw = raw_where.rpartition("#4#")
            if sep and base.strip() == "0":
                sent_iface = _normalize_bus_interface(sent_iface_raw)
                return (
                    sent_iface is not None
                    and sent_iface == _normalize_bus_interface(self._interface)
                )
            return False
        if sent_who != 2 or not (
            getattr(sent, "is_status_request", False) is True
            or getattr(sent, "is_dimension_request", False) is True
        ):
            return False
        if self._is_own_point_message(sent):
            return True
        addr_family = "zigbee" if self._is_zigbee else None
        eff_sent = effective_message_where(sent, address_family=addr_family)
        raw_full = expose_message_where(sent)
        sent_base, sep, sent_iface_str = raw_full.rpartition("#4#")
        sent_where = sent_base if sep else (eff_sent or raw_full)
        sent_iface = _normalize_bus_interface(
            sent_iface_str if sep else getattr(sent, "interface", None)
        )
        is_zb_scope = self._is_zigbee and (
            ZIGBEE_BROADCAST_WHERE_RE.fullmatch(sent_where) is not None
            or parse_zigbee_group_where(sent_where, address_family="zigbee") is not None
        )
        if not (
            is_zb_scope
            or getattr(sent, "is_general", False) is True
            or getattr(sent, "is_area", False) is True
            or getattr(sent, "is_group", False) is True
        ):
            return False
        sent_full = f"{sent_where}{BUS_ROUTING}{sent_iface}" if sent_iface else sent_where
        if self.scope is not None and sent_full == self._full_where:
            return True
        from .cover_scope import CoverScope

        sent_scope = CoverScope.of(sent_where, sent_iface)
        if sent_scope is None:
            return False
        if sent_scope.kind == "group":
            return (
                self._family is not None
                and self._device_id in self._family.keys_moved_by(sent_scope.where, sent_iface)
            )
        return sent_scope.contains(self)

    def _is_from_cover_poll(self, message: Any) -> bool:
        """Return True when ``message`` is a reply to a WHO=2 status/dimension poll or sweep."""
        if (
            getattr(message, "_from_status_request", False) is True
            or getattr(message, "is_status_reply", False) is True
        ):
            return True
        now = time.monotonic()
        gw = self._gateway_handler
        pri_fn = getattr(gw, "_get_primary_gateway", None)
        pri_gw = (
            pri_fn()
            if callable(pri_fn) and getattr(gw, "is_follower", False) is True
            else None
        )
        root = pri_gw if pri_gw is not None else gw
        sec_fn = getattr(root, "_get_secondary_for_who", None)
        stb_fn = getattr(root, "_get_standby_gateway", None)
        candidates: list[Any] = [
            gw,
            pri_gw,
            sec_fn(2) if callable(sec_fn) else None,
            stb_fn() if callable(stb_fn) else None,
            *who1_bus_gateways(gw),
        ]
        seen_ids: set[int] = set()
        for h in candidates:
            if h is None or id(h) in seen_ids:
                continue
            seen_ids.add(id(h))
            if getattr(h, "sweep_active", False) is True:
                return True
            pool = getattr(h, "_command_pool", None)
            for sent in tuple(getattr(pool, "_in_flight_messages", ())):
                if self._cover_poll_targets_self(sent):
                    return True
            for ts, sent in tuple(getattr(pool, "_recent_who2_polls", ())):
                min_ts = self._scope_run_started_at if self._scope_run_started_at is not None else 0.0
                if ts >= min_ts and now - ts <= 1.0 and self._cover_poll_targets_self(sent):
                    return True
        return False

    def _tilt_stop_in_flight(self) -> bool:
        """Include a STOP still inside send(), before it returns the delivery future."""
        leader = self._tilt_follows or self
        generation = getattr(leader, "_pulse_stop_inflight_gen", None)
        return leader._pulse_stop_written is not None or (
            isinstance(generation, int) and generation == getattr(leader, "_run_generation", None)
        )

    def _unconfirmed_tilt_snapshot(self) -> OWNMessage | None:
        """Return provisional feedback only while no motor start has superseded it."""
        pulse = self._tilt_pulse
        if pulse is None or self._move_confirmed:
            return None
        return pulse.snapshot or pulse.rejection

    def _follows_motion_model(self) -> bool:
        """Whether the position comes from a panel ``slat_roll`` model, not from the actuator."""
        return (
            self._motion.model is not None
            and not self._advanced
            and not self._strategy.assumed_state
        )

    def _keeps_model_position(self, level: int, now: float, *, closing: bool = False) -> bool:
        """Whether a stopped ``Dimension 10`` level must leave the model's position alone (#1178).

        The actuator counts its level linearly from its own run time; it knows neither the
        slat phase nor the roll, so 62 was a measured 49 % on the reported shutter. Only
        its ends are physical. At level 0 the slats may still be open on the sill, which
        the actuator cannot tell either: only a closing run proves them closed. A cover
        without a known position keeps nothing: any level is better than none. Neither does
        one whose level changed at rest: it ran while Home Assistant was not listening, and
        that level is all there is to know of it. One that repeats its level at rest did not
        move, even at an end: the actuator's clock can get there before the shutter does.
        """
        if not self._follows_motion_model() or (position := self._motion.sample(now)) is None:
            return False
        last = self._last_dim10_level
        if last is not None and abs(level - last) > DIM10_REST_TOLERANCE:
            return False
        if level == last and not closing and self._motion.anchor is None:
            return True
        if level == 0:
            return not closing and position.height == 0 and position.slats > 0
        return level < 100

    @staticmethod
    def _is_end_level(level: int | None, *, opening: bool) -> bool:
        """Whether a stop's level, if it has one, can be the actuator's own at that end."""
        return level is None or abs(level - (100 if opening else 0)) <= DIM10_REST_TOLERANCE

    def _is_physically_closing(self) -> bool:
        """Whether the motor itself runs down, not only a close nobody confirmed."""
        if self._move_confirmed or not self._has_lock_tracking():
            return bool(self._attr_is_closing)
        return self._motion.anchor is not None and not self._motion.opening

    def _own_pulse_levels(self, at: float) -> tuple[int, float, float] | None:
        """The level before the running slat pulse and the stopped levels the pulse explains.

        The actuator counts the pulse as travel, from that level, in the pulse's direction and
        for no longer than since its write. Its own clock is not shorter than the real travel.
        Any other level is another movement (#868). None: no level to compare with.
        """
        before, pulse = self._pre_run_dim10_level, self._tilt_pulse
        if before is None or pulse is None or not self._follows_motion_model():
            return None
        opening = self._tilt_direction == "open"
        ran = max(0.0, at - (pulse.owner or pulse).committed_at) if pulse.is_committed else 0.0
        own = 100 * ran / self._travel_for(opening)
        return (
            before,
            before - DIM10_REST_TOLERANCE - (0.0 if opening else own),
            before + DIM10_REST_TOLERANCE + (own if opening else 0.0),
        )

    def _await_pulse_level(self, levels: tuple[int, float, float] | None) -> None:
        """A pulse without a motor start may have run all the same: its level may differ."""
        if levels is not None:
            self._last_dim10_level, self._pulse_levels = None, levels

    def _learn_pre_pulse_level(self, level: int | None) -> None:
        """A stopped level during a slat pulse that has none to compare with.

        It is where the pulse starts from, also when the pulse replaced another one whose
        stop is only reported now.
        """
        if self._pre_run_dim10_level is None and self._follows_motion_model():
            self._pre_run_dim10_level = level

    def _level_beyond_own_pulse(self, level: int, now: float) -> bool:
        """Whether a stopped level during our slat pulse came from another movement."""
        levels = self._own_pulse_levels(now)
        return levels is not None and not levels[1] <= level <= levels[2]

    def _adopt_missed_level(self, level: int, before: int | None) -> None:
        """At rest: a movement nobody saw left the cover at ``level``.

        The slats turned the way the level went from ``before`` (None: not known).
        """
        self._confirm_dim10_level(level)
        if not self._calibrating and self._calibration is None:
            self._position_drift_bound = 0.0 if self._level_resets_drift(level) else None
        if before is not None and abs(level - before) > DIM10_REST_TOLERANCE:
            self._turn_slats_for_run(time.monotonic(), None, level > before, level < before)
        self._settle_at_model_position()

    def _adopt_level_before_pulse(self, level: int, before: int) -> None:
        """A written slat pulse has yet to start its motor: another movement came before it.

        Only the height and the angle it starts from change. The motor starts next, so the
        pulse keeps its automatic STOP.
        """
        self._confirm_dim10_level(level)
        self._last_dim10_level, self._pre_run_dim10_level = None, level
        self._attr_current_cover_position = self._start_position = level
        self._attr_is_closed = level == 0
        self._position_drift_bound = None
        self._tilt_initial_position = 100 if level > before else 0
        self._attr_current_cover_tilt_position = self._tilt_initial_position

    def _settle_rest_level(self, level: int) -> None:
        """The level at rest after a command that never ran: one that changed is adopted."""
        before = self._last_dim10_level
        if (
            before is None
            or not self._follows_motion_model()
            or abs(level - before) <= DIM10_REST_TOLERANCE
        ):
            self._note_dim10_level(level)
            return
        self._adopt_missed_level(level, before)
        self._publish_state()

    def _note_dim10_level(self, level: int) -> None:
        """Remember the level the actuator reports where the model rests.

        A known one stays: jitter must not creep, and a different level has to be found
        by the next report at rest. The first one after a slat pulse is adopted instead
        when that pulse does not explain it, and so is the first one after a curtain run
        whose stop may have been missed.
        """
        if self._last_dim10_level is None and self._follows_motion_model():
            pulse, self._pulse_levels = self._pulse_levels, None
            if pulse is not None:
                self._clear_pulse_end()  # a pulse's claim is for one stopped level
                if not pulse[1] <= level <= pulse[2]:
                    # More than the slat pulse that just ended can have moved it.
                    self._cancel_tilt_followup(invalidate=True)
                    self._adopt_missed_level(level, pulse[0])
                    return
            elif self._run_had_gap:
                self._adopt_missed_level(level, None)
                return
            self._last_dim10_level = level

    def _who2_event_session(self) -> tuple[Any, Any]:
        """The gateway that relays this cover's frames and how often its event session opened."""
        gateway = self._gateway_handler
        target = getattr(gateway, "_who2_target", None)
        source = target() if callable(target) else gateway
        return source, getattr(source, "event_connections", None)

    def _note_run_stop_seen(self) -> None:
        """A stop has been relayed: the run's own, unless the event session was down meanwhile."""
        if self._run_session is not None:
            self._run_had_gap = self._run_session != self._who2_event_session()
            self._run_session = None

    def _confirm_dim10_level(self, level: int) -> None:
        """Take the model's position from the actuator's level."""
        self._motion.confirm(level)
        self._last_dim10_level = level
        self._pre_run_dim10_level = self._pulse_levels = None
        self._run_session, self._run_had_gap = None, False

    def _forget_dim10_level(self) -> None:
        """No level goes with the model's position any more."""
        self._last_dim10_level = self._pre_run_dim10_level = self._pulse_levels = None
        self._run_session, self._run_had_gap = None, False

    def _return_to_pre_run_level(self) -> None:
        """The command never moved the motor: its level from before still stands."""
        if self._last_dim10_level is None:
            self._last_dim10_level = self._pre_run_dim10_level
        self._pre_run_dim10_level = None

    def _level_resets_drift(self, level: int) -> bool:
        """Whether an adopted level ends the drift: on a model's cover only a physical end does."""
        return self._motion.model is None or level in (0, 100)

    def _stop_motion_model(self, at: float) -> None:
        """End the model's run under an unconfirmed command once the motor is proven stopped."""
        if self._motion.model is None or self._motion.anchor is None:
            return
        if self._motion.pending is not None:
            self._motion.stop(at)  # the earlier run, which the command was to replace
        else:
            # The clock of the command itself, started at its write: the motor never moved.
            self._motion.anchor = None
        self._settle_at_model_position()

    def _resume_earlier_run(self, anchor: float) -> None:
        """Go on with the run an aborted command was to replace, up to its own end."""
        position = self._motion.position
        self._motion.abort()
        self._attr_is_opening = opening = self._motion.opening
        self._attr_is_closing = not opening
        self._attr_is_closed = False
        self._move_confirmed = True  # its own stop must freeze it
        # Where it was at its anchor, from which both the clock and the settle count.
        self._start_position = round(position.height * 100) if position is not None else None
        session = self._run_session
        self._anchor_run(anchor)
        self._run_session = session
        self._arm_wall_settle(opening)

    def _settle_at_model_position(self) -> None:
        """Show the cover at rest where the motion model has it."""
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._attr_current_cover_position = self._start_position = self.current_cover_position
        self._attr_is_closed = self._closed_for_current_position()

    def _apply_unconfirmed_model_level(
        self, message: OWNMessage, level: int, *, closing: bool
    ) -> None:
        """Reconcile a panel cover's height with the level of a command that was not executed."""
        if getattr(message, "is_opening", False) or getattr(message, "is_closing", False):
            return  # The level an earlier run, still in progress, started from.
        now = time.monotonic()
        if self._keeps_model_position(level, now, closing=closing):
            self._note_dim10_level(level)
            self._settle_at_model_position()
        else:
            before, pulse = self._last_dim10_level, self._pulse_levels
            if before is None:
                if pulse is not None:
                    if not pulse[1] <= level <= pulse[2]:
                        self._cancel_tilt_followup(invalidate=True)
                        before = pulse[0]
                elif level in (0, 100) and (position := self._motion.sample(now)) is not None:
                    # Without a reference level, only a physical end is on the model's scale.
                    height = round(position.height * 100)
                    if abs(level - height) > DIM10_REST_TOLERANCE:
                        self._cancel_tilt_followup(invalidate=True)
                        before = height
            self._adopt_missed_level(level, before)
        self._clear_pulse_end()  # A pulse claims only one stopped level, even at an end.

    def _apply_unconfirmed_level(
        self, message: OWNMessage, *, pre_move: bool = False, closing: bool = False
    ) -> None:
        """Reconcile a stopped height without inferring any slat motion.

        ``closing``: the refused command was to replace a closing run, which this level ended.
        """
        if pre_move and not self._advanced and automation_dim10_info(message) != 14:
            # Timed covers deliberately use a different height scale (#1043).
            return
        position = getattr(message, "current_position", None)
        if position is not None and 0 <= position <= 100:
            self._restored_tilt_level = None
            if self._follows_motion_model():
                self._apply_unconfirmed_model_level(message, position, closing=closing)
                return
            if not self._strategy.assumed_state:
                self._attr_current_cover_position = position
                if not self._advanced:
                    self._start_position = position
                    if not self._calibrating:
                        self._position_drift_bound = 0.0
            closed = getattr(message, "is_closed", None)
            self._attr_is_closed = bool(closed) if closed is not None else position == 0
        elif self._advanced and (position is not None or getattr(message, "is_position_unknown", False) is True):
            self._attr_current_cover_position = None
            self._restored_tilt_level = None
            self._attr_is_closed = None

    def _tilt_preamble_active(self, now: float) -> bool:
        """A translated STOP belongs only to this pulse, before its own STOP is due."""
        leader = self._tilt_follows or self
        return (
            self._tilt_pulse is not None
            and self._tilt_pulse.preamble
            and self.scope is None
            and leader._stop_task is not None
            and (self._tilt_start_time is None or now < self._tilt_start_time + leader._tilt_duration)
        )

    def _rebase_restored_tilt(self, position: int | None, restored_level: int | None) -> None:
        """Reconcile offline travel before the first live pulse starts."""
        if (
            self._advanced and self._slat_tilt
            and self._attr_current_cover_position is None
            and restored_level is not None and position is not None and position != restored_level
            and not self._move_confirmed and not self._motor_started.is_set()
        ):
            rebased = 100 if position > restored_level else 0
            self._tilt_initial_position = self._attr_current_cover_tilt_position = rebased
            self._tilt_assumed_from_end = False
            self._ran_since_start = True
            # The direction is already queued. Even zero distance needs STOP.
            target = self._tilt_target_position
            self._tilt_duration = (
                self._strategy.tilt_pulse_duration_for(rebased, target, enforce_min_pulse=False)
                if target is not None and (target - rebased) * self._tilt_step() > 0
                else 0.0
            )
            if target is not None and self._tilt_duration > 0:
                self._tilt_semantic_opening = tilt_semantic_opening(rebased, target, self._resolved_tilt_geometry())
                self._apply_tilt_moving_state()
            self._tilt_timing_changed.set()

    def _consume_tilt_snapshot(
        self, message: OWNMessage, now: float, position: int | None, from_poll: bool
    ) -> bool:
        """Match one stopped level to a pulse, even after a plain direction echo."""
        if self._tilt_follows is not None and not self._advanced:
            # A timed member relies on its scope's pulse timer (#1043).
            return not self._move_confirmed and self._handle_echo(message, now)
        pulse = self._tilt_pulse
        if pulse is None:
            return False
        if (self._tilt_follows or self)._stop_task is None:
            if (
                from_poll
                or not self._advanced
                or self._move_confirmed
                or not pulse.is_sent
                or not pulse.preamble
                or pulse.snapshot is not None
                or not is_in_echo_window(self._echo_until, now)
            ):
                return False
            # A STOP is already queued behind this written pulse, whose own pre-move
            # sequence is still being relayed: the motor has yet to start.
            pulse.snapshot = message
            self._rebase_restored_tilt(position, self._restored_tilt_level)
            self._apply_unconfirmed_level(message)
            return True
        if from_poll:
            # A poll cannot claim the preamble or prove the pulse ended.
            return True
        if not pulse.is_sent:
            return False
        prior = pulse.snapshot
        if prior is not None and (
            self._move_confirmed or getattr(prior, "current_position", None) != position
        ):
            # A second stopped report after motion started (even at the same
            # height or 255), or two distinct pre-move heights, ends the pulse.
            self._cancel_stop_task()
            self._run_generation += 1
            if self._move_confirmed:
                self._apply_tilt_stop(now)
                if self._stop_pair_until is not None:
                    # Its *2*0*WHERE## companion ends the pair.
                    self._arm_stop_pair(now, ("dim10",))
            else:
                levels = self._own_pulse_levels(now)
                self._withdraw_tilt()
                self._await_pulse_level(levels)
            self._apply_unconfirmed_level(message)
            return True
        if self._tilt_preamble_active(now) or (
            not self._move_confirmed
            and is_in_echo_window(self._echo_until, now)
            and (not self._advanced or position == self._attr_current_cover_position)
        ):
            pulse.snapshot = message
            self._learn_pre_pulse_level(position)
            if self._advanced:
                if not self._move_confirmed:
                    self._rebase_restored_tilt(position, self._restored_tilt_level)
                    self._apply_unconfirmed_level(message)
                elif position is not None and not self._strategy.assumed_state:
                    self._attr_current_cover_position = position
            return True
        return False

    def _is_revoked_unsent_pulse(self) -> bool:
        """Return True when the active tilt pulse was disarmed before ever reaching the bus."""
        pulse = self._tilt_pulse
        return pulse is not None and not pulse.is_sent and not pulse.is_armed

    def _is_prior_direction(self, pulse: _TiltPulse, direction: str) -> bool:
        """Whether a moving status can be the written predecessor's own, relayed late.

        A replacement in the same direction claims it itself, unless it was revoked unsent.
        """
        pulse.adopt_prior_owner()
        half_relayed = self._advanced and not pulse.prior_plain_seen and (
            pulse.prior_dim10_seen or pulse.prior_plain_first
        )
        return pulse.protective_direction() == direction and (
            direction != self._tilt_direction
            or (self._is_revoked_unsent_pulse() and (half_relayed or not pulse.prior_confirmed))
        )

    def _note_moving_half(self, direction: str, *, dim10: bool) -> None:
        """Remember which half of the running direction's moving pair was relayed.

        It outlives the pulse: the other half can arrive once a replacement is queued or revoked.
        While a replacement in the same direction is only queued, the pair is its predecessor's.
        """
        pulse = self._tilt_pulse
        if pulse is None or direction != self._tilt_direction:
            return
        if pulse.is_sent:
            pulse.moving_dim10_seen |= dim10
            pulse.moving_plain_seen |= not dim10
        elif pulse.is_armed and pulse.protective_direction() == direction:
            pulse.prior_dim10_seen |= dim10
            pulse.prior_plain_seen |= not dim10

    def _claim_prior_pre_move(
        self, message: OWNMessage, now: float, *, own_point: bool, from_cover_poll: bool = False
    ) -> bool:
        """Attribute a frame of the pre-move STOP a written, since replaced, direction still owes.

        The gateway stops an actuator ahead of the direction it writes: ``*2*1000#0*WHERE##``, a
        stopped level, ``*2*1000#<direction>*WHERE##`` and one plain ``*2*0*WHERE##``. On a busy
        bus that burst arrives when the next pulse is already queued, revoked or withdrawn. The
        motor starts right after it, so it settles neither the run nor the protective STOP.

        Returns True when the frame is consumed: the replacement no longer waits for frames of
        its own. The opposite direction's translation is a keypad, which takes the motor over.
        """
        pulse = self._tilt_pulse
        if pulse is not None and pulse.is_sent:
            return False
        revoked = pulse is None or not pulse.is_armed
        if (pulse := pulse or self._owed_protection()) is None:
            return False
        pulse.adopt_prior_owner()
        if (prior := pulse.protective_direction()) is None:
            return False
        what = getattr(message, "effective_what", None)
        is_translation = getattr(message, "is_translation", None) is True
        if revoked and is_translation and what in ((2, 12, 14) if prior == "open" else (1, 11, 13)):
            # Whatever the predecessor relayed so far, this is not its own.
            self._clear_protection()
            self._yield_tilt_to_external(now)
            self._run_generation += 1
            self._publish_state()
            return False
        if (
            not pulse.prior_emits_pre_move_stop
            or pulse.prior_confirmed
            or pulse.prior_dim10_seen
            or pulse.prior_plain_seen
            or pulse.prior_scope_plain_seen
            or now >= pulse.handover_until
        ):
            return False
        if not own_point:
            scope = pulse.prior_scope
            if scope is None or not self._is_matching_scope_message(message, scope):
                return False
        if getattr(message, "dimension", None) == 10:
            if from_cover_poll or getattr(message, "state", None) != 10 or (
                automation_dim10_info(message) in (12, 13, 14)
            ):
                return False
            if not revoked:
                # The queued reversal handles this level itself (it may withdraw).
                pulse.prior_preamble = pulse.prior_pre_move_level = True
                return False
            if not pulse.prior_preamble or pulse.prior_pre_move_level:
                return False
            pulse.prior_pre_move_level = True
            self._rebase_restored_tilt(getattr(message, "current_position", None), self._restored_tilt_level)
            self._apply_unconfirmed_level(message, pre_move=True)
            return True
        if is_translation:
            if what in (0, 10) or what == (1 if prior == "open" else 2):
                pulse.prior_preamble = True
                return revoked
            return False
        if what not in (0, 10) or not pulse.prior_preamble or own_point in pulse.prior_pre_move_stops:
            return False
        pulse.prior_pre_move_stops.add(own_point)
        return revoked

    def _release_member_protection(self) -> None:
        """Hook: an external scope frame drives the members of this scope cover now."""

    def _yield_tilt_to_external(self, now: float) -> None:
        """End the running slat pulse: a frame that is not ours took the motor over."""
        self._cancel_tilt_followup(invalidate=True)
        if self._is_tilting:
            self._cancel_stop_task()
            self._release_member_protection()
            self._run_generation += 1
            self._apply_tilt_stop(now, record_end=False)  # taken over: the next level is not this pulse's

    def _handle_echo(self, message: OWNMessage, now: float) -> bool:
        """Consume frames the gateway relays for our own in-flight command.

        Returns True when the frame was an echo and needs no further handling.
        """
        # A queued STOP can outlive the direction echo window. Its own
        # translation/plain echo must not discard a pending native level.
        if (
            self._advanced and self._unconfirmed_tilt_snapshot() is not None
            and self._tilt_stop_in_flight() and self._is_own_point_message(message)
            and not getattr(message, "is_opening", False) and not getattr(message, "is_closing", False)
        ):
            return True
        # Slat pulses rely on their auto-stop on every cover, advanced or not.
        if (
            (self._advanced and not self._is_tilting)
            or not (self._tilt_preamble_active(now) or self._in_echo_window(now))
            or self._pending_cmd is None
        ):
            return False
        if self.actuator_locked is True and self._is_from_cover_poll(message):
            return False
        is_opening = bool(getattr(message, "is_opening", False))
        is_closing = bool(getattr(message, "is_closing", False))
        is_stop = not is_opening and not is_closing
        if self._pending_cmd in ("open", "close"):
            if self._is_revoked_unsent_pulse():
                return False
            if (
                self.scope is None
                and not self._following_scope
                and self._tilt_follows is None
                and not self._is_own_point_message(message)
            ):
                if is_stop:
                    # An area/group STOP supersedes the pending direction.
                    # Its point confirmation must not echo the old command.
                    self._end_echo_window()
                return False
            matches = (is_opening and self._pending_cmd == "open") or (
                is_closing and self._pending_cmd == "close"
            )
            if matches:
                self._move_confirmed = True
                self._actuation_unconfirmed = False
                if self.actuator_locked is True:
                    self._clear_actuator_lock()
                # The relayed direction status marks the real motor start.
                if self._is_tilting:
                    self._confirm_tilt_start(now)
                else:
                    self._attr_is_opening = self._pending_cmd == "open"
                    self._attr_is_closing = self._pending_cmd == "close"
                    self._attr_is_closed = False
                    self._anchor_run(now)
                    self._motor_started.set()
                self._end_echo_window()
                LOGGER.debug("%s Motor start echo for %s; clock anchored.", self._gateway_handler.log_id, self._full_where)
                return True
            if is_stop:
                # Gateway relays a stop status before or shortly after our direction frame,
                # before the motor starts: an echo, not a keypad stop — unless no motor-start
                # frame ever follows inside ECHO_WINDOW (#959).
                is_translation = getattr(message, "is_translation", None) is True
                if (
                    is_translation
                    and self._tilt_pulse is not None
                    and self._tilt_pulse.emits_pre_move_stop
                    and (
                        self._is_own_point_message(message)
                        or self._tilt_follows is not None
                        or self._is_matching_scope_message(message, self)
                    )
                    and self._tilt_pulse.is_sent
                ):
                    self._tilt_pulse.preamble = True
                if not is_translation:
                    if self._tilt_pulse is not None and self._tilt_pulse.preamble:
                        self._tilt_pulse.pre_move_stops.add(self._is_own_point_message(message))
                    self._clear_relay_hold()
                    if (
                        not self._is_tilting
                        and self._motion.anchor is not None
                        and (pending := self._motion.pending) is not None
                        and self._is_own_point_message(message)
                    ):
                        # Our command may still wait for the bus: whoever sent this stop, it
                        # ended the run that the command is to replace.
                        self._motion.stop(now)
                        self._motion.prepare(pending)
                        # The level may follow the plain STOP. Keep it if the replacement fails.
                        self._echo_awaiting_run_level = (
                            self._follows_motion_model()
                            and self._motion.position is not None
                            and not self._run_had_gap
                        )
                        self._attr_current_cover_position = self._start_position = (
                            self.current_cover_position
                        )
                    if (
                        not self._is_tilting
                        and not self._calibrating
                        and not self._motor_started.is_set()
                    ):
                        self._echo_stop_at = now
                        raw_pos = getattr(message, "current_position", None)
                        if (
                            isinstance(raw_pos, int)
                            and not isinstance(raw_pos, bool)
                            and 0 <= raw_pos <= 100
                            and getattr(message, "is_position_unknown", False) is not True
                        ):
                            self._echo_stop_position = raw_pos
                            if self._echo_awaiting_run_level and self._is_own_point_message(message):
                                self._echo_awaiting_run_level = False
                                # An end can confirm the height on the next report.
                                if 0 < raw_pos < 100 and self._pre_run_dim10_level is None:
                                    self._pre_run_dim10_level = raw_pos
                        self._arm_echo_stop_timer(now)
                LOGGER.debug("%s Ignoring stop echo for %s.", self._gateway_handler.log_id, self._full_where)
                return True
            # Opposite direction inside the window: somebody else took over.
            self._end_echo_window()
            return False
        # Pending stop command:
        raw_where = getattr(message, "where", None)
        msg_where, is_general = self._format_where_and_scope(
            effective_message_where(
                message, address_family="zigbee" if self._is_zigbee else None
            )
            or raw_where,
            message,
        )
        is_translation = getattr(message, "is_translation", None) is True
        ctx = self._pending_stop_context
        matches_own_stop = is_stop and (
            not is_general or (self.scope is not None and msg_where == self._full_where)
        )
        matches_scope_stop = (
            is_stop and ctx is not None and bool(msg_where) and msg_where == ctx.get("scope_where")
        )
        if is_translation and (matches_own_stop or matches_scope_stop):
            if self._stop_translation_seen:
                # A second *2*1000#0* inside the stop echo window is the pre-direction
                # translation of a new bus command; close the window before its *2*0* arrives.
                self._end_echo_window()
                return True
            self._stop_translation_seen = True
            if not self._motor_started.is_set() and not self._is_tilting:
                if (
                    (self._attr_is_opening or self._attr_is_closing)
                    and not self._move_confirmed
                    and self._has_lock_tracking()
                ):
                    self._settle_unconfirmed_stop(now)
                else:
                    self._freeze_position(now + MOTOR_STOP_DELAY)
                    self._motor_started.set()
            self._last_stop_at = now
            self._stopped_event.set()
            return True
        if matches_own_stop:
            if self._is_own_point_message(message):
                self._clear_protection()  # the motor itself reports that it has stopped
            self._clear_relay_hold()
            if not self._motor_started.is_set():
                if (
                    (self._attr_is_opening or self._attr_is_closing)
                    and not self._move_confirmed
                    and self._has_lock_tracking()
                ):
                    self._settle_unconfirmed_stop(now)
                else:
                    self._freeze_position(now)
                    self._motor_started.set()
            self._end_echo_window()
            if not self._advanced and self.scope is None and self._is_own_point_message(message):
                self._arm_stop_pair(now, (self._stop_frame_kind(message),))
            self._auto_stop_duration = None
            self._last_stop_at = now
            self._stopped_event.set()
            if self._motion.model is not None:
                self._freeze_position(now)
            elif ctx and ctx.get("run_started_at") is not None:
                # run_start_position is None for a run from an unknown position.
                self._strategy.reanchor_on_stop_echo(self, ctx, now)
            return True
        if matches_scope_stop:
            # Relayed scope stop (*2*0*<scope>##) on a member halted by that scope's
            # async_stop_cover(): freeze provisionally if write completion has not run
            # yet, and keep the stop echo window open so a subsequent per-actuator
            # *2*0*<member>## still re-anchors to the actuator's own stop time (#770).
            self._clear_relay_hold()
            if not self._motor_started.is_set():
                if (
                    (self._attr_is_opening or self._attr_is_closing)
                    and not self._move_confirmed
                    and self._has_lock_tracking()
                ):
                    self._settle_unconfirmed_stop(now)
                else:
                    stopped_at = now + MOTOR_STOP_DELAY
                    self._freeze_position(stopped_at)
                    self._motor_started.set()
            self._last_stop_at = now
            self._stopped_event.set()
            return True
        probing_direction = ctx.get("probing_direction") if ctx is not None else None
        matches_open = is_opening and (
            self._attr_is_opening or probing_direction == "open"
        )
        matches_close = is_closing and (
            self._attr_is_closing or probing_direction == "close"
        )
        matches_same_target = (
            self._is_own_point_message(message)
            or (self.scope is not None and msg_where == self._full_where)
            or (ctx is not None and bool(msg_where) and msg_where == ctx.get("scope_where"))
        )
        if (
            not is_translation
            and not is_stop
            and not self._is_tilting
            and not self._motor_started.is_set()
            and matches_same_target
            and (matches_open or matches_close)
        ):
            # A delayed motor-start echo, duplicate same-direction moving frame, or
            # in-flight *#2*WHERE## probe reply arrived after stop_cover() was queued
            # (before the stop reached the bus), confirming the run we are stopping
            # actually moved. Keep the stop echo window open so the pending stop freezes
            # the real elapsed travel instead of rolling back or sticking is_opening/closing.
            was_confirmed = self._move_confirmed
            self._move_confirmed = True
            if not (self._attr_is_opening or self._attr_is_closing):
                self._attr_is_opening = matches_open
                self._attr_is_closing = matches_close
                self._attr_is_closed = False
            if not was_confirmed and self._should_anchor_confirmed_move():
                self._anchor_run(self._confirmed_move_anchor(now))
                if ctx is not None:
                    ctx["is_opening"] = bool(self._attr_is_opening)
                    ctx["is_closing"] = bool(self._attr_is_closing)
                    ctx["lead"] = self._run_lead
                    ctx["run_started_at"] = self._run_started_at
                    if self._run_start_tilt is not None:
                        ctx["run_start_tilt"] = self._run_start_tilt
            return True
        # Opposite or external command during stop echo window: end window and handle externally.
        self._end_echo_window()
        return False

    @callback
    def handle_event(self, message: OWNMessage) -> None:
        """Handle an event message.

        When a frame auto-promotes the cover mid-move (`promoted=True`) while
        reporting the opposite direction from a stale pre-promotion estimate,
        `if not promoted:` preserves `_run_generation` so Home Assistant's
        in-flight target hand-off wins and reverses/retargets the shutter;
        subsequent reversals after promotion increment `_run_generation` as an
        external takeover.
        """
        # Even a collective query gets a separate DIM 10 reply per point. Reject
        # misaddressed reports before calibration, lock, echo or motion handling.
        dimension = getattr(message, "dimension", getattr(message, "_dimension", None))
        own_point = self._is_own_point_message(message)
        if dimension == 10 and not own_point:
            return
        # The panel's legacy relay can synthesize a direction from a command
        # translation. With WHO 14 tracking this is not proof of physical motion:
        # the upstream echo/probe path must decide whether the actuator moved.
        if getattr(message, "translated", False) is True and self._has_lock_tracking():
            # The panel's measurement still reads it: its run starts on it when no status follows (#1054).
            if self._calibration is not None:
                self._calibration.on_event(message)
            return
        if not own_point and self._is_scope_excluded():
            if getattr(message, "is_translation", None) is not True:
                scope_opening = bool(getattr(message, "is_opening", False))
                scope_closing = bool(getattr(message, "is_closing", False))
                if scope_opening or scope_closing:
                    self._note_scope_run_for_unconfirmed(time.monotonic(), scope_opening)
                elif getattr(message, "_what", getattr(message, "what", None)) in (
                    0,
                    10,
                    "0",
                    "10",
                ):
                    # A scope STOP (e.g. *2*0*6##) can trigger an immediate *2*0*W## reply
                    # from a locked actuator; disarm the window so that reply never unlocks.
                    self._clear_scope_run_window()
            elif getattr(message, "effective_what", None) in (0, 10):
                self._clear_scope_run_window()
            return

        is_translation = getattr(message, "is_translation", None) is True
        if is_translation:
            if self._scope_run_active_until is not None:
                self._clear_scope_run_window()
            effective_what = getattr(message, "effective_what", None)
            if self._claim_prior_pre_move(message, time.monotonic(), own_point=own_point):
                return
            if effective_what in (0, 10):
                now = time.monotonic()
                if self._consume_stop_pair_translation(now):
                    self._last_stop_at = now
                    self._stopped_event.set()
                    return
            self._clear_stop_pair()
            if effective_what not in (0, 10):
                if self._unconfirmed_tilt_end is not None:
                    self._clear_pulse_end()
                if self._pending_cmd == "stop" and effective_what in (1, 2, 11, 12, 13, 14):
                    self._end_echo_window()
                return
            if self._advanced and not self._is_tilting:
                return

        if dimension == 11:
            if own_point:
                self._clear_protection()
                self._invalidate_scope_tilt_followups()
            # Dimension 11 is absolute shutter position (Go to level).
            # Handles both command writes (*#2*WHERE*#11#001*LEVEL##) and
            # event-session reflections (*#2*WHERE*#11#001#1*LEVEL##).
            # The motor needs time to get there and a keypad can stop it midway,
            # so the frame never changes state: the position comes from the
            # actuator's own DIM 10 / status reports.
            if self._is_own_point_message(message) and (
                self._is_tilting
                or self._pulse_ended_at is not None
                or self._tilt_followup_task is not None
            ):
                # A level command takes the motor over from a slat pulse, as our own does
                # (async_set_cover_position): the pulse's auto-stop must not stop that run,
                # and the level that follows is the run's, not the pulse's.
                self._cancel_stop_task()
                self._end_pulse_for_takeover()
                self._publish_state()
            return

        # Ignore status queries/requests (e.g. *#2*...##) - they are polls, not state transitions
        if getattr(message, "_family", None) == "REQUEST" or getattr(message, "_message_type", None) == "STATUS_REQUEST":
            return

        # shutterLevel 255 means "unknown position", never a level. OWNd releases
        # after 2.0.0b8 report it as is_position_unknown; older ones pass 255 through.
        position = getattr(message, "current_position", None)
        position_unknown = getattr(message, "is_position_unknown", False) is True or (
            isinstance(position, int) and not 0 <= position <= 100
        )
        if position_unknown:
            position = None

        is_opening = bool(getattr(message, "is_opening", False))
        is_closing = bool(getattr(message, "is_closing", False))

        # Ignore frames with no what and no movement/position (e.g. unknown queries)
        if (
            getattr(message, "_what", None) is None
            and position is None
            and not position_unknown
            and not is_opening
            and not is_closing
        ):
            return

        calibration_session = self._calibration
        if calibration_session:
            calibration_session.on_event(message)

        # Ignore general commands (WHERE=0) and groups/areas during active calibration
        if self._calibrating and (
            getattr(message, "is_general", False)
            or getattr(message, "is_area", False) is True
            or getattr(message, "is_group", False) is True
            or str(getattr(message, "where", "")) == "0"
        ):
            LOGGER.debug("%s Ignoring general frame during calibration of %s: %s", self._gateway_handler.log_id, self._full_where, message)
            return

        # Record frame to recent calibration trace if calibration is active on this gateway
        if self._calibrating or self.calibration_hub.is_calibrating:
            trace_where = (
                effective_message_where(
                    message,
                    address_family="zigbee" if self._is_zigbee else None,
                )
                or getattr(message, "where", getattr(message, "_where", self._full_where))
            )
            _record_calibration_frame(
                self._gateway_handler,
                direction="rx",
                raw=str(getattr(message, "raw", getattr(message, "_raw", str(message)))),
                who=getattr(message, "who", getattr(message, "_who", 2)),
                where=trace_where,
                what=getattr(message, "what", getattr(message, "_what", None)),
                entity_id=self.entity_id,
            )

        # Physical shutters only report Dimension 10 on their own point-to-point WHERE,
        # never on a general, area, or group scope address (which relay_general /
        # relay_scope fan out to every member).
        promoted = False
        if own_point and (position is not None or position_unknown):
            self._dim10_seen = True
        if own_point and position is not None:
            self._live_position_seen = True
            self._bus_state_complete = True
            if (not self._advanced and self._allow_auto_advanced and not self._calibrating
                    and calibration_session is None and self._active_cover_profile is None
                    and self._pending_profile is None
                    and _can_auto_promote_advanced({}, self.native_cover_fallback(), None)
                    and (self._profile_store is None
                         or not _has_panel_cover_settings(self._profile_store, self.unique_id))):
                self._promote_to_native_strategy(reported_position=position)
                promoted = True
        elif (
            own_point
            and not is_translation
            and not self._advanced
            and not self._allow_auto_advanced
            and (
                is_opening
                or is_closing
                or position_unknown
                or getattr(message, "_what", getattr(message, "what", None)) in (0, 10, "0", "10")
            )
        ):
            self._bus_state_complete = True

        LOGGER.debug(
            "%s %s",
            self._gateway_handler.log_id,
            getattr(message, "human_readable_log", str(message)),
        )
        # A command translation standing for a missing status is dated when it arrived.
        now = time.monotonic() - event_age(message)
        moving = bool(is_opening or is_closing)
        if moving:
            self._clear_stop_pair()
            if self._unconfirmed_tilt_end is not None:
                self._clear_pulse_end()
        else:
            self._note_run_stop_seen()
        from_cover_poll = False
        if own_point and not is_translation:
            from_cover_poll = self._is_from_cover_poll(message)
            dim10_info = automation_dim10_info(message)
            if self._unconfirmed_tilt_end is not None and dim10_info == 14:
                self._cancel_tilt_followup(invalidate=True)
                self._clear_pulse_end()
                self._apply_unconfirmed_level(message)
                self._finish_handle_event(promoted)
                return
            unstarted_tilt = self._is_tilting and not self._move_confirmed
            if dim10_info in (12, 13):
                if unstarted_tilt and not moving:
                    self._cancel_stop_task()
                    self._run_generation += 1
                    self._withdraw_tilt()
                if (mgr := actuator_locks_of(self._gateway_handler)) is not None:
                    mgr.set_point_lock(self._where, self._interface, True, observed=True)
                else:
                    self.handle_actuator_lock(True)
                if unstarted_tilt and not moving:
                    self._apply_unconfirmed_level(message)
                    self._finish_handle_event(promoted)
                    return
            elif dim10_info in (0, 15):
                if (mgr := actuator_locks_of(self._gateway_handler)) is not None:
                    mgr.set_point_lock(self._where, self._interface, False, observed=True)
                else:
                    self.handle_actuator_lock(False)
            elif (
                dim10_info == 14
                and (self._attr_is_opening or self._attr_is_closing or self._is_tilting)
                and not self._move_confirmed
            ):
                closing_run = False
                if self._is_tilting:
                    pulse = self._tilt_pulse
                    if pulse is not None and pulse.is_committed:
                        pulse.stop_level = None
                        # INFO 14 has no command ID. After commitment it may
                        # reject an earlier move: keep this pulse's STOP armed.
                        pulse.snapshot = None  # the refusal is now the latest stopped evidence
                        pulse.rejection = message
                        self._finish_handle_event(promoted)
                        return
                    self._cancel_stop_task()
                    self._run_generation += 1
                    self._withdraw_tilt()
                else:
                    self._run_generation += 1
                    closing_run = (
                        self._motion.anchor is not None
                        and self._motion.pending is not None
                        and not self._motion.opening
                    )
                    # A stopped refusal ends the run the command was to replace as well.
                    self._abort_motion(stop_motion_at=None if moving else now)
                    if (
                        position is not None
                        and self._advanced
                        and self._slat_tilt
                        and self._attr_current_cover_position is None
                        and self._restored_tilt_level is not None
                        and position != self._restored_tilt_level
                    ):
                        self._turn_slats_for_run(
                            now,
                            None,
                            position > self._restored_tilt_level,
                            position < self._restored_tilt_level,
                        )
                        self._ran_since_start = True
                self._apply_unconfirmed_level(message, closing=closing_run)
                self._finish_handle_event(promoted)
                return
            elif dim10_info == 14:
                self._cancel_tilt_followup(invalidate=True)
            if (
                from_cover_poll
                and not moving
                and dimension == 10
                and (
                    (self._is_tilting and self._tilt_stop_in_flight())
                    or (
                        self._unconfirmed_tilt_end is not None
                        and self._pulse_ended_at is not None
                        and now - self._pulse_ended_at <= self._echo_window
                    )
                    or (
                        not self._advanced
                        and self._stop_pair_until is not None
                        and now <= self._stop_pair_until
                    )
                )
            ):
                # Status polls must not poison or clear an active STOP correlation window.
                self._finish_handle_event(promoted)
                return
            if position_unknown and self._unconfirmed_tilt_end is not None:
                self._clear_pulse_end()
            pulse = self._tilt_pulse or self._owed_protection()
            is_plain_moving = dimension is None and getattr(message, "what", None) in (1, 2)
            if moving and dim10_info not in (12, 13, 14) and not from_cover_poll:
                self._note_moving_half("open" if is_opening else "close", dim10=dimension == 10)
            prior_active = pulse is not None and self._is_prior_direction(pulse, "open" if is_opening else "close")
            allow_bare_plain = (
                pulse is not None
                and not pulse.prior_plain_first
                and (
                    not self._advanced
                    or self._tilt_pulse is None
                    or pulse.is_committed
                    or not pulse.prior_forwards_all_dim10
                    or not self._gateway_forwards_all_dim10()
                )
            )
            if (
                moving
                and pulse is not None
                and prior_active
                # What confirmed a pulse that is still unwritten came from its predecessor.
                and not (self._move_confirmed and pulse.is_sent)
                and now < pulse.handover_until
                and dim10_info not in (12, 13, 14)
                and (
                    (
                        dimension == 10
                        and not pulse.prior_dim10_seen
                        and (self._advanced or not pulse.prior_plain_seen)
                    )
                    or (
                        is_plain_moving
                        and not pulse.prior_plain_seen
                        and (pulse.prior_dim10_seen or allow_bare_plain)
                    )
                )
            ):
                # F454 can relay the old moving DIM 10 and plain status in either
                # order across the next translated STOP; filtering gateways
                # (F461/F459/MyHomeServer1/3488) drop moving DIM 10 for 101..254
                # and timed covers never emit DIM 10, leaving only one plain status.
                if dimension == 10:
                    pulse.prior_dim10_seen = True
                else:
                    pulse.prior_plain_seen = True
                return
            if (
                self._advanced and not moving and dimension == 10
                and pulse is not None and self._unconfirmed_tilt_snapshot() is not None
                and self._tilt_stop_in_flight()
            ):
                # Publish height immediately. Defer attribution until we know
                # whether our STOP reached the bus, just as for a late reply.
                if pulse.stop_level is None or position == self._attr_current_cover_position:
                    pulse.stop_level = message
                    self._apply_unconfirmed_level(message)
                    self._finish_handle_event(promoted)
                    return
                # A second, distinct report is separate travel, never a
                # second chance to claim the first pulse's STOP.
                self._apply_tilt_stop(now, record_end=False)
            if (
                self._is_tilting
                and dimension == 10
                and getattr(message, "state", None) == 10
                and (
                    self._tilt_pulse.emits_pre_move_stop if self._tilt_pulse is not None
                    else self._gateway_emits_pre_move_stop() is True
                )
                and self._consume_tilt_snapshot(message, now, position, from_cover_poll)
            ):
                self._finish_handle_event(promoted)
                return
            if (
                self._is_tilting
                and not self._is_revoked_unsent_pulse()
                and self._advanced
                and position is not None
                and self._attr_current_cover_position is not None
                and position != self._attr_current_cover_position
                and (position > self._attr_current_cover_position) == (self._tilt_direction == "open")
                and dim10_info not in (12, 13, 14)
            ):
                self._move_confirmed = True
            if moving:
                if self.actuator_locked is True and from_cover_poll:
                    self._finish_handle_event(promoted)
                    return
                self._actuation_unconfirmed = False
                self._clear_scope_run_window()
                if self.actuator_locked is True and dim10_info not in (12, 13):
                    self._clear_actuator_lock()
            elif (
                self._is_scope_excluded()
                and self._scope_run_active_until is not None
                and not (self._attr_is_opening or self._attr_is_closing)
                and not (self._pending_cmd is not None and self._in_echo_window(now))
                and getattr(message, "_what", getattr(message, "what", None)) in (0, 10, "0", "10")
                and dim10_info not in (12, 13)
                and not from_cover_poll
            ):
                started_at = self._scope_run_started_at
                active_until = self._scope_run_active_until
                run_opening = self._scope_run_opening
                self._clear_scope_run_window()
                if (
                    started_at is not None
                    and run_opening is not None
                    and now <= active_until
                    and now - started_at >= self._scope_end_stop_min_elapsed(run_opening)
                ):
                    was_locked = self.actuator_locked is True
                    self._actuation_unconfirmed = False
                    self._reconcile_position_from_scope_end_stop(
                        now, started_at, run_opening
                    )
                    if was_locked:
                        self._clear_actuator_lock()
        elif not is_translation and moving:
            pulse = self._tilt_pulse or self._owed_protection()
            scope_target = pulse.prior_scope if pulse is not None else None
            if (
                scope_target is not None
                and pulse is not None
                and not (self._move_confirmed and pulse.is_sent)
                and dimension is None
                and getattr(message, "what", None) in (1, 2)
                and not pulse.prior_scope_plain_seen
                and self._is_prior_direction(pulse, "open" if is_opening else "close")
                and now < pulse.handover_until
                and self._is_matching_scope_message(message, scope_target)
            ):
                # The scope's own status; the member's actuators still report on their points.
                pulse.prior_scope_plain_seen = True
                return
        if moving:
            self._clear_protection()
        elif not is_translation and self._claim_prior_pre_move(
            message, now, own_point=own_point, from_cover_poll=from_cover_poll
        ):
            self._finish_handle_event(promoted)
            return
        if moving and position is not None:
            # While the motor runs the actuator repeats the level it started from
            # (*#2*0112*10*12*25*…## until *#2*0112*10*10*0*…##): the status
            # decides, and the level is only the last known position.
            if self._advanced:
                if (
                    self._slat_tilt
                    and not self._is_tilting
                    and self._attr_current_cover_position is None
                    and self._restored_tilt_level is not None
                    and position != self._restored_tilt_level
                ):
                    self._turn_slats_for_run(
                        now,
                        None,
                        position > self._restored_tilt_level,
                        position < self._restored_tilt_level,
                    )
                    self._ran_since_start = True
                self._attr_current_cover_position = position
                self._restored_tilt_level = None
            position = None
        # A timed cover (not self._advanced) whose actuator speaks Dimension 10 still
        # gets *#2*WHERE*10*10*LEVEL*…## on the gateway's pre-move STOP and on our own
        # timed STOP (#1043): consume it as an echo like *2*0*WHERE##.
        reported_level = position
        moves_next = self._pending_cmd in ("open", "close")
        had_pending_cmd = moves_next or (
            self._pending_cmd == "stop" and is_in_echo_window(self._echo_until, now)
        )
        if (
            position is None
            or (not self._advanced and not self._is_tilting)
        ) and self._handle_echo(message, now):
            if reported_level is not None and not moves_next:
                self._note_dim10_level(reported_level)
            self._publish_state()
            return
        if (
            not moving
            and not is_translation
            and not from_cover_poll
            and self._consume_stop_pair_companion(message, now, own_point=own_point)
        ):
            self._last_stop_at = now
            self._stopped_event.set()
            if reported_level is not None:
                self._clear_pulse_end()  # a pulse's claim is for one stopped level
                self._note_dim10_level(reported_level)
            self._finish_handle_event(promoted)
            return
        if position is not None and not from_cover_poll:
            limit_stop, self._limit_stop = self._limit_stop, None
            if limit_stop is not None and now <= limit_stop[0]:
                # The stop's own level goes with this rest, whatever the end's would be.
                self._last_dim10_level = None
                if not self._is_end_level(position, opening=self._motion.position == MotionPosition(1, 1)):
                    self._motion.position = limit_stop[1]
                    self._settle_at_model_position()
        stopped_level: int | None = None
        if (
            position is not None
            and not self._is_tilting
            and self._keeps_model_position(
                position,
                now,
                closing=self._is_physically_closing()
                # The level of the plain stop just before it, in the other order.
                or (
                    not from_cover_poll
                    and self._closing_stopped_at is not None
                    and now - self._closing_stopped_at <= self._echo_window
                ),
            )
        ):
            if not (self._attr_is_opening or self._attr_is_closing):
                # At rest the level says nothing new, but its actuator's relay is open.
                self._note_dim10_level(position)
                self._clear_relay_hold()
                self._clear_pulse_end()
                self._finish_handle_event(promoted)
                return
            # The run has stopped, where the model says: the same as a plain *2*0*WHERE##.
            stopped_level, position = position, None
        if position is not None:
            follows_model = self._follows_motion_model()
            previous_position = (
                self.current_cover_position if follows_model else self._attr_current_cover_position
            )
            restored_level = self._restored_tilt_level
            self._restored_tilt_level = None
            was_tilting_on_entry = self._is_tilting
            if self._is_tilting:
                # Never substitute pre-restart _restored_tilt_level into previous_position
                # while a slat pulse is active: a pre-move Dim 10 frame whose level differs
                # from the pre-restart height would otherwise cancel _stop_task and leave
                # the motor running unstopped.
                # A poll reply may be older than the pulse: it cannot end it.
                beyond = not from_cover_poll and self._level_beyond_own_pulse(position, now)
                before = self._pre_run_dim10_level if beyond else None
                if (
                    before is not None
                    and not self._move_confirmed
                    and self._tilt_pulse is not None
                    and self._tilt_pulse.is_sent
                    and 0 < position < 100
                ):
                    self._adopt_level_before_pulse(position, before)
                    self._finish_handle_event(promoted)
                    return
                keeps_position = not beyond and self._keeps_model_position(position, now)
                level_changed = beyond or (
                    not keeps_position
                    and previous_position is not None
                    and position != previous_position
                )
                # A blind that follows a scope cover's pulse is stopped by the scope's stop frame.
                stop_in_flight = self._tilt_stop_in_flight()
                if not self._advanced and stop_in_flight and own_point and not beyond:
                    self._apply_tilt_stop(now)
                    self._note_dim10_level(position)
                    self._arm_stop_pair(now, ("dim10",))
                    self._attr_is_closed = (
                        self._attr_current_cover_position == 0
                        if self._attr_current_cover_position is not None
                        else self._attr_is_closed
                    )
                    self._finish_handle_event(promoted)
                    return
                if (
                    level_changed
                    and not beyond
                    and previous_position is not None  # (narrowing for the type checker)
                    and stop_in_flight
                    and (position > previous_position) == (self._tilt_direction == "open")
                ):
                    # The actuator's report of our pulse's stop, before the gateway
                    # confirmed that stop's write (an F461 confirmed a stop 1 ms before
                    # its first event frame, a direction 135 ms after its unqueue and
                    # after three of them: f461_live_2026-11-04 debug log :555-570,
                    # :598-604): the pulse ends here, at the angle it reached (#870).
                    self._apply_tilt_stop(now)
                elif (
                    level_changed
                    and previous_position is not None
                    and (
                        beyond
                        or not self._level_change_is_own_pulse(now, previous_position, position)
                    )
                ):
                    # External movement took over the motor during a slat pulse (#868).
                    # If the queued reversal has not committed yet, withdraw it while
                    # preserving protective STOP for any committed prior motor direction.
                    if self._tilt_pulse is not None and not self._tilt_pulse.is_sent:
                        self._cancel_stop_task()
                        self._run_generation += 1
                        self._withdraw_tilt()
                        self._clear_pulse_end()
                        self._clear_stop_pair()
                    else:
                        self._end_pulse_for_takeover()
                else:
                    # An unchanged level, or the previous pulse's own stopped level, late.
                    # Routine status/poll reply during a slat pulse: update position
                    # but preserve active pulse state and auto-stop task.
                    self._rebase_restored_tilt(position, restored_level)
                    if keeps_position:
                        self._learn_pre_pulse_level(position)
                        self._finish_handle_event(promoted)
                        return
                    if level_changed:
                        self._clear_pulse_end()  # that pulse's level has come: the next one is not its own
                    if not self._strategy.assumed_state:
                        if follows_model:
                            self._confirm_dim10_level(position)
                        self._attr_current_cover_position = position
                        if not self._advanced:
                            self._start_position = position
                            if (
                                not self._calibrating
                                and self._calibration is None
                                and self._level_resets_drift(position)
                            ):
                                self._position_drift_bound = 0.0
                    if (is_closed := getattr(message, "is_closed", None)) is not None:
                        self._attr_is_closed = bool(is_closed)
                    else:
                        self._attr_is_closed = position == 0
                    self._finish_handle_event(promoted)
                    return
                if beyond:
                    self._last_dim10_level = before  # the slats turn the way the level went

            if previous_position is None and restored_level is not None:
                previous_position = restored_level
            # A model's height is no level: what moved shows against the level before,
            # beyond the difference that still is the same resting place.
            tilt_reference, tilt_tolerance = previous_position, 0
            if follows_model and self._last_dim10_level is not None:
                tilt_reference, tilt_tolerance = self._last_dim10_level, DIM10_REST_TOLERANCE
            was_opening = bool(self._attr_is_opening)
            was_closing = bool(self._attr_is_closing)
            raw_stop_where = getattr(message, "where", None)
            stop_where, _stop_general = self._format_where_and_scope(
                effective_message_where(
                    message, address_family="zigbee" if self._is_zigbee else None
                )
                or raw_stop_where,
                message,
            )
            own_pre_move_stop = (
                not is_translation
                and not was_opening
                and not was_closing
                and (own_point if self.scope is None else stop_where == self._full_where)
                and self._pre_move_stop_gen == self._run_generation
            )
            if follows_model:
                self._confirm_dim10_level(position)
            self._stop_live_refresh()
            self._cancel_stop_task()
            self._end_echo_window()
            if (
                not promoted
                and not was_tilting_on_entry
                and not own_pre_move_stop
                and (
                    was_opening
                    or was_closing
                    or had_pending_cmd
                    or self._pre_move_stop_gen == self._run_generation
                )
            ):
                self._run_generation += 1
            if not self._strategy.assumed_state:
                self._attr_current_cover_position = position
            if not self._advanced:
                self._clear_relay_hold()
                if not self._strategy.assumed_state:
                    self._start_position = position
                    if not self._calibrating and self._calibration is None:
                        self._position_drift_bound = (
                            0.0 if self._level_resets_drift(position) else None
                        )
                self._move_written = None
                self._run_start_position = None
                self._run_start_tilt = None
                self._run_lead = self._move_lead = 0.0
                self._auto_stop_duration = None
                self._expected_run_duration = None
                self._full_run_to_end = False
                self._provisional_write_ts = None
                self._move_confirmed = False
                self._probing_p2p_direction = None
                self._following_scope = False
            self._move_start_time = None
            self._attr_is_opening = False
            self._attr_is_closing = False
            if self._slat_tilt and not self._is_tilting:
                if was_opening or was_closing:
                    self._turn_slats_for_run(now, self._run_started_at, was_opening, was_closing)
                elif tilt_reference is not None and abs(position - tilt_reference) > tilt_tolerance:
                    # External position jump / level change without prior movement frames (#868).
                    # Downward movement closes slats, upward movement opens slats. The level
                    # our own slat pulse left behind is not one: the angle stays as timed.
                    self._apply_stopped_tilt_change(now, tilt_reference, position)
                elif (
                    position != previous_position
                    and position in (0, 100)
                    and self._attr_current_cover_tilt_position is None
                    and (
                        self._pulse_ended_at is None
                        or now - self._pulse_ended_at > self._echo_window
                    )
                ):
                    # The first level known is an end, and no tilt is known yet: assume slats
                    # are at that end until restored state or a real move says otherwise.
                    self._attr_current_cover_tilt_position = position
                    self._tilt_assumed_from_end = True
            if own_point and not self._is_tilting:
                # A pulse's claim is for one stopped level: a later jump is an external move.
                self._clear_pulse_end()
            if was_opening or was_closing:
                self._last_stop_at = now
                self._ran_since_start = True
                self._stopped_event.set()
                if follows_model:
                    # Its *2*0*WHERE## companion is the same stop, not another one.
                    self._arm_stop_pair(now, ("dim10",))
                if self._run_started_at is not None:
                    self._last_run = {
                        "seconds": round(max(0.0, now - self._run_started_at), 2),
                        "direction": "open" if was_opening else "close",
                        "ended_at": dt_util.utcnow().isoformat(timespec="milliseconds"),
                    }
                    if not self._advanced:
                        reported_pos = None if self._strategy.assumed_state else position
                        self._strategy.on_run_ended(
                            self,
                            "end_stop" if reported_pos in (0, 100) else "stop",
                            reported_pos,
                            now,
                        )
                        if reported_pos is not None and reported_pos in (0, 100):
                            self._strategy.on_position_confirmed(self, reported_pos, "end_stop")
                self._motion_started_at = None
                self._run_started_at = None
                self._refresh_travel_attributes()
            if (is_closed := getattr(message, "is_closed", None)) is not None:
                self._attr_is_closed = bool(is_closed)
            else:
                self._attr_is_closed = position == 0
        elif is_opening:
            if not own_point and self._opposite_relay_energized_for_scope(now, incoming_opening=True):
                self._apply_scope_interlock_stop(now)
            elif (
                self._is_tilting
                and self._tilt_direction == "open"
                and not self._is_revoked_unsent_pulse()
            ):
                # Movement frame caused by our tilt pulse: preserve tilt state, do not anchor linear travel
                self._confirm_tilt_start(now)
            else:
                self._yield_tilt_to_external(now)
                if self._calibrating and not self._attr_is_opening:
                    self._interrupt_calibration("an external open command arrived")
                was_closing = bool(self._attr_is_closing)
                if was_closing:
                    self._cancel_stop_task()
                    if not promoted:
                        self._run_generation += 1
                in_flight_own_open = bool(self._attr_is_opening) or (
                    own_point
                    and not self._move_confirmed
                    and self._probing_p2p_direction == "open"
                )
                if not self._advanced and not in_flight_own_open:
                    self._start_position = self.current_cover_position
                if was_closing:
                    self._turn_slats_for_run(now, self._run_started_at, False, True)
                    self._end_run_on_reversal(now)
                    self._run_started_at = now
                self._attr_is_opening = True
                self._attr_is_closing = False
                self._attr_is_closed = False
                if in_flight_own_open:
                    if (
                        not self._move_confirmed
                        and (own_point or self.scope is not None or self._following_scope)
                    ):
                        self._move_confirmed = True
                        self._cancel_unconfirmed_move_unsub()
                        if (
                            not self._advanced
                            and not self._is_tilting
                            and self._should_anchor_confirmed_move()
                        ):
                            self._anchor_run(self._confirmed_move_anchor(now))
                        self._motor_started.set()
                        if (
                            not self._advanced
                            and not self._is_tilting
                            and (self._stop_task is None or self._stop_task.done())
                            and self._pending_cmd != "stop"
                        ):
                            self._recompute_active_settle()
                else:
                    self._move_confirmed = True
                    if not was_closing and not self._is_tilting and not self._advanced and not promoted:
                        self._run_generation += 1
                if not self._advanced and self._move_confirmed:
                    self._arm_relay_hold(now, opening=True)
                if not in_flight_own_open:
                    if self._run_started_at is None:
                        self._run_started_at = now
                    if self._advanced:
                        started = dt_util.utcnow() - timedelta(seconds=max(0.0, time.monotonic() - now))
                        self._motion_started_at = started.isoformat(timespec="milliseconds")
                        self._refresh_travel_attributes()
                    else:
                        self._motion.prepare(True)
                        self._run_start_position = None
                        self._run_start_tilt = None
                        self._auto_stop_duration = None
                        self._anchor_run(now)
                        self._arm_wall_settle(True)
        elif is_closing:
            if not own_point and self._opposite_relay_energized_for_scope(now, incoming_opening=False):
                self._apply_scope_interlock_stop(now)
            elif (
                self._is_tilting
                and self._tilt_direction == "close"
                and not self._is_revoked_unsent_pulse()
            ):
                # Movement frame caused by our tilt pulse: preserve tilt state, do not anchor linear travel
                self._confirm_tilt_start(now)
            else:
                self._yield_tilt_to_external(now)
                if self._calibrating and not self._attr_is_closing:
                    self._interrupt_calibration("an external close command arrived")
                was_opening = bool(self._attr_is_opening)
                if was_opening:
                    self._cancel_stop_task()
                    if not promoted:
                        self._run_generation += 1
                in_flight_own_close = bool(self._attr_is_closing) or (
                    own_point
                    and not self._move_confirmed
                    and self._probing_p2p_direction == "close"
                )
                if not self._advanced and not in_flight_own_close:
                    self._start_position = self.current_cover_position
                if was_opening:
                    self._turn_slats_for_run(now, self._run_started_at, True, False)
                    self._end_run_on_reversal(now)
                    self._run_started_at = now
                self._attr_is_opening = False
                self._attr_is_closing = True
                self._attr_is_closed = False
                if in_flight_own_close:
                    if (
                        not self._move_confirmed
                        and (own_point or self.scope is not None or self._following_scope)
                    ):
                        self._move_confirmed = True
                        self._cancel_unconfirmed_move_unsub()
                        if (
                            not self._advanced
                            and not self._is_tilting
                            and self._should_anchor_confirmed_move()
                        ):
                            self._anchor_run(self._confirmed_move_anchor(now))
                        self._motor_started.set()
                        if (
                            not self._advanced
                            and not self._is_tilting
                            and (self._stop_task is None or self._stop_task.done())
                            and self._pending_cmd != "stop"
                        ):
                            self._recompute_active_settle()
                else:
                    self._move_confirmed = True
                    if not was_opening and not self._is_tilting and not self._advanced and not promoted:
                        self._run_generation += 1
                if not self._advanced and self._move_confirmed:
                    self._arm_relay_hold(now, opening=False)
                if not in_flight_own_close:
                    if self._run_started_at is None:
                        self._run_started_at = now
                    if self._advanced:
                        started = dt_util.utcnow() - timedelta(seconds=max(0.0, time.monotonic() - now))
                        self._motion_started_at = started.isoformat(timespec="milliseconds")
                        self._refresh_travel_attributes()
                    else:
                        self._motion.prepare(False)
                        self._run_start_position = None
                        self._run_start_tilt = None
                        self._auto_stop_duration = None
                        self._anchor_run(now)
                        self._arm_wall_settle(False)
        else:
            # Stopped (state == 0 or other): a genuine stop ends any timed run.
            if not is_translation:
                self._clear_relay_hold()
            was_tilting = self._is_tilting
            was_opening = bool(self._attr_is_opening)
            was_closing = bool(self._attr_is_closing)
            if (
                (was_opening or was_closing)
                and not was_tilting
                and not self._move_confirmed
                and not self._advanced
                and self._has_lock_tracking()
                and self.scope is None
                and not self._following_scope
            ):
                if (
                    not is_translation
                    and not self._is_unwritten_move(self._move_written)
                    and not self._run_may_finish_in_echo_window()
                ):
                    self._actuation_unconfirmed = True
                self._run_generation += 1
                self._last_stop_at = now
                self._stopped_event.set()
                self._abort_motion(stop_motion_at=now)
                if stopped_level is not None:
                    self._settle_rest_level(stopped_level)
                    self._arm_stop_pair(now, ("dim10",))
                return
            if (
                not is_translation
                and not was_tilting
                and (was_opening or was_closing)
                and self._end_run_from_unknown
                and self._stop_task is not None
                and not self._stop_task.done()
                and self._run_started_at is not None
                and now < self._run_started_at + self._travel_for(was_opening)
            ):
                # A run HA commanded to an end stop from an unknown position, and
                # the actuator stopped itself before the configured travel time
                # (an F411/2 timed shorter than `travel_time`): there is no
                # position to freeze, so the end position settles on the travel
                # timer (#702). A plain keypad stop without command translation is
                # indistinguishable from the actuator's own and settles the same
                # way (documented). The motor time is still measured for calibration.
                self._stop_live_refresh()
                self._last_stop_at = now
                self._ran_since_start = True
                self._stopped_event.set()
                self._last_run = {
                    "seconds": round(now - self._run_started_at, 2),
                    "direction": "open" if was_opening else "close",
                    "ended_at": dt_util.utcnow().isoformat(timespec="milliseconds"),
                }
                self._refresh_travel_attributes()
                LOGGER.debug(
                    "%s Stop status for %s %.2f s into a run from an unknown position; the end "
                    "position settles on the travel timer.",
                    self._gateway_handler.log_id,
                    self._full_where,
                    now - self._run_started_at,
                )
                self._publish_state()
                return
            if is_translation and self._calibrating and (was_opening or was_closing):
                self._interrupt_calibration("an external stop command arrived")
            # The actuator's own limit stop on a full run to an end (no command
            # translation: nobody sent a stop) may come a little before the stored
            # travel time (report 20: 60-80 ms on the F461's F411/2); within
            # END_STOP_TOLERANCE it is the end stop (#770).
            end_stop_tolerance = (
                END_STOP_TOLERANCE
                if self._full_run_to_end and not is_translation and (was_opening or was_closing)
                # A motion model tells more: an area stop, one whose level is not that end's,
                # or one of a run no longer than the tolerance itself was commanded.
                and (
                    not self._follows_motion_model()
                    or (
                        own_point
                        and self._is_end_level(stopped_level, opening=was_opening)
                        and self._motion.anchor is not None
                        and now - self._motion.anchor >= END_STOP_TOLERANCE
                    )
                )
                else 0.0
            )
            sampled = self._motion.sample(now)
            self._is_tilting = False
            self._cancel_stop_task()
            # During our own pre-move stop settle window (#959), our own delayed stop
            # echo arriving after the cover is already stopped must not bump
            # _run_generation and cancel the pending direction command; General/Area
            # stops and command-translation stops still supersede it.
            raw_stop_where = getattr(message, "where", None)
            stop_where, _stop_general = self._format_where_and_scope(
                effective_message_where(
                    message, address_family="zigbee" if self._is_zigbee else None
                )
                or raw_stop_where,
                message,
            )
            own_pre_move_stop = (
                not is_translation
                and not was_tilting
                and not was_opening
                and not was_closing
                and (own_point if self.scope is None else stop_where == self._full_where)
                and self._pre_move_stop_gen == self._run_generation
            )
            if self._is_revoked_unsent_pulse():
                self._release_member_protection()
            if not own_pre_move_stop:
                self._run_generation += 1
            if is_translation:
                self._cancel_tilt_followup(invalidate=True)
            self._last_stop_at = now
            self._stopped_event.set()
            stop_at = now + MOTOR_STOP_DELAY if is_translation else now
            if was_tilting:
                self._apply_tilt_stop(stop_at)
                if self._stop_pair_until is not None and not is_translation and own_point:
                    self._arm_stop_pair(stop_at, ("plain",))
                elif self._stop_pair_until is not None and is_translation:
                    self._stop_pair_translation_seen = True
            elif not self._advanced:
                stop_ctx: dict[str, Any] | None = None
                if is_translation and (was_opening or was_closing):
                    raw_msg_where = getattr(message, "where", None)
                    msg_where, is_general = self._format_where_and_scope(
                        effective_message_where(
                            message,
                            address_family="zigbee" if self._is_zigbee else None,
                        )
                        or raw_msg_where,
                        message,
                    )
                    stop_ctx = self._capture_stop_context(
                        scope_where=msg_where if (is_general and msg_where) else None
                    )
                self._freeze_position(stop_at, end_stop_tolerance=end_stop_tolerance)
                if stopped_level is not None:
                    self._note_dim10_level(stopped_level)
                    self._arm_stop_pair(now, ("dim10",))
                elif (
                    end_stop_tolerance
                    and sampled is not None
                    and self._follows_motion_model()
                    and self._motion.position == MotionPosition.at_height(1 if was_opening else 0)
                ):
                    # Gateways that drop the drifted 102 / 252 relay no level with it.
                    self._confirm_dim10_level(100 if was_opening else 0)
                    self._limit_stop = (now + self._echo_window, sampled)
                elif was_closing and own_point and not is_translation:
                    self._closing_stopped_at = now
                if stop_ctx is not None:
                    self._pending_stop_context = stop_ctx
                    self._pending_cmd = "stop"
                    self._echo_until = now + self._echo_window
                    self._stop_translation_seen = True
                    self._motor_started.set()
            else:
                self._turn_slats_for_run(now, self._run_started_at, was_opening, was_closing)
                if was_opening or was_closing:
                    self._ran_since_start = True
                    self._restored_tilt_level = None
                if self._advanced and (was_opening or was_closing) and self._run_started_at is not None:
                    self._last_run = {
                        "seconds": round(max(0.0, now - self._run_started_at), 2),
                        "direction": "open" if was_opening else "close",
                        "ended_at": dt_util.utcnow().isoformat(timespec="milliseconds"),
                    }
                    self._motion_started_at = None
                    self._refresh_travel_attributes()
                if self._advanced:
                    self._run_started_at = None
                if (was_opening or was_closing) and not self._dim10_seen and not self._warned_missing_dim10:
                    self._warned_missing_dim10 = True
                    LOGGER.warning(
                        "%s Cover %s (%s) stopped with a plain status frame (*2*0*%s##) and has never reported "
                        "a Dimension 10 position; if this is a standard timed actuator (e.g. F411) that does "
                        "not support Dimension 10, set advanced: false or remove advanced: true in myhome.yaml",
                        self._gateway_handler.log_id,
                        self._full_where,
                        self._display_name,
                        self._full_where,
                    )
            self._attr_is_opening = False
            self._attr_is_closing = False
            if stopped_level is None and (is_closed := getattr(message, "is_closed", None)) is not None:
                self._attr_is_closed = bool(is_closed)
            elif self._attr_current_cover_position is not None:
                self._attr_is_closed = self._closed_for_current_position()

        if position_unknown and self._advanced:
            # The actuator itself does not know where it is: stop showing a stale level.
            self._attr_current_cover_position = None
            self._restored_tilt_level = None
            if not (self._attr_is_opening or self._attr_is_closing):
                self._attr_is_closed = None

        self._finish_handle_event(promoted)

    def _finish_handle_event(self, promoted: bool) -> None:
        """Publish entity state and update device/companions when promoted to Dimension 10."""
        self._apply_pending_cover_profile()
        self._publish_state()
        if promoted:
            self._sync_device_configuration_url()
            if (target_hass := (self.hass or self._hass)) is not None:
                async_dispatcher_send(
                    target_hass,
                    f"myhome_cover_promoted_{self._gateway_handler.mac}",
                    str(self._device_id),
                )

    async def async_cancel_request(self) -> None:
        """Raise when cancel_cover_request is called on a WHO=2 shutter."""
        raise ServiceValidationError(
            f"{self._display_name}: cancel_cover_request is only supported on impulse covers",
            translation_domain=DOMAIN,
            translation_key="cover_cancel_request_impulse_only",
            translation_placeholders={"name": self._display_name},
        )

    async def async_acknowledge_fault(self) -> None:
        """Raise when acknowledge_cover_fault is called on a WHO=2 shutter."""
        raise ServiceValidationError(
            f"{self._display_name}: acknowledge_cover_fault is only supported on impulse covers",
            translation_domain=DOMAIN,
            translation_key="cover_acknowledge_fault_impulse_only",
            translation_placeholders={"name": self._display_name},
        )


def _consume_write_exception(fut: asyncio.Future[Any]) -> None:
    """Retrieve the exception of a delivery future nobody waits for any more."""
    if not fut.cancelled():
        fut.exception()


class _PulseDeliveryError(Exception):
    """Internal delivery failure for an impulse cover write (mapped to a translated error in ``_pulse_failed``)."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class _PulseNotWrittenError(_PulseDeliveryError):
    """Delivery future was cancelled or withdrawn before any byte reached the command session."""


class MyHOMEImpulseCover(MyHOMEEntity, CoverEntity):
    """An impulse-driven gate or garage door powered by a WHO=1 relay.

    By default the cover is a hardware interface: ``open_cover``, ``close_cover``
    and ``stop_cover`` pulse the relay (with deadband and delivery checks), the
    optional ``state_sensor`` decides whether a pulse is still useful, and STOP
    is never withheld from a door that may be moving. Who may operate the door,
    and how, is the installation's policy (automations, dashboards, blueprints).

    An ``access:`` block opts in to the supervised workflow instead: every
    request then needs approval on an allowed person's phone through the cover's
    :class:`~.access_policy.AccessController`, and a pulse that can close the
    door additionally needs confirmed safety devices, a requester in sight of
    the door and a pre-warning. See ``access_policy.py``.
    """

    _poll_on_add = False
    _locked_pulse_intent: tuple[Intent, float] | None = None
    _locked_pulse_echo: asyncio.Event | None = None

    def __init__(
        self,
        hass: HomeAssistant | None,
        name: str,
        entity_name: str | None,
        device_id: str,
        who: str,
        where: str,
        interface: str | None,
        device_class: CoverDeviceClass,
        travel_time: float,
        pulse_duration: float,
        min_cycle_time: float,
        pin_code: str | None,
        state_sensor: str | None,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
        access_config: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=device_id,
            who=who,
            where=where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            entity_name=entity_name,
        )
        self._interface = interface
        pt_canon, iface_canon = split_point_key(self._where, self._interface)
        self._full_where = (
            f"{pt_canon}#4#{iface_canon}"
            if pt_canon and iface_canon is not None
            else pt_canon
            if pt_canon
            else f"{self._where}#4#{self._interface}"
            if self._interface is not None
            else self._where
        )
        self._attr_device_class = device_class
        self._travel_time = travel_time
        self._pulse_duration = pulse_duration
        self._min_cycle_time = min_cycle_time
        self._state_sensor = state_sensor

        self._attr_supported_features = (
            CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP
        )
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._attr_is_closed: bool | None = None
        self._attr_assumed_state = state_sensor is None

        # Monotonic time and intent of the last pulse the gateway confirmed: the deadband
        # (`min_cycle_time`) counts from here, and a stop right after a stop is that stop.
        self._last_pulse_time: float = -1e9
        self._last_pulse_intent: Intent | None = None
        # Monotonic time the last pulse handed to the gateway ended without a confirmation:
        # the relay may have switched, so its status is this cover's echo and a stop waits
        # for the relay like after a confirmed pulse. It does not start the deadband.
        self._unconfirmed_at: float = -1e9
        # Monotonic time the relay was last closed, or may have been, without Home
        # Assistant showing the door as moving: an ON frame that was not this cover's
        # echo (wall button, radio remote), or a pulse the gateway did not confirm. The
        # door may be starting while the contact still reads closed.
        self._relay_seen_at: float = -1e9
        self._pulse_in_flight = False
        # Set when the pulse being written is over; ``_last_written`` then says which
        # pulse it was and what became of it. A stop waits on it instead of being refused.
        self._pulse_written: asyncio.Event | None = None
        self._last_written: tuple[Intent, PulseOutcome] | None = None
        # Why the last pulse failed; None when it was refused by the deadband or because
        # another pulse was being written.
        self._last_pulse_error: str | None = None
        self._last_pulse_reason: str | None = None
        self._relay_release_failed = False
        self._pulse_off_cancel: CALLBACK_TYPE | None = None
        # The task sending the OFF of a software pulse: one at a time, awaited by the
        # next pulse and by removal (its retries can outlast `min_cycle_time`).
        self._off_task: asyncio.Task[bool] | None = None
        # True while the software OFF of the last pulse is not confirmed on the bus: the
        # relay may still be energised, so the next command and the removal retry the OFF.
        self._off_pending = False
        self._travel_timer_cancel: CALLBACK_TYPE | None = None
        self._travel_deadline: float | None = None

        self._attr_extra_state_attributes = {
            "where": self._where,
            "who": self._who,
        }
        if self._state_sensor:
            self._attr_extra_state_attributes["state_sensor"] = self._state_sensor
        if self._interface is not None:
            self._attr_extra_state_attributes["interface"] = self._interface

        # None: no `access:` block, the cover is a plain hardware interface.
        self._access: AccessController | None = (
            AccessController(
                hass,
                name=name,
                config=AccessConfig.from_config(access_config, pin_code),
                state_sensor=state_sensor,
                travel_time=travel_time,
                send_pulse=self._async_pulse,
                publish=self._publish_state,
                entity_id=lambda: self.entity_id,
            )
            if access_config is not None
            else None
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Static attributes plus the access policy state when enabled (never a PIN or nonce)."""
        attrs = dict(getattr(self, "_attr_extra_state_attributes", None) or {})
        if self._access is not None:
            attrs.update(self._access.attributes())
        if self._actuator_locked is not None:
            attrs["actuator_locked"] = self._actuator_locked
        return attrs

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """Keep a latched watchdog fault and actuator lock across a restart saved while unavailable."""
        data: dict[str, Any] = {}
        if self._access is not None and self._access.fault_reason:
            data["fault_reason"] = self._access.fault_reason
        if self._actuator_locked is not None:
            data["actuator_locked"] = self._actuator_locked
        return RestoredExtraData(data) if data else None

    async def async_removed_from_registry(self) -> None:
        """Drop device fault issues and companion WHO=14 lock/unlock buttons on manual deletion."""
        await super().async_removed_from_registry()
        prune_companions_for_removed_entity(self)

    async def async_added_to_hass(self) -> None:
        """Register listeners when added to Home Assistant."""
        await super().async_added_to_hass()
        if self._access is not None:
            self._access.hass = self.hass
            # A latched fault must survive a restart or reload: it is only cleared on site.
            if not self._has_been_removed:
                last_state = await self.async_get_last_state()
                fault = last_state.attributes.get("fault_reason") if last_state is not None else None
                if not fault and last_state is not None and last_state.state == STATE_UNAVAILABLE:
                    try:
                        extra = await self.async_get_last_extra_data()
                        extra_dict = extra.as_dict() if extra is not None else None
                    except Exception as err:  # pylint: disable=broad-except  # not registered with the restore cache
                        LOGGER.warning(
                            "%s: Could not read extra restore data while restoring latched fault: %s",
                            self._display_name,
                            err,
                        )
                        extra_dict = None
                    if isinstance(extra_dict, Mapping):
                        fault = extra_dict.get("fault_reason")
                if isinstance(fault, str) and fault:
                    self._access.restore_fault(fault)
        if self._state_sensor and self.hass is not None:
            @callback
            def _sensor_state_changed(event: Any) -> None:
                new_state = event.data.get("new_state")
                old_state = event.data.get("old_state")
                if old_state is not None and new_state is not None and old_state.state == new_state.state:
                    return  # attribute-only update (battery level ...): the door did not move
                self._handle_sensor_update(new_state.state if new_state is not None else None)

            self.async_on_remove(
                async_track_state_change_event(self.hass, [self._state_sensor], _sensor_state_changed)
            )
            initial_state = self.hass.states.get(self._state_sensor)
            self._handle_sensor_update(initial_state.state if initial_state is not None else None)
        if self._has_been_removed and (self._attr_is_opening or self._attr_is_closing):
            remaining = (
                max(0.0, self._travel_deadline - time.monotonic())
                if self._travel_deadline is not None
                else self._travel_time
            )
            self._arm_travel_timer(closing=bool(self._attr_is_closing), delay=remaining)

    @callback
    def _handle_sensor_update(self, state_str: str | None) -> None:
        """Mirror the contact sensor: off = closed, on = not closed, anything else = unknown."""
        if state_str in (STATE_OFF, STATE_ON):
            # The door physically changed state (e.g. radio remote or completed travel):
            # a prior HA STOP inside min_cycle_time must not suppress the next STOP.
            self._last_pulse_intent = None
        if state_str == STATE_OFF and self._attr_is_closed is not True:
            # The door has just come to closed (from open, or from a contact that was
            # not reporting): an earlier wall-button start is over.
            self._relay_seen_at = -1e9
        if state_str == STATE_OFF:
            self._attr_is_closed = True
        elif state_str == STATE_ON:
            self._attr_is_closed = False
        else:
            self._attr_is_closed = None
        if self._access is not None:
            self._access.on_sensor_state(state_str)
        if state_str == STATE_ON and self._attr_is_opening:
            self._publish_state()
            return
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._cancel_travel_timer()
        self._publish_state()

    def _cancel_travel_timer(self, *, clear_deadline: bool = True) -> None:
        if self._travel_timer_cancel is not None:
            self._travel_timer_cancel()
            self._travel_timer_cancel = None
        if clear_deadline:
            self._travel_deadline = None

    @callback
    def _arm_travel_timer(self, *, closing: bool, delay: float | None = None) -> None:
        """Arm the estimated motion travel timer for an opening or closing run."""
        self._cancel_travel_timer()
        wait = self._travel_time if delay is None else max(0.0, delay)
        self._travel_deadline = time.monotonic() + wait
        if self.hass is not None:

            @callback
            def _finish(_now: Any = None) -> None:
                self._travel_timer_cancel = None
                self._travel_deadline = None
                self._attr_is_opening = False
                self._attr_is_closing = False
                if self._state_sensor is None:
                    self._attr_is_closed = closing
                self._publish_state()

            self._travel_timer_cancel = async_call_later(self.hass, wait, _finish)

    @property
    def _last_handover(self) -> float:
        """Monotonic time the last pulse handed to the gateway ended, confirmed or not."""
        return max(self._last_pulse_time, self._unconfirmed_at)

    @staticmethod
    def _is_unwritten_pool_future(fut: asyncio.Future[Any]) -> bool:
        """Return True when ``fut`` is still queued in CommandWorkerPool before ``send()``."""
        return (
            not fut.done()
            and getattr(fut, "_queued_in_pool", False) is True
            and getattr(fut, "_written_under", None) is None
        )

    async def _async_confirm_write(self, write_fut: Any, *, withdraw: bool) -> float | None:
        """Wait until the gateway confirmed a queued frame; raise when it did not.

        The command worker *cancels* the delivery future of a frame the gateway NACKed,
        whose acknowledgement timed out or that was never written
        (``gateway_sessions._cancel_written``). That is a failed delivery, not a
        cancellation of this task, and must not escape as ``asyncio.CancelledError``
        (a ``BaseException`` no ``except Exception`` sees). When the worker or queue
        proves zero bytes reached the command session (``_not_written``), or a pool
        future is withdrawn before ``_written_under`` is stamped, this raises
        :class:`_PulseNotWrittenError` so the caller classifies the pulse as
        :attr:`PulseOutcome.NOT_SENT` instead of :attr:`PulseOutcome.UNCONFIRMED`.
        ``withdraw`` cancels a frame that is still unconfirmed when the wait ends, so
        the worker never writes it late; a frame that is not withdrawn (an OFF) is left
        alone, whatever awaitable carries it.

        Returns the monotonic time the worker wrote the frame (what it resolves the
        future with), or None when the handler gave no such time.
        """
        if not inspect.isawaitable(write_fut):
            return None
        if not isinstance(write_fut, asyncio.Future):
            # Same wait, same errors and same `withdraw` rule as for the worker's future.
            write_fut = asyncio.ensure_future(write_fut)
        try:
            done, _ = await asyncio.wait((write_fut,), timeout=IMPULSE_WRITE_TIMEOUT)
        except asyncio.CancelledError:
            # This task was cancelled (service call aborted, entity removed): nobody waits
            # for the frame any more. `asyncio.wait` never raises for the future's own
            # cancellation, so this is always the caller's.
            if withdraw:
                if self._is_unwritten_pool_future(write_fut):
                    setattr(write_fut, "_not_written", True)
                write_fut.cancel()
            else:
                write_fut.add_done_callback(_consume_write_exception)
            raise
        if not done:
            if withdraw:
                unwritten = self._is_unwritten_pool_future(write_fut)
                if unwritten:
                    setattr(write_fut, "_not_written", True)
                write_fut.cancel()
                if unwritten:
                    raise _PulseNotWrittenError(
                        f"withdrawn after {IMPULSE_WRITE_TIMEOUT:.0f} s before it could be written to the gateway",
                        reason="withdrawn_timeout",
                    )
            else:
                write_fut.add_done_callback(_consume_write_exception)
            raise _PulseDeliveryError(
                f"not confirmed by the gateway within {IMPULSE_WRITE_TIMEOUT:.0f} s"
                + ("; withdrawn if it had not been written yet" if withdraw else ""),
                reason="unconfirmed_timeout",
            )
        if write_fut.cancelled():
            if getattr(write_fut, "_not_written", False) is True:
                raise _PulseNotWrittenError(
                    "command session unavailable or queue closed before frame was written",
                    reason="session_unavailable",
                )
            raise _PulseDeliveryError(
                "rejected or dropped by the gateway (NACK, acknowledgement timeout or command session lost)",
                reason="unconfirmed_rejected",
            )
        written_at = write_fut.result()  # re-raises a delivery error
        return written_at if isinstance(written_at, float) else None

    def _schedule_off(self, delay: float) -> None:
        """Arm the timer that ends a software pulse with the OFF frame, ``delay`` seconds from now."""

        @callback
        def _turn_off(_now: Any = None) -> None:
            self._pulse_off_cancel = None
            self._start_off_task()

        if self.hass is not None:
            self._pulse_off_cancel = async_call_later(self.hass, delay, _turn_off)

    def _start_off_task(self) -> None:
        """Send the owed OFF in a task the cover keeps (never two at a time)."""
        if self.hass is not None and (self._off_task is None or self._off_task.done()):
            self._off_task = self.hass.async_create_task(self._async_send_off())

    async def _async_wait_off_task(self) -> bool:
        """Wait for the running OFF task without cancelling it; True when there was one."""
        task = self._off_task
        if task is None or task.done():
            return False
        await asyncio.wait((task,))
        return True

    def _mark_unconfirmed(self) -> None:
        """A frame handed to the gateway was not confirmed: the relay may have switched."""
        self._unconfirmed_at = self._relay_seen_at = time.monotonic()
        if self._off_pending and self._pulse_off_cancel is None:
            # The ON may be on the bus since the start of the wait that just failed.
            self._start_off_task()

    async def _async_join_stop(self) -> PulseOutcome | None:
        """Wait until no pulse of this cover is being written.

        Returns the outcome of the pulse waited for when that pulse was itself a stop
        handed to the gateway: the stop asked for is that one, and shares its fate (a
        second pulse would start the door again). None when the caller has to decide on
        the state the write left.
        """
        last: tuple[Intent, PulseOutcome] | None = None
        while self._pulse_in_flight and (written := self._pulse_written) is not None:
            await written.wait()
            last = self._last_written
        if last is not None and last[0] is Intent.STOP and last[1] is not PulseOutcome.NOT_SENT:
            return last[1]
        return None

    async def _async_send_impulse(self, intent: Intent) -> PulseOutcome:
        """Send the momentary pulse and say what became of it (:class:`PulseOutcome`).

        ``min_cycle_time`` keeps a double tap from sending two pulses: an open or close
        inside it, or while another pulse is being written, is not sent. A stop is not a
        double tap: it waits for a pulse that is being written and for the relay of the
        pulse before to be released (``pulse_duration`` + ``OFF_SETTLE_DELAY``; a pulse
        on a relay that is still closed makes no edge), then goes out. A stop within
        ``min_cycle_time`` of a confirmed stop is that stop and sends nothing.
        """
        is_stop = intent is Intent.STOP
        if self._pulse_in_flight:
            if not is_stop:
                self._last_pulse_error = None
                self._last_pulse_reason = None
                self._relay_release_failed = False
                LOGGER.warning("%s: Command dropped (another pulse is being written)", self._display_name)
                return PulseOutcome.NOT_SENT
            shared = await self._async_join_stop()
            if shared is not None:
                return shared
        self._last_pulse_error = None
        self._last_pulse_reason = None
        self._relay_release_failed = False
        if time.monotonic() - self._last_pulse_time < self._min_cycle_time:
            if not is_stop:
                LOGGER.warning(
                    "%s: Command dropped (within %.1fs deadband lockout)",
                    self._display_name,
                    self._min_cycle_time,
                )
                return PulseOutcome.NOT_SENT
            if self._last_pulse_intent is Intent.STOP:
                LOGGER.debug("%s: stop requested right after a stop; that stop is the one asked for", self._display_name)
                return PulseOutcome.CONFIRMED

        # The deadband starts only once the gateway confirmed the write: a failed send
        # must not lock the user out for min_cycle_time with nothing on the bus. The
        # in-flight flag keeps a second request and our own echo out meanwhile.
        self._pulse_in_flight = True
        written = self._pulse_written = asyncio.Event()
        outcome = PulseOutcome.NOT_SENT
        write_fut: Any = None
        try:
            if is_stop:
                hold = self._last_handover + self._pulse_duration + OFF_SETTLE_DELAY - time.monotonic()
                if hold > 0:
                    await asyncio.sleep(hold)
            if self._pulse_off_cancel is not None:
                self._pulse_off_cancel()
                self._pulse_off_cancel = None

            # The relay of an earlier pulse may still be energised (its OFF is on its way,
            # or never reached the bus): release it first, and refuse to start another
            # pulse on top of it.
            released = await self._async_wait_off_task()
            if self._off_pending:
                if not await self._async_send_off():
                    self._last_pulse_error = "the relay of the previous pulse could not be released"
                    self._relay_release_failed = True
                    return outcome
                released = True
            if released:
                await asyncio.sleep(OFF_SETTLE_DELAY)

            # WHAT 18: Timed ON for 0.5 seconds (official WHO 1 specification). The physical
            # actuator turns off after 0.5 s in hardware, so the relay never stays latched
            # if Home Assistant terminates. Any other duration is ON, then an OFF sent
            # `pulse_duration` after the ON was written.
            timed = self._pulse_duration == 0.5 and hasattr(OWNLightingCommand, "switch_on_timed")
            cmd = (
                OWNLightingCommand.switch_on_timed(self._full_where, 18)
                if timed
                else OWNLightingCommand.switch_on(self._full_where)
            )
            try:
                write_fut = await self._gateway_handler.send(cmd)
            except Exception as err:
                # `send()` raises before the frame is in the queue: nothing reached the
                # gateway, no OFF is owed and the relay did not switch.
                self._last_pulse_error = str(err)
                LOGGER.error("%s: Failed to queue impulse command: %s", self._display_name, err)
                return outcome
            # From here the relay may be energised, whatever becomes of the confirmation: a
            # frame whose acknowledgement was lost (timeout, socket reset) has still been
            # written. A software ON owes its OFF from this moment.
            outcome = PulseOutcome.UNCONFIRMED
            self._off_pending = not timed
            written_at = await self._async_confirm_write(write_fut, withdraw=True)
            now = time.monotonic()
            if not timed:
                # Timed from the write on the wire, not from the hand-over to the queue: an
                # ON that waited there (command session reopened after 15 s idle, a NACKed
                # frame retried before it) must not be followed at once by its OFF. If send()
                # itself took >= pulse_duration (e.g. an OWNd 2 s NACK retry before ACK),
                # anchor to now so the software pulse never collapses to 0 s.
                written_ok = (
                    written_at is not None
                    and 0.0 <= now - written_at < self._pulse_duration
                )
                anchor = written_at if written_ok and written_at is not None else now
                self._schedule_off(max(0.0, anchor + self._pulse_duration - now))
            self._last_pulse_time = now
            self._last_pulse_intent = intent
            outcome = PulseOutcome.CONFIRMED
            return outcome
        except _PulseNotWrittenError as err:
            # Zero bytes reached the command session (connect failed/refused, queue
            # closed, or withdrawn from the pool before send()): the relay did not
            # switch and no software OFF is owed.
            outcome = PulseOutcome.NOT_SENT
            self._off_pending = False
            self._last_pulse_error = str(err)
            self._last_pulse_reason = err.reason
            LOGGER.error(
                "%s: Impulse command was not written to gateway: %s",
                self._display_name,
                err,
            )
            return outcome
        except asyncio.CancelledError:
            # The service call was cancelled or the entity removed.
            if (
                outcome is PulseOutcome.UNCONFIRMED
                and getattr(write_fut, "_not_written", False) is True
            ):
                outcome = PulseOutcome.NOT_SENT
                self._off_pending = False
            if outcome is PulseOutcome.UNCONFIRMED:
                self._mark_unconfirmed()
            elif self._off_pending and self._pulse_off_cancel is None:
                self._start_off_task()  # cancelled while releasing the relay: the OFF stays owed
            raise
        except Exception as err:
            self._last_pulse_error = str(err)
            self._last_pulse_reason = err.reason if isinstance(err, _PulseDeliveryError) else None
            LOGGER.error(
                "%s: Failed to write impulse command to gateway: %s",
                self._display_name,
                err,
            )
            if outcome is PulseOutcome.UNCONFIRMED:
                self._mark_unconfirmed()
            elif self._off_pending and self._pulse_off_cancel is None:
                self._start_off_task()
            return outcome
        finally:
            self._pulse_in_flight = False
            self._last_written = (intent, outcome)
            self._pulse_written = None
            written.set()

    async def _async_send_off(self) -> bool:
        """Deliver the OFF that ends a software pulse, retrying; True once the bus took it.

        A lost OFF leaves the relay energised, which the gate controller reads as a
        button held down. ``_off_pending`` stays set until the write is confirmed, so
        the next command (and removal) try again. An OFF is never withdrawn: written
        late it still releases the relay.
        """
        for attempt in range(1, OFF_ATTEMPTS + 1):
            try:
                fut = await self._gateway_handler.send(OWNLightingCommand.switch_off(self._full_where))
                await self._async_confirm_write(fut, withdraw=False)
            except Exception as err:
                LOGGER.error(
                    "%s: Failed to send OFF to gateway (attempt %d/%d): %s",
                    self._display_name,
                    attempt,
                    OFF_ATTEMPTS,
                    err,
                )
                if attempt < OFF_ATTEMPTS:
                    await asyncio.sleep(OFF_RETRY_DELAY)
                continue
            self._off_pending = False
            return True
        LOGGER.error(
            "%s: the relay may still be energised: OFF was not delivered; it is retried before the next command",
            self._display_name,
        )
        return False

    def _start_impulse_motion(self, intent: Intent) -> None:
        """Show expected motion for a confirmed impulse and arm the travel timer."""
        self._cancel_travel_timer()
        self._attr_is_opening = intent is Intent.OPEN
        self._attr_is_closing = intent is Intent.CLOSE
        if intent is Intent.OPEN:
            self._attr_is_closed = False
        self._publish_state()
        if intent is not Intent.STOP:
            self._arm_travel_timer(closing=intent is Intent.CLOSE)

    async def _async_pulse(self, intent: Intent, effect: Effect) -> PulseOutcome:
        """Pulse the relay for an approved request and show the expected motion.

        The motion shown is an estimate for the dashboard only; the access
        policy decides on the state sensor, never on this estimate. Nothing is shown
        for a pulse that was not confirmed: whether the door moves is not known.
        """
        del effect  # the policy already decided; the display follows the request
        outcome = await self._async_send_impulse(intent)
        if outcome is not PulseOutcome.CONFIRMED:
            return outcome
        if self.actuator_locked is True:
            if self._access is None:
                if intent is Intent.STOP:
                    self._last_pulse_intent = None
                self._locked_pulse_intent = (intent, time.monotonic() + ECHO_WINDOW)
                return PulseOutcome.CONFIRMED
            echo_ev = asyncio.Event()
            self._locked_pulse_echo = echo_ev
            self._locked_pulse_intent = (intent, time.monotonic() + ECHO_WINDOW)
            try:
                await asyncio.wait_for(echo_ev.wait(), ECHO_WINDOW)
            except TimeoutError:
                self._locked_pulse_intent = None
                self._last_pulse_time = -1e9
                self._last_pulse_intent = None
                if intent is Intent.STOP:
                    return PulseOutcome.NOT_SENT
                raise AccessExecutionAborted(
                    f"{self._display_name}: actuator is locked (WHO=14)",
                    reason_key="access_notify_abort_actuator_locked",
                    placeholders={"name": self._display_name},
                ) from None
            finally:
                if self._locked_pulse_echo is echo_ev:
                    self._locked_pulse_echo = None
            return PulseOutcome.CONFIRMED
        self._locked_pulse_intent = None
        self._start_impulse_motion(intent)
        return outcome

    def _pulse_failed(self, outcome: PulseOutcome) -> HomeAssistantError:
        """The error of a pulse that ended ``NOT_SENT`` or ``UNCONFIRMED``."""
        name = self._display_name
        if outcome is PulseOutcome.UNCONFIRMED:
            if self._last_pulse_reason == "unconfirmed_timeout":
                timeout = f"{IMPULSE_WRITE_TIMEOUT:.0f}"
                return HomeAssistantError(
                    f"{name}: the pulse was not confirmed by the gateway within {timeout} s "
                    "(withdrawn if it had not been written yet); "
                    "the relay may or may not have been switched: check the door before trying again",
                    translation_domain=DOMAIN,
                    translation_key="impulse_pulse_unconfirmed_timeout",
                    translation_placeholders={"name": name, "timeout": timeout},
                )
            if self._last_pulse_reason == "unconfirmed_rejected":
                return HomeAssistantError(
                    f"{name}: the pulse was not confirmed by the gateway "
                    "(rejected or dropped: NACK, acknowledgement timeout or command session lost); "
                    "the relay may or may not have been switched: check the door before trying again",
                    translation_domain=DOMAIN,
                    translation_key="impulse_pulse_unconfirmed_rejected",
                    translation_placeholders={"name": name},
                )
            error = self._last_pulse_error or "no confirmation"
            return HomeAssistantError(
                f"{name}: the pulse was not confirmed by the gateway ({error}); "
                "the relay may or may not have been switched: check the door before trying again",
                translation_domain=DOMAIN,
                translation_key="impulse_pulse_unconfirmed",
                translation_placeholders={"name": name, "error": error},
            )
        if self._relay_release_failed:
            return HomeAssistantError(
                f"{name}: the pulse was not sent: the relay of the previous pulse could not be released",
                translation_domain=DOMAIN,
                translation_key="impulse_relay_not_released",
                translation_placeholders={"name": name},
            )
        if self._last_pulse_reason == "withdrawn_timeout":
            timeout = f"{IMPULSE_WRITE_TIMEOUT:.0f}"
            return HomeAssistantError(
                f"{name}: the pulse was not sent "
                f"(withdrawn after {timeout} s before it could be written to the gateway)",
                translation_domain=DOMAIN,
                translation_key="impulse_pulse_withdrawn_timeout",
                translation_placeholders={"name": name, "timeout": timeout},
            )
        if self._last_pulse_reason == "session_unavailable":
            return HomeAssistantError(
                f"{name}: the pulse was not sent "
                "(command session unavailable or queue closed before frame was written)",
                translation_domain=DOMAIN,
                translation_key="impulse_pulse_session_unavailable",
                translation_placeholders={"name": name},
            )
        if self._last_pulse_error is not None:
            return HomeAssistantError(
                f"{name}: the pulse was not sent ({self._last_pulse_error})",
                translation_domain=DOMAIN,
                translation_key="impulse_pulse_send_failed",
                translation_placeholders={"name": name, "error": self._last_pulse_error},
            )
        deadband = f"{self._min_cycle_time:.1f}"
        return HomeAssistantError(
            f"{name}: the pulse was not sent (within the {deadband} s deadband, or another pulse is being written)",
            translation_domain=DOMAIN,
            translation_key="impulse_pulse_not_sent",
            translation_placeholders={"name": name, "deadband": deadband},
        )

    async def _async_direct(self, intent: Intent) -> None:
        """Pulse the relay without a policy (no `access:` block); STOP of a door that may move goes out.

        With a state sensor a pulse that would only undo the request is skipped: the
        door is already there or already on its way. Without one the direction is
        unknown and the pulse goes out as asked.

        STOP is withheld in one case only: the sensor reports the door closed and nothing
        says it may be starting. There is nothing to stop then, and on a step-by-step
        controller the pulse would open the door (the reason ``access_policy.classify``
        refuses the same request under ``access:``). In every other state the door may
        be moving without Home Assistant knowing (wall button, radio remote), so STOP is
        sent. Three such states come before the contact lifts: Home Assistant's own
        pulse was confirmed (the door is shown as moving), its pulse was handed to the
        gateway and not confirmed, or a relay ON that was not this cover's echo was seen
        (the last two within ``travel_time``).

        A STOP that arrives while a pulse is being written waits for that write and is
        then decided on what the write left: nothing when the pulse never left Home
        Assistant, the fate of a stop that was being written, a stop pulse otherwise.
        """
        converted = (intent is Intent.OPEN and self._attr_is_closing) or (
            intent is Intent.CLOSE and self._attr_is_opening
        )
        if converted:
            intent = Intent.STOP
        if intent is Intent.STOP and self._pulse_in_flight:
            shared = await self._async_join_stop()
            if shared is PulseOutcome.CONFIRMED:
                return
            if shared is not None:
                raise self._pulse_failed(shared)
        if not converted and self._state_sensor is not None:
            if intent is Intent.OPEN and (self._attr_is_closed is False or self._attr_is_opening):
                # `on` only says "not closed": open, or stopped part-way. A pulse could
                # close the door in either case, so it is not sent for an open request.
                LOGGER.debug("%s: not closed (open or stopped part-way) or opening, open request ignored", self._display_name)
                return
            if intent is Intent.CLOSE and (self._attr_is_closed is True or self._attr_is_closing):
                LOGGER.debug("%s: already closed or closing, close request ignored", self._display_name)
                return
            if (
                intent is Intent.STOP
                and self._attr_is_closed is True
                and not (self._attr_is_opening or self._attr_is_closing)
                and not self._pulse_in_flight
                and time.monotonic() - self._relay_seen_at >= self._travel_time
            ):
                LOGGER.debug("%s: closed and at rest, stop request ignored (a pulse would open it)", self._display_name)
                return
        effect = Effect.OPEN if intent is Intent.OPEN else Effect.MAY_CLOSE
        outcome = await self._async_pulse(intent, effect)
        if outcome is not PulseOutcome.CONFIRMED:
            raise self._pulse_failed(outcome)

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Pulse the relay to open, or (with `access:`) request approval first."""
        if self._access is None:
            await self._async_direct(Intent.OPEN)
        else:
            await self._access.async_request(Intent.OPEN, self._context)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Pulse the relay to close, or (with `access:`) request approval first."""
        if self._access is None:
            await self._async_direct(Intent.CLOSE)
        else:
            await self._access.async_request(Intent.CLOSE, self._context)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Pulse the relay to stop (not a door proven closed and at rest); with `access:` a stop of a moving door is immediate too."""
        if self._access is None:
            await self._async_direct(Intent.STOP)
        else:
            await self._access.async_request(Intent.STOP, self._context)

    async def async_cancel_request(self) -> None:
        """Cancel the pending approval request or the running pre-warning."""
        if self._access is None:
            raise HomeAssistantError(
                f"{self._display_name}: no `access:` policy is configured, nothing to cancel",
                translation_domain=DOMAIN,
                translation_key="impulse_no_access_policy_cancel",
                translation_placeholders={"name": self._display_name},
            )
        await self._access.async_cancel(self._context)

    async def async_acknowledge_fault(self) -> None:
        """Clear a latched watchdog fault (allowed user, on site)."""
        if self._access is None:
            raise HomeAssistantError(
                f"{self._display_name}: no `access:` policy is configured, no fault to clear",
                translation_domain=DOMAIN,
                translation_key="impulse_no_access_policy_fault",
                translation_placeholders={"name": self._display_name},
            )
        await self._access.async_acknowledge_fault(self._context)

    async def async_calibrate(self) -> None:
        """Raise when calibrate_cover is called on a WHO=1 impulse cover."""
        raise ServiceValidationError(
            f"{self._display_name}: calibration is only supported on WHO=2 covers",
            translation_domain=DOMAIN,
            translation_key="impulse_calibration_unsupported",
            translation_placeholders={"name": self._display_name},
        )

    async def async_stop_calibration(self) -> None:
        """Raise when stop_cover_calibration is called on a WHO=1 impulse cover."""
        raise ServiceValidationError(
            f"{self._display_name}: calibration is only supported on WHO=2 covers",
            translation_domain=DOMAIN,
            translation_key="impulse_calibration_unsupported",
            translation_placeholders={"name": self._display_name},
        )

    async def async_set_travel_time(self, **kwargs: Any) -> None:
        """Raise when set_cover_travel_time is called on a WHO=1 impulse cover."""
        raise ServiceValidationError(
            f"{self._display_name}: set_cover_travel_time is only supported on WHO=2 covers",
            translation_domain=DOMAIN,
            translation_key="impulse_set_travel_time_unsupported",
            translation_placeholders={"name": self._display_name},
        )

    async def async_reset_travel_time(self) -> None:
        """Raise when reset_cover_travel_time is called on a WHO=1 impulse cover."""
        raise ServiceValidationError(
            f"{self._display_name}: reset_cover_travel_time is only supported on WHO=2 covers",
            translation_domain=DOMAIN,
            translation_key="impulse_reset_travel_time_unsupported",
            translation_placeholders={"name": self._display_name},
        )

    @callback
    def handle_actuator_lock(self, locked: bool) -> None:
        """Apply WHO=14 lock state to this impulse cover."""
        if not locked and self._actuator_locked is True:
            self._last_pulse_time = -1e9
            self._last_pulse_intent = None
        self._locked_pulse_intent = None
        super().handle_actuator_lock(locked)

    def _is_own_impulse_event(self, message: Any) -> bool:
        """Return True when ``message`` addresses this impulse cover point-to-point."""
        if (
            getattr(message, "is_general", False) is True
            or getattr(message, "is_area", False) is True
            or getattr(message, "is_group", False) is True
        ):
            return False
        own_key = split_point_key(self._where, self._interface)
        msg_where = expose_message_where(message)
        msg_iface = None if "#4#" in msg_where else getattr(message, "interface", None)
        return bool(own_key[0]) and split_point_key(msg_where, msg_iface) == own_key

    @callback
    def handle_event(self, message: Any) -> None:
        """Handle incoming WHO=1 relay frames for this impulse cover.

        A frame never moves anything on its own. A press of the wall button
        (or any other keypad on the bus) cancels a pending request or a running
        pre-warning, and - without a state sensor - advances the estimated
        motion shown on the dashboard.
        """
        if getattr(message, "is_translation", None) is True:
            return
        what_pub = getattr(message, "what", None)
        what = what_pub if isinstance(what_pub, (int, str)) else getattr(message, "_what", None)
        if what in (30, 31, "30", "31"):
            return
        is_on = getattr(message, "is_on", False) or what in (1, 18)
        if not is_on:
            return  # Ignore *1*0*... release frames (such as the 5-minute delayed hardware timer)

        own_point = self._is_own_impulse_event(message)
        if not own_point and self.actuator_locked is True:
            return
        now = time.monotonic()
        from_status_poll = is_who1_status_poll_reply(
            self,
            message,
            is_own_point=self._is_own_impulse_event,
        )
        if from_status_poll:
            return
        if own_point and self.actuator_locked is True:
            self._clear_actuator_lock()
            if self._locked_pulse_echo is not None:
                self._locked_pulse_echo.set()
            pending_intent = self._locked_pulse_intent
            self._locked_pulse_intent = None
            if pending_intent is not None and now <= pending_intent[1]:
                self._last_pulse_intent = pending_intent[0]
                self._start_impulse_motion(pending_intent[0])
                return
            self._publish_state()

        # Echo window: ignore frames arriving while our own command is on its way, or
        # while the relay that command closed (or may have closed) can still be closed.
        echo_window = max(IMPULSE_ECHO_MIN, self._pulse_duration + IMPULSE_ECHO_MARGIN)
        if self._pulse_in_flight or now - self._last_handover < echo_window:
            return
        self._relay_seen_at = now
        # An external wall button actuated the relay: a prior HA STOP inside min_cycle_time
        # must not swallow a subsequent STOP request.
        self._last_pulse_intent = None

        # The button has already closed the relay and started the motor: pressing it
        # never aborts anything. Only Home Assistant's own pending request or
        # pre-warning is dropped, so no second pulse follows and stops or reverses it.
        if self._access is not None:
            if self._access.cancel(
                "wall button pressed",
                reason_key="access_notify_cancel_reason_wall_button",
            ):
                LOGGER.info(
                    "%s: wall button pressed - the gate/door has already been actuated; "
                    "pending request or pre-warning cancelled so no second pulse follows",
                    self._display_name,
                )
            elif self._access.on_external_impulse():
                LOGGER.info(
                    "%s: wall button pressed while moving - supervision ended so no false fault is latched",
                    self._display_name,
                )

        if self._state_sensor is None:
            if self._attr_is_opening or self._attr_is_closing:
                self._attr_is_opening = False
                self._attr_is_closing = False
                self._cancel_travel_timer()
            elif self._attr_is_closed:
                self._attr_is_opening = True
                self._attr_is_closing = False
                self._attr_is_closed = False
                self._arm_travel_timer(closing=False)
            else:
                self._attr_is_closing = True
                self._attr_is_opening = False
                self._arm_travel_timer(closing=True)
        self._publish_state()

    async def async_will_remove_from_hass(self) -> None:
        """Clean up when removed from Home Assistant."""
        if self._pulse_off_cancel is not None:
            self._pulse_off_cancel()
            self._pulse_off_cancel = None
        await self._async_wait_off_task()
        if self._off_pending:
            await self._async_send_off()
        self._cancel_travel_timer(clear_deadline=False)
        if self._access is not None:
            await self._access.async_shutdown()
        await super().async_will_remove_from_hass()


def __getattr__(name: str) -> Any:
    if name in ("CoverFamily", "CoverScope", "MyHOMEScopeCover"):
        from . import cover_scope

        return getattr(cover_scope, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted([*globals().keys(), "CoverFamily", "CoverScope", "MyHOMEScopeCover"])


__all__ = [
    "CalibrationCutoff",
    "CalibrationInterrupted",
    "CoverCalibrationHub",
    "CoverFamily",
    "CoverKinematicsStrategy",
    "CoverScope",
    "ECHO_WINDOW",
    "MOTOR_START_DELAY",
    "MOTOR_STOP_DELAY",
    "MyHOMECover",
    "MyHOMEImpulseCover",
    "MyHOMEScopeCover",
    "WRITE_TIMEOUT",
    "ZIGBEE_ECHO_WINDOW",
    "_actuator_cutoff",
    "_calibration_lock",
    "_gateway_key",
    "_normalize_mac",
    "_record_calibration_frame",
    "_stored_calibration",
    "async_setup_entry",
    "async_stop_cover_calibration",
    "async_sync_cover_calibration_issues",
    "async_unload_entry",
    "compute_freeze_position",
    "compute_interpolated_position",
    "compute_run_duration",
    "get_calibration_hub",
    "get_last_calibration_trace",
    "is_in_echo_window",
    "resolve_cover_strategy",
    "travel_for",
]
