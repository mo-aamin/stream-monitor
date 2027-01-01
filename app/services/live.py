"""Watch a live stream inside the app.

yt-dlp finds the stream's HLS playlists. The browser can't load those itself
(no CORS on YouTube, addresses tied to the server's IP), so the server fetches
them and passes them on:

``master.m3u8``       written here, one entry per quality
``<quality>.m3u8``    the platform's playlist, shortened and with its addresses
                      replaced by local ones
``s/<token>.ts``      a piece of video

The browser never sends an address. It sends a token that the server handed out
for an address it found in the stream's own playlist, and addresses inside the
local network are refused, so this can't be used to reach anything else.

Everybody watching a channel shares one ``LiveStream``; each open player is a
"viewer". A viewer that closes, or stops asking for video, is forgotten, and the
last one to go ends the chat connection.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
import secrets
import shutil
import socket
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from urllib.parse import urljoin, urlsplit

from ..utils import mask_credentials
from .chat import ChatRecorder
from .platforms import platform_label

logger = logging.getLogger("streammonitor.live")

# A looked-up stream is reused this long, so reopening it doesn't ask the
# platform again. Its addresses work for hours.
LOOKUP_SECONDS = 300.0
# After an address stopped working, wait this long between new lookups.
LOOKUP_RETRY_SECONDS = 20.0
# Browsers slow down timers in hidden tabs to about one a minute.
VIEWER_TIMEOUT = 150.0
CLEANUP_INTERVAL = 10.0
# Rumble lists hours of video; only the newest part is passed on.
PLAYLIST_SECONDS = 90.0
PLAYLIST_MIN_SEGMENTS = 8
MAX_PLAYLIST_BYTES = 8_000_000
MAX_TOKENS = 3000
MAX_REDIRECTS = 3
CHAT_FIRST = 200  # earlier messages sent to a player that just opened

_URI_RE = re.compile(r'URI="([^"]*)"')
_SEGMENT_TYPES = {
    ".ts": "video/mp2t",
    ".mp4": "video/mp4",
    ".m4s": "video/iso.segment",
    ".aac": "audio/aac",
    ".key": "application/octet-stream",
}


class LiveError(Exception):
    """Something the viewer is told about."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------- formats
@dataclass(frozen=True)
class Quality:
    key: str  # used in the address, e.g. ``1080p60``
    url: str
    headers: dict[str, str]
    height: int
    width: int
    fps: int
    bandwidth: int
    codecs: str

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "height": self.height}


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def live_qualities(formats: list[dict[str, Any]]) -> list[Quality]:
    """The HLS formats with both picture and sound, best first, one per size."""
    usable = [
        item
        for item in formats
        if str(item.get("protocol") or "").startswith("m3u8")
        and item.get("url")
        and item.get("vcodec") != "none"
        and item.get("acodec") != "none"
    ]
    # Every browser plays H.264; a player can't switch between codecs smoothly.
    h264 = [
        item for item in usable if str(item.get("vcodec") or "avc").lower().startswith(("avc", "h264"))
    ]
    best: dict[str, Quality] = {}
    for item in h264 or usable:
        height, fps = int(_number(item.get("height"))), round(_number(item.get("fps")))
        if height:
            key = f"{height}p{fps if fps > 30 else ''}"
        else:
            key = re.sub(r"[^A-Za-z0-9]+", "", str(item.get("format_id") or "")) or "source"
        vcodec, acodec = item.get("vcodec"), item.get("acodec")
        quality = Quality(
            key=key,
            url=str(item["url"]),
            headers={
                name: str(value)
                for name, value in (item.get("http_headers") or {}).items()
                if name.lower() in {"referer", "origin"}
            },
            height=height,
            width=int(_number(item.get("width"))),
            fps=fps,
            bandwidth=int(_number(item.get("tbr")) * 1000) or max(height, 240) * 4000,
            codecs=f"{vcodec},{acodec}" if vcodec and acodec else "",
        )
        if key not in best or quality.bandwidth > best[key].bandwidth:
            best[key] = quality
    return sorted(best.values(), key=lambda item: (item.height, item.bandwidth), reverse=True)


def master_playlist(qualities: list[Quality]) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    for item in qualities:
        attributes = [f"BANDWIDTH={item.bandwidth}"]
        if item.width and item.height:
            attributes.append(f"RESOLUTION={item.width}x{item.height}")
        if item.fps:
            attributes.append(f"FRAME-RATE={item.fps:.3f}")
        if item.codecs and '"' not in item.codecs:
            attributes.append(f'CODECS="{item.codecs}"')
        attributes.append(f'NAME="{item.key}"')
        lines += ["#EXT-X-STREAM-INF:" + ",".join(attributes), f"{item.key}.m3u8"]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------- playlists
@dataclass
class _Segment:
    url: str
    duration: float
    info: str
    discontinuity: bool
    date: datetime | None
    key: str | None
    map: str | None
    gap: bool
    byterange: str | None


def _parse_date(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def rewrite_playlist(text: str, base: str, register: Callable[[str], str]) -> str:
    """Shorten a live playlist and replace its addresses using ``register``.

    Only tags a basic player needs are kept. That leaves out ad markers and
    low-latency hints, which hold addresses of their own.
    """
    if not text.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
        raise ValueError("not a playlist")
    version, target, sequence, breaks = "3", "6", 0, 0
    independent = ended = discontinuity = gap = False
    key = media_map = info = byterange = None
    date: datetime | None = None
    duration = 0.0
    segments: list[_Segment] = []

    def local(line: str) -> str:
        return _URI_RE.sub(lambda m: f'URI="{register(urljoin(base, m[1]))}"', line)

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("#"):
            segments.append(
                _Segment(
                    urljoin(base, line), duration, info or f"#EXTINF:{duration:g},",
                    discontinuity, date, key, media_map, gap, byterange,
                )
            )
            if date is not None:
                date += timedelta(seconds=duration)
            discontinuity, gap, info, byterange = False, False, None, None
            continue
        tag, _, value = line.partition(":")
        if tag == "#EXTINF":
            try:
                duration = float(value.split(",", 1)[0])
            except ValueError:
                duration = 0.0
            info = f"#EXTINF:{duration:.6g},"
        elif tag == "#EXT-X-PROGRAM-DATE-TIME":
            date = _parse_date(value) or date
        elif tag == "#EXT-X-DISCONTINUITY":
            discontinuity = True
        elif tag == "#EXT-X-KEY":
            key = None if "METHOD=NONE" in value else line
        elif tag == "#EXT-X-MAP":
            media_map = line
        elif tag == "#EXT-X-BYTERANGE":
            byterange = line
        elif tag == "#EXT-X-GAP":
            gap = True
        elif tag == "#EXT-X-ENDLIST":
            ended = True
        elif tag == "#EXT-X-INDEPENDENT-SEGMENTS":
            independent = True
        elif value.strip().isdigit():
            if tag == "#EXT-X-VERSION":
                version = value.strip()
            elif tag == "#EXT-X-TARGETDURATION":
                target = value.strip()
            elif tag == "#EXT-X-MEDIA-SEQUENCE":
                sequence = int(value)
            elif tag == "#EXT-X-DISCONTINUITY-SEQUENCE":
                breaks = int(value)

    first, total = len(segments), 0.0
    # A byte range may continue from the segment before it, so keep those whole.
    if any(segment.byterange for segment in segments):
        first = 0
    while first > 0 and (
        total < PLAYLIST_SECONDS or len(segments) - first < PLAYLIST_MIN_SEGMENTS
    ):
        first -= 1
        total += segments[first].duration
    kept = segments[first:]
    breaks += sum(segment.discontinuity for segment in segments[:first])

    out = [
        "#EXTM3U",
        f"#EXT-X-VERSION:{version}",
        f"#EXT-X-TARGETDURATION:{target}",
        f"#EXT-X-MEDIA-SEQUENCE:{sequence + first}",
        f"#EXT-X-DISCONTINUITY-SEQUENCE:{breaks}",
    ]
    if independent:
        out.append("#EXT-X-INDEPENDENT-SEGMENTS")
    last_key = last_map = None
    for segment in kept:
        if segment.discontinuity:
            out.append("#EXT-X-DISCONTINUITY")
        if segment.key != last_key:
            out.append(local(segment.key) if segment.key else "#EXT-X-KEY:METHOD=NONE")
            last_key = segment.key
        if segment.map and segment.map != last_map:
            out.append(local(segment.map))
            last_map = segment.map
        if segment.date is not None:
            out.append(
                "#EXT-X-PROGRAM-DATE-TIME:" + segment.date.isoformat(timespec="milliseconds")
            )
        if segment.gap:
            out.append("#EXT-X-GAP")
        out.append(segment.info)
        if segment.byterange:
            out.append(segment.byterange)
        out.append(register(segment.url))
    if ended:
        out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"


# -------------------------------------------------------------------- fetching
async def check_address(url: str, *, resolve: bool = True) -> None:
    """Raise LiveError unless the address is HTTPS and on the public internet."""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    refused = LiveError(502, "The stream pointed to an address that isn't allowed.")
    if parts.scheme != "https" or not host or parts.username:
        raise refused
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        if "." not in host or host.endswith((".local", ".internal", ".localhost")):
            raise refused from None
        if not resolve:  # a proxy looks the name up, not this server
            return
        try:
            found = await asyncio.get_running_loop().getaddrinfo(
                host, parts.port or 443, type=socket.SOCK_STREAM
            )
        except OSError:
            raise LiveError(502, "The stream's server could not be found.") from None
        addresses = [ipaddress.ip_address(item[4][0].split("%", 1)[0]) for item in found]
    if not addresses or not all(address.is_global for address in addresses):
        raise refused


class LiveFetcher:
    """Fetches from the platforms with the same disguise and proxy as elsewhere."""

    def __init__(self) -> None:
        self._session: Any = None
        self._made_for: tuple[str, str] | None = None
        self._checked: OrderedDict[str, float] = OrderedDict()

    def _session_for(self, cfg: dict[str, Any]) -> Any:
        target = (cfg.get("impersonate_target") or "chrome").split(":", 1)[0] or "chrome"
        proxy = (cfg.get("proxy") or "").strip()
        if self._session is None or self._made_for != (target, proxy):
            from curl_cffi.requests import AsyncSession

            # An earlier session is left to finish what it is sending.
            kwargs: dict[str, Any] = {"impersonate": target, "max_clients": 64}
            if proxy:
                kwargs["proxies"] = {"http": proxy, "https": proxy}
            self._session = AsyncSession(**kwargs)
            self._made_for = (target, proxy)
        return self._session

    async def _check(self, url: str, cfg: dict[str, Any]) -> None:
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        if time.monotonic() - self._checked.get(origin, float("-inf")) < 60:
            return
        await check_address(url, resolve=not (cfg.get("proxy") or "").strip())
        self._checked[origin] = time.monotonic()
        if len(self._checked) > 500:
            self._checked.popitem(last=False)

    async def open(self, url: str, headers: dict[str, str], cfg: dict[str, Any]) -> Any:
        """Start a request; the caller reads the response and closes it."""
        for _ in range(MAX_REDIRECTS + 1):
            await self._check(url, cfg)
            try:
                response = await self._session_for(cfg).get(
                    url, headers=headers, stream=True, timeout=(10, 30), allow_redirects=False
                )
            except Exception as exc:  # noqa: BLE001 - curl errors have no common public base
                logger.info("Live video request failed: %s", mask_credentials(str(exc)))
                raise LiveError(502, "The platform's video server did not answer.") from None
            location = response.headers.get("location")
            if response.status_code not in {301, 302, 303, 307, 308} or not location:
                return response
            await response.aclose()
            url = urljoin(url, location)
        raise LiveError(502, "The platform's video server redirected too often.")

    async def text(
        self, url: str, headers: dict[str, str], cfg: dict[str, Any]
    ) -> tuple[int, str, str]:
        response = await self.open(url, headers, cfg)
        try:
            body = bytearray()
            async for chunk in response.aiter_content():
                body += chunk
                if len(body) > MAX_PLAYLIST_BYTES:
                    raise LiveError(502, "The stream's playlist is too large.")
        except LiveError:
            raise
        except Exception as exc:  # noqa: BLE001 - as above
            logger.info("Live playlist was cut off: %s", mask_credentials(str(exc)))
            raise LiveError(502, "The platform's video server stopped answering.") from None
        finally:
            await response.aclose()
        return response.status_code, body.decode("utf-8", errors="replace"), str(response.url or url)

    async def close(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            await session.close()


# ------------------------------------------------------------------------ chat
class LiveChat(ChatRecorder):
    """Chat for watching only: nothing is saved."""

    def _save(self, message: dict[str, Any]) -> None:
        pass

    async def stop(self, timeout: float = 15.0) -> None:
        await super().stop(timeout)
        # YouTube's chat comes through a file.
        await asyncio.to_thread(shutil.rmtree, self.work_dir, True)


# --------------------------------------------------------------------- streams
@dataclass
class LiveStream:
    channel_id: int
    platform: str
    page_url: str
    title: str = ""
    channel_name: str = ""
    video_url: str = ""
    video_id: str | None = None
    qualities: list[Quality] = field(default_factory=list)
    looked_up: float = float("-inf")
    failed: bool = False  # an address stopped working; look it up again
    viewers: dict[str, float] = field(default_factory=dict)
    tokens: OrderedDict[str, tuple[str, dict[str, str]]] = field(default_factory=OrderedDict)
    own_chat: LiveChat | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def quality(self, key: str) -> Quality:
        for item in self.qualities:
            if item.key == key:
                return item
        # The sizes on offer can change after a new lookup; take the nearest.
        wanted = int(re.match(r"\d*", key)[0] or 0)
        return min(self.qualities, key=lambda item: abs(item.height - wanted))


class LiveService:
    def __init__(self, db: Any, settings: Any, config: Any, monitor: Any):
        self._db = db
        self._settings = settings
        self._monitor = monitor
        self._chat_dir: Path = config.chat_dir / "live"
        self._fetch = LiveFetcher()
        self._secret = secrets.token_bytes(16)
        self._streams: dict[int, LiveStream] = {}
        self._cleaner: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        # Left behind if the app was killed while somebody was watching.
        shutil.rmtree(self._chat_dir, ignore_errors=True)

    async def shutdown(self) -> None:
        if self._cleaner is not None:
            self._cleaner.cancel()
            self._cleaner = None
        streams, self._streams = list(self._streams.values()), {}
        for stream in streams:
            self._end_chat(stream)
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=15)
        await self._fetch.close()
        shutil.rmtree(self._chat_dir, ignore_errors=True)

    async def _clean(self) -> None:
        while self._streams:
            await asyncio.sleep(CLEANUP_INTERVAL)
            self.forget_idle()
        self._cleaner = None

    def forget_idle(self) -> None:
        now = time.monotonic()
        for channel_id, stream in list(self._streams.items()):
            for viewer, seen in list(stream.viewers.items()):
                if now - seen > VIEWER_TIMEOUT:
                    self._leave(stream, viewer)
            if (
                not stream.viewers
                and not stream.lock.locked()
                and now - stream.looked_up > LOOKUP_SECONDS
            ):
                del self._streams[channel_id]

    def _leave(self, stream: LiveStream, viewer: str) -> None:
        if stream.viewers.pop(viewer, None) is not None and not stream.viewers:
            self._end_chat(stream)

    def _end_chat(self, stream: LiveStream) -> None:
        own, stream.own_chat = stream.own_chat, None
        if own is not None:
            task = asyncio.create_task(own.stop())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    # --------------------------------------------------------------- opening
    async def open(self, channel: dict[str, Any]) -> dict[str, Any]:
        """Start watching a channel. Raises LiveError if it isn't live."""
        channel_id = int(channel["id"])
        stream = self._streams.get(channel_id)
        if stream is None:
            stream = LiveStream(channel_id, channel["platform"], channel["url"])
            self._streams[channel_id] = stream
        if self._cleaner is None:
            self._cleaner = asyncio.create_task(self._clean(), name="live-cleanup")
        async with stream.lock:
            if stream.failed or time.monotonic() - stream.looked_up > LOOKUP_SECONDS:
                await self._look_up(stream, channel)
            viewer = secrets.token_urlsafe(18)
            stream.viewers[viewer] = time.monotonic()
        # The clean-up may have dropped the stream while it was looked up.
        self._streams[channel_id] = stream
        return {
            "id": viewer,
            "title": stream.title,
            "channel_name": channel.get("name") or stream.channel_name,
            "playlist": f"/api/live/{viewer}/master.m3u8",
            "qualities": [item.as_dict() for item in stream.qualities],
        }

    async def _look_up(self, stream: LiveStream, channel: dict[str, Any]) -> None:
        result = await self._monitor.look_up(channel)
        label = platform_label(stream.platform)
        if not result.live:
            stream.qualities = []
            stream.looked_up = float("-inf")
            if result.status == "offline":
                raise LiveError(409, "This channel isn't live right now.")
            raise LiveError(502, result.message or f"{label} could not be reached.")
        qualities = live_qualities(result.formats)
        if not qualities:
            raise LiveError(
                502, f"{label} didn't offer a version of this stream that can be played here."
            )
        if stream.video_id not in (None, result.video_id) and stream.viewers:
            self._end_chat(stream)  # a new stream has a chat of its own
        stream.qualities = qualities
        stream.title = result.title or ""
        stream.channel_name = result.channel_name or ""
        stream.video_url = result.url or stream.page_url
        stream.video_id = result.video_id
        stream.looked_up = time.monotonic()
        stream.failed = False

    def _stream(self, viewer: str) -> LiveStream:
        for stream in self._streams.values():
            if viewer in stream.viewers:
                stream.viewers[viewer] = time.monotonic()
                return stream
        raise LiveError(404, "This player was closed.")

    def close(self, viewer: str) -> None:
        for stream in self._streams.values():
            self._leave(stream, viewer)

    # ----------------------------------------------------------------- video
    def master(self, viewer: str) -> str:
        return master_playlist(self._stream(viewer).qualities)

    async def playlist(self, viewer: str, key: str) -> str:
        stream = self._stream(viewer)
        cfg = self._settings.typed()
        for attempt in range(2):
            quality = stream.quality(key)
            status, text, url = await self._fetch.text(quality.url, quality.headers, cfg)
            if status == 200:
                try:
                    return rewrite_playlist(
                        text, url, lambda found: self._token(stream, found, quality.headers)
                    )
                except ValueError:
                    raise LiveError(502, "The platform sent an unusable playlist.") from None
            if attempt or status not in {401, 403, 404, 410}:
                break
            # The address expired or the stream ended; a new lookup tells which.
            await self._renew(stream, quality.url)
        raise LiveError(502, f"The platform's video server answered with HTTP {status}.")

    async def _renew(self, stream: LiveStream, old_url: str) -> None:
        async with stream.lock:
            if all(item.url != old_url for item in stream.qualities):
                return  # somebody else just did
            stream.failed = True
            if time.monotonic() - stream.looked_up < LOOKUP_RETRY_SECONDS:
                raise LiveError(503, "The stream is not available at the moment.")
            channel = self._db.get_channel(stream.channel_id)
            if channel is None:
                raise LiveError(410, "This channel was removed.")
            previous = stream.qualities
            try:
                await self._look_up(stream, channel)
            except LiveError as exc:
                if exc.status == 409:
                    raise LiveError(410, "The stream has ended.") from None
                # Keep the old addresses so that the next try ends up here again.
                stream.qualities = previous
                stream.looked_up = time.monotonic()
                raise

    def _token(self, stream: LiveStream, url: str, headers: dict[str, str]) -> str:
        token = hashlib.blake2b(url.encode(), key=self._secret, digest_size=15).hexdigest()
        stream.tokens[token] = (url, headers)
        stream.tokens.move_to_end(token)
        while len(stream.tokens) > MAX_TOKENS:
            stream.tokens.popitem(last=False)
        suffix = Path(urlsplit(url).path).suffix.lower()
        return f"s/{token}{suffix if suffix in _SEGMENT_TYPES else '.ts'}"

    async def segment(
        self, viewer: str, name: str, byte_range: str | None
    ) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        stream = self._stream(viewer)
        token, _, suffix = name.partition(".")
        found = stream.tokens.get(token)
        if found is None:
            raise LiveError(404, "This part of the stream is no longer available.")
        url, headers = found
        if byte_range:
            headers = {**headers, "Range": byte_range}
        response = await self._fetch.open(url, headers, self._settings.typed())
        if response.status_code not in {200, 206}:
            await response.aclose()
            raise LiveError(
                404 if response.status_code in {403, 404, 410} else 502,
                f"The platform's video server answered with HTTP {response.status_code}.",
            )
        out = {"Content-Type": _SEGMENT_TYPES.get(f".{suffix}", "video/mp2t")}
        if not response.headers.get("content-encoding"):
            for header in ("Content-Length", "Content-Range"):
                if response.headers.get(header):
                    out[header] = response.headers[header]
        return response.status_code, out, self._body(response)

    @staticmethod
    async def _body(response: Any) -> AsyncIterator[bytes]:
        try:
            async for chunk in response.aiter_content():
                yield chunk
        finally:
            await response.aclose()

    # ------------------------------------------------------------------ chat
    def _chat_source(self, stream: LiveStream) -> ChatRecorder:
        if stream.own_chat is not None:
            return stream.own_chat
        recording = self._monitor.chat_of_channel(stream.channel_id)
        if recording is not None:
            return recording
        own = LiveChat(
            f"{stream.channel_id}-{secrets.token_hex(4)}",
            stream.platform,
            # yt-dlp may report a player address; the channel's own names the chat.
            stream.page_url if stream.platform in {"twitch", "kick"} else stream.video_url,
            stream.video_id,
            self._settings.typed(),
            self._chat_dir,
        )
        own.start()
        stream.own_chat = own
        return own

    def chat(self, viewer: str, cursor: str | None) -> dict[str, Any]:
        """Messages since ``cursor``; the newest earlier ones without it."""
        stream = self._stream(viewer)
        source = self._chat_source(stream)
        name, seen, last = "", 0, 0
        match = re.fullmatch(r"([0-9a-f]+)\.(\d+)\.(\d+)", cursor or "")
        if match:
            name, seen, last = match[1], int(match[2]), int(match[3])
        recent = list(source.recent)
        if name == source.key:
            messages = [message for number, message in recent if number > seen]
        else:
            # Opened just now, or the recording whose chat was shown has ended.
            messages = [message for _, message in recent if message["t"] > last][-CHAT_FIRST:]
        if messages:
            last = max(last, max(message["t"] for message in messages))
        return {
            "messages": messages,
            "cursor": f"{source.key}.{source.count}.{last}",
            "connected": source.count > 0 or source.connected,
            "unavailable": source.unavailable,
        }
