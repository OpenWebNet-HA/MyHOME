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
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp
import ifaddr
import yarl
from aiohttp import web
from aiohttp.abc import AbstractResolver, ResolveResult
from homeassistant.components import network as ha_network
from homeassistant.components.media_player.browse_media import (
    async_process_play_media_url,
)
from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.components.media_source import async_resolve_media, is_media_source_id
from homeassistant.components.network.const import MDNS_TARGET_IP, PUBLIC_TARGET_IP
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    CONF_HOST,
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
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.network import NoURLAvailableError, get_url, is_hass_url
from homeassistant.util import dt as dt_util
from homeassistant.util import ssl as ssl_util
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.network import normalize_url
from OWNd.message import OWNSoundCommand, OWNSoundDiffusionCommand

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
from .media_player_routing import async_send_who22_route
from .media_player_source import _ROUTE_REPEAT_WINDOW, _rollback_frame_stamp
from .typing_compat import MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE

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
ANNOUNCE_RESTORE_BUS_TIMEOUT = COMMAND_DELIVERY_TIMEOUT
ANNOUNCE_VOLUME_QUERY_TIMEOUT = 1.0
ANNOUNCE_VOLUME_REPORT_GRACE = 0.25
CAST_DEFAULT_RECEIVER_APP_ID = "CC1AD845"
_IPV6_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_IPV6_COMPAT_V4 = ipaddress.IPv6Network("::/96")
_HAOS_SUPERVISOR_NET = ipaddress.IPv4Network("172.30.32.0/23")
_HAOS_DOCKER_NET = ipaddress.IPv4Network("172.30.232.0/23")
_CONTAINER_BRIDGE_IFACE_RE = re.compile(
    r"^(?:docker\d*|hassio\d*|veth[0-9a-f]+|br-[0-9a-f]{12}|virbr\d*|cni\d*|podman\d*|flannel\..*|lxcbr\d*)$",
    re.IGNORECASE,
)
_SLOW_POLL_DECODER_PLATFORMS = frozenset({"dlna_dmr", "upnp"})
_DECODER_HOST_KEYS = ("host", "ip_address", "address", "ip")
_DECODER_URL_KEYS = ("url", "location", "base_url")
_DECODER_COLD_STATES = frozenset({MediaPlayerState.OFF, "standby"})
_CAST_IDLE_APP_IDS = frozenset({"", "E8C28D3C"})
_EPHEMERAL_URL_MARKERS = ("/api/tts_proxy/", f"{ANNOUNCE_AUDIO_URL_BASE}/")
_ALLOWED_HASS_AUDIO_PREFIXES = ("/api/tts_proxy/", "/local/", "/media/")
_FFMPEG_FORMAT_WHITELIST = (
    "mp3,wav,flac,ogg,aac,mov,matroska,asf,aiff,amr,ac3,eac3,dts,ape,wv,caf"
)
_PLAYLIST_PREFIXES = (
    b"ffconcat",
    b"#extm3u",
    b"v=0\n",
    b"v=0\r\n",
    b"<?xml",
    b"<mpd",
    b"<asx",
    b"[playlist]",
)
_FIRST_NON_ASCII_WS_RE = re.compile(rb"[^ \t\r\n\x0b\x0c]")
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
_REDACT_TTS_PROXY_TOKEN_RE = re.compile(r"/api/tts_proxy/[^/?#\s'\"]+")
_REDACT_QUERY_SECRET_RE = re.compile(
    r"(?<=[?&])([^=&\s'\"]*(?:sig|token|key|pass|secret|auth|cred)[^=&\s'\"]*)=[^&\s'\"]+",
    re.IGNORECASE,
)
_REDACT_USERINFO_RE = re.compile(r"://[^/?#\s'\"]+@")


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
    stray_silent: bool = False
    paused_unparked: bool = False
    is_multi_room_group: bool = False
    confirmed_hw_source: int | None = None
    selected_source_while_off: int | None = None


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
    ma_queue_zones: tuple[tuple[str, tuple[str, ...]], ...] = ()
    decoder_listeners: tuple[str, ...] = ()
    decoder_ma_queue_entities: tuple[str, ...] = ()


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
    disconnected_envs: set[str] = field(default_factory=set)
    unmuted_decoders: list[str] = field(default_factory=list)
    silenced_zones: set[str] = field(default_factory=set)
    woken_zones: set[str] = field(default_factory=set)
    volume_changed_zones: set[str] = field(default_factory=set)
    prepared_targets: set[str] = field(default_factory=set)
    discovered_volumes: dict[str, float] = field(default_factory=dict)


def _redact_url_secrets(text: str) -> str:
    """Mask ephemeral announce/TTS tokens, query auth secrets, and URL credentials."""
    redacted = _REDACT_ANNOUNCE_TOKEN_RE.sub(
        f"{ANNOUNCE_AUDIO_URL_BASE}/[REDACTED].mp3", text
    )
    redacted = _REDACT_TTS_PROXY_TOKEN_RE.sub("/api/tts_proxy/[REDACTED]", redacted)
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
        self._fetched_tokens: set[str] = set()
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
            self._fetched_tokens.discard(token)

        self._expiry_unsubs[token] = async_call_later(
            self._hass, effective_ttl, _on_expire
        )
        return token, f"{ANNOUNCE_AUDIO_URL_BASE}/{token}.mp3"

    @callback
    def was_clip_fetched(self, token: str) -> bool:
        """Return True if at least one HTTP ``GET`` served audio bytes for ``token``."""
        return token in self._fetched_tokens

    @callback
    def revoke_token(self, token: str) -> None:
        """Immediately remove ``token`` and cancel its expiry timer."""
        unsub = self._expiry_unsubs.pop(token, None)
        if unsub is not None:
            unsub()
        self._clips.pop(token, None)
        self._fetched_tokens.discard(token)

    @callback
    def clear(self) -> None:
        """Revoke all stored clips, cancel expiry timers, and detach stop listener."""
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        for token in (
            set(self._clips) | set(self._expiry_unsubs) | set(self._fetched_tokens)
        ):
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
            self._fetched_tokens.add(token)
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
        self._fetched_tokens.add(token)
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


def _is_public_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only for globally routable, non-reserved, non-multicast unicast IPs."""
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in _IPV6_NAT64_WELL_KNOWN or addr in _IPV6_COMPAT_V4:
            if not _is_public_ip(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)):
                return False
    return addr.is_global and not addr.is_multicast and not addr.is_reserved


def _is_global_ip_str(ip_str: str) -> bool:
    """Return True only when ``ip_str`` parses to a globally routable unicast IP."""
    clean = ip_str.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    return _is_public_ip(addr)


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
    return not _is_public_ip(addr)


def _extract_url_hostname(raw_url: str) -> str | None:
    """Return the hostname component of ``raw_url``, or ``None`` if malformed."""
    try:
        return urlsplit(raw_url).hostname
    except ValueError:
        return None


def _normalize_ma_host(
    raw_host: str,
    *,
    ip_only: bool = False,
    allow_loopback: bool = False,
) -> str | None:
    """Normalize a trusted or candidate Music Assistant host and reject unsafe IPs."""
    host = raw_host.strip().lower()
    if not ip_only:
        host = host.rstrip(".")
    if not host:
        return None
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if ip_only:
            return None
        if not allow_loopback and (host == "localhost" or host.endswith(".localhost")):
            return None
        return host
    if isinstance(addr, ipaddress.IPv6Address):
        addr = ipaddress.IPv6Address(int(addr))
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
    if addr.is_loopback:
        return str(addr) if allow_loopback else None
    if (
        addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
        or (
            isinstance(addr, ipaddress.IPv6Address)
            and (addr in _IPV6_NAT64_WELL_KNOWN or addr in _IPV6_COMPAT_V4)
        )
    ):
        return None
    return str(addr)


def _trusted_ma_hosts(hass: HomeAssistant) -> set[str]:
    """Return canonical hostnames/IPs of this HA instance and Music Assistant entries."""
    hosts: set[str] = set()
    config = getattr(hass, "config", None)
    for candidate in (
        getattr(config, "internal_url", None),
        getattr(config, "external_url", None),
    ):
        if (
            isinstance(candidate, str)
            and (host := _extract_url_hostname(candidate))
            and (norm := _normalize_ma_host(host, allow_loopback=True))
        ):
            hosts.add(norm)
    with contextlib.suppress(NoURLAvailableError, ValueError):
        if (host := _extract_url_hostname(get_url(hass, allow_external=False))) and (
            norm := _normalize_ma_host(host, allow_loopback=False)
        ):
            hosts.add(norm)
    local_ip = getattr(getattr(config, "api", None), "local_ip", None)
    if isinstance(local_ip, str) and (
        norm := _normalize_ma_host(local_ip, ip_only=True, allow_loopback=False)
    ):
        hosts.add(norm)
    entries = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    if callable(entries):
        for entry in entries("music_assistant"):
            raw_url = entry.data.get("url")
            if (
                isinstance(raw_url, str)
                and (host := _extract_url_hostname(raw_url))
                and (norm := _normalize_ma_host(host, allow_loopback=True))
            ):
                hosts.add(norm)
    return hosts


def _is_ma_stream_url(hass: HomeAssistant, url: str) -> bool:
    """Return True when ``url`` is a trusted local Music Assistant ``/announcement/`` stream."""
    try:
        parsed = urlsplit(url)
        raw_host = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not raw_host:
        return False
    norm_path = posixpath.normpath(unquote(parsed.path).replace("\\", "/"))
    if not norm_path.startswith("/announcement/"):
        return False
    entries = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    ma_entries = entries("music_assistant") if callable(entries) else []
    components = getattr(getattr(hass, "config", None), "components", ())
    if not ma_entries and "music_assistant" not in components:
        return False
    host = _normalize_ma_host(raw_host, allow_loopback=True)
    if host is None:
        return False
    return host in _trusted_ma_hosts(hass)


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


def _origin_tuple(raw_url: str) -> tuple[str, str, int] | None:
    """Return normalized ``(scheme, host, effective_port)`` for an HTTP(S) URL."""
    try:
        parsed = urlsplit(raw_url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    addr = _parse_ip_unwrapped(host)
    norm_host = str(addr) if addr is not None else host.rstrip(".").lower()
    eff_port = port if port is not None else (443 if parsed.scheme == "https" else 80)
    return (parsed.scheme, norm_host, eff_port)


def _same_http_origin(url_a: str, url_b: str) -> bool:
    """Return True when ``url_a`` and ``url_b`` share the exact HTTP(S) origin."""
    orig_a = _origin_tuple(url_a)
    return orig_a is not None and orig_a == _origin_tuple(url_b)


def _extract_url_origin(raw_url: str | None) -> str:
    """Return credential-free ``scheme://host[:port]`` origin for diagnostics."""
    if not raw_url:
        return "<unknown>"
    try:
        parsed = urlsplit(raw_url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "<unknown>"
    if parsed.scheme not in ("http", "https") or not host:
        return "<unknown>"
    host_fmt = f"[{host}]" if ":" in host else host
    if port is not None:
        return f"{parsed.scheme}://{host_fmt}:{port}"
    return f"{parsed.scheme}://{host_fmt}"


def _rewrite_url_origin(url: str, new_base: str) -> str:
    """Replace ``url``'s ``scheme://authority`` with ``new_base``, keeping path and query."""
    parsed = urlsplit(url)
    base = new_base.rstrip("/")
    suffix = parsed.path or "/"
    if parsed.query:
        suffix = f"{suffix}?{parsed.query}"
    return f"{base}{suffix}"


def _parse_ip_unwrapped(
    raw_host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IPv4/IPv6 literal, stripping ``%scope`` and unwrapping IPv4-mapped IPv6."""
    clean = raw_host.strip().split("%", 1)[0]
    if not clean:
        return None
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_container_bridge_adapter(name: str) -> bool:
    """Return True if interface ``name`` is a container or virtual-only bridge."""
    return bool(_CONTAINER_BRIDGE_IFACE_RE.fullmatch(name.strip()))


def _is_usable_lan_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
    container_only_ips: Collection[ipaddress.IPv4Address | ipaddress.IPv6Address] = (),
) -> bool:
    """Return True when ``addr`` is a LAN-reachable host unicast address."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
    ):
        return False
    if isinstance(addr, ipaddress.IPv4Address) and (
        addr in _HAOS_SUPERVISOR_NET or addr in _HAOS_DOCKER_NET
    ):
        return False
    return addr not in container_only_ips


def _is_http_bound_loopback_only(hass: HomeAssistant) -> bool:
    """Return True when ``hass.http.server_host`` binds exclusively to loopback."""
    server_hosts = getattr(getattr(hass, "http", None), "server_host", None)
    if not isinstance(server_hosts, (list, tuple)) or not server_hosts:
        return False
    for raw in server_hosts:
        if not isinstance(raw, str):
            return False
        host = raw.strip().rstrip(".").lower()
        if host == "localhost" or host.endswith(".localhost"):
            continue
        addr = _parse_ip_unwrapped(host)
        if addr is None or not addr.is_loopback:
            return False
    return True


def _partition_ha_adapter_ips(
    ha_adapters: Iterable[Mapping[str, Any]],
) -> tuple[
    set[ipaddress.IPv4Address | ipaddress.IPv6Address],
    list[ipaddress.IPv4Address | ipaddress.IPv6Address],
]:
    """Partition HA network adapters into ``(bridge_ips, enabled_non_bridge_lan_ips)``."""
    bridge_ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    lan_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for adapter in ha_adapters:
        name = str(adapter.get("name") or "").strip()
        if not name or name.lower() == "lo":
            continue
        is_bridge = _is_container_bridge_adapter(name)
        is_enabled = bool(adapter.get("enabled"))
        for family_key in ("ipv4", "ipv6"):
            for item in adapter.get(family_key) or ():
                raw_addr = item.get("address") if isinstance(item, Mapping) else None
                parsed = (
                    _parse_ip_unwrapped(raw_addr)
                    if isinstance(raw_addr, str)
                    else None
                )
                if parsed is None:
                    continue
                if is_bridge:
                    bridge_ips.add(parsed)
                elif is_enabled and parsed not in lan_ips:
                    lan_ips.append(parsed)
    return bridge_ips, lan_ips


def _load_live_ifaddr_adapters() -> list[tuple[str, list[str]]]:
    """Read current OS network interfaces via ``ifaddr`` off the event loop."""
    rows: list[tuple[str, list[str]]] = []
    for adapter in ifaddr.get_adapters():
        ips: list[str] = []
        for ip_cfg in adapter.ips:
            raw_ip = ip_cfg.ip[0] if isinstance(ip_cfg.ip, tuple) else ip_cfg.ip
            ips.append(raw_ip)
        rows.append((adapter.nice_name, ips))
    return rows


def _probe_outbound_source_ip(
    target_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Query the OS routing table for the outbound source IP reaching ``target_ip``."""
    family = (
        socket.AF_INET6
        if isinstance(target_ip, ipaddress.IPv6Address)
        else socket.AF_INET
    )
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM)
    except Exception:  # noqa: BLE001
        return None
    try:
        sock.setblocking(False)
        sock.connect((str(target_ip), 80))
        sock_addr = sock.getsockname()[0]
    except Exception:  # noqa: BLE001
        return None
    finally:
        sock.close()
    return _parse_ip_unwrapped(str(sock_addr))


def _discover_entity_ips(
    hass: HomeAssistant,
    entity_id: str,
    *,
    container_only_ips: Collection[ipaddress.IPv4Address | ipaddress.IPv6Address] = (),
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Discover literal usable LAN IPs for ``entity_id`` from Device & Config registries."""
    found: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []

    def _add_candidate(raw: Any, *, is_url: bool = False) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        host = _extract_url_hostname(raw) if is_url else raw.strip()
        if not host:
            return
        addr = _parse_ip_unwrapped(host)
        if (
            addr is not None
            and _is_usable_lan_ip(addr, container_only_ips)
            and addr not in found
        ):
            found.append(addr)

    ent_entry = er.async_get(hass).async_get(entity_id)
    if ent_entry is None:
        return found

    cfg_ids: list[str] = []
    if ent_entry.config_entry_id:
        cfg_ids.append(ent_entry.config_entry_id)

    if ent_entry.device_id:
        dev_entry = dr.async_get(hass).async_get(ent_entry.device_id)
        if dev_entry is not None:
            _add_candidate(getattr(dev_entry, "configuration_url", None), is_url=True)
            if dev_entry.config_entry_id and dev_entry.config_entry_id not in cfg_ids:
                cfg_ids.append(dev_entry.config_entry_id)

    get_entry = getattr(getattr(hass, "config_entries", None), "async_get_entry", None)
    if callable(get_entry):
        for cid in cfg_ids:
            cfg = get_entry(cid)
            if cfg is None:
                continue
            for mapping in (cfg.data, cfg.options):
                for h_key in _DECODER_HOST_KEYS:
                    _add_candidate(mapping.get(h_key), is_url=False)
                for u_key in _DECODER_URL_KEYS:
                    _add_candidate(mapping.get(u_key), is_url=True)
    return found


def _extract_gateway_host(
    runtime: MyHOMERuntimeData,
    config_entry: MyHOMEConfigEntry | None = None,
) -> str | None:
    """Extract the configured MyHOME gateway host/IP string if TCP-backed."""
    gw_handler = getattr(runtime, "gateway", None)
    own_gw = getattr(gw_handler, "gateway", None)
    gw_cfg = getattr(gw_handler, "config_entry", None)
    candidates: tuple[Any, ...] = (
        config_entry.data.get(CONF_HOST)
        if config_entry is not None
        and isinstance(getattr(config_entry, "data", None), Mapping)
        else None,
        gw_cfg.data.get(CONF_HOST)
        if gw_cfg is not None and isinstance(getattr(gw_cfg, "data", None), Mapping)
        else None,
        getattr(own_gw, "host", None),
        getattr(own_gw, "address", None),
        getattr(gw_handler, "host", None),
    )
    for raw in candidates:
        if isinstance(raw, str) and (stripped := raw.strip()):
            return stripped
    return None


async def _async_resolve_announce_lan_base_url(
    hass: HomeAssistant,
    *,
    target_decoder: str | None = None,
    decoder_id: str | None = None,
    gateway_host: str | None = None,
) -> str | None:
    """Return a self-healed ``http://<lan_ip>:<port>`` base URL when automatic ``local_ip`` is stale.

    Returns ``None`` whenever explicit ``internal_url``, ``use_ssl=True``, a loopback-only
    ``http.server_host`` bind, or an already-healthy automatic LAN URL is active.
    """
    config = getattr(hass, "config", None)
    internal_url = getattr(config, "internal_url", None)
    if isinstance(internal_url, str) and internal_url.strip():
        return None
    api = getattr(config, "api", None)
    if api is None or getattr(api, "use_ssl", False):
        return None
    if _is_http_bound_loopback_only(hass):
        return None

    components = getattr(config, "components", ())
    ha_adapters: list[Mapping[str, Any]] = []
    if "network" in components:
        with contextlib.suppress(Exception):
            ha_adapters = list(await ha_network.async_get_adapters(hass))

    boot_bridge_ips, boot_lan_ips = _partition_ha_adapter_ips(ha_adapters)
    boot_container_only = boot_bridge_ips - set(boot_lan_ips)

    auto_internal: str | None = None
    with contextlib.suppress(NoURLAvailableError, ValueError):
        auto_internal = get_url(hass, allow_external=False, allow_cloud=False)

    if auto_internal is not None and (
        auto_host := _extract_url_hostname(auto_internal)
    ) is not None:
        auto_addr = _parse_ip_unwrapped(auto_host)
        if auto_addr is None or _is_usable_lan_ip(auto_addr, boot_container_only):
            return None

    live_rows: list[tuple[str, list[str]]] = []
    with contextlib.suppress(Exception):
        live_rows = await hass.async_add_executor_job(_load_live_ifaddr_adapters)

    all_bridge_ips = set(boot_bridge_ips)
    lan_candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = list(
        boot_lan_ips
    )
    for iface_name, raw_ips in live_rows:
        if iface_name.strip().lower() == "lo":
            continue
        is_bridge = _is_container_bridge_adapter(iface_name)
        for raw_ip in raw_ips:
            parsed_ip = _parse_ip_unwrapped(raw_ip)
            if parsed_ip is None:
                continue
            if is_bridge:
                all_bridge_ips.add(parsed_ip)
            elif parsed_ip not in lan_candidates:
                lan_candidates.append(parsed_ip)

    container_only_ips = all_bridge_ips - set(lan_candidates)

    def _accept(
        candidate: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
    ) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        if candidate is not None and _is_usable_lan_ip(candidate, container_only_ips):
            return candidate
        return None

    resolved_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None

    # Tier 1: Outbound route toward target/primary decoder IP(s).
    seen_eids: list[str] = []
    for eid in (target_decoder, decoder_id):
        if eid and eid not in seen_eids:
            seen_eids.append(eid)
    for eid in seen_eids:
        for peer_ip in _discover_entity_ips(
            hass, eid, container_only_ips=container_only_ips
        ):
            if (resolved_ip := _accept(_probe_outbound_source_ip(peer_ip))) is not None:
                break
        if resolved_ip is not None:
            break

    # Tier 2: Outbound route toward MyHOME gateway IP/host.
    if resolved_ip is None and gateway_host:
        gw_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        if (gw_lit := _parse_ip_unwrapped(gateway_host)) is not None:
            if _is_usable_lan_ip(gw_lit, container_only_ips):
                gw_ips.append(gw_lit)
        else:
            loop = getattr(hass, "loop", None) or asyncio.get_running_loop()
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(1.5):
                    infos = await loop.getaddrinfo(
                        gateway_host, 80, type=socket.SOCK_DGRAM
                    )
                for _fam, _stype, _proto, _canon, sockaddr in infos:
                    if (
                        (g_ip := _parse_ip_unwrapped(str(sockaddr[0]))) is not None
                        and _is_usable_lan_ip(g_ip, container_only_ips)
                        and g_ip not in gw_ips
                    ):
                        gw_ips.append(g_ip)
        for gw_ip in gw_ips:
            if (resolved_ip := _accept(_probe_outbound_source_ip(gw_ip))) is not None:
                break

    # Tier 3: Default mDNS / WAN route probe + HA network.async_get_source_ip fallback.
    if resolved_ip is None:
        for route_target in (MDNS_TARGET_IP, PUBLIC_TARGET_IP):
            target_addr = ipaddress.ip_address(route_target)
            if (
                resolved_ip := _accept(_probe_outbound_source_ip(target_addr))
            ) is not None:
                break
    if resolved_ip is None and "network" in components:
        for net_target in (MDNS_TARGET_IP, None):
            with contextlib.suppress(Exception):
                raw_src = (
                    await ha_network.async_get_source_ip(hass, target_ip=net_target)
                    if net_target is not None
                    else await ha_network.async_get_source_ip(hass)
                )
                if (
                    isinstance(raw_src, str)
                    and (resolved_ip := _accept(_parse_ip_unwrapped(raw_src)))
                    is not None
                ):
                    break

    # Tier 4: Live non-container interface scan (preferring IPv4 over IPv6).
    if resolved_ip is None:
        usable_v4 = [
            ip
            for ip in lan_candidates
            if isinstance(ip, ipaddress.IPv4Address)
            and _is_usable_lan_ip(ip, container_only_ips)
        ]
        usable_v6 = [
            ip
            for ip in lan_candidates
            if isinstance(ip, ipaddress.IPv6Address)
            and _is_usable_lan_ip(ip, container_only_ips)
        ]
        if usable_v4:
            resolved_ip = usable_v4[0]
        elif usable_v6:
            resolved_ip = usable_v6[0]

    if resolved_ip is None:
        return None

    port = int(getattr(api, "port", 8123) or 8123)
    healed_base = normalize_url(
        str(yarl.URL.build(scheme="http", host=str(resolved_ip), port=port))
    )
    LOGGER.debug(
        "MyHOME announce: self-healed non-LAN Home Assistant base URL (%s -> %s)",
        auto_internal or "unavailable",
        healed_base,
    )
    return healed_base


def _likely_completed_short_poll_clip(
    hass: HomeAssistant,
    target_decoder: str,
    *,
    media_url: str | None,
    pre_play_content_id: str | None,
    start_budget: float,
) -> bool:
    """Return True if a slow-polling DLNA/UPnP renderer likely finished a short unmerged clip."""
    if not media_url:
        return False
    ent_entry = er.async_get(hass).async_get(target_decoder)
    if ent_entry is None or ent_entry.platform not in _SLOW_POLL_DECODER_PLATFORMS:
        return False
    cur_st = hass.states.get(target_decoder)
    if cur_st is None or cur_st.state != MediaPlayerState.IDLE:
        return False
    cur_cid = cur_st.attributes.get("media_content_id")
    if (
        not isinstance(cur_cid, str)
        or cur_cid != media_url
        or cur_cid == pre_play_content_id
    ):
        return False
    raw_dur = cur_st.attributes.get("media_duration")
    return (
        isinstance(raw_dur, (int, float))
        and not isinstance(raw_dur, bool)
        and 0.0 < float(raw_dur) < start_budget
    )


def _is_hass_url_safe(
    hass: HomeAssistant,
    url: str,
    *,
    trusted_hass_base: str | None = None,
) -> bool:
    """Return True if ``url`` targets this HA instance, tolerating invalid api.local_ip."""
    try:
        if is_hass_url(hass, url):
            return True
    except ValueError:
        pass
    return trusted_hass_base is not None and _same_http_origin(url, trusted_hass_base)


def _validate_hass_audio_path(raw_path: str) -> None:
    """Enforce that a Home Assistant path resolves within allowed audio prefixes."""
    norm_path = posixpath.normpath(unquote(raw_path).replace("\\", "/"))
    if not norm_path.startswith(_ALLOWED_HASS_AUDIO_PREFIXES):
        raise _InvalidMediaUrlError("Blocked Home Assistant URL outside audio paths")


def _validate_resolved_media_url(
    hass: HomeAssistant,
    url: str,
    *,
    allow_ma_local: bool = False,
    trusted_hass_base: str | None = None,
) -> None:
    """Validate URL scheme/port and HA audio-path allowlist before signing or playback."""
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
    except ValueError as err:
        raise _InvalidMediaUrlError("Invalid audio URL") from err
    if (
        not parsed.scheme
        and not parsed.netloc
        and url.startswith("/")
        and not url.startswith("//")
    ):
        _validate_hass_audio_path(parsed.path)
        return
    if parsed.scheme not in ("http", "https") or not hostname or "\\" in parsed.netloc:
        raise _InvalidMediaUrlError("Unsupported audio URL scheme")
    try:
        _ = parsed.port
    except ValueError as err:
        raise _InvalidMediaUrlError("Invalid port in audio URL") from err
    if allow_ma_local and _is_ma_stream_url(hass, url):
        return
    if _is_hass_url_safe(hass, url, trusted_hass_base=trusted_hass_base):
        _validate_hass_audio_path(parsed.path)


def _is_playlist_or_manifest_payload(buf: bytes | bytearray) -> bool:
    """Return True when ``buf`` begins with a playlist or manifest header."""
    match = _FIRST_NON_ASCII_WS_RE.search(buf)
    if match is None:
        return False
    pos = match.start()
    if buf[pos : pos + 3] == b"\xef\xbb\xbf":
        after_bom = _FIRST_NON_ASCII_WS_RE.search(buf, pos + 3)
        if after_bom is None:
            return False
        pos = after_bom.start()
    head = bytes(buf[pos : pos + 32]).lower()
    return head.startswith(_PLAYLIST_PREFIXES)


async def _async_validate_download_url(
    hass: HomeAssistant,
    url: str,
    *,
    allow_hass: bool = True,
    allow_ma_local: bool = False,
    is_redirect: bool = False,
    trusted_hass_base: str | None = None,
) -> bool:
    """Enforce HTTP(S) scheme, HA audio path allowlist, and DNS-resolved SSRF bounds.

    Returns ``True`` when ``url`` targets this Home Assistant instance or a
    verified local Music Assistant ``/announcement/`` stream, or ``False`` for
    validated external public hosts.
    """
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
    except ValueError as err:
        raise _InvalidMediaUrlError(
            "Unsupported redirect URL" if is_redirect else "Invalid audio URL"
        ) from err
    if parsed.scheme not in ("http", "https") or not hostname or "\\" in parsed.netloc:
        raise _InvalidMediaUrlError(
            "Unsupported redirect URL" if is_redirect else "Unsupported audio URL scheme"
        )
    try:
        port = parsed.port
    except ValueError as err:
        raise _InvalidMediaUrlError("Invalid port in audio URL") from err
    if allow_ma_local and not is_redirect and _is_ma_stream_url(hass, url):
        return True
    if _is_hass_url_safe(hass, url, trusted_hass_base=trusted_hass_base):
        if not allow_hass:
            raise _PrivateHostError("Blocked redirect to private or local address")
        _validate_hass_audio_path(parsed.path)
        return True
    if _is_local_or_private_host(hostname):
        raise _PrivateHostError(
            "Blocked redirect to private or local address"
            if is_redirect
            else "Blocked download from private or local address"
        )
    effective_port = port or (443 if parsed.scheme == "https" else 80)
    loop = getattr(hass, "loop", None) or asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            hostname,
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


async def _async_download_audio(
    hass: HomeAssistant,
    url: str,
    *,
    allow_ma_local: bool = False,
    trusted_hass_base: str | None = None,
) -> bytes:
    """Download audio bytes from an ``http://`` or ``https://`` URL with safety bounds."""
    is_local = await _async_validate_download_url(
        hass,
        url,
        allow_ma_local=allow_ma_local,
        trusted_hass_base=trusted_hass_base,
    )
    allow_hass = _is_hass_url_safe(
        hass, url, trusted_hass_base=trusted_hass_base
    ) and not (allow_ma_local and _is_ma_stream_url(hass, url))
    timeout = aiohttp.ClientTimeout(total=AUDIO_DOWNLOAD_TIMEOUT)
    current_url = url

    for _ in range(MAX_AUDIO_REDIRECTS + 1):
        session = (
            async_get_clientsession(hass)
            if is_local
            else _async_get_external_session(hass)
        )
        async with session.get(
            current_url, timeout=timeout, allow_redirects=False
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                next_url = urljoin(current_url, location) if location else ""
                is_local = await _async_validate_download_url(
                    hass,
                    next_url,
                    allow_hass=allow_hass,
                    is_redirect=True,
                    trusted_hass_base=trusted_hass_base,
                )
                allow_hass = is_local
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
            if _is_playlist_or_manifest_payload(buf):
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
    ]
    for path in input_paths:
        args.extend(
            [
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                _FFMPEG_FORMAT_WHITELIST,
                "-i",
                path,
            ]
        )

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


async def _async_gather_or_raise[T](*coros: Coroutine[Any, Any, T]) -> list[T]:
    """Await ``coros`` with ``return_exceptions=True`` and re-raise the first error."""
    results = await asyncio.gather(*coros, return_exceptions=True)
    values: list[T] = []
    for item in results:
        if isinstance(item, BaseException):
            raise item
        values.append(item)
    return values


async def async_merge_audio_stream(
    hass: HomeAssistant,
    urls: list[str],
    lead_in_ms: int,
    *,
    max_duration: float = 315.0,
    log_missing_as_warning: bool = True,
    allow_ma_local_urls: Collection[str] = (),
    trusted_hass_base: str | None = None,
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

    ma_allowed = set(allow_ma_local_urls)
    if len(urls) == 1:
        payloads = [
            await _async_download_audio(
                hass,
                urls[0],
                allow_ma_local=urls[0] in ma_allowed,
                trusted_hass_base=trusted_hass_base,
            )
        ]
    else:
        payloads = await _async_gather_or_raise(
            *(
                _async_download_audio(
                    hass,
                    url,
                    allow_ma_local=url in ma_allowed,
                    trusted_hass_base=trusted_hass_base,
                )
                for url in urls
            )
        )
    downloaded = [(f"in_{idx}.bin", payload) for idx, payload in enumerate(payloads)]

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


def is_music_assistant_announce(
    hass: HomeAssistant,
    entity_ids: Iterable[str],
    media_id: str,
    extra: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when an entity-level ``announce=True`` call originated from Music Assistant.

    Upstream Music Assistant's ``hass`` provider invokes Home Assistant
    ``media_player.play_media(..., announce=True)`` using trusted MA
    ``/announcement/`` stream URLs or a matching MA shadow-player
    ``media_content_id``. Caller-supplied ``extra`` keys (such as
    ``announce_volume``, ``pre_announce``, or ``use_pre_announce``) are
    announcement options and do not imply Music Assistant origin.
    """
    _ = extra
    return bool(
        _is_ma_stream_url(hass, media_id)
        or _is_ma_announcement_stream(hass, entity_ids, media_id)
    )


def _detect_active_ma_queues_with_zones(
    hass: HomeAssistant, zone_ids: Iterable[str]
) -> dict[str, list[str]]:
    """Resolve active Music Assistant queue owners and their listening MyHOME zones.

    Music Assistant's ``hass_players`` provider sets ``unique_id == HA entity_id``
    and exposes ``active_queue == owning_player_id`` (a ``syncgroup_<id>`` for
    Sync Groups, or the zone's own ``entity_id`` for solo playback).
    """
    ent_reg = er.async_get(hass)
    owners: dict[str, list[str]] = {}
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
        zone_list = owners.setdefault(resolved, [])
        if zone_id not in zone_list:
            zone_list.append(zone_id)
    return owners


def _detect_active_ma_queues(
    hass: HomeAssistant, zone_ids: Iterable[str]
) -> tuple[str, ...]:
    """Resolve active Music Assistant queue owners via O(1) two-hop Entity Registry lookup."""
    return tuple(_detect_active_ma_queues_with_zones(hass, zone_ids))


def _snapshot_upstream_playback(
    hass: HomeAssistant,
    zone_ids: Iterable[str],
    decoder_id: str,
    target_decoder: str,
    *,
    from_music_assistant: bool,
    decoder_listeners: Iterable[str] | None = None,
) -> UpstreamPlaybackSnapshot:
    """Capture upstream Music Assistant or direct Cast playback state before interruption."""
    decoder_listeners_tuple = (
        tuple(decoder_listeners) if decoder_listeners is not None else ()
    )
    decoder_listener_set = (
        set(decoder_listeners_tuple) if decoder_listeners is not None else None
    )
    ma_queue_map = (
        {}
        if from_music_assistant
        else _detect_active_ma_queues_with_zones(hass, zone_ids)
    )
    ma_queues = tuple(ma_queue_map)
    ma_queue_zones = tuple(
        (owner, tuple(zones)) for owner, zones in ma_queue_map.items()
    )
    decoder_ma_queues = tuple(
        owner
        for owner, zones in ma_queue_map.items()
        if decoder_listener_set is None
        or any(z in decoder_listener_set for z in zones)
    )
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
            not decoder_ma_queues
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
                and raw_pos >= 0
                and isinstance(raw_dur, (int, float))
                and not isinstance(raw_dur, bool)
                and raw_dur > 0
                and isinstance(raw_feat, int)
                and not isinstance(raw_feat, bool)
                and bool(raw_feat & int(MediaPlayerEntityFeature.SEEK))
            ):
                pos = float(raw_pos)
                updated_at = target_state.attributes.get("media_position_updated_at")
                if isinstance(updated_at, str):
                    updated_at = dt_util.parse_datetime(updated_at)
                if (
                    isinstance(updated_at, datetime)
                    and target_state.state == MediaPlayerState.PLAYING
                ):
                    now_utc = dt_util.utcnow()
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=now_utc.tzinfo)
                    elapsed = max(0.0, (now_utc - updated_at).total_seconds())
                    pos = min(float(raw_dur), pos + elapsed)
                if pos > 0:
                    replay_pos = pos
                    replay_seekable = True

    return UpstreamPlaybackSnapshot(
        ma_queue_entities=ma_queues,
        decoder_was_playing=decoder_was_playing,
        replay_url=replay_url,
        replay_content_type=replay_type,
        replay_position=replay_pos,
        replay_seekable=replay_seekable,
        pre_play_content_id=pre_play_content_id,
        ma_queue_zones=ma_queue_zones,
        decoder_listeners=decoder_listeners_tuple,
        decoder_ma_queue_entities=decoder_ma_queues,
    )


def _normalize_extra_volume(extra: Mapping[str, Any]) -> float | None:
    """Normalize ``extra['volume']`` (0..1) or optional caller ``extra['announce_volume']`` (0..100)."""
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


def _build_announce_clip_url(
    hass: HomeAssistant,
    url_path: str,
    *,
    base_url: str | None = None,
) -> str:
    """Build an absolute clip URL without appending HA ``?authSig=`` query parameters."""
    if base_url is not None:
        return f"{base_url.rstrip('/')}{url_path}"
    try:
        base = get_url(hass)
    except NoURLAvailableError:
        return async_process_play_media_url(hass, url_path)
    return f"{base.rstrip('/')}{url_path}"


def _muted_decoder_entities(
    hass: HomeAssistant, decoder_id: str, target_decoder: str
) -> list[str]:
    """Return online backend decoder entities currently reporting ``is_volume_muted=True``."""
    entities = [target_decoder]
    if decoder_id != target_decoder:
        entities.append(decoder_id)
    return [
        eid
        for eid in entities
        if (st := hass.states.get(eid)) is not None
        and st.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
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
        from_ma = is_music_assistant_announce(
            self._hass, entity_ids, media_id, extra
        )
        norm_media_type = (
            media_type.strip()
            if isinstance(media_type, str) and media_type.strip()
            else MediaType.MUSIC
        )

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
        except Exception as err:  # noqa: BLE001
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
                # Never start a new announcement while a prior detached shielded
                # cleanup task is still stopping the decoder or restoring the bus.
                while (
                    (prior_cleanup := self._cleanup_task) is not None
                    and not prior_cleanup.done()
                ):
                    try:
                        await asyncio.shield(prior_cleanup)
                    except asyncio.CancelledError:
                        if not prior_cleanup.cancelled() or (
                            cur_task is not None and cur_task.cancelling() > 0
                        ):
                            raise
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
        allow_ma_local: bool = False,
        healed_lan_base: str | None = None,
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
        try:
            _validate_resolved_media_url(
                self._hass,
                resolved_url,
                allow_ma_local=allow_ma_local,
                trusted_hass_base=healed_lan_base,
            )
        except _InvalidMediaUrlError as err:
            reason = _redact_url_secrets(str(err))
            raise ServiceValidationError(
                f"Invalid announcement audio URL for {entity_id}: {reason}",
                translation_domain=DOMAIN,
                translation_key="announce_invalid_media_url",
                translation_placeholders={"entity_id": entity_id, "error": reason},
            ) from err
        is_ma_url = allow_ma_local and _is_ma_stream_url(self._hass, resolved_url)
        is_ha_audio = not is_ma_url and (
            resolved_url.startswith("/")
            or _is_hass_url_safe(
                self._hass, resolved_url, trusted_hass_base=healed_lan_base
            )
        )
        try:
            processed = async_process_play_media_url(self._hass, resolved_url)
        except HomeAssistantError:
            if healed_lan_base is None or not resolved_url.startswith("/"):
                raise
            signed_rel = async_process_play_media_url(
                self._hass, resolved_url, allow_relative_url=True
            )
            return f"{healed_lan_base.rstrip('/')}{signed_rel}"
        if healed_lan_base is not None and is_ha_audio:
            return _rewrite_url_origin(processed, healed_lan_base)
        return processed

    async def _async_prepare_media(
        self,
        request: AnnouncementRequest,
        target_decoder: str,
        *,
        entity_id: str,
        lead_in_ms: int | None = None,
        healed_lan_base: str | None = None,
    ) -> tuple[list[str], tuple[bytes, float] | None]:
        """Resolve URLs and optionally merge into one MP3 payload (stored after bus wake).

        Returns ``(play_urls, merged_clip)`` where ``merged_clip`` is ``(mp3_bytes, duration)``
        when ``ffmpeg`` produced a merged buffer, or ``None`` for direct playback.
        """
        main_coro = self._async_resolve_media_url(
            message=request.message,
            tts_entity=request.tts_entity,
            language=request.language,
            tts_options=request.tts_options,
            media_id=request.media_content_id,
            target_media_player=target_decoder,
            entity_id=entity_id,
            allow_ma_local=request.from_music_assistant,
            healed_lan_base=healed_lan_base,
        )
        if request.pre_announce_url:
            pre_coro = self._async_resolve_media_url(
                message=None,
                tts_entity=None,
                language=None,
                tts_options=None,
                media_id=request.pre_announce_url,
                target_media_player=target_decoder,
                entity_id=entity_id,
                healed_lan_base=healed_lan_base,
            )
            main_url, pre_url = await _async_gather_or_raise(main_coro, pre_coro)
            urls_to_merge = [pre_url, main_url]
        else:
            main_url = await main_coro
            urls_to_merge = [main_url]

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
                    allow_ma_local_urls=(
                        (main_url,) if request.from_music_assistant else ()
                    ),
                    trusted_hass_base=healed_lan_base,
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
        command: OWNSoundCommand | OWNSoundDiffusionCommand,
        futures: list[asyncio.Future[Any]],
        *,
        stamp_wake_echo: bool = False,
        stamp_fallback_area_echo: bool = False,
    ) -> Any:
        """Queue one SCS frame, record its delivery future if present, and return it."""
        wake_gen: int | None = None
        if stamp_wake_echo:
            zone._wake_off_gen += 1
            wake_gen = zone._wake_off_gen
            zone._wake_off_sent_at = time.monotonic()
            zone._wake_off_pending = True
        fallback_gen: int | None = None
        if stamp_fallback_area_echo:
            fallback_gen = zone._arm_fallback_area_echo()
        try:
            written = await zone._gateway_handler.send(command)
        except BaseException:
            if stamp_wake_echo:
                zone._clear_wake_echo()
            if fallback_gen is not None:
                zone._clear_fallback_area_echo(fallback_gen)
            raise
        if stamp_wake_echo:
            zone._stamp_wake_echo_when_written(written, wake_gen)
        if fallback_gen is not None:
            zone._stamp_fallback_area_echo_when_written(written, fallback_gen)
        if isinstance(written, asyncio.Future):
            written.add_done_callback(_consume_future_exception)
            futures.append(written)
        return written

    async def _async_send_routing_frame(
        self,
        zone: MyHOMEMediaPlayer,
        frame: str,
        futures: list[asyncio.Future[Any]],
    ) -> Any:
        """Queue a matrix routing frame with automatic ``routing_recent`` rollback on failure."""
        recent = self._runtime.routing_recent
        now = time.monotonic()
        recent[frame] = now
        try:
            written = await zone._gateway_handler.send(OWNSoundCommand(frame))
        except BaseException:
            _rollback_frame_stamp(recent, frame, now)
            raise
        if isinstance(written, asyncio.Future):
            def _on_route_written(
                fut: asyncio.Future[Any],
                *,
                _recent: dict[str, float] = recent,
                _frame: str = frame,
                _stamped_at: float = now,
            ) -> None:
                if _is_future_failed(fut):
                    _rollback_frame_stamp(_recent, _frame, _stamped_at)

            written.add_done_callback(_on_route_written)
            written.add_done_callback(_consume_future_exception)
            futures.append(written)
        return written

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
        try:
            done, pending = await asyncio.wait(futures, timeout=timeout)
        except asyncio.CancelledError:
            if strict:
                for fut in futures:
                    if not fut.done():
                        fut.cancel()
            raise
        if strict:
            for fut in pending:
                fut.cancel()
            if pending or any(_is_future_failed(fut) for fut in done):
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

    async def _async_prepare_decoder(
        self,
        leader: MyHOMEMediaPlayer,
        decoder_id: str,
        target_decoder: str,
        mutations: _BusMutations,
    ) -> None:
        """Wake decoder(s) in parallel, apply feed volume, and unmute muted entities."""
        wake_targets = (
            (decoder_id, target_decoder)
            if decoder_id != target_decoder
            else (target_decoder,)
        )
        if len(wake_targets) > 1:
            await asyncio.gather(
                *(self._async_wake_decoder(wake_eid) for wake_eid in wake_targets),
                return_exceptions=True,
            )
        else:
            await self._async_wake_decoder(wake_targets[0])
        await leader._async_apply_decoder_feed_volume(decoder_id, suppress_errors=True)
        muted = _muted_decoder_entities(self._hass, decoder_id, target_decoder)
        if muted:
            async def _unmute(eid: str) -> None:
                with contextlib.suppress(Exception):
                    mutations.unmuted_decoders.append(eid)
                    await self._hass.services.async_call(
                        "media_player",
                        "volume_mute",
                        {"entity_id": eid, "is_volume_muted": False},
                        blocking=True,
                    )

            await asyncio.gather(
                *(_unmute(eid) for eid in muted),
                return_exceptions=True,
            )

    async def _async_wait_volume_reports(
        self,
        zones: list[tuple[str, MyHOMEMediaPlayer]],
        *,
        timeout: float,
    ) -> None:
        """Wait briefly for event-session Dimension 1 volume reports to land on ``zones``."""
        watched = [zone.entity_id for _, zone in zones]
        done_ev = asyncio.Event()

        def _all_reported() -> bool:
            return all(zone._attr_volume_level is not None for _, zone in zones)

        @callback
        def _on_state(_event: Event[EventStateChangedData]) -> None:
            if _all_reported():
                done_ev.set()

        unsub = async_track_state_change_event(self._hass, watched, _on_state)
        try:
            if _all_reported():
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done_ev.wait(), timeout=timeout)
        finally:
            unsub()

    async def _async_query_unknown_volumes(
        self,
        target_zones: list[tuple[str, MyHOMEMediaPlayer]],
        snapshots: Mapping[str, ZoneAnnouncementSnapshot],
        mutations: _BusMutations,
        preceding_futures: list[asyncio.Future[Any]],
        *,
        leader_entity_id: str,
    ) -> None:
        """Best-effort query of unknown target volumes before overwriting with announce volume."""
        unknown_targets: list[tuple[str, MyHOMEMediaPlayer]] = []
        for snap_eid, zone in target_zones:
            snap = snapshots[snap_eid]
            if snap.volume_level is not None or snap.is_muted:
                continue
            if zone._attr_volume_level is not None:
                mutations.discovered_volumes[snap_eid] = zone._attr_volume_level
            else:
                unknown_targets.append((snap_eid, zone))
        if not unknown_targets:
            return

        query_futures: list[asyncio.Future[Any]] = []
        for _snap_eid, zone in unknown_targets:
            with contextlib.suppress(Exception):
                written = await zone._gateway_handler.send_status_request(
                    zone._cmd_request_volume()
                )
                if isinstance(written, asyncio.Future):
                    written.add_done_callback(_consume_future_exception)
                    query_futures.append(written)

        if query_futures:
            try:
                if preceding_futures:
                    bus_deadline = max(
                        COMMAND_DELIVERY_TIMEOUT, len(preceding_futures) * 2.5
                    )
                    await self._async_await_futures(
                        preceding_futures,
                        timeout=bus_deadline,
                        strict=True,
                        entity_id=leader_entity_id,
                    )
                    preceding_futures.clear()
                query_timeout = max(
                    ANNOUNCE_VOLUME_QUERY_TIMEOUT, len(query_futures) * 1.5
                )
                done, pending = await asyncio.wait(
                    query_futures, timeout=query_timeout
                )
                for fut in pending:
                    fut.cancel()
                any_succeeded = any(not _is_future_failed(fut) for fut in done)
                unresolved = [
                    (snap_eid, zone)
                    for snap_eid, zone in unknown_targets
                    if zone._attr_volume_level is None
                ]
                if any_succeeded and unresolved:
                    await self._async_wait_volume_reports(
                        unresolved, timeout=ANNOUNCE_VOLUME_REPORT_GRACE
                    )
            except BaseException:
                for fut in query_futures:
                    if not fut.done():
                        fut.cancel()
                raise

        for snap_eid, zone in unknown_targets:
            if zone._attr_volume_level is not None:
                mutations.discovered_volumes[snap_eid] = zone._attr_volume_level

    async def _async_prepare_bus(
        self,
        request: AnnouncementRequest,
        leader: MyHOMEMediaPlayer,
        target_zones: list[tuple[str, MyHOMEMediaPlayer]],
        snapshots: dict[str, ZoneAnnouncementSnapshot],
        decoder_id: str,
        target_decoder: str,
        decoder_source: int,
        mutations: _BusMutations,
        *,
        decoder_was_playing: bool = False,
    ) -> float | None:
        """Silence unselected zones on source, wake/route/volume targets, return last wake/route ACK time."""
        futures: list[asyncio.Future[Any]] = []
        wake_route_futures: list[asyncio.Future[Any]] = []
        woke_or_routed = False
        target_ids = {snap_eid for snap_eid, _ in target_zones}

        try:
            # 1. Physically silence non-targeted ON zones (active streaming group members,
            #    co-environment streaming zones, stray ON rooms on decoder_source, and
            #    pending-off zones) BEFORE announcement audio hits the bus.
            for snap in snapshots.values():
                if snap.temporarily_silenced:
                    zone = self._runtime.media_players.get(
                        self._resolve_zone_id(snap.entity_id)
                    )
                    if zone is None:
                        continue
                    mutations.silenced_zones.add(snap.entity_id)
                    await self._async_send_frame(
                        zone,
                        zone._cmd_turn_off(),
                        futures,
                        stamp_wake_echo=True,
                    )

            mutations.prepared_targets.update(target_ids)

            # 2. Wake OFF or parked target zones (skip already-ON zones to save ~1.0 s each).
            for snap_eid, zone in target_zones:
                snap = snapshots[snap_eid]
                if not snap.was_on or snap.was_parked:
                    woke_or_routed = True
                    mutations.woken_zones.add(snap_eid)
                    w_off = await self._async_send_frame(
                        zone,
                        zone._cmd_turn_off(),
                        futures,
                        stamp_wake_echo=True,
                    )
                    w_on = await self._async_send_frame(
                        zone,
                        zone._cmd_turn_on(),
                        futures,
                        stamp_fallback_area_echo=True,
                    )
                    if isinstance(w_off, asyncio.Future):
                        wake_route_futures.append(w_off)
                    if isinstance(w_on, asyncio.Future):
                        wake_route_futures.append(w_on)
                    zone._attr_state = MediaPlayerState.ON
                    zone._parked = False

            # 3. Deduplicated matrix routing per target environment (skipping env 0 / unroutable
            #    and environments already bus-confirmed on decoder_source).
            envs_to_route: list[tuple[str, MyHOMEMediaPlayer]] = []
            seen_envs: set[str] = set()
            for snap_eid, zone in target_zones:
                env = snapshots[snap_eid].environment
                if env is None or env == "0" or env in seen_envs:
                    continue
                seen_envs.add(env)
                if zone._routing_frames(decoder_source) is not None:
                    env_needs_route = any(
                        s.environment == env
                        and (
                            not s.source_known
                            or s.source_num != decoder_source
                            or (
                                s.entity_id in target_ids
                                and (
                                    s.confirmed_hw_source != decoder_source
                                    or s.selected_source_while_off is not None
                                )
                            )
                        )
                        for s in snapshots.values()
                    )
                    if env_needs_route:
                        envs_to_route.append((env, zone))

            if envs_to_route:
                woke_or_routed = True
                if leader._uses_who22_commands():
                    for env, zone in envs_to_route:
                        frame_count = 0

                        async def _send_prepare(
                            cmd: OWNSoundDiffusionCommand,
                            z: MyHOMEMediaPlayer = zone,
                            e: str = env,
                        ) -> Any:
                            nonlocal frame_count
                            first_frame = frame_count == 0
                            frame_count += 1
                            mutations.touched_envs.add(e)
                            mutations.disconnected_envs.add(e)
                            for snap in snapshots.values():
                                if snap.environment == e:
                                    co_zone = self._runtime.media_players.get(
                                        self._resolve_zone_id(snap.entity_id)
                                    )
                                    if co_zone is not None:
                                        co_zone._confirmed_hw_source = None
                            try:
                                written = await self._async_send_frame(z, cmd, futures)
                            except BaseException:
                                if first_frame:
                                    mutations.touched_envs.discard(e)
                                    mutations.disconnected_envs.discard(e)
                                raise
                            if isinstance(written, asyncio.Future):
                                wake_route_futures.append(written)
                            return written

                        await async_send_who22_route(
                            _send_prepare,
                            env,
                            decoder_source,
                            routing_recent=self._runtime.routing_recent,
                            who22_disconnect_echoes=self._runtime.who22_disconnect_echoes,
                        )
                        label = zone._source_label(decoder_source)
                        for snap in snapshots.values():
                            if snap.environment == env:
                                co_zone = self._runtime.media_players.get(
                                    self._resolve_zone_id(snap.entity_id)
                                )
                                if co_zone is not None:
                                    co_zone._attr_source = label
                else:
                    source_frame = f"*16*3*{100 + decoder_source}##"
                    recent_src_ts = self._runtime.routing_recent.get(source_frame)
                    skip_source_frame = decoder_was_playing or (
                        recent_src_ts is not None
                        and time.monotonic() - recent_src_ts < _ROUTE_REPEAT_WINDOW
                    )
                    if not skip_source_frame:
                        w_src = await self._async_send_routing_frame(
                            leader, source_frame, futures
                        )
                        if isinstance(w_src, asyncio.Future):
                            wake_route_futures.append(w_src)
                    for env, zone in envs_to_route:
                        zone._evict_env_routing_recent(env, keep_source=decoder_source)
                        route_frame = f"*16*3*1{env}{decoder_source}##"
                        mutations.touched_envs.add(env)
                        label = zone._source_label(decoder_source)
                        for snap in snapshots.values():
                            if snap.environment == env:
                                co_zone = self._runtime.media_players.get(
                                    self._resolve_zone_id(snap.entity_id)
                                )
                                if co_zone is not None:
                                    co_zone._attr_source = label
                                    co_zone._confirmed_hw_source = None
                        w_route = await self._async_send_routing_frame(
                            zone, route_frame, futures
                        )
                        if isinstance(w_route, asyncio.Future):
                            wake_route_futures.append(w_route)

            # 4. Query unknown original volumes (best-effort) then apply temporary volume.
            if request.volume is not None:
                await self._async_query_unknown_volumes(
                    target_zones,
                    snapshots,
                    mutations,
                    futures,
                    leader_entity_id=leader.entity_id,
                )
                hw_vol = max(0, min(31, int(round(request.volume * 31.0))))
                for snap_eid, zone in target_zones:
                    snap = snapshots[snap_eid]
                    orig_vol = (
                        snap.volume_level
                        if snap.volume_level is not None
                        else mutations.discovered_volumes.get(snap_eid)
                    )
                    cur_hw = (
                        int(round(orig_vol * 31.0)) if orig_vol is not None else None
                    )
                    if cur_hw != hw_vol or snap.is_muted:
                        mutations.volume_changed_zones.add(snap_eid)
                        await self._async_send_frame(
                            zone, zone._cmd_set_volume(hw_vol), futures
                        )
                        zone._attr_volume_level = hw_vol / 31.0
                        zone._attr_is_volume_muted = False

            bus_deadline = max(COMMAND_DELIVERY_TIMEOUT, len(futures) * 2.5)
            await self._async_await_futures(
                futures,
                timeout=bus_deadline,
                strict=True,
                entity_id=leader.entity_id,
            )
        except BaseException:
            for fut in futures:
                if not fut.done():
                    fut.cancel()
            raise

        mutations.disconnected_envs.clear()
        for env in mutations.touched_envs:
            for snap in snapshots.values():
                if snap.environment == env:
                    co_zone = self._runtime.media_players.get(
                        self._resolve_zone_id(snap.entity_id)
                    )
                    if co_zone is not None:
                        co_zone._confirmed_hw_source = (
                            decoder_source
                            if co_zone._attr_state == MediaPlayerState.ON
                            and snap.entity_id not in mutations.silenced_zones
                            else None
                        )

        if not woke_or_routed:
            return None
        ts_values = [
            float(val)
            for fut in wake_route_futures
            if fut.done()
            and not fut.cancelled()
            and fut.exception() is None
            and isinstance((val := fut.result()), (int, float))
            and not isinstance(val, bool)
        ]
        return max(ts_values) if ts_values else time.monotonic()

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
        media_url: str | None = None,
    ) -> None:
        """Two-phase unique-token tracker: pre-arm listener, confirm start, enforce floor, await idle."""
        loop = asyncio.get_running_loop()
        started_ev = asyncio.Event()
        idle_ev = asyncio.Event()
        started_at: float | None = None
        unmatched_play_started_at: float | None = None
        saw_non_playing = not was_playing
        watched = {decoder_id, target_decoder}

        def _matches_new_start(entity_id: str, state_val: str, content_id: Any) -> bool:
            if state_val not in _DECODER_PLAYING_STATES:
                return False
            if token is not None and isinstance(content_id, str) and content_id:
                return token in content_id
            if (
                not saw_non_playing
                and pre_play_content_id
                and isinstance(content_id, str)
                and content_id
            ):
                return content_id != pre_play_content_id
            return entity_id == target_decoder or decoder_id == target_decoder

        def _is_idle_now() -> bool:
            st = self._hass.states.get(target_decoder)
            return st is None or st.state not in _DECODER_PLAYING_STATES

        @callback
        def _on_state(event: Event[EventStateChangedData]) -> None:
            nonlocal started_at, unmatched_play_started_at, saw_non_playing
            ent = event.data.get("entity_id")
            new_st = event.data.get("new_state")
            if not isinstance(ent, str) or new_st is None:
                return
            if not started_ev.is_set():
                if ent == target_decoder and new_st.state not in _DECODER_PLAYING_STATES:
                    saw_non_playing = True
                    if unmatched_play_started_at is not None:
                        started_at = unmatched_play_started_at
                        started_ev.set()
                        idle_ev.set()
                    return
                if _matches_new_start(
                    ent, new_st.state, new_st.attributes.get("media_content_id")
                ):
                    started_at = loop.time()
                    started_ev.set()
                elif (
                    ent == target_decoder
                    and new_st.state in _DECODER_PLAYING_STATES
                    and unmatched_play_started_at is None
                ):
                    old_st = event.data.get("old_state")
                    old_cid = (
                        old_st.attributes.get("media_content_id")
                        if old_st is not None
                        else None
                    )
                    cur_cid = new_st.attributes.get("media_content_id")
                    if (
                        old_st is None
                        or old_st.state not in _DECODER_PLAYING_STATES
                        or (
                            isinstance(cur_cid, str)
                            and cur_cid
                            and cur_cid != (pre_play_content_id or old_cid)
                        )
                    ):
                        unmatched_play_started_at = loop.time()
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
                if _is_idle_now():
                    cur_st = self._hass.states.get(target_decoder)
                    cur_state = cur_st.state if cur_st is not None else "missing"
                    origin = _extract_url_origin(media_url)
                    redacted_url = _redact_url_secrets(media_url or "<unknown>")
                    view = (
                        self._hass.data.get(DATA_ANNOUNCE_AUDIO_VIEW)
                        if token is not None
                        else None
                    )
                    clip_fetched = (
                        token is not None
                        and isinstance(view, MyHOMEAnnounceAudioView)
                        and view.was_clip_fetched(token)
                    )
                    if clip_fetched or (
                        token is None
                        and _likely_completed_short_poll_clip(
                            self._hass,
                            target_decoder,
                            media_url=media_url,
                            pre_play_content_id=pre_play_content_id,
                            start_budget=start_budget,
                        )
                    ):
                        LOGGER.debug(
                            "MyHOME announce (%s): decoder %s fetched or completed %s (origin=%s) "
                            "without pushing playing state within %.1fs (state=%s)",
                            self._entry_title,
                            target_decoder,
                            redacted_url,
                            origin,
                            start_budget,
                            cur_state,
                        )
                    else:
                        reason = (
                            "ephemeral clip was never fetched from Home Assistant"
                            if token is not None
                            else "decoder never entered playing/buffering"
                        )
                        LOGGER.warning(
                            "MyHOME announce (%s): decoder %s (state=%s) did not start playback "
                            "within %.1fs for %s (origin=%s; %s). Verify that the decoder can "
                            "reach Home Assistant over the LAN (check network/VLAN firewall rules "
                            "or Settings -> System -> Network -> Home Assistant URL)",
                            self._entry_title,
                            target_decoder,
                            cur_state,
                            start_budget,
                            redacted_url,
                            origin,
                            reason,
                        )
                    if merged_duration is not None:
                        remaining = min(timeout, merged_duration + 2.0) - (
                            loop.time() - play_start
                        )
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                    return
                started_at = unmatched_play_started_at or play_start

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

    def _resolve_zone_id(self, entity_id: str) -> str:
        """Return the latest entity_id after any live pool renames."""
        pool = self._runtime.decoder_pool
        return pool.resolve_zone_id(entity_id) if pool is not None else entity_id

    async def _async_restore_hardware(
        self,
        request: AnnouncementRequest,
        leader: MyHOMEMediaPlayer,
        target_zones: list[MyHOMEMediaPlayer],
        snapshots: dict[str, ZoneAnnouncementSnapshot],
        mutations: _BusMutations,
        decoder_source: int,
        affected_zones: Mapping[str, MyHOMEMediaPlayer] | None = None,
    ) -> None:
        """Queue and await SCS restore frames while ``_announcing`` remains armed."""
        for env in mutations.touched_envs:
            leader._evict_env_routing_recent(env, keep_source=None)

        futures: list[asyncio.Future[Any]] = []
        fallback_zones: Mapping[str, MyHOMEMediaPlayer] = (
            affected_zones if affected_zones is not None else {}
        )
        ext_off_resolved = {
            self._resolve_zone_id(eid) for eid in self._externally_turned_off
        }

        def _lookup_zone(
            snap_eid: str,
        ) -> tuple[MyHOMEMediaPlayer | None, MyHOMEMediaPlayer | None]:
            res_eid = self._resolve_zone_id(snap_eid)
            live = self._runtime.media_players.get(res_eid)
            hw = live if live is not None else fallback_zones.get(snap_eid)
            return live, hw

        def _log_restore_error(step: str, target: str, err: Exception) -> None:
            LOGGER.debug(
                "MyHOME announce restore %s failed for %s: %s",
                step,
                target,
                _redact_url_secrets(str(err)),
            )

        # 1. Restore hardware volumes FIRST (while decoder is stopped/silent and amps are still
        #    awake) for every targeted zone whose volume we changed, including OFF/parked rooms.
        if request.volume is not None:
            for eid in sorted(mutations.volume_changed_zones):
                snap = snapshots[eid]
                live_zone, hw_zone = _lookup_zone(eid)
                if hw_zone is None:
                    continue
                if snap.is_muted:
                    try:
                        await self._async_send_frame(
                            hw_zone, hw_zone._cmd_set_volume(0), futures
                        )
                    except Exception as err:  # noqa: BLE001
                        _log_restore_error("volume", eid, err)
                        continue
                    if live_zone is not None:
                        live_zone._attr_volume_level = 0.0
                        live_zone._attr_is_volume_muted = True
                else:
                    orig_vol = (
                        snap.volume_level
                        if snap.volume_level is not None
                        else mutations.discovered_volumes.get(eid)
                    )
                    if orig_vol is not None:
                        orig_hw = max(0, min(31, int(round(orig_vol * 31.0))))
                        try:
                            await self._async_send_frame(
                                hw_zone, hw_zone._cmd_set_volume(orig_hw), futures
                            )
                        except Exception as err:  # noqa: BLE001
                            _log_restore_error("volume", eid, err)
                            continue
                        if live_zone is not None:
                            live_zone._attr_volume_level = orig_vol
                            live_zone._attr_is_volume_muted = False

        # 2. Power OFF zones that must end OFF/parked BEFORE switching matrix routing back
        #    to live sources (prevents FM Radio leaks into OFF rooms or at announcement volume).
        paused_group_touched = any(
            s.paused_unparked
            and s.is_multi_room_group
            and (
                s.entity_id in mutations.silenced_zones
                or s.entity_id in mutations.prepared_targets
            )
            for s in snapshots.values()
        )
        for snap in snapshots.values():
            res_eid = self._resolve_zone_id(snap.entity_id)
            live_zone, hw_zone = _lookup_zone(snap.entity_id)
            if hw_zone is None:
                continue
            must_be_off = not snap.was_on or snap.was_parked
            silent_cleanup = (snap.stray_silent or snap.paused_unparked) and (
                snap.entity_id in mutations.silenced_zones
                or snap.entity_id in mutations.prepared_targets
                or (
                    snap.paused_unparked
                    and snap.is_multi_room_group
                    and paused_group_touched
                )
            )
            if not (must_be_off or silent_cleanup):
                continue
            needs_off_frame = (
                snap.entity_id in mutations.woken_zones
                or (
                    snap.had_pending_off
                    and snap.entity_id not in mutations.silenced_zones
                )
                or (silent_cleanup and snap.entity_id not in mutations.silenced_zones)
            )
            if needs_off_frame:
                try:
                    await self._async_send_frame(
                        hw_zone,
                        hw_zone._cmd_turn_off(),
                        futures,
                        stamp_wake_echo=True,
                    )
                except Exception as err:  # noqa: BLE001
                    _log_restore_error("turn_off", snap.entity_id, err)
            if live_zone is not None:
                live_zone._attr_state = MediaPlayerState.OFF
                live_zone._bus_wake_seq = 0
                live_zone._parked = (
                    snap.was_parked
                    or (snap.paused_unparked and snap.is_multi_room_group)
                ) and res_eid not in ext_off_resolved
                live_zone._attr_is_volume_muted = snap.is_muted

        # 3. Restore matrix environment routing where original source != decoder_source.
        restored_sources: set[int] = set()
        restored_env_futures: list[tuple[str, int, Any]] = []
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
            if orig_src is not None and (
                orig_src != decoder_source or env in mutations.disconnected_envs
            ):
                env_zone = next(
                    (
                        hw
                        for s in snapshots.values()
                        if s.environment == env
                        and (hw := _lookup_zone(s.entity_id)[1]) is not None
                    ),
                    None,
                )
                if env_zone is None or env_zone._routing_frames(orig_src) is None:
                    continue
                if leader._uses_who22_commands():
                    for s in snapshots.values():
                        if s.environment == env:
                            co_zone = _lookup_zone(s.entity_id)[0]
                            if co_zone is not None:
                                co_zone._confirmed_hw_source = None
                    sent_restore: list[Any] = []

                    async def _send_restore(
                        cmd: OWNSoundDiffusionCommand,
                        z: MyHOMEMediaPlayer = env_zone,
                        _sent: list[Any] = sent_restore,
                    ) -> Any:
                        written = await self._async_send_frame(z, cmd, futures)
                        _sent.append(written)
                        return written

                    try:
                        await async_send_who22_route(
                            _send_restore,
                            env,
                            orig_src,
                            routing_recent=self._runtime.routing_recent,
                            who22_disconnect_echoes=self._runtime.who22_disconnect_echoes,
                        )
                    except Exception as err:  # noqa: BLE001
                        _log_restore_error("route_who22", env, err)
                        continue
                    restored_env_futures.append((env, orig_src, sent_restore[-1]))
                else:
                    env_zone._evict_env_routing_recent(env, keep_source=orig_src)
                    try:
                        if orig_src not in restored_sources:
                            src_frame = f"*16*3*{100 + orig_src}##"
                            await self._async_send_routing_frame(leader, src_frame, futures)
                            restored_sources.add(orig_src)
                        route_frame = f"*16*3*1{env}{orig_src}##"
                        route_written = await self._async_send_routing_frame(
                            env_zone, route_frame, futures
                        )
                    except Exception as err:  # noqa: BLE001
                        _log_restore_error("route_who16", env, err)
                        for s in snapshots.values():
                            if s.environment == env:
                                co_zone = _lookup_zone(s.entity_id)[0]
                                if co_zone is not None:
                                    co_zone._confirmed_hw_source = None
                        continue
                    restored_env_futures.append((env, orig_src, route_written))
                label = env_zone._source_label(orig_src)
                for s in snapshots.values():
                    if s.environment == env:
                        co_zone = _lookup_zone(s.entity_id)[0]
                        if co_zone is not None:
                            co_zone._attr_source = label
                            co_zone._confirmed_hw_source = None

        # 4. Wake back ON remaining actively-listening silenced zones (never stray/paused silent).
        for snap in snapshots.values():
            res_eid = self._resolve_zone_id(snap.entity_id)
            live_zone, _hw_zone = _lookup_zone(snap.entity_id)
            if (
                not snap.was_on
                or snap.was_parked
                or snap.stray_silent
                or snap.paused_unparked
                or live_zone is None
                or res_eid in ext_off_resolved
            ):
                continue
            if snap.entity_id in mutations.silenced_zones:
                try:
                    await self._async_send_frame(
                        live_zone,
                        live_zone._cmd_turn_off(),
                        futures,
                        stamp_wake_echo=True,
                    )
                    await self._async_send_frame(
                        live_zone,
                        live_zone._cmd_turn_on(),
                        futures,
                        stamp_fallback_area_echo=True,
                    )
                except Exception as err:  # noqa: BLE001
                    _log_restore_error("wake_silenced", snap.entity_id, err)
                    continue
            live_zone._attr_state = MediaPlayerState.ON
            live_zone._attr_is_volume_muted = snap.is_muted

        restore_deadline = max(ANNOUNCE_RESTORE_BUS_TIMEOUT, len(futures) * 2.5)
        await self._async_await_futures(
            futures,
            timeout=restore_deadline,
            strict=False,
            entity_id=leader.entity_id,
        )
        for env, orig_src, route_written in restored_env_futures:
            succeeded = not (
                isinstance(route_written, asyncio.Future)
                and (not route_written.done() or _is_future_failed(route_written))
            )
            for s in snapshots.values():
                if s.environment == env:
                    co_zone = _lookup_zone(s.entity_id)[0]
                    if co_zone is not None:
                        co_zone._confirmed_hw_source = (
                            orig_src
                            if succeeded
                            and co_zone._attr_state == MediaPlayerState.ON
                            and s.entity_id not in mutations.silenced_zones
                            else None
                        )

    async def _async_resume_upstream(
        self,
        upstream: UpstreamPlaybackSnapshot,
        target_decoder: str,
        *,
        paused_ma_entities: Iterable[str],
        snapshots: Mapping[str, ZoneAnnouncementSnapshot],
        resolved_map: Mapping[str, str] | None = None,
        ext_off_resolved: Collection[str] | None = None,
    ) -> bool:
        """Resume Music Assistant or direct Cast stream; return True if playback is active."""
        all_on_ids = [s.entity_id for s in snapshots.values() if s.was_on]

        def _resolve(eid: str) -> str:
            if resolved_map is not None:
                return resolved_map.get(eid, eid)
            return self._resolve_zone_id(eid)

        ext_off_set = {_resolve(eid) for eid in self._externally_turned_off}
        if ext_off_resolved is not None:
            ext_off_set |= set(ext_off_resolved)

        def _all_listeners_turned_off(listener_ids: Iterable[str] | None) -> bool:
            if listener_ids is not None:
                on_ids = [
                    eid
                    for eid in listener_ids
                    if (snap := snapshots.get(eid)) is not None and snap.was_on
                ]
            else:
                on_ids = all_on_ids
            return bool(on_ids) and all(
                _resolve(eid) in ext_off_set for eid in on_ids
            )

        resumed = False
        if upstream.ma_queue_entities:
            queue_zones = dict(upstream.ma_queue_zones)
            for ma_entity in paused_ma_entities:
                if _all_listeners_turned_off(queue_zones.get(ma_entity)):
                    continue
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

        if upstream.replay_url is not None and not _all_listeners_turned_off(
            upstream.decoder_listeners if upstream.decoder_listeners else None
        ):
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

        # Acquire every live zone's _teardown_lock in canonical entity_id order
        # (Tier 1 coordinator._lock -> Tier 2 sorted zone._teardown_lock ->
        # Tier 3 pool._lock) BEFORE resolving targets, borrowing the decoder,
        # snapshotting, and latching zone._announcing = True so pool.is_borrowed()
        # and zone._announcing flip atomically with zero split-lock window.
        zone_locks = contextlib.AsyncExitStack()
        try:
            while True:
                live_items = sorted(self._runtime.media_players.items())
                seen_sig = [(eid, id(z)) for eid, z in live_items]
                seen_locks: list[asyncio.Lock] = []
                seen_lock_ids: set[int] = set()
                for _, lock_zone in live_items:
                    lock_obj = lock_zone._teardown_lock
                    if id(lock_obj) not in seen_lock_ids:
                        seen_lock_ids.add(id(lock_obj))
                        seen_locks.append(lock_obj)
                for lock_obj in seen_locks:
                    await zone_locks.enter_async_context(lock_obj)
                current_sig = [
                    (eid, id(z))
                    for eid, z in sorted(self._runtime.media_players.items())
                ]
                if current_sig != seen_sig:
                    await zone_locks.aclose()
                    zone_locks = contextlib.AsyncExitStack()
                    continue
                break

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
        except BaseException:
            await zone_locks.aclose()
            raise

        decoder_id, decoder_source = borrowed
        borrowed_decoders: list[str] = [decoder_id]
        target_decoder = leader._streaming_target(decoder_id) or decoder_id

        affected_zones: dict[str, MyHOMEMediaPlayer] = {}
        snapshots: dict[str, ZoneAnnouncementSnapshot] = {}
        pool_books: dict[str, Any] | None = None
        decoder_was_externally_paused = False
        upstream: UpstreamPlaybackSnapshot | None = None
        tokens_to_revoke: list[str] = []
        mutations = _BusMutations()
        paused_ma_entities: list[str] = []
        target_zone_pairs: list[tuple[str, MyHOMEMediaPlayer]] = [
            (z.entity_id, z) for z in target_zones
        ]
        target_ids = {eid for eid, _ in target_zone_pairs}
        try:
            async with zone_locks:
                # Snapshot all target zones, co-environment zones, active group on the
                # borrowed decoder, and any active groups on OTHER decoders whose rooms
                # overlap target/co-environment zones (multi-decoder setups).
                target_envs = {
                    env
                    for z in target_zones
                    if (env := z._matrix_environment()) not in (None, "0")
                }
                co_env_ids = {
                    eid
                    for eid, zone in self._runtime.media_players.items()
                    if zone._matrix_environment() in target_envs
                }
                physically_touched_ids = target_ids | co_env_ids

                borrowed_group_ids: set[str] = set()
                stream_owner = pool.get_decoder_owner(decoder_id)
                if stream_owner is not None:
                    borrowed_group_ids.add(stream_owner)
                    borrowed_group_ids.update(pool.get_members(stream_owner))

                other_group_ids: set[str] = set()
                co_env_streaming_ids: set[str] = set()
                for eid in physically_touched_ids:
                    zone = self._runtime.media_players[eid]
                    zone_dec = pool.get_assignment(eid) or zone._active_decoder
                    if (
                        zone_dec is None
                        and zone._attr_state == MediaPlayerState.ON
                        and zone._pending_off_task is None
                    ):
                        zone_dec = zone._stray_decoder()
                    if zone_dec is not None and zone_dec != decoder_id:
                        if zone_dec not in borrowed_decoders:
                            pool.reserve_borrowed_decoder(zone_dec)
                            borrowed_decoders.append(zone_dec)
                        other_owner = pool.get_decoder_owner(zone_dec)
                        if other_owner is not None:
                            other_group_ids.add(other_owner)
                            other_group_ids.update(pool.get_members(other_owner))
                        if eid in co_env_ids and eid not in target_ids:
                            co_env_streaming_ids.add(eid)

                stray_on_decoder_source_ids: set[str] = set()
                pending_off_co_env_ids: set[str] = set()
                for eid, zone in self._runtime.media_players.items():
                    if zone._attr_state != MediaPlayerState.ON or zone._parked:
                        continue
                    if eid in co_env_ids and zone._pending_off_task is not None:
                        pending_off_co_env_ids.add(eid)
                    if pool.get_assignment(eid) not in (None, decoder_id):
                        continue
                    z_known_src = zone._known_source_number()
                    z_eff_src = (
                        z_known_src if z_known_src is not None else zone._default_source()
                    )
                    if z_eff_src == decoder_source or zone._stray_decoder() == decoder_id:
                        stray_on_decoder_source_ids.add(eid)

                silenced_candidates = (
                    borrowed_group_ids
                    | co_env_streaming_ids
                    | stray_on_decoder_source_ids
                    | pending_off_co_env_ids
                )
                affected_zones = dict(target_zone_pairs)
                for eid, zone in self._runtime.media_players.items():
                    if (
                        eid in borrowed_group_ids
                        or eid in other_group_ids
                        or eid in co_env_ids
                        or eid in stray_on_decoder_source_ids
                    ):
                        affected_zones[eid] = zone

                decoder_listeners = tuple(
                    eid
                    for eid, zone in affected_zones.items()
                    if eid in borrowed_group_ids
                    or (
                        zone._attr_state == MediaPlayerState.ON
                        and zone._pending_off_task is None
                        and (zone._active_decoder or zone._stray_decoder()) == decoder_id
                    )
                )
                pool_books = await pool.snapshot_books(decoder_id)
                decoder_was_externally_paused = pool.is_externally_paused(decoder_id)
                upstream = _snapshot_upstream_playback(
                    self._hass,
                    affected_zones.keys(),
                    decoder_id,
                    target_decoder,
                    from_music_assistant=request.from_music_assistant,
                    decoder_listeners=decoder_listeners,
                )
                self._externally_turned_off.clear()

                decoder_silent = (
                    not request.from_music_assistant
                    and not upstream.decoder_was_playing
                    and not upstream.decoder_ma_queue_entities
                )
                decoder_is_paused = any(
                    (st := self._hass.states.get(dec_eid)) is not None
                    and st.state == MediaPlayerState.PAUSED
                    for dec_eid in {decoder_id, target_decoder}
                )
                is_multi_room_borrowed = len(borrowed_group_ids) > 1

                for eid, zone in affected_zones.items():
                    physically_on = (
                        zone._attr_state == MediaPlayerState.ON and not zone._parked
                    )
                    had_pending_off = zone._pending_off_task is not None
                    was_on = physically_on and not had_pending_off
                    temporarily_silenced = (
                        physically_on
                        and eid in silenced_candidates
                        and eid not in target_ids
                    )
                    known_src = zone._known_source_number()
                    source_known = known_src is not None
                    src_num = known_src if source_known else zone._default_source()
                    stray_silent = (
                        was_on
                        and decoder_silent
                        and eid not in borrowed_group_ids
                        and eid not in other_group_ids
                        and pool.get_assignment(eid) in (None, decoder_id)
                        and source_known
                        and src_num == decoder_source
                    )
                    paused_unparked = (
                        was_on
                        and decoder_silent
                        and decoder_is_paused
                        and eid in borrowed_group_ids
                    )
                    snapshots[eid] = ZoneAnnouncementSnapshot(
                        entity_id=eid,
                        where=zone._where,
                        environment=zone._matrix_environment(),
                        was_on=was_on,
                        was_parked=zone._parked,
                        temporarily_silenced=temporarily_silenced,
                        source_num=src_num,
                        volume_level=zone._attr_volume_level,
                        is_muted=zone._attr_is_volume_muted,
                        active_decoder=zone._active_decoder,
                        had_pending_off=had_pending_off,
                        source_known=source_known,
                        stray_silent=stray_silent,
                        paused_unparked=paused_unparked,
                        is_multi_room_group=eid in borrowed_group_ids
                        and is_multi_room_borrowed,
                        confirmed_hw_source=zone._confirmed_hw_source,
                        selected_source_while_off=zone._selected_source_while_off,
                    )
                    zone._announcing = True
                    zone._cancel_auto_off()
                    zone._cancel_pending_off()
                    if (
                        temporarily_silenced and was_on and not stray_silent
                    ) or (was_on and upstream.ma_queue_entities):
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
            if upstream.decoder_was_playing and not any(
                ma_entity in paused_ma_entities
                for ma_entity in upstream.decoder_ma_queue_entities
            ):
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
            healed_lan_base = await _async_resolve_announce_lan_base_url(
                self._hass,
                target_decoder=target_decoder,
                decoder_id=decoder_id,
                gateway_host=_extract_gateway_host(
                    self._runtime, self._config_entry
                ),
            )
            media_task = self._hass.async_create_task(
                self._async_prepare_media(
                    request,
                    target_decoder,
                    entity_id=leader.entity_id,
                    lead_in_ms=effective_lead_in_ms,
                    healed_lan_base=healed_lan_base,
                ),
                name="myhome_announce_prepare_media",
            )
            decoder_task = self._hass.async_create_task(
                self._async_prepare_decoder(
                    leader,
                    decoder_id,
                    target_decoder,
                    mutations,
                ),
                name="myhome_announce_prepare_decoder",
            )
            bus_task = self._hass.async_create_task(
                self._async_prepare_bus(
                    request,
                    leader,
                    target_zone_pairs,
                    snapshots,
                    decoder_id,
                    target_decoder,
                    decoder_source,
                    mutations,
                    decoder_was_playing=upstream.decoder_was_playing,
                ),
                name="myhome_announce_prepare_bus",
            )
            try:
                (play_urls, merged_clip), _, last_wake_or_route_at = await asyncio.gather(  # frenck-ignore: FRENCK-STY-07 - explicit except BaseException cancels and awaits siblings
                    media_task, decoder_task, bus_task
                )
            except BaseException:
                for task in (media_task, decoder_task, bus_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    media_task, decoder_task, bus_task, return_exceptions=True
                )
                raise

            if last_wake_or_route_at is not None and DEFAULT_RELAY_SETTLE_DELAY > 0:
                elapsed_since_wake = max(0.0, time.monotonic() - last_wake_or_route_at)
                lead_in_cover = (
                    effective_lead_in_ms / 1000.0
                    if merged_clip is not None and effective_lead_in_ms > 0
                    else 0.0
                )
                remaining_settle = max(
                    0.0, DEFAULT_RELAY_SETTLE_DELAY - elapsed_since_wake - lead_in_cover
                )
                if remaining_settle > 0:
                    await asyncio.sleep(remaining_settle)

            merged_duration: float | None = None
            if merged_clip is not None:
                mp3_bytes, merged_duration = merged_clip
                view = async_register_announce_audio_view(self._hass)
                token, url_path = view.store_clip(
                    mp3_bytes,
                    ttl=min(max(30.0, merged_duration + 15.0), request.timeout + 15.0),
                )
                tokens_to_revoke.append(token)
                play_urls = [
                    _build_announce_clip_url(
                        self._hass, url_path, base_url=healed_lan_base
                    )
                ]

            forward_announce = _explicitly_supports_feature(
                self._hass, target_decoder, MediaPlayerEntityFeature.MEDIA_ANNOUNCE
            )
            overall_deadline = time.monotonic() + request.timeout
            prev_content_id = upstream.pre_play_content_id
            prev_was_playing = upstream.decoder_was_playing
            for idx, url in enumerate(play_urls):
                remaining_timeout = overall_deadline - time.monotonic()
                if remaining_timeout <= 0:
                    break
                is_pre_chime = (
                    merged_duration is None and len(play_urls) > 1 and idx == 0
                )
                svc_data: dict[str, Any] = {
                    "entity_id": target_decoder,
                    "media_content_id": url,
                    "media_content_type": (
                        MediaType.MUSIC
                        if (merged_duration is not None or is_pre_chime)
                        else request.media_content_type
                    ),
                }
                if forward_announce:
                    svc_data[MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE] = True
                clip_token = tokens_to_revoke[0] if (tokens_to_revoke and idx == 0) else None

                async def _call_play(data: dict[str, Any] = svc_data) -> None:
                    await self._hass.services.async_call(
                        "media_player", "play_media", data, blocking=True
                    )

                await self._async_wait_for_playback(
                    decoder_id,
                    target_decoder,
                    token=clip_token,
                    pre_play_content_id=prev_content_id,
                    was_playing=prev_was_playing,
                    merged_duration=merged_duration if idx == 0 else None,
                    timeout=remaining_timeout,
                    start_playback=_call_play,
                    media_url=url,
                )
                cur_st = self._hass.states.get(target_decoder)
                cur_cid = (
                    cur_st.attributes.get("media_content_id")
                    if cur_st is not None
                    else None
                )
                prev_content_id = cur_cid if isinstance(cur_cid, str) and cur_cid else url
                prev_was_playing = (
                    cur_st is not None and cur_st.state in _DECODER_PLAYING_STATES
                )
        finally:
            async def _best_effort(label: str, awaitable: Any) -> Any:
                try:
                    return await awaitable
                except Exception as err:  # noqa: BLE001
                    LOGGER.debug(
                        "MyHOME announce cleanup %s failed: %s",
                        label,
                        _redact_url_secrets(str(err)),
                    )
                    return None

            async def _async_detach_zone_from_pool(
                eid: str, excluded: set[str]
            ) -> None:
                detach_zone = self._runtime.media_players.get(eid)
                if detach_zone is not None:
                    detach_zone._parked = False
                    detach_zone._wake_pending = False
                if pool.get_leader(eid) is not None:
                    await pool.remove_member(eid, allow_borrowed=True)
                    return
                if pool.owned_decoder(eid) is not None:
                    remaining = [
                        m for m in sorted(pool.get_members(eid)) if m not in excluded
                    ]
                    if remaining:
                        new_leader = remaining[0]
                        transferred = await pool.transfer_leadership(
                            eid, new_leader, allow_borrowed=True
                        )
                        if transferred is not None:
                            new_leader_ent = self._runtime.media_players.get(new_leader)
                            if new_leader_ent is not None:
                                new_leader_ent._active_decoder = transferred[0]
                        return
                    released_dec = await pool.release(eid, allow_borrowed=True)
                    if (
                        released_dec is not None
                        and released_dec != decoder_id
                        and pool.get_decoder_owner(released_dec) is None
                    ):
                        await _best_effort(
                            "stop_released_decoder",
                            leader._async_stop_decoder(released_dec),
                        )
                        pool.mark_decoder_released(released_dec)

            async def _cleanup() -> None:
                try:
                    try:
                        if snapshots:
                            await _best_effort(
                                "stop_decoder", leader._async_stop_decoder(decoder_id)
                            )
                            if (
                                not decoder_was_externally_paused
                                and pool.get_decoder_owner(decoder_id) is None
                            ):
                                pool.mark_decoder_released(decoder_id)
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
                                        affected_zones=affected_zones,
                                    ),
                                )
                                if pool_books is not None:
                                    await _best_effort(
                                        "restore_books",
                                        pool.restore_books(
                                            pool_books,
                                            valid_zones=self._runtime.media_players.keys(),
                                        ),
                                    )
                            else:
                                ext_off_bus = {
                                    pool.resolve_zone_id(eid)
                                    for eid in self._externally_turned_off
                                }
                                pending_off_bus = sorted(
                                    {
                                        pool.resolve_zone_id(eid)
                                        for eid, snap in snapshots.items()
                                        if snap.had_pending_off
                                        and eid not in target_ids
                                        and eid not in mutations.silenced_zones
                                    }
                                    - ext_off_bus
                                )
                                off_futures: list[asyncio.Future[Any]] = []
                                for res_eid in pending_off_bus:
                                    pzone = self._runtime.media_players.get(res_eid)
                                    if pzone is not None:
                                        await _best_effort(
                                            "pending_off_turn_off",
                                            self._async_send_frame(
                                                pzone,
                                                pzone._cmd_turn_off(),
                                                off_futures,
                                                stamp_wake_echo=True,
                                            ),
                                        )
                                        pzone._attr_state = MediaPlayerState.OFF
                                        pzone._bus_wake_seq = 0
                                if off_futures:
                                    await _best_effort(
                                        "pending_off_wait",
                                        self._async_await_futures(
                                            off_futures,
                                            timeout=max(
                                                ANNOUNCE_RESTORE_BUS_TIMEOUT,
                                                len(off_futures) * 2.5,
                                            ),
                                            strict=False,
                                            entity_id=leader.entity_id,
                                        ),
                                    )
                    finally:
                        if tokens_to_revoke:
                            view = self._hass.data.get(DATA_ANNOUNCE_AUDIO_VIEW)
                            if isinstance(view, MyHOMEAnnounceAudioView):
                                for tok in tokens_to_revoke:
                                    view.revoke_token(tok)
                        resolved_map = {
                            eid: pool.resolve_zone_id(eid) for eid in snapshots
                        }
                        ext_off_resolved = {
                            pool.resolve_zone_id(eid)
                            for eid in self._externally_turned_off
                        }
                        try:
                            if snapshots:
                                removed_eids = {
                                    res
                                    for res in resolved_map.values()
                                    if res not in self._runtime.media_players
                                }
                                if request.restore:
                                    paused_solo_off = {
                                        resolved_map[eid]
                                        for eid, snap in snapshots.items()
                                        if snap.paused_unparked
                                        and not snap.is_multi_room_group
                                        and (
                                            eid in mutations.silenced_zones
                                            or eid in mutations.prepared_targets
                                        )
                                    }
                                    promoted_owner = pool.get_decoder_owner(decoder_id)
                                    for eid, snap in snapshots.items():
                                        res_eid = resolved_map[eid]
                                        restored = self._runtime.media_players.get(
                                            res_eid
                                        )
                                        if restored is not None:
                                            if (
                                                res_eid in ext_off_resolved
                                                or res_eid in paused_solo_off
                                            ):
                                                restored._active_decoder = None
                                            elif res_eid == promoted_owner:
                                                restored._active_decoder = decoder_id
                                            else:
                                                restored._active_decoder = (
                                                    snap.active_decoder
                                                )
                                    detach_eids = (
                                        (ext_off_resolved & set(resolved_map.values()))
                                        | paused_solo_off
                                        | removed_eids
                                    )
                                    for res_eid in sorted(detach_eids):
                                        await _best_effort(
                                            "detach_zone",
                                            _async_detach_zone_from_pool(
                                                res_eid, detach_eids
                                            ),
                                        )
                                else:
                                    silenced_resolved = {
                                        resolved_map[eid]
                                        for eid in mutations.silenced_zones
                                        if eid in resolved_map
                                    }
                                    pending_off_resolved = {
                                        resolved_map[eid]
                                        for eid, snap in snapshots.items()
                                        if snap.had_pending_off
                                        and eid not in target_ids
                                    }
                                    rerouted_other_dec_resolved = {
                                        resolved_map[eid]
                                        for eid, snap in snapshots.items()
                                        if snap.environment in mutations.touched_envs
                                        and (
                                            (
                                                assigned := pool.get_assignment(
                                                    resolved_map[eid]
                                                )
                                            )
                                            is not None
                                            and assigned != decoder_id
                                        )
                                    }
                                    detach_eids = (
                                        silenced_resolved
                                        | (ext_off_resolved & set(resolved_map.values()))
                                        | pending_off_resolved
                                        | rerouted_other_dec_resolved
                                        | removed_eids
                                    )
                                    for res_eid in sorted(detach_eids):
                                        zone = self._runtime.media_players.get(res_eid)
                                        if zone is not None:
                                            if res_eid in silenced_resolved:
                                                zone._attr_state = MediaPlayerState.OFF
                                                zone._bus_wake_seq = 0
                                            zone._active_decoder = None
                                        await _best_effort(
                                            "detach_zone",
                                            _async_detach_zone_from_pool(
                                                res_eid, detach_eids
                                            ),
                                        )
                        finally:
                            for b_dec in borrowed_decoders:
                                pool.release_borrowed_decoder(b_dec)
                            for az in affected_zones.values():
                                az._announcing = False
                                az._announce_hold_state = None
                                _safe_write_zone_state(az)
                            for eid in snapshots:
                                res_eid = resolved_map[eid]
                                if (
                                    res_eid != eid
                                    and (
                                        ren_z := self._runtime.media_players.get(res_eid)
                                    )
                                    is not None
                                ):
                                    ren_z._announcing = False
                                    ren_z._announce_hold_state = None
                                    _safe_write_zone_state(ren_z)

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
                                    resolved_map=resolved_map,
                                    ext_off_resolved=ext_off_resolved,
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
                        affected_dec_set = set(borrowed_decoders)
                        for res_eid in dict.fromkeys(resolved_map.values()):
                            rearm_z = self._runtime.media_players.get(res_eid)
                            if (
                                rearm_z is not None
                                and rearm_z._attr_state == MediaPlayerState.ON
                                and (
                                    az_dec := rearm_z._active_decoder
                                    or rearm_z._stray_decoder()
                                )
                                in affected_dec_set
                                and not rearm_z._is_decoder_pair_playing(az_dec)
                            ):
                                az_target = rearm_z._streaming_target(az_dec) or az_dec
                                pair_paused = any(
                                    (st := self._hass.states.get(eid)) is not None
                                    and st.state == MediaPlayerState.PAUSED
                                    for eid in {az_dec, az_target}
                                )
                                rearm_state = (
                                    MediaPlayerState.PAUSED
                                    if pair_paused
                                    else MediaPlayerState.IDLE
                                )
                                rearm_z._apply_decoder_state(rearm_state, az_dec)
                finally:
                    if self._cleanup_task is asyncio.current_task():
                        self._cleanup_task = None

            cleanup_task = self._create_background_task(
                _cleanup(), "myhome_announce_cleanup"
            )
            if not cleanup_task.done():
                self._cleanup_task = cleanup_task
            await asyncio.shield(cleanup_task)
