"""Tests for the access policy of impulse gates and garage doors (access_policy.py)."""

import asyncio
import time
from datetime import date, timedelta

import pytest
from homeassistant.const import STATE_HOME, STATE_NOT_HOME, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service
from voluptuous import Invalid

from custom_components.myhome.access_policy import (
    ACTION_PREFIX,
    EVENT_NOTIFICATION_ACTION,
    AccessConfig,
    AccessController,
    AccessDenied,
    AccessExecutionAborted,
    Effect,
    Intent,
    PendingRequest,
    Phase,
    PulseOutcome,
    RemoteClose,
    classify,
)
from custom_components.myhome.const import DOMAIN, EVENT_ACCESS_PREWARNING
from custom_components.myhome.validate import cover_schema

SENSOR = "binary_sensor.garage_contact"
NOTIFY = "notify.mobile_app_parent"


async def _user(hass: HomeAssistant, name: str, home: bool | None = True):
    user = await hass.auth.async_create_user(name)
    if home is not None:
        hass.states.async_set(f"person.{name.lower()}", STATE_HOME if home else STATE_NOT_HOME, {"user_id": user.id})
    return user


def _config(user_id: str, **overrides) -> AccessConfig:
    base = dict(
        allowed_users=(user_id,),
        approvers={user_id: NOTIFY},
        remote_close=RemoteClose.AT_HOME,
        safety_devices_verified=dt_util.now().date(),
        prewarn_seconds=0.05,
        watchdog_margin=5.0,
        approval_timeout=60.0,
    )
    base.update(overrides)
    return AccessConfig(**base)


class Harness:
    """A controller plus the pulses it sent."""

    def __init__(self, hass: HomeAssistant, config: AccessConfig, state_sensor: str | None = SENSOR, pulse_ok: bool = True):
        self.pulses: list[tuple[Intent, Effect]] = []
        self.published = 0
        self.pulse_ok = pulse_ok

        async def send_pulse(intent: Intent, effect: Effect) -> PulseOutcome:
            self.pulses.append((intent, effect))
            return PulseOutcome.CONFIRMED if self.pulse_ok else PulseOutcome.NOT_SENT

        def publish() -> None:
            self.published += 1

        self.ctrl = AccessController(
            hass,
            name="Garage 1",
            config=config,
            state_sensor=state_sensor,
            travel_time=15.0,
            send_pulse=send_pulse,
            publish=publish,
            entity_id=lambda: "cover.garage_1",
        )


def _approve_action(calls) -> dict:
    return calls[-1].data["data"]["actions"][0]


async def _press(hass: HomeAssistant, action: str, user_id: str | None, wait: bool = True, **extra) -> None:
    hass.bus.async_fire(EVENT_NOTIFICATION_ACTION, {"action": action, **extra}, context=Context(user_id=user_id))
    if wait:
        await hass.async_block_till_done()
    else:
        await asyncio.sleep(0)


async def _wait_phase(ctrl: AccessController, phase: Phase) -> None:
    for _ in range(200):
        if ctrl.phase is phase:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"phase stayed {ctrl.phase}, expected {phase}")


def _fire(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))


# ── classify ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("intent", "sensor", "state", "expected"),
    [
        (Intent.OPEN, SENSOR, STATE_OFF, Effect.OPEN),
        (Intent.CLOSE, SENSOR, STATE_ON, Effect.MAY_CLOSE),
        (Intent.STOP, SENSOR, STATE_ON, Effect.MAY_CLOSE),
        (Intent.OPEN, None, None, Effect.MAY_CLOSE),
        (Intent.CLOSE, None, None, Effect.MAY_CLOSE),
    ],
)
def test_classify_allowed(intent, sensor, state, expected):
    """Only a door proven closed is opened by a pulse; without a sensor every pulse can close."""
    assert classify(intent, sensor, state) is expected


@pytest.mark.parametrize(
    ("intent", "state", "match", "expected_key", "expected_placeholders"),
    [
        (Intent.CLOSE, STATE_OFF, "would open", "access_door_closed", None),
        (Intent.STOP, STATE_OFF, "would open", "access_door_closed", None),
        (Intent.OPEN, STATE_ON, "could close", "access_door_not_closed", None),
        (
            Intent.OPEN,
            STATE_UNAVAILABLE,
            "not reporting",
            "access_sensor_not_reporting",
            {"sensor": SENSOR, "state": STATE_UNAVAILABLE},
        ),
        (
            Intent.OPEN,
            None,
            "not reporting",
            "access_sensor_not_reporting",
            {"sensor": SENSOR, "state": "None"},
        ),
    ],
)
def test_classify_refused(intent, state, match, expected_key, expected_placeholders):
    """A pulse in the wrong direction or on an unknown state is refused."""
    with pytest.raises(AccessDenied, match=match) as err:
        classify(intent, SENSOR, state)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == expected_key
    assert err.value.translation_placeholders == expected_placeholders


def test_config_from_config_defaults_and_due_date():
    """No access block means nobody is allowed and closing is disabled."""
    cfg = AccessConfig.from_config(None)
    assert cfg.allowed_users == ()
    assert cfg.remote_close is RemoteClose.NEVER
    assert cfg.safety_check_due() is None
    cfg = AccessConfig.from_config(
        {"allowed_users": ["u1"], "approvers": {"u1": NOTIFY}, "remote_close": "with_camera",
         "camera": "camera.drive", "safety_devices_verified": date(2026, 10, 1), "safety_check_days": 10},
        pin_code="4321",
    )
    assert cfg.approvers == {"u1": NOTIFY}
    assert cfg.remote_close is RemoteClose.WITH_CAMERA
    assert cfg.safety_check_due() == date(2026, 10, 11)
    assert cfg.pin_code == "4321"


# ── Who may ask ─────────────────────────────────────────────────────────


async def test_request_refuses_automations_and_strangers(hass: HomeAssistant):
    """Requests without a user (automations) and from users not on the list are refused."""
    parent = await _user(hass, "Parent")
    child = await _user(hass, "Child")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)
    with pytest.raises(AccessDenied, match="a person must request it") as err:
        await h.ctrl.async_request(Intent.OPEN, None)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_person_required"
    assert err.value.translation_placeholders == {"name": "Garage 1"}
    with pytest.raises(AccessDenied, match="a person must request it") as err:
        await h.ctrl.async_request(Intent.OPEN, Context())
    assert err.value.translation_key == "access_person_required"
    with pytest.raises(AccessDenied, match="not allowed") as err:
        await h.ctrl.async_request(Intent.OPEN, Context(user_id=child.id))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_user_not_allowed"
    assert err.value.translation_placeholders == {"name": "Garage 1"}
    assert h.ctrl.phase is Phase.IDLE


async def test_request_without_hass_raises():
    """A controller that is not attached refuses with a clear error."""
    h = Harness(None, _config("u1"))  # type: ignore[arg-type]
    with pytest.raises(HomeAssistantError, match="not attached") as err:
        await h.ctrl.async_request(Intent.OPEN, Context(user_id="u1"))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_not_attached"
    assert err.value.translation_placeholders == {"name": "Garage 1"}


# ── Open flow ───────────────────────────────────────────────────────────


async def test_open_flow_requires_on_phone_approval(hass: HomeAssistant):
    """Open: a request sends an authenticated approval; only the approval pulses the relay."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)

    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert h.ctrl.phase is Phase.PENDING
    assert h.pulses == []
    action = _approve_action(calls)
    assert action["authenticationRequired"] is True
    assert action["destructive"] is False
    assert action["action"].startswith(f"{ACTION_PREFIX}APPROVE_")
    assert len(action["action"]) > len(ACTION_PREFIX) + 20  # carries a random nonce
    assert "image" not in calls[-1].data["data"]
    assert "Parent asks to open Garage 1" in calls[-1].data["message"]

    await _press(hass, action["action"], parent.id)
    await hass.async_block_till_done()
    assert h.pulses == [(Intent.OPEN, Effect.OPEN)]
    assert h.ctrl.phase is Phase.MONITORING
    assert any("open by Parent" in c.data["message"] for c in calls)

    hass.states.async_set(SENSOR, STATE_ON)
    _fire(hass, 6)
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE
    await h.ctrl.async_shutdown()


async def test_open_watchdog_reports_but_does_not_latch(hass: HomeAssistant):
    """A door that did not start opening is reported; it is not a safety fault."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id)
    _fire(hass, 6)
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE
    assert h.ctrl.fault_reason is None
    assert any("did not start opening" in c.data["message"] for c in calls)


async def test_approval_is_single_use_and_bound_to_the_user(hass: HomeAssistant):
    """A replayed approval or one from another user's phone does nothing."""
    parent = await _user(hass, "Parent")
    other = await _user(hass, "Other")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    action = _approve_action(calls)["action"]

    await _press(hass, action, other.id)  # wrong user: ignored, still pending
    await _press(hass, f"{ACTION_PREFIX}APPROVE_forged", parent.id)  # wrong nonce
    await _press(hass, "SOMETHING_ELSE", parent.id)  # not ours
    hass.bus.async_fire(EVENT_NOTIFICATION_ACTION, {}, context=Context(user_id=parent.id))
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.PENDING
    assert h.pulses == []

    await _press(hass, action, parent.id)
    await _press(hass, action, parent.id)  # replay
    assert h.pulses == [(Intent.OPEN, Effect.OPEN)]
    await h.ctrl.async_shutdown()


async def test_deny_and_expiry(hass: HomeAssistant):
    """Cancel on the phone ends the request; an unanswered request expires and clears the notification."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)

    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    deny = calls[-1].data["data"]["actions"][1]["action"]
    await _press(hass, deny, parent.id)
    assert h.ctrl.phase is Phase.IDLE
    assert h.pulses == []

    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    _fire(hass, 61)
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE
    assert calls[-1].data["message"] == "clear_notification"
    assert calls[-1].data["data"]["tag"] == "myhome_access_cover.garage_1"


async def test_busy_and_late_or_changed_approvals(hass: HomeAssistant):
    """One operation at a time; an approval that arrives late or after the door moved does nothing."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)

    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    with pytest.raises(AccessDenied, match="in progress") as err:
        await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_operation_pending_approval"
    assert err.value.translation_placeholders == {"name": "Garage 1"}

    for active_phase, expected_key in (
        (Phase.PREWARNING, "access_operation_prewarning"),
        (Phase.MONITORING, "access_operation_monitoring"),
    ):
        h.ctrl.phase = active_phase
        with pytest.raises(AccessDenied, match="in progress") as phase_err:
            await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
        assert phase_err.value.translation_domain == DOMAIN
        assert phase_err.value.translation_key == expected_key
        assert phase_err.value.translation_placeholders == {"name": "Garage 1"}
    h.ctrl.phase = Phase.PENDING

    hass.states.async_set(SENSOR, STATE_ON)  # someone opened it with the remote
    await _press(hass, _approve_action(calls)["action"], parent.id)
    await hass.async_block_till_done()
    assert h.pulses == []
    assert "could close" in calls[-1].data["message"]

    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    h.ctrl._pending.created = time.monotonic() - 120  # type: ignore[union-attr]
    with pytest.raises(AccessExecutionAborted, match="too late"):
        h.ctrl._revalidate(h.ctrl._pending)  # type: ignore[arg-type]
    await _press(hass, _approve_action(calls)["action"], parent.id)
    await hass.async_block_till_done()
    assert h.pulses == []
    assert "too late" in calls[-1].data["message"]


async def test_dropped_pulse_is_reported(hass: HomeAssistant):
    """A pulse refused by the deadband is reported to the requester."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id), pulse_ok=False)
    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id)
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE
    assert "was not sent" in calls[-1].data["message"]


async def test_failed_notification_aborts_request(hass: HomeAssistant):
    """Without a working notifier no request is left pending."""
    parent = await _user(hass, "Parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)
    with pytest.raises(HomeAssistantError, match="could not send the approval request") as err:
        await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_approval_notify_failed"
    assert err.value.translation_placeholders is not None
    assert err.value.translation_placeholders["name"] == "Garage 1"
    assert err.value.translation_placeholders["error"]
    assert h.ctrl.phase is Phase.IDLE
    assert h.ctrl._unsub_action is None


# ── PIN ─────────────────────────────────────────────────────────────────


async def test_pin_reply_and_lockout(hass: HomeAssistant):
    """With a PIN the approval asks for it; three wrong PINs lock the user out."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id, pin_code="2468"))
    hass.states.async_set(SENSOR, STATE_OFF)

    for _ in range(3):
        await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
        action = _approve_action(calls)
        assert action["behavior"] == "textInput"
        await _press(hass, action["action"], parent.id, reply_text="0000")
        await hass.async_block_till_done()
        assert "wrong PIN" in calls[-1].data["message"]
    assert h.pulses == []
    with pytest.raises(AccessDenied, match="too many wrong PINs") as err:
        await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_pin_lockout"
    assert err.value.translation_placeholders == {"name": "Garage 1"}

    h.ctrl._failed_pins.clear()
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, reply_text="2468")
    await hass.async_block_till_done()
    assert h.pulses == [(Intent.OPEN, Effect.OPEN)]
    assert h.ctrl.attributes()["pin_protected"] is True
    await h.ctrl.async_shutdown()


async def test_pin_approval_with_reply_key_fallback(hass: HomeAssistant):
    """Clients passing PIN under the 'reply' key (Android/webhooks) are accepted."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id, pin_code="2468"))
    hass.states.async_set(SENSOR, STATE_OFF)

    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, reply="2468")
    await hass.async_block_till_done()
    assert h.pulses == [(Intent.OPEN, Effect.OPEN)]
    await h.ctrl.async_shutdown()


async def test_pin_approval_without_any_reply_text_is_not_a_failed_attempt(hass: HomeAssistant):
    """A client that returns no text (no input shown) must not burn PIN attempts or lock the user out."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id, pin_code="2468"))
    hass.states.async_set(SENSOR, STATE_OFF)

    for _ in range(5):
        await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
        await _press(hass, _approve_action(calls)["action"], parent.id)
        await hass.async_block_till_done()
        assert "no PIN received" in calls[-1].data["message"]
    assert h.pulses == []
    assert h.ctrl._failed_pins == {}

    # Still no lockout: the right PIN works straight away
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, reply_text="2468")
    await hass.async_block_till_done()
    assert h.pulses == [(Intent.OPEN, Effect.OPEN)]
    await h.ctrl.async_shutdown()


# ── Close policy ────────────────────────────────────────────────────────


async def test_close_policy_refusals(hass: HomeAssistant):
    """Every close precondition refuses on its own."""
    parent = await _user(hass, "Parent")
    away = await _user(hass, "Away", home=False)
    nobody = await hass.auth.async_create_user("Nobody")  # no person entity: not home
    hass.states.async_set(SENSOR, STATE_ON)
    ctx = Context(user_id=parent.id)

    h = Harness(hass, _config(parent.id, remote_close=RemoteClose.NEVER))
    with pytest.raises(AccessDenied, match="closing from Home Assistant is disabled") as err:
        await h.ctrl.async_request(Intent.CLOSE, ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_remote_close_disabled"
    assert err.value.translation_placeholders == {"name": "Garage 1"}

    h = Harness(hass, _config(parent.id, safety_devices_verified=None))
    with pytest.raises(AccessDenied, match="safety devices") as err:
        await h.ctrl.async_request(Intent.CLOSE, ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_safety_devices_unconfirmed"
    assert err.value.translation_placeholders == {"name": "Garage 1"}

    overdue_verified = dt_util.now().date() - timedelta(days=40)
    h = Harness(hass, _config(parent.id, safety_devices_verified=overdue_verified))
    with pytest.raises(AccessDenied, match="periodic safety test was due") as err:
        await h.ctrl.async_request(Intent.CLOSE, ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_safety_test_overdue"
    assert err.value.translation_placeholders == {
        "name": "Garage 1",
        "due_date": (overdue_verified + timedelta(days=31)).isoformat(),
    }

    h = Harness(hass, _config(parent.id, close_block_entity="input_boolean.kids_playing"))
    with pytest.raises(AccessDenied, match="missing") as err:
        await h.ctrl.async_request(Intent.CLOSE, ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_close_blocked"
    assert err.value.translation_placeholders == {
        "name": "Garage 1",
        "entity_id": "input_boolean.kids_playing",
        "state": "missing",
    }
    hass.states.async_set("input_boolean.kids_playing", STATE_ON)
    with pytest.raises(AccessDenied, match="blocked by input_boolean.kids_playing") as err:
        await h.ctrl.async_request(Intent.CLOSE, ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_close_blocked"
    assert err.value.translation_placeholders == {
        "name": "Garage 1",
        "entity_id": "input_boolean.kids_playing",
        "state": STATE_ON,
    }

    for user in (away, nobody):
        h = Harness(hass, _config(user.id))
        with pytest.raises(AccessDenied, match="needs you at home") as err:
            await h.ctrl.async_request(Intent.CLOSE, Context(user_id=user.id))
        assert err.value.translation_domain == DOMAIN
        assert err.value.translation_key == "access_close_requires_home"
        assert err.value.translation_placeholders == {"name": "Garage 1"}
        h = Harness(hass, _config(user.id, remote_close=RemoteClose.WITH_CAMERA))
        with pytest.raises(AccessDenied, match="needs a camera image") as err:
            await h.ctrl.async_request(Intent.CLOSE, Context(user_id=user.id))
        assert err.value.translation_domain == DOMAIN
        assert err.value.translation_key == "access_close_requires_camera"
        assert err.value.translation_placeholders == {"name": "Garage 1"}


async def test_close_flow_prewarning_watchdog_fault_and_acknowledge(hass: HomeAssistant):
    """Close: pre-warning, pulse, and a latched fault when the door does not close."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    light_calls = async_mock_service(hass, "light", "toggle")
    restore_calls = async_mock_service(hass, "light", "turn_off")
    prewarn_events = []
    hass.bus.async_listen(EVENT_ACCESS_PREWARNING, prewarn_events.append)
    hass.states.async_set("light.garage", STATE_OFF)
    h = Harness(hass, _config(parent.id, prewarn_light="light.garage"))
    hass.states.async_set(SENSOR, STATE_ON)
    ctx = Context(user_id=parent.id)

    await h.ctrl.async_request(Intent.CLOSE, ctx)
    action = _approve_action(calls)
    assert action["destructive"] is True
    assert action["title"] == "Area clear - close"
    assert "door area is clear" in calls[-1].data["message"]

    await _press(hass, action["action"], parent.id)
    await _wait_phase(h.ctrl, Phase.MONITORING)
    assert h.pulses == [(Intent.CLOSE, Effect.MAY_CLOSE)]
    assert len(prewarn_events) == 1
    assert light_calls and restore_calls

    _fire(hass, 21)  # travel 15 + margin 5: still open
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.FAULT
    assert "did not close" in (h.ctrl.fault_reason or "")
    assert any(c.data["message"].startswith("ALARM Garage 1") for c in calls)

    with pytest.raises(AccessDenied, match="ended in a fault") as err:
        await h.ctrl.async_request(Intent.CLOSE, ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_fault_active"
    assert err.value.translation_placeholders == {"name": "Garage 1"}

    hass.states.async_set("person.parent", STATE_NOT_HOME, {"user_id": parent.id})
    with pytest.raises(AccessDenied, match="on site") as err:
        await h.ctrl.async_acknowledge_fault(ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_fault_acknowledge_on_site"
    assert err.value.translation_placeholders == {"name": "Garage 1"}
    hass.states.async_set("person.parent", STATE_HOME, {"user_id": parent.id})
    await h.ctrl.async_acknowledge_fault(ctx)
    assert h.ctrl.phase is Phase.IDLE
    with pytest.raises(AccessDenied, match="no fault") as err:
        await h.ctrl.async_acknowledge_fault(ctx)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_no_fault"
    assert err.value.translation_placeholders == {"name": "Garage 1"}


async def test_open_during_fault_keeps_the_fault_latched(hass: HomeAssistant):
    """Opening stays possible during a fault, and does not clear it."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    h.ctrl.fault_reason = "did not close: possible obstacle or reversal"
    h.ctrl.phase = Phase.FAULT
    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    with pytest.raises(AccessDenied, match="wait until") as err:
        await h.ctrl.async_acknowledge_fault(Context(user_id=parent.id))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_wait_operation_finish"
    assert err.value.translation_placeholders == {"name": "Garage 1"}
    await _press(hass, _approve_action(calls)["action"], parent.id)
    hass.states.async_set(SENSOR, STATE_ON)
    _fire(hass, 6)
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.FAULT
    await h.ctrl.async_shutdown()


async def test_close_success_returns_to_idle(hass: HomeAssistant):
    """A door that reports closed before the watchdog expires ends the operation."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_ON)
    await h.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id)
    await _wait_phase(h.ctrl, Phase.MONITORING)
    hass.states.async_set(SENSOR, STATE_OFF)
    _fire(hass, 21)
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE


async def test_prewarning_cancel_sends_nothing(hass: HomeAssistant):
    """A cancel during the warning (wall button, service) aborts the pulse."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id, prewarn_seconds=5.0, prewarn_light="light.missing"))
    hass.states.async_set("light.missing", STATE_ON)
    hass.states.async_set(SENSOR, STATE_ON)
    try:
        await h.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
        await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
        await _wait_phase(h.ctrl, Phase.PREWARNING)
        await h.ctrl.async_cancel(None)
        await _wait_phase(h.ctrl, Phase.IDLE)
        await hass.async_block_till_done()
        assert h.pulses == []
        assert "cancelled during the warning" in calls[-1].data["message"]
    finally:
        await h.ctrl.async_shutdown()


async def test_cancel_pending_and_nothing_to_cancel(hass: HomeAssistant):
    """Cancelling a pending request informs the requester; with nothing pending it is refused."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    with pytest.raises(AccessDenied, match="nothing to cancel") as err:
        await h.ctrl.async_cancel(Context(user_id=parent.id))
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "access_nothing_to_cancel"
    assert err.value.translation_placeholders == {"name": "Garage 1"}
    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert h.ctrl.cancel("wall button pressed") is True
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE
    assert "request cancelled (wall button pressed)" in calls[-1].data["message"]


async def test_camera_close_from_away(hass: HomeAssistant):
    """With a camera, closing from away is offered with the image in the approval."""
    away = await _user(hass, "Away", home=False)
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(away.id, remote_close=RemoteClose.WITH_CAMERA, camera="camera.garage"))
    hass.states.async_set(SENSOR, STATE_ON)
    await h.ctrl.async_request(Intent.CLOSE, Context(user_id=away.id))
    assert calls[-1].data["data"]["image"] == "/api/camera_proxy/camera.garage"
    await h.ctrl.async_shutdown()
    assert h.ctrl._unsub_action is None


async def test_sensorless_gate_and_stop(hass: HomeAssistant):
    """Without a sensor every pulse is a possible close and the result is reported as unverifiable."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id), state_sensor=None)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert "direction unknown" in calls[-1].data["title"]
    await _press(hass, _approve_action(calls)["action"], parent.id)
    await _wait_phase(h.ctrl, Phase.IDLE)
    await hass.async_block_till_done()
    assert h.pulses == [(Intent.OPEN, Effect.MAY_CLOSE)]
    assert "cannot be verified" in calls[-1].data["message"]

    h2 = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_ON)
    await h2.ctrl.async_request(Intent.STOP, Context(user_id=parent.id))
    assert "stop" in calls[-1].data["title"]
    await _press(hass, _approve_action(calls)["action"], parent.id)
    await _wait_phase(h2.ctrl, Phase.IDLE)
    assert h2.pulses == [(Intent.STOP, Effect.MAY_CLOSE)]


async def test_best_effort_notifications_never_raise(hass: HomeAssistant):
    """Status and clear notifications swallow notifier errors."""
    parent = await _user(hass, "Parent")
    async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    hass.services.async_remove("notify", "mobile_app_parent")
    await h.ctrl._notify(NOTIFY, "hello")
    _fire(hass, 61)  # expiry tries to clear the notification
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE


async def test_attributes_never_expose_secrets(hass: HomeAssistant):
    """Attributes show the policy state but no nonce or PIN."""
    h = Harness(hass, _config("u1", pin_code="2468"))
    attrs = h.ctrl.attributes()
    assert attrs["access_phase"] == "idle"
    assert attrs["remote_close"] == "at_home"
    assert attrs["safety_check_due"] == (dt_util.now().date() + timedelta(days=31)).isoformat()
    assert "2468" not in str(attrs)


# ── Validation ──────────────────────────────────────────────────────────


def _cover(**cfg) -> dict:
    return {"garage": {"name": "Garage 1", **cfg}}


def test_schema_accepts_full_access_block():
    """A complete access block validates and keeps its values."""
    data = cover_schema(_cover(
        who="1", where="21", type="impulse_relay", device_class="garage",
        state_sensor="binary_sensor.garage_contact_1", pin_code=1357,
        access={
            "allowed_users": ["u1"], "approvers": {"u1": NOTIFY}, "remote_close": "with_camera",
            "camera": "camera.garage", "safety_devices_verified": "2026-10-08", "prewarn_light": "light.garage",
            "close_block_entity": "input_boolean.kids_playing",
        },
    ))
    cfg = data["1-21"]
    assert cfg["pin_code"] == "1357"
    assert cfg["access"]["safety_devices_verified"] == date(2026, 10, 8)
    assert cfg["access"]["prewarn_seconds"] == 5


@pytest.mark.parametrize(
    ("cfg", "match"),
    [
        (dict(who="1", where="9"), "point-to-point"),
        (dict(who="1", where="0"), "point-to-point"),
        (dict(who="2", where="25", access={}), "only apply to impulse covers"),
        (dict(who="1", where="21", access={"allowed_users": ["u1"]}), "needs an approver"),
        (dict(who="1", where="21", access={"approvers": {"u1": NOTIFY}}), "not in allowed_users"),
        (dict(who="1", where="21", access={"allowed_users": ["u1"], "approvers": {"u1": "light.x"}}), "notify service"),
        (dict(who="1", where="21", access={"remote_close": "with_camera"}), "needs a camera"),
        (dict(who="1", where="21", access={"prewarn_seconds": 1}), "prewarn_seconds"),
    ],
)
def test_schema_rejects_unsafe_config(cfg, match):
    """Group/area addresses and incomplete access blocks are rejected."""
    with pytest.raises(Invalid, match=match):
        cover_schema(_cover(**cfg))


def test_same_with_none():
    """Verify _same returns False when either argument is None."""
    from custom_components.myhome.access_policy import _same

    assert _same(None, "123") is False
    assert _same("123", None) is False
    assert _same(None, None) is False
    assert _same("123", "123") is True


async def test_async_shutdown_cancels_task_and_event(hass: HomeAssistant):
    """Verify async_shutdown sets cancel_event and awaits task cancellation."""
    h = Harness(hass, _config("u1"))
    h.ctrl._cancel_event = asyncio.Event()

    async def _long():
        await asyncio.sleep(10)

    h.ctrl._spawn(_long())
    (task,) = h.ctrl._tasks
    await h.ctrl.async_shutdown()
    assert task.cancelled()
    assert not h.ctrl._tasks
    assert h.ctrl._cancel_event.is_set()


def test_is_home_without_hass(hass: HomeAssistant):
    """Verify _is_home returns False if hass is None."""
    h = Harness(hass, _config("u1"))
    h.ctrl.hass = None
    assert h.ctrl._is_home("u1") is False


def test_on_expired_noop_when_not_pending(hass: HomeAssistant):
    """Verify _on_expired does nothing if phase is not pending."""
    h = Harness(hass, _config("u1"))
    h.ctrl.phase = Phase.IDLE
    h.ctrl._on_expired()
    assert h.ctrl.phase is Phase.IDLE


def test_revalidate_effect_mismatch_raises(hass: HomeAssistant):
    """Verify revalidation aborts if sensor state changes before approval."""
    h = Harness(hass, _config("u1"))
    pending = PendingRequest(
        nonce="test_nonce",
        user_id="u1",
        intent=Intent.OPEN,
        effect=Effect.OPEN,
        at_home=True,
        notify_service=NOTIFY,
        created=time.monotonic(),
    )
    from unittest.mock import patch
    with patch("custom_components.myhome.access_policy.classify", return_value=Effect.MAY_CLOSE):
        with pytest.raises(AccessExecutionAborted, match="door state changed"):
            h.ctrl._revalidate(pending)


async def test_pulse_exception_settles_phase_and_does_not_wedge(hass: HomeAssistant):
    """Verify that an unexpected exception during pulse execution does not wedge the controller."""
    user = await _user(hass, "Eve")
    h = Harness(hass, _config(user.id))
    hass.states.async_set(SENSOR, STATE_OFF)
    notifs = async_mock_service(hass, "notify", "mobile_app_parent")

    async def _failing_pulse(intent, effect):
        raise RuntimeError("Gateway connection dropped mid-pulse")

    h.ctrl._send_pulse = _failing_pulse

    await h.ctrl.async_request(Intent.OPEN, Context(user_id=user.id))
    assert h.ctrl.phase is Phase.PENDING
    pending = h.ctrl._pending
    assert pending is not None

    action = _approve_action(notifs)["action"]
    await _press(hass, action, user.id)

    # The exception was caught, phase settled back to IDLE
    assert h.ctrl.phase is Phase.IDLE
    assert any("Execution failed" in str(c.data.get("message", "")) for c in notifs)

    # Next request is accepted cleanly, not blocked by a wedged state machine
    h.ctrl._send_pulse = Harness(hass, _config(user.id)).ctrl._send_pulse
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=user.id))
    assert h.ctrl.phase is Phase.PENDING

    await h.ctrl.async_shutdown()



# ── STOP is never withheld; a latched fault survives a restart ──────────


async def _monitoring_close(hass: HomeAssistant, **harness_kwargs):
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id), **harness_kwargs)
    hass.states.async_set(SENSOR, STATE_ON)
    await h.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id)
    await _wait_phase(h.ctrl, Phase.MONITORING)
    return h, calls


async def test_stop_of_a_moving_door_needs_no_approval_and_ends_supervision(hass: HomeAssistant):
    """A STOP while the door moves pulses at once, for anyone, and does not end in a fault."""
    h, calls = await _monitoring_close(hass)
    h.pulses.clear()

    await h.ctrl.async_request(Intent.STOP, Context(user_id=None))

    assert h.pulses == [(Intent.STOP, Effect.MAY_CLOSE)]
    assert h.ctrl.phase is Phase.IDLE
    assert any("Garage 1: stopped" in c.data["message"] for c in calls)
    _fire(hass, 30)  # the watchdog is gone: a stopped door is not a fault
    await hass.async_block_till_done()
    assert h.ctrl.fault_reason is None
    await h.ctrl.async_shutdown()


async def test_failed_stop_pulse_keeps_the_door_supervised(hass: HomeAssistant):
    """If the stop pulse is dropped the door is still moving, so the watchdog keeps running."""
    h, _ = await _monitoring_close(hass)
    h.pulse_ok = False

    with pytest.raises(HomeAssistantError, match="stop pulse was not sent"):
        await h.ctrl.async_request(Intent.STOP, Context(user_id=None))

    assert h.ctrl.phase is Phase.MONITORING
    _fire(hass, 21)
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.FAULT
    await h.ctrl.async_shutdown()


async def test_stop_drops_a_pending_request_instead_of_pulsing(hass: HomeAssistant):
    """A STOP while an approval is pending cancels the request; nothing is pulsed."""
    parent = await _user(hass, "Parent")
    async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_ON)
    await h.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
    assert h.ctrl.phase is Phase.PENDING

    await h.ctrl.async_request(Intent.STOP, Context(user_id=None))

    assert h.ctrl.phase is Phase.IDLE
    assert h.pulses == []
    await h.ctrl.async_shutdown()


async def test_restored_fault_stays_latched_until_acknowledged_on_site(hass: HomeAssistant):
    """A fault from before a restart blocks closing again and is cleared only by an on-site user."""
    parent = await _user(hass, "Parent")
    async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_ON)
    ctx = Context(user_id=parent.id)

    h.ctrl.restore_fault("did not close: possible obstacle or reversal")

    assert h.ctrl.phase is Phase.FAULT
    assert h.ctrl.attributes()["fault_reason"] == "did not close: possible obstacle or reversal"
    with pytest.raises(AccessDenied, match="ended in a fault"):
        await h.ctrl.async_request(Intent.CLOSE, ctx)
    await h.ctrl.async_acknowledge_fault(ctx)
    assert h.ctrl.phase is Phase.IDLE


async def test_pin_lockout_expiry_resets_counter_and_whitespace_reply_ignored(hass: HomeAssistant):
    """Expired PIN lockout resets failed count (H-3), and whitespace-only reply does not count as wrong PIN."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id, pin_code="2468"))
    hass.states.async_set(SENSOR, STATE_OFF)

    # Whitespace-only reply is treated as missing PIN, not a failed attempt
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, reply_text="   ")
    await hass.async_block_till_done()
    assert h.ctrl._failed_pins == {}

    # Trigger lockout with 3 wrong PINs
    for _ in range(3):
        await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
        await _press(hass, _approve_action(calls)["action"], parent.id, reply_text="0000")
        await hass.async_block_till_done()
    assert h.ctrl._failed_pins[parent.id][0] == 3

    # Simulate lockout expiry before _check_lockout
    h.ctrl._failed_pins[parent.id] = (3, time.monotonic() - 1.0)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert parent.id not in h.ctrl._failed_pins

    # Also test expiry inside _register_failed_pin when lockout expired while request was pending
    h.ctrl._failed_pins[parent.id] = (3, time.monotonic() - 1.0)
    await _press(hass, _approve_action(calls)["action"], parent.id, reply_text="0000")
    await hass.async_block_till_done()
    # Counter reset to 1 (2 attempts left), not locked out!
    assert h.ctrl._failed_pins[parent.id][0] == 1
    await h.ctrl.async_shutdown()


async def test_monitoring_settles_early_on_sensor_or_external_impulse(hass: HomeAssistant):
    """on_sensor_state and on_external_impulse settle Phase.MONITORING and cancel the watchdog (H-4)."""
    h, _calls = await _monitoring_close(hass)
    h.ctrl.on_sensor_state(STATE_ON)  # MAY_CLOSE expects STATE_OFF
    assert h.ctrl.phase is Phase.MONITORING
    h.ctrl.on_sensor_state(STATE_OFF)
    assert h.ctrl.phase is Phase.IDLE
    assert h.ctrl._unsub_watchdog is None
    h.ctrl.on_sensor_state(STATE_OFF)  # no longer MONITORING
    assert h.ctrl.on_external_impulse() is False

    h2, _calls2 = await _monitoring_close(hass)
    assert h2.ctrl.on_external_impulse() is True
    await hass.async_block_till_done()
    assert h2.ctrl.phase is Phase.IDLE
    assert h2.ctrl._unsub_watchdog is None
    await h.ctrl.async_shutdown()
    await h2.ctrl.async_shutdown()



async def test_cancelled_execution_does_not_wedge_the_controller(hass: HomeAssistant):
    """`asyncio.CancelledError` is no `Exception`: an execution it ends must still give the phase back."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)

    async def _cancelled_pulse(intent, effect):
        # What an awaited delivery future the command worker cancelled raises
        # (gateway_sessions._cancel_written: NACK, lost ACK, no command session).
        raise asyncio.CancelledError

    h.ctrl._send_pulse = _cancelled_pulse
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id)

    assert h.ctrl.phase is Phase.IDLE
    assert h.ctrl._pending is None

    h.ctrl._send_pulse = Harness(hass, _config(parent.id)).ctrl._send_pulse
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    assert h.ctrl.phase is Phase.PENDING
    await h.ctrl.async_cancel(Context(user_id=parent.id))
    assert h.ctrl.phase is Phase.IDLE
    await h.ctrl.async_shutdown()


async def test_stop_is_acted_on_while_the_execution_is_being_reported(hass: HomeAssistant):
    """The door is supervised as soon as it was pulsed: a slow notifier does not hold STOP back."""
    parent = await _user(hass, "Parent")
    release = asyncio.Event()
    calls = []

    async def _slow_notify(call):
        calls.append(call)
        if "open by Parent" in str(call.data.get("message", "")):
            await release.wait()

    hass.services.async_register("notify", "mobile_app_parent", _slow_notify)
    h = Harness(hass, _config(parent.id))
    hass.states.async_set(SENSOR, STATE_OFF)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
    await _wait_phase(h.ctrl, Phase.MONITORING)
    assert h.pulses == [(Intent.OPEN, Effect.OPEN)]

    await h.ctrl.async_request(Intent.STOP, Context(user_id=None))
    assert h.pulses == [(Intent.OPEN, Effect.OPEN), (Intent.STOP, Effect.MAY_CLOSE)]
    assert h.ctrl.phase is Phase.IDLE

    release.set()
    await hass.async_block_till_done()
    assert h.ctrl.phase is Phase.IDLE
    await h.ctrl.async_shutdown()


# ── Code audit CA4: cancel / stop / approval timing ─────────────────────


async def test_cancel_while_the_warning_light_is_restored_sends_no_pulse(hass: HomeAssistant):
    """A cancel the controller acknowledges is never followed by the pulse.

    The warning light is put back with a blocking service call after the last
    flash. A wall-button press or a stop in that call was answered "cancelled"
    and the close pulse went out anyway, on a door the button had just started.
    """
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    restoring, release = asyncio.Event(), asyncio.Event()

    async def _toggle(_call):
        return None

    async def _restore(_call):
        restoring.set()
        await release.wait()

    hass.services.async_register("light", "toggle", _toggle)
    hass.services.async_register("light", "turn_off", _restore)
    hass.states.async_set("light.flasher", STATE_OFF)
    hass.states.async_set(SENSOR, STATE_ON)
    h = Harness(hass, _config(parent.id, prewarn_light="light.flasher"))
    try:
        await h.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
        await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
        await asyncio.wait_for(restoring.wait(), 2)
        assert h.ctrl.phase is Phase.PREWARNING and h.pulses == []

        assert h.ctrl.cancel("wall button pressed") is True
        await h.ctrl.async_request(Intent.STOP, Context(user_id=None))  # a stop there is a cancel too
        release.set()
        await _wait_phase(h.ctrl, Phase.IDLE)
        await hass.async_block_till_done()
        assert h.pulses == []
        assert "cancelled during the warning" in calls[-1].data["message"]
        assert h.ctrl._cancel_event is None
    finally:
        await h.ctrl.async_shutdown()


async def test_approval_given_late_in_the_timeout_survives_the_warning(hass: HomeAssistant):
    """`approval_timeout` bounds the wait for the approval, not the pre-warning after it."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    hass.states.async_set(SENSOR, STATE_ON)
    h = Harness(hass, _config(parent.id, approval_timeout=60.0, prewarn_seconds=0.2))
    await h.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
    # Approved 59.9 s into the 60 s: in time. The 0.2 s warning ends 60.1 s after the request.
    h.ctrl._pending.created = time.monotonic() - 59.9  # type: ignore[union-attr]
    await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
    await _wait_phase(h.ctrl, Phase.MONITORING)
    assert h.pulses == [(Intent.CLOSE, Effect.MAY_CLOSE)]
    await h.ctrl.async_shutdown()

    # A timeout no longer than the warning (15 s and 30 s are both valid) can close at all.
    h2 = Harness(hass, _config(parent.id, approval_timeout=0.1, prewarn_seconds=0.2))
    await h2.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
    await _wait_phase(h2.ctrl, Phase.MONITORING)
    assert h2.pulses == [(Intent.CLOSE, Effect.MAY_CLOSE)]
    await h2.ctrl.async_shutdown()


async def test_door_that_moved_during_the_warning_is_still_refused(hass: HomeAssistant):
    """Everything but the age of the approval is checked again after the warning."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    hass.states.async_set(SENSOR, STATE_ON)
    h = Harness(hass, _config(parent.id, prewarn_seconds=0.2))
    await h.ctrl.async_request(Intent.CLOSE, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
    await _wait_phase(h.ctrl, Phase.PREWARNING)
    hass.states.async_set(SENSOR, STATE_OFF)  # closed by the remote meanwhile
    await _wait_phase(h.ctrl, Phase.IDLE)
    await hass.async_block_till_done()
    assert h.pulses == []
    assert "would open" in calls[-1].data["message"]


class _HeldPulse:
    """A controller whose first pulse stays "being written" until released."""

    def __init__(self, hass: HomeAssistant, config: AccessConfig, *, state_sensor: str | None = SENSOR, first_ok: bool = True):
        self.pulses: list[tuple[Intent, Effect]] = []
        self.writing, self.release = asyncio.Event(), asyncio.Event()

        async def send_pulse(intent: Intent, effect: Effect) -> PulseOutcome:
            self.pulses.append((intent, effect))
            if len(self.pulses) == 1:
                self.writing.set()
                await self.release.wait()
                return PulseOutcome.CONFIRMED if first_ok else PulseOutcome.NOT_SENT
            return PulseOutcome.CONFIRMED

        self.ctrl = AccessController(
            hass,
            name="Garage 1",
            config=config,
            state_sensor=state_sensor,
            travel_time=15.0,
            send_pulse=send_pulse,
            publish=lambda: None,
            entity_id=lambda: "cover.garage_1",
        )


async def test_stop_during_the_pulse_write_stops_the_door_once_it_started(hass: HomeAssistant):
    """A stop that arrives while the approved pulse is with the gateway is not dropped.

    The phase is still `pending_approval` there with nothing pending: the stop
    returned at once and the door then started and ran its whole travel.
    """
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    hass.states.async_set(SENSOR, STATE_OFF)
    h = _HeldPulse(hass, _config(parent.id))
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
    await asyncio.wait_for(h.writing.wait(), 2)
    assert h.ctrl.phase is Phase.PENDING

    stop = hass.async_create_task(h.ctrl.async_request(Intent.STOP, Context(user_id=None)))
    await asyncio.sleep(0)
    assert not stop.done() and h.pulses == [(Intent.OPEN, Effect.OPEN)]
    h.release.set()  # the gateway confirmed the pulse: the door is moving
    await asyncio.wait_for(stop, 2)
    assert h.pulses == [(Intent.OPEN, Effect.OPEN), (Intent.STOP, Effect.MAY_CLOSE)]
    assert h.ctrl.phase is Phase.IDLE and h.ctrl._pulse_outcome is None
    await hass.async_block_till_done()
    await h.ctrl.async_shutdown()


async def test_stop_during_a_pulse_write_that_fails_sends_nothing(hass: HomeAssistant):
    """The pulse was refused by the gateway: nothing moved, so the stop has nothing to pulse."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    hass.states.async_set(SENSOR, STATE_OFF)
    h = _HeldPulse(hass, _config(parent.id), first_ok=False)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
    await asyncio.wait_for(h.writing.wait(), 2)

    stop = hass.async_create_task(h.ctrl.async_request(Intent.STOP, Context(user_id=None)))
    await asyncio.sleep(0)
    h.release.set()
    await asyncio.wait_for(stop, 2)
    await hass.async_block_till_done()
    assert h.pulses == [(Intent.OPEN, Effect.OPEN)]
    assert h.ctrl.phase is Phase.IDLE
    assert "Not executed" in calls[-1].data["message"]


async def test_stop_during_the_pulse_write_of_an_unsupervised_door_is_an_ordinary_request(hass: HomeAssistant):
    """Without a sensor nothing supervises the door once pulsed: the stop is not a silent success."""
    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    h = _HeldPulse(hass, _config(parent.id), state_sensor=None)
    await h.ctrl.async_request(Intent.OPEN, Context(user_id=parent.id))
    await _press(hass, _approve_action(calls)["action"], parent.id, wait=False)
    await asyncio.wait_for(h.writing.wait(), 2)

    anonymous = hass.async_create_task(h.ctrl.async_request(Intent.STOP, Context(user_id=None)))
    by_parent = hass.async_create_task(h.ctrl.async_request(Intent.STOP, Context(user_id=parent.id)))
    await asyncio.sleep(0)
    h.release.set()
    with pytest.raises(AccessDenied, match="a person must request it"):
        await asyncio.wait_for(anonymous, 2)
    await asyncio.wait_for(by_parent, 2)
    assert h.pulses == [(Intent.OPEN, Effect.MAY_CLOSE)]
    assert h.ctrl.phase is Phase.PENDING  # the parent's stop now waits for approval, as when idle
    assert "direction unknown" in calls[-1].data["title"]
    await h.ctrl.async_shutdown()


async def test_execute_internal_aborts_notify_requester(hass: HomeAssistant):
    """Internal aborts inside _async_execute raise AccessExecutionAborted and notify the requester."""
    from unittest.mock import patch

    parent = await _user(hass, "Parent")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    hass.states.async_set(SENSOR, STATE_OFF)

    raised: list[str] = []

    class _CapturingAbort(AccessExecutionAborted):
        def __init__(self, msg: str):
            super().__init__(msg)
            raised.append(msg)

    with patch("custom_components.myhome.access_policy.AccessExecutionAborted", _CapturingAbort):
        # 1. Cancelled before execution
        h1 = Harness(hass, _config(parent.id))
        p1 = PendingRequest(
            nonce="n1",
            user_id=parent.id,
            intent=Intent.OPEN,
            effect=Effect.OPEN,
            created=time.monotonic(),
            notify_service=NOTIFY,
            at_home=True,
        )
        ev1 = asyncio.Event()
        ev1.set()
        await h1.ctrl._async_execute(p1, ev1)

        # 2. Cancelled during pre-warning
        hass.states.async_set(SENSOR, STATE_ON)
        h2 = Harness(hass, _config(parent.id, prewarn_seconds=0.5))
        p2 = PendingRequest(
            nonce="n2",
            user_id=parent.id,
            intent=Intent.CLOSE,
            effect=Effect.MAY_CLOSE,
            created=time.monotonic(),
            notify_service=NOTIFY,
            at_home=True,
        )
        ev2 = asyncio.Event()
        exec_task = asyncio.create_task(h2.ctrl._async_execute(p2, ev2))
        await _wait_phase(h2.ctrl, Phase.PREWARNING)
        ev2.set()
        await exec_task

        # 3. Pulse not sent
        hass.states.async_set(SENSOR, STATE_OFF)
        h3 = Harness(hass, _config(parent.id), pulse_ok=False)
        p3 = PendingRequest(
            nonce="n3",
            user_id=parent.id,
            intent=Intent.OPEN,
            effect=Effect.OPEN,
            created=time.monotonic(),
            notify_service=NOTIFY,
            at_home=True,
        )
        await h3.ctrl._async_execute(p3, asyncio.Event())

    assert len(raised) == 3
    assert "cancelled before execution" in raised[0]
    assert "cancelled during the warning" in raised[1]
    assert "the pulse was not sent" in raised[2]
    assert sum("Not executed:" in c.data.get("message", "") for c in calls) == 3
    await h1.ctrl.async_shutdown()
    await h2.ctrl.async_shutdown()
    await h3.ctrl.async_shutdown()
