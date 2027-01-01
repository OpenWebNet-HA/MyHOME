"""Human-in-the-loop access policy for impulse gates and garage doors.

A WHO=1 impulse relay wired to a gate or garage motor has no notion of
direction: every pulse advances the motor's own open / stop / close / stop
cycle. Home Assistant is not a safety function (force limitation and photocells
in the motor are), so this module only makes sure Home Assistant never *causes*
a dangerous movement:

* Nothing moves on a service call. ``cover.open_cover`` / ``close_cover`` /
  ``stop_cover`` - from a dashboard, voice assistant, widget or automation -
  only create an approval request for an allowed Home Assistant user.
* The request is approved on that user's own phone through an actionable
  notification with ``authenticationRequired`` (iOS, Android 12+: the phone
  must be unlocked), bound to a single-use 128-bit random nonce, the user, the
  door and the direction. A replayed or forged approval does nothing.
* A pulse is only an *open* when the state sensor proves the door is closed.
  In every other state the same pulse can close the door, so the close policy
  applies: confirmed safety devices, a requester on site (or a camera image in
  the approval), a pre-warning that a wall-button press cancels, and a watchdog
  that latches a fault - never an automatic retry - when the door does not
  reach the expected state.
* Anything unknown fails closed: an unavailable sensor, a missing person
  entity, an unavailable block switch.
"""

from __future__ import annotations

import asyncio
import hmac
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum
from typing import Any, Literal, NewType

from homeassistant.const import (
    STATE_HOME,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import CALLBACK_TYPE, Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ALLOWED_USERS,
    CONF_APPROVAL_TIMEOUT,
    CONF_APPROVERS,
    CONF_CAMERA,
    CONF_CLOSE_BLOCK_ENTITY,
    CONF_PREWARN_LIGHT,
    CONF_PREWARN_SECONDS,
    CONF_REMOTE_CLOSE,
    CONF_SAFETY_CHECK_DAYS,
    CONF_SAFETY_DEVICES_VERIFIED,
    CONF_WATCHDOG_MARGIN,
    DOMAIN,
    EVENT_ACCESS_PREWARNING,
    LOGGER,
)

EVENT_NOTIFICATION_ACTION = "mobile_app_notification_action"
ACTION_PREFIX = "MYHOME_ACCESS_"
NOTIFICATION_GROUP = "myhome_access"

LocalizedText = NewType("LocalizedText", str)
_CLEAR_NOTIFICATION = LocalizedText("clear_notification")
CancelReasonKey = Literal[
    "access_notify_cancel_reason_stop",
    "access_notify_cancel_reason_user",
    "access_notify_cancel_reason_wall_button",
]

DEFAULT_SAFETY_CHECK_DAYS = 31
DEFAULT_PREWARN_SECONDS = 5.0
DEFAULT_WATCHDOG_MARGIN = 10.0
DEFAULT_APPROVAL_TIMEOUT = 60.0
DEFAULT_MAX_FAILED_PINS = 3
DEFAULT_LOCKOUT_SECONDS = 300.0


class Intent(StrEnum):
    """What the requester asked for."""

    OPEN = "open"
    CLOSE = "close"
    STOP = "stop"


class PulseOutcome(StrEnum):
    """What became of a pulse the cover was asked to send.

    ``NOT_SENT``: zero bytes reached the gateway (deadband, another pulse being
    written, the relay of the pulse before could not be released, the send queue
    refused the frame, or the command session failed to connect / the frame was
    withdrawn before writing). The door did not move because of this request.
    ``UNCONFIRMED``: the frame was handed to the gateway and its confirmation never
    came (NACK, acknowledgement timeout, session lost, write timeout). The relay may or
    may not have switched: the door has to be treated as possibly moving.
    """

    CONFIRMED = "confirmed"
    NOT_SENT = "not_sent"
    UNCONFIRMED = "unconfirmed"


class Effect(StrEnum):
    """What a pulse can physically do given the known door state."""

    OPEN = "open"
    MAY_CLOSE = "may_close"


class Phase(StrEnum):
    """Lifecycle of one access operation."""

    IDLE = "idle"
    PENDING = "pending_approval"
    PREWARNING = "prewarning"
    MONITORING = "monitoring"
    FAULT = "fault"


class RemoteClose(StrEnum):
    """When a pulse that can close the door may be sent from Home Assistant."""

    NEVER = "never"
    AT_HOME = "at_home"
    WITH_CAMERA = "with_camera"


class AccessDenied(ServiceValidationError):
    """An access request or approval was refused by the policy."""


class AccessExecutionAborted(Exception):
    """An approved access execution was aborted in the background after approval."""

    def __init__(
        self,
        message: str,
        *,
        reason_key: str | None = None,
        placeholders: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_key = reason_key
        self.placeholders = placeholders


@dataclass(frozen=True)
class AccessConfig:
    """Validated access policy of one impulse cover (see ``validate.access_schema``)."""

    allowed_users: tuple[str, ...] = ()
    approvers: Mapping[str, str] = field(default_factory=dict)
    remote_close: RemoteClose = RemoteClose.NEVER
    safety_devices_verified: date | None = None
    safety_check_days: int = DEFAULT_SAFETY_CHECK_DAYS
    camera: str | None = None
    prewarn_light: str | None = None
    prewarn_seconds: float = DEFAULT_PREWARN_SECONDS
    close_block_entity: str | None = None
    watchdog_margin: float = DEFAULT_WATCHDOG_MARGIN
    approval_timeout: float = DEFAULT_APPROVAL_TIMEOUT
    pin_code: str | None = None
    max_failed_pins: int = DEFAULT_MAX_FAILED_PINS
    lockout_seconds: float = DEFAULT_LOCKOUT_SECONDS

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any] | None, pin_code: str | None = None) -> AccessConfig:
        """Build the policy from the ``access`` block of a cover (``None``: nobody is allowed)."""
        cfg = cfg or {}
        verified = cfg.get(CONF_SAFETY_DEVICES_VERIFIED)
        return cls(
            allowed_users=tuple(str(u) for u in cfg.get(CONF_ALLOWED_USERS, ())),
            approvers={str(k): str(v) for k, v in (cfg.get(CONF_APPROVERS) or {}).items()},
            remote_close=RemoteClose(str(cfg.get(CONF_REMOTE_CLOSE, RemoteClose.NEVER))),
            safety_devices_verified=verified if isinstance(verified, date) else None,
            safety_check_days=int(cfg.get(CONF_SAFETY_CHECK_DAYS, DEFAULT_SAFETY_CHECK_DAYS)),
            camera=cfg.get(CONF_CAMERA),
            prewarn_light=cfg.get(CONF_PREWARN_LIGHT),
            prewarn_seconds=float(cfg.get(CONF_PREWARN_SECONDS, DEFAULT_PREWARN_SECONDS)),
            close_block_entity=cfg.get(CONF_CLOSE_BLOCK_ENTITY),
            watchdog_margin=float(cfg.get(CONF_WATCHDOG_MARGIN, DEFAULT_WATCHDOG_MARGIN)),
            approval_timeout=float(cfg.get(CONF_APPROVAL_TIMEOUT, DEFAULT_APPROVAL_TIMEOUT)),
            pin_code=pin_code,
        )

    def safety_check_due(self) -> date | None:
        """Date the periodic photocell / force test falls due (``None``: never confirmed)."""
        if self.safety_devices_verified is None:
            return None
        return self.safety_devices_verified + timedelta(days=self.safety_check_days)


def classify(intent: Intent, state_sensor: str | None, sensor_state: str | None) -> Effect:
    """Decide what a pulse can do, or refuse it.

    Only a door the sensor reports *closed* is opened by a pulse. Without a
    sensor the direction is unknown, so every pulse can close the door. A
    configured sensor that does not report ``on`` / ``off`` refuses everything.
    """
    if state_sensor is None:
        return Effect.MAY_CLOSE
    if sensor_state not in (STATE_ON, STATE_OFF):
        raise AccessDenied(
            f"State sensor {state_sensor} is not reporting ({sensor_state}); refusing to pulse",
            translation_domain=DOMAIN,
            translation_key="access_sensor_not_reporting",
            translation_placeholders={"sensor": state_sensor, "state": str(sensor_state)},
        )
    if sensor_state == STATE_OFF:
        if intent is Intent.OPEN:
            return Effect.OPEN
        raise AccessDenied(
            "The door is closed; a pulse would open it",
            translation_domain=DOMAIN,
            translation_key="access_door_closed",
        )
    if intent is Intent.OPEN:
        raise AccessDenied(
            "The door is not closed; a pulse could close it",
            translation_domain=DOMAIN,
            translation_key="access_door_not_closed",
        )
    return Effect.MAY_CLOSE


def _same(a: str | None, b: str | None) -> bool:
    """Constant-time comparison of two secrets (``None`` never matches)."""
    if a is None or b is None:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@dataclass
class PendingRequest:
    """One approval request in flight. The nonce never leaves memory except to the approver's phone."""

    nonce: str
    user_id: str
    intent: Intent
    effect: Effect
    created: float
    notify_service: str
    at_home: bool


class AccessController:
    """Approval, pre-warning and watchdog state machine of one impulse cover."""

    def __init__(
        self,
        hass: HomeAssistant | None,
        *,
        name: str,
        config: AccessConfig,
        state_sensor: str | None,
        travel_time: float,
        send_pulse: Callable[[Intent, Effect], Awaitable[PulseOutcome]],
        publish: Callable[[], None],
        entity_id: Callable[[], str | None],
    ) -> None:
        self.hass = hass
        self._name = name
        self.config = config
        self._state_sensor = state_sensor
        self._travel_time = travel_time
        self._send_pulse = send_pulse
        self._publish = publish
        self._entity_id = entity_id

        self.phase = Phase.IDLE
        self.fault_reason: str | None = None
        self._pending: PendingRequest | None = None
        self._unsub_action: CALLBACK_TYPE | None = None
        self._unsub_expiry: CALLBACK_TYPE | None = None
        self._unsub_watchdog: CALLBACK_TYPE | None = None
        self._cancel_event: asyncio.Event | None = None
        # Not None while the approved pulse is on its way to the bus: handed to the
        # gateway, outcome unknown. Nothing can be cancelled any more and nothing is
        # supervised yet; set (and dropped) once the phase says what became of it.
        self._pulse_outcome: asyncio.Event | None = None
        self._pulse_sent = PulseOutcome.NOT_SENT
        # The intent of the approved pulse behind ``_pulse_outcome``; read only with it.
        self._pulse_intent: Intent | None = None
        # Every task this controller started and that still runs (the execution of an
        # approved request, notifications): all of them end with the entity.
        self._tasks: set[asyncio.Task[Any]] = set()
        self._failed_pins: dict[str, tuple[int, float]] = {}
        self._expected_sensor_state: str | None = None

    # ── Public API ───────────────────────────────────────────────────────

    def attributes(self) -> dict[str, Any]:
        """State attributes; never contains a nonce or a PIN."""
        due = self.config.safety_check_due()
        return {
            "access_phase": str(self.phase),
            "remote_close": str(self.config.remote_close),
            "safety_check_due": due.isoformat() if due else None,
            "fault_reason": self.fault_reason,
            "pin_protected": self.config.pin_code is not None,
        }

    @callback
    def _settle(self) -> None:
        """Return to rest: FAULT while a fault is latched, else IDLE."""
        self.phase = Phase.FAULT if self.fault_reason is not None else Phase.IDLE
        self._publish()

    async def async_request(self, intent: Intent, context: Context | None) -> None:
        """Create an approval request for ``intent``; raises :class:`AccessDenied` when refused."""
        hass = self._require_hass()
        user_id = context.user_id if context is not None else None
        if intent is Intent.STOP and self.phase in (Phase.PENDING, Phase.PREWARNING, Phase.MONITORING):
            # Stopping a door that is about to move or moving is never withheld, whoever asks.
            if await self._async_stop_now():
                return
            # The pulse went out while this stop waited for it and nothing supervises the
            # door (no state sensor): the stop is the ordinary request it would have been
            # a moment later, never a silent success.
        if self.phase in (Phase.PENDING, Phase.PREWARNING, Phase.MONITORING):
            raise AccessDenied(
                f"{self._name}: another operation is in progress ({self.phase})",
                translation_domain=DOMAIN,
                translation_key=(
                    "access_operation_pending_approval"
                    if self.phase is Phase.PENDING
                    else "access_operation_prewarning"
                    if self.phase is Phase.PREWARNING
                    else "access_operation_monitoring"
                ),
                translation_placeholders={"name": self._name},
            )
        self._check_user(user_id)
        assert user_id is not None  # _check_user refuses None
        self._check_lockout(user_id)
        effect = classify(intent, self._state_sensor, self._sensor_state())
        at_home = self._is_home(user_id)
        if effect is Effect.MAY_CLOSE:
            self._check_close_allowed(at_home)

        pending = PendingRequest(
            nonce=secrets.token_urlsafe(16),
            user_id=user_id,
            intent=intent,
            effect=effect,
            created=time.monotonic(),
            notify_service=self.config.approvers[user_id],
            at_home=at_home,
        )
        self._pending = pending
        self.phase = Phase.PENDING
        self._unsub_action = hass.bus.async_listen(EVENT_NOTIFICATION_ACTION, self._on_action)
        self._unsub_expiry = async_call_later(hass, self.config.approval_timeout, self._on_expired)
        try:
            await self._notify_approval(pending)
        except Exception as err:
            self._clear_pending()
            self._settle()
            raise HomeAssistantError(
                f"{self._name}: could not send the approval request: {err}",
                translation_domain=DOMAIN,
                translation_key="access_approval_notify_failed",
                translation_placeholders={"name": self._name, "error": str(err)},
            ) from err
        LOGGER.info("%s: %s requested by user %s, waiting for approval", self._name, intent, user_id)
        self._publish()

    async def _async_stop_now(self) -> bool:
        """Drop a pending request or pre-warning, or pulse a moving door to a stop, without approval.

        Returns False in one case only: the stop arrived while the approved pulse was
        being written, that pulse was handed to the gateway, and the door is not
        supervised afterwards (no state sensor). When that approved pulse was itself a
        STOP, the stop asked for is the one that was just written and shares its fate:
        True when the gateway confirmed it, an error when it did not, and no second pulse
        or approval either way.
        """
        if self.cancel("stop requested", reason_key="access_notify_cancel_reason_stop"):
            return True
        if (outcome := self._pulse_outcome) is not None:
            # The approved pulse is with the gateway and can neither be cancelled nor,
            # safely, withdrawn (a frame already written would move the door with nobody
            # supervising it). Wait for its fate - the write is bounded by the cover -
            # and stop the door if it started or may have started, instead of returning
            # as if it had been stopped.
            in_flight = self._pulse_intent
            await outcome.wait()
            sent = self._pulse_sent
            if sent is PulseOutcome.NOT_SENT:
                LOGGER.info("%s: stop requested while the pulse was being sent; it was not sent, nothing moves", self._name)
                return True
            if in_flight is Intent.STOP:
                if sent is PulseOutcome.CONFIRMED:
                    LOGGER.info("%s: stop requested while a stop was being sent; the stop asked for is the one just sent", self._name)
                    return True
                raise self._stop_unconfirmed()
            if self.phase is not Phase.MONITORING:
                return False
        if self.phase is not Phase.MONITORING:
            return True  # pragma: no cover - the request moved on between the check and here
        sent = await self._send_pulse(Intent.STOP, Effect.MAY_CLOSE)
        if not self._supervising():
            # Settled while this stop was being written: another stop that this one joined,
            # or the contact reached the expected state.
            return True
        if sent is PulseOutcome.NOT_SENT:
            # Still moving and still supervised: the watchdog keeps running.
            raise HomeAssistantError(
                f"{self._name}: the stop pulse was not sent",
                translation_domain=DOMAIN,
                translation_key="impulse_stop_not_sent",
                translation_placeholders={"name": self._name},
            )
        if sent is PulseOutcome.UNCONFIRMED:
            raise self._stop_unconfirmed()
        self._cancel_watchdog()
        LOGGER.info("%s: stopped while moving", self._name)
        self._settle()
        self._spawn(
            self._notify_all_key(
                "access_notify_stopped",
                f"{self._name}: stopped",
                {"name": self._name},
            )
        )
        return True

    def _supervising(self) -> bool:
        """Whether the door is under the watchdog, read afresh (the phase changes across an await)."""
        return self.phase is Phase.MONITORING

    def _stop_unconfirmed(self) -> HomeAssistantError:
        """The error of a stop pulse the gateway did not confirm; supervision, if any, keeps running."""
        return HomeAssistantError(
            f"{self._name}: the stop pulse was not confirmed by the gateway; the door may still be moving: check it",
            translation_domain=DOMAIN,
            translation_key="impulse_stop_unconfirmed",
            translation_placeholders={"name": self._name},
        )

    @callback
    def restore_fault(self, reason: str) -> None:
        """Re-latch a fault that was active before a restart or reload (cleared only on site)."""
        self.fault_reason = reason
        self._settle()

    @callback
    def cancel(self, reason: str, *, reason_key: CancelReasonKey) -> bool:
        """Cancel a pending request or a running pre-warning. Returns True if something was cancelled."""
        if self.phase is Phase.PENDING and self._pending is not None:
            pending = self._pending
            self._clear_pending()
            self._settle()
            self._spawn(self._cancel_and_notify(pending.notify_service, reason, reason_key=reason_key))
            return True
        if self.phase in (Phase.PENDING, Phase.PREWARNING) and self._cancel_event is not None:
            self._cancel_event.set()
            return True
        return False

    @callback
    def on_sensor_state(self, state_str: str | None) -> None:
        """Settle supervision immediately once the state sensor reaches the expected state."""
        if (
            self.phase is Phase.MONITORING
            and self._expected_sensor_state is not None
            and state_str == self._expected_sensor_state
        ):
            self._cancel_watchdog()
            self._settle()

    @callback
    def on_external_impulse(self) -> bool:
        """End active movement supervision when an external wall button actuates the relay."""
        if self.phase is Phase.MONITORING:
            self._cancel_watchdog()
            self._settle()
            return True
        return False

    async def async_cancel(self, context: Context | None) -> None:
        """Service entry: an allowed user cancels the pending request or pre-warning."""
        user_id = context.user_id if context is not None else None
        if user_id is not None:
            self._check_user(user_id)
        if not self.cancel("cancelled by user", reason_key="access_notify_cancel_reason_user"):
            raise AccessDenied(
                f"{self._name}: nothing to cancel",
                translation_domain=DOMAIN,
                translation_key="access_nothing_to_cancel",
                translation_placeholders={"name": self._name},
            )

    async def async_acknowledge_fault(self, context: Context | None) -> None:
        """Clear a latched fault; only an allowed user who is at home (on site) may do so."""
        user_id = context.user_id if context is not None else None
        self._check_user(user_id)
        assert user_id is not None
        if self.fault_reason is None:
            raise AccessDenied(
                f"{self._name}: there is no fault to acknowledge",
                translation_domain=DOMAIN,
                translation_key="access_no_fault",
                translation_placeholders={"name": self._name},
            )
        if self.phase is not Phase.FAULT:
            raise AccessDenied(
                f"{self._name}: wait until the current operation has finished",
                translation_domain=DOMAIN,
                translation_key="access_wait_operation_finish",
                translation_placeholders={"name": self._name},
            )
        if not self._is_home(user_id):
            raise AccessDenied(
                f"{self._name}: a fault can only be acknowledged on site (person must be home)",
                translation_domain=DOMAIN,
                translation_key="access_fault_acknowledge_on_site",
                translation_placeholders={"name": self._name},
            )
        LOGGER.warning("%s: fault '%s' acknowledged by user %s", self._name, self.fault_reason, user_id)
        self.fault_reason = None
        self._settle()

    async def async_shutdown(self) -> None:
        """Cancel every timer, listener and task (entity removal)."""
        self._clear_pending()
        self._cancel_watchdog()
        if self._cancel_event is not None:
            self._cancel_event.set()
        tasks = [task for task in self._tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancel_watchdog()
        self._settle()

    # ── Policy checks ────────────────────────────────────────────────────

    def _require_hass(self) -> HomeAssistant:
        if self.hass is None:
            raise HomeAssistantError(
                f"{self._name}: not attached to Home Assistant",
                translation_domain=DOMAIN,
                translation_key="access_not_attached",
                translation_placeholders={"name": self._name},
            )
        return self.hass

    def _check_user(self, user_id: str | None) -> None:
        if user_id is None:
            raise AccessDenied(
                f"{self._name}: automations, scripts and integrations may not operate this door; "
                "a person must request it",
                translation_domain=DOMAIN,
                translation_key="access_person_required",
                translation_placeholders={"name": self._name},
            )
        if user_id not in self.config.allowed_users or user_id not in self.config.approvers:
            raise AccessDenied(
                f"{self._name}: this user is not allowed to operate this door",
                translation_domain=DOMAIN,
                translation_key="access_user_not_allowed",
                translation_placeholders={"name": self._name},
            )

    def _check_lockout(self, user_id: str) -> None:
        fails, until = self._failed_pins.get(user_id, (0, 0.0))
        if until > 0.0 and time.monotonic() >= until:
            self._failed_pins.pop(user_id, None)
            return
        if fails >= self.config.max_failed_pins:
            raise AccessDenied(
                f"{self._name}: too many wrong PINs; try again later",
                translation_domain=DOMAIN,
                translation_key="access_pin_lockout",
                translation_placeholders={"name": self._name},
            )

    def _check_close_allowed(self, at_home: bool) -> None:
        cfg = self.config
        if self.phase is Phase.FAULT:
            raise AccessDenied(
                f"{self._name}: the last movement ended in a fault ({self.fault_reason}); acknowledge it on site first",
                translation_domain=DOMAIN,
                translation_key="access_fault_active",
                translation_placeholders={"name": self._name},
            )
        if cfg.remote_close is RemoteClose.NEVER:
            raise AccessDenied(
                f"{self._name}: a pulse here can close the door, and closing from Home Assistant is disabled",
                translation_domain=DOMAIN,
                translation_key="access_remote_close_disabled",
                translation_placeholders={"name": self._name},
            )
        due = cfg.safety_check_due()
        if due is None:
            raise AccessDenied(
                f"{self._name}: the door's safety devices (photocells, force limit) are not confirmed",
                translation_domain=DOMAIN,
                translation_key="access_safety_devices_unconfirmed",
                translation_placeholders={"name": self._name},
            )
        if dt_util.now().date() > due:
            due_str = due.isoformat()
            raise AccessDenied(
                f"{self._name}: the periodic safety test was due on {due_str}",
                translation_domain=DOMAIN,
                translation_key="access_safety_test_overdue",
                translation_placeholders={"name": self._name, "due_date": due_str},
            )
        if cfg.close_block_entity is not None:
            block = self.hass.states.get(cfg.close_block_entity) if self.hass is not None else None
            if block is None or block.state != STATE_OFF:
                block_state = block.state if block is not None else "missing"
                raise AccessDenied(
                    f"{self._name}: closing is blocked by {cfg.close_block_entity} ({block_state})",
                    translation_domain=DOMAIN,
                    translation_key="access_close_blocked",
                    translation_placeholders={
                        "name": self._name,
                        "entity_id": cfg.close_block_entity,
                        "state": block_state,
                    },
                )
        if not at_home:
            if cfg.remote_close is RemoteClose.AT_HOME:
                raise AccessDenied(
                    f"{self._name}: a pulse that can close the door needs you at home, in sight of the door",
                    translation_domain=DOMAIN,
                    translation_key="access_close_requires_home",
                    translation_placeholders={"name": self._name},
                )
            if cfg.camera is None:
                raise AccessDenied(
                    f"{self._name}: closing from away needs a camera image of the door",
                    translation_domain=DOMAIN,
                    translation_key="access_close_requires_camera",
                    translation_placeholders={"name": self._name},
                )

    def _sensor_state(self) -> str | None:
        if self._state_sensor is None or self.hass is None:
            return None
        state = self.hass.states.get(self._state_sensor)
        return state.state if state is not None else None

    def _is_home(self, user_id: str) -> bool:
        if self.hass is None:
            return False
        for person in self.hass.states.async_all("person"):
            if person.attributes.get("user_id") == user_id:
                return person.state == STATE_HOME
        return False

    # ── Approval flow ────────────────────────────────────────────────────

    def _action_ids(self, pending: PendingRequest) -> tuple[str, str]:
        return f"{ACTION_PREFIX}APPROVE_{pending.nonce}", f"{ACTION_PREFIX}DENY_{pending.nonce}"

    def _tag(self) -> str:
        return f"{NOTIFICATION_GROUP}_{self._entity_id() or self._name}"

    async def _async_translations(self, category: str) -> Mapping[str, str]:
        """Return localized ``category`` strings for ``hass.config.language``, or empty mapping."""
        if self.hass is None:
            return {}
        language = self.hass.config.language or "en"
        try:
            return await async_get_translations(self.hass, language, category, (DOMAIN,))
        except Exception:  # noqa: BLE001 - notification rendering must never fail on i18n lookup
            return {}

    @staticmethod
    def _format_translation(
        translations: Mapping[str, str],
        full_key: str,
        fallback: str,
        placeholders: Mapping[str, Any] | None = None,
    ) -> LocalizedText:
        """Render ``full_key`` from ``translations`` with ``placeholders``, falling back to ``fallback``."""
        template = translations.get(full_key)
        if not template:
            return LocalizedText(fallback)
        try:
            return LocalizedText(template.format(**(placeholders or {})))
        except (KeyError, ValueError, IndexError):
            return LocalizedText(fallback)

    @classmethod
    def _common(
        cls,
        translations: Mapping[str, str],
        key: str,
        fallback: str,
        placeholders: Mapping[str, Any] | None = None,
    ) -> LocalizedText:
        """Render a ``common`` key from pre-loaded translations, falling back to ``fallback``."""
        return cls._format_translation(
            translations,
            f"component.{DOMAIN}.common.{key}",
            fallback,
            placeholders,
        )

    async def _async_render_common(
        self,
        key: str,
        fallback: str,
        placeholders: Mapping[str, Any] | None = None,
    ) -> LocalizedText:
        """Render a ``common`` notification string in ``hass.config.language``."""
        return self._common(await self._async_translations("common"), key, fallback, placeholders)

    async def _async_format_error(self, err: Exception) -> LocalizedText:
        """Render ``err`` in ``hass.config.language`` when translated, else ``str(err)``."""
        fallback = str(err)
        if isinstance(err, HomeAssistantError) and err.translation_domain == DOMAIN and err.translation_key:
            translations = await self._async_translations("exceptions")
            return self._format_translation(
                translations,
                f"component.{DOMAIN}.exceptions.{err.translation_key}.message",
                fallback,
                err.translation_placeholders,
            )
        if isinstance(err, AccessExecutionAborted) and err.reason_key:
            return await self._async_render_common(err.reason_key, fallback, err.placeholders)
        return LocalizedText(fallback)

    def _describe_key(self, pending: PendingRequest) -> tuple[str, str]:
        if pending.effect is Effect.OPEN:
            return "access_notify_action_open", "open"
        if self._state_sensor is None:
            return "access_notify_action_pulse_unknown", "pulse (direction unknown: it can close)"
        if pending.intent is Intent.STOP:
            return "access_notify_action_stop", "stop"
        return "access_notify_action_close", "close"

    def _describe(self, pending: PendingRequest) -> str:
        return self._describe_key(pending)[1]

    def _describe_localized(
        self, pending: PendingRequest, translations: Mapping[str, str]
    ) -> LocalizedText:
        key, fallback = self._describe_key(pending)
        return self._common(translations, key, fallback)

    async def _user_name(
        self,
        user_id: str,
        translations: Mapping[str, str] | None = None,
    ) -> str:
        hass = self._require_hass()
        user = await hass.auth.async_get_user(user_id)
        if user is not None and user.name:
            return user.name
        if translations is not None:
            return self._common(translations, "access_notify_unknown_user", "unknown user")
        return await self._async_render_common("access_notify_unknown_user", "unknown user")

    async def _notify_approval(self, pending: PendingRequest) -> None:
        approve, deny = self._action_ids(pending)
        tr = await self._async_translations("common")
        what = self._describe_localized(pending, tr)
        closing = pending.effect is Effect.MAY_CLOSE
        approve_title: LocalizedText = (
            self._common(tr, "access_notify_approve_area_clear", f"Area clear - {what}", {"action": what})
            if closing
            else self._common(tr, "access_notify_approve_open", what.capitalize())
        )
        approve_action: dict[str, Any] = {
            "action": approve,
            "title": approve_title,
            "authenticationRequired": True,
            "destructive": closing,
        }
        if self.config.pin_code is not None:
            pin_placeholder: LocalizedText = self._common(tr, "access_notify_pin_placeholder", "PIN")
            approve_action.update(
                {
                    "behavior": "textInput",
                    "textInputButtonTitle": approve_title,
                    "textInputPlaceholder": pin_placeholder,
                }
            )
        user = await self._user_name(pending.user_id, tr)
        timeout = str(int(self.config.approval_timeout))
        msg_placeholders = {"user": user, "action": what, "name": self._name, "timeout": timeout}
        message: LocalizedText = (
            self._common(
                tr,
                "access_notify_approval_message_closing",
                f"{user} asks to {what} {self._name}. Approve only if the door area is clear. Expires in {timeout} s.",
                msg_placeholders,
            )
            if closing
            else self._common(
                tr,
                "access_notify_approval_message",
                f"{user} asks to {what} {self._name}. Expires in {timeout} s.",
                msg_placeholders,
            )
        )
        cancel_title: LocalizedText = self._common(tr, "access_notify_cancel_button", "Cancel")
        title: LocalizedText = self._common(
            tr, "access_notify_approval_title", f"{self._name}: approve {what}?", {"name": self._name, "action": what}
        )
        data: dict[str, Any] = {
            "actions": [approve_action, {"action": deny, "title": cancel_title}],
            "tag": self._tag(),
            "group": NOTIFICATION_GROUP,
            "ttl": 0,
            "priority": "high",
            "push": {"interruption-level": "time-sensitive"},
        }
        if self.config.camera is not None:
            data["image"] = f"/api/camera_proxy/{self.config.camera}"
        await self._call_notify(pending.notify_service, message, title=title, data=data)

    async def _call_notify(
        self,
        service: str,
        message: LocalizedText,
        *,
        title: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        hass = self._require_hass()
        domain, _, name = service.partition(".")
        payload: dict[str, Any] = {"message": message}
        if title is not None:
            payload["title"] = title
        if data is not None:
            payload["data"] = data
        await hass.services.async_call(domain, name, payload, blocking=True)

    async def _notify(self, service: str, message: LocalizedText) -> None:
        """Best-effort status message; a failing notifier never changes the outcome."""
        try:
            await self._call_notify(service, message, title=self._name)
        except Exception as err:  # noqa: BLE001 - status messages are best effort
            LOGGER.warning("%s: could not send status notification: %s", self._name, err)

    async def _notify_key(
        self,
        service: str,
        key: str,
        fallback: str,
        placeholders: Mapping[str, Any] | None = None,
    ) -> None:
        await self._notify(service, await self._async_render_common(key, fallback, placeholders))

    async def _notify_all(self, message: LocalizedText) -> None:
        for service in sorted(set(self.config.approvers.values())):
            await self._notify(service, message)

    async def _notify_all_key(
        self,
        key: str,
        fallback: str,
        placeholders: Mapping[str, Any] | None = None,
    ) -> None:
        await self._notify_all(await self._async_render_common(key, fallback, placeholders))

    async def _clear_notification(self, service: str) -> None:
        try:
            await self._call_notify(service, _CLEAR_NOTIFICATION, data={"tag": self._tag()})
        except Exception as err:  # noqa: BLE001 - clearing is cosmetic
            LOGGER.debug("%s: could not clear notification: %s", self._name, err)

    async def _cancel_and_notify(
        self,
        service: str,
        reason: str,
        *,
        reason_key: CancelReasonKey,
    ) -> None:
        await self._clear_notification(service)
        tr = await self._async_translations("common")
        localized_reason = self._common(tr, reason_key, reason)
        message: LocalizedText = self._common(
            tr,
            "access_notify_request_cancelled",
            f"{self._name}: request cancelled ({localized_reason})",
            {"name": self._name, "reason": localized_reason},
        )
        await self._notify(service, message)

    @callback
    def _on_expired(self, _now: Any = None) -> None:
        self._unsub_expiry = None
        if self.phase is not Phase.PENDING or self._pending is None:
            return
        pending = self._pending
        self._clear_pending()
        self._settle()
        self._spawn(self._clear_notification(pending.notify_service))
        LOGGER.info("%s: approval request expired", self._name)

    @callback
    def _on_action(self, event: Event) -> None:
        pending = self._pending
        action = event.data.get("action")
        if pending is None or not isinstance(action, str) or not action.startswith(ACTION_PREFIX):
            return
        approve, deny = self._action_ids(pending)
        is_approve, is_deny = _same(action, approve), _same(action, deny)
        if not (is_approve or is_deny):
            return  # another door's request, or a stale one
        if event.context.user_id != pending.user_id:
            # mobile_app fires notification actions with the registration's user;
            # an approval from anyone else is ignored and the request stays pending.
            LOGGER.warning("%s: approval from a different user ignored", self._name)
            return
        self._clear_pending()
        if is_deny:
            self._settle()
            LOGGER.info("%s: request denied on the phone", self._name)
            return
        if self.config.pin_code is not None:
            reply = event.data.get("reply_text")
            if reply is None:
                reply = event.data.get("textInput")
            if reply is None:
                reply = event.data.get("reply")
            if reply is None or str(reply).strip() == "":
                # The app returned no text at all (no input shown, or a client that
                # ignores `behavior: textInput`): nothing was guessed, so it is no failed
                # attempt and cannot lock the approver out. Nothing moves either way.
                self._settle()
                self._spawn(
                    self._notify_key(
                        pending.notify_service,
                        "access_notify_no_pin",
                        f"{self._name}: no PIN received, nothing moved",
                        {"name": self._name},
                    )
                )
                LOGGER.warning("%s: approval carried no PIN text; the notification app did not offer text input", self._name)
                return
            if not _same(str(reply), self.config.pin_code):
                self._register_failed_pin(pending.user_id)
                self._settle()
                self._spawn(
                    self._notify_key(
                        pending.notify_service,
                        "access_notify_wrong_pin",
                        f"{self._name}: wrong PIN, nothing moved",
                        {"name": self._name},
                    )
                )
                return
            self._failed_pins.pop(pending.user_id, None)
        cancel_event = asyncio.Event()
        self._cancel_event = cancel_event
        self._spawn(self._async_execute(pending, cancel_event))

    def _register_failed_pin(self, user_id: str) -> None:
        now = time.monotonic()
        fails, until = self._failed_pins.get(user_id, (0, 0.0))
        if until > 0.0 and now >= until:
            fails = 0
        fails += 1
        self._failed_pins[user_id] = (fails, now + self.config.lockout_seconds)
        LOGGER.warning("%s: wrong PIN from user %s (%d)", self._name, user_id, fails)

    def _clear_pending(self) -> None:
        if self._unsub_action is not None:
            self._unsub_action()
            self._unsub_action = None
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None
        self._pending = None

    def _spawn(self, coro: Awaitable[None]) -> None:
        hass = self._require_hass()
        task: asyncio.Task[Any] = hass.async_create_task(coro)  # type: ignore[arg-type]
        if isinstance(task, asyncio.Task):
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    # ── Execution ────────────────────────────────────────────────────────

    def _revalidate(self, pending: PendingRequest, *, approved: bool = False) -> None:
        """Every check again on the state of *now*: the door may have moved since the request.

        ``approved``: the approval was already accepted in time and the pre-warning has
        run since. ``approval_timeout`` bounds the wait for the approval, not the
        warning that follows it: counting ``prewarn_seconds`` against it refused every
        approval given in the last ``prewarn_seconds`` after the light had flashed, and
        every close at all with ``approval_timeout`` <= ``prewarn_seconds`` (15-300 s and
        3-30 s in ``validate.access_schema``).
        """
        if not approved and time.monotonic() - pending.created > self.config.approval_timeout:
            raise AccessExecutionAborted(
                f"{self._name}: the approval arrived too late",
                reason_key="access_notify_abort_approval_expired",
                placeholders={"name": self._name},
            )
        self._check_user(pending.user_id)
        effect = classify(pending.intent, self._state_sensor, self._sensor_state())
        if effect is not pending.effect:
            raise AccessExecutionAborted(
                f"{self._name}: the door state changed since the request",
                reason_key="access_notify_abort_door_state_changed",
                placeholders={"name": self._name},
            )
        if effect is Effect.MAY_CLOSE:
            self._check_close_allowed(self._is_home(pending.user_id))

    async def _async_execute(
        self, pending: PendingRequest, cancel_event: asyncio.Event
    ) -> None:
        # True once this run gave the phase back (settled) or put the door under the
        # watchdog. While it is False the phase is still PENDING / PREWARNING with nothing
        # pending behind it, a state every later request is refused in and a STOP finds
        # nothing to act on.
        handed_over = False
        try:
            user = await self._user_name(pending.user_id)
            if cancel_event.is_set():
                raise AccessExecutionAborted(
                    f"{self._name}: cancelled before execution",
                    reason_key="access_notify_abort_cancelled_before_execution",
                    placeholders={"name": self._name},
                )
            what = self._describe(pending)
            self._revalidate(pending)
            if pending.effect is Effect.MAY_CLOSE:
                self.phase = Phase.PREWARNING
                self._publish()
                if await self._prewarn(cancel_event):
                    raise AccessExecutionAborted(
                        f"{self._name}: cancelled during the warning",
                        reason_key="access_notify_abort_cancelled_during_warning",
                        placeholders={"name": self._name},
                    )
                self._revalidate(pending, approved=True)
            self._cancel_event = None
            self._pulse_sent = PulseOutcome.NOT_SENT
            self._pulse_intent = pending.intent
            outcome = self._pulse_outcome = asyncio.Event()
            try:
                self._pulse_sent = await self._send_pulse(pending.intent, pending.effect)
            finally:
                # Released on every exit (a cancelled task included); a stop waiting on it
                # runs after this task next yields, when the phase below is settled.
                self._pulse_outcome = None
                outcome.set()
            if self._pulse_sent is PulseOutcome.NOT_SENT:
                raise AccessExecutionAborted(
                    f"{self._name}: the pulse was not sent "
                    "(too soon after the previous one, the relay could not be released, "
                    "or the command session was unavailable)",
                    reason_key="access_notify_abort_pulse_not_sent",
                    placeholders={"name": self._name},
                )
            confirmed = self._pulse_sent is PulseOutcome.CONFIRMED
            if confirmed:
                LOGGER.info("%s: %s executed for user %s", self._name, what, pending.user_id)
            else:
                # Handed to the gateway, never confirmed: the relay may have switched. The
                # door is supervised as if it had, and nobody is told it did not move.
                LOGGER.warning(
                    "%s: %s for user %s was not confirmed by the gateway; supervising as if the door had started",
                    self._name,
                    what,
                    pending.user_id,
                )
            # Supervise first, report second: the door is (or may be) moving now, and only
            # the MONITORING phase lets a STOP pulse it to a halt without approval. A slow
            # notifier must not delay that.
            unverifiable = self._start_watchdog(pending, confirmed=confirmed)
            handed_over = True
            tr = await self._async_translations("common")
            localized_what = self._describe_localized(pending, tr)
            exec_placeholders = {"name": self._name, "action": localized_what, "user": user}
            if confirmed:
                message = self._common(
                    tr, "access_notify_executed", f"{self._name}: {localized_what} by {user}", exec_placeholders
                )
            else:
                message = self._common(
                    tr,
                    "access_notify_unconfirmed",
                    f"{self._name}: {localized_what} by {user}: the gateway did not confirm the pulse. "
                    "The door may or may not have moved: check it.",
                    exec_placeholders,
                )
            await self._notify_all(message)
            if unverifiable:
                await self._notify_all(
                    self._common(
                        tr,
                        "access_notify_unverifiable",
                        f"{self._name}: the result cannot be verified (no state sensor)",
                        {"name": self._name},
                    )
                )
        except (AccessDenied, AccessExecutionAborted) as err:
            self._settle()
            handed_over = True
            reason = await self._async_format_error(err)
            await self._notify_key(
                pending.notify_service,
                "access_notify_not_executed",
                f"Not executed: {reason}",
                {"reason": reason},
            )
            return
        except Exception as err:
            LOGGER.exception("%s: unexpected error during execution: %s", self._name, err)
            self._cancel_watchdog()
            self._settle()
            handed_over = True
            error = await self._async_format_error(err)
            await self._notify_key(
                pending.notify_service,
                "access_notify_execution_failed",
                f"Execution failed: {error}",
                {"error": error},
            )
            return
        finally:
            if self._cancel_event is cancel_event:
                self._cancel_event = None
            if not handed_over:
                # asyncio.CancelledError (this task was cancelled, or something awaited
                # below was) is a BaseException and skips both handlers above. Never
                # leave the controller wedged in an approval nobody can answer.
                self._settle()

    async def _prewarn(self, cancel_event: asyncio.Event) -> bool:
        """Flash the warning light and announce; return True when cancelled."""
        hass = self._require_hass()
        self._cancel_event = cancel_event
        hass.bus.async_fire(
            EVENT_ACCESS_PREWARNING,
            {"entity_id": self._entity_id(), "name": self._name, "seconds": self.config.prewarn_seconds},
        )
        light = self.config.prewarn_light
        original = hass.states.get(light) if light is not None else None
        steps = max(1, int(round(self.config.prewarn_seconds)))
        interval = self.config.prewarn_seconds / steps
        try:
            for _ in range(steps):
                if light is not None:
                    await self._light_call("toggle", light)
                try:
                    await asyncio.wait_for(cancel_event.wait(), interval)
                    break
                except TimeoutError:
                    continue
        finally:
            try:
                if light is not None and original is not None and original.state in (STATE_ON, STATE_OFF):
                    await self._light_call("turn_on" if original.state == STATE_ON else "turn_off", light)
            finally:
                if self._cancel_event is cancel_event:
                    self._cancel_event = None
        # Read only now: cancel() accepts a cancellation for as long as the event exists,
        # which includes the light calls above (a toggle or the restore can take seconds
        # on a slow light). A wall-button press or a stop acknowledged there must not be
        # followed by the pulse: the button already started the door, and a second pulse
        # stops or reverses it (PR 667 review).
        return cancel_event.is_set()

    async def _light_call(self, service: str, entity_id: str) -> None:
        try:
            await self._require_hass().services.async_call("light", service, {"entity_id": entity_id}, blocking=True)
        except Exception as err:  # noqa: BLE001 - the warning light is a courtesy, not a safety function
            LOGGER.warning("%s: warning light %s failed: %s", self._name, entity_id, err)

    def _start_watchdog(self, pending: PendingRequest, *, confirmed: bool = True) -> bool:
        """Supervise the movement just started; return True when it cannot be verified.

        ``confirmed`` False: the gateway did not confirm the pulse. The door is watched
        all the same, but a door that then stays where it was is reported, not latched as
        a fault: the pulse most likely never reached the relay, and a fault says "obstacle".
        """
        hass = self._require_hass()
        if self._state_sensor is None:
            self._settle()
            return True
        if pending.intent is Intent.STOP:
            self._settle()
            return False
        expected = STATE_ON if pending.effect is Effect.OPEN else STATE_OFF
        self._expected_sensor_state = expected
        timeout = self.config.watchdog_margin
        if pending.effect is Effect.MAY_CLOSE:
            timeout += self._travel_time
        self.phase = Phase.MONITORING
        self._publish()

        @callback
        def _expired(_now: Any = None) -> None:
            self._unsub_watchdog = None
            self._expected_sensor_state = None
            if self._sensor_state() == expected:
                self._settle()
                return
            if pending.effect is Effect.OPEN:
                self._settle()
                self._spawn(
                    self._notify_all_key(
                        "access_notify_did_not_open",
                        f"{self._name}: did not start opening",
                        {"name": self._name},
                    )
                )
                return
            if not confirmed:
                self._settle()
                self._spawn(
                    self._notify_all_key(
                        "access_notify_did_not_close_unconfirmed",
                        f"{self._name}: did not close; the gateway had not confirmed the pulse",
                        {"name": self._name},
                    )
                )
                return
            self.fault_reason = "did not close: possible obstacle or reversal"
            self._settle()
            LOGGER.error("%s: %s", self._name, self.fault_reason)
            self._spawn(
                self._notify_all_key(
                    "access_notify_watchdog_alarm",
                    f"ALARM {self._name}: {self.fault_reason}. Closing from Home Assistant is blocked "
                    "until the fault is acknowledged on site.",
                    {"name": self._name},
                )
            )

        self._unsub_watchdog = async_call_later(hass, timeout, _expired)
        return False

    def _cancel_watchdog(self) -> None:
        self._expected_sensor_state = None
        if self._unsub_watchdog is not None:
            self._unsub_watchdog()
            self._unsub_watchdog = None
