#!/usr/bin/env python3
"""Strip personal data from a plant fixture (tests/fixtures/plants/<plant>/).

A plant fixture is a user's ``myhome.yaml`` plus the integration's diagnostics
download. The test harness only needs the *shape* of the plant - which WHO /
WHERE addresses exist, their platforms and options, and the frames the bus
produced. It does not need room names, family names, LAN addresses, gateway
MACs, config-entry ids or passwords, so this script replaces them:

- device keys and names become ``<platform>_<where>`` / ``<Label> <where>``
  (``light_10`` / ``Light 10``), deterministically, so replayed entity ids are
  predictable (``light.light_10``); the class stays in the key
  (``sensor_51_power``) so a meter's entries keep one device name, and a bus
  interface stays part of the identity (``cover_11i02`` / ``Cover 11I02``);
- IPv4 addresses become ``192.0.2.<n>`` (RFC 5737 documentation range), MACs
  ``00:03:50:00:<issue number>`` (the BTicino OUI is public, the rest is
  synthetic), the config-entry id a synthetic ULID-shaped string, passwords
  ``null``, the Home Assistant time zone ``UTC``.

``myhome.yaml`` is edited line by line: everything that is not one of those
values - quoting, indentation, the file header - stays byte for byte, so a
reviewer sees only what changed. Section comments inside a platform
(``# -- Kitchen --``) become ``# -- group n --``. The diagnostics are parsed,
sanitized as a structure (a numeric password, an escaped quote or single-line
JSON cannot slip through a text pass) and written back with the bus frames one
per line.

Run it on every contributed fixture before committing::

    python scripts/anonymize_plant_fixture.py tests/fixtures/plants/issue_999_f454

It prints the mapping old entity id -> new entity id so tests can be updated,
and the same input always yields the same output. ``--check`` reports personal
data in files or directories instead of rewriting (the pre-commit hook and
``tests/test_fixture_privacy.py`` run it over the whole test tree).
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import json
import re
import sys
import zlib
from pathlib import Path
from typing import Any

import yaml

IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
EUI64 = re.compile(r"(?<![0-9A-Fa-f:-])\b(?:[0-9A-Fa-f]{2}[:-]){7}[0-9A-Fa-f]{2}\b(?![0-9A-Fa-f:-])")
COMPACT_EUI64_CONTEXT = re.compile(
    r"(zigbee_inventory\.|myhome_trace_)([0-9A-Fa-f]{16})(?![0-9A-Fa-f])"
)
MAC = re.compile(r"(?<![0-9A-Fa-f]{2}:)\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b(?!:[0-9A-Fa-f]{2})")
WHO13_IPV4 = re.compile(
    r"(\*#13\*[^*]*\*#?(?:10|13|50|51|52))\*(\d{1,3})\*(\d{1,3})\*(\d{1,3})\*(\d{1,3})(?:\*?##|(?![0-9*#]))"
)
WHO13_MAC = re.compile(
    r"(\*#13\*[^*]*\*#?12)((?:\*[0-9A-Fa-f]{1,3}){4,8})(?:\*?##|(?![0-9A-Fa-f*#]))"
)
ZIGBEE_UNICAST_WHERE = re.compile(
    r"(?<![0-9A-Za-z#])([1-9]\d{3,9})(\d{2})#9(?![0-9]|#(?!#))"
)
ZIGBEE_DEVICE_LABEL = re.compile(r"\b(ZigBee\s+|zigbee_)([1-9]\d{4,9})(?=_|\b)")
ZIGBEE_JSON_ADDR_FIELD = re.compile(
    r'("(?:addr|address)"\s*:\s*"?)([1-9]\d{4,9})("?)(?=\s*[,}\]])'
)
SYNTHETIC_ZIGBEE_ADDR = re.compile(r"^(?:700\d{3,6}|1000\d{2})$")
SERIAL_BY_ID = re.compile(r"/dev/serial/by-(?:id|path)/[^\s\"',]+")
SYNTHETIC_SERIAL_BY_ID = "/dev/serial/by-id/usb-0000_0000-if00"
YAML_KEY = re.compile(r"^(\s*)([^\s#][^:]*):(\s*)(.*)$")

LABELS = {
    "light": "Light",
    "switch": "Switch",
    "cover": "Cover",
    "climate": "Climate Zone",
    "binary_sensor": "Binary Sensor",
    "sensor": "Sensor",
    "media_player": "Audio Zone",
    "button": "Button",
    "alarm_control_panel": "Alarm Zone",
}
CLASS_KEYS = ("class", "device_class")
NAME_KEYS = ("name", "entity_name")


def slugify(text: str) -> str:
    """Home Assistant's entity-id slug of a name (ASCII letters, digits, ``_``)."""
    import unicodedata

    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", text.lower())).strip("_")


def _line_end(line: str) -> str:
    return line[len(line.rstrip("\r\n")):]


class Anonymizer:
    def __init__(self, plant: str) -> None:
        self.plant = plant
        self.ips: dict[str, str] = {}
        self.macs: dict[str, str] = {}
        self.eui64s: dict[str, str] = {}
        self.zigbee_addrs: dict[str, str] = {}
        self.entity_ids: dict[str, str] = {}
        #: (platform, old device key) -> (new device key, new name)
        self.devices: dict[tuple[str, str], tuple[str, str]] = {}

    # ── scalars ──────────────────────────────────────────────────────

    def _plant_offset(self, seen_count: int) -> int:
        # Plant-specific so fixtures never share a gateway identity: the first number in
        # the plant name (the issue number) fills the last two octets, later entries count up.
        number = re.search(r"\d+", self.plant)
        return int((number.group(0) if number else "0")[-4:], 16) + seen_count

    def _zigbee_offset(self, seen_count: int) -> int:
        number = re.search(r"\d+", self.plant)
        base = int((number.group(0) if number else "0")[-4:])
        return (base if base > 0 else 1) + seen_count

    def zigbee_addr(self, raw_addr: str) -> str:
        addr = raw_addr.strip()
        if not (addr.isascii() and addr.isdigit() and 1 <= int(addr) <= 4294967295):
            return raw_addr
        if addr in self.zigbee_addrs:
            return self.zigbee_addrs[addr]
        if _is_safe_zigbee_addr(addr):
            return addr
        idx = len(self.zigbee_addrs)
        candidate = f"700{self._zigbee_offset(idx):04d}"
        used = set(self.zigbee_addrs.values())
        while candidate in used:
            idx += 1
            candidate = f"700{self._zigbee_offset(idx):04d}"
        self.zigbee_addrs[addr] = candidate
        return candidate

    def _zigbee_where_sub(self, match: re.Match[str]) -> str:
        addr, unit = match.group(1), match.group(2)
        if not (1 <= int(addr) <= 4294967295):
            return match.group(0)
        return f"{self.zigbee_addr(addr)}{unit}#9"

    def _zigbee_label_sub(self, match: re.Match[str]) -> str:
        prefix, addr = match.group(1), match.group(2)
        if not (1 <= int(addr) <= 4294967295):
            return match.group(0)
        return f"{prefix}{self.zigbee_addr(addr)}"

    def _zigbee_json_addr_sub(self, match: re.Match[str]) -> str:
        head, addr, tail = match.group(1), match.group(2), match.group(3)
        if not (1 <= int(addr) <= 4294967295):
            return match.group(0)
        return f"{head}{self.zigbee_addr(addr)}{tail}"

    def ip(self, match: re.Match[str]) -> str:
        return self.ips.setdefault(match.group(0), f"192.0.2.{len(self.ips) + 1}")

    def eui64(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        canon = raw.lower().replace("-", ":")
        base = self._plant_offset(len(self.eui64s))
        synth = self.eui64s.setdefault(
            canon,
            f"00:03:50:00:00:00:{base >> 8:02x}:{base & 0xFF:02x}",
        )
        return synth.replace(":", "-") if "-" in raw and ":" not in raw else synth

    def compact_eui64_context(self, match: re.Match[str]) -> str:
        prefix, hex16 = match.group(1), match.group(2).lower()
        colon = ":".join(hex16[i : i + 2] for i in range(0, 16, 2))
        base = self._plant_offset(len(self.eui64s))
        synth = self.eui64s.setdefault(
            colon,
            f"00:03:50:00:00:00:{base >> 8:02x}:{base & 0xFF:02x}",
        )
        return f"{prefix}{synth.replace(':', '')}"

    def mac(self, match: re.Match[str]) -> str:
        base = self._plant_offset(len(self.macs))
        return self.macs.setdefault(match.group(0).lower(), f"00:03:50:00:{base >> 8:02x}:{base & 0xFF:02x}")

    def who13_ip(self, match: re.Match[str]) -> str:
        octets = (match.group(2), match.group(3), match.group(4), match.group(5))
        if all(int(o) == 0 for o in octets) or any(int(o) > 255 for o in octets):
            return match.group(0)
        dotted = ".".join(str(int(o)) for o in octets)
        synth = self.ips.setdefault(dotted, f"192.0.2.{len(self.ips) + 1}")
        term = "##" if match.group(0).endswith("##") else ""
        return f"{match.group(1)}*{synth.replace('.', '*')}{term}"

    def who13_mac(self, match: re.Match[str]) -> str:
        parts = match.group(2).lstrip("*").split("*")
        if all(p in ("0", "00", "000") for p in parts):
            return match.group(0)
        term = "##" if match.group(0).endswith("##") else ""
        if len(parts) == 8 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
            colon = ":".join(f"{int(p):02x}" for p in parts)
            base = self._plant_offset(len(self.eui64s))
            synth = self.eui64s.setdefault(
                colon, f"00:03:50:00:00:00:{base >> 8:02x}:{base & 0xFF:02x}"
            )
            dec_octets = "*".join(str(int(o, 16)) for o in synth.split(":"))
            return f"{match.group(1)}*{dec_octets}{term}"
        if len(parts) == 6 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
            colon = ":".join(f"{int(p):02x}" for p in parts)
        elif len(parts) == 6 and all(len(p) <= 2 for p in parts):
            colon = ":".join(p.lower().zfill(2) for p in parts)
        elif all(p.isdigit() for p in parts) and any(int(p) > 255 for p in parts):
            return match.group(0)
        else:
            return f"{match.group(1)}{'*0' * len(parts)}{term}"
        number = re.search(r"\d+", self.plant)
        base = int((number.group(0) if number else "0")[-4:], 16) + len(self.macs)
        synth = self.macs.setdefault(colon, f"00:03:50:00:{base >> 8:02x}:{base & 0xFF:02x}")
        dec_octets = "*".join(str(int(o, 16)) for o in synth.split(":"))
        return f"{match.group(1)}*{dec_octets}{term}"

    def scrub_text(self, text: str) -> str:
        text = SERIAL_BY_ID.sub(SYNTHETIC_SERIAL_BY_ID, text)
        text = COMPACT_EUI64_CONTEXT.sub(self.compact_eui64_context, text)
        text = WHO13_MAC.sub(self.who13_mac, WHO13_IPV4.sub(self.who13_ip, text))
        text = ZIGBEE_UNICAST_WHERE.sub(self._zigbee_where_sub, text)
        text = ZIGBEE_DEVICE_LABEL.sub(self._zigbee_label_sub, text)
        text = ZIGBEE_JSON_ADDR_FIELD.sub(self._zigbee_json_addr_sub, text)
        text = EUI64.sub(self.eui64, text)
        return MAC.sub(self.mac, IPV4.sub(self.ip, text))

    # ── myhome.yaml ──────────────────────────────────────────────────

    def plan_devices(self, config: dict[str, Any]) -> None:
        """Decide the new key and name of every device from the parsed configuration."""
        for gateway in config.values():
            if not isinstance(gateway, dict):
                continue
            for platform, devices in gateway.items():
                if platform in LABELS and isinstance(devices, dict):
                    self._plan_platform(platform, devices)

    def _plan_platform(self, platform: str, devices: dict[str, Any]) -> None:
        label = LABELS[platform]
        seen: dict[str, int] = {}
        for old_key, cfg in devices.items():
            if not isinstance(cfg, dict):
                continue
            where = self.scrub_text(str(cfg.get("where", cfg.get("zone", old_key))))
            interface = cfg.get("interface") or cfg.get("bus_interface")
            address = where.replace("#", "_").strip("_") + (f"I{interface}" if interface else "")
            klass = next((str(cfg[k]) for k in CLASS_KEYS if cfg.get(k)), "")
            # The key carries the class (a meter is one power and one energy entry, one
            # device name); the name is the address alone, as Home Assistant adds the
            # class to the entity id itself (sensor.sensor_51_power).
            tag = slugify(address + (f"_{klass}" if klass and platform in ("sensor", "binary_sensor") else ""))
            seen[tag] = seen.get(tag, 0) + 1
            if seen[tag] > 1:
                tag = f"{tag}_{seen[tag]}"
            new_key, new_name = f"{platform}_{tag}", f"{label} {address.replace('_', ' ')}"
            self.devices[(platform, str(old_key))] = (new_key, new_name)
            self.entity_ids[f"{platform}.{slugify(old_key)}"] = f"{platform}.{slugify(new_key)}"
            suffix = f"_{slugify(klass)}" if klass and platform in ("sensor", "binary_sensor") else ""
            for old_name in {cfg.get(k) for k in NAME_KEYS if cfg.get(k)}:
                base = slugify(str(old_name))
                self.entity_ids[f"{platform}.{base}"] = f"{platform}.{slugify(new_name)}"
                if suffix:
                    self.entity_ids[f"{platform}.{base}{suffix}"] = f"{platform}.{slugify(new_name)}{suffix}"

    def yaml_text(self, text: str) -> str:
        """Rewrite device keys, names and addresses in place; every other byte is kept."""
        self.plan_devices(yaml.safe_load(text))
        out: list[str] = []
        platform: str | None = None
        platform_indent = device_indent = -1
        device: tuple[str, str] | None = None
        groups = 0
        for line in text.splitlines(keepends=True):
            match = YAML_KEY.match(line.rstrip("\r\n"))
            if match is None:
                stripped = line.lstrip()
                if platform is not None and stripped.startswith("#") and len(line) - len(stripped) > platform_indent:
                    # Section comments inside a platform name rooms; keep the grouping, not the words
                    groups += 1
                    line = f"{line[: len(line) - len(stripped)]}# ── group {groups} ──{_line_end(line)}"
                out.append(self.scrub_text(line))
                continue
            lead, key, gap, value = match.group(1), match.group(2), match.group(3), match.group(4)
            indent = len(lead)
            if key in LABELS and value == "" and (platform is None or indent <= platform_indent):
                platform, platform_indent, device = key, indent, None
            elif platform is not None and indent > platform_indent and (device is None or indent <= device_indent) and value == "":
                device, device_indent = (platform, key), indent
                if device in self.devices:
                    line = f"{lead}{self.devices[device][0]}:{gap}{_line_end(line)}"
            elif device is not None and indent > device_indent and key in NAME_KEYS and device in self.devices:
                quote = value[0] if value[:1] in "\"'" else ""
                line = f"{lead}{key}:{gap}{quote}{self.devices[device][1]}{quote}{_line_end(line)}"
            elif platform is not None and indent <= platform_indent:
                platform, device = None, None
            out.append(self.scrub_text(line))
        return "".join(out)

    # ── diagnostics ──────────────────────────────────────────────────

    def json_text(self, text: str) -> str:
        """Parse the diagnostics, sanitize the structure, serialize it back.

        The file is a user's download: numeric passwords, escaped quotes,
        single-line JSON are all possible, so nothing here works on the text.
        """
        return dump_json(self.json_data(json.loads(text))) + "\n"

    def json_data(self, diag: Any) -> Any:
        """The sanitized diagnostics structure (a new object; the input is not modified)."""
        entry_id = f"01PLANT{slugify(self.plant).upper().replace('_', '')}".ljust(26, "0")[:26]
        original_id = None
        entry = diag.get("data", {}).get("config_entry") if isinstance(diag, dict) else None
        if isinstance(entry, dict) and isinstance(entry.get("entry_id"), str) and entry["entry_id"] != "**REDACTED**":
            original_id = entry["entry_id"]  # also keys setup_times
        elif isinstance(diag, dict):
            for k in (diag.get("setup_times") or {}):
                if re.fullmatch(r"01[A-Z0-9]{24}", k):
                    original_id = k
                    break

        def walk(value: Any, key: str | None = None, *, in_zigbee_inv: bool = False) -> Any:
            in_zb = in_zigbee_inv or key == "zigbee_inventory"
            if isinstance(value, dict):
                if key == "custom_components":
                    # what else the home runs is nobody's business
                    return {
                        k: walk(v, k, in_zigbee_inv=in_zb)
                        for k, v in value.items()
                        if k == "myhome"
                    }
                out_dict: dict[Any, Any] = {}
                for k, v in value.items():
                    if original_id and k == original_id:
                        new_k: Any = entry_id
                    elif (
                        in_zb
                        and key == "products"
                        and isinstance(k, str)
                        and k.isascii()
                        and k.isdigit()
                        and 1 <= int(k) <= 4294967295
                    ):
                        new_k = self.zigbee_addr(k)
                    elif isinstance(k, str):
                        new_k = self.scrub_text(k)
                    else:
                        new_k = k
                    out_dict[new_k] = walk(
                        v, k if isinstance(k, str) else None, in_zigbee_inv=in_zb
                    )
                return out_dict
            if isinstance(value, list):
                return [walk(v, key, in_zigbee_inv=in_zb) for v in value]
            if key in SECRET_KEYS:
                return None  # whatever the type: "12345", 12345, null
            if key == "entry_id" and isinstance(value, str):
                return entry_id
            if key == "timezone" and isinstance(value, str):
                return "UTC"
            if key == "file_path" and isinstance(value, str):
                return "/config/myhome.yaml"
            if key == "serial_port" and isinstance(value, str):
                return value if value == "**REDACTED**" else "/dev/ttyUSB0"
            if key == "copied_from" and isinstance(value, str):
                return self.entity_ids.get(value, "cover.cover_11i02")
            if key in ("addr", "address"):
                if (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and (in_zb or 10000 <= value <= 4294967295)
                    and 1 <= value <= 4294967295
                ):
                    return int(self.zigbee_addr(str(value)))
                if (
                    isinstance(value, str)
                    and value.isascii()
                    and value.isdigit()
                    and (in_zb or 10000 <= int(value) <= 4294967295)
                    and 1 <= int(value) <= 4294967295
                ):
                    return self.zigbee_addr(value)
            if isinstance(value, str):
                if value in self.entity_ids:
                    value = self.entity_ids[value]
                if original_id and original_id in value:
                    value = value.replace(original_id, entry_id)
                return self.scrub_text(value)
            return value

        return walk(diag)


SECRET_KEYS = frozenset({"password", "pin", "token", "secret", "UDN", "friendly_name", "serial_number"})


def dump_json(value: Any, indent: int = 0) -> str:
    """``json.dumps(indent=2)``, except that a list of flat objects - the bus frames -
    keeps one object per line, so a fixture stays diffable and greppable."""
    pad, inner = " " * indent, " " * (indent + 2)
    if isinstance(value, dict):
        if not value:
            return "{}"
        items = (f"{inner}{json.dumps(str(k))}: {dump_json(v, indent + 2)}" for k, v in value.items())
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"
    if isinstance(value, list):
        if not value:
            return "[]"
        if all(isinstance(v, dict) and not any(isinstance(x, (dict, list)) for x in v.values()) for v in value):
            items = (inner + json.dumps(v, separators=(", ", ": ")) for v in value)
        else:
            items = (inner + dump_json(v, indent + 2) for v in value)
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    return json.dumps(value)


def anonymize(plant_dir: Path) -> Anonymizer:
    a = Anonymizer(plant_dir.name)
    yaml_path, diag_path = plant_dir / "myhome.yaml", plant_dir / "diagnostic_summary.json"
    yaml_path.write_bytes(a.yaml_text(yaml_path.read_bytes().decode("utf-8")).encode("utf-8"))
    if diag_path.exists():
        diag_path.write_bytes(a.json_text(diag_path.read_bytes().decode("utf-8")).encode("utf-8"))
    return a


PRIVATE_IP = re.compile(r"\b(10\.\d+|172\.(1[6-9]|2\d|3[01])|192\.168)\.\d+\.\d+\b")
LOCAL_PATH = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[A-Za-z]|/home/[a-z][a-z0-9_-]*/|/Users/[A-Za-z][a-z0-9_-]*/")
SECRET = re.compile(
    r'"(password|pin|token|secret)":\s*"(?!\*\*REDACTED)[^"]*\d[^"]*"|^\s*(password|pin|token|secret):\s*["\']?[^"\'\s]*\d',
    re.I | re.M,
)
#: A file may carry deliberate samples of what the check looks for (its own tests)
ALLOW_SAMPLES = "privacy-check: allow-samples"


DATA_SUFFIXES = (".json", ".yaml", ".yml", ".jsonl")
TRACE_FILENAME_MAC = re.compile(r"(?:^|_)([0-9a-fA-F]{16}|[0-9a-fA-F]{12})_\d{8}_\d{6}")
UNREDACTED_TRACE_HEADER = re.compile(
    r'"schema"\s*:\s*"myhome_bus_trace_v\d+"[^\n]*"redacted"\s*:\s*false'
    r'|"redacted"\s*:\s*false[^\n]*"schema"\s*:\s*"myhome_bus_trace_v\d+"'
)
_MAX_DECOMPRESSED_CHECK_BYTES = 64 * 1024 * 1024
_ORACLE_QEMU_WHO13_FRAMES = (
    "*#13**10*192*168*1*1##",
    "*#13**12*2*0*0*0*0*1##",
)


def _is_safe_who13_ipv4(octets: tuple[str, str, str, str]) -> bool:
    nums = tuple(int(x) for x in octets)
    if nums == (0, 0, 0, 0) or any(n > 255 for n in nums):
        return True
    return nums[:3] in ((192, 0, 2), (198, 51, 100), (203, 0, 113))


def _is_safe_who13_mac(fields_blob: str) -> bool:
    parts = fields_blob.lstrip("*").split("*")
    if all(p in ("0", "00", "000") for p in parts):
        return True
    if len(parts) in (6, 8):
        if (
            all(p.isdigit() for p in parts)
            and [int(p) for p in parts[:4]] == [0, 3, 80, 0]
            and all(0 <= int(p) <= 255 for p in parts)
        ):
            return True
        if all(len(p) <= 2 for p in parts):
            try:
                if [int(p, 16) for p in parts[:4]] == [0, 3, 0x50, 0]:
                    return True
            except ValueError:
                pass
    return False


def _is_safe_zigbee_addr(addr: str) -> bool:
    return (
        addr.isascii()
        and addr.isdigit()
        and 1 <= int(addr) <= 4294967295
        and SYNTHETIC_ZIGBEE_ADDR.fullmatch(addr) is not None
    )


def _json_has_real_zigbee_addr(
    value: Any, key: str | None = None, *, in_zigbee_inv: bool = False
) -> bool:
    in_zb = in_zigbee_inv or key == "zigbee_inventory"
    if isinstance(value, dict):
        for k, v in value.items():
            if (
                in_zb
                and key == "products"
                and isinstance(k, str)
                and k.isascii()
                and k.isdigit()
                and 1 <= int(k) <= 4294967295
                and not _is_safe_zigbee_addr(k)
            ):
                return True
            if _json_has_real_zigbee_addr(
                v, k if isinstance(k, str) else None, in_zigbee_inv=in_zb
            ):
                return True
        return False
    if isinstance(value, list):
        return any(_json_has_real_zigbee_addr(v, key, in_zigbee_inv=in_zb) for v in value)
    if key in ("addr", "address"):
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and (in_zb or 10000 <= value <= 4294967295)
            and 1 <= value <= 4294967295
        ):
            return not _is_safe_zigbee_addr(str(value))
        if (
            isinstance(value, str)
            and value.isascii()
            and value.isdigit()
            and (in_zb or 10000 <= int(value) <= 4294967295)
            and 1 <= int(value) <= 4294967295
        ):
            return not _is_safe_zigbee_addr(value)
    return False


def _has_real_zigbee_addr(text: str) -> bool:
    for m in ZIGBEE_UNICAST_WHERE.finditer(text):
        addr = m.group(1)
        if 1 <= int(addr) <= 4294967295 and not _is_safe_zigbee_addr(addr):
            return True
    for m in ZIGBEE_DEVICE_LABEL.finditer(text):
        addr = m.group(2)
        if 1 <= int(addr) <= 4294967295 and not _is_safe_zigbee_addr(addr):
            return True
    for m in ZIGBEE_JSON_ADDR_FIELD.finditer(text):
        addr = m.group(2)
        if 1 <= int(addr) <= 4294967295 and not _is_safe_zigbee_addr(addr):
            return True
    if "zigbee_inventory" in text or '"products"' in text:
        with contextlib.suppress(Exception):
            if _json_has_real_zigbee_addr(json.loads(text)):
                return True
    return False


def _is_data_file(path: Path) -> bool:
    return path.suffix in DATA_SUFFIXES or path.name.endswith(".jsonl.gz")


def _read_check_text(path: Path) -> tuple[str, list[str]]:
    if path.name.endswith(".jsonl.gz"):
        with gzip.open(path, "rb") as gz_fh:
            payload = gz_fh.read(_MAX_DECOMPRESSED_CHECK_BYTES + 1)
        if len(payload) > _MAX_DECOMPRESSED_CHECK_BYTES:
            prefix = payload[:_MAX_DECOMPRESSED_CHECK_BYTES].decode(
                "utf-8", errors="replace"
            )
            extra = [] if ALLOW_SAMPLES in prefix else ["oversized bus trace"]
            return prefix, extra
        return payload.decode("utf-8"), []
    return path.read_text(encoding="utf-8"), []


def findings(text: str, data_file: bool = True, *, filename: str = "") -> list[str]:
    """What in ``text`` looks like personal data (empty when clean).

    Data files (JSON / YAML / JSONL / JSONL.GZ) get the full rule set: a
    diagnostics download, bus trace capture, or plant configuration pasted into
    the tree lands there. Source files keep placeholder addresses and passwords
    on purpose, so only the strong signals apply to them: a local path with a
    user name, a real config-entry id.
    """
    found: list[str] = []
    if ALLOW_SAMPLES in text:
        return found
    is_firmware_oracle = (
        filename == "firmware_oracle.json"
        and '"generator": "own-firmware-oracle"' in text
    )
    if is_firmware_oracle:
        for qemu_frame in _ORACLE_QEMU_WHO13_FRAMES:
            text = text.replace(qemu_frame, "")
    has_lan_ip = bool(PRIVATE_IP.search(text)) or any(
        not _is_safe_who13_ipv4((m.group(2), m.group(3), m.group(4), m.group(5)))
        for m in WHO13_IPV4.finditer(text)
    )
    if data_file and has_lan_ip:
        found.append("LAN address")
    has_real_mac = (
        any(
            not m.lower().replace("-", ":").startswith("00:03:50:00:")
            for m in EUI64.findall(text) + MAC.findall(text)
        )
        or any(not _is_safe_who13_mac(m.group(2)) for m in WHO13_MAC.finditer(text))
        or any(
            not m.group(2).lower().startswith("00035000")
            for m in COMPACT_EUI64_CONTEXT.finditer(text)
        )
        or any(
            not m.lower().startswith("00035000")
            for m in TRACE_FILENAME_MAC.findall(filename)
        )
    )
    if data_file and has_real_mac:
        found.append("non-synthetic MAC")
    if data_file and not is_firmware_oracle and _has_real_zigbee_addr(text):
        found.append("non-synthetic ZigBee address")
    if data_file and any(m != SYNTHETIC_SERIAL_BY_ID for m in SERIAL_BY_ID.findall(text)):
        found.append("serial by-id path")
    if data_file and SECRET.search(text):
        found.append("secret value")
    if data_file and UNREDACTED_TRACE_HEADER.search(text):
        found.append("unredacted bus trace")
    if LOCAL_PATH.search(text):
        found.append("local path")
    if any(not u.startswith("01PLANT") for u in re.findall(r"\b01[A-Z0-9]{24}\b", text)):
        found.append("config-entry id")
    return found


def check(paths: list[Path]) -> int:
    """Report personal data in the given files or directories; exit 1 when any is found."""
    files = [
        f
        for path in paths
        for f in (path.rglob("*") if path.is_dir() else [path])
        if f.is_file()
        and (_is_data_file(f) or f.suffix in (".py", ".md", ".js", ".ambr"))
        and "translations" not in f.parts
    ]
    dirty = 0
    for f in sorted(files):
        try:
            text, extra_hits = _read_check_text(f)
        except (UnicodeDecodeError, OSError, EOFError, zlib.error):
            if f.name.endswith(".jsonl.gz"):
                hits = [*findings("", data_file=True, filename=f.name), "corrupt bus trace"]
                dirty += 1
                print(f"{f}: {', '.join(hits)}")
            continue
        hits = [*findings(text, data_file=_is_data_file(f), filename=f.name), *extra_hits]
        if hits:
            dirty += 1
            print(f"{f}: {', '.join(hits)}")
    print(f"{len(files)} files checked, {dirty} with personal data")
    return 1 if dirty else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("plant", type=Path, nargs="+", help="fixture directory (tests/fixtures/plants/<plant>), or files/directories with --check")
    parser.add_argument("--mapping", type=Path, help="write the old -> new entity id / address mapping as JSON")
    parser.add_argument("--check", action="store_true", help="report personal data instead of rewriting; exit 1 when any is found")
    args = parser.parse_args(argv)
    if args.check:
        return check(args.plant)
    mapping: dict[str, Any] = {}
    for plant in args.plant:
        a = anonymize(plant)
        mapping[plant.name] = {
            "entity_ids": a.entity_ids,
            "ips": a.ips,
            "macs": a.macs,
            "eui64s": a.eui64s,
            "zigbee_addresses": a.zigbee_addrs,
        }
        print(
            f"{plant}: {len(a.devices)} devices, {len(a.ips)} IPs, "
            f"{len(a.macs)} MACs, {len(a.eui64s)} EUI-64s, "
            f"{len(a.zigbee_addrs)} ZigBee addresses rewritten"
        )
    if args.mapping:
        args.mapping.write_text(json.dumps(mapping, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
