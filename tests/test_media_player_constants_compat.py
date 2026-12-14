"""Compatibility tests for Home Assistant 2027.1+ deprecated media_player constants."""
from __future__ import annotations

import ast
import types
from enum import StrEnum
from pathlib import Path

import homeassistant.components.media_player as ha_media_player

from custom_components.myhome.typing_compat import (
    MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE,
    MEDIA_PLAYER_SERVICE_ARG_EXTRA,
    _resolve_media_player_service_argument,
)

_DEPRECATED_MEDIA_PLAYER_CONST_EXPORTS = frozenset(
    {
        "ATTR_APP_ID",
        "ATTR_APP_NAME",
        "ATTR_ENTITY_PICTURE_LOCAL",
        "ATTR_GROUP_MEMBERS",
        "ATTR_INPUT_SOURCE",
        "ATTR_INPUT_SOURCE_LIST",
        "ATTR_MEDIA",
        "ATTR_MEDIA_ALBUM_ARTIST",
        "ATTR_MEDIA_ALBUM_NAME",
        "ATTR_MEDIA_ANNOUNCE",
        "ATTR_MEDIA_ARTIST",
        "ATTR_MEDIA_CHANNEL",
        "ATTR_MEDIA_CONTENT_ID",
        "ATTR_MEDIA_CONTENT_TYPE",
        "ATTR_MEDIA_DURATION",
        "ATTR_MEDIA_ENQUEUE",
        "ATTR_MEDIA_EPISODE",
        "ATTR_MEDIA_EXTRA",
        "ATTR_MEDIA_FILTER_CLASSES",
        "ATTR_MEDIA_PLAYLIST",
        "ATTR_MEDIA_POSITION",
        "ATTR_MEDIA_POSITION_UPDATED_AT",
        "ATTR_MEDIA_REPEAT",
        "ATTR_MEDIA_SEARCH_QUERY",
        "ATTR_MEDIA_SEASON",
        "ATTR_MEDIA_SEEK_POSITION",
        "ATTR_MEDIA_SERIES_TITLE",
        "ATTR_MEDIA_SHUFFLE",
        "ATTR_MEDIA_TITLE",
        "ATTR_MEDIA_TRACK",
        "ATTR_MEDIA_VOLUME_LEVEL",
        "ATTR_MEDIA_VOLUME_MUTED",
        "ATTR_SOUND_MODE",
        "ATTR_SOUND_MODE_LIST",
        "SERVICE_BROWSE_MEDIA",
        "SERVICE_CLEAR_PLAYLIST",
        "SERVICE_JOIN",
        "SERVICE_PLAY_MEDIA",
        "SERVICE_SEARCH_MEDIA",
        "SERVICE_SELECT_SOUND_MODE",
        "SERVICE_SELECT_SOURCE",
        "SERVICE_UNJOIN",
    }
)

_DEPRECATED_MEDIA_PLAYER_INIT_REEXPORTS = frozenset(
    {
        "ATTR_ENTITY_PICTURE",
        "SERVICE_MEDIA_NEXT_TRACK",
        "SERVICE_MEDIA_PAUSE",
        "SERVICE_MEDIA_PLAY",
        "SERVICE_MEDIA_PLAY_PAUSE",
        "SERVICE_MEDIA_PREVIOUS_TRACK",
        "SERVICE_MEDIA_SEEK",
        "SERVICE_MEDIA_STOP",
        "SERVICE_REPEAT_SET",
        "SERVICE_SHUFFLE_SET",
        "SERVICE_TOGGLE",
        "SERVICE_TURN_OFF",
        "SERVICE_TURN_ON",
        "SERVICE_VOLUME_DOWN",
        "SERVICE_VOLUME_MUTE",
        "SERVICE_VOLUME_SET",
        "SERVICE_VOLUME_UP",
    }
)


def test_media_player_service_arguments_avoid_ha_2027_1_deprecation() -> None:
    """Resolve MediaPlayerServiceArgument on HA 2026.11+/2027.1+ without touching deprecated ATTR_* hooks."""

    class FakeMediaPlayerServiceArgument(StrEnum):
        ANNOUNCE = "announce"
        EXTRA = "extra"

    fake_dev_mp = types.ModuleType("homeassistant.components.media_player")
    fake_dev_mp.MediaPlayerServiceArgument = FakeMediaPlayerServiceArgument  # type: ignore[attr-defined]

    def _forbid_deprecated_attrs(name: str) -> object:
        if name in _DEPRECATED_MEDIA_PLAYER_CONST_EXPORTS:
            raise AssertionError(
                f"Deprecated media_player constant {name} must not be accessed "
                "when MediaPlayerServiceArgument exists"
            )
        raise AttributeError(name)

    fake_dev_mp.__getattr__ = _forbid_deprecated_attrs  # type: ignore[method-assign]

    announce_dev = _resolve_media_player_service_argument(
        fake_dev_mp, "ANNOUNCE", "ATTR_MEDIA_ANNOUNCE"
    )
    extra_dev = _resolve_media_player_service_argument(
        fake_dev_mp, "EXTRA", "ATTR_MEDIA_EXTRA"
    )
    assert announce_dev is FakeMediaPlayerServiceArgument.ANNOUNCE
    assert extra_dev is FakeMediaPlayerServiceArgument.EXTRA
    assert announce_dev == "announce"
    assert extra_dev == "extra"

    # StrEnum values must unpack cleanly as keyword arguments and match dict keys.
    def _capture(**kwargs: object) -> dict[str, object]:
        return kwargs

    assert _capture(**{announce_dev: True, extra_dev: {"volume": 0.5}}) == {
        "announce": True,
        "extra": {"volume": 0.5},
    }

    # Intermediate HA 2026.11 core (core#187458 before core#188746 added EXTRA).
    class FakePartialServiceArgument(StrEnum):
        ANNOUNCE = "announce"

    fake_partial_mp = types.ModuleType("homeassistant.components.media_player")
    fake_partial_mp.MediaPlayerServiceArgument = FakePartialServiceArgument  # type: ignore[attr-defined]
    fake_partial_mp.ATTR_MEDIA_EXTRA = "extra"  # type: ignore[attr-defined]
    assert (
        _resolve_media_player_service_argument(
            fake_partial_mp, "ANNOUNCE", "ATTR_MEDIA_ANNOUNCE"
        )
        is FakePartialServiceArgument.ANNOUNCE
    )
    assert (
        _resolve_media_player_service_argument(
            fake_partial_mp, "EXTRA", "ATTR_MEDIA_EXTRA"
        )
        == "extra"
    )

    # HA 2026.8..2026.10 fallback (no MediaPlayerServiceArgument on homeassistant.components.media_player).
    fake_legacy_mp = types.ModuleType("homeassistant.components.media_player")
    fake_legacy_mp.ATTR_MEDIA_ANNOUNCE = "announce"  # type: ignore[attr-defined]
    fake_legacy_mp.ATTR_MEDIA_EXTRA = "extra"  # type: ignore[attr-defined]
    assert (
        _resolve_media_player_service_argument(
            fake_legacy_mp, "ANNOUNCE", "ATTR_MEDIA_ANNOUNCE"
        )
        == "announce"
    )
    assert (
        _resolve_media_player_service_argument(
            fake_legacy_mp, "EXTRA", "ATTR_MEDIA_EXTRA"
        )
        == "extra"
    )

    # Live runtime values match the installed Home Assistant core.
    assert MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE == "announce"
    assert MEDIA_PLAYER_SERVICE_ARG_EXTRA == "extra"
    assert MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE == _resolve_media_player_service_argument(
        ha_media_player, "ANNOUNCE", "ATTR_MEDIA_ANNOUNCE"
    )
    assert MEDIA_PLAYER_SERVICE_ARG_EXTRA == _resolve_media_player_service_argument(
        ha_media_player, "EXTRA", "ATTR_MEDIA_EXTRA"
    )


def test_integration_does_not_import_deprecated_media_player_constants() -> None:
    """Forbid importing media_player constants deprecated by home-assistant/core#197730 in custom_components/myhome."""
    pkg_dir = Path(__file__).resolve().parent.parent / "custom_components" / "myhome"
    violations: list[str] = []

    for py_path in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        rel = py_path.relative_to(pkg_dir.parent.parent).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level != 0:
                continue
            if node.module in {
                "homeassistant.components.media_player",
                "homeassistant.components.media_player.const",
            }:
                forbidden = (
                    _DEPRECATED_MEDIA_PLAYER_CONST_EXPORTS
                    | _DEPRECATED_MEDIA_PLAYER_INIT_REEXPORTS
                    if node.module == "homeassistant.components.media_player"
                    else _DEPRECATED_MEDIA_PLAYER_CONST_EXPORTS
                )
                for alias in node.names:
                    if alias.name in forbidden:
                        violations.append(
                            f"{rel}:{node.lineno}: from {node.module} import {alias.name}"
                        )

    assert not violations, (
        "Deprecated homeassistant.components.media_player constants imported:\n  - "
        + "\n  - ".join(violations)
    )
