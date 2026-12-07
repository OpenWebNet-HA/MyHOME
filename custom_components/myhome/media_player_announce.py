"""Native audio announcement engine for MyHOME Dynamic Proxy media players.

Provides ``MediaPlayerEntityFeature.MEDIA_ANNOUNCE`` and the ``myhome.announce``
domain action: per-gateway serialization, 50 ms multi-target ``tts.speak``
coalescing, deterministic ``written`` future bus synchronization, optional async
``ffmpeg`` single-stream audio merging served from an ephemeral token-protected
``HomeAssistantView``, Music Assistant ``sync_group`` zero-dissolution pause and
resume, and guaranteed ``finally:`` hardware and ``DecoderPool`` restoration.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import ipaddress
import math
import os
import posixpath
import re
import secrets
import shutil
import socket
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver, ResolveResult
from homeassistant.components.media_player.browse_media import (
    async_process_play_media_url,
)
from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.components.media_source import async_resolve_media, is_media_source_id
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    EVENT_HOMEASSISTANT_CLOSE,
    EVENT_HOMEASSISTANT_STOP,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.network import NoURLAvailableError, get_url, is_hass_url
from homeassistant.util import ssl as ssl_util
from homeassistant.util.hass_dict import HassKey
from OWNd.message import OWNSoundCommand

from .command_delivery import COMMAND_DELIVERY_TIMEOUT, _consume_future_exception
from .const import (
    ANNOUNCE_COALESCE_WINDOW,
    COLD_ANNOUNCE_LEAD_IN_MS,
    DATA_ANNOUNCE_AUDIO_VIEW,
    DATA_ANNOUNCE_HTTP_SESSION,
    DEFAULT_ANNOUNCE_LEAD_IN_MS,
    DEFAULT_ANNOUNCE_TIMEOUT,
    DEFAULT_RELAY_SETTLE_DELAY,
    DOMAIN,
    LOGGER,
    MAX_PENDING_ANNOUNCEMENTS,
)
from .media_player_power import DECODER_PLAYING_STATES
from .media_player_routing import routing_address, zone_environment

if TYPE_CHECKING:
    from .data import MyHOMEConfigEntry, MyHOMERuntimeData
    from .media_player import MyHOMEMediaPlayer

ANNOUNCE_AUDIO_URL_BASE = "/api/myhome/announce"
MAX_ANNOUNCE_CLIPS = 8
MAX_ANNOUNCE_CLIP_BYTES = 32 * 1024 * 1024
MIN_ANNOUNCE_CLIP_TTL = 10.0
MAX_AUDIO_DOWNLOAD_BYTES = 25 * 1024 * 1024
MAX_AUDIO_REDIRECTS = 5
AUDIO_DOWNLOAD_TIMEOUT = 15.0
FFMPEG_TIMEOUT = 30.0
ANNOUNCE_START_BUDGET_IDLE = 8.0
ANNOUNCE_START_BUDGET_SWITCH = 12.0
ANNOUNCE_IDLE_DEBOUNCE = 0.5
ANNOUNCE_TAIL_OUT_DELAY = 0.35
ANNOUNCE_RESTORE_BUS_TIMEOUT = 10.0
CAST_DEFAULT_RECEIVER_APP_ID = "CC1AD845"
_DECODER_COLD_STATES = frozenset({MediaPlayerState.OFF, "standby"})
_CAST_IDLE_APP_IDS = frozenset({"", "E8C28D3C"})
_EPHEMERAL_URL_MARKERS = ("/api/tts_proxy/", f"{ANNOUNCE_AUDIO_URL_BASE}/")
_ALLOWED_HASS_AUDIO_PREFIXES = ("/api/tts_proxy/", "/local/", "/media/")
_PLAYLIST_PREFIXES = (b"ffconcat", b"#extm3u")
_DECODER_PLAYING_STATES = DECODER_PLAYING_STATES
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}
_DATA_ANNOUNCE_HTTP_SESSION_UNSUB: HassKey[CALLBACK_TYPE] = HassKey(
    f"{DOMAIN}_announce_http_session_unsub"
)
_REDACT_ANNOUNCE_TOKEN_RE = re.compile(
    rf"{re.escape(ANNOUNCE_AUDIO_URL_BASE)}/[^/\s'\"]+\.mp3"
)
_REDACT_QUERY_SECRET_RE = re.compile(
    r"(?<=[?&])([^=&\s'\"]*(?:sig|token|key|pass|secret|auth|cred)[^=&\s'\"]*)=[^&\s'\"]+",
    re.IGNORECASE,
)
_REDACT_USERINFO_RE = re.compile(r"://[^/\s@]+@")


class _InvalidMediaUrlError(ValueError):
    """Caller-supplied audio URL is malformed, uses an unsupported scheme, or is a playlist."""


class _PrivateHostError(ValueError):
    """Target URL or DNS resolution points to a blocked private, local, or multicast address."""


@dataclass(frozen=True)
class ZoneAnnouncementSnapshot:
    """Pre-announcement hardware and proxy state captured for one audio zone."""

    entity_id: str
    where: str
    environment: str | None
    was_on: bool
    was_parked: bool
    temporarily_silenced: bool
    source_num: int | None
    volume_level: float | None
    is_muted: bool
    active_decoder: str | None
    had_pending_off: bool = False
    source_known: bool = False


@dataclass(frozen=True)
class UpstreamPlaybackSnapshot:
    """Pre-announcement upstream playback context used for clean pause and resume."""

    ma_queue_entities: tuple[str, ...]
    decoder_was_playing: bool
    replay_url: str | None
    replay_content_type: str | None
    replay_position: float | None
    replay_seekable: bool
    pre_play_content_id: str | None


@dataclass(frozen=True)
class AnnouncementRequest:
    """Normalized announcement job executed by :class:`AnnouncementCoordinator`."""

    target_zones: tuple[str, ...]
    message: str | None = None
    tts_entity: str | None = None
    language: str | None = None
    tts_options: dict[str, Any] | None = None
    media_content_id: str | None = None
    media_content_type: str = MediaType.MUSIC
    pre_announce_url: str | None = None
    volume: float | None = None
    restore: bool = True
    lead_in_ms: int | None = None
    timeout: float = DEFAULT_ANNOUNCE_TIMEOUT
    from_music_assistant: bool = False


@dataclass
class _CoalesceBucket:
    """Pending 50 ms coalescing group for concurrent ``play_media(announce=True)`` calls."""

    zones: list[str]
    request: AnnouncementRequest
    from_music_assistant: bool = False
    waiters: list[asyncio.Future[None]] = field(default_factory=list)
    timer: CALLBACK_TYPE | None = None


@dataclass
class _BusMutations:
    """Hardware and decoder mutations actually issued during announcement preparation."""

    touched_envs: set[str] = field(default_factory=set)
    unmuted_decoders: list[str] = field(default_factory=list)
    silenced_zones: set[str] = field(default_factory=set)
    woken_zones: set[str] = field(default_factory=set)
    volume_changed_zones: set[str] = field(default_factory=set)


def _redact_url_secrets(text: str) -> str:
    """Mask ephemeral announce tokens, query auth secrets, and URL credentials."""
    redacted = _REDACT_ANNOUNCE_TOKEN_RE.sub(
        f"{ANNOUNCE_AUDIO_URL_BASE}/[REDACTED].mp3", text
    )
    redacted = _REDACT_QUERY_SECRET_RE.sub(r"\1=[REDACTED]", redacted)
    return _REDACT_USERINFO_RE.sub("://[REDACTED]@", redacted)


def _is_safe_decimal(value: str) -> bool:
    """Return True for bounded ASCII decimal integers safe for ``int()``."""
    return value.isascii() and value.isdecimal() and len(value) <= 16


def _parse_byte_range(header: str, total: int) -> tuple[int, int] | None:
    """Parse a single RFC 9110 ``bytes=...`` Range header for ``total`` bytes."""
    if total <= 0 or not header.startswith("bytes="):
        return None
    spec = header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    if start_s == "":
        if not _is_safe_decimal(end_s):
            return None
        suffix = int(end_s)
        if suffix <= 0:
            return None
        return (max(0, total - suffix), total - 1)
    if not _is_safe_decimal(start_s):
        return None
    start = int(start_s)
    if start >= total:
        return None
    if end_s == "":
        return (start, total - 1)
    if not _is_safe_decimal(end_s):
        return None
    end = min(int(end_s), total - 1)
    return (start, end) if end >= start else None


class MyHOMEAnnounceAudioView(HomeAssistantView):
    """Ephemeral, token-protected HTTP endpoint serving merged announcement MP3s."""

    url = f"{ANNOUNCE_AUDIO_URL_BASE}/{{token}}.mp3"
    name = "api:myhome:announce_audio"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialise the in-memory ephemeral clip registry."""
        self._hass = hass
        self._clips: dict[str, tuple[bytes, float]] = {}
        self._expiry_unsubs: dict[str, CALLBACK_TYPE] = {}
        self._registered = False
        self._unsub_stop: CALLBACK_TYPE | None = None
        self._ensure_stop_listener()

    @callback
    def _ensure_stop_listener(self) -> None:
        """Subscribe :meth:`clear` to ``EVENT_HOMEASSISTANT_STOP`` if not armed."""
        if self._unsub_stop is not None:
            return

        @callback
        def _on_stop(_event: Event) -> None:
            self._unsub_stop = None
            self.clear()

        self._unsub_stop = self._hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, _on_stop
        )

    def _purge_expired(self) -> None:
        """Drop expired audio clips and cancel any associated expiry timers."""
        now = time.monotonic()
        expired = [tok for tok, (_, exp) in self._clips.items() if exp <= now]
        for tok in expired:
            self.revoke_token(tok)

    def _total_bytes(self) -> int:
        """Return total bytes currently held across all stored clips."""
        return sum(len(data) for data, _ in self._clips.values())

    def store_clip(self, audio_bytes: bytes, ttl: float) -> tuple[str, str]:
        """Store ``audio_bytes`` under a cryptographic token and return ``(token, url_path)``."""
        if len(audio_bytes) > MAX_ANNOUNCE_CLIP_BYTES:
            raise ValueError(
                f"Merged announcement clip exceeds {MAX_ANNOUNCE_CLIP_BYTES} byte safety limit"
            )
        self._ensure_stop_listener()
        self._purge_expired()
        while self._clips and (
            len(self._clips) >= MAX_ANNOUNCE_CLIPS
            or self._total_bytes() + len(audio_bytes) > MAX_ANNOUNCE_CLIP_BYTES
        ):
            oldest = next(iter(self._clips))
            self.revoke_token(oldest)
        effective_ttl = max(MIN_ANNOUNCE_CLIP_TTL, ttl)
        token = secrets.token_urlsafe(32)
        self._clips[token] = (audio_bytes, time.monotonic() + effective_ttl)

        @callback
        def _on_expire(_now: Any) -> None:
            self._expiry_unsubs.pop(token, None)
            self._clips.pop(token, None)

        self._expiry_unsubs[token] = async_call_later(
            self._hass, effective_ttl, _on_expire
        )
        return token, f"{ANNOUNCE_AUDIO_URL_BASE}/{token}.mp3"

    @callback
    def revoke_token(self, token: str) -> None:
        """Immediately remove ``token`` and cancel its expiry timer."""
        unsub = self._expiry_unsubs.pop(token, None)
        if unsub is not None:
            unsub()
        self._clips.pop(token, None)

    @callback
    def clear(self) -> None:
        """Revoke all stored clips, cancel expiry timers, and detach stop listener."""
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        for token in set(self._clips) | set(self._expiry_unsubs):
            self.revoke_token(token)

    def _lookup(self, token: str) -> bytes | None:
        """Return active bytes for ``token`` or ``None`` if malformed/absent/expired."""
        if not _TOKEN_RE.fullmatch(token):
            return None
        entry = self._clips.get(token)
        if entry is None:
            return None
        data, expires = entry
        if expires <= time.monotonic():
            self.revoke_token(token)
            return None
        return data

    async def head(self, request: web.Request, token: str) -> web.StreamResponse:
        """Respond to ``HEAD`` probes required by Cast and DLNA renderers."""
        data = self._lookup(token)
        if data is None:
            return web.Response(status=404, headers=_NO_STORE_HEADERS)
        return web.Response(
            status=200,
            headers={
                "Content-Type": "audio/mpeg",
                "Content-Length": str(len(data)),
                "Accept-Ranges": "bytes",
                **_NO_STORE_HEADERS,
            },
        )

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        """Serve full or byte-range MP3 audio for ``token``."""
        data = self._lookup(token)
        if data is None:
            return web.Response(status=404, headers=_NO_STORE_HEADERS)
        total = len(data)
        range_header = request.headers.get("Range")
        if range_header:
            parsed = _parse_byte_range(range_header, total)
            if parsed is None:
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{total}", **_NO_STORE_HEADERS},
                )
            start, end = parsed
            chunk = data[start : end + 1]
            return web.Response(
                status=206,
                body=chunk,
                headers={
                    "Content-Type": "audio/mpeg",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Accept-Ranges": "bytes",
                    **_NO_STORE_HEADERS,
                },
            )
        return web.Response(
            status=200,
            body=data,
            headers={
                "Content-Type": "audio/mpeg",
                "Content-Length": str(total),
                "Accept-Ranges": "bytes",
                **_NO_STORE_HEADERS,
            },
        )


@callback
def async_register_announce_audio_view(hass: HomeAssistant) -> MyHOMEAnnounceAudioView:
    """Register the singleton :class:`MyHOMEAnnounceAudioView` once per HA instance."""
    existing = hass.data.get(DATA_ANNOUNCE_AUDIO_VIEW)
    if isinstance(existing, MyHOMEAnnounceAudioView):
        view = existing
        view._ensure_stop_listener()
    else:
        view = MyHOMEAnnounceAudioView(hass)
        hass.data[DATA_ANNOUNCE_AUDIO_VIEW] = view
    if not view._registered:
        http = getattr(hass, "http", None)
        if http is not None:
            http.register_view(view)
            view._registered = True
    return view


async def _resolve_ffmpeg_binary(hass: HomeAssistant) -> str | None:
    """Locate the host ``ffmpeg`` binary without hard-importing HA's ffmpeg component."""
    components = getattr(getattr(hass, "config", None), "components", ())
    if "ffmpeg" in components:
        ffmpeg_mod = sys.modules.get("homeassistant.components.ffmpeg")
        get_manager = getattr(ffmpeg_mod, "get_ffmpeg_manager", None)
        if callable(get_manager):
            with contextlib.suppress(KeyError, ValueError):
                manager = get_manager(hass)
                binary = getattr(manager, "binary", None)
                if isinstance(binary, str) and binary:
                    return binary
    return await hass.async_add_executor_job(shutil.which, "ffmpeg")


def _is_global_ip_str(ip_str: str) -> bool:
    """Return True only when ``ip_str`` parses to a globally routable unicast IP."""
    clean = ip_str.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def _is_local_or_private_host(hostname: str) -> bool:
    """Return True if ``hostname`` is loopback, private, link-local, multicast, or local-only."""
    host = hostname.strip().rstrip(".").lower()
    if not host or host.endswith((".local", ".localhost", ".internal")):
        return True
    clean = host.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return "." not in host
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not addr.is_global or addr.is_multicast


class _ValidatedPublicResolver(AbstractResolver):
    """Connect-time DNS resolver enforcing public-unicast SSRF bounds."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[ResolveResult]:
        """Resolve ``host`` and reject unless every address is globally routable."""
        if _is_local_or_private_host(host):
            raise _PrivateHostError("Blocked download from private or local address")
        infos = await self._loop.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM,
            family=family,
        )
        if not infos:
            raise _PrivateHostError("Audio host resolved to no addresses")
        results: list[ResolveResult] = []
        for fam, _socktype, proto, _canon, sockaddr in infos:
            ip_str = str(sockaddr[0])
            if not _is_global_ip_str(ip_str):
                raise _PrivateHostError(
                    "Blocked download from private or local address"
                )
            results.append(
                {
                    "hostname": host,
                    "host": ip_str,
                    "port": int(sockaddr[1]),
                    "family": int(fam),
                    "proto": int(proto),
                    "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
                }
            )
        return results

    async def close(self) -> None:
        """No persistent resolver resources to close."""


@callback
def _async_get_external_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    """Return a cached external ``ClientSession`` with connect-time SSRF validation."""
    existing = hass.data.get(DATA_ANNOUNCE_HTTP_SESSION)
    if existing is not None and not existing.closed:
        return existing
    loop = getattr(hass, "loop", None) or asyncio.get_running_loop()
    connector = aiohttp.TCPConnector(
        resolver=_ValidatedPublicResolver(loop),
        ssl=ssl_util.client_context(),
        use_dns_cache=False,
    )
    session = aiohttp.ClientSession(connector=connector)
    hass.data[DATA_ANNOUNCE_HTTP_SESSION] = session

    old_unsub = hass.data.pop(_DATA_ANNOUNCE_HTTP_SESSION_UNSUB, None)
    if old_unsub is not None:
        old_unsub()

    async def _on_close(_event: Event) -> None:
        hass.data.pop(_DATA_ANNOUNCE_HTTP_SESSION_UNSUB, None)
        await async_close_announce_http_session(hass)

    hass.data[_DATA_ANNOUNCE_HTTP_SESSION_UNSUB] = hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_CLOSE, _on_close
    )
    return session


async def async_close_announce_http_session(hass: HomeAssistant) -> None:
    """Close and clear the cached SSRF-hardened external announcement session."""
    unsub = hass.data.pop(_DATA_ANNOUNCE_HTTP_SESSION_UNSUB, None)
    if unsub is not None:
        unsub()
    session = hass.data.pop(DATA_ANNOUNCE_HTTP_SESSION, None)
    if session is not None and not session.closed:
        await session.close()


async def _async_validate_download_url(
    hass: HomeAssistant,
    url: str,
    *,
    allow_hass: bool = True,
    is_redirect: bool = False,
) -> bool:
    """Enforce HTTP(S) scheme, HA audio path allowlist, and DNS-resolved SSRF bounds.

    Returns ``True`` when ``url`` targets this Home Assistant instance (and is
    allowed), or ``False`` for validated external public hosts.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise _InvalidMediaUrlError(
            "Unsupported redirect URL" if is_redirect else "Unsupported audio URL scheme"
        )
    try:
        port = parsed.port
    except ValueError as err:
        raise _InvalidMediaUrlError("Invalid port in audio URL") from err
    if is_hass_url(hass, url):
        if not allow_hass:
            raise _PrivateHostError("Blocked redirect to private or local address")
        norm_path = posixpath.normpath(unquote(parsed.path).replace("\\", "/"))
        if not norm_path.startswith(_ALLOWED_HASS_AUDIO_PREFIXES):
            raise _InvalidMediaUrlError("Blocked Home Assistant URL outside audio paths")
        return True
    if _is_local_or_private_host(parsed.hostname):
        raise _PrivateHostError(
            "Blocked redirect to private or local address"
            if is_redirect
            else "Blocked download from private or local address"
        )
    effective_port = port or (443 if parsed.scheme == "https" else 80)
    loop = getattr(hass, "loop", None) or asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            parsed.hostname,
            effective_port,
            type=socket.SOCK_STREAM,
        )
    except OSError as err:
        raise ValueError(f"Unable to resolve audio host: {err}") from err
    if not infos:
        raise _PrivateHostError("Audio host resolved to no addresses")
    for _fam, _socktype, _proto, _canon, sockaddr in infos:
        if not _is_global_ip_str(str(sockaddr[0])):
            raise _PrivateHostError(
                "Blocked redirect to private or local address"
                if is_redirect
                else "Blocked download from private or local address"
            )
    return False


async def _async_download_audio(hass: HomeAssistant, url: str) -> bytes:
    """Download audio bytes from an ``http://`` or ``https://`` URL with safety bounds."""
    is_ha = await _async_validate_download_url(hass, url)
    allow_hass = is_ha
    timeout = aiohttp.ClientTimeout(total=AUDIO_DOWNLOAD_TIMEOUT)
    current_url = url

    for _ in range(MAX_AUDIO_REDIRECTS + 1):
        session = (
            async_get_clientsession(hass)
            if is_ha
            else _async_get_external_session(hass)
        )
        async with session.get(
            current_url, timeout=timeout, allow_redirects=False
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                next_url = urljoin(current_url, location) if location else ""
                is_ha = await _async_validate_download_url(
                    hass, next_url, allow_hass=allow_hass, is_redirect=True
                )
                allow_hass = is_ha
                current_url = next_url
                continue
            resp.raise_for_status()
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > MAX_AUDIO_DOWNLOAD_BYTES:
                    raise ValueError("Announcement audio exceeds 25 MB safety limit")
            if not buf:
                raise ValueError("Announcement audio response is empty")
            head = bytes(buf[:32]).lstrip().lower()
            if head.startswith(_PLAYLIST_PREFIXES):
                raise _InvalidMediaUrlError(
                    "Announcement audio payload must not be a playlist"
                )
            return bytes(buf)

    raise ValueError("Announcement audio exceeded maximum redirect hops")


def _write_temp_clips(clips: list[tuple[str, bytes]]) -> tuple[str, list[str]]:
    """Create a temporary directory and write downloaded clips off the event loop."""
    tmpdir = tempfile.mkdtemp(prefix="myhome_announce_")
    paths: list[str] = []
    for name, payload in clips:
        path = os.path.join(tmpdir, name)
        with open(path, "wb") as fh:
            fh.write(payload)
        paths.append(path)
    return tmpdir, paths


def _read_file_bytes(path: str) -> bytes:
    """Read merged output file bytes off the event loop with a hard byte-size cap."""
    size = os.path.getsize(path)
    if size > MAX_ANNOUNCE_CLIP_BYTES:
        raise ValueError(
            f"Merged announcement audio exceeds {MAX_ANNOUNCE_CLIP_BYTES} byte safety limit"
        )
    with open(path, "rb") as fh:
        return fh.read()


def _remove_temp_dir(path: str) -> None:
    """Clean up a temporary merge directory off the event loop."""
    shutil.rmtree(path, ignore_errors=True)


def _build_ffmpeg_args(
    ffmpeg_bin: str,
    input_paths: list[str],
    output_path: str,
    lead_in_ms: int,
    *,
    max_duration: float = 315.0,
) -> list[str]:
    """Construct safe, non-shell ``ffmpeg`` argv with dynamic ``concat=n=<k>``."""
    args: list[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
    ]
    for path in input_paths:
        args.extend(["-i", path])

    norm = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    filters: list[str] = []
    segments: list[str] = []

    if lead_in_ms > 0:
        lead_s = lead_in_ms / 1000.0
        filters.append(f"anullsrc=r=44100:cl=stereo,atrim=duration={lead_s:.3f}[pad]")
        segments.append("[pad]")

    if len(input_paths) == 2:
        filters.append(f"[0:a]{norm}[chime]")
        filters.append("anullsrc=r=44100:cl=stereo,atrim=duration=0.200[gap]")
        filters.append(f"[1:a]{norm}[main]")
        segments.extend(["[chime]", "[gap]", "[main]"])
    else:
        filters.append(f"[0:a]{norm}[main]")
        segments.append("[main]")

    filters.append("anullsrc=r=44100:cl=stereo,atrim=duration=0.400[trail]")
    segments.append("[trail]")
    filters.append(f"{''.join(segments)}concat=n={len(segments)}:v=0:a=1[out]")

    args.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[out]",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-t",
            f"{max_duration:.3f}",
            output_path,
        ]
    )
    return args


async def async_merge_audio_stream(
    hass: HomeAssistant,
    urls: list[str],
    lead_in_ms: int,
    *,
    max_duration: float = 315.0,
    log_missing_as_warning: bool = True,
) -> tuple[bytes, float] | None:
    """Merge 1–2 audio URLs with lead-in/trailing silence into a single CBR 192k MP3.

    Returns ``(mp3_bytes, duration_seconds)`` or ``None`` when ``ffmpeg`` is unavailable.
    """
    ffmpeg_bin = await _resolve_ffmpeg_binary(hass)
    if not ffmpeg_bin:
        log = LOGGER.warning if log_missing_as_warning else LOGGER.debug
        log(
            "MyHOME announce: ffmpeg binary not found; falling back to unmerged playback"
        )
        return None

    downloaded: list[tuple[str, bytes]] = []
    for idx, url in enumerate(urls):
        downloaded.append((f"in_{idx}.bin", await _async_download_audio(hass, url)))

    tmpdir, input_paths = await hass.async_add_executor_job(_write_temp_clips, downloaded)
    output_path = os.path.join(tmpdir, "out.mp3")
    try:
        args = _build_ffmpeg_args(
            ffmpeg_bin,
            input_paths,
            output_path,
            lead_in_ms,
            max_duration=max_duration,
        )
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=FFMPEG_TIMEOUT)
        except BaseException as err:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            if isinstance(err, TimeoutError):
                raise RuntimeError("ffmpeg merge timed out") from None
            raise
        if proc.returncode != 0:
            err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg exited with {proc.returncode}: {err_msg}")
        mp3_bytes = await hass.async_add_executor_job(_read_file_bytes, output_path)
    finally:
        await hass.async_add_executor_job(_remove_temp_dir, tmpdir)

    duration = round((len(mp3_bytes) * 8.0) / 192000.0, 2)
    return mp3_bytes, duration


def _is_decoder_cold(
    hass: HomeAssistant,
    decoder_id: str,
    target_decoder: str,
) -> bool:
    """Return True when a decoder or Cast companion needs cold-start DAC/receiver lock."""
    targets = (
        (decoder_id, target_decoder)
        if decoder_id != target_decoder
        else (target_decoder,)
    )
    for eid in targets:
        st = hass.states.get(eid)
        if st is not None and st.state in _DECODER_COLD_STATES:
            return True
    target_st = hass.states.get(target_decoder)
    if target_st is not None and "app_id" in target_st.attributes:
        raw_app = target_st.attributes.get("app_id")
        if raw_app is None or str(raw_app) in _CAST_IDLE_APP_IDS:
            return True
    return False


def _is_ma_announcement_stream(
    hass: HomeAssistant, entity_ids: Iterable[str], media_id: str
) -> bool:
    """Return True if an entity's Music Assistant shadow player is serving ``media_id``."""
    ent_reg = er.async_get(hass)
    for zone_id in entity_ids:
        ma_child = ent_reg.async_get_entity_id("media_player", "music_assistant", zone_id)
        if not ma_child:
            continue
        st = hass.states.get(ma_child)
        if st is not None and st.attributes.get("media_content_id") == media_id:
            return True
    return False


def _detect_active_ma_queues(
    hass: HomeAssistant, zone_ids: Iterable[str]
) -> tuple[str, ...]:
    """Resolve active Music Assistant queue owners via O(1) two-hop Entity Registry lookup.

    Music Assistant's ``hass_players`` provider sets ``unique_id == HA entity_id``
    and exposes ``active_queue == owning_player_id`` (a ``syncgroup_<id>`` for
    Sync Groups, or the zone's own ``entity_id`` for solo playback).
    """
    ent_reg = er.async_get(hass)
    owners: list[str] = []
    for zone_id in zone_ids:
        ma_child = ent_reg.async_get_entity_id("media_player", "music_assistant", zone_id)
        if not ma_child:
            continue
        child_state = hass.states.get(ma_child)
        if child_state is None or child_state.state not in _DECODER_PLAYING_STATES:
            continue
        active_queue = child_state.attributes.get("active_queue")
        owner_id = (
            ent_reg.async_get_entity_id("media_player", "music_assistant", str(active_queue))
            if active_queue
            else None
        )
        owner_state = hass.states.get(owner_id) if owner_id else None
        resolved = (
            owner_id
            if owner_id
            and owner_state is not None
            and owner_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            else ma_child
        )
        if resolved not in owners:
            owners.append(resolved)
    return tuple(owners)


def _snapshot_upstream_playback(
    hass: HomeAssistant,
    zone_ids: Iterable[str],
    decoder_id: str,
    target_decoder: str,
    *,
    from_music_assistant: bool,
) -> UpstreamPlaybackSnapshot:
    """Capture upstream Music Assistant or direct Cast playback state before interruption."""
    ma_queues = () if from_music_assistant else _detect_active_ma_queues(hass, zone_ids)
    dec_state = hass.states.get(decoder_id)
    target_state = hass.states.get(target_decoder)
    decoder_was_playing = any(
        st is not None and st.state in _DECODER_PLAYING_STATES
        for st in (dec_state, target_state)
    )
    pre_play_content_id: str | None = None
    replay_url: str | None = None
    replay_type: str | None = None
    replay_pos: float | None = None
    replay_seekable = False

    if target_state is not None:
        raw_cid = target_state.attributes.get("media_content_id")
        if isinstance(raw_cid, str) and raw_cid:
            pre_play_content_id = raw_cid
        app_id = target_state.attributes.get("app_id")
        if (
            not ma_queues
            and not from_music_assistant
            and target_state.state in _DECODER_PLAYING_STATES
            and app_id == CAST_DEFAULT_RECEIVER_APP_ID
            and pre_play_content_id is not None
            and pre_play_content_id.startswith(("http://", "https://"))
            and not any(marker in pre_play_content_id for marker in _EPHEMERAL_URL_MARKERS)
        ):
            replay_url = pre_play_content_id
            raw_type = target_state.attributes.get("media_content_type")
            replay_type = str(raw_type) if raw_type else MediaType.MUSIC
            raw_pos = target_state.attributes.get("media_position")
            raw_dur = target_state.attributes.get("media_duration")
            raw_feat = target_state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
            if (
                isinstance(raw_pos, (int, float))
                and not isinstance(raw_pos, bool)
                and raw_pos > 0
                and isinstance(raw_dur, (int, float))
                and not isinstance(raw_dur, bool)
                and raw_dur > 0
                and isinstance(raw_feat, int)
                and not isinstance(raw_feat, bool)
                and bool(raw_feat & int(MediaPlayerEntityFeature.SEEK))
            ):
                replay_pos = float(raw_pos)
                replay_seekable = True

    return UpstreamPlaybackSnapshot(
        ma_queue_entities=ma_queues,
        decoder_was_playing=decoder_was_playing,
        replay_url=replay_url,
        replay_content_type=replay_type,
        replay_position=replay_pos,
        replay_seekable=replay_seekable,
        pre_play_content_id=pre_play_content_id,
    )


def _normalize_extra_volume(extra: Mapping[str, Any]) -> float | None:
    """Normalize HA ``extra['volume']`` (0..1) or MA ``extra['announce_volume']`` (0..100)."""
    if (raw := extra.get("volume")) is not None:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            return None
        val = float(raw)
        if val > 1.0:
            val = val / 100.0
        return max(0.0, min(1.0, val))
    if (raw := extra.get("announce_volume")) is not None:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            return None
        return max(0.0, min(1.0, float(raw) / 100.0))
    return None


def _build_announce_clip_url(hass: HomeAssistant, url_path: str) -> str:
    """Build an absolute clip URL without appending HA ``?authSig=`` query parameters."""
    try:
        base = get_url(hass)
    except NoURLAvailableError:
        return async_process_play_media_url(hass, url_path)
    return f"{base.rstrip('/')}{url_path}"


def _muted_decoder_entities(
    hass: HomeAssistant, decoder_id: str, target_decoder: str
) -> list[str]:
    """Return backend decoder entities currently reporting ``is_volume_muted=True``."""
    entities = [target_decoder]
    if decoder_id != target_decoder:
        entities.append(decoder_id)
    return [
        eid
        for eid in entities
        if (st := hass.states.get(eid)) is not None
        and st.attributes.get("is_volume_muted") is True
    ]


def _safe_write_zone_state(zone: MyHOMEMediaPlayer) -> None:
    """Publish zone state unless the entity was already removed or detached."""
    if not getattr(zone, "_has_been_removed", False) and zone.hass is not None:
        zone.async_write_ha_state()


def _explicitly_supports_feature(
    hass: HomeAssistant, entity_id: str, feature: MediaPlayerEntityFeature
) -> bool:
    """Return True only when ``entity_id`` explicitly advertises ``feature``."""
    st = hass.states.get(entity_id)
    if st is None:
        return False
    raw = st.attributes.get(ATTR_SUPPORTED_FEATURES)
    return isinstance(raw, int) and not isinstance(raw, bool) and bool(raw & int(feature))


def _is_future_failed(fut: asyncio.Future[Any]) -> bool:
    """Return True if a gateway delivery future failed, was NACKed, or timed out."""
    if fut.cancelled():
        return True
    if fut.exception() is not None:
        return True
    return bool(
        getattr(fut, "_not_written", False)
        or getattr(fut, "_gateway_nack", False)
        or getattr(fut, "_no_answer", False)
    )


class AnnouncementCoordinator:
    """Per-gateway coordinator serializing, coalescing, and restoring audio announcements."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: MyHOMERuntimeData,
        *,
        config_entry: MyHOMEConfigEntry | None = None,
        entry_title: str = "MyHOME",
    ) -> None:
        """Initialise the coordinator for one gateway config entry."""
        self._hass = hass
        self._runtime = runtime
        self._config_entry = config_entry
        self._entry_title = entry_title
        self._lock = asyncio.Lock()
        self._pending_count = 0
        self._active_task: asyncio.Task[Any] | None = None
        self._waiter_tasks: set[asyncio.Task[Any]] = set()
        self._cleanup_task: asyncio.Task[None] | None = None
        self._externally_turned_off: set[str] = set()
        self._coalesce_buckets: dict[tuple[Any, ...], _CoalesceBucket] = {}
        self._coalesce_tasks: set[asyncio.Task[None]] = set()
        self._warned_no_ffmpeg = False
        self._stopped = False

    def _create_background_task(
        self, coro: Coroutine[Any, Any, None], name: str
    ) -> asyncio.Task[None]:
        """Create a named background task tied to ``config_entry`` when available."""
        if self._config_entry is not None:
            return self._config_entry.async_create_background_task(
                self._hass, coro, name=name
            )
        return self._hass.async_create_background_task(coro, name=name)

    @callback
    def record_external_off(self, entity_id: str) -> None:
        """Record a manual wall-switch OFF received during an active announcement."""
        self._externally_turned_off.add(entity_id)

    def _is_stopped(self) -> bool:
        """Return True once :meth:`async_stop` has been called."""
        return self._stopped

    def _ensure_queue_capacity(self) -> None:
        """Raise translated ``HomeAssistantError`` if pending + coalescing jobs hit cap."""
        if self._pending_count + len(self._coalesce_buckets) >= MAX_PENDING_ANNOUNCEMENTS:
            raise HomeAssistantError(
                f"Announcement queue is full (maximum {MAX_PENDING_ANNOUNCEMENTS} pending)",
                translation_domain=DOMAIN,
                translation_key="announce_queue_full",
                translation_placeholders={"max_pending": str(MAX_PENDING_ANNOUNCEMENTS)},
            )

    async def async_stop(self) -> None:
        """Cancel pending coalesce windows, queued waiters, and active announcement on unload."""
        self._stopped = True
        for bucket in list(self._coalesce_buckets.values()):
            if bucket.timer is not None:
                bucket.timer()
                bucket.timer = None
            for waiter in bucket.waiters:
                if not waiter.done():
                    waiter.cancel()
        self._coalesce_buckets.clear()
        tasks_to_cancel: set[asyncio.Task[Any]] = set(self._coalesce_tasks) | set(
            self._waiter_tasks
        )
        if self._active_task is not None and not self._active_task.done():
            tasks_to_cancel.add(self._active_task)
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        if self._cleanup_task is not None and not self._cleanup_task.done():
            await asyncio.gather(self._cleanup_task, return_exceptions=True)

    async def async_enqueue_entity_announce(
        self,
        entity_ids: tuple[str, ...],
        *,
        context_id: str | None,
        media_type: str,
        media_id: str,
        extra: Mapping[str, Any],
    ) -> None:
        """Coalesce concurrent ``play_media(..., announce=True)`` calls within 50 ms."""
        if self._stopped:
            return
        volume = _normalize_extra_volume(extra)
        pre_raw = extra.get("pre_announce_url")
        pre_announce_url = str(pre_raw).strip() if isinstance(pre_raw, str) and pre_raw.strip() else None
        restore = bool(extra.get("restore", True))
        raw_timeout = extra.get("timeout", DEFAULT_ANNOUNCE_TIMEOUT)
        timeout = (
            float(raw_timeout)
            if isinstance(raw_timeout, (int, float))
            and not isinstance(raw_timeout, bool)
            and 5.0 <= float(raw_timeout) <= 300.0
            else DEFAULT_ANNOUNCE_TIMEOUT
        )
        raw_lead = extra.get("lead_in_ms")
        lead_in_ms: int | None = (
            int(raw_lead)
            if isinstance(raw_lead, int)
            and not isinstance(raw_lead, bool)
            and 0 <= raw_lead <= 2000
            else None
        )
        from_ma = bool(
            extra.get("announce_volume") is not None
            or extra.get("pre_announce") is not None
            or extra.get("use_pre_announce") is not None
            or "/announcement/" in media_id
            or _is_ma_announcement_stream(self._hass, entity_ids, media_id)
        )
        norm_media_type = media_type or MediaType.MUSIC

        key = (
            context_id,
            media_id,
            norm_media_type,
            pre_announce_url,
            volume,
            restore,
            lead_in_ms,
        )
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()

        bucket = self._coalesce_buckets.get(key)
        if bucket is None:
            self._ensure_queue_capacity()
            request = AnnouncementRequest(
                target_zones=entity_ids,
                media_content_id=media_id,
                media_content_type=norm_media_type,
                pre_announce_url=pre_announce_url,
                volume=volume,
                restore=restore,
                lead_in_ms=lead_in_ms,
                timeout=timeout,
                from_music_assistant=from_ma,
            )
            bucket = _CoalesceBucket(
                zones=list(entity_ids),
                request=request,
                from_music_assistant=from_ma,
                waiters=[waiter],
            )
            self._coalesce_buckets[key] = bucket

            @callback
            def _flush(_now: Any) -> None:
                flushed = self._coalesce_buckets.pop(key, None)
                if flushed is None or self._stopped:
                    return
                flushed.timer = None
                if not any(not w.done() for w in flushed.waiters):
                    return
                # Reserve the pending slot synchronously before handing off so a
                # concurrent myhome.announce cannot steal the freed bucket slot.
                self._pending_count += 1
                task = self._create_background_task(
                    self._run_coalesced_bucket(flushed),
                    "myhome_announce_coalesced",
                )
                self._coalesce_tasks.add(task)

                @callback
                def _on_coalesced_done(done_task: asyncio.Task[None]) -> None:
                    self._coalesce_tasks.discard(done_task)
                    self._pending_count -= 1
                    if done_task.cancelled():
                        for w in flushed.waiters:
                            if not w.done():
                                w.cancel()

                task.add_done_callback(_on_coalesced_done)

            bucket.timer = async_call_later(
                self._hass, ANNOUNCE_COALESCE_WINDOW, _flush
            )
        else:
            for eid in entity_ids:
                if eid not in bucket.zones:
                    bucket.zones.append(eid)
            bucket.from_music_assistant = bucket.from_music_assistant or from_ma
            bucket.waiters.append(waiter)

        await waiter

    async def _run_coalesced_bucket(self, bucket: _CoalesceBucket) -> None:
        """Execute one coalesced batch and resolve every awaiting entity future."""
        req = AnnouncementRequest(
            target_zones=tuple(bucket.zones),
            media_content_id=bucket.request.media_content_id,
            media_content_type=bucket.request.media_content_type,
            pre_announce_url=bucket.request.pre_announce_url,
            volume=bucket.request.volume,
            restore=bucket.request.restore,
            lead_in_ms=bucket.request.lead_in_ms,
            timeout=bucket.request.timeout,
            from_music_assistant=bucket.from_music_assistant,
        )
        try:
            await self.async_announce(req, _slot_reserved=True)
        except asyncio.CancelledError:
            for waiter in bucket.waiters:
                if not waiter.done():
                    waiter.cancel()
            raise
        except Exception as err:
            for waiter in bucket.waiters:
                if not waiter.done():
                    waiter.set_exception(err)
        else:
            for waiter in bucket.waiters:
                if not waiter.done():
                    waiter.set_result(None)

    async def async_announce(
        self,
        request: AnnouncementRequest,
        *,
        _slot_reserved: bool = False,
    ) -> None:
        """Queue and execute one announcement request under the per-gateway lock."""
        if self._stopped:
            return
        if not _slot_reserved:
            self._ensure_queue_capacity()
            self._pending_count += 1
        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._waiter_tasks.add(cur_task)
        try:
            async with self._lock:
                if self._is_stopped():
                    return
                self._active_task = cur_task
                try:
                    await self._async_execute(request)
                finally:
                    self._active_task = None
        finally:
            if cur_task is not None:
                self._waiter_tasks.discard(cur_task)
            if not _slot_reserved:
                self._pending_count -= 1

    async def _async_resolve_media_url(
        self,
        *,
        message: str | None,
        tts_entity: str | None,
        language: str | None,
        tts_options: dict[str, Any] | None,
        media_id: str | None,
        target_media_player: str,
        entity_id: str,
    ) -> str:
        """Resolve a TTS message, ``media-source://`` URI, or relative path into a full URL."""
        raw_id = media_id
        is_tts = message is not None
        if is_tts:
            components = getattr(getattr(self._hass, "config", None), "components", ())
            if "tts" not in components:
                reason = "TTS integration is not loaded"
                raise HomeAssistantError(
                    f"Could not resolve text-to-speech audio for {entity_id}: {reason}",
                    translation_domain=DOMAIN,
                    translation_key="announce_tts_unavailable",
                    translation_placeholders={"entity_id": entity_id, "error": reason},
                )
            try:
                tts_ms = sys.modules.get("homeassistant.components.tts.media_source")
                if tts_ms is None:
                    tts_ms = await self._hass.async_add_executor_job(
                        importlib.import_module,
                        "homeassistant.components.tts.media_source",
                    )
                raw_id = tts_ms.generate_media_source_id(
                    self._hass,
                    message,
                    engine=tts_entity,
                    language=language,
                    options=tts_options,
                )
            except Exception as err:
                reason = _redact_url_secrets(str(err))
                raise HomeAssistantError(
                    f"Could not resolve text-to-speech audio for {entity_id}: {reason}",
                    translation_domain=DOMAIN,
                    translation_key="announce_tts_unavailable",
                    translation_placeholders={"entity_id": entity_id, "error": reason},
                ) from err
        if not raw_id:
            reason = "no media URL or message provided"
            raise ServiceValidationError(
                f"Invalid announcement audio URL for {entity_id}: {reason}",
                translation_domain=DOMAIN,
                translation_key="announce_invalid_media_url",
                translation_placeholders={"entity_id": entity_id, "error": reason},
            )
        resolved_url = raw_id
        if is_media_source_id(raw_id):
            is_tts_source = is_tts or raw_id.startswith("media-source://tts/")
            try:
                sourced = await async_resolve_media(self._hass, raw_id, target_media_player)
                resolved_url = sourced.url
            except Exception as err:
                reason = _redact_url_secrets(str(err))
                if is_tts_source:
                    raise HomeAssistantError(
                        f"Could not resolve text-to-speech audio for {entity_id}: {reason}",
                        translation_domain=DOMAIN,
                        translation_key="announce_tts_unavailable",
                        translation_placeholders={"entity_id": entity_id, "error": reason},
                    ) from err
                raise HomeAssistantError(
                    f"Could not prepare announcement audio for {entity_id}: {reason}",
                    translation_domain=DOMAIN,
                    translation_key="announce_media_prepare_failed",
                    translation_placeholders={"entity_id": entity_id, "error": reason},
                ) from err
        return async_process_play_media_url(self._hass, resolved_url)

    async def _async_prepare_media(
        self,
        request: AnnouncementRequest,
        target_decoder: str,
        *,
        entity_id: str,
        lead_in_ms: int | None = None,
    ) -> tuple[list[str], tuple[bytes, float] | None]:
        """Resolve URLs and optionally merge into one MP3 payload (stored after bus wake).

        Returns ``(play_urls, merged_clip)`` where ``merged_clip`` is ``(mp3_bytes, duration)``
        when ``ffmpeg`` produced a merged buffer, or ``None`` for direct playback.
        """
        main_url = await self._async_resolve_media_url(
            message=request.message,
            tts_entity=request.tts_entity,
            language=request.language,
            tts_options=request.tts_options,
            media_id=request.media_content_id,
            target_media_player=target_decoder,
            entity_id=entity_id,
        )
        urls_to_merge: list[str] = []
        if request.pre_announce_url:
            pre_url = await self._async_resolve_media_url(
                message=None,
                tts_entity=None,
                language=None,
                tts_options=None,
                media_id=request.pre_announce_url,
                target_media_player=target_decoder,
                entity_id=entity_id,
            )
            urls_to_merge.append(pre_url)
        urls_to_merge.append(main_url)

        effective_lead_in_ms = (
            lead_in_ms
            if lead_in_ms is not None
            else (
                request.lead_in_ms
                if request.lead_in_ms is not None
                else DEFAULT_ANNOUNCE_LEAD_IN_MS
            )
        )
        if request.pre_announce_url or effective_lead_in_ms > 0:
            max_duration = min(request.timeout + 15.0, 315.0)
            try:
                merged = await async_merge_audio_stream(
                    self._hass,
                    urls_to_merge,
                    effective_lead_in_ms,
                    max_duration=max_duration,
                    log_missing_as_warning=not self._warned_no_ffmpeg,
                )
            except _InvalidMediaUrlError as err:
                reason = _redact_url_secrets(str(err))
                raise ServiceValidationError(
                    f"Invalid announcement audio URL for {entity_id}: {reason}",
                    translation_domain=DOMAIN,
                    translation_key="announce_invalid_media_url",
                    translation_placeholders={"entity_id": entity_id, "error": reason},
                ) from err
            except (
                _PrivateHostError,
                ValueError,
                RuntimeError,
                OSError,
                aiohttp.ClientError,
            ) as err:
                reason = _redact_url_secrets(str(err))
                if not request.pre_announce_url:
                    LOGGER.debug(
                        "MyHOME announce: single-clip merge failed (%s); falling back to unmerged playback",
                        reason,
                    )
                    return urls_to_merge, None
                raise HomeAssistantError(
                    f"Could not prepare announcement audio for {entity_id}: {reason}",
                    translation_domain=DOMAIN,
                    translation_key="announce_media_prepare_failed",
                    translation_placeholders={"entity_id": entity_id, "error": reason},
                ) from err
            if merged is None:
                self._warned_no_ffmpeg = True
                return urls_to_merge, None
            return urls_to_merge, merged
        return urls_to_merge, None

    async def _async_send_frame(
        self,
        zone: MyHOMEMediaPlayer,
        command: OWNSoundCommand,
        futures: list[asyncio.Future[Any]],
        *,
        stamp_wake_echo: bool = False,
    ) -> None:
        """Queue one SCS frame and record its delivery future if present."""
        wake_gen: int | None = None
        if stamp_wake_echo:
            zone._wake_off_gen += 1
            wake_gen = zone._wake_off_gen
            zone._wake_off_sent_at = time.monotonic()
            zone._wake_off_pending = True
        try:
            written = await zone._gateway_handler.send(command)
        except BaseException:
            if stamp_wake_echo:
                zone._clear_wake_echo()
            raise
        if stamp_wake_echo:
            zone._stamp_wake_echo_when_written(written, wake_gen)
        if isinstance(written, asyncio.Future):
            written.add_done_callback(_consume_future_exception)
            futures.append(written)

    async def _async_await_futures(
        self,
        futures: list[asyncio.Future[Any]],
        *,
        timeout: float,
        strict: bool,
        entity_id: str,
    ) -> None:
        """Wait for queued gateway ``written`` futures, raising if the bus failed."""
        if not futures:
            return
        done, pending = await asyncio.wait(futures, timeout=timeout)
        for fut in pending:
            fut.cancel()
        if strict and (pending or any(_is_future_failed(fut) for fut in done)):
            raise HomeAssistantError(
                f"{entity_id}: gateway did not deliver announcement bus commands",
                translation_domain=DOMAIN,
                translation_key="announce_bus_unreachable",
                translation_placeholders={"entity_id": entity_id},
            )

    async def _async_wake_decoder(self, target_decoder: str) -> None:
        """Wake ``target_decoder`` if ``OFF`` or ``STANDBY`` using an event-driven wait (up to 5 s)."""
        dec_state = self._hass.states.get(target_decoder)
        if dec_state is None or dec_state.state not in _DECODER_COLD_STATES:
            return
        if not _explicitly_supports_feature(
            self._hass, target_decoder, MediaPlayerEntityFeature.TURN_ON
        ):
            return
        woke_ev = asyncio.Event()

        @callback
        def _on_wake(event: Event[EventStateChangedData]) -> None:
            new_st = event.data.get("new_state")
            if new_st is not None and new_st.state not in _DECODER_COLD_STATES:
                woke_ev.set()

        unsub = async_track_state_change_event(self._hass, [target_decoder], _on_wake)
        try:
            try:
                await self._hass.services.async_call(
                    "media_player",
                    "turn_on",
                    {"entity_id": target_decoder},
                    blocking=True,
                )
            except HomeAssistantError as err:
                LOGGER.debug(
                    "MyHOME announce: failed to wake decoder %s: %s",
                    target_decoder,
                    err,
                )
                return
            cur = self._hass.states.get(target_decoder)
            if cur is not None and cur.state not in _DECODER_COLD_STATES:
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(woke_ev.wait(), timeout=5.0)
        finally:
            unsub()

    async def _async_prepare_bus(
        self,
        request: AnnouncementRequest,
        leader: MyHOMEMediaPlayer,
        target_zones: list[MyHOMEMediaPlayer],
        snapshots: dict[str, ZoneAnnouncementSnapshot],
        decoder_id: str,
        target_decoder: str,
        decoder_source: int,
        mutations: _BusMutations,
    ) -> None:
        """Wake/unmute decoder, silence unselected streaming zones, wake/route/volume targets."""
        wake_targets = (
            (decoder_id, target_decoder)
            if decoder_id != target_decoder
            else (target_decoder,)
        )
        for wake_eid in wake_targets:
            await self._async_wake_decoder(wake_eid)
        await leader._async_apply_decoder_feed_volume(decoder_id, suppress_errors=True)
        for eid in _muted_decoder_entities(self._hass, decoder_id, target_decoder):
            with contextlib.suppress(Exception):
                await self._hass.services.async_call(
                    "media_player",
                    "volume_mute",
                    {"entity_id": eid, "is_volume_muted": False},
                    blocking=True,
                )
                mutations.unmuted_decoders.append(eid)

        futures: list[asyncio.Future[Any]] = []
        woke_or_routed = False
        target_ids = {z.entity_id for z in target_zones}

        # 1. Physically silence non-targeted ON zones of an interrupted streaming group
        #    while holding HA state non-OFF so Music Assistant never dissolves its sync_group.
        for snap in snapshots.values():
            if snap.temporarily_silenced:
                zone = self._runtime.media_players.get(snap.entity_id)
                if zone is None:
                    continue
                await self._async_send_frame(
                    zone,
                    OWNSoundCommand.turn_off(zone._where),
                    futures,
                    stamp_wake_echo=True,
                )
                mutations.silenced_zones.add(snap.entity_id)

        # 2. Wake OFF or parked target zones (skip already-ON zones to save ~1.6 s each).
        for zone in target_zones:
            snap = snapshots[zone.entity_id]
            if not snap.was_on or snap.was_parked:
                woke_or_routed = True
                await self._async_send_frame(
                    zone,
                    OWNSoundCommand.turn_off(zone._where),
                    futures,
                    stamp_wake_echo=True,
                )
                await self._async_send_frame(zone, OWNSoundCommand.turn_on(zone._where), futures)
                mutations.woken_zones.add(zone.entity_id)
                zone._attr_state = MediaPlayerState.ON
                zone._parked = False

        # 3. Deduplicated matrix routing per target environment (skipping env 0 / unroutable).
        envs_to_route: list[tuple[str, MyHOMEMediaPlayer]] = []
        seen_envs: set[str] = set()
        for zone in target_zones:
            env = snapshots[zone.entity_id].environment
            if env is None or env == "0" or env in seen_envs:
                continue
            seen_envs.add(env)
            if routing_address(zone._where, decoder_source) is not None:
                env_needs_route = any(
                    s.environment == env
                    and (
                        s.source_num != decoder_source
                        or (s.entity_id in target_ids and (not s.was_on or s.was_parked))
                    )
                    for s in snapshots.values()
                )
                if env_needs_route:
                    envs_to_route.append((env, zone))

        if envs_to_route:
            woke_or_routed = True
            source_frame = f"*16*3*{100 + decoder_source}##"
            now = time.monotonic()
            self._runtime.routing_recent[source_frame] = now
            await self._async_send_frame(leader, OWNSoundCommand(source_frame), futures)
            for env, zone in envs_to_route:
                zone._evict_env_routing_recent(env, keep_source=decoder_source)
                route_frame = f"*16*3*1{env}{decoder_source}##"
                self._runtime.routing_recent[route_frame] = now
                await self._async_send_frame(zone, OWNSoundCommand(route_frame), futures)
                mutations.touched_envs.add(env)
                label = zone._source_label(decoder_source)
                for snap in snapshots.values():
                    if snap.environment == env:
                        co_zone = self._runtime.media_players.get(snap.entity_id)
                        if co_zone is not None:
                            co_zone._attr_source = label

        # 4. Temporary announcement volume on targeted zones where needed.
        if request.volume is not None:
            hw_vol = max(0, min(31, int(round(request.volume * 31.0))))
            for zone in target_zones:
                snap = snapshots[zone.entity_id]
                cur_hw = (
                    int(round(snap.volume_level * 31.0))
                    if snap.volume_level is not None
                    else None
                )
                if cur_hw != hw_vol or snap.is_muted:
                    await self._async_send_frame(
                        zone, OWNSoundCommand.set_volume(zone._where, hw_vol), futures
                    )
                    mutations.volume_changed_zones.add(zone.entity_id)
                    zone._attr_volume_level = hw_vol / 31.0
                    zone._attr_is_volume_muted = False

        bus_deadline = max(COMMAND_DELIVERY_TIMEOUT, len(futures) * 2.5)
        await self._async_await_futures(
            futures,
            timeout=bus_deadline,
            strict=True,
            entity_id=leader.entity_id,
        )
        if woke_or_routed and DEFAULT_RELAY_SETTLE_DELAY > 0:
            await asyncio.sleep(DEFAULT_RELAY_SETTLE_DELAY)

    async def _async_wait_for_playback(
        self,
        decoder_id: str,
        target_decoder: str,
        *,
        token: str | None,
        pre_play_content_id: str | None,
        was_playing: bool,
        merged_duration: float | None,
        timeout: float,
        start_playback: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Two-phase unique-token tracker: pre-arm listener, confirm start, enforce floor, await idle."""
        loop = asyncio.get_running_loop()
        started_ev = asyncio.Event()
        idle_ev = asyncio.Event()
        started_at: float | None = None
        watched = {decoder_id, target_decoder}

        def _matches_new_start(entity_id: str, state_val: str, content_id: Any) -> bool:
            if state_val not in _DECODER_PLAYING_STATES:
                return False
            if token is not None and isinstance(content_id, str) and content_id:
                return token in content_id
            if was_playing and pre_play_content_id and isinstance(content_id, str) and content_id:
                return content_id != pre_play_content_id
            return entity_id == target_decoder or decoder_id == target_decoder

        def _is_idle_now() -> bool:
            st = self._hass.states.get(target_decoder)
            return st is None or st.state not in _DECODER_PLAYING_STATES

        @callback
        def _on_state(event: Event[EventStateChangedData]) -> None:
            nonlocal started_at
            ent = event.data.get("entity_id")
            new_st = event.data.get("new_state")
            if not isinstance(ent, str) or new_st is None:
                return
            if not started_ev.is_set():
                if _matches_new_start(
                    ent, new_st.state, new_st.attributes.get("media_content_id")
                ):
                    started_at = loop.time()
                    started_ev.set()
            elif ent == target_decoder and new_st.state not in _DECODER_PLAYING_STATES:
                idle_ev.set()

        unsub = async_track_state_change_event(self._hass, watched, _on_state)
        try:
            play_start = loop.time()
            if start_playback is not None:
                await start_playback()
            # Check immediate state right after blocking play_media returned.
            cur = self._hass.states.get(target_decoder)
            if (
                not started_ev.is_set()
                and cur is not None
                and _matches_new_start(
                    target_decoder, cur.state, cur.attributes.get("media_content_id")
                )
            ):
                started_at = loop.time()
                started_ev.set()

            start_budget = min(
                timeout,
                ANNOUNCE_START_BUDGET_SWITCH if was_playing else ANNOUNCE_START_BUDGET_IDLE,
            )
            try:
                await asyncio.wait_for(started_ev.wait(), timeout=start_budget)
            except TimeoutError:
                if merged_duration is not None:
                    remaining = min(timeout, merged_duration + 2.0) - (loop.time() - play_start)
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                return

            actual_start = started_at if started_at is not None else loop.time()
            if merged_duration is not None:
                floor = max(0.0, (merged_duration - 0.5) - (loop.time() - actual_start))
                if floor > 0:
                    await asyncio.sleep(floor)

            deadline = actual_start + (
                min(timeout, merged_duration + 10.0) if merged_duration is not None else timeout
            )
            while True:
                if _is_idle_now():
                    await asyncio.sleep(ANNOUNCE_IDLE_DEBOUNCE)
                    if _is_idle_now():
                        await asyncio.sleep(ANNOUNCE_TAIL_OUT_DELAY)
                        return
                idle_ev.clear()
                rem = deadline - loop.time()
                if rem <= 0:
                    return
                try:
                    await asyncio.wait_for(idle_ev.wait(), timeout=rem)
                except TimeoutError:
                    return
        finally:
            unsub()

    async def _async_restore_hardware(
        self,
        request: AnnouncementRequest,
        leader: MyHOMEMediaPlayer,
        target_zones: list[MyHOMEMediaPlayer],
        snapshots: dict[str, ZoneAnnouncementSnapshot],
        mutations: _BusMutations,
        decoder_source: int,
    ) -> None:
        """Queue and await SCS restore frames while ``_announcing`` remains armed."""
        for env in mutations.touched_envs:
            leader._evict_env_routing_recent(env, keep_source=None)

        futures: list[asyncio.Future[Any]] = []

        # 1. Restore matrix environment routing where original source != decoder_source.
        restored_sources: set[int] = set()
        for env in sorted(mutations.touched_envs):
            env_snaps = [
                s
                for s in snapshots.values()
                if s.environment == env and s.source_num is not None
            ]
            best_snap = min(
                env_snaps,
                key=lambda s: (not s.was_on, not s.source_known),
                default=None,
            )
            orig_src = best_snap.source_num if best_snap is not None else None
            if orig_src is not None and orig_src != decoder_source:
                env_zone = next(
                    (
                        z
                        for s in snapshots.values()
                        if s.environment == env
                        and (z := self._runtime.media_players.get(s.entity_id)) is not None
                    ),
                    None,
                )
                if env_zone is None:
                    continue
                env_zone._evict_env_routing_recent(env, keep_source=orig_src)
                if orig_src not in restored_sources:
                    restored_sources.add(orig_src)
                    src_frame = f"*16*3*{100 + orig_src}##"
                    self._runtime.routing_recent[src_frame] = time.monotonic()
                    await self._async_send_frame(leader, OWNSoundCommand(src_frame), futures)
                route_frame = f"*16*3*1{env}{orig_src}##"
                self._runtime.routing_recent[route_frame] = time.monotonic()
                await self._async_send_frame(env_zone, OWNSoundCommand(route_frame), futures)
                label = env_zone._source_label(orig_src)
                for s in snapshots.values():
                    if s.environment == env:
                        co_zone = self._runtime.media_players.get(s.entity_id)
                        if co_zone is not None:
                            co_zone._attr_source = label

        # 2. Restore hardware volumes only on targeted zones whose volume we actually changed.
        if request.volume is not None:
            for zone in target_zones:
                if (
                    zone.entity_id not in mutations.volume_changed_zones
                    or self._runtime.media_players.get(zone.entity_id) is None
                ):
                    continue
                snap = snapshots[zone.entity_id]
                if snap.is_muted:
                    await self._async_send_frame(
                        zone, OWNSoundCommand.set_volume(zone._where, 0), futures
                    )
                    zone._attr_volume_level = 0.0
                elif snap.volume_level is not None:
                    orig_hw = max(0, min(31, int(round(snap.volume_level * 31.0))))
                    await self._async_send_frame(
                        zone, OWNSoundCommand.set_volume(zone._where, orig_hw), futures
                    )
                    zone._attr_volume_level = snap.volume_level

        # 3. Restore amplifier power state only for mutations actually issued.
        for snap in snapshots.values():
            restored_zone = self._runtime.media_players.get(snap.entity_id)
            if restored_zone is None:
                continue
            if not snap.was_on or snap.was_parked:
                if snap.entity_id in mutations.woken_zones or snap.had_pending_off:
                    await self._async_send_frame(
                        restored_zone,
                        OWNSoundCommand.turn_off(restored_zone._where),
                        futures,
                        stamp_wake_echo=True,
                    )
                restored_zone._attr_state = MediaPlayerState.OFF
                restored_zone._parked = snap.was_parked
            elif snap.entity_id not in self._externally_turned_off:
                if snap.entity_id in mutations.silenced_zones:
                    await self._async_send_frame(
                        restored_zone,
                        OWNSoundCommand.turn_off(restored_zone._where),
                        futures,
                        stamp_wake_echo=True,
                    )
                    await self._async_send_frame(
                        restored_zone, OWNSoundCommand.turn_on(restored_zone._where), futures
                    )
                restored_zone._attr_state = MediaPlayerState.ON
                restored_zone._attr_is_volume_muted = snap.is_muted

        await self._async_await_futures(
            futures,
            timeout=ANNOUNCE_RESTORE_BUS_TIMEOUT,
            strict=False,
            entity_id=leader.entity_id,
        )

    async def _async_resume_upstream(
        self,
        upstream: UpstreamPlaybackSnapshot,
        target_decoder: str,
        *,
        paused_ma_entities: Iterable[str],
        snapshots: Mapping[str, ZoneAnnouncementSnapshot],
    ) -> bool:
        """Resume Music Assistant or direct Cast stream; return True if playback is active."""
        on_zone_ids = [s.entity_id for s in snapshots.values() if s.was_on]
        if on_zone_ids and all(eid in self._externally_turned_off for eid in on_zone_ids):
            return False

        if upstream.ma_queue_entities:
            resumed = False
            for ma_entity in paused_ma_entities:
                ma_st = self._hass.states.get(ma_entity)
                state = ma_st.state if ma_st is not None else None
                if state in _DECODER_PLAYING_STATES:
                    resumed = True
                elif state == MediaPlayerState.PAUSED:
                    with contextlib.suppress(Exception):
                        await self._hass.services.async_call(
                            "media_player",
                            "media_play",
                            {"entity_id": ma_entity},
                            blocking=True,
                        )
                        resumed = True
            return resumed

        if upstream.replay_url is not None:
            resumed = False
            with contextlib.suppress(Exception):
                await self._hass.services.async_call(
                    "media_player",
                    "play_media",
                    {
                        "entity_id": target_decoder,
                        "media_content_id": upstream.replay_url,
                        "media_content_type": upstream.replay_content_type or MediaType.MUSIC,
                    },
                    blocking=True,
                )
                resumed = True
                if upstream.replay_seekable and upstream.replay_position is not None:
                    await self._hass.services.async_call(
                        "media_player",
                        "media_seek",
                        {"entity_id": target_decoder, "seek_position": upstream.replay_position},
                        blocking=True,
                    )
            return resumed

        return False

    async def _async_execute(self, request: AnnouncementRequest) -> None:
        """Execute one serialized announcement with atomic snapshot and guaranteed restore."""
        pool = self._runtime.decoder_pool
        if pool is None or not pool.is_configured:
            raise ServiceValidationError(
                f"{self._entry_title}: no streaming decoders configured for announcements",
                translation_domain=DOMAIN,
                translation_key="announce_no_decoders",
                translation_placeholders={"entry_title": self._entry_title},
            )

        target_zones: list[MyHOMEMediaPlayer] = [
            self._runtime.media_players[eid]
            for eid in request.target_zones
            if eid in self._runtime.media_players
        ]
        if not target_zones:
            raise ServiceValidationError(
                "No valid MyHOME audio zones targeted for announcement",
                translation_domain=DOMAIN,
                translation_key="announce_no_target_zones",
            )

        leader = target_zones[0]
        exclude = leader._decoders_refusing(pool, MediaType.MUSIC)
        borrowed = await pool.borrow_for_announcement(
            preferred_source=leader._default_source(),
            exclude=exclude,
        )
        if borrowed is None:
            raise ServiceValidationError(
                f"No stream-compatible decoders are available on gateway {self._entry_title} for announcement.",
                translation_domain=DOMAIN,
                translation_key="announce_no_compatible_decoders",
                translation_placeholders={"gateway": self._entry_title},
            )
        decoder_id, decoder_source = borrowed
        target_decoder = leader._streaming_target(decoder_id) or decoder_id

        affected_zones: dict[str, MyHOMEMediaPlayer] = {}
        snapshots: dict[str, ZoneAnnouncementSnapshot] = {}
        pool_books: dict[str, Any] | None = None
        upstream: UpstreamPlaybackSnapshot | None = None
        tokens_to_revoke: list[str] = []
        mutations = _BusMutations()
        paused_ma_entities: list[str] = []
        try:
            # Snapshot all target zones + co-environment zones + active group on borrowed decoder.
            target_ids = {z.entity_id for z in target_zones}
            target_envs = {
                env
                for z in target_zones
                if (env := zone_environment(z._where)) not in (None, "0")
            }
            stream_owner = pool.get_decoder_owner(decoder_id)
            active_group_ids: set[str] = set()
            if stream_owner is not None:
                active_group_ids.add(stream_owner)
                active_group_ids.update(pool.get_members(stream_owner))

            affected_zones = {z.entity_id: z for z in target_zones}
            for eid, zone in self._runtime.media_players.items():
                if eid in active_group_ids or zone_environment(zone._where) in target_envs:
                    affected_zones[eid] = zone

            pool_books = await pool.snapshot_books(decoder_id)
            upstream = _snapshot_upstream_playback(
                self._hass,
                affected_zones.keys(),
                decoder_id,
                target_decoder,
                from_music_assistant=request.from_music_assistant,
            )
            self._externally_turned_off.clear()

            for eid, zone in affected_zones.items():
                had_pending_off = zone._pending_off_task is not None
                was_on = zone._attr_state == MediaPlayerState.ON and not had_pending_off
                temporarily_silenced = was_on and eid in active_group_ids and eid not in target_ids
                known_src = (
                    zone._source_number(zone._attr_source)
                    if zone._attr_source is not None
                    else None
                )
                source_known = known_src is not None
                src_num = known_src if source_known else zone._default_source()
                snapshots[eid] = ZoneAnnouncementSnapshot(
                    entity_id=eid,
                    where=zone._where,
                    environment=zone_environment(zone._where),
                    was_on=was_on,
                    was_parked=zone._parked,
                    temporarily_silenced=temporarily_silenced,
                    source_num=src_num,
                    volume_level=zone._attr_volume_level,
                    is_muted=zone._attr_is_volume_muted,
                    active_decoder=zone._active_decoder,
                    had_pending_off=had_pending_off,
                    source_known=source_known,
                )
                zone._announcing = True
                zone._cancel_auto_off()
                zone._cancel_pending_off()
                if temporarily_silenced or (was_on and upstream.ma_queue_entities):
                    zone._announce_hold_state = MediaPlayerState.PAUSED

            # Pause upstream MA queue (preserving track+position) or stop active decoder cleanly.
            if upstream.ma_queue_entities:
                for ma_entity in upstream.ma_queue_entities:
                    with contextlib.suppress(Exception):
                        await self._hass.services.async_call(
                            "media_player",
                            "media_pause",
                            {"entity_id": ma_entity},
                            blocking=True,
                        )
                        paused_ma_entities.append(ma_entity)
            elif upstream.decoder_was_playing:
                await leader._async_stop_decoder(decoder_id)

            decoder_is_cold = not upstream.decoder_was_playing and _is_decoder_cold(
                self._hass, decoder_id, target_decoder
            )
            effective_lead_in_ms = (
                request.lead_in_ms
                if request.lead_in_ms is not None
                else (
                    COLD_ANNOUNCE_LEAD_IN_MS
                    if decoder_is_cold
                    else DEFAULT_ANNOUNCE_LEAD_IN_MS
                )
            )
            media_task = self._hass.async_create_task(
                self._async_prepare_media(
                    request,
                    target_decoder,
                    entity_id=leader.entity_id,
                    lead_in_ms=effective_lead_in_ms,
                ),
                name="myhome_announce_prepare_media",
            )
            bus_task = self._hass.async_create_task(
                self._async_prepare_bus(
                    request,
                    leader,
                    target_zones,
                    snapshots,
                    decoder_id,
                    target_decoder,
                    decoder_source,
                    mutations,
                ),
                name="myhome_announce_prepare_bus",
            )
            try:
                (play_urls, merged_clip), _ = await asyncio.gather(
                    media_task, bus_task
                )
            except BaseException:
                for task in (media_task, bus_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(media_task, bus_task, return_exceptions=True)
                raise

            merged_duration: float | None = None
            if merged_clip is not None:
                mp3_bytes, merged_duration = merged_clip
                view = async_register_announce_audio_view(self._hass)
                token, url_path = view.store_clip(
                    mp3_bytes,
                    ttl=min(max(30.0, merged_duration + 15.0), request.timeout + 15.0),
                )
                tokens_to_revoke.append(token)
                play_urls = [_build_announce_clip_url(self._hass, url_path)]

            forward_announce = _explicitly_supports_feature(
                self._hass, target_decoder, MediaPlayerEntityFeature.MEDIA_ANNOUNCE
            )
            for idx, url in enumerate(play_urls):
                svc_data: dict[str, Any] = {
                    "entity_id": target_decoder,
                    "media_content_id": url,
                    "media_content_type": (
                        MediaType.MUSIC
                        if merged_duration is not None
                        else request.media_content_type
                    ),
                }
                if forward_announce:
                    svc_data["announce"] = True
                clip_token = tokens_to_revoke[0] if (tokens_to_revoke and idx == 0) else None

                async def _call_play(data: dict[str, Any] = svc_data) -> None:
                    await self._hass.services.async_call(
                        "media_player", "play_media", data, blocking=True
                    )

                await self._async_wait_for_playback(
                    decoder_id,
                    target_decoder,
                    token=clip_token,
                    pre_play_content_id=upstream.pre_play_content_id,
                    was_playing=upstream.decoder_was_playing,
                    merged_duration=merged_duration if idx == 0 else None,
                    timeout=request.timeout,
                    start_playback=_call_play,
                )
        finally:
            async def _best_effort(label: str, awaitable: Any) -> Any:
                try:
                    return await awaitable
                except Exception as err:
                    LOGGER.debug(
                        "MyHOME announce cleanup %s failed: %s",
                        label,
                        _redact_url_secrets(str(err)),
                    )
                    return None

            async def _async_detach_zone_from_pool(eid: str) -> None:
                if pool.get_leader(eid) is not None:
                    await pool.remove_member(eid)
                    return
                if pool.owned_decoder(eid) is not None:
                    excluded = (
                        self._externally_turned_off
                        if request.restore
                        else self._externally_turned_off | mutations.silenced_zones
                    )
                    remaining = [
                        m for m in sorted(pool.get_members(eid)) if m not in excluded
                    ]
                    if remaining:
                        new_leader = remaining[0]
                        transferred = await pool.transfer_leadership(eid, new_leader)
                        if transferred is not None:
                            new_leader_ent = self._runtime.media_players.get(new_leader)
                            if new_leader_ent is not None:
                                new_leader_ent._active_decoder = transferred[0]
                        return
                    await pool.release(eid)

            async def _cleanup() -> None:
                try:
                    try:
                        if snapshots:
                            await _best_effort(
                                "stop_decoder", leader._async_stop_decoder(decoder_id)
                            )
                            if request.restore:
                                await _best_effort(
                                    "restore_hardware",
                                    self._async_restore_hardware(
                                        request,
                                        leader,
                                        target_zones,
                                        snapshots,
                                        mutations,
                                        decoder_source,
                                    ),
                                )
                                if pool_books is not None:
                                    await _best_effort(
                                        "restore_books", pool.restore_books(pool_books)
                                    )
                    finally:
                        if tokens_to_revoke:
                            view = self._hass.data.get(DATA_ANNOUNCE_AUDIO_VIEW)
                            if isinstance(view, MyHOMEAnnounceAudioView):
                                for tok in tokens_to_revoke:
                                    view.revoke_token(tok)
                        pool.release_borrowed_decoder(decoder_id)
                        if snapshots:
                            if request.restore:
                                for eid, snap in snapshots.items():
                                    restored = self._runtime.media_players.get(eid)
                                    if restored is not None:
                                        restored._active_decoder = (
                                            None
                                            if eid in self._externally_turned_off
                                            else snap.active_decoder
                                        )
                                for eid in sorted(
                                    self._externally_turned_off & snapshots.keys()
                                ):
                                    await _best_effort(
                                        "detach_external_off",
                                        _async_detach_zone_from_pool(eid),
                                    )
                            else:
                                for eid in sorted(mutations.silenced_zones):
                                    zone = affected_zones[eid]
                                    zone._attr_state = MediaPlayerState.OFF
                                    zone._active_decoder = None
                                    await _best_effort(
                                        "detach_silenced_zone",
                                        _async_detach_zone_from_pool(eid),
                                    )
                        for az in affected_zones.values():
                            az._announcing = False
                            az._announce_hold_state = None
                            _safe_write_zone_state(az)

                    resumed = False
                    if (
                        request.restore
                        and not self._is_stopped()
                        and upstream is not None
                    ):
                        resumed = bool(
                            await _best_effort(
                                "resume_upstream",
                                self._async_resume_upstream(
                                    upstream,
                                    target_decoder,
                                    paused_ma_entities=paused_ma_entities,
                                    snapshots=snapshots,
                                ),
                            )
                        )
                    if request.restore and not self._is_stopped() and not resumed:
                        for eid in mutations.unmuted_decoders:
                            with contextlib.suppress(Exception):
                                await self._hass.services.async_call(
                                    "media_player",
                                    "volume_mute",
                                    {"entity_id": eid, "is_volume_muted": True},
                                    blocking=True,
                                )
                    if snapshots and not resumed and not self._is_stopped():
                        pair_paused = any(
                            (st := self._hass.states.get(eid)) is not None
                            and st.state == MediaPlayerState.PAUSED
                            for eid in {decoder_id, target_decoder}
                        )
                        rearm_state = (
                            MediaPlayerState.PAUSED if pair_paused else MediaPlayerState.IDLE
                        )
                        for az in affected_zones.values():
                            if (
                                self._runtime.media_players.get(az.entity_id) is az
                                and az._attr_state == MediaPlayerState.ON
                                and (az._active_decoder or az._stray_decoder()) == decoder_id
                                and not az._is_decoder_pair_playing(decoder_id)
                            ):
                                az._apply_decoder_state(rearm_state, decoder_id)
                finally:
                    self._cleanup_task = None

            cleanup_task = self._create_background_task(
                _cleanup(), "myhome_announce_cleanup"
            )
            self._cleanup_task = cleanup_task
            await asyncio.shield(cleanup_task)
