"""Firmware Oracle Conformance Test Suite.

Verifies cross-firmware compatibility of OpenWebNet frames, OWNd parser
resilience on authentic firmware-emitted frames, and firmware rejection
guarantees against hash-pinned verdicts from own-firmware-oracle.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from OWNd.message import OWNMessage

REPO_ROOT = Path(__file__).resolve().parent.parent
ORACLE_JSON_PATH = REPO_ROOT / "tests" / "golden" / "firmware_oracle.json"
CORPUS_JSON_PATH = REPO_ROOT / "tests" / "golden" / "corpus.json"


def load_firmware_oracle() -> dict[str, Any]:
    """Load the firmware oracle verdict index."""
    if not ORACLE_JSON_PATH.is_file():
        pytest.skip("tests/golden/firmware_oracle.json fixture not found")
    with open(ORACLE_JSON_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


ORACLE_DATA = load_firmware_oracle()
ALL_VERDICTS = ORACLE_DATA.get("verdicts", {})


def test_firmware_oracle_integrity():
    """Verify cryptographic integrity and structure of firmware_oracle.json."""
    data = load_firmware_oracle()
    assert data["format_version"] == "1.0.0"
    assert data["generator"] == "own-firmware-oracle"
    assert data["schema_version"] in ("1.0.0", "1.1.0", "1.2.0")

    verdicts = data["verdicts"]
    canonical_verdicts = json.dumps(verdicts, sort_keys=True, separators=(",", ":"))
    calculated_hash = hashlib.sha256(canonical_verdicts.encode("utf-8")).hexdigest()
    assert calculated_hash == data["verdicts_sha256"], (
        f"Verdicts SHA-256 digest mismatch: {calculated_hash} != {data['verdicts_sha256']}"
    )

    assert data["total_unique_inputs"] == len(verdicts)
    assert len(data["gateways"]) == 18

    gateway_names = {f"{g['product']} {g['version']}" for g in data["gateways"]}
    assert "3488 030205" in gateway_names
    assert "F453 010100" in gateway_names
    assert "L4686SDK 012001" in gateway_names
    assert "MH200 020102" in gateway_names
    assert "MH200N 010108" in gateway_names
    assert "MyHomeServer1 028206" in gateway_names


_ORACLE_CLOCK_PLACEHOLDERS = {
    "{UTC}": "12",
    "{M}": "34",
    "{S}": "56",
    "{W}": "01",
    "{D}": "15",
    "{MO}": "06",
    "{Y}": "2026",
}

_EXPECTED_INVALID_TZ_CLOCK_FRAMES = frozenset(
    {
        "*#13**#0*14*30*00*0530##",
        "*#13**#0*14*30*00*124##",
        "*#13**#22*14*30*00*0530*03*21*10*2026##",
        "*#13**0*{UTC}*{M}*{S}*0530##",
    }
)

_HEX_BUS_FRAME_RE = re.compile(r"^(?:[0-9a-fA-F]{2} )*[0-9a-fA-F]{2}$")


def test_emitted_own_frames_parseable_by_ownd():
    """Verify that every OpenWebNet frame emitted by real firmware parses cleanly in OWNd."""
    all_emitted: set[str] = set()
    for _inp, entries in ALL_VERDICTS.items():
        for entry in entries:
            for own_frame in entry.get("emitted_own", []):
                all_emitted.add(own_frame)

    assert len(all_emitted) > 0, "Expected at least one emitted OpenWebNet frame in oracle"

    failures: list[str] = []
    invalid_tz_seen: set[str] = set()
    unparsed_seen: set[str] = set()
    for frame in sorted(all_emitted):
        candidate = frame
        for placeholder, sample in _ORACLE_CLOCK_PLACEHOLDERS.items():
            candidate = candidate.replace(placeholder, sample)
        if frame in _EXPECTED_INVALID_TZ_CLOCK_FRAMES:
            with pytest.raises(ValueError):
                OWNMessage.parse(candidate)
            invalid_tz_seen.add(frame)
            continue
        try:
            parsed = OWNMessage.parse(candidate)
            if parsed is None:
                unparsed_seen.add(frame)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"Exception parsing {frame}: {type(exc).__name__}: {exc}")

    assert invalid_tz_seen == _EXPECTED_INVALID_TZ_CLOCK_FRAMES
    assert unparsed_seen == {"*#13**27*#*#*1##"}
    assert not failures, f"OWNd failed to parse {len(failures)} firmware-emitted frames:\n" + "\n".join(failures)

    # Verify semantic parsing of gateway identification frames for H4684 and MH200
    from OWNd.message import OWNGatewayEvent

    h4684_id = OWNMessage.parse("*#13**15*13##")
    assert isinstance(h4684_id, OWNGatewayEvent)
    assert getattr(h4684_id, "device_type_code", None) == "13" or h4684_id.device_type == "H4684"

    h4684_fw = OWNMessage.parse("*#13**16*2*0*54##")
    assert isinstance(h4684_fw, OWNGatewayEvent)
    assert h4684_fw.firmware_version == "2.0.54"

    mh200_id = OWNMessage.parse("*#13**15*4##")
    assert isinstance(mh200_id, OWNGatewayEvent)
    assert mh200_id.device_type == "MH200"

    mh200_fw = OWNMessage.parse("*#13**16*2*1*2##")
    assert isinstance(mh200_fw, OWNGatewayEvent)
    assert mh200_fw.firmware_version == "2.1.2"


# On F461 (3-digit RPMsg PIC answer $00800) and MyHomeServer1 2.82.06 ("v8"
# PIC mode, answer $08), scsserver reports a bus write as delivered only when a
# device acknowledges it; otherwise it retries three times and the command session
# replies NACK. Similarly, on 3488/030205 scsserver emits Channel 1 UART $103/$104/
# $106 frames that the empty-bus pic responder does not ACK, so openserver also
# replies NACK. Because the oracle's full suites run on an empty bus, reply is NACK
# for almost every frame these gateways forward (3488/030205: 346 nack/out rows;
# F461/MyHomeServer1: 345 each). The verdict (out vs silent) is the evidence
# there: live F461 2.0.11 traces ACK every frame the oracle saw go out (see
# test_f461_live_trace_agrees_with_oracle). Documented in own-firmware-oracle
# README.md, findings/pic-inbound-protocol.md, and findings/bt-termo.md.
EMPTY_BUS_NACK_GATEWAYS = frozenset({"3488", "F461", "MyHomeServer1"})


def _refused(entry: dict[str, Any]) -> bool:
    """Return True when the oracle shows the gateway refusing the frame."""
    if entry["product"] in EMPTY_BUS_NACK_GATEWAYS:
        return entry["verdict"] != "out"
    return entry["reply"] == "nack"


# Known protocol discrepancies between spec-derived/openwebnet4j corpus fixtures
# and actual gateway firmware behavior (audited in own-firmware-oracle):
KNOWN_GATEWAY_DISCREPANCIES: dict[tuple[str, str], set[str]] = {
    ("aux.cmd.activate.1", "F450"): {"nack"},
    ("aux.cmd.activate.1", "F453AV"): {"nack"},
    ("aux.cmd.activate.1", "H4684"): {"nack"},
    ("aux.cmd.deactivate.1", "F450"): {"nack"},
    ("aux.cmd.deactivate.1", "F453AV"): {"nack"},
    ("aux.cmd.deactivate.1", "H4684"): {"nack"},
    **{
        (fixture_id, product): {"nack"}
        for fixture_id in (
            "energy.stop_and_go.cmd.open.11",
            "energy.stop_and_go.cmd.close.11",
            "scenario_plus.cmd.turn_off.131",
        )
        for product in ("F450", "H4684", "MH200")
    },
    **{
        (fixture_id, product): {"nack"}
        for fixture_id in (
            "intercom.capture.call_external.11.to.16",
            "intercom.capture.call_internal.11.to.16",
            "intercom.capture.call_pager.11",
        )
        for product in (
            "3488",
            "F450",
            "F453",
            "F453AV",
            "F454",
            "F459",
            "F461",
            "H4684",
            "MH200",
            "MH200N",
            "MH202",
            "MyHomeServer1",
        )
    },
    ("light.cmd.off.bus.25", "F450"): {"nack"},
    ("light.cmd.on.gen.0", "F450"): {"nack"},
    ("load.cmd.force.priority1", "3488"): {"nack"},
    ("load.cmd.force.priority1", "F450"): {"nack"},
    ("load.cmd.force.priority1", "F461"): {"nack"},
    ("load.cmd.force.priority1", "MyHomeServer1"): {"nack"},
    ("sound.cmd.source.on.1", "3488"): {"nack"},
    ("sound.cmd.source.on.1", "F450"): {"nack"},
    ("sound.cmd.source.on.1", "F461"): {"nack"},
    ("sound.cmd.source.on.1", "MyHomeServer1"): {"nack"},
    ("sound.cmd.source.on.2", "3488"): {"nack"},
    ("sound.cmd.source.on.2", "F450"): {"nack"},
    ("sound.cmd.source.on.2", "F461"): {"nack"},
    ("sound.cmd.source.on.2", "MyHomeServer1"): {"nack"},
    ("sounddiff.cmd.turn_on_with_source.area1.point1.output_area1", "F450"): {"nack"},
    ("sounddiff.cmd.turn_on_with_source.area1.point1.output_area1", "H4684"): {"nack"},
    ("sounddiff.cmd.turn_on_with_source.area1.point1.output_area1", "MH200"): {"nack"},
    ("sounddiff.cmd.turn_on_with_source.area1.point1.output_area1", "MH202"): {"nack"},
    ("thermo.capture.central.auto_generic.cu99.no_effect", "H4684"): {"nack"},
    ("thermo.capture.central.auto_generic.cu99.no_effect", "MH200"): {"nack"},
    ("thermo.cmd.central.mode.cool.cu99", "H4684"): {"nack"},
    ("thermo.cmd.central.mode.cool.cu99", "MH200"): {"nack"},
    ("thermo.cmd.central.mode.heat.cu4", "H4684"): {"nack"},
    ("thermo.cmd.central.mode.heat.cu4", "MH200"): {"nack"},
    ("thermo.cmd.central.mode.heat.cu99", "H4684"): {"nack"},
    ("thermo.cmd.central.mode.heat.cu99", "MH200"): {"nack"},
}


def test_empty_bus_gateways_still_nack_forwarded_frames():
    """Keep EMPTY_BUS_NACK_GATEWAYS only while the oracle still records empty-bus NACKs.

    Once own-firmware-oracle re-runs these suites with devices that acknowledge, a
    forwarded frame stops replying NACK, and the special case in _refused() can go.
    """
    for product in sorted(EMPTY_BUS_NACK_GATEWAYS):
        rows = [e for entries in ALL_VERDICTS.values() for e in entries if e["product"] == product]
        forwarded = [e for e in rows if e["verdict"] == "out"]
        assert forwarded, f"{product} has no forwarded frames in the oracle"
        nacked = [e for e in forwarded if e["reply"] == "nack"]
        assert nacked, f"{product} no longer NACKs forwarded frames; drop it from EMPTY_BUS_NACK_GATEWAYS"


def test_golden_corpus_against_firmware_oracle():
    """Verify that valid downstream commands in the golden corpus are not rejected by firmware."""
    if not CORPUS_JSON_PATH.is_file():
        pytest.skip("tests/golden/corpus.json fixture not found")

    with open(CORPUS_JSON_PATH, "r", encoding="utf-8") as f:
        corpus = json.load(f)

    # Collect commands that exist in the oracle
    checked_count = 0
    failures: list[str] = []

    for fixture in corpus:
        fixture_id = fixture.get("id", "")
        frame = fixture.get("frame")
        direction = fixture.get("direction")
        # Only evaluate downstream commands where direction is command/down
        if direction not in ("command", "down"):
            continue

        if frame in ALL_VERDICTS:
            entries = ALL_VERDICTS[frame]
            for entry in entries:
                # Unsupported over LAN. Keep raw OWNd profile and parser conformance
                # checks separate from the gateway command acceptance matrix.
                if entry["product"] == "F460":
                    continue
                checked_count += 1
                reply = entry.get("reply")
                product = str(entry.get("product"))
                expected_discrepancy = KNOWN_GATEWAY_DISCREPANCIES.get((fixture_id, product))
                if expected_discrepancy is not None:
                    # Assert expected known divergence behavior on this gateway
                    assert reply in expected_discrepancy, (
                        f"Expected known discrepancy {fixture_id} on {product} to be in "
                        f"{expected_discrepancy}, got {reply}"
                    )
                    continue

                if fixture.get("valid", True) and not fixture.get("expected_rejection", False):
                    if _refused(entry):
                        failures.append(
                            f"Corpus command {fixture_id} ({frame}) refused on {product} "
                            f"{entry['version']}: {reply}/{entry['verdict']} (suite: {entry['suite']})"
                        )

    assert checked_count > 0, "No corpus commands intersected with firmware oracle verdicts"
    assert not failures, "Firmware refused golden corpus commands:\n" + "\n".join(failures)


@pytest.mark.parametrize(
    ("frame", "expected_reply", "expected_verdict", "expected_gateways"),
    [
        ("*#1*0*#1*100*0##", "nack", "silent", {"MH200N", "MyHomeServer1"}),
        ("*#1*31*#1*100*0##", "nack", "silent", {"MH200N", "MyHomeServer1"}),
        ("*#1*31*#1*100*255##", "nack", "silent", {"MH200N", "MyHomeServer1"}),
        ("*#1*31*#1*100*5##", "nack", "silent", {"MH200N", "MyHomeServer1"}),
    ],
)
def test_known_firmware_rejections(
    frame: str, expected_reply: str, expected_verdict: str, expected_gateways: set[str]
):
    """Verify that known protocol boundary frames produce expected rejections on target gateways."""
    assert frame in ALL_VERDICTS, f"Target frame {frame} missing from oracle verdicts"
    entries = [e for e in ALL_VERDICTS[frame] if e["product"] in expected_gateways]
    assert len(entries) >= len(expected_gateways)

    for entry in entries:
        assert entry["reply"] == expected_reply, (
            f"Frame {frame} on {entry['product']} expected reply {expected_reply}, got {entry['reply']}"
        )
        assert entry["verdict"] == expected_verdict, (
            f"Frame {frame} on {entry['product']} expected verdict {expected_verdict}, got {entry['verdict']}"
        )


def test_what19_fault_emitted_event():
    """Verify that *#1*74## produces the expected WHAT 19 lighting fault event on MH200N."""
    frame = "*#1*74##"
    assert frame in ALL_VERDICTS, f"Frame {frame} missing from oracle index"
    entries = ALL_VERDICTS[frame]
    mh200n_entries = [e for e in entries if e["product"] == "MH200N"]
    assert len(mh200n_entries) > 0

    # MH200N emits bus frame and OWN event *1*19*74##
    found_fault_event = False
    for entry in mh200n_entries:
        assert entry["verdict"] == "out"
        if "*1*19*74##" in entry["emitted_own"]:
            found_fault_event = True

    assert found_fault_event, f"Expected *1*19*74## in emitted_own for {frame} on MH200N"


def test_all_gateway_responses_conform_to_openwebnet_protocol():
    """Verify that every verdict entry adheres strictly to OpenWebNet framing rules."""
    valid_replies = {"ack", "nack", "-"}
    valid_verdicts = {"out", "silent", "timeout", "crash"}

    for inp, entries in ALL_VERDICTS.items():
        is_own_frame = inp.startswith("*") and inp.endswith("##")
        is_hex_bus_stimulus = bool(_HEX_BUS_FRAME_RE.match(inp)) and all(
            entry.get("direction") == "up" for entry in entries
        )
        assert is_own_frame or is_hex_bus_stimulus, f"Invalid input frame format: {inp}"
        for entry in entries:
            assert entry["reply"] in valid_replies, (
                f"Invalid reply '{entry['reply']}' for {inp} on {entry['product']}"
            )
            assert entry["verdict"] in valid_verdicts, (
                f"Invalid verdict '{entry['verdict']}' for {inp} on {entry['product']}"
            )
            for bus_hex in entry.get("bus_frames", []):
                # Verify bus frame consists of space-separated hex bytes
                tokens = bus_hex.split()
                assert len(tokens) > 0, f"Empty bus frame for {inp}"
                for token in tokens:
                    assert len(token) == 2, f"Invalid hex token '{token}' in bus frame '{bus_hex}'"
                    int(token, 16)  # Asserts valid hex representation
            for own_frame in entry.get("emitted_own", []):
                assert own_frame.startswith("*") and own_frame.endswith("##"), (
                    f"Invalid emitted OpenWebNet frame: {own_frame}"
                )


def test_dimmer_level_cross_gateway_behavior():
    """Verify MH200N and MyHomeServer1 forward the dimmer level write *1*0#1*31## identically.

    Both put the same SCS bus frame on the bus. MyHomeServer1's NACK is not a
    refusal: in its v8 PIC mode it ACKs only once a device acknowledges the frame,
    and the oracle runs on an empty bus (see EMPTY_BUS_NACK_GATEWAYS). The MH200N
    ACKs on transmission.
    """
    frame = "*1*0#1*31##"
    assert frame in ALL_VERDICTS
    entries = {e["product"]: e for e in ALL_VERDICTS[frame]}

    assert "MH200N" in entries
    assert "MyHomeServer1" in entries

    mh200n = entries["MH200N"]
    mhs1 = entries["MyHomeServer1"]

    # Both gateways transmit the identical bus frame to the lighting actuator:
    expected_bus = ["24 30 36 44 31 33 31 30 31 34 32 30 44 30 31 30 30 30 31 0d"]
    assert mh200n["bus_frames"] == expected_bus
    assert mhs1["bus_frames"] == expected_bus

    # Neither refuses it; only the empty-bus reply differs:
    assert mh200n["verdict"] == mhs1["verdict"] == "out"
    assert not _refused(mh200n)
    assert not _refused(mhs1)
    assert mh200n["reply"] == "ack"
    assert mhs1["reply"] == "nack"


def _unpinned_smoke_skip_reason() -> str | None:
    """Return a skip reason when running an unpinned OWNd smoke target ('latest' or 'dev').

    ``tests/golden/firmware_oracle.json`` and ``GATEWAY_DISCOVERY_METADATA[...]['pinned_whos']``
    are version-locked to the ``OWNd==`` pin in ``custom_components/myhome/manifest.json``.
    Asserting exact equality against a newer PyPI release (``latest``) or upstream
    ``OWNd@master`` (``dev``) causes guaranteed false failures on unrelated MyHOME PRs
    whenever OWNd updates gateway profiles or oracle snapshots ahead of MyHOME's pin bump.
    The ``pinned`` smoke target (including dev fallback on pin-bump PRs) and the regular
    pytest suite continue to enforce full lockstep.
    """
    target = os.environ.get("OWND_SMOKE_TARGET") or (
        os.environ.get("OWND_TARGET") if os.environ.get("OWND_SMOKE_TEST") else None
    )
    if target in ("latest", "dev"):
        try:
            installed = importlib.metadata.version("OWNd")
        except importlib.metadata.PackageNotFoundError:
            installed = "unknown"
        return (
            f"Profile/oracle lockstep check applies to the pinned OWNd target; "
            f"skipping on unpinned smoke target '{target}' (installed OWNd {installed})."
        )
    return None


def test_discovery_profiles_exist_in_ownd():
    """Verify every gateway profile referenced by MyHOME resolves to a concrete OWNd profile.

    Unlike ``test_gateway_profiles_match_oracle_verdicts``, this runs on every smoke target
    (``pinned``, ``latest``, and ``dev``) so a renamed or removed OWNd profile fails fast.
    """
    from OWNd.profiles import GenericGatewayProfile, get_gateway_profile

    from scripts.update_gateway_profiles import GATEWAY_DISCOVERY_METADATA, GATEWAY_METADATA

    missing: list[str] = []
    seen: set[str] = set()
    for row in (*GATEWAY_METADATA, *GATEWAY_DISCOVERY_METADATA):
        prof_name = str(row.get("profile_name", ""))
        if not prof_name or prof_name in seen:
            continue
        seen.add(prof_name)
        prof = get_gateway_profile(prof_name)
        if (
            prof is None
            or isinstance(prof, GenericGatewayProfile)
            or not callable(getattr(prof, "supports_who", None))
        ):
            missing.append(prof_name)
    assert missing == [], f"MyHOME gateway profile(s) missing in installed OWNd: {missing}"


def test_gateway_profiles_match_oracle_verdicts():
    """Verify OWNd gateway profiles and MyHOME startup discovery metadata match firmware oracle verdicts."""
    skip_reason = _unpinned_smoke_skip_reason()
    if skip_reason is not None:
        pytest.skip(skip_reason)

    from scripts.update_gateway_profiles import verify_profiles_against_oracle

    violations = verify_profiles_against_oracle(ORACLE_JSON_PATH)
    assert violations == [], "Gateway profile / discovery oracle mismatches:\n" + "\n".join(violations)


TRACES_DIR = REPO_ROOT / "tests" / "fixtures" / "traces"
F461_LIVE_TRACES = (
    TRACES_DIR / "f461_live_2026-10-18" / "myhome_trace_F461_live_2026-10-18.json",
    TRACES_DIR / "f461_who14_live_2026-10-18" / "myhome_trace_F461_who14_live_2026-10-18.json",
)


@pytest.mark.parametrize("trace_path", F461_LIVE_TRACES, ids=lambda path: path.parent.name)
def test_f461_live_trace_agrees_with_oracle(trace_path: Path):
    """Check a live F461 2.0.11 capture against OWNd and the F461 020011 oracle (#735, #745).

    Every event the capture decoded must still decode to the same OWNd class, and every
    command the gateway answered must agree with the oracle: the F461 ACKs a frame the
    oracle saw reach the bus (``out``) and NACKs one it dropped (``silent``). The oracle's
    ``reply`` field is not compared: for ``*1*1*0##``, ``*#2*0##`` and
    ``*#18*51*#1200#1*0##`` it records a NACK where the hardware ACKed.
    """
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["gateway"]["model"] == "F461"
    assert trace["gateway"]["firmware"] == "2.0.11"

    decoded = [row for row in trace["rows"] if "ownd_class" in row]
    assert decoded, f"{trace_path.name} records no decoded events"
    for row in decoded:
        parsed_class = type(OWNMessage.parse(row["frame"])).__name__
        assert parsed_class == row["ownd_class"], (
            f"{row['frame']} decoded to {parsed_class}, the capture recorded {row['ownd_class']}"
        )

    compared = 0
    for row in trace["rows"]:
        if "ack" not in row:
            continue
        entry = next(
            (
                e
                for e in ALL_VERDICTS.get(row["frame"], [])
                if e["product"] == "F461" and e["version"] == "020011"
            ),
            None,
        )
        if entry is None:
            continue
        compared += 1
        assert entry["verdict"] in ("out", "silent"), f"{row['frame']}: oracle verdict {entry['verdict']}"
        assert row["ack"] == (entry["verdict"] == "out"), (
            f"{row['frame']} ({row['run']}): live ack={row['ack']}, oracle verdict {entry['verdict']}"
        )
    assert compared, f"{trace_path.name} shares no answered command with the F461 oracle"

