/* Stream Monitor — UI interactions */
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  /* ------------------------------------------------------------------ toast */
  function toast(message, type = "info", timeout = 4500) {
    const stack = $("#toast-stack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    stack.appendChild(el);
    window.setTimeout(() => {
      el.classList.add("hide");
      window.setTimeout(() => el.remove(), 220);
    }, timeout);
  }

  /* -------------------------------------------------------------------- api */
  async function api(url, { method = "GET", body = null } = {}) {
    const options = { method, headers: { Accept: "application/json" } };
    if (body !== null) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(url, options);
    } catch (error) {
      throw new Error("Network error: could not reach the server.");
    }
    const text = await response.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (error) {
        data = { error: text.slice(0, 300) };
      }
    }
    // Endpoints such as /api/tools/test report failures as HTTP 200 with
    // ok=false; only transport/HTTP errors should throw here.
    if (!response.ok) {
      const message =
        (data && (data.error || data.detail)) || `Request failed (${response.status})`;
      throw new Error(message);
    }
    return data || {};
  }

  function setBusy(button, busy) {
    if (!button) return;
    button.disabled = busy;
    button.setAttribute("aria-busy", busy ? "true" : "false");
  }

  function reloadSoon(delay = 500) {
    window.setTimeout(() => window.location.reload(), delay);
  }

  /* ----------------------------------------------------------- relative time */
  function relative(date) {
    const seconds = (date.getTime() - Date.now()) / 1000;
    const abs = Math.abs(seconds);
    if (abs < 10) return "just now";
    if (abs < 60) return seconds > 0 ? `in ${Math.round(abs)}s` : `${Math.round(abs)}s ago`;
    if (abs < 3600) {
      const minutes = Math.round(abs / 60);
      return seconds > 0 ? `in ${minutes}m` : `${minutes}m ago`;
    }
    if (abs < 86400) {
      const hours = Math.round(abs / 3600);
      return seconds > 0 ? `in ${hours}h` : `${hours}h ago`;
    }
    if (abs < 604800) {
      const days = Math.round(abs / 86400);
      return seconds > 0 ? `in ${days}d` : `${days}d ago`;
    }
    return date.toLocaleDateString();
  }

  function updateTimes() {
    $$("time[data-ts]").forEach((el) => {
      const raw = el.dataset.ts;
      if (!raw) return;
      const date = new Date(raw);
      if (Number.isNaN(date.getTime())) return;
      if (!el.title) el.title = date.toLocaleString();
      el.textContent = relative(date);
    });
  }

  /* --------------------------------------------------------------- versions */
  async function loadVersions(force = false) {
    const rows = $$("[data-version-key]");
    if (!rows.length) return;
    try {
      const data = await api(`/api/tools/versions${force ? "?refresh=1" : ""}`);
      const byKey = new Map((data.tools || []).map((tool) => [tool.key, tool]));
      rows.forEach((row) => {
        const tool = byKey.get(row.dataset.versionKey);
        const valueEl = $(".tool-value", row);
        if (!valueEl) return;
        row.classList.remove("ok", "err");
        if (!tool) {
          valueEl.textContent = "unknown";
          return;
        }
        if (tool.ok) {
          row.classList.add("ok");
          valueEl.textContent = tool.version || "installed";
          valueEl.title = tool.path || "";
        } else {
          row.classList.add("err");
          valueEl.textContent = tool.error || "unavailable";
          valueEl.title = tool.path || "";
        }
      });
    } catch (error) {
      rows.forEach((row) => {
        row.classList.remove("ok");
        row.classList.add("err");
        const valueEl = $(".tool-value", row);
        if (valueEl) valueEl.textContent = "unavailable";
      });
    }
  }

  /* ----------------------------------------------------------------- channel */
  function setupPlatformHint() {
    const select = $("#platform");
    const input = $("#identifier");
    const hint = $("#channel-hint");
    if (!select || !input || !hint) return;
    const update = () => {
      const option = select.selectedOptions[0];
      if (!option) return;
      input.placeholder = option.dataset.placeholder || "";
      hint.textContent = option.dataset.hint || "";
    };
    if (select.dataset.hintBound === "1") {
      update();
      return;
    }
    select.dataset.hintBound = "1";
    select.addEventListener("change", update);
    update();
  }

  function applyChannelFilters() {
    const search = ($("#channel-search")?.value || "").trim().toLowerCase();
    const rows = $$("#channels-table tbody tr");
    let visible = 0;
    rows.forEach((row) => {
      const matchesPlatform =
        activePlatformFilter === "all" || row.dataset.platform === activePlatformFilter;
      const matchesSearch = !search || (row.dataset.search || "").includes(search);
      const show = matchesPlatform && matchesSearch;
      row.classList.toggle("hidden", !show);
      if (show) visible += 1;
    });
    const count = $("#channel-visible-count");
    if (count) count.textContent = `${visible} channel${visible === 1 ? "" : "s"}`;
    const empty = $("#channel-no-results");
    if (empty) empty.classList.toggle("hidden", visible !== 0 || rows.length === 0);
  }

  let activePlatformFilter = "all";

  function setupChannelFilters() {
    $$("[data-filter-platform]").forEach((button) => {
      button.addEventListener("click", () => {
        activePlatformFilter = button.dataset.filterPlatform || "all";
        $$("[data-filter-platform]").forEach((other) =>
          other.classList.toggle("active", other === button)
        );
        applyChannelFilters();
      });
    });
    const search = $("#channel-search");
    if (search) search.addEventListener("input", applyChannelFilters);
  }

  /* --------------------------------------------------------------- recordings */
  function setupRecordingSearch() {
    const input = $("#recording-search");
    if (!input) return;
    input.addEventListener("input", () => {
      const search = input.value.trim().toLowerCase();
      const rows = $$("#recordings-table tbody tr");
      let visible = 0;
      rows.forEach((row) => {
        const show = !search || (row.dataset.search || "").includes(search);
        row.classList.toggle("hidden", !show);
        if (show) visible += 1;
      });
      const count = $("#recording-visible-count");
      if (count) count.textContent = `${visible} recording${visible === 1 ? "" : "s"}`;
      const empty = $("#recording-no-results");
      if (empty) empty.classList.toggle("hidden", visible !== 0 || rows.length === 0);
    });
  }

  /* -------------------------------------------------------------------- logs */
  function setupEventFilter() {
    const buttons = $$("[data-filter-level]");
    if (!buttons.length) return;
    buttons.forEach((button) => {
      button.addEventListener("click", () => {
        const level = button.dataset.filterLevel || "all";
        buttons.forEach((other) => other.classList.toggle("active", other === button));
        let visible = 0;
        $$("#event-list .event").forEach((event) => {
          const show = level === "all" || event.dataset.level === level;
          event.classList.toggle("hidden", !show);
          if (show) visible += 1;
        });
        const empty = $("#event-no-results");
        if (empty) empty.classList.toggle("hidden", visible !== 0);
      });
    });
  }

  /* ---------------------------------------------------------------- auto refresh */
  function setupAutoRefresh() {
    const boxes = $$("[data-auto-refresh]");
    if (!boxes.length) return;
    const key = `sm:auto-refresh:${window.location.pathname}`;
    const defaultOn = !window.location.pathname.startsWith("/logs");
    const stored = window.localStorage.getItem(key);
    let enabled = stored === null ? defaultOn : stored === "1";
    boxes.forEach((box) => {
      box.checked = enabled;
      box.addEventListener("change", () => {
        enabled = boxes.some((candidate) => candidate.checked);
        boxes.forEach((candidate) => {
          candidate.checked = enabled;
        });
        window.localStorage.setItem(key, enabled ? "1" : "0");
      });
    });
    window.setInterval(() => {
      if (!boxes.some((box) => box.checked)) return;
      if (document.hidden) return;
      if ($("dialog[open]")) return;
      const active = document.activeElement;
      if (active && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName)) return;
      // Never discard an in-progress add form or an active search.
      const dirty = $$(
        "#add-channel-form input, #bulk-add-form textarea, #channel-search, #recording-search"
      ).some((field) => field.value.trim() !== "");
      if (dirty) return;
      window.location.reload();
    }, 20000);
  }

  /* ------------------------------------------------------------------ actions */
  async function saveSettings(button) {
    const form = $("#settings-form");
    if (!form) return;
    if (typeof form.reportValidity === "function" && !form.reportValidity()) return;
    const values = {};
    form.querySelectorAll("input[name], select[name], textarea[name]").forEach((field) => {
      values[field.name] = field.type === "checkbox" ? field.checked : field.value;
    });
    setBusy(button, true);
    try {
      const data = await api("/api/settings", { method: "POST", body: { values } });
      toast(`Settings saved (${(data.saved || []).length} values).`, "success");
      await loadVersions(true);
      reloadSoon(900);
    } finally {
      setBusy(button, false);
    }
  }

  async function openRecordingLog(recordingId) {
    const dialog = $("#log-dialog");
    const content = $("#log-dialog-content");
    const title = $("#log-dialog-title");
    if (!dialog || !content) return;
    content.textContent = "Loading…";
    if (title) title.textContent = `Recording #${recordingId}`;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    try {
      const data = await api(`/api/recordings/${recordingId}/log`);
      content.textContent = data.log || "(the log is empty)";
      if (title && data.recording) {
        title.textContent = `${data.recording.channel_name || "Recording"} — ${data.recording.title || ""}`;
      }
    } catch (error) {
      content.textContent = error.message;
    }
  }

  /* ----------------------------------------------------------------- player */
  // Native <video> streams the file with HTTP Range requests, so a multi-GB
  // recording on a network share is never downloaded in full: the browser only
  // fetches what it plays or seeks to.
  const PLAYER_ERRORS = {
    1: "Playback was aborted.",
    2: "A network error interrupted playback. The recordings share may be slow or unavailable.",
    3: "The video could not be decoded. The file may be damaged or use an unsupported codec.",
    4: "This file's format or codec can't be played in the browser (for example MKV, MPEG-TS, or VP9/AV1 in Safari). Open it from the recordings folder in a desktop player such as VLC.",
  };

  function stopPlayer() {
    const video = $("#player-video");
    if (!video) return;
    video.pause();
    closeChat();
    closeLive();
    // Dropping the source and reloading aborts any in-flight range request.
    video.removeAttribute("src");
    video.load();
  }

  /* ------------------------------------------------------------- chat replay */
  // Chat follows the video clock: messages are fetched in windows around the
  // playback position and appended as their time comes.
  const CHAT_WINDOW = 120000; // ms fetched at a time
  const CHAT_AHEAD = 45000; // fetch the next window this long before it is needed
  const CHAT_CONTEXT = 60; // earlier messages shown after opening or seeking
  const CHAT_KEEP = 250; // messages kept on the page
  const CHAT_KEEP_SCROLLED = 2000; // the same while the user is reading back

  const chat = {
    id: null, // recording whose chat is shown
    run: 0, // increases on every seek/open/close so late responses are ignored
    queue: [], // fetched messages that are not due yet
    clock: 0, // chat time up to which messages have been shown
    loadedTo: 0,
    loading: false,
    retryAt: 0,
    offset: 0,
    follow: true,
    timer: null,
  };

  const chatHidden = () => {
    try {
      return window.localStorage.getItem("chat-hidden") === "1";
    } catch (_) {
      return false;
    }
  };

  function chatTime() {
    const video = $("#player-video");
    return Math.round((video ? video.currentTime : 0) * 1000) - chat.offset;
  }

  // Lighten dark name colours so they stay readable on the dark panel.
  function readableColor(hex) {
    const rgb = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
    const light = (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255;
    const mix = light < 0.5 ? (0.5 - light) / (1 - light) : 0;
    return `rgb(${rgb.map((v) => Math.round(v + (255 - v) * mix)).join(", ")})`;
  }

  // Names without a colour get a steady one of their own.
  function nameColor(message) {
    if (/^#[0-9a-f]{6}$/i.test(message.c || "")) return readableColor(message.c);
    let hash = 0;
    for (const char of message.u || "") hash = (hash * 31 + char.codePointAt(0)) % 360;
    return `hsl(${hash}, 70%, 70%)`;
  }

  // Only text nodes and <img> are created here; chat is never parsed as HTML.
  function chatRow(message) {
    const row = document.createElement("p");
    row.className = `chat-message${message.k ? ` chat-${message.k === "paid" ? "paid" : "notice"}` : ""}`;
    const name = document.createElement("span");
    name.className = "chat-name";
    name.textContent = message.u || "";
    name.style.color = nameColor(message);
    row.append(name, " ");
    if (message.a) {
      const amount = document.createElement("span");
      amount.className = "chat-amount";
      amount.textContent = message.a;
      row.append(amount, " ");
    }
    (message.m || []).forEach((part) => {
      if (typeof part === "string") {
        row.append(part);
        return;
      }
      const image = document.createElement("img");
      image.className = "chat-emote";
      image.alt = part.e;
      image.title = part.e;
      image.decoding = "async";
      image.addEventListener("error", () => image.replaceWith(part.e), { once: true });
      image.src = part.i;
      row.append(image);
    });
    return row;
  }

  function setChatFollow(follow) {
    chat.follow = follow;
    $("#chat-resume")?.classList.toggle("hidden", follow);
    const list = $("#chat-list");
    if (follow && list) list.scrollTop = list.scrollHeight;
  }

  function showChatNote(text) {
    const list = $("#chat-list");
    if (!list) return;
    const note = document.createElement("p");
    note.className = "chat-note";
    note.textContent = text;
    list.replaceChildren(note);
  }

  function appendChat(messages) {
    const list = $("#chat-list");
    if (!list || !messages.length) return;
    $(".chat-note", list)?.remove();
    const rows = document.createDocumentFragment();
    messages.slice(-CHAT_KEEP).forEach((message) => rows.append(chatRow(message)));
    list.append(rows);
    const keep = chat.follow ? CHAT_KEEP : CHAT_KEEP_SCROLLED;
    while (list.childElementCount > keep) list.firstElementChild.remove();
    if (chat.follow) list.scrollTop = list.scrollHeight;
  }

  async function loadChat(from, context) {
    const run = chat.run;
    chat.loading = true;
    try {
      const data = await api(
        `/api/recordings/${encodeURIComponent(chat.id)}/chat?from=${from}&to=${from + CHAT_WINDOW}&context=${context}`
      );
      if (run !== chat.run) return;
      chat.queue.push(...data.messages);
      chat.loadedTo = data.to;
      if (context) showChatNote("No messages yet.");
    } catch (error) {
      if (run !== chat.run) return;
      chat.retryAt = Date.now() + 5000;
      if (context) showChatNote(error.message);
    } finally {
      if (run === chat.run) chat.loading = false;
    }
    if (run === chat.run) tickChat();
  }

  // Start over at the current position (after opening, seeking or re-timing).
  function resetChat() {
    if (!chat.id) return;
    chat.run += 1;
    chat.queue = [];
    chat.clock = chatTime();
    chat.loadedTo = null;
    chat.retryAt = 0;
    setChatFollow(true);
    loadChat(chat.clock, CHAT_CONTEXT);
  }

  function tickChat() {
    if (!chat.id) return;
    const now = chatTime();
    // The clock only runs forward; anything else is a seek.
    if (now < chat.clock - 250 || now > chat.clock + 15000) {
      resetChat();
      return;
    }
    chat.clock = Math.max(chat.clock, now);
    let due = 0;
    while (due < chat.queue.length && chat.queue[due].o <= now) due += 1;
    if (due) appendChat(chat.queue.splice(0, due));
    if (chat.loading || Date.now() < chat.retryAt) return;
    if (chat.loadedTo === null) loadChat(chat.clock, CHAT_CONTEXT);
    else if (chat.loadedTo - now < CHAT_AHEAD) loadChat(chat.loadedTo, 0);
  }

  function showOffset() {
    const output = $("#chat-offset");
    const seconds = chat.offset / 1000;
    if (output) output.textContent = `${seconds > 0 ? "+" : seconds < 0 ? "−" : ""}${Math.abs(seconds)} s`;
  }

  function layoutChat() {
    const dialog = $("#player-dialog");
    const available = Boolean(dialog && dialog.dataset.chat);
    const visible = available && !chatHidden();
    dialog?.classList.toggle("with-chat", visible);
    $("#chat-panel")?.classList.toggle("hidden", !visible);
    const toggle = $("#chat-toggle");
    if (toggle) {
      toggle.classList.toggle("hidden", !available);
      toggle.title = visible ? "Hide chat" : "Show chat";
      toggle.setAttribute("aria-label", toggle.title);
      toggle.setAttribute("aria-expanded", String(visible));
    }
    return visible;
  }

  async function openChat() {
    closeChat();
    const dialog = $("#player-dialog");
    if (!layoutChat()) return;
    if (live.channel) {
      openLiveChat();
      return;
    }
    const run = chat.run;
    showChatNote("Loading chat…");
    try {
      // Learn this recording's saved timing before placing any messages.
      const data = await api(`/api/recordings/${encodeURIComponent(dialog.dataset.chat)}/chat?from=0&to=0`);
      if (run !== chat.run) return;
      chat.offset = data.offset_ms || 0;
    } catch (error) {
      if (run === chat.run) showChatNote(error.message);
      return;
    }
    showOffset();
    chat.id = dialog.dataset.chat;
    resetChat();
    chat.timer = window.setInterval(tickChat, 250);
  }

  function closeChat() {
    window.clearInterval(chat.timer);
    window.clearInterval(live.chatTimer);
    live.queue = [];
    live.cursor = "";
    chat.run += 1;
    chat.id = null;
    chat.queue = [];
    chat.loading = false;
    $("#chat-list")?.replaceChildren();
    $("#chat-resume")?.classList.add("hidden");
  }

  function setupChat() {
    const list = $("#chat-list");
    if (!list) return;
    let size = "";
    list.addEventListener("scroll", () => {
      // A resize also moves the scroll position; that isn't the user reading back.
      if (size !== `${list.clientWidth}x${list.clientHeight}`) return;
      const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
      if (atEnd !== chat.follow) {
        chat.follow = atEnd;
        $("#chat-resume")?.classList.toggle("hidden", atEnd);
      }
    });
    // Emotes load after their row was added and can make it taller.
    list.addEventListener("load", () => {
      if (chat.follow) list.scrollTop = list.scrollHeight;
    }, true);
    // Keep the newest message in view when the panel changes size.
    new ResizeObserver(() => {
      size = `${list.clientWidth}x${list.clientHeight}`;
      if (chat.follow) list.scrollTop = list.scrollHeight;
    }).observe(list);
    $("#player-video")?.addEventListener("seeked", tickChat);
  }

  /* ------------------------------------------------------------- watch live */
  // The server passes the stream on as HLS. hls.js plays it where the browser
  // can't do so itself, and is only loaded when somebody watches.
  const LIVE_POLL = 1500; // ms between requests for new chat messages
  const LIVE_DELAY = 10000; // ms behind live, when the stream doesn't say
  const LIVE_RESTARTS = 4; // in a row, before giving up

  const live = {
    channel: null, // the button's data while a live stream is shown
    viewer: "", // this player's ID on the server
    run: 0, // increases on every open/close so late responses are ignored
    hls: null,
    quality: "", // chosen size, or "" for automatic
    restarts: 0,
    startedAt: 0,
    mediaErrors: 0,
    retryTimer: null,
    queue: [], // chat messages that are ahead of the video
    cursor: "",
    chatTimer: null,
    chatBusy: false,
    chatNextAt: 0,
  };

  let hlsScript = null;
  function loadHls() {
    if (!hlsScript) {
      hlsScript = new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = "/static/vendor/hls.light.min.js?v=1.7.5";
        script.onload = () => resolve(window.Hls);
        script.onerror = () => {
          hlsScript = null;
          script.remove();
          reject(new Error("The live player could not be loaded."));
        };
        document.head.append(script);
      });
    }
    return hlsScript;
  }

  // Switch the overlay between recordings (null) and a live channel.
  function layoutLive(channel) {
    live.channel = channel;
    $("#player-dialog")?.classList.toggle("live", Boolean(channel));
    $("#player-eyebrow").textContent = channel ? `Live · ${channel.platform}` : "Playback";
    $("#chat-title").textContent = channel ? "Live chat" : "Chat replay";
    $("#chat-panel").setAttribute("aria-label", channel ? "Live chat" : "Chat replay");
    $("#chat-sync").classList.toggle("hidden", Boolean(channel));
    $("#live-quality-field").classList.add("hidden");
    $("#player-wait").classList.add("hidden");
    const link = $("#live-link");
    link.classList.toggle("hidden", !channel);
    if (channel) {
      link.href = channel.url;
      $("#live-link-text").textContent = `Open on ${channel.platform}`;
    }
  }

  function showLiveNote(text) {
    const note = $("#player-wait");
    note.textContent = text || "";
    note.classList.toggle("hidden", !text);
  }

  // The stream can't be shown (any more): say why instead of the video.
  function failLive(message) {
    endLive();
    closeChat();
    const dialog = $("#player-dialog");
    dialog.dataset.chat = "";
    layoutChat();
    showLiveNote("");
    $("#live-quality-field").classList.add("hidden");
    $("#player-video").classList.add("hidden");
    const errorBox = $("#player-error");
    errorBox.textContent = message;
    errorBox.classList.remove("hidden");
  }

  // Let go of the stream, here and on the server.
  function endLive() {
    live.run += 1;
    window.clearTimeout(live.retryTimer);
    live.hls?.destroy();
    live.hls = null;
    if (live.viewer) navigator.sendBeacon(`/api/live/${live.viewer}/close`);
    live.viewer = "";
  }

  function closeLive() {
    if (!live.channel) return;
    endLive();
    layoutLive(null);
  }

  function openLive(button) {
    const dialog = $("#player-dialog");
    const video = $("#player-video");
    if (!dialog || !video) return;
    const { id, url, platform, title } = button.dataset;
    layoutLive({ id, url, platform, title });
    Object.assign(live, { quality: "", restarts: 0, mediaErrors: 0 });
    $("#player-dialog-title").textContent = title;
    $("#player-error").classList.add("hidden");
    video.classList.remove("hidden");
    dialog.dataset.filename = "";
    dialog.dataset.chat = "";
    layoutChat();
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    startLive();
  }

  async function startLive() {
    endLive();
    const run = live.run;
    const { id, title } = live.channel;
    const dialog = $("#player-dialog");
    showLiveNote(live.restarts ? "Reconnecting to the stream…" : "Connecting to the stream…");
    let data;
    let Hls = null;
    try {
      data = await api(`/api/channels/${encodeURIComponent(id)}/live`, { method: "POST" });
      if (run === live.run) Hls = await loadHls();
    } catch (error) {
      if (run === live.run) failLive(error.message);
      else if (data) navigator.sendBeacon(`/api/live/${data.id}/close`);
      return;
    }
    if (run !== live.run) {
      // Closed while the server was still looking for the stream.
      navigator.sendBeacon(`/api/live/${data.id}/close`);
      return;
    }
    live.viewer = data.id;
    live.startedAt = Date.now();
    $("#player-dialog-title").textContent = [data.channel_name || title, data.title].filter(Boolean).join(" — ");
    const video = $("#player-video");
    if (Hls.isSupported()) playWithHls(Hls, video, data);
    else if (video.canPlayType("application/vnd.apple.mpegurl")) video.src = data.playlist;
    else {
      failLive("This browser can't play live streams.");
      return;
    }
    video.play().catch(() => {
      /* autoplay may be blocked; the controls remain available */
    });
    const chatOpen = Boolean(dialog.dataset.chat);
    dialog.dataset.chat = "live";
    if (!chatOpen) openChat();
  }

  function playWithHls(Hls, video, data) {
    const hls = new Hls({
      lowLatencyMode: false,
      liveSyncDurationCount: 3,
      liveMaxLatencyDurationCount: 15,
      backBufferLength: 60,
      capLevelToPlayerSize: true,
    });
    live.hls = hls;
    hls.on(Hls.Events.MANIFEST_PARSED, () => showQualities(hls, data.qualities));
    hls.on(Hls.Events.ERROR, (_, error) => {
      if (live.hls !== hls || !error.fatal) return;
      if (error.response?.code === 410) {
        failLive("The stream has ended.");
      } else if (error.type === Hls.ErrorTypes.MEDIA_ERROR && live.mediaErrors < 3) {
        live.mediaErrors += 1;
        hls.recoverMediaError();
      } else {
        restartLive();
      }
    });
    hls.loadSource(data.playlist);
    hls.attachMedia(video);
  }

  function restartLive() {
    if (!live.channel) return;
    if (Date.now() - live.startedAt > 60000) live.restarts = 0;
    if (live.restarts >= LIVE_RESTARTS) {
      failLive("The stream stopped and could not be reached again.");
      return;
    }
    live.restarts += 1;
    endLive();
    showLiveNote("Reconnecting to the stream…");
    live.retryTimer = window.setTimeout(startLive, 2000 * live.restarts);
  }

  function showQualities(hls, qualities) {
    const select = $("#live-quality");
    const option = (value, text) => {
      const item = document.createElement("option");
      item.value = value;
      item.textContent = text;
      return item;
    };
    select.replaceChildren(option("", "Auto"), ...qualities.map((item) => option(item.key, item.key)));
    select.value = live.quality;
    if (select.selectedIndex < 0) select.value = live.quality = "";
    if (live.quality) setQuality(hls);
    $("#live-quality-field").classList.toggle("hidden", qualities.length < 2);
  }

  function setQuality(hls) {
    // -1, also when the size isn't found, is automatic.
    hls.nextLevel = live.quality ? hls.levels.findIndex((item) => item.name === live.quality) : -1;
  }

  // When the picture on screen was broadcast, as Unix time in milliseconds.
  function liveClock() {
    const video = $("#player-video");
    let shown = live.hls?.playingDate?.getTime();
    if (!shown && !live.hls && typeof video.getStartDate === "function") {
      shown = video.getStartDate().getTime() + video.currentTime * 1000;
    }
    return shown || Date.now() - LIVE_DELAY;
  }

  function openLiveChat() {
    showChatNote("Connecting to chat…");
    setChatFollow(true);
    live.chatBusy = false;
    live.chatNextAt = 0;
    live.chatTimer = window.setInterval(tickLiveChat, 250);
  }

  async function tickLiveChat() {
    const now = liveClock();
    let due = 0;
    while (due < live.queue.length && live.queue[due].t <= now) due += 1;
    if (due) appendChat(live.queue.splice(0, due));
    if (live.chatBusy || !live.viewer || Date.now() < live.chatNextAt) return;
    const run = chat.run;
    live.chatBusy = true;
    let wait = LIVE_POLL;
    try {
      const data = await api(`/api/live/${live.viewer}/chat?cursor=${encodeURIComponent(live.cursor)}`);
      if (run !== chat.run) return;
      live.cursor = data.cursor;
      live.queue.push(...data.messages);
      const note = $("#chat-list .chat-note");
      if (note) {
        if (data.unavailable) note.textContent = "This stream has no chat.";
        else if (data.connected) note.textContent = "Connected. New messages appear here in step with the video.";
      }
    } catch (_) {
      wait = 5000; // the video reports a lost connection
    } finally {
      if (run === chat.run) {
        live.chatBusy = false;
        live.chatNextAt = Date.now() + wait;
      }
    }
  }

  function setupLive() {
    const video = $("#player-video");
    if (!video) return;
    $("#live-quality").addEventListener("change", (event) => {
      live.quality = event.target.value;
      if (live.hls) setQuality(live.hls);
    });
    video.addEventListener("playing", () => {
      if (live.channel) showLiveNote("");
    });
    video.addEventListener("ended", () => {
      if (live.channel) failLive("The stream has ended.");
    });
    // Leaving the page doesn't close the overlay first.
    window.addEventListener("pagehide", () => {
      if (live.channel) closeDialog($("#player-dialog"));
    });
  }

  function closeDialog(dialog) {
    if (!dialog) return;
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
    if (dialog.id === "player-dialog") stopPlayer();
  }

  function openPlayer(button) {
    const dialog = $("#player-dialog");
    const video = $("#player-video");
    const title = $("#player-dialog-title");
    const errorBox = $("#player-error");
    if (!dialog || !video) return;
    if (title) title.textContent = button.dataset.title || `Recording #${button.dataset.id}`;
    if (errorBox) {
      errorBox.textContent = "";
      errorBox.classList.add("hidden");
    }
    layoutLive(null);
    dialog.dataset.filename = button.dataset.filename || "";
    dialog.dataset.chat = button.dataset.chat ? button.dataset.id : "";
    video.classList.remove("hidden");
    video.src =`/api/recordings/${encodeURIComponent(button.dataset.id)}/video`;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    openChat();
    video.play().catch(() => {
      /* autoplay may be blocked; the controls remain available */
    });
  }

  function setupPlayer() {
    const dialog = $("#player-dialog");
    const video = $("#player-video");
    const errorBox = $("#player-error");
    if (!dialog || !video) return;
    // Covers Escape, the close button and backdrop clicks.
    dialog.addEventListener("close", stopPlayer);
    video.addEventListener("error", async () => {
      // An error fired after the source was cleared on close is expected.
      const src = video.getAttribute("src");
      if (!src || !errorBox) return;
      if (live.channel) {
        // hls.js reports its own errors; this is the browser's own live player.
        if (!live.hls) restartLive();
        return;
      }
      const code = video.error ? video.error.code : 0;
      let message = PLAYER_ERRORS[code] || "This recording could not be played.";
      // The media element can't tell "file missing" from "unsupported format";
      // a cheap HEAD request to the same URL gives the server's real answer.
      try {
        const probe = await fetch(src, { method: "HEAD" });
        if (probe.status === 404) message = "The video file no longer exists in the recordings folder.";
        else if (probe.status === 409) message = "This recording can't be played until it has finished.";
        else if (!probe.ok) message = `The server could not serve this file (HTTP ${probe.status}).`;
      } catch (_) {
        /* keep the media error message */
      }
      if (video.getAttribute("src") !== src) return; // closed or switched meanwhile
      const filename = dialog.dataset.filename;
      errorBox.textContent = filename ? `${message}\nFile: ${filename}` : message;
      errorBox.classList.remove("hidden");
      video.classList.add("hidden");
    });
  }

  const actions = {
    "monitor-toggle": async (button) => {
      setBusy(button, true);
      try {
        const data = await api("/api/monitor/toggle", { method: "POST" });
        toast(`Auto-recording turned ${data.monitor.recording_enabled ? "on" : "off"}.`, "success");
        reloadSoon(300);
      } finally {
        setBusy(button, false);
      }
    },

    "check-all": async (button) => {
      setBusy(button, true);
      try {
        const data = await api("/api/monitor/check-all", { method: "POST" });
        toast(data.message || "Checks queued.", "success");
        reloadSoon(9000);
      } finally {
        setBusy(button, false);
      }
    },

    "check-channel": async (button) => {
      const id = button.dataset.id;
      setBusy(button, true);
      try {
        const data = await api(`/api/channels/${id}/check`, { method: "POST" });
        if (data.status === "live") {
          toast(`Live now: ${data.title || "stream detected"}.`, "success");
          reloadSoon(1200);
        } else if (data.status === "recording") {
          toast(data.message || "Already recording.", "info");
        } else if (data.status === "offline") {
          toast(data.message || "Channel is offline.", "info");
          reloadSoon(1200);
        } else {
          toast(data.message || "Check failed.", "error", 8000);
          reloadSoon(1800);
        }
      } finally {
        setBusy(button, false);
      }
    },

    "stop-channel": async (button) => {
      const id = button.dataset.id;
      setBusy(button, true);
      try {
        const data = await api(`/api/channels/${id}/stop`, { method: "POST" });
        toast((data && data.message) || "Stopping recording…", "success");
        reloadSoon(900);
      } finally {
        setBusy(button, false);
      }
    },

    "stop-recording": async (button) => {
      const id = button.dataset.id;
      setBusy(button, true);
      try {
        const data = await api(`/api/recordings/${id}/stop`, { method: "POST" });
        toast((data && data.message) || "Stopping recording…", "success");
        reloadSoon(900);
      } finally {
        setBusy(button, false);
      }
    },

    "toggle-channel": async (button) => {
      const id = button.dataset.id;
      setBusy(button, true);
      try {
        const data = await api(`/api/channels/${id}/toggle`, { method: "POST" });
        toast(`Channel ${data.enabled ? "enabled" : "disabled"}.`, "success");
        reloadSoon(400);
      } finally {
        setBusy(button, false);
      }
    },

    "delete-channel": async (button) => {
      const id = button.dataset.id;
      const name = button.dataset.name || "this channel";
      const question =
        `Remove ${name} from monitoring?\n\nExisting recordings are kept. ` +
        "A recording in progress is stopped and finishes post-processing in the background.";
      if (!window.confirm(question)) {
        return;
      }
      setBusy(button, true);
      try {
        const data = await api(`/api/channels/${id}`, { method: "DELETE" });
        toast((data && data.message) || "Channel removed.", "success");
        reloadSoon(1200);
      } finally {
        setBusy(button, false);
      }
    },

    "delete-recording": async (button) => {
      const id = button.dataset.id;
      const name = button.dataset.name || "this recording";
      const parts = ["its entry"];
      if (button.dataset.video) parts.push("the video file");
      if (button.dataset.chat) parts.push("the captions (chat)");
      const last = parts.pop();
      const list = parts.length ? `${parts.join(", ")} and ${last}` : last;
      if (!window.confirm(`Delete "${name}"?\n\nThis deletes ${list}. It cannot be undone.`)) return;
      setBusy(button, true);
      try {
        const data = await api(`/api/recordings/${id}`, { method: "DELETE" });
        toast(data.message || "Recording deleted.", data.file_left ? "warning" : "success");
        reloadSoon(500);
      } finally {
        setBusy(button, false);
      }
    },

    "play-recording": (button) => {
      openPlayer(button);
    },

    "watch-live": (button) => {
      openLive(button);
    },

    "toggle-chat": () => {
      try {
        window.localStorage.setItem("chat-hidden", chatHidden() ? "0" : "1");
      } catch (_) {
        /* private mode: the choice can't be remembered */
      }
      openChat();
    },

    "chat-resume": () => {
      setChatFollow(true);
    },

    "chat-sync": async (button) => {
      if (!chat.id) return;
      const limit = 600000;
      chat.offset = Math.max(-limit, Math.min(limit, chat.offset + Number(button.dataset.step)));
      showOffset();
      resetChat();
      await api(`/api/recordings/${encodeURIComponent(chat.id)}/chat-offset`, {
        method: "POST",
        body: { offset_ms: chat.offset },
      });
    },

    "recording-log": async (button) => {
      setBusy(button, true);
      try {
        await openRecordingLog(button.dataset.id);
      } finally {
        setBusy(button, false);
      }
    },

    "refresh-versions": async (button) => {
      setBusy(button, true);
      try {
        await loadVersions(true);
        toast("Versions refreshed.", "success");
      } finally {
        setBusy(button, false);
      }
    },

    "test-tool": async (button) => {
      const tool = button.dataset.tool;
      const input = document.getElementById(button.dataset.input || "");
      setBusy(button, true);
      try {
        const data = await api("/api/tools/test", {
          method: "POST",
          body: { tool, path: input ? input.value : "" },
        });
        const result = data.result || {};
        const row = document.querySelector(`[data-version-key="${tool}"]`);
        if (row) {
          row.classList.remove("ok", "err");
          row.classList.add(result.ok ? "ok" : "err");
          const valueEl = $(".tool-value", row);
          if (valueEl) valueEl.textContent = result.ok ? result.version || "installed" : result.error || "failed";
        }
        if (result.ok) {
          toast(`${result.label || tool} ${result.version || "is available"}.`, "success");
        } else {
          toast(result.error || "Tool check failed.", "error", 8000);
        }
      } finally {
        setBusy(button, false);
      }
    },

    "impersonate-targets": async (button) => {
      setBusy(button, true);
      const output = $("#impersonate-output");
      try {
        const data = await api("/api/tools/impersonate-targets");
        if (output) {
          output.classList.remove("hidden");
          output.textContent = data.output || data.error || "No impersonation targets reported.";
        }
        if (data.ok) toast("Impersonation targets loaded.", "success");
        else toast(data.error || "Could not read impersonation targets.", "error", 8000);
      } finally {
        setBusy(button, false);
      }
    },

    "save-settings": async (button) => {
      await saveSettings(button);
    },

    "close-dialog": (button) => {
      const dialog = (button && button.closest && button.closest("dialog")) || $("dialog[open]");
      closeDialog(dialog);
    },
  };

  document.addEventListener("click", async (event) => {
    const target = event.target.closest("[data-action]");
    if (!target) return;
    const handler = actions[target.dataset.action];
    if (!handler) return;
    event.preventDefault();
    try {
      await handler(target);
    } catch (error) {
      toast(error.message || "Something went wrong.", "error", 8000);
    }
  });

  /* ------------------------------------------------------------------- forms */
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (form.id === "add-channel-form") {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      if (typeof form.reportValidity === "function" && !form.reportValidity()) return;
      const field = (name) => form.elements.namedItem(name);
      const payload = {
        platform: field("platform").value,
        identifier: field("identifier").value.trim(),
        name: (field("name")?.value || "").trim(),
      };
      setBusy(button, true);
      try {
        await api("/api/channels", { method: "POST", body: payload });
        toast("Channel added — live check queued.", "success");
        form.reset();
        setupPlatformHint();
        reloadSoon(700);
      } catch (error) {
        toast(error.message, "error", 8000);
      } finally {
        setBusy(button, false);
      }
      return;
    }

    if (form.id === "bulk-add-form") {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      if (typeof form.reportValidity === "function" && !form.reportValidity()) return;
      const payload = {
        platform: form.elements.namedItem("platform").value,
        lines: form.elements.namedItem("lines").value,
      };
      if (!payload.lines.trim()) {
        toast("Paste at least one channel.", "error");
        return;
      }
      setBusy(button, true);
      try {
        const data = await api("/api/channels/bulk", { method: "POST", body: payload });
        toast(data.message || "Channels imported.", data.errors && data.errors.length ? "warning" : "success", 7000);
        if (data.errors && data.errors.length) {
          const first = data.errors[0];
          toast(`${first.line}: ${first.error}`, "error", 9000);
        }
        form.lines.value = "";
        reloadSoon(1200);
      } catch (error) {
        toast(error.message, "error", 8000);
      } finally {
        setBusy(button, false);
      }
      return;
    }

    if (form.id === "settings-form") {
      event.preventDefault();
      await saveSettings(null);
    }
  });

  /* -------------------------------------------------------------------- init */
  function init() {
    setupPlatformHint();
    setupChannelFilters();
    setupRecordingSearch();
    setupEventFilter();
    setupAutoRefresh();
    updateTimes();
    window.setInterval(updateTimes, 30000);
    loadVersions(false);
    setupPlayer();
    setupChat();
    setupLive();
    document.querySelectorAll("dialog.dialog").forEach((dialog) => {
      // A click on the backdrop targets the <dialog> element itself.
      dialog.addEventListener("click", (event) => {
        if (event.target === dialog) closeDialog(dialog);
      });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
