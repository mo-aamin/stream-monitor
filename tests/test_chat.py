from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import time

from app.database import Database
from app.services import chat
from app.services.chat import (
    ChatRecorder,
    ChatUnavailable,
    captions_path,
    finish_chat,
    media_has_data,
    parse_kick_event,
    parse_rumble_event,
    parse_twitch_line,
    parse_youtube_line,
    read_chat,
    recover_chats,
    unfinished_chats,
)

START = 1_798_755_000_000


# -------------------------------------------------------------------- formats
def test_twitch_message_with_emotes():
    line = (
        "@badge-info=;color=#C5F6F3;display-name=Some\\sOne;emotes=25:3-7,9-13;id=abc;"
        "tmi-sent-ts=1798754944814 :someone!someone@someone.tmi.twitch.tv PRIVMSG #chan "
        ":😀 a Kappa"
    )
    # Positions count characters, not bytes: "😀 a Kappa" has Kappa at 4-8.
    line = line.replace("25:3-7,9-13", "25:4-8")
    message_id, message = parse_twitch_line(line)
    assert message_id == "abc"
    assert message["t"] == 1798754944814
    assert message["u"] == "Some One"
    assert message["c"] == "#c5f6f3"
    assert message["m"][0] == "😀 a "
    assert message["m"][1]["e"] == "Kappa"
    assert message["m"][1]["i"].startswith("https://static-cdn.jtvnw.net/emoticons/v2/25/")


def test_twitch_action_bits_and_sub_notice():
    _, action = parse_twitch_line(
        "@tmi-sent-ts=5 :bob!b@b PRIVMSG #c :\x01ACTION waves\x01"
    )
    assert action["m"] == ["waves"] and action["u"] == "bob"
    _, bits = parse_twitch_line("@bits=1500;tmi-sent-ts=5 :bob!b@b PRIVMSG #c :hi: there")
    assert (bits["k"], bits["a"], bits["m"]) == ("paid", "1,500 bits", ["hi: there"])
    _, sub = parse_twitch_line(
        "@login=bob;system-msg=bob\\ssubscribed\\:\\s3;tmi-sent-ts=5 "
        ":tmi.twitch.tv USERNOTICE #c :nice"
    )
    assert sub["k"] == "notice" and sub["m"] == ["bob subscribed; 3 — nice"]


def test_twitch_ignores_other_lines():
    for line in ("PING :tmi.twitch.tv", ":tmi.twitch.tv 001 x :Welcome", "", "@a=b"):
        assert parse_twitch_line(line) is None


def test_kick_message():
    data = {
        "id": "k1",
        "content": "hey [emote:1730789:emojiKing]!",
        "created_at": "2026-12-31T22:13:50+00:00",
        "sender": {"username": "Bob", "identity": {"color": "#E9113C", "badges": []}},
    }
    event = {"event": "App\\Events\\ChatMessageEvent", "data": json.dumps(data)}
    sent = 1798755230000
    message_id, message = parse_kick_event(event, arrived_ms=sent + 700)
    assert message_id == "k1"
    assert message["t"] == sent + 700  # whole seconds only, so arrival is better
    assert message["m"] == [
        "hey ",
        {"e": "emojiKing", "i": "https://files.kick.com/emotes/1730789/fullsize"},
        "!",
    ]
    # An old message keeps the time it says.
    assert parse_kick_event(event, arrived_ms=sent + 60_000)[1]["t"] == sent
    assert parse_kick_event({"event": "App\\Events\\UserBannedEvent", "data": "{}"}) is None


def test_kick_credentials():
    pusher = {"provider": "pusher", "credentials": {"app_key": "34bf7a", "cluster": "us2"}}
    other = {"provider": "centrifugo", "credentials": {"url": "wss://x"}}
    find = chat.find_pusher_credentials
    assert find({"data": {"connections": [other, pusher]}}) == ("34bf7a", "us2")
    assert find({"data": {"connections": [other]}}) is None
    assert find({}) is None
    pusher["credentials"]["cluster"] = "evil.test/x?"
    assert find({"data": {"connections": [pusher]}}) is None


def test_rumble_messages():
    payload = {
        "type": "messages",
        "data": {
            "messages": [
                {"id": "1", "time": "2026-12-31T22:09:34+00:00", "user_id": "7",
                 "channel_id": 9, "text": "hi :r+usa: :nope:", "type": "regular"},
                {"id": "2", "time": "2026-12-31T22:09:35+00:00", "user_id": "7",
                 "text": "take this", "rant": {"price_cents": 500}},
                {"id": "3", "time": "2026-12-31T22:09:36+00:00", "user_id": "7", "text": "",
                 "gift_purchase_notification": {"total_gifts": 10}},
            ],
            "users": [{"id": "7", "username": "Bob", "color": "#e00000"}],
            "channels": [{"id": "9", "username": "BobTV"}],
        },
    }
    image = "https://hugh.cdn.rumble.cloud/video/usa.png"
    first, rant, gift = [m for _, m in parse_rumble_event(payload, {"r+usa": image})]
    assert first["u"] == "BobTV" and first["c"] == "#e00000"
    assert first["m"] == ["hi ", {"e": ":r+usa:", "i": image}, " :nope:"]
    assert (rant["k"], rant["a"], rant["u"]) == ("paid", "$5.00", "Bob")
    assert gift["k"] == "notice" and gift["m"] == ["gifted 10 subscriptions"]
    assert list(parse_rumble_event({"type": "pin_message", "data": {}})) == []


def test_rumble_chat_id():
    assert chat.rumble_chat_id("v7capuk", "") == 443918684
    assert chat.rumble_chat_id(None, "https://rumble.com/embed/v7capuk/") == 443918684
    assert chat.rumble_chat_id(None, "https://rumble.com/c/name") is None


def _youtube(renderer_name, **renderer):
    action = {"addChatItemAction": {"item": {renderer_name: renderer}}}
    return json.dumps({"replayChatItemAction": {"actions": [action]}, "isLive": True})


def test_youtube_messages():
    custom = {
        "emojiId": "UC/x", "isCustomEmoji": True, "shortcuts": [":wave:"],
        "image": {"thumbnails": [{"url": "https://yt3.ggpht.com/a=w24"}]},
    }
    line = _youtube(
        "liveChatTextMessageRenderer", id="y1", timestampUsec="1798754496549715",
        authorName={"simpleText": "@bob"},
        message={"runs": [{"text": "huh "}, {"emoji": {"emojiId": "😂"}}, {"emoji": custom}]},
    )
    [(message_id, message)] = parse_youtube_line(line)
    assert message_id == "y1" and message["t"] == 1798754496549
    assert message["m"] == ["huh 😂", {"e": ":wave:", "i": "https://yt3.ggpht.com/a=w24"}]

    [(_, paid)] = parse_youtube_line(_youtube(
        "liveChatPaidMessageRenderer", id="y2", timestampUsec="1", authorName={"simpleText": "@b"},
        purchaseAmountText={"simpleText": "$10.00"},
    ))
    assert paid["k"] == "paid" and paid["a"] == "$10.00" and paid["m"] == []
    assert list(parse_youtube_line(_youtube("liveChatViewerEngagementMessageRenderer"))) == []
    removal = {"replayChatItemAction": {"actions": [{"removeChatItemAction": {}}]}}
    assert list(parse_youtube_line(json.dumps(removal))) == []


def test_emote_images_only_from_known_hosts():
    for url in (
        "http://files.kick.com/x", "https://evil.test/x", "https://xfiles.kick.com/x",
        "https://ggpht.com.evil.test/x", "javascript:alert(1)", None,
    ):
        assert chat.emote("name", url) == "name"


def test_channel_names_from_urls():
    assert chat.twitch_login("https://www.twitch.tv/XQC") == "xqc"
    assert chat.twitch_login("https://www.twitch.tv/videos/123") is None
    assert chat.kick_slug("https://kick.com/some-one") == "some-one"
    assert chat.kick_slug("https://kick.com/video/abc") is None


# ------------------------------------------------------------------- recorder
def _recorder(tmp_path, notes=None, platform="twitch", **cfg):
    return ChatRecorder(
        5, platform, "https://www.twitch.tv/x", None, cfg, tmp_path / "chat",
        None if notes is None else lambda text, warn: notes.append((text, warn)),
    )


def _message(offset, text="hi"):
    return {"t": START + offset, "u": "bob", "m": [text]}


def test_recorder_reconnects_and_drops_duplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "RECONNECT_MIN", 0.001)
    monkeypatch.setattr(chat, "RECONNECT_MAX", 0.001)
    notes = []
    recorder = _recorder(tmp_path, notes)
    calls = 0

    async def collect():
        nonlocal calls
        calls += 1
        recorder.add("a", _message(0))
        if calls < 3:
            raise ConnectionError("proxy http://me:secret@host failed")
        recorder.add("b", _message(1))
        await asyncio.sleep(60)

    recorder._twitch = collect

    async def run():
        recorder.start()
        while recorder.count < 2:
            await asyncio.sleep(0.005)
        await recorder.stop()

    asyncio.run(asyncio.wait_for(run(), 5))
    assert len(recorder.path.read_text().splitlines()) == 2
    assert not any("secret" in text for text, _ in notes)


def test_recorder_warns_once_and_stops_when_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "RECONNECT_MIN", 0.001)
    notes = []
    recorder = _recorder(tmp_path, notes)
    calls = 0

    async def collect():
        nonlocal calls
        calls += 1
        raise ConnectionError("down") if calls < 6 else ChatUnavailable("none here.")

    recorder._twitch = collect

    async def run():
        recorder.start()
        await asyncio.wait_for(asyncio.shield(recorder._task), 5)
        await recorder.stop()

    asyncio.run(run())
    assert [text for text, warn in notes if warn] == [
        "Chat could not be recorded so far, still trying: down",
        "Chat is not being recorded: none here.",
    ]
    assert not recorder.path.exists()


def _fake_ytdlp(tmp_path, body):
    script = tmp_path / "yt-dlp"
    script.write_text(
        "#!/usr/bin/env python3\nimport sys, time\n"
        "base = sys.argv[sys.argv.index('-o') + 1].replace('.%(ext)s', '').replace('%%', '%')\n"
        "out = base + '.live_chat.json.part'\n" + body
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def test_youtube_chat_is_copied_while_it_grows(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "YOUTUBE_POLL_SECONDS", 0.05)
    lines = [
        _youtube("liveChatTextMessageRenderer", id=str(n), timestampUsec=str((START + n) * 1000),
                 authorName={"simpleText": "@b"}, message={"runs": [{"text": f"m{n}"}]})
        for n in range(3)
    ]
    path = _fake_ytdlp(
        tmp_path,
        f"lines = {lines!r}\nf = open(out, 'w')\n"
        "f.write(lines[0] + '\\n' + lines[1][:20]); f.flush(); time.sleep(0.3)\n"
        "f.write(lines[1][20:] + '\\n' + lines[2] + '\\n'); f.flush(); time.sleep(60)\n",
    )
    recorder = _recorder(tmp_path, platform="youtube", ytdlp_path=path)

    async def run():
        recorder.start()
        while recorder.count < 3:
            await asyncio.sleep(0.02)
        began = time.monotonic()
        await recorder.stop()
        assert time.monotonic() - began < 4

    asyncio.run(asyncio.wait_for(run(), 10))
    saved = [json.loads(line)["m"] for line in recorder.path.read_text().splitlines()]
    assert saved == [["m0"], ["m1"], ["m2"]]


def test_youtube_without_chat_gives_up(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "YOUTUBE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(chat, "RECONNECT_MIN", 0.001)
    notes = []
    recorder = _recorder(
        tmp_path, notes, platform="youtube", ytdlp_path=_fake_ytdlp(tmp_path, "print('no subs')\n")
    )

    async def run():
        recorder.start()
        await asyncio.wait_for(asyncio.shield(recorder._task), 10)

    asyncio.run(run())
    assert notes[-1] == ("Chat is not being recorded: this YouTube stream has no live chat.", True)


# --------------------------------------------------------- finishing, reading
def _raw(tmp_path, offsets, name="5"):
    folder = tmp_path / "data-chat"
    folder.mkdir(exist_ok=True)
    raw = folder / f"{name}.jsonl"
    raw.write_text("".join(json.dumps(_message(o, str(o))) + "\n" for o in offsets))
    return raw


def _finish(tmp_path, raw, video, start=START):
    return finish_chat(raw, tmp_path / "captions", str(video), start, "kick")


def test_finish_sorts_trims_and_moves_to_captions(tmp_path):
    video = tmp_path / "2026 - Twitch - x - Title 1.5.mp4"
    video.write_bytes(b"v")
    raw = _raw(tmp_path, [-500_000, -1000, 3000, 2000, 5000])
    with open(raw, "a") as handle:
        handle.write('{"t": 17987')  # cut off by a crash
    raw.with_suffix(".tmp").mkdir()
    path, count = _finish(tmp_path, raw, video)  # the folder is made when missing
    assert path == str(tmp_path / "captions" / "2026 - Twitch - x - Title 1.5.chat.jsonl")
    assert count == 4
    header, *lines = [json.loads(line) for line in open(path)]
    assert header == {"version": 1, "recording": 5, "platform": "kick", "start_ms": START}
    assert [line["t"] - START for line in lines] == [-1000, 2000, 3000, 5000]
    assert list(raw.parent.iterdir()) == []
    assert not list(tmp_path.glob("*.jsonl"))


def test_finish_without_video_or_messages_leaves_nothing(tmp_path):
    video = tmp_path / "v.mp4"
    assert _finish(tmp_path, _raw(tmp_path, [1]), video) == (None, 0)
    video.write_bytes(b"v")
    assert _finish(tmp_path, _raw(tmp_path, []), video) == (None, 0)
    assert _finish(tmp_path, tmp_path / "77.jsonl", video) == (None, 0)
    assert not list(tmp_path.rglob("*.jsonl*"))


def test_finish_never_overwrites_another_recordings_captions(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"v")
    first, _ = _finish(tmp_path, _raw(tmp_path, [1], "5"), video)
    second, _ = _finish(tmp_path, _raw(tmp_path, [2, 3], "6"), video)
    assert first.endswith("/captions/v.chat.jsonl")
    assert second.endswith("/captions/v (6).chat.jsonl")
    assert len(open(first).readlines()) == 2
    # Finishing the same recording again (after a crash) replaces its own file.
    assert _finish(tmp_path, _raw(tmp_path, [1, 2], "5"), video) == (first, 2)
    # A file that isn't one of ours is left alone too.
    (tmp_path / "captions" / "v.chat.jsonl").write_text("someone's notes")
    third, _ = _finish(tmp_path, _raw(tmp_path, [1], "7"), video)
    assert third.endswith("/captions/v (7).chat.jsonl")


def test_finish_keeps_chat_in_data_when_captions_cannot_be_written(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"v")
    captions = tmp_path / "captions"
    captions.mkdir()
    captions.chmod(0o500)
    try:
        path, count = _finish(tmp_path, _raw(tmp_path, [1, 2]), video)
        can_write_anyway = os.geteuid() == 0  # root ignores permissions
    finally:
        captions.chmod(0o700)
    if not can_write_anyway:
        assert path == str(tmp_path / "data-chat" / "5.chat.jsonl") and count == 2
        assert list(captions.iterdir()) == []


def test_finish_keeps_chat_in_data_when_the_recordings_folder_is_gone(tmp_path):
    gone = tmp_path / "unmounted"
    path, count = finish_chat(
        _raw(tmp_path, [1, 2]), gone / "captions", str(gone / "v.mp4"), START, "kick"
    )
    assert path == str(tmp_path / "data-chat" / "5.chat.jsonl") and count == 2
    assert not gone.exists()


def test_youtube_first_segment_time(tmp_path):
    def first():
        return chat.youtube_first_segment_ms(str(tmp_path), "v")

    stamp = b"xxSequence-Number: 0\r\nIngestion-Walltime-Us: 1798758277746720\r\n"
    assert first() is None
    (tmp_path / "v.f299.mp4.part").write_bytes(b"no stamp")
    (tmp_path / "v.f299.mp4.part-Frag61.part").write_bytes(stamp)  # not the first segment
    (tmp_path / "other.f140.mp4.part").write_bytes(stamp)
    assert first() is None
    (tmp_path / "v.f140.mp4.part").write_bytes(stamp)
    assert first() == 1798758277746
    assert chat.youtube_first_segment_ms(str(tmp_path / "gone"), "v") is None


def test_captions_path(tmp_path):
    assert captions_path(tmp_path, "/r/a.b.mp4", 1) == tmp_path / "a.b.chat.jsonl"
    assert captions_path(tmp_path, "/r/sub/a.mp4.part", 1) == tmp_path / "a.chat.jsonl"


def test_captions_folder_is_created_at_startup(ctx, config):
    assert (config.recordings_dir / "captions").is_dir()


def test_read_window_and_context(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "_BLOCK", 7)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"v")
    offsets = [n * 100 for n in range(-5, 500)]
    path, _ = _finish(tmp_path, _raw(tmp_path, offsets), video)

    def offsets_of(*args, **kwargs):
        result = read_chat(chat.Path(path), START, *args, **kwargs)
        return [message["o"] for message in result["messages"]], result["to"]

    assert offsets_of(20_000, 20_300) == ([20_000, 20_100, 20_200], 20_300)
    assert offsets_of(20_000, 20_100, context=3) == ([19_700, 19_800, 19_900, 20_000], 20_100)
    assert offsets_of(0, 100, context=50) == ([-500, -400, -300, -200, -100, 0], 100)
    assert offsets_of(0, 60_000, limit=2) == ([0, 100], 200)
    assert offsets_of(900_000, 960_000) == ([], 960_000)
    # Every window size covers everything exactly once.
    seen, position = [], -1000
    while position < 60_000:
        part, position = offsets_of(position, position + 730)
        seen += part
    assert seen == offsets


def test_recover_after_crash(tmp_path, ctx):
    recording = ctx.db.create_recording(
        channel_id=None, platform="kick", channel_name="x", title="t", video_id=None,
        url="u", log_path="",
    )
    video = ctx.config.recordings_dir / "v.mp4.part"
    video.write_bytes(b"v")
    ctx.db.update_recording(recording["id"], filepath=str(video), chat_start_ms=START)
    folder = ctx.config.chat_dir
    (folder / f"{recording['id']}.jsonl").write_text(json.dumps(_message(5)) + "\n")
    (folder / "999.jsonl").write_text(json.dumps(_message(5)) + "\n")
    (folder / "998.tmp").mkdir()
    (folder / "7.chat.jsonl").write_text("finished, stays\n")
    unfinished = unfinished_chats(folder)
    assert (
        recover_chats(
            unfinished, ctx.config.captions_dir, ctx.db.get_recording, ctx.db.update_recording
        )
        == 1
    )
    saved = ctx.db.get_recording(recording["id"])
    assert saved["chat_path"] == str(ctx.config.captions_dir / "v.chat.jsonl")
    assert saved["chat_count"] == 1
    assert [path.name for path in folder.iterdir()] == ["7.chat.jsonl"]


def test_media_has_data(tmp_path):
    prefix = "2026 - Kick - x - "
    assert media_has_data(str(tmp_path / "missing"), prefix) is False
    (tmp_path / f"{prefix}t.info.json").write_text("{}")
    (tmp_path / f"{prefix}t.mp4.part").write_bytes(b"")
    (tmp_path / "other.mp4.part").write_bytes(b"x")
    assert media_has_data(str(tmp_path), prefix) is False
    (tmp_path / f"{prefix}t.mp4.part").write_bytes(b"x")
    assert media_has_data(str(tmp_path), prefix) is True


# ------------------------------------------------------------ database and API
def test_old_database_gains_chat_columns(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE recordings (id INTEGER PRIMARY KEY, channel_id INTEGER, "
            "status TEXT, started_at TEXT, size_bytes INTEGER)"
        )
        conn.execute("INSERT INTO recordings (id, status, started_at) VALUES (1, 'stopped', 'x')")
    db = Database(path)
    db.init()
    db.init()  # safe to repeat
    row = db.get_recording(1)
    assert row["status"] == "stopped"
    assert row["chat_path"] is None and row["chat_offset_ms"] == 0


def _recording_with_chat(client):
    ctx = client.app.state.ctx
    video = ctx.config.recordings_dir / "v.mp4"
    video.write_bytes(b"v")
    recording = ctx.db.create_recording(
        channel_id=None, platform="kick", channel_name="x", title="t", video_id=None,
        url="u", log_path="",
    )
    raw = ctx.config.chat_dir / f"{recording['id']}.jsonl"
    raw.write_text("".join(json.dumps(_message(n * 1000)) + "\n" for n in range(10)))
    path, count = finish_chat(raw, ctx.config.captions_dir, str(video), START, "kick")
    ctx.db.finish_recording(recording["id"], status="stopped", filepath=str(video))
    ctx.db.update_recording(
        recording["id"], chat_path=path, chat_count=count, chat_start_ms=START
    )
    return recording["id"], video, chat.Path(path)


def test_chat_api(client):
    recording_id, _, _ = _recording_with_chat(client)
    base = f"/api/recordings/{recording_id}"
    body = client.get(f"{base}/chat?from=2000&to=4000&context=1").json()
    assert [message["o"] for message in body["messages"]] == [1000, 2000, 3000]
    assert body["count"] == 10 and body["offset_ms"] == 0

    assert client.post(f"{base}/chat-offset", json={"offset_ms": -2000}).status_code == 200
    assert client.get(f"{base}/chat?from=0&to=0").json()["offset_ms"] == -2000
    for bad in (True, "5", 1.5, 600_001, None):
        assert client.post(f"{base}/chat-offset", json={"offset_ms": bad}).status_code == 400
    assert client.post("/api/recordings/99/chat-offset", json={"offset_ms": 1}).status_code == 404
    assert client.get("/api/recordings/99/chat").status_code == 404
    assert client.get(f"{base}/chat?from=x&to=y").status_code == 200

    page = client.get("/recordings")
    assert 'data-chat="1"' in page.text
    assert "https://files.kick.com" in page.headers["content-security-policy"]


def test_chat_api_refuses_files_elsewhere(client, tmp_path):
    recording_id, video, _ = _recording_with_chat(client)
    ctx = client.app.state.ctx
    outside = tmp_path / "secret.jsonl"
    outside.write_text("{}\n")
    other_video = ctx.config.recordings_dir / "other.mp4"
    other_video.write_bytes(b"v")
    for path in (outside, other_video):
        ctx.db.update_recording(recording_id, chat_path=str(path))
        assert client.get(f"/api/recordings/{recording_id}/chat").status_code == 404
    assert client.delete(f"/api/recordings/{recording_id}").status_code == 200
    assert outside.exists() and other_video.exists() and not video.exists()


# ------------------------------------------------------------------- deleting
def _delete(client, recording_id):
    response = client.delete(f"/api/recordings/{recording_id}")
    exists = client.app.state.ctx.db.get_recording(recording_id) is not None
    return response, exists


def test_delete_removes_entry_video_and_captions(client):
    recording_id, video, captions = _recording_with_chat(client)
    neighbour = captions.with_name("other.chat.jsonl")
    neighbour.write_text("{}\n")
    response, entry_exists = _delete(client, recording_id)
    assert response.json()["video_deleted"] and response.json()["captions_deleted"]
    assert not entry_exists and not video.exists() and not captions.exists()
    assert neighbour.exists() and captions.parent.is_dir()


def test_delete_cannot_be_asked_to_keep_files(client):
    recording_id, video, captions = _recording_with_chat(client)
    client.delete(f"/api/recordings/{recording_id}?delete_file=0")
    assert not video.exists() and not captions.exists()


def test_delete_when_files_are_already_gone(client):
    recording_id, video, captions = _recording_with_chat(client)
    video.unlink()
    response, entry_exists = _delete(client, recording_id)
    assert response.status_code == 200 and not entry_exists and not captions.exists()

    recording_id, video, captions = _recording_with_chat(client)
    captions.unlink()
    response, entry_exists = _delete(client, recording_id)
    assert response.status_code == 200 and not entry_exists and not video.exists()

    failed = client.app.state.ctx.db.create_recording(
        channel_id=None, platform="kick", channel_name="x", title="t", video_id=None,
        url="u", log_path="",
    )
    client.app.state.ctx.db.finish_recording(failed["id"], status="failed")
    response, entry_exists = _delete(client, failed["id"])
    assert response.status_code == 200 and not entry_exists


def test_delete_also_removes_captions_kept_in_data(client):
    recording_id, _, captions = _recording_with_chat(client)
    ctx = client.app.state.ctx
    kept = ctx.config.chat_dir / f"{recording_id}.chat.jsonl"
    captions.rename(kept)
    ctx.db.update_recording(recording_id, chat_path=str(kept))
    assert client.get(f"/api/recordings/{recording_id}/chat").status_code == 200
    _delete(client, recording_id)
    assert not kept.exists()


def test_failed_delete_keeps_the_entry_and_can_be_repeated(client, monkeypatch):
    recording_id, video, captions = _recording_with_chat(client)
    unlink = chat.Path.unlink

    def refuse(blocked):
        def fake(self, *args, **kwargs):
            if self.name == blocked.name:
                raise PermissionError(13, "Permission denied")
            return unlink(self, *args, **kwargs)

        monkeypatch.setattr(chat.Path, "unlink", fake)

    refuse(video)
    response, entry_exists = _delete(client, recording_id)
    assert response.status_code == 500 and entry_exists
    assert "Could not delete the video: Permission denied" in response.json()["error"]
    assert video.exists() and captions.exists()

    refuse(captions)
    response, entry_exists = _delete(client, recording_id)
    assert response.status_code == 500 and entry_exists
    assert "Could not delete the captions" in response.json()["error"]
    events = client.get("/api/events?level=error").json()["events"]
    assert len(events) == 2

    monkeypatch.setattr(chat.Path, "unlink", unlink)
    response, entry_exists = _delete(client, recording_id)
    assert response.status_code == 200 and not entry_exists and not captions.exists()


def test_delete_when_the_recordings_folder_is_unavailable(client):
    recording_id, video, captions = _recording_with_chat(client)
    folder = client.app.state.ctx.config.recordings_dir
    away = folder.with_name("unmounted")
    folder.rename(away)
    response, entry_exists = _delete(client, recording_id)
    assert response.status_code == 500 and entry_exists
    away.rename(folder)
    assert video.exists() and captions.exists()


def test_delete_leaves_a_video_outside_the_recordings_folder(client, tmp_path):
    recording_id, _, captions = _recording_with_chat(client)
    elsewhere = tmp_path / "elsewhere.mp4"
    elsewhere.write_bytes(b"v")
    client.app.state.ctx.db.update_recording(recording_id, filepath=str(elsewhere))
    response, entry_exists = _delete(client, recording_id)
    assert response.json()["file_left"] and "left alone" in response.json()["message"]
    assert not entry_exists and elsewhere.exists() and not captions.exists()


def test_recordings_page_has_one_delete_button(client):
    _recording_with_chat(client)
    page = client.get("/recordings").text
    assert page.count('data-action="delete-recording"') == 1
    assert "keep file" not in page


def test_record_chat_is_on_by_default(ctx):
    assert ctx.settings.typed()["record_chat"] is True
