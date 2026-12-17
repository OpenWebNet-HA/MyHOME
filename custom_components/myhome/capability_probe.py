"""Read-only gateway fingerprint for sweep_bus, never used for runtime decisions.

Allowlist from own-firmware-oracle results/mcp_index.json (zone 1, 16 images)
plus the existing WHO 22 general status read (gateway.py, six QEMU firmwares).
Never extend this matrix with writes (*1*..., *4*..., *#4*...*#...) or these
hazards from the oracle, even on a forced sweep:

* *#13**0## can broadcast midnight on L4686SDK (who13-clock-readback.tsv).
  Never read the clock on an unidentified gateway either.
* *#13**10##, *#13**11##, *#13**12## crash H4684/MH200 and *#13**50##
  crashes F453/F453AV/MH200N.
* *#4*...*22## crashes ten Linux gateways. *#4*001##, *#4*001*0##,
  *#4*Z#1## and *#4*Z#4#01## crash MH202 coso.
* *#18*51*52#2026#10## (four-digit year) crashes 3488/F460/F461.
* *#22*31## and *#22*31*1## crash ten Linux gateways.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any, TypedDict, cast

from homeassistant.const import CONF_CODE, CONF_PASSWORD
from homeassistant.util import dt as dt_util
from OWNd.message import OWNCommand, OWNMessage

from . import gateway
from .const import CONF_CENTRAL, CONF_PIN_CODE, CONF_STANDALONE_ZONES, CONF_WHO, LOGGER
from .data import get_runtime_data
from .discovery import Address
from .frame_safety import ALL_EMULATED_GATEWAYS, _handler_model_key, resolve_effective_target
from .gateway import MyHOMEGatewayHandler, _resolve_model_key
from .trace_recorder import _ASCII_BUS_FRAME_RE, scrub_bus_frame
from .where_grammar import validate_standalone_zones

# F455 firmware holds an unanswered WHO 18 read for 10 s, and a read that timed out pauses
# the next one for 2 s more (STATUS_TIMEOUT_BACKOFF). Keep a margin above those 12 s.
_PROBE_TIMEOUT = 15.0
_PROBE_DELAY = 0.05
_EMPTY_BUS_CAVEAT = (
    "On empty_bus_txack gateways (F461, F460, MyHomeServer1, 3488), a NACK may mean "
    "no device answered on the bus. The same goes for WHO 4 reads that any Linux bt_termo "
    "gateway forwards, and for point WHO 4 and WHO 18 reads on the F455: that NACK comes "
    "after a bus timeout of about 1.3 to 9 s, while firmware refuses a request in about "
    "15 ms. Consider connected devices and latency_ms before concluding that firmware "
    "refused a request."
)
_EUI64 = re.compile(r"(?i)(?:[0-9a-f]{2}[:-]?){7}[0-9a-f]{2}")

IDENTITY_REQUESTS = (
    "*#13**15##",  # Model
    "*#13**16##",  # Firmware
    "*#13**23##",  # Kernel
    "*#13**24##",  # Distribution
    "*#1013**1##",  # OBJECT_MODEL requires an empty WHERE on F455/MH201.
)


class _Reading(TypedDict):
    group: str
    outcome: str
    latency_ms: float
    reply_count: int
    sample_replies: list[str]


def _is_unknown_gateway_profile(handler: MyHOMEGatewayHandler) -> bool:
    """Probe SCS models without firmware-oracle coverage, even if OWNd names them."""
    if getattr(handler, "is_zigbee_address_family", False) is True:
        return False
    model = _handler_model_key(handler)
    if not model:
        profile = getattr(handler, "profile", None)
        name = getattr(profile, "model_name", getattr(profile, "model", None))
        if name is not None and not isinstance(name, str):
            return False
        model = _resolve_model_key(name)
    return model != "3578" and model not in ALL_EMULATED_GATEWAYS


def sweep_log_id(handler: MyHOMEGatewayHandler) -> str:
    """Drop the host or serial path from OWNd's [model gateway - address] prefix."""
    prefix = str(getattr(handler, "log_id", None) or "MyHOME").partition(" - ")[0].strip("[]")
    return _EUI64.sub("REDACTED", prefix)


def _sample_zone(handler: MyHOMEGatewayHandler) -> str:
    """Select a local numeric zone, never interpolate a raw WHERE into a probe."""
    entry = getattr(handler, "config_entry", None)
    runtime = get_runtime_data(entry) if entry is not None else None
    if runtime is not None:
        for platform in ("climate", "sensor", "switch"):
            for key, cfg in runtime.platforms.get(platform, {}).items():
                if cfg.get(CONF_CENTRAL) or (
                    platform != "climate" and str(cfg.get(CONF_WHO)) != "4"
                ):
                    continue
                address = Address.from_config(key, cfg)
                where = address.where.removeprefix("4-")
                if not address.interface and re.fullmatch(r"[0-9]{1,2}", where) and int(where):
                    return str(int(where))
    options = getattr(entry, "options", None) or {}
    zones, _ = validate_standalone_zones(options.get(CONF_STANDALONE_ZONES))
    return zones[0] if zones else "1"


def _matrix(zone: str) -> dict[str, tuple[str, ...]]:
    """Only the zone varies. Central, actuator and zone DIM 20 use distinct WHERE forms."""
    return {
        "identity": IDENTITY_REQUESTS,
        "who4_central": (
            "*#4*0##",
            "*#4*#0##",
            "*#4*#0#1##",
            "*#4*0#0*20##",
            "*#4*0#1*20##",
            "*#4*0*60##",
        ),
        "who4_zone": (
            f"*#4*{zone}##",
            f"*#4*{zone}*0##",
            f"*#4*{zone}*11##",
            f"*#4*{zone}*12##",
            f"*#4*{zone}*13##",
            f"*#4*{zone}*14##",
            f"*#4*{zone}*19##",
            f"*#4*{zone}*20##",
            f"*#4*{zone}#1*20##",
            f"*#4*{zone}*60##",
        ),
        "subsystems": (
            "*#1*0##",
            "*#2*0##",
            "*#5*0##",
            "*#16*0*5##",
            "*#18*51*51##",
            "*#18*71#0*71##",
            "*#22*5#3#0#0*12##",
        ),
    }


def _multi_reply_requests(zone: str) -> frozenset[str]:
    """Probes that several devices answer, or one zone with several frames.

    Their replies can go on after the command session closed the request: bt_termo closes it
    after the eighth (own-firmware-oracle QUIRK-08). The next request would cut them short (#578).
    """
    return frozenset(
        {
            "*#4*0##",
            "*#4*#0##",
            "*#4*#0#1##",
            "*#4*0#0*20##",
            "*#4*0#1*20##",
            "*#4*0*60##",
            f"*#4*{zone}##",
            f"*#4*{zone}*20##",
            "*#1*0##",
            "*#2*0##",
            "*#5*0##",
            "*#16*0*5##",
            "*#22*5#3#0#0*12##",
        }
    )


def _all_sending_workers_done(handler: MyHOMEGatewayHandler) -> bool:
    """A connection or negotiation refusal can end every worker with the queue still open."""
    workers = getattr(handler, "sending_workers", None)
    return (
        isinstance(workers, list)
        and bool(workers)
        and all(isinstance(worker, asyncio.Task) and worker.done() for worker in workers)
    )


def _is_handler_stopping(handler: MyHOMEGatewayHandler) -> bool:
    """Whether the gateway has stopped accepting or sending requests."""
    return (
        getattr(handler, "_terminate_listener", False) is True
        or getattr(handler, "_auth_refused", False) is True
        or getattr(getattr(handler, "_command_pool", None), "_terminate_sender", False) is True
        or getattr(getattr(handler, "send_buffer", None), "_is_shutdown", False) is True
        or _all_sending_workers_done(handler)
    )


def frame_secrets(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Collect configured credentials for bus frame redaction."""
    return tuple(
        str(val).strip()
        for key in (CONF_PASSWORD, CONF_PIN_CODE, "pin", CONF_CODE)
        if (val := data.get(key)) is not None and not isinstance(val, bool) and str(val).strip()
    )


def scrub_probe_reply(reply: object, secrets: tuple[str, ...]) -> str:
    """Scrub wire samples before storage and again at diagnostics export.

    As the trace recorder does, a valid frame is left to ``scrub_bus_frame``, which knows where
    a credential can stand: a PIN such as 0200 is also the 20.0 degrees of ``*#4*1*14*0200*3##``.
    Only other text is searched for the secrets themselves, if long enough to identify them.
    """
    raw = scrub_bus_frame(str(reply), secrets=secrets)
    if _EUI64.search(raw):
        return "*#REDACTED##"
    if raw == "*#REDACTED##" or _ASCII_BUS_FRAME_RE.fullmatch(raw) is not None:
        return raw
    text = raw.casefold()
    if any(secret.casefold() in text for secret in secrets if len(secret) >= 4):
        return "*#REDACTED##"
    return raw


def _outcome(written: asyncio.Future[float], replies: list[Any]) -> str:
    """The worker cancels its future for refusals as well as transport failures."""
    for flag, outcome in (
        ("_not_written", "not_sent"),
        ("_gateway_busy", "busy_nack"),
        ("_gateway_nack", "nack"),
        ("_command_timeout", "timeout"),
        ("_gateway_desync", "desync"),
    ):
        if getattr(written, flag, False):
            return outcome
    if written.cancelled():
        return "cancelled"
    if written.exception() is not None:
        return "not_sent"
    return "ack_replies" if replies else "ack_empty"


def _reached_gateway(written: object) -> bool:
    """Whether a request that ran out of time had left the send queue."""
    if written is None:
        return False  # The queue was full all along: the request never entered it.
    if getattr(written, "_queued_in_pool", False) is not True:
        return True  # A gateway double, which says nothing about its queue.
    # Stamped by the worker just before it writes the frame.
    return getattr(written, "_written_under", None) is not None


async def _probe_frame(
    handler: MyHOMEGatewayHandler, group: str, frame: str, secrets: tuple[str, ...]
) -> tuple[_Reading, object]:
    """Bound queueing and response time together, preferring actual worker wire latency.

    Also returns the delivery future, which tells ``_let_bus_settle`` how the request ended.
    """
    started = time.monotonic()
    written = None
    replies: list[Any] = []
    outcome = "not_sent"
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            msg = OWNMessage.parse(frame, gateway=getattr(handler, "profile", None))
            # Never attribute another gateway's delegated or failover response to this one.
            if msg is not None and resolve_effective_target(handler, msg)[0] is handler:
                written = await handler.send_status_request(cast(OWNCommand, msg))
                if isinstance(written, asyncio.Future):
                    # A cancelled child is a wire outcome. Caller cancellation still
                    # propagates and withdraws a queued request through gather.
                    await asyncio.gather(written, return_exceptions=True)
                    collected = getattr(written, "_collected_responses", None)
                    if isinstance(collected, list):
                        replies = collected
                    outcome = _outcome(written, replies)
    except TimeoutError:
        if _reached_gateway(written):
            outcome = "timeout"
            if isinstance(written, asyncio.Future):
                setattr(written, "_command_timeout", True)
    except (OSError, ValueError, asyncio.QueueShutDown):
        outcome = "not_sent"
    latency = getattr(written, "_cmd_latency_ms", None)
    reading: _Reading = {
        "group": group,
        "outcome": outcome,
        "latency_ms": latency
        if isinstance(latency, (int, float)) and not isinstance(latency, bool)
        else round((time.monotonic() - started) * 1000, 1),
        "reply_count": len(replies),
        "sample_replies": [scrub_probe_reply(reply, secrets) for reply in replies[:3]],
    }
    return reading, written


async def _let_bus_settle(
    handler: MyHOMEGatewayHandler, reading: _Reading, written: object, *, multi_reply: bool
) -> None:
    """Hold the next probe back as ``send_paced`` does, after the latency of this one is taken."""
    if reading["outcome"] in ("not_sent", "cancelled") or _is_handler_stopping(handler):
        return
    wait_quiet = getattr(handler, "_wait_for_bus_quiet", None)
    if multi_reply and callable(wait_quiet):
        await wait_quiet(time.monotonic())
    wait_who4 = getattr(handler, "_wait_for_who4_recovery", None)
    if (
        reading["group"] in ("who4_central", "who4_zone")
        and isinstance(written, asyncio.Future)
        and callable(wait_who4)
    ):
        await wait_who4(written)


def _infer_hints(frames: Mapping[str, _Reading], zone: str) -> dict[str, bool | None]:
    """Only an ACK or a definitive refusal provides evidence of support."""

    def accepted(*requests: str) -> bool | None:
        outcomes = {frames[request]["outcome"] for request in requests}
        if outcomes & {"ack_replies", "ack_empty"}:
            return True
        return False if outcomes == {"nack"} else None

    central = "*#4*#0##"
    return {
        "linux_gateway": accepted("*#13**23##", "*#13**24##"),
        "who4_general_status_accepted": accepted("*#4*0##"),
        "who4_humidity_supported": accepted("*#4*0*60##", f"*#4*{zone}*60##"),
        "who4_zone_dim20_supported": accepted(f"*#4*{zone}*20##"),
        "who4_actuator_sweep_supported": accepted("*#4*0#0*20##"),
        "who4_pump_actuator_read_supported": accepted("*#4*0#1*20##"),
        "who4_fan_read_supported": accepted(f"*#4*{zone}*11##"),
        "who4_central_probe_slow": (
            frames[central]["latency_ms"] >= 3000.0
            if frames[central]["outcome"] == "timeout" or accepted(central) is not None
            else None
        ),
        "who18_energy_supported": accepted("*#18*51*51##"),
        "who18_actuator_supported": accepted("*#18*71#0*71##"),
        "who16_sound_supported": accepted("*#16*0*5##"),
        "who22_sound_supported": accepted("*#22*5#3#0#0*12##"),
    }


def _needs_who4_turn(handler: MyHOMEGatewayHandler, frame: str) -> bool:
    """Take a WHO 4 wire turn only when this gateway itself will transmit the frame."""
    if not frame.startswith("*#4*"):
        return False
    msg = OWNMessage.parse(frame, gateway=getattr(handler, "profile", None))
    return msg is not None and resolve_effective_target(handler, msg)[0] is handler


async def async_probe_capabilities(handler: MyHOMEGatewayHandler) -> None:
    """Publish a complete snapshot atomically, retaining the previous one when stopped early."""
    if (
        getattr(handler, "is_zigbee_address_family", False) is True
        or _handler_model_key(handler) == "3578"
        or getattr(handler, "_capability_probe_in_flight", False) is True
        or _is_handler_stopping(handler)
    ):
        return
    begin_sweep = getattr(handler, "_begin_sweep", None)
    end_sweep = getattr(handler, "_end_sweep", None)
    handler._capability_probe_in_flight = True
    # Entities the replies discover hold their first polls back until the probes are over.
    epoch = begin_sweep() if callable(begin_sweep) else None
    try:
        zone = _sample_zone(handler)
        data = getattr(getattr(handler, "config_entry", None), "data", None)
        secrets = frame_secrets(data) if isinstance(data, Mapping) else ()
        multi_reply = _multi_reply_requests(zone)
        read_turn = getattr(gateway, "who4_read_turn", None)
        frames: dict[str, _Reading] = {}
        for group, requests in _matrix(zone).items():
            for frame in requests:
                if frames:
                    await asyncio.sleep(_PROBE_DELAY)
                if _is_handler_stopping(handler):
                    return
                # Own the wire through recovery so send_status_request skips inline pacing.
                # Neither waiting for the turn nor settling the bus uses the probe timeout.
                turn = (
                    read_turn(handler)
                    if callable(read_turn) and _needs_who4_turn(handler, frame)
                    else nullcontext()
                )
                async with turn:
                    if _is_handler_stopping(handler):
                        return
                    frames[frame], written = await _probe_frame(handler, group, frame, secrets)
                    await _let_bus_settle(
                        handler, frames[frame], written, multi_reply=frame in multi_reply
                    )
        if _is_handler_stopping(handler):
            return
        handler.last_capability_probe = {
            "completed_at": dt_util.utcnow().isoformat(),
            "sample_zone": zone,
            "frames": frames,
            "inferred_hints": _infer_hints(frames, zone),
            "empty_bus_caveat": _EMPTY_BUS_CAVEAT,
        }
        LOGGER.info(
            "%s capability probe completed (%d of %d requests acknowledged). "
            "Download Diagnostics for the results",
            sweep_log_id(handler),
            sum(reading["outcome"].startswith("ack_") for reading in frames.values()),
            len(frames),
        )
    finally:
        if callable(end_sweep):
            end_sweep(epoch)
        handler._capability_probe_in_flight = False
