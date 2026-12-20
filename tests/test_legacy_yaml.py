"""Standalone unit tests for legacy_yaml module."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.myhome.const import (
    CONF_FILE_PATH,
    DOMAIN,
)
from custom_components.myhome.legacy_yaml import (
    _read_legacy_yaml,
    _same_mac,
    load_legacy_myhome_yaml,
)


@pytest.fixture
def mock_hass(hass, tmp_path):
    """Run file jobs inline but use Home Assistant's real issue registry."""
    mock = MagicMock(spec=HomeAssistant)
    mock.data = hass.data
    mock.config = MagicMock()
    mock.config.path = MagicMock(side_effect=lambda p: str(tmp_path / p))
    mock.async_add_executor_job = AsyncMock(side_effect=lambda f, *args: f(*args))
    mock.config_entries = MagicMock()
    mock.config_entries.async_entries = MagicMock(return_value=[])
    return mock


def _parse_issue(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"legacy_yaml_parse_error_{entry.entry_id}")


@pytest.fixture
def base_entry() -> ConfigEntry:
    """Create a minimal mock ConfigEntry."""
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_id"
    entry.data = {CONF_MAC: "00:03:50:81:22:33"}
    entry.options = {}
    return entry


def _make_configured_platforms() -> dict[str, dict[str, dict]]:
    return {
        "light": {},
        "switch": {},
        "cover": {},
        "climate": {},
        "binary_sensor": {},
        "sensor": {},
        "media_player": {},
        "button": {},
        "alarm_control_panel": {},
    }


# ── 1. File Path Resolution & Fallbacks ──────────────────────────────────────


async def test_legacy_yaml_no_file(mock_hass, base_entry, tmp_path):
    """When neither configured path nor fallback exists, loader returns without error."""
    configured_platforms = _make_configured_platforms()
    with patch("os.path.isfile", return_value=False):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    for plat_dict in configured_platforms.values():
        assert len(plat_dict) == 0


async def test_legacy_yaml_missing_custom_file(mock_hass, base_entry, tmp_path):
    """When a custom file_path option is given but does not exist, loader returns cleanly."""
    base_entry.options = {CONF_FILE_PATH: str(tmp_path / "nonexistent.yaml")}
    configured_platforms = _make_configured_platforms()

    with patch("os.path.isfile", return_value=False):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    for plat_dict in configured_platforms.values():
        assert len(plat_dict) == 0


async def test_legacy_yaml_fallback_to_config_myhome(mock_hass, base_entry, tmp_path):
    """When default path does not exist, loader checks /config/myhome.yaml fallback."""
    configured_platforms = _make_configured_platforms()
    yaml_content = {
        "00:03:50:81:22:33": {
            "light": {"living_room": {"where": "12", "name": "Living Light"}}
        }
    }

    def mock_isfile(path):
        return path == "/config/myhome.yaml"

    with patch("os.path.isfile", side_effect=mock_isfile), patch(
        "homeassistant.util.yaml.loader.load_yaml", return_value=yaml_content
    ):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert "12" in configured_platforms["light"]
    assert configured_platforms["light"]["12"]["name"] == "Living Light"


async def test_legacy_yaml_custom_path_loaded(mock_hass, base_entry, tmp_path):
    """When custom file_path option points to an existing file, it is loaded."""
    custom_file = tmp_path / "custom_myhome.yaml"
    custom_file.write_text(
        "00:03:50:81:22:33:\n  switch:\n    sw1:\n      where: '31'\n      name: 'Switch 1'\n",
        encoding="utf-8",
    )
    base_entry.options = {CONF_FILE_PATH: str(custom_file)}
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert "31" in configured_platforms["switch"]
    assert configured_platforms["switch"]["31"]["name"] == "Switch 1"


# ── 2. Top-Level Platforms with 0, 1, or N Gateways ─────────────────────────


async def test_legacy_yaml_top_level_platforms_zero_gateways(mock_hass, base_entry, tmp_path):
    """Top-level platforms without gateway MAC are wrapped under the entry MAC when 0 entries exist in registry."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "light:\n  kitchen:\n    where: '15'\n    name: 'Kitchen'\n",
        encoding="utf-8",
    )
    mock_hass.config_entries.async_entries.return_value = []
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert "15" in configured_platforms["light"]
    assert configured_platforms["light"]["15"]["name"] == "Kitchen"


async def test_legacy_yaml_top_level_platforms_single_gateway(mock_hass, base_entry, tmp_path):
    """Top-level platforms without gateway MAC are wrapped under the entry's MAC for single gateway."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "light:\n  kitchen:\n    where: '15'\n    name: 'Kitchen'\n",
        encoding="utf-8",
    )
    # 0 or 1 gateways in HA
    mock_hass.config_entries.async_entries.return_value = [base_entry]
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert "15" in configured_platforms["light"]
    assert configured_platforms["light"]["15"]["name"] == "Kitchen"


async def test_legacy_yaml_top_level_platforms_multi_gateway_rejected(
    mock_hass, base_entry, tmp_path
):
    """Top-level platforms without MAC are rejected when multiple gateways are configured."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "light:\n  kitchen:\n    where: '15'\n    name: 'Kitchen'\n",
        encoding="utf-8",
    )
    entry_2 = MagicMock(spec=ConfigEntry)
    entry_2.entry_id = "second_entry"
    mock_hass.config_entries.async_entries.return_value = [base_entry, entry_2]
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    # Must be empty because config was rejected
    assert len(configured_platforms["light"]) == 0
    issue = _parse_issue(mock_hass, base_entry)
    assert issue.translation_placeholders["path"] == str(yaml_file)
    assert "gateway MAC" in issue.translation_placeholders["error"]
    assert "2 gateways" in issue.translation_placeholders["error"]

    yaml_file.write_text(
        "00:03:50:81:22:33:\n  light:\n    kitchen:\n      where: '15'\n      name: Kitchen\n",
        encoding="utf-8",
    )
    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
    assert _parse_issue(mock_hass, base_entry) is None
    assert configured_platforms["light"]["15"]["name"] == "Kitchen"


# ── 3. MAC Key Matching (Table-Driven) ──────────────────────────────────────


@pytest.mark.parametrize(
    ("yaml_mac", "entry_mac", "expected_match"),
    [
        ("00:03:50:81:22:33", "00:03:50:81:22:33", True),   # Formatted == Formatted
        ("000350812233", "00:03:50:81:22:33", True),       # Raw == Formatted
        ("00:03:50:81:22:33", "000350812233", True),       # Formatted == Raw
        ("000350812233", "000350812233", True),           # Raw == Raw
        ("00-03-50-81-22-33", "00:03:50:81:22:33", True),   # Hyphens == Formatted
        ("0003.5081.2233", "00:03:50:81:22:33", True),     # Dots == Formatted
        ("00:03:50:81:22:AA", "00:03:50:81:22:aa", True),   # Upper vs lower
        ("00:03:50:81:22:33", "00:03:50:99:99:99", False),  # Different gateway
    ],
)
async def test_legacy_yaml_mac_key_matching(
    mock_hass, base_entry, tmp_path, yaml_mac, entry_mac, expected_match
):
    """Test matching gateway entries across diverse MAC formatting styles."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        f"'{yaml_mac}':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway Light'\n",
        encoding="utf-8",
    )
    base_entry.data = {CONF_MAC: entry_mac}
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    if expected_match:
        assert "21" in configured_platforms["light"]
    else:
        assert "21" not in configured_platforms["light"]


# ── 4. Device Normalization & Routing Synthesis ─────────────────────────────


async def test_legacy_yaml_device_normalization_and_routing(mock_hass, base_entry, tmp_path):
    """Verify where default, routing synthesis, clean WHO, and zone normalization."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        """
00:03:50:81:22:33:
  light:
    "41":
      name: "Light 41 (where omitted)"
    "1-52":
      where: "52"
      interface: 3
      name: "Routed Light"
  climate:
    zone_thermostat:
      zone: "4"
      interface: 2
      name: "Zone 4 Routed"
    simple_zone:
      zone: "1"
      name: "Zone 1 Local"
""",
        encoding="utf-8",
    )
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    # 1. Device key used as where when omitted
    assert "41" in configured_platforms["light"]
    assert configured_platforms["light"]["41"]["where"] == "41"

    # 2. Interface routing key #4#<iface> (zero-padded 03) and clean_id
    assert "1-52#4#03" in configured_platforms["light"]
    assert "52#4#03" in configured_platforms["light"]

    # 3. Climate zone routing (zero-padded 02)
    assert "4#4#02" in configured_platforms["climate"]

    # 4. Local climate zone generates zone_1 alias
    assert "1" in configured_platforms["climate"]
    assert "zone_1" in configured_platforms["climate"]


# ── 5. Error Handling & Edge Cases ──────────────────────────────────────────


@pytest.mark.parametrize("replacement", [None, "", "null\n", "{}\n"])
async def test_legacy_yaml_syntax_error(mock_hass, base_entry, tmp_path, replacement):
    """A syntax error raises a repair until the file is removed or emptied."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text("00:03:50:81:22:33: [invalid yaml structure: {", encoding="utf-8")
    configured_platforms = _make_configured_platforms()

    # Must complete cleanly without raising
    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
    for plat_dict in configured_platforms.values():
        assert len(plat_dict) == 0
    issue = _parse_issue(mock_hass, base_entry)
    assert issue.translation_placeholders["path"] == str(yaml_file)
    assert issue.translation_placeholders["gateway"] == base_entry.data[CONF_MAC]
    assert "line" in issue.translation_placeholders["error"]

    if replacement is None:
        yaml_file.unlink()
    else:
        yaml_file.write_text(replacement, encoding="utf-8")
    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
    assert _parse_issue(mock_hass, base_entry) is None


@pytest.mark.parametrize("content", ["- item1\n- item2\n", "a scalar", "false", "0"])
async def test_legacy_yaml_non_dict_content(mock_hass, base_entry, tmp_path, content):
    """YAML lists and scalars cannot define gateway sections."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(content, encoding="utf-8")
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
    assert "mapping" in _parse_issue(mock_hass, base_entry).translation_placeholders["error"]
    for plat_dict in configured_platforms.values():
        assert len(plat_dict) == 0


@pytest.mark.parametrize("key", ["host", "port", "password"])
async def test_legacy_yaml_rejected_gateway_options(mock_hass, base_entry, tmp_path, key):
    """The repair identifies the invalid key without exposing a gateway credential."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(f"00:03:50:81:22:33:\n  {key}: supersecret\n", encoding="utf-8")
    await load_legacy_myhome_yaml(mock_hass, base_entry, _make_configured_platforms())
    placeholders = _parse_issue(mock_hass, base_entry).translation_placeholders
    assert key in placeholders["error"]
    assert "supersecret" not in str(placeholders)


def test_read_legacy_yaml_helper(tmp_path):
    """Unit test the _read_legacy_yaml helper directly."""
    f1 = tmp_path / "test.yaml"
    f1.write_text("a: 1\n", encoding="utf-8")

    # Primary exists
    path, data, err = _read_legacy_yaml(str(f1), None)
    assert path == str(f1)
    assert data == {"a": 1}
    assert err is None

    # Primary missing, fallback exists
    f2 = tmp_path / "fallback.yaml"
    f2.write_text("b: 2\n", encoding="utf-8")
    path, data, err = _read_legacy_yaml(str(tmp_path / "missing.yaml"), str(f2))
    assert path == str(f2)
    assert data == {"b": 2}
    assert err is None

    # Neither exists
    path, data, err = _read_legacy_yaml(str(tmp_path / "missing1.yaml"), str(tmp_path / "missing2.yaml"))
    assert path is None
    assert data is None
    assert err is None

    # Filesystem permission error is cleanly caught and returned
    with patch("os.path.isfile", side_effect=PermissionError("Permission denied")):
        path, data, err = _read_legacy_yaml(str(f1), None)
        assert path == str(f1)
        assert data is None
        assert isinstance(err, PermissionError)


async def test_legacy_yaml_executor_exception(mock_hass, base_entry):
    """When executor job raises an unexpected error, loader logs and returns cleanly."""
    base_entry.options = {CONF_FILE_PATH: "/stale/path/myhome.yaml"}
    mock_hass.async_add_executor_job.side_effect = RuntimeError("Executor disk failure")
    configured_platforms = _make_configured_platforms()

    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
    assert _parse_issue(mock_hass, base_entry).translation_placeholders == {
        "gateway": base_entry.data[CONF_MAC],
        "path": "/stale/path/myhome.yaml",
        "error": "Executor disk failure",
    }
    for plat_dict in configured_platforms.values():
        assert len(plat_dict) == 0

    # When a different file was actually read, update the same issue with that path.
    mock_hass.async_add_executor_job.side_effect = None
    mock_hass.async_add_executor_job.return_value = ("/config/myhome.yaml", None, OSError("Denied"))
    await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
    placeholders = _parse_issue(mock_hass, base_entry).translation_placeholders
    assert placeholders["path"] == "/config/myhome.yaml"
    assert placeholders["error"] == "Denied"


async def test_legacy_yaml_mac_key_fallback_branches(mock_hass, base_entry, tmp_path):
    """Test raw entry MAC branch and loop fallback with invalid MAC entries."""
    from custom_components.myhome.const import CONF_PLATFORMS

    raw_mac = "000350812233"
    base_entry.data = {CONF_MAC: raw_mac}
    configured_platforms = _make_configured_platforms()

    # Case 1: entry.data[CONF_MAC] is raw hex and present in _validated
    with patch("os.path.isfile", return_value=True), patch(
        "homeassistant.util.yaml.loader.load_yaml",
        return_value={raw_mac: {"light": {"12": {"where": "12", "name": "L12"}}}},
    ), patch("custom_components.myhome.validate.config_schema", return_value={
        raw_mac: {CONF_PLATFORMS: {"light": {"12": {"where": "12", "name": "L12"}}}}
    }):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
        assert "12" in configured_platforms["light"]

    # Case 2: _validated contains an invalid key that raises in format_mac, then matches
    configured_platforms = _make_configured_platforms()
    with patch("os.path.isfile", return_value=True), patch(
        "homeassistant.util.yaml.loader.load_yaml",
        return_value={12345: {}, "00:03:50:81:22:33": {"light": {"15": {"where": "15"}}}},
    ), patch("custom_components.myhome.validate.config_schema", return_value={
        12345: {},
        "00-03-50-81-22-33": {CONF_PLATFORMS: {"light": {"15": {"where": "15"}}}}
    }):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)
        assert "15" in configured_platforms["light"]



# ── 5. MAC mismatch is logged (#106) ────────────────────────────────────────


async def test_legacy_yaml_mac_mismatch_warns_with_entry_mac_and_keys(
    mock_hass, base_entry, tmp_path, caplog
):
    """A section under a MAC no gateway has is reported, naming the entry MAC and the keys found."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "'00:03:50:00:00:00':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway'\n",
        encoding="utf-8",
    )
    mock_hass.config_entries.async_entries.return_value = [base_entry]
    configured_platforms = _make_configured_platforms()

    with caplog.at_level("WARNING", logger="custom_components.myhome"):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert "21" not in configured_platforms["light"]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("00:03:50:81:22:33" in m and "00:03:50:00:00:00" in m for m in warnings), warnings


async def test_legacy_yaml_section_of_another_gateway_does_not_warn(
    mock_hass, base_entry, tmp_path, caplog
):
    """With two gateways, a file that only has the other gateway's section is not a mismatch."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text("light: [", encoding="utf-8")
    await load_legacy_myhome_yaml(mock_hass, base_entry, _make_configured_platforms())
    assert _parse_issue(mock_hass, base_entry) is not None
    yaml_file.write_text(
        "'00:03:50:99:99:99':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway'\n",
        encoding="utf-8",
    )
    other = MagicMock(spec=ConfigEntry)
    other.entry_id = "other"
    other.data = {CONF_MAC: "00:03:50:99:99:99"}
    other.disabled_by = None
    base_entry.disabled_by = None
    mock_hass.config_entries.async_entries.return_value = [base_entry, other]
    configured_platforms = _make_configured_platforms()

    with caplog.at_level("WARNING", logger="custom_components.myhome"):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert not [r for r in caplog.records if r.levelname == "WARNING" and "myhome.yaml" in r.getMessage()]
    assert _parse_issue(mock_hass, base_entry) is None


def _other_entry(mac: str | None) -> ConfigEntry:
    other = MagicMock(spec=ConfigEntry)
    other.entry_id = "other"
    other.data = {CONF_MAC: mac} if mac is not None else {}
    other.disabled_by = None
    return other


def _myhome_warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "myhome.yaml" in r.getMessage()
    ]


async def test_legacy_yaml_mixed_sections_warn_only_for_orphan_keys(
    mock_hass, base_entry, tmp_path, caplog
):
    """One section of another gateway plus one orphan: the warning names the orphan only."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "'00:03:50:99:99:99':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway'\n"
        "'00:03:50:00:00:00':\n  light:\n    kitchen:\n      where: '22'\n      name: 'Kitchen'\n",
        encoding="utf-8",
    )
    mock_hass.config_entries.async_entries.return_value = [
        base_entry,
        _other_entry("00:03:50:99:99:99"),
    ]
    configured_platforms = _make_configured_platforms()

    with caplog.at_level("WARNING", logger="custom_components.myhome"):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert configured_platforms["light"] == {}
    warnings = _myhome_warnings(caplog)
    assert len(warnings) == 1, warnings
    assert "00:03:50:81:22:33" in warnings[0]
    assert "00:03:50:00:00:00" in warnings[0]
    assert "00:03:50:99:99:99" not in warnings[0]


async def test_legacy_yaml_other_gateway_section_spelled_differently_does_not_warn(
    mock_hass, base_entry, tmp_path, caplog
):
    """A hyphen-spelled section of the other gateway is recognised as its section, not an orphan."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "'00-03-50-99-99-99':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway'\n",
        encoding="utf-8",
    )
    mock_hass.config_entries.async_entries.return_value = [
        base_entry,
        _other_entry("00:03:50:99:99:99"),
    ]
    configured_platforms = _make_configured_platforms()

    with caplog.at_level("WARNING", logger="custom_components.myhome"):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert configured_platforms["light"] == {}
    assert _myhome_warnings(caplog) == []


def test_same_mac_compares_spellings_and_never_raises():
    """`dr.format_mac` returns a non-MAC unchanged, so no fallback is needed: equal junk is equal, a MAC is not junk."""
    assert _same_mac("00-03-50-99-99-99", "00:03:50:99:99:99") is True
    assert _same_mac("0003.5099.9999", "00:03:50:99:99:99") is True
    assert _same_mac("not-a-mac", "not-a-mac") is True
    assert _same_mac("not-a-mac", "00:03:50:99:99:99") is False
    assert _same_mac(None, "None") is True


async def test_legacy_yaml_malformed_section_key_is_a_parse_error_not_a_mismatch(
    mock_hass, base_entry, tmp_path, caplog
):
    """A section key that is no MAC is refused by the schema before the mismatch check could run."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "'not-a-mac':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway'\n",
        encoding="utf-8",
    )
    mock_hass.config_entries.async_entries.return_value = [base_entry]
    configured_platforms = _make_configured_platforms()

    with (
        caplog.at_level("WARNING", logger="custom_components.myhome"),
        patch("custom_components.myhome.legacy_yaml._log_mac_mismatch") as mismatch,
    ):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    mismatch.assert_not_called()
    assert configured_platforms["light"] == {}
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "Invalid MAC address" in errors[0]
    assert "Invalid MAC address" in _parse_issue(mock_hass, base_entry).translation_placeholders["error"]
    assert _myhome_warnings(caplog) == []


async def test_legacy_yaml_mac_mismatch_skips_other_entry_without_mac(
    mock_hass, base_entry, tmp_path, caplog
):
    """Another entry with no MAC is skipped: the key stays an orphan and "None" is never printed."""
    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "'00:03:50:00:00:00':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway'\n",
        encoding="utf-8",
    )
    mock_hass.config_entries.async_entries.return_value = [base_entry, _other_entry(None)]
    configured_platforms = _make_configured_platforms()

    with caplog.at_level("WARNING", logger="custom_components.myhome"):
        await load_legacy_myhome_yaml(mock_hass, base_entry, configured_platforms)

    assert configured_platforms["light"] == {}
    warnings = _myhome_warnings(caplog)
    assert len(warnings) == 1, warnings
    assert "00:03:50:81:22:33" in warnings[0]
    assert "00:03:50:00:00:00" in warnings[0]
    assert "None" not in warnings[0]


async def test_legacy_yaml_mappingproxy_entries_and_unique_id_fallback_do_not_warn(
    hass: HomeAssistant, tmp_path, caplog
):
    """Real ConfigEntry.data is a MappingProxyType, not a dict (#832)."""
    from types import MappingProxyType

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN

    yaml_file = tmp_path / "myhome.yaml"
    yaml_file.write_text(
        "'00:03:50:aa:11:22':\n  light:\n    hallway:\n      where: '21'\n      name: 'Hallway'\n",
        encoding="utf-8",
    )
    primary = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00:03:50:aa:11:22"},
        options={CONF_FILE_PATH: str(yaml_file)},
        unique_id="00:03:50:aa:11:22",
    )
    secondary = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00:03:50:bb:33:44"},
        options={CONF_FILE_PATH: str(yaml_file)},
        unique_id="00:03:50:bb:33:44",
    )
    primary.add_to_hass(hass)
    secondary.add_to_hass(hass)
    assert isinstance(primary.data, MappingProxyType)
    assert isinstance(secondary.data, MappingProxyType)

    configured_platforms = _make_configured_platforms()
    with caplog.at_level("WARNING", logger="custom_components.myhome"):
        await load_legacy_myhome_yaml(hass, secondary, configured_platforms)

    assert _myhome_warnings(caplog) == []

    # Also recognise another entry whose MAC lives only on unique_id, and skip non-Mapping data
    uid_only_yaml = tmp_path / "uid_only.yaml"
    uid_only_yaml.write_text(
        "'00:03:50:cc:55:66':\n  light:\n    kitchen:\n      where: '22'\n      name: 'Kitchen'\n",
        encoding="utf-8",
    )
    uid_only_entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        unique_id="00:03:50:cc:55:66",
    )
    uid_only_entry.add_to_hass(hass)
    broken_peer = MagicMock(spec=ConfigEntry)
    broken_peer.entry_id = "broken_peer"
    broken_peer.data = None
    secondary_uid_check = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00:03:50:dd:77:88"},
        options={CONF_FILE_PATH: str(uid_only_yaml)},
        unique_id="00:03:50:dd:77:88",
    )
    secondary_uid_check.add_to_hass(hass)

    with (
        caplog.at_level("WARNING", logger="custom_components.myhome"),
        patch.object(
            hass.config_entries,
            "async_entries",
            return_value=[secondary_uid_check, broken_peer, uid_only_entry],
        ),
    ):
        await load_legacy_myhome_yaml(
            hass, secondary_uid_check, _make_configured_platforms()
        )

    assert _myhome_warnings(caplog) == []
