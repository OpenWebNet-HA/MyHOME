"""Comprehensive tests for MyHOME native audio announcements (MEDIA_ANNOUNCE & engine)."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import make_mocked_request
from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    EVENT_HOMEASSISTANT_CLOSE,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Context, Event, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.util import dt as dt_util
from OWNd.message import OWNSoundEvent
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.myhome import async_setup, async_unload_entry
from custom_components.myhome.const import (
    COLD_ANNOUNCE_LEAD_IN_MS,
    CONF_SOURCE_DEFAULTS,
    CONF_SOURCE_NAME,
    DATA_ANNOUNCE_AUDIO_VIEW,
    DATA_ANNOUNCE_HTTP_SESSION,
    DEFAULT_ANNOUNCE_LEAD_IN_MS,
    DOMAIN,
    MAX_PENDING_ANNOUNCEMENTS,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.decoder_pool import DecoderPool
from custom_components.myhome.media_player_announce import (
    _DATA_ANNOUNCE_HTTP_SESSION_UNSUB,
    ANNOUNCE_AUDIO_URL_BASE,
    CAST_DEFAULT_RECEIVER_APP_ID,
    MAX_ANNOUNCE_CLIPS,
    AnnouncementCoordinator,
    AnnouncementRequest,
    MyHOMEAnnounceAudioView,
    _async_download_audio,
    _async_get_external_session,
    _async_validate_download_url,
    _build_announce_clip_url,
    _build_ffmpeg_args,
    _BusMutations,
    _detect_active_ma_queues,
    _explicitly_supports_feature,
    _InvalidMediaUrlError,
    _is_decoder_cold,
    _is_future_failed,
    _is_global_ip_str,
    _is_local_or_private_host,
    _is_ma_announcement_stream,
    _muted_decoder_entities,
    _normalize_extra_volume,
    _parse_byte_range,
    _PrivateHostError,
    _read_file_bytes,
    _redact_url_secrets,
    _remove_temp_dir,
    _resolve_ffmpeg_binary,
    _safe_write_zone_state,
    _snapshot_upstream_playback,
    _ValidatedPublicResolver,
    _write_temp_clips,
    async_close_announce_http_session,
    async_merge_audio_stream,
    async_register_announce_audio_view,
)
from custom_components.myhome.typing_compat import (
    MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE,
    MEDIA_PLAYER_SERVICE_ARG_EXTRA,
)
from tests.test_component_media_player import _create_test_zone


def _done_future(
    *,
    cancelled: bool = False,
    exc: Exception | None = None,
    not_written: bool = False,
    nack: bool = False,
    no_answer: bool = False,
) -> asyncio.Future[float]:
    """Create a resolved asyncio.Future simulating MyHOMEGatewayHandler.send()."""
    fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    if cancelled:
        fut.cancel()
        return fut
    if exc is not None:
        fut.set_exception(exc)
        return fut
    fut.set_result(time.monotonic())
    if not_written:
        setattr(fut, "_not_written", True)
    if nack:
        setattr(fut, "_gateway_nack", True)
    if no_answer:
        setattr(fut, "_no_answer", True)
    return fut


def _make_gateway(*, future_factory=None) -> MagicMock:
    """Create a mock gateway whose send() returns resolved delivery futures."""
    gw = MagicMock()
    gw.mac = "00:11:22:33:44:55"
    gw.log_id = "[MYHOME gateway - 192.168.1.5]"

    async def _send(cmd):
        if future_factory is not None:
            return future_factory(cmd)
        return _done_future()

    gw.send = AsyncMock(side_effect=_send)
    gw.send_status_request = AsyncMock()
    gw.close = AsyncMock()
    gw.close_listener = AsyncMock(return_value=True)
    return gw


def _make_announce_env(
    hass: HomeAssistant,
    *,
    decoders: dict[str, int] | None = None,
    companion_map: dict[str, str] | None = None,
    future_factory=None,
):
    """Build runtime, DecoderPool, AnnouncementCoordinator, and test zones."""
    gw = _make_gateway(future_factory=future_factory)
    runtime = MyHOMERuntimeData(gateway=gw)
    pool = DecoderPool(
        hass,
        decoders if decoders is not None else {"media_player.dec1": 2},
        companion_map=companion_map or {},
    )
    runtime.decoder_pool = pool
    coord = AnnouncementCoordinator(hass, runtime, entry_title="Main Gateway")
    runtime.announcement_coordinator = coord
    return gw, runtime, pool, coord


# ── Byte Range & HTTP View Tests (socketless via make_mocked_request) ────────


def test_parse_byte_range_valid_and_invalid() -> None:
    """_parse_byte_range parses valid RFC 9110 byte ranges and rejects malformed ones."""
    assert _parse_byte_range("bytes=0-3", 10) == (0, 3)
    assert _parse_byte_range("bytes=5-99", 10) == (5, 9)
    assert _parse_byte_range("bytes=4-", 10) == (4, 9)
    assert _parse_byte_range("bytes=-4", 10) == (6, 9)
    assert _parse_byte_range("bytes=-50", 10) == (0, 9)
    assert _parse_byte_range("bytes=0-1, 3-4", 10) == (0, 1)

    assert _parse_byte_range("bytes=0-3", 0) is None
    assert _parse_byte_range("items=0-3", 10) is None
    assert _parse_byte_range("bytes=03", 10) is None
    assert _parse_byte_range("bytes=-abc", 10) is None
    assert _parse_byte_range("bytes=-0", 10) is None
    assert _parse_byte_range("bytes=abc-3", 10) is None
    assert _parse_byte_range("bytes=10-12", 10) is None
    assert _parse_byte_range("bytes=2-xyz", 10) is None
    assert _parse_byte_range("bytes=6-2", 10) is None
    # Unicode superscripts and >16-digit integers must return None (416, never 500)
    assert _parse_byte_range("bytes=²-5", 10) is None
    assert _parse_byte_range("bytes=-²", 10) is None
    assert _parse_byte_range("bytes=0-²", 10) is None
    assert _parse_byte_range("bytes=0-12345678901234567", 10) is None


@pytest.mark.asyncio
async def test_announce_audio_view_head_get_range_ttl_and_revocation(hass: HomeAssistant) -> None:
    """MyHOMEAnnounceAudioView serves HEAD/GET/Range, enforces token/size/TTL bounds, and clears on HA stop."""
    view = MyHOMEAnnounceAudioView(hass)
    payload = b"0123456789"
    token, url_path = view.store_clip(payload, ttl=30.0)
    assert url_path == f"{ANNOUNCE_AUDIO_URL_BASE}/{token}.mp3"
    assert len(token) >= 32

    # HEAD 200
    head_resp = await view.head(make_mocked_request("HEAD", url_path), token)
    assert head_resp.status == 200
    assert head_resp.headers["Content-Type"] == "audio/mpeg"
    assert head_resp.headers["Content-Length"] == "10"
    assert head_resp.headers["Accept-Ranges"] == "bytes"
    assert head_resp.headers["Cache-Control"] == "no-store"
    assert head_resp.headers["X-Content-Type-Options"] == "nosniff"

    # GET 200 full body
    get_resp = await view.get(make_mocked_request("GET", url_path), token)
    assert get_resp.status == 200
    assert get_resp.body == payload
    assert get_resp.headers["Cache-Control"] == "no-store"
    assert get_resp.headers["X-Content-Type-Options"] == "nosniff"

    # GET 206 partial Range
    range_req = make_mocked_request("GET", url_path, headers={"Range": "bytes=2-5"})
    range_resp = await view.get(range_req, token)
    assert range_resp.status == 206
    assert range_resp.body == b"2345"
    assert range_resp.headers["Content-Range"] == "bytes 2-5/10"
    assert range_resp.headers["Cache-Control"] == "no-store"
    assert range_resp.headers["X-Content-Type-Options"] == "nosniff"

    # GET 416 invalid Range (including Unicode superscript -> 416 with no-store headers, never 500)
    bad_range_req = make_mocked_request("GET", url_path, headers={"Range": "bytes=50-60"})
    bad_range_resp = await view.get(bad_range_req, token)
    assert bad_range_resp.status == 416
    assert bad_range_resp.headers["Content-Range"] == "bytes */10"
    assert bad_range_resp.headers["Cache-Control"] == "no-store"
    assert bad_range_resp.headers["X-Content-Type-Options"] == "nosniff"
    uni_range_req = make_mocked_request("GET", url_path, headers={"Range": "bytes=²-5"})
    assert (await view.get(uni_range_req, token)).status == 416

    # Malformed / short token rejected cleanly with 404 + no-store headers
    assert view._lookup("short") is None
    assert view._lookup("bad!token" * 5) is None
    malformed_resp = await view.get(make_mocked_request("GET", "/bad"), "short")
    assert malformed_resp.status == 404
    assert malformed_resp.headers["Cache-Control"] == "no-store"
    assert malformed_resp.headers["X-Content-Type-Options"] == "nosniff"

    # Revoke token -> 404 with no-store headers on both HEAD and GET
    view.revoke_token(token)
    head_404 = await view.head(make_mocked_request("HEAD", url_path), token)
    get_404 = await view.get(make_mocked_request("GET", url_path), token)
    assert head_404.status == 404
    assert head_404.headers["Cache-Control"] == "no-store"
    assert head_404.headers["X-Content-Type-Options"] == "nosniff"
    assert get_404.status == 404
    assert get_404.headers["Cache-Control"] == "no-store"

    # Expired clip lookup returns None and store_clip purges expired entries
    old_tok = "a" * 43
    view._clips[old_tok] = (b"old", time.monotonic() - 1.0)
    assert view._lookup(old_tok) is None
    assert old_tok not in view._clips

    exp_tok = "b" * 43
    view._clips[exp_tok] = (b"exp", time.monotonic() - 5.0)
    new_tok, _ = view.store_clip(b"fresh", ttl=20.0)
    assert exp_tok not in view._clips
    assert view._lookup(new_tok) == b"fresh"
    assert new_tok in view._expiry_unsubs

    # async_call_later expiry callback purges clip automatically
    with patch("custom_components.myhome.media_player_announce.MIN_ANNOUNCE_CLIP_TTL", 0.01):
        auto_tok, _ = view.store_clip(b"ephemeral", ttl=0.01)
        assert auto_tok in view._clips
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
        await hass.async_block_till_done()
        assert auto_tok not in view._clips
        assert auto_tok not in view._expiry_unsubs

    # Oversized clip rejected before eviction
    with patch("custom_components.myhome.media_player_announce.MAX_ANNOUNCE_CLIP_BYTES", 4):
        with pytest.raises(ValueError, match="safety limit"):
            view.store_clip(b"12345", ttl=20.0)

    # A3-1: clip count cap evicts oldest clips; byte cap evicts oldest clips; clear() cancels all timers
    for idx in range(MAX_ANNOUNCE_CLIPS):
        view.store_clip(f"clip{idx}".encode(), ttl=20.0)
    assert len(view._clips) == MAX_ANNOUNCE_CLIPS
    assert new_tok not in view._clips

    with patch("custom_components.myhome.media_player_announce.MAX_ANNOUNCE_CLIP_BYTES", 10):
        tok_a, _ = view.store_clip(b"123456", ttl=20.0)
        tok_b, _ = view.store_clip(b"abcdef", ttl=20.0)
        assert tok_a not in view._clips
        assert view._lookup(tok_b) == b"abcdef"

    # EVENT_HOMEASSISTANT_STOP triggers clear() and releases stop listener; store_clip re-arms it
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert not view._clips
    assert not view._expiry_unsubs
    assert view._unsub_stop is None

    re_tok, _ = view.store_clip(b"after_stop", ttl=20.0)
    assert view._unsub_stop is not None
    assert view._lookup(re_tok) == b"after_stop"
    view.clear()
    assert not view._clips
    assert not view._expiry_unsubs

    # Singleton registration: deferred hass.http registration, then idempotent once registered
    hass.data.pop(DATA_ANNOUNCE_AUDIO_VIEW, None)
    with patch.object(hass, "http", None, create=True):
        v1 = async_register_announce_audio_view(hass)
        assert isinstance(v1, MyHOMEAnnounceAudioView)
        assert v1._registered is False

    mock_http = MagicMock()
    with patch.object(hass, "http", mock_http, create=True):
        v2 = async_register_announce_audio_view(hass)
        v3 = async_register_announce_audio_view(hass)
        assert v1 is v2 is v3
        assert v1._registered is True
        mock_http.register_view.assert_called_once_with(v1)
    v1.clear()
    hass.data.pop(DATA_ANNOUNCE_AUDIO_VIEW, None)


# ── FFmpeg Merger & Download Helpers ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_ffmpeg_binary_and_temp_helpers(hass: HomeAssistant) -> None:
    """_resolve_ffmpeg_binary checks loaded HA ffmpeg manager first, then falls back to shutil.which."""
    hass.config.components.add("ffmpeg")
    fake_ffmpeg_mod = SimpleNamespace(
        get_ffmpeg_manager=lambda _h: SimpleNamespace(binary="/custom/bin/ffmpeg")
    )
    with patch.dict(sys.modules, {"homeassistant.components.ffmpeg": fake_ffmpeg_mod}):
        assert await _resolve_ffmpeg_binary(hass) == "/custom/bin/ffmpeg"

    # Manager raising KeyError falls back to shutil.which
    bad_ffmpeg_mod = SimpleNamespace(
        get_ffmpeg_manager=MagicMock(side_effect=KeyError("ffmpeg"))
    )
    with (
        patch.dict(sys.modules, {"homeassistant.components.ffmpeg": bad_ffmpeg_mod}),
        patch("custom_components.myhome.media_player_announce.shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        assert await _resolve_ffmpeg_binary(hass) == "/usr/bin/ffmpeg"

    # Without ffmpeg component loaded -> directly falls back to shutil.which
    hass.config.components.remove("ffmpeg")
    with patch("custom_components.myhome.media_player_announce.shutil.which", return_value="/usr/bin/ffmpeg"):
        assert await _resolve_ffmpeg_binary(hass) == "/usr/bin/ffmpeg"

    tmpdir, paths = _write_temp_clips([("a.bin", b"hello")])
    try:
        assert os.path.isdir(tmpdir)
        assert _read_file_bytes(paths[0]) == b"hello"
        with patch("custom_components.myhome.media_player_announce.MAX_ANNOUNCE_CLIP_BYTES", 3):
            with pytest.raises(ValueError, match="safety limit"):
                _read_file_bytes(paths[0])
    finally:
        _remove_temp_dir(tmpdir)
    assert not os.path.exists(tmpdir)


def test_build_ffmpeg_args_single_and_dual_inputs() -> None:
    """_build_ffmpeg_args places per-input -protocol_whitelist and -format_whitelist before every -i."""
    args_1_lead = _build_ffmpeg_args("/usr/bin/ffmpeg", ["/tmp/a.bin"], "/tmp/out.mp3", 500)
    idx_i0 = args_1_lead.index("-i")
    assert args_1_lead[idx_i0 - 4 : idx_i0] == [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        args_1_lead[idx_i0 - 1],
    ]
    assert "mp3" in args_1_lead[idx_i0 - 1]
    assert "hls" not in args_1_lead[idx_i0 - 1]
    assert "concat" not in args_1_lead[idx_i0 - 1]
    assert "sdp" not in args_1_lead[idx_i0 - 1]
    assert "dash" not in args_1_lead[idx_i0 - 1]
    assert args_1_lead[args_1_lead.index("-t") + 1] == "315.000"
    fc_1 = args_1_lead[args_1_lead.index("-filter_complex") + 1]
    assert "atrim=duration=0.500[pad]" in fc_1
    assert "[pad][main][trail]concat=n=3:v=0:a=1[out]" in fc_1

    args_2_lead = _build_ffmpeg_args(
        "/usr/bin/ffmpeg",
        ["/tmp/chime.bin", "/tmp/tts.bin"],
        "/tmp/out.mp3",
        500,
        max_duration=45.0,
    )
    i_positions = [idx for idx, tok in enumerate(args_2_lead) if tok == "-i"]
    assert len(i_positions) == 2
    for pos in i_positions:
        assert args_2_lead[pos - 4 : pos - 2] == ["-protocol_whitelist", "file"]
        assert args_2_lead[pos - 2] == "-format_whitelist"
        assert "wav" in args_2_lead[pos - 1]
    assert args_2_lead[args_2_lead.index("-t") + 1] == "45.000"
    fc_2 = args_2_lead[args_2_lead.index("-filter_complex") + 1]
    assert "[pad][chime][gap][main][trail]concat=n=5:v=0:a=1[out]" in fc_2

    args_1_nolead = _build_ffmpeg_args("/usr/bin/ffmpeg", ["/tmp/a.bin"], "/tmp/out.mp3", 0)
    fc_0 = args_1_nolead[args_1_nolead.index("-filter_complex") + 1]
    assert "[pad]" not in fc_0
    assert "[main][trail]concat=n=2:v=0:a=1[out]" in fc_0


def _fake_aiohttp_session(
    chunks: list[bytes],
    *,
    status_error: Exception | None = None,
    responses: list[tuple[int, dict[str, str], list[bytes]]] | None = None,
) -> MagicMock:
    """Create a mock aiohttp ClientSession yielding ``chunks`` or scripted redirect responses."""
    if responses is not None:
        resp_queue = list(responses)

        def _get(_url, **_kwargs):
            status, headers, body_chunks = resp_queue.pop(0)
            resp = MagicMock()
            resp.status = status
            resp.headers = headers
            resp.raise_for_status = MagicMock()

            async def _iter(_size: int):
                for ch in body_chunks:
                    yield ch

            resp.content = MagicMock()
            resp.content.iter_chunked = _iter
            cm = MagicMock()
            cm.__aenter__ = AsyncMock(return_value=resp)
            cm.__aexit__ = AsyncMock(return_value=False)
            return cm

        session = MagicMock()
        session.get = MagicMock(side_effect=_get)
        return session

    resp = MagicMock()
    resp.status = 200
    resp.headers = {}
    if status_error is not None:
        resp.raise_for_status = MagicMock(side_effect=status_error)
    else:
        resp.raise_for_status = MagicMock()

    async def _iter_chunked(_size: int):
        for chunk in chunks:
            yield chunk

    resp.content = MagicMock()
    resp.content.iter_chunked = _iter_chunked

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)

    session = MagicMock()
    session.get = MagicMock(return_value=cm)
    return session


def _addrinfo_for(ip: str, port: int = 443) -> list[tuple]:
    """Return a synthetic ``loop.getaddrinfo`` result tuple for ``ip``."""
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
    return [(fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]


@pytest.mark.asyncio
async def test_async_download_audio_validation_and_errors(hass: HomeAssistant) -> None:
    """_async_download_audio enforces scheme, DNS+connect SSRF guards, sticky allow_hass, HA path allowlist, and size bounds."""
    assert _is_global_ip_str("93.184.216.34") is True
    assert _is_global_ip_str("not-an-ip") is False
    assert _is_global_ip_str("::ffff:127.0.0.1") is False
    assert _is_global_ip_str("::ffff:93.184.216.34") is True
    assert _is_global_ip_str("fe80::1%eth0") is False
    assert _is_global_ip_str("224.0.0.1") is False

    assert _is_local_or_private_host("") is True
    assert _is_local_or_private_host("localhost") is True
    assert _is_local_or_private_host("supervisor") is True
    assert _is_local_or_private_host("home.local") is True
    assert _is_local_or_private_host("svc.internal") is True
    assert _is_local_or_private_host("127.0.0.1") is True
    assert _is_local_or_private_host("::ffff:127.0.0.1") is True
    assert _is_local_or_private_host("::ffff:93.184.216.34") is False
    assert _is_local_or_private_host("fe80::1%eth0") is True
    assert _is_local_or_private_host("172.30.32.2") is True
    assert _is_local_or_private_host("169.254.169.254") is True
    assert _is_local_or_private_host("224.0.0.1") is True
    assert _is_local_or_private_host("cdn.example.com") is False
    assert _is_local_or_private_host("8.8.8.8") is False

    # Connect-time _ValidatedPublicResolver enforces public-unicast DNS resolution
    fake_loop = MagicMock()
    resolver = _ValidatedPublicResolver(fake_loop)
    with pytest.raises(_PrivateHostError, match="Blocked download from private or local address"):
        await resolver.resolve("127.0.0.1", 443)
    fake_loop.getaddrinfo = AsyncMock(return_value=[])
    with pytest.raises(_PrivateHostError, match="resolved to no addresses"):
        await resolver.resolve("empty.example.com", 443)
    fake_loop.getaddrinfo = AsyncMock(return_value=_addrinfo_for("127.0.0.1", 443))
    with pytest.raises(_PrivateHostError, match="Blocked download from private or local address"):
        await resolver.resolve("127.0.0.1.nip.io", 443)
    fake_loop.getaddrinfo = AsyncMock(return_value=_addrinfo_for("93.184.216.34", 443))
    resolved = await resolver.resolve("cdn.example.com", 443)
    assert len(resolved) == 1
    assert resolved[0]["host"] == "93.184.216.34"
    assert resolved[0]["flags"] == (socket.AI_NUMERICHOST | socket.AI_NUMERICSERV)
    await resolver.close()

    # _async_get_external_session caches session, replaces unsub if recreated, and closes on EVENT_HOMEASSISTANT_CLOSE
    await async_close_announce_http_session(hass)
    s1 = _async_get_external_session(hass)
    s2 = _async_get_external_session(hass)
    assert s1 is s2
    assert hass.data[DATA_ANNOUNCE_HTTP_SESSION] is s1
    assert _DATA_ANNOUNCE_HTTP_SESSION_UNSUB in hass.data
    await s1.close()
    s3 = _async_get_external_session(hass)
    assert s3 is not s1
    assert not s3.closed
    hass.bus.async_fire(EVENT_HOMEASSISTANT_CLOSE)
    await hass.async_block_till_done()
    assert s3.closed
    assert DATA_ANNOUNCE_HTTP_SESSION not in hass.data
    assert _DATA_ANNOUNCE_HTTP_SESSION_UNSUB not in hass.data
    await async_close_announce_http_session(hass)

    # A2-1 / F-1: direct scheme/port/SSRF checks without echoing raw URLs
    with pytest.raises(_InvalidMediaUrlError, match="^Unsupported audio URL scheme$"):
        await _async_download_audio(hass, "file:///etc/passwd?token=secret")

    with pytest.raises(_InvalidMediaUrlError, match="Invalid port in audio URL"):
        await _async_validate_download_url(hass, "https://cdn.example.com:99999/a.mp3")

    for ssrf_url in (
        "http://127.0.0.1:8123/api/config",
        "http://172.30.32.2/addons",
        "http://169.254.169.254/latest/meta-data/",
        "http://local/audio.mp3",
    ):
        with pytest.raises(_PrivateHostError, match="Blocked download from private or local address"):
            await _async_download_audio(hass, ssrf_url)

    # Non-standard numeric & DNS-rebinding forms blocked via getaddrinfo resolution
    for alias_url, resolved_ip in (
        ("http://127.1/secret", "127.0.0.1"),
        ("http://0177.0.0.1/secret", "127.0.0.1"),
        ("http://0x7f.0.0.1/secret", "127.0.0.1"),
        ("http://169.254.43518/meta-data", "169.254.169.254"),
        ("http://127.0.0.1.nip.io/clip.mp3", "127.0.0.1"),
    ):
        with patch.object(
            hass.loop, "getaddrinfo", AsyncMock(return_value=_addrinfo_for(resolved_ip, 80))
        ):
            with pytest.raises(_PrivateHostError, match="Blocked download from private or local address"):
                await _async_validate_download_url(hass, alias_url)

    with patch.object(hass.loop, "getaddrinfo", AsyncMock(side_effect=OSError("NXDOMAIN"))):
        with pytest.raises(ValueError, match="Unable to resolve audio host"):
            await _async_validate_download_url(hass, "https://missing.example.com/a.mp3")

    with patch.object(hass.loop, "getaddrinfo", AsyncMock(return_value=[])):
        with pytest.raises(_PrivateHostError, match="resolved to no addresses"):
            await _async_validate_download_url(hass, "https://empty.example.com/a.mp3")

    # A2-1: HA-owned URL allowed ONLY for /api/tts_proxy/, /local/, /media/ (rejecting traversal & /api/config)
    hass.config.internal_url = "http://192.0.2.10:8123"
    assert await _async_validate_download_url(hass, "http://192.0.2.10:8123/local/chime.mp3") is True
    assert await _async_validate_download_url(hass, "http://192.0.2.10:8123/api/tts_proxy/x.mp3") is True
    for bad_ha_url in (
        "http://192.0.2.10:8123/api/config",
        "http://192.0.2.10:8123/local/../api/config",
        "http://192.0.2.10:8123/local/%2e%2e/api/hassio",
    ):
        with pytest.raises(_InvalidMediaUrlError, match="Blocked Home Assistant URL outside audio paths"):
            await _async_validate_download_url(hass, bad_ha_url)

    public_dns = AsyncMock(return_value=_addrinfo_for("93.184.216.34", 443))

    # HA -> public -> HA redirect is blocked (leaving HA clears allow_hass permanently!)
    ha_session = _fake_aiohttp_session(
        [],
        responses=[(302, {"Location": "https://cdn1.example.com/hop.mp3"}, [])],
    )
    ext_session = _fake_aiohttp_session(
        [],
        responses=[(302, {"Location": "http://192.0.2.10:8123/local/secret.mp3"}, [])],
    )
    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce.async_get_clientsession",
            return_value=ha_session,
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=ext_session,
        ),
    ):
        with pytest.raises(_PrivateHostError, match="Blocked redirect to private or local address"):
            await _async_download_audio(hass, "http://192.0.2.10:8123/local/start.mp3")

    # Public redirect into this HA instance is blocked (allow_hass=False)
    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session(
                [],
                responses=[(302, {"Location": "http://192.0.2.10:8123/local/chime.mp3"}, [])],
            ),
        ),
    ):
        with pytest.raises(_PrivateHostError, match="Blocked redirect to private or local address"):
            await _async_download_audio(hass, "https://cdn1.example.com/a.mp3")

    with patch(
        "custom_components.myhome.media_player_announce.async_get_clientsession",
        return_value=_fake_aiohttp_session([b"abc", b"def"]),
    ):
        assert await _async_download_audio(hass, "http://192.0.2.10:8123/local/audio.mp3") == b"abcdef"

    # Valid public -> public redirect succeeds
    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session(
                [],
                responses=[
                    (302, {"Location": "https://cdn2.example.com/clip.mp3"}, []),
                    (200, {}, [b"ID3mp3"]),
                ],
            ),
        ),
    ):
        assert await _async_download_audio(hass, "https://cdn1.example.com/a.mp3") == b"ID3mp3"

    # Unsupported redirect scheme rejected (without echoing raw URL)
    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session(
                [],
                responses=[(302, {"Location": "file:///etc/passwd"}, [])],
            ),
        ),
    ):
        with pytest.raises(_InvalidMediaUrlError, match="^Unsupported redirect URL$"):
            await _async_download_audio(hass, "https://cdn1.example.com/a.mp3")

    # Public -> private/link-local SSRF redirect blocked (both literal & DNS-resolved)
    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session(
                [],
                responses=[(302, {"Location": "http://169.254.169.254/latest/meta-data/"}, [])],
            ),
        ),
    ):
        with pytest.raises(_PrivateHostError, match="Blocked redirect"):
            await _async_download_audio(hass, "https://cdn1.example.com/a.mp3")

    dns_hops = [_addrinfo_for("93.184.216.34", 443), _addrinfo_for("127.0.0.1", 80)]
    with (
        patch.object(hass.loop, "getaddrinfo", AsyncMock(side_effect=dns_hops)),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session(
                [],
                responses=[(302, {"Location": "http://127.0.0.1.nip.io/secret.mp3"}, [])],
            ),
        ),
    ):
        with pytest.raises(_PrivateHostError, match="Blocked redirect to private or local address"):
            await _async_download_audio(hass, "https://cdn1.example.com/a.mp3")

    # Excess redirect hops rejected
    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session(
                [],
                responses=[(302, {"Location": f"https://cdn.example.com/r{i}.mp3"}, []) for i in range(6)],
            ),
        ),
    ):
        with pytest.raises(ValueError, match="maximum redirect hops"):
            await _async_download_audio(hass, "https://cdn.example.com/start.mp3")

    # Playlist magic headers rejected (ffconcat / #EXTM3U) as _InvalidMediaUrlError
    for bad_payload in (b"ffconcat version 1.0\nfile '/etc/passwd'\n", b"  #EXTM3U\n"):
        with (
            patch.object(hass.loop, "getaddrinfo", public_dns),
            patch(
                "custom_components.myhome.media_player_announce._async_get_external_session",
                return_value=_fake_aiohttp_session([bad_payload]),
            ),
        ):
            with pytest.raises(_InvalidMediaUrlError, match="playlist"):
                await _async_download_audio(hass, "https://cdn.example.com/list.mp3")

    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session([]),
        ),
    ):
        with pytest.raises(ValueError, match="empty"):
            await _async_download_audio(hass, "https://cdn.example.com/empty.mp3")

    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch("custom_components.myhome.media_player_announce.MAX_AUDIO_DOWNLOAD_BYTES", 4),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session([b"12345"]),
        ),
    ):
        with pytest.raises(ValueError, match="25 MB"):
            await _async_download_audio(hass, "https://cdn.example.com/big.mp3")

    with (
        patch.object(hass.loop, "getaddrinfo", public_dns),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session([], status_error=RuntimeError("404")),
        ),
    ):
        with pytest.raises(RuntimeError, match="404"):
            await _async_download_audio(hass, "https://cdn.example.com/missing.mp3")


@pytest.mark.asyncio
async def test_async_merge_audio_stream_success_fallback_error_and_timeout(
    hass: HomeAssistant,
) -> None:
    """async_merge_audio_stream handles missing ffmpeg, success, non-zero exit, and timeout."""
    # 1. Missing ffmpeg -> graceful None fallback (warning once, then debug)
    with patch(
        "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
        AsyncMock(return_value=None),
    ):
        assert await async_merge_audio_stream(hass, ["http://local/a.mp3"], 500) is None
        assert (
            await async_merge_audio_stream(
                hass, ["http://local/a.mp3"], 500, log_missing_as_warning=False
            )
            is None
        )

    # 2. Success path writes output MP3 and computes duration from 192 kbps CBR
    async def _fake_exec_ok(*args, **kwargs):
        out_path = args[-1]
        with open(out_path, "wb") as fh:
            fh.write(b"\xff" * 48000)  # 48000 * 8 / 192000 = 2.0 s
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    with (
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_download_audio",
            AsyncMock(return_value=b"raw_mp3"),
        ),
        patch(
            "custom_components.myhome.media_player_announce.asyncio.create_subprocess_exec",
            side_effect=_fake_exec_ok,
        ),
    ):
        merged = await async_merge_audio_stream(hass, ["http://local/a.mp3"], 500)
        assert merged is not None
        mp3_bytes, duration = merged
        assert len(mp3_bytes) == 48000
        assert duration == 2.0

    # 3. Non-zero exit code -> RuntimeError
    async def _fake_exec_fail(*args, **kwargs):
        proc = MagicMock()
        proc.returncode = 1
        proc.communicate = AsyncMock(return_value=(b"", b"codec error"))
        return proc

    with (
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_download_audio",
            AsyncMock(return_value=b"raw_mp3"),
        ),
        patch(
            "custom_components.myhome.media_player_announce.asyncio.create_subprocess_exec",
            side_effect=_fake_exec_fail,
        ),
    ):
        with pytest.raises(RuntimeError, match="ffmpeg exited with 1: codec error"):
            await async_merge_audio_stream(hass, ["http://local/a.mp3"], 500)

    # 4. Timeout -> kills process (suppressing ProcessLookupError), awaits proc.wait(), raises RuntimeError
    proc_timeout = MagicMock()
    proc_timeout.kill = MagicMock(side_effect=ProcessLookupError)
    proc_timeout.wait = AsyncMock(return_value=-9)

    async def _slow_comm():
        await asyncio.Event().wait()
        return b"", b""

    proc_timeout.communicate = _slow_comm

    with (
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_download_audio",
            AsyncMock(return_value=b"raw_mp3"),
        ),
        patch("custom_components.myhome.media_player_announce.FFMPEG_TIMEOUT", 0.01),
        patch(
            "custom_components.myhome.media_player_announce.asyncio.create_subprocess_exec",
            AsyncMock(return_value=proc_timeout),
        ),
    ):
        with pytest.raises(RuntimeError, match="ffmpeg merge timed out"):
            await async_merge_audio_stream(hass, ["http://local/a.mp3"], 500)
        proc_timeout.kill.assert_called_once()
        proc_timeout.wait.assert_awaited_once()

    # 5. CancelledError kills ffmpeg subprocess and awaits wait() before cleanup
    proc_cancel = MagicMock()
    proc_cancel.kill = MagicMock()
    proc_cancel.wait = AsyncMock(return_value=-9)
    started_comm = asyncio.Event()

    async def _blocking_comm():
        started_comm.set()
        await asyncio.Event().wait()
        return b"", b""

    proc_cancel.communicate = _blocking_comm
    with (
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_download_audio",
            AsyncMock(return_value=b"raw_mp3"),
        ),
        patch(
            "custom_components.myhome.media_player_announce.asyncio.create_subprocess_exec",
            AsyncMock(return_value=proc_cancel),
        ),
    ):
        merge_task = asyncio.create_task(async_merge_audio_stream(hass, ["http://local/a.mp3"], 500))
        await started_comm.wait()
        merge_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await merge_task
        proc_cancel.kill.assert_called_once()
        proc_cancel.wait.assert_awaited_once()

    # 6. Parallel 2-URL download error awaits sibling cleanly and re-raises first error
    async def _partial_fail_download(_h: HomeAssistant, url: str, **_kw: Any) -> bytes:
        if "chime" in url:
            raise ValueError("chime 404")
        await asyncio.sleep(0)
        return b"raw_mp3"

    with (
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_download_audio",
            side_effect=_partial_fail_download,
        ),
    ):
        with pytest.raises(ValueError, match="chime 404"):
            await async_merge_audio_stream(
                hass, ["http://local/chime.mp3", "http://local/tts.mp3"], 500
            )


# ── MA Detection, Upstream Snapshot, & Helper Unit Tests ─────────────────────


def test_detect_active_ma_queues_and_snapshot_helpers(hass: HomeAssistant) -> None:
    """Two-hop Entity Registry lookup resolves MA sync_group and solo players accurately."""
    ent_reg = er.async_get(hass)
    ma_entry = MockConfigEntry(domain="music_assistant")
    ma_entry.add_to_hass(hass)

    # Register MA child players for zone_11, zone_21 (sync_group), zone_31 (solo), zone_41 (idle)
    ma_z11 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_11", config_entry=ma_entry, suggested_object_id="ma_z11"
    )
    ma_z21 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_21", config_entry=ma_entry, suggested_object_id="ma_z21"
    )
    ma_z31 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_31", config_entry=ma_entry, suggested_object_id="ma_z31"
    )
    ma_z41 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_41", config_entry=ma_entry, suggested_object_id="ma_z41"
    )
    ma_sg = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "syncgroup_1", config_entry=ma_entry, suggested_object_id="ma_syncgroup"
    )

    hass.states.async_set(ma_sg.entity_id, MediaPlayerState.PLAYING)
    hass.states.async_set(ma_z11.entity_id, MediaPlayerState.PLAYING, {"active_queue": "syncgroup_1"})
    hass.states.async_set(ma_z21.entity_id, MediaPlayerState.PLAYING, {"active_queue": "syncgroup_1"})
    hass.states.async_set(ma_z31.entity_id, MediaPlayerState.PLAYING, {})
    hass.states.async_set(ma_z41.entity_id, MediaPlayerState.IDLE, {"active_queue": "syncgroup_1"})

    owners = _detect_active_ma_queues(
        hass,
        [
            "media_player.unregistered_zone",
            "media_player.zone_11",
            "media_player.zone_21",
            "media_player.zone_31",
            "media_player.zone_41",
        ],
    )
    assert owners == (ma_sg.entity_id, ma_z31.entity_id)

    # A1-6: disabled (missing state) or unavailable MA owner falls back to ma_child
    hass.states.async_set(ma_sg.entity_id, "unavailable")
    assert _detect_active_ma_queues(hass, ["media_player.zone_11"]) == (ma_z11.entity_id,)
    hass.states.async_remove(ma_sg.entity_id)
    assert _detect_active_ma_queues(hass, ["media_player.zone_11"]) == (ma_z11.entity_id,)

    # A1-5: _is_ma_announcement_stream detects shadow player serving media_id
    hass.states.async_set(
        ma_z11.entity_id,
        MediaPlayerState.PLAYING,
        {"media_content_id": "http://ma:8095/stream/abc.mp3"},
    )
    assert _is_ma_announcement_stream(
        hass, ["media_player.unregistered_zone", "media_player.zone_11"], "http://ma:8095/stream/abc.mp3"
    ) is True
    assert _is_ma_announcement_stream(
        hass, ["media_player.zone_11"], "http://other/clip.mp3"
    ) is False

    # A3-2 / F-17: _redact_url_secrets masks announce tokens, query auth/cloud params, and userinfo
    raw_err = (
        "Failed GET https://alice:s3cr3t@example.com/api/myhome/announce/AbC123_tok.mp3"
        "?authSig=eyJhbGci&token=xyz&key=k1&password=p1&secret=s1&sig=g1"
        "&api_key=ak9&access_token=at9&X-Amz-Signature=amzsig"
        "&X-Amz-Security-Token=amztok&X-Amz-Credential=amzcred&signature=sig9"
    )
    redacted = _redact_url_secrets(raw_err)
    for leak in (
        "alice:s3cr3t",
        "AbC123_tok",
        "eyJhbGci",
        "xyz",
        "ak9",
        "at9",
        "amzsig",
        "amztok",
        "amzcred",
        "sig9",
    ):
        assert leak not in redacted
    assert f"{ANNOUNCE_AUDIO_URL_BASE}/[REDACTED].mp3" in redacted
    assert "authSig=[REDACTED]" in redacted
    assert "api_key=[REDACTED]" in redacted
    assert "access_token=[REDACTED]" in redacted
    assert "X-Amz-Signature=[REDACTED]" in redacted
    assert "X-Amz-Security-Token=[REDACTED]" in redacted
    assert "X-Amz-Credential=[REDACTED]" in redacted
    assert "signature=[REDACTED]" in redacted
    assert "://[REDACTED]@" in redacted

    # _snapshot_upstream_playback: Cast direct URL + seekable position
    hass.states.async_set(
        "media_player.cast1",
        MediaPlayerState.PLAYING,
        {
            "app_id": CAST_DEFAULT_RECEIVER_APP_ID,
            "media_content_id": "https://stream.example.com/podcast.mp3",
            "media_content_type": MediaType.PODCAST,
            "media_position": 42.5,
            "media_duration": 300.0,
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.SEEK),
        },
    )
    snap_cast = _snapshot_upstream_playback(
        hass, ["media_player.unregistered_zone"], "media_player.dec1", "media_player.cast1", from_music_assistant=False
    )
    assert snap_cast.replay_url == "https://stream.example.com/podcast.mp3"
    assert snap_cast.replay_content_type == MediaType.PODCAST
    assert snap_cast.replay_position == 42.5
    assert snap_cast.replay_seekable is True

    # Ephemeral TTS URL is NOT saved for replay
    hass.states.async_set(
        "media_player.cast1",
        MediaPlayerState.PLAYING,
        {
            "app_id": CAST_DEFAULT_RECEIVER_APP_ID,
            "media_content_id": "http://ha:8123/api/tts_proxy/abc.mp3",
        },
    )
    snap_ephemeral = _snapshot_upstream_playback(
        hass, ["media_player.unregistered_zone"], "media_player.dec1", "media_player.cast1", from_music_assistant=False
    )
    assert snap_ephemeral.replay_url is None

    # Helper checks: _normalize_extra_volume, _build_announce_clip_url, _muted_decoder_entities, _safe_write_zone_state
    assert _normalize_extra_volume({"volume": 0.4}) == 0.4
    assert _normalize_extra_volume({"announce_volume": 1}) == pytest.approx(0.01)
    assert _normalize_extra_volume({"announce_volume": 75}) == 0.75
    assert _normalize_extra_volume({"announce_volume": True}) is None
    assert _normalize_extra_volume({"announce_volume": float("nan")}) is None
    assert _normalize_extra_volume({"volume": 150}) == 1.0
    assert _normalize_extra_volume({"volume": -2.0}) == 0.0
    assert _normalize_extra_volume({"volume": True}) is None
    assert _normalize_extra_volume({"volume": float("nan")}) is None
    assert _normalize_extra_volume({}) is None

    with patch("custom_components.myhome.media_player_announce.get_url", return_value="http://192.168.1.10:8123/"):
        clip_url = _build_announce_clip_url(hass, f"{ANNOUNCE_AUDIO_URL_BASE}/tok.mp3")
        assert clip_url == f"http://192.168.1.10:8123{ANNOUNCE_AUDIO_URL_BASE}/tok.mp3"
        assert "authSig" not in clip_url

    with (
        patch("custom_components.myhome.media_player_announce.get_url", side_effect=NoURLAvailableError),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            return_value=f"http://fallback{ANNOUNCE_AUDIO_URL_BASE}/tok.mp3",
        ),
    ):
        assert _build_announce_clip_url(hass, f"{ANNOUNCE_AUDIO_URL_BASE}/tok.mp3") == (
            f"http://fallback{ANNOUNCE_AUDIO_URL_BASE}/tok.mp3"
        )

    hass.states.async_set("media_player.hw_dec", MediaPlayerState.IDLE, {"is_volume_muted": True})
    hass.states.async_set("media_player.cast_dec", MediaPlayerState.IDLE, {"is_volume_muted": True})
    assert _muted_decoder_entities(hass, "media_player.hw_dec", "media_player.cast_dec") == [
        "media_player.cast_dec",
        "media_player.hw_dec",
    ]
    removed_zone = MagicMock(_has_been_removed=True, hass=hass)
    _safe_write_zone_state(removed_zone)
    removed_zone.async_write_ha_state.assert_not_called()

    assert _explicitly_supports_feature(hass, "media_player.missing", MediaPlayerEntityFeature.MEDIA_ANNOUNCE) is False
    hass.states.async_set(
        "media_player.announcer",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.MEDIA_ANNOUNCE)},
    )
    assert _explicitly_supports_feature(hass, "media_player.announcer", MediaPlayerEntityFeature.MEDIA_ANNOUNCE) is True


@pytest.mark.asyncio
async def test_is_future_failed_cases() -> None:
    """_is_future_failed detects cancelled, errored, NACKed, not-written, and no-answer futures."""
    assert _is_future_failed(_done_future()) is False
    assert _is_future_failed(_done_future(cancelled=True)) is True
    err_fut = _done_future(exc=RuntimeError("bus err"))
    assert _is_future_failed(err_fut) is True
    assert _is_future_failed(_done_future(not_written=True)) is True
    assert _is_future_failed(_done_future(nack=True)) is True
    assert _is_future_failed(_done_future(no_answer=True)) is True


# ── Feature Gating, Coalescing, Leader Expansion, & Queue Overflow ───────────


@pytest.mark.asyncio
async def test_media_announce_feature_gating_and_legacy_fallthrough(hass: HomeAssistant) -> None:
    """MEDIA_ANNOUNCE is advertised only when pool.is_configured; legacy tests fall through when coord is None."""
    gw, runtime, pool, _coord = _make_announce_env(hass, decoders={})
    zone = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    assert not (zone.supported_features & MediaPlayerEntityFeature.MEDIA_ANNOUNCE)

    # Configured pool advertises MEDIA_ANNOUNCE
    runtime.decoder_pool = DecoderPool(hass, {"media_player.dec1": 2})
    assert zone.supported_features & MediaPlayerEntityFeature.MEDIA_ANNOUNCE

    # Without announcement_coordinator, announce=True falls through to normal _async_play_media
    runtime.announcement_coordinator = None
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    with (
        patch("asyncio.sleep", return_value=None),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc,
    ):
        await zone.async_play_media(
            MediaType.MUSIC,
            "http://local/test.mp3",
            **{MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True},
        )
        assert any(c.args[1] == "play_media" for c in svc.await_args_list)


@pytest.mark.asyncio
async def test_coalescing_50ms_and_group_leader_expansion(hass: HomeAssistant) -> None:
    """Concurrent play_media(announce=True) calls coalesce in 50 ms; leader calls expand to group members."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z1 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z2 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z3 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")

    # Group z1 -> [z3] so leader expansion includes z3
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_31", environment="3")

    captured: list[AnnouncementRequest] = []

    async def _record_announce(req: AnnouncementRequest, **_kwargs) -> None:
        captured.append(req)

    ctx = Context(id="ctx_tts_burst")
    z1._context = ctx
    z2._context = ctx
    z3._context = ctx

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord, "async_announce", side_effect=_record_announce),
    ):
        await asyncio.gather(
            z1.async_play_media(
                MediaType.MUSIC,
                "http://ha/tts.mp3",
                **{
                    MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True,
                    MEDIA_PLAYER_SERVICE_ARG_EXTRA: {
                        "volume": 0.5,
                        "pre_announce_url": "  ",
                        "timeout": 20,
                        "lead_in_ms": 250,
                    },
                },
            ),
            z2.async_play_media(
                MediaType.MUSIC,
                "http://ha/tts.mp3",
                **{
                    MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True,
                    MEDIA_PLAYER_SERVICE_ARG_EXTRA: {"volume": 0.5, "lead_in_ms": 250},
                },
            ),
            # Duplicate zone_31 (already expanded from leader z1) is deduplicated
            z3.async_play_media(
                MediaType.MUSIC,
                "http://ha/tts.mp3",
                **{
                    MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True,
                    MEDIA_PLAYER_SERVICE_ARG_EXTRA: {"volume": 0.5, "lead_in_ms": 250},
                },
            ),
        )

    assert len(captured) == 1
    # Non-MA play_media(announce=True) honors exact target room (symmetric for leader & member)
    assert captured[0].target_zones == (
        "media_player.zone_11",
        "media_player.zone_21",
        "media_player.zone_31",
    )
    assert captured[0].volume == 0.5
    assert captured[0].pre_announce_url is None
    assert captured[0].timeout == 20.0
    assert captured[0].lead_in_ms == 250

    # User automation passing extra={"announce_volume": 60} on a non-MA URL sets volume=0.6
    # WITHOUT misclassifying as Music Assistant or expanding to group members (M8).
    captured.clear()
    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord, "async_announce", side_effect=_record_announce),
    ):
        await z1.async_play_media(
            MediaType.MUSIC,
            "http://ha/tts.mp3",
            **{
                MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True,
                MEDIA_PLAYER_SERVICE_ARG_EXTRA: {"announce_volume": 60},
            },
        )
    assert len(captured) == 1
    assert captured[0].target_zones == ("media_player.zone_11",)
    assert captured[0].volume == pytest.approx(0.6)
    assert captured[0].from_music_assistant is False

    # Verified Music Assistant /announcement/ stream on active group leader expands to [leader, *members]
    ma_entry = MockConfigEntry(
        domain="music_assistant", data={"url": "http://192.168.1.60:8095"}
    )
    ma_entry.add_to_hass(hass)
    captured.clear()
    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord, "async_announce", side_effect=_record_announce),
    ):
        await z1.async_play_media(
            MediaType.MUSIC,
            "http://192.168.1.60:8097/announcement/tts.flac",
            **{
                MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True,
                MEDIA_PLAYER_SERVICE_ARG_EXTRA: {"announce_volume": 60},
            },
        )
    assert len(captured) == 1
    assert captured[0].target_zones == ("media_player.zone_11", "media_player.zone_31")
    assert captured[0].volume == pytest.approx(0.6)
    assert captured[0].from_music_assistant is True

    # Exception in _run_coalesced_bucket propagates to all awaiting callers
    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord, "async_announce", AsyncMock(side_effect=RuntimeError("announce boom"))),
    ):
        with pytest.raises(RuntimeError, match="announce boom"):
            await z2.async_play_media(
                MediaType.MUSIC,
                "http://ha/fail.mp3",
                **{
                    MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: True,
                    MEDIA_PLAYER_SERVICE_ARG_EXTRA: "not-a-mapping",
                },
            )

    # F-5 / F-6: cancelled waiter before flush skips execution; cancelled coalesce task cancels waiters & frees slot
    # 1. All waiters cancelled before coalesce timer fires -> _flush skips spawning task
    skip_mock = AsyncMock()
    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord, "async_announce", skip_mock),
    ):
        t_cancelled = asyncio.create_task(
            coord.async_enqueue_entity_announce(
                ("media_player.zone_11",),
                context_id="cancel_before_flush",
                media_type=MediaType.MUSIC,
                media_id="http://ha/cancel.mp3",
                extra={},
            )
        )
        await asyncio.sleep(0)
        t_cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancelled
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
        await hass.async_block_till_done()
    skip_mock.assert_not_awaited()
    assert coord._pending_count == 0

    # 2. _run_coalesced_bucket CancelledError cancels waiter and releases reserved slot
    in_announce = asyncio.Event()

    async def _block_announce(_req: AnnouncementRequest, **_kwargs) -> None:
        in_announce.set()
        await asyncio.Event().wait()

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord, "async_announce", side_effect=_block_announce),
    ):
        waiter_task = asyncio.create_task(
            coord.async_enqueue_entity_announce(
                ("media_player.zone_11",),
                context_id="cancel_in_bucket",
                media_type=MediaType.MUSIC,
                media_id="http://ha/bucket.mp3",
                extra={},
            )
        )
        await in_announce.wait()
        assert coord._pending_count == 1
        bucket_task = next(iter(coord._coalesce_tasks))
        bucket_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter_task
        await asyncio.sleep(0)
    assert coord._pending_count == 0

    # 3. Task cancelled before _run_coalesced_bucket body starts -> _on_coalesced_done cancels waiter
    #    (Use non-eager loop.create_task so cancellation lands before _run_coalesced_bucket enters try:)
    entry = MockConfigEntry(domain=DOMAIN, title="Gateway Entry")
    entry.add_to_hass(hass)
    coord_ce = AnnouncementCoordinator(hass, runtime, config_entry=entry, entry_title="Gateway Entry")
    # Also exercise config_entry.async_create_background_task directly
    bg_ran = asyncio.Event()

    async def _noop_bg() -> None:
        bg_ran.set()

    bg_task = coord_ce._create_background_task(_noop_bg(), "myhome_test_bg")
    await bg_task
    assert bg_ran.is_set()

    def _create_non_eager_and_cancel(coro, _name):
        task = asyncio.get_running_loop().create_task(coro)
        task.cancel()
        return task

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord_ce, "_create_background_task", side_effect=_create_non_eager_and_cancel),
    ):
        with pytest.raises(asyncio.CancelledError):
            await coord_ce.async_enqueue_entity_announce(
                ("media_player.zone_11",),
                context_id="prestart_cancel",
                media_type=MediaType.MUSIC,
                media_id="http://ha/pre.mp3",
                extra={},
            )
        await asyncio.sleep(0)
    assert coord_ce._pending_count == 0

    # 4. _flush returns early if coordinator was marked stopped before callback ran
    coord_stopped = AnnouncementCoordinator(hass, runtime, entry_title="Stopped")
    with patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01):
        t_st = asyncio.create_task(
            coord_stopped.async_enqueue_entity_announce(
                ("media_player.zone_11",),
                context_id="stopped_flush",
                media_type=MediaType.MUSIC,
                media_id="http://ha/stop.mp3",
                extra={},
            )
        )
        await asyncio.sleep(0)
        coord_stopped._stopped = True
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
        await hass.async_block_till_done()
        t_st.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_st
    assert coord_stopped._pending_count == 0


@pytest.mark.asyncio
async def test_announcement_queue_full_and_validation_errors(hass: HomeAssistant) -> None:
    """Bounded FIFO raises announce_queue_full at MAX_PENDING_ANNOUNCEMENTS; invalid configs raise ServiceValidationError."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")

    # 1. Queue full when 5 pending
    gate = asyncio.Event()

    async def _blocking_execute(_req):
        await gate.wait()

    with patch.object(coord, "_async_execute", side_effect=_blocking_execute):
        req = AnnouncementRequest(target_zones=("media_player.zone_11",), media_content_id="http://a/b.mp3")
        tasks = [asyncio.create_task(coord.async_announce(req)) for _ in range(MAX_PENDING_ANNOUNCEMENTS)]
        await asyncio.sleep(0)
        with pytest.raises(HomeAssistantError) as exc_full:
            await coord.async_announce(req)
        assert exc_full.value.translation_key == "announce_queue_full"
        gate.set()
        await asyncio.gather(*tasks)

    # 2. No target zones -> announce_no_target_zones
    with pytest.raises(ServiceValidationError) as exc_none:
        await coord.async_announce(
            AnnouncementRequest(target_zones=("media_player.unknown",), media_content_id="http://a/b.mp3")
        )
    assert exc_none.value.translation_key == "announce_no_target_zones"

    # 3. No compatible decoder (borrow returns None) -> announce_no_compatible_decoders
    with patch.object(pool, "borrow_for_announcement", AsyncMock(return_value=None)):
        with pytest.raises(ServiceValidationError) as exc_borrow:
            await coord.async_announce(
                AnnouncementRequest(target_zones=("media_player.zone_11",), media_content_id="http://a/b.mp3")
            )
        assert exc_borrow.value.translation_key == "announce_no_compatible_decoders"
        assert exc_borrow.value.translation_placeholders == {"gateway": "Main Gateway"}

    # 4. Pool unconfigured -> announce_no_decoders
    runtime.decoder_pool = DecoderPool(hass, {})
    with pytest.raises(ServiceValidationError) as exc_unconf:
        await coord.async_announce(
            AnnouncementRequest(target_zones=("media_player.zone_11",), media_content_id="http://a/b.mp3")
        )
    assert exc_unconf.value.translation_key == "announce_no_decoders"


# ── End-to-End Execution: Mixed State, MA SyncGroup, Cast Replay, Hygiene ────


@pytest.mark.asyncio
async def test_mixed_state_snapshot_bus_barrier_merge_and_atomic_restore(hass: HomeAssistant) -> None:
    """Full end-to-end mixed-state announcement: ON Radio, OFF vol restore, PARKED, Env 0, external wall-switch OFF."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # Env 1: ON Radio S1
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")  # Env 1: ON Radio S1, manual OFF mid-announce
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # Env 2: OFF (vol 0.2)
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")  # Env 2: co-env ON Radio S1
    z31 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")  # Env 3: PARKED
    z01 = _create_test_zone(hass, gw, runtime, "01", "media_player.zone_01")  # Env 0: unroutable

    for z in (z11, z12, z21, z22, z31, z01):
        z.platform.config_entry.options = {
            CONF_SOURCE_NAME.format(1): "Radio",
            CONF_SOURCE_NAME.format(2): "Cambridge",
        }

    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Radio"
    z11._attr_volume_level = 10 / 31.0

    z12._attr_state = MediaPlayerState.ON
    z12._attr_source = "Radio"
    z12._attr_volume_level = 12 / 31.0

    z21._attr_state = MediaPlayerState.OFF
    z21._attr_source = "Radio"
    z21._attr_volume_level = 6 / 31.0

    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Radio"

    z31._attr_state = MediaPlayerState.OFF
    z31._parked = True
    z31._attr_source = "Cambridge"

    z01._attr_state = MediaPlayerState.OFF

    # Decoder starts OFF with TURN_ON -> must be woken via event-driven _async_wake_decoder
    hass.config.components.add("tts")
    dec_feats = int(
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
    )
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.OFF,
        {ATTR_SUPPORTED_FEATURES: dec_feats},
    )

    played_urls: list[dict] = []

    async def _fake_service_call(domain, service, data=None, blocking=False, **kwargs):
        data = data or {}
        if domain == "media_player" and service == "turn_on":
            hass.states.async_set(
                "media_player.dec1",
                MediaPlayerState.IDLE,
                {ATTR_SUPPORTED_FEATURES: dec_feats},
            )
        elif domain == "media_player" and service == "play_media":
            played_urls.append(dict(data))
            # Simulate bus events during announcement:
            # - routing echo and REAL_ON on z11 (must not trigger group drop/auto-join)
            z11.handle_event(OWNSoundEvent.parse("*16*3*112##"))
            z11.handle_event(OWNSoundEvent.parse("*16*3*11##"))
            # - decoder state changed & auto-join guard while _announcing=True
            z11._async_decoder_state_changed(
                Event(
                    "state_changed",
                    {
                        "entity_id": "media_player.dec1",
                        "old_state": State("media_player.dec1", MediaPlayerState.IDLE),
                        "new_state": State("media_player.dec1", MediaPlayerState.PLAYING),
                    },
                )
            )
            await z11._async_auto_join_active_stream()
            # - manual wall-switch OFF on z12 during announcement
            z12.handle_event(OWNSoundEvent.parse("*16*13*12##"))
            # Immediate playing state with matching unique token, then idle
            hass.states.async_set(
                "media_player.dec1",
                MediaPlayerState.PLAYING,
                {
                    "media_content_id": data["media_content_id"],
                    ATTR_SUPPORTED_FEATURES: dec_feats,
                },
            )
            hass.loop.call_soon(
                hass.states.async_set,
                "media_player.dec1",
                MediaPlayerState.IDLE,
                {ATTR_SUPPORTED_FEATURES: dec_feats},
            )

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()),
        patch.dict(
            sys.modules,
            {
                "homeassistant.components.tts.media_source": SimpleNamespace(
                    generate_media_source_id=MagicMock(
                        return_value="media-source://tts/demo?message=Dinner"
                    )
                )
            },
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_resolve_media",
            AsyncMock(return_value=SimpleNamespace(url="/api/tts_proxy/dinner.mp3")),
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _hass, u: f"http://ha:8123{u}" if u.startswith("/") else u,
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(return_value=(b"\xff" * 24000, 1.0)),
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service_call),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=(
                    "media_player.zone_11",
                    "media_player.zone_21",
                    "media_player.zone_31",
                    "media_player.zone_01",
                ),
                message="Dinner is ready",
                pre_announce_url="/local/chime.mp3",
                volume=0.6,
                lead_in_ms=500,
                restore=True,
            )
        )

    # Merged single MP3 served with announce=True forwarded to capable decoder
    assert len(played_urls) == 1
    assert f"{ANNOUNCE_AUDIO_URL_BASE}/" in played_urls[0]["media_content_id"]
    assert played_urls[0]["announce"] is True

    # Token immediately revoked after restore
    view = async_register_announce_audio_view(hass)
    token = played_urls[0]["media_content_id"].rsplit("/", 1)[-1].removesuffix(".mp3")
    assert view._lookup(token) is None

    # Restore assertions:
    # - z11 restored to Radio S1, original volume 10/31, ON
    assert z11._attr_state == MediaPlayerState.ON
    assert z11._attr_source == "Radio"
    assert z11._attr_volume_level == pytest.approx(10 / 31.0)
    # - z12 respected external wall-switch OFF (stays OFF!)
    assert z12._attr_state == MediaPlayerState.OFF
    # - z21 restored to original OFF volume 6/31 and powered back OFF
    assert z21._attr_state == MediaPlayerState.OFF
    assert z21._attr_volume_level == pytest.approx(6 / 31.0)
    # - z31 restored OFF with _parked=True preserved
    assert z31._attr_state == MediaPlayerState.OFF
    assert z31._parked is True
    # - _announcing cleared on every zone
    assert all(not z._announcing for z in (z11, z12, z21, z22, z31, z01))

    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*102##" in sent
    assert "*16*3*112##" in sent
    assert "*16*3*122##" in sent
    assert "*16*3*101##" in sent
    assert "*16*3*111##" in sent
    assert "*16*3*121##" in sent
    # OFF zone 21 got original volume 6 restored before turn_off
    assert "*#16*21*#1*6##" in sent
    assert "*16*13*21##" in sent


@pytest.mark.asyncio
async def test_ma_sync_group_subset_zero_dissolution_and_resume(hass: HomeAssistant) -> None:
    """MA sync_group subset announcement pauses MA once, silences non-targeted leader without reporting OFF, and resumes."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # Leader (NOT targeted!)
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # Member (targeted)

    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Cambridge"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"

    # Register Music Assistant entities in Entity Registry
    ent_reg = er.async_get(hass)
    ma_entry = MockConfigEntry(domain="music_assistant")
    ma_entry.add_to_hass(hass)
    ma_z11 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_11", config_entry=ma_entry, suggested_object_id="ma_z11"
    )
    ma_z21 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_21", config_entry=ma_entry, suggested_object_id="ma_z21"
    )
    ma_sg = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "syncgroup_home", config_entry=ma_entry, suggested_object_id="ma_syncgroup"
    )
    hass.states.async_set(ma_sg.entity_id, MediaPlayerState.PLAYING)
    hass.states.async_set(ma_z11.entity_id, MediaPlayerState.PLAYING, {"active_queue": "syncgroup_home"})
    hass.states.async_set(ma_z21.entity_id, MediaPlayerState.PLAYING, {"active_queue": "syncgroup_home"})

    observed_leader_state_during_play: list[MediaPlayerState] = []
    service_calls: list[tuple[str, str, dict]] = []

    async def _fake_service_call(domain, service, data=None, blocking=False, **kwargs):
        data = dict(data or {})
        service_calls.append((domain, service, data))
        if domain == "media_player" and service == "media_pause":
            hass.states.async_set(data["entity_id"], MediaPlayerState.PAUSED)
        elif domain == "media_player" and service == "play_media":
            # Leader z11 was physically silenced on the bus, yet HA state MUST NOT be OFF!
            observed_leader_state_during_play.append(z11.state)
            hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": data["media_content_id"]})
            hass.loop.call_soon(hass.states.async_set, "media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_merge_audio_stream", AsyncMock(return_value=None)),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _hass, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service_call),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="http://ha:8123/local/alert.mp3",
                pre_announce_url="http://ha:8123/local/chime.mp3",
                lead_in_ms=500,
                restore=True,
            )
        )

    # Zero-dissolution invariant: leader z11 held PAUSED (never OFF) while silenced!
    assert observed_leader_state_during_play == [MediaPlayerState.PAUSED, MediaPlayerState.PAUSED]
    # Single media_pause before playback and single media_play after restore on syncgroup
    assert ("media_player", "media_pause", {"entity_id": ma_sg.entity_id}) in service_calls
    assert ("media_player", "media_play", {"entity_id": ma_sg.entity_id}) in service_calls
    # Sequential fallback played both pre_announce_url and main media_content_id
    play_calls = [c[2]["media_content_id"] for c in service_calls if c[1] == "play_media"]
    assert play_calls == ["http://ha:8123/local/chime.mp3", "http://ha:8123/local/alert.mp3"]
    # Leader z11 was silenced (*16*13*11##) and woken back ON (*16*3*11##)
    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*13*11##" in sent
    assert "*16*3*11##" in sent
    assert z11._announce_hold_state is None
    assert pool.get_members("media_player.zone_11") == ["media_player.zone_21"]


@pytest.mark.asyncio
async def test_cast_direct_url_replay_and_external_stream_anti_hiss(hass: HomeAssistant) -> None:
    """Direct Cast URL replays with media_seek; non-resumable external stream arms pair-aware anti-hiss."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Cambridge"
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    z11._active_decoder = "media_player.dec1"

    # 1. Direct Cast URL replay + media_seek
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {
            "app_id": CAST_DEFAULT_RECEIVER_APP_ID,
            "media_content_id": "https://radio.example/show.mp3",
            "media_content_type": MediaType.MUSIC,
            "media_position": 88.0,
            "media_duration": 600.0,
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.SEEK | MediaPlayerEntityFeature.STOP),
        },
    )

    calls: list[tuple[str, str, dict]] = []

    async def _svc(domain, service, data=None, blocking=False, **kwargs):
        data = dict(data or {})
        calls.append((domain, service, data))
        if service == "play_media" and data["media_content_id"] == "http://ha/msg.mp3":
            hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": "http://ha/msg.mp3"})
            hass.loop.call_soon(hass.states.async_set, "media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="http://ha/msg.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    assert ("media_player", "play_media", {
        "entity_id": "media_player.dec1",
        "media_content_id": "https://radio.example/show.mp3",
        "media_content_type": MediaType.MUSIC,
    }) in calls
    assert ("media_player", "media_seek", {"entity_id": "media_player.dec1", "seek_position": 88.0}) in calls

    # 2. Non-resumable external stream (Spotify/StreamMagic) arms post-restore idle anti-hiss
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {"app_id": "Spotify", ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc),
        patch.object(z11, "_apply_decoder_state") as apply_state,
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="http://ha/msg.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
        apply_state.assert_called_once_with(MediaPlayerState.IDLE, "media_player.dec1")

    # 3. restore=False skips hardware restore and upstream resume cleanly
    gw.send.reset_mock()
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc),
    ):
        z11._attr_state = MediaPlayerState.OFF
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="http://ha/msg.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )
        assert z11._attr_state == MediaPlayerState.ON
        z11._cancel_auto_off()


# ── Bus Failure, TTS Failure, Playback Tracker Edge Cases, & Unload Stop ─────


@pytest.mark.asyncio
async def test_bus_barrier_failure_tts_errors_and_wake_poll_exhaustion(hass: HomeAssistant) -> None:
    """NACK/timeout futures raise announce_bus_unreachable; TTS/media_source errors raise announce_tts_unavailable."""
    # 1. NACKed bus future raises announce_bus_unreachable and still runs finally restore
    gw, runtime, _pool, coord = _make_announce_env(
        hass, future_factory=lambda _cmd: _done_future(nack=True)
    )
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
    ):
        with pytest.raises(HomeAssistantError) as exc_bus:
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="http://ha/msg.mp3",
                    lead_in_ms=0,
                )
            )
        assert exc_bus.value.translation_key == "announce_bus_unreachable"
        assert z11._announcing is False

    # 2. _async_await_futures: empty list no-op, pending timeout strict=True vs strict=False
    await coord._async_await_futures([], timeout=1.0, strict=True, entity_id="media_player.zone_11")
    never_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    with pytest.raises(HomeAssistantError) as exc_to:
        await coord._async_await_futures([never_fut], timeout=0.01, strict=True, entity_id="media_player.zone_11")
    assert exc_to.value.translation_key == "announce_bus_unreachable"
    assert never_fut.cancelled()

    never_fut2: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    await coord._async_await_futures([never_fut2], timeout=0.01, strict=False, entity_id="media_player.zone_11")
    assert not never_fut2.cancelled()
    never_fut2.cancel()

    # Cancelling _async_await_futures cancels pending futures when strict=True, leaves them live when strict=False
    strict_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    strict_task = asyncio.create_task(
        coord._async_await_futures([strict_fut], timeout=5.0, strict=True, entity_id="media_player.zone_11")
    )
    await asyncio.sleep(0)
    strict_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await strict_task
    assert strict_fut.cancelled()

    non_strict_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    non_strict_task = asyncio.create_task(
        coord._async_await_futures([non_strict_fut], timeout=5.0, strict=False, entity_id="media_player.zone_11")
    )
    await asyncio.sleep(0)
    non_strict_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await non_strict_task
    assert not non_strict_fut.cancelled()
    non_strict_fut.cancel()

    # 3. _async_resolve_media_url: TTS missing, executor import, generate failure, empty raw_id,
    #    media-source://tts/ failure -> announce_tts_unavailable, non-TTS media-source -> announce_media_prepare_failed
    if "tts" in hass.config.components:
        hass.config.components.remove("tts")
    with pytest.raises(HomeAssistantError) as exc_no_tts:
        await coord._async_resolve_media_url(
            message="Hello",
            tts_entity=None,
            language=None,
            tts_options=None,
            media_id=None,
            target_media_player="media_player.dec1",
            entity_id="media_player.zone_11",
        )
    assert exc_no_tts.value.translation_key == "announce_tts_unavailable"
    assert exc_no_tts.value.translation_placeholders["entity_id"] == "media_player.zone_11"

    hass.config.components.add("tts")
    # Lazy executor import when homeassistant.components.tts.media_source is not yet in sys.modules
    fake_tts_mod = SimpleNamespace(
        generate_media_source_id=MagicMock(return_value="media-source://tts/demo?message=Hi")
    )
    saved_tts_mod = sys.modules.pop("homeassistant.components.tts.media_source", None)
    try:
        with (
            patch(
                "custom_components.myhome.media_player_announce.async_resolve_media",
                AsyncMock(return_value=SimpleNamespace(url="http://ha/tts_hi.mp3")),
            ),
            patch(
                "custom_components.myhome.media_player_announce.async_process_play_media_url",
                side_effect=lambda _h, u: u,
            ),
            patch(
                "custom_components.myhome.media_player_announce.importlib.import_module",
                return_value=fake_tts_mod,
            ) as import_mock,
        ):
            assert (
                await coord._async_resolve_media_url(
                    message="Hi",
                    tts_entity=None,
                    language=None,
                    tts_options=None,
                    media_id=None,
                    target_media_player="media_player.dec1",
                    entity_id="media_player.zone_11",
                )
                == "http://ha/tts_hi.mp3"
            )
            import_mock.assert_called_once_with("homeassistant.components.tts.media_source")
    finally:
        if saved_tts_mod is not None:
            sys.modules["homeassistant.components.tts.media_source"] = saved_tts_mod

    # Empty raw_id raises ServiceValidationError("announce_invalid_media_url")
    with pytest.raises(ServiceValidationError) as exc_empty_id:
        await coord._async_resolve_media_url(
            message=None,
            tts_entity=None,
            language=None,
            tts_options=None,
            media_id="",
            target_media_player="media_player.dec1",
            entity_id="media_player.zone_11",
        )
    assert exc_empty_id.value.translation_key == "announce_invalid_media_url"

    with patch.dict(
        sys.modules,
        {
            "homeassistant.components.tts.media_source": SimpleNamespace(
                generate_media_source_id=MagicMock(side_effect=RuntimeError("no tts engine"))
            )
        },
    ):
        with pytest.raises(HomeAssistantError) as exc_tts:
            await coord._async_resolve_media_url(
                message="Hello",
                tts_entity=None,
                language=None,
                tts_options=None,
                media_id=None,
                target_media_player="media_player.dec1",
                entity_id="media_player.zone_11",
            )
        assert exc_tts.value.translation_key == "announce_tts_unavailable"

    with patch(
        "custom_components.myhome.media_player_announce.async_resolve_media",
        AsyncMock(side_effect=RuntimeError("tts engine broken")),
    ):
        with pytest.raises(HomeAssistantError) as exc_tts_ms:
            await coord._async_resolve_media_url(
                message=None,
                tts_entity=None,
                language=None,
                tts_options=None,
                media_id="media-source://tts/demo?message=Hello",
                target_media_player="media_player.dec1",
                entity_id="media_player.zone_11",
            )
        assert exc_tts_ms.value.translation_key == "announce_tts_unavailable"

    with patch(
        "custom_components.myhome.media_player_announce.async_resolve_media",
        AsyncMock(side_effect=RuntimeError("bad media source")),
    ) as resolve_mock:
        with pytest.raises(HomeAssistantError) as exc_ms:
            await coord._async_resolve_media_url(
                message=None,
                tts_entity=None,
                language=None,
                tts_options=None,
                media_id="media-source://media_source/local/missing.mp3",
                target_media_player="media_player.dec1",
                entity_id="media_player.zone_11",
            )
        assert exc_ms.value.translation_key == "announce_media_prepare_failed"
        resolve_mock.assert_awaited_once_with(
            hass, "media-source://media_source/local/missing.mp3", "media_player.dec1"
        )

    # 4. _async_wake_decoder (F-10): TURN_ON feature gate, HomeAssistantError handling, event wake, & timeout
    # 4a. Without TURN_ON support -> skips turn_on call completely
    hass.states.async_set("media_player.dec1", MediaPlayerState.OFF, {ATTR_SUPPORTED_FEATURES: 0})
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc_skip:
        await coord._async_wake_decoder("media_player.dec1")
        svc_skip.assert_not_awaited()

    # 4b. With TURN_ON support, turn_on raising HomeAssistantError is suppressed cleanly
    turn_on_feat = {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.TURN_ON)}
    hass.states.async_set("media_player.dec1", MediaPlayerState.OFF, turn_on_feat)
    with patch(
        "homeassistant.core.ServiceRegistry.async_call",
        new_callable=AsyncMock,
        side_effect=HomeAssistantError("wake rejected"),
    ):
        await coord._async_wake_decoder("media_player.dec1")

    # 4c. Event-driven wake: decoder stays OFF during turn_on, then fires state_changed -> IDLE
    hass.states.async_set("media_player.dec1", MediaPlayerState.OFF, turn_on_feat)

    async def _delayed_wake(*_args, **_kwargs):
        hass.loop.call_later(
            0.01, hass.states.async_set, "media_player.dec1", MediaPlayerState.IDLE, turn_on_feat
        )

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_delayed_wake):
        await coord._async_wake_decoder("media_player.dec1")
    assert hass.states.get("media_player.dec1").state == MediaPlayerState.IDLE

    # 4d. Decoder stays OFF until wait_for timeout expires
    hass.states.async_set("media_player.dec1", MediaPlayerState.OFF, turn_on_feat)
    orig_wait_for = asyncio.wait_for

    async def _fast_wait_for(aw, timeout):
        return await orig_wait_for(aw, timeout=0.01)

    with (
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc_mock,
        patch("custom_components.myhome.media_player_announce.asyncio.wait_for", side_effect=_fast_wait_for),
    ):
        await coord._async_wake_decoder("media_player.dec1")
        svc_mock.assert_awaited_once_with(
            "media_player", "turn_on", {"entity_id": "media_player.dec1"}, blocking=True
        )

    # 5. _async_prepare_bus with DEFAULT_RELAY_SETTLE_DELAY > 0 awaits relay settle sleep
    gw2, runtime2, _pool2, coord2 = _make_announce_env(hass)
    z11_b = _create_test_zone(hass, gw2, runtime2, "11", "media_player.zone_11")
    z11_b._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.25),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()) as settle_sleep,
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord2, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord2.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="http://ha/msg.mp3",
                lead_in_ms=0,
            )
        )
        assert settle_sleep.await_count >= 1
        slept = settle_sleep.await_args_list[0].args[0]
        assert 0.0 < slept <= 0.25


@pytest.mark.asyncio
async def test_wait_for_playback_all_branches(hass: HomeAssistant) -> None:
    """Exercise every branch of the two-phase unique-token playback tracker."""
    _gw, _runtime, _pool, coord = _make_announce_env(hass)

    # Case 1: Event-driven start with token mismatch, entity removal (new_state=None),
    # token match, idle bounce back to playing during debounce, then final idle.
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    bounce_done = asyncio.Event()
    debounce_calls = 0
    orig_sleep = asyncio.sleep

    async def _fake_case1_sleep(delay: float) -> None:
        nonlocal debounce_calls
        if delay > 0:
            debounce_calls += 1
            if debounce_calls == 1:
                hass.states.async_set(
                    "media_player.dec1",
                    MediaPlayerState.PLAYING,
                    {"media_content_id": "http://ha/TOK123.mp3"},
                )
                bounce_done.set()
        await orig_sleep(0)

    async def _drive_case1():
        await orig_sleep(0)
        # Non-playing state ignored
        hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)
        # Removal event -> new_state is None -> ignored
        hass.states.async_remove("media_player.dec1")
        # Playing with wrong token -> ignored
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": "http://ha/other.mp3"})
        # Playing with matching token -> starts!
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": "http://ha/TOK123.mp3"})
        await orig_sleep(0)
        # Transition to IDLE -> _fake_case1_sleep bounces back to PLAYING during debounce
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
        await bounce_done.wait()
        await orig_sleep(0)
        # Final IDLE
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.02),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", side_effect=_fake_case1_sleep),
    ):
        driver = asyncio.create_task(_drive_case1())
        await coord._async_wait_for_playback(
            "media_player.dec1",
            "media_player.dec1",
            token="TOK123",
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=0.0,
            timeout=5.0,
        )
        await driver
    assert debounce_calls == 2

    # Case 2: was_playing=True with pre_play_content_id (no token) -> waits until content_id changes
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": "http://old"})

    async def _drive_case2():
        await asyncio.sleep(0)
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": "http://new"})
        await asyncio.sleep(0)
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
    ):
        driver2 = asyncio.create_task(_drive_case2())
        await coord._async_wait_for_playback(
            "media_player.dec1",
            "media_player.dec1",
            token=None,
            pre_play_content_id="http://old",
            was_playing=True,
            merged_duration=None,
            timeout=5.0,
        )
        await driver2

    # Case 3: Phase A timeout WITH merged_duration -> sleeps remaining fallback
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_IDLE", 0.01),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()) as sleep_fb,
    ):
        await coord._async_wait_for_playback(
            "media_player.dec1",
            "media_player.dec1",
            token="NEVER",
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=1.0,
            timeout=5.0,
        )
        assert sleep_fb.await_count == 1

    # Case 4: Phase A timeout WITHOUT merged_duration -> returns immediately
    with patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_IDLE", 0.01):
        await coord._async_wait_for_playback(
            "media_player.dec1",
            "media_player.dec1",
            token="NEVER",
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=None,
            timeout=5.0,
        )

    # Case 5: Phase B deadline expired via rem <= 0 (after floor sleep) and via wait_for TimeoutError
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": "http://ha/TOK.mp3"})
    await coord._async_wait_for_playback(
        "media_player.dec1",
        "media_player.dec1",
        token="TOK",
        pre_play_content_id=None,
        was_playing=False,
        merged_duration=0.52,
        timeout=0.01,
    )

    await coord._async_wait_for_playback(
        "media_player.dec1",
        "media_player.dec1",
        token="TOK",
        pre_play_content_id=None,
        was_playing=False,
        merged_duration=None,
        timeout=0.02,
    )


@pytest.mark.asyncio
async def test_cancellation_shielded_cleanup_and_unload_stop_order(hass: HomeAssistant) -> None:
    """Cancelling an active announcement runs shielded finally restore; unload stops coordinator before saving pool."""
    gw, runtime, _pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    in_playback = asyncio.Event()

    async def _hang_playback(*args, **kwargs):
        in_playback.set()
        await asyncio.Event().wait()

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 60.0),
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_hang_playback),
    ):
        # Also enqueue a coalesced waiter so async_stop cancels both bucket timers and active task
        waiter_task = asyncio.create_task(
            coord.async_enqueue_entity_announce(
                ("media_player.zone_11",),
                context_id="pending_ctx",
                media_type=MediaType.MUSIC,
                media_id="http://ha/queued.mp3",
                extra={},
            )
        )
        active_task = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="http://ha/msg.mp3",
                    lead_in_ms=0,
                )
            )
        )
        await in_playback.wait()
        await coord.async_stop()
        with pytest.raises(asyncio.CancelledError):
            await active_task
        with pytest.raises(asyncio.CancelledError):
            await waiter_task

    # Shielded cleanup restored zone back OFF and cleared _announcing
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._announcing is False

    # Verify async_setup registers view and async_unload_entry calls coordinator.async_stop() before decoder_pool.async_save()
    order: list[str] = []
    mock_coord = MagicMock()
    mock_coord.async_stop = AsyncMock(side_effect=lambda: order.append("announce_stop"))
    mock_pool = MagicMock()
    mock_pool.async_save = AsyncMock(side_effect=lambda: order.append("pool_save"))
    mock_pool.get_all_decoders = MagicMock(return_value=[])

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": "00:11:22:33:44:55"})
    entry.add_to_hass(hass)
    unload_runtime = MyHOMERuntimeData(
        gateway=gw,
        decoder_pool=mock_pool,
        announcement_coordinator=mock_coord,
    )
    entry.runtime_data = unload_runtime

    with (
        patch("custom_components.myhome.websocket.async_setup_websocket_api"),
        patch("custom_components.myhome._async_register_frontend", AsyncMock()),
        patch("custom_components.myhome.async_setup_services", AsyncMock()),
        patch("custom_components.myhome._async_resolve_ownd_version", AsyncMock(return_value="2.0.3")),
    ):
        assert await async_setup(hass, {}) is True
        assert isinstance(hass.data[DATA_ANNOUNCE_AUDIO_VIEW], MyHOMEAnnounceAudioView)

    ext_session = _async_get_external_session(hass)
    assert not ext_session.closed
    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)):
        view = hass.data[DATA_ANNOUNCE_AUDIO_VIEW]
        view.store_clip(b"unload_me", ttl=30.0)
        assert view._clips
        assert await async_unload_entry(hass, entry) is True  # frenck-ignore: FRENCK-TST-01 - unit test verifying unload cleanup ordering with mocked platforms
        assert not view._clips
        assert not view._expiry_unsubs
        assert ext_session.closed
        assert DATA_ANNOUNCE_HTTP_SESSION not in hass.data
    assert order == ["announce_stop", "pool_save"]


@pytest.mark.asyncio
async def test_step_b_auto_join_guards_merge_fallback_and_muted_decoder_restore(
    hass: HomeAssistant,
) -> None:
    """Audit #1, #5, #6, #7, #8: auto-join guards, wake routing, had_pending_off, mute sync, merge fallback."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z31 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")

    for z in (z11, z21, z31):
        z.platform.config_entry.options = {
            CONF_SOURCE_NAME.format(1): "Radio",
            CONF_SOURCE_NAME.format(2): "Cambridge",
        }

    # 1. Audit #1: Untouched ON room skips auto-join when decoder is borrowed OR leader._announcing is True
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    z11._attr_state = MediaPlayerState.ON
    z11._active_decoder = "media_player.dec1"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    z21._bus_wake_seq = pool.next_seq()
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    # Borrowed decoder guard
    await pool.borrow_for_announcement(preferred_source=2)
    await z21._async_auto_join_active_stream()
    assert pool.get_leader("media_player.zone_21") is None
    pool.release_borrowed_decoder("media_player.dec1")

    # Leader announcing guard
    z11._announcing = True
    await z21._async_auto_join_active_stream()
    assert pool.get_leader("media_player.zone_21") is None
    z11._announcing = False
    await pool.release("media_player.zone_11")
    z11._active_decoder = None

    # 2. Audit #5, #6, #7, #8 (single-URL merge fallback + muted decoder/zone + had_pending_off + wake routing)
    # z11 is OFF with cached source ALREADY == Cambridge (source 2), muted -> MUST still route & restore vol=0
    z11._attr_state = MediaPlayerState.OFF
    z11._attr_source = "Cambridge"
    z11._attr_volume_level = 0.4
    z11._attr_is_volume_muted = True

    # z31 is ON in same env 1? Put z31 in env 3 ON with pending_off_task (grace window) -> treated as was_on=False!
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Cambridge"
    pending_dummy = asyncio.create_task(asyncio.Event().wait())
    z31._pending_off_task = pending_dummy

    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PAUSED,
        {
            "is_volume_muted": True,
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP),
        },
    )

    service_calls: list[tuple[str, str, dict, bool]] = []

    async def _svc(domain, service, data=None, blocking=False, **kwargs):
        data = dict(data or {})
        service_calls.append((domain, service, data, blocking))
        if domain == "media_player" and service == "play_media":
            hass.states.async_set(
                "media_player.dec1",
                MediaPlayerState.PLAYING,
                {"media_content_id": data["media_content_id"]},
            )
            hass.loop.call_soon(
                hass.states.async_set, "media_player.dec1", MediaPlayerState.PAUSED
            )

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(side_effect=RuntimeError("ffmpeg transient error")),
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc),
    ):
        # Single-URL merge failure falls back cleanly to unmerged main_url
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_31"),
                media_content_id="http://ha/single.mp3",
                volume=0.6,
                lead_in_ms=500,
                restore=True,
            )
        )

    assert pending_dummy.cancelled()
    # Decoder was unmuted with blocking=True before playback and re-muted with blocking=True on restore
    assert ("media_player", "volume_mute", {"entity_id": "media_player.dec1", "is_volume_muted": False}, True) in service_calls
    assert ("media_player", "volume_mute", {"entity_id": "media_player.dec1", "is_volume_muted": True}, True) in service_calls
    # Woken OFF z11 STILL sent *16*3*102## and *16*3*112## despite cached source == Cambridge
    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*102##" in sent
    assert "*16*3*112##" in sent
    # Muted z11 restored hardware volume 0 and OFF; had_pending_off z31 powered OFF
    assert "*#16*11*#1*0##" in sent
    assert z11._attr_volume_level == 0.0
    assert z11._attr_state == MediaPlayerState.OFF
    assert z31._attr_state == MediaPlayerState.OFF

    # 3. Audit #8 / F-3: Multi-URL (with pre_announce_url) merge failure raises announce_media_prepare_failed;
    #    Single-URL _InvalidMediaUrlError ALWAYS raises ServiceValidationError("announce_invalid_media_url") (never falls back!)
    with (
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(side_effect=ValueError("chime 404")),
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
    ):
        with pytest.raises(HomeAssistantError) as exc_multi:
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="http://ha/main.mp3",
                    pre_announce_url="http://ha/chime.mp3",
                    lead_in_ms=500,
                )
            )
        assert exc_multi.value.translation_key == "announce_media_prepare_failed"

    with (
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(side_effect=_InvalidMediaUrlError("Announcement audio payload must not be a playlist")),
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
    ):
        with pytest.raises(ServiceValidationError) as exc_invalid:
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="file:///etc/passwd",
                    lead_in_ms=500,
                )
            )
        assert exc_invalid.value.translation_key == "announce_invalid_media_url"

        # Playlist / redirect _InvalidMediaUrlError raised during merge also maps to announce_invalid_media_url
        with pytest.raises(ServiceValidationError) as exc_playlist:
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/playlist.mp3",
                    lead_in_ms=500,
                )
            )
        assert exc_playlist.value.translation_key == "announce_invalid_media_url"


@pytest.mark.asyncio
async def test_step_b_stopped_guards_cleanup_await_and_removed_zone_resilience(
    hass: HomeAssistant,
) -> None:
    """Audit #3: async_stop cancels queued waiters, awaits _cleanup_task; removed zones never raise KeyError."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")

    for z in (z11, z21):
        z.platform.config_entry.options = {
            CONF_SOURCE_NAME.format(1): "Radio",
            CONF_SOURCE_NAME.format(2): "Cambridge",
        }

    # 1. Removed zone during prepare (temporarily_silenced) and during playback (before restore)
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Radio"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_21", preferred_source=2, environment="2")
    z21._active_decoder = "media_player.dec1"

    orig_prepare_bus = coord._async_prepare_bus

    async def _pop_silenced_then_prepare(*args, **kwargs):
        # Remove silenced z21 before prepare sends turn_off -> covers L1044
        runtime.media_players.pop("media_player.zone_21", None)
        await orig_prepare_bus(*args, **kwargs)

    async def _svc_pop_target(domain, service, data=None, blocking=False, **kwargs):
        if domain == "media_player" and service == "play_media":
            # Remove targeted z11 mid-playback -> covers L1266, L1286, L1304
            runtime.media_players.pop("media_player.zone_11", None)
            hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": (data or {}).get("media_content_id")})
            hass.loop.call_soon(hass.states.async_set, "media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc_pop_target),
        patch.object(coord, "_async_prepare_bus", side_effect=_pop_silenced_then_prepare),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="http://ha/msg.mp3",
                volume=0.5,
                lead_in_ms=0,
                restore=True,
            )
        )
    assert z11._announcing is False
    assert z21._announcing is False

    # 2. Queued waiter cancelled + _cleanup_task awaited by async_stop() + post-stop early returns
    runtime.media_players["media_player.zone_11"] = z11
    z11._attr_state = MediaPlayerState.OFF
    in_cleanup = asyncio.Event()
    release_cleanup = asyncio.Event()
    in_play = asyncio.Event()

    async def _hang_wait(*args, **kwargs):
        in_play.set()
        await asyncio.Event().wait()

    async def _slow_restore(*args, **kwargs):
        in_cleanup.set()
        await release_cleanup.wait()

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_hang_wait),
        patch.object(coord, "_async_restore_hardware", side_effect=_slow_restore),
    ):
        req = AnnouncementRequest(
            target_zones=("media_player.zone_11",),
            media_content_id="http://ha/msg.mp3",
            lead_in_ms=0,
        )
        t1 = asyncio.create_task(coord.async_announce(req))
        await in_play.wait()
        t2 = asyncio.create_task(coord.async_announce(req))
        await asyncio.sleep(0)

        # Cancel t1 so it enters _cleanup_task, then call async_stop() while _cleanup_task is in flight
        t1.cancel()
        await in_cleanup.wait()
        stop_task = asyncio.create_task(coord.async_stop())
        # Wait for t1 and t2 cancellations to complete so stop_task advances into awaiting _cleanup_task
        with pytest.raises(asyncio.CancelledError):
            await t1
        with pytest.raises(asyncio.CancelledError):
            await t2
        await asyncio.sleep(0)
        assert not stop_task.done()  # async_stop awaits _cleanup_task before returning!
        release_cleanup.set()
        await stop_task

    # Post-stop calls return immediately without executing
    await coord.async_enqueue_entity_announce(
        ("media_player.zone_11",),
        context_id="after_stop",
        media_type=MediaType.MUSIC,
        media_id="http://ha/x.mp3",
        extra={},
    )
    await coord.async_announce(
        AnnouncementRequest(target_zones=("media_player.zone_11",), media_content_id="http://ha/x.mp3")
    )

    # Acquire-after-stop guard inside async_announce (L839-840)
    coord2 = AnnouncementCoordinator(hass, runtime, entry_title="Main")
    await coord2._lock.acquire()
    t_wait = asyncio.create_task(
        coord2.async_announce(
            AnnouncementRequest(target_zones=("media_player.zone_11",), media_content_id="http://ha/x.mp3")
        )
    )
    await asyncio.sleep(0)
    coord2._stopped = True
    coord2._lock.release()
    await t_wait


@pytest.mark.asyncio
async def test_step_c_cleanup_resilience_partial_prepare_restore_false_and_ma_resume(
    hass: HomeAssistant,
) -> None:
    """Audit A1-1..A1-5 & A3-1/A3-2: pre-try release, _best_effort cleanup, partial prepare, restore=False, MA resume."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")

    for z in (z11, z21):
        z.platform.config_entry.options = {
            CONF_SOURCE_NAME.format(1): "Radio",
            CONF_SOURCE_NAME.format(2): "Cambridge",
        }

    # 1. A1-1: Failure inside snapshot_books releases borrowed decoder cleanly (no leak!)
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    with patch.object(pool, "snapshot_books", AsyncMock(side_effect=RuntimeError("db error"))):
        with pytest.raises(RuntimeError, match="db error"):
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/a.mp3",
                    lead_in_ms=0,
                )
            )
    assert pool.is_borrowed("media_player.dec1") is False

    # 2. A1-1 + A3-2: Failure inside _async_restore_hardware is isolated by _best_effort,
    #    redacts secrets in debug log, and inner finally STILL revokes token, releases decoder, and clears _announcing!
    z11._attr_state = MediaPlayerState.OFF
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(return_value=(b"\xff" * 24000, 1.0)),
        ),
        patch(
            "custom_components.myhome.media_player_announce.get_url",
            return_value="http://192.168.1.10:8123",
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
        patch.object(
            coord,
            "_async_restore_hardware",
            AsyncMock(
                side_effect=RuntimeError(
                    "bus error /api/myhome/announce/TokSecret.mp3?authSig=JWT123"
                )
            ),
        ),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/msg.mp3",
                lead_in_ms=500,
                restore=True,
            )
        )
    assert pool.is_borrowed("media_player.dec1") is False
    assert z11._announcing is False
    assert z11._announce_hold_state is None
    assert not async_register_announce_audio_view(hass)._clips

    # 3. A1-2: Early media failure before prepare_bus mutates anything sends ZERO spurious restore frames
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Cambridge"
    z21._attr_state = MediaPlayerState.OFF
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    z11._active_decoder = "media_player.dec1"
    gw.send.reset_mock()

    async def _slow_prepare_bus(*_args, **_kwargs):
        await asyncio.Event().wait()

    with (
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(side_effect=ValueError("chime 404?authSig=LEAKED")),
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_prepare_bus", side_effect=_slow_prepare_bus),
    ):
        with pytest.raises(HomeAssistantError) as exc_chime:
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_21",),
                    media_content_id="https://cdn.example.com/msg.mp3",
                    pre_announce_url="https://cdn.example.com/chime.mp3",
                    volume=0.5,
                    lead_in_ms=500,
                )
            )
        assert exc_chime.value.translation_key == "announce_media_prepare_failed"
        assert "LEAKED" not in str(exc_chime.value)
    # Zero wake/off/volume frames sent during restore because _BusMutations was empty!
    gw.send.assert_not_awaited()
    z11._cancel_auto_off()

    # 4. A1-3: restore=False with a temporarily silenced group zone updates HA state to OFF
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Cambridge"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/msg.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._active_decoder is None
    assert pool.owned_decoder("media_player.zone_21") == "media_player.dec1"
    assert z21._active_decoder == "media_player.dec1"
    z11._cancel_auto_off()
    z21._cancel_auto_off()

    # 5. A1-4: _async_resume_upstream guards (all externally OFF, MA PLAYING, MA IDLE, Cast failure)
    from custom_components.myhome.media_player_announce import (
        UpstreamPlaybackSnapshot,
        ZoneAnnouncementSnapshot,
    )

    snap_on = {
        "media_player.zone_11": ZoneAnnouncementSnapshot(
            entity_id="media_player.zone_11",
            where="11",
            environment="1",
            was_on=True,
            was_parked=False,
            temporarily_silenced=False,
            source_num=2,
            volume_level=0.5,
            is_muted=False,
            active_decoder="media_player.dec1",
        )
    }
    up_ma = UpstreamPlaybackSnapshot(
        ma_queue_entities=("media_player.ma_sg",),
        decoder_was_playing=True,
        replay_url=None,
        replay_content_type=None,
        replay_position=None,
        replay_seekable=False,
        pre_play_content_id=None,
    )

    # All originally-ON rooms turned OFF externally -> returns False without calling media_play
    coord.record_external_off("media_player.zone_11")
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        assert (
            await coord._async_resume_upstream(
                up_ma, "media_player.dec1", paused_ma_entities=["media_player.ma_sg"], snapshots=snap_on
            )
            is False
        )
        svc.assert_not_awaited()
    coord._externally_turned_off.clear()

    # MA already PLAYING (user started another track) -> returns True without redundant media_play
    hass.states.async_set("media_player.ma_sg", MediaPlayerState.PLAYING)
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        assert (
            await coord._async_resume_upstream(
                up_ma, "media_player.dec1", paused_ma_entities=["media_player.ma_sg"], snapshots=snap_on
            )
            is True
        )
        svc.assert_not_awaited()

    # MA stopped by user (IDLE) -> respects stop and returns False
    hass.states.async_set("media_player.ma_sg", MediaPlayerState.IDLE)
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        assert (
            await coord._async_resume_upstream(
                up_ma, "media_player.dec1", paused_ma_entities=["media_player.ma_sg"], snapshots=snap_on
            )
            is False
        )
        svc.assert_not_awaited()

    # Direct Cast replay_url failing returns False cleanly
    up_cast = UpstreamPlaybackSnapshot(
        ma_queue_entities=(),
        decoder_was_playing=True,
        replay_url="https://radio.example/live.mp3",
        replay_content_type=MediaType.MUSIC,
        replay_position=None,
        replay_seekable=False,
        pre_play_content_id=None,
    )
    with patch(
        "homeassistant.core.ServiceRegistry.async_call",
        new_callable=AsyncMock,
        side_effect=RuntimeError("cast offline"),
    ):
        assert (
            await coord._async_resume_upstream(
                up_cast, "media_player.dec1", paused_ma_entities=[], snapshots=snap_on
            )
            is False
        )

    # 6. A1-5 / M8: Only verified MA /announcement/ stream URLs (not caller extra keys)
    #    set from_music_assistant=True on the coalesced bucket.
    ma_entry = MockConfigEntry(
        domain="music_assistant", data={"url": "http://192.168.1.60:8095"}
    )
    ma_entry.add_to_hass(hass)
    seen_reqs: list[AnnouncementRequest] = []

    async def _capture_req(req: AnnouncementRequest, **_kwargs) -> None:
        seen_reqs.append(req)

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_COALESCE_WINDOW", 0.01),
        patch.object(coord, "async_announce", side_effect=_capture_req),
    ):
        await coord.async_enqueue_entity_announce(
            ("media_player.zone_11",),
            context_id="user_ctx",
            media_type=MediaType.MUSIC,
            media_id="https://cdn.example.com/chime.mp3",
            extra={"use_pre_announce": False, "pre_announce": True},
        )
        await coord.async_enqueue_entity_announce(
            ("media_player.zone_11",),
            context_id="ma_ctx",
            media_type=MediaType.MUSIC,
            media_id="http://192.168.1.60:8095/announcement/123.mp3",
            extra={"use_pre_announce": False},
        )
    assert len(seen_reqs) == 2
    assert seen_reqs[0].from_music_assistant is False
    assert seen_reqs[1].from_music_assistant is True
    assert isinstance(_BusMutations(), _BusMutations)


@pytest.mark.asyncio
async def test_frenck_audit_hardening_rollback_priority_detach_and_stop(
    hass: HomeAssistant,
) -> None:
    """Cover F-9/R-4 restore priority, R-3B wake rollback, F-16 pre-armed playback, F-19 pool detach, & HA stop."""
    from OWNd.message import OWNSoundCommand

    from custom_components.myhome.media_player_announce import ZoneAnnouncementSnapshot

    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")
    z13 = _create_test_zone(hass, gw, runtime, "13", "media_player.zone_13")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")

    for z in (z11, z12, z13, z21):
        z.platform.config_entry.options = {
            CONF_SOURCE_NAME.format(1): "Radio",
            CONF_SOURCE_NAME.format(2): "Cambridge",
            CONF_SOURCE_NAME.format(3): "Vinyl",
        }

    # 1. R-3B: _async_send_frame(stamp_wake_echo=True) rolls back _wake_off_pending on send() error
    gw.send.side_effect = RuntimeError("gateway write failed")
    with pytest.raises(RuntimeError, match="gateway write failed"):
        await coord._async_send_frame(
            z11, OWNSoundCommand.turn_off("11"), [], stamp_wake_echo=True
        )
    assert z11._wake_off_pending is False
    assert z11._wake_off_sent_at is None
    gw.send.side_effect = lambda _cmd: _done_future()

    # 2. F-16: _async_wait_for_playback pre-arms state listener before start_playback()
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    async def _fast_play() -> None:
        hass.states.async_set(
            "media_player.dec1", MediaPlayerState.PLAYING, {"media_content_id": "http://ha/PRE.mp3"}
        )
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
    ):
        await coord._async_wait_for_playback(
            "media_player.dec1",
            "media_player.dec1",
            token="PRE",
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=None,
            timeout=5.0,
            start_playback=_fast_play,
        )

    # 3. F-9 & R-4: 4-tier env restore priority (was_on & source_known > was_on > source_known > default)
    #    plus eviction of stale routing_recent for the restored environment
    runtime.routing_recent["*16*3*112##"] = time.monotonic()
    snaps = {
        "media_player.zone_11": ZoneAnnouncementSnapshot(
            entity_id="media_player.zone_11",
            where="11",
            environment="1",
            was_on=False,
            was_parked=False,
            temporarily_silenced=False,
            source_num=1,
            volume_level=0.5,
            is_muted=False,
            active_decoder=None,
            source_known=True,
        ),
        "media_player.zone_12": ZoneAnnouncementSnapshot(
            entity_id="media_player.zone_12",
            where="12",
            environment="1",
            was_on=True,
            was_parked=False,
            temporarily_silenced=False,
            source_num=1,
            volume_level=0.5,
            is_muted=False,
            active_decoder=None,
            source_known=False,
        ),
        "media_player.zone_13": ZoneAnnouncementSnapshot(
            entity_id="media_player.zone_13",
            where="13",
            environment="1",
            was_on=True,
            was_parked=False,
            temporarily_silenced=False,
            source_num=3,
            volume_level=0.5,
            is_muted=False,
            active_decoder=None,
            source_known=True,
        ),
    }
    gw.send.reset_mock()
    await coord._async_restore_hardware(
        AnnouncementRequest(target_zones=("media_player.zone_11",)),
        z11,
        [z11],
        snaps,
        _BusMutations(touched_envs={"1"}),
        decoder_source=2,
    )
    sent_restore = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*103##" in sent_restore
    assert "*16*3*113##" in sent_restore
    assert "*16*3*112##" not in runtime.routing_recent
    assert "*16*3*113##" in runtime.routing_recent

    # 4. F-19: _cleanup detaches externally turned-off member (remove_member),
    #    leader with surviving member (transfer_leadership), and solo leader (release)
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 4a. Member z21 turned OFF externally during announce -> pool.remove_member(z21), z11 stays leader
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Cambridge"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    z11._active_decoder = "media_player.dec1"

    async def _play_ext_off_member(*_args, **_kwargs) -> None:
        z21.handle_event(OWNSoundEvent.parse("*16*13*21##"))

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_play_ext_off_member),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_21"),
                media_content_id="https://cdn.example.com/m.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.owned_decoder("media_player.zone_11") == "media_player.dec1"
    assert pool.get_leader("media_player.zone_21") is None
    assert z21._active_decoder is None
    z11._cancel_auto_off()

    # 4b. Leader z11 turned OFF externally with surviving member z21 -> transfer_leadership(z11 -> z21)
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"

    async def _play_ext_off_leader(*_args, **_kwargs) -> None:
        z11.handle_event(OWNSoundEvent.parse("*16*13*11##"))

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_play_ext_off_leader),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_21"),
                media_content_id="https://cdn.example.com/l.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.owned_decoder("media_player.zone_11") is None
    assert pool.owned_decoder("media_player.zone_21") == "media_player.dec1"
    assert z11._active_decoder is None
    assert z21._active_decoder == "media_player.dec1"
    z21._cancel_auto_off()

    # 4c. Solo leader z21 turned OFF externally -> pool.release(z21)
    async def _play_ext_off_solo(*_args, **_kwargs) -> None:
        z21.handle_event(OWNSoundEvent.parse("*16*13*21##"))

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_play_ext_off_solo),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/s.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.owned_decoder("media_player.zone_21") is None
    assert z21._active_decoder is None
    for z in (z11, z12, z13, z21):
        z._cancel_auto_off()

    # 5. _warned_no_ffmpeg warns once and uses DEBUG on subsequent calls
    assert coord._warned_no_ffmpeg is False
    with (
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(return_value=None),
        ) as merge_mock,
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
    ):
        req_single = AnnouncementRequest(
            target_zones=("media_player.zone_11",),
            media_content_id="https://cdn.example.com/a.mp3",
            lead_in_ms=500,
        )
        await coord._async_prepare_media(req_single, "media_player.dec1", entity_id="media_player.zone_11")
        assert coord._warned_no_ffmpeg is True
        await coord._async_prepare_media(req_single, "media_player.dec1", entity_id="media_player.zone_11")
        assert merge_mock.await_args_list[0].kwargs["log_missing_as_warning"] is True
        assert merge_mock.await_args_list[1].kwargs["log_missing_as_warning"] is False

    # 6. media_player.async_setup_entry wires EVENT_HOMEASSISTANT_STOP -> coord.async_stop()
    from custom_components.myhome import media_player as mp_platform

    mp_entry = MockConfigEntry(domain=DOMAIN, data={"mac": "00:03:50:00:00:99"}, title="Stop Test")
    mp_entry.add_to_hass(hass)
    mp_runtime = MyHOMERuntimeData(gateway=gw)
    mp_entry.runtime_data = mp_runtime
    with (
        patch.object(DecoderPool, "async_load", AsyncMock()),
        patch.object(DecoderPool, "drop_unregistered", AsyncMock()),
    ):
        await mp_platform.async_setup_entry(hass, mp_entry, MagicMock())  # frenck-ignore: FRENCK-TST-01 - platform unit test verifying media_player stop listener setup
    mp_coord = mp_runtime.announcement_coordinator
    assert mp_coord is not None
    assert mp_coord._stopped is False
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert mp_coord._stopped is True
    for unsub in list(mp_entry._on_unload):
        unsub()
    mp_entry._on_unload.clear()


@pytest.mark.asyncio
async def test_cold_decoder_wake_and_adaptive_lead_in_ms(hass: HomeAssistant) -> None:
    """Cold hardware+Cast decoders wake both entities and auto-boost lead_in_ms to 1800 ms."""
    # 1. _is_decoder_cold covers same/separate entities, OFF/STANDBY, missing state, and Cast app_id.
    assert _is_decoder_cold(hass, "media_player.missing", "media_player.missing") is False

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    assert _is_decoder_cold(hass, "media_player.dec1", "media_player.dec1") is False

    hass.states.async_set("media_player.dec1", "standby")
    assert _is_decoder_cold(hass, "media_player.dec1", "media_player.dec1") is True

    hass.states.async_set("media_player.hw_dec", MediaPlayerState.IDLE)
    hass.states.async_set(
        "media_player.cast_dec",
        MediaPlayerState.IDLE,
        {"app_id": CAST_DEFAULT_RECEIVER_APP_ID},
    )
    assert _is_decoder_cold(hass, "media_player.hw_dec", "media_player.cast_dec") is False

    # Cast entity with unloaded/None or Backdrop app_id is cold even when state == idle.
    hass.states.async_set("media_player.cast_dec", MediaPlayerState.IDLE, {"app_id": None})
    assert _is_decoder_cold(hass, "media_player.hw_dec", "media_player.cast_dec") is True
    hass.states.async_set("media_player.cast_dec", MediaPlayerState.IDLE, {"app_id": "E8C28D3C"})
    assert _is_decoder_cold(hass, "media_player.hw_dec", "media_player.cast_dec") is True

    # Separate hardware streamer in standby with warm Cast is still cold.
    hass.states.async_set("media_player.hw_dec", "standby")
    hass.states.async_set(
        "media_player.cast_dec",
        MediaPlayerState.IDLE,
        {"app_id": CAST_DEFAULT_RECEIVER_APP_ID},
    )
    assert _is_decoder_cold(hass, "media_player.hw_dec", "media_player.cast_dec") is True

    # 2. End-to-end: separate hardware decoder (standby) + Cast companion (OFF) both wake via
    #    turn_on before bus routing, and omitted lead_in_ms upgrades from 500 ms -> 1800 ms;
    #    warm decoders keep 500 ms, and explicit lead_in_ms=0 is never overridden.
    hass.states.async_set(
        "media_player.hw_dec",
        "standby",
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.TURN_ON},
    )
    hass.states.async_set(
        "media_player.cast_dec",
        MediaPlayerState.OFF,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.TURN_ON},
    )
    pool = DecoderPool(
        hass,
        {"media_player.hw_dec": 2},
        companion_map={"media_player.hw_dec": "media_player.cast_dec"},
    )
    gw = MagicMock()
    gw.send = AsyncMock(side_effect=lambda _cmd: _done_future())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": "00:03:50:00:00:aa"},
        options={CONF_SOURCE_NAME.format(2): "Cambridge"},
    )
    entry.add_to_hass(hass)
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    entry.runtime_data = runtime
    zone = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")
    zone.platform = SimpleNamespace(config_entry=entry)
    zone._attr_state = MediaPlayerState.OFF
    runtime.media_players[zone.entity_id] = zone
    coord = AnnouncementCoordinator(hass, runtime, entry_title="Cold GW", config_entry=entry)

    woken_entities: list[str] = []
    seen_lead_in: list[int] = []

    async def _fake_service(
        domain: str, service: str, data: dict[str, object] | None = None, **_kw: object
    ) -> None:
        if domain == "media_player" and service == "turn_on" and data:
            eid = str(data["entity_id"])
            woken_entities.append(eid)
            attrs = (
                {"app_id": CAST_DEFAULT_RECEIVER_APP_ID}
                if eid == "media_player.cast_dec"
                else {}
            )
            hass.states.async_set(eid, MediaPlayerState.IDLE, attrs)

    async def _fake_merge(
        _hass: HomeAssistant, _urls: list[str], lead_in_ms: int, **_kw: object
    ) -> tuple[bytes, float]:
        seen_lead_in.append(lead_in_ms)
        return (b"MP3" * 100, 2.5)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service),
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            side_effect=_fake_merge,
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch(
            "custom_components.myhome.media_player_announce._build_announce_clip_url",
            return_value="http://ha.local:8123/api/myhome/announce/tok.mp3",
        ),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        # 2a. Cold start (both STANDBY + OFF, omitted lead_in_ms) -> wakes both + 1800 ms
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_22",),
                media_content_id="https://cdn.example.com/msg.mp3",
                restore=True,
            )
        )
        assert woken_entities == ["media_player.hw_dec", "media_player.cast_dec"]
        assert seen_lead_in == [COLD_ANNOUNCE_LEAD_IN_MS]

        # 2b. Warm start immediately after (IDLE + CC1AD845, omitted lead_in_ms) -> 500 ms
        woken_entities.clear()
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_22",),
                media_content_id="https://cdn.example.com/msg.mp3",
                restore=True,
            )
        )
        assert woken_entities == []
        assert seen_lead_in == [COLD_ANNOUNCE_LEAD_IN_MS, DEFAULT_ANNOUNCE_LEAD_IN_MS]

        # 2c. Cold again, but caller passes explicit lead_in_ms=0 -> never overridden
        hass.states.async_set(
            "media_player.cast_dec",
            MediaPlayerState.OFF,
            {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.TURN_ON},
        )
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_22",),
                media_content_id="https://cdn.example.com/msg.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
        assert len(seen_lead_in) == 2  # lead_in_ms=0 skipped merge completely

        # 2d. Direct _async_prepare_media with lead_in_ms=None falls back to DEFAULT_ANNOUNCE_LEAD_IN_MS
        await coord._async_prepare_media(
            AnnouncementRequest(
                target_zones=("media_player.zone_22",),
                media_content_id="https://cdn.example.com/msg.mp3",
            ),
            "media_player.cast_dec",
            entity_id="media_player.zone_22",
        )
        assert seen_lead_in[-1] == DEFAULT_ANNOUNCE_LEAD_IN_MS

    zone._cancel_auto_off()


@pytest.mark.asyncio
async def test_audit2_finding1_lock_exclusion_and_inner_cleanup_cancel(
    hass: HomeAssistant,
) -> None:
    """Finding #1: cancelling shielded cleanup blocks next announcement until prior cleanup finishes; inner cancel still clears _announcing."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    in_play = asyncio.Event()
    in_cleanup = asyncio.Event()
    allow_cleanup = asyncio.Event()
    events: list[str] = []

    async def _play_once(*_args, **_kwargs) -> None:
        if not in_play.is_set():
            events.append("play1")
            in_play.set()
            await asyncio.Event().wait()
        else:
            events.append("play2")

    orig_stop = z11._async_stop_decoder

    async def _slow_stop(dec_id: str | None) -> None:
        if not in_cleanup.is_set():
            events.append("cleanup1_start")
            in_cleanup.set()
            await allow_cleanup.wait()
            events.append("cleanup1_end")
        await orig_stop(dec_id)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_play_once),
        patch.object(z11, "_async_stop_decoder", side_effect=_slow_stop),
    ):
        t1 = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/a1.mp3",
                    lead_in_ms=0,
                )
            )
        )
        await in_play.wait()

        t2 = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/a2.mp3",
                    lead_in_ms=0,
                )
            )
        )
        # Cancel t1 during playback -> enters shielded cleanup, then cancel t1 again while awaiting shield!
        t1.cancel()
        await in_cleanup.wait()
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        # Even after t1 exited async with self._lock, t2 MUST still wait for cleanup1!
        for _ in range(5):
            await asyncio.sleep(0)
        assert "play2" not in events
        assert pool.is_borrowed("media_player.dec1") is True

        # Cancel t2 while t2 is actively inside `await asyncio.shield(prior_cleanup)`!
        # t2 must re-raise CancelledError without cancelling cleanup1, and t3 still waits for cleanup1.
        t3 = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/a3.mp3",
                    lead_in_ms=0,
                )
            )
        )
        await asyncio.sleep(0)
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        for _ in range(5):
            await asyncio.sleep(0)
        assert "play2" not in events

        allow_cleanup.set()
        await t3
        assert events.index("cleanup1_end") < events.index("play2")

    # Also cover prior_cleanup itself being cancelled while t_wait awaits it
    blocker_ev = asyncio.Event()

    async def _prior_hang() -> None:
        await blocker_ev.wait()

    prior_task = asyncio.create_task(_prior_hang())
    coord._cleanup_task = prior_task
    with (
        patch.object(coord, "_async_execute", AsyncMock()) as exec_mock,
    ):
        waiter = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/a4.mp3",
                    lead_in_ms=0,
                )
            )
        )
        await asyncio.sleep(0)
        prior_task.cancel()
        await waiter
        exec_mock.assert_awaited_once()
    coord._cleanup_task = None

    # Secondary cleanup leak: cancelling cleanup_task mid-detach still clears _announcing & _announce_hold_state!
    z11._attr_state = MediaPlayerState.ON
    z11._active_decoder = "media_player.dec1"
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    detach_entered = asyncio.Event()

    async def _hang_release(_eid: str, **_kwargs: Any) -> str | None:
        detach_entered.set()
        await asyncio.Event().wait()
        return None

    async def _play_with_ext_off(*_args, **_kwargs) -> None:
        coord.record_external_off("media_player.zone_11")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_play_with_ext_off),
        patch.object(pool, "release", side_effect=_hang_release),
    ):
        t_leak = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/leak.mp3",
                    lead_in_ms=0,
                    restore=True,
                )
            )
        )
        await detach_entered.wait()
        assert coord._cleanup_task is not None
        coord._cleanup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_leak
    assert z11._announcing is False
    assert z11._announce_hold_state is None
    assert pool.is_borrowed("media_player.dec1") is False


@pytest.mark.asyncio
async def test_audit2_finding2_fast_media_fail_cancels_prepare_futures_and_rolls_back_routing(
    hass: HomeAssistant,
) -> None:
    """Finding #2 & #8.5: fast media_task error cancels queued prepare futures and rolls back routing_recent."""
    queued_futs: list[asyncio.Future[float]] = []
    bus_queued = asyncio.Event()

    def _pending_factory(_cmd: Any) -> asyncio.Future[float]:
        f: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        queued_futs.append(f)
        if len(queued_futs) >= 3:
            bus_queued.set()
        return f

    gw, runtime, _pool, coord = _make_announce_env(hass, future_factory=_pending_factory)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    async def _slow_fail_media(*_args, **_kwargs) -> Any:
        # Let bus_task queue its prepare frames and enter _async_await_futures
        await bus_queued.wait()
        await asyncio.sleep(0)
        raise ServiceValidationError("bad media url")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_prepare_media", side_effect=_slow_fail_media),
    ):
        with pytest.raises(ServiceValidationError, match="bad media url"):
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="ftp://bad.example/x.mp3",
                    lead_in_ms=0,
                    restore=False,
                )
            )
    assert queued_futs
    assert all(f.cancelled() for f in queued_futs)
    assert "*16*3*102##" not in runtime.routing_recent
    assert "*16*3*112##" not in runtime.routing_recent

    # Also test direct _async_send_routing_frame exception rollback & mid-send prepare cancellation
    send_count = 0
    mid_futs: list[asyncio.Future[float]] = []

    async def _fail_on_second(_cmd: Any) -> asyncio.Future[float]:
        nonlocal send_count
        send_count += 1
        if send_count == 1:
            f: asyncio.Future[float] = asyncio.get_running_loop().create_future()
            mid_futs.append(f)
            return f
        raise RuntimeError("socket dead")

    gw_err = MagicMock()
    gw_err.send = AsyncMock(side_effect=_fail_on_second)
    z11._gateway_handler = gw_err
    from custom_components.myhome.media_player_announce import (
        ZoneAnnouncementSnapshot,
        _BusMutations,
    )

    with pytest.raises(RuntimeError, match="socket dead"):
        await coord._async_prepare_bus(
            AnnouncementRequest(target_zones=("media_player.zone_11",), media_content_id="x"),
            z11,
            [("media_player.zone_11", z11)],
            {
                "media_player.zone_11": ZoneAnnouncementSnapshot(
                    "media_player.zone_11", "11", "1", False, False, False, 1, None, False, None
                )
            },
            "media_player.dec1",
            "media_player.dec1",
            2,
            _BusMutations(),
        )
    assert len(mid_futs) == 1 and mid_futs[0].cancelled()
    with pytest.raises(RuntimeError, match="socket dead"):
        await coord._async_send_routing_frame(z11, "*16*3*112##", [])
    assert "*16*3*112##" not in runtime.routing_recent
    z11._cancel_auto_off()


@pytest.mark.asyncio
async def test_audit2_finding3_multidecoder_cross_decoder_protection_and_cleanup(
    hass: HomeAssistant,
) -> None:
    """Finding #3: idle dec1 borrowed while dec2 streams to z11+z21 and co-env z12."""
    gw = MagicMock()
    gw.send = AsyncMock(side_effect=lambda _cmd: _done_future())
    gw.mac = "00:03:50:11:22:33"
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    runtime = MyHOMERuntimeData(gateway=gw, decoder_pool=pool)
    coord = AnnouncementCoordinator(hass, runtime, entry_title="Main")
    runtime.announcement_coordinator = coord

    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # Env 1 leader on dec2
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")  # Env 1 co-env stray on dec2
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # Env 2 member on dec2
    for z in (z11, z12, z21):
        z._attr_state = MediaPlayerState.ON
        z._attr_source = z._source_label(2)

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    z11._active_decoder = "media_player.dec2"
    hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)

    # Register MA syncgroup across z11 + z21
    ent_reg = er.async_get(hass)
    ma_entry = MockConfigEntry(domain="music_assistant")
    ma_entry.add_to_hass(hass)
    ma_z11 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_11", config_entry=ma_entry, suggested_object_id="ma_z11"
    )
    ma_z21 = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "media_player.zone_21", config_entry=ma_entry, suggested_object_id="ma_z21"
    )
    ma_sg = ent_reg.async_get_or_create(
        "media_player", "music_assistant", "sg_multi", config_entry=ma_entry, suggested_object_id="ma_sg_multi"
    )
    hass.states.async_set(ma_sg.entity_id, MediaPlayerState.PLAYING)
    hass.states.async_set(ma_z11.entity_id, MediaPlayerState.PLAYING, {"active_queue": "sg_multi"})
    hass.states.async_set(ma_z21.entity_id, MediaPlayerState.PLAYING, {"active_queue": "sg_multi"})

    observed_during_play: dict[str, Any] = {}

    async def _inspect_play(*_args, **_kwargs) -> None:
        observed_during_play["z21_announcing"] = z21._announcing
        observed_during_play["z21_hold"] = z21._announce_hold_state
        observed_during_play["z12_announcing"] = z12._announcing
        observed_during_play["z12_hold"] = z12._announce_hold_state
        observed_during_play["dec2_borrowed"] = pool.is_borrowed("media_player.dec2")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_inspect_play),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/m.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    assert observed_during_play == {
        "z21_announcing": True,
        "z21_hold": MediaPlayerState.PAUSED,
        "z12_announcing": True,
        "z12_hold": MediaPlayerState.PAUSED,
        "dec2_borrowed": True,
    }
    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    # Co-env stray z12 was temporarily silenced (*16*13*12##) and woken back ON (*16*3*12##)
    assert "*16*13*12##" in sent
    assert "*16*3*12##" in sent
    # Env 2 member z21 was NOT unnecessarily toggled off/on on the bus
    assert "*16*13*21##" not in sent
    assert pool.is_borrowed("media_player.dec2") is False

    # Case B: z11 is solo on dec2 and externally turned OFF mid-announce -> dec2 is released AND stopped!
    await pool.remove_member("media_player.zone_21")
    z21._attr_state = MediaPlayerState.OFF
    z12._attr_state = MediaPlayerState.OFF
    hass.states.async_set(ma_sg.entity_id, MediaPlayerState.IDLE)
    hass.states.async_set(ma_z11.entity_id, MediaPlayerState.IDLE)
    hass.states.async_set(
        "media_player.dec2",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.STOP},
    )
    stopped_decs: list[str] = []

    async def _track_stop(dec_id: str | None) -> None:
        if dec_id:
            stopped_decs.append(dec_id)

    async def _ext_off_z11(*_args, **_kwargs) -> None:
        coord.record_external_off("media_player.zone_11")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_ext_off_z11),
        patch.object(z11, "_async_stop_decoder", side_effect=_track_stop),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/m2.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.get_decoder_owner("media_player.dec2") is None
    assert "media_player.dec2" in stopped_decs

    # Case C: restore=False reroutes Env 1 from dec2 to dec1 -> z11 detached from dec2 & dec2 stopped!
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    z11._active_decoder = "media_player.dec2"
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = z11._source_label(2)
    hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)
    stopped_decs.clear()

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
        patch.object(z11, "_async_stop_decoder", side_effect=_track_stop),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/m3.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )
    assert z11._active_decoder is None
    assert pool.get_decoder_owner("media_player.dec2") is None
    assert "media_player.dec2" in stopped_decs
    z11._cancel_auto_off()


@pytest.mark.asyncio
async def test_audit2_finding4_and_finding5_rename_delete_and_concurrent_zone_calls(
    hass: HomeAssistant,
) -> None:
    """Finding #4 & #5: mid-announce delete/rename never deadlocks pool; concurrent turn_off/join/unjoin respect _announcing."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    z11._active_decoder = "media_player.dec1"

    # 1. Finding #5: concurrent turn_off, join_players, unjoin_player, handover during announcement
    stop_spy = AsyncMock()

    async def _concurrent_ops(*_args, **_kwargs) -> None:
        # join_players on announcing leader & on non-announcing zone joining announcing member
        await z11.async_join_players(["media_player.zone_21"])
        z31 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")
        await z31.async_join_players(["media_player.zone_11"])
        # unjoin_player & handover while announcing -> no-op
        await z11.async_unjoin_player()
        await z11._async_hand_over_leadership(pool, ["media_player.zone_21"])
        # turn_off on announcing zone -> sends OFF frame, records external off, does NOT stop decoder!
        await z11.async_turn_off()
        assert stop_spy.await_count == 0
        assert "media_player.zone_11" in coord._externally_turned_off
        assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_11"

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_concurrent_ops),
        patch.object(z11, "_async_stop_decoder", stop_spy),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_21"),
                media_content_id="https://cdn.example.com/c.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    # After cleanup, z11's external turn_off transferred leadership cleanly to z21!
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_21"
    assert z21._active_decoder == "media_player.dec1"

    # 2. Finding #4: owner deleted mid-announcement -> restore_books promotes surviving member or unassigns cleanly
    z11._attr_state = MediaPlayerState.ON
    await pool.add_member("media_player.zone_21", "media_player.zone_11", environment="1")

    async def _delete_owner(*_args, **_kwargs) -> None:
        runtime.media_players.pop("media_player.zone_21", None)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_delete_owner),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/del.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_11"
    assert z11._active_decoder == "media_player.dec1"

    # 3. Finding #4: owner renamed mid-announcement -> restore_books & cleanup follow new entity_id
    async def _rename_owner(*_args, **_kwargs) -> None:
        runtime.media_players.pop("media_player.zone_11", None)
        z11.entity_id = "media_player.living_room"
        runtime.media_players["media_player.living_room"] = z11
        await pool.rename_zone("media_player.zone_11", "media_player.living_room")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_rename_owner),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/ren.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.living_room"
    assert z11._announcing is False
    z11._cancel_auto_off()
    z21._cancel_auto_off()


@pytest.mark.asyncio
async def test_audit2_finding7_ssrf_nat64_semicolon_and_ma_local_stream(
    hass: HomeAssistant,
) -> None:
    """Finding #7 & #10.7: IPv6 NAT64/compat-v4 blocked, ; path-param blocked, trusted MA local stream allowed."""
    from custom_components.myhome.media_player_announce import (
        _is_global_ip_str,
        _is_local_or_private_host,
        _is_ma_stream_url,
        _PrivateHostError,
        is_music_assistant_announce,
    )

    # 1. IPv6 NAT64 (64:ff9b::/96) & IPv4-compatible (::/96) blocked everywhere
    for bad_ip in (
        "64:ff9b::169.254.169.254",
        "64:ff9b::127.0.0.1",
        "64:ff9b::8.8.8.8",
        "::127.0.0.1",
        "::8.8.8.8",
    ):
        assert _is_global_ip_str(bad_ip) is False
        assert _is_local_or_private_host(bad_ip) is True

    # 2. Semicolon path-parameter traversal blocked via urlsplit
    hass.config.internal_url = "http://192.168.1.50:8123"
    hass.config.external_url = "https://myhome.example.com"
    with pytest.raises(_InvalidMediaUrlError):
        await _async_validate_download_url(
            hass, "http://192.168.1.50:8123/local/a;%2f..%2f..%2fapi%2fconfig"
        )

    # 3. /local/announcement/... is NOT misclassified as Music Assistant origin (Finding #10.7)
    assert (
        is_music_assistant_announce(
            hass,
            ("media_player.zone_11",),
            "http://192.168.1.50:8123/local/announcement/doorbell.mp3",
            {},
        )
        is False
    )

    # Without music_assistant installed, even /announcement/ on HA host is NOT trusted MA stream
    assert _is_ma_stream_url(hass, "http://192.168.1.50:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "ftp://192.168.1.50:8097/announcement/clip.flac") is False

    # With music_assistant configured, trusted MA host /announcement/ IS recognized & downloadable
    ma_entry = MockConfigEntry(
        domain="music_assistant", data={"url": "http://192.168.1.60:8095"}
    )
    ma_entry.add_to_hass(hass)
    assert _is_ma_stream_url(hass, "http://192.168.1.50:8097/announcement/clip.flac") is True
    assert _is_ma_stream_url(hass, "http://192.168.1.60:8097/announcement/clip.flac") is True
    assert _is_ma_stream_url(hass, "https://myhome.example.com:8097/announcement/clip.flac") is True
    assert _is_ma_stream_url(hass, "http://169.254.169.254:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://192.168.1.99:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://192.168.1.60:8097/api/secret") is False

    # _async_validate_download_url allows MA local stream ONLY when allow_ma_local=True & not redirect
    assert (
        await _async_validate_download_url(
            hass, "http://192.168.1.60:8097/announcement/clip.flac", allow_ma_local=True
        )
        is True
    )
    with pytest.raises(_PrivateHostError):
        await _async_validate_download_url(
            hass, "http://192.168.1.60:8097/announcement/clip.flac", allow_ma_local=False
        )
    with pytest.raises(_PrivateHostError):
        await _async_validate_download_url(
            hass,
            "http://192.168.1.60:8097/announcement/clip.flac",
            allow_ma_local=True,
            is_redirect=True,
        )


@pytest.mark.asyncio
async def test_audit2_finding8_snapshot_restore_edge_cases(hass: HomeAssistant) -> None:
    """Finding #8: source_known=False forces routing, streaming-only resume, restore=False pending_off, muted off/parked."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # ON, source_known=False, default=2
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")  # Co-env with pending_off_task
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # OFF + muted
    z11.platform.config_entry.options = {"source_defaults": {"1": 2}}

    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = None  # Unknown source after restart!
    z21._attr_state = MediaPlayerState.OFF
    z21._attr_is_volume_muted = True
    z21._attr_volume_level = 0.0
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 1. source_known=False MUST still emit matrix routing (*16*3*112##) and restore is_muted on OFF zone
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_21"),
                media_content_id="https://cdn.example.com/s.mp3",
                volume=0.5,
                lead_in_ms=0,
                restore=True,
            )
        )
    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*112##" in sent
    assert z11._attr_state == MediaPlayerState.ON
    assert z21._attr_state == MediaPlayerState.OFF
    assert z21._attr_is_volume_muted is True

    # 2. restore=False turns off non-targeted co-env zone whose _pending_off_task was cancelled
    gw.send.reset_mock()
    z11._attr_source = "Source 2"
    z12._attr_state = MediaPlayerState.ON
    z12._pending_off_task = asyncio.create_task(asyncio.Event().wait())
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/s2.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )
    sent2 = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*13*12##" in sent2
    assert z12._attr_state == MediaPlayerState.OFF
    z11._cancel_auto_off()

    # 3. _async_resume_upstream ignores non-streaming FM Radio rooms when checking external OFF
    from custom_components.myhome.media_player_announce import (
        UpstreamPlaybackSnapshot,
        ZoneAnnouncementSnapshot,
    )

    snaps = {
        "media_player.zone_11": ZoneAnnouncementSnapshot(
            "media_player.zone_11", "11", "1", True, False, False, 2, 0.5, False, "media_player.dec1"
        ),
        "media_player.zone_radio": ZoneAnnouncementSnapshot(
            "media_player.zone_radio", "31", "3", True, False, False, 1, 0.5, False, None
        ),
    }
    coord._externally_turned_off = {"media_player.zone_11"}
    hass.states.async_set("media_player.ma_z11", MediaPlayerState.PAUSED)
    up_ma_only_z11 = UpstreamPlaybackSnapshot(
        ma_queue_entities=("media_player.ma_z11",),
        decoder_was_playing=True,
        replay_url=None,
        replay_content_type=None,
        replay_position=None,
        replay_seekable=False,
        pre_play_content_id=None,
        ma_queue_zones=(("media_player.ma_z11", ("media_player.zone_11",)),),
    )
    assert (
        await coord._async_resume_upstream(
            up_ma_only_z11, "media_player.dec1", paused_ma_entities=["media_player.ma_z11"], snapshots=snaps
        )
        is False
    )

    up_cast_only_z11 = UpstreamPlaybackSnapshot(
        ma_queue_entities=(),
        decoder_was_playing=True,
        replay_url="https://radio.example.com/live.mp3",
        replay_content_type=MediaType.MUSIC,
        replay_position=None,
        replay_seekable=False,
        pre_play_content_id="https://radio.example.com/live.mp3",
        decoder_listeners=("media_player.zone_11",),
    )
    assert (
        await coord._async_resume_upstream(
            up_cast_only_z11, "media_player.dec1", paused_ma_entities=[], snapshots=snaps
        )
        is False
    )


@pytest.mark.asyncio
async def test_audit2_finding10_playback_tracking_2clip_cast_position_and_feature_gating(
    hass: HomeAssistant,
) -> None:
    """Finding #10: repeated URL no-cutoff, non-echoing player fast finish, 2-clip shared timeout/type, Cast position advance, MEDIA_ANNOUNCE gating."""
    from datetime import UTC, datetime, timedelta

    from custom_components.myhome.media_player_announce import _snapshot_upstream_playback

    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")

    # 1. Finding #10.5: MEDIA_ANNOUNCE gated on announce-compatible decoder availability
    ent_reg = er.async_get(hass)
    cam_entry = MockConfigEntry(domain="cambridge_audio")
    cam_entry.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cam_uid", config_entry=cam_entry, suggested_object_id="cam_only"
    )
    incompat_pool = DecoderPool(
        hass,
        {"media_player.cam_only": 1},
        stream_incompatible={"media_player.cam_only"},
    )
    runtime.decoder_pool = incompat_pool
    assert not (z11.supported_features & MediaPlayerEntityFeature.MEDIA_ANNOUNCE)
    runtime.decoder_pool = pool
    assert bool(z11.supported_features & MediaPlayerEntityFeature.MEDIA_ANNOUNCE)

    # 2. Finding #10.4: Cast replay_position advances by (utcnow() - media_position_updated_at)
    #    even when raw media_position == 0 (and parses naive ISO strings safely)
    past_naive = (datetime.now(UTC) - timedelta(seconds=30)).replace(tzinfo=None).isoformat()
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {
            "app_id": "CC1AD845",
            "media_content_id": "https://cdn.example.com/podcast.mp3",
            "media_content_type": MediaType.MUSIC,
            "media_position": 0,
            "media_position_updated_at": past_naive,
            "media_duration": 120.0,
            ATTR_SUPPORTED_FEATURES: MediaPlayerEntityFeature.SEEK,
        },
    )
    snap_cast = _snapshot_upstream_playback(
        hass, ["media_player.zone_11"], "media_player.dec1", "media_player.dec1", from_music_assistant=False
    )
    assert snap_cast.replay_seekable is True
    assert snap_cast.replay_position is not None
    assert 25.0 <= snap_cast.replay_position <= 40.0

    # 3. Finding #10.1: repeated URL when was_playing=True & token=None does NOT cut off at start_budget
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {"media_content_id": "http://ha/repeat.mp3"},
    )
    finished_after_budget = False
    orig_wait_for = asyncio.wait_for
    wait_calls = 0

    async def _budget_then_idle_wait_for(aw: Any, timeout: float | None = None) -> Any:
        nonlocal finished_after_budget, wait_calls
        wait_calls += 1
        if wait_calls == 1:
            aw.close()
            raise TimeoutError
        finished_after_budget = True
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
        return await orig_wait_for(aw, timeout=timeout)

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_SWITCH", 0.01),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.asyncio.wait_for", side_effect=_budget_then_idle_wait_for),
    ):
        await coord._async_wait_for_playback(
            "media_player.dec1",
            "media_player.dec1",
            token=None,
            pre_play_content_id="http://ha/repeat.mp3",
            was_playing=True,
            merged_duration=None,
            timeout=5.0,
        )
    assert finished_after_budget is True
    assert wait_calls == 2

    # 4. Finding #10.2: non-echoing player finishes fast on PLAYING -> IDLE without burning 8 s budget
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    async def _non_echo_short_chime() -> None:
        await asyncio.sleep(0)
        hass.states.async_set(
            "media_player.dec1",
            MediaPlayerState.PLAYING,
            {"media_content_id": "opaque_internal_id"},
        )
        await asyncio.sleep(0)
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_IDLE", 5.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
    ):
        drv2 = asyncio.create_task(_non_echo_short_chime())
        t0 = asyncio.get_running_loop().time()
        await coord._async_wait_for_playback(
            "media_player.dec1",
            "media_player.dec1",
            token="NEVER_ECHOED_TOKEN",
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=None,
            timeout=5.0,
        )
        elapsed = asyncio.get_running_loop().time() - t0
        await drv2
    assert elapsed < 1.0

    # 5. Finding #10.3: sequential 2-clip fallback uses MediaType.MUSIC for chime, updates prev_content_id,
    #    and shares a single timeout budget (stopping before clip 2 if clip 1 exhausted timeout)
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    z11._attr_state = MediaPlayerState.OFF
    seen_wait_calls: list[dict[str, Any]] = []
    seen_play_types: list[str] = []

    async def _capture_wait(*_args, **kwargs) -> None:
        seen_wait_calls.append(dict(kwargs))
        await kwargs["start_playback"]()

    async def _capture_svc(domain, service, data=None, **_kwargs) -> None:
        if domain == "media_player" and service == "play_media" and data:
            seen_play_types.append(data["media_content_type"])
            hass.states.async_set(
                "media_player.dec1",
                MediaPlayerState.IDLE,
                {"media_content_id": data["media_content_id"]},
            )

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_merge_audio_stream", AsyncMock(return_value=None)),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_capture_svc),
        patch.object(coord, "_async_wait_for_playback", side_effect=_capture_wait),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="http://ha:8123/local/speech.mp3",
                media_content_type="tts",
                pre_announce_url="http://ha:8123/local/chime.mp3",
                lead_in_ms=500,
                timeout=10.0,
            )
        )
    assert seen_play_types == [MediaType.MUSIC, "tts"]
    assert seen_wait_calls[1]["pre_play_content_id"] == "http://ha:8123/local/chime.mp3"

    # When clip 1 consumes the entire timeout budget, clip 2 is skipped (no 2x timeout!)
    seen_wait_calls.clear()
    fake_clock = [1000.0]

    async def _exhaust_budget(*_args, **kwargs) -> None:
        seen_wait_calls.append(dict(kwargs))
        fake_clock[0] += 0.03

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.async_merge_audio_stream", AsyncMock(return_value=None)),
        patch("custom_components.myhome.media_player_announce.async_process_play_media_url", side_effect=lambda _h, u: u),
        patch("custom_components.myhome.media_player_announce.time.monotonic", side_effect=lambda: fake_clock[0]),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_exhaust_budget),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="http://ha:8123/local/speech.mp3",
                pre_announce_url="http://ha:8123/local/chime.mp3",
                lead_in_ms=500,
                timeout=0.01,
            )
        )
    assert len(seen_wait_calls) == 1


async def test_review_hardening_rename_restore_deleted_hw_and_announcing_guards(
    hass: HomeAssistant,
) -> None:
    """Cover live rename restore/resume, deleted-zone hw restore, announcing transport/REAL_OFF guards, and shielded waiter cancel."""
    from custom_components.myhome.media_player_announce import (
        UpstreamPlaybackSnapshot,
        ZoneAnnouncementSnapshot,
        _BusMutations,
        _is_ma_stream_url,
    )

    gw, runtime, pool, coord = _make_announce_env(
        hass, decoders={"media_player.dec1": 1, "media_player.dec2": 2}
    )
    opts = {"source_1_name": "Dec1", "source_2_name": "Dec2", "source_3_name": "FM Radio"}
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")
    z11._gateway_handler.config_entry.options = opts
    z12._gateway_handler.config_entry.options = opts

    # 1. _routing_frames rejects bool (parity with routing_address)
    assert z11._routing_frames(True) is None  # type: ignore[arg-type]

    # 2. _is_ma_stream_url unwraps IPv4-mapped IPv6 link-local addresses
    hass.config.components.add("music_assistant")
    assert _is_ma_stream_url(hass, "http://[::ffff:169.254.169.254]:8097/announcement/a.mp3") is False

    # 3. Bus REAL_OFF during _announcing clears _announce_hold_state so state reports OFF,
    #    and transport / mute calls during _announcing never hit the borrowed decoder
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: 0xFFFF, "is_volume_muted": False},
    )
    z12._attr_state = MediaPlayerState.ON
    z12._active_decoder = "media_player.dec1"
    z12._announcing = True
    z12._announce_hold_state = MediaPlayerState.PAUSED
    pool.reserve_borrowed_decoder("media_player.dec1")
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ) as mock_svc:
        await z12.async_media_stop()
        await z12.async_media_pause()
        await z12.async_mute_volume(True)
    mock_svc.assert_not_awaited()
    z12.handle_event(OWNSoundEvent("*16*13*12##"))
    assert z12._attr_state == MediaPlayerState.OFF
    assert z12._announce_hold_state is None
    assert z12.state == MediaPlayerState.OFF
    z12._announcing = False
    z12._active_decoder = None
    pool.release_borrowed_decoder("media_player.dec1")

    # 4. Live entity rename mid-announcement restores routing, volume, and power on renamed entity,
    #    and when renamed + externally turned OFF suppresses MA upstream resume
    z11._attr_state = MediaPlayerState.OFF
    z11._attr_volume_level = 0.2
    z11._attr_is_volume_muted = False
    z11._attr_source = "FM Radio"
    z12._attr_state = MediaPlayerState.OFF
    z12._attr_volume_level = 0.3
    z12._attr_is_volume_muted = True
    z12._attr_source = "FM Radio"

    snap11 = ZoneAnnouncementSnapshot(
        entity_id="media_player.zone_11",
        where="11",
        environment="1",
        was_on=False,
        was_parked=False,
        temporarily_silenced=False,
        source_num=3,
        volume_level=0.2,
        is_muted=False,
        active_decoder=None,
        had_pending_off=False,
        source_known=True,
    )
    snap12 = ZoneAnnouncementSnapshot(
        entity_id="media_player.zone_12",
        where="12",
        environment="1",
        was_on=False,
        was_parked=False,
        temporarily_silenced=False,
        source_num=3,
        volume_level=0.3,
        is_muted=True,
        active_decoder=None,
        had_pending_off=False,
        source_known=True,
    )
    # Rename z11 -> living_room and delete z12 mid-announcement (while decoder is borrowed)
    pool.reserve_borrowed_decoder("media_player.dec1")
    z11.entity_id = "media_player.living_room"
    runtime.media_players.pop("media_player.zone_11")
    runtime.media_players["media_player.living_room"] = z11
    await pool.rename_zone("media_player.zone_11", "media_player.living_room")
    runtime.media_players.pop("media_player.zone_12")

    gw.send.reset_mock()
    await coord._async_restore_hardware(
        AnnouncementRequest(
            target_zones=("media_player.zone_11", "media_player.zone_12"),
            media_content_id="http://ha:8123/local/a.mp3",
            volume=0.8,
        ),
        z11,
        [z11, z12],
        {"media_player.zone_11": snap11, "media_player.zone_12": snap12},
        _BusMutations(
            woken_zones={"media_player.zone_11", "media_player.zone_12"},
            volume_changed_zones={"media_player.zone_11", "media_player.zone_12"},
            touched_envs={"1"},
        ),
        decoder_source=1,
        affected_zones={"media_player.zone_11": z11, "media_player.zone_12": z12},
    )
    sent_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*103##" in sent_frames
    assert "*16*3*113##" in sent_frames
    assert "*16*13*11##" in sent_frames
    assert "*16*13*12##" in sent_frames
    assert "*#16*12*#1*0##" in sent_frames
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._attr_volume_level == 0.2

    # Direct _async_restore_hardware call without affected_zones skips missing hw_zone cleanly
    gw.send.reset_mock()
    await coord._async_restore_hardware(
        AnnouncementRequest(
            target_zones=("media_player.zone_12",),
            media_content_id="http://ha:8123/local/a.mp3",
            volume=0.8,
        ),
        z11,
        [z12],
        {"media_player.zone_12": snap12},
        _BusMutations(touched_envs={"1"}, volume_changed_zones={"media_player.zone_12"}),
        decoder_source=1,
    )
    assert gw.send.call_count == 0

    # Renamed zone externally turned OFF suppresses MA upstream resume
    hass.states.async_set("media_player.ma_living", MediaPlayerState.PAUSED)
    coord._externally_turned_off.clear()
    coord.record_external_off("media_player.living_room")
    snap11_on = ZoneAnnouncementSnapshot(
        entity_id="media_player.zone_11",
        where="11",
        environment="1",
        was_on=True,
        was_parked=False,
        temporarily_silenced=False,
        source_num=1,
        volume_level=0.5,
        is_muted=False,
        active_decoder="media_player.dec1",
        had_pending_off=False,
        source_known=True,
    )
    upstream = UpstreamPlaybackSnapshot(
        ma_queue_entities=("media_player.ma_living",),
        decoder_was_playing=True,
        replay_url=None,
        replay_content_type=None,
        replay_position=None,
        replay_seekable=False,
        pre_play_content_id=None,
        ma_queue_zones=(("media_player.ma_living", ("media_player.zone_11",)),),
        decoder_listeners=("media_player.zone_11",),
    )
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ) as mock_resume_svc:
        resumed = await coord._async_resume_upstream(
            upstream,
            "media_player.dec1",
            paused_ma_entities=["media_player.ma_living"],
            snapshots={"media_player.zone_11": snap11_on},
        )
    assert resumed is False
    mock_resume_svc.assert_not_awaited()
    pool.release_borrowed_decoder("media_player.dec1")
    assert pool.resolve_zone_id("media_player.zone_11") == "media_player.zone_11"

    # 5. Announcement #2 cancelled while awaiting asyncio.shield(prior_cleanup) leaves
    #    prior_cleanup running intact for Announcement #3
    cleanup_gate = asyncio.Event()
    cleanup_finished = False

    async def _slow_prior_cleanup() -> None:
        nonlocal cleanup_finished
        try:
            await cleanup_gate.wait()
            cleanup_finished = True
        finally:
            if coord._cleanup_task is asyncio.current_task():
                coord._cleanup_task = None

    prior_task = asyncio.create_task(_slow_prior_cleanup())
    coord._cleanup_task = prior_task
    exec_order: list[str] = []

    async def _record_exec(req: AnnouncementRequest) -> None:
        assert cleanup_finished is True
        exec_order.append(req.media_content_id or "")

    with patch.object(coord, "_async_execute", side_effect=_record_exec):
        t2 = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.living_room",),
                    media_content_id="http://ha/ann2.mp3",
                )
            )
        )
        t3 = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.living_room",),
                    media_content_id="http://ha/ann3.mp3",
                )
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # Cancel Ann2 while it waits on shield(prior_task) — prior_task must stay alive!
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        assert not prior_task.cancelled()
        assert not prior_task.done()
        assert exec_order == []
        # Now let prior_task complete — Ann3 must run cleanly afterward
        cleanup_gate.set()
        await t3
    assert cleanup_finished is True
    assert exec_order == ["http://ha/ann3.mp3"]


@pytest.mark.asyncio
async def test_trusted_ma_hosts_includes_api_local_ip_with_mdns_and_ssl(
    hass: HomeAssistant,
) -> None:
    """HA OS mDNS internal_url and use_ssl=True still trust hass.config.api.local_ip for MA streams."""
    from homeassistant.components.http import ApiConfig

    from custom_components.myhome.media_player_announce import (
        _is_ma_stream_url,
        _trusted_ma_hosts,
    )

    MockConfigEntry(
        domain="music_assistant",
        data={"url": "http://d5369777-music-assistant:8095"},
    ).add_to_hass(hass)

    # 1. HA OS setup: internal_url is an mDNS .local hostname, MA add-on uses Docker hostname,
    #    and MA serves /announcement/ streams from the HA host LAN IP (hass.config.api.local_ip)
    hass.config.internal_url = "http://homeassistant.local:8123"
    hass.config.external_url = None
    hass.config.api = ApiConfig(
        local_ip="192.168.1.50", host="0.0.0.0", port=8123, use_ssl=False
    )

    trusted = _trusted_ma_hosts(hass)
    assert {"homeassistant.local", "192.168.1.50", "d5369777-music-assistant"} <= trusted
    assert _is_ma_stream_url(hass, "http://192.168.1.50:8097/announcement/clip.flac") is True
    assert (
        _is_ma_stream_url(
            hass, "http://d5369777-music-assistant:8097/announcement/clip.flac"
        )
        is True
    )
    assert (
        _is_ma_stream_url(hass, "http://homeassistant.local:8097/announcement/clip.flac")
        is True
    )
    assert (
        await _async_validate_download_url(
            hass,
            "http://192.168.1.50:8097/announcement/clip.flac",
            allow_ma_local=True,
        )
        is True
    )

    # Reject unrelated private LAN IPs, link-local, loopback, and non-/announcement/ paths
    assert _is_ma_stream_url(hass, "http://192.168.1.99:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://10.0.0.99:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://169.254.169.254:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://[fe80::1]:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://127.0.0.1:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://[::1]:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://192.168.1.50:8097/api/secret") is False
    assert (
        _is_ma_stream_url(hass, "http://192.168.1.50:8123/local/announcement/doorbell.mp3")
        is False
    )
    assert (
        _is_ma_stream_url(hass, "http://192.168.1.50:8097/announcement/../api/secret")
        is False
    )

    # 2. use_ssl=True causes get_url(allow_external=False) to omit local_ip (or raise
    #    NoURLAvailableError when internal_url is unset); api.local_ip must still be trusted
    hass.config.internal_url = None
    hass.config.api = ApiConfig(
        local_ip="192.168.1.50", host="0.0.0.0", port=8123, use_ssl=True
    )
    assert _is_ma_stream_url(hass, "http://192.168.1.50:8097/announcement/clip.flac") is True
    assert (
        await _async_validate_download_url(
            hass,
            "http://192.168.1.50:8097/announcement/clip.flac",
            allow_ma_local=True,
        )
        is True
    )
    assert _is_ma_stream_url(hass, "http://192.168.1.99:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://192.168.1.50:8097/api/secret") is False

    hass.config.internal_url = "https://homeassistant.local:8123"
    assert _is_ma_stream_url(hass, "http://192.168.1.50:8097/announcement/clip.flac") is True

    # 3. IPv6 ULA (including non-compressed and scoped forms) and IPv4-mapped IPv6
    #    are canonicalized consistently on both trusted-host and incoming-URL sides
    hass.config.internal_url = "http://homeassistant.local:8123"
    hass.config.api = ApiConfig(
        local_ip="fd00::50%eth0", host="::", port=8123, use_ssl=False
    )
    assert "fd00::50" in _trusted_ma_hosts(hass)
    assert _is_ma_stream_url(hass, "http://[fd00::50]:8097/announcement/clip.flac") is True
    assert (
        _is_ma_stream_url(hass, "http://[fd00:0:0::50]:8097/announcement/clip.flac")
        is True
    )
    assert _is_ma_stream_url(hass, "http://[fd00::99]:8097/announcement/clip.flac") is False

    hass.config.internal_url = "https://[fd00:0:0::51]:8123"
    hass.config.api = ApiConfig(
        local_ip="::ffff:192.168.1.55", host="::", port=8123, use_ssl=True
    )
    assert {"fd00::51", "192.168.1.55"} <= _trusted_ma_hosts(hass)
    assert _is_ma_stream_url(hass, "http://[fd00::51]:8097/announcement/clip.flac") is True
    assert _is_ma_stream_url(hass, "http://192.168.1.55:8097/announcement/clip.flac") is True
    assert (
        _is_ma_stream_url(
            hass, "http://[::ffff:192.168.1.55]:8097/announcement/clip.flac"
        )
        is True
    )

    # 4. Reverse-proxy same-origin MA /announcement/ URL allowed only when
    #    allow_ma_local=True and not a redirect
    hass.config.external_url = "https://ha.example.com"
    assert (
        await _async_validate_download_url(
            hass,
            "https://ha.example.com/announcement/clip.flac",
            allow_ma_local=True,
        )
        is True
    )
    with pytest.raises(_InvalidMediaUrlError):
        await _async_validate_download_url(
            hass,
            "https://ha.example.com/announcement/clip.flac",
            allow_ma_local=False,
        )
    with pytest.raises(_InvalidMediaUrlError):
        await _async_validate_download_url(
            hass,
            "https://ha.example.com/announcement/clip.flac",
            allow_ma_local=True,
            is_redirect=True,
        )
    # Same-origin MA stream redirect into HA /local/ is blocked (allow_hass=False for MA streams)
    with (
        patch(
            "custom_components.myhome.media_player_announce.async_get_clientsession",
            return_value=_fake_aiohttp_session(
                [],
                responses=[
                    (302, {"Location": "https://ha.example.com/local/secret.mp3"}, [])
                ],
            ),
        ),
        pytest.raises(_PrivateHostError, match="Blocked redirect to private or local address"),
    ):
        await _async_download_audio(
            hass,
            "https://ha.example.com/announcement/clip.flac",
            allow_ma_local=True,
        )


@pytest.mark.asyncio
async def test_trusted_ma_hosts_rejects_unsafe_api_local_ip_and_allows_explicit_loopback_entry(
    hass: HomeAssistant,
) -> None:
    """Loopback, link-local, multicast, unspecified, reserved, NAT64, compat-v4, and invalid values are rejected."""
    from homeassistant.components.http import ApiConfig

    from custom_components.myhome.media_player_announce import (
        _is_ma_stream_url,
        _PrivateHostError,
        _trusted_ma_hosts,
    )

    MockConfigEntry(
        domain="music_assistant",
        data={"url": "http://d5369777-music-assistant:8095"},
    ).add_to_hass(hass)
    hass.config.internal_url = None
    hass.config.external_url = None

    for bad_ip in (
        "127.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "169.254.169.254",
        "fe80::1%eth0",
        "::ffff:169.254.169.254",
        "224.0.0.1",
        "ff02::1",
        "0.0.0.0",
        "::",
        "255.255.255.255",
        "240.0.0.1",
        "64:ff9b::169.254.169.254",
        "64:ff9b::127.0.0.1",
        "::169.254.169.254",
        "192.168.1.50%garbage",
        "192.168.1.50.",
        " not-an-ip ",
        "   ",
    ):
        hass.config.api = ApiConfig(
            local_ip=bad_ip, host="0.0.0.0", port=8123, use_ssl=False
        )
        assert _trusted_ma_hosts(hass) == {"d5369777-music-assistant"}, bad_ip

    # Malformed api.local_ip and malformed bracket URLs fail closed without raw ValueError crashes
    hass.config.internal_url = "http://[invalid"
    hass.config.api = ApiConfig(
        local_ip="not-an-ip", host="0.0.0.0", port=8123, use_ssl=False
    )
    assert _trusted_ma_hosts(hass) == {"d5369777-music-assistant"}
    assert _is_ma_stream_url(hass, "http://[invalid/announcement/clip.flac") is False
    with pytest.raises(_InvalidMediaUrlError):
        await _async_validate_download_url(hass, "http://[invalid/clip.mp3")
    with pytest.raises(_PrivateHostError):
        await _async_validate_download_url(hass, "http://192.168.1.99:8097/api/x")
    hass.config.internal_url = None

    hass.config.api = ApiConfig(
        local_ip="127.0.0.1", host="0.0.0.0", port=8123, use_ssl=False
    )
    assert _is_ma_stream_url(hass, "http://127.0.0.1:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://[::1]:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://169.254.169.254:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://224.0.0.1:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://0.0.0.0:8097/announcement/clip.flac") is False
    assert _is_ma_stream_url(hass, "http://255.255.255.255:8097/announcement/clip.flac") is False
    assert (
        _is_ma_stream_url(hass, "http://[64:ff9b::a9fe:a9fe]:8097/announcement/clip.flac")
        is False
    )

    # Unsafe NAT64 / reserved hosts are rejected even if present in an MA entry URL
    MockConfigEntry(
        domain="music_assistant",
        data={"url": "http://[64:ff9b::a9fe:a9fe]:8095"},
    ).add_to_hass(hass)
    MockConfigEntry(
        domain="music_assistant",
        data={"url": "http://255.255.255.255:8095"},
    ).add_to_hass(hass)
    assert (
        _is_ma_stream_url(hass, "http://[64:ff9b::a9fe:a9fe]:8097/announcement/clip.flac")
        is False
    )
    assert _is_ma_stream_url(hass, "http://255.255.255.255:8097/announcement/clip.flac") is False

    # Loopback IS accepted (with canonicalization) when explicitly configured in the MA entry URL
    MockConfigEntry(
        domain="music_assistant",
        data={"url": "http://127.0.0.1:8095"},
    ).add_to_hass(hass)
    MockConfigEntry(
        domain="music_assistant",
        data={"url": "http://[0:0:0:0:0:0:0:1]:8095"},
    ).add_to_hass(hass)
    assert _is_ma_stream_url(hass, "http://127.0.0.1:8097/announcement/clip.flac") is True
    assert _is_ma_stream_url(hass, "http://[::1]:8097/announcement/clip.flac") is True
    assert _is_ma_stream_url(hass, "http://127.0.0.1:8097/api/secret") is False


@pytest.mark.asyncio
async def test_audit3_announcing_guards_block_concurrent_play_turn_on_select_stop_volume_park(
    hass: HomeAssistant,
) -> None:
    """PR #1079 HIGH #1: concurrent play_media, media_play, turn_on, select_source, stop, volume, park respect _announcing."""
    gw, runtime, pool, coord = _make_announce_env(
        hass,
        decoders={"media_player.dec1": 1, "media_player.dec2": 2},
    )
    pool._pre_gain_map["media_player.dec1"] = 10
    opts = {
        "source_1_name": "Dec1",
        "source_2_name": "Dec2",
        "source_3_name": "FM Radio",
        "env_1_default_source": 3,
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    for z in (z11, z12, z21):
        z.platform.config_entry.options = opts

    # 1. Two-decoder setup: zone_11 (Env 1, OFF) announces via borrowed dec1; dec2 is idle.
    #    Concurrent non-announce play_media, media_play, turn_on, select_source on z11 & co-env z12
    #    must all be no-ops without claiming dec2, waking amps, or routing Env 1 away.
    z11._attr_state = MediaPlayerState.OFF
    z12._attr_state = MediaPlayerState.OFF
    z11._attr_source = "FM Radio"
    z12._attr_source = "FM Radio"
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    concurrent_calls: list[tuple[str, str, Any]] = []

    async def _during_announcement(*_args, **_kwargs) -> None:
        assert z11._announcing is True
        assert z12._announcing is True
        gw.send.reset_mock()
        with patch(
            "homeassistant.core.ServiceRegistry.async_call",
            new_callable=AsyncMock,
            side_effect=lambda d, s, data=None, **_kw: concurrent_calls.append((d, s, data)),
        ):
            await z11.async_play_media(MediaType.MUSIC, "http://stream.example.com/1.mp3")
            await z12.async_play_media(MediaType.MUSIC, "http://stream.example.com/2.mp3")
            await z11.async_media_play()
            await z12.async_media_play()
            await z12.async_turn_on()
            await z11.async_select_source("FM Radio")
            await z12.async_select_source("FM Radio")
        # None of those calls may claim dec2, forward to dec2, or emit any bus frames!
        assert pool.get_decoder_owner("media_player.dec2") is None
        assert z11._active_decoder is None
        assert z12._active_decoder is None
        assert z12._attr_state == MediaPlayerState.OFF
        assert z12._selected_source_while_off is None
        assert gw.send.call_count == 0
        assert concurrent_calls == []

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_during_announcement),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/doorbell.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.get_decoder_owner("media_player.dec2") is None
    assert z11._attr_state == MediaPlayerState.OFF
    assert z12._attr_state == MediaPlayerState.OFF

    # 2. Parked group + active member: _wake_pending, async_media_stop on member,
    #    async_set_volume_level / unmute decoder feed volume, and _async_park_group all respect _announcing
    await pool.claim("media_player.zone_11", preferred_source=1, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    z11._active_decoder = "media_player.dec1"
    z11._parked = True
    z21._parked = True
    z11._attr_state = MediaPlayerState.OFF
    z21._attr_state = MediaPlayerState.OFF
    z11._announcing = True
    z21._announcing = True
    z11._attr_is_volume_muted = True
    z11._pre_mute_volume = 0.5
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: 0xFFFF, "volume_level": 0.4, "is_volume_muted": False},
    )

    gw.send.reset_mock()
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ) as mock_svc:
        await z11.async_play_media(MediaType.MUSIC, "http://stream.example.com/parked.mp3")
        assert z11._wake_pending is False
        assert z21._wake_pending is False
        await z11.async_media_play()
        await z11.async_turn_on()
        await z21.async_media_stop()
        assert "media_player.zone_21" not in coord._externally_turned_off
        await z11._async_park_group()
        assert gw.send.call_count == 0
        # Room volume/unmute sends room amp volume frame only; never hits borrowed decoder!
        await z11.async_set_volume_level(0.5)
        await z11.async_mute_volume(False)
    mock_svc.assert_not_awaited()
    assert z11._parked is True
    assert z21._parked is True

    z11._announcing = False
    z21._announcing = False
    z11._parked = False
    z21._parked = False
    z11._active_decoder = None
    await pool.release("media_player.zone_11")

    # 3. Announcement starts while async_play_media is blocked waiting on _teardown_lock:
    #    re-checking _announcing inside _teardown_lock prevents waking/claiming after lock release
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    gw.send.reset_mock()
    async with z11._teardown_lock:
        play_task = asyncio.create_task(
            z11.async_play_media(MediaType.MUSIC, "http://stream.example.com/queued.mp3")
        )
        await asyncio.sleep(0)
        z11._announcing = True
    await play_task
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert pool.get_decoder_owner("media_player.dec2") is None
    assert z11._active_decoder is None
    assert gw.send.call_count == 0
    z11._announcing = False


@pytest.mark.asyncio
async def test_audit3_rename_reuse_after_announce_and_readd_pop_never_poisons_future_runs(
    hass: HomeAssistant,
) -> None:
    """PR #1079 HIGH #2: _renamed_zones clears after borrow release and async_added_to_hass pops reused IDs."""
    ent_reg = er.async_get(hass)
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {"source_1_name": "Dec1", "source_2_name": "Dec2", "source_3_name": "FM Radio"}
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.audio_zone_11")
    z11.platform.config_entry.options = opts
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Dec2"
    z11._attr_volume_level = 0.4
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    assert await pool.claim("media_player.audio_zone_11", preferred_source=2, environment="1") == (
        "media_player.dec1",
        2,
    )
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"

    # Register MA shadow player so _async_resume_upstream checks ext_off_resolved after borrow release
    ma_entry = ent_reg.async_get_or_create(
        "media_player",
        "music_assistant",
        "media_player.audio_zone_11",
        suggested_object_id="ma_zone_11",
    )
    hass.states.async_set(ma_entry.entity_id, MediaPlayerState.PLAYING)

    # Announcement #1: transitive rename audio_zone_11 -> mid -> kitchen + external OFF mid-announcement
    async def _rename_chain_and_off(*_args, **_kwargs) -> None:
        runtime.media_players.pop("media_player.audio_zone_11", None)
        z11.entity_id = "media_player.zone_mid"
        runtime.media_players["media_player.zone_mid"] = z11
        await pool.rename_zone("media_player.audio_zone_11", "media_player.zone_mid")

        runtime.media_players.pop("media_player.zone_mid", None)
        z11.entity_id = "media_player.kitchen"
        runtime.media_players["media_player.kitchen"] = z11
        await pool.rename_zone("media_player.zone_mid", "media_player.kitchen")

        # Turn off renamed kitchen zone externally while announcing
        await z11.async_turn_off()

    resume_calls: list[tuple[str, str, Any]] = []

    async def _track_svc(domain: str, service: str, data: Any = None, **_kw: Any) -> None:
        if domain == "media_player" and service == "media_pause":
            hass.states.async_set(ma_entry.entity_id, MediaPlayerState.PAUSED)
        if domain == "media_player" and service == "media_play":
            resume_calls.append((domain, service, data))

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_track_svc),
        patch.object(coord, "_async_wait_for_playback", side_effect=_rename_chain_and_off),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.audio_zone_11",),
                media_content_id="https://cdn.example.com/a1.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    # Renamed entity cleanup succeeded, MA resume was suppressed even after borrow release,
    # and _renamed_zones was cleared on borrow release!
    assert z11._announcing is False
    assert resume_calls == []
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert pool.resolve_zone_id("media_player.audio_zone_11") == "media_player.audio_zone_11"

    # Now delete kitchen and reuse media_player.audio_zone_11 on a new amp entity
    runtime.media_players.pop("media_player.kitchen", None)
    new_z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.audio_zone_11")
    new_z11.platform.config_entry.options = opts
    new_z11._gateway_handler.profile_supports_who = MagicMock(return_value=True)
    new_z11._attr_state = MediaPlayerState.OFF
    new_z11._attr_source = "FM Radio"
    new_z11._attr_volume_level = 0.25

    # Also verify async_added_to_hass pops self.entity_id from _renamed_zones even while borrowed
    pool.reserve_borrowed_decoder("media_player.dec1")
    await pool.rename_zone("media_player.audio_zone_11", "media_player.ghost_kitchen")
    assert pool.resolve_zone_id("media_player.audio_zone_11") == "media_player.ghost_kitchen"
    await new_z11.async_added_to_hass()
    assert pool.resolve_zone_id("media_player.audio_zone_11") == "media_player.audio_zone_11"
    pool.release_borrowed_decoder("media_player.dec1")

    # Announcement #2 on reused media_player.audio_zone_11 restores new_z11 cleanly (no redirect!)
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    gw.send.reset_mock()
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.audio_zone_11",),
                media_content_id="https://cdn.example.com/a2.mp3",
                volume=0.8,
                lead_in_ms=0,
                restore=True,
            )
        )
    assert new_z11._attr_state == MediaPlayerState.OFF
    assert new_z11._attr_source == "FM Radio"
    assert new_z11._attr_volume_level == 0.25
    assert new_z11._announcing is False
    new_z11._untrack_decoders()


@pytest.mark.asyncio
async def test_audit3_pause_fallback_stop_and_external_pause_lockout_semantics(
    hass: HomeAssistant,
) -> None:
    """PR #1079 MEDIUM #3: pause-fallback stop stamps _released_at unless already externally paused."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z11._attr_state = MediaPlayerState.OFF
    z21._attr_state = MediaPlayerState.OFF

    # Decoder lacks STOP and only supports PAUSE (like cambridge_audio)
    pause_only_attrs = {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)}
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE, pause_only_attrs)

    async def _play_then_pause_on_stop(
        domain: str, service: str, data: Any = None, **_kw: Any
    ) -> None:
        if domain == "media_player" and service == "media_pause":
            hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED, pause_only_attrs)

    async def _sim_playing(*_args: Any, **_kwargs: Any) -> None:
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, pause_only_attrs)

    # 1. Unowned IDLE decoder paused by _async_stop_decoder fallback must NOT lock out claim()
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_play_then_pause_on_stop),
        patch.object(coord, "_async_wait_for_playback", side_effect=_sim_playing),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/p1.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    dec_st = hass.states.get("media_player.dec1")
    assert dec_st is not None and dec_st.state == MediaPlayerState.PAUSED
    assert await pool.claim("media_player.zone_21", environment="2") == ("media_player.dec1", 2)
    await pool.release("media_player.zone_21")

    # 2. Unowned decoder ALREADY externally PAUSED before announcement preserves external lockout
    future_now = dt_util.utcnow() + timedelta(seconds=10)
    with patch("custom_components.myhome.decoder_pool.dt_util.utcnow", return_value=future_now):
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, pause_only_attrs)
        hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED, pause_only_attrs)
        assert pool.is_externally_paused("media_player.dec1") is True

        with (
            patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
            patch(
                "custom_components.myhome.media_player_announce.async_process_play_media_url",
                side_effect=lambda _h, u: u,
            ),
            patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_play_then_pause_on_stop),
            patch.object(coord, "_async_wait_for_playback", side_effect=_sim_playing),
        ):
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/p2.mp3",
                    lead_in_ms=0,
                    restore=True,
                )
            )
        # Still externally paused -> claim refuses takeover
        assert await pool.claim("media_player.zone_21", environment="2") is None

    # 3. Owned decoder whose sole owner is deleted mid-announcement + pause-fallback stop -> immediately claimable
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE, pause_only_attrs)
    assert await pool.claim("media_player.zone_11", environment="1") == ("media_player.dec1", 2)
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON

    async def _play_and_delete_owner(*_args: Any, **_kwargs: Any) -> None:
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, pause_only_attrs)
        runtime.media_players.pop("media_player.zone_11", None)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_play_then_pause_on_stop),
        patch.object(coord, "_async_wait_for_playback", side_effect=_play_and_delete_owner),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/p3.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert pool.get_decoder_owner("media_player.dec1") is None
    dec_st2 = hass.states.get("media_player.dec1")
    assert dec_st2 is not None and dec_st2.state == MediaPlayerState.PAUSED
    assert await pool.claim("media_player.zone_21", environment="2") == ("media_player.dec1", 2)
    await pool.release("media_player.zone_21")

    # 4. Secondary pause-only decoder (released_dec != decoder_id) stopped after pool.release()
    #    during detach (restore=False on silenced co-env owner) must stamp _released_at AFTER stop
    #    so advancing utcnow() across stop does not lock out claim() for 300 s.
    gw2, runtime2, pool2, coord2 = _make_announce_env(
        hass, decoders={"media_player.dec_main": 1, "media_player.dec_sec": 2}
    )
    opts2 = {"source_1_name": "Main", "source_2_name": "Secondary"}
    za = _create_test_zone(hass, gw2, runtime2, "11", "media_player.zone_11_sec")
    zb = _create_test_zone(hass, gw2, runtime2, "12", "media_player.zone_12_sec")
    zc = _create_test_zone(hass, gw2, runtime2, "31", "media_player.zone_31_sec")
    for z in (za, zb, zc):
        z.platform.config_entry.options = opts2
    za._attr_state = MediaPlayerState.OFF
    zb._attr_state = MediaPlayerState.ON
    zb._attr_source = "Secondary"
    hass.states.async_set("media_player.dec_main", MediaPlayerState.IDLE, pause_only_attrs)
    hass.states.async_set("media_player.dec_sec", MediaPlayerState.IDLE, pause_only_attrs)
    assert await pool2.claim("media_player.zone_12_sec", preferred_source=2, environment="1") == (
        "media_player.dec_sec",
        2,
    )
    zb._active_decoder = "media_player.dec_sec"
    hass.states.async_set("media_player.dec_sec", MediaPlayerState.PLAYING, pause_only_attrs)

    base_t = dt_util.utcnow()
    clock = [base_t]

    def _now() -> Any:
        return clock[0]

    async def _pause_sec_with_later_ts(
        domain: str, service: str, data: Any = None, **_kw: Any
    ) -> None:
        if domain == "media_player" and service == "media_pause" and data:
            ent_id = data.get("entity_id")
            if ent_id == "media_player.dec_sec":
                # Advance clock strictly past pool.release()'s T1 before state changes to PAUSED
                clock[0] = base_t + timedelta(seconds=2)
                hass.states.async_set(ent_id, MediaPlayerState.PAUSED, pause_only_attrs)

    with (
        patch("homeassistant.util.dt.utcnow", side_effect=_now),
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_pause_sec_with_later_ts),
        patch.object(coord2, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord2.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11_sec",),
                media_content_id="https://cdn.example.com/p4.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )
        assert pool2.get_decoder_owner("media_player.dec_sec") is None
        sec_st = hass.states.get("media_player.dec_sec")
        assert sec_st is not None and sec_st.state == MediaPlayerState.PAUSED
        assert await pool2.claim("media_player.zone_31_sec", preferred_source=2, environment="3") == (
            "media_player.dec_sec",
            2,
        )
        await pool2.release("media_player.zone_31_sec")
    for z in (za, zb, zc):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_audit3_normalize_ma_host_rejects_localhost_when_loopback_disallowed(
    hass: HomeAssistant,
) -> None:
    """PR #1079 LOW #4: _normalize_ma_host rejects localhost / *.localhost when allow_loopback=False."""
    from custom_components.myhome.media_player_announce import (
        _normalize_ma_host,
        _trusted_ma_hosts,
    )

    for raw in ("localhost", "LOCALHOST", "localhost.", "ha.localhost", "Sub.LocalHost."):
        assert _normalize_ma_host(raw, allow_loopback=False) is None
        assert _normalize_ma_host(raw, ip_only=True, allow_loopback=True) is None
    assert _normalize_ma_host("localhost", allow_loopback=True) == "localhost"
    assert _normalize_ma_host("LOCALHOST.", allow_loopback=True) == "localhost"
    assert _normalize_ma_host("Sub.LocalHost.", allow_loopback=True) == "sub.localhost"
    assert _normalize_ma_host("mylocalhost", allow_loopback=False) == "mylocalhost"

    # get_url(allow_external=False) returning localhost must NOT trust localhost implicitly
    hass.config.internal_url = None
    hass.config.external_url = None
    with patch(
        "custom_components.myhome.media_player_announce.get_url",
        return_value="http://localhost:8123",
    ):
        assert "localhost" not in _trusted_ma_hosts(hass)
    with patch(
        "custom_components.myhome.media_player_announce.get_url",
        return_value="http://ha.localhost.:8123",
    ):
        assert "ha.localhost" not in _trusted_ma_hosts(hass)

    # Explicit MA entry URL using localhost IS trusted (allow_loopback=True)
    MockConfigEntry(
        domain="music_assistant",
        data={"url": "http://localhost:8095"},
    ).add_to_hass(hass)
    assert "localhost" in _trusted_ma_hosts(hass)


@pytest.mark.asyncio
async def test_round3_announcing_rechecked_inside_teardown_lock(
    hass: HomeAssistant,
) -> None:
    """PR #1079 Round-3 HIGH #1: _announcing is re-checked after acquiring _teardown_lock."""
    gw, runtime, pool, coord = _make_announce_env(
        hass, decoders={"media_player.dec1": 1, "media_player.dec2": 2}
    )
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z31 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    await pool.claim("media_player.zone_11", preferred_source=1, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON

    # (a) _async_handle_turn_off suspended on _teardown_lock when announcement starts:
    #     must run announcing external-off path, NOT stop borrowed decoder, and reset _turning_off.
    stop_spy = AsyncMock()
    gw.send.reset_mock()
    with patch.object(z11, "_async_stop_decoder", stop_spy):
        async with z11._teardown_lock:
            off_task = asyncio.create_task(z11.async_turn_off())
            await asyncio.sleep(0)
            assert z11._turning_off is True
            z11._announcing = True
            z11._announce_hold_state = MediaPlayerState.PAUSED
        await off_task
    assert z11._turning_off is False
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._announce_hold_state is None
    assert "media_player.zone_11" in coord._externally_turned_off
    assert stop_spy.await_count == 0
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_11"
    assert [str(c.args[0]) for c in gw.send.call_args_list] == ["*16*13*11##"]
    z11._announcing = False
    z11._attr_state = MediaPlayerState.ON
    coord._externally_turned_off.clear()

    # (b) _async_park_group suspended on _teardown_lock when announcement starts:
    #     must wait without pre-setting _turning_off and return without parking or sending turn_off.
    gw.send.reset_mock()
    async with z11._teardown_lock:
        park_task = asyncio.create_task(z11._async_park_group())
        await asyncio.sleep(0)
        assert not park_task.done()
        assert z11._turning_off is False
        z11._announcing = True
    await park_task
    assert z11._turning_off is False
    assert z11._parked is False
    assert z21._parked is False
    assert gw.send.call_count == 0
    z11._announcing = False

    # (c) _async_hand_over_leadership suspended on _teardown_lock when announcement starts:
    #     must return inside _async_hand_over_leadership_locked without transferring or turning off.
    gw.send.reset_mock()
    async with z11._teardown_lock:
        handover_task = asyncio.create_task(
            z11._async_hand_over_leadership(pool, ["media_player.zone_21"])
        )
        await asyncio.sleep(0)
        assert z11._turning_off is True
        z11._announcing = True
    await handover_task
    assert z11._turning_off is False
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_11"
    assert gw.send.call_count == 0
    z11._announcing = False

    # (d) async_join_players suspended on _teardown_lock stack when announcement starts on self
    #     or on a joining member: must return without mutating pool or waking members.
    await pool.release("media_player.zone_11")
    z11._active_decoder = None
    gw.send.reset_mock()
    async with z11._teardown_lock:
        join_task = asyncio.create_task(z11.async_join_players(["media_player.zone_31"]))
        await asyncio.sleep(0)
        z11._announcing = True
    await join_task
    assert pool.get_members("media_player.zone_11") == []
    assert z31._attr_state == MediaPlayerState.OFF
    assert gw.send.call_count == 0
    z11._announcing = False

    async with z31._teardown_lock:
        join_member_task = asyncio.create_task(z11.async_join_players(["media_player.zone_31"]))
        await asyncio.sleep(0)
        z31._announcing = True
    await join_member_task
    assert pool.get_members("media_player.zone_11") == []
    assert z31._attr_state == MediaPlayerState.OFF
    assert gw.send.call_count == 0
    z31._announcing = False


@pytest.mark.asyncio
async def test_round3_detached_and_ext_off_parked_zones_clear_parked_state(
    hass: HomeAssistant,
) -> None:
    """PR #1079 Round-3 MEDIUM #2: externally turned-off and detached parked zones clear _parked -> OFF."""
    gw, runtime, pool, coord = _make_announce_env(
        hass, decoders={"media_player.dec1": 1, "media_player.dec2": 2}
    )
    opts = {"source_1_name": "Dec1", "source_2_name": "Dec2"}
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    for z in (z11, z12, z21):
        z.platform.config_entry.options = opts

    # (a) restore=True + external turn-off of parked group leader z11:
    #     z11 must NOT be left with _parked=True (ghost IDLE), while surviving parked member z21 stays parked.
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=1, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.OFF
    z21._attr_state = MediaPlayerState.OFF
    z11._parked = True
    z21._parked = True

    async def _ext_turn_off_z11(*_args: Any, **_kwargs: Any) -> None:
        await z11.async_turn_off()

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_ext_turn_off_z11),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/park_ext_off.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert z11._parked is False
    assert z11._wake_pending is False
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11.state == MediaPlayerState.OFF
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_21"
    assert z21._parked is True
    assert z21.state == MediaPlayerState.IDLE
    await pool.release("media_player.zone_21")
    z21._parked = False

    # (b) restore=False + parked co-env zone z12 on dec2 detached via rerouted_other_dec_resolved:
    #     z12 must clear _parked and _wake_pending so it reports OFF instead of ghost IDLE.
    await pool.claim("media_player.zone_12", preferred_source=2, environment="1")
    z12._active_decoder = "media_player.dec2"
    z12._attr_state = MediaPlayerState.OFF
    z12._attr_source = "Dec2"
    z12._parked = True
    z12._wake_pending = True
    z11._attr_state = MediaPlayerState.OFF
    z11._attr_source = "Dec2"

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/park_norestore.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )
    assert pool.get_decoder_owner("media_player.dec2") is None
    assert z12._active_decoder is None
    assert z12._parked is False
    assert z12._wake_pending is False
    assert z12.state == MediaPlayerState.OFF
    for z in (z11, z12, z21):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_round3_live_rename_before_prepare_bus_avoids_keyerror_and_silences_renamed_zone(
    hass: HomeAssistant,
) -> None:
    """PR #1079 Round-3 MEDIUM #3: live rename between snapshot and _async_prepare_bus works cleanly."""
    gw, runtime, pool, coord = _make_announce_env(hass, decoders={"media_player.dec1": 1})
    opts = {"source_1_name": "Dec1", "source_3_name": "FM Radio"}
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    for z in (z11, z12, z21):
        z.platform.config_entry.options = opts

    # z11 (Env 1, OFF, target), z12 (Env 1, ON, co-env FM Radio), z21 (Env 2, ON, owning playing dec1 -> silenced)
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    await pool.claim("media_player.zone_21", preferred_source=1, environment="2")
    z21._active_decoder = "media_player.dec1"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Dec1"
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    z11._attr_state = MediaPlayerState.OFF
    z11._attr_source = "FM Radio"
    z11._attr_volume_level = 0.2
    z12._attr_state = MediaPlayerState.ON
    z12._attr_source = "FM Radio"

    renamed_before_prepare = False
    observed_mid_prepare: dict[str, Any] = {}

    async def _rename_during_pre_prepare_stop(
        domain: str, service: str, data: Any = None, **_kw: Any
    ) -> None:
        nonlocal renamed_before_prepare
        if domain == "media_player" and service == "media_stop" and not renamed_before_prepare:
            renamed_before_prepare = True
            # Rename target z11, co-env z12, AND temporarily_silenced z21 BEFORE _async_prepare_bus!
            for old_id, new_id, zone in (
                ("media_player.zone_11", "media_player.kitchen_new", z11),
                ("media_player.zone_12", "media_player.dining_new", z12),
                ("media_player.zone_21", "media_player.lounge_new", z21),
            ):
                runtime.media_players.pop(old_id, None)
                zone.entity_id = new_id
                runtime.media_players[new_id] = zone
                await pool.rename_zone(old_id, new_id)
            hass.states.async_set(
                "media_player.dec1",
                MediaPlayerState.IDLE,
                {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
            )

    async def _observe_after_prepare(*_args: Any, **_kwargs: Any) -> None:
        observed_mid_prepare["frames"] = [str(c.args[0]) for c in gw.send.call_args_list]
        observed_mid_prepare["z12_source"] = z12._attr_source
        observed_mid_prepare["z11_vol"] = z11._attr_volume_level

    gw.send.reset_mock()
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch(
            "homeassistant.core.ServiceRegistry.async_call",
            side_effect=_rename_during_pre_prepare_stop,
        ),
        patch.object(coord, "_async_wait_for_playback", side_effect=_observe_after_prepare),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/pre_prepare_rename.mp3",
                volume=0.8,
                lead_in_ms=0,
                restore=True,
            )
        )

    assert renamed_before_prepare is True
    # Prepare silenced renamed z21 (where 21), woke renamed z11 (where 11), routed Env 1 to Dec1,
    # updated renamed co-env z12 source label, and applied volume 0.8 -> hw 25!
    prep_frames = observed_mid_prepare["frames"]
    assert "*16*13*21##" in prep_frames
    assert "*16*3*11##" in prep_frames
    assert "*16*3*111##" in prep_frames
    assert "*#16*11*#1*25##" in prep_frames
    assert observed_mid_prepare["z12_source"] == "Dec1"

    # Restore turned renamed z11 back OFF, restored original volume 0.2 (hw 6) and FM Radio,
    # woke renamed z21 back ON, and kept pool ownership on lounge_new!
    all_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*113##" in all_frames
    assert "*#16*11*#1*6##" in all_frames
    assert "*16*3*21##" in all_frames
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._attr_source == "FM Radio"
    assert z11._attr_volume_level == 0.2
    assert z12._attr_source == "FM Radio"
    assert z21._attr_state == MediaPlayerState.ON
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.lounge_new"
    assert all(not z._announcing for z in (z11, z12, z21))
    for z in (z11, z12, z21):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_stray_silent_on_and_pending_off_rooms_silenced_and_never_resurrected(
    hass: HomeAssistant,
) -> None:
    """Stray ON and pending-off rooms on decoder_source are silenced before audio and stay OFF."""
    gw, runtime, pool, coord = _make_announce_env(
        hass, decoders={"media_player.dec1": 2, "media_player.dec2": 3}
    )
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_NAME.format(3): "OtherStreamer",
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # OFF target
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")  # Stray ON on S2 (non-target)
    z23 = _create_test_zone(hass, gw, runtime, "23", "media_player.zone_23")  # Pending-off ON on S2 (non-target)
    z35 = _create_test_zone(hass, gw, runtime, "35", "media_player.zone_35")  # Stray ON on S2 (TARGET!)
    z41 = _create_test_zone(hass, gw, runtime, "41", "media_player.zone_41")  # ON on Radio S1 (untouched)
    z51 = _create_test_zone(hass, gw, runtime, "51", "media_player.zone_51")  # Active dec2 S3 (untouched)
    for z in (z11, z22, z23, z35, z41, z51):
        z.platform.config_entry.options = opts

    z11._attr_state = MediaPlayerState.OFF
    z11._attr_volume_level = 6 / 31.0

    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"
    z22._attr_volume_level = 10 / 31.0

    z23._attr_state = MediaPlayerState.ON
    z23._attr_source = "Cambridge"
    pending_task = asyncio.create_task(asyncio.Event().wait())
    z23._pending_off_task = pending_task

    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    z35._attr_volume_level = 8 / 31.0

    z41._attr_state = MediaPlayerState.ON
    z41._attr_source = "Radio"

    z51._attr_state = MediaPlayerState.ON
    z51._attr_source = "OtherStreamer"

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_51", preferred_source=3, environment="5")
    z51._active_decoder = "media_player.dec2"
    hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)

    mid_snapshot: dict[str, Any] = {}

    async def _observe_play(*_args: Any, **_kwargs: Any) -> None:
        mid_snapshot["frames_before_play"] = [str(c.args[0]) for c in gw.send.call_args_list]
        mid_snapshot["z22_announcing"] = z22._announcing
        mid_snapshot["z22_hold"] = z22._announce_hold_state
        mid_snapshot["z23_announcing"] = z23._announcing
        mid_snapshot["z41_announcing"] = z41._announcing
        mid_snapshot["z51_announcing"] = z51._announcing

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_observe_play),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_35"),
                media_content_id="https://cdn.example.com/stray.mp3",
                volume=0.75,
                lead_in_ms=0,
                restore=True,
            )
        )

    assert pending_task.cancelled()
    # Both stray z22 and pending-off z23 were silenced BEFORE playback started!
    assert "*16*13*22##" in mid_snapshot["frames_before_play"]
    assert "*16*13*23##" in mid_snapshot["frames_before_play"]
    assert mid_snapshot["z22_announcing"] is True
    assert mid_snapshot["z22_hold"] is None  # stray silent does NOT pretend PAUSED
    assert mid_snapshot["z23_announcing"] is True
    assert mid_snapshot["z41_announcing"] is False
    assert mid_snapshot["z51_announcing"] is False

    all_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    # Neither z22 nor z23 was ever woken back ON, and z23 got only ONE turn_off!
    assert "*16*3*22##" not in all_frames
    assert "*16*3*23##" not in all_frames
    assert all_frames.count("*16*13*23##") == 1
    assert z22._attr_state == MediaPlayerState.OFF
    assert z23._attr_state == MediaPlayerState.OFF

    # Targeted stray silent z35 skipped wake, restored original volume 8 BEFORE turn_off, and ended OFF!
    assert "*16*3*35##" not in all_frames
    assert all_frames.index("*#16*35*#1*8##") < all_frames.index("*16*13*35##")
    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._attr_volume_level == pytest.approx(8 / 31.0)

    # Radio z41 and other-decoder z51 were completely untouched!
    assert "*16*13*41##" not in all_frames
    assert "*16*13*51##" not in all_frames
    assert z41._attr_state == MediaPlayerState.ON
    assert z51._attr_state == MediaPlayerState.ON
    for z in (z11, z22, z23, z35, z41, z51):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_paused_unparked_group_silenced_and_parked_without_waking_back_on(
    hass: HomeAssistant,
) -> None:
    """A paused-unparked (<60s) group is never woken back ON into silence; it parks cleanly."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {CONF_SOURCE_NAME.format(2): "Cambridge"}
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")  # OFF target
    z35 = _create_test_zone(hass, gw, runtime, "35", "media_player.zone_35")  # Paused leader
    z36 = _create_test_zone(hass, gw, runtime, "36", "media_player.zone_36")  # Paused member
    for z in (z22, z35, z36):
        z.platform.config_entry.options = opts

    z22._attr_state = MediaPlayerState.OFF
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    z35._attr_volume_level = 9 / 31.0
    z36._attr_state = MediaPlayerState.ON
    z36._attr_source = "Cambridge"
    z36._attr_volume_level = 11 / 31.0

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_35", preferred_source=2, environment="3")
    await pool.add_member("media_player.zone_35", "media_player.zone_36", environment="3")
    z35._active_decoder = "media_player.dec1"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)

    # Announce to z22 (non-member) + z35 (targeted member of paused group), z36 non-targeted
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_22", "media_player.zone_35"),
                media_content_id="https://cdn.example.com/paused_grp.mp3",
                volume=0.75,
                lead_in_ms=0,
                restore=True,
            )
        )

    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    # Non-targeted z36 silenced before audio and NEVER woken back ON!
    assert "*16*13*36##" in sent
    assert "*16*3*36##" not in sent
    # Targeted paused z35 restored original vol 9 BEFORE turn_off, and ended parked OFF!
    assert sent.index("*#16*35*#1*9##") < sent.index("*16*13*35##")
    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._parked is True
    assert z36._attr_state == MediaPlayerState.OFF
    assert z36._parked is True
    # Group membership intact so MA sync_group never dissolves!
    assert pool.get_members("media_player.zone_35") == ["media_player.zone_36"]
    assert z35.state == MediaPlayerState.PAUSED
    assert z36.state == MediaPlayerState.PAUSED
    for z in (z22, z35, z36):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_restore_strict_ordering_volume_off_routing_wake_and_route_failure_clears_confirmed(
    hass: HomeAssistant,
) -> None:
    """Restore executes strictly Volume -> OFF -> Matrix Routing -> Wake Silenced."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # ON Radio S1 target
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")  # OFF Radio S1 target
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # Active stream silenced
    for z in (z11, z12, z21):
        z.platform.config_entry.options = opts

    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "Radio"
    z11._confirmed_hw_source = 1
    z11._attr_volume_level = 6 / 31.0

    z12._attr_state = MediaPlayerState.OFF
    z12._attr_source = "Radio"
    z12._confirmed_hw_source = 1
    z12._attr_volume_level = 8 / 31.0

    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    z21._confirmed_hw_source = 2
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_21", preferred_source=2, environment="2")
    z21._active_decoder = "media_player.dec1"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    prep_len = [0]

    async def _mark_prep_end(*_args: Any, **_kwargs: Any) -> None:
        prep_len[0] = len(gw.send.call_args_list)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_mark_prep_end),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_12"),
                media_content_id="https://cdn.example.com/order.mp3",
                volume=0.75,
                lead_in_ms=0,
                restore=True,
            )
        )

    restore_frames = [str(c.args[0]) for c in gw.send.call_args_list[prep_len[0] :]]
    idx_vol_11 = restore_frames.index("*#16*11*#1*6##")
    idx_vol_12 = restore_frames.index("*#16*12*#1*8##")
    idx_off_12 = restore_frames.index("*16*13*12##")
    idx_route_11 = restore_frames.index("*16*3*111##")
    idx_wake_21 = restore_frames.index("*16*3*21##")
    # Strict silent-first order: Volumes -> Power OFF -> Matrix Routing -> Wake Silenced!
    assert idx_vol_11 < idx_off_12
    assert idx_vol_12 < idx_off_12
    assert idx_off_12 < idx_route_11
    assert idx_route_11 < idx_wake_21
    assert z11._confirmed_hw_source == 1
    assert z12._confirmed_hw_source is None  # turned OFF in Phase 2 before Phase 3 routing!

    # Also verify a failed restore route clears _confirmed_hw_source to None
    nack_gw, nack_rt, _nack_pool, nack_coord = _make_announce_env(
        hass,
        future_factory=lambda cmd: _done_future(nack=(str(cmd) == "*16*3*111##")),
    )
    zn = _create_test_zone(hass, nack_gw, nack_rt, "11", "media_player.zone_nack")
    zn.platform.config_entry.options = opts
    zn._attr_state = MediaPlayerState.ON
    zn._attr_source = "Radio"
    zn._confirmed_hw_source = 1
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(nack_coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await nack_coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_nack",),
                media_content_id="https://cdn.example.com/nack_restore.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert zn._confirmed_hw_source is None
    for z in (z11, z12, z21, zn):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_unknown_original_volume_best_effort_query_and_restore(
    hass: HomeAssistant,
) -> None:
    """Targets with unknown volume_level query *#16*WHERE*1## best-effort and restore before turn_off."""
    # Subcase A: real Future query -> delayed Dimension 1 report lands via _async_wait_volume_reports
    gw, runtime, _pool, coord = _make_announce_env(hass)
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")
    z21._attr_state = MediaPlayerState.OFF
    z21._attr_volume_level = None
    z22._attr_state = MediaPlayerState.OFF
    z22._attr_volume_level = None
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    def _wake_sets_z22(cmd: Any) -> asyncio.Future[float]:
        # Simulate z22 reporting its volume during wake BEFORE status query even runs!
        if str(cmd) == "*16*3*22##":
            z22._attr_volume_level = 12 / 31.0
        return _done_future()

    gw.send = AsyncMock(side_effect=_wake_sets_z22)

    prep_len = [0]

    async def _mark_prep(*_args: Any, **_kwargs: Any) -> None:
        prep_len[0] = len(gw.send.call_args_list)

    async def _status_req(cmd: Any) -> asyncio.Future[float]:
        assert str(cmd) == "*#16*21*1##"
        # Fire Dimension 1 volume report AFTER query future resolves so _async_wait_volume_reports catches it
        def _deliver_vol() -> None:
            z21.handle_event(OWNSoundEvent.parse("*#16*21*1*9##"))
            hass.states.async_set(
                "media_player.zone_21",
                MediaPlayerState.ON,
                {"volume_level": 9 / 31.0},
            )

        hass.loop.call_later(0.05, _deliver_vol)
        return _done_future()

    gw.send_status_request = AsyncMock(side_effect=_status_req)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_mark_prep),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21", "media_player.zone_22"),
                media_content_id="https://cdn.example.com/vol_q.mp3",
                volume=0.75,
                lead_in_ms=0,
                restore=True,
            )
        )

    # z22 was NOT queried (already reported during wake); z21 WAS queried once!
    gw.send_status_request.assert_awaited_once()
    restore_frames = [str(c.args[0]) for c in gw.send.call_args_list[prep_len[0] :]]
    assert restore_frames.index("*#16*21*#1*9##") < restore_frames.index("*16*13*21##")
    assert restore_frames.index("*#16*22*#1*12##") < restore_frames.index("*16*13*22##")
    assert z21._attr_volume_level == pytest.approx(9 / 31.0)
    assert z22._attr_volume_level == pytest.approx(12 / 31.0)
    assert z21._attr_state == MediaPlayerState.OFF
    assert z22._attr_state == MediaPlayerState.OFF

    # Subcase B: WHO=22 offline NACK + timeout + send_status_request error are non-fatal
    gw2, rt2, _p2, coord2 = _make_announce_env(hass)
    z31 = _create_test_zone(hass, gw2, rt2, "31", "media_player.zone_31")
    z31._attr_state = MediaPlayerState.OFF
    z31._attr_volume_level = None
    never_q: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    gw2.send_status_request = AsyncMock(return_value=never_q)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_VOLUME_QUERY_TIMEOUT", 0.01),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord2, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord2.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_31",),
                media_content_id="https://cdn.example.com/vol_to.mp3",
                volume=0.6,
                lead_in_ms=0,
                restore=True,
            )
        )
    assert never_q.cancelled()

    # Subcase C: preceding bus future failure cancels pending query_futures
    gw3, rt3, _p3, coord3 = _make_announce_env(
        hass, future_factory=lambda _cmd: _done_future(nack=True)
    )
    z41 = _create_test_zone(hass, gw3, rt3, "41", "media_player.zone_41")
    z41._attr_state = MediaPlayerState.OFF
    z41._attr_volume_level = None
    pending_q: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    gw3.send_status_request = AsyncMock(return_value=pending_q)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
    ):
        with pytest.raises(HomeAssistantError) as exc_q:
            await coord3.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_41",),
                    media_content_id="https://cdn.example.com/vol_fail.mp3",
                    volume=0.6,
                    lead_in_ms=0,
                    restore=True,
                )
            )
        assert exc_q.value.translation_key == "announce_bus_unreachable"
    assert pending_q.cancelled()

    # Subcase D: _async_wait_volume_reports immediate-return & timeout branches
    z41._attr_volume_level = 0.5
    await coord3._async_wait_volume_reports([("media_player.zone_41", z41)], timeout=0.05)
    z41._attr_volume_level = None
    await coord3._async_wait_volume_reports([("media_player.zone_41", z41)], timeout=0.01)

    # Subcase E: restore=False with early media error before prepare_bus still turns off
    #            co-env pending_off zone whose _pending_off_task was cancelled at snapshot time
    gw4, rt4, _p4, coord4 = _make_announce_env(hass)
    z51 = _create_test_zone(hass, gw4, rt4, "51", "media_player.zone_51")
    z52 = _create_test_zone(hass, gw4, rt4, "52", "media_player.zone_52")
    z51._attr_state = MediaPlayerState.OFF
    z52._attr_state = MediaPlayerState.ON
    p52 = asyncio.create_task(asyncio.Event().wait())
    z52._pending_off_task = p52
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    async def _slow_bus(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    with (
        patch.object(coord4, "_async_prepare_bus", side_effect=_slow_bus),
        patch.object(
            coord4,
            "_async_prepare_media",
            AsyncMock(side_effect=ServiceValidationError("bad url")),
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
    ):
        with pytest.raises(ServiceValidationError, match="bad url"):
            await coord4.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_51",),
                    media_content_id="ftp://bad/x.mp3",
                    lead_in_ms=0,
                    restore=False,
                )
            )
    assert p52.cancelled()
    assert "*16*13*52##" in [str(c.args[0]) for c in gw4.send.call_args_list]
    assert z52._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_three_way_parallel_prepare_and_concurrent_dual_download(
    hass: HomeAssistant,
) -> None:
    """media_task, decoder_task (parallel dual wake), and bus_task overlap concurrently at t=0."""
    gw, runtime, _pool, coord = _make_announce_env(
        hass,
        decoders={"media_player.hw_dec": 2},
        companion_map={"media_player.hw_dec": "media_player.cast_dec"},
    )
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.OFF

    turn_on_feat = {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.TURN_ON)}
    hass.states.async_set("media_player.hw_dec", "standby", turn_on_feat)
    hass.states.async_set("media_player.cast_dec", MediaPlayerState.OFF, turn_on_feat)

    # Barrier events proving true concurrency:
    # 1. Both hw_dec AND cast_dec start turn_on concurrently (neither blocks on the other)
    # 2. bus_task queues SCS frames BEFORE decoder wake finishes
    hw_wake_started = asyncio.Event()
    cast_wake_started = asyncio.Event()
    bus_send_started = asyncio.Event()
    media_dl_started: set[str] = set()
    both_dl_started = asyncio.Event()

    async def _parallel_service(
        domain: str, service: str, data: dict[str, Any] | None = None, **_kw: Any
    ) -> None:
        if domain == "media_player" and service == "turn_on" and data:
            eid = str(data["entity_id"])
            if eid == "media_player.hw_dec":
                hw_wake_started.set()
                await asyncio.wait_for(cast_wake_started.wait(), timeout=2.0)
                await asyncio.wait_for(bus_send_started.wait(), timeout=2.0)
                hass.states.async_set(eid, MediaPlayerState.IDLE, turn_on_feat)
            elif eid == "media_player.cast_dec":
                cast_wake_started.set()
                await asyncio.wait_for(hw_wake_started.wait(), timeout=2.0)
                await asyncio.wait_for(bus_send_started.wait(), timeout=2.0)
                hass.states.async_set(
                    eid,
                    MediaPlayerState.IDLE,
                    {**turn_on_feat, "app_id": CAST_DEFAULT_RECEIVER_APP_ID},
                )

    async def _bus_send(_cmd: Any) -> asyncio.Future[float]:
        bus_send_started.set()
        return _done_future()

    gw.send = AsyncMock(side_effect=_bus_send)

    async def _parallel_download(_hass: HomeAssistant, url: str, **_kw: Any) -> bytes:
        media_dl_started.add(url)
        if len(media_dl_started) == 2:
            both_dl_started.set()
        await asyncio.wait_for(both_dl_started.wait(), timeout=2.0)
        return b"chime" if "chime" in url else b"main"

    async def _fake_exec(*args: Any, **_kw: Any) -> MagicMock:
        with open(args[-1], "wb") as fh:
            fh.write(b"\xff" * 24000)
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_download_audio",
            side_effect=_parallel_download,
        ),
        patch(
            "custom_components.myhome.media_player_announce.asyncio.create_subprocess_exec",
            side_effect=_fake_exec,
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_parallel_service),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/main.mp3",
                pre_announce_url="https://cdn.example.com/chime.mp3",
                lead_in_ms=500,
                restore=True,
            )
        )

    assert hw_wake_started.is_set()
    assert cast_wake_started.is_set()
    assert bus_send_started.is_set()
    assert both_dl_started.is_set()


@pytest.mark.asyncio
async def test_confirmed_routing_skip_source_frame_skip_and_smart_relay_settle(
    hass: HomeAssistant,
) -> None:
    """Bus-confirmed environments skip routing, active/fresh 10S skips source frame, and smart settle avoids double-sleep."""
    gw, runtime, _pool, coord = _make_announce_env(hass)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z21.platform.config_entry.options = opts
    z21._attr_state = MediaPlayerState.OFF
    z21._attr_source = "Cambridge"
    z21._confirmed_hw_source = 2
    z21._selected_source_while_off = None
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 1. Bus-confirmed OFF room skips BOTH *16*3*102## and *16*3*122##, AND merged 500ms lead_in absorbs 0.5s settle!
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.5),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()) as sleep_mock,
        patch(
            "custom_components.myhome.media_player_announce.async_merge_audio_stream",
            AsyncMock(return_value=(b"\xff" * 24000, 1.0)),
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/fast.mp3",
                lead_in_ms=500,
                restore=True,
            )
        )
    sent1 = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*102##" not in sent1
    assert "*16*3*122##" not in sent1
    # lead_in_ms=500 fully covered DEFAULT_RELAY_SETTLE_DELAY=0.5 -> ZERO blind settle sleep!
    sleep_mock.assert_not_awaited()

    # 2. _selected_source_while_off forces routing, while fresh routing_recent["*16*3*102##"] skips *16*3*102##!
    gw.send.reset_mock()
    z21._attr_state = MediaPlayerState.OFF
    z21._attr_source = "Cambridge"
    z21._confirmed_hw_source = 2
    z21._selected_source_while_off = 1
    runtime.routing_recent["*16*3*102##"] = time.monotonic()

    # Make wake/route futures resolve with a timestamp 0.6s in the past (simulating trailing volume writes)
    def _old_ts_future(_cmd: Any) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(time.monotonic() - 0.6)
        return fut

    gw.send = AsyncMock(side_effect=_old_ts_future)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.5),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()) as sleep_mock2,
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/fast2.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    sent2 = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*102##" not in sent2  # skipped because fresh in routing_recent!
    assert "*16*3*122##" in sent2  # routed because selected_source_while_off was set!
    # 0.6s already elapsed since wake/route ACK -> remaining_settle == 0 -> ZERO blind sleep!
    sleep_mock2.assert_not_awaited()

    # 3. Non-Future gateway mock still returns monotonic timestamp when woke_or_routed=True,
    #    and already-ON confirmed room returns None (zero sleep!)
    gw.send = AsyncMock(return_value=None)
    z21._attr_state = MediaPlayerState.OFF
    z21._confirmed_hw_source = None
    z21._selected_source_while_off = None
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.2),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()) as sleep_mock3,
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/non_fut.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert sleep_mock3.await_count >= 1
    assert 0.0 < sleep_mock3.await_args_list[0].args[0] <= 0.2

    z21._cancel_auto_off()


@pytest.mark.asyncio
async def test_announcing_guards_on_stray_silencing_bus_wake_seq_and_confirmed_source_lifecycle(
    hass: HomeAssistant,
) -> None:
    """#1078+#1079 integration: _announcing guards stray silencing/fallback/wake_seq & bus-confirmed route skip."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")
    for z in (z11, z21, z22):
        z.platform.config_entry.options = opts

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"

    # 1. _should_silence_stray_zone & _schedule_displaced_fallback_off skip announcing zones
    z21._announcing = True
    assert (
        z11._should_silence_stray_zone(
            z21,
            pool,
            "media_player.dec1",
            2,
            group_ids={"media_player.zone_11"},
            target_envs={"1"},
            displaced_ids={"media_player.zone_21"},
        )
        is False
    )
    z11._schedule_displaced_fallback_off(pool, {"media_player.zone_21"}, source_num=2)
    assert z21._pending_off_task is None
    z21._announcing = False

    # 2. _async_silence_stray_zones_on_source aborts when leader is announcing or decoder is borrowed
    z11._announcing = True
    await z11._async_silence_stray_zones_on_source(
        pool, "media_player.dec1", 2, route=True
    )
    assert gw.send.call_count == 0
    z11._announcing = False

    pool.reserve_borrowed_decoder("media_player.dec1")
    await z11._async_silence_stray_zones_on_source(
        pool, "media_player.dec1", 2, route=True
    )
    assert gw.send.call_count == 0
    pool.release_borrowed_decoder("media_player.dec1")

    # Also abort cleanly mid-loop when an announcement starts while waiting on z21._teardown_lock
    async with z21._teardown_lock:
        silence_task = asyncio.create_task(
            z11._async_silence_stray_zones_on_source(
                pool, "media_player.dec1", 2, route=True
            )
        )
        await asyncio.sleep(0)
        pool.reserve_borrowed_decoder("media_player.dec1")
    await silence_task
    assert gw.send.call_count == 0
    pool.release_borrowed_decoder("media_player.dec1")

    # 3. WAKE_ON and routing echoes while _announcing=True MUST NOT bump _bus_wake_seq or auto-join
    z22._attr_state = MediaPlayerState.OFF
    z22._bus_wake_seq = 0
    z22._announcing = True
    z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
    assert z22._bus_wake_seq == 0
    z22._announcing = False

    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Radio"
    z21._bus_wake_seq = 0
    z21._announcing = True
    z21.handle_event(OWNSoundEvent.parse("*16*3*122##"))
    assert z21._bus_wake_seq == 0
    assert pool.get_leader("media_player.zone_21") is None
    z21._announcing = False
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 4. Real bus routing event while ON confirms _confirmed_hw_source -> subsequent announce skips routing!
    await pool.release("media_player.zone_11")
    z11._active_decoder = None
    z11._attr_state = MediaPlayerState.OFF
    z21._attr_state = MediaPlayerState.ON
    z21.handle_event(OWNSoundEvent.parse("*16*3*122##"))
    assert z21._confirmed_hw_source == 2
    z21._attr_state = MediaPlayerState.OFF
    z22._attr_state = MediaPlayerState.OFF
    z22._attr_source = "Cambridge"
    z22._confirmed_hw_source = 2
    gw.send.reset_mock()

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/bus_confirmed.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*102##" not in sent
    assert "*16*3*122##" not in sent
    assert z21._bus_wake_seq == 0

    for z in (z11, z21, z22):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_solo_paused_unparked_detaches_pool_and_clears_active_decoder(
    hass: HomeAssistant,
) -> None:
    """Solo paused_unparked room turned OFF releases decoder_id from pool and clears _active_decoder."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {CONF_SOURCE_NAME.format(2): "Cambridge"}
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")
    z35 = _create_test_zone(hass, gw, runtime, "35", "media_player.zone_35")
    for z in (z22, z35):
        z.platform.config_entry.options = opts

    # Subcase A: non-targeted solo paused_unparked owner (silenced in Step 1)
    z22._attr_state = MediaPlayerState.OFF
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    z35._attr_volume_level = 9 / 31.0
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_35", preferred_source=2, environment="3")
    z35._active_decoder = "media_player.dec1"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_22",),
                media_content_id="https://cdn.example.com/solo_paused_other.mp3",
                volume=0.75,
                lead_in_ms=0,
                restore=True,
            )
        )

    sent_a = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*13*35##" in sent_a
    assert "*16*3*35##" not in sent_a
    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._parked is False
    assert z35._active_decoder is None
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert pool.get_assignment("media_player.zone_35") is None

    # Subcase B: targeted solo paused_unparked owner (restores vol before OFF & releases decoder)
    gw.send.reset_mock()
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    z35._attr_volume_level = 10 / 31.0
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_35", preferred_source=2, environment="3")
    z35._active_decoder = "media_player.dec1"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_35",),
                media_content_id="https://cdn.example.com/solo_paused_target.mp3",
                volume=0.75,
                lead_in_ms=0,
                restore=True,
            )
        )

    sent_b = [str(c.args[0]) for c in gw.send.call_args_list]
    assert sent_b.index("*#16*35*#1*10##") < sent_b.index("*16*13*35##")
    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._parked is False
    assert z35._active_decoder is None
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert pool.get_assignment("media_player.zone_35") is None

    for z in (z22, z35):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_multi_decoder_co_env_other_group_not_misclassified_as_stray_silent(
    hass: HomeAssistant,
) -> None:
    """Co-env room owned by another playing decoder with unknown source is woken back ON."""
    gw, runtime, pool, coord = _make_announce_env(
        hass,
        decoders={"media_player.dec1": 1, "media_player.dec2": 2},
    )
    opts = {
        CONF_SOURCE_NAME.format(1): "Dec1",
        CONF_SOURCE_NAME.format(2): "Dec2",
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # OFF target, env 1
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")  # Co-env owner of dec2
    for z in (z11, z12):
        z.platform.config_entry.options = opts

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_12", preferred_source=2, environment="1")
    z12._active_decoder = "media_player.dec2"
    z12._attr_state = MediaPlayerState.ON
    # Simulate unknown bus source so _default_source() (1) matches dec1's decoder_source (1)!
    z12._attr_source = None
    hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)

    z11._attr_state = MediaPlayerState.OFF

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/other_dec_coenv.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*13*12##" in sent
    assert "*16*3*12##" in sent
    assert sent.index("*16*13*12##") < sent.index("*16*3*12##")
    assert z12._attr_state == MediaPlayerState.ON
    assert z12._active_decoder == "media_player.dec2"
    assert pool.get_decoder_owner("media_player.dec2") == "media_player.zone_12"

    for z in (z11, z12):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_parallel_prepare_bus_cancellation_still_restores_all_mutations(
    hass: HomeAssistant,
) -> None:
    """Cancelling bus_task mid-await inside _async_send_frame still triggers full hardware restore."""
    # Subcase A: cancel mid-await during set_volume(hw_vol) after silence, wake, and route
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # OFF target
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # Active listener
    for z in (z11, z21):
        z.platform.config_entry.options = opts

    z11._attr_state = MediaPlayerState.OFF
    z11._attr_source = "Radio"
    z11._confirmed_hw_source = 1
    z11._attr_volume_level = 10 / 31.0

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_21", preferred_source=2, environment="2")
    z21._active_decoder = "media_player.dec1"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    vol_sent = asyncio.Event()
    sent_frames: list[str] = []

    async def _send_pause_on_vol(cmd: Any) -> asyncio.Future[Any]:
        frame = str(cmd)
        sent_frames.append(frame)
        if frame == "*#16*11*#1*23##":
            vol_sent.set()
            await asyncio.Event().wait()
        return _done_future()

    gw.send = AsyncMock(side_effect=_send_pause_on_vol)

    async def _fail_media_after_vol(*_a: Any, **_kw: Any) -> Any:
        await vol_sent.wait()
        raise HomeAssistantError("media resolution failed mid-prepare")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch.object(coord, "_async_prepare_media", side_effect=_fail_media_after_vol),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        pytest.raises(HomeAssistantError, match="media resolution failed"),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/cancel_vol.mp3",
                volume=0.75,
                lead_in_ms=0,
                restore=True,
            )
        )

    vol_idx = sent_frames.index("*#16*11*#1*23##")
    restore_frames = sent_frames[vol_idx + 1 :]
    # Original volume 10 restored BEFORE turn_off, route restored to Radio, active z21 woken back ON!
    assert "*#16*11*#1*10##" in restore_frames
    assert "*16*13*11##" in restore_frames
    assert restore_frames.index("*#16*11*#1*10##") < restore_frames.index("*16*13*11##")
    assert "*16*3*111##" in restore_frames
    assert "*16*3*21##" in restore_frames
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._attr_volume_level == pytest.approx(10 / 31.0)
    assert z21._attr_state == MediaPlayerState.ON

    # Subcase B: cancel mid-await during wake turn_on (*16*3*11##) -> z11 still powered back OFF!
    sent_frames_b: list[str] = []
    wake_sent = asyncio.Event()

    async def _send_pause_on_wake(cmd: Any) -> asyncio.Future[Any]:
        frame = str(cmd)
        sent_frames_b.append(frame)
        if frame == "*16*3*11##":
            wake_sent.set()
            await asyncio.Event().wait()
        return _done_future()

    gw.send = AsyncMock(side_effect=_send_pause_on_wake)

    async def _fail_media_after_wake(*_a: Any, **_kw: Any) -> Any:
        await wake_sent.wait()
        raise HomeAssistantError("media resolution failed mid-wake")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch.object(coord, "_async_prepare_media", side_effect=_fail_media_after_wake),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        pytest.raises(HomeAssistantError, match="media resolution failed mid-wake"),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/cancel_wake.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    wake_idx = sent_frames_b.index("*16*3*11##")
    assert "*16*13*11##" in sent_frames_b[wake_idx + 1 :]
    assert z11._attr_state == MediaPlayerState.OFF

    for z in (z11, z21):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_on_target_unconfirmed_hw_source_still_routes_and_norestore_clears_wake_seq(
    hass: HomeAssistant,
) -> None:
    """ON target with _confirmed_hw_source=None still emits routing; restore=False clears _bus_wake_seq."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")
    z31 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")
    for z in (z21, z22, z31):
        z.platform.config_entry.options = opts

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 1. ON target z21 says source="Cambridge" but _confirmed_hw_source is None -> MUST route!
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    z21._confirmed_hw_source = None
    z22._attr_state = MediaPlayerState.OFF
    z22._attr_source = "Cambridge"
    z22._confirmed_hw_source = 2

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/on_unconfirmed.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    sent1 = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*102##" in sent1
    assert "*16*3*122##" in sent1
    assert z21._confirmed_hw_source == 2

    # 2. Now that z21 IS bus-confirmed on source 2, announcing again while ON skips routing!
    gw.send.reset_mock()
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Cambridge"
    z21._confirmed_hw_source = 2
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/on_confirmed.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    sent2 = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*102##" not in sent2
    assert "*16*3*122##" not in sent2

    # 3. restore=False clears _bus_wake_seq on silenced zones and non-target pending-off zones
    gw.send.reset_mock()
    await pool.claim("media_player.zone_31", preferred_source=2, environment="3")
    z31._active_decoder = "media_player.dec1"
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Cambridge"
    z31._bus_wake_seq = 7

    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Radio"
    z22._bus_wake_seq = 9
    pending_z22 = asyncio.create_task(asyncio.Event().wait())
    z22._pending_off_task = pending_z22

    # Also test a pending-off non-target zone NOT in silenced_zones (e.g. pending-off in co-env
    # where silenced_zones didn't turn it off — here z22 IS in co-env so silenced_zones handles z22;
    # make z31 silenced via borrowed_group and add z22 pending-off via early failure? Better: put z31
    # in borrowed_group with pending_off_task so it's in pending_off_bus if not silenced, or test both!)
    z31_pending = asyncio.create_task(asyncio.Event().wait())
    z31._pending_off_task = z31_pending
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/norestore_seq.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )

    assert pending_z22.cancelled()
    assert z31_pending.cancelled()
    assert z22._attr_state == MediaPlayerState.OFF
    assert z22._bus_wake_seq == 0
    assert z31._attr_state == MediaPlayerState.OFF
    assert z31._bus_wake_seq == 0

    for z in (z21, z22, z31):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_off_co_env_sibling_not_stamped_confirmed_hw_source_on_prepare_or_restore(
    hass: HomeAssistant,
) -> None:
    """OFF and silenced co-env zones never get _confirmed_hw_source stamped on prepare or restore."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # ON Radio S1 target
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")  # OFF co-env sibling
    for z in (z21, z22):
        z.platform.config_entry.options = opts

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Radio"
    z21._confirmed_hw_source = 1
    z22._attr_state = MediaPlayerState.OFF
    z22._attr_source = "Radio"
    z22._confirmed_hw_source = 1

    # 1. Announce to z21 (ON) with restore=False: z21 gets _confirmed_hw_source=2,
    #    while OFF co-env sibling z22 MUST clear _confirmed_hw_source to None!
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/off_sibling_1.mp3",
                lead_in_ms=0,
                restore=False,
            )
        )
    assert z21._confirmed_hw_source == 2
    assert z22._confirmed_hw_source is None

    # 2. Next announcement targeting z22 (OFF) MUST still emit *16*3*122## so z22 does not
    #    wake onto its stored FM Radio S1!
    gw.send.reset_mock()
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_22",),
                media_content_id="https://cdn.example.com/off_sibling_2.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    sent2 = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*122##" in sent2
    # z22 was woken ON when prepare committed _confirmed_hw_source=2, and orig_src == 2 (no Phase 3),
    # so z22 legitimately retains _confirmed_hw_source == 2 for fast routing skip on follow-up runs!
    assert z22._confirmed_hw_source == 2

    # 3. Also verify restore=True with orig_src != decoder_source leaves OFF sibling z22 at None
    #    while confirming ON sibling z21 back on Radio S1!
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Radio"
    z21._confirmed_hw_source = 1
    z22._attr_state = MediaPlayerState.OFF
    z22._attr_source = "Radio"
    z22._confirmed_hw_source = 1
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_21",),
                media_content_id="https://cdn.example.com/off_sibling_3.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )
    assert z21._confirmed_hw_source == 1
    assert z22._confirmed_hw_source is None

    for z in (z21, z22):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_mid_step1_cancel_uniformly_parks_multi_room_paused_unparked_group(
    hass: HomeAssistant,
) -> None:
    """Cancelling bus_task mid-Step-1 after silencing Room A uniformly parks both rooms in the group."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    opts = {CONF_SOURCE_NAME.format(2): "Cambridge"}
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")  # OFF target
    z35 = _create_test_zone(hass, gw, runtime, "35", "media_player.zone_35")  # Paused leader
    z36 = _create_test_zone(hass, gw, runtime, "36", "media_player.zone_36")  # Paused member
    for z in (z22, z35, z36):
        z.platform.config_entry.options = opts

    z22._attr_state = MediaPlayerState.OFF
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    z36._attr_state = MediaPlayerState.ON
    z36._attr_source = "Cambridge"

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_35", preferred_source=2, environment="3")
    await pool.add_member("media_player.zone_35", "media_player.zone_36", environment="3")
    z35._active_decoder = "media_player.dec1"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)

    first_silence_sent = asyncio.Event()
    sent_frames: list[str] = []

    async def _send_pause_after_first_silence(cmd: Any) -> asyncio.Future[Any]:
        frame = str(cmd)
        sent_frames.append(frame)
        if frame in ("*16*13*35##", "*16*13*36##") and not first_silence_sent.is_set():
            first_silence_sent.set()
            await asyncio.Event().wait()
        return _done_future()

    gw.send = AsyncMock(side_effect=_send_pause_after_first_silence)

    async def _fail_media_mid_step1(*_a: Any, **_kw: Any) -> Any:
        await first_silence_sent.wait()
        raise HomeAssistantError("media failed mid-step-1")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch.object(coord, "_async_prepare_media", side_effect=_fail_media_mid_step1),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        pytest.raises(HomeAssistantError, match="media failed mid-step-1"),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_22",),
                media_content_id="https://cdn.example.com/mid_step1_park.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    # Both rooms in the paused multi-room group were turned OFF and uniformly parked!
    assert "*16*13*35##" in sent_frames
    assert "*16*13*36##" in sent_frames
    assert "*16*3*35##" not in sent_frames
    assert "*16*3*36##" not in sent_frames
    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._parked is True
    assert z36._attr_state == MediaPlayerState.OFF
    assert z36._parked is True
    assert pool.get_members("media_player.zone_35") == ["media_player.zone_36"]

    for z in (z22, z35, z36):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_async_join_players_co_env_silencing_skips_announcing_zone_and_borrowed_decoder(
    hass: HomeAssistant,
) -> None:
    """Co-env silencing in async_join_players never silences an announcing zone or borrowed decoder."""
    gw, runtime, pool, _coord = _make_announce_env(hass)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    z35 = _create_test_zone(hass, gw, runtime, "35", "media_player.zone_35")  # Env 3 leader
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # Env 2 joining
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")  # Env 2 announcing
    z23 = _create_test_zone(hass, gw, runtime, "23", "media_player.zone_23")  # Env 2 non-announcing
    for z in (z35, z21, z22, z23):
        z.platform.config_entry.options = opts

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    claimed = await pool.claim("media_player.zone_35", preferred_source=2, environment="3")
    assert claimed == ("media_player.dec1", 2)
    z35._active_decoder = "media_player.dec1"
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    z21._attr_state = MediaPlayerState.OFF
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Radio"
    z22._announcing = True
    z23._attr_state = MediaPlayerState.ON
    z23._attr_source = "Radio"

    sent_frames: list[str] = []

    async def _record_send(cmd: Any) -> asyncio.Future[Any]:
        sent_frames.append(str(cmd))
        return _done_future()

    gw.send = AsyncMock(side_effect=_record_send)

    with (
        patch("asyncio.sleep", return_value=None),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
    ):
        await z35.async_join_players(["media_player.zone_21"])

    # Non-announcing co-env z23 is silenced BEFORE routing Env 2 to Source 2;
    # announcing co-env z22 is NEVER silenced.
    assert "*16*13*23##" in sent_frames
    assert "*16*3*122##" in sent_frames
    assert sent_frames.index("*16*13*23##") < sent_frames.index("*16*3*122##")
    assert "*16*13*22##" not in sent_frames
    assert z22._attr_state == MediaPlayerState.ON
    assert z23._attr_state == MediaPlayerState.OFF

    # Direct _async_silence_stray_zones_on_source(..., only_envs=...) also aborts
    # immediately when self._announcing is True or decoder is borrowed for announcement.
    z22._announcing = False
    z23._attr_state = MediaPlayerState.ON
    z23._attr_source = "Radio"
    sent_frames.clear()

    z35._announcing = True
    await z35._async_silence_stray_zones_on_source(
        pool, "media_player.dec1", 2, route=True, only_envs={"2"}
    )
    assert sent_frames == []
    z35._announcing = False

    await pool.borrow_for_announcement(preferred_source=2)
    await z35._async_silence_stray_zones_on_source(
        pool, "media_player.dec1", 2, route=True, only_envs={"2"}
    )
    assert sent_frames == []
    pool.release_borrowed_decoder("media_player.dec1")

    for z in (z35, z21, z22, z23):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_announcing_suppresses_all_mirrored_decoder_media_properties_and_recovers(
    hass: HomeAssistant,
) -> None:
    """All 6 mirrored decoder media properties return None while _announcing and recover afterward."""
    gw, runtime, pool, _coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.ON
    z11._active_decoder = "media_player.dec1"

    music_ts = dt_util.parse_datetime("2026-12-14T15:00:00+00:00")
    announce_ts = dt_util.parse_datetime("2026-12-14T15:01:00+00:00")
    assert music_ts is not None
    assert announce_ts is not None

    music_attrs = {
        "media_content_id": "http://192.168.1.60:8097/flow/queue_1.flac",
        "media_content_type": "music",
        "media_duration": 245,
        "media_position": 42,
        "media_position_updated_at": music_ts,
        "entity_picture": "http://192.168.1.60:8095/imageproxy?url=cover.jpg",
        "media_title": "Original Track",
        "media_artist": "Original Artist",
        "media_album_name": "Original Album",
    }
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, music_attrs)

    # Before announcement: all 9 mirrored properties expose live stream values.
    assert z11._should_mirror_decoder_media() is True
    assert z11.media_title == "Original Track"
    assert z11.media_artist == "Original Artist"
    assert z11.media_album_name == "Original Album"
    assert z11.media_content_id == music_attrs["media_content_id"]
    assert z11.media_content_type == "music"
    assert z11.media_duration == 245
    assert z11.media_position == 42
    assert z11.media_position_updated_at == music_ts
    assert z11.entity_picture == music_attrs["entity_picture"]

    # During announcement: decoder plays local /api/myhome/announce/... clip;
    # all 9 mirrored properties MUST return None (both in PLAYING and PAUSED hold).
    z11._announcing = True
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {
            "media_content_id": "http://192.168.1.50:8123/api/myhome/announce/tok123.mp3",
            "media_content_type": "audio/mpeg",
            "media_duration": 6,
            "media_position": 2,
            "media_position_updated_at": announce_ts,
            "entity_picture": "/local/chime.png",
            "media_title": "Doorbell",
            "media_artist": "Home Assistant",
            "media_album_name": "Announcements",
        },
    )
    for hold_state in (None, MediaPlayerState.PAUSED):
        z11._announce_hold_state = hold_state
        assert z11._should_mirror_decoder_media() is False
        assert z11.media_title is None
        assert z11.media_artist is None
        assert z11.media_album_name is None
        assert z11.media_content_id is None
        assert z11.media_content_type is None
        assert z11.media_duration is None
        assert z11.media_position is None
        assert z11.media_position_updated_at is None
        assert z11.entity_picture is None

    # After announcement completes: _announcing flips back to False and all 9 recover.
    z11._announcing = False
    z11._announce_hold_state = None
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, music_attrs)
    assert z11._should_mirror_decoder_media() is True
    assert z11.media_title == "Original Track"
    assert z11.media_artist == "Original Artist"
    assert z11.media_album_name == "Original Album"
    assert z11.media_content_id == music_attrs["media_content_id"]
    assert z11.media_content_type == "music"
    assert z11.media_duration == 245
    assert z11.media_position == 42
    assert z11.media_position_updated_at == music_ts
    assert z11.entity_picture == music_attrs["entity_picture"]

    # When zone is OFF after announcement, all 9 remain suppressed.
    z11._attr_state = MediaPlayerState.OFF
    assert z11._should_mirror_decoder_media() is False
    assert z11.media_title is None
    assert z11.media_artist is None
    assert z11.media_album_name is None
    assert z11.media_content_id is None
    assert z11.media_content_type is None
    assert z11.media_duration is None
    assert z11.media_position is None
    assert z11.media_position_updated_at is None
    assert z11.entity_picture is None

    z11._cancel_auto_off()


@pytest.mark.asyncio
async def test_async_play_media_announce_kwarg_dispatch_and_false_passthrough(
    hass: HomeAssistant,
) -> None:
    """Typed announce parameter routes announce=True to AnnouncementCoordinator and forwards announce=False."""
    gw, runtime, pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")

    hass.config.internal_url = "http://192.168.1.50:8123"
    ma_entry = MockConfigEntry(
        domain="music_assistant", data={"url": "http://192.168.1.60:8095"}
    )
    ma_entry.add_to_hass(hass)

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.zone_11", preferred_source=2, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21")

    # 1. Bare MA play_media(..., announce=True) with no extra still expands leader's group.
    enqueue_mock = AsyncMock()
    coord.async_enqueue_entity_announce = enqueue_mock  # type: ignore[method-assign]
    await z11.async_play_media(
        MediaType.MUSIC,
        "http://192.168.1.60:8097/announcement/clip.flac",
        announce=True,
    )
    enqueue_mock.assert_awaited_once()
    call_args, call_kwargs = enqueue_mock.call_args
    assert call_args == (("media_player.zone_11", "media_player.zone_21"),)
    assert call_kwargs["media_type"] == MediaType.MUSIC
    assert call_kwargs["media_id"] == "http://192.168.1.60:8097/announcement/clip.flac"
    assert call_kwargs["extra"] == {}

    # 2. Explicit announce=False bypasses AnnouncementCoordinator and forwards announce=False + extra.
    enqueue_mock.reset_mock()
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON
    caller_extra = {"metadata": {"title": "Live Radio"}}
    with (
        patch("asyncio.sleep", return_value=None),
        patch(
            "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
        ) as svc_call,
    ):
        await z11.async_play_media(
            MediaType.MUSIC,
            "http://stream.example.com/live.mp3",
            announce=False,
            extra=caller_extra,
        )
    enqueue_mock.assert_not_awaited()
    play_calls = [
        c for c in svc_call.await_args_list if c.args[:2] == ("media_player", "play_media")
    ]
    assert len(play_calls) == 1
    svc_data = play_calls[0].args[2]
    assert svc_data["announce"] is False
    assert svc_data["extra"] == {"metadata": {"title": "Live Radio"}}
    assert svc_data["extra"] is not caller_extra

    for z in (z11, z21):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_round4_finding1_post_lock_announce_races_in_play_media_media_play_and_join(
    hass: HomeAssistant,
) -> None:
    """PR #1079 Round-4 High #1: announcements starting after _teardown_lock release never get hijacked."""
    gw, runtime, pool, _coord = _make_announce_env(
        hass, decoders={"media_player.dec1": 2, "media_player.dec2": 3}
    )
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_NAME.format(3): "WiiM",
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")
    z31 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")
    for z in (z11, z21, z22, z31):
        z.platform.config_entry.options = dict(opts)
        z._mark_status_seen()

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    # 1a. _async_play_media() loses decoder to announcement borrow while awaiting Step 2 stray OFF future
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"
    stray_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    stray_sent = asyncio.Event()

    async def _send_hold_stray(cmd: Any) -> Any:
        if str(cmd) == "*16*13*22##":
            stray_sent.set()
            return stray_fut
        return None

    gw.send = AsyncMock(side_effect=_send_hold_stray)
    play_calls: list[dict[str, Any]] = []

    async def _record_play(_domain: str, service: str, data: dict[str, Any] | None = None, **_kw: Any) -> None:
        if service == "play_media":
            play_calls.append(dict(data or {}))

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_play):
        t_play = asyncio.create_task(
            z11.async_play_media("music", "http://example.invalid/stale_music.flac")
        )
        await stray_sent.wait()
        await asyncio.sleep(0)

        # Announcement borrows dec1 without modifying owned_decoder(z11) or z11._claim_gen
        borrowed = await pool.borrow_for_announcement(
            preferred_source=2, exclude={"media_player.dec2"}
        )
        assert borrowed == ("media_player.dec1", 2)
        z11._announcing = True
        assert pool.owned_decoder(z11.entity_id) == "media_player.dec1"

        stray_fut.set_result(1.0)
        await t_play

    assert play_calls == []
    assert z11._attr_state == MediaPlayerState.OFF
    # Borrowed books stay intact (NOT released by _async_release_after_failure)
    assert pool.owned_decoder(z11.entity_id) == "media_player.dec1"
    assert pool.is_borrowed("media_player.dec1") is True
    assert z11._active_decoder == "media_player.dec1"

    # 1b. _async_release_after_failure() also preserves books while announcing / borrowed
    await z11._async_release_after_failure(pool, decoder_id="media_player.dec1", claim_gen=z11._claim_gen)
    assert pool.owned_decoder(z11.entity_id) == "media_player.dec1"
    assert z11._active_decoder == "media_player.dec1"

    # Clean up announcement borrow for next sub-case
    z11._announcing = False
    pool.release_borrowed_decoder("media_player.dec1")
    gw.send = AsyncMock(return_value=None)
    await z11.async_turn_off()

    # 1c. Announcement borrows dec1 during Step 3 _route_to -> aborts before Step 4 play_media
    play_calls.clear()

    async def _borrow_on_route(cmd: Any) -> None:
        if str(cmd) == "*16*3*112##":
            pool.reserve_borrowed_decoder("media_player.dec1")

    gw.send = AsyncMock(side_effect=_borrow_on_route)
    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_play):
        await z11.async_play_media("music", "http://example.invalid/mid_step3.flac")

    assert play_calls == []
    pool.release_borrowed_decoder("media_player.dec1")
    gw.send = AsyncMock(return_value=None)
    await z11.async_turn_off()

    # 1d. async_media_play() aborts cleanly if announcement borrows dec1 while silencing strays
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.OFF
    z11._parked = True
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"

    mp_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mp_sent = asyncio.Event()

    async def _hold_mp_stray(cmd: Any) -> Any:
        if str(cmd) == "*16*13*22##":
            mp_sent.set()
            return mp_fut
        return None

    gw.send = AsyncMock(side_effect=_hold_mp_stray)
    mp_services: list[str] = []

    async def _record_mp(_domain: str, service: str, _data: dict[str, Any] | None = None, **_kw: Any) -> None:
        mp_services.append(service)

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_mp):
        t_resume = asyncio.create_task(z11.async_media_play())
        await mp_sent.wait()
        await asyncio.sleep(0)
        pool.reserve_borrowed_decoder("media_player.dec1")
        z11._announcing = True
        mp_fut.set_result(1.0)
        await t_resume

    assert "media_play" not in mp_services
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._parked is True
    z11._announcing = False
    z11._parked = False
    pool.release_borrowed_decoder("media_player.dec1")
    gw.send = AsyncMock(return_value=None)

    # 1e. async_join_players() skips orphan power-off, feed volume, and member route/wake when announcing
    await pool.claim(z21.entity_id, preferred_source=3, environment="2")
    await pool.add_member(z21.entity_id, z22.entity_id, "2")
    z21._active_decoder = "media_player.dec2"
    z21._attr_state = MediaPlayerState.ON
    z22._attr_state = MediaPlayerState.ON
    z11._attr_state = MediaPlayerState.ON

    stop_entered = asyncio.Event()
    stop_release = asyncio.Event()

    async def _slow_stop_dec2(_dec_id: str | None) -> None:
        stop_entered.set()
        await stop_release.wait()

    gw.send.reset_mock()
    with (
        patch.object(z11, "_async_stop_decoder", side_effect=_slow_stop_dec2),
        patch.object(z11, "_async_apply_decoder_feed_volume", new_callable=AsyncMock) as mock_feed,
    ):
        t_join = asyncio.create_task(z11.async_join_players([z21.entity_id, z31.entity_id]))
        await stop_entered.wait()
        # Announcement starts while async_join_players is stopping dec2:
        # marks orphaned z22 and joined z21 announcing and borrows dec1!
        z22._announcing = True
        z21._announcing = True
        pool.reserve_borrowed_decoder("media_player.dec1")
        stop_release.set()
        await t_join

    assert z22._pending_off_task is None  # announcing orphan NOT scheduled off
    mock_feed.assert_not_awaited()  # borrowed dec1 feed volume skipped
    sent_join = [str(c.args[0]) for c in gw.send.call_args_list]
    assert "*16*3*21##" not in sent_join  # announcing z21 NOT woken
    assert "*16*3*122##" not in sent_join  # announcing z21 NOT routed
    assert "*16*3*31##" not in sent_join  # borrowed dec1 prevents waking z31 too

    z22._announcing = False
    z21._announcing = False
    pool.release_borrowed_decoder("media_player.dec1")
    for z in (z11, z21, z22, z31):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_round4_finding2_multi_decoder_mixed_ma_and_direct_cast_plus_pause_fallback(
    hass: HomeAssistant,
) -> None:
    """PR #1079 Round-4 Medium #2: mixed MA + direct Cast stops/replays dec1 and resumes both."""
    gw, runtime, pool, coord = _make_announce_env(
        hass, decoders={"media_player.dec1": 1, "media_player.dec2": 2}
    )
    opts = {
        CONF_SOURCE_NAME.format(1): "CastDirect",
        CONF_SOURCE_NAME.format(2): "MAStreamer",
        CONF_SOURCE_DEFAULTS: {"1": 1, "2": 2},
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    for z in (z11, z21):
        z.platform.config_entry.options = dict(opts)
        z._mark_status_seen()

    # Register MA shadow player ONLY for zone_21 (driving dec2), while dec1 plays direct Cast on zone_11
    ma_entry = MockConfigEntry(domain="music_assistant")
    ma_entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player",
        "music_assistant",
        "media_player.zone_21",
        config_entry=ma_entry,
        suggested_object_id="ma_z21",
    )

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    assert await pool.claim(z11.entity_id, preferred_source=1, environment="1") == (
        "media_player.dec1",
        1,
    )
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") == (
        "media_player.dec2",
        2,
    )

    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.PLAYING,
        {
            "app_id": CAST_DEFAULT_RECEIVER_APP_ID,
            "media_content_id": "https://stream.example.com/jazz.mp3",
            "media_content_type": MediaType.MUSIC,
            "media_position": 45.0,
            "media_duration": 300.0,
            ATTR_SUPPORTED_FEATURES: int(
                MediaPlayerEntityFeature.PLAY_MEDIA
                | MediaPlayerEntityFeature.STOP
                | MediaPlayerEntityFeature.SEEK
            ),
        },
    )
    hass.states.async_set(
        "media_player.dec2",
        MediaPlayerState.PLAYING,
        {
            ATTR_SUPPORTED_FEATURES: int(
                MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP
            )
        },
    )
    hass.states.async_set(
        "media_player.ma_z21",
        MediaPlayerState.PLAYING,
        {"mass_player_type": "player", "active_queue": "media_player.ma_z21"},
    )

    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = "CastDirect"
    z21._active_decoder = "media_player.dec2"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "MAStreamer"

    service_trace: list[tuple[str, dict[str, Any]]] = []

    async def _svc_handler(
        _domain: str, service: str, data: dict[str, Any] | None = None, **_kw: Any
    ) -> None:
        payload = dict(data or {})
        service_trace.append((service, payload))
        if service == "media_pause" and payload.get("entity_id") == "media_player.ma_z21":
            hass.states.async_set(
                "media_player.ma_z21",
                MediaPlayerState.PAUSED,
                {"mass_player_type": "player", "active_queue": "media_player.ma_z21"},
            )

    async def _run_trigger(*_a: Any, start_playback: Any, **_kw: Any) -> None:
        await start_playback()

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc_handler),
        patch.object(coord, "_async_wait_for_playback", side_effect=_run_trigger),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11", "media_player.zone_21"),
                media_content_id="https://cdn.example.com/doorbell.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    # 1. Both ma_z21 pause AND dec1 media_stop MUST occur BEFORE announcement play_media
    announce_idx = next(
        i
        for i, (svc, data) in enumerate(service_trace)
        if svc == "play_media" and data.get("media_content_id") == "https://cdn.example.com/doorbell.mp3"
    )
    before_announce = service_trace[:announce_idx]
    assert ("media_pause", {"entity_id": "media_player.ma_z21"}) in before_announce
    assert ("media_stop", {"entity_id": "media_player.dec1"}) in before_announce

    # 2. On restore, BOTH ma_z21 media_play AND dec1 direct Cast replay_url + media_seek MUST run
    after_announce = service_trace[announce_idx + 1 :]
    assert ("media_play", {"entity_id": "media_player.ma_z21"}) in after_announce
    assert any(
        svc == "play_media"
        and data.get("entity_id") == "media_player.dec1"
        and data.get("media_content_id") == "https://stream.example.com/jazz.mp3"
        for svc, data in after_announce
    )
    assert any(
        svc == "media_seek"
        and data.get("entity_id") == "media_player.dec1"
        and data.get("seek_position") == 45.0
        for svc, data in after_announce
    )

    # 3. Single-decoder MA media_pause failure still falls back to stopping borrowed decoder
    gw2, rt2, pool2, coord2 = _make_announce_env(hass, decoders={"media_player.dec_solo": 2})
    z31 = _create_test_zone(hass, gw2, rt2, "31", "media_player.zone_31")
    z31._mark_status_seen()
    ent_reg.async_get_or_create(
        "media_player",
        "music_assistant",
        "media_player.zone_31",
        config_entry=ma_entry,
        suggested_object_id="ma_z31",
    )
    hass.states.async_set("media_player.dec_solo", MediaPlayerState.IDLE)
    assert await pool2.claim(z31.entity_id, preferred_source=2, environment="3") == (
        "media_player.dec_solo",
        2,
    )
    hass.states.async_set(
        "media_player.dec_solo",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP)},
    )
    hass.states.async_set(
        "media_player.ma_z31",
        MediaPlayerState.PLAYING,
        {"mass_player_type": "player", "active_queue": "media_player.ma_z31"},
    )
    z31._active_decoder = "media_player.dec_solo"
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Source 2"

    solo_trace: list[tuple[str, dict[str, Any]]] = []

    async def _fail_ma_pause(
        _domain: str, service: str, data: dict[str, Any] | None = None, **_kw: Any
    ) -> None:
        payload = dict(data or {})
        solo_trace.append((service, payload))
        if service == "media_pause" and payload.get("entity_id") == "media_player.ma_z31":
            raise RuntimeError("MA temporary disconnect")

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fail_ma_pause),
        patch.object(coord2, "_async_wait_for_playback", side_effect=_run_trigger),
    ):
        await coord2.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_31",),
                media_content_id="https://cdn.example.com/chime.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    solo_ann_idx = next(
        i
        for i, (svc, data) in enumerate(solo_trace)
        if svc == "play_media" and data.get("media_content_id") == "https://cdn.example.com/chime.mp3"
    )
    assert ("media_stop", {"entity_id": "media_player.dec_solo"}) in solo_trace[:solo_ann_idx]

    for z in (z11, z21, z31):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_round4_finding3_unknown_source_on_rooms_survive_restore_when_decoder_idle(
    hass: HomeAssistant,
) -> None:
    """PR #1079 Round-4 Medium #3: stray_silent requires source_known so unknown-source ON rooms stay ON."""
    gw, runtime, _pool, coord = _make_announce_env(hass, decoders={"media_player.dec1": 2})
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"1": 2, "2": 2, "3": 2},
    }
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # Targeted ON, unknown source
    z22 = _create_test_zone(hass, gw, runtime, "22", "media_player.zone_22")  # Untargeted ON, unknown source
    z35 = _create_test_zone(hass, gw, runtime, "35", "media_player.zone_35")  # Untargeted ON, bus-confirmed S2
    for z in (z11, z22, z35):
        z.platform.config_entry.options = dict(opts)

    z11._attr_state = MediaPlayerState.ON
    z11._attr_source = None
    z11._confirmed_hw_source = None

    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = None
    z22._confirmed_hw_source = None

    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"  # source_known=True -> genuine stray_silent!

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/alert.mp3",
                lead_in_ms=0,
                restore=True,
            )
        )

    sent = [str(c.args[0]) for c in gw.send.call_args_list]
    # Targeted unknown-source ON room z11 stays ON (not powered off as stray_silent)
    assert z11._attr_state == MediaPlayerState.ON
    assert "*16*13*11##" not in sent
    # Untargeted unknown-source ON room z22 was silenced during prepare AND woken back ON on restore
    assert "*16*13*22##" in sent
    assert "*16*3*22##" in sent
    assert z22._attr_state == MediaPlayerState.ON
    # Confirmed stray ON room z35 on idle decoder source was silenced and stays OFF
    assert "*16*13*35##" in sent
    assert "*16*3*35##" not in sent
    assert z35._attr_state == MediaPlayerState.OFF

    for z in (z11, z22, z35):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_wake_members_skips_when_announcing_or_decoder_borrowed(
    hass: HomeAssistant,
) -> None:
    """_async_wake_members skips routing/waking silenced members during an active announcement."""
    gw, runtime, pool, _coord = _make_announce_env(hass, decoders={"media_player.dec1": 2})
    leader = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    member = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")
    await pool.claim(leader.entity_id)
    await pool.add_group_member(leader.entity_id, member.entity_id)

    member._route_to = AsyncMock()
    member._async_wake_zone = AsyncMock()

    # 1. Leader announcing -> skip routing & wake
    leader._announcing = True
    await leader._async_wake_members(pool, "media_player.dec1", 2, True, set())
    member._route_to.assert_not_awaited()
    member._async_wake_zone.assert_not_awaited()
    leader._announcing = False

    # 2. Member announcing -> skip routing & wake
    member._announcing = True
    await leader._async_wake_members(pool, "media_player.dec1", 2, True, set())
    member._route_to.assert_not_awaited()
    member._async_wake_zone.assert_not_awaited()
    member._announcing = False

    # 3. Decoder borrowed by an announcement -> skip routing & wake
    pool.reserve_borrowed_decoder("media_player.dec1")
    try:
        await leader._async_wake_members(pool, "media_player.dec1", 2, True, set())
        member._route_to.assert_not_awaited()
        member._async_wake_zone.assert_not_awaited()
    finally:
        pool.release_borrowed_decoder("media_player.dec1")

    # 4. Announcement starts while _route_to awaits -> skip wake
    async def _start_announce_mid_route(*_args: object, **_kwargs: object) -> None:
        member._announcing = True

    member._route_to = AsyncMock(side_effect=_start_announce_mid_route)
    await leader._async_wake_members(pool, "media_player.dec1", 2, True, set())
    member._route_to.assert_awaited_once()
    member._async_wake_zone.assert_not_awaited()
    member._announcing = False

    # 5. Normal (idle) state -> routes and wakes member cleanly
    member._route_to = AsyncMock()
    await leader._async_wake_members(pool, "media_player.dec1", 2, True, set())
    member._route_to.assert_awaited_once()
    member._async_wake_zone.assert_awaited_once()

    for z in (leader, member):
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_pr1082_s1_playlist_manifest_bom_and_whitespace_bypasses(
    hass: HomeAssistant,
) -> None:
    """S1: UTF-8 BOM, >32-byte leading whitespace, SDP, DASH, ASX, and PLS payloads are rejected."""
    from custom_components.myhome.media_player_announce import (
        _is_playlist_or_manifest_payload,
    )

    # Valid audio headers (including MP3 0xFF 0xFB / 0xFF 0xFE sync bytes), pure whitespace, and BOM-only
    assert _is_playlist_or_manifest_payload(b"\xff\xfb\x90\x00audio") is False
    assert _is_playlist_or_manifest_payload(b"\xff\xfe\x00\x00audio") is False
    assert _is_playlist_or_manifest_payload(b"   \r\n\t  ") is False
    assert _is_playlist_or_manifest_payload(b"\xef\xbb\xbf   \n ") is False

    # All playlist / manifest bypass vectors rejected
    malicious_payloads = [
        b"\xef\xbb\xbf#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1/x.ts\n",
        b"   \xef\xbb\xbf  ffconcat version 1.0\nfile 'http://127.0.0.1/x.mp3'\n",
        (b" " * 64) + b"\n#EXTM3U\n",
        (b"\n" * 40) + b"v=0\no=- 0 0 IN IP4 127.0.0.1\n",
        b"v=0\r\nc=IN IP4 127.0.0.1\r\n",
        b'<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011"></MPD>',
        b"  <MPD type='static'></MPD>",
        b"<ASX version='3.0'><ENTRY><REF HREF='http://127.0.0.1/'/></ENTRY></ASX>",
        b"[playlist]\nFile1=http://127.0.0.1/x.mp3\n",
    ]
    for payload in malicious_payloads:
        assert _is_playlist_or_manifest_payload(payload) is True, payload[:40]
        sess = _fake_aiohttp_session([payload])
        with (
            patch(
                "custom_components.myhome.media_player_announce._async_get_external_session",
                return_value=sess,
            ),
            patch(
                "custom_components.myhome.media_player_announce._async_validate_download_url",
                AsyncMock(return_value=False),
            ),
            pytest.raises(_InvalidMediaUrlError, match="playlist"),
        ):
            await _async_download_audio(hass, "https://cdn.example.com/tricky.mp3")


@pytest.mark.asyncio
async def test_pr1082_m7_url_validation_unconditional_before_signing(
    hass: HomeAssistant,
) -> None:
    """M7: Scheme, port, and HA audio-path checks run even with lead_in_ms=0 or missing ffmpeg, before authSig signing."""
    gw, runtime, _pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    hass.config.internal_url = "http://192.168.1.50:8123"
    ma_entry = MockConfigEntry(
        domain="music_assistant", data={"url": "http://192.168.1.50:8123"}
    )
    ma_entry.add_to_hass(hass)

    process_spy = MagicMock(side_effect=lambda _h, u: f"http://192.168.1.50:8123{u}?authSig=SIGNED" if u.startswith("/") else u)

    bad_urls = [
        "file:///etc/passwd",
        "rtsp://192.168.1.10/live",
        "http://[invalid/audio.mp3",
        "http://example.com:99999/audio.mp3",
        r"http://example.com\foo/audio.mp3",
        r"http://192.168.1.50:8123\api/config",
        "://".join(("http", r"192.168.1.50:8123\@evil.example.com/local/chime.mp3")),
        "//evil.example.com/audio.mp3",
        "///api/config",
        "/api/config",
        "/local/../api/config",
        "http://192.168.1.50:8123/api/config",
        "http://192.168.1.50:8123/local/../api/config",
    ]
    # Also verify download validator rejects backslash-in-authority URLs directly
    with pytest.raises(_InvalidMediaUrlError):
        await _async_validate_download_url(hass, r"http://example.com\foo/audio.mp3")
    with (
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            process_spy,
        ),
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value=None),
        ),
    ):
        for bad_url in bad_urls:
            process_spy.reset_mock()
            with pytest.raises(ServiceValidationError) as exc_info:
                await coord._async_prepare_media(
                    AnnouncementRequest(
                        target_zones=("media_player.zone_11",),
                        media_content_id=bad_url,
                        lead_in_ms=0,
                    ),
                    "media_player.dec1",
                    entity_id=z11.entity_id,
                    lead_in_ms=0,
                )
            assert exc_info.value.translation_key == "announce_invalid_media_url", bad_url
            process_spy.assert_not_called()

        # Also blocked when lead_in_ms > 0 and ffmpeg is missing
        process_spy.reset_mock()
        with pytest.raises(ServiceValidationError) as exc_no_ff:
            await coord._async_prepare_media(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="/api/config",
                    lead_in_ms=500,
                ),
                "media_player.dec1",
                entity_id=z11.entity_id,
                lead_in_ms=500,
            )
        assert exc_no_ff.value.translation_key == "announce_invalid_media_url"
        process_spy.assert_not_called()

        # Valid LAN NAS URL, valid HA audio paths, and trusted MA /announcement/ stream succeed unmerged
        for good_url, from_ma in (
            ("http://192.168.1.99/nas/doorbell.mp3", False),
            ("/local/chime.mp3", False),
            ("http://192.168.1.50:8123/media/alert.mp3", False),
            ("http://192.168.1.50:8123/announcement/ma_clip.flac", True),
        ):
            play_urls, merged = await coord._async_prepare_media(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id=good_url,
                    lead_in_ms=0,
                    from_music_assistant=from_ma,
                ),
                "media_player.dec1",
                entity_id=z11.entity_id,
                lead_in_ms=0,
            )
            assert len(play_urls) == 1
            assert merged is None
    z11._cancel_auto_off()


@pytest.mark.asyncio
async def test_pr1082_h6_restore_hardware_per_step_exception_isolation(
    hass: HomeAssistant,
) -> None:
    """H6: Transient send() failures inside _async_restore_hardware never abort remaining Steps 1-4."""
    from custom_components.myhome.media_player_announce import (
        ZoneAnnouncementSnapshot,
        _BusMutations,
    )

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }

    # --- WHO=16: failures in muted vol, unmuted vol, Step 2 turn_off, Step 3 src_frame, Step 4 wake ---
    gw, runtime, _pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")  # muted vol fails
    z12 = _create_test_zone(hass, gw, runtime, "12", "media_player.zone_12")  # unmuted vol fails, OFF fails
    z21 = _create_test_zone(hass, gw, runtime, "21", "media_player.zone_21")  # vol + OFF + env 2 route succeed
    z31 = _create_test_zone(hass, gw, runtime, "31", "media_player.zone_31")  # silenced wake fails
    z32 = _create_test_zone(hass, gw, runtime, "32", "media_player.zone_32")  # silenced wake succeeds
    for z in (z11, z12, z21, z31, z32):
        z.platform.config_entry.options = dict(opts)
        z._attr_state = MediaPlayerState.ON
        z._confirmed_hw_source = 2

    fail_first_src_101 = [True]
    sent_ok: list[str] = []

    async def _flaky_send(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        if raw in ("*#16*11*#1*0##", "*#16*12*#1*10##", "*16*13*12##", "*16*3*31##"):
            raise OSError(f"transient send failure on {raw}")
        if raw == "*16*3*101##" and fail_first_src_101[0]:
            fail_first_src_101[0] = False
            raise OSError("transient source-on failure on env 1")
        sent_ok.append(raw)
        return _done_future()

    gw.send = AsyncMock(side_effect=_flaky_send)

    snapshots = {
        "media_player.zone_11": ZoneAnnouncementSnapshot(
            "media_player.zone_11", "11", "1", True, False, False, 1, 0.0, True, None, source_known=True
        ),
        "media_player.zone_12": ZoneAnnouncementSnapshot(
            "media_player.zone_12", "12", "1", False, False, False, 1, 10 / 31.0, False, None, source_known=True
        ),
        "media_player.zone_21": ZoneAnnouncementSnapshot(
            "media_player.zone_21", "21", "2", True, False, False, 1, 12 / 31.0, False, None, source_known=True
        ),
        "media_player.zone_31": ZoneAnnouncementSnapshot(
            "media_player.zone_31", "31", "3", True, False, True, 2, None, False, None, source_known=True
        ),
        "media_player.zone_32": ZoneAnnouncementSnapshot(
            "media_player.zone_32", "32", "3", True, False, True, 2, None, False, None, source_known=True
        ),
    }
    mutations = _BusMutations(
        touched_envs={"1", "2"},
        silenced_zones={"media_player.zone_31", "media_player.zone_32"},
        woken_zones={"media_player.zone_12"},
        volume_changed_zones={
            "media_player.zone_11",
            "media_player.zone_12",
            "media_player.zone_21",
        },
        prepared_targets={"media_player.zone_11", "media_player.zone_12", "media_player.zone_21"},
    )
    req = AnnouncementRequest(
        target_zones=("media_player.zone_11", "media_player.zone_12", "media_player.zone_21"),
        media_content_id="https://cdn.example.com/a.mp3",
        volume=0.8,
        restore=True,
    )

    await coord._async_restore_hardware(req, z11, [z11, z12, z21], snapshots, mutations, 2)

    # Step 1: z21 volume restored even though z11 (muted) & z12 (unmuted) raised
    assert "*#16*21*#1*12##" in sent_ok
    assert z21._attr_volume_level == pytest.approx(12 / 31.0)
    # Step 2: z12 state still moved to OFF even though *16*13*12## raised
    assert z12._attr_state == MediaPlayerState.OFF
    # Step 3: env 1 src_frame failed -> restored_sources did NOT prematurely cache 1 ->
    # env 2 retried *16*3*101## AND routed *16*3*121##, while env 1 cleared _confirmed_hw_source!
    assert "*16*3*101##" in sent_ok
    assert "*16*3*121##" in sent_ok
    assert z11._confirmed_hw_source is None
    assert z21._confirmed_hw_source == 1
    # Step 4: z32 still woke back ON even though z31's wake raised
    assert "*16*3*32##" in sent_ok
    assert z32._attr_state == MediaPlayerState.ON

    # --- WHO=22: Step 3 failure on env 1 does not abort env 2 restore ---
    from homeassistant.const import CONF_MAC

    from custom_components.myhome.media_player import MyHOMEMediaPlayer
    from tests.conftest import attach_platform

    gw22, rt22, _pool22, coord22 = _make_announce_env(hass)
    gw22.profile_supports_who = MagicMock(side_effect=lambda who: who == 22)
    w11 = MyHOMEMediaPlayer(
        hass, "W11", None, "11#22", "22", "11", "BTicino", "Audio", gw22
    )
    w21 = MyHOMEMediaPlayer(
        hass, "W21", None, "21#22", "22", "21", "BTicino", "Audio", gw22
    )
    for w, eid in ((w11, "media_player.w11"), (w21, "media_player.w21")):
        w.hass = hass
        w.entity_id = eid
        w.async_write_ha_state = MagicMock()
        entry_m = MagicMock(entry_id="e22", data={CONF_MAC: gw22.mac}, options=dict(opts))
        entry_m.runtime_data = rt22
        attach_platform(w, entry_m)
        rt22.media_players[eid] = w
        w._attr_state = MediaPlayerState.ON
        w._confirmed_hw_source = 2

    sent22: list[str] = []

    async def _flaky_who22(cmd: Any) -> asyncio.Future[float]:
        raw = str(cmd)
        if raw == "*22*1#4#1*2#1##":
            raise OSError("who22 env1 connect failed")
        sent22.append(raw)
        return _done_future()

    gw22.send = AsyncMock(side_effect=_flaky_who22)
    snaps22 = {
        "media_player.w11": ZoneAnnouncementSnapshot(
            "media_player.w11", "11", "1", True, False, False, 1, None, False, None, source_known=True
        ),
        "media_player.w21": ZoneAnnouncementSnapshot(
            "media_player.w21", "21", "2", True, False, False, 1, None, False, None, source_known=True
        ),
    }
    muts22 = _BusMutations(touched_envs={"1", "2"}, prepared_targets={"media_player.w11", "media_player.w21"})
    await coord22._async_restore_hardware(
        AnnouncementRequest(target_zones=("media_player.w11", "media_player.w21"), media_content_id="https://cdn.example.com/a.mp3"),
        w11,
        [w11, w21],
        snaps22,
        muts22,
        2,
    )
    assert "*22*1#4#2*2#1##" in sent22
    assert w11._confirmed_hw_source is None
    assert w21._confirmed_hw_source == 1

    for z in (z11, z12, z21, z31, z32, w11, w21):
        z._cancel_auto_off()


def test_pr1082_l6_redact_userinfo_and_m8_caller_extra_keys(
    hass: HomeAssistant,
) -> None:
    """L6: _redact_url_secrets handles '@' in passwords without eating query/fragment hostnames; M8: extra keys != MA."""
    from custom_components.myhome.media_player_announce import (
        _redact_url_secrets,
        is_music_assistant_announce,
    )

    multi_at_url = "://".join(("http", "alice:p@ss@word@example.com:8080/chime.mp3"))
    assert _redact_url_secrets(multi_at_url) == "http://[REDACTED]@example.com:8080/chime.mp3"
    assert (
        _redact_url_secrets("https://cdn.example.com?contact=ops@corp.test&v=1")
        == "https://cdn.example.com?contact=ops@corp.test&v=1"
    )
    assert (
        _redact_url_secrets("https://cdn.example.com#section@2")
        == "https://cdn.example.com#section@2"
    )
    query_at_url = "://".join(("https", "alice:p@ss@cdn.example.com?email=bob@example.org"))
    assert _redact_url_secrets(query_at_url) == "https://[REDACTED]@cdn.example.com?email=bob@example.org"

    assert (
        is_music_assistant_announce(
            hass,
            ("media_player.zone_11",),
            "https://cdn.example.com/doorbell.mp3",
            {"announce_volume": 75, "pre_announce": True, "use_pre_announce": False},
        )
        is False
    )


# ── Cold-Boot Self-Healing LAN Base URL & Playback-Start Timeout Diagnostics ─


def test_lan_url_helpers_parsing_origin_bridges_and_loopback_bind(
    hass: HomeAssistant,
) -> None:
    """Unit-test IP unwrapping, origin helpers, container bridge classification, and loopback HTTP bind checks."""
    import ipaddress

    from homeassistant.helpers import device_registry as dr

    from custom_components.myhome.media_player_announce import (
        _discover_entity_ips,
        _extract_gateway_host,
        _extract_url_origin,
        _is_container_bridge_adapter,
        _is_hass_url_safe,
        _is_http_bound_loopback_only,
        _is_usable_lan_ip,
        _load_live_ifaddr_adapters,
        _origin_tuple,
        _parse_ip_unwrapped,
        _partition_ha_adapter_ips,
        _probe_outbound_source_ip,
        _rewrite_url_origin,
        _same_http_origin,
    )

    # _parse_ip_unwrapped
    assert _parse_ip_unwrapped("   ") is None
    assert _parse_ip_unwrapped("%eth0") is None
    assert _parse_ip_unwrapped("homeassistant.local") is None
    assert _parse_ip_unwrapped("192.0.2.50") == ipaddress.IPv4Address("192.0.2.50")
    assert _parse_ip_unwrapped("fd00::50%eth0") == ipaddress.IPv6Address("fd00::50")
    assert _parse_ip_unwrapped("::ffff:192.0.2.50") == ipaddress.IPv4Address("192.0.2.50")

    # _origin_tuple, _same_http_origin, _extract_url_origin, _rewrite_url_origin
    assert _origin_tuple("http://[invalid") is None
    assert _origin_tuple("ftp://192.0.2.10/a.mp3") is None
    assert _origin_tuple("http://192.0.2.10/a.mp3") == ("http", "192.0.2.10", 80)
    assert _origin_tuple("https://HA.Example.COM./a.mp3") == ("https", "ha.example.com", 443)
    assert _same_http_origin("http://192.0.2.10:8123/a", "http://[::ffff:192.0.2.10]:8123/b") is True
    assert _same_http_origin("http://192.0.2.10:8123/a", "http://192.0.2.10:8124/a") is False

    assert _extract_url_origin(None) == "<unknown>"
    assert _extract_url_origin("") == "<unknown>"
    assert _extract_url_origin("http://[invalid") == "<unknown>"
    assert _extract_url_origin("/local/chime.mp3") == "<unknown>"
    assert (
        _extract_url_origin(
            "://".join(("http", "alice:secret@192.0.2.10:8123/api/myhome/announce/tok.mp3"))
        )
        == "http://192.0.2.10:8123"
    )
    assert _extract_url_origin("https://cdn.example.com/clip.mp3") == "https://cdn.example.com"
    assert _extract_url_origin("http://[fd00::50]:8123/clip.mp3") == "http://[fd00::50]:8123"

    assert (
        _rewrite_url_origin(
            "http://172.30.232.1:8123/media/local/chime.mp3?authSig=jwt123",
            "http://192.0.2.50:8123/",
        )
        == "http://192.0.2.50:8123/media/local/chime.mp3?authSig=jwt123"
    )
    assert _rewrite_url_origin("http://172.30.232.1:8123", "http://[fd00::50]:8123") == (
        "http://[fd00::50]:8123/"
    )

    # _is_hass_url_safe tolerates ValueError from is_hass_url and checks trusted_hass_base
    with patch(
        "custom_components.myhome.media_player_announce.is_hass_url",
        side_effect=ValueError("bad local_ip"),
    ):
        assert _is_hass_url_safe(hass, "http://192.0.2.50:8123/local/a.mp3") is False
        assert (
            _is_hass_url_safe(
                hass,
                "http://192.0.2.50:8123/local/a.mp3",
                trusted_hass_base="http://192.0.2.50:8123",
            )
            is True
        )

    # _is_container_bridge_adapter: matches container bridges, never user LAN bridges br0 / br-lan
    for bridge_name in (
        "docker0",
        "hassio",
        "veth1a2b3c",
        "br-0123456789ab",
        "virbr0",
        "cni0",
        "podman0",
        "flannel.1",
        "lxcbr0",
    ):
        assert _is_container_bridge_adapter(bridge_name) is True, bridge_name
    for lan_name in ("eth0", "end0", "enp3s0", "wlan0", "bond0", "br0", "br-lan"):
        assert _is_container_bridge_adapter(lan_name) is False, lan_name

    # _is_usable_lan_ip
    docker_only = {ipaddress.IPv4Address("172.17.0.1")}
    assert _is_usable_lan_ip(ipaddress.IPv6Address("::ffff:192.168.1.50")) is True
    assert _is_usable_lan_ip(ipaddress.IPv6Address("fd00::50")) is True
    assert _is_usable_lan_ip(ipaddress.IPv4Address("172.16.10.5"), docker_only) is True
    for bad_ip_str in (
        "127.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "169.254.10.20",
        "fe80::1",
        "224.0.0.251",
        "0.0.0.0",
        "240.0.0.1",
        "172.30.32.1",
        "172.30.232.1",
        "64:ff9b::192.0.2.1",
        "::192.0.2.1",
        "172.17.0.1",
    ):
        parsed = ipaddress.ip_address(bad_ip_str)
        assert _is_usable_lan_ip(parsed, docker_only) is False, bad_ip_str

    # _is_http_bound_loopback_only
    with patch.object(hass, "http", None, create=True):
        assert _is_http_bound_loopback_only(hass) is False
    with patch.object(hass, "http", SimpleNamespace(server_host=[]), create=True):
        assert _is_http_bound_loopback_only(hass) is False
    with patch.object(hass, "http", SimpleNamespace(server_host=[123]), create=True):
        assert _is_http_bound_loopback_only(hass) is False
    with patch.object(hass, "http", SimpleNamespace(server_host=["0.0.0.0", "::"]), create=True):
        assert _is_http_bound_loopback_only(hass) is False
    with patch.object(
        hass,
        "http",
        SimpleNamespace(server_host=["127.0.0.1", "::1", "localhost", "sub.localhost."]),
        create=True,
    ):
        assert _is_http_bound_loopback_only(hass) is True

    # _partition_ha_adapter_ips & _load_live_ifaddr_adapters
    bridge_ips, lan_ips = _partition_ha_adapter_ips(
        [
            {"name": "lo", "enabled": True, "ipv4": [{"address": "127.0.0.1"}], "ipv6": []},
            {"name": "", "enabled": True, "ipv4": [], "ipv6": []},
            {
                "name": "docker0",
                "enabled": True,
                "ipv4": [{"address": "172.17.0.1"}, {"address": "bad-ip"}, "bad-item"],
                "ipv6": [],
            },
            {
                "name": "end0",
                "enabled": True,
                "ipv4": [{"address": "192.168.1.50"}, {"address": "192.168.1.50"}],
                "ipv6": [{"address": "fd00::50"}],
            },
            {
                "name": "eth1",
                "enabled": False,
                "ipv4": [{"address": "10.0.0.50"}],
                "ipv6": [],
            },
        ]
    )
    assert bridge_ips == {ipaddress.IPv4Address("172.17.0.1")}
    assert lan_ips == [
        ipaddress.IPv4Address("192.168.1.50"),
        ipaddress.IPv6Address("fd00::50"),
    ]

    fake_ifaddr = [
        SimpleNamespace(
            nice_name="end0",
            ips=[
                SimpleNamespace(ip="192.168.1.50"),
                SimpleNamespace(ip=("fd00::50", 0, 2)),
            ],
        )
    ]
    with patch(
        "custom_components.myhome.media_player_announce.ifaddr.get_adapters",
        return_value=fake_ifaddr,
    ):
        assert _load_live_ifaddr_adapters() == [("end0", ["192.168.1.50", "fd00::50"])]

    # _probe_outbound_source_ip: socket blocked, connect error, IPv4 & IPv6 success
    with patch(
        "custom_components.myhome.media_player_announce.socket.socket",
        side_effect=RuntimeError("SocketBlockedError"),
    ):
        assert _probe_outbound_source_ip(ipaddress.IPv4Address("192.168.1.5")) is None

    err_sock = MagicMock()
    err_sock.connect.side_effect = OSError("ENETUNREACH")
    with patch(
        "custom_components.myhome.media_player_announce.socket.socket",
        return_value=err_sock,
    ):
        assert _probe_outbound_source_ip(ipaddress.IPv4Address("192.168.1.5")) is None
    err_sock.close.assert_called_once()

    v6_sock = MagicMock()
    v6_sock.getsockname.return_value = ("fd00::50", 51234, 0, 0)
    with patch(
        "custom_components.myhome.media_player_announce.socket.socket",
        return_value=v6_sock,
    ) as sock_ctor:
        assert _probe_outbound_source_ip(ipaddress.IPv6Address("fd00::99")) == (
            ipaddress.IPv6Address("fd00::50")
        )
        assert sock_ctor.call_args.args[0] == socket.AF_INET6
    v6_sock.close.assert_called_once()

    # _discover_entity_ips across shared-device cast + dlna_dmr + vendor config entries
    assert _discover_entity_ips(hass, "media_player.nonexistent") == []
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    cast_cfg = MockConfigEntry(domain="cast", data={})
    cast_cfg.add_to_hass(hass)
    dlna_cfg = MockConfigEntry(
        domain="dlna_dmr",
        data={"url": "http://192.168.1.85:49152/description.xml", "host": "   "},
        options={"base_url": "http://[invalid"},
    )
    dlna_cfg.add_to_hass(hass)
    vendor_cfg = MockConfigEntry(
        domain="cambridge_audio",
        data={"host": "192.168.1.86", "ip_address": "127.0.0.1"},
    )
    vendor_cfg.add_to_hass(hass)

    dev = dev_reg.async_get_or_create(
        config_entry_id=dlna_cfg.entry_id,
        identifiers={("cast", "uuid_1")},
        configuration_url="http://192.168.1.86:8080/index.html",
    )

    # Entity without its own config_entry_id inherits dev.config_entry_id + dev.configuration_url
    cast_ent = ent_reg.async_get_or_create(
        "media_player",
        "cast",
        "uuid_1",
        device_id=dev.id,
        suggested_object_id="streamer_cast",
    )
    vendor_ent = ent_reg.async_get_or_create(
        "media_player",
        "cambridge_audio",
        "unit_1",
        config_entry=vendor_cfg,
        suggested_object_id="streamer_hw",
    )
    tmp_wiim_cfg = MockConfigEntry(domain="wiim", data={})
    tmp_wiim_cfg.add_to_hass(hass)
    orphan_ent = ent_reg.async_get_or_create(
        "media_player",
        "wiim",
        "wiim_1",
        config_entry=tmp_wiim_cfg,
        suggested_object_id="orphan_wiim",
    )
    with patch.object(hass.config_entries, "async_get_entry", return_value=None):
        assert _discover_entity_ips(hass, orphan_ent.entity_id) == []
    # Malformed URL with empty hostname (e.g. "http:///path") is ignored safely
    bad_url_cfg = MockConfigEntry(domain="dlna_dmr", data={"url": "http:///desc.xml"})
    bad_url_cfg.add_to_hass(hass)
    bad_url_ent = ent_reg.async_get_or_create(
        "media_player",
        "dlna_dmr",
        "bad_url_1",
        config_entry=bad_url_cfg,
        suggested_object_id="bad_url_dmr",
    )
    assert _discover_entity_ips(hass, bad_url_ent.entity_id) == []
    assert _discover_entity_ips(hass, cast_ent.entity_id) == [
        ipaddress.IPv4Address("192.168.1.86"),
        ipaddress.IPv4Address("192.168.1.85"),
    ]
    assert _discover_entity_ips(hass, vendor_ent.entity_id) == [
        ipaddress.IPv4Address("192.168.1.86"),
    ]

    # _extract_gateway_host: handles config_entry, handler.config_entry, OWNGateway, direct .host, and MagicMock
    mock_gw, mock_rt, _pool, _coord = _make_announce_env(hass)
    assert _extract_gateway_host(mock_rt, None) is None

    ce = MockConfigEntry(domain=DOMAIN, data={"host": " 192.168.1.5 "})
    assert _extract_gateway_host(mock_rt, ce) == "192.168.1.5"

    gw_with_own = SimpleNamespace(
        config_entry=SimpleNamespace(data={}),
        gateway=SimpleNamespace(host=None, address="192.168.1.6"),
    )
    assert _extract_gateway_host(MyHOMERuntimeData(gateway=gw_with_own), None) == "192.168.1.6"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_self_healing_lan_base_url_cascade_and_guardrails(
    hass: HomeAssistant,
) -> None:
    """Verify guardrails, HA Core frozen Network.adapters bypass, and 4-tier LAN IP resolution cascade."""
    import ipaddress

    from homeassistant.components.http import ApiConfig

    from custom_components.myhome.media_player_announce import (
        _async_resolve_announce_lan_base_url,
    )

    # 1. Guardrails: api=None, explicit internal_url, use_ssl=True, loopback-only server_host, healthy URL
    hass.config.internal_url = None
    hass.config.api = None
    assert await _async_resolve_announce_lan_base_url(hass) is None

    hass.config.internal_url = "https://ha.home.arpa:8123"
    hass.config.api = ApiConfig("172.30.232.1", "0.0.0.0", 8123, False)
    assert await _async_resolve_announce_lan_base_url(hass) is None

    hass.config.internal_url = None
    hass.config.api = ApiConfig("172.30.232.1", "0.0.0.0", 8123, True)
    assert await _async_resolve_announce_lan_base_url(hass) is None

    hass.config.api = ApiConfig("172.30.232.1", "127.0.0.1", 8123, False)
    with patch.object(hass, "http", SimpleNamespace(server_host=["127.0.0.1"]), create=True):
        assert await _async_resolve_announce_lan_base_url(hass) is None

    # Healthy LAN IP or non-IP hostname returns None without probing sockets
    hass.config.api = ApiConfig("192.168.1.50", "0.0.0.0", 8123, False)
    assert await _async_resolve_announce_lan_base_url(hass) is None

    with patch(
        "custom_components.myhome.media_player_announce.get_url",
        return_value="http://homeassistant.local:8123",
    ):
        assert await _async_resolve_announce_lan_base_url(hass) is None

    # User Linux LAN bridge br0 on 172.16.10.50 is respected (NOT treated as a Docker bridge)
    hass.config.components.add("network")
    hass.config.api = ApiConfig("172.16.10.50", "0.0.0.0", 8123, False)
    with patch(
        "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
        AsyncMock(
            return_value=[
                {
                    "name": "br0",
                    "enabled": True,
                    "ipv4": [{"address": "172.16.10.50", "network_prefix": 24}],
                    "ipv6": [],
                }
            ]
        ),
    ):
        assert await _async_resolve_announce_lan_base_url(hass) is None

    # 2. Tier 1 (Decoder IP route probe) heals HAOS docker0 172.30.232.1 -> IoT VLAN 192.168.20.50
    ent_reg = er.async_get(hass)
    dlna_entry = MockConfigEntry(
        domain="dlna_dmr",
        data={"url": "http://192.168.20.85:49152/desc.xml"},
    )
    dlna_entry.add_to_hass(hass)
    dec_ent = ent_reg.async_get_or_create(
        "media_player",
        "dlna_dmr",
        "dmr_iot",
        config_entry=dlna_entry,
        suggested_object_id="iot_dmr",
    )
    hass.config.api = ApiConfig("172.30.232.1", "0.0.0.0", 8123, False)

    def _probe_tier1(target: ipaddress.IPv4Address | ipaddress.IPv6Address):
        if str(target) == "192.168.20.85":
            return ipaddress.IPv4Address("192.168.20.50")
        return None

    with (
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[("lo", ["127.0.0.1"]), ("eth0.20", ["192.168.20.50"])],
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            side_effect=_probe_tier1,
        ),
    ):
        healed = await _async_resolve_announce_lan_base_url(
            hass,
            target_decoder=dec_ent.entity_id,
            decoder_id=dec_ent.entity_id,
            gateway_host="192.168.1.5",
        )
    assert healed == "http://192.168.20.50:8123"

    # 3. Tier 2 (MyHOME gateway IP & hostname resolution) heals Linux Docker 172.17.0.1 on port 80
    hass.config.api = ApiConfig("172.17.0.1", "0.0.0.0", 80, False)
    boot_docker_adapters = [
        {
            "name": "docker0",
            "enabled": True,
            "ipv4": [{"address": "172.17.0.1", "network_prefix": 16}],
            "ipv6": [],
        }
    ]

    def _probe_tier2(target: ipaddress.IPv4Address | ipaddress.IPv6Address):
        if str(target) == "192.168.1.5":
            return ipaddress.IPv4Address("192.168.1.50")
        return ipaddress.IPv4Address("172.17.0.1")

    with (
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(return_value=boot_docker_adapters),
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[
                ("docker0", ["172.17.0.1"]),
                ("end0", ["not-an-ip", "192.168.1.50"]),
            ],
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            side_effect=_probe_tier2,
        ),
    ):
        assert (
            await _async_resolve_announce_lan_base_url(
                hass,
                target_decoder=dec_ent.entity_id,
                gateway_host="192.168.1.5",
            )
            == "http://192.168.1.50"
        )
        # Also test gateway hostname resolution via loop.getaddrinfo
        with patch.object(
            hass.loop,
            "getaddrinfo",
            AsyncMock(return_value=_addrinfo_for("192.168.1.5", 80)),
        ):
            assert (
                await _async_resolve_announce_lan_base_url(
                    hass,
                    gateway_host="mh200n.local",
                )
                == "http://192.168.1.50"
            )

    # 4. Tier 3 & Frozen Network.adapters Regression:
    #    ha_network.async_get_source_ip returns frozen 172.30.32.1 on first call and valid
    #    192.168.1.50 on second call; direct UDP probe fails; gateway getaddrinfo raises OSError.
    hass.config.api = ApiConfig("172.30.32.1", "0.0.0.0", 8123, False)
    with (
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[],
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            return_value=None,
        ),
        patch.object(hass.loop, "getaddrinfo", AsyncMock(side_effect=OSError("NXDOMAIN"))),
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_source_ip",
            AsyncMock(side_effect=["172.30.32.1", "192.168.1.50"]),
        ),
    ):
        assert (
            await _async_resolve_announce_lan_base_url(
                hass, gateway_host="unresolvable.local"
            )
            == "http://192.168.1.50:8123"
        )

    # Direct Tier 3 mDNS UDP probe succeeds when decoder & gateway IPs are absent
    with (
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[],
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            side_effect=lambda t: (
                ipaddress.IPv4Address("192.168.1.51")
                if str(t) == "224.0.0.251"
                else None
            ),
        ),
    ):
        assert (
            await _async_resolve_announce_lan_base_url(hass)
            == "http://192.168.1.51:8123"
        )

    # 5. Tier 4 (Live ifaddr interface scan fallback: IPv4 preferred, IPv6 ULA fallback, None when isolated)
    hass.config.api = ApiConfig("127.0.0.1", "0.0.0.0", 8123, False)
    with (
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_source_ip",
            AsyncMock(return_value="172.30.32.1"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            return_value=None,
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[("end0", ["fd00::50", "192.168.1.52"])],
        ),
    ):
        assert (
            await _async_resolve_announce_lan_base_url(hass)
            == "http://192.168.1.52:8123"
        )

    with (
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_source_ip",
            AsyncMock(return_value="172.30.32.1"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            return_value=None,
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[("end0", ["fe80::1", "fd00::50"])],
        ),
    ):
        assert (
            await _async_resolve_announce_lan_base_url(hass)
            == "http://[fd00::50]:8123"
        )

    with (
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_source_ip",
            AsyncMock(return_value="127.0.0.1"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            return_value=None,
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[("docker0", ["172.30.232.1"])],
        ),
    ):
        assert await _async_resolve_announce_lan_base_url(hass) is None


@pytest.mark.asyncio
async def test_self_healing_end_to_end_merged_unmerged_ssrf_and_ma_preservation(
    hass: HomeAssistant,
) -> None:
    """End-to-end cold-boot healing for merged clips, unmerged signed /media/ paths, SSRF, and MA streams."""
    from homeassistant.components.http import ApiConfig

    gw, runtime, _pool, coord = _make_announce_env(hass)
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 1. Cold-boot HAOS docker0 (172.30.232.1) -> merged clip downloads local chime via trusted_hass_base
    #    and hands http://192.168.1.50:8123/api/myhome/announce/<token>.mp3 to decoder
    hass.config.internal_url = None
    hass.config.external_url = None
    hass.config.api = ApiConfig("172.30.232.1", "0.0.0.0", 8123, False)

    played_urls: list[str] = []
    downloaded_urls: list[str] = []

    async def _fake_exec_mp3(*args: Any, **_kwargs: Any) -> Any:
        with open(args[-1], "wb") as fh:
            fh.write(b"\xff" * 24000)
        proc = MagicMock(returncode=0)
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    def _local_session_factory(_hass: HomeAssistant) -> MagicMock:
        session = _fake_aiohttp_session([b"ID3localmp3"])
        orig_get = session.get

        def _record_get(u: str, **kw: Any) -> Any:
            downloaded_urls.append(u)
            return orig_get(u, **kw)

        session.get = MagicMock(side_effect=_record_get)
        return session

    async def _svc_play(domain: str, service: str, data: Any = None, **_kw: Any) -> None:
        if domain == "media_player" and service == "play_media" and data:
            url = str(data["media_content_id"])
            played_urls.append(url)
            hass.states.async_set(
                "media_player.dec1",
                MediaPlayerState.PLAYING,
                {"media_content_id": url},
            )
            hass.loop.call_soon(
                hass.states.async_set, "media_player.dec1", MediaPlayerState.IDLE
            )

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce._async_resolve_announce_lan_base_url",
            AsyncMock(return_value="http://192.168.1.50:8123"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce.asyncio.create_subprocess_exec",
            side_effect=_fake_exec_mp3,
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_get_clientsession",
            side_effect=_local_session_factory,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc_play),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="/local/speech.mp3",
                pre_announce_url="/local/chime.mp3",
                lead_in_ms=500,
            )
        )

    assert set(downloaded_urls) == {
        "http://192.168.1.50:8123/local/chime.mp3",
        "http://192.168.1.50:8123/local/speech.mp3",
    }
    assert len(played_urls) == 1
    assert played_urls[0].startswith("http://192.168.1.50:8123/api/myhome/announce/")
    assert "authSig" not in played_urls[0]

    # 2. Loopback api.local_ip (127.0.0.1) with NO external/cloud URL + unmerged signed /media/ clip:
    #    2-arg async_process_play_media_url raises HomeAssistantError, heals via allow_relative_url=True!
    hass.config.api = ApiConfig("127.0.0.1", "0.0.0.0", 8123, False)
    played_urls.clear()
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce._async_resolve_announce_lan_base_url",
            AsyncMock(return_value="http://192.168.1.50:8123"),
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_sign_path",
            side_effect=lambda _h, p, _t: f"{p}?authSig=signed_jwt",
            create=True,
        ),
        patch(
            "homeassistant.components.media_player.browse_media.async_sign_path",
            side_effect=lambda _h, p, _t: f"{p}?authSig=signed_jwt",
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_resolve_media",
            AsyncMock(return_value=SimpleNamespace(url="/media/local/doorbell.mp3")),
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_svc_play),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="media-source://media_source/local/doorbell.mp3",
                lead_in_ms=0,
            )
        )
    assert played_urls == ["http://192.168.1.50:8123/media/local/doorbell.mp3?authSig=signed_jwt"]

    # When healed_lan_base is None (host truly has no LAN IP yet) and local_ip is 127.0.0.1,
    # HomeAssistantError from async_process_play_media_url propagates cleanly
    # (HA Core <= 2026.10 uses English text; newer HA Core uses translation_key "no_url_available").
    with pytest.raises(
        HomeAssistantError,
        match=r"Unable to determine Home Assistant URL|no_url_available",
    ):
        await coord._async_resolve_media_url(
            message=None,
            tts_entity=None,
            language=None,
            tts_options=None,
            media_id="/local/chime.mp3",
            target_media_player="media_player.dec1",
            entity_id="media_player.zone_11",
            healed_lan_base=None,
        )

    # 3. Music Assistant /announcement/ stream URL is NEVER rewritten to HA port 8123
    MockConfigEntry(
        domain="music_assistant", data={"url": "http://192.168.1.60:8095"}
    ).add_to_hass(hass)
    ma_resolved = await coord._async_resolve_media_url(
        message=None,
        tts_entity=None,
        language=None,
        tts_options=None,
        media_id="http://192.168.1.60:8097/announcement/tts.flac",
        target_media_player="media_player.dec1",
        entity_id="media_player.zone_11",
        allow_ma_local=True,
        healed_lan_base="http://192.168.1.50:8123",
    )
    assert ma_resolved == "http://192.168.1.60:8097/announcement/tts.flac"

    # 4. SSRF bounds on trusted_hass_base: non-audio HA paths & external->healed redirects are blocked!
    with pytest.raises(ServiceValidationError) as exc_bad_path:
        await coord._async_resolve_media_url(
            message=None,
            tts_entity=None,
            language=None,
            tts_options=None,
            media_id="http://192.168.1.50:8123/api/config",
            target_media_player="media_player.dec1",
            entity_id="media_player.zone_11",
            healed_lan_base="http://192.168.1.50:8123",
        )
    assert exc_bad_path.value.translation_key == "announce_invalid_media_url"

    with (
        patch.object(
            hass.loop,
            "getaddrinfo",
            AsyncMock(return_value=_addrinfo_for("93.184.216.34", 443)),
        ),
        patch(
            "custom_components.myhome.media_player_announce._async_get_external_session",
            return_value=_fake_aiohttp_session(
                [],
                responses=[
                    (302, {"Location": "http://192.168.1.50:8123/local/secret.mp3"}, [])
                ],
            ),
        ),
        pytest.raises(_PrivateHostError, match="Blocked redirect to private or local address"),
    ):
        await _async_download_audio(
            hass,
            "https://cdn.example.com/public.mp3",
            trusted_hass_base="http://192.168.1.50:8123",
        )


@pytest.mark.asyncio
async def test_playback_start_timeout_diagnostics_and_dlna_short_clip_suppression(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify actionable redacted warnings on start timeout and false-alarm suppression for DLNA renderers."""
    import logging

    from custom_components.myhome.media_player_announce import (
        _likely_completed_short_poll_clip,
    )

    _gw, _runtime, _pool, coord = _make_announce_env(hass)
    ent_reg = er.async_get(hass)
    dlna_cfg = MockConfigEntry(domain="dlna_dmr", data={})
    dlna_cfg.add_to_hass(hass)
    dlna_ent = ent_reg.async_get_or_create(
        "media_player",
        "dlna_dmr",
        "dmr_1",
        config_entry=dlna_cfg,
        suggested_object_id="slow_dlna",
    )

    # 1. MyHOMEAnnounceAudioView.was_clip_fetched tracks GET 200 & 206, ignores HEAD & 416, clears on revoke/expire
    view = async_register_announce_audio_view(hass)
    tok1, path1 = view.store_clip(b"0123456789", ttl=30.0)
    assert view.was_clip_fetched(tok1) is False
    assert (await view.head(make_mocked_request("HEAD", path1), tok1)).status == 200
    assert view.was_clip_fetched(tok1) is False
    bad_range = make_mocked_request("GET", path1, headers={"Range": "bytes=50-60"})
    assert (await view.get(bad_range, tok1)).status == 416
    assert view.was_clip_fetched(tok1) is False
    part_range = make_mocked_request("GET", path1, headers={"Range": "bytes=0-3"})
    assert (await view.get(part_range, tok1)).status == 206
    assert view.was_clip_fetched(tok1) is True
    view.revoke_token(tok1)
    assert view.was_clip_fetched(tok1) is False

    # 2. Merged clip NEVER fetched by Cast decoder -> emits secret-redacted LOGGER.warning
    tok_unfetched, path_unfetched = view.store_clip(b"MP3DATA", ttl=30.0)
    unfetched_url = f"http://172.30.232.1:8123{path_unfetched}?authSig=eyJSECRET"
    hass.states.async_set("media_player.cast_speaker", MediaPlayerState.IDLE)
    caplog.set_level(logging.DEBUG, logger="custom_components.myhome")
    caplog.clear()

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_IDLE", 0.01),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()),
    ):
        await coord._async_wait_for_playback(
            "media_player.cast_speaker",
            "media_player.cast_speaker",
            token=tok_unfetched,
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=1.5,
            timeout=5.0,
            media_url=unfetched_url,
        )

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "media_player.cast_speaker (state=idle)" in warnings[0]
    assert "origin=http://172.30.232.1:8123" in warnings[0]
    assert f"{ANNOUNCE_AUDIO_URL_BASE}/[REDACTED].mp3?authSig=[REDACTED]" in warnings[0]
    assert "ephemeral clip was never fetched from Home Assistant" in warnings[0]
    assert tok_unfetched not in warnings[0]
    assert "eyJSECRET" not in warnings[0]

    # 3. Merged clip WAS fetched via HTTP GET by non-eventing DLNA renderer -> ZERO warning (DEBUG only)
    assert (await view.get(make_mocked_request("GET", path_unfetched), tok_unfetched)).status == 200
    assert view.was_clip_fetched(tok_unfetched) is True
    hass.states.async_set(dlna_ent.entity_id, MediaPlayerState.IDLE)
    caplog.clear()

    with (
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_IDLE", 0.01),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()),
    ):
        await coord._async_wait_for_playback(
            dlna_ent.entity_id,
            dlna_ent.entity_id,
            token=tok_unfetched,
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=1.5,
            timeout=5.0,
            media_url=f"http://192.168.1.50:8123{path_unfetched}",
        )

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert any(
        "fetched or completed" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.DEBUG
    )
    view.clear()

    # 4. _likely_completed_short_poll_clip conditions & unmerged timeout warning vs short DLNA suppression
    chime_url = "http://192.168.1.50:8123/local/chime.mp3"
    assert (
        _likely_completed_short_poll_clip(
            hass,
            dlna_ent.entity_id,
            media_url=None,
            pre_play_content_id=None,
            start_budget=8.0,
        )
        is False
    )
    assert (
        _likely_completed_short_poll_clip(
            hass,
            "media_player.cast_speaker",
            media_url=chime_url,
            pre_play_content_id=None,
            start_budget=8.0,
        )
        is False
    )
    hass.states.async_set(dlna_ent.entity_id, MediaPlayerState.OFF)
    assert (
        _likely_completed_short_poll_clip(
            hass,
            dlna_ent.entity_id,
            media_url=chime_url,
            pre_play_content_id=None,
            start_budget=8.0,
        )
        is False
    )
    # DLNA cached SetAVTransportURI without decoding MP3 duration (media_duration=None) -> NOT suppressed!
    hass.states.async_set(
        dlna_ent.entity_id,
        MediaPlayerState.IDLE,
        {"media_content_id": chime_url, "media_duration": None},
    )
    caplog.clear()
    with patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_IDLE", 0.01):
        await coord._async_wait_for_playback(
            dlna_ent.entity_id,
            dlna_ent.entity_id,
            token=None,
            pre_play_content_id=None,
            was_playing=False,
            merged_duration=None,
            timeout=5.0,
            media_url="://".join(
                ("http", "bob:topsecret@192.168.1.50:8123/local/chime.mp3?token=abc")
            ),
        )
    unmerged_warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(unmerged_warns) == 1
    assert "decoder never entered playing/buffering" in unmerged_warns[0]
    assert "topsecret" not in unmerged_warns[0]
    assert "token=abc" not in unmerged_warns[0]
    assert "origin=http://192.168.1.50:8123" in unmerged_warns[0]

    # Unchanged pre_play_content_id -> NOT suppressed
    hass.states.async_set(
        dlna_ent.entity_id,
        MediaPlayerState.IDLE,
        {"media_content_id": chime_url, "media_duration": 0.6},
    )
    assert (
        _likely_completed_short_poll_clip(
            hass,
            dlna_ent.entity_id,
            media_url=chime_url,
            pre_play_content_id=chime_url,
            start_budget=8.0,
        )
        is False
    )

    # DLNA loaded new chime_url AND decoded finite short duration (0.6s < 8.0s) -> suppressed (DEBUG only)
    caplog.clear()
    with patch("custom_components.myhome.media_player_announce.ANNOUNCE_START_BUDGET_IDLE", 1.0):
        orig_wait_for = asyncio.wait_for

        async def _fast_timeout(aw: Any, timeout: float | None = None) -> Any:
            aw.close()
            raise TimeoutError

        with patch(
            "custom_components.myhome.media_player_announce.asyncio.wait_for",
            side_effect=_fast_timeout,
        ):
            await coord._async_wait_for_playback(
                dlna_ent.entity_id,
                dlna_ent.entity_id,
                token=None,
                pre_play_content_id="http://192.168.1.50:8123/local/old.mp3",
                was_playing=False,
                merged_duration=None,
                timeout=5.0,
                media_url=chime_url,
            )
        _ = orig_wait_for
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.asyncio
async def test_who22_prepare_bus_rollback_fallback_echo_and_zone_lock_rescan(
    hass: HomeAssistant,
) -> None:
    """Cover WHO=22 _async_prepare_bus routing/rollback, stamp_fallback_area_echo rollback, and zone_locks rescan."""
    from homeassistant.const import CONF_MAC

    from custom_components.myhome.media_player import MyHOMEMediaPlayer
    from tests.conftest import attach_platform

    gw22, rt22, _pool22, coord22 = _make_announce_env(hass)
    gw22.profile_supports_who = MagicMock(side_effect=lambda who: who == 22)
    opts = {CONF_SOURCE_NAME.format(1): "Radio", CONF_SOURCE_NAME.format(2): "Streamer"}
    w11 = MyHOMEMediaPlayer(
        hass, "W11", None, "11#22", "22", "11", "BTicino", "Audio", gw22
    )
    w11.hass = hass
    w11.entity_id = "media_player.w11"
    w11.async_write_ha_state = MagicMock()
    entry_m = MagicMock(entry_id="e22_prep", data={CONF_MAC: gw22.mac}, options=dict(opts))
    entry_m.runtime_data = rt22
    attach_platform(w11, entry_m)
    rt22.media_players["media_player.w11"] = w11
    w11._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 1. stamp_fallback_area_echo rollback & success on area-0 WHO=22 zone ("06#22")
    w06 = MyHOMEMediaPlayer(
        hass, "W06", None, "06#22", "22", "06", "BTicino", "Audio", gw22
    )
    w06.hass = hass
    w06.entity_id = "media_player.w06"
    w06.async_write_ha_state = MagicMock()
    attach_platform(w06, entry_m)

    gw22.send = AsyncMock(side_effect=OSError("bus down"))
    with pytest.raises(OSError, match="bus down"):
        await coord22._async_send_frame(
            w06, w06._cmd_turn_on(), [], stamp_fallback_area_echo=True
        )
    gw22.send = AsyncMock(side_effect=lambda _cmd: _done_future())
    await coord22._async_send_frame(
        w06, w06._cmd_turn_on(), [], stamp_fallback_area_echo=True
    )

    # 2. WHO=22 _async_prepare_bus first-frame failure rolls back touched_envs & disconnected_envs
    call_idx = 0

    async def _fail_on_who22_disconnect(cmd: Any) -> asyncio.Future[float]:
        nonlocal call_idx
        call_idx += 1
        if str(cmd) == "*22*0#4#1*6##":
            raise OSError("who22 disconnect failed")
        return _done_future()

    gw22.send = AsyncMock(side_effect=_fail_on_who22_disconnect)
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
    ):
        with pytest.raises(OSError, match="who22 disconnect failed"):
            await coord22.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.w11",),
                    media_content_id="https://cdn.example.com/a.mp3",
                    lead_in_ms=0,
                )
            )

    # 3. WHO=22 _async_prepare_bus full route success + zone_locks rescan when media_players mutates mid-acquire
    gw22.send = AsyncMock(side_effect=lambda _cmd: _done_future())
    w11._attr_state = MediaPlayerState.OFF

    class _MutatingLock:
        def __init__(self, real_lock: asyncio.Lock) -> None:
            self._lock = real_lock
            self._mutated = False

        async def __aenter__(self) -> None:
            await self._lock.__aenter__()
            if not self._mutated:
                self._mutated = True
                w21 = MyHOMEMediaPlayer(
                    hass, "W21", None, "21#22", "22", "21", "BTicino", "Audio", gw22
                )
                w21.hass = hass
                w21.entity_id = "media_player.w21"
                w21.async_write_ha_state = MagicMock()
                attach_platform(w21, entry_m)
                rt22.media_players["media_player.w21"] = w21

        async def __aexit__(self, *exc: Any) -> None:
            await self._lock.__aexit__(*exc)

    w11._teardown_lock = _MutatingLock(asyncio.Lock())  # type: ignore[assignment]
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord22, "_async_wait_for_playback", AsyncMock()),
    ):
        await coord22.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.w11",),
                media_content_id="https://cdn.example.com/a.mp3",
                lead_in_ms=0,
            )
        )
    sent_who22 = [str(c.args[0]) for c in gw22.send.call_args_list]
    assert "*22*0#4#1*6##" in sent_who22
    assert "*22*1#4#1*2#2##" in sent_who22
    for z in rt22.media_players.values():
        z._cancel_auto_off()


@pytest.mark.asyncio
async def test_cross_module_cold_boot_power_cut_case_a_announce_and_case_bc_refusal(
    hass: HomeAssistant,
) -> None:
    """Combined E2E: Case A offline primary + fixed-vol Cast + 172.30.232.1 cold-boot healing, and Case B/C refusal."""
    import ipaddress

    from homeassistant.components.http import ApiConfig
    from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

    ent_reg = er.async_get(hass)
    ca_cfg = MockConfigEntry(domain="cambridge_audio", data={"host": "192.0.2.203"})
    ca_cfg.add_to_hass(hass)
    cast_cfg = MockConfigEntry(domain="cast", data={})
    cast_cfg.add_to_hass(hass)

    ca_ent = ent_reg.async_get_or_create(
        "media_player",
        "cambridge_audio",
        "ca_mxn10",
        config_entry=ca_cfg,
        suggested_object_id="cambridge_primary",
    )
    cast_ent = ent_reg.async_get_or_create(
        "media_player",
        "cast",
        "cast_mxn10",
        config_entry=cast_cfg,
        suggested_object_id="cast_companion",
    )

    gw = _make_gateway()
    gw_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": gw.mac, "host": "192.0.2.40"},
        options={
            CONF_SOURCE_NAME.format(1): "Radio",
            CONF_SOURCE_NAME.format(2): "Cambridge",
        },
        title="MH200 Gateway",
    )
    gw_entry.add_to_hass(hass)
    runtime = MyHOMERuntimeData(gateway=gw)
    gw_entry.runtime_data = runtime
    pool = DecoderPool(
        hass,
        {ca_ent.entity_id: 2},
        pre_gain_map={ca_ent.entity_id: 20},
        companion_map={ca_ent.entity_id: cast_ent.entity_id},
    )
    runtime.decoder_pool = pool
    coord = AnnouncementCoordinator(
        hass, runtime, config_entry=gw_entry, entry_title="MH200 Gateway"
    )
    runtime.announcement_coordinator = coord

    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z11.platform.config_entry = gw_entry
    z11._attr_state = MediaPlayerState.OFF
    z11._attr_source = "Radio"
    z11._attr_volume_level = 8 / 31.0

    # 1. Exact power-cut incident:
    #    - cambridge_audio primary is unavailable on stale IP with stale is_volume_muted=True & pre_gain=20
    #    - cast companion is OFF with fixed line-out features (NO VOLUME_SET)
    #    - HA Core froze api.local_ip to HAOS docker0 172.30.232.1 while live LAN IP is 192.0.2.131
    primary_feats = int(
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.PLAY_MEDIA
    )
    cast_fixed_feats = int(
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
    )
    hass.states.async_set(
        ca_ent.entity_id,
        STATE_UNAVAILABLE,
        {
            "is_volume_muted": True,
            "volume_level": 0.3,
            ATTR_SUPPORTED_FEATURES: primary_feats,
        },
    )
    hass.states.async_set(
        cast_ent.entity_id,
        MediaPlayerState.OFF,
        {
            "is_volume_muted": False,
            ATTR_SUPPORTED_FEATURES: cast_fixed_feats,
        },
    )

    # Unit check: _muted_decoder_entities ignores unavailable/unknown entities with stale is_volume_muted=True
    assert _muted_decoder_entities(hass, ca_ent.entity_id, cast_ent.entity_id) == []
    hass.states.async_set(ca_ent.entity_id, STATE_UNKNOWN, {"is_volume_muted": True})
    assert _muted_decoder_entities(hass, ca_ent.entity_id, cast_ent.entity_id) == []
    hass.states.async_set(
        ca_ent.entity_id,
        STATE_UNAVAILABLE,
        {
            "is_volume_muted": True,
            "volume_level": 0.3,
            ATTR_SUPPORTED_FEATURES: primary_feats,
        },
    )

    hass.config.internal_url = None
    hass.config.external_url = None
    hass.config.components.add("network")
    hass.config.api = ApiConfig("172.30.232.1", "0.0.0.0", 8123, False)

    svc_calls: list[tuple[str, str, dict[str, Any]]] = []
    downloaded_urls: list[str] = []

    async def _fake_ffmpeg(*args: Any, **_kw: Any) -> Any:
        with open(args[-1], "wb") as fh:
            fh.write(b"\xff" * 24000)
        proc = MagicMock(returncode=0)
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    def _local_session(_hass: HomeAssistant) -> MagicMock:
        sess = _fake_aiohttp_session([b"ID3mp3"])
        orig_get = sess.get

        def _rec(u: str, **kw: Any) -> Any:
            downloaded_urls.append(u)
            return orig_get(u, **kw)

        sess.get = MagicMock(side_effect=_rec)
        return sess

    async def _fake_svc(
        domain: str, service: str, data: Any = None, **_kw: Any
    ) -> None:
        payload = dict(data or {})
        svc_calls.append((domain, service, payload))
        if domain == "media_player" and payload.get("entity_id") == cast_ent.entity_id:
            if service == "turn_on":
                hass.states.async_set(
                    cast_ent.entity_id,
                    MediaPlayerState.IDLE,
                    {
                        "app_id": CAST_DEFAULT_RECEIVER_APP_ID,
                        ATTR_SUPPORTED_FEATURES: cast_fixed_feats,
                    },
                )
            elif service == "play_media":
                url = str(payload["media_content_id"])
                hass.states.async_set(
                    cast_ent.entity_id,
                    MediaPlayerState.PLAYING,
                    {
                        "media_content_id": url,
                        "app_id": CAST_DEFAULT_RECEIVER_APP_ID,
                        ATTR_SUPPORTED_FEATURES: cast_fixed_feats,
                    },
                )
                hass.loop.call_soon(
                    hass.states.async_set,
                    cast_ent.entity_id,
                    MediaPlayerState.IDLE,
                    {
                        "media_content_id": url,
                        "app_id": CAST_DEFAULT_RECEIVER_APP_ID,
                        ATTR_SUPPORTED_FEATURES: cast_fixed_feats,
                    },
                )

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_IDLE_DEBOUNCE", 0.0),
        patch("custom_components.myhome.media_player_announce.ANNOUNCE_TAIL_OUT_DELAY", 0.0),
        patch("custom_components.myhome.media_player_announce.asyncio.sleep", AsyncMock()),
        patch(
            "custom_components.myhome.media_player_announce.ha_network.async_get_adapters",
            AsyncMock(
                return_value=[
                    {
                        "name": "docker0",
                        "enabled": True,
                        "ipv4": [{"address": "172.30.232.1", "network_prefix": 23}],
                        "ipv6": [],
                    }
                ]
            ),
        ),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[
                ("docker0", ["172.30.232.1"]),
                ("end0", ["192.0.2.131"]),
            ],
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            return_value=ipaddress.IPv4Address("192.0.2.131"),
        ),
        patch(
            "custom_components.myhome.media_player_announce._resolve_ffmpeg_binary",
            AsyncMock(return_value="/usr/bin/ffmpeg"),
        ),
        patch(
            "custom_components.myhome.media_player_announce.asyncio.create_subprocess_exec",
            side_effect=_fake_ffmpeg,
        ),
        patch(
            "custom_components.myhome.media_player_announce.async_get_clientsession",
            side_effect=_local_session,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_svc),
    ):
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="/local/speech.mp3",
                pre_announce_url="/local/chime.mp3",
                volume=0.6,
                restore=True,
            )
        )

    # Zero calls of ANY kind (turn_on, volume_set, volume_mute, play_media, media_stop) hit offline primary!
    primary_calls = [c for c in svc_calls if c[2].get("entity_id") == ca_ent.entity_id]
    assert primary_calls == []
    # Fixed-volume Cast received turn_on, play_media (with healed 192.0.2.131 URL!), and media_stop — zero volume_set/volume_mute
    cast_services = [c[1] for c in svc_calls if c[2].get("entity_id") == cast_ent.entity_id]
    assert cast_services == ["turn_on", "play_media", "media_stop"]
    play_call = next(c[2] for c in svc_calls if c[1] == "play_media")
    assert str(play_call["media_content_id"]).startswith(
        "http://192.0.2.131:8123/api/myhome/announce/"
    )
    assert "172.30.232.1" not in str(play_call["media_content_id"])
    assert set(downloaded_urls) == {
        "http://192.0.2.131:8123/local/chime.mp3",
        "http://192.0.2.131:8123/local/speech.mp3",
    }
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._attr_volume_level == pytest.approx(8 / 31.0)
    assert pool.is_borrowed(ca_ent.entity_id) is False

    # 2. Case B (primary idle + companion unavailable) -> announce_no_compatible_decoders, zero SCS frames!
    gw.send.reset_mock()
    hass.states.async_set(ca_ent.entity_id, MediaPlayerState.IDLE)
    hass.states.async_set(cast_ent.entity_id, STATE_UNAVAILABLE)
    with pytest.raises(ServiceValidationError) as exc_case_b:
        await coord.async_announce(
            AnnouncementRequest(
                target_zones=("media_player.zone_11",),
                media_content_id="https://cdn.example.com/msg.mp3",
                lead_in_ms=0,
            )
        )
    assert exc_case_b.value.translation_key == "announce_no_compatible_decoders"
    gw.send.assert_not_awaited()

    # 3. Case C (single-entity decoder unavailable / unknown) -> announce_no_compatible_decoders, zero SCS frames!
    single_pool = DecoderPool(hass, {"media_player.single_dec": 2})
    runtime.decoder_pool = single_pool
    for dead_state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        gw.send.reset_mock()
        hass.states.async_set("media_player.single_dec", dead_state)
        with pytest.raises(ServiceValidationError) as exc_case_c:
            await coord.async_announce(
                AnnouncementRequest(
                    target_zones=("media_player.zone_11",),
                    media_content_id="https://cdn.example.com/msg.mp3",
                    lead_in_ms=0,
                )
            )
        assert exc_case_c.value.translation_key == "announce_no_compatible_decoders"
        gw.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_tier2_gateway_dns_timeout_falls_through_and_tts_proxy_redaction(hass):
    """Tier 2 hostname getaddrinfo timeout falls through cleanly and _redact_url_secrets masks /api/tts_proxy/."""
    import ipaddress

    from homeassistant.components.http import ApiConfig

    from custom_components.myhome.media_player_announce import (
        _async_resolve_announce_lan_base_url,
        _redact_url_secrets,
    )

    # 1. TTS proxy path token redaction alongside announce token, authSig, and userinfo
    assert (
        _redact_url_secrets(
            "http://user:pass@192.0.2.131:8123/api/tts_proxy/secret_hash_98765.mp3?authSig=eyJ0eXAi"
        )
        == "http://[REDACTED]@192.0.2.131:8123/api/tts_proxy/[REDACTED]?authSig=[REDACTED]"
    )

    # 2. Tier 2 DNS timeout on hostname gateway falls through cleanly to Tier 3/4
    hass.config.internal_url = None
    hass.config.api = ApiConfig("172.30.232.1", "0.0.0.0", 8123, False)

    async def _slow_dns(*_args, **_kwargs):
        raise TimeoutError("DNS timeout")

    with (
        patch.object(hass.loop, "getaddrinfo", side_effect=_slow_dns),
        patch(
            "custom_components.myhome.media_player_announce._load_live_ifaddr_adapters",
            return_value=[("docker0", ["172.30.232.1"]), ("end0", ["192.0.2.131"])],
        ),
        patch(
            "custom_components.myhome.media_player_announce._probe_outbound_source_ip",
            return_value=ipaddress.IPv4Address("192.0.2.131"),
        ),
    ):
        healed = await _async_resolve_announce_lan_base_url(
            hass,
            gateway_host="mh200.local",
        )
    assert healed == "http://192.0.2.131:8123"








