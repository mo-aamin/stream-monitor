from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime

import pytest

from app.services import live as live_module
from app.services.chat import ChatRecorder
from app.services.live import (
    LiveError,
    check_address,
    live_qualities,
    master_playlist,
    rewrite_playlist,
)
from app.services.monitor import CheckResult


def _format(name, height, url=None, **extra):
    return {
        "format_id": name, "height": height, "width": height * 16 // 9, "protocol": "m3u8_native",
        "url": url or f"https://cdn.test/{name}.m3u8", "tbr": height * 4, "fps": 30,
        "vcodec": "avc1.4D401F", "acodec": "mp4a.40.2", **extra,
    }


# ------------------------------------------------------------------- qualities
def test_qualities_of_every_platform():
    twitch = live_qualities([
        {"format_id": "audio_only", "protocol": "m3u8_native", "url": "https://t/a", "vcodec": "none",
         "acodec": "mp4a.40.2"},
        _format("480p", 480), _format("1080p60", 1080, fps=60.0), _format("hevc", 1440, vcodec="hev1.1"),
    ])
    assert [item.key for item in twitch] == ["1080p60", "480p"]
    youtube = live_qualities([
        _format("312", 1080, acodec="none"), _format("301", 1080), _format("300", 720),
        _format("sb0", 90, protocol="mhtml"), _format("299", 1080, protocol="http_dash_segments"),
    ])
    assert [item.url for item in youtube] == ["https://cdn.test/301.m3u8", "https://cdn.test/300.m3u8"]
    # Rumble doesn't say which codecs it uses and lists sizes twice.
    rumble = live_qualities([
        _format("hls-0", 360, vcodec=None, acodec=None, tbr=300),
        _format("hls-1", 360, vcodec=None, acodec=None, tbr=800),
        _format("hls-2", 720, vcodec=None, acodec=None),
    ])
    assert [(item.key, item.bandwidth) for item in rumble] == [("720p", 2_880_000), ("360p", 800_000)]
    assert "CODECS" not in master_playlist(rumble)
    assert live_qualities([_format("x", 1080, acodec="none")]) == []
    # Without H.264 the rest is still offered.
    assert [item.key for item in live_qualities([_format("a", 720, vcodec="av01.0")])] == ["720p"]


def test_master_playlist():
    text = master_playlist(live_qualities([_format("a", 1080, fps=60), _format("b", 480)]))
    assert 'RESOLUTION=1920x1080,FRAME-RATE=60.000,CODECS="avc1.4D401F,mp4a.40.2",NAME="1080p60"' in text
    assert text.splitlines()[-1] == "480p.m3u8"
    assert "cdn.test" not in text


# ------------------------------------------------------------------- playlists
def _register(seen):
    def register(url):
        seen.append(url)
        return f"s/{len(seen)}.ts"

    return register


def test_playlist_addresses_are_replaced_and_ads_markers_dropped():
    seen = []
    text = rewrite_playlist(
        "#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:70\n"
        '#EXT-X-DATERANGE:ID="ad",CLASS="com.apple.hls.interstitial",X-ASSET-URI="https://ads.test/x"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="key?id=1"\n#EXT-X-MAP:URI="/init.mp4"\n'
        "#EXT-X-PROGRAM-DATE-TIME:2026-12-31T23:00:00.000Z\n"
        "#EXTINF:4.000,live\nseg1.m4s?a=b\n#EXT-X-DISCONTINUITY\n#EXTINF:4,\nhttps://other.test/seg2.m4s\n"
        "#EXT-X-PREFETCH:https://cdn.test/next.ts\n",
        "https://cdn.test/live/list.m3u8", _register(seen),
    )
    assert seen == [
        "https://cdn.test/live/key?id=1", "https://cdn.test/init.mp4",
        "https://cdn.test/live/seg1.m4s?a=b", "https://other.test/seg2.m4s",
    ]
    assert "https://" not in text
    assert "#EXT-X-MEDIA-SEQUENCE:70" in text and "#EXT-X-DISCONTINUITY\n" in text
    # The second piece gets a time of its own, used to match chat with the video.
    assert "#EXT-X-PROGRAM-DATE-TIME:2026-12-31T23:00:04.000+00:00" in text
    assert "ENDLIST" not in text


def test_long_playlist_is_shortened_to_the_live_end():
    body = "".join(
        ("#EXT-X-DISCONTINUITY\n" if number in (10, 4790) else "") + f"#EXTINF:3,\n{number}.ts\n"
        for number in range(4800)
    )
    seen = []
    text = rewrite_playlist(
        "#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXT-X-MEDIA-SEQUENCE:100\n#EXT-X-DISCONTINUITY-SEQUENCE:2\n"
        "#EXT-X-PROGRAM-DATE-TIME:2026-12-31T20:00:00Z\n" + body + "#EXT-X-ENDLIST\n",
        "https://cdn.test/x/", _register(seen),
    )
    assert len(seen) == 30 and seen[-1] == "https://cdn.test/x/4799.ts"
    assert "#EXT-X-MEDIA-SEQUENCE:4870" in text
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:3" in text  # one of the two was cut off
    first = re.search(r"DATE-TIME:(.+)", text)[1]
    assert datetime.fromisoformat(first).strftime("%H:%M:%S") == "23:58:30"
    assert text.endswith("#EXT-X-ENDLIST\n")


def test_not_a_playlist():
    with pytest.raises(ValueError):
        rewrite_playlist("<html>", "https://cdn.test/", str)


# ------------------------------------------------------------------- addresses
@pytest.mark.parametrize("url", [
    "http://8.8.8.8/x", "https://127.0.0.1/x", "https://192.168.1.5/", "https://[::1]/", "file:///etc/passwd",
    "https://169.254.169.254/latest", "https://localhost/", "https://router/", "https://nas.local/",
    "https://user@8.8.8.8/", "https://[::ffff:10.0.0.1]/", "https:///x",
])
def test_local_addresses_are_refused(url):
    with pytest.raises(LiveError):
        asyncio.run(check_address(url))


def test_names_that_lead_to_the_local_network_are_refused(monkeypatch):
    async def check(url, *addresses, **kwargs):
        async def lookup(*_, **__):
            return [(0, 0, 0, "", (address, 443)) for address in addresses]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup, raising=False)
        await check_address(url, **kwargs)

    asyncio.run(check("https://cdn.test/", "8.8.8.8"))
    for addresses in (["10.0.0.1"], ["8.8.8.8", "127.0.0.1"], []):
        with pytest.raises(LiveError):
            asyncio.run(check("https://cdn.test/", *addresses))
    asyncio.run(check("https://cdn.test/", resolve=False))  # a proxy looks it up


# --------------------------------------------------------------------- service
class FakeResponse:
    def __init__(self, url, status, body, headers):
        self.url, self.status_code, self.body, self.headers = url, status, body, headers
        self.closed = False

    async def aiter_content(self):
        yield self.body

    async def aclose(self):
        self.closed = True


class FakeSession:
    """Stands in for the platforms' servers."""

    def __init__(self):
        self.pages = {}
        self.requests = []
        self.responses = []

    async def get(self, url, headers=None, **kwargs):
        assert kwargs["allow_redirects"] is False
        self.requests.append((url, headers))
        status, body, extra = self.pages.get(url, (404, b"", {}))
        self.responses.append(FakeResponse(url, status, body, extra))
        return self.responses[-1]

    async def close(self):
        pass


PLAYLIST = b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nseg.ts\n"


@pytest.fixture
def stage(client, monkeypatch):
    """A channel that is live, on servers that exist only here."""
    ctx = client.app.state.ctx

    class Stage:
        channel = ctx.db.add_channel("kick", "x", "https://kick.com/x", "X")
        session = FakeSession()
        live = ctx.live
        lookups = 0
        chats = []
        result = CheckResult(
            status="live", live=True, title="T", channel_name="Chan", video_id="v1", url="https://p/",
            formats=[_format("a", 1080), _format("b", 480)],
        )

        def open(self):
            return client.post(f"/api/channels/{self.channel['id']}/live")

        def stream(self):
            return self.live._streams[self.channel["id"]]

    stage = Stage()
    stage.session.pages = {
        "https://cdn.test/a.m3u8": (200, PLAYLIST, {}),
        "https://cdn.test/seg.ts": (200, b"video", {"content-length": "5"}),
    }

    async def look_up(channel):
        stage.lookups += 1
        return stage.result

    async def allowed(url, **kwargs):
        pass

    async def run(self):
        stage.chats.append(self)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.connected = True
        self.add("1", {"t": 1000, "u": "bob", "m": ["hello"]})
        await asyncio.sleep(3600)

    monkeypatch.setattr(ctx.monitor, "look_up", look_up)
    monkeypatch.setattr(stage.live._fetch, "_session_for", lambda cfg: stage.session)
    monkeypatch.setattr(live_module, "check_address", allowed)
    monkeypatch.setattr(ChatRecorder, "_run", run)
    return stage


def _wait(condition):
    for _ in range(100):
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_watching_a_stream(client, stage):
    before = client.get("/api/channels").json()["channels"][0]
    data = stage.open().json()
    assert data["ok"] and data["title"] == "T" and data["channel_name"] == "X"
    assert [item["key"] for item in data["qualities"]] == ["1080p", "480p"]
    master = client.get(data["playlist"])
    assert master.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    base = data["playlist"].rsplit("/", 1)[0]
    playlist = client.get(f"{base}/1080p.m3u8").text
    name = playlist.splitlines()[-1]
    assert re.fullmatch(r"s/[0-9a-f]{30}\.ts", name)
    segment = client.get(f"{base}/{name}")
    assert segment.content == b"video" and segment.headers["content-type"] == "video/mp2t"
    assert "content-encoding" not in segment.headers
    assert all(response.closed for response in stage.session.responses)
    # Watching is not recording, and leaves the channel's status alone.
    assert client.get("/api/channels").json()["channels"][0] == before
    assert client.app.state.ctx.db.list_recordings() == []


def test_only_addresses_of_the_stream_are_passed_on(client, stage):
    base = stage.open().json()["playlist"].rsplit("/", 1)[0]
    for name in ("0" * 30 + ".ts", "https%3A%2F%2Fexample.com%2F", "..%2Fx"):
        assert client.get(f"{base}/s/{name}").status_code == 404
    assert client.get("/api/live/unknown/master.m3u8").status_code == 404
    assert client.get("/api/live/unknown/chat").status_code == 404
    assert stage.session.requests == []


def test_redirects_are_checked(client, stage, monkeypatch):
    base = stage.open().json()["playlist"].rsplit("/", 1)[0]
    stage.session.pages["https://cdn.test/a.m3u8"] = (302, b"", {"location": "https://10.0.0.1/"})
    monkeypatch.setattr(live_module, "check_address", check_address)
    monkeypatch.setitem(stage.live._fetch._checked, "https://cdn.test", time.monotonic())
    response = client.get(f"{base}/1080p.m3u8")
    assert response.status_code == 502 and "isn't allowed" in response.json()["error"]
    assert len(stage.session.requests) == 1


def test_offline_and_failed_lookups(client, stage):
    stage.result = CheckResult(status="offline")
    response = stage.open()
    assert response.status_code == 409 and "isn't live" in response.json()["error"]
    stage.result = CheckResult(status="error", message="bot check")
    assert stage.open().json()["error"] == "bot check"
    stage.result = CheckResult(status="live", live=True, formats=[_format("x", 720, acodec="none")])
    assert "can be played here" in stage.open().json()["error"]
    assert client.post("/api/channels/999/live").status_code == 404
    assert stage.chats == []


def test_lookup_is_reused_for_a_few_minutes(client, stage):
    first, second = stage.open().json(), stage.open().json()
    assert first["id"] != second["id"] and stage.lookups == 1
    stage.stream().looked_up -= live_module.LOOKUP_SECONDS + 1
    stage.open()
    assert stage.lookups == 2


def test_expired_address_is_looked_up_again(client, stage):
    base = stage.open().json()["playlist"].rsplit("/", 1)[0]
    stage.stream().looked_up -= live_module.LOOKUP_RETRY_SECONDS + 1
    stage.session.pages["https://cdn.test/a.m3u8"] = (403, b"", {})
    stage.session.pages["https://cdn.test/new.m3u8"] = (200, PLAYLIST, {})
    # The sizes changed as well; the nearest one is used.
    stage.result = CheckResult(
        status="live", live=True, video_id="v1", url="https://p/",
        formats=[_format("new", 900), _format("b", 480)],
    )
    assert client.get(f"{base}/1080p.m3u8").status_code == 200
    assert stage.lookups == 2


def test_ended_stream(client, stage):
    base = stage.open().json()["playlist"].rsplit("/", 1)[0]
    stage.session.pages.clear()
    # Not asked again right away...
    assert client.get(f"{base}/1080p.m3u8").status_code == 503 and stage.lookups == 1
    stage.stream().looked_up -= live_module.LOOKUP_RETRY_SECONDS + 1
    stage.result = CheckResult(status="offline")
    response = client.get(f"{base}/1080p.m3u8")
    assert response.status_code == 410 and "ended" in response.json()["error"]


def test_chat_while_watching_is_not_saved(client, stage):
    first, second = stage.open().json()["id"], stage.open().json()["id"]
    client.get(f"/api/live/{first}/chat")
    _wait(lambda: stage.chats and stage.chats[0].count)
    data = client.get(f"/api/live/{first}/chat").json()
    assert [message["u"] for message in data["messages"]] == ["bob"] and data["connected"]
    again = client.get(f"/api/live/{first}/chat", params={"cursor": data["cursor"]}).json()
    assert again["messages"] == [] and again["cursor"] == data["cursor"]
    # Everybody watching shares one connection, kept until the last one leaves.
    assert client.get(f"/api/live/{second}/chat").json()["messages"]
    assert len(stage.chats) == 1
    work_dir = stage.chats[0].work_dir
    assert work_dir.is_dir() and not stage.chats[0].path.exists()
    client.post(f"/api/live/{first}/close")
    assert stage.stream().own_chat is not None
    client.post(f"/api/live/{second}/close")
    assert stage.stream().own_chat is None
    _wait(lambda: not work_dir.exists())
    assert client.get(f"/api/live/{first}/chat").status_code == 404


def test_chat_of_a_recording_is_shared(client, stage, monkeypatch, tmp_path):
    ctx = client.app.state.ctx
    recorder = ChatRecorder(7, "kick", "https://kick.com/x", None, {}, tmp_path)
    for number in range(3):
        recorder.add(str(number), {"t": 1000 + number, "u": "amy", "m": [str(number)]})

    class Active:
        chat, finalized, stop_requested = recorder, False, False

    ctx.monitor._active[7] = Active
    ctx.monitor._active_by_channel[stage.channel["id"]] = 7
    viewer = stage.open().json()["id"]
    data = client.get(f"/api/live/{viewer}/chat").json()
    assert len(data["messages"]) == 3 and stage.chats == []
    client.post(f"/api/live/{viewer}/close")
    assert recorder._stopping is False  # the recording carries on
    viewer = stage.open().json()["id"]
    # The recording ends while it is watched: chat continues on its own, and
    # messages that were already shown are not repeated.
    Active.finalized = True
    client.get(f"/api/live/{viewer}/chat", params={"cursor": data["cursor"]})
    _wait(lambda: stage.chats and stage.chats[0].count)
    later = client.get(f"/api/live/{viewer}/chat", params={"cursor": data["cursor"]}).json()
    assert later["messages"] == [] and len(stage.chats) == 1
    ctx.monitor._active.clear()
    ctx.monitor._active_by_channel.clear()
    recorder._close()


def test_player_that_disappears_is_forgotten(client, stage):
    viewer = stage.open().json()["id"]
    client.get(f"/api/live/{viewer}/chat")
    stream = stage.stream()

    async def clean():
        stage.live.forget_idle()

    client.portal.call(clean)
    assert stream.viewers
    stream.viewers[viewer] -= live_module.VIEWER_TIMEOUT + 1
    client.portal.call(clean)
    assert not stream.viewers and stream.own_chat is None
    stream.looked_up -= live_module.LOOKUP_SECONDS + 1
    client.portal.call(clean)
    assert stage.live._streams == {}


def test_leftovers_of_a_crash_are_removed(config):
    from fastapi.testclient import TestClient

    from app.main import create_app

    left = config.chat_dir / "live" / "3-abcd.tmp"
    left.mkdir(parents=True)
    with TestClient(create_app(config, start_monitor=False)):
        assert not left.exists()


def test_look_up_does_not_record_or_change_status(ctx, monkeypatch):
    channel = ctx.db.add_channel("kick", "x", "https://kick.com/x", "X")

    async def check(_):
        return CheckResult(status="live", live=True)

    monkeypatch.setattr(ctx.monitor, "_perform_check", check)
    assert asyncio.run(ctx.monitor.look_up(channel)).live
    assert ctx.db.get_channel(channel["id"])["last_status"] == channel["last_status"]
    assert ctx.db.list_recordings() == []


def test_pages_offer_watch_instead_of_a_new_tab(client, stage):
    client.app.state.ctx.db.set_channel_status(stage.channel["id"], "live", title="T", live=True)
    for path in ("/", "/channels"):
        response = client.get(path)
        assert response.text.count('data-action="watch-live"') == 1
        assert 'href="https://kick.com/x"' not in response.text
        assert response.text.count('id="player-dialog"') == 1
        assert "media-src 'self' blob:" in response.headers["content-security-policy"]
    assert client.get("/recordings").text.count('id="player-dialog"') == 1
    assert client.get("/static/vendor/hls.light.min.js").status_code == 200
