"""Record live chat next to a video recording, and read it back for replay.

Every platform is written in one format: a JSON object per line (``.jsonl``).

``t``  when the message was sent, Unix time in milliseconds
``u``  display name
``c``  name colour (``#rrggbb``), if the platform has one
``m``  the message: a list of strings and emotes (``{"e": name, "i": image URL}``)
``k``  kind, when it is not an ordinary message: ``notice`` or ``paid``
``a``  amount of a paid message, as text (``$5.00``, ``100 bits``)

While recording, chat goes to ``data/chat/<recording id>.jsonl``. When the video
is finished the file is sorted, given a header line and moved to
``<recordings>/captions/<video name>.chat.jsonl``.

Where chat comes from (all without signing in, checked December 2026):

* Twitch: anonymous IRC over WebSocket.
* YouTube: a second yt-dlp process; it only offers "Top chat" for live streams.
* Kick: Pusher WebSocket. The app key changes, so Kick is asked for it each time.
* Rumble: the site's own server-sent event stream.
"""

from __future__ import annotations

import asyncio
import heapq
import json
import logging
import os
import random
import re
import shutil
import signal
import time
import uuid
from bisect import bisect_right
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Iterator
from urllib.parse import urlparse

from ..utils import mask_credentials
from .ytdlp import build_common_args, short_error

logger = logging.getLogger("streammonitor.chat")

CHAT_SUFFIX = ".chat.jsonl"
FORMAT_VERSION = 1

# Hosts emote images may be loaded from. Also used for the page's
# Content-Security-Policy, so nothing else can be loaded by a chat message.
EMOTE_HOSTS = (
    "static-cdn.jtvnw.net",  # Twitch
    "files.kick.com",  # Kick
    "*.ggpht.com",  # YouTube
    "*.cdn.rumble.cloud",  # Rumble
)

RECONNECT_MIN = 2.0
RECONNECT_MAX = 60.0
# A connection that lasted this long was healthy; reconnect quickly after it.
HEALTHY_SECONDS = 60.0
# Send a ping after this much silence; give up on the connection after two.
WS_IDLE_SECONDS = 60.0
# Rumble's stream may be silent for a long time; reconnecting is harmless
# because it starts with the latest messages and duplicates are dropped.
SSE_IDLE_SECONDS = 180.0
YOUTUBE_POLL_SECONDS = 2.0
YOUTUBE_STOP_TIMEOUT = 5.0
# After this many failures in a row without a single message, tell the user.
WARN_AFTER_FAILURES = 3
# Messages sent this long before the video starts are kept as context.
LEAD_IN_MS = 120_000
SEEN_IDS = 20_000
FLUSH_SECONDS = 2.0
# Newest messages kept in memory for somebody watching the stream live.
RECENT_MESSAGES = 500
# Kick and Rumble only report whole seconds. A message that arrived about when it
# says it was sent gets its arrival time instead, so chat doesn't move in bursts.
ARRIVAL_TOLERANCE_MS = 10_000

_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_MEDIA_EXT_RE = re.compile(r"\.(?:mp4|mkv|webm|flv|ts|m4a|mp3|opus|ogg|wav|m4v)$", re.IGNORECASE)


class ChatUnavailable(Exception):
    """This stream has no chat that can be recorded; do not try again."""


# ------------------------------------------------------------------- messages
def now_ms() -> int:
    return int(time.time() * 1000)


def _emote_url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return False
    return any(
        host.endswith(allowed[1:]) if allowed.startswith("*.") else host == allowed
        for allowed in EMOTE_HOSTS
    )


def emote(name: str, url: str | None) -> dict[str, str] | str:
    """An emote part, or its plain name when there is no usable image."""
    if url and _emote_url_allowed(url):
        return {"e": name, "i": url}
    return name


def _compact(parts: Iterable[Any]) -> list[Any]:
    """Join neighbouring strings and drop empty ones."""
    out: list[Any] = []
    for part in parts:
        if isinstance(part, str):
            if not part:
                continue
            if out and isinstance(out[-1], str):
                out[-1] += part
                continue
        out.append(part)
    return out


def make_message(
    sent_ms: int,
    user: str | None,
    parts: Iterable[Any],
    *,
    color: str | None = None,
    kind: str | None = None,
    amount: str | None = None,
) -> dict[str, Any] | None:
    message: dict[str, Any] = {"t": int(sent_ms), "u": (user or "").strip()[:100]}
    if color and _COLOR_RE.match(color):
        message["c"] = color.lower()
    message["m"] = _compact(parts)
    if kind:
        message["k"] = kind
    if amount:
        message["a"] = str(amount)[:40]
    if not message["m"] and not amount:
        return None
    return message


def _iso_ms(value: Any) -> int | None:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def _sent_or_arrived(sent_ms: int | None, arrived_ms: int) -> int:
    if sent_ms is None or abs(arrived_ms - sent_ms) <= ARRIVAL_TOLERANCE_MS:
        return arrived_ms
    return sent_ms


# --------------------------------------------------------------------- Twitch
def _unescape_tag(value: str) -> str:
    if "\\" not in value:
        return value
    mapping = {":": ";", "s": " ", "\\": "\\", "r": "", "n": " "}
    return re.sub(r"\\(.?)", lambda match: mapping.get(match.group(1), match.group(1)), value)


def _twitch_parts(text: str, emotes: str) -> list[Any]:
    """Split a message at the emote positions Twitch sends (``id:0-4,6-10/id:…``)."""
    spans: list[tuple[int, int, str]] = []
    for entry in filter(None, emotes.split("/")):
        emote_id, _, ranges = entry.partition(":")
        if not re.fullmatch(r"\w+", emote_id):
            continue
        for item in ranges.split(","):
            first, _, last = item.partition("-")
            if first.isdigit() and last.isdigit():
                spans.append((int(first), int(last) + 1, emote_id))
    parts: list[Any] = []
    position = 0
    for start, end, emote_id in sorted(spans):
        if start < position or end > len(text):
            continue
        parts.append(text[position:start])
        parts.append(
            emote(
                text[start:end],
                f"https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/default/dark/2.0",
            )
        )
        position = end
    parts.append(text[position:])
    return parts


def parse_twitch_line(line: str) -> tuple[str | None, dict[str, Any]] | None:
    """Turn one IRC line into ``(id, message)``, or None if it isn't chat."""
    tags: dict[str, str] = {}
    rest = line
    if rest.startswith("@"):
        raw_tags, _, rest = rest[1:].partition(" ")
        for item in raw_tags.split(";"):
            key, _, value = item.partition("=")
            tags[key] = _unescape_tag(value)
    prefix = ""
    if rest.startswith(":"):
        prefix, _, rest = rest[1:].partition(" ")
    command, _, params = rest.partition(" ")
    if command not in {"PRIVMSG", "USERNOTICE"}:
        return None
    _, separator, text = params.partition(" :")
    if not separator:
        text = ""
    sent = int(tags["tmi-sent-ts"]) if tags.get("tmi-sent-ts", "").isdigit() else now_ms()
    user = tags.get("display-name") or tags.get("login") or prefix.split("!", 1)[0]
    if text.startswith("\x01ACTION ") and text.endswith("\x01"):
        # Emote positions count from the start of the action text.
        text = text[8:-1]
    parts = _twitch_parts(text, tags.get("emotes", ""))
    kind = amount = None
    if command == "USERNOTICE":
        kind = "notice"
        system = tags.get("system-msg", "")
        parts = [system, " — " if system and text else "", *parts]
    elif tags.get("bits", "").isdigit():
        kind, amount = "paid", f"{int(tags['bits']):,} bits"
    message = make_message(
        sent, user, parts, color=tags.get("color"), kind=kind, amount=amount
    )
    return (tags.get("id"), message) if message else None


def twitch_login(url: str) -> str | None:
    parts = [part for part in urlparse(url).path.split("/") if part]
    if not parts or not re.fullmatch(r"\w{1,50}", parts[0]):
        return None
    return None if parts[0].lower() in {"videos", "directory"} else parts[0].lower()


# ----------------------------------------------------------------------- Kick
_KICK_EMOTE_RE = re.compile(r"\[emote:(\d+):([^\]]*)\]")


def _kick_parts(text: str) -> list[Any]:
    parts: list[Any] = []
    position = 0
    for match in _KICK_EMOTE_RE.finditer(text):
        parts.append(text[position:match.start()])
        parts.append(
            emote(
                match.group(2) or "emote",
                f"https://files.kick.com/emotes/{match.group(1)}/fullsize",
            )
        )
        position = match.end()
    parts.append(text[position:])
    return parts


def parse_kick_event(
    event: dict[str, Any], arrived_ms: int | None = None
) -> tuple[str | None, dict[str, Any]] | None:
    if not str(event.get("event") or "").endswith("ChatMessageEvent"):
        return None
    data = event.get("data")
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        return None
    sender = data.get("sender") or {}
    message = make_message(
        _sent_or_arrived(_iso_ms(data.get("created_at")), arrived_ms or now_ms()),
        sender.get("username"),
        _kick_parts(str(data.get("content") or "")),
        color=(sender.get("identity") or {}).get("color"),
    )
    return (data.get("id"), message) if message else None


def kick_slug(url: str) -> str | None:
    parts = [part for part in urlparse(url).path.split("/") if part]
    if not parts or parts[0].lower() in {"video", "videos", "categories"}:
        return None
    return parts[0]


def find_pusher_credentials(payload: Any) -> tuple[str, str] | None:
    """``(app key, cluster)`` from Kick's realtime connection response."""
    connections = ((payload or {}).get("data") or {}).get("connections") or []
    for connection in connections:
        credentials = connection.get("credentials") or {}
        key, cluster = credentials.get("app_key"), credentials.get("cluster")
        if (
            connection.get("provider") == "pusher"
            and re.fullmatch(r"\w+", str(key or ""))
            and re.fullmatch(r"[\w-]+", str(cluster or ""))
        ):
            return str(key), str(cluster)
    return None


# --------------------------------------------------------------------- Rumble
_RUMBLE_EMOTE_RE = re.compile(r":([\w+-]+):")


def rumble_chat_id(video_id: str | None, url: str) -> int | None:
    """The chat ID is the embed ID (``v7capuk``) without its ``v``, in base 36."""
    for candidate in (video_id or "", *urlparse(url).path.split("/")):
        match = re.fullmatch(r"(?:[\w]+\.)?v([0-9a-z]+)", candidate)
        if match:
            return int(match.group(1), 36)
    return None


def _rumble_parts(text: str, emotes: dict[str, str]) -> list[Any]:
    parts: list[Any] = []
    position = 0
    for match in _RUMBLE_EMOTE_RE.finditer(text):
        url = emotes.get(match.group(1))
        if not url:
            continue
        parts.append(text[position:match.start()])
        parts.append(emote(match.group(0), url))
        position = match.end()
    parts.append(text[position:])
    return parts


def parse_rumble_event(
    payload: dict[str, Any],
    emotes: dict[str, str] | None = None,
    arrived_ms: int | None = None,
) -> Iterator[tuple[str | None, dict[str, Any]]]:
    data = payload.get("data")
    if payload.get("type") not in {"init", "messages"} or not isinstance(data, dict):
        return
    users = {str(user.get("id")): user for user in data.get("users") or []}
    channels = {str(channel.get("id")): channel for channel in data.get("channels") or []}
    arrived = arrived_ms or now_ms()
    for item in data.get("messages") or []:
        user = users.get(str(item.get("user_id"))) or {}
        # People can chat as one of their channels instead of as themselves.
        author = channels.get(str(item.get("channel_id"))) or user
        parts = _rumble_parts(str(item.get("text") or ""), emotes or {})
        kind = amount = None
        gift = item.get("gift_purchase_notification")
        cents = (item.get("rant") or {}).get("price_cents")
        if isinstance(gift, dict):
            kind = "notice"
            parts = [f"gifted {gift.get('total_gifts') or 'some'} subscriptions"]
        elif isinstance(cents, (int, float)) and cents > 0:
            kind, amount = "paid", f"${cents / 100:,.2f}"
        message = make_message(
            _sent_or_arrived(_iso_ms(item.get("time")), arrived),
            author.get("username") or user.get("username"),
            parts,
            color=user.get("color"),
            kind=kind,
            amount=amount,
        )
        if message:
            yield item.get("id"), message


# -------------------------------------------------------------------- YouTube
def _youtube_parts(value: Any) -> list[Any]:
    if not isinstance(value, dict):
        return []
    if "simpleText" in value:
        return [str(value["simpleText"])]
    parts: list[Any] = []
    for run in value.get("runs") or []:
        icon = run.get("emoji")
        if not isinstance(icon, dict):
            parts.append(str(run.get("text") or ""))
            continue
        if not icon.get("isCustomEmoji"):
            # Standard emoji: the ID is the character itself.
            parts.append(str(icon.get("emojiId") or ""))
            continue
        names = icon.get("shortcuts") or [":emoji:"]
        images = (icon.get("image") or {}).get("thumbnails") or [{}]
        parts.append(emote(str(names[0]), images[-1].get("url")))
    return parts


def _youtube_text(value: Any) -> str:
    return "".join(
        part if isinstance(part, str) else part["e"] for part in _youtube_parts(value)
    )


def parse_youtube_line(line: str) -> Iterator[tuple[str | None, dict[str, Any]]]:
    """Messages in one line of yt-dlp's ``live_chat.json``."""
    replay = json.loads(line).get("replayChatItemAction") or {}
    for action in replay.get("actions") or []:
        item = (action.get("addChatItemAction") or {}).get("item") or {}
        for kind_name, renderer in item.items():
            if not isinstance(renderer, dict):
                continue
            kind = amount = None
            parts = _youtube_parts(renderer.get("message"))
            header = renderer
            if kind_name == "liveChatTextMessageRenderer":
                pass
            elif kind_name in {"liveChatPaidMessageRenderer", "liveChatPaidStickerRenderer"}:
                kind, amount = "paid", _youtube_text(renderer.get("purchaseAmountText"))
            elif kind_name == "liveChatMembershipItemRenderer":
                kind = "notice"
                title = _youtube_text(renderer.get("headerPrimaryText")) or _youtube_text(
                    renderer.get("headerSubtext")
                )
                parts = [title, " — " if title and parts else "", *parts]
            elif kind_name == "liveChatSponsorshipsGiftPurchaseAnnouncementRenderer":
                kind = "notice"
                header = (renderer.get("header") or {}).get(
                    "liveChatSponsorshipsHeaderRenderer"
                ) or {}
                parts = _youtube_parts(header.get("primaryText"))
            else:
                continue
            stamp = str(renderer.get("timestampUsec") or "")
            message = make_message(
                int(stamp) // 1000 if stamp.isdigit() else now_ms(),
                _youtube_text(header.get("authorName")),
                parts,
                kind=kind,
                amount=amount,
            )
            if message:
                yield renderer.get("id"), message


# ------------------------------------------------------------------ recording
class ChatRecorder:
    """Collects one stream's chat until stopped. Never raises into the caller."""

    def __init__(
        self,
        recording_id: int | str,
        platform: str,
        url: str,
        video_id: str | None,
        cfg: dict[str, Any],
        chat_dir: Path,
        note: Callable[[str, bool], None] | None = None,
    ):
        self.recording_id = recording_id
        self.platform = platform
        self.url = url
        self.video_id = video_id
        self.path = chat_dir / f"{recording_id}.jsonl"
        self.work_dir = chat_dir / f"{recording_id}.tmp"
        self.count = 0
        self.key = uuid.uuid4().hex[:12]  # tells one chat from another
        self.recent: deque[tuple[int, dict[str, Any]]] = deque(maxlen=RECENT_MESSAGES)
        self.connected = False
        self.unavailable: str | None = None
        self._cfg = cfg
        self._note = note or (lambda text, warn: None)
        self._handle: Any = None
        self._last_flush = 0.0
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._attempt = 0
        self._rumble_emotes: dict[str, str] | None = None

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"chat-{self.recording_id}")

    def request_stop(self) -> None:
        # Cancel once only: a second cancel would interrupt the clean-up that
        # ends yt-dlp and saves its last messages.
        if self._task is not None and not self._stopping:
            self._stopping = True
            self._task.cancel()

    async def stop(self, timeout: float = 15.0) -> None:
        self.request_stop()
        if self._task is not None:
            await asyncio.wait({self._task}, timeout=timeout)
        self._close()

    def _close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                logger.warning("[%s] Could not close the chat file", self.recording_id)

    def add(self, message_id: str | None, message: dict[str, Any]) -> None:
        if message_id:
            key = str(message_id)
            if key in self._seen:
                return
            self._seen[key] = None
            if len(self._seen) > SEEN_IDS:
                self._seen.popitem(last=False)
        self._save(message)
        self.count += 1
        self.recent.append((self.count, message))

    def _save(self, message: dict[str, Any]) -> None:
        if self._handle is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = open(self.path, "a", encoding="utf-8")
        self._handle.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
        if time.monotonic() - self._last_flush >= FLUSH_SECONDS:
            self._handle.flush()
            self._last_flush = time.monotonic()

    async def _run(self) -> None:
        collect = {
            "twitch": self._twitch,
            "kick": self._kick,
            "rumble": self._rumble,
            "youtube": self._youtube,
        }.get(self.platform)
        if collect is None:
            return
        delay = RECONNECT_MIN
        failures = 0
        while True:
            began = time.monotonic()
            before = self.count
            error = "connection closed"
            try:
                await collect()
            except asyncio.CancelledError:
                raise
            except ChatUnavailable as exc:
                self.unavailable = str(exc)
                self._note(f"Chat is not being recorded: {exc}", True)
                return
            except Exception as exc:  # noqa: BLE001 - chat must never affect the video
                error = mask_credentials(str(exc) or type(exc).__name__)
                logger.info("[%s] Chat connection lost: %s", self.recording_id, error)
            self.connected = False
            healthy = self.count > before or time.monotonic() - began >= HEALTHY_SECONDS
            if healthy:
                failures, delay = 0, RECONNECT_MIN
            else:
                failures += 1
                self._note(f"Chat: {error}; trying again in {delay:g} s", False)
            if failures == WARN_AFTER_FAILURES:
                self._note(f"Chat could not be recorded so far, still trying: {error}", True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    # ------------------------------------------------------------ connections
    def _session(self):
        from curl_cffi.requests import AsyncSession

        target = (self._cfg.get("impersonate_target") or "chrome").split(":", 1)[0] or "chrome"
        kwargs: dict[str, Any] = {"impersonate": target}
        proxy = (self._cfg.get("proxy") or "").strip()
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        return AsyncSession(**kwargs)

    @staticmethod
    async def _receive(ws: Any, ping: str) -> AsyncIterator[str]:
        """Yield text messages; ping when idle and fail if nothing answers."""
        from curl_cffi.requests.exceptions import Timeout

        silent = 0
        while True:
            try:
                payload, _ = await ws.recv(timeout=WS_IDLE_SECONDS)
            except (Timeout, asyncio.TimeoutError):
                silent += 1
                if silent >= 2:
                    raise ConnectionError("no answer from the chat server") from None
                await ws.send_str(ping)
                continue
            silent = 0
            yield payload.decode("utf-8", errors="replace")

    async def _twitch(self) -> None:
        login = twitch_login(self.url)
        if not login:
            raise ChatUnavailable("no Twitch channel name in the stream URL.")
        async with self._session() as session:
            ws = await session.ws_connect("wss://irc-ws.chat.twitch.tv:443", timeout=30)
            try:
                await ws.send_str("CAP REQ :twitch.tv/tags twitch.tv/commands")
                await ws.send_str(f"NICK justinfan{random.randint(10000, 99999)}")
                await ws.send_str(f"JOIN #{login}")
                self.connected = True
                async for payload in self._receive(ws, "PING :keepalive"):
                    for line in payload.split("\r\n"):
                        if line.startswith("PING"):
                            await ws.send_str("PONG" + line[4:])
                        elif line == ":tmi.twitch.tv RECONNECT":
                            return
                        elif line:
                            parsed = parse_twitch_line(line)
                            if parsed:
                                self.add(*parsed)
            finally:
                ws.terminate()

    async def _kick(self) -> None:
        slug = kick_slug(self.url)
        if not slug:
            raise ChatUnavailable("no Kick channel name in the stream URL.")
        async with self._session() as session:
            response = await session.get(f"https://kick.com/api/v2/channels/{slug}", timeout=30)
            if response.status_code != 200:
                raise ConnectionError(f"Kick channel lookup returned HTTP {response.status_code}")
            room = (response.json().get("chatroom") or {}).get("id")
            if not isinstance(room, int):
                raise ConnectionError("Kick did not report a chat room")
            response = await session.post(
                "https://web.kick.com/api/v1/realtime/connection",
                json={
                    "client": {"id": str(uuid.uuid4()), "type": "web"},
                    "capabilities": {"accepted_providers": [{"provider": "pusher"}]},
                },
                headers={"Origin": "https://kick.com", "Referer": "https://kick.com/"},
                timeout=30,
            )
            if response.status_code != 200:
                raise ConnectionError(f"Kick chat lookup returned HTTP {response.status_code}")
            credentials = find_pusher_credentials(response.json())
            if credentials is None:
                raise ConnectionError("Kick did not offer a supported chat connection")
            key, cluster = credentials
            ws = await session.ws_connect(
                f"wss://ws-{cluster}.pusher.com/app/{key}"
                "?protocol=7&client=js&version=8.4.0&flash=false",
                timeout=30,
            )
            try:
                await ws.send_str(
                    json.dumps(
                        {
                            "event": "pusher:subscribe",
                            "data": {"auth": "", "channel": f"chatrooms.{room}.v2"},
                        }
                    )
                )
                self.connected = True
                ping = json.dumps({"event": "pusher:ping", "data": {}})
                async for payload in self._receive(ws, ping):
                    event = json.loads(payload)
                    name = event.get("event")
                    if name == "pusher:ping":
                        await ws.send_str(json.dumps({"event": "pusher:pong", "data": {}}))
                    elif name in {"pusher:error", "pusher:subscription_error"}:
                        raise ConnectionError(f"Kick chat refused: {event.get('data')}")
                    else:
                        parsed = parse_kick_event(event)
                        if parsed:
                            self.add(*parsed)
            finally:
                ws.terminate()

    async def _load_rumble_emotes(self, session: Any, chat_id: int) -> dict[str, str]:
        try:
            response = await session.get(
                f"https://rumble.com/service.php?name=emote.list&chat_id={chat_id}", timeout=30
            )
            return {
                str(item["name"]): str(item["file"])
                for group in response.json()["data"]["items"]
                for item in group.get("emotes") or []
                if item.get("name") and item.get("file")
            }
        except Exception as exc:  # noqa: BLE001 - emotes then show as text
            logger.info("[%s] Could not load Rumble emotes: %s", self.recording_id, exc)
            return {}

    async def _rumble(self) -> None:
        chat_id = rumble_chat_id(self.video_id, self.url)
        if chat_id is None:
            raise ChatUnavailable("the Rumble chat ID could not be worked out.")
        async with self._session() as session:
            if not self._rumble_emotes:
                self._rumble_emotes = await self._load_rumble_emotes(session, chat_id)
            response = await session.get(
                f"https://web7.rumble.com/chat/api/chat/{chat_id}/stream",
                headers={"Accept": "text/event-stream"},
                stream=True,
                timeout=(20, SSE_IDLE_SECONDS),
            )
            try:
                if response.status_code != 200:
                    raise ConnectionError(f"Rumble chat returned HTTP {response.status_code}")
                self.connected = True
                async for line in response.aiter_lines():
                    if not line.startswith(b"data:"):
                        continue
                    for message_id, message in parse_rumble_event(
                        json.loads(line[5:]), self._rumble_emotes
                    ):
                        self.add(message_id, message)
            finally:
                await response.aclose()

    async def _youtube(self) -> None:
        """Run a separate yt-dlp for chat and copy its output as it grows."""
        self._attempt += 1
        self.work_dir.mkdir(parents=True, exist_ok=True)
        base = self.work_dir / f"chat{self._attempt}"
        output = Path(f"{base}.live_chat.json")
        log_path = Path(f"{base}.log")
        command = [
            *build_common_args(self._cfg, "youtube"),
            "--skip-download",
            "--no-progress",
            "--write-subs",
            "--sub-langs",
            "live_chat",
            "-o",
            str(base).replace("%", "%%") + ".%(ext)s",
            self.url,
        ]
        with open(log_path, "wb") as log:
            process = await asyncio.create_subprocess_exec(
                *command, stdout=log, stderr=asyncio.subprocess.STDOUT, start_new_session=True
            )
        tail = _LineTail(output)
        try:
            while process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), timeout=YOUTUBE_POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
                self._add_youtube_lines(await asyncio.to_thread(tail.read))
                self.connected = tail.found
        finally:
            if process.returncode is None:
                await self._end_process(process)
            self._add_youtube_lines(tail.read())
            tail.close()
        if tail.found:
            return
        text = log_path.read_text("utf-8", errors="replace")
        if process.returncode == 0 and self._attempt >= WARN_AFTER_FAILURES:
            raise ChatUnavailable("this YouTube stream has no live chat.")
        raise ConnectionError(short_error(text, 300) or "yt-dlp found no live chat")

    @staticmethod
    async def _end_process(process: asyncio.subprocess.Process) -> None:
        for sig in (signal.SIGINT, signal.SIGKILL):
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=YOUTUBE_STOP_TIMEOUT)
                return
            except asyncio.TimeoutError:
                continue

    def _add_youtube_lines(self, lines: list[str]) -> None:
        for line in lines:
            try:
                for message_id, message in parse_youtube_line(line):
                    self.add(message_id, message)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError):
                logger.debug("[%s] Skipped a chat line", self.recording_id, exc_info=True)


class _LineTail:
    """Reads complete new lines from a growing file (``x.part``, later ``x``)."""

    def __init__(self, path: Path):
        self._path = path
        self._handle: Any = None
        self._rest = b""

    @property
    def found(self) -> bool:
        return self._handle is not None

    def read(self) -> list[str]:
        if self._handle is None:
            # An open handle keeps working after yt-dlp renames the file.
            for candidate in (Path(f"{self._path}.part"), self._path):
                try:
                    self._handle = open(candidate, "rb")
                    break
                except OSError:
                    continue
            else:
                return []
        data = self._rest + self._handle.read()
        *lines, self._rest = data.split(b"\n")
        return [line.decode("utf-8", errors="replace") for line in lines if line.strip()]

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()


# ----------------------------------------------------------------- finalizing
def captions_path(captions_dir: Path, video_path: str, recording_id: int) -> Path:
    """Blocking: ``x.mp4`` / ``x.mp4.part`` -> ``captions/x.chat.jsonl``.

    If another recording already has that name, the recording number is added.
    """
    name = os.path.basename(video_path)
    if name.endswith(".part"):
        name = name[:-5]
    name = _MEDIA_EXT_RE.sub("", name)
    path = captions_dir / f"{name}{CHAT_SUFFIX}"
    try:
        with open(path, encoding="utf-8") as handle:
            owner = json.loads(handle.readline()).get("recording")
    except FileNotFoundError:
        return path
    except (ValueError, AttributeError):
        owner = None
    # The same recording is finished twice only if the app was killed in between.
    return path if owner == recording_id else captions_dir / f"{name} ({recording_id}){CHAT_SUFFIX}"


def _in_order(lines: Iterable[str], window: int = 5000) -> Iterator[tuple[int, str]]:
    """Sort nearly sorted chat lines without loading the whole file."""
    heap: list[tuple[int, int, str]] = []
    for number, line in enumerate(lines):
        try:
            sent = int(json.loads(line)["t"])
        except (ValueError, TypeError, KeyError):
            continue  # e.g. a line cut off by a crash
        heapq.heappush(heap, (sent, number, line.rstrip("\n")))
        if len(heap) > window:
            sent, _, text = heapq.heappop(heap)
            yield sent, text
    while heap:
        sent, _, text = heapq.heappop(heap)
        yield sent, text


def finish_chat(
    raw: Path, captions_dir: Path, video_path: str | None, start_ms: int, platform: str
) -> tuple[str | None, int]:
    """Blocking: write the finished chat file and remove the temporary ones.

    Returns ``(path, message count)``; the path is None when there is nothing to
    keep. If the captions folder can't be written, the chat stays in ``data``.
    """
    recording_id = int(raw.stem)
    shutil.rmtree(raw.with_suffix(".tmp"), ignore_errors=True)
    if not raw.is_file():
        return None, 0
    # An unreachable recordings folder doesn't mean the video is gone.
    reachable = captions_dir.parent.is_dir()
    if not video_path or (reachable and not os.path.isfile(video_path)):
        raw.unlink(missing_ok=True)
        return None, 0
    for local in (False, True):
        target = partial = None
        count = 0
        try:
            if local:
                target = raw.with_name(raw.stem + CHAT_SUFFIX)
            else:
                captions_dir.mkdir(exist_ok=True)
                target = captions_path(captions_dir, video_path, recording_id)
            partial = Path(f"{target}.tmp")
            with open(raw, encoding="utf-8") as source, open(
                partial, "w", encoding="utf-8"
            ) as out:
                header = {
                    "version": FORMAT_VERSION,
                    "recording": recording_id,
                    "platform": platform,
                    "start_ms": start_ms,
                }
                out.write(json.dumps(header) + "\n")
                previous = 0
                for sent, line in _in_order(source):
                    if sent < start_ms - LEAD_IN_MS or sent < previous:
                        continue
                    previous = sent
                    out.write(line + "\n")
                    count += 1
            if not count:
                partial.unlink(missing_ok=True)
                raw.unlink(missing_ok=True)
                return None, 0
            os.replace(partial, target)
        except OSError as exc:
            logger.warning("Could not write %s: %s", target or captions_dir, exc)
            try:
                if partial is not None:
                    partial.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        raw.unlink(missing_ok=True)
        return str(target), count
    return None, 0


def unfinished_chats(chat_dir: Path) -> list[Path]:
    """Chat files left behind when the app was killed."""
    names = {path.stem for path in chat_dir.glob("*.*") if path.suffix in {".jsonl", ".tmp"}}
    return [chat_dir / f"{name}.jsonl" for name in sorted(names) if name.isdigit()]


def recover_chats(
    unfinished: Iterable[Path],
    captions_dir: Path,
    get_recording: Callable[[int], dict | None],
    save: Callable,
) -> int:
    """Blocking: finish the given chat files as if their recordings had ended."""
    recovered = 0
    for raw in unfinished:
        recording = get_recording(int(raw.stem)) or {}
        start_ms = recording.get("chat_start_ms") or _iso_ms(recording.get("started_at"))
        path, count = finish_chat(
            raw,
            captions_dir,
            recording.get("filepath"),
            start_ms or 0,
            recording.get("platform") or "",
        )
        if path:
            save(int(raw.stem), chat_path=path, chat_count=count, chat_start_ms=start_ms)
            recovered += 1
    return recovered


# -------------------------------------------------------------------- reading
_BLOCK = 200


@dataclass
class _Index:
    times: list[int]
    positions: list[int]


_index_cache: OrderedDict[tuple[str, int, int], _Index] = OrderedDict()


def _index(path: Path) -> _Index:
    """Byte position of every 200th message, so a window is read without a full scan."""
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _index_cache.get(key)
    if cached is not None:
        return cached
    index = _Index([], [])
    with open(path, "rb") as handle:
        position = len(handle.readline())  # header
        for number, line in enumerate(handle):
            if number % _BLOCK == 0:
                index.times.append(int(json.loads(line)["t"]))
                index.positions.append(position)
            position += len(line)
    _index_cache[key] = index
    while len(_index_cache) > 8:
        try:
            _index_cache.popitem(last=False)
        except KeyError:
            break
    return index


def read_chat(
    path: Path, start_ms: int, first: int, last: int, *, context: int = 0, limit: int = 5000
) -> dict[str, Any]:
    """Blocking: messages with ``first <= offset < last`` (ms into the video).

    ``context`` adds up to that many messages from just before ``first``. ``to``
    in the result is how far it really reaches: less than ``last`` if there were
    more than ``limit`` messages.
    """
    index = _index(path)
    earlier: deque[dict[str, Any]] = deque(maxlen=context)
    messages: list[dict[str, Any]] = []
    covered = last
    if index.times:
        block = max(0, bisect_right(index.times, start_ms + first - 1) - 1)
        block = max(0, block - (context + _BLOCK - 1) // _BLOCK)
        with open(path, "rb") as handle:
            handle.seek(index.positions[block])
            for line in handle:
                message = json.loads(line)
                offset = message.pop("t") - start_ms
                message["o"] = offset
                if offset >= last:
                    break
                if offset < first:
                    earlier.append(message)
                    continue
                if len(messages) >= limit and offset > messages[-1]["o"]:
                    covered = offset
                    break
                messages.append(message)
    return {"messages": [*earlier, *messages], "from": first, "to": covered}


def is_first_media(name: str, prefix: str) -> bool:
    """Whether a file in the recordings folder is (part of) this recording's media."""
    if not name.startswith(prefix):
        return False
    lowered = name.lower()
    return bool(
        lowered.endswith(".part") or "-frag" in lowered or _MEDIA_EXT_RE.search(lowered)
    ) and not lowered.endswith((".json", ".ytdl"))


_INGESTED_RE = re.compile(rb"Ingestion-Walltime-Us: (\d{16})\b")


def youtube_first_segment_ms(directory: str, prefix: str) -> int | None:
    """Blocking: when YouTube received the first segment of a live-from-start video.

    YouTube writes that time at the start of every segment, and yt-dlp's partial
    files begin with the first one. The start time YouTube reports for the stream
    can be minutes off, for example when the streamer reconnected.
    """
    try:
        with os.scandir(directory) as entries:
            paths = [
                entry.path
                for entry in entries
                if entry.name.startswith(prefix) and entry.name.endswith(".part")
                and "-Frag" not in entry.name
            ]
        for path in paths:
            with open(path, "rb") as handle:
                match = _INGESTED_RE.search(handle.read(65536))
            if match:
                return int(match.group(1)) // 1000
    except OSError:
        pass
    return None


def media_has_data(directory: str, prefix: str) -> bool:
    """Blocking: True once yt-dlp has written the first bytes of a recording."""
    try:
        with os.scandir(directory) as entries:
            return any(
                is_first_media(entry.name, prefix) and entry.stat().st_size > 0
                for entry in entries
            )
    except OSError:
        return False
