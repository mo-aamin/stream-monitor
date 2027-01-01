"""JSON API used by the web UI."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from ..database import DuplicateChannelError
from ..services.chat import read_chat
from ..services.live import LiveError
from ..services.platforms import (
    ChannelValidationError,
    normalize_channel,
    platform_label,
)
from ..utils import clamp_int, human_size, tail_text

router = APIRouter(prefix="/api")

_STOPPING_MESSAGE = "Stopping — the recording will finish post-processing in the background."
# Deleting a recording that is still active waits (blocking the request) for it
# to stop; keep that bounded rather than using the long stop_timeout setting.
_DELETE_STOP_TIMEOUT = 120.0

# Statuses whose output file is finalized and can be played in the browser.
PLAYABLE_STATUSES = frozenset({"completed", "stopped"})

# Limits for chat requests (milliseconds).
_MAX_CHAT_MS = 60 * 24 * 60 * 60 * 1000
_MAX_CHAT_WINDOW_MS = 10 * 60 * 1000
_MAX_CHAT_OFFSET_MS = 10 * 60 * 1000

# MIME types for the in-browser player. Anything not listed is served as a
# generic binary; the player shows a "can't be played" message for it.
_VIDEO_MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ts": "video/mp2t",
    ".flv": "video/x-flv",
}


class RecordingFileResponse(FileResponse):
    """FileResponse tuned for multi-gigabyte files on network (SMB/NAS) storage.

    Starlette's FileResponse already answers HTTP Range requests with 206, so the
    browser only fetches the byte ranges it plays or seeks to. Reads run in a
    worker thread; a larger chunk means fewer round trips to the network share.
    """

    chunk_size = 1024 * 1024


def _delete_if_exists(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def _delete_video(ctx, filepath: str) -> str:
    """Blocking: delete a recording's video.

    Returns ``deleted``, ``missing`` or ``outside`` (not in the recordings folder,
    so never touched). Raises OSError if it is there but can't be deleted.
    """
    folder = Path(ctx.config.recordings_dir).resolve()
    path = Path(filepath).resolve()
    if not path.is_relative_to(folder):
        return "outside"
    if not folder.is_dir():
        # A disconnected share must not look like an already deleted video.
        raise OSError(f"the recordings folder {folder} is not available")
    return "deleted" if _delete_if_exists(path) else "missing"


def _ctx(request: Request):
    return request.app.state.ctx


async def _json(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - malformed body
        raise HTTPException(400, "Request body must be valid JSON.") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Request body must be a JSON object.")
    return payload


def _clean_name(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:100] if text else None


# --------------------------------------------------------------------- status
@router.get("/status")
async def status(request: Request):
    ctx = _ctx(request)
    stats = ctx.db.dashboard_stats()
    stats["recordings_bytes_human"] = human_size(stats["recordings_bytes"])
    return {"ok": True, "monitor": ctx.monitor.status(), "stats": stats}


# -------------------------------------------------------------------- channels
@router.get("/channels")
async def list_channels(request: Request):
    ctx = _ctx(request)
    channels = ctx.db.list_channels()
    active = {item["channel_id"]: item for item in ctx.monitor.active_recordings()}
    for channel in channels:
        channel["active"] = active.get(channel["id"])
    return {"ok": True, "channels": channels}


@router.post("/channels", status_code=201)
async def add_channel(request: Request):
    ctx = _ctx(request)
    data = await _json(request)
    try:
        normalized = normalize_channel(
            str(data.get("platform") or ""), str(data.get("identifier") or "")
        )
    except ChannelValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        channel = ctx.db.add_channel(
            normalized.platform,
            normalized.identifier,
            normalized.url,
            name=_clean_name(data.get("name")),
        )
    except DuplicateChannelError:
        raise HTTPException(409, "That channel is already in the list.") from None
    ctx.db.add_event(
        "info",
        "channel",
        f"Channel added: {platform_label(channel['platform'])} — {channel['identifier']}",
        channel["id"],
    )
    ctx.monitor.schedule_channel_check(channel["id"])
    return {"ok": True, "channel": channel, "message": "Channel added — live check queued."}


@router.post("/channels/bulk", status_code=201)
async def bulk_add_channels(request: Request):
    ctx = _ctx(request)
    data = await _json(request)
    platform = str(data.get("platform") or "")
    lines = str(data.get("lines") or "")
    name = _clean_name(data.get("name"))
    entries = [line.strip() for line in lines.splitlines() if line.strip()]
    if not entries:
        raise HTTPException(400, "Paste at least one channel, one per line.")
    if len(entries) > 200:
        raise HTTPException(400, "Please import at most 200 channels at once.")
    added: list[dict] = []
    skipped: list[str] = []
    errors: list[dict] = []
    for entry in entries:
        if len(added) >= 200:
            break
        try:
            normalized = normalize_channel(platform, entry)
            channel = ctx.db.add_channel(
                normalized.platform, normalized.identifier, normalized.url, name=name
            )
        except ChannelValidationError as exc:
            errors.append({"line": entry, "error": str(exc)})
            continue
        except DuplicateChannelError:
            skipped.append(entry)
            continue
        added.append(channel)
    if added:
        # One bounded check-all is safer than spawning one process per row.
        ctx.monitor.schedule_check_all()
        ctx.db.add_event(
            "info",
            "channel",
            f"Bulk import: added {len(added)} {platform_label(platform)} channel(s)",
        )
    return {
        "ok": True,
        "added": len(added),
        "skipped": len(skipped),
        "errors": errors[:20],
        "message": f"Added {len(added)} channel(s); {len(skipped)} duplicate(s), {len(errors)} invalid.",
    }


@router.post("/channels/{channel_id}/toggle")
async def toggle_channel(request: Request, channel_id: int):
    ctx = _ctx(request)
    channel = ctx.db.get_channel(channel_id)
    if channel is None:
        raise HTTPException(404, "Channel not found.")
    enabled = not bool(channel["enabled"])
    ctx.db.update_channel(channel_id, enabled=1 if enabled else 0)
    ctx.db.add_event(
        "info",
        "channel",
        f"Channel {('enabled' if enabled else 'disabled')}: {channel['identifier']}",
        channel_id,
    )
    if enabled:
        ctx.monitor.record_again(channel_id)
        ctx.monitor.schedule_channel_check(channel_id)
    return {"ok": True, "enabled": enabled}


@router.delete("/channels/{channel_id}")
async def delete_channel(request: Request, channel_id: int):
    ctx = _ctx(request)
    channel = ctx.db.get_channel(channel_id)
    if channel is None:
        raise HTTPException(404, "Channel not found.")
    # Do not wait: the recording finishes post-processing in the background
    # (bounded by the stop_timeout setting), even though its channel is gone.
    stopping = ctx.monitor.request_stop_channel(channel_id)
    ctx.db.delete_channel(channel_id)
    ctx.monitor.forget_channel(channel_id)
    ctx.db.add_event(
        "info",
        "channel",
        f"Channel removed: {platform_label(channel['platform'])} — {channel['identifier']}",
        channel_id,
    )
    message = "Channel removed."
    if stopping:
        message += " Its recording will finish post-processing in the background."
    return {"ok": True, "message": message}


@router.post("/channels/{channel_id}/check")
async def check_channel(request: Request, channel_id: int):
    ctx = _ctx(request)
    result = await ctx.monitor.check_channel_now(channel_id)
    if result is None:
        raise HTTPException(404, "Channel not found or monitor is shutting down.")
    return {"ok": True, **result}


# ------------------------------------------------------------------ watch live
def _live_error(exc: LiveError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


@router.post("/channels/{channel_id}/live")
async def watch_channel(request: Request, channel_id: int):
    """Open a player for a channel's live stream. Never records anything."""
    ctx = _ctx(request)
    channel = ctx.db.get_channel(channel_id)
    if channel is None:
        raise HTTPException(404, "Channel not found.")
    try:
        return {"ok": True, **await ctx.live.open(channel)}
    except LiveError as exc:
        raise _live_error(exc) from None


@router.post("/live/{viewer}/close")
async def close_live(request: Request, viewer: str):
    _ctx(request).live.close(viewer)
    return {"ok": True}


@router.get("/live/{viewer}/chat")
async def live_chat(request: Request, viewer: str, cursor: str | None = None):
    try:
        return {"ok": True, **_ctx(request).live.chat(viewer, cursor)}
    except LiveError as exc:
        raise _live_error(exc) from None


@router.get("/live/{viewer}/{name}.m3u8")
async def live_playlist(request: Request, viewer: str, name: str):
    live = _ctx(request).live
    try:
        text = live.master(viewer) if name == "master" else await live.playlist(viewer, name)
    except LiveError as exc:
        raise _live_error(exc) from None
    return Response(
        text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"}
    )


@router.get("/live/{viewer}/s/{name}")
async def live_segment(request: Request, viewer: str, name: str):
    try:
        status, headers, body = await _ctx(request).live.segment(
            viewer, name, request.headers.get("range")
        )
    except LiveError as exc:
        raise _live_error(exc) from None
    return StreamingResponse(body, status, {**headers, "Cache-Control": "no-store"})


@router.post("/channels/{channel_id}/stop")
async def stop_channel_recording(request: Request, channel_id: int):
    ctx = _ctx(request)
    if not ctx.monitor.request_stop_channel(channel_id):
        raise HTTPException(404, "This channel is not recording.")
    return {"ok": True, "message": _STOPPING_MESSAGE}


# --------------------------------------------------------------------- monitor
# Channels are always checked. These only switch auto-recording.
@router.post("/monitor/pause")
async def pause_monitor(request: Request):
    ctx = _ctx(request)
    ctx.monitor.set_recording(False)
    return {"ok": True, "monitor": ctx.monitor.status()}


@router.post("/monitor/resume")
async def resume_monitor(request: Request):
    ctx = _ctx(request)
    ctx.monitor.set_recording(True)
    return {"ok": True, "monitor": ctx.monitor.status()}


@router.post("/monitor/toggle")
async def toggle_monitor(request: Request):
    ctx = _ctx(request)
    ctx.monitor.set_recording(not ctx.monitor.recording_enabled)
    return {"ok": True, "monitor": ctx.monitor.status()}


@router.post("/monitor/check-all")
async def check_all(request: Request):
    ctx = _ctx(request)
    count = ctx.monitor.schedule_check_all()
    if not ctx.monitor.loop_running:
        message = "Channel checks are not running. Restart the app to start them."
    elif count == 0:
        message = "No enabled channels to check."
    else:
        message = f"Checking {count} channel(s) now."
    return {"ok": True, "queued": count, "message": message}


# ----------------------------------------------------------------------- tools
@router.get("/tools/versions")
async def tool_versions(request: Request):
    ctx = _ctx(request)
    force = request.query_params.get("refresh") in {"1", "true", "yes"}
    payload = await asyncio.to_thread(ctx.tools.all_versions, force)
    return payload


@router.post("/tools/test")
async def test_tool(request: Request):
    ctx = _ctx(request)
    data = await _json(request)
    tool = str(data.get("tool") or "")
    path = data.get("path")
    result = await asyncio.to_thread(
        ctx.tools.test_tool, tool, None if path is None else str(path)
    )
    return {"ok": bool(result.get("ok")), "result": result}


@router.get("/tools/impersonate-targets")
async def impersonate_targets(request: Request):
    ctx = _ctx(request)
    result = await asyncio.to_thread(ctx.tools.impersonate_targets)
    return result


# -------------------------------------------------------------------- settings
@router.get("/settings")
async def get_settings(request: Request):
    ctx = _ctx(request)
    return {
        "ok": True,
        "settings": ctx.settings.typed(),
        "raw": ctx.settings.raw(),
    }


@router.post("/settings")
async def save_settings(request: Request):
    ctx = _ctx(request)
    data = await _json(request)
    values = data.get("values") if isinstance(data.get("values"), dict) else data
    was_recording = ctx.monitor.recording_enabled
    try:
        saved = ctx.settings.update(values)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if ctx.monitor.recording_enabled != was_recording:
        ctx.monitor.recording_switched(not was_recording)
    ctx.tools.clear_cache()
    ctx.monitor.wake()
    ctx.db.add_event(
        "info",
        "settings",
        f"Settings updated ({len(saved)} value(s)): {', '.join(sorted(saved))}",
    )
    return {"ok": True, "saved": sorted(saved), "settings": ctx.settings.typed()}


# ------------------------------------------------------------------ recordings
@router.get("/recordings/{recording_id}/log")
async def recording_log(request: Request, recording_id: int):
    ctx = _ctx(request)
    recording = ctx.db.get_recording(recording_id)
    if recording is None:
        raise HTTPException(404, "Recording not found.")
    log_path = recording.get("log_path")
    if not log_path:
        raise HTTPException(404, "This recording has no log file.")
    path = Path(log_path).resolve()
    log_dir = ctx.config.recording_log_dir.resolve()
    if not path.is_relative_to(log_dir) or not path.is_file():
        raise HTTPException(404, "Recording log file not found.")
    return {
        "ok": True,
        "log": tail_text(path, 250_000),
        "recording": recording,
    }


@router.api_route("/recordings/{recording_id}/video", methods=["GET", "HEAD"])
def recording_video(request: Request, recording_id: int):
    # A plain (sync) handler runs in the thread pool, so slow stat() calls on a
    # network share never block the event loop.
    ctx = _ctx(request)
    recording = ctx.db.get_recording(recording_id)
    if recording is None:
        raise HTTPException(404, "Recording not found.")
    if recording["status"] not in PLAYABLE_STATUSES or not recording.get("filepath"):
        raise HTTPException(409, "Only completed or stopped recordings can be played.")
    file_path = Path(recording["filepath"]).resolve()
    recordings_dir = Path(ctx.config.recordings_dir).resolve()
    if not file_path.is_relative_to(recordings_dir):
        raise HTTPException(400, "Refusing to serve a file outside the recordings directory.")
    if file_path.suffix.lower() == ".part" or not file_path.is_file():
        raise HTTPException(404, "Recording file not found.")
    return RecordingFileResponse(
        file_path,
        media_type=_VIDEO_MEDIA_TYPES.get(file_path.suffix.lower(), "application/octet-stream"),
        filename=recording.get("filename") or file_path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, max-age=3600"},
    )


def _chat_file(ctx, recording: dict) -> Path | None:
    """Blocking: the recording's chat file, if it is in a folder the app manages."""
    if not recording.get("chat_path"):
        return None
    path = Path(recording["chat_path"]).resolve()
    for folder in (ctx.config.captions_dir, ctx.config.chat_dir):
        if path.is_relative_to(Path(folder).resolve()):
            return path
    return None


@router.get("/recordings/{recording_id}/chat")
def recording_chat(request: Request, recording_id: int):
    """Chat messages between two points in the video (milliseconds)."""
    ctx = _ctx(request)
    recording = ctx.db.get_recording(recording_id)
    if recording is None:
        raise HTTPException(404, "Recording not found.")
    path = _chat_file(ctx, recording)
    if path is None or not path.is_file():
        raise HTTPException(404, "This recording has no chat.")
    params = request.query_params
    first = clamp_int(params.get("from"), -_MAX_CHAT_MS, _MAX_CHAT_MS, 0)
    last = clamp_int(params.get("to"), first, first + _MAX_CHAT_WINDOW_MS, first + 60_000)
    context = clamp_int(params.get("context"), 0, 200, 0)
    try:
        result = read_chat(
            path, int(recording.get("chat_start_ms") or 0), first, last, context=context
        )
    except (OSError, ValueError, KeyError):
        raise HTTPException(500, "The chat file could not be read.") from None
    return {
        "ok": True,
        "count": recording.get("chat_count"),
        "offset_ms": recording.get("chat_offset_ms") or 0,
        **result,
    }


@router.post("/recordings/{recording_id}/chat-offset")
async def set_chat_offset(request: Request, recording_id: int):
    """Save the timing correction made in the player."""
    ctx = _ctx(request)
    data = await _json(request)
    value = data.get("offset_ms")
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > _MAX_CHAT_OFFSET_MS:
        raise HTTPException(400, "offset_ms must be a whole number within 10 minutes.")
    if not ctx.db.update_recording(recording_id, chat_offset_ms=value):
        raise HTTPException(404, "Recording not found.")
    return {"ok": True, "offset_ms": value}


@router.post("/recordings/{recording_id}/stop")
async def stop_recording(request: Request, recording_id: int):
    ctx = _ctx(request)
    if not ctx.monitor.request_stop(recording_id):
        raise HTTPException(404, "Recording is not active.")
    return {"ok": True, "message": _STOPPING_MESSAGE}


@router.delete("/recordings/{recording_id}")
async def delete_recording(request: Request, recording_id: int):
    """Delete a recording's video, captions, log and entry."""
    ctx = _ctx(request)
    recording = ctx.db.get_recording(recording_id)
    if recording is None:
        raise HTTPException(404, "Recording not found.")
    if recording["status"] == "recording":
        await ctx.monitor.stop_recording(recording_id, timeout=_DELETE_STOP_TIMEOUT)
        # Stopping settles the final file names (and writes the chat file).
        recording = ctx.db.get_recording(recording_id) or recording

    # Everything goes together: video, captions, then the entry. If a file can't
    # be deleted the entry stays, so it can be seen and tried again. File access
    # can be slow on a busy share, so it stays off the event loop.
    video = "missing"
    what = "video"
    try:
        if recording.get("filepath"):
            video = await asyncio.to_thread(_delete_video, ctx, recording["filepath"])
        what = "captions"
        captions = await asyncio.to_thread(_chat_file, ctx, recording)
        captions_deleted = captions is not None and await asyncio.to_thread(
            _delete_if_exists, captions
        )
    except OSError as exc:
        reason = exc.strerror or str(exc)
        name = recording.get("filename") or recording_id
        ctx.db.add_event(
            "error",
            "recording",
            f"Could not delete the {what} of {name}: {reason}",
            recording.get("channel_id"),
        )
        raise HTTPException(
            500, f"Could not delete the {what}: {reason}. The entry was kept so you can try again."
        ) from None

    # Keep the logs directory from growing forever when entries are removed.
    log_path = recording.get("log_path")
    if log_path:
        candidate = Path(log_path).resolve()
        log_dir = ctx.config.recording_log_dir.resolve()
        if candidate.is_relative_to(log_dir):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass

    ctx.db.delete_recording(recording_id)
    ctx.db.add_event(
        "info",
        "recording",
        f"Recording deleted: {recording.get('filename') or recording_id}",
        recording.get("channel_id"),
    )
    message = "Recording deleted."
    if video == "outside":
        message = (
            "Entry deleted. Its video is outside the recordings folder and was left alone: "
            f"{recording['filepath']}"
        )
    return {
        "ok": True,
        "video_deleted": video == "deleted",
        "captions_deleted": captions_deleted,
        "file_left": video == "outside",
        "message": message,
    }


# ---------------------------------------------------------------------- events
@router.get("/events")
async def list_events(request: Request):
    ctx = _ctx(request)
    try:
        limit = max(1, min(500, int(request.query_params.get("limit", "100"))))
    except ValueError:
        limit = 100
    level = request.query_params.get("level") or None
    if level not in {None, "info", "warning", "error"}:
        level = None
    return {"ok": True, "events": ctx.db.list_events(limit=limit, level=level)}
