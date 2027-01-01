# Stream Monitor

[![GHCR](https://img.shields.io/badge/ghcr.io-mo--aamin%2Fstream--monitor-2496ED?logo=github&logoColor=white)](https://github.com/mo-aamin/stream-monitor/pkgs/container/stream-monitor)
[![Platforms](https://img.shields.io/badge/platforms-linux%2Famd64%20%7C%20linux%2Farm64-informational)](https://github.com/mo-aamin/stream-monitor/pkgs/container/stream-monitor)

**Self-hosted live-stream recorder for YouTube, Twitch, Kick and Rumble.**

Stream Monitor monitors YouTube, Twitch, Kick, and Rumble channels for live streams and automatically records them. Channels are checked every 60 seconds for live streams. When a live stream is detected, recording begins, and the video is saved to a directory of your choice, either locally or remotely (SMB).

You're able to playback recorded streams with chat replay and files are streamed with HTTP Range requests, so multi-gigabyte recordings on a NAS/SMB mount start quickly and seek without downloading the whole file.

The application is specifically designed to handle remote (SMB) storage reliably by allowing up to 60 minutes for recordings to complete, remux, and finalize before considering the process finished.

Built with FastAPI, SQLite, yt-dlp, FFmpeg and Deno.

---

## Features

- **Set and forget:** add a channel once, and every live stream is recorded automatically.
- **Four platforms:** YouTube, Twitch, Kick and Rumble.
- **Chat replay:** live chat is saved with each recording and plays back beside the video.
- **Watch live:** play any channel's live stream, with its chat, without leaving the app.
- **Everything bundled:** FFmpeg, Deno, yt-dlp and `curl-cffi` come in the image.
- **Web UI:** dashboard, channels, recording history, video playback, and settings.
- **Multi-architecture:** runs natively on `linux/amd64` and `linux/arm64`.

---

## Screenshots

Click any image to see it full size.

**Dashboard:** live channels, active recordings, recent captures and runtime versions.

<a href="screenshots/screenshot1.png"><img src="screenshots/screenshot1.png" alt="Dashboard showing live channels, active recordings, recent captures and runtime versions" width="100%"></a>

<table>
<tr>
<td width="50%" valign="top">

**Channels:** add channels one at a time or in bulk, and see each platform's status.

<a href="screenshots/screenshot2.png"><img src="screenshots/screenshot2.png" alt="Channels page with the add form and channel list" width="100%"></a>

</td>
<td width="50%" valign="top">

**Recordings:** video playback and history with status, duration, size, filters and actions.

<a href="screenshots/screenshot3.png"><img src="screenshots/screenshot3.png" alt="Recordings page with recording history and filters" width="100%"></a>

</td>
</tr>
</table>

**Video & Chat playback:** watch a recording with its saved chat in sync beside the video.

<a href="screenshots/screenshot6.png"><img src="screenshots/screenshot6.png" alt="Recording playback with chat replay beside the video" width="100%"></a>

**Watch live:** play any channel's live stream, with its chat, without leaving the app.

<a href="screenshots/screenshot7.png"><img src="screenshots/screenshot7.png" alt="Live stream playing in the app with its live chat beside the video" width="100%"></a>

<table>
<tr>
<td width="50%" valign="top">

**Activity & Logs:** channel checks, settings changes and the application log.

<a href="screenshots/screenshot4.png"><img src="screenshots/screenshot4.png" alt="Activity and application log page" width="100%"></a>

</td>
<td width="50%" valign="top">

**Settings:** tool paths, platform access, monitoring interval and recording options.

<a href="screenshots/screenshot5.png"><img src="screenshots/screenshot5.png" alt="Settings page with tool paths, platform access, monitoring and recording options" width="100%"></a>

</td>
</tr>
</table>

---

## Quick start

**Requirements:** Docker with the Compose v2 plugin (check with
`docker compose version`), on a machine that stays awake, such as a Linux
server, NAS or always-on mini PC. Docker Desktop on a laptop works for testing,
but it pauses when the laptop sleeps.

Follow these instructions to install docker engine on Ubuntu: <a href="https://docs.docker.com/engine/install/ubuntu/#install-using-the-repository">Install Docker Engine on Ubuntu</a> 

After installing docker engine, follow below instructions.

### 1. Create the folders

```bash
sudo mkdir -p /opt/stream-monitor/data
sudo mkdir -p /opt/stream-monitor/recordings
```

### 2. Save the Compose file

Save this as `/opt/stream-monitor/docker-compose.yml`:

```yaml
services:
  stream-monitor:
    image: ghcr.io/mo-aamin/stream-monitor:latest
    container_name: stream-monitor
    restart: unless-stopped
    environment:
      - TZ=America/Chicago
    ports:
      - "8080:8080"
    volumes:
      - /opt/stream-monitor/data:/data
      - /opt/stream-monitor/recordings:/recordings
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

The `logging` block caps Docker's own copy of the container output at about
30 MB, because Docker's default log grows forever. If you use `docker run`
instead of Compose, pass `--log-opt max-size=10m --log-opt max-file=3`. You can
also set the same defaults for every container in the host's
`/etc/docker/daemon.json`.

### 3. Start it

```bash
cd /opt/stream-monitor
sudo docker compose up -d
```

### 4. Open the web UI

Go to **`http://<server-ip>:8080`**, open **Channels**, and add a channel name,
`@handle` or URL. The first live check runs right away.

> **Port already in use?** Change the left side of the mapping, for example
> `"8000:8080"`, then run `sudo docker compose up -d` again.
>
> **Firewall?** Allow the port if needed, for example `sudo ufw allow 8080/tcp`.

---

## Updating the image

New images are published to GitHub Container Registry
(`ghcr.io/mo-aamin/stream-monitor`). To update:

```bash
cd /opt/stream-monitor
sudo docker compose pull
sudo docker compose up -d
```

`pull` downloads the latest image, and `up -d` recreates the container only if
the image changed. Your `data` and `recordings` folders are bind mounts, so
updating leaves them alone.

> **Always pull first.** `docker compose restart` and `docker compose up -d`
> on their own keep running the old image. Recreating the container also stops
> it, so if a recording is in progress, give it the shutdown grace period to
> finish muxing, or update when nothing is recording.

> **Moving from Docker Hub?** Images are no longer published to
> `moamin1/stream-monitor`. Change the `image:` line in your
> `docker-compose.yml` to `ghcr.io/mo-aamin/stream-monitor:latest`, then run
> the `pull` and `up -d` commands above. Your `data` and `recordings` folders
> aren't affected.

To check what's running:

```bash
sudo docker compose images
curl -fsS http://localhost:8080/healthz
```

`/healthz` reports the application version and the monitor state. The version
string only changes between releases, so check the image digest to confirm a
new build.

Every published build installs the latest releases of yt-dlp (with
`curl-cffi` and yt-dlp's EJS support, at the versions yt-dlp supports) and
Deno, plus the newest Debian packages for FFmpeg/ffprobe. Nothing is reused from
the build cache, so pulling a fresh image also updates these tools. To
check what an image contains:

```bash
sudo docker compose exec stream-monitor yt-dlp --version
```

Building it yourself? `make build` does the same. It runs
`RUNTIME_CACHEBUST=$(date +%s) docker compose build --pull`. To pin a tool,
set `YTDLP_VERSION` or `DENO_VERSION` in `.env`, or as repository variables
for the GitHub workflow.

---

## Where your data lives

| Host path | Container path | Contents |
| --- | --- | --- |
| `/opt/stream-monitor/data` | `/data` | SQLite database, application log, per-recording yt-dlp logs |
| `/opt/stream-monitor/recordings` | `/recordings` | Recorded video files |
| `/opt/stream-monitor/recordings/captions` | `/recordings/captions` | Chat replay files |

**Logs have size limits.** The application log (`app.log`) rotates at 2 MB and
keeps 3 older copies. Each per-recording yt-dlp log is capped at 10 MB and
deleted after 30 days. You can change both limits under **Settings → Logs**
(set retention to `0` to keep logs forever). Deleting a recording entry also
deletes its log. Video files are never deleted automatically.

**Backups:** stop the container before copying `data`, or use SQLite's online
backup. You can copy `recordings` at any time; a file that's still recording
may end in `.part`.

**Reset:** stop the container and delete both folders. The database is
recreated on the next start.

---

## Configuration

Set these environment variables in the Compose file:

| Variable | Default | Purpose |
| --- | --- | --- |
| `TZ` | `UTC` | Timezone for UI timestamps and recording filenames. |
| `PUID` / `PGID` | `1000` | Runtime user/group for the mounted folders. |
| `MONITOR_AUTOSTART` | `true` | No longer used. Channels are always checked, and auto-recording stays as you last set it. |
| `LOG_LEVEL` | `INFO` | Application log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `DATA_DIR` | `/data` | Database and log location inside the container. |
| `RECORDINGS_DIR` | `/recordings` | Recording location inside the container. |

Everything else is set in the web UI under **Settings**, including yt-dlp
options, the cookies file, proxy, check interval, filename template and format
selector.

### Permissions

The container runs as `PUID:PGID` (default `1000:1000`). If the app can't write
to `/opt/stream-monitor`, add your host user's IDs to the service's
`environment` list:

```yaml
    environment:
      - TZ=America/Chicago
      - PUID=1000
      - PGID=1000
```

Run `id -u` and `id -g` on the host to find your IDs. If needed, run
`sudo chown -R <PUID>:<PGID> /opt/stream-monitor` too.

---

## Platform notes

| Platform | What you can add | Notes |
| --- | --- | --- |
| **YouTube** | `@handle`, `UC…` channel ID, or URL | Deno and yt-dlp's EJS support are bundled. Cookies help if YouTube asks for sign-in or a bot check. |
| **Twitch** | Channel name or URL | Browser impersonation is enabled by default; cookies help with subscriber-only streams. |
| **Kick** | Channel name or URL | Requires browser impersonation, enabled by default and backed by `curl-cffi`. |
| **Rumble** | Channel name, `c/name`, `user/name`, or URL | Live streams are resolved from the channel's `/live` page; a direct live video URL also works. |

**Cookies (optional):** mount a Netscape-format `cookies.txt` read-only and set
its path in **Settings → Cookies file**.

**Watching recordings:** completed and stopped recordings have a **Play** button on the
Recordings page. It opens the video in an overlay. The browser streams the file
with HTTP Range requests, so even multi-gigabyte files on a NAS/SMB mount start
quickly and seek without downloading the whole file. Nothing is transcoded, so
only formats the browser can decode will play. The default MP4 (H.264/AAC)
output plays everywhere. MKV, MPEG-TS, or VP9/AV1 (in Safari) show a "can't be
played" message; open those from the `recordings` folder in a desktop player.

**Chat replay:** live chat is recorded for every channel and shown to the right
of the video, in step with play, pause and seek. Turn it off under
**Settings → Record chat**.

- Chat is saved in the `captions` folder inside your recordings folder, as
  `captions/<video name>.chat.jsonl`, one message per line.
- **Delete** on the Recordings page removes the entry, the video and its captions
  together.
- Chat can only be captured while a stream is live, so recordings made before
  this feature have none.
- Use **−** / **+** above the chat if it runs ahead of or behind the video. The
  correction is saved for that recording.
- YouTube only offers "Top chat" for live streams, which leaves out some
  messages. With "live from start", chat from before the recording began is
  mostly missing.
- Emotes are loaded from each platform's servers during playback and show as
  text when offline. BTTV, 7TV and FFZ emotes always show as text.
- The browser's own fullscreen button shows the video without chat.
- Kick and Rumble have no official way to read chat, so a change on their side
  can stop it. The video is still recorded, and Activity shows a warning.

---

## Watch live

**Watch** on a live card (Dashboard), or the screen icon on the Channels page,
plays the stream inside the app with its live chat beside it. This works whether
or not the channel is being recorded, and while auto-recording is off. Watching
never starts, stops or changes a recording, and saves nothing.

- Pick a size under **Quality**, or leave it on **Auto**.
- Chat is held back to match the video, which runs several seconds behind. On
  Twitch and Kick the first messages therefore take a few seconds to appear.
- The video passes through your server, so it uses the server's internet
  connection: about 2–8 Mbit/s for each person watching.
- Twitch may put its ads in the video, as on its own site.
- **Open on …** in the overlay opens the stream on the platform's site.

The player is [hls.js](https://github.com/video-dev/hls.js) 1.7.5 (Apache-2.0),
included in `app/static/vendor`.

---

## Security

**Stream Monitor has no built-in authentication.** Anyone who can reach the
port can use every page and API endpoint. Run it on a trusted LAN, behind a
VPN, or behind a TLS reverse proxy that handles authentication. Never expose it
directly to the internet.

The app only accepts channel URLs for the four supported platforms, and it can
only delete files inside the mounted recordings folder.

---

## Troubleshooting

### Browser cache

If you run into any web UI issues after updating the application, specifically with fuctionality not working or responding. Clear your browser cache.

### Docker troubleshooting

| Symptom | Check |
| --- | --- |
| Container keeps restarting | `sudo docker compose logs --tail=100 stream-monitor` |
| Page does not load | Port mapping, host firewall, and `sudo docker compose ps` |
| `permission denied` in logs | Set `PUID`/`PGID` to the folder owner and `chown` the host folders |
| A channel always errors | Open its recording log; check the tool paths in **Settings → Tools** |
| YouTube bot check | Add a cookies file in Settings |
| Kick/Rumble returns 403 | Try cookies or a proxy in Settings |
| New image did not apply | Run `pull` then `up -d`; `restart` alone does not update |
| Database is locked | Run only one container against a given `data` folder |

The health endpoint is `GET /healthz` on port `8080` inside the container.

---

## Image tags

| Tag | Source | Architecture |
| --- | --- | --- |
| `latest` | `main` branch | `linux/amd64`, `linux/arm64` |
| `dev` | `dev` branch — preview build | `linux/amd64`, `linux/arm64` |
| `sha-<short>` | Every build, immutable | `linux/amd64`, `linux/arm64` |
| `1.0`, `1.2.0`, … | Git release tags (`v1.0`, `v1.2.0`) | `linux/amd64`, `linux/arm64` |

Use `latest` for normal installs. For reproducible installs, pin a version tag,
a `sha-…` tag or a digest instead.

---

## Changelog

### v1.5 — 2026-12-31

- **Chat replay.** Live chat from YouTube, Twitch, Kick and Rumble is now saved
  with each recording. When you play the recording, the chat appears beside the
  video and follows along as you pause or skip.
- **Watch live in the app.** Press **Watch** on a live channel to see the stream
  and its chat right in Stream Monitor, with no need to open the platform's site.
- **Channels are always checked.** Live channels show up to watch even when you
  aren't recording. The button on the Dashboard now only turns auto-recording on
  or off.

### v1.4.2 — 2026-12-15

- **Change in how file sizes are calculated:** (1 GB = 1,000,000,000 bytes).
- **Application log** now displays events in descending order.

### v1.4.1 — 2026-12-13

- **Web UI stays responsive while recordings are finalized.** The web UI and
  API no longer freeze while a recording is finalized on a busy disk or SMB/NAS share.
  All file operations on the recordings folder now run in the background. The size of
  an active recording is refreshed every few seconds and shown from cache.

### v1.4 — 2026-12-06

- **Play recordings in the browser.** Completed and stopped recordings have a **Play**
  button on the Recordings page that opens the video in an overlay. The file
  is streamed with HTTP Range requests, so multi-gigabyte recordings on a
  NAS/SMB mount start quickly and seek without downloading the whole file.
  Formats the browser can't decode (MKV, MPEG-TS) show a clear message.

### v1.3.1 — 2026-11-24

- **Deleting a channel no longer ruins its active recording.** The channel is
  removed right away and its recording is stopped, but the video now gets the
  same time to finish post-processing as the Stop button (60 minutes by
  default, **Settings → Stop / finalize timeout**) instead of being killed
  after 20 seconds.
- **Rumble no longer uses "live from start".** Rumble streams cannot be
  downloaded from the start, and turning the option on made every Rumble
  recording fail. The option has been removed from Settings and Rumble always
  records from the live point.
- **Licensed under GPLv3.** Stream Monitor is now released under the GNU
  General Public License, version 3 only. See [LICENSE](LICENSE).

### v1.3 — 2026-11-22

- **New dark theme.** The web UI has a new flat dark look.

### v1.2.3 — 2026-11-22

- **More time to finalize stopped recordings.** A recording stopped from the
  web UI now gets up to 60 minutes (previously about 2 minutes) to finish
  writing and post-processing (remuxing) before it is killed, so large
  recordings on network storage finish properly. The Stop button now returns
  right away while the recording finishes in the background. The limit can be
  changed under **Settings → Stop / finalize timeout**.
- **YouTube "live from start" recordings keep video and audio in step.**
  yt-dlp downloads video and audio separately from the start of the stream,
  and stopping early left one track much longer than the other (for example
  27 minutes of video with 75 minutes of audio). Recordings are now cut to the
  shorter track, so the picture never freezes while audio plays on. Streams
  that have been live longer than **Settings → YouTube live from start:
  maximum stream age** (default 120 minutes) are recorded from the live point
  instead, since downloading from the start of a long stream never catches up.
- **Faster recovery from failed starts; retry cooldown enforced.** YouTube
  occasionally rejects a new stream link for a few seconds, which made a
  recording fail right away with "The downloaded file is empty". A recording
  that fails within its first minute is now retried after 15 seconds (up to
  twice). After that, **Settings → Retry cooldown** is now respected even
  while the channel stays live; previously every live check cleared it.

### v1.2.2 — 2026-11-20

- **YouTube recordings play again.** Without "live from start", YouTube is
  recorded by ffmpeg as MPEG-TS inside an `.mp4` file, and yt-dlp never
  converts it, so QuickTime/Safari could not open it. The app now checks each
  finished recording and converts any MPEG-TS or leftover `.part` file into a
  playable MP4. Stopping a recording also lets yt-dlp shut down ffmpeg
  cleanly instead of interrupting both at once.

### v1.2.1 — 2026-11-20

- **More reliable YouTube recordings.** YouTube streams are no longer
  recorded with `--live-from-start` by default; recording now begins from
  the live point. You can turn it back on under **Settings → YouTube: live
  from start**.

### v1.2 — 2026-11-19

- **Logs no longer grow without limit.** Recording logs older than 30 days
  are deleted automatically, along with logs left behind by deleted
  recordings. Each recording log also stops growing at 10 MB.
- **New Logs section in Settings.** Change how long recording logs are kept
  (`0` keeps them forever) and the maximum size of each log. Video files are
  never deleted automatically.
- **Smaller container log.** Successful `/healthz` checks are no longer
  written to the access log, and the Compose file now caps Docker's log at
  about 30 MB (10 MB × 3 files).
- **Database upkeep.** The database is tidied once a day and compacted when a
  lot of free space has built up.

### v1.1 — 2026-11-18

- **YouTube recordings play everywhere.** YouTube serves VP9 video by
  default, which QuickTime, Safari and many other players cannot open when it
  is saved as MP4. With MP4 output, recordings now prefer H.264 video and AAC
  audio. If a stream has no H.264 version, the best available format is still
  recorded.
- **Cleaner file names.** Recordings are now named
  `date - platform - channel - title.mp4` on every platform. The video ID
  (e.g. `[1ElaY9NmAVg]`) is gone, and so is the second date that yt-dlp
  appended to live-stream titles. Installs still using the old default
  filename template are updated automatically; custom templates are kept.
- **Correct status at the end of a stream.** A recording that ends with a
  harmless yt-dlp error (such as `Did not get any data blocks`) but still
  produces a complete file is now marked **completed** instead of **failed**.
  The message is noted in the recording log.
- **Rumble user channels work.** Rumble keeps channels (`rumble.com/c/name`)
  and user accounts (`rumble.com/user/name`) separate, and a bare name was
  always treated as `/c/`. Accounts such as `BonginoReport` failed with
  `HTTP 403` / `HTTP 410`. If one form is not found, the other is now tried
  automatically and the working URL is saved on the channel. A name that
  exists in neither form now shows a clear "channel not found" error.

### v1.0

- Initial release.

## License

Copyright (C) 2026 Mo Amin

Stream Monitor is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License, version 3 only, as published by
the Free Software Foundation (`GPL-3.0-only`). It is distributed without any
warranty; see [LICENSE](LICENSE) for the full terms.

Third-party tools and libraries included in the Docker image (such as yt-dlp,
FFmpeg and Deno) keep their own licenses.
