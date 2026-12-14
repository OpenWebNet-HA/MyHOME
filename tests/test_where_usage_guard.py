"""No raw WHERE read outside a reviewed place, and one definition of a probe.

Three times a fragment of a heating WHERE was routed as if it were a zone:
actuator ``Z#N`` (#333), pump ``0#N`` (#431), probe ``PZZ`` (#549). Each fix was
one more special case in one more place. ``where_grammar`` now holds the WHO 4
grammar; this test keeps it that way.

* Reading ``message.where`` (or ``getattr(x, "where")``) is allowed only in the
  functions listed in ``REVIEWED``, each with the reason it is safe. A new read
  fails here until someone has looked at it - then add it with a reason.
* ``PZZ`` (WHERE >= 100) is spelled out only in ``where_grammar``.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "myhome"
MESSAGE_NAMES = {"message", "msg", "parsed", "frame", "event"}

REVIEWED: dict[str, str] = {
    # Heating (WHO 4): the grammar helpers are the one place that reads a heating WHERE.
    "climate_discovery.py::_bus_zone": "WHO 4 grammar: probe and pump frames name no zone (where_grammar)",
    "climate_discovery.py::_calling_zones": "WHO 4 grammar: the zones a frame concerns",
    "climate_discovery.py::_zone_route_keys": "WHO 4 grammar: probe and pump WHERE are never route keys",
    "sensor.py::async_setup_entry.temperature_bus_address": "probe test is where_grammar.is_probe; sensors take the probe's frames",
    "sensor.py::async_setup_entry.temperature_route_keys": "WHO 4 temperature sensor: rejects central '#' WHERE, writes, and invalid F422 interfaces; routes only dim 0/15 readings onto thermo_temp:",
    "sensor.py::async_setup_entry.route_keys": "WHO 18 energy meters filter by measurement type; WHO 1/4 sensors use dedicated namespaced route_keys",
    "climate.py::MyHOMEClimate._note_central_reported_state": "WHO 4: only WHERE #0 is the central unit's own report (WHERE 0 is the general probes); it latches state, routes nothing",
    "gateway_events.py::GatewayEventDispatcher.process_message": "heating DIM 14 command: asks the WHERE it was sent to for its status",
    # Address derivation: the WHERE is the device's address, whichever WHO.
    "discovery.py::Address.from_message": "the address of a frame; each platform's address hook narrows it",
    "discovery.py::PlatformDiscovery.handle_message": "general (WHERE 0) broadcast test",
    "binary_sensor.py::_contact_address": "WHO 25 contact: WHERE is the address",
    "binary_sensor.py::_motion_address": "WHO 1 motion sensor: WHERE is the address",
    "load_control.py::extract_load_control_where": "WHO 18 load-control actuator: validates 71..763 / 71#0..763#0, rejects non-#0 suffixes and F422 routing",
    "sensor.py::async_setup_entry.energy_bus_address": "WHO 18: WHERE is the meter address",
    "sensor.py::async_setup_entry.illuminance_bus_address": "WHO 1 light sensor: WHERE is the address",
    "sensor.py::async_setup_entry.illuminance_route_keys": "WHO 1 light sensor: routes only validated illuminance_bus_address frames onto light_lux:",
    "media_player.py::_zone_address": "WHO 16: WHERE is the sound zone",
    "media_player_routing.py::parse_source_off_address": "WHO 16: WHERE 101-109 identifies matrix source power-off frames for routing_recent eviction",
    "sound_source.py::who22_source_id": "WHO 22: WHERE (5#2#S or 2#S) names the tuner source a frame is about",
    "sound_source.py::who22_tuner_listener.listener": "WHO 22: H/L4684 empty-WHERE (< 100 MHz) tuner report fallback",
    "media_player.py::MyHOMEMediaPlayer.handle_event": "WHO 16: WHERE is the sound zone",
    "cover.py::MyHOMECover.handle_event": "WHO 2 calibration: general frame test and the cover's own WHERE",
    "cover_calibration.py::CalibrationSession.status_requested": "WHO 2 status request: whether it reaches the calibrated cover (its point, general, area, group)",
    "cover.py::MyHOMECover._handle_echo": "WHO 2 stop echo: general frame test (WHERE 0)",
    "cover_translation.py::CoverTranslationRelay._key": "WHO 2 point-to-point translation: WHERE (+ F422 interface) is the shutter address",
    "cover_translation.py::CoverTranslationRelay._addressed_by": "WHO 2 group / area / general Stop or direction: WHERE (+ F422 interface) is the scope it addresses",
    "cover_translation.py::CoverTranslationRelay._members": "WHO 2 group frame: WHERE (+ F422 interface) is the group whose declared members it reaches",
    "cover.py::MyHOMECover._is_own_point_message": "WHO 2 Dimension 10: promotion and completeness apply only on the cover's own point-to-point WHERE",
    "gateway_resync.py::LightingResyncManager.handle_ptp_echo": "WHO 1 point-to-point echo: WHERE is the APL address",
    "gateway_resync.py::LightingResyncManager.schedule_resync": "WHO 1 point-to-point echo: WHERE is the APL address",
    "topology.py::GatewayTopologyMixin._correlate_shared_bus_traffic": "general-frame test for shared-bus correlation",
    "device_health.py::message_where": "WHO 1 / 1001 point frames: WHERE (+ F422 interface) is the actuator address",
    "gateway_sessions.py::_extract_target_key": "FrameScheduler target key: (WHO, WHERE) serialization key across all subsystems",
    "gateway_sessions.py::CommandWorkerPool.claim_in_flight_dimension_where": "WHO-filtered in-flight dimension request WHERE for anonymous WHERE 0 reply correlation",
    # Diagnostics only: the WHERE is shown or filtered on, never routed.
    "bus_monitor.py::BusFrame.__init__": "diagnostics record",
    "config_flow_discovery.py::identify_gateway": "WHO 1013: local gateway identity replies carry empty WHERE (reject remote bus devices)",
    "identity.py::GatewayIdentityMixin._handle_gateway_identity_diagnostics": "WHO 1013: local gateway identity replies carry empty WHERE (reject remote bus devices)",
    "trace_recorder.py::_extract_frame_semantics": "diagnostics trace record",
    "websocket.py::_matches_filter": "diagnostics filter",
}


def _functions(tree: ast.AST):
    """Yield ``(qualified name, node)`` for every node, named by its enclosing function."""

    def walk(node: ast.AST, scope: tuple[str, ...]):
        for child in ast.iter_child_nodes(node):
            inner = (
                (*scope, child.name)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                else scope
            )
            yield ".".join(inner) or "<module>", child
            yield from walk(child, inner)

    yield from walk(tree, ())


def _raw_where_reads() -> set[str]:
    found: set[str] = set()
    for path in sorted(ROOT.glob("*.py")):
        if path.name == "where_grammar.py":
            continue
        for scope, node in _functions(ast.parse(path.read_text(encoding="utf-8"))):
            attr = (
                isinstance(node, ast.Attribute)
                and node.attr == "where"
                and isinstance(node.value, ast.Name)
            )
            if attr and node.value.id in MESSAGE_NAMES:
                found.add(f"{path.name}::{scope}")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "where"
            ):
                found.add(f"{path.name}::{scope}")
    return found


def test_raw_where_reads_are_reviewed():
    found = _raw_where_reads()
    unreviewed = sorted(found - REVIEWED.keys())
    assert not unreviewed, (
        "raw WHERE read outside where_grammar - route through it, or add the function to REVIEWED with a reason:\n"
        + "\n".join(unreviewed)
    )
    stale = sorted(REVIEWED.keys() - found)
    assert not stale, f"REVIEWED lists reads that no longer exist: {stale}"
    assert all(REVIEWED.values()), "every reviewed read needs a reason"


def test_probe_is_defined_once():
    """``int(x) >= 100`` on a WHERE is the probe test; it lives in where_grammar only."""
    offenders = []
    for path in sorted(ROOT.glob("*.py")):
        if path.name == "where_grammar.py":
            continue
        for _, node in _functions(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Compare)
                and isinstance(node.left, ast.Call)
                and getattr(node.left.func, "id", None) == "int"
                and isinstance(node.ops[0], ast.GtE)
                and isinstance(node.comparators[0], ast.Constant)
                and node.comparators[0].value == 100
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, f"probe test (>= 100) outside where_grammar: {offenders}"


def test_no_magicmock_in_production():
    """Production modules must not branch on ``MagicMock``."""
    offenders = []
    for path in sorted(ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "MagicMock" in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"MagicMock reference in production code: {offenders}"


def test_no_private_dimension_value_in_production():
    """Production modules must use public ``dimension_value``, never ``_dimension_value``."""
    offenders = []
    for path in sorted(ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "_dimension_value" in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"_dimension_value reference in production code: {offenders}"

