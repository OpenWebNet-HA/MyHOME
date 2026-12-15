"""Repo-wide IEEE EUI-64 and OpenZigBee hardening tests (WP-2 / PR #956)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.binary_sensor import (
    _FOREIGN_MAC_PREFIX_RE,
    classify_binary_sensor_registry_entry,
)
from custom_components.myhome.const import (
    CONF_BUS_TOPOLOGY,
    CONF_COVER_TRAVEL_TIMES,
    CONF_FILE_PATH,
    CONF_GATEWAY_ROLE,
    CONF_PLATFORMS,
    CONF_PRIMARY_GATEWAY,
    CONF_SERIAL_PORT,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    PLATFORMS,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    TOPOLOGY_SHARED,
    normalize_gateway_mac,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.discovery import Address, announce_new_device
from custom_components.myhome.frame_safety import _ADDR_TOKEN_RE, _is_placeholder_model_key
from custom_components.myhome.gateway import (
    _NETWORK_ADDR_RE,
    MyHOMEGatewayHandler,
    _resolve_model_key,
)
from custom_components.myhome.legacy_yaml import (
    _same_mac,
    canonicalise_imported_platforms,
    load_legacy_myhome_yaml,
)
from custom_components.myhome.migrate import (
    _canonical_point_id,
    migrate_canonical_point_addresses,
    migrate_entry_and_registries,
)
from custom_components.myhome.number import async_setup_entry as async_setup_number_entry
from custom_components.myhome.services import (
    normalize_gateway_mac as services_normalize_gateway_mac,
)
from custom_components.myhome.topology import (
    GatewayTopologyMixin,
    dependents,
    entry_for_mac,
    entry_mac,
    entry_primary_mac,
    validate_shared_bus_topology,
)

EUI64 = "00:12:4b:00:01:02:03:04"
OTHER_EUI64 = "00:12:4b:00:99:88:77:66"


# ── 1. const.py & services.py ───────────────────────────────────────────────


def test_normalize_gateway_mac_reexported_and_covers_all_spellings():
    """const.normalize_gateway_mac is re-exported by services.py and handles 6/8-octet IDs."""
    assert services_normalize_gateway_mac is normalize_gateway_mac

    for raw in (
        "00:12:4b:00:01:02:03:04",
        "00:12:4B:00:01:02:03:04",
        "00-12-4B-00-01-02-03-04",
        "0012.4B00.0102.0304",
        "00124B0001020304",
        " 0:12:4b:0:1:2:3:4 ",
        "0-12-4B-0-1-2-3-4",
    ):
        assert normalize_gateway_mac(raw) == EUI64

    for raw in (
        "00:03:50:aa:bb:cc",
        "00-03-50-AA-BB-CC",
        "0003.50AA.BBCC",
        "000350AABBCC",
    ):
        assert normalize_gateway_mac(raw) == "00:03:50:aa:bb:cc"
    assert normalize_gateway_mac("0:3:50:a:b:c") == "00:03:50:0a:0b:0c"

    assert normalize_gateway_mac(None) is None
    assert normalize_gateway_mac(12345) is None
    assert normalize_gateway_mac("") is None
    assert normalize_gateway_mac("   ") is None
    assert normalize_gateway_mac("mock-gw") == "mock-gw"


# ── 2. gateway.py & frame_safety.py ─────────────────────────────────────────


@pytest.mark.parametrize(
    "raw_serial",
    [
        "00:12:4B:00:01:02:03:04",
        "00-12-4B-00-01-02-03-04",
        "00124B0001020304",
        "0:12:4B:0:1:2:3:4",
    ],
)
def test_gateway_handler_mac_normalizes_eui64(hass: HomeAssistant, raw_serial: str):
    """MyHOMEGatewayHandler.mac normalizes 8-octet EUI-64 serials to lowercase colon form."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SERIAL_PORT: "/dev/ttyUSB0", CONF_MAC: raw_serial},
        unique_id=EUI64,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.myhome.gateway.OWNGateway"):
        handler = MyHOMEGatewayHandler(hass, entry)
    handler.gateway.serial = raw_serial
    assert handler.mac == EUI64
    assert handler.unique_id == EUI64


def test_hyphenated_eui64_fully_stripped_in_gateway_and_frame_safety():
    """Hyphenated 8-octet EUI-64 tokens leave no trailing 2-octet fragments in model resolution."""
    # Trailing octets "-F4-54" would previously leak after 6-octet match and falsely resolve to F454
    raw = "Generic 00-12-4B-00-01-02-F4-54"
    assert _NETWORK_ADDR_RE.sub("", raw).strip() == "Generic"
    assert _resolve_model_key(raw) != "F454"

    assert _ADDR_TOKEN_RE.sub("", "MyHOME 00-12-4B-00-01-02-03-04").strip() == "MyHOME"
    assert _is_placeholder_model_key(
        "MyHOME 00-12-4B-00-01-02-03-04",
        "MyHOME 00-12-4B-00-01-02-03-04",
    )
    assert _is_placeholder_model_key(
        "MyHOME 00-03-50-AA-BB-CC",
        "MyHOME 00-03-50-AA-BB-CC",
    )
    assert not _is_placeholder_model_key(
        "F454 00-12-4B-00-01-02-03-04",
        "F454 00-12-4B-00-01-02-03-04",
    )


# ── 3. binary_sensor.py ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "foreign_uid",
    [
        f"{OTHER_EUI64}-32818401#9-motion",
        "00-12-4B-00-99-88-77-66-32818401#9-motion",
        "00124B0099887766-32818401#9-motion",
        "00:03:50:99:88:77-12-motion",
        "00-03-50-99-88-77-12-motion",
        "000350998877-12-motion",
    ],
)
def test_binary_sensor_foreign_eui64_prefix_rejected(foreign_uid: str):
    """Foreign 8-octet EUI-64 (colon, hyphen, compact) prefixes are rejected in multi-gateway setups."""
    assert _FOREIGN_MAC_PREFIX_RE.match(foreign_uid) is not None
    reg_entry = SimpleNamespace(unique_id=foreign_uid, device_class="motion", original_device_class="motion")
    assert classify_binary_sensor_registry_entry(reg_entry, EUI64, EUI64) is None


def test_binary_sensor_own_eui64_prefix_classified():
    """Own gateway's EUI-64 binary sensor is classified normally."""
    reg_entry = SimpleNamespace(
        unique_id=f"{EUI64}-32818401#9-motion",
        device_class="motion",
        original_device_class="motion",
    )
    assert classify_binary_sensor_registry_entry(reg_entry, EUI64, EUI64) == ("1", "32818401#9")


# ── 4. migrate.py ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("after_mac", "expected"),
    [
        ("1-0004#9", None),
        ("2-0004#9", None),
        ("2-0004#9-calibrate", None),
        ("1-0004#9-invert", None),
        ("1-0004", "1-04"),
        ("2-0009#4#01", "2-09#4#01"),
        ("1-0004-disable", "1-04-disable"),
    ],
)
def test_canonical_point_id_preserves_zigbee_hash9(after_mac: str, expected: str | None):
    """_canonical_point_id never rewrites 4-digit ZigBee #9 addresses."""
    assert _canonical_point_id(after_mac) == expected


def test_migrate_entry_and_registries_normalizes_eui64_and_skips_serial_point_rewrite(
    hass: HomeAssistant,
):
    """EUI-64 unique_ids normalize cleanly while serial/ZigBee #9 addresses stay untouched."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SERIAL_PORT: "/dev/ttyUSB0", CONF_MAC: "00-12-4B-00-01-02-03-04"},
        options={CONF_COVER_TRAVEL_TIMES: {"0004#9": {"up": 20.0, "down": 19.0}}},
        unique_id="00124B0001020304",
    )
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    zigbee_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{EUI64}-1-0004#9")},
    )
    compact_light = ent_reg.async_get_or_create(
        domain="light",
        platform=DOMAIN,
        unique_id="00124B0001020304-1-0004#9",
        config_entry=entry,
        device_id=zigbee_dev.id,
    )

    migrate_entry_and_registries(hass, entry, {})

    # Entry unique_id and entity EUI-64 prefix normalized to lowercase colon EUI-64
    assert entry.unique_id == EUI64
    migrated = ent_reg.async_get(compact_light.entity_id)
    assert migrated is not None
    assert migrated.unique_id == f"{EUI64}-1-0004#9"

    # Serial entry skipped canonical point rewrite: device identifier and travel times preserved
    refreshed_dev = dev_reg.async_get(zigbee_dev.id)
    assert refreshed_dev is not None
    assert (DOMAIN, f"{EUI64}-1-0004#9") in refreshed_dev.identifiers
    assert "0004#9" in entry.options[CONF_COVER_TRAVEL_TIMES]


def test_migrate_canonical_point_addresses_normalizes_eui64_and_guards_hash9(hass: HomeAssistant):
    """Even without CONF_SERIAL_PORT, migrate_canonical_point_addresses normalizes EUI-64 and guards #9."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.0.2.10", CONF_PORT: 20000, CONF_PASSWORD: "open", CONF_MAC: "00-12-4B-00-01-02-03-04"},
        unique_id=EUI64,
    )
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    zb_ent = ent_reg.async_get_or_create(
        domain="light",
        platform=DOMAIN,
        unique_id=f"{EUI64}-1-0004#9",
        config_entry=entry,
    )
    scs_ent = ent_reg.async_get_or_create(
        domain="light",
        platform=DOMAIN,
        unique_id=f"{EUI64}-1-0005",
        config_entry=entry,
    )

    migrate_canonical_point_addresses(hass, entry)

    assert ent_reg.async_get(zb_ent.entity_id).unique_id == f"{EUI64}-1-0004#9"
    assert ent_reg.async_get(scs_ent.entity_id).unique_id == f"{EUI64}-1-05"


# ── 5. legacy_yaml.py ───────────────────────────────────────────────────────


def test_legacy_yaml_same_mac_and_canonicalise_eui64_and_zigbee():
    """_same_mac matches EUI-64 formats and canonicalise_imported_platforms preserves #9."""
    assert _same_mac("00-12-4B-00-01-02-03-04", EUI64) is True
    assert _same_mac("0012.4B00.0102.0304", EUI64) is True
    assert _same_mac("00124b0001020304", EUI64) is True
    assert _same_mac(OTHER_EUI64, EUI64) is False

    imported = {
        "light": {
            "1-0004#9": {
                CONF_WHO: "1",
                CONF_WHERE: "0004#9",
                "members": ["0004#9", "0004#4#9", "0005"],
            },
            "1-0004#4#9": {
                CONF_WHO: "1",
                CONF_WHERE: "0004#4#9",
            },
        }
    }
    canon, rewritten = canonicalise_imported_platforms(imported)
    # OpenZigBee #9 stays untouched
    assert "1-0004#9" in canon["light"]
    assert canon["light"]["1-0004#9"][CONF_WHERE] == "0004#9"
    # SCS F422 interface-9 (#4#9) and plain 4-digit SCS point are still canonicalised
    assert canon["light"]["1-0004#9"]["members"] == ["0004#9", "04#4#9", "05"]
    assert "1-04#4#9" in canon["light"]
    assert "1-0004#4#9" not in canon["light"]
    assert canon["light"]["1-04#4#9"][CONF_WHERE] == "04#4#9"
    assert len(rewritten) == 2


@pytest.mark.asyncio
async def test_legacy_yaml_loads_and_recognizes_eui64_sections_without_false_warnings(
    hass: HomeAssistant, tmp_path, caplog
):
    """Mismatched EUI-64 separators/casing match YAML sections and emit no false orphan warnings."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        f"'{EUI64}':\n"
        "  light:\n"
        "    zb_lamp:\n"
        "      where: '32818401#9'\n"
        "      name: 'ZigBee Lamp'\n",
        encoding="utf-8",
    )

    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SERIAL_PORT: "/dev/ttyUSB0", CONF_MAC: "00-12-4B-00-01-02-03-04"},
        options={CONF_FILE_PATH: str(yaml_file)},
        unique_id=EUI64,
    )
    zb_entry.add_to_hass(hass)

    other_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00:03:50:11:22:33"},
        options={CONF_FILE_PATH: str(yaml_file)},
        unique_id="00:03:50:11:22:33",
    )
    other_entry.add_to_hass(hass)

    # 1. ZigBee entry matches section despite hyphenated uppercase entry MAC
    configured = {str(p): {} for p in PLATFORMS}
    await load_legacy_myhome_yaml(hass, zb_entry, configured)
    assert any(cfg.get("name") == "ZigBee Lamp" for cfg in configured["light"].values())

    # 2. Other gateway entry sees the EUI-64 section belongs to zb_entry -> NO orphan warning
    configured_other = {str(p): {} for p in PLATFORMS}
    with caplog.at_level("WARNING", logger="custom_components.myhome"):
        await load_legacy_myhome_yaml(hass, other_entry, configured_other)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "myhome.yaml" in r.getMessage()]
    assert warnings == []

    # 3. Fallback loop when validated dict has an unnormalized EUI-64 key
    configured_fallback = {str(p): {} for p in PLATFORMS}
    with patch(
        "custom_components.myhome.validate.config_schema",
        return_value={
            "00-12-4B-00-01-02-03-04": {
                CONF_PLATFORMS: {"light": {"32818401#9": {"where": "32818401#9", "name": "Fallback"}}}
            }
        },
    ):
        zb_entry_compact = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_SERIAL_PORT: "/dev/ttyUSB0", CONF_MAC: "00124B0001020304"},
            options={CONF_FILE_PATH: str(yaml_file)},
            unique_id=EUI64,
        )
        zb_entry_compact.add_to_hass(hass)
        await load_legacy_myhome_yaml(hass, zb_entry_compact, configured_fallback)
    assert "32818401#9" in configured_fallback["light"]


# ── 6. discovery.py & number.py ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_announce_new_device_and_number_platform_normalize_eui64_signal(hass: HomeAssistant):
    """discovery.announce_new_device and number.py use the same normalized EUI-64 dispatcher signal."""
    received: list[dict[str, object]] = []
    unsub = async_dispatcher_connect(
        hass,
        f"myhome_new_device_{EUI64}",
        lambda payload: received.append(payload),
    )
    try:
        announce_new_device(
            hass,
            "00-12-4B-00-01-02-03-04",
            "2",
            Address(where="32818401#9"),
            "ZigBee Shutter",
        )
        await hass.async_block_till_done()
    finally:
        unsub()
    assert len(received) == 1
    assert received[0]["where"] == "32818401#9"

    # End-to-end: number.async_setup_entry subscribes with normalized EUI-64 even if runtime.mac is uppercase/hyphenated
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SERIAL_PORT: "/dev/ttyUSB0", CONF_MAC: EUI64},
        unique_id=EUI64,
    )
    entry.add_to_hass(hass)
    fake_gw = MagicMock()
    fake_gw.mac = "00-12-4B-00-01-02-03-04"
    fake_gw.unique_id = EUI64
    fake_gw.is_primary = True
    fake_gw.is_follower = False
    fake_gw.is_standby = False
    fake_gw.primary_gateway_mac = None
    fake_gw.delegated_whos = set()
    fake_gw.is_zigbee_address_family = True
    entry.runtime_data = MyHOMERuntimeData(
        gateway=fake_gw,
        platforms={"cover": {}},
    )
    added: list[object] = []
    with patch("custom_components.myhome.number.is_native_point_cover", return_value=True):
        await async_setup_number_entry(hass, entry, lambda ents: added.extend(ents))
        announce_new_device(
            hass,
            "00124B0001020304",
            "2",
            Address(where="32818401#9"),
            "ZigBee Shutter",
        )
        await hass.async_block_till_done()
    assert len(added) == 1
    assert getattr(added[0], "unique_id", None) == "00-12-4B-00-01-02-03-04-2-32818401#9-min_position_delta"


# ── 7. topology.py ──────────────────────────────────────────────────────────


def test_topology_mac_helpers_normalize_eui64(hass: HomeAssistant):
    """entry_mac, entry_primary_mac, entry_for_mac, dependents, validation, and shared-bus evidence normalize EUI-64."""
    primary = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00-12-4B-00-01-02-03-04"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
        },
        unique_id="00124B0001020304",
    )
    primary.add_to_hass(hass)

    secondary = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00124B0099887766"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: "00-12-4B-00-01-02-03-04",
        },
        unique_id=OTHER_EUI64,
    )
    secondary.add_to_hass(hass)

    assert entry_mac(primary) == EUI64
    assert entry_mac(secondary) == OTHER_EUI64
    assert entry_primary_mac(secondary) == EUI64
    assert entry_for_mac(hass, "00124B0001020304") is primary
    assert entry_for_mac(hass, "00-12-4B-00-99-88-77-66") is secondary
    assert dependents(hass, "00124B0001020304") == [secondary]

    # Validate circular reference detection using target_primary_options with unnormalized EUI-64
    errors = validate_shared_bus_topology(
        hass,
        secondary,
        {
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: "00124B0001020304",
        },
        target_primary_options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: "00-12-4B-00-99-88-77-66",
        },
    )
    assert errors.get(CONF_PRIMARY_GATEWAY) == "circular_gateway_reference"

    # Shared-bus evidence recording normalizes both self.mac and other_mac
    mixin = GatewayTopologyMixin()
    mixin.hass = hass
    mixin.mac = "00-12-4B-00-01-02-03-04"  # type: ignore[misc]
    # Same gateway in different format -> ignored
    mixin._record_shared_bus_evidence("00124B0001020304", 10.0)
    assert hass.data.get(DOMAIN, {}).get("_shared_bus_evidence") is None

    # Distinct EUI-64 normalized under canonical pair key
    mixin._record_shared_bus_evidence("00124B0099887766", 10.0)
    evidence = hass.data[DOMAIN]["_shared_bus_evidence"]
    assert (EUI64, OTHER_EUI64) in evidence
