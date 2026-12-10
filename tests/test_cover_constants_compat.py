"""Compatibility tests for Home Assistant 2027.1+ deprecated cover constants (core#197346)."""
from __future__ import annotations

import ast
import types
from enum import StrEnum
from pathlib import Path

import homeassistant.components.cover as ha_cover
from homeassistant.components.cover import CoverEntityStateAttribute

from custom_components.myhome.typing_compat import (
    COVER_SERVICE_ARG_POSITION,
    COVER_SERVICE_ARG_TILT_POSITION,
    _resolve_cover_service_argument,
)

_DEPRECATED_COVER_CONST_EXPORTS = frozenset(
    {
        "ATTR_CURRENT_POSITION",
        "ATTR_CURRENT_TILT_POSITION",
        "ATTR_IS_CLOSED",
        "ATTR_POSITION",
        "ATTR_SPEED",
        "ATTR_TILT_POSITION",
    }
)

_DEPRECATED_COVER_SERVICE_REEXPORTS = frozenset(
    {
        "SERVICE_CLOSE_COVER",
        "SERVICE_CLOSE_COVER_TILT",
        "SERVICE_OPEN_COVER",
        "SERVICE_OPEN_COVER_TILT",
        "SERVICE_SET_COVER_POSITION",
        "SERVICE_SET_COVER_TILT_POSITION",
        "SERVICE_STOP_COVER",
        "SERVICE_STOP_COVER_TILT",
        "SERVICE_TOGGLE",
        "SERVICE_TOGGLE_COVER_TILT",
    }
)


def test_cover_service_arguments_avoid_ha_2027_1_deprecation() -> None:
    """Resolve CoverServiceArgument on HA 2026.11+/2027.1+ without touching deprecated ATTR_* hooks."""

    class FakeCoverServiceArgument(StrEnum):
        POSITION = "position"
        SPEED = "speed"
        TILT_POSITION = "tilt_position"

    fake_dev_cover = types.ModuleType("homeassistant.components.cover")
    fake_dev_cover.CoverServiceArgument = FakeCoverServiceArgument  # type: ignore[attr-defined]

    def _forbid_deprecated_attrs(name: str) -> object:
        if name in _DEPRECATED_COVER_CONST_EXPORTS:
            raise AssertionError(
                f"Deprecated cover constant {name} must not be accessed when CoverServiceArgument exists"
            )
        raise AttributeError(name)

    fake_dev_cover.__getattr__ = _forbid_deprecated_attrs  # type: ignore[method-assign]

    pos_dev = _resolve_cover_service_argument(fake_dev_cover, "POSITION", "ATTR_POSITION")
    tilt_dev = _resolve_cover_service_argument(
        fake_dev_cover, "TILT_POSITION", "ATTR_TILT_POSITION"
    )
    assert pos_dev is FakeCoverServiceArgument.POSITION
    assert tilt_dev is FakeCoverServiceArgument.TILT_POSITION
    assert pos_dev == "position"
    assert tilt_dev == "tilt_position"

    # StrEnum values must unpack cleanly as keyword arguments (used by cover.py / cover_scope.py).
    def _capture(**kwargs: int) -> dict[str, int]:
        return kwargs

    assert _capture(**{pos_dev: 65, tilt_dev: 30}) == {
        "position": 65,
        "tilt_position": 30,
    }

    # HA 2026.8..2026.10 fallback (no CoverServiceArgument on homeassistant.components.cover).
    fake_legacy_cover = types.ModuleType("homeassistant.components.cover")
    fake_legacy_cover.ATTR_POSITION = "position"  # type: ignore[attr-defined]
    fake_legacy_cover.ATTR_TILT_POSITION = "tilt_position"  # type: ignore[attr-defined]
    assert (
        _resolve_cover_service_argument(fake_legacy_cover, "POSITION", "ATTR_POSITION")
        == "position"
    )
    assert (
        _resolve_cover_service_argument(
            fake_legacy_cover, "TILT_POSITION", "ATTR_TILT_POSITION"
        )
        == "tilt_position"
    )

    # Live runtime values match the installed Home Assistant core.
    assert COVER_SERVICE_ARG_POSITION == "position"
    assert COVER_SERVICE_ARG_TILT_POSITION == "tilt_position"
    assert COVER_SERVICE_ARG_POSITION == _resolve_cover_service_argument(
        ha_cover, "POSITION", "ATTR_POSITION"
    )
    assert COVER_SERVICE_ARG_TILT_POSITION == _resolve_cover_service_argument(
        ha_cover, "TILT_POSITION", "ATTR_TILT_POSITION"
    )
    assert CoverEntityStateAttribute.CURRENT_POSITION == "current_position"
    assert CoverEntityStateAttribute.CURRENT_TILT_POSITION == "current_tilt_position"


def test_integration_does_not_import_deprecated_cover_constants() -> None:
    """Forbid importing cover constants deprecated by home-assistant/core#197346 in custom_components/myhome."""
    pkg_dir = Path(__file__).resolve().parent.parent / "custom_components" / "myhome"
    violations: list[str] = []

    for py_path in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        rel = py_path.relative_to(pkg_dir.parent.parent).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level != 0:
                continue
            if node.module in {
                "homeassistant.components.cover",
                "homeassistant.components.cover.const",
            }:
                forbidden = (
                    _DEPRECATED_COVER_CONST_EXPORTS
                    | _DEPRECATED_COVER_SERVICE_REEXPORTS
                    if node.module == "homeassistant.components.cover"
                    else _DEPRECATED_COVER_CONST_EXPORTS
                )
                for alias in node.names:
                    if alias.name in forbidden:
                        violations.append(
                            f"{rel}:{node.lineno}: from {node.module} import {alias.name}"
                        )

    assert not violations, (
        "Deprecated homeassistant.components.cover constants imported:\n  - "
        + "\n  - ".join(violations)
    )
