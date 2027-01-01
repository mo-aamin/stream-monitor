"""Channels are always checked; auto-recording only decides what is recorded."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import monitor as monitor_module
from app.services.monitor import ActiveRecording, CheckResult, Monitor


@pytest.fixture
def stage(ctx, monkeypatch):
    """A running monitor whose checks and recordings are stand-ins."""

    class Stage:
        monitor = ctx.monitor
        checks: list[int] = []
        recorded: list[str] = []
        results: dict[int, CheckResult] = {}

        def add(self, name, **live):
            channel = ctx.db.add_channel("kick", name, f"https://kick.com/{name}", name)
            self.results[channel["id"]] = CheckResult(
                status="live", live=True, title=name, **{"video_id": "v1", **live}
            )
            return channel["id"]

        def status(self, channel_id):
            return ctx.db.get_channel(channel_id)["last_status"]

        def run(self, steps):
            async def go():
                self.monitor.start()
                try:
                    await steps()
                finally:
                    await self.monitor.shutdown()

            asyncio.run(go())

    stage = Stage()
    stage.checks, stage.recorded, stage.results = [], [], {}

    async def check(channel):
        stage.checks.append(channel["id"])
        return stage.results[channel["id"]]

    async def record(channel, result):
        stage.recorded.append(channel["identifier"])

    monkeypatch.setattr(ctx.monitor, "_perform_check", check)
    monkeypatch.setattr(ctx.monitor, "_start_recording", record)
    # Settings don't allow less than 15 seconds; don't wait that long here.
    wait = Monitor._wait
    monkeypatch.setattr(Monitor, "_wait", lambda self, timeout: wait(self, timeout / 300))
    return stage


async def _until(condition, seconds=5.0):
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


def test_channels_are_checked_but_not_recorded_while_off(ctx, stage):
    ctx.settings.update({"monitor_enabled": False, "check_interval": 30})
    live, disabled = stage.add("live"), stage.add("disabled")
    ctx.db.update_channel(disabled, enabled=0)

    async def steps():
        await _until(lambda: len(stage.checks) >= 3)  # several rounds, 0.1 s apart
        assert stage.status(live) == "live" and stage.monitor.state == "running"
        assert stage.monitor.status()["next_check_at"]
        # None of the manual ways to check records either.
        await stage.monitor.check_channel_now(live)
        assert stage.monitor.schedule_check_all() == 1
        stage.monitor.schedule_channel_check(live)
        seen = len(stage.checks)
        await _until(lambda: len(stage.checks) >= seen + 3)

    stage.run(steps)
    assert stage.recorded == []
    assert disabled not in stage.checks


def test_turning_it_on_records_what_is_live_right_away(ctx, stage):
    ctx.settings.update({"monitor_enabled": False, "check_interval": 3600})
    stage.add("live")
    offline = stage.add("offline")
    stage.results[offline] = CheckResult(status="offline")

    async def steps():
        await _until(lambda: len(stage.checks) == 2)
        await asyncio.sleep(0.1)
        assert stage.recorded == []
        stage.monitor.set_recording(True)
        await _until(lambda: stage.recorded == ["live"])
        assert ctx.settings.typed()["monitor_enabled"] is True
        stage.monitor.set_recording(False)
        await stage.monitor.check_channel_now(offline)

    stage.run(steps)
    messages = [event["message"] for event in ctx.db.list_events(limit=20)]
    assert "Auto-recording turned on" in messages and "Auto-recording turned off" in messages


def test_interval_from_settings_is_used(ctx, stage, monkeypatch):
    waits = []

    async def wait(self, timeout):
        waits.append(timeout)
        await asyncio.sleep(0.01)

    monkeypatch.setattr(Monitor, "_wait", wait)
    for enabled in (True, False):
        ctx.settings.update({"monitor_enabled": enabled, "check_interval": 90})
        waits.clear()
        stage.run(lambda: _until(lambda: len(waits) > 2))
        assert set(waits) == {90}


def _active(ctx, channel_id, video_id="v1"):
    recording = ctx.db.create_recording(
        channel_id=channel_id, platform="kick", channel_name="x", title="t", video_id=video_id,
        url="u", log_path="",
    )
    active = ActiveRecording(
        recording_id=recording["id"], channel_id=channel_id, platform="kick", channel_name="x",
        title="t", url="u", log_path=ctx.config.data_dir / "x.log", started_at="", started_epoch=0,
        started_monotonic=0, output_dir=str(ctx.config.recordings_dir), file_prefix="none",
        video_id=video_id,
    )
    ctx.monitor._active[active.recording_id] = active
    ctx.monitor._active_by_channel[channel_id] = active.recording_id
    return active


def test_stopped_stream_stays_live_and_is_left_alone(ctx, stage):
    ctx.settings.update({"monitor_enabled": True, "check_interval": 3600})
    channel_id = stage.add("x")
    ctx.db.set_channel_status(channel_id, "live", title="t", live=True)

    async def steps():
        active = _active(ctx, channel_id)
        await asyncio.sleep(0.05)
        active.task = asyncio.create_task(asyncio.sleep(0))
        await stage.monitor.stop_recording(active.recording_id)
        await stage.monitor._finalize(active, 0, None)
        assert stage.status(channel_id) == "live"
        assert ctx.db.get_recording(active.recording_id)["status"] == "stopped"

        check = stage.monitor.check_channel_now
        await check(channel_id)
        assert stage.recorded == [] and stage.monitor.is_left_alone(channel_id)
        # Another stream of the channel is recorded again,
        stage.results[channel_id].video_id = "v2"
        await check(channel_id)
        assert stage.recorded == ["x"] and not stage.monitor.is_left_alone(channel_id)
        # and so is any stream after the channel was offline.
        stage.monitor._left_alone[channel_id] = "v2"
        live, stage.results[channel_id] = stage.results[channel_id], CheckResult(status="offline")
        await check(channel_id)
        stage.results[channel_id] = live
        await check(channel_id)
        assert stage.recorded == ["x", "x"]
        # Starting auto-recording means all live channels.
        stage.monitor._left_alone[channel_id] = "v2"
        stage.monitor.set_recording(True)
        await _until(lambda: len(stage.recorded) == 3)

    stage.run(steps)


def test_recordings_in_progress_continue_when_turned_off(ctx, stage):
    channel_id = stage.add("x")

    async def steps():
        active = _active(ctx, channel_id)
        stage.monitor.set_recording(False)
        await asyncio.sleep(0.05)
        assert not active.stop_requested and stage.monitor.active_count == 1
        stage.monitor._active.clear()
        stage.monitor._active_by_channel.clear()

    stage.run(steps)


@pytest.mark.parametrize("enabled", [True, False])
def test_saved_choice_applies_at_start_whatever_the_environment_says(
    config, monkeypatch, enabled
):
    checked, recorded = [], []

    async def check(self, channel):
        checked.append(channel["id"])
        return CheckResult(status="live", live=True, title="T", video_id="v")

    async def record(self, channel, result):
        recorded.append(channel["id"])

    monkeypatch.setenv("MONITOR_AUTOSTART", "false")
    monkeypatch.setattr(monitor_module.Monitor, "_perform_check", check)
    monkeypatch.setattr(monitor_module.Monitor, "_start_recording", record)
    with TestClient(create_app(config, start_monitor=False)) as client:
        client.app.state.ctx.db.add_channel("kick", "x", "https://kick.com/x", "X")
        client.app.state.ctx.settings.update({"monitor_enabled": enabled})
    with TestClient(create_app(config)) as client:
        for _ in range(200):
            if checked and "Watch" in client.get("/").text:
                break
        page = client.get("/").text
        assert 'data-action="watch-live"' in page
        assert ("Stop auto-recording" in page) is enabled
        assert ("Auto-recording on" in page) is enabled
        assert ("Auto-recording is off" in page) is not enabled
        assert client.get("/healthz").json()["monitor"] == "running"
    assert checked and bool(recorded) is enabled


def test_switching_through_the_api_and_settings(client):
    ctx = client.app.state.ctx
    monitor = lambda response: response.json()["monitor"]["recording_enabled"]  # noqa: E731
    assert monitor(client.post("/api/monitor/toggle")) is False
    assert monitor(client.post("/api/monitor/toggle")) is True
    assert monitor(client.post("/api/monitor/pause")) is False
    assert monitor(client.post("/api/monitor/resume")) is True
    ctx.monitor._left_alone[1] = "v"
    client.post("/api/settings", json={"monitor_enabled": True, "check_interval": 75})
    assert ctx.monitor.is_left_alone(1)  # nothing was switched
    client.post("/api/settings", json={"monitor_enabled": False})
    client.post("/api/settings", json={"monitor_enabled": True})
    assert not ctx.monitor.is_left_alone(1)
    messages = [event["message"] for event in ctx.db.list_events(limit=20)]
    assert messages.count("Auto-recording turned on") == 3


def test_enabling_a_channel_allows_recording_its_stream_again(client):
    ctx = client.app.state.ctx
    channel_id = ctx.db.add_channel("kick", "x", "https://kick.com/x", "X")["id"]
    ctx.monitor._left_alone[channel_id] = "v"
    client.post(f"/api/channels/{channel_id}/toggle")
    assert ctx.monitor.is_left_alone(channel_id)
    client.post(f"/api/channels/{channel_id}/toggle")
    assert not ctx.monitor.is_left_alone(channel_id)
