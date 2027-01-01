"""Background live-stream monitor and recording supervisor."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TYPE_CHECKING

import httpx

from ..config import AppConfig
from ..database import Database
from ..utils import human_size, mask_credentials, utcnow, utcnow_iso
from .chat import (
    ChatRecorder,
    finish_chat,
    media_has_data,
    recover_chats,
    unfinished_chats,
    youtube_first_segment_ms,
)
from .platforms import (
    extract_rumble_embed_url,
    NormalizedChannel,
    is_direct_rumble_video,
    platform_label,
    rumble_alternate_channel,
    rumble_live_page_url,
)
from .remux import ensure_playable, probe_duration
from .settings import SettingsService
from .tools import ToolService
from .ytdlp import (
    build_check_args,
    build_output_template,
    build_record_args,
    classify_failure,
    extract_output_path,
    filename_prefix,
    parse_metadata,
    short_error,
    youtube_live_from_start_decision,
)

if TYPE_CHECKING:
    from asyncio.subprocess import Process

logger = logging.getLogger("streammonitor.monitor")

_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MEDIA_SUFFIXES = (
    ".mp4", ".mkv", ".webm", ".flv", ".ts", ".m4a", ".mp3", ".opus", ".ogg", ".wav", ".part"
)
# Rumble answers 404 or 410 for a /c/ or /user/ name that does not exist.
_RUMBLE_NOT_FOUND = frozenset({404, 410})
# Fallback for how long a stopped recording may take to flush and post-process
# before it is killed; the "stop_timeout" setting normally decides this.
# Keep SHUTDOWN_STOP_TIMEOUT below docker-compose's stop_grace_period (120s).
STOP_TIMEOUT = 3600.0
# After a kill, how long to wait for the reader to notice and start finalizing.
KILL_SETTLE_TIMEOUT = 10.0
# A recording that fails within QUICK_RETRY_WINDOW seconds of starting is retried
# after QUICK_RETRY_DELAY seconds, up to QUICK_RETRY_LIMIT times, before the
# normal retry_cooldown applies. YouTube sometimes answers a freshly issued
# stream URL with HTTP 403 for a few seconds; yt-dlp's live-from-start downloader
# then gives up ("The downloaded file is empty"), but a fresh attempt works.
QUICK_RETRY_WINDOW = 60.0
QUICK_RETRY_DELAY = 15.0
QUICK_RETRY_LIMIT = 2
SHUTDOWN_STOP_TIMEOUT = 100.0
# Fragment / per-format files created while a download is in progress.
_INTERMEDIATE_RE = re.compile(r"\.f\d+\.|-Frag\d+\.")
# How often the path/size of active recordings is re-read from disk. Requests
# only ever see this cached value: the recordings directory is often a network
# share that can stall for seconds while a large file is written or remuxed,
# and touching it from the event loop would freeze the whole web UI.
ACTIVE_REFRESH_INTERVAL = 5.0
# How often to look for the first video data of a new recording. Chat replay is
# timed from that moment, so this is how precise the timing is.
MEDIA_START_POLL = 0.5
MEDIA_START_TIMEOUT = 600.0
# A live recording starts with video the platform had already buffered, so its
# first frame is older than the moment it arrived (measured: 6-15 seconds).
# Used when the recording's own value can't be measured.
VIDEO_LEAD_DEFAULT = 8.0
VIDEO_LEAD_MAX = 30.0


def _is_complete_output(filepath: str | None, size: int | None) -> bool:
    """A finished media file: exists, non-empty, not a partial or per-format file."""
    if not filepath or not size or size <= 0:
        return False
    name = os.path.basename(filepath)
    if name.endswith((".part", ".ytdl")) or _INTERMEDIATE_RE.search(name):
        return False
    return os.path.isfile(filepath)


def _file_size(filepath: str | None) -> int | None:
    if not filepath:
        return None
    try:
        return os.path.getsize(filepath)
    except OSError:
        return None


def probe_active_output(
    directory: str, prefix: str, fallback: str | None
) -> tuple[str | None, int | None]:
    """Blocking: locate an in-progress recording's file and its size."""
    resolved = find_output_by_prefix(directory, prefix)
    if resolved is None and fallback and os.path.exists(fallback):
        resolved = fallback
    return resolved, _file_size(resolved)


def resolve_final_output(directory: str, prefix: str, fallback: str | None) -> str | None:
    """Blocking: locate a stopped recording's file, preferring the non-.part name."""
    filepath = find_output_by_prefix(directory, prefix)
    if filepath is None and fallback and os.path.exists(fallback):
        filepath = fallback
    if filepath and filepath.endswith(".part"):
        final_path = filepath[:-5]
        if os.path.exists(final_path):
            filepath = final_path
    return filepath


def find_output_by_prefix(directory: str, prefix: str) -> str | None:
    """Find the newest finalized (or partial) file for one recording.

    Every recording gets a unique prefix (timestamp + platform + channel), so
    this is safe even when several channels record at once.  yt-dlp's stdout is
    block-buffered when piped, which is why we cannot rely on parsing
    ``[download] Destination:`` in real time.
    """
    base = Path(directory)
    if not base.is_dir():
        return None
    finals: list[Path] = []
    partials: list[Path] = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return None
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        name = entry.name
        if not name.startswith(prefix):
            continue
        if name.endswith(".ytdl") or _INTERMEDIATE_RE.search(name):
            continue
        if not name.lower().endswith(_MEDIA_SUFFIXES):
            continue
        if name.endswith(".part"):
            partials.append(entry)
        else:
            finals.append(entry)
    pool = finals or partials
    if not pool:
        return None
    try:
        return str(max(pool, key=lambda path: path.stat().st_mtime))
    except OSError:
        return str(pool[0])


@dataclass
class CheckResult:
    status: str  # live | offline | error
    live: bool = False
    title: str | None = None
    channel_name: str | None = None
    video_id: str | None = None
    url: str | None = None
    message: str | None = None
    live_status: str | None = None
    live_started_at: float | None = None  # Unix time the stream went live, if known
    formats: list[dict[str, Any]] = field(default_factory=list, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "live": self.live,
            "title": self.title,
            "channel_name": self.channel_name,
            "video_id": self.video_id,
            "url": self.url,
            "message": self.message,
        }


@dataclass
class ActiveRecording:
    recording_id: int
    channel_id: int
    platform: str
    channel_name: str
    title: str
    url: str
    log_path: Path
    started_at: str
    started_epoch: float
    started_monotonic: float
    output_dir: str
    file_prefix: str
    process: "Process | None" = None
    task: asyncio.Task | None = None
    log_handle: Any = None
    log_bytes: int = 0
    log_limit_bytes: int = 0
    log_truncated: bool = False
    filepath: str | None = None
    filename: str | None = None
    size_bytes: int | None = None
    stop_requested: bool = False
    finalized: bool = False
    refreshing: bool = False
    stop_task: asyncio.Task | None = None
    chat: ChatRecorder | None = None
    chat_start_ms: int | None = None
    live_from_start: bool = False
    video_id: str | None = None
    ended_epoch: float | None = None
    output_tail: deque[str] = field(default_factory=lambda: deque(maxlen=200))


class Monitor:
    """Polls channels and supervises one yt-dlp process per recording.

    Enabled channels are checked for as long as the app runs, so live ones can be
    watched. The ``monitor_enabled`` setting (auto-recording in the UI) only
    decides whether they are also recorded.
    """

    def __init__(
        self,
        db: Database,
        settings: SettingsService,
        config: AppConfig,
        tools: ToolService,
    ):
        self._db = db
        self._settings = settings
        self._config = config
        self._tools = tools

        self._task: asyncio.Task | None = None
        self._files_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        # Created in start() so constructing a Monitor never binds to an event
        # loop (important for tests and for Python 3.9/3.10 compatibility).
        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._check_gate: asyncio.Semaphore | None = None
        self._shutting_down = False

        self._active: dict[int, ActiveRecording] = {}
        self._active_by_channel: dict[int, int] = {}
        self._channel_locks: dict[int, asyncio.Lock] = {}
        self._fail_cooldown: dict[int, float] = {}
        self._quick_retries: dict[int, int] = {}
        # Streams (by video ID) whose recording the user stopped, per channel.
        self._left_alone: dict[int, str] = {}

        self._last_run_at: str | None = None
        self._next_run_at: str | None = None
        self._last_result: dict[str, Any] | None = None

    # ------------------------------------------------------------------ state
    @property
    def loop_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def active_count(self) -> int:
        return len(self._active)

    @property
    def state(self) -> str:
        if self._shutting_down:
            return "stopped"
        return "running" if self.loop_running else "stopped"

    @property
    def recording_enabled(self) -> bool:
        return bool(self._settings.typed()["monitor_enabled"])

    def is_left_alone(self, channel_id: int) -> bool:
        """True if the user stopped recording this channel's current stream."""
        return channel_id in self._left_alone

    def active_recording_ids(self) -> set[int]:
        return set(self._active)

    def is_recording(self, channel_id: int) -> bool:
        return channel_id in self._active_by_channel

    def active_for_channel(self, channel_id: int) -> dict[str, Any] | None:
        recording_id = self._active_by_channel.get(channel_id)
        if recording_id is None:
            return None
        active = self._active.get(recording_id)
        return self._serialize_active(active) if active else None

    def active_recordings(self) -> list[dict[str, Any]]:
        return [
            self._serialize_active(active)
            for active in sorted(self._active.values(), key=lambda item: item.started_epoch)
        ]

    def _serialize_active(self, active: ActiveRecording) -> dict[str, Any]:
        # In-memory only: this runs on every page render and status request,
        # so it must never touch the (possibly network) recordings directory.
        # refresh_active_files() keeps filepath/size_bytes current.
        resolved = active.filepath
        size = active.size_bytes
        display_name = active.filename
        if display_name and display_name.endswith(".part"):
            display_name = display_name[:-5]
        return {
            "recording_id": active.recording_id,
            "channel_id": active.channel_id,
            "platform": active.platform,
            "channel_name": active.channel_name,
            "title": active.title,
            "url": active.url,
            "filename": display_name,
            "filepath": resolved,
            "started_at": active.started_at,
            "elapsed_seconds": int(time.monotonic() - active.started_monotonic),
            "size_bytes": size,
            "size_human": human_size(size),
            "stop_requested": active.stop_requested,
            "finalizing": active.finalized,
            "chat_messages": active.chat.count if active.chat else None,
        }

    def status(self) -> dict[str, Any]:
        cfg = self._settings.typed()
        return {
            "state": self.state,
            "recording_enabled": bool(cfg["monitor_enabled"]),
            "enabled": bool(cfg["monitor_enabled"]),  # former name
            "loop_running": self.loop_running,
            "active_count": self.active_count,
            "active": self.active_recordings(),
            "last_run_at": self._last_run_at,
            "next_check_at": self._next_run_at,
            "check_interval": cfg["check_interval"],
            "last_result": self._last_result,
        }

    # --------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self.loop_running:
            return
        self._shutting_down = False
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._check_gate = asyncio.Semaphore(4)
        self._task = asyncio.create_task(self._loop(), name="streammonitor-loop")
        if self._files_task is None or self._files_task.done():
            self._files_task = asyncio.create_task(
                self._files_loop(), name="streammonitor-files"
            )
        if not self._active:
            # Listed now, so files of recordings started from here on are left alone.
            self._background(self._recover_chats(unfinished_chats(self._config.chat_dir)))
        logger.info("Monitor loop started")

    async def shutdown(self) -> None:
        self._shutting_down = True
        if self._stop_event is not None:
            self._stop_event.set()
        if self._wake_event is not None:
            self._wake_event.set()
        if self._task:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
        if self._files_task is not None:
            self._files_task.cancel()
            self._files_task = None
        for task in list(self._bg_tasks):
            if not task.done() and not task.get_name().startswith("recording-"):
                task.cancel()
        await self._stop_all_recordings(reason="Application shutting down")
        logger.info("Monitor stopped")

    def wake(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    def record_again(self, channel_id: int) -> None:
        """Forget that the user stopped recording this channel's stream."""
        self._left_alone.pop(channel_id, None)

    def set_recording(self, enabled: bool) -> None:
        """Turn auto-recording on or off. Recordings in progress carry on."""
        self._settings.update({"monitor_enabled": enabled})
        self.recording_switched(enabled)

    def recording_switched(self, enabled: bool) -> None:
        """Act on a change of the auto-recording setting."""
        self._db.add_event(
            "info", "monitor", f"Auto-recording turned {'on' if enabled else 'off'}"
        )
        if enabled:
            self._left_alone.clear()
            self.wake()  # record what is live right away

    # ------------------------------------------------------------------- loop
    async def _loop(self) -> None:
        stop_event = self._stop_event
        assert stop_event is not None
        while not stop_event.is_set():
            try:
                cfg = self._settings.typed()
                self._last_run_at = utcnow_iso()
                channels = self._db.list_channels(enabled_only=True)
                to_check = [
                    channel
                    for channel in channels
                    if channel["id"] not in self._active_by_channel
                ]
                if to_check:
                    await asyncio.gather(
                        *(self._check_with_gate(channel) for channel in to_check),
                        return_exceptions=True,
                    )
                self._last_result = {
                    "checked_at": self._last_run_at,
                    "channels": len(to_check),
                }
                interval = max(15, int(cfg["check_interval"]))
                self._next_run_at = (utcnow() + timedelta(seconds=interval)).isoformat(
                    timespec="seconds"
                )
                await self._wait(interval)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - loop must survive unexpected errors
                logger.exception("Unexpected monitor loop error")
                await self._wait(15.0)
        self._next_run_at = None

    # ------------------------------------------------------- active file info
    async def _files_loop(self) -> None:
        stop_event = self._stop_event
        assert stop_event is not None
        while not stop_event.is_set():
            # Each probe runs in its own task, so one stalled share access
            # cannot hold up the others (or this loop).
            for active in self._refreshable():
                self._background(self._refresh_one(active))
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=ACTIVE_REFRESH_INTERVAL)
            except asyncio.TimeoutError:
                pass

    def _refreshable(self) -> list[ActiveRecording]:
        return [
            active
            for active in list(self._active.values())
            if not active.finalized and not active.refreshing
        ]

    async def refresh_active_files(self) -> None:
        """Re-read the path and size of every active recording (off the event loop)."""
        pending = self._refreshable()
        if pending:
            await asyncio.gather(
                *(self._refresh_one(active) for active in pending), return_exceptions=True
            )

    async def _refresh_one(self, active: ActiveRecording) -> None:
        active.refreshing = True
        try:
            resolved, size = await asyncio.to_thread(
                probe_active_output, active.output_dir, active.file_prefix, active.filepath
            )
        except Exception:  # noqa: BLE001 - status display must not fail
            logger.debug("Could not read active recording file", exc_info=True)
            return
        finally:
            active.refreshing = False
        if active.finalized:
            # _finalize owns the path from here on.
            return
        active.size_bytes = size
        if resolved and resolved != active.filepath:
            active.filepath = resolved
            active.filename = os.path.basename(resolved)
            try:
                self._db.update_recording(
                    active.recording_id, filepath=resolved, filename=active.filename
                )
            except Exception:  # noqa: BLE001 - status display must not fail
                logger.debug("Could not persist active recording path", exc_info=True)

    async def _wait(self, timeout: float) -> None:
        wake_event = self._wake_event
        if wake_event is None:
            await asyncio.sleep(timeout)
            return
        try:
            await asyncio.wait_for(wake_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            wake_event.clear()

    # ------------------------------------------------------------------ checks
    def _lock_for(self, channel_id: int) -> asyncio.Lock:
        lock = self._channel_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_locks[channel_id] = lock
        return lock

    async def _check_with_gate(
        self, channel: dict[str, Any], *, allow_record: bool = True
    ) -> CheckResult | None:
        """Run a check while respecting the shared, process-wide concurrency cap."""
        gate = self._check_gate
        if gate is None:
            return await self.check_channel(channel, allow_record=allow_record)
        async with gate:
            return await self.check_channel(channel, allow_record=allow_record)

    async def check_channel(
        self, channel: dict[str, Any], *, allow_record: bool = True
    ) -> CheckResult | None:
        """Check one channel and persist the result. Serialized per channel."""
        if self._shutting_down:
            return None
        async with self._lock_for(int(channel["id"])):
            result = await self._perform_check(channel)
            self._apply_result(channel, result)
            if result.live and allow_record and not self._shutting_down:
                await self._maybe_record(channel, result)
            return result

    async def look_up(self, channel: dict[str, Any]) -> CheckResult:
        """Find a channel's live stream without recording it or changing its status."""
        return await self._perform_check(channel)

    def chat_of_channel(self, channel_id: int) -> ChatRecorder | None:
        """The chat being recorded for a channel, if any."""
        active = self._active.get(self._active_by_channel.get(channel_id, -1))
        if active is None or active.finalized or active.stop_requested:
            return None
        return active.chat

    async def check_channel_now(self, channel_id: int) -> dict[str, Any] | None:
        channel = self._db.get_channel(channel_id)
        if channel is None:
            return None
        if channel_id in self._active_by_channel:
            active = self.active_for_channel(channel_id)
            return {
                "status": "recording",
                "live": True,
                "message": "This channel is already being recorded.",
                "active": active,
            }
        result = await self._check_with_gate(channel, allow_record=True)
        return result.as_dict() if result else None

    def schedule_check_all(self) -> int:
        if not self.loop_running:
            return 0
        channels = self._db.list_channels(enabled_only=True)
        self._background(self._run_check_all(channels))
        return len(channels)

    def schedule_channel_check(self, channel_id: int) -> None:
        """Queue a check for a newly added or re-enabled channel."""
        if not self.loop_running:
            return

        async def runner() -> None:
            channel = self._db.get_channel(channel_id)
            if channel is not None and channel.get("enabled"):
                await self._check_with_gate(channel, allow_record=True)

        self._background(runner())

    async def _run_check_all(self, channels: list[dict[str, Any]]) -> None:
        await asyncio.gather(
            *(self._check_with_gate(channel) for channel in channels), return_exceptions=True
        )

    def _background(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _perform_check(self, channel: dict[str, Any]) -> CheckResult:
        cfg = self._settings.typed()
        platform = channel["platform"]
        check_url = channel["url"]

        if platform == "rumble" and not is_direct_rumble_video(check_url):
            page_url = rumble_live_page_url(check_url)
            if not page_url:
                return CheckResult(status="offline", message="No usable Rumble URL.")
            html, error, status = await self._fetch_rumble_page(page_url, cfg)
            if error and status in _RUMBLE_NOT_FOUND:
                alternate = rumble_alternate_channel(channel["identifier"])
                alt_page = rumble_live_page_url(alternate.url) if alternate else None
                if alternate and alt_page:
                    alt_html, alt_error, _ = await self._fetch_rumble_page(alt_page, cfg)
                    if not alt_error:
                        self._switch_rumble_channel(channel, alternate)
                        html, error = alt_html, None
            if error:
                return CheckResult(status="error", message=error)
            embed_url = extract_rumble_embed_url(html or "")
            if not embed_url:
                return CheckResult(
                    status="offline",
                    message="No live stream found on the Rumble channel page.",
                )
            check_url = embed_url

        command = build_check_args(cfg, platform, check_url)
        logger.debug("Checking %s: %s", channel["identifier"], mask_credentials(" ".join(command)))
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return CheckResult(
                status="error",
                message=f"yt-dlp was not found at {cfg['ytdlp_path']}. Check Settings.",
            )
        except OSError as exc:
            return CheckResult(status="error", message=f"Could not start yt-dlp: {exc}")

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=int(cfg["check_timeout"])
            )
        except asyncio.TimeoutError:
            # The check process is NOT started in its own session, so never use
            # a process-group signal here; kill only the child itself.
            if process.returncode is None:
                process.kill()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
            return CheckResult(
                status="error",
                message=f"Live check timed out after {cfg['check_timeout']} seconds.",
            )

        stderr_text = stderr.decode("utf-8", errors="replace")
        if process.returncode == 0:
            try:
                metadata = parse_metadata(stdout.decode("utf-8", errors="replace"))
            except (ValueError, json.JSONDecodeError) as exc:
                return CheckResult(status="error", message=f"Could not parse yt-dlp output: {exc}")
            if not metadata["is_live"]:
                return CheckResult(
                    status="offline",
                    live=False,
                    message=f"Not live ({metadata.get('live_status') or 'offline'}).",
                )
            return CheckResult(
                status="live",
                live=True,
                title=metadata["title"],
                channel_name=metadata["channel_name"],
                video_id=metadata["video_id"],
                url=metadata["webpage_url"] or check_url,
                live_status=metadata.get("live_status"),
                live_started_at=metadata.get("live_started_at"),
                formats=metadata["formats"],
            )

        kind = classify_failure(stderr_text)
        detail = short_error(stderr_text)
        if kind == "offline":
            return CheckResult(status="offline", message=detail or "Not currently live.")
        if kind == "impersonate":
            return CheckResult(
                status="error",
                message=(
                    "Impersonation failed. Confirm curl-cffi is installed and the target "
                    f"'{cfg['impersonate_target']}' is available. {detail}"
                ).strip(),
            )
        if kind == "js_runtime":
            return CheckResult(
                status="error",
                message=(
                    "yt-dlp could not use a JavaScript runtime. Check the Deno path in "
                    f"Settings. {detail}"
                ).strip(),
            )
        if kind == "signin":
            return CheckResult(
                status="error",
                message=(
                    "The platform requested a sign-in or bot check. Add a cookies file in "
                    f"Settings. {detail}"
                ).strip(),
            )
        return CheckResult(
            status="error",
            message=detail or f"yt-dlp exited with code {process.returncode}.",
        )

    def _switch_rumble_channel(
        self, channel: dict[str, Any], alternate: NormalizedChannel
    ) -> None:
        """Persist the working /c/ or /user/ form of a Rumble channel."""
        old_identifier = channel["identifier"]
        try:
            self._db.update_channel(
                int(channel["id"]), identifier=alternate.identifier, url=alternate.url
            )
        except Exception:  # noqa: BLE001 - e.g. the other form is already a separate row
            logger.warning(
                "Rumble %s not found; %s works but could not be saved",
                old_identifier,
                alternate.identifier,
                exc_info=True,
            )
            return
        channel["identifier"] = alternate.identifier
        channel["url"] = alternate.url
        self._db.add_event(
            "info",
            "channel",
            f"Rumble: {old_identifier} does not exist; switched to {alternate.identifier}",
            int(channel["id"]),
        )
        logger.info("Rumble channel %s switched to %s", old_identifier, alternate.identifier)

    @staticmethod
    def _rumble_error(status: int, html: str) -> str | None:
        if status in _RUMBLE_NOT_FOUND:
            return f"Rumble channel not found (HTTP {status}). Check the channel name."
        if status >= 400:
            return f"Rumble returned HTTP {status}."
        if not html or "<title>404" in html.lower():
            return "Rumble channel page not found."
        return None

    @staticmethod
    def _fetch_rumble_with_curl(url: str, cfg: dict[str, Any]) -> tuple[int, str]:
        """Rumble rejects plain TLS fingerprints; use curl-cffi impersonation."""
        from curl_cffi import requests as curl_requests

        target = (cfg.get("impersonate_target") or "chrome").split(":", 1)[0] or "chrome"
        kwargs: dict[str, Any] = {
            "impersonate": target,
            "timeout": 30,
            "allow_redirects": True,
        }
        proxy = (cfg.get("proxy") or "").strip()
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        response = curl_requests.get(url, **kwargs)
        return response.status_code, response.text

    async def _fetch_rumble_page(
        self, url: str, cfg: dict[str, Any]
    ) -> tuple[str | None, str | None, int | None]:
        """Return ``(html, error, http_status)`` for a Rumble page."""
        browser_error: str | None = None
        try:
            status, html = await asyncio.wait_for(
                asyncio.to_thread(self._fetch_rumble_with_curl, url, cfg),
                timeout=45,
            )
            error = self._rumble_error(status, html)
            if error is None:
                return html, None, status
            if status in _RUMBLE_NOT_FOUND:
                # A definite "does not exist"; the plain-HTTP fallback would only
                # be blocked (403) and hide the real reason.
                return None, error, status
            browser_error = error
        except Exception as exc:  # noqa: BLE001 - fall back to httpx below
            browser_error = f"browser fetch failed: {exc}"
            logger.debug("Rumble curl_cffi fetch failed: %s", exc)

        headers = {
            "User-Agent": _CHROME_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        kwargs: dict[str, Any] = {}
        if cfg.get("proxy"):
            kwargs["proxy"] = cfg["proxy"]
        try:
            async with httpx.AsyncClient(
                headers=headers,
                follow_redirects=True,
                timeout=httpx.Timeout(30.0, connect=15.0),
                **kwargs,
            ) as client:
                response = await client.get(url)
        except httpx.HTTPError as exc:
            return None, f"{browser_error}; fallback fetch failed: {exc}", None
        error = self._rumble_error(response.status_code, response.text)
        if error:
            message = f"{error} ({browser_error})" if browser_error else error
            return None, message, response.status_code
        return response.text, None, response.status_code

    def _apply_result(self, channel: dict[str, Any], result: CheckResult) -> None:
        channel_id = int(channel["id"])
        previous = channel.get("last_status") or "unknown"
        channel_name = result.channel_name or channel.get("name") or channel["identifier"]
        label = platform_label(channel["platform"])

        if result.live:
            self._db.set_channel_status(
                channel_id, "live", title=result.title, live=True
            )
            if previous != "live":
                self._db.add_event(
                    "info",
                    "channel",
                    f"{label}: {channel_name} is live — {result.title}",
                    channel_id,
                )
        elif result.status == "offline":
            # The stream ended; the next one starts with a clean slate.
            self._reset_fail_state(channel_id)
            self._left_alone.pop(channel_id, None)
            self._db.set_channel_status(
                channel_id, "offline", error=result.message
            )
            if previous == "live":
                self._db.add_event(
                    "info", "channel", f"{label}: {channel_name} went offline", channel_id
                )
        else:
            self._db.set_channel_status(channel_id, "error", error=result.message)
            if previous != "error":
                self._db.add_event(
                    "warning",
                    "channel",
                    f"{label}: {channel_name} check failed — {result.message}",
                    channel_id,
                )

    # --------------------------------------------------------------- recording
    async def _maybe_record(self, channel: dict[str, Any], result: CheckResult) -> None:
        if not self.recording_enabled or not self.loop_running or self._shutting_down:
            return
        channel_id = int(channel["id"])
        if channel_id in self._active_by_channel:
            return
        if channel_id in self._left_alone:
            if self._left_alone[channel_id] == (result.video_id or ""):
                return
            del self._left_alone[channel_id]  # a new stream
        cooldown_until = self._fail_cooldown.get(channel_id, 0)
        if time.monotonic() < cooldown_until:
            return
        if self._db.active_recording_for_channel(channel_id):
            return
        await self._start_recording(channel, result)

    async def _start_recording(self, channel: dict[str, Any], result: CheckResult) -> None:
        cfg = self._settings.typed()
        platform = channel["platform"]
        channel_id = int(channel["id"])
        channel_name = (
            result.channel_name or channel.get("name") or channel.get("identifier") or "Unknown"
        )
        title = result.title or "Untitled stream"
        started_local = datetime.now()
        started_at = utcnow_iso()

        if platform == "youtube" and result.video_id:
            record_url = f"https://www.youtube.com/watch?v={result.video_id}"
        else:
            record_url = result.url or channel["url"]

        output_dir = str(self._config.recordings_dir)
        file_prefix = filename_prefix(platform, channel_name, started_local)
        output_template = build_output_template(
            output_dir,
            cfg["filename_template"],
            platform,
            channel_name,
            started_local,
        )
        command = build_record_args(
            cfg, platform, record_url, output_template, live_started_at=result.live_started_at
        )
        lfs_note = None
        if platform == "youtube":
            _, lfs_note = youtube_live_from_start_decision(cfg, result.live_started_at)

        try:
            versions = await asyncio.to_thread(self._tools.all_versions)
            ytdlp_version = next(
                (
                    tool.get("version")
                    for tool in versions.get("tools", [])
                    if tool.get("key") == "ytdlp"
                ),
                None,
            )
        except Exception:  # noqa: BLE001 - version is informational only
            ytdlp_version = None

        recording = self._db.create_recording(
            channel_id=channel_id,
            platform=platform,
            channel_name=channel_name,
            title=title,
            video_id=result.video_id,
            url=record_url,
            log_path="",
            ytdlp_version=ytdlp_version,
        )
        recording_id = int(recording["id"])
        log_path = self._config.recording_log_dir / f"{recording_id}.log"
        self._db.update_recording(recording_id, log_path=str(log_path))

        log_handle = None
        try:
            log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
            log_handle.write(
                f"# Recording {recording_id} — {channel_name} — {title}\n"
                f"# Started: {started_at}\n"
                f"# Command: {mask_credentials(' '.join(command))}\n"
                + (f"# {lfs_note}\n" if lfs_note else "")
                + "\n"
            )
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except FileNotFoundError:
            message = f"yt-dlp was not found at {cfg['ytdlp_path']}. Check Settings."
            self._fail(recording_id, channel_id, message, log_handle)
            return
        except OSError as exc:
            self._fail(recording_id, channel_id, f"Could not start yt-dlp: {exc}", log_handle)
            return

        active = ActiveRecording(
            recording_id=recording_id,
            channel_id=channel_id,
            platform=platform,
            channel_name=channel_name,
            title=title,
            url=record_url,
            log_path=log_path,
            started_at=started_at,
            started_epoch=time.time(),
            started_monotonic=time.monotonic(),
            output_dir=output_dir,
            file_prefix=file_prefix,
            process=process,
            log_handle=log_handle,
            log_limit_bytes=int(cfg["recording_log_max_mb"]) * 1024 * 1024,
            video_id=result.video_id,
        )
        self._active[recording_id] = active
        self._active_by_channel[channel_id] = recording_id
        active.task = asyncio.create_task(self._consume(active), name=f"recording-{recording_id}")
        self._active_tasks_add(active.task)
        if cfg["record_chat"]:
            live_from_start = platform == "youtube" and "--live-from-start" in command
            self._start_chat(
                active,
                result.video_id,
                cfg,
                # Such a video starts when the stream did, not when we did.
                video_started_at=result.live_started_at if live_from_start else None,
            )
        self._db.add_event(
            "info",
            "recording",
            f"{platform_label(platform)}: recording started for {channel_name} — {title}",
            channel_id,
        )
        logger.info("[%s] Recording started: %s — %s", recording_id, channel_name, title)

    # -------------------------------------------------------------------- chat
    def _start_chat(
        self,
        active: ActiveRecording,
        video_id: str | None,
        cfg: dict[str, Any],
        video_started_at: float | None = None,
    ) -> None:
        """Record chat beside the video. Problems here never stop the recording."""

        def note(text: str, warn: bool) -> None:
            self._write_log_line(active, f"# {text}")
            if warn:
                self._db.add_event(
                    "warning",
                    "recording",
                    f"{platform_label(active.platform)}: {active.channel_name} — {text}",
                    active.channel_id,
                )

        try:
            active.chat = ChatRecorder(
                active.recording_id,
                active.platform,
                active.url,
                video_id,
                cfg,
                self._config.chat_dir,
                note,
            )
            if active.platform in {"twitch", "kick"}:
                # yt-dlp may report a player URL; the channel's own URL names the chat.
                channel = self._db.get_channel(active.channel_id)
                if channel:
                    active.chat.url = channel["url"]
            active.chat.start()
        except Exception:  # noqa: BLE001 - chat is optional
            logger.exception("[%s] Could not start recording chat", active.recording_id)
            active.chat = None
            return
        if video_started_at:
            active.live_from_start = True
            self._set_chat_start(active, int(video_started_at * 1000))
        self._background(self._watch_media_start(active))

    def _set_chat_start(self, active: ActiveRecording, start_ms: int) -> None:
        active.chat_start_ms = start_ms
        self._db.update_recording(active.recording_id, chat_start_ms=start_ms)

    async def _watch_media_start(self, active: ActiveRecording) -> None:
        """Note when the first video data arrives; that is time 0 for chat.

        With live-from-start the video begins long before it arrives, so its own
        timestamp is used instead.
        """
        deadline = time.monotonic() + MEDIA_START_TIMEOUT
        while not active.finalized and time.monotonic() < deadline:
            if active.live_from_start:
                first = await asyncio.to_thread(
                    youtube_first_segment_ms, active.output_dir, active.file_prefix
                )
                if first is not None:
                    self._set_chat_start(active, first)
                    return
                await asyncio.sleep(MEDIA_START_POLL)
                continue
            asked = time.time()
            if await asyncio.to_thread(media_has_data, active.output_dir, active.file_prefix):
                self._set_chat_start(active, int(asked * 1000))
                return
            await asyncio.sleep(MEDIA_START_POLL)

    async def _chat_zero(
        self, active: ActiveRecording, filepath: str | None, cfg: dict[str, Any]
    ) -> int:
        """Unix time (ms) of the video's first frame.

        The video is longer than the time spent recording it by exactly the
        part that was already buffered when recording began.
        """
        arrived = active.chat_start_ms or int(active.started_epoch * 1000)
        if active.live_from_start:
            return arrived
        lead = VIDEO_LEAD_DEFAULT
        length = await probe_duration(filepath, cfg) if filepath else None
        if length and active.ended_epoch and active.chat_start_ms:
            measured = length - (active.ended_epoch - arrived / 1000)
            # Outside this range something else happened, such as lost segments.
            if 0 <= measured <= VIDEO_LEAD_MAX:
                lead = measured
        return arrived - int(lead * 1000)

    async def _finish_chat(
        self, active: ActiveRecording, filepath: str | None, cfg: dict[str, Any]
    ) -> None:
        chat, active.chat = active.chat, None
        if chat is None:
            return
        try:
            await chat.stop()
            start_ms = await self._chat_zero(active, filepath, cfg)
            path, count = await asyncio.to_thread(
                finish_chat,
                chat.path,
                self._config.captions_dir,
                filepath,
                start_ms,
                active.platform,
            )
            if path:
                self._db.update_recording(
                    active.recording_id,
                    chat_path=path,
                    chat_count=count,
                    chat_start_ms=start_ms,
                )
            self._write_log_line(active, f"# Chat: {count} message(s) saved")
        except Exception:  # noqa: BLE001 - never lose the recording over chat
            logger.exception("[%s] Could not save chat", active.recording_id)

    async def _recover_chats(self, unfinished: list[Path]) -> None:
        """Finish chat files left behind when the app was killed."""
        if not unfinished:
            return
        try:
            recovered = await asyncio.to_thread(
                recover_chats,
                unfinished,
                self._config.captions_dir,
                self._db.get_recording,
                self._db.update_recording,
            )
        except Exception:  # noqa: BLE001 - housekeeping
            logger.exception("Could not recover unfinished chat files")
            return
        if recovered:
            logger.info("Recovered chat of %s interrupted recording(s)", recovered)

    def _fail(
        self,
        recording_id: int,
        channel_id: int,
        message: str,
        log_handle,
    ) -> None:
        if log_handle:
            try:
                log_handle.write(f"ERROR: {message}\n")
                log_handle.close()
            except OSError:
                pass
        self._db.finish_recording(
            recording_id, status="failed", exit_code=None, error=message
        )
        self._db.set_channel_status(channel_id, "error", error=message)
        self._db.add_event("error", "recording", message, channel_id)
        logger.error("Recording %s failed to start: %s", recording_id, message)
        self._set_fail_cooldown(channel_id, ran_seconds=0.0)

    def _reset_fail_state(self, channel_id: int) -> None:
        self._fail_cooldown.pop(channel_id, None)
        self._quick_retries.pop(channel_id, None)

    def _set_fail_cooldown(self, channel_id: int, ran_seconds: float) -> None:
        """Hold off re-recording a channel after a failed recording.

        A failure right after start-up is retried quickly a couple of times;
        anything else waits for the ``retry_cooldown`` setting. Live checks do
        not clear this; the channel going offline or a successful recording does.
        """
        used = self._quick_retries.get(channel_id, 0)
        if ran_seconds < QUICK_RETRY_WINDOW and used < QUICK_RETRY_LIMIT:
            attempt = used + 1
            self._quick_retries[channel_id] = attempt
            self._fail_cooldown[channel_id] = time.monotonic() + QUICK_RETRY_DELAY
            message = (
                f"Recording failed at start-up; retrying in {QUICK_RETRY_DELAY:g} s "
                f"(attempt {attempt} of {QUICK_RETRY_LIMIT})."
            )
            logger.info("Channel %s: %s", channel_id, message)
            self._db.add_event("info", "recording", message, channel_id)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            # Fire just after the cooldown expires so _maybe_record lets it through.
            loop.call_later(QUICK_RETRY_DELAY + 1.0, self._quick_retry_check, channel_id)
            return
        self._fail_cooldown[channel_id] = time.monotonic() + int(
            self._settings.typed()["retry_cooldown"]
        )

    def _quick_retry_check(self, channel_id: int) -> None:
        if self._shutting_down or channel_id in self._active_by_channel:
            return
        self.schedule_channel_check(channel_id)

    def _active_tasks_add(self, task: asyncio.Task) -> None:
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _consume(self, active: ActiveRecording) -> None:
        exit_code: int | None = None
        error: str | None = None
        try:
            exit_code = await self._read_output(active)
        except asyncio.CancelledError:
            active.stop_requested = True
            raise
        except Exception as exc:  # noqa: BLE001 - always finalize
            logger.exception("Recording reader crashed")
            error = str(exc)
        finally:
            if not active.finalized:
                await self._finalize(active, exit_code, error)

    async def _read_output(self, active: ActiveRecording) -> int:
        process = active.process
        assert process is not None and process.stdout is not None
        while True:
            raw = await process.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            self._handle_output_line(active, line)
        exit_code = await process.wait()
        if active.ended_epoch is None:
            active.ended_epoch = time.time()
        return exit_code

    @staticmethod
    def _write_log_line(active: ActiveRecording, line: str) -> None:
        """Append to the recording log, stopping once it reaches the size cap."""
        if not active.log_handle or active.log_truncated:
            return
        text = line + "\n"
        size = len(text.encode("utf-8", errors="replace"))
        try:
            if active.log_limit_bytes and active.log_bytes + size > active.log_limit_bytes:
                active.log_handle.write(
                    "# Log truncated: size limit reached; further output suppressed\n"
                )
                active.log_truncated = True
                return
            active.log_handle.write(text)
            active.log_bytes += size
        except OSError:
            pass

    def _handle_output_line(self, active: ActiveRecording, line: str) -> None:
        active.output_tail.append(line)
        self._write_log_line(active, line)
        candidate = extract_output_path(line)
        if candidate and candidate != active.filepath:
            active.filepath = candidate
            active.filename = os.path.basename(candidate)
            try:
                self._db.update_recording(
                    active.recording_id,
                    filepath=candidate,
                    filename=active.filename,
                )
            except Exception:  # noqa: BLE001 - DB hiccups should not kill a recording
                logger.exception("Could not update recording path")

    async def _finalize(
        self, active: ActiveRecording, exit_code: int | None, read_error: str | None
    ) -> None:
        if active.finalized:
            return
        active.finalized = True
        cfg = self._settings.typed()
        if active.chat is not None:
            active.chat.request_stop()

        # All file access below runs in a worker thread: the recordings
        # directory may be a network share that is slow while it is busy.
        try:
            filepath = await asyncio.to_thread(
                resolve_final_output, active.output_dir, active.file_prefix, active.filepath
            )
        except Exception:  # noqa: BLE001 - never lose the recording over this
            logger.exception("Could not locate the output of recording %s", active.recording_id)
            filepath = active.filepath
        if filepath:
            # Live HLS is recorded by ffmpeg as MPEG-TS. yt-dlp never remuxes
            # YouTube's merged video+audio live download, so do it here.
            try:
                filepath, note = await ensure_playable(filepath, cfg)
            except Exception:  # noqa: BLE001 - never lose the recording over this
                logger.exception("Could not check/remux %s", filepath)
                note = None
            if note and active.log_handle:
                try:
                    active.log_handle.write(f"\n# {note}\n")
                except OSError:
                    pass
        filename = os.path.basename(filepath) if filepath else active.filename
        size = await asyncio.to_thread(_file_size, filepath) if filepath else None
        complete = (
            await asyncio.to_thread(_is_complete_output, filepath, size)
            if filepath and size
            else False
        )

        await self._finish_chat(active, filepath, cfg)

        if self._shutting_down:
            status = "interrupted"
        elif active.stop_requested:
            status = "stopped"
        elif exit_code == 0 and not read_error:
            status = "completed"
        elif not read_error and complete:
            # yt-dlp often exits non-zero at the end of a live stream (for
            # example "Did not get any data blocks") after it has already
            # merged a complete file. Treat that as a finished recording.
            status = "completed"
            warning = short_error("\n".join(active.output_tail))
            if active.log_handle:
                try:
                    active.log_handle.write(
                        f"\n# Note: yt-dlp exited with code {exit_code} but produced a "
                        f"complete file{': ' + warning if warning else ''}\n"
                    )
                except OSError:
                    pass
        else:
            status = "failed"

        error = read_error
        if status == "interrupted":
            error = "Application stopped while this recording was active."
        elif status == "failed" and not error:
            error = short_error("\n".join(active.output_tail)) or (
                f"yt-dlp exited with code {exit_code}"
            )
        if status == "completed":
            error = None

        self._db.finish_recording(
            active.recording_id,
            status=status,
            exit_code=exit_code,
            error=error,
            filename=filename,
            filepath=filepath,
            size_bytes=size,
        )

        if status in {"completed", "stopped"}:
            self._reset_fail_state(active.channel_id)
            if status == "completed":
                self._db.set_channel_status(active.channel_id, "offline")
            # After "stopped" the stream is probably still live; the next check tells.
            level = "info"
            message = (
                f"{platform_label(active.platform)}: recording stopped for "
                f"{active.channel_name} ({human_size(size)})"
                if status == "stopped"
                else f"{platform_label(active.platform)}: recording finished for "
                f"{active.channel_name} ({human_size(size)})"
            )
        else:
            self._db.set_channel_status(active.channel_id, "error", error=error)
            level = "error" if status == "failed" else "warning"
            message = (
                f"{platform_label(active.platform)}: recording {status} for "
                f"{active.channel_name} — {error}"
            )
            if status == "failed":
                self._set_fail_cooldown(
                    active.channel_id,
                    ran_seconds=time.monotonic() - active.started_monotonic,
                )
        self._db.add_event(level, "recording", message, active.channel_id)
        logger.info(
            "Recording %s %s (exit=%s, size=%s)",
            active.recording_id,
            status,
            exit_code,
            human_size(size),
        )

        if active.log_handle:
            try:
                active.log_handle.write(f"\n# Finished: {status} (exit={exit_code})\n")
                active.log_handle.close()
            except OSError:
                pass
        self._active.pop(active.recording_id, None)
        if self._active_by_channel.get(active.channel_id) == active.recording_id:
            self._active_by_channel.pop(active.channel_id, None)

    # -------------------------------------------------------------- stop paths
    @staticmethod
    def _signal(process: "Process", sig: int, *, group: bool = True) -> None:
        """Signal yt-dlp, or (``group=True``) yt-dlp and every child it started."""
        if process.returncode is not None:
            return
        if not group:
            try:
                process.send_signal(sig)
            except (ProcessLookupError, OSError):
                pass
            return
        try:
            os.killpg(os.getpgid(process.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.send_signal(sig)
            except (ProcessLookupError, OSError):
                pass

    def _kill(self, process: "Process") -> None:
        self._signal(process, signal.SIGKILL)

    def _interrupt(self, process: "Process") -> None:
        # Interrupt yt-dlp only. For live HLS it then asks its ffmpeg child to
        # quit ("q"), so ffmpeg flushes the file and yt-dlp can run its own
        # post-processing; _kill still takes down the whole group if needed.
        self._signal(process, signal.SIGINT, group=False)

    def _stop_timeout(self) -> float:
        try:
            return float(self._settings.typed()["stop_timeout"])
        except (KeyError, TypeError, ValueError):
            return STOP_TIMEOUT

    async def stop_recording(
        self, recording_id: int, timeout: float | None = None
    ) -> bool:
        """Stop a recording and wait until it has been finalized.

        yt-dlp is interrupted so it can flush the file and run its own
        post-processing (which can take many minutes for large files on network
        storage). Only if it is still running after ``timeout`` seconds (default:
        the ``stop_timeout`` setting) is it killed. A file that is already being
        checked/remuxed by the app is always allowed to finish.
        """
        active = self._active.get(recording_id)
        if active is None:
            return False
        if timeout is None:
            timeout = self._stop_timeout()
        if not active.stop_requested:
            active.stop_requested = True
            self._left_alone[active.channel_id] = active.video_id or ""
            active.ended_epoch = active.ended_epoch or time.time()
            if active.chat is not None:
                active.chat.request_stop()
            if active.process is not None:
                self._interrupt(active.process)
        task = active.task
        if task is None:
            return True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            pass
        if not active.finalized:
            logger.warning(
                "[%s] Recording did not finish post-processing within %gs; killing it",
                recording_id,
                timeout,
            )
            if active.process is not None:
                self._kill(active.process)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=KILL_SETTLE_TIMEOUT)
                return True
            except asyncio.TimeoutError:
                pass
        if active.finalized:
            # yt-dlp is gone and the file is being checked/remuxed; let it finish.
            await asyncio.shield(task)
            return True
        task.cancel()
        await self._finalize(active, None, "Recording did not stop cleanly")
        return True

    async def stop_channel_recording(
        self, channel_id: int, timeout: float | None = None
    ) -> bool:
        recording_id = self._active_by_channel.get(channel_id)
        if recording_id is None:
            return False
        return await self.stop_recording(recording_id, timeout=timeout)

    def request_stop(self, recording_id: int) -> bool:
        """Start stopping a recording without waiting for it to be finalized."""
        active = self._active.get(recording_id)
        if active is None:
            return False
        if active.stop_task is None or active.stop_task.done():
            active.stop_task = asyncio.create_task(
                self._stop_in_background(recording_id), name=f"stop-{recording_id}"
            )
            self._active_tasks_add(active.stop_task)
        return True

    def request_stop_channel(self, channel_id: int) -> bool:
        recording_id = self._active_by_channel.get(channel_id)
        if recording_id is None:
            return False
        return self.request_stop(recording_id)

    async def _stop_in_background(self, recording_id: int) -> None:
        try:
            await self.stop_recording(recording_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - background task, just log
            logger.exception("[%s] Stopping the recording failed", recording_id)

    async def _stop_all_recordings(self, reason: str) -> None:
        active_list = list(self._active.values())
        if not active_list:
            return
        logger.info("Stopping %s active recording(s): %s", len(active_list), reason)
        for active in active_list:
            active.stop_requested = True
            active.ended_epoch = active.ended_epoch or time.time()
            if active.chat is not None:
                active.chat.request_stop()
            if active.process is not None:
                self._interrupt(active.process)
        tasks = [active.task for active in active_list if active.task is not None]
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.shield(asyncio.gather(*tasks, return_exceptions=True)),
                    timeout=SHUTDOWN_STOP_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning("Recordings did not stop in time; killing them")
                for active in active_list:
                    if active.process is not None:
                        self._kill(active.process)
                for active in active_list:
                    if not active.finalized:
                        await self._finalize(
                            active,
                            active.process.returncode if active.process else None,
                            "Recording did not stop cleanly",
                        )
                # Tasks already finalizing (remuxing) get a short grace period
                # instead of being cancelled halfway through.
                finishing = [
                    active.task
                    for active in active_list
                    if active.task and not active.task.done()
                ]
                if finishing:
                    await asyncio.wait(finishing, timeout=15)
                for active in active_list:
                    if active.task and not active.task.done():
                        active.task.cancel()

    def forget_channel(self, channel_id: int) -> None:
        self._channel_locks.pop(channel_id, None)
        self._left_alone.pop(channel_id, None)
        self._reset_fail_state(channel_id)
