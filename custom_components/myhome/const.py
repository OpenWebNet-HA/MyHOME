"""Constants for the MyHome component."""
from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr
from homeassistant.util.hass_dict import HassKey
from OWNd.message import (
    ZIGBEE_PRESET_TO_PERCENT as ZIGBEE_PRESET_TO_PERCENT,
)
from OWNd.message import (
    ZIGBEE_STATUS_WHAT_TO_PERCENT as ZIGBEE_STATUS_WHAT_TO_PERCENT,
)

from .where_grammar import (
    area_of_where as area_of_where,
)
from .where_grammar import (
    is_apl_address as is_apl_address,
)
from .where_grammar import (
    normalize_where as normalize_where,
)

if TYPE_CHECKING:
    import aiohttp

    from .media_player_announce import MyHOMEAnnounceAudioView

LOGGER = logging.getLogger(__package__)
DOMAIN = "myhome"

ATTR_GATEWAY = "gateway"
ATTR_MESSAGE = "message"
ATTR_WHERE = "where"
ATTR_ACTION = "action"
INTEGRATION_VERSION = "2.1.2"
# hass.data[DOMAIN] key holding the OWNd version resolved off the event loop
DATA_OWND_VERSION = "_ownd_version"
# Typed HassKey holding the singleton ephemeral announcement HTTP view
DATA_ANNOUNCE_AUDIO_VIEW: HassKey[MyHOMEAnnounceAudioView] = HassKey(
    f"{DOMAIN}_announce_audio_view"
)
# Typed HassKey holding the SSRF-hardened external aiohttp ClientSession
DATA_ANNOUNCE_HTTP_SESSION: HassKey[aiohttp.ClientSession] = HassKey(
    f"{DOMAIN}_announce_http_session"
)

_SERIAL_LOG_PATH_RE = re.compile(
    r"(/dev/serial/by-(?:id|path)/|(?i:socket|rfc2217|spy|hwgrep|tcp|esphome)://|/dev/(?:cu|tty)\.)"
    r"(?:[^\s\"'<>\[\]]*\[[^\s\]\"'<>]+\][^\s\"'<>\]]*|[^\s\"'<>\]]+)"
)
_HEX_MAC_OR_EUI64_RE = re.compile(r"^[0-9a-fA-F]{12}(?:[0-9a-fA-F]{4})?$", re.ASCII)


def normalize_gateway_mac(raw: object) -> str | None:
    """Normalize a 6-octet MAC or 8-octet IEEE EUI-64 to lowercase ``xx:xx:...``."""
    if not isinstance(raw, str):
        return None
    text = "".join(raw.split())
    if not text:
        return None
    candidate = text
    for sep in (":", "-", "."):
        if sep in candidate:
            parts = candidate.split(sep)
            if len(parts) in (6, 8) and all(1 <= len(p) <= 2 for p in parts):
                candidate = "".join(p.zfill(2) for p in parts)
            break
    stripped = re.sub(r"[.:-]", "", candidate)
    if _HEX_MAC_OR_EUI64_RE.fullmatch(stripped) is not None:
        lower = stripped.lower()
        return ":".join(lower[i : i + 2] for i in range(0, len(lower), 2))
    return dr.format_mac(text)


def redact_serial_port_for_log(port: str) -> str:
    """Scrub serial-number tokens and remote bridge endpoints from serial port log strings."""
    return _SERIAL_LOG_PATH_RE.sub(r"\1**REDACTED**", port)


@lru_cache(maxsize=1)
def get_ownd_version() -> str:
    """Return the installed version of the OWNd protocol engine.

    Reads package metadata from disk: call it via ``hass.async_add_executor_job``
    (see ``_async_resolve_ownd_version``), never directly from the event loop.
    """
    try:
        import importlib.metadata

        return importlib.metadata.version("OWNd")
    except Exception:
        return "unknown"

CONF = "config"
CONF_ENTITY = "entity"
CONF_ENTITIES = "entities"
CONF_ENTITY_NAME = "entity_name"
CONF_ICON = "icon"
CONF_ICON_ON = "icon_on"
CONF_PLATFORMS = "platforms"
PLATFORMS: tuple[Platform, ...] = (
    Platform.LIGHT,
    Platform.SWITCH,
    Platform.COVER,
    Platform.CLIMATE,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.MEDIA_PLAYER,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.ALARM_CONTROL_PANEL,
    Platform.LOCK,
)
CONF_ADDRESS = "address"
CONF_SERIAL_PORT = "serial_port"
CONF_BAUDRATE = "baudrate"
DEFAULT_BAUDRATE = 19200
SUPPORTED_SERIAL_MODELS: tuple[str, ...] = ("Legrand 3578", "BTicino 3578", "Legrand 088328")
CONF_OWN_PASSWORD = "password"
CONF_CLEAR_PASSWORD = "clear_password"
CONF_FIRMWARE = "firmware"
CONF_SSDP_LOCATION = "ssdp_location"
CONF_SSDP_ST = "ssdp_st"
CONF_DEVICE_TYPE = "deviceType"
CONF_DEVICE_MODEL = "model"
CONF_MANUFACTURER = "manufacturer"
CONF_MANUFACTURER_URL = "manufacturerURL"
CONF_MEMBERS = "members"
CONF_UDN = "UDN"
CONF_WORKER_COUNT = "command_worker_count"
CONF_FILE_PATH = "config_file_path"
CONF_GENERATE_EVENTS = "generate_events"
CONF_BROADCAST_RESYNC = "broadcast_resync"
CONF_REAPPLY_ACTUATOR_LOCKS = "reapply_actuator_locks"
CONF_PARENT_ID = "parent_id"
CONF_WHO = "who"
CONF_WHERE = "where"
CONF_BUS_INTERFACE = "interface"
CONF_IGNORED_ADDRESSES = "ignored_addresses"
CONF_EXPOSE = "expose"
SUBENTRY_TYPE_EXPOSE = "expose"
SUBENTRY_TYPE_THERMO_SWITCH = "thermo_switch"
SUBENTRY_TYPE_MOTION_SENSOR = "motion_sensor"
CONF_TURN_ON_COMMAND = "turn_on_command"
CONF_TURN_OFF_COMMAND = "turn_off_command"
CONF_DIMENSION = "dimension"
CONF_COOLDOWN = "cooldown"
CONF_MIN_DELTA = "min_delta"
CONF_PERIODIC_SEND = "periodic_send"
CONF_RESPOND_TO_READ = "respond_to_read"
CONF_BIDIRECTIONAL = "bidirectional"
CONF_VALUE_TEMPLATE = "value_template"
CONF_DEFAULT = "default"
CONF_ON_STATES = "on_states"
CONF_TURN_ON_ACTION = "turn_on_action"
CONF_TURN_OFF_ACTION = "turn_off_action"
CONF_STEP_UP_ACTION = "step_up_action"
CONF_STEP_DOWN_ACTION = "step_down_action"
CONF_BRIGHTNESS_STEP_PCT = "brightness_step_pct"
#: F422 bus-routing separator in a WHERE: ``APL#4#<bus>``.
BUS_ROUTING = "#4#"
CONF_ZONE = "zone"
CONF_DIMMABLE = "dimmable"
CONF_COLOR_TEMP = "color_temp"
CONF_RGB = "rgb"
CONF_HS = "hs"
CONF_LOCK_FEATURES = "lock_features"
CONF_GATEWAY = "gateway"
CONF_DEVICE_CLASS = "class"
CONF_INVERTED = "inverted"
CONF_INVERTED_BINARY_SENSORS = "inverted_binary_sensors"
CONF_TIMEOUT = "timeout"
MIN_MOTION_TIMEOUT = 5
MAX_MOTION_TIMEOUT = 3600
SIGNAL_NEW_BINARY_SENSOR = "myhome_new_binary_sensor_{}"
SIGNAL_BINARY_SENSOR_INVERTED = "myhome_binary_sensor_inverted_{}"
SIGNAL_NEW_CLIMATE_ZONE = "myhome_new_climate_zone_{}"
SIGNAL_NEW_MOTION_SENSOR = "myhome_new_motion_sensor_{}"
SIGNAL_CLIMATE_HUMIDITY = "myhome_climate_humidity_{}"
CONF_ADVANCED_SHUTTER = "advanced"
CONF_SLAT_TILT = "slat_tilt"
CONF_SLAT_TIME = "slat_time"
CONF_OPEN_TILT_POSITION = "open_tilt_position"
CONF_CLOSED_TILT_POSITIONS = "closed_tilt_positions"
CONF_TILT_START_ANGLE = "tilt_start_angle"
CONF_TILT_END_ANGLE = "tilt_end_angle"
CONF_STRATEGY = "strategy"
COVER_STRATEGIES = ("native", "timed", "venetian", "simple")
DEFAULT_SLAT_TIME = 2.0
MIN_SLAT_TIME = 0.5
MAX_SLAT_TIME = 10.0
CONF_HEATING_SUPPORT = "heat"
CONF_COOLING_SUPPORT = "cool"
CONF_FAN_SUPPORT = "fan"
CONF_HUMIDITY_SUPPORT = "humidity"
CONF_STANDALONE = "standalone"
# Entry option (UI): the thermostat zones (1-99, local bus) that are standalone although the
# plant has a central unit. Same meaning as ``standalone: true`` of a ``myhome.yaml`` zone.
CONF_STANDALONE_ZONES = "standalone_zones"
CONF_SDOMOTICA_COMPAT = "sdomotica_compat"
CONF_CENTRAL = "central"
CONF_SHORT_PRESS = "pushbutton_short_press"
CONF_SHORT_RELEASE = "pushbutton_short_release"
CONF_LONG_PRESS = "pushbutton_long_press"
CONF_LONG_PRESS_REPEAT = "pushbutton_long_press_repeat"
CONF_LONG_RELEASE = "pushbutton_long_release"
CONF_ROTARY_CW_SLOW = "rotary_cw_slow"
CONF_ROTARY_CW_FAST = "rotary_cw_fast"
CONF_ROTARY_CCW_SLOW = "rotary_ccw_slow"
CONF_ROTARY_CCW_FAST = "rotary_ccw_fast"
CONF_CENTRALIZED_SHUTTER_OPEN = "centralized_shutter_open"
CONF_CENTRALIZED_SHUTTER_CLOSE = "centralized_shutter_close"
CONF_CENTRALIZED_SHUTTER_STOP = "centralized_shutter_stop"
EVENT_LIGHT_HOLD = "myhome_light_hold_event"
LIGHT_HOLD_EVENT_START = "hold_start"
LIGHT_HOLD_EVENT_REPEAT = "hold_repeat"
LIGHT_HOLD_EVENT_RELEASE = "hold_release"
LIGHT_HOLD_DIRECTION_ANY = "any"
LIGHT_HOLD_DIRECTION_UP = "up"
LIGHT_HOLD_DIRECTION_DOWN = "down"
CONF_LIGHT_HOLD = "light_hold"
CONF_LIGHT_HOLD_REPEAT = "light_hold_repeat"
CONF_LIGHT_HOLD_RELEASE = "light_hold_release"
CONF_DIRECTION = "direction"
CONF_MIN_DURATION = "min_duration"
CONF_TRAVEL_TIME = "travel_time"
DEFAULT_TRAVEL_TIME = 25
CONF_MIN_MOTOR_PULSE = "min_motor_pulse"
DEFAULT_MIN_MOTOR_PULSE = 0.4
# Smallest level change (%) sent to an advanced cover; default MIN_POSITION_DELTA in cover_motion.py.
CONF_MIN_POSITION_DELTA = "min_position_delta"
MIN_MIN_POSITION_DELTA = 1
MAX_MIN_POSITION_DELTA = 5

# Impulse cover / access controls (gates, garage doors, impulse relays)
CONF_TYPE = "type"
TYPE_IMPULSE_RELAY = "impulse_relay"
CONF_PIN_CODE = "pin_code"
CONF_STATE_SENSOR = "state_sensor"
CONF_PULSE_DURATION = "pulse_duration"
DEFAULT_PULSE_DURATION = 0.5
CONF_MIN_CYCLE_TIME = "min_cycle_time"
DEFAULT_MIN_CYCLE_TIME = 5.0
# Access policy of impulse gates / garage doors (see access_policy.py)
CONF_ACCESS = "access"
CONF_ALLOWED_USERS = "allowed_users"
CONF_APPROVERS = "approvers"
CONF_REMOTE_CLOSE = "remote_close"
CONF_SAFETY_DEVICES_VERIFIED = "safety_devices_verified"
CONF_SAFETY_CHECK_DAYS = "safety_check_days"
CONF_CAMERA = "camera"
CONF_PREWARN_LIGHT = "prewarn_light"
CONF_PREWARN_SECONDS = "prewarn_seconds"
CONF_CLOSE_BLOCK_ENTITY = "close_block_entity"
CONF_WATCHDOG_MARGIN = "watchdog_margin"
CONF_APPROVAL_TIMEOUT = "approval_timeout"
EVENT_ACCESS_PREWARNING = "myhome_access_prewarning"
SERVICE_CANCEL_COVER_REQUEST = "cancel_cover_request"
SERVICE_ACKNOWLEDGE_COVER_FAULT = "acknowledge_cover_fault"

# Cover calibration (timed covers measure their own travel times on the bus)
CONF_COVER_TRAVEL_TIMES = "cover_travel_times"  # config entry option: {device_id: {...}}
CONF_ADVANCED_COVERS = "advanced_covers"          # config entry option: {device_id: True}
CONF_COVER_MIN_POSITION_DELTAS = "cover_min_position_deltas"  # config entry option: {device_id: int}
SIGNAL_COVER_MIN_POSITION_DELTA = "myhome_cover_min_position_delta_{}"
CONF_EXPLICIT_KINEMATICS = "_explicit_kinematics"
CONF_EXPLICIT_TRAVEL_TIME = "_explicit_travel_time"
CONF_STOP_BEFORE_MOVE = "stop_before_move"
EXPLICIT_COVER_KINEMATICS_KEYS: tuple[str, ...] = (
    CONF_ADVANCED_SHUTTER,
    "advanced_shutter",
    CONF_STRATEGY,
    CONF_TRAVEL_TIME,
    CONF_SLAT_TILT,
    CONF_SLAT_TIME,
    CONF_OPEN_TILT_POSITION,
    CONF_CLOSED_TILT_POSITIONS,
    CONF_TILT_START_ANGLE,
    CONF_TILT_END_ANGLE,
    CONF_MIN_MOTOR_PULSE,
    CONF_MIN_POSITION_DELTA,
    CONF_STOP_BEFORE_MOVE,
)
SERVICE_CALIBRATE_COVER = "calibrate_cover"
SERVICE_STOP_COVER_CALIBRATION = "stop_cover_calibration"
SERVICE_SET_COVER_TRAVEL_TIME = "set_cover_travel_time"
SERVICE_RESET_COVER_TRAVEL_TIME = "reset_cover_travel_time"
SERVICE_SEND_SCENARIO_PLUS_COMMAND = "send_scenario_plus_command"
SERVICE_START_BUS_RECORDING = "start_bus_recording"
SERVICE_STOP_BUS_RECORDING = "stop_bus_recording"
SERVICE_BUS_RECORDING_STATUS = "bus_recording_status"
EVENT_COVER_CALIBRATION = "myhome_cover_calibration"
CALIBRATION_RUN_TIMEOUT = 180.0  # s to wait for the actuator's stop status per run
CALIBRATION_MIN_RUN = 1.0        # s: anything shorter is not a full travel
CALIBRATION_MAX_RUN = 300.0      # s: anything longer is an actuator with no run-time limit
CALIBRATION_MIN_MOTOR_PULSE = 0.0  # s: 0.0 disables floor
CALIBRATION_MAX_MOTOR_PULSE = 5.0  # s: upper limit for motor start-up deadband floor
CALIBRATION_SETTLE = 1.0         # s pause between runs so the actuator relay settles
# A timed actuator stops itself at its configured run-time limit, not at the end
# stop: measured 60.05-61.5 s at the factory 60 s on MH200N / MyHOMEServer1
# (#319, #565) and 125.45-127.11 s at the 2 min stop on 4672 actuators on MH201
# (#433). The F411/2 and F411/4 physical configurator M=0..3 sets 1/2/5/10 min and
# MyHOME_Suite whole minutes from 2 to 10, so a 60-86 s shutter needs M=1 = 120 s
# (#770, #837). A run that ends inside one of these windows measured the
# actuator, not the shutter, and is refused; the late margin scales with the
# limit (5 s per minute) because internal RC timer drift is proportional. Limits
# above CALIBRATION_RUN_TIMEOUT (and a 3 min stop arriving after the 180 s wait)
# fail on the timeout first.
CALIBRATION_CUTOFFS = tuple(60.0 * minutes for minutes in range(1, 11))
CALIBRATION_CUTOFF_EARLY = 1.0          # s the stop status may precede a limit
CALIBRATION_CUTOFF_LATE_PER_MIN = 5.0   # s per minute the stop status may follow a limit
WHO_BURGLAR_ALARM = "5"
PLATFORM_ALARM = "alarm_control_panel"

# ── Decoder pool (Dynamic Proxy for Music Assistant / Spotify) ──────────────
# Up to 4 decoder slots, one per BTicino physical source input.
# Keys follow the pattern: decoder_{n}_{field}, n = 1..4
CONF_DECODER_ENTITY = "decoder_{}_entity"     # HA media_player entity_id
CONF_DECODER_SOURCE = "decoder_{}_source"     # BTicino source number (int 1-4)
CONF_DECODER_PRE_GAIN = "decoder_{}_pre_gain" # Volume offset % added to decoder (0-100)
CONF_DECODER_COMPANION = "decoder_{}_companion"  # Optional media_player that receives stream URLs for this decoder
CONF_DECODER_SLOTS = 4                        # Maximum number of decoder slots
CONF_AUTO_JOIN_STREAMING = "auto_join_streaming"
DEFAULT_AUTO_JOIN_STREAMING = True

# ── Matrix sources (F441M inputs S1-S4) ────────────────────────────────────
# Friendly name per physical source input. A blank name means "no source wired
# to this input": the integration then never offers it for selection and labels
# a zone routed to it as unconfigured instead of silently showing "Source N".
CONF_SOURCE_NAME = "source_{}_name"           # Friendly name, e.g. "Cambridge"
CONF_SOURCE_SLOTS = 4                         # Matrix inputs S1-S4
SOURCE_UNCONFIGURED_SUFFIX = " (not configured)"
# A source that is a tuner (F500 / F500N) accepts frequency, station and RDS
# messages that an RCA interface does not. The user declares it, because a
# source device that has not spoken yet is indistinguishable on the bus.
CONF_SOURCE_TUNER = "source_{}_tuner"
#: Optional user-supplied pictures per FM frequency, one "<MHz>=<url>" per line.
CONF_TUNER_PICTURES = "tuner_pictures"
#: Stored stations a WHO=16 tuner exposes (5 for F500, up to 15 for F500N).
TUNER_STATION_COUNT = 5
TUNER_MAX_STATION_COUNT = 15
SERVICE_TUNER_SEEK_UP = "tuner_seek_up"
SERVICE_TUNER_SEEK_DOWN = "tuner_seek_down"
SERVICE_TUNER_SET_FREQUENCY = "tuner_set_frequency"
SERVICE_TUNER_STORE_STATION = "tuner_store_station"
SERVICE_ANNOUNCE = "announce"

# ── Audio announcements (MEDIA_ANNOUNCE & myhome.announce) ──────────────────
DEFAULT_ANNOUNCE_TIMEOUT = 60.0        # max seconds to wait for announcement playback
DEFAULT_ANNOUNCE_LEAD_IN_MS = 500      # ms of leading silence for warm DAC/Cast unmute
COLD_ANNOUNCE_LEAD_IN_MS = 1800        # ms of leading silence when waking a cold/standby decoder
DEFAULT_RELAY_SETTLE_DELAY = 0.5       # s after final bus ACK for F441M relay unmute
MAX_PENDING_ANNOUNCEMENTS = 5          # bounded per-gateway announcement FIFO queue
ANNOUNCE_COALESCE_WINDOW = 0.05        # s window to merge concurrent tts.speak targets

# Default source per environment. The F441M routes per output and an output
# serves one environment, so a default belongs to an environment, not to a
# single amplifier: two zones in the same room cannot sit on different inputs.
# Stored as {environment_digit: source_number}; a missing entry means "leave
# the routing alone", which is the default.
CONF_SOURCE_DEFAULTS = "source_defaults"
CONF_OUTPUT_AREA = "output_area"  # Optional WHO=22 matrix output area (1..9) for 2-ch F441 / 3#0#P
CONF_SOURCE_DEFAULT_FIELD = "default_source_env_{}"  # options-flow field name

# ── Light transition modes (software stepped dimming) ─────────────────────
CONF_TRANSITION_MODE = "transition_mode"
TRANSITION_MODE_NATIVE = "native"
TRANSITION_MODE_SOFTWARE = "software_stepped"
TRANSITION_MODE_AUTO = "auto"  # back-compat alias → software_stepped
TRANSITION_MODES = [TRANSITION_MODE_SOFTWARE, TRANSITION_MODE_NATIVE, TRANSITION_MODE_AUTO]
DEFAULT_TRANSITION_MODE = TRANSITION_MODE_SOFTWARE

# Tuning for software stepped fades (best-effort)
SOFTWARE_TRANSITION_STEP_INTERVAL = 0.3   # target seconds between steps
SOFTWARE_TRANSITION_MIN_STEPS = 2
SOFTWARE_TRANSITION_MAX_STEPS = 25

# Debounce window for reactive group / area / general broadcast re-sync (issue #368)
RESYNC_DEBOUNCE_S = 0.5
RESYNC_LEADING_WINDOW_S = 1.5
# A status request answers with `*1*<status>*<where>##` on the command and the event
# session (WHO 1 PDF, 3.3.1), so the reply to a sweep can carry the scope's own WHERE:
# a physical F461 / F455 answered `*#1*00##` with `*1*0*00##` next to the point
# statuses. That is the frame of a real area command too. Scope frames for a scope this
# gateway is asking about, up to this long after the request is closed, are its answer.
RESYNC_REPLY_GRACE_S = 0.5
# Sweeps of one scope, for one commanded state, inside the window before the scope is
# held: it then gets one more sweep once it has been quiet for the window, and nothing
# else until then. Bounds what any reply-shaped frame can cost (another client's
# sweep answered on a shared bus, a gateway quirk not seen yet).
RESYNC_STORM_SWEEPS = 3
RESYNC_STORM_WINDOW_S = 30.0

# Pacing delay between member commands during scope cover fan-out (prevents F422 buffer overflow)
PACED_FANOUT_DELAY = 0.3

# ── Multi-Gateway & Shared Bus Support (Issue #453) ─────────────────────────
CONF_BUS_TOPOLOGY = "bus_topology"
TOPOLOGY_STANDALONE = "standalone"
TOPOLOGY_SHARED = "shared"
TOPOLOGY_OPTIONS = [TOPOLOGY_STANDALONE, TOPOLOGY_SHARED]

CONF_GATEWAY_ROLE = "gateway_role"
ROLE_PRIMARY = "primary"
ROLE_SECONDARY = "secondary"
ROLE_STANDBY = "standby"
ROLE_OPTIONS = [ROLE_PRIMARY, ROLE_SECONDARY, ROLE_STANDBY]

CONF_PRIMARY_GATEWAY = "primary_gateway"
CONF_DELEGATED_WHOS = "delegated_whos"
ISSUE_SHARED_BUS_DETECTED = "shared_bus_detected"
ISSUE_GATEWAY_FAILOVER = "gateway_failover_active"
ISSUE_PRIMARY_GATEWAY_MISSING = "primary_gateway_missing"

# Shared-bus detection. The #453 traces (F454 + MH202 on one bus) put the same
# physical frame on both event sessions 4-47 ms apart.
SHARED_BUS_TX_ECHO_S = 1.5
SHARED_BUS_EVIDENCE_COUNT = 3
SHARED_BUS_EVIDENCE_WINDOW_S = 600.0


def eight_bits_to_percent(value: int) -> int:
    """Convert an 8-bit brightness (0-255) to percentage (0-100)."""
    return int(round((value * 100) / 255, 0))


def eight_bits_to_min_percent(value: int) -> int:
    """Like :func:`eight_bits_to_percent`, but 1..2 of 255 is 1 %, never 0 %.

    Level 0 % cannot be sent as a dimension 1 level (gateways NACK ``*#1*WHERE*#1*100*0##``),
    so a non-zero brightness must stay "on at minimum".
    """
    return max(1, eight_bits_to_percent(value)) if value > 0 else 0


def percent_to_eight_bits(value: int) -> int:
    """Convert a percentage (0-100) to 8-bit brightness (0-255)."""
    return int(round((value * 255) / 100, 0))


# BTicino libqtdevices dimmerLevelTo100 mapping for WHO=1 coarse WHAT 2..10 presets
# (mirrors OWNd.message.COARSE_PRESET_TO_PERCENT while OWNd==2.0.0b11 is pinned;
# corroborated on physical F414 and F418U2 dimmers, #466 / #767).
COARSE_PRESET_TO_PERCENT: dict[int, int] = {
    2: 1,
    3: 10,
    4: 20,
    5: 30,
    6: 40,
    7: 50,
    8: 60,
    9: 75,
    10: 100,
}


SERVICE_TURN_ON_TIMED = "turn_on_timed"

PRESET_TIMERS: dict[float, int] = {
    0.5: 18,
    30.0: 17,
    60.0: 11,
    120.0: 12,
    180.0: 13,
    240.0: 14,
    300.0: 15,
    900.0: 16,
}

SUPPORTED_GATEWAY_MODELS = [
    "MyHomeServer1",
    "F454",
    "F459",
    "F455",
    "F450",
    "MH202",
    "MH200N",
    "MH200",
    "MH201",
    "F453AV",
    "F453",
    "F452",
    "F452V",
    "F460",
    "F461",
    "3488",
    "067259",
    "AM4890",
    "H4890",
    "LN4890",
    "LN4890A",
    "067292",
    "573958",
    "078479",
    "H4684",
    "Generic",
]

# WHO=13 dimension 15 ("MODEL REQUEST", *#13**15*MODEL##) device-type codes.
#
# Official table - BTicino "OpenWebNet_Community_2_device" v1.0.0 (2006-06-13),
# section 1.2.6, reproduced completely. It predates every gateway sold after
# 2006 (F454, F455, MH200N, MH202, MyHOMEServer1 ...), which therefore reuse or
# invent codes: dimension 15 can CORROBORATE an identity, it can never establish
# one for a modern gateway. Identification precedence lives in
# MyHOMEGatewayHandler (SSDP announcement > user's choice > WHO=13).
WHO13_OFFICIAL_DEVICE_TYPES = {
    "2": "MHServer",
    "4": "MH200",
    "6": "F452",
    "7": "F452V",
    "11": "MHServer2",
    "13": "H4684",
}
# Codes seen on real hardware in this project, with the evidence. A value is the
# tuple of every name the code has been seen answering to; the first entry is
# the name a gateway gets labelled with.
#   200: Confirmed on physical hardware for F454 (PR #420 sweep, firmware 2.0.51;
#        earlier in issue #370 with SSDP), MH202 (PR #420 sweep, firmware 1.0.21),
#        MyHOMEServer1 (PR #420 trace, firmware 2.87.13; earlier in issue
#        #292/#297), H4890 (issue #466 sweep, firmware 4.0.15), F461 (issue
#        #466 comment 5870342995 sweep, firmware 2.0.11; reported without
#        diagnostics in issue #370), MH201 (firmware 3.3.6, 3.6.27; OWNd#116),
#        3488 (live capture, firmware 3.2.5; also emulated 3488/030205), F455
#        (live firmware 1.0.76, corpus issue #466; also bare-metal 1.1.2
#        0x080116b6), and F459 (live firmware 2.1.5, corpus; also emulated
#        F459/020105). Emulated F450/020010 and F460/020012 also hardcode `200`
#        via `<object_model_15_not_managed>1</object_model_15_not_managed>`,
#        but stay out of this tuple until a physical capture supplies their
#        WHO=1013 OBJECT_MODEL codes.
#        Shared across modern gateway families (not all Linux-based, e.g. F455/MH201),
#        so it identifies none of them (see WHO13_SHARED_DEVICE_TYPES).
#        It contradicts legacy gateways (e.g. MH200/F452), but only as field evidence.
#    12: Confirmed on physical BTicino F453AV firmware 3.0.14 (corpus issue #619)
#        and Gen 1 bt_device hardcoded table (H4684 0x20031a8 / MH200 0xb0d0).
#    16: Confirmed on physical BTicino F453 gateway (Discussion #856 comment
#        19587072, firmware 2.0.10, kernel 2.3.8, distro 3.0.1; UPnP modelName
#        `F453`) and Gen 1 bt_device table.
#    17..20: Confirmed in Gen 1 bt_device hardcoded `<machine>` table
#        (H4684 0x20031a8 / MH200 0xb0d0); code 20 (LGRH4684) also in corpus.
#    23: Confirmed on physical BTicino H/L4684 touchscreen gateway (issue #466
#        comment 6398442412, firmware 6.0.11, kernel 2.6.2, distro 6.0.0; UPnP
#        modelName `H/L4684`, distinct from 2006 spec code `13` on FW 2.0.54;
#        also `H4684_IP` in MH200 0xb0d0).
#    27: Confirmed in bare-metal L4686SDK firmware 1.20.1 (`*#13*0*15##` ->
#        `*#13**15*27##`, 0xA8D4..0xABE5).
#    44: Confirmed on physical BTicino MH200N firmware 1.1.8 (corpus issue #466).
WHO13_OBSERVED_DEVICE_TYPES: dict[str, tuple[str, ...]] = {
    "12": ("F453AV",),
    "16": ("F453",),
    "17": ("INTERF2FIP",),
    "18": ("LGRF452", "F452"),
    "19": ("LGRMH200", "MH200"),
    "20": ("LGRH4684", "H4684", "H/L4684", "L4684"),
    "23": ("H4684", "H/L4684", "L4684"),
    "27": ("L4686SDK",),
    "44": ("MH200N",),
    "200": ("F454", "MyHomeServer1", "MH202", "F461", "H4890", "MH201", "3488", "F455", "F459"),
}
# Codes from an independent implementation: the `device` table of Nmap's
# openwebnet-discovery.nse, whose `device_dimension["Device Type"] = "15"` is this
# same WHO=13 dimension. It has carried these since the script was first committed
# (2017-07-18), predating this project, and nobody here has seen them on a bus:
# they can label a gateway that has no model at all and corroborate one that has,
# but - like field evidence - they never contradict a configured model.
# https://github.com/nmap/nmap/blob/master/scripts/openwebnet-discovery.nse
#
# Its table also carries the six official 2006 codes unchanged, plus `51 -> F454`
# and `200 -> "F454 (new?)"`. F454 firmware 2.0.51 sets
# `<object_model_15_not_managed>1</object_model_15_not_managed>` in
# `stack_open.xml:301` so bt_device hardcodes `200` and leaves specific identity
# to WHO=1013 OBJECT_MODEL `51`; when that flag is `0`, bt_device falls back to
# `hal_get_code()` (`51`), explaining Nmap's historical `51 -> F454` entry.
WHO13_THIRD_PARTY_DEVICE_TYPES: dict[str, tuple[str, ...]] = {
    "15": ("F427",),  # Nmap: "F427 (Gateway Open-KNX)"
    "51": ("F454",),
}
# Codes answered by several distinct models. Such a code is not evidence of any
# model; it is the cue to ask WHO=1013 dimension 1, whose reply settles it
# (identity.py). Every family the code is seen on must have a WHO=1013 code.
WHO13_SHARED_DEVICE_TYPES: frozenset[str] = frozenset({"200"})

# WHO=1013 (Gateway Diagnostic) dimension 1, OBJECT_MODEL: one code per model, as
# listed by @anotherjulien in issue #370 from the OpenWebNet device database.
#
# This is a different identifier space from WHO=13 dimension 15, not a newer
# spelling of it, and the two disagree for the same model: an F453 is 42 here but
# 16 for Nmap, an H4684 is 19 (and 26 for LGRH4684) here but 13 (2006) or 23 (Nmap) there, and no
# WHO=13 code means what 200 means. Some values do coincide (4, 12, 44, 51 ...),
# which is why the tables are kept apart rather than merged on the ones that
# match. This one is consulted only after WHO=13 returned a shared code, and
# outranks it.
# Where the database lists several names for a code, all are kept with the
# BTicino one first, so a gateway announcing any of them over SSDP is
# corroborated rather than contradicted. They are *brand variants of one
# product*, not model numbers or order codes (@anotherjulien in #420): BTicino
# sold the device as F454, Legrand sold the same hardware as 003598. Which name
# to show could in principle follow the BRAND field of a WHO=1013 reply, but
# modern dual-branded gateways answer 5 ("Legrand BTicino"), which does not
# discriminate - so the BTicino name is always the one displayed.
#
# Five codes are confirmed on physical hardware: 51 F454, 5 MH202, and 67
# MyHomeServer1 (PR #420, fixtures under tests/fixtures/plants/pr_420_*), 134
# F461 (issue #466 comment 5870342995, fixtures under
# tests/fixtures/plants/issue_466_f461/), and 10 MH201 (OWNd#116). Codes 19
# (H4684) and 26 (LGRH4684) are confirmed by reverse engineering and live QEMU
# emulation of the bt_device binary from H4684 firmware 2.0.54. The rest of the
# table is from the database, untraced.
#
# A dimension-1 reply is four values, not one (@anotherjulien in #420, from the
# OpenWebNet Encyclopedia's work on MHCatalogue.db):
#
#     *#1013**1*OBJECT_MODEL*N_CONF*BRAND*LINE##
#
# Most modern 200-class gateways traced so far answer `*15*5*0`: N_CONF 15,
# BRAND 5 (Legrand BTicino), LINE 0 (undefined); physical 3488 fw 3.2.5 answers
# `*#1013**1*128*15*1*0##` (N_CONF 15, BRAND 1 BTicino, LINE 0), whereas the
# legacy ETLinux 3.0.1 F453
# (firmware 2.0.10, Discussion #856) answers `*#1013**1*16*0*1*0##` (N_CONF 0,
# BRAND 1 BTicino, LINE 0). N_CONF 15 sits outside the ordinary 0..12 physical
# configurator range and looks like the 0xF sentinel, so its gateway-specific
# meaning stays unresolved. None of the three identifies the model, so only
# OBJECT_MODEL decides the identity; all four are recorded and exported in
# diagnostics (see WHO1013_BRANDS / WHO1013_LINES).
WHO1013_OBJECT_MODELS: dict[str, tuple[str, ...]] = {
    "4": ("MH200",),
    "5": ("MH202", "003535"),
    "8": ("F455", "003594"),
    "10": ("MH201",),
    "12": ("F453AV",),
    "19": ("H4684", "L4684"),
    "26": ("LGRH4684",),
    "30": ("AM4890", "H4890", "573958", "067292", "078479", "HW4890", "LN4890", "LN4890A"),
    "35": ("BMNE500",),
    "38": ("573992",),
    "42": ("F453",),
    "44": ("MH200N", "003565"),
    "51": ("F454", "003598"),
    "52": ("F450", "003597"),
    "54": ("MH4892", "MH4893", "067267", "067268"),
    "55": ("MH4892C", "MH4893C", "067228", "067219"),
    "65": ("F459",),
    "67": ("MyHomeServer1",),
    "105": ("F458", "003599"),
    "132": ("F460",),
    "134": ("F461",),
}
# WHO=1013 dimension 1 OBJECT_MODEL values confirmed on physical hardware that are kept
# out of ``WHO1013_OBJECT_MODELS`` (either absent from MHCatalogue.db's Integration
# Functions table, or kept non-overriding so manual ``MyHomeServer1`` entries stay intact).
#    16: Confirmed on physical BTicino F453 firmware 2.0.10 (Discussion #856
#        comment 19587072, kernel 2.3.8, ETLinux 3.0.1): on `myhome.sweep_bus`,
#        `*#1013*0*1##` answered `*#1013**1*16*0*1*0##`, echoing its WHO=13
#        device type `16` with N_CONF `0`, BRAND `1` (BTicino), LINE `0`
#        rather than MHCatalogue.db's `42`.
#   128: Present in MHCatalogue.db Integration Functions (`AS_ITEM_SYSTEM`, `OWN-DEV-0156`,
#        HOME TOUCH 7 `3488` / `067259`) and confirmed on physical BTicino 3488 firmware
#        3.2.5 (live bus 2 capture, 2026-11-27): `*#13**15##` answered `*#13**15*200##`,
#        `*#13**27##` answered `*#13**27*51#52#56#56##` (ASCII "3488"), and `*#1013**1##`
#        answered `*#1013**1*128*15*1*0##` (N_CONF 15, BRAND 1 = BTicino, LINE 0).
#        Kept here rather than ``WHO1013_OBJECT_MODELS`` so an explicit manual
#        ``MyHomeServer1`` config entry is not silently overwritten.
#   Gen 0 `bt_device` hardcoded diagnostic table (H4684 0x2003194, MH200 0xb0c8):
#        2 MHServer, 6 F452, 7 F452V, 11 MHServer2, 22 F453, 23 INTERF2FIP,
#        24 LGRF452, 25 LGRMH200, 29 H4684_IP (4 MH200, 12 F453AV, 19 H4684,
#        and 26 LGRH4684 are already in ``WHO1013_OBJECT_MODELS``).
WHO1013_OBSERVED_OBJECT_MODELS: dict[str, tuple[str, ...]] = {
    "2": ("MHServer",),
    "6": ("F452",),
    "7": ("F452V",),
    "11": ("MHServer2",),
    "16": ("F453",),
    "22": ("F453",),
    "23": ("INTERF2FIP",),
    "24": ("LGRF452", "F452"),
    "25": ("LGRMH200", "MH200"),
    "29": ("H4684_IP", "H4684", "H/L4684", "L4684"),
    "128": ("3488", "067259"),
}
# WHO=1013 dimension 1, third value: BRAND (MHCatalogue.db EN_BRAND.brand_modobj).
# Only values whose catalogue labels are confirmed are listed; physical F455
# (`*#1013**1*8*15*0*5##`), MH201 (`*#1013**1*10*15*0*5##`), and MH200N
# (`*#1013**1*44*15*0*0##`) also return BRAND `"0"`, which stays unlabelled
# (reported raw as `"0"`) until verified against EN_BRAND:
#   1 -> BTicino (physical F453 fw 2.0.10, Discussion #856: *#1013**1*16*0*1*0##;
#        physical 3488 fw 3.2.5: *#1013**1*128*15*1*0##)
#   5 -> Legrand BTicino (F454, MH202, MyHomeServer1, F461: *15*5*0##; covers both houses)
WHO1013_BRANDS: dict[str, str] = {
    "1": "BTicino",
    "5": "Legrand BTicino",
}
# WHO=1013 dimension 1, fourth value: LINE (product line). Same rule: only values
# whose catalogue labels are confirmed are listed; physical F455 and MH201 also
# return LINE `"5"` (`*15*0*5##`), reported raw until verified against EN_LINE.
WHO1013_LINES: dict[str, str] = {
    "0": "Undefined",
}

# Code -> the model a WHO=13 reply labels a gateway with. Precedence matches
# read_who13() in identity.py: the 2006 specification, then what this project has
# observed, then the third-party table.
GATEWAY_DEVICE_TYPE_MAP: dict[str, str] = {
    **{code: models[0] for code, models in WHO13_THIRD_PARTY_DEVICE_TYPES.items()},
    **{code: models[0] for code, models in WHO13_OBSERVED_DEVICE_TYPES.items()},
    **WHO13_OFFICIAL_DEVICE_TYPES,
}

# How the configured gateway model was established.
IDENTIFICATION_SSDP = "ssdp"        # the gateway announced its modelName over UPnP/SSDP
IDENTIFICATION_MANUAL = "manual"    # the user picked the model in the config flow
IDENTIFICATION_SERIAL = "serial"    # probed over USB/serial (Legrand 3578 / BTicino 3578)
IDENTIFICATION_WHO13 = "who13"      # no model configured; labelled from WHO=13 dimension 15
IDENTIFICATION_UNKNOWN = "unknown"


def central_mode_signal(mac: str, interface: str | None) -> str:
    """The dispatcher signal on which a 99-zone central unit passes its mode to its zones.

    One per bus: the central unit behind an F422 interface runs the zones behind that
    interface, not the zones of the local bus (zone numbers repeat on every bus, #408).
    """
    return f"myhome_central_mode_{mac}_{interface}" if interface else f"myhome_central_mode_{mac}"


def gateway_model_family(model: str | None) -> str:
    """Reduce a model name to its family for identity comparisons.

    ``MH200N`` -> ``MH200``, ``F452V`` -> ``F452``, ``MyHomeServer1`` -> ``MYHOMESERVER1``.
    Trailing letters are variant suffixes the 2006 code table cannot express.
    """
    if not model:
        return ""
    name = str(model).strip().upper().replace(" ", "").replace("-", "").replace("_", "").replace("/", "")
    m = re.match(r"^([A-Z]+\d+)[A-Z]*$", name)
    return m.group(1) if m else name


def build_timed_turn_on_command(
    where: str,
    duration: float | None = None,
    hours: int = 0,
    minutes: int = 0,
    seconds: float = 0,
) -> Any:
    """Build OpenWebNet hardware timer command for WHO=1."""
    from OWNd.message import OWNLightingCommand

    total_seconds = float(duration if duration is not None else 0.0)
    total_seconds += (int(hours) * 3600) + (int(minutes) * 60) + float(seconds)

    if total_seconds <= 0:
        total_seconds = 0.5

    rounded_secs = round(total_seconds, 1)
    if rounded_secs in PRESET_TIMERS:
        what = PRESET_TIMERS[rounded_secs]
        if hasattr(OWNLightingCommand, "switch_on_timed"):
            return OWNLightingCommand.switch_on_timed(where, what)
        return OWNLightingCommand.parse(f"*1*{what}*{where}##")

    int_secs = int(round(total_seconds))
    h = max(0, min(255, int_secs // 3600))
    m = max(0, min(59, (int_secs % 3600) // 60))
    s = max(0, min(59, int_secs % 60))
    if hasattr(OWNLightingCommand, "set_variable_timer"):
        return OWNLightingCommand.set_variable_timer(where, h, m, s)
    return OWNLightingCommand.parse(f"*#1*{where}*#2*{h}*{m}*{s}##")


